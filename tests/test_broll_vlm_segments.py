from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from cutpoint_lab.broll.library import (
    BrollLibrary,
    MediaMeta,
    extract_three_frame_strip,
    video_segment_windows,
)


REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "plugins" / "broll_engine"
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

from vlm_tagger import DualModeVlmClient  # noqa: E402

_worker_spec = importlib.util.spec_from_file_location("broll_worker_for_segment_tests", PLUGIN_DIR / "worker.py")
assert _worker_spec is not None and _worker_spec.loader is not None
worker = importlib.util.module_from_spec(_worker_spec)
_worker_spec.loader.exec_module(worker)


SEGMENT_FIELDS = [
    "segment_id",
    "asset_sha256",
    "start_ms",
    "end_ms",
    "scene_type",
    "reusable_as_distinct_shot",
    "visual_summary_zh",
    "tags_zh_json",
    "tagged_at",
    "tag_model",
]


class BrollVlmSegmentTests(unittest.TestCase):
    def test_video_segment_windows_keep_short_clips_whole_and_merge_short_tail(self) -> None:
        self.assertEqual(video_segment_windows(13_999), [(0, 13_999)])
        self.assertEqual(video_segment_windows(0), [])

        windows = video_segment_windows(21_500)
        self.assertEqual(windows, [(0, 10_000), (10_000, 21_500)])
        self.assertEqual(windows[0][0], 0)
        self.assertEqual(windows[-1][1], 21_500)
        self.assertTrue(all(end > start for start, end in windows))
        self.assertTrue(all(end - start >= 3_000 for start, end in windows))
        self.assertTrue(all(left[1] == right[0] for left, right in zip(windows, windows[1:])))

    def test_scan_persists_minimal_segment_rows_and_searches_segment_tags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_dir = root / "media"
            source_dir.mkdir()
            source = source_dir / "demo.mp4"
            source.write_bytes(b"fake media bytes")
            lib = BrollLibrary(root / "library")
            meta = MediaMeta(
                media_type="video",
                width=720,
                height=1280,
                aspect_ratio=720 / 1280,
                orientation="portrait",
                fps=30.0,
                duration_ms=24_000,
                codec="h264",
                has_audio=False,
                needs_tonemap=False,
            )
            extracted: list[tuple[int, int] | None] = []
            segment_calls: list[list[Path]] = []
            segment_paths_existed_during_tagging: list[bool] = []

            def fake_strip(
                _source: Path,
                *,
                sha256: str,
                thumbs_root: Path,
                meta: MediaMeta,
                window_ms: tuple[int, int] | None = None,
            ) -> Path:
                del meta
                extracted.append(window_ms)
                label = "whole" if window_ms is None else f"{window_ms[0]}-{window_ms[1]}"
                target = thumbs_root / f"{sha256}_{label}.jpg"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"mock strip")
                return target

            def segment_tagger(
                images: list[Path], _meta: MediaMeta, _source: Path
            ) -> list[dict[str, object]]:
                segment_calls.append(list(images))
                segment_paths_existed_during_tagging.extend(path.is_file() for path in images)
                return [
                    {
                        "scene_type": "multi_scene_progression",
                        "reusable_as_distinct_shot": True,
                        "visual_summary_zh": f"演示画面第 {index + 1} 段",
                        "tags_zh": ["触觉演示页" if index == 1 else f"演示页{index + 1}"],
                        "tag_model": "qwen3.7-flash",
                    }
                    for index, _image in enumerate(images)
                ]

            with mock.patch("cutpoint_lab.broll.library.extract_three_frame_strip", side_effect=fake_strip):
                summary = lib.scan(
                    source_dir,
                    mount_id="segment_test",
                    prober=lambda _path: meta,
                    segment_tagger=segment_tagger,
                    concurrency=1,
                )

            self.assertEqual(summary.newly_indexed, 1)
            self.assertEqual(summary.failed, [])
            self.assertEqual(extracted, [None, (0, 10_000), (10_000, 20_000), (20_000, 24_000)])
            self.assertEqual(len(segment_calls), 1)
            self.assertEqual(len(segment_calls[0]), 3)
            self.assertEqual(segment_paths_existed_during_tagging, [True, True, True])

            with lib._connect() as conn:
                columns = [row["name"] for row in conn.execute("PRAGMA table_info(asset_segments)")]
                self.assertEqual(columns, SEGMENT_FIELDS)
                rows = conn.execute(
                    "SELECT * FROM asset_segments ORDER BY start_ms"
                ).fetchall()
            self.assertEqual(
                [(row["start_ms"], row["end_ms"]) for row in rows],
                [(0, 10_000), (10_000, 20_000), (20_000, 24_000)],
            )
            self.assertEqual(len({row["segment_id"] for row in rows}), 3)
            self.assertEqual([row["tag_model"] for row in rows], ["qwen3.7-flash"] * 3)
            self.assertTrue(all(row["tagged_at"] for row in rows))
            self.assertEqual(json.loads(rows[1]["tags_zh_json"]), ["触觉演示页"])

            hits = lib.search("触觉演示页", orientation="portrait", mode="cover")
            self.assertEqual(len(hits), 1)
            matching_segments = [
                row for row in hits[0]["segments"] if row["segment_id"] == rows[1]["segment_id"]
            ]
            self.assertEqual(len(matching_segments), 1)
            self.assertEqual(matching_segments[0]["visual_summary_zh"], "演示画面第 2 段")

            stored_before = (rows[1]["visual_summary_zh"], rows[1]["tags_zh_json"])
            contextual_hits = lib.search(
                "触觉演示页",
                orientation="portrait",
                mode="cover",
                context_summary="本片口播讨论触觉演示页体验",
            )
            with lib._connect() as conn:
                stored_after = conn.execute(
                    "SELECT visual_summary_zh, tags_zh_json FROM asset_segments WHERE segment_id = ?",
                    (rows[1]["segment_id"],),
                ).fetchone()
            self.assertEqual(len(contextual_hits), 1)
            contextual_match = next(
                row for row in contextual_hits[0]["segments"] if row["segment_id"] == rows[1]["segment_id"]
            )
            self.assertEqual(contextual_match["best_match_topics"], ["触觉演示页"])
            self.assertEqual(tuple(stored_after), stored_before)

    def test_existing_library_without_segment_table_is_migrated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            library_dir = Path(tmp) / "legacy-library"
            legacy = BrollLibrary(library_dir)
            with legacy._connect() as conn:
                conn.execute("DROP TABLE asset_segments")

            migrated = BrollLibrary(library_dir)
            with migrated._connect() as conn:
                columns = [row["name"] for row in conn.execute("PRAGMA table_info(asset_segments)")]
                count = conn.execute("SELECT COUNT(*) FROM asset_segments").fetchone()[0]
            self.assertEqual(columns, SEGMENT_FIELDS)
            self.assertEqual(count, 0)

    def test_extract_three_frame_strip_uses_window_relative_sample_times(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            seek_values: list[str] = []

            def fake_run(args: list[str], **_kwargs: object) -> SimpleNamespace:
                if "-ss" in args:
                    seek_values.append(args[args.index("-ss") + 1])
                output_path = Path(args[-1])
                output_path.parent.mkdir(parents=True, exist_ok=True)
                output_path.write_bytes(b"mock frame")
                return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

            meta = MediaMeta(
                media_type="video",
                width=720,
                height=1280,
                aspect_ratio=720 / 1280,
                orientation="portrait",
                duration_ms=24_000,
            )
            with mock.patch("cutpoint_lab.broll.library.shutil.which", return_value="ffmpeg-test"), mock.patch(
                "cutpoint_lab.broll.library.subprocess.run", side_effect=fake_run
            ):
                output = extract_three_frame_strip(
                    root / "source.mp4",
                    sha256="a" * 64,
                    thumbs_root=root / "thumbs",
                    meta=meta,
                    window_ms=(10_000, 20_000),
                )

            self.assertTrue(output.is_file())
            self.assertEqual(seek_values, ["11.500", "15.000", "18.500"])

    def test_segment_batch_failure_does_not_persist_a_partial_annotation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_dir = root / "media"
            source_dir.mkdir()
            (source_dir / "demo.mp4").write_bytes(b"fake media bytes")
            lib = BrollLibrary(root / "library")
            meta = MediaMeta(
                media_type="video",
                width=720,
                height=1280,
                aspect_ratio=720 / 1280,
                orientation="portrait",
                fps=30.0,
                duration_ms=24_000,
                codec="h264",
                has_audio=False,
                needs_tonemap=False,
            )

            def fake_strip(
                _source: Path,
                *,
                sha256: str,
                thumbs_root: Path,
                meta: MediaMeta,
                window_ms: tuple[int, int] | None = None,
            ) -> Path:
                del meta
                label = "whole" if window_ms is None else f"{window_ms[0]}-{window_ms[1]}"
                target = thumbs_root / f"{sha256}_{label}.jpg"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"mock strip")
                return target

            def incomplete_tagger(
                images: list[Path], _meta: MediaMeta, _source: Path
            ) -> list[dict[str, object]]:
                return (
                    [
                        {
                            "scene_type": "multi_scene_progression",
                            "reusable_as_distinct_shot": True,
                            "visual_summary_zh": "仅返回了第一段",
                            "tags_zh": ["第一段"],
                            "tag_model": "qwen3.7-flash",
                        }
                    ]
                    if images
                    else []
                )

            with mock.patch("cutpoint_lab.broll.library.extract_three_frame_strip", side_effect=fake_strip):
                lib.scan(
                    source_dir,
                    mount_id="segment_failure_test",
                    prober=lambda _path: meta,
                    segment_tagger=incomplete_tagger,
                    concurrency=1,
                )

            with lib._connect() as conn:
                count = conn.execute("SELECT COUNT(*) FROM asset_segments").fetchone()[0]
            self.assertEqual(count, 0)

    def test_segment_vlm_uses_qwen_flash_without_thinking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            image_path = Path(tmp) / "segment.jpg"
            image_path.write_bytes(b"fake jpeg bytes")
            response_object = {
                "scene_type": "multi_scene_progression",
                "reusable_as_distinct_shot": True,
                "visual_summary_zh": "电脑屏幕切换到触觉设置页",
                "tags_zh": ["电脑", "触觉设置"],
            }
            requests: list[dict[str, object]] = []

            def fake_post(_url: str, _headers: dict[str, str], payload: dict[str, object], _timeout: float):
                requests.append(payload)
                return 200, {"choices": [{"message": {"content": json.dumps(response_object, ensure_ascii=False)}}]}

            client = DualModeVlmClient(
                mode="cloud",
                model="qwen3.7-flash",
                api_key="test-key",
                http_post=fake_post,
            )
            result = client.tag_segment_strip(image_path)

            self.assertEqual(len(requests), 1)
            self.assertEqual(requests[0]["model"], "qwen3.7-flash")
            self.assertIs(requests[0]["enable_thinking"], False)
            self.assertEqual(result["scene_type"], "multi_scene_progression")
            self.assertTrue(result["reusable_as_distinct_shot"])
            self.assertEqual(result["visual_summary_zh"], response_object["visual_summary_zh"])
            self.assertEqual(result["tags_zh"], response_object["tags_zh"])
            self.assertEqual(result["tag_model"], "qwen3.7-flash")

    def test_vlm_worker_accepts_segment_batch_and_keeps_legacy_single_image_mode(self) -> None:
        segment_paths = ["/tmp/segment-1.jpg", "/tmp/segment-2.jpg"]

        class FakeClient:
            def __init__(self, **_kwargs: object) -> None:
                self.segment_calls: list[str] = []
                self.single_calls: list[str] = []

            def tag_segment_strip(self, image_path: str) -> dict[str, object]:
                self.segment_calls.append(image_path)
                return {
                    "scene_type": "multi_scene_progression",
                    "reusable_as_distinct_shot": True,
                    "visual_summary_zh": "可区分的演示画面",
                    "tags_zh": ["演示"],
                    "tag_model": "qwen3.7-flash",
                }

            def tag_strip_image(self, image_path: str, *, orientation: str) -> dict[str, object]:
                self.single_calls.append(image_path)
                return {"orientation": orientation}

        client = FakeClient()
        with mock.patch.object(worker, "DualModeVlmClient", return_value=client), mock.patch.object(
            worker, "_emit_progress"
        ):
            code, result = worker._handle_vlm_tag(
                {"segment_image_paths": segment_paths, "mode": "cloud", "model": "qwen3.7-flash"}
            )
            legacy_code, legacy_result = worker._handle_vlm_tag(
                {"image_path": "/tmp/whole-strip.jpg", "mode": "cloud", "orientation": "landscape"}
            )
            conflict_code, conflict_result = worker._handle_vlm_tag(
                {"image_path": "/tmp/whole-strip.jpg", "segment_image_paths": segment_paths}
            )

        self.assertEqual(code, 0)
        self.assertEqual(client.segment_calls, segment_paths)
        self.assertEqual(len(result["segments"]), 2)
        self.assertEqual(legacy_code, 0)
        self.assertEqual(legacy_result["tags"], {"orientation": "landscape"})
        self.assertEqual(client.single_calls, ["/tmp/whole-strip.jpg"])
        self.assertNotEqual(conflict_code, 0)
        self.assertFalse(conflict_result["ok"])


if __name__ == "__main__":
    unittest.main()
