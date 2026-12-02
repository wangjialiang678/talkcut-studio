"""Sprint 2 Codex R1 定向 P1 修复包 A 回归测试（防假绿：覆盖 P1-02/03/09/10/11/12 + #124 视觉与下划线 cut 修复）。"""

from __future__ import annotations

import json
import math
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from cutpoint_lab.polish.subtitle_polisher import (
    parse_srt,
    polish_subtitles,
    write_polished_srt,
)
from cutpoint_lab.studio.server import ForbiddenError, StudioApplication
from cutpoint_lab.studio.workspace import Project, Workspace

REPO_ROOT = Path(__file__).resolve().parents[1]
VISUAL_ASS_DIR = REPO_ROOT / "plugins" / "visual_ass"
BROLL_ENGINE_DIR = REPO_ROOT / "plugins" / "broll_engine"

for _p in (VISUAL_ASS_DIR, BROLL_ENGINE_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import ass_builder as ass_mod  # noqa: E402
import plate as plate_mod  # noqa: E402
import vlm_tagger as vlm_mod  # noqa: E402


class TestP1_02_SubtitlePolisherSafety(unittest.TestCase):
    """P1-02：禁止误删跨词同字（如各国国民）、禁止误删排比「这个」、禁止吞掉 500ms 语义确认句「好。」。"""

    def test_preserves_cross_word_adjacent_chars_and_parallel_demonstratives_and_hao(self) -> None:
        segments = [
            {"id": "s1", "start_ms": 0, "end_ms": 3000, "text": "各国国民都应保留国籍。"},
            {"id": "s2", "start_ms": 3000, "end_ms": 6000, "text": "这个项目、这个方向、这个岗位都需要审批。"},
            {"id": "s3", "start_ms": 6000, "end_ms": 6500, "text": "好。"},
            {"id": "s4", "start_ms": 7500, "end_ms": 8000, "text": "好的。"},
            {"id": "s5", "start_ms": 9000, "end_ms": 12000, "text": "中国国家博物馆工作作风非常严谨。"},
            {"id": "s6", "start_ms": 12000, "end_ms": 15000, "text": "我我从从从不后悔，这这就是事实。"},
        ]
        res = polish_subtitles(segments, max_chars_per_line=24, min_backchannel_ms=800)
        texts = [s["text"] for s in res["polished_segments"]]
        joined = "\n".join(texts)

        # 实词跨词同字 100% 保留
        self.assertIn("各国国民都应保留国籍。", joined)
        self.assertNotIn("各国民", joined)
        self.assertIn("中国国家博物馆工作作风非常严谨。", joined)

        # 排比「这个」100% 保留
        self.assertIn("这个项目、这个方向、这个岗位都需要审批。", joined)

        # 500ms 语义确认句「好。」「好的。」不被吞掉
        self.assertIn("好。", texts)
        self.assertIn("好的。", texts)

        # 明确口吃代词/3连口吃仍正常清理
        self.assertIn("我从不后悔，这就是事实。", joined)
        self.assertNotIn("我我", joined)
        self.assertNotIn("从从从", joined)
        self.assertNotIn("这这", joined)


class TestP1_03_WordSplitMonotonicAndNullSafety(unittest.TestCase):
    """P1-03：词级时间戳倒挂（996->900ms）、None 词时间崩溃与重叠 [0,1]ms 推过片尾修复。"""

    def test_tail_bunched_words_never_invert_and_survive_srt_write(self) -> None:
        text = "第一部分其实非常重要，第二部分同样非常关键，第三部分决定最终成败。"
        # 所有词级时间戳极端挤在片尾 [990, 1000]ms（修复前产出 996 -> 900ms 倒挂并被 SRT 静默丢段）
        words = [
            {"text": ch, "start_ms": 990 + (i % 10), "end_ms": 991 + (i % 10)}
            for i, ch in enumerate(text)
        ]
        seg = {
            "id": "seg_tail",
            "start_ms": 0,
            "end_ms": 1000,
            "text": text,
            "words": words,
        }
        res = polish_subtitles([seg], max_chars_per_line=12)
        out = res["polished_segments"]
        self.assertGreaterEqual(len(out), 2)

        prev_end = -1
        for item in out:
            self.assertGreater(item["end_ms"], item["start_ms"], f"发现倒挂或零时长子段: {item}")
            self.assertGreaterEqual(item["start_ms"], 0)
            self.assertLessEqual(item["end_ms"], 1000)
            self.assertGreaterEqual(item["start_ms"], prev_end)
            prev_end = item["end_ms"]

        with tempfile.TemporaryDirectory() as tmp:
            srt_path = write_polished_srt(out, Path(tmp) / "polished.srt")
            parsed = parse_srt(srt_path.read_text(encoding="utf-8"))
            self.assertEqual(len(parsed), len(out))

    def test_null_and_nan_word_timestamps_do_not_crash(self) -> None:
        seg = {
            "id": "seg_null_words",
            "start_ms": 0,
            "end_ms": 4000,
            "text": "这是一段带有空词级时间戳的测试字幕，用于验证不会因为空值崩溃。",
            "words": [
                {"text": "这是", "start_ms": None, "end_ms": None},
                {"text": "一段", "start_ms": 500, "end_ms": None},
                {"text": "测试", "start_ms": float("nan"), "end_ms": 1500},
                {"text": "字幕", "start_ms": 1500, "end_ms": 2000},
            ],
        }
        res = polish_subtitles([seg], max_chars_per_line=14)
        self.assertGreaterEqual(len(res["polished_segments"]), 1)
        for item in res["polished_segments"]:
            self.assertGreater(item["end_ms"], item["start_ms"])

    def test_overlapping_one_ms_cues_never_push_past_video_end(self) -> None:
        segs = [
            {"id": "a", "start_ms": 0, "end_ms": 1, "text": "第一句。"},
            {"id": "b", "start_ms": 0, "end_ms": 1, "text": "第二句。"},
            {"id": "c", "start_ms": 0, "end_ms": 1, "text": "第三句。"},
        ]
        res = polish_subtitles(segs, min_backchannel_ms=0)
        out = res["polished_segments"]
        self.assertGreaterEqual(len(out), 1)
        for item in out:
            self.assertGreater(item["end_ms"], item["start_ms"])
            self.assertLessEqual(item["end_ms"], 1)


class TestP1_12_VisualAssNoResurrectAndGuards(unittest.TestCase):
    """P1-12 + #124：旧 tokens 不复活口吃词、长拉丁原子不溢宽、双行高度守卫、防词中硬劈与章节条对比度。"""

    def test_stale_tokens_never_resurrect_deleted_stutters_in_split_or_suppress(self) -> None:
        measurer = ass_mod.TextMeasurer()
        polished_text = "其实我觉得这件事非常值得大家认真思考，因为背后逻辑已经完全变了。"
        stale_tokens = [
            {"text": "我我", "start_ms": 0, "end_ms": 300},
            {"text": "其实", "start_ms": 300, "end_ms": 600},
            {"text": "我觉得", "start_ms": 600, "end_ms": 1000},
            {"text": "这这", "start_ms": 1000, "end_ms": 1300},
            {"text": "件事非常值得大家认真思考，", "start_ms": 1300, "end_ms": 2500},
            {"text": "因为背后逻辑已经完全变了。", "start_ms": 2500, "end_ms": 4000},
        ]
        cue = {
            "id": "seg_01",
            "start_ms": 0,
            "end_ms": 4000,
            "text": polished_text,
            "tokens": stale_tokens,
        }
        warnings: list[str] = []
        split_cues = ass_mod.split_long_cue(cue, measurer, 74, 480, warnings)
        joined_split = "".join(c["text"] for c in split_cues)
        self.assertNotIn("我我", joined_split)
        self.assertNotIn("这这", joined_split)
        self.assertEqual(joined_split, polished_text)

        # apply_suppress_ranges 也不得用旧 tokens 复活口吃词
        surviving, _ = ass_mod.apply_suppress_ranges([cue], [(1800, 2200)])
        joined_sup = "".join(c["text"] for c in surviving)
        self.assertNotIn("我我", joined_sup)
        self.assertNotIn("这这", joined_sup)

    def test_ultra_long_latin_atom_scales_below_68_to_fit_safe_width(self) -> None:
        measurer = ass_mod.TextMeasurer()
        long_atom = "SupercalifragilisticexpialidociousFramework2026"
        font_size = 72
        max_w = 500
        split_idx, scale_pct = ass_mod.find_best_split(long_atom, measurer, font_size, max_w)
        self.assertIsNone(split_idx)
        self.assertLess(scale_pct, 68)
        scaled_w = measurer.measure(long_atom, font_size) * (scale_pct / 100.0)
        self.assertLessEqual(scaled_w, max_w)

    def test_double_line_height_guard_in_narrow_vertical_safe_area(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_ass = Path(tmp) / "narrow.ass"
            # 构造一条必然折为两行的字幕，以及一个只能勉强放单行但放不下双行的极窄垂直安全区 (y∈[0.45, 0.51] = 115px)
            seg = {
                "id": "s1",
                "start_ms": 0,
                "end_ms": 3000,
                "text": "这是一条必然折成两行的测试字幕内容",
            }
            # strict 策略下双行高度超限必须抛 SafeAreaViolationError
            with self.assertRaises(plate_mod.SafeAreaViolationError):
                ass_mod.build_ass(
                    segments=[seg],
                    chapters=[],
                    output_path=out_ass,
                    layout_mode="portrait_full",
                    safe_area_9_16={"x_min": 0.05, "x_max": 0.85, "y_min": 0.45, "y_max": 0.51},
                    safe_area_policy="strict",
                    font_sizes={"caption_size": 74},
                    uniform_subtitle_lock=False,
                )

            # clamp 策略下自动缩放到能安全落入垂直安全区
            res = ass_mod.build_ass(
                segments=[seg],
                chapters=[],
                output_path=out_ass,
                layout_mode="portrait_full",
                safe_area_9_16={"x_min": 0.05, "x_max": 0.85, "y_min": 0.45, "y_max": 0.51},
                safe_area_policy="clamp",
                font_sizes={"caption_size": 74},
                uniform_subtitle_lock=False,
            )
            self.assertTrue(res["safe_area_clamped"])

            # 正常 9:16 安全区的大字号（74px）绝不被过早截缩
            normal_res = ass_mod.build_ass(
                segments=[seg],
                chapters=[],
                output_path=Path(tmp) / "normal.ass",
                layout_mode="portrait_full",
                font_sizes={"caption_size": 74},
                uniform_subtitle_lock=False,
            )
            self.assertEqual(normal_res["caption_font_size"], 74)
            self.assertEqual(normal_res["captions"][0]["scale_pct"], 100)

    def test_no_mid_word_split_for_23nian_and_common_words_and_bright_nav(self) -> None:
        measurer = ass_mod.TextMeasurer()
        for sample, forbidden_split in [
            ("23年年初的时候我跟身边朋友聊过", ("23", "年")),
            ("其实国内的AI当时已经开始变化", ("其", "实")),
            ("那时候硅谷已经开始全面爆发了", ("已", "经")),
            ("很多学生去读技校反而就业更好", ("技", "校")),
        ]:
            idx, _ = ass_mod.find_best_split(sample, measurer, 74, 620)
            if idx is not None:
                left_end = sample[idx - 1]
                right_start = sample[idx]
                self.assertNotEqual(
                    (left_end, right_start),
                    forbidden_split,
                    f"不应在词中硬劈 {forbidden_split}: {sample[:idx]} | {sample[idx:]}",
                )

        # 验证章节条当前章显式 100% 不透明 (\1a&H00&)
        with tempfile.TemporaryDirectory() as tmp:
            out_ass = Path(tmp) / "nav.ass"
            ass_mod.build_ass(
                segments=[{"id": "s1", "start_ms": 0, "end_ms": 10000, "text": "测试字幕"}],
                chapters=[
                    {"short_title": "开场", "start_ms": 0, "end_ms": 5000},
                    {"short_title": "总结", "start_ms": 5000, "end_ms": 10000},
                ],
                output_path=out_ass,
                layout_mode="portrait_full",
            )
            content = out_ass.read_text(encoding="utf-8")
            self.assertIn("\\1a&H00&\\b1", content)


class TestP1_11_VlmTaggerStrictValidationAndIsolation(unittest.TestCase):
    """P1-11：空 {} / 缺字段 / NaN 禁止默认 3.775 与 vlm_verified=True，批处理单条异常隔离。"""

    def test_sanitize_quality_score_rejects_empty_missing_nan_and_non_bool(self) -> None:
        with self.assertRaises(ValueError):
            vlm_mod.sanitize_quality_score({})

        with self.assertRaises(ValueError):
            vlm_mod.sanitize_quality_score({"relevance": 4.5, "cleanliness": 4.5})

        with self.assertRaises(ValueError):
            vlm_mod.sanitize_quality_score(
                {
                    "relevance": float("nan"),
                    "cleanliness": 4.0,
                    "face_safety": 4.0,
                    "tone_harmony": 4.0,
                    "has_watermark_or_text": False,
                    "has_frontal_face": False,
                }
            )

        with self.assertRaises(ValueError):
            vlm_mod.sanitize_quality_score(
                {
                    "relevance": 4.0,
                    "cleanliness": 4.0,
                    "face_safety": 4.0,
                    "tone_harmony": 4.0,
                    "has_watermark_or_text": "false",
                    "has_frontal_face": False,
                }
            )

    def test_client_handles_empty_choices_and_timeout_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "thumb.jpg"
            img.write_bytes(b"\xff\xd8\xffDEMO")

            client_empty = vlm_mod.DualModeVlmClient(
                mode="cloud",
                api_key="sk-test",
                http_post=lambda *_args: (200, {"choices": []}),
            )
            with self.assertRaises(RuntimeError):
                client_empty.score_candidate_thumbnail(img, spoken_text="测试", trigger_word="测试")

            def _raise_timeout(*_args: Any) -> tuple[int, dict[str, Any]]:
                raise TimeoutError("timed out")

            client_timeout = vlm_mod.DualModeVlmClient(
                mode="cloud",
                api_key="sk-test",
                http_post=_raise_timeout,
            )
            with self.assertRaises(RuntimeError):
                client_timeout.score_candidate_thumbnail(img, spoken_text="测试", trigger_word="测试")

    def test_batch_review_isolates_bad_responses_and_exceptions(self) -> None:
        cands = [
            {"candidate_id": "c_empty"},
            {"candidate_id": "c_crash"},
            {"candidate_id": "c_good"},
        ]

        def _scorer(c: dict[str, Any]) -> dict[str, Any]:
            cid = c["candidate_id"]
            if cid == "c_empty":
                return {}
            if cid == "c_crash":
                raise RuntimeError("simulated network blip")
            return {
                "relevance": 4.6,
                "cleanliness": 4.8,
                "face_safety": 5.0,
                "tone_harmony": 4.5,
                "has_watermark_or_text": False,
                "has_frontal_face": False,
                "brief_reason_zh": "画质清晰",
            }

        kept, rejected = vlm_mod.review_and_filter_candidates(
            cands,
            spoken_text="科技城市夜景",
            trigger_word="城市夜景",
            scorer_fn=_scorer,
        )
        self.assertEqual(rejected, [])
        by_id = {c["candidate_id"]: c for c in kept}
        # 好候选通过并排在最前面
        self.assertEqual(kept[0]["candidate_id"], "c_good")
        self.assertTrue(by_id["c_good"]["vlm_verified"])
        # 空 {} 和异常候选均被隔离降级为未验证，绝不补成 3.775
        self.assertFalse(by_id["c_empty"]["vlm_verified"])
        self.assertEqual(by_id["c_empty"]["vlm_scores"]["total"], 0.0)
        self.assertFalse(by_id["c_crash"]["vlm_verified"])
        self.assertIn("RuntimeError", by_id["c_crash"]["vlm_error"])


class TestP1_09_10_StudioSymlinkMulticamAndUnderscoreCuts(unittest.TestCase):
    """P1-09 + P1-10 + #124：符号链接越界拦截、无 transcript.json 多机位兼容、风格默认一致、下划线 cut 名。"""

    def test_symlink_escape_rejected_in_workspace_and_diff_api(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws_root = base / "workspace"
            ws_root.mkdir()
            outside = base / "outside_secret"
            outside.mkdir()
            (outside / "handoff.json").write_text(
                json.dumps({"segments": [{"id": "s1", "start_ms": 0, "end_ms": 1000, "text": "机密"}]}),
                encoding="utf-8",
            )
            (outside / "subtitle_polish_diff.json").write_text(
                json.dumps({"schema": "talkcut.subtitle_polish/v1", "diffs": [{"before": "secret"}], "stats": {}}),
                encoding="utf-8",
            )

            # 1) 项目目录本身是越界符号链接
            os.symlink(outside, ws_root / "escaped_proj")
            ws = Workspace(ws_root)
            self.assertEqual(ws.list_projects(include_fallback=True), [])
            self.assertIsNone(ws.get("escaped_proj", allow_fallback=True))

            # 2) 合法项目内的 polish 目录是越界符号链接 -> diff API 必须抛 ForbiddenError (403)
            legit = ws_root / "legit_proj"
            cut_dir = legit / "cuts" / "default"
            cut_dir.mkdir(parents=True)
            (cut_dir / "handoff.json").write_text(
                json.dumps({"segments": [{"id": "s1", "start_ms": 0, "end_ms": 1000, "text": "正常字幕"}]}),
                encoding="utf-8",
            )
            os.symlink(outside, cut_dir / "polish")

            app = StudioApplication(ws)
            proj = ws.get("legit_proj", allow_fallback=True)
            self.assertIsNotNone(proj)
            assert proj is not None
            with self.assertRaises(ForbiddenError):
                app.get_subtitle_polish_diff(proj, cut="default")

    def test_sync_only_project_not_transcript_ready_and_handoff_only_save_plan_no_500(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws_root = Path(tmp) / "workspace"
            ws_root.mkdir()

            # 1) 仅有 multicam_sync.json 的项目不得标为 transcript_ready
            sync_only = ws_root / "sync_only_proj"
            sync_only.mkdir()
            (sync_only / "multicam_sync.json").write_text(
                json.dumps({"project_id": "sync_only_proj", "angles": []}),
                encoding="utf-8",
            )
            ws = Workspace(ws_root)
            proj_sync = ws.get("sync_only_proj", allow_fallback=True)
            self.assertIsNotNone(proj_sync)
            assert proj_sync is not None
            self.assertFalse(proj_sync.transcript_ready())

            # 2) 无 transcript.json 但有 cuts/signature_16_9/handoff.json 的多机位项目：
            #    支持下划线 cut、transcript_ready=True、save_plan 不 500、diff API 返回 200 结构
            mc_proj_dir = ws_root / "dashu_mc"
            cut_dir = mc_proj_dir / "cuts" / "signature_16_9"
            (cut_dir / "polish").mkdir(parents=True)
            (cut_dir / "handoff.json").write_text(
                json.dumps(
                    {
                        "project_id": "dashu_mc",
                        "x_multicam": {"enabled": True},
                        "edited": {"duration_ms": 5000},
                        "segments": [
                            {
                                "id": "seg_0001",
                                "start_ms": 0,
                                "end_ms": 2500,
                                "text": "第一句多机位口播。",
                                "words": [
                                    {"text": "第一句", "start_ms": 0, "end_ms": 1200},
                                    {"text": "多机位口播。", "start_ms": 1200, "end_ms": 2500},
                                ],
                            },
                            {
                                "id": "seg_0002",
                                "start_ms": 2500,
                                "end_ms": 5000,
                                "text": "第二句多机位口播。",
                                "words": [
                                    {"text": "第二句", "start_ms": 2500, "end_ms": 3700},
                                    {"text": "多机位口播。", "start_ms": 3700, "end_ms": 5000},
                                ],
                            },
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            (cut_dir / "polish" / "subtitle_polish_diff.json").write_text(
                json.dumps({"schema": "talkcut.subtitle_polish/v1", "diffs": [], "stats": {"total_in": 2, "total_out": 2}}),
                encoding="utf-8",
            )

            app = StudioApplication(ws)
            proj = ws.get("dashu_mc", allow_fallback=True)
            self.assertIsNotNone(proj)
            assert proj is not None
            self.assertTrue(proj.transcript_ready())

            # 下划线 cut 名可见且 diff API 正常返回
            cut_names = [c["name"] for c in proj.list_cuts()]
            self.assertIn("signature_16_9", cut_names)
            diff_resp = app.get_subtitle_polish_diff(proj, cut="signature_16_9")
            self.assertTrue(diff_resp["ok"])
            self.assertTrue(diff_resp["exists"])

            # 无 transcript.json 时 save_plan 不抛 FileNotFoundError (500)
            plan_res = app.save_plan(
                proj,
                {
                    "strategy": "token_padding",
                    "rows": [
                        {"id": "seg_0001", "checked": True},
                        {"id": "seg_0002", "checked": True},
                    ],
                },
                cut="signature_16_9",
            )
            self.assertIn("plan", plan_res)

            # GET 默认风格为 signature-interview-v1，且首次 start_polish_run init_project 透传一致默认风格
            style_state = app.get_polish_style_state(proj, cut="signature_16_9")
            self.assertEqual(style_state["pack_id"], "signature-interview-v1")
            self.assertEqual(style_state["scene"], "multi-person-interview")

            captured_init_kwargs: dict[str, Any] = {}

            def _fake_init_project(self_orch: Any, input_path: Any, **kwargs: Any) -> dict[str, Any]:
                captured_init_kwargs.update(kwargs)
                return {
                    "copy_sheet_path": str(cut_dir / "polish" / "画面文字编订.md"),
                    "camera_plan_path": None,
                    "framing_recommendation": {},
                }

            with mock.patch("cutpoint_lab.studio.server.PolishOrchestrator.init_project", new=_fake_init_project):
                app.start_polish_handoff(
                    proj,
                    {"stop_at": "copy_gate", "aspect": "16:9", "force_init": True},
                    cut="signature_16_9",
                )

            self.assertEqual(captured_init_kwargs.get("style"), "signature-interview-v1")
            self.assertEqual(captured_init_kwargs.get("scene"), "multi-person-interview")


if __name__ == "__main__":
    unittest.main()
