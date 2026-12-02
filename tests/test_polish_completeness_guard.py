from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from cutpoint_lab.brand_profile import default_brand_profile
from cutpoint_lab.contracts import atomic_write_json, read_json, validate_contract, SCHEMA_POLISH_MANIFEST
from cutpoint_lab.plugin_runner import PluginExitCode, PluginResult
from cutpoint_lab.polish.copy_sheet import (
    COPY_STATUS_CONFIRMED,
    COPY_STATUS_PENDING,
    CopySheetError,
    apply_copy_sheet,
    export_copy_sheet,
)
from cutpoint_lab.polish.orchestrator import (
    PolishInputContext,
    PolishOrchestrator,
    _clean_default_title,
    _resolve_body_start_ms,
)
from cutpoint_lab.polish.light_director import build_center_camera_plan
from cutpoint_lab.studio.workspace import Workspace


REPO_ROOT = Path(__file__).resolve().parents[1]
OVERLAY_AUTO_SPEC_PATH = REPO_ROOT / "plugins" / "overlay_bridge" / "auto_spec.py"


def _load_auto_spec_module():
    spec = importlib.util.spec_from_file_location("talkcut_test_overlay_auto_spec", OVERLAY_AUTO_SPEC_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError("无法加载 overlay_bridge/auto_spec.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _segments(duration_ms: int) -> list[dict[str, object]]:
    result = []
    for index, start_ms in enumerate(range(0, duration_ms, 7000)):
        result.append(
            {
                "id": f"seg_{index + 1:03d}",
                "start_ms": start_ms,
                "end_ms": min(duration_ms, start_ms + 6000),
                "speaker_id": "spk_0",
                "text": f"第{index + 1}段分享核心方法，关键是让团队更快完成验证并交付。",
            }
        )
    return result


def _handoff(duration_ms: int, segments: list[dict[str, object]]) -> dict[str, object]:
    return {
        "schema_version": "talkcut.handoff/v1",
        "mode": "from_talkcut",
        "project_id": "completeness-guard-test",
        "cut_name": "default",
        "source": {"path": "camera.mp4", "duration_ms": duration_ms, "width": 1920, "height": 1080, "fps": 30.0},
        "edited": {
            "video_rel_path": "edited.mp4",
            "duration_ms": duration_ms,
            "width": 1920,
            "height": 1080,
            "fps": 30.0,
        },
        "theme": {"title": "AI for good VID_20261122_173403", "subtitle": "自动包装回归"},
        "speakers": [
            {
                "speaker_id": "spk_0",
                "label": "主讲人",
                "title": "项目负责人",
                "org": "测试团队",
                "total_ms": duration_ms,
                "ratio": 1.0,
                "turns": [{"start_ms": 0, "end_ms": duration_ms}],
            }
        ],
        "chapters": [],
        "quotes": [
            {
                "start_ms": max(12_000, duration_ms // 3),
                "end_ms": min(duration_ms, max(12_000, duration_ms // 3) + 4000),
                "short_text": "AI改变教育",
                "text": "AI改变教育的关键是把时间还给老师。",
            }
        ],
        "segments": segments,
        "source_spans": [],
        "cuts_ms": [],
        "cuts": [],
        "qc": {},
    }


def _make_context(root: Path, *, duration_ms: int = 180_000) -> PolishInputContext:
    project_dir = root
    polish_dir = root / "polish"
    polish_dir.mkdir(parents=True, exist_ok=True)
    handoff_path = root / "handoff.json"
    video_path = root / "edited.mp4"
    video_path.write_bytes(b"synthetic-media-reference")
    segments = _segments(duration_ms)
    handoff = _handoff(duration_ms, segments)
    atomic_write_json(handoff_path, handoff)
    return PolishInputContext(
        mode="from_handoff",
        project_id="completeness-guard-test",
        cut_name="default",
        project_dir=project_dir,
        polish_dir=polish_dir,
        handoff_path=handoff_path,
        handoff_sha256="a" * 64,
        video_path=video_path,
        video_sha256="b" * 64,
        srt_path=None,
        srt_sha256=None,
        width=1920,
        height=1080,
        fps=30.0,
        duration_ms=duration_ms,
        has_audio=False,
        speed=1.0,
        source_video_path=None,
        source_spans=[],
        cuts=[],
        cuts_ms=[],
        chapters=[],
        quotes=list(handoff["quotes"]),
        speakers=list(handoff["speakers"]),
        segments=segments,
        theme=dict(handoff["theme"]),
        upstream_qc={},
        handoff=handoff,
    )


def _sidecars(*, overlay_spec: dict[str, object] | None = None, overlay_path: Path | None = None) -> dict[str, object]:
    return {
        "brand_profile": default_brand_profile("completeness-test"),
        "overlay_spec": overlay_spec,
        "overlay_spec_path": overlay_path,
        "camera_plan": None,
        "camera_plan_path": None,
        "broll_plan": None,
        "broll_plan_path": None,
        "multicam_plan": None,
        "sfx_plan": None,
        "sfx_plan_path": None,
        "bgm_path": None,
        "bgm_explicit": False,
        "style_state": None,
        "style_state_path": None,
        "skipped_reasons": {},
        "warnings": [],
    }


def _auto_plan_plugin_spy(_orchestrator, plugin_name, command_args, *, input_payload, output_path, **_kwargs):
    if plugin_name != "overlay_bridge" or input_payload.get("action") != "auto_plan":
        return None
    params = input_payload["params"]
    auto_spec = _load_auto_spec_module()
    planned = auto_spec.auto_plan_overlay_spec(
        params["handoff"],
        effective_plan=params["effective_plan"],
        aspect=params["aspect"],
        copy_sheet=params.get("copy_sheet"),
        brand_profile=params.get("brand_profile"),
        broll_plan=params.get("broll_plan"),
        multicam_plan=params.get("multicam_plan"),
        body_start_ms=params.get("body_start_ms"),
        backend_preferred=params.get("backend", "auto"),
        canvas_override=params.get("canvas"),
        style_id=params.get("style_id"),
        preview_window=params.get("preview_window"),
        copy_hash=params.get("copy_hash"),
        plan_fingerprint=params.get("plan_fingerprint"),
    )
    return PluginResult(
        ok=True,
        plugin_name=plugin_name,
        exit_code=0,
        exit_category=PluginExitCode.OK,
        duration_ms=1,
        output_path=output_path,
        output_data={
            "data": {
                "overlay_spec": planned,
                "frosted_regions": planned.get("frosted_regions", []),
                "suppress_ranges": planned.get("suppress_ranges", []),
            }
        },
    )


class PolishCompletenessGuardTests(unittest.TestCase):
    def test_single_chapter_does_not_move_body_start_to_tail_and_reorder_sets_hook_boundary(self) -> None:
        duration_ms = 177_367
        single_chapter = [{"title": "AI for good", "start_ms": 0, "end_ms": 177_000}]
        self.assertEqual(_resolve_body_start_ms(duration_ms, single_chapter, []), 0)

        handoff = {"cuts": [{"kind": "reorder", "timeline_ms": 11_089}]}
        self.assertEqual(_resolve_body_start_ms(duration_ms, single_chapter, [], handoff=handoff), 11_089)

        # `source_start_ms` 倒退也能从 cuts 或 segments 的时间轴推断同一边界。
        cut_spans = [
            {"timeline_ms": 0, "source_start_ms": 40_000},
            {"timeline_ms": 12_000, "source_start_ms": 5000},
        ]
        self.assertEqual(_resolve_body_start_ms(duration_ms, [], [], cuts=cut_spans), 12_000)
        segment_spans = [
            {"start_ms": 0, "source_start_ms": 40_000},
            {"start_ms": 12_000, "source_start_ms": 5000},
        ]
        self.assertEqual(_resolve_body_start_ms(duration_ms, [], segment_spans), 12_000)

        # 超出 35% 窗口或未明确标成开场的单章，不能成为延迟正文起点的依据。
        self.assertEqual(
            _resolve_body_start_ms(
                100_000,
                [
                    {"title": "开场", "start_ms": 0, "end_ms": 40_000},
                    {"title": "正文", "start_ms": 40_000, "end_ms": 100_000},
                ],
                [],
            ),
            0,
        )
        self.assertEqual(
            _resolve_body_start_ms(
                100_000,
                [{"title": "正文", "start_ms": 0, "end_ms": 30_000}],
                [],
            ),
            0,
        )

        # 两章短片仍保留原有开场边界兼容性。
        self.assertEqual(
            _resolve_body_start_ms(
                30_000,
                [
                    {"title": "引子", "start_ms": 0, "end_ms": 8000},
                    {"title": "正文", "start_ms": 8000, "end_ms": 30_000},
                ],
                [],
            ),
            8000,
        )
        self.assertEqual(
            _resolve_body_start_ms(
                10_000,
                [
                    {"title": "开场", "start_ms": 0, "end_ms": 3000},
                    {"title": "正文", "start_ms": 3000, "end_ms": 10_000},
                ],
                [],
            ),
            3000,
        )

        auto_spec = _load_auto_spec_module()
        self.assertEqual(
            auto_spec._resolve_body_start_ms(
                handoff,
                duration_ms,
                explicit_body_start_ms=None,
                effective_plan=None,
                pacing={},
            ),
            11_089,
        )

    def test_camera_filename_is_cleaned_from_init_and_blocks_gate2_lock(self) -> None:
        self.assertEqual(_clean_default_title("AI for good VID_20261122_173403"), "AI for good")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for target_field in ("title", "cover.headline"):
                spec = {
                    "clip_id": "default",
                    "project_id": "camera-title-test",
                    "cut_name": "default",
                    "title": "AI for good",
                    "subtitle": "",
                    "descriptor": "",
                    "footer": "",
                    "chapters": [],
                    "cover": {"headline": "AI for good", "subhead": "", "badge": ""},
                    "font_sizes": {"title": 62, "caption": 62},
                }
                if target_field == "title":
                    spec["title"] = "AI for good VID_20261122_173403"
                else:
                    spec["cover"]["headline"] = "AI for good DJI_20261122"
                spec_path = atomic_write_json(root / f"{target_field.replace('.', '_')}.json", spec)
                sheet_path = root / f"{target_field.replace('.', '_')}.md"
                export_copy_sheet(spec, sheet_path)
                sheet_path.write_text(
                    sheet_path.read_text(encoding="utf-8").replace(COPY_STATUS_PENDING, COPY_STATUS_CONFIRMED),
                    encoding="utf-8",
                )
                with self.assertRaises(CopySheetError) as raised:
                    apply_copy_sheet(spec_path, sheet_path, approval="测试确认", accept_default=True)
                self.assertTrue(any("相机文件名" in error for error in raised.exception.errors))

    def test_init_builds_chapters_caption_size_and_real_auto_overlay_draft(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ctx = _make_context(root)
            sidecars = _sidecars()
            with mock.patch(
                "cutpoint_lab.polish.orchestrator.load_polish_input_context",
                return_value=(ctx, sidecars),
            ), mock.patch.object(PolishOrchestrator, "_try_run_plugin", _auto_plan_plugin_spy):
                orch = PolishOrchestrator(repo_root=REPO_ROOT)
                result = orch.init_project(
                    ctx.handoff_path,
                    aspect="9:16",
                    framing="center",
                    style="signature-interview-v1",
                    disable_subtitle_polish=True,
                )

            spec = read_json(result["polish_spec_path"])
            self.assertEqual(spec["title"], "AI for good")
            self.assertGreaterEqual(len(spec["chapters"]), 3)
            self.assertLessEqual(len(spec["chapters"]), 4)
            self.assertEqual(spec["font_sizes"]["caption"], 62)

            overlay = read_json(result["overlay_spec_path"])
            event_ids = {event["event_id"] for event in overlay["events"]}
            self.assertIn("ov_lt_01", event_ids)
            self.assertTrue(any(event_id.startswith("ov_slam_") for event_id in event_ids))
            copy_sheet = Path(result["copy_sheet_path"]).read_text(encoding="utf-8")
            self.assertIn("overlay.ov_lt_01", copy_sheet)
            self.assertTrue(any("overlay.ov_slam_" in line for line in copy_sheet.splitlines()))

    def test_cli_copy_sheet_export_refreshes_existing_empty_overlay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ctx = _make_context(root)
            polish_spec = {
                "clip_id": "default",
                "project_id": ctx.project_id,
                "cut_name": ctx.cut_name,
                "input_rel_path": "../handoff.json",
                "style_pack": "signature-interview-v1",
                "title": "AI for good",
                "subtitle": "自动包装回归",
                "descriptor": "",
                "footer": "",
                "chapters": [
                    {"chapter_id": "ch_01", "index": 1, "kind": "body", "title": "团队验证", "short_title": "团队验证", "start_ms": 0, "end_ms": ctx.duration_ms}
                ],
                "quotes": ctx.quotes,
                "cover": {"headline": "AI for good", "subhead": "自动包装回归", "badge": ""},
                "font_sizes": {"title": 62, "caption": 62},
            }
            atomic_write_json(ctx.polish_dir / "polish_spec.json", polish_spec)
            empty_overlay = {"schema_version": "talkcut.overlay_spec/v1", "events": []}
            overlay_path = atomic_write_json(ctx.polish_dir / "overlay_spec.json", empty_overlay)
            sidecars = _sidecars(overlay_spec=empty_overlay, overlay_path=overlay_path)

            from cutpoint_lab import cli

            args = type("Args", (), {
                "target": str(ctx.handoff_path),
                "cut": "default",
                "polish_command": "copy-sheet",
                "action": "export",
                "do_apply": False,
                "do_verify": False,
                "srt": None,
                "workdir": None,
                "brand": None,
                "overlay_spec": None,
                "brands_dir": None,
                "sheet": None,
                "subtitle_polish": False,
                "style": None,
                "scene": None,
            })()
            no_lock = lambda *_args, **_kwargs: nullcontext(None)
            with mock.patch("cutpoint_lab.cli.load_polish_input_context", return_value=(ctx, sidecars)), \
                    mock.patch("cutpoint_lab.polish.orchestrator.load_polish_input_context", return_value=(ctx, sidecars)), \
                    mock.patch.object(PolishOrchestrator, "_try_run_plugin", _auto_plan_plugin_spy), \
                    mock.patch("cutpoint_lab.cli.cut_write_lock", side_effect=no_lock), \
                    mock.patch("cutpoint_lab.polish.orchestrator.cut_write_lock", side_effect=no_lock):
                rows = cli._handle_polish(args, Workspace(root / "workspace"))

            sheet = Path(rows[0]["outputs"]["copy_sheet"]).read_text(encoding="utf-8")
            self.assertIn("overlay.ov_lt_01", sheet)
            self.assertIn("overlay.ov_slam_", sheet)
            refreshed = read_json(overlay_path)
            self.assertTrue(refreshed["events"])

    def test_formal_render_overrides_machine_pass_for_late_title_and_empty_track_b(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ctx = _make_context(root, duration_ms=100_000)
            ctx = replace(ctx, chapters=[{"chapter_id": "ch_01", "index": 1, "title": "正文", "start_ms": 0, "end_ms": 100_000}])
            base_spec = {
                "clip_id": "default",
                "project_id": ctx.project_id,
                "cut_name": ctx.cut_name,
                "style_pack": "signature-interview-v1",
                "title": "AI for good",
                "subtitle": "自动包装回归",
                "descriptor": "",
                "footer": "",
                "chapters": ctx.chapters,
                "cover": {"headline": "AI for good", "subhead": "", "badge": ""},
                "font_sizes": {"title": 62, "caption": 62},
            }
            atomic_write_json(ctx.polish_dir / "polish_spec.json", base_spec)
            final_video_path = ctx.polish_dir / "final.mp4"
            final_video_path.write_bytes(b"cached-final-video")
            sidecars = _sidecars(overlay_spec={})
            camera_plan = build_center_camera_plan(
                (ctx.width, ctx.height), ctx.duration_ms, target_aspect="9:16"
            )
            camera_plan_path = atomic_write_json(ctx.polish_dir / "camera_plan.json", camera_plan)
            sidecars["style_state"] = {"style_pack": "signature-interview-v1", "body_start_ms": 60_000}
            machine_qc_pass = {
                "status": "pass",
                "checked_at": "2026-12-02T00:00:00Z",
                "decode_ok": True,
                "audio_lufs_ok": True,
                "true_peak_ok": True,
                "audio_measurement_failed": False,
                "audio_qc_status": "no_audio",
                "is_silence": False,
                "color_bt709_ok": True,
                "measured_lufs": None,
                "measured_true_peak_dbtp": None,
                "video_info": {
                    "has_audio": False,
                    "duration_ms": ctx.duration_ms,
                    "width": 1080,
                    "height": 1920,
                    "fps": ctx.fps,
                    "bitrate_kbps": 1200,
                    "file_size_bytes": final_video_path.stat().st_size,
                    "codec": "h264",
                    "color_space": "bt709",
                },
                "warnings": [],
            }

            with mock.patch(
                "cutpoint_lab.polish.orchestrator.load_polish_input_context",
                return_value=(ctx, sidecars),
            ), mock.patch("cutpoint_lab.polish.orchestrator.cut_write_lock", side_effect=lambda *_args, **_kwargs: nullcontext(None)):
                orch = PolishOrchestrator(repo_root=REPO_ROOT)
                orch._try_run_plugin = lambda *_args, **_kwargs: None
                orch._is_stage_cache_hit = lambda _state, stage_name, _sig, _files: stage_name == "final_composite"
                with mock.patch.object(
                    orch,
                    "generate_camera_plan",
                    return_value={
                        "camera_plan": camera_plan,
                        "camera_plan_path": camera_plan_path,
                        "cached": False,
                        "warnings": [],
                    },
                ), mock.patch(
                    "cutpoint_lab.polish.orchestrator.run_machine_qc",
                    return_value=machine_qc_pass,
                ) as machine_qc_mock:
                    result = orch.render(
                        ctx.handoff_path,
                        aspect="9:16",
                        framing="center",
                        encoder="libx264",
                        allow_unconfirmed_copy=True,
                        disable_sfx=True,
                        skip_cover=True,
                        skip_review_board=True,
                    )
                    machine_qc_mock.assert_called_once()
                    self.assertEqual(machine_qc_mock.call_args.args[0], final_video_path)

            manifest = result["manifest"]
            checklist = manifest["qc"]["delivery_checklist"]
            self.assertEqual(validate_contract(manifest, SCHEMA_POLISH_MANIFEST), [])
            self.assertGreaterEqual(checklist["body_start_ms"], 50_000)
            self.assertFalse(checklist["title_visible"])
            self.assertEqual(checklist["overlay_event_count"], 0)
            self.assertEqual(manifest["qc"]["machine_qc"]["status"], "fail")
            self.assertTrue(any("Track B" in warning for warning in result["warnings"]))
            self.assertTrue(any("Track B" in warning for warning in manifest["qc"]["machine_qc"]["warnings"]))
            self.assertTrue(any("Track B" in warning for warning in checklist["completeness_warnings"]))


if __name__ == "__main__":
    unittest.main()
