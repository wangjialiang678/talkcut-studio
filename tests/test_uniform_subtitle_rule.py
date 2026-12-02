from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT / "src"
VISUAL_ASS_DIR = ROOT / "plugins" / "visual_ass"
OVERLAY_BRIDGE_DIR = ROOT / "plugins" / "overlay_bridge"

for module_dir in (str(SRC_DIR), str(VISUAL_ASS_DIR), str(OVERLAY_BRIDGE_DIR)):
    if module_dir not in sys.path:
        sys.path.insert(0, module_dir)

from cutpoint_lab.polish.subtitle_polisher import polish_subtitles
from cutpoint_lab.polish.orchestrator import _strip_legacy_opening_captions
from cutpoint_lab.style_pack import resolve_effective_plan


def _load_plugin_module(module_name: str, file_path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(module_name, file_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


ASS_BUILDER = _load_plugin_module("uniform_subtitle_ass_builder", VISUAL_ASS_DIR / "ass_builder.py")
AUTO_SPEC = _load_plugin_module("uniform_subtitle_auto_spec", OVERLAY_BRIDGE_DIR / "auto_spec.py")


class UniformSubtitleRuleTests(unittest.TestCase):
    def test_default_and_signature_plans_share_uniform_portrait_subtitle_defaults(self) -> None:
        with tempfile.TemporaryDirectory(prefix="uniform-subtitle-packs-") as packs_dir:
            default_plan = resolve_effective_plan(
                scene="solo-talking-head",
                user_packs_dir=Path(packs_dir),
            )
            signature_plan = resolve_effective_plan(
                scene="multi-person-interview",
                pack_id="signature-interview-v1",
                user_packs_dir=Path(packs_dir),
            )

        for plan in (default_plan, signature_plan):
            with self.subTest(pack_id=plan["pack_id"]):
                self.assertTrue(plan["typography"]["uniform_subtitle_lock"])
                self.assertEqual(plan["typography"]["subtitle_size_9_16"], 62)
                self.assertEqual(plan["typography"]["subtitle_y_9_16"], 1620)
                self.assertFalse(plan["overlay"]["opening_captions_enabled"])

    def test_auto_overlay_keeps_opening_quote_in_subtitle_track(self) -> None:
        plan = resolve_effective_plan(
            scene="multi-person-interview",
            pack_id="signature-interview-v1",
        )
        handoff = {
            "project_id": "uniform-subtitle-opening",
            "cut_name": "default",
            "source": {"width": 1080, "height": 1920, "fps": 30.0, "duration_ms": 12000},
            "edited": {"width": 1080, "height": 1920, "fps": 30.0, "duration_ms": 12000},
            "theme": {"title": "开场测试", "subtitle": "访谈"},
            "segments": [
                {"start_ms": 500, "end_ms": 3000, "speaker_id": "0", "text": "这句开场金句应该继续显示在底部。"},
                {"start_ms": 9000, "end_ms": 11000, "speaker_id": "0", "text": "正文字幕也应该沿用相同的位置和字号。"},
            ],
        }
        copy_sheet = {
            "opening_hooks": [
                {"text": "这句开场金句应该继续显示在底部", "start_ms": 500, "end_ms": 3000},
            ]
        }

        spec = AUTO_SPEC.auto_plan_overlay_spec(
            handoff,
            effective_plan=plan,
            aspect="9:16",
            body_start_ms=8000,
            copy_sheet=copy_sheet,
        )

        self.assertFalse(any(str(event.get("event_id", "")).startswith("ov_open_caption_") for event in spec["events"]))
        self.assertFalse(any(event.get("section") == "opening" and event.get("suppress_ass") for event in spec["events"]))

        with tempfile.TemporaryDirectory(prefix="uniform-subtitle-opening-") as tmp:
            ass_path = Path(tmp) / "opening.ass"
            result = ASS_BUILDER.build_ass(
                ass_path,
                segments=handoff["segments"],
                duration_ms=12000,
                layout_mode="portrait_full",
                typography=plan["typography"],
            )
            self.assertEqual(result["caption_count"], 2)
            self.assertEqual(result["captions"][0]["raw_text"], handoff["segments"][0]["text"])
            self.assertEqual(result["caption_y"], 1620)
            dialogues = [line for line in ass_path.read_text(encoding="utf-8").splitlines() if line.startswith("Dialogue: 3,")]
            self.assertEqual(len(dialogues), 2)
            self.assertTrue(all(r"\pos(540,1620)" in line for line in dialogues))

    def test_legacy_opening_caption_events_drop_stale_suppression_and_render_cache(self) -> None:
        legacy_spec = {
            "events": [
                {"event_id": "ov_open_caption_01", "kind": "popIn"},
                {"event_id": "manual_title", "kind": "chapterCard"},
                {"event_id": "ov_hook_pop_01", "kind": "popIn"},
            ],
            "render_windows": [{"event_id": "ov_open_caption_01"}],
            "suppress_ranges": [{"start_ms": 500, "end_ms": 3000}],
        }

        cleaned = _strip_legacy_opening_captions(legacy_spec)

        self.assertEqual(
            [event["event_id"] for event in cleaned["events"]],
            ["manual_title", "ov_hook_pop_01"],
        )
        self.assertNotIn("render_windows", cleaned)
        self.assertNotIn("suppress_ranges", cleaned)
        self.assertEqual(len(legacy_spec["events"]), 3)

    def test_locked_ass_uses_one_size_bottom_baseline_and_color_only_highlights(self) -> None:
        text = "字幕全片统一字号并在单行放不下时优雅断成双行显示"
        with tempfile.TemporaryDirectory(prefix="uniform-subtitle-ass-") as tmp:
            ass_path = Path(tmp) / "locked.ass"
            result = ASS_BUILDER.build_ass(
                ass_path,
                segments=[{"id": "s1", "start_ms": 1000, "end_ms": 5000, "text": text}],
                duration_ms=6000,
                layout_mode="portrait_full",
                typography={
                    "uniform_subtitle_lock": True,
                    "subtitle_size_9_16": 62,
                    "subtitle_y_9_16": 1620,
                    "keyword_highlight_enabled": True,
                    "keyword_highlight_color": "#F5C451",
                },
                highlights=[{"segment_id": "s1", "terms": ["统一字号"]}],
            )

            content = ass_path.read_text(encoding="utf-8")
            cap_line = next(line for line in content.splitlines() if line.startswith("Style: Cap,"))
            self.assertEqual(int(cap_line.split(",")[2]), 62)
            self.assertEqual(int(cap_line.split(",")[-2]), 300)
            self.assertEqual(result["caption_font_size"], 62)
            self.assertEqual(result["caption_y"], 1620)
            self.assertEqual(result["captions"][0]["scale_pct"], 100)
            self.assertEqual(result["captions"][0]["line_count"], 2)
            self.assertIn(r"\c&H51C4F5&", content)

            dialogue = next(line for line in content.splitlines() if line.startswith("Dialogue: 3,"))
            self.assertIn(r"\pos(540,1620)", dialogue)
            self.assertNotIn(r"\fscx", dialogue)
            self.assertNotIn(r"\fscy", dialogue)

    def test_legacy_ass_scaling_remains_available_when_uniform_lock_is_disabled(self) -> None:
        with tempfile.TemporaryDirectory(prefix="legacy-subtitle-ass-") as tmp:
            ass_path = Path(tmp) / "legacy.ass"
            result = ASS_BUILDER.build_ass(
                ass_path,
                segments=[
                    {
                        "id": "long_token",
                        "start_ms": 1000,
                        "end_ms": 3000,
                        "text": "W" * 48,
                    },
                    {"id": "highlighted", "start_ms": 3500, "end_ms": 5000, "text": "高亮词语"},
                ],
                duration_ms=6000,
                layout_mode="portrait_full",
                typography={"subtitle_size_9_16": 88},
                highlights=[{"segment_id": "highlighted", "terms": ["高亮词语"]}],
                uniform_subtitle_lock=False,
            )

            content = ass_path.read_text(encoding="utf-8")
            self.assertLess(result["captions"][0]["scale_pct"], 100)
            self.assertIn(r"\fscx106\fscy106", content)

    def test_explicit_highlight_survives_uniform_long_cue_split(self) -> None:
        text = "这是一段用于验证超长字幕拆成前后两个时间片后仍保留显式高亮词颜色样式的回归测试内容"
        with tempfile.TemporaryDirectory(prefix="uniform-subtitle-split-highlight-") as tmp:
            ass_path = Path(tmp) / "split-highlight.ass"
            result = ASS_BUILDER.build_ass(
                ass_path,
                segments=[{"id": "split_source", "start_ms": 1000, "end_ms": 12000, "text": text}],
                duration_ms=13000,
                layout_mode="portrait_full",
                typography={
                    "uniform_subtitle_lock": True,
                    "subtitle_size_9_16": 62,
                    "subtitle_y_9_16": 1620,
                },
                highlights=[{"segment_id": "split_source", "terms": ["显式高亮词"]}],
            )

            content = ass_path.read_text(encoding="utf-8")
            self.assertGreaterEqual(result["caption_count"], 2)
            self.assertEqual(result["highlighted_caption_count"], 1)
            self.assertTrue(any("显式高亮词" in caption["highlights"] for caption in result["captions"]))
            self.assertIn(r"\c&H51C4F5&", content)

    def test_polisher_removes_accidental_overlap_and_preserves_legal_reduplication(self) -> None:
        source_text = "有一一部分人渐渐慢慢常常天天人人往往纷纷大大小小看看试试想想说说走走等等。"
        result = polish_subtitles(
            [{"id": "s1", "start_ms": 1000, "end_ms": 9000, "text": source_text}],
            max_chars_per_line=80,
            min_backchannel_ms=0,
        )

        output_text = "".join(segment["text"] for segment in result["polished_segments"])
        self.assertIn("有一部分人", output_text)
        self.assertNotIn("有一一部分人", output_text)
        for legal_reduplication in ("渐渐", "慢慢", "常常", "天天", "人人", "往往", "纷纷", "大大", "小小", "看看", "试试", "想想", "说说", "走走", "等等"):
            self.assertIn(legal_reduplication, output_text)

