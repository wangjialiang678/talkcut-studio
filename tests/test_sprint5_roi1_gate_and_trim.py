"""Sprint 5 Wave 1 ROI #1 回归测试：测试门禁修复 (A10) + 微切默认保护策略 (A1 & A4)。"""

from __future__ import annotations

import array
import ast
import math
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from typing import Any

from cutpoint_lab.contracts import SCHEMA_HANDOFF, canonical_sha256
from cutpoint_lab.multicam.filler_trim import (
    TimelineRemapper,
    WaveRmsSampler,
    build_shared_frame_cut_schedule,
    plan_filler_trims,
    remap_handoff,
)
from cutpoint_lab.studio.filler_detect import DEFAULT_MIN_AUDIO_CUT_MS, detect, detect_detailed

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_tokens_170ms(*texts: str, gap_ms: int = 20) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    cur = 0
    for text in texts:
        out.append({"text": text, "start_ms": cur, "end_ms": cur + 170})
        cur += 170 + gap_ms
    return out


def _write_test_wav(
    wav_path: Path,
    *,
    duration_ms: int = 3200,
    speech_bands: list[tuple[int, int, float]] | None = None,
    sample_rate: int = 16000,
) -> Path:
    n_samples = int(round(duration_ms * sample_rate / 1000.0))
    samples = array.array("h", [0] * n_samples)
    # 低底噪
    for i in range(n_samples):
        samples[i] = int(round(32767.0 * 0.002 * math.sin(2.0 * math.pi * 120.0 * i / sample_rate)))
    for s_ms, e_ms, amp in (speech_bands or []):
        s_i = max(0, int(round(s_ms * sample_rate / 1000.0)))
        e_i = min(n_samples, int(round(e_ms * sample_rate / 1000.0)))
        for i in range(s_i, e_i):
            val = samples[i] + int(round(32767.0 * amp * math.sin(2.0 * math.pi * 440.0 * i / sample_rate)))
            samples[i] = max(-32767, min(32767, val))
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        if struct.pack("=h", 1) != struct.pack("<h", 1):
            samples.byteswap()
        wf.writeframes(samples.tobytes())
    return wav_path


def _minimal_handoff(segments: list[dict[str, Any]], duration_ms: int, video_path: Path) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema_version": SCHEMA_HANDOFF,
        "created_at": "2026-12-01T10:00:00+08:00",
        "updated_at": "2026-12-01T10:00:00+08:00",
        "producer": {"tool": "cutpoint_lab", "version": "0.1.0", "command": "test"},
        "mode": "from_talkcut",
        "project_id": "s5_roi1_test",
        "cut_name": "default",
        "brand_id": None,
        "source": {"path": str(video_path), "duration_ms": duration_ms, "width": 320, "height": 180, "fps": 25.0},
        "edited": {
            "video_rel_path": video_path.name,
            "srt_rel_path": "edited.srt",
            "sha256": "a" * 64,
            "srt_sha256": "b" * 64,
            "duration_ms": duration_ms,
            "width": 320,
            "height": 180,
            "fps": 25.0,
        },
        "pacing": {"speed": 1.0, "pitch_preserved": True, "final_duration_ms": duration_ms},
        "chapters": [],
        "segments": segments,
        "cuts_ms": [],
        "cuts": [],
        "qc": {
            "machine_qc": {"status": "pass"},
            "semantic_review": {"status": "pending"},
            "copy_confirmation": {"status": "pending"},
            "human_review": {"status": "pending"},
        },
        "fingerprints": {
            "source_sha256": "a" * 64,
            "edited_video_sha256": "a" * 64,
            "transcript_sha256": canonical_sha256({"segments": segments}),
            "handoff_content_sha256": "c" * 64,
        },
    }
    return payload


class TestA10TestGateRestoration(unittest.TestCase):
    """A10：验证 Sprint 3 视觉用例纯 unittest 收集、--fast 补齐 AST 门禁、零收集强制非零失败。"""

    def test_sprint3_visual_alignment_is_pure_unittest_and_collects_all_9_tests(self) -> None:
        target_file = REPO_ROOT / "tests" / "test_sprint3_visual_alignment.py"
        tree = ast.parse(target_file.read_text(encoding="utf-8"), filename=str(target_file))
        imported_roots: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported_roots.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_roots.add(node.module.split(".")[0])
        self.assertNotIn("pytest", imported_roots, "test_sprint3_visual_alignment.py 不得依赖 pytest")

        suite = unittest.defaultTestLoader.loadTestsFromName("tests.test_sprint3_visual_alignment")
        self.assertEqual(suite.countTestCases(), 9, "unittest 必须真实收集全部 9 条 Sprint 3 视觉回归用例")

    def test_run_tests_fast_includes_all_ast_gates_and_excludes_slow_sprint4_files(self) -> None:
        import importlib.util

        spec = importlib.util.spec_from_file_location("run_tests_mod", REPO_ROOT / "scripts" / "run_tests.py")
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        selected, skipped = mod._discover_test_files(REPO_ROOT / "tests", fast=True)
        selected_names = {p.name for p in selected}
        skipped_names = {p.name for p in skipped}

        # 主 Layer 1 AST 门禁必在 --fast 中
        self.assertIn("test_layer_isolation.py", selected_names)
        # 含 FFmpeg/Chrome 慢测的 Sprint 4 文件应在跳过列表
        self.assertIn("test_sprint4_audio_filler.py", skipped_names)
        self.assertIn("test_sprint4_emphasis_and_lt.py", skipped_names)
        # 补充 AST 门禁与核心纯逻辑单测精准挂入 FAST_EXTRA_TARGETS
        extra = set(mod.FAST_EXTRA_TARGETS)
        self.assertIn("tests.test_cli_flow.CliSourceGuardTests", extra)
        self.assertIn("tests.test_sprint2_subtitle_visual.SubtitlePolisherTests", extra)

    def test_run_tests_zero_collection_fails_with_nonzero_exit_in_all_modes(self) -> None:
        runner = str(REPO_ROOT / "scripts" / "run_tests.py")
        env = os.environ.copy()
        env["PYTHONPATH"] = str(REPO_ROOT / "src")
        bogus_filter = "__nonexistent_sprint5_zero_collection_guard_xyz__"

        for label, extra_flags in (
            ("default", ["-k", bogus_filter]),
            ("fast-single", ["--fast", "-j", "1", "-k", bogus_filter]),
            ("fast-parallel", ["--fast", "-j", "2", "-k", bogus_filter]),
        ):
            with self.subTest(mode=label):
                proc = subprocess.run(
                    [sys.executable, runner, *extra_flags],
                    cwd=REPO_ROOT,
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=60,
                )
                self.assertNotEqual(proc.returncode, 0, f"{label} 模式零收集时必须返回非零退出码")
                self.assertIn("Ran 0 tests", proc.stderr, f"{label} 模式应明确打印零收集报错：{proc.stderr}")


class TestA1MicroCutProtectionPolicy(unittest.TestCase):
    """A1：收紧微切误删合法词与数字 + Studio 安全门槛透传与前端守卫。"""

    def test_chinese_numerals_ordinals_and_dates_never_safe_audio_cut(self) -> None:
        # Codex 终审原反例：二｜二｜三｜号（各 170ms）绝不返回 safe_audio_cut=True
        toks = _make_tokens_170ms("二", "二", "三", "号")
        detailed = detect_detailed(toks)
        self.assertFalse(any(h["safe_audio_cut"] for h in detailed), f"误切中文报号：{detailed}")
        self.assertEqual(detailed, [])
        self.assertEqual(detect(toks), [])

        # 更多中文数字/序数/日期编号保护样例
        protected_cases = [
            ["幺", "幺", "零", "报警"],
            ["三", "三", "号", "楼"],
            ["十", "点", "十", "点", "见"],
            ["二", "二号", "入口"],
            ["第二", "第二", "次"],
            ["零", "零", "七", "电影"],
            ["五", "月", "五", "月", "份"],
        ]
        for words in protected_cases:
            with self.subTest(words=words):
                hits = detect_detailed(_make_tokens_170ms(*words))
                self.assertFalse(any(h["safe_audio_cut"] for h in hits), f"误切数字/日期 {words}: {hits}")

    def test_conditional_dehua_protects_literal_speech_and_downgrades_low_confidence(self) -> None:
        # Codex 终审原反例：小王｜的话｜很有道理（各 170ms）绝不返回 safe_audio_cut=True
        toks = _make_tokens_170ms("小王", "的话", "很有道理")
        detailed = detect_detailed(toks)
        self.assertFalse(any(h["safe_audio_cut"] for h in detailed), f"误切实义'的话'：{detailed}")
        self.assertEqual(detailed, [])
        self.assertEqual(detect(toks), [])

        # 更多实义“某人的话”结构保护
        for words in (
            ["张总", "的话", "很深刻"],
            ["老李", "的话", "没错"],
            ["王佳梁", "的话", "值得听"],
            ["某人", "的话", "很有道理"],
        ):
            with self.subTest(words=words):
                hits = detect_detailed(_make_tokens_170ms(*words))
                self.assertFalse(any(h["safe_audio_cut"] for h in hits), f"误切实义结构 {words}: {hits}")

        # 缺显式条件边界/标点的低置信「的话」：仅进 text_only / 人工审阅，严禁 safe_audio_cut=True
        ambiguous = _make_tokens_170ms("这个方案", "的话", "不错")
        amb_hits = detect_detailed(ambiguous)
        self.assertTrue(amb_hits)
        self.assertFalse(amb_hits[0]["safe_audio_cut"])
        self.assertEqual(amb_hits[0]["cut_mode"], "text_only")
        self.assertTrue(amb_hits[0]["low_confidence"])
        # 兼容接口默认也不得把低置信项塞进删词建议
        self.assertEqual(detect(ambiguous), [])

        # 明确条件边界（带逗号+条件后件）仍正常允许 safe_audio_cut=True
        clear_cond = _make_tokens_170ms("来", "思考", "的话，", "其实")
        cond_hits = detect_detailed(clear_cond)
        self.assertTrue(any(h["text"] == "的话，" and h["safe_audio_cut"] for h in cond_hits))

    def test_intentional_emphatic_and_polite_repeats_never_safe_audio_cut(self) -> None:
        # Codex Round 1 终审原反例：谢谢！｜谢谢！｜大家辛苦了（每词 170ms、间隔 40ms）绝不返回 safe_audio_cut=True
        codex_toks = _make_tokens_170ms("谢谢！", "谢谢！", "大家辛苦了", gap_ms=40)
        codex_detailed = detect_detailed(codex_toks)
        self.assertFalse(
            any(h["safe_audio_cut"] for h in codex_detailed),
            f"有意强调重复「谢谢！｜谢谢！」被误标 safe_audio_cut=True：{codex_detailed}",
        )
        self.assertEqual(detect(codex_toks), [])
        self.assertFalse(any(h["safe_audio_cut"] for h in detect(codex_toks, include_safety=True)))

        # 端到端规划层确认返回 0 刀音频切口
        handoff = _minimal_handoff(
            [
                {
                    "id": "seg_0000",
                    "start_ms": 0,
                    "end_ms": 590,
                    "text": "谢谢！谢谢！大家辛苦了",
                    "tokens": codex_toks,
                }
            ],
            duration_ms=1000,
            video_path=Path("edited.mp4"),
        )
        plan = plan_filler_trims(handoff, total_duration_ms=1000)
        self.assertEqual(plan["audio_cut_count"], 0)
        self.assertEqual(plan["cuts"], [])
        self.assertEqual(plan["segment_token_actions"]["seg_0000"]["audio_cut_indices"], [])

        # 更多携带句末/感叹/疑问标点的独立呼语与礼貌/强调高频表达重复保护
        emphatic_cases = [
            ["谢谢", "！", "谢谢", "！", "大家辛苦了"],
            ["感谢！", "感谢！", "各位的支持"],
            ["辛苦了！", "辛苦了！", "早点休息"],
            ["太好了！", "太好了！", "终于成了"],
            ["非常", "非常", "感谢各位"],
            ["真的？", "真的？", "不敢相信"],
            ["一定", "一定", "要记住"],
            ["加油！", "加油！", "我们能赢"],
            ["欢迎！", "欢迎！", "请进"],
            ["抱歉！", "抱歉！", "来晚了"],
            ["对不起！", "对不起！", "是我的错"],
            ["再见！", "再见！", "一路顺风"],
            ["没错！", "没错！", "就是这样"],
            ["是的！", "是的！", "完全同意"],
            ["当然！", "当然！", "没问题"],
            ["好的！", "好的！", "收到"],
            ["可以！", "可以！", "马上安排"],
            ["拜拜！", "拜拜！", "下次见"],
            ["你好！", "你好！", "请问找谁"],
            ["大家好！", "大家好！", "欢迎来到直播间"],
            ["冲啊！", "冲啊！", "别停下来"],
            ["重要。", "重要。", "这件事说三遍"],
            ["对！", "对！", "就是这个道理"],
        ]
        for words in emphatic_cases:
            with self.subTest(words=words):
                hits = detect_detailed(_make_tokens_170ms(*words, gap_ms=40))
                self.assertFalse(
                    any(h["safe_audio_cut"] for h in hits),
                    f"有意强调/礼貌重复 {words} 绝不得返回 safe_audio_cut=True：{hits}",
                )

        # 确认真实口吃（无强句末标点且非礼貌强调词）仍正常被检出
        for stutter_words, expected_text in (
            (["大家", "只是", "只是", "想着"], "只是"),
            (["我", "觉得", "，", "我", "觉得", "可以"], "我觉得，"),
            (["啊，", "对", "对。"], "对"),
        ):
            with self.subTest(stutter=stutter_words):
                hits = detect_detailed(_make_tokens_170ms(*stutter_words, gap_ms=40))
                self.assertTrue(
                    any(h["category"] == "repeat_stutter" and h["text"] == expected_text and h["safe_audio_cut"] for h in hits),
                    f"真实口吃 {stutter_words} 应仍被检出：{hits}",
                )

    def test_studio_safety_metadata_and_trim_js_threshold_guard(self) -> None:
        toks = [
            {"text": "但是", "start_ms": 0, "end_ms": 300},
            {"text": "呃", "start_ms": 320, "end_ms": 410},    # 90ms < 140ms -> text_only
            {"text": "核心", "start_ms": 430, "end_ms": 800},
            {"text": "呃", "start_ms": 820, "end_ms": 1020},   # 200ms >= 140ms -> audio_and_text
            {"text": "观点", "start_ms": 1040, "end_ms": 1400},
        ]
        safe_view = detect(toks, include_safety=True)
        self.assertEqual(len(safe_view), 2)
        self.assertFalse(safe_view[0]["safe_audio_cut"])
        self.assertEqual(safe_view[0]["cut_mode"], "text_only")
        self.assertEqual(safe_view[0]["min_audio_cut_ms"], DEFAULT_MIN_AUDIO_CUT_MS)
        self.assertTrue(safe_view[1]["safe_audio_cut"])
        self.assertEqual(safe_view[1]["cut_mode"], "audio_and_text")

        trim_js_path = REPO_ROOT / "src" / "cutpoint_lab" / "studio" / "static" / "trim.js"
        trim_src = trim_js_path.read_text(encoding="utf-8")
        self.assertIn("const MIN_AUDIO_CUT_MS = 140;", trim_src)
        self.assertIn("export function isSafeAudioCutSuggestion(", trim_src)
        self.assertIn("if (!isSafeAudioCutSuggestion(row, span, minAudioCutMs)) continue;", trim_src)

        node_bin = shutil.which("node")
        if node_bin:
            # 语法检查
            chk = subprocess.run([node_bin, "--check", str(trim_js_path)], capture_output=True, text=True)
            self.assertEqual(chk.returncode, 0, f"trim.js 语法错误: {chk.stderr}")

            # 抽取 isSafeAudioCutSuggestion 的纯逻辑验证：90ms、text_only、safe_audio_cut=false、is_subtoken 均被拦截，200ms 放行
            js_test = r"""
            const fs = require("fs");
            const src = fs.readFileSync(process.argv[1], "utf8");
            const fnMatch = src.match(/function suggestedSpanDurationMs[\s\S]*?^export function isSafeAudioCutSuggestion[\s\S]*?^\}/m);
            if (!fnMatch) { console.error("missing helper"); process.exit(2); }
            const code = "const MIN_AUDIO_CUT_MS = 140;\n" + fnMatch[0].replace(/^export /gm, "") + "\nmodule.exports = { isSafeAudioCutSuggestion };";
            const mod = { exports: {} };
            new Function("module", "exports", code)(mod, mod.exports);
            const { isSafeAudioCutSuggestion } = mod.exports;
            const row = {
              tokens: [
                { text: "但是", start_ms: 0, end_ms: 300 },
                { text: "呃", start_ms: 320, end_ms: 410 },
                { text: "核心", start_ms: 430, end_ms: 800 },
                { text: "呃", start_ms: 820, end_ms: 1020 },
                { text: "观点", start_ms: 1040, end_ms: 1400 },
              ],
            };
            const results = {
              short_90ms: isSafeAudioCutSuggestion(row, { start_token: 1, end_token: 1, kind: "filler", text: "呃" }),
              valid_200ms: isSafeAudioCutSuggestion(row, { start_token: 3, end_token: 3, kind: "filler", text: "呃" }),
              text_only_200ms: isSafeAudioCutSuggestion(row, { start_token: 3, end_token: 3, cut_mode: "text_only" }),
              unsafe_flag_200ms: isSafeAudioCutSuggestion(row, { start_token: 3, end_token: 3, safe_audio_cut: false }),
              subtoken_200ms: isSafeAudioCutSuggestion(row, { start_token: 3, end_token: 3, is_subtoken: true }),
            };
            console.log(JSON.stringify(results));
            """
            run_js = subprocess.run([node_bin, "-e", js_test, str(trim_js_path)], capture_output=True, text=True)
            self.assertEqual(run_js.returncode, 0, f"node 校验失败: {run_js.stderr}")
            import json

            res = json.loads(run_js.stdout.strip())
            self.assertFalse(res["short_90ms"])
            self.assertTrue(res["valid_200ms"])
            self.assertFalse(res["text_only_200ms"])
            self.assertFalse(res["unsafe_flag_200ms"])
            self.assertFalse(res["subtoken_200ms"])


class TestA4RmsProtectionWindowAndDeferredRegistration(unittest.TestCase):
    """A4：RMS 保护窗无解时安全弃切保留原音，且词级字幕删除动作延后至最终音频切口确认后登记。"""

    def test_snap_to_valley_returns_none_when_protection_window_inverted(self) -> None:
        with tempfile.TemporaryDirectory(prefix="talkcut_s5_a4_snap_") as tmp:
            wav = _write_test_wav(Path(tmp) / "test.wav", duration_ms=2000, speech_bands=[(900, 1060, 0.4)])
            sampler = WaveRmsSampler(wav)
            # 模拟保留词 [900, 1060] 与候选 [1000, 1140]：start_lo=1036 > start_hi=1035
            res = sampler.snap_to_valley(1000, lo_ms=1036, hi_ms=1035, search_window_ms=45, step_ms=5)
            self.assertIsNone(res, "保护窗无合法解时严禁退回 target_ms=1000 切入保留词")

    def test_unsolvable_rms_window_aborts_cut_and_preserves_audio_and_subtitle(self) -> None:
        with tempfile.TemporaryDirectory(prefix="talkcut_s5_a4_abort_") as tmp:
            root = Path(tmp)
            wav = _write_test_wav(
                root / "overlap.wav",
                duration_ms=2000,
                speech_bands=[(900, 1060, 0.45), (1000, 1140, 0.35), (1200, 1800, 0.45)],
            )
            sampler = WaveRmsSampler(wav)
            # Codex 终审原反例：保留词 [900, 1060] 与候选 [1000, 1140] 重叠致 start_lo=1036 > start_hi=1035
            segments = [
                {
                    "id": "seg_0000",
                    "start_ms": 900,
                    "end_ms": 1800,
                    "text": "大家呃都知道",
                    "tokens": [
                        {"text": "大家", "start_ms": 900, "end_ms": 1060},
                        {"text": "呃", "start_ms": 1000, "end_ms": 1140},
                        {"text": "都知道", "start_ms": 1200, "end_ms": 1800},
                    ],
                }
            ]
            handoff = _minimal_handoff(segments, duration_ms=2000, video_path=root / "edited.mp4")

            plan = plan_filler_trims(handoff, wav_sampler=sampler, total_duration_ms=2000)
            self.assertEqual(plan["audio_cut_count"], 0, f"保护窗无解必须安全弃切：{plan['cuts']}")
            self.assertEqual(plan["cuts"], [])
            self.assertEqual(plan["keep_intervals"], [[0, 2000]])
            self.assertEqual(plan["segment_token_actions"]["seg_0000"]["audio_cut_indices"], [])
            self.assertTrue(
                any(
                    s.get("cut_mode") == "aborted_audio_cut"
                    and s.get("audio_skip_reason") == "rms_left_protection_window_unsolvable"
                    for s in plan["skipped_audio_cuts"]
                ),
                f"应记录弃切原因：{plan['skipped_audio_cuts']}",
            )

    def test_aborted_cut_subtitle_preserved_when_sibling_cut_succeeds(self) -> None:
        with tempfile.TemporaryDirectory(prefix="talkcut_s5_a4_sibling_") as tmp:
            root = Path(tmp)
            wav = _write_test_wav(
                root / "sibling.wav",
                duration_ms=3200,
                speech_bands=[
                    (900, 1060, 0.45),
                    (1000, 1140, 0.35),
                    (1300, 1850, 0.45),
                    (2000, 2300, 0.40),
                    (2450, 2900, 0.45),
                ],
            )
            sampler = WaveRmsSampler(wav)
            segments = [
                {
                    "id": "seg_0000",
                    "start_ms": 900,
                    "end_ms": 2900,
                    "text": "大家呃都知道就是说很重要。",
                    "tokens": [
                        {"text": "大家", "start_ms": 900, "end_ms": 1060},      # 0: 保留词
                        {"text": "呃", "start_ms": 1000, "end_ms": 1140},       # 1: 保护窗无解 -> 弃切！
                        {"text": "都知道", "start_ms": 1300, "end_ms": 1850},   # 2: 保留词
                        {"text": "就是说", "start_ms": 2000, "end_ms": 2300},   # 3: 干净可切 -> 确认切除！
                        {"text": "很重要。", "start_ms": 2450, "end_ms": 2900}, # 4: 保留词
                    ],
                }
            ]
            dummy_video = root / "edited.mp4"
            dummy_video.write_bytes(b"00")
            handoff = _minimal_handoff(segments, duration_ms=3200, video_path=dummy_video)

            plan = plan_filler_trims(handoff, wav_sampler=sampler, total_duration_ms=3200)
            self.assertEqual(plan["audio_cut_count"], 1)
            self.assertEqual(plan["cuts"][0]["text"], "就是说")
            # 关键不变量：只有确认切除的 token 3 登记在 audio_cut_indices，弃切的 token 1 绝不登记！
            self.assertEqual(plan["segment_token_actions"]["seg_0000"]["audio_cut_indices"], [3])

            remapper = TimelineRemapper([(int(s), int(e)) for s, e in plan["keep_intervals"]])
            remapped = remap_handoff(
                handoff,
                remapper,
                segment_token_actions=plan["segment_token_actions"],
                new_video_path=dummy_video,
                new_srt_path=None,
                handoff_dir=root,
            )
            remapped_text = remapped["segments"][0]["text"]
            self.assertNotIn("就是说", remapped_text)
            self.assertIn("大家", remapped_text)
            self.assertIn("呃", remapped_text, "音频切口已放弃的词必须保留在字幕中，杜绝音字错位")
            self.assertIn("都知道", remapped_text)
            self.assertIn("很重要", remapped_text)

    def test_snapped_cut_below_40ms_is_aborted_without_raw_fallback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="talkcut_s5_a4_short_") as tmp:
            root = Path(tmp)
            wav = _write_test_wav(
                root / "short_win.wav",
                duration_ms=2000,
                speech_bands=[(800, 960, 0.45), (920, 1060, 0.35), (960, 1100, 0.45)],
            )
            sampler = WaveRmsSampler(wav)
            # prev_kept=[800,960] -> prev_core_end=936；candidate=[920,1060] -> start_hi=955；
            # next_kept=[960,1100] -> next_core_start=981 -> end_hi=981 < end_lo=1025（且即使到边界也不足 40ms），必须弃切且不退回原始切口
            segments = [
                {
                    "id": "seg_0000",
                    "start_ms": 800,
                    "end_ms": 1100,
                    "text": "其实呃可以",
                    "tokens": [
                        {"text": "其实", "start_ms": 800, "end_ms": 960},
                        {"text": "呃", "start_ms": 920, "end_ms": 1060},
                        {"text": "可以", "start_ms": 960, "end_ms": 1100},
                    ],
                }
            ]
            handoff = _minimal_handoff(segments, duration_ms=2000, video_path=root / "edited.mp4")
            plan = plan_filler_trims(handoff, wav_sampler=sampler, total_duration_ms=2000)
            self.assertEqual(plan["audio_cut_count"], 0)
            self.assertEqual(plan["segment_token_actions"]["seg_0000"]["audio_cut_indices"], [])

    def test_frame_quantization_rounds_outward_zero_intrusion_codex_counterexample(self) -> None:
        # Codex Round 1 原反例：25fps、保留词 [0,1010] 与 [1150,2000]、切口 [1010,1150]
        # 旧实现用 round 把保留边界量化成 1000ms 与 1160ms，两侧各侵入保留词 10ms；
        # 修复后严格向外取整（左 ceil -> 1040ms，右 floor -> 1120ms），两侧侵入均为 0ms！
        sched = build_shared_frame_cut_schedule(
            [(0, 1010), (1150, 2000)],
            fps_num=25,
            fps_den=1,
            sample_rate=48000,
            total_duration_ms=2000,
        )
        self.assertEqual(len(sched.segments), 2)
        left_seg, right_seg = sched.segments
        self.assertEqual(left_seg.src_end_ms, 1040)
        self.assertEqual(right_seg.src_start_ms, 1120)
        left_intrusion_ms = max(0, 1010 - left_seg.src_end_ms)
        right_intrusion_ms = max(0, right_seg.src_start_ms - 1150)
        self.assertEqual(left_intrusion_ms, 0, f"左侧保留词被侵入 {left_intrusion_ms}ms")
        self.assertEqual(right_intrusion_ms, 0, f"右侧保留词被侵入 {right_intrusion_ms}ms")
        self.assertEqual(right_seg.src_start_ms - left_seg.src_end_ms, 80)

        # 端到端规划 + RMS 吸附验证：WAV 在 1010ms 和 1150ms 处设谷底使 RMS 接受 [1010, 1150]
        with tempfile.TemporaryDirectory(prefix="talkcut_s5_a4_q_codex_") as tmp:
            root = Path(tmp)
            wav = _write_test_wav(
                root / "codex_a4.wav",
                duration_ms=2000,
                speech_bands=[(50, 1000, 0.45), (1020, 1140, 0.40), (1160, 1950, 0.45)],
            )
            sampler = WaveRmsSampler(wav)
            segments = [
                {
                    "id": "seg_0000",
                    "start_ms": 0,
                    "end_ms": 2000,
                    "text": "大家呃都知道",
                    "tokens": [
                        {"text": "大家", "start_ms": 0, "end_ms": 1010},
                        {"text": "呃", "start_ms": 1010, "end_ms": 1150},
                        {"text": "都知道", "start_ms": 1150, "end_ms": 2000},
                    ],
                }
            ]
            handoff = _minimal_handoff(segments, duration_ms=2000, video_path=root / "edited.mp4")
            plan = plan_filler_trims(handoff, wav_sampler=sampler, total_duration_ms=2000)
            self.assertEqual(plan["audio_cut_count"], 1)
            cut0 = plan["cuts"][0]
            self.assertGreaterEqual(cut0["quantized_start_ms"], 1010)
            self.assertLessEqual(cut0["quantized_end_ms"], 1150)
            sched_from_plan = build_shared_frame_cut_schedule(
                [(int(s), int(e)) for s, e in plan["keep_intervals"]],
                fps_num=25,
                fps_den=1,
                total_duration_ms=2000,
            )
            self.assertEqual(len(sched_from_plan.segments), 2)
            self.assertEqual(max(0, 1010 - sched_from_plan.segments[0].src_end_ms), 0)
            self.assertEqual(max(0, sched_from_plan.segments[1].src_start_ms - 1150), 0)

    def test_frame_quantization_collapsing_cut_merges_keeps_and_skips_subtitle_delete(self) -> None:
        # 1) 25fps 下向外保词取整后切口收缩至 0 帧：自动合并两侧保留段
        sched_collapsed = build_shared_frame_cut_schedule(
            [(0, 1010), (1070, 2000)],
            fps_num=25,
            fps_den=1,
            total_duration_ms=2000,
        )
        self.assertEqual(len(sched_collapsed.segments), 1)
        self.assertEqual((sched_collapsed.segments[0].src_start_ms, sched_collapsed.segments[0].src_end_ms), (0, 2000))

        # 2) 60fps 下向外保词取整后切口仅剩 2 帧 (33.33ms < 40ms)：同样自动放弃切口并合并
        sched_short60 = build_shared_frame_cut_schedule(
            [(0, 1005), (1050, 2000)],
            fps_num=60,
            fps_den=1,
            total_duration_ms=2000,
        )
        self.assertEqual(len(sched_short60.segments), 1)
        self.assertEqual((sched_short60.segments[0].src_start_ms, sched_short60.segments[0].src_end_ms), (0, 2000))

        # 3) RMS 吸附后尚 >= 40ms（[1045, 1115] = 70ms），但在 25fps 向外保词取整后收缩至 0 帧（[1080, 1080]）：
        #    必须自动弃切且不登记其字幕删除索引，同时相邻可切词「就是说」仍正常切除！
        with tempfile.TemporaryDirectory(prefix="talkcut_s5_a4_q_abort_") as tmp:
            root = Path(tmp)
            wav = _write_test_wav(
                root / "collapse.wav",
                duration_ms=3200,
                speech_bands=[
                    (0, 1042, 0.45),     # 让左谷底落在 1045ms（start_hi）
                    (1118, 1850, 0.45),  # 让右谷底落在 1115ms（end_lo）
                    (2000, 2320, 0.40),  # 干净可切「就是说」
                    (2450, 2950, 0.45),
                ],
            )
            sampler = WaveRmsSampler(wav)
            segments = [
                {
                    "id": "seg_0000",
                    "start_ms": 0,
                    "end_ms": 2950,
                    "text": "大家呃都知道就是说很重要。",
                    "tokens": [
                        {"text": "大家", "start_ms": 0, "end_ms": 1010},         # 0: 保留词
                        {"text": "呃", "start_ms": 1010, "end_ms": 1150},        # 1: RMS=[1045,1115] -> 25fps 向外取整塌缩为 0 帧 -> 弃切！
                        {"text": "都知道", "start_ms": 1150, "end_ms": 1850},    # 2: 保留词
                        {"text": "就是说", "start_ms": 2000, "end_ms": 2320},    # 3: 干净存活
                        {"text": "很重要。", "start_ms": 2450, "end_ms": 2950},  # 4: 保留词
                    ],
                }
            ]
            dummy_video = root / "edited.mp4"
            dummy_video.write_bytes(b"00")
            handoff = _minimal_handoff(segments, duration_ms=3200, video_path=dummy_video)

            plan = plan_filler_trims(handoff, wav_sampler=sampler, total_duration_ms=3200, fps_num=25, fps_den=1)
            self.assertEqual(plan["audio_cut_count"], 1, f"塌缩切口应被放弃，仅留 '就是说'：{plan['cuts']}")
            self.assertEqual(plan["cuts"][0]["text"], "就是说")
            self.assertEqual(plan["segment_token_actions"]["seg_0000"]["audio_cut_indices"], [3])
            self.assertTrue(
                any(
                    s.get("text") == "呃"
                    and s.get("cut_mode") == "aborted_audio_cut"
                    and str(s.get("audio_skip_reason") or "").startswith("frame_quantized_cut_")
                    for s in plan["skipped_audio_cuts"]
                ),
                f"应记录帧量化弃切原因：{plan['skipped_audio_cuts']}",
            )

            sched = build_shared_frame_cut_schedule(
                [(int(s), int(e)) for s, e in plan["keep_intervals"]],
                fps_num=25,
                fps_den=1,
                total_duration_ms=3200,
            )
            remapped = remap_handoff(
                handoff,
                TimelineRemapper.from_schedule(sched),
                segment_token_actions=plan["segment_token_actions"],
                new_video_path=dummy_video,
                new_srt_path=None,
                handoff_dir=root,
            )
            txt = remapped["segments"][0]["text"]
            self.assertIn("呃", txt, "帧量化后放弃的音频切口绝不能从字幕删除")
            self.assertNotIn("就是说", txt)


if __name__ == "__main__":
    unittest.main()
