from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
import xml.etree.ElementTree as ET

from cutpoint_lab.plugin_runner import run_plugin

REPO_ROOT = Path(__file__).resolve().parents[1]
NLE_DIR = REPO_ROOT / "plugins" / "nle_export"
if str(NLE_DIR) not in sys.path:
    sys.path.insert(0, str(NLE_DIR))

import canonical_timeline  # noqa: E402
import jianying_exporter  # noqa: E402
import otio_exporter  # noqa: E402


def _build_rich_nle_inputs(root: Path) -> dict:
    raw_vid = root / "原始访谈素材 01.mov"
    raw_vid.write_bytes(b"raw-video")
    broll_vid = root / "broll_github.mp4"
    broll_vid.write_bytes(b"broll-video")
    ov_mov = root / "win_01.mov"
    ov_mov.write_bytes(b"overlay-mov")
    sfx_wav = root / "whoosh.wav"
    sfx_wav.write_bytes(b"sfx-wav")
    bgm_mp3 = root / "bgm_loop.mp3"
    bgm_mp3.write_bytes(b"bgm-mp3")

    handoff = {
        "project_id": "20261130-nle-demo",
        "cut_name": "default",
        "source": {
            "original_path": str(raw_vid),
            "path": str(raw_vid),
            "width": 1920,
            "height": 1080,
            "fps": 30.0,
            "duration_ms": 60000,  # 原片 60s（提供完整 Source Handles 余量！）
        },
        "edited": {
            "video_path": str(raw_vid),
            "width": 1080,
            "height": 1920,
            "fps": 30.0,
            "duration_ms": 12000,
        },
        "source_spans": [
            {"span_index": 0, "source_start_ms": 10000, "source_end_ms": 16600, "out_start_ms": 0, "out_end_ms": 6000, "speed": 1.1},
            {"span_index": 1, "source_start_ms": 28000, "source_end_ms": 34600, "out_start_ms": 6000, "out_end_ms": 12000, "speed": 1.1},
        ],
        "chapters": [
            {"index": 1, "short_title": "开场断层", "start_ms": 0, "end_ms": 6000, "summary": "拆解痛点"},
            {"index": 2, "short_title": "契约隔离", "start_ms": 6000, "end_ms": 12000, "summary": "四层隔离"},
        ],
        "quotes": [
            {"quote_id": "q_01", "text": "失败时只重跑最后一步", "start_ms": 6500, "end_ms": 9500, "highlight_keywords": ["只重跑最后一步"]},
        ],
        "segments": [
            {"id": "seg_01", "start_ms": 0, "end_ms": 5800, "text": "很多团队做 Agent 都在 Demo 卡住了。"},
            {"id": "seg_02", "start_ms": 6000, "end_ms": 11800, "text": "核心在于失败时只重跑最后一步。"},
        ],
        "audio": {"applied_gain_db": 2.5},
    }

    camera_plan = {
        "schema_version": "talkcut.camera_plan/v1",
        "tier": "light-director",
        "source_size": [1920, 1080],
        "target_size": [1080, 1920],
        "duration_ms": 12000,
        "shots": [
            {"id": "shot_0001", "start_ms": 0, "end_ms": 6000, "mode": "wide", "crop_rect": [0, 0, 1920, 1080]},
            {"id": "shot_0002", "start_ms": 6000, "end_ms": 12000, "mode": "focus", "crop_rect": [120, 0, 608, 1080], "speaker_id": "spk_0"},
        ],
        "review_ranges": [
            {"start_ms": 5000, "end_ms": 5800, "reason": "ambiguous_activity", "fallback_mode": "wide"},
        ],
    }

    broll_plan = {
        "schema_version": "talkcut.broll_plan/v1",
        "project_id": "20261130-nle-demo",
        "cut_name": "default",
        "status": "locked",
        "assets_ready": True,
        "slots": [
            {
                "slot_id": "br_01",
                "enabled": True,
                "start_ms": 2000,
                "end_ms": 5000,
                "mode": "overlay",
                "local_path": str(broll_vid),
                "fade_ms": 200,
                "mute_audio": True,
                "source_kind": "proof",
            }
        ],
    }

    overlay_spec = {
        "schema_version": "talkcut.overlay_spec/v1",
        "project_id": "20261130-nle-demo",
        "cut_name": "default",
        "render_windows": [
            {"window_id": "win_01", "start_ms": 6500, "end_ms": 9500, "event_ids": ["ov_slam_01"], "path": str(ov_mov)},
        ],
    }

    sfx_plan = {
        "schema_version": "talkcut.sfx_plan/v1",
        "project_id": "20261130-nle-demo",
        "cut_name": "default",
        "enabled": True,
        "bgm": {"enabled": True, "track_path": str(bgm_mp3), "base_volume_db": -20.0},
        "events": [
            {
                "sfx_id": "sfx_01",
                "enabled": True,
                "play_at_ms": 6460,
                "category": "whoosh_soft",
                "asset": {"local_path": str(sfx_wav)},
                "envelope": {"gain_db": -12.0, "raw_duration_ms": 400, "trim_start_ms": 0, "trim_end_ms": 340},
            }
        ],
    }

    return {
        "handoff": handoff,
        "camera_plan": camera_plan,
        "broll_plan": broll_plan,
        "overlay_spec": overlay_spec,
        "sfx_plan": sfx_plan,
        "bgm_path": str(bgm_mp3),
    }


class NleExportTests(unittest.TestCase):
    def test_canonical_timeline_source_handles_and_7_tracks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = _build_rich_nle_inputs(root)
            tl = canonical_timeline.build_canonical_timeline(
                data["handoff"],
                camera_plan=data["camera_plan"],
                broll_plan=data["broll_plan"],
                overlay_spec=data["overlay_spec"],
                sfx_plan=data["sfx_plan"],
                bgm_path=data["bgm_path"],
                project_dir=root,
            )

            counts = tl.track_counts()
            self.assertEqual(counts["video"], 2)
            self.assertEqual(counts["broll"], 1)
            self.assertEqual(counts["overlay"], 1)
            self.assertEqual(counts["subtitle"], 2)
            self.assertEqual(counts["voice"], 2)
            self.assertEqual(counts["sfx"], 1)
            self.assertEqual(counts["bgm"], 1)
            # 2 章节 + 1 金句 + 1 导播预警 = 4 个 Marker
            self.assertEqual(len(tl.markers), 4)

            # 验证 Source Handles 完整保留（前段源入点 10s，总可用 60s）
            self.assertEqual(tl.v1_aroll[0].source_start_ms, 10000)
            self.assertEqual(tl.v1_aroll[0].available_duration_ms, 60000)
            self.assertEqual(tl.v1_aroll[0].metadata["handle_head_ms"], 10000)
            self.assertGreater(tl.v1_aroll[0].metadata["handle_tail_ms"], 40000)
            # 第二段处于 focus 镜头，缩放 > 1.0 且偏移在 [-1, 1]
            self.assertEqual(tl.v1_aroll[1].transform.mode, "focus")
            self.assertGreater(tl.v1_aroll[1].transform.scale, 1.0)
            self.assertGreaterEqual(tl.v1_aroll[1].transform.offset_x_norm, -1.0)
            self.assertLessEqual(tl.v1_aroll[1].transform.offset_x_norm, 1.0)

    def test_otio_fcpxml_edl_and_jianying_exporters_pure_stdlib(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = _build_rich_nle_inputs(root)
            tl = canonical_timeline.build_canonical_timeline(**data, project_dir=root)

            # 1. OTIO 导出
            otio_path = root / "out" / "project.otio"
            otio_res = otio_exporter.export_otio(tl, otio_path)
            self.assertEqual(otio_res["track_count"], 7)
            otio_obj = json.loads(otio_path.read_text(encoding="utf-8"))
            self.assertEqual(otio_obj["OTIO_SCHEMA"], "Timeline.1")
            tracks = otio_obj["tracks"]["children"]
            self.assertEqual(len(tracks), 7)
            v1_clips = tracks[0]["children"]
            self.assertEqual(len(v1_clips), 2)
            # 验证中文路径 RFC 8089 URL 编码与 available_range 余量
            self.assertTrue(v1_clips[0]["media_reference"]["target_url"].startswith("file://"))
            self.assertIn("%E5%8E%9F%E5%A7%8B", v1_clips[0]["media_reference"]["target_url"])
            self.assertEqual(v1_clips[0]["source_range"]["start_time"]["value"], 300.0)  # 10s @ 30fps
            self.assertEqual(v1_clips[0]["media_reference"]["available_range"]["duration"]["value"], 1800.0)  # 60s @ 30fps
            self.assertEqual(v1_clips[0]["effects"][0]["OTIO_SCHEMA"], "LinearTimeWarp.1")

            # 2. FCPXML v1.10 导出与良构校验
            fcpxml_path = root / "out" / "project.fcpxml"
            otio_exporter.export_fcpxml(tl, fcpxml_path)
            xml_text = fcpxml_path.read_text(encoding="utf-8")
            xml_root = ET.fromstring(xml_text)
            self.assertEqual(xml_root.tag, "fcpxml")
            self.assertEqual(xml_root.attrib["version"], "1.10")
            lanes = {el.attrib.get("lane") for el in xml_root.iter() if "lane" in el.attrib}
            self.assertTrue({"1", "2", "3", "-1", "-2"}.issubset(lanes))
            markers = list(xml_root.iter("marker"))
            self.assertEqual(len(markers), 4)
            self.assertTrue(any("adjust-transform" == el.tag for el in xml_root.iter()))
            self.assertIn("只重跑最后一步", xml_text)

            # 3. CMX 3600 EDL 导出与降级报告
            edl_path = root / "out" / "project.edl"
            edl_res = otio_exporter.export_edl(tl, edl_path)
            edl_text = edl_path.read_text(encoding="utf-8")
            self.assertIn("TITLE: 20261130-nle-demo_default", edl_text)
            self.assertIn("FCM: NON-DROP FRAME", edl_text)
            self.assertIn("00:00:10:00", edl_text)
            self.assertGreater(len(edl_res["degradations"]), 1)

            # 4. 剪映 6.0+ 草稿包导出校验（精确整数微秒、零加密特效 ID）
            jy_dir = root / "out" / "jianying_draft"
            jy_res = jianying_exporter.export_jianying_draft(tl, jy_dir)
            content = json.loads(Path(jy_res["draft_content_path"]).read_text(encoding="utf-8"))
            meta = json.loads(Path(jy_res["draft_meta_info_path"]).read_text(encoding="utf-8"))

            self.assertEqual(content["canvas_config"], {"width": 1080, "height": 1920, "ratio": "9:16"})
            self.assertEqual(content["fps"], 30)
            self.assertEqual(content["duration"], 12_000_000)  # 精确微秒
            self.assertEqual(meta["tm_duration"], 12_000_000)
            # 严禁写入云端加密特效 ID
            self.assertEqual(content["materials"]["video_effects"], [])
            self.assertEqual(content["materials"]["text_templates"], [])
            self.assertEqual(content["materials"]["material_animations"], [])

            # 所有 segment 的 timerange 全部为整数微秒，且坐标在 [-1, 1]
            for trk in content["tracks"]:
                for seg in trk["segments"]:
                    self.assertIsInstance(seg["source_timerange"]["start"], int)
                    self.assertIsInstance(seg["source_timerange"]["duration"], int)
                    self.assertIsInstance(seg["target_timerange"]["start"], int)
                    self.assertIsInstance(seg["target_timerange"]["duration"], int)
                    tx = seg["clip"]["transform"]["x"]
                    ty = seg["clip"]["transform"]["y"]
                    self.assertTrue(-1.0 <= tx <= 1.0)
                    self.assertTrue(-1.0 <= ty <= 1.0)

    def test_nle_export_worker_via_plugin_runner_with_copy_media(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = _build_rich_nle_inputs(root)
            nle_out_dir = root / "nle_bundle"
            res_json = root / "plugin_out.json"
            progress_events: list[dict] = []

            with mock.patch.dict(os.environ, {"CUTPOINT_PLUGIN_PYTHON_NLE_EXPORT": sys.executable}):
                res = run_plugin(
                    "nle_export",
                    ["--action", "export"],
                    input_payload={
                        "schema_version": "talkcut.plugin_req/v1",
                        "action": "export",
                        "params": {
                            **data,
                            "project_dir": str(root),
                            "out_dir": str(nle_out_dir),
                            "formats": ["all"],
                            "copy_media": True,
                        },
                    },
                    output_path=res_json,
                    on_progress=progress_events.append,
                    repo_root=REPO_ROOT,
                    check=True,
                )

            self.assertTrue(res.ok)
            self.assertGreaterEqual(len(progress_events), 3)
            exported_formats = {item["format"] for item in res.output_data["data"]["exports"]}
            self.assertEqual(exported_formats, {"otio", "fcpxml", "edl", "jianying_draft"})
            self.assertTrue((nle_out_dir / "nle_export_report.json").is_file())
            self.assertTrue((nle_out_dir / "media").is_dir())
            self.assertGreaterEqual(len(list((nle_out_dir / "media").iterdir())), 4)


if __name__ == "__main__":
    unittest.main()
