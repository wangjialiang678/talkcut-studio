"""Stage 1B 声学可切性门控、删后防叠词与等功率 qsin 淡化回归测试（纯 unittest）。"""

from __future__ import annotations

import array
import math
import shutil
import struct
import subprocess
import tempfile
import unittest
import wave
from pathlib import Path
from typing import Any

from cutpoint_lab.contracts import SCHEMA_HANDOFF, canonical_sha256
from cutpoint_lab.cutability import (
    CutabilityVerdict,
    annotate_row_cuts_cutability,
    evaluate_token_cutability,
)
from cutpoint_lab.features import AudioFrame
from cutpoint_lab.multicam.filler_trim import (
    DEFAULT_CROSSFADE_MS,
    MAX_CROSSFADE_MS,
    MIN_CROSSFADE_MS,
    WaveRmsSampler,
    _build_scheduled_audio_filter_chain,
    _extract_mono_16k_wav,
    _normalize_crossfade_ms,
    build_shared_frame_cut_schedule,
    plan_filler_trims,
)
from cutpoint_lab.prep.probe import resolve_media_tool
from cutpoint_lab.studio.filler_detect import (
    detect,
    detect_detailed,
    resolve_post_cut_duplicates,
)
from cutpoint_lab.video_exporter import DEFAULT_SEAM_FADE_MS, build_segment_cmd

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_frames(
    total_ms: int,
    *,
    step_ms: int = 20,
    default_db: float = -8.0,
    overrides: list[tuple[int, int, float]] | None = None,
) -> list[AudioFrame]:
    """按固定帧长构造合成 `AudioFrame` 序列。"""
    frames: list[AudioFrame] = []
    for t in range(0, total_ms, step_ms):
        mid = t + step_ms // 2
        rms = default_db
        for s, e, db in (overrides or []):
            if s <= mid < e:
                rms = db
        frames.append(AudioFrame(start_ms=t, end_ms=t + step_ms, rms_db=rms))
    return frames


def _write_pcm_wav(
    wav_path: Path,
    *,
    duration_ms: int,
    bands: list[tuple[int, int, float]],
    noise_amp: float = 0.0015,
    sample_rate: int = 16000,
) -> Path:
    n_samples = int(round(duration_ms * sample_rate / 1000.0))
    samples = array.array("h", [0] * n_samples)
    for i in range(n_samples):
        samples[i] = int(round(32767.0 * noise_amp * math.sin(2.0 * math.pi * 120.0 * i / sample_rate)))
    for s_ms, e_ms, amp in bands:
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


def _minimal_handoff(segments: list[dict[str, Any]], duration_ms: int) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_HANDOFF,
        "created_at": "2026-12-01T10:00:00+08:00",
        "updated_at": "2026-12-01T10:00:00+08:00",
        "producer": {"tool": "cutpoint_lab", "version": "0.1.0", "command": "test"},
        "mode": "from_talkcut",
        "project_id": "cutability_test",
        "cut_name": "default",
        "brand_id": None,
        "source": {"path": "edited.mp4", "duration_ms": duration_ms, "width": 320, "height": 180, "fps": 25.0},
        "edited": {
            "video_rel_path": "edited.mp4",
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


class TestCutabilityGate(unittest.TestCase):
    """Layer 1 声学可切性门控单测。"""

    def test_clear_deep_valley_returns_audio_cut_and_snaps(self) -> None:
        # 清晰深谷（-38 dB vs -8 dB，谷峰比 30 dB）-> audio_cut，并吸附谷底坐标
        frames = _make_frames(
            1200,
            step_ms=20,
            default_db=-8.0,
            overrides=[
                (380, 440, -38.0),  # 左侧深谷
                (660, 720, -38.0),  # 右侧深谷
            ],
        )
        verdict = evaluate_token_cutability(
            frames,
            460,
            640,
            prev_end_ms=380,
            next_start_ms=720,
        )
        self.assertIsInstance(verdict, CutabilityVerdict)
        self.assertEqual(verdict.mode, "audio_cut")
        self.assertEqual(verdict.reason, "clear_valley")
        self.assertEqual(verdict.duration_ms, 180)
        self.assertAlmostEqual(verdict.left_contrast_db, 30.0, places=1)
        self.assertAlmostEqual(verdict.right_contrast_db, 30.0, places=1)
        self.assertAlmostEqual(verdict.valley_contrast_db, 30.0, places=1)
        self.assertLess(verdict.snapped_start_ms, 460)
        self.assertGreaterEqual(verdict.snapped_start_ms, 380)
        self.assertGreater(verdict.snapped_end_ms, 640)
        self.assertLessEqual(verdict.snapped_end_ms, 720)

    def test_coarticulated_no_valley_returns_subtitle_only(self) -> None:
        # 1) 全程连续高能（-10 dB 无谷底，防 p10 误当作底噪）
        flat_frames = _make_frames(1200, step_ms=20, default_db=-10.0)
        verdict = evaluate_token_cutability(flat_frames, 400, 620, prev_end_ms=400, next_start_ms=620)
        self.assertEqual(verdict.mode, "subtitle_only")
        self.assertEqual(verdict.reason, "coarticulated_no_valley")
        self.assertLess(verdict.valley_contrast_db, 12.0)
        self.assertEqual((verdict.snapped_start_ms, verdict.snapped_end_ms), (400, 620))

        # 2) 实测案例 A「我们今天呢」：左连读无谷底（-6 ~ -14 dB），仅右侧有停顿深谷（-32 dB）
        case_a_frames = _make_frames(
            1400,
            step_ms=20,
            default_db=-45.0,
            overrides=[
                (200, 600, -6.0),    # 我们今天
                (600, 800, -12.0),   # 呢（连读无谷底）
                (800, 960, -32.0),   # 右侧停顿深谷
                (960, 1300, -8.0),   # 是第四课
            ],
        )
        verdict_ne = evaluate_token_cutability(case_a_frames, 600, 800, prev_end_ms=600, next_start_ms=960)
        self.assertEqual(verdict_ne.mode, "subtitle_only")
        self.assertEqual(verdict_ne.reason, "coarticulated_no_valley")
        self.assertLess(verdict_ne.left_contrast_db, 12.0)
        self.assertGreaterEqual(verdict_ne.right_contrast_db, 12.0)
        self.assertEqual(verdict_ne.valley_contrast_db, verdict_ne.left_contrast_db)

    def test_too_short_token_returns_subtitle_only(self) -> None:
        frames = _make_frames(
            1000,
            step_ms=20,
            default_db=-8.0,
            overrides=[(340, 400, -40.0), (500, 560, -40.0)],
        )
        verdict = evaluate_token_cutability(frames, 400, 500, prev_end_ms=340, next_start_ms=560)
        self.assertEqual(verdict.mode, "subtitle_only")
        self.assertEqual(verdict.reason, "too_short")
        self.assertEqual(verdict.duration_ms, 100)
        self.assertEqual((verdict.snapped_start_ms, verdict.snapped_end_ms), (400, 500))

    def test_clip_start_and_end_silence_satisfy_outer_boundary(self) -> None:
        # 句首在片头起点 [0..200]，仅需右侧存在谷底
        start_frames = _make_frames(
            800,
            step_ms=20,
            default_db=-8.0,
            overrides=[(200, 260, -38.0)],
        )
        v_head = evaluate_token_cutability(start_frames, 0, 200, prev_end_ms=None, next_start_ms=260)
        self.assertEqual(v_head.mode, "audio_cut")
        self.assertGreaterEqual(v_head.valley_contrast_db, 12.0)

        # 句尾在片尾 [600..800]，仅需左侧存在谷底
        end_frames = _make_frames(
            800,
            step_ms=20,
            default_db=-8.0,
            overrides=[(540, 600, -38.0)],
        )
        v_tail = evaluate_token_cutability(end_frames, 600, 800, prev_end_ms=540, next_start_ms=None)
        self.assertEqual(v_tail.mode, "audio_cut")
        self.assertGreaterEqual(v_tail.valley_contrast_db, 12.0)

    def test_noise_floor_p10_plus_8db_allows_soft_filler_in_quiet_valley(self) -> None:
        # 全片底噪 p10=-44 dB，语音 p90=-8 dB；弱声口癖 -26 dB，双侧谷底 -37 dB（<= p10+8=-36 dB）
        frames = _make_frames(
            1600,
            step_ms=20,
            default_db=-8.0,
            overrides=[
                (0, 240, -44.0),     # 拉定全片底噪 p10 = -44 dB
                (560, 620, -37.0),   # 左谷底接近底噪（-37 <= -36）
                (620, 820, -26.0),   # 轻声口癖（局部对比仅 11 dB < 12 dB）
                (820, 880, -37.0),   # 右谷底接近底噪
            ],
        )
        verdict = evaluate_token_cutability(frames, 620, 820, prev_end_ms=560, next_start_ms=880)
        self.assertEqual(verdict.mode, "audio_cut")
        self.assertEqual(verdict.reason, "clear_valley")

    def test_annotate_row_cuts_respects_force_audio_cut_and_handles_missing_inputs(self) -> None:
        frames = _make_frames(
            2400,
            step_ms=20,
            default_db=-8.0,
            overrides=[
                (0, 120, -45.0),
                (120, 320, -8.0),    # [0] 然后
                (320, 380, -38.0),   # 深谷
                (380, 1200, -8.0),   # [1] 我们今天 + [2] 呢（连读无谷底）
                (1200, 1260, -38.0), # 深谷
                (1260, 2200, -8.0),  # [3] 是 + [4] 吧（连读无谷底，但人工强制切音）
            ],
        )
        rows = [
            {
                "id": "s1",
                "tokens": [
                    {"text": "然后", "start_ms": 120, "end_ms": 320},
                    {"text": "我们今天", "start_ms": 380, "end_ms": 960},
                    {"text": "呢", "start_ms": 960, "end_ms": 1160},
                    {"text": "是", "start_ms": 1260, "end_ms": 1560},
                    {"text": "吧", "start_ms": 1560, "end_ms": 1760},
                    {"text": "第四课", "start_ms": 1760, "end_ms": 2200},
                ],
                "cuts": [
                    {"start_token": 0, "end_token": 0, "kind": "filler"},
                    {"start_token": 2, "end_token": 2, "kind": "filler"},
                    {"start_token": 4, "end_token": 4, "kind": "filler", "mode": "force_audio_cut"},
                ],
            },
            {
                "id": "s_no_words",
                "tokens": [],
                "cuts": [{"start_token": 0, "end_token": 0}],
            },
        ]

        stats = annotate_row_cuts_cutability(rows, frames)
        self.assertEqual(stats, {"audio_cut": 1, "subtitle_only": 1, "forced": 1})

        c0, c1, c2 = rows[0]["cuts"]
        self.assertEqual(c0["mode"], "audio_cut")
        self.assertEqual(c0["cutability_reason"], "clear_valley")
        self.assertGreaterEqual(c0["valley_contrast_db"], 25.0)

        self.assertEqual(c1["mode"], "subtitle_only")
        self.assertEqual(c1["cutability_reason"], "coarticulated_no_valley")
        self.assertLess(c1["valley_contrast_db"], 12.0)

        # 尊重人工覆盖 force_audio_cut，绝不覆写为 subtitle_only
        self.assertEqual(c2["mode"], "force_audio_cut")
        self.assertEqual(c2["cutability_reason"], "coarticulated_no_valley")
        self.assertIsInstance(c2["valley_contrast_db"], float)

        # 无 frames 时安全跳过
        empty_stats = annotate_row_cuts_cutability(rows, None)
        self.assertEqual(empty_stats, {"audio_cut": 0, "subtitle_only": 0, "forced": 0})

    def test_annotate_row_cuts_preserves_user_subtitle_only_on_clear_valley(self) -> None:
        """用户手动切为 user_subtitle_only 时，即使位于 clear_valley 也不得被覆写回 audio_cut。"""
        from cutpoint_lab.studio.server import _fallback_annotate_row_cuts_cutability

        frames = _make_frames(
            1200,
            step_ms=20,
            default_db=-8.0,
            overrides=[
                (0, 120, -45.0),
                (120, 320, -8.0),    # [0] 然后（两侧深谷，声学为 clear_valley）
                (320, 400, -40.0),   # 深谷
                (400, 1100, -8.0),   # [1] 开始
            ],
        )

        def _make_rows() -> list[dict[str, object]]:
            return [
                {
                    "id": "s1",
                    "tokens": [
                        {"text": "然后", "start_ms": 120, "end_ms": 320},
                        {"text": "开始", "start_ms": 400, "end_ms": 1000},
                    ],
                    "cuts": [
                        {
                            "start_token": 0,
                            "end_token": 0,
                            "kind": "filler",
                            "mode": "subtitle_only",
                            "cutability_reason": "user_subtitle_only",
                        }
                    ],
                }
            ]

        # 1. cutability 主实现（连跑两轮验证幂等持久化）
        rows_main = _make_rows()
        for _ in range(2):
            stats = annotate_row_cuts_cutability(rows_main, frames)
            self.assertEqual(stats, {"audio_cut": 0, "subtitle_only": 1, "forced": 0})
            span = rows_main[0]["cuts"][0]
            self.assertEqual(span["mode"], "subtitle_only")
            self.assertEqual(span["cutability_reason"], "user_subtitle_only")
            self.assertGreaterEqual(span["valley_contrast_db"], 25.0)

        # 2. server.py fallback 实现同样豁免 user_subtitle_only
        rows_fb = _make_rows()
        stats_fb = _fallback_annotate_row_cuts_cutability(rows_fb, frames)
        self.assertEqual(stats_fb, {"audio_cut": 0, "subtitle_only": 1, "forced": 0})
        span_fb = rows_fb[0]["cuts"][0]
        self.assertEqual(span_fb["mode"], "subtitle_only")
        self.assertEqual(span_fb["cutability_reason"], "user_subtitle_only")
        self.assertGreaterEqual(span_fb["valley_contrast_db"], 25.0)

    def test_tight_word_boundaries_never_intrude_into_adjacent_kept_words(self) -> None:
        """紧贴词界（prev_end_ms==start_ms / next_start_ms==end_ms）时严禁外扩侵入邻词。"""
        # 1) 仅在左右紧贴保留词内部存在深谷（340..400 与 620..680），待删词 [400, 620] 内部全程高能
        #    必须拒绝借用邻词谷底，降级 subtitle_only 且吸附坐标停在原词界
        neighbor_only_valley = _make_frames(
            1200,
            step_ms=20,
            default_db=-8.0,
            overrides=[
                (340, 400, -42.0),  # 前保留词末尾深谷（严禁侵入）
                (620, 680, -42.0),  # 后保留词开头深谷（严禁侵入）
            ],
        )
        verdict_downgraded = evaluate_token_cutability(
            neighbor_only_valley,
            400,
            620,
            prev_end_ms=400,
            next_start_ms=620,
        )
        self.assertEqual(verdict_downgraded.mode, "subtitle_only")
        self.assertEqual(verdict_downgraded.reason, "coarticulated_no_valley")
        self.assertEqual(verdict_downgraded.snapped_start_ms, 400)
        self.assertEqual(verdict_downgraded.snapped_end_ms, 620)

        # 2) 待删词自身边界内存在达标谷底（400..440 与 580..620），同时左右保留词也各有一处深谷
        #    允许 audio_cut，但 snapped 坐标必须严格夹在 [400, 620] 内，绝不侵入 <400 或 >620
        inner_edge_valley = _make_frames(
            1200,
            step_ms=20,
            default_db=-8.0,
            overrides=[
                (340, 380, -46.0),  # 前保留词内更深谷底（严禁越界吸过去）
                (400, 440, -40.0),  # 待删词左边缘谷底
                (580, 620, -40.0),  # 待删词右边缘谷底
                (640, 680, -46.0),  # 后保留词内更深谷底（严禁越界吸过去）
            ],
        )
        verdict_inner = evaluate_token_cutability(
            inner_edge_valley,
            400,
            620,
            prev_end_ms=400,
            next_start_ms=620,
        )
        self.assertEqual(verdict_inner.mode, "audio_cut")
        self.assertEqual(verdict_inner.reason, "clear_valley")
        self.assertGreaterEqual(verdict_inner.snapped_start_ms, 400)
        self.assertLessEqual(verdict_inner.snapped_end_ms, 620)
        self.assertLess(verdict_inner.snapped_start_ms, verdict_inner.snapped_end_ms)

        # 3) 存在显式词间空隙 [340, 400] 与 [620, 680] 时，仍允许在空隙内吸附且不侵入 <340 / >680
        verdict_gap = evaluate_token_cutability(
            neighbor_only_valley,
            400,
            620,
            prev_end_ms=340,
            next_start_ms=680,
        )
        self.assertEqual(verdict_gap.mode, "audio_cut")
        self.assertGreaterEqual(verdict_gap.snapped_start_ms, 340)
        self.assertLessEqual(verdict_gap.snapped_start_ms, 400)
        self.assertGreaterEqual(verdict_gap.snapped_end_ms, 620)
        self.assertLessEqual(verdict_gap.snapped_end_ms, 680)


class TestFillerDetectCutabilityAndDuplicates(unittest.TestCase):
    """filler_detect 声学联动降级 + 删后防叠词后处理回归测试。"""

    def test_detect_detailed_with_frames_downgrades_coarticulated_filler(self) -> None:
        tokens = [
            {"text": "第二个", "start_ms": 100, "end_ms": 400},
            {"text": "就是说", "start_ms": 400, "end_ms": 700},
            {"text": "很重要", "start_ms": 700, "end_ms": 1100},
        ]
        # 不传 frames：保持既有行为 safe_audio_cut=True
        default_hits = detect_detailed(tokens)
        self.assertEqual(len(default_hits), 1)
        self.assertTrue(default_hits[0]["safe_audio_cut"])
        self.assertEqual(default_hits[0]["action"], "audio_cut")

        # 传入连续无谷底 frames：降级为 safe_audio_cut=False / action="text_only" 并附 valley_contrast_db
        flat_frames = _make_frames(1200, step_ms=20, default_db=-10.0)
        downgraded = detect_detailed(tokens, frames=flat_frames)
        self.assertEqual(len(downgraded), 1)
        self.assertFalse(downgraded[0]["safe_audio_cut"])
        self.assertEqual(downgraded[0]["cut_mode"], "text_only")
        self.assertEqual(downgraded[0]["action"], "text_only")
        self.assertEqual(downgraded[0]["audio_skip_reason"], "coarticulated_no_valley")
        self.assertLess(downgraded[0]["valley_contrast_db"], 12.0)

        # 传入双侧深谷 frames：保持 safe_audio_cut=True
        valley_frames = _make_frames(
            1200,
            step_ms=20,
            default_db=-8.0,
            overrides=[(360, 420, -40.0), (680, 740, -40.0)],
        )
        clear_hits = detect_detailed(tokens, frames=valley_frames)
        self.assertTrue(clear_hits[0]["safe_audio_cut"])
        self.assertEqual(clear_hits[0]["action"], "audio_cut")
        self.assertGreaterEqual(clear_hits[0]["valley_contrast_db"], 25.0)

        # include_safety=True 同步透传 action 与 valley_contrast_db
        safe_view = detect(tokens, include_safety=True, frames=flat_frames)
        self.assertFalse(safe_view[0]["safe_audio_cut"])
        self.assertEqual(safe_view[0]["action"], "text_only")
        self.assertIn("valley_contrast_db", safe_view[0])

    def test_resolve_post_cut_duplicates_user_case_tamen_sheng_zhege_tamen(self) -> None:
        """实测截图回归：去帮助这些人去解决他们[生][这个]他们的一些问题 -> 合并删[他们, 生, 这个]，仅留后一个「他们」。"""
        tokens = [
            {"text": "去帮助", "start_ms": 0, "end_ms": 200},
            {"text": "这些人", "start_ms": 200, "end_ms": 400},
            {"text": "去解决", "start_ms": 400, "end_ms": 600},
            {"text": "他们", "start_ms": 600, "end_ms": 800},
            {"text": "生", "start_ms": 800, "end_ms": 950},
            {"text": "这个", "start_ms": 950, "end_ms": 1150},
            {"text": "他们", "start_ms": 1150, "end_ms": 1350},
            {"text": "的一些问题", "start_ms": 1350, "end_ms": 1700},
        ]
        # 情况 1：LLM/规则拆成相邻两段 [生] + [这个]
        llm_spans = [
            {"segment_id": "s1", "start_token": 4, "end_token": 4, "kind": "ai", "text": "生"},
            {"segment_id": "s1", "start_token": 5, "end_token": 5, "kind": "ai", "text": "这个"},
        ]
        resolved = resolve_post_cut_duplicates(tokens, llm_spans)
        self.assertEqual(len(resolved), 1)
        self.assertEqual(resolved[0]["start_token"], 3)
        self.assertEqual(resolved[0]["end_token"], 5)
        self.assertEqual(resolved[0]["text"], "他们生这个")
        self.assertEqual(resolved[0]["segment_id"], "s1")

        # 验证幸存文本精准还原为「去帮助这些人去解决他们的一些问题」（无「他们他们」）
        removed = set(range(resolved[0]["start_token"], resolved[0]["end_token"] + 1))
        survivor_text = "".join(tok["text"] for i, tok in enumerate(tokens) if i not in removed)
        self.assertEqual(survivor_text, "去帮助这些人去解决他们的一些问题")
        self.assertNotIn("他们他们", survivor_text)

        # 情况 2：单段 [生这个] 同样精准向左吸收 [他们]
        single_span = [{"start_token": 4, "end_token": 5, "kind": "ai", "text": "生这个"}]
        resolved2 = resolve_post_cut_duplicates(tokens, single_span)
        self.assertEqual([(r["start_token"], r["end_token"], r["text"]) for r in resolved2], [(3, 5, "他们生这个")])

    def test_resolve_post_cut_duplicates_two_word_false_start_and_detect_detailed(self) -> None:
        # 1) 规则 detect_detailed 自动联动：我们 + [呃] + 我们 -> 合并删 [我们, 呃]
        toks_single = [
            {"text": "我们", "start_ms": 0, "end_ms": 200},
            {"text": "呃", "start_ms": 220, "end_ms": 420},
            {"text": "我们", "start_ms": 440, "end_ms": 640},
            {"text": "今天", "start_ms": 660, "end_ms": 900},
        ]
        hits_single = detect_detailed(toks_single)
        self.assertEqual(len(hits_single), 1)
        self.assertEqual((hits_single[0]["start_token"], hits_single[0]["end_token"]), (0, 1))
        self.assertEqual(hits_single[0]["text"], "我们呃")

        # 2) 双词假启动 A B + [cut] + A B：我觉得 + [呃] + 我觉得 -> 合并删 [我, 觉得, 呃]
        toks_bigram = [
            {"text": "我", "start_ms": 0, "end_ms": 150},
            {"text": "觉得", "start_ms": 150, "end_ms": 350},
            {"text": "呃", "start_ms": 380, "end_ms": 580},
            {"text": "我", "start_ms": 600, "end_ms": 750},
            {"text": "觉得", "start_ms": 750, "end_ms": 950},
            {"text": "可以", "start_ms": 950, "end_ms": 1200},
        ]
        hits_bigram = detect_detailed(toks_bigram)
        self.assertEqual(len(hits_bigram), 1)
        self.assertEqual((hits_bigram[0]["start_token"], hits_bigram[0]["end_token"]), (0, 2))
        self.assertEqual(hits_bigram[0]["text"], "我觉得呃")

        # 3) 链式多重假启动迭代收敛：他们 + [呃] + 他们 + [生][这个] + 他们 + 的问题
        toks_chain = [
            {"text": "他们", "start_ms": 0, "end_ms": 200},
            {"text": "呃", "start_ms": 200, "end_ms": 400},
            {"text": "他们", "start_ms": 400, "end_ms": 600},
            {"text": "生", "start_ms": 600, "end_ms": 750},
            {"text": "这个", "start_ms": 750, "end_ms": 950},
            {"text": "他们", "start_ms": 950, "end_ms": 1150},
            {"text": "的问题", "start_ms": 1150, "end_ms": 1400},
        ]
        spans_chain = [
            {"start_token": 1, "end_token": 1, "text": "呃"},
            {"start_token": 3, "end_token": 4, "text": "生这个"},
        ]
        res_chain = resolve_post_cut_duplicates(toks_chain, spans_chain)
        removed_chain = {idx for sp in res_chain for idx in range(sp["start_token"], sp["end_token"] + 1)}
        kept_chain = "".join(tok["text"] for i, tok in enumerate(toks_chain) if i not in removed_chain)
        self.assertEqual(kept_chain, "他们的问题")

        # 4) 强句末标点保护：谢谢！[呃]谢谢！不跨感叹号强吸
        toks_punct = [
            {"text": "谢谢！", "start_ms": 0, "end_ms": 200},
            {"text": "呃", "start_ms": 220, "end_ms": 420},
            {"text": "谢谢！", "start_ms": 440, "end_ms": 640},
        ]
        res_punct = resolve_post_cut_duplicates(toks_punct, [{"start_token": 1, "end_token": 1, "text": "呃"}])
        self.assertEqual([(r["start_token"], r["end_token"]) for r in res_punct], [(1, 1)])

    def test_resolve_post_cut_duplicates_protects_numbers_ordinals_and_polite_repeats(self) -> None:
        """数字/中文数字/序数与礼貌确认复述词在删后防叠词中严禁向左吸收误删。"""
        # 1) 经典报号回归：二｜呃｜二｜三｜号 -> 仅删「呃」，保留「二二三号」而非「二三号」
        toks_room = [
            {"text": "二", "start_ms": 0, "end_ms": 180},
            {"text": "呃", "start_ms": 200, "end_ms": 400},
            {"text": "二", "start_ms": 420, "end_ms": 600},
            {"text": "三", "start_ms": 620, "end_ms": 800},
            {"text": "号", "start_ms": 820, "end_ms": 1000},
        ]
        res_room = resolve_post_cut_duplicates(toks_room, [{"start_token": 1, "end_token": 1, "text": "呃"}])
        self.assertEqual([(r["start_token"], r["end_token"]) for r in res_room], [(1, 1)])
        hits_room = detect_detailed(toks_room)
        self.assertEqual([(h["start_token"], h["end_token"], h["text"]) for h in hits_room], [(1, 1, "呃")])
        removed_room = {idx for sp in hits_room for idx in range(sp["start_token"], sp["end_token"] + 1)}
        self.assertEqual(
            "".join(tok["text"] for i, tok in enumerate(toks_room) if i not in removed_room),
            "二二三号",
        )

        # 2) 阿拉伯数字、中文数字（零/两/百/千/万/亿）与序数词均受保护
        for word in ("8", "0", "一", "零", "两", "十", "百", "千", "万", "亿", "第一", "第二"):
            with self.subTest(numeral=word):
                toks = [
                    {"text": word, "start_ms": 0, "end_ms": 180},
                    {"text": "呃", "start_ms": 200, "end_ms": 400},
                    {"text": word, "start_ms": 420, "end_ms": 600},
                    {"text": "号", "start_ms": 620, "end_ms": 800},
                ]
                res = resolve_post_cut_duplicates(toks, [{"start_token": 1, "end_token": 1, "text": "呃"}])
                self.assertEqual([(r["start_token"], r["end_token"]) for r in res], [(1, 1)])

        # 3) 礼貌/确认复述（即使不带句末感叹号）均受保护：谢谢/对/对对/好/好好/是/是是/行/行行
        for phrase in ("谢谢", "对", "对对", "好", "好好", "是", "是是", "行", "行行"):
            with self.subTest(polite=phrase):
                toks = [
                    {"text": phrase, "start_ms": 0, "end_ms": 180},
                    {"text": "呃", "start_ms": 200, "end_ms": 400},
                    {"text": phrase, "start_ms": 420, "end_ms": 600},
                ]
                res = resolve_post_cut_duplicates(toks, [{"start_token": 1, "end_token": 1, "text": "呃"}])
                self.assertEqual([(r["start_token"], r["end_token"]) for r in res], [(1, 1)])

    def test_filler_sweep_prompt_documents_post_cut_duplicate_rule(self) -> None:
        prompt_text = (REPO_ROOT / "prompts" / "filler-sweep.md").read_text(encoding="utf-8")
        self.assertIn("叠词", prompt_text)
        self.assertIn("他们生这个", prompt_text)


class TestEqualPowerDspAndMulticamCutability(unittest.TestCase):
    """等功率 qsin 淡化、容器零点对齐与 multicam/filler_trim 可切性降级验收。"""

    def test_crossfade_defaults_clamping_and_qsin_filtergraph(self) -> None:
        self.assertEqual(DEFAULT_CROSSFADE_MS, 10.0)
        self.assertEqual(MIN_CROSSFADE_MS, 8.0)
        self.assertEqual(MAX_CROSSFADE_MS, 15.0)
        self.assertEqual(_normalize_crossfade_ms(0.0), 0.0)
        self.assertEqual(_normalize_crossfade_ms(4.0), 8.0)
        self.assertEqual(_normalize_crossfade_ms(10.0), 10.0)
        self.assertEqual(_normalize_crossfade_ms(28.0), 15.0)

        sched = build_shared_frame_cut_schedule(
            [(0, 1000), (1400, 2400), (2800, 3800)],
            fps_num=25,
            fps_den=1,
            sample_rate=48000,
            total_duration_ms=4000,
        )
        lines, used_acrossfade = _build_scheduled_audio_filter_chain(
            sched,
            audio_input_index=0,
            crossfade_ms=DEFAULT_CROSSFADE_MS,
            out_label="aout",
        )
        joined = "\n".join(lines)
        self.assertTrue(used_acrossfade)
        self.assertIn("acrossfade=ns=480:c1=qsin:c2=qsin", joined)
        self.assertNotIn("c1=tri", joined)
        self.assertNotIn("c2=tri", joined)

        # 极短段（< 30ms，如 60fps 单帧 ~16.7ms）降级路径同样使用等功率 qsin afade
        short_sched = build_shared_frame_cut_schedule(
            [(0, 16), (120, 136)],
            fps_num=60,
            fps_den=1,
            sample_rate=48000,
            total_duration_ms=400,
        )
        short_lines, short_used = _build_scheduled_audio_filter_chain(
            short_sched,
            audio_input_index=0,
            crossfade_ms=DEFAULT_CROSSFADE_MS,
            out_label="aout",
        )
        short_joined = "\n".join(short_lines)
        self.assertFalse(short_used)
        self.assertIn(":curve=qsin", short_joined)

    @unittest.skipUnless(shutil.which("ffmpeg"), "需要系统 ffmpeg")
    def test_qsin_filtergraph_conserves_exact_integer_sample_count(self) -> None:
        ffmpeg = resolve_media_tool("ffmpeg")
        sched = build_shared_frame_cut_schedule(
            [(0, 1000), (1400, 2400), (2800, 3800)],
            fps_num=25,
            fps_den=1,
            sample_rate=48000,
            total_duration_ms=4000,
        )
        lines, used = _build_scheduled_audio_filter_chain(
            sched,
            audio_input_index=0,
            crossfade_ms=DEFAULT_CROSSFADE_MS,
            out_label="aout",
        )
        self.assertTrue(used)
        with tempfile.TemporaryDirectory(prefix="talkcut_qsin_samples_") as tmp:
            root = Path(tmp)
            src_wav = root / "src.wav"
            out_wav = root / "out.wav"
            subprocess.run(
                [
                    ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=4.0",
                    "-ac", "2", "-c:a", "pcm_s16le", str(src_wav),
                ],
                check=True,
            )
            subprocess.run(
                [
                    ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
                    "-i", str(src_wav),
                    "-filter_complex", ";".join(lines),
                    "-map", "[aout]",
                    "-c:a", "pcm_s16le", str(out_wav),
                ],
                check=True,
            )
            with wave.open(str(out_wav), "rb") as wf:
                self.assertEqual(wf.getnframes(), sched.total_out_samples)

    @unittest.skipUnless(shutil.which("ffmpeg"), "需要系统 ffmpeg")
    def test_extract_mono_16k_wav_compensates_container_audio_offset(self) -> None:
        ffmpeg = resolve_media_tool("ffmpeg")
        with tempfile.TemporaryDirectory(prefix="talkcut_mc_offset_") as tmp:
            root = Path(tmp)
            mp4 = root / "offset_150ms.mp4"
            out_wav = root / "scan_16k.wav"
            subprocess.run(
                [
                    ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "testsrc=size=128x72:rate=25:duration=2.0",
                    "-itsoffset", "0.150",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=1.85",
                    "-map", "0:v:0", "-map", "1:a:0",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-ar", "48000", "-ac", "2",
                    str(mp4),
                ],
                check=True,
            )
            _extract_mono_16k_wav(mp4, out_wav, ffmpeg_bin=ffmpeg)
            sampler = WaveRmsSampler(out_wav)
            first_loud_idx = next((i for i, v in enumerate(sampler._samples) if abs(v) > 500), -1)
            self.assertGreater(first_loud_idx, 0)
            onset_ms = first_loud_idx * 1000.0 / float(sampler.sample_rate)
            self.assertAlmostEqual(onset_ms, 150.0, delta=20.0)

    def test_plan_filler_trims_downgrades_coarticulated_filler_to_text_only(self) -> None:
        with tempfile.TemporaryDirectory(prefix="talkcut_mc_cutability_") as tmp:
            root = Path(tmp)
            # 构造双口癖音频：
            # 1) 「就是说」[1000..1500] 两侧均有 150ms 深度静音谷底 -> 允许物理硬切
            # 2) 「呃」[2100..2350] 与前后「核心方案」「马上上线」连续高能发声无任何谷底 -> 降级为 text_only
            wav = _write_pcm_wav(
                root / "mixed.wav",
                duration_ms=3400,
                bands=[
                    (100, 850, 0.45),   # 大家
                    (1000, 1500, 0.40), # 就是说（双侧深谷 850..1000 与 1500..1650）
                    (1650, 3200, 0.45), # 核心方案 + 呃 + 马上上线 连续连读无谷底！
                ],
            )
            sampler = WaveRmsSampler(wav)
            segments = [
                {
                    "id": "seg_0000",
                    "start_ms": 100,
                    "end_ms": 3200,
                    "text": "大家就是说核心方案呃马上上线。",
                    "tokens": [
                        {"text": "大家", "start_ms": 100, "end_ms": 850},
                        {"text": "就是说", "start_ms": 1000, "end_ms": 1500},
                        {"text": "核心方案", "start_ms": 1650, "end_ms": 2100},
                        {"text": "呃", "start_ms": 2100, "end_ms": 2350},
                        {"text": "马上上线。", "start_ms": 2350, "end_ms": 3200},
                    ],
                }
            ]
            handoff = _minimal_handoff(segments, duration_ms=3400)
            plan = plan_filler_trims(handoff, wav_sampler=sampler, total_duration_ms=3400)

            self.assertEqual(plan["audio_cut_count"], 1)
            self.assertEqual(plan["cuts"][0]["text"], "就是说")
            self.assertGreaterEqual(plan["cuts"][0]["valley_contrast_db"], 12.0)

            downgraded = [
                s for s in plan["skipped_audio_cuts"]
                if s.get("text") == "呃"
            ]
            self.assertEqual(len(downgraded), 1)
            self.assertFalse(downgraded[0]["safe_audio_cut"])
            self.assertEqual(downgraded[0]["cut_mode"], "text_only")
            self.assertEqual(downgraded[0]["action"], "text_only")
            self.assertEqual(downgraded[0]["audio_skip_reason"], "coarticulated_no_valley")
            self.assertLess(downgraded[0]["valley_contrast_db"], 12.0)

            # 字幕层动作：token 1 走音频切，token 3 退回仅字幕净化（保留原音）
            actions = plan["segment_token_actions"]["seg_0000"]
            self.assertEqual(actions["audio_cut_indices"], [1])
            self.assertIn(3, actions["text_only_remove_indices"])

    def test_video_exporter_build_segment_cmd_injects_qsin_seam_fade(self) -> None:
        self.assertEqual(DEFAULT_SEAM_FADE_MS, 5.0)
        cmd_plain = build_segment_cmd(
            "ffmpeg",
            "src.mp4",
            1000,
            3000,
            "seg.mp4",
            encoder="libx264",
            video_args=["-c:v", "libx264"],
        )
        self.assertNotIn("-af", cmd_plain)

        cmd_faded = build_segment_cmd(
            "ffmpeg",
            "src.mp4",
            1000,
            3000,
            "seg.mp4",
            encoder="libx264",
            video_args=["-c:v", "libx264"],
            fade_in_ms=5.0,
            fade_out_ms=5.0,
        )
        self.assertIn("-af", cmd_faded)
        af_expr = cmd_faded[cmd_faded.index("-af") + 1]
        self.assertIn("aresample=async=1:first_pts=0", af_expr)
        self.assertNotIn("asetpts=PTS-STARTPTS", af_expr)
        self.assertIn("afade=t=in:st=0:d=0.005000:curve=qsin", af_expr)
        self.assertIn("afade=t=out:st=1.995000:d=0.005000:curve=qsin", af_expr)


if __name__ == "__main__":
    unittest.main()
