"""Sprint 4 支线 A 定向快测：5 大类全口癖识别 + 真实 RMS 谷底吸附 + 8ms 交叉淡化声道级微切 + 全链重映射 + CLI/Renderer 集成。"""

from __future__ import annotations

import array
import io
import json
import math
import os
import struct
import subprocess
import tempfile
import unittest
import wave
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

from cutpoint_lab.cli import main as cli_main
from cutpoint_lab.contracts import (
    SCHEMA_CAMERA_PLAN,
    SCHEMA_HANDOFF,
    SCHEMA_MULTICAM_PLAN,
    SCHEMA_MULTICAM_SYNC,
    atomic_write_json,
    canonical_sha256,
    file_sha256,
    read_json,
    validate_contract,
)
from cutpoint_lab.models import Transcript, TranscriptSegment, TranscriptToken
from cutpoint_lab.multicam.filler_trim import (
    TimelineRemapper,
    WaveRmsSampler,
    plan_filler_trims,
    trim_multicam_fillers,
)
from cutpoint_lab.multicam.renderer import render_multicam_video
from cutpoint_lab.multicam.synth import generate_synthetic_multicam_fixture
from cutpoint_lab.prep.probe import probe_media, resolve_media_tool
from cutpoint_lab.studio.filler_detect import detect, detect_detailed


def _make_tokens(specs: list[tuple[str, int, int]]) -> list[dict[str, Any]]:
    return [{"text": text, "start_ms": s, "end_ms": e} for text, s, e in specs]


def _make_uniform_tokens(*texts: str, dur_ms: int = 240, gap_ms: int = 20) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    cur = 0
    for text in texts:
        out.append({"text": text, "start_ms": cur, "end_ms": cur + dur_ms})
        cur += dur_ms + gap_ms
    return out


def _synth_video_with_acoustic_valleys(
    out_mp4: Path,
    *,
    duration_ms: int = 5000,
    speech_bands: list[tuple[int, int, float, float]],
    fps: int = 25,
) -> Path:
    """合成真实短测试视频：不同时间段填充指定频率与振幅正弦波（带真实静音谷底），用于硬验 RMS 谷底吸附与零爆音微切。"""
    sr = 48000
    n_samples = int(round(duration_ms * sr / 1000.0))
    samples = array.array("h", [0] * n_samples)

    # 先铺极低底噪（-56 dBFS）模拟真实录音室环境
    for i in range(n_samples):
        samples[i] = int(round(32767.0 * 0.0015 * math.sin(2.0 * math.pi * 120.0 * i / sr)))

    # 填充各词段语音能量（边缘加 8ms 包络平滑，模拟真实发声起止）
    for s_ms, e_ms, freq_hz, amp in speech_bands:
        s_idx = max(0, int(round(s_ms * sr / 1000.0)))
        e_idx = min(n_samples, int(round(e_ms * sr / 1000.0)))
        edge = max(1, int(round(0.008 * sr)))
        for i in range(s_idx, e_idx):
            env = 1.0
            if i - s_idx < edge:
                env = (i - s_idx) / float(edge)
            elif e_idx - 1 - i < edge:
                env = (e_idx - 1 - i) / float(edge)
            val = samples[i] + int(round(32767.0 * amp * env * math.sin(2.0 * math.pi * freq_hz * i / sr)))
            samples[i] = max(-32767, min(32767, val))

    wav_path = out_mp4.with_suffix(".src.wav")
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        if struct.pack("=h", 1) != struct.pack("<h", 1):
            samples.byteswap()
        wf.writeframes(samples.tobytes())

    ffmpeg = resolve_media_tool("ffmpeg")
    dur_s = duration_ms / 1000.0
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"testsrc=size=320x180:rate={fps}:duration={dur_s:.3f}",
        "-i",
        str(wav_path),
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-ar",
        "48000",
        "-ac",
        "2",
        "-shortest",
        str(out_mp4),
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60)
    wav_path.unlink(missing_ok=True)
    if proc.returncode != 0 or not out_mp4.is_file():
        raise RuntimeError(f"合成测试视频失败：{proc.stderr}")
    return out_mp4


def _build_valid_handoff(
    *,
    cut_dir: Path,
    video_path: Path,
    srt_path: Path,
    segments: list[dict[str, Any]],
    duration_ms: int,
    project_id: str = "s4_filler_demo",
    cut_name: str = "default",
) -> dict[str, Any]:
    """构造通过 SCHEMA_HANDOFF 强校验的最小完整 handoff.json。"""
    payload: dict[str, Any] = {
        "schema_version": SCHEMA_HANDOFF,
        "created_at": "2026-12-01T10:00:00+08:00",
        "updated_at": "2026-12-01T10:00:00+08:00",
        "producer": {"tool": "cutpoint_lab", "version": "0.1.0", "command": "test"},
        "mode": "from_talkcut",
        "project_id": project_id,
        "cut_name": cut_name,
        "brand_id": None,
        "source": {
            "path": str(video_path),
            "duration_ms": duration_ms,
            "width": 320,
            "height": 180,
            "fps": 25.0,
        },
        "edited": {
            "video_rel_path": video_path.name,
            "srt_rel_path": srt_path.name,
            "sha256": file_sha256(video_path),
            "srt_sha256": file_sha256(srt_path),
            "duration_ms": duration_ms,
            "width": 320,
            "height": 180,
            "fps": 25.0,
        },
        "pacing": {"speed": 1.0, "pitch_preserved": True, "final_duration_ms": duration_ms},
        "chapters": [
            {
                "chapter_id": "ch_01",
                "index": 1,
                "title": "测试章节",
                "short_title": "测试章节",
                "start_ms": 0,
                "end_ms": duration_ms,
                "summary": "",
                "segment_ids": [s["id"] for s in segments],
            }
        ],
        "segments": segments,
        "cuts_ms": [2500],
        "cuts": [{"cut_index": 1, "timeline_ms": 2500, "camera_id": "cam_b", "cut_type": "speaker"}],
        "qc": {
            "machine_qc": {"status": "pass"},
            "semantic_review": {"status": "pending"},
            "copy_confirmation": {"status": "pending"},
            "human_review": {"status": "pending"},
        },
        "fingerprints": {
            "source_sha256": file_sha256(video_path),
            "edited_video_sha256": file_sha256(video_path),
            "transcript_sha256": canonical_sha256({"segments": segments}),
            "handoff_content_sha256": "",
        },
    }
    payload["fingerprints"]["handoff_content_sha256"] = canonical_sha256(
        {k: v for k, v in payload.items() if k != "fingerprints"},
        strip_volatile=True,
    )
    errs = validate_contract(payload, SCHEMA_HANDOFF)
    assert not errs, errs
    return payload


def _build_valid_multicam_plan(video_path: Path, duration_ms: int, project_id: str = "s4_filler_demo") -> dict[str, Any]:
    mid = duration_ms // 2
    plan: dict[str, Any] = {
        "schema_version": SCHEMA_MULTICAM_PLAN,
        "project_id": project_id,
        "cut_name": "default",
        "sync_manifest_sha256": "a" * 64,
        "fps_num": 25,
        "fps_den": 1,
        "output_duration_ms": duration_ms,
        "target_size": [320, 180],
        "package_mode": "trusted-edit",
        "shots": [
            {
                "shot_id": "shot_0001",
                "camera_id": "cam_a",
                "output_start_ms": 0,
                "output_end_ms": mid,
                "sync_mode": "locked",
                "cut_type": "establish",
                "locked_by_human": False,
                "pieces": [
                    {
                        "clip_id": "cam_a_01",
                        "camera_id": "cam_a",
                        "media_path": str(video_path),
                        "output_start_ms": 0,
                        "output_end_ms": mid,
                        "source_start_ms": 0,
                        "source_end_ms": mid,
                        "session_start_ms": 0,
                        "session_end_ms": mid,
                    }
                ],
            },
            {
                "shot_id": "shot_0002",
                "camera_id": "cam_b",
                "output_start_ms": mid,
                "output_end_ms": duration_ms,
                "sync_mode": "locked",
                "cut_type": "speaker",
                "locked_by_human": False,
                "pieces": [
                    {
                        "clip_id": "cam_b_01",
                        "camera_id": "cam_b",
                        "media_path": str(video_path),
                        "output_start_ms": mid,
                        "output_end_ms": duration_ms,
                        "source_start_ms": mid,
                        "source_end_ms": duration_ms,
                        "session_start_ms": mid,
                        "session_end_ms": duration_ms,
                    }
                ],
            },
        ],
        "markers": [{"name": "开场", "output_start_ms": 0, "duration_ms": 400, "color": "BLUE"}],
    }
    errs = validate_contract(plan, SCHEMA_MULTICAM_PLAN)
    assert not errs, errs
    return plan


def _build_valid_camera_plan(duration_ms: int, video_sha: str) -> dict[str, Any]:
    mid = duration_ms // 2
    cam: dict[str, Any] = {
        "schema_version": SCHEMA_CAMERA_PLAN,
        "tier": "light-director",
        "input_video_sha256": video_sha,
        "source_size": [320, 180],
        "target_size": [108, 192],
        "fps": 25.0,
        "duration_ms": duration_ms,
        "shots": [
            {"id": "shot_0001", "start_ms": 0, "end_ms": mid, "mode": "focus", "crop_rect": [20, 0, 100, 180]},
            {"id": "shot_0002", "start_ms": mid, "end_ms": duration_ms, "mode": "wide", "crop_rect": [120, 0, 100, 180]},
        ],
    }
    errs = validate_contract(cam, SCHEMA_CAMERA_PLAN)
    assert not errs, errs
    return cam


class FiveCategoryFillerDetectTests(unittest.TestCase):
    """任务 1：5 大类全口癖识别 + 保护护栏 + safe_audio_cut 安全剪音分级单测。"""

    def test_category1_pause_fillers_and_sentence_final_guard(self) -> None:
        toks = _make_uniform_tokens("啊，", "其实", "呃", "这个", "问题", "额", "但是", "哦，", "然后", "嗯嗯", "很重要")
        hits = detect_detailed(toks)
        hit_texts = [h["text"] for h in hits if h["category"] == "pause_filler"]
        for expected in ("啊，", "呃", "额", "哦，", "嗯嗯"):
            self.assertIn(expected, hit_texts)

        # 句末语气助词「好啊。」「对哦。」必须保护不误删
        self.assertEqual(detect_detailed(_make_uniform_tokens("真好", "啊。")), [])
        self.assertEqual(detect_detailed(_make_uniform_tokens("很对", "哦。")), [])

    def test_category2_stutters_and_prefix_suffix_repeats(self) -> None:
        cases = [
            (["朋友", "就", "就", "就说", "两件事"], "就就"),
            (["那个", "那个时候", "大家", "还不懂"], "那个"),
            (["对，", "春", "春", "江水", "暖"], "春"),
            (["一个人", "从", "从", "从他", "底层"], "从从"),
            (["所以我", "我", "我", "觉得"], "我我"),
            (["其实", "都没", "没", "想清楚"], "没"),
            (["大家", "只是", "只是", "想着"], "只是"),
            (["这个", "这个", "情况", "很明显"], "这个"),
        ]
        for words, expected_cut in cases:
            with self.subTest(words=words):
                hits = detect_detailed(_make_uniform_tokens(*words))
                repeat_hits = [h for h in hits if h["category"] == "repeat_stutter"]
                self.assertTrue(
                    any(h["text"] == expected_cut and h["safe_audio_cut"] for h in repeat_hits),
                    f"未检出预期口吃 {expected_cut!r}，实际命中：{hits}",
                )

    def test_category3_crutch_fillers_and_substantive_guards(self) -> None:
        # 必须精准检出 category="crutch_filler"
        crutch_cases = [
            (_make_uniform_tokens("第二个", "就是说", "赶紧", "买"), "就是说", True, None),
            (_make_uniform_tokens("来", "思考", "的话，", "其实"), "的话，", True, None),
            (_make_uniform_tokens("而", "到", "今年的", "话", "就更加", "严峻"), "的话", False, None),
            (_make_uniform_tokens("出来了", "之后的", "话，", "就", "变了"), "的话", False, None),
            (_make_uniform_tokens("然后", "去年", "经济", "很好"), "然后", True, None),
            (_make_uniform_tokens("然后", "教育", "只是", "其中一个", "赛道"), "然后", True, None),
            (_make_uniform_tokens("大量的", "这个", "码", "农", "找不到工作"), "这个", True, None),
            (_make_uniform_tokens("编程", "的这个", "东西", "出来了"), "这个", False, None),
            (_make_uniform_tokens("这个", "就业率", "已经开始", "下滑", "了"), "这个", True, "名校已经开始。"),
        ]
        for toks, expected_text, expected_audio, prev_seg in crutch_cases:
            with self.subTest(expected_text=expected_text, toks=[t["text"] for t in toks]):
                hits = detect_detailed(toks, prev_segment_text=prev_seg)
                matched = [h for h in hits if h["category"] == "crutch_filler" and h["text"] == expected_text]
                self.assertTrue(matched, f"未命中 crutch_filler {expected_text!r}：{hits}")
                self.assertEqual(matched[0]["safe_audio_cut"], expected_audio)

        # 保护护栏：绝不误伤实词指代、合法叠词、数字与跨词边界
        protected_sentences = [
            ["这就是", "我的", "这个", "判断"],
            ["我看到", "这个", "新闻", "了"],
            ["其实", "那个时候", "非常", "早"],
            ["教育", "只是", "其中一个", "赛道"],
            ["谢", "谢", "大家"],
            ["我们", "慢", "慢", "来"],
            ["将近", "8", "0", "0", "多所"],
            ["各国", "国民", "都很关注"],
            ["各", "国", "国", "民", "都很关注"],
            ["然后", "继续", "往后", "推进"],
            ["他说", "的话", "很有道理"],
            ["我", "能够", "做到", "这一点"],
        ]
        for words in protected_sentences:
            with self.subTest(protected=words):
                hits = detect_detailed(_make_uniform_tokens(*words))
                self.assertEqual(hits, [], f"保护护栏失效，误伤 {words} -> {hits}")

    def test_category4_false_starts(self) -> None:
        # 独立形态与粘连形态均精准检出
        h1 = detect_detailed(_make_uniform_tokens("我当时", "我", "对", "孩子", "讲"))
        self.assertTrue(any(h["category"] == "false_start" and h["text"] == "我" and h["safe_audio_cut"] for h in h1))

        h2 = detect_detailed(_make_uniform_tokens("我当时", "我对", "孩子", "讲"))
        self.assertTrue(any(h["category"] == "false_start" and h["text"] == "我" and not h["safe_audio_cut"] for h in h2))

        h3 = detect_detailed(_make_uniform_tokens("觉得", "就是", "就像", "现在"))
        self.assertTrue(any(h["category"] == "false_start" and h["text"] == "就是" and h["safe_audio_cut"] for h in h3))

        h4 = detect_detailed(_make_uniform_tokens("赚钱", "的就是", "就像", "现在"))
        self.assertTrue(any(h["category"] == "false_start" and h["text"] == "就是" and not h["safe_audio_cut"] for h in h4))

        h5 = detect_detailed(_make_uniform_tokens("想着", "说，", "我", "能够", "大家都在", "赚钱"))
        self.assertTrue(any(h["category"] == "false_start" and h["text"] == "我能够" and h["safe_audio_cut"] for h in h5))

    def test_category5_safe_audio_cut_threshold_140ms(self) -> None:
        toks = _make_tokens(
            [
                ("但是", 0, 300),
                ("呃", 320, 410),   # 90ms < 140ms -> text_only
                ("互联网", 430, 800),
                ("呃", 820, 1020),  # 200ms >= 140ms -> audio_and_text
                ("大厂", 1040, 1400),
            ]
        )
        hits = detect_detailed(toks)
        self.assertEqual(len(hits), 2)
        self.assertFalse(hits[0]["safe_audio_cut"])
        self.assertEqual(hits[0]["cut_mode"], "text_only")
        self.assertEqual(hits[0]["duration_ms"], 90)
        self.assertTrue(hits[1]["safe_audio_cut"])
        self.assertEqual(hits[1]["cut_mode"], "audio_and_text")
        self.assertEqual(hits[1]["duration_ms"], 200)

        # 确认默认 detect(detailed=False) 仍返回精简 4 键以兼容旧调用
        compat = detect(toks)
        self.assertEqual(set(compat[0].keys()), {"start_token", "end_token", "kind", "text"})


class DashuRealCorpusDryRunTests(unittest.TestCase):
    """验收门槛：拿大树真实 cuts/default/handoff.json（以及跨机器内置真实切片 fixture）跑 dry-run 检验。"""

    def test_real_dashu_handoff_dry_run_if_available(self) -> None:
        env_override = os.environ.get("TALKCUT_DASHU_HANDOFF")
        dashu_handoff = (
            Path(env_override).expanduser()
            if env_override
            else (Path.home() / "talkcut-workspace" / "dashu-interview-3min" / "cuts" / "default" / "handoff.json")
        )
        if not dashu_handoff.is_file():
            self.skipTest("本机未挂载大树真实测试语料目录，跳过本机真片 dry-run（内置同构语料测试仍覆盖）")

        report = trim_multicam_fillers(handoff_path=dashu_handoff, dry_run=True)
        self.assertTrue(report["dry_run"])
        self.assertFalse(report["applied"])
        self.assertGreaterEqual(report["raw_audio_hit_count"], 25)
        self.assertGreaterEqual(report["audio_cut_count"], 10)
        self.assertGreater(report["trimmed_total_ms"], 3_000)

        # 如果本地有 edited.mp4，则必须走真实 RMS 谷底吸附与双侧谷峰比可切性门控
        if (dashu_handoff.parent / "edited.mp4").is_file():
            self.assertTrue(report["rms_snapped"])
            self.assertTrue(
                any(c["start_snap_offset_ms"] != 0 or c["end_snap_offset_ms"] != 0 for c in report["cuts"])
            )
            self.assertTrue(
                any(
                    s.get("cut_mode") == "text_only" and s.get("audio_skip_reason") == "coarticulated_no_valley"
                    for s in report["skipped_audio_cuts"]
                ),
                "真实访谈中应将无谷底连读口癖自动降级为 text_only 并记录 coarticulated_no_valley",
            )

        all_audio_texts = [c["text"] for c in report["cuts"]]
        all_item_texts = [it["text"] for c in report["cuts"] for it in c["items"]]
        all_skipped_texts = [s["text"] for s in report["skipped_audio_cuts"]]
        combined_texts = all_audio_texts + all_item_texts + all_skipped_texts

        # 验收点名必检出词：就就就(删前两就)、那个、春、从从、呃、的话、冗余这个、就是说、然后、我能够
        # 其中双侧存在清晰谷底的走音频微切，连读无谷底的自动降级 text_only 保留在 combined_texts
        self.assertTrue(any("就就" in t for t in combined_texts), f"未检出 就就就 口吃：{all_audio_texts}")
        self.assertIn("那个", combined_texts)
        self.assertIn("春", combined_texts)
        self.assertTrue(any("从从" in t for t in combined_texts))
        self.assertTrue(any(t.startswith("呃") for t in combined_texts))
        self.assertTrue(any("的话" in t for t in combined_texts))
        self.assertIn("这个", combined_texts)
        self.assertIn("就是说", combined_texts)
        self.assertIn("然后", combined_texts)
        self.assertIn("我能够", combined_texts)

        # 验收点名零误伤：seg_0010「这个新闻」、seg_0000「第一个判断」、seg_0002「的那个判断」、seg_0016「那个时候」、seg_0035「其中一个」
        seg_hits: dict[str, list[str]] = {}
        for c in report["cuts"]:
            for it in c["items"]:
                seg_hits.setdefault(it["segment_id"], []).append(it["text"])
        self.assertNotIn("seg_0010", seg_hits, "误伤了 '我看到这个新闻了'")
        self.assertNotIn("那个时候", all_item_texts, "误伤了 '那个时候'")
        self.assertNotIn("其中一个", all_item_texts, "误伤了 '其中一个'")
        self.assertNotIn("判断", all_item_texts, "误伤了 '判断'")

        # 确认原 handoff.json 与 edited.mp4 未被 dry-run 修改（不产生 edited.raw.mp4）
        self.assertFalse((dashu_handoff.parent / "edited.raw.mp4").exists())


class EndToEndAudioFillerTrimTests(unittest.TestCase):
    """任务 2：真实合成短音频+视频端到端微切、RMS 谷底吸附、无爆音、全链时间轴重映射与 CLI/Renderer 集成测试。"""

    def test_rms_valley_snap_and_e2e_trim_in_place_and_out_cut(self) -> None:
        with tempfile.TemporaryDirectory(prefix="talkcut_s4_e2e_") as tmp:
            root = Path(tmp)
            proj_dir = root / "workspace" / "demo_proj"
            cut_dir = proj_dir / "cuts" / "default"
            cut_dir.mkdir(parents=True, exist_ok=True)

            # 合成 5000ms 视频，设计真实声学能量谷底：
            #   词1「大家」        100..900ms   (440Hz, 0.45)
            #   静音谷底           900..1080ms  (底噪)
            #   口癖「就就」       1080..1720ms (880Hz, 0.40) -> 故意把 ASR 边界写成 1105..1695ms（偏内 25ms）
            #   静音谷底           1720..1860ms (底噪)
            #   词2「都知道」      1860..2700ms (520Hz, 0.45)
            #   极短黏连「呃」     2720..2810ms (90ms < 140ms -> 必须跳过音频切，仅字幕净化！)
            #   词3「这个判断」    2840..3600ms (480Hz, 0.45 -> 保护护栏绝不切！)
            #   静音谷底           3600..3700ms (底噪)
            #   口癖「就是说」     3700..4200ms (760Hz, 0.40) -> 故意把 ASR 边界写成 3720..4180ms
            #   词4「很关键」      4280..4900ms (500Hz, 0.45)
            video_path = _synth_video_with_acoustic_valleys(
                cut_dir / "edited.mp4",
                duration_ms=5000,
                speech_bands=[
                    (100, 900, 440.0, 0.45),
                    (1080, 1720, 880.0, 0.40),
                    (1860, 2700, 520.0, 0.45),
                    (2720, 2810, 620.0, 0.30),
                    (2840, 3600, 480.0, 0.45),
                    (3700, 4200, 760.0, 0.40),
                    (4280, 4900, 500.0, 0.45),
                ],
            )
            orig_sha = file_sha256(video_path)
            orig_probe = probe_media(video_path)
            orig_dur = int(orig_probe.duration_ms)

            segments = [
                {
                    "id": "seg_0000",
                    "start_ms": 100,
                    "end_ms": 4900,
                    "text": "大家就就就都知道呃这个判断就是说很关键。",
                    "tokens": [
                        {"text": "大家", "start_ms": 100, "end_ms": 900},
                        {"text": "就", "start_ms": 1105, "end_ms": 1400},
                        {"text": "就", "start_ms": 1410, "end_ms": 1695},
                        {"text": "就都知道", "start_ms": 1860, "end_ms": 2700},
                        {"text": "呃", "start_ms": 2720, "end_ms": 2810},  # 90ms < 140ms -> text_only
                        {"text": "这个", "start_ms": 2840, "end_ms": 3180},
                        {"text": "判断", "start_ms": 3200, "end_ms": 3600},
                        {"text": "就是说", "start_ms": 3720, "end_ms": 4180},
                        {"text": "很关键。", "start_ms": 4280, "end_ms": 4900},
                    ],
                }
            ]
            srt_path = cut_dir / "edited.srt"
            srt_path.write_text("1\n00:00:00,100 --> 00:00:04,900\n大家就就就都知道呃这个判断就是说很关键。\n\n", encoding="utf-8")

            handoff = _build_valid_handoff(
                cut_dir=cut_dir,
                video_path=video_path,
                srt_path=srt_path,
                segments=segments,
                duration_ms=orig_dur,
                project_id="demo_proj",
            )
            atomic_write_json(cut_dir / "handoff.json", handoff)
            atomic_write_json(cut_dir / "multicam_plan.json", _build_valid_multicam_plan(video_path, orig_dur, "demo_proj"))
            polish_dir = cut_dir / "polish"
            polish_dir.mkdir(parents=True, exist_ok=True)
            atomic_write_json(polish_dir / "camera_plan.json", _build_valid_camera_plan(orig_dur, orig_sha))

            # --- 1) 先通过 CLI 测试 --out-cut clean --json（绝不改动原 default 目录） ---
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(
                    [
                        "multicam",
                        "trim-fillers",
                        "demo_proj",
                        "--workspace",
                        str(root / "workspace"),
                        "--cut",
                        "default",
                        "--out-cut",
                        "clean",
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)
            cli_payload = json.loads(buf.getvalue())
            self.assertTrue(cli_payload["ok"])
            cli_res = cli_payload["results"][0]
            self.assertTrue(cli_res["applied"])
            self.assertTrue(cli_res["rms_snapped"])
            self.assertEqual(cli_res["audio_cut_count"], 2)       # 「就就」+「就是说」
            self.assertEqual(cli_res["skipped_audio_cut_count"], 1)  # 90ms 「呃」跳过音频切

            # 原 default 目录 100% 未动
            self.assertEqual(file_sha256(video_path), orig_sha)
            self.assertFalse((cut_dir / "edited.raw.mp4").exists())

            # 校验新 cut 目录全部产物
            clean_dir = proj_dir / "cuts" / "clean"
            clean_video = clean_dir / "edited.mp4"
            clean_handoff = read_json(clean_dir / "handoff.json")
            clean_mc = read_json(clean_dir / "multicam_plan.json")
            clean_cam = read_json(clean_dir / "polish" / "camera_plan.json")
            clean_report = read_json(clean_dir / "filler_trim_report.json")
            clean_srt_text = (clean_dir / "edited.srt").read_text(encoding="utf-8")

            self.assertEqual(validate_contract(clean_handoff, SCHEMA_HANDOFF), [])
            self.assertEqual(validate_contract(clean_mc, SCHEMA_MULTICAM_PLAN), [])
            self.assertEqual(validate_contract(clean_cam, SCHEMA_CAMERA_PLAN), [])

            # 时长确实缩短 ~1.1s，且各文件 duration_ms 严丝合缝一致
            clean_probe = probe_media(clean_video)
            self.assertLess(clean_probe.duration_ms, orig_dur - 800)
            self.assertEqual(clean_handoff["edited"]["duration_ms"], clean_probe.duration_ms)
            self.assertEqual(clean_mc["output_duration_ms"], clean_probe.duration_ms)
            self.assertEqual(clean_cam["duration_ms"], clean_probe.duration_ms)
            self.assertEqual(clean_handoff["edited"]["sha256"], file_sha256(clean_video))

            # 校验 RMS 谷底吸附确实将偏置边界向外吸到静音低能区（偏移量 != 0）
            cut0 = clean_report["cuts"][0]
            self.assertLess(cut0["start_snap_offset_ms"], 0, f"应向左吸向 900..1080ms 静音谷底：{cut0}")
            self.assertGreater(cut0["end_snap_offset_ms"], 0, f"应向右吸向 1720..1860ms 静音谷底：{cut0}")

            # 校验文本净化：「就就」「就是说」切掉，90ms「呃」字幕层净化，且保护「这个判断」完好无损
            new_seg_text = clean_handoff["segments"][0]["text"]
            self.assertIn("这个判断", new_seg_text)
            self.assertNotIn("就就", new_seg_text)
            self.assertNotIn("就是说", new_seg_text)
            self.assertNotIn("呃", new_seg_text)
            self.assertIn("这个判断", clean_srt_text)
            self.assertNotIn("就是说", clean_srt_text)

            # 校验音频切点处无咔哒爆音（8ms 交叉淡化后相邻样本无瞬态满幅跳变）
            ffmpeg = resolve_media_tool("ffmpeg")
            pcm_out = clean_dir / "verify_audio.wav"
            subprocess.run(
                [
                    ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
                    "-i", str(clean_video), "-vn", "-ac", "1", "-ar", "48000", "-c:a", "pcm_s16le", str(pcm_out),
                ],
                check=True,
            )
            sampler = WaveRmsSampler(pcm_out)
            # 切点在新时间轴位于 remapper.map_point(cut0.snapped_start_ms)
            remapper = TimelineRemapper([(int(s), int(e)) for s, e in clean_report["keep_intervals"]])
            seam_ms = remapper.map_point(int(cut0["snapped_start_ms"]))
            # 检查切点 ±25ms 窗内相邻样本差值无硬削波阶跃（< 0.5 满幅）
            s_i = max(1, int((seam_ms - 25) * 48))
            e_i = min(len(sampler._samples) - 1, int((seam_ms + 25) * 48))
            max_step = max(abs(sampler._samples[k] - sampler._samples[k - 1]) / 32768.0 for k in range(s_i, e_i))
            self.assertLess(max_step, 0.35, f"切点附近存在疑似爆音阶跃 max_step={max_step:.4f}")

            # --- 2) 原地替换模式：必须自动保留 edited.raw.mp4 备份且不毁源 ---
            inplace_rep = trim_multicam_fillers(handoff_path=cut_dir / "handoff.json", dry_run=False)
            self.assertTrue(inplace_rep["applied"])
            raw_backup = cut_dir / "edited.raw.mp4"
            self.assertTrue(raw_backup.is_file())
            self.assertEqual(file_sha256(raw_backup), orig_sha)
            self.assertNotEqual(file_sha256(cut_dir / "edited.mp4"), orig_sha)
            self.assertEqual(validate_contract(read_json(cut_dir / "handoff.json"), SCHEMA_HANDOFF), [])
            self.assertEqual(validate_contract(read_json(cut_dir / "multicam_plan.json"), SCHEMA_MULTICAM_PLAN), [])
            self.assertEqual(validate_contract(read_json(polish_dir / "camera_plan.json"), SCHEMA_CAMERA_PLAN), [])

    def test_renderer_default_trim_fillers_enabled_and_opt_out(self) -> None:
        with tempfile.TemporaryDirectory(prefix="talkcut_s4_render_") as tmp:
            root = Path(tmp)
            truth = generate_synthetic_multicam_fixture(
                root / "fixture",
                duration_s=4.0,
                fps=25,
                width=160,
                height=90,
                offsets_ms={"cam_a": 0, "cam_b": 200, "cam_c": -100},
                include_color_shift=False,
                include_camera_contamination=False,
                seed=7,
            )
            cam_a_clip = truth["cameras"]["cam_a"]["clips"][0]
            sync_manifest = {
                "schema_version": SCHEMA_MULTICAM_SYNC,
                "project_id": "mc_filler_test",
                "topology": "iso_mics",
                "master_clock": {
                    "reference_audio_path": truth["audio"]["master_mix"],
                    "sample_rate": int(truth["sample_rate"]),
                    "fps_num": 25,
                    "fps_den": 1,
                    "session_duration_ms": int(truth["duration_ms"]),
                },
                "angles": [
                    {
                        "camera_id": "cam_a",
                        "role": "host",
                        "clips": [
                            {
                                "clip_id": cam_a_clip["clip_id"],
                                "path": cam_a_clip["path"],
                                "source_duration_ms": int(cam_a_clip["source_duration_ms"]),
                                "offset_us": int(cam_a_clip["offset_us"]),
                                "session_start_ms": int(cam_a_clip["session_start_ms"]),
                                "session_end_ms": int(cam_a_clip["session_end_ms"]),
                                "reliable": True,
                            }
                        ],
                    }
                ],
                "audio_routing": {
                    "camera_audio_policy": "mute_all_camera_tracks",
                    "program_tracks": [
                        {"track_id": "master", "path": truth["audio"]["master_mix"], "offset_us": 0}
                    ],
                },
            }
            plan = {
                "schema_version": SCHEMA_MULTICAM_PLAN,
                "project_id": "mc_filler_test",
                "cut_name": "default",
                "sync_manifest_sha256": canonical_sha256(sync_manifest, strip_volatile=True),
                "fps_num": 25,
                "fps_den": 1,
                "output_duration_ms": 4000,
                "target_size": [160, 90],
                "package_mode": "trusted-edit",
                "source_spans": [{"start_ms": 0, "end_ms": 4000}],
                "redaction_zones": [],
                "shots": [
                    {
                        "shot_id": "shot_001",
                        "camera_id": "cam_a",
                        "output_start_ms": 0,
                        "output_end_ms": 4000,
                        "sync_mode": "locked",
                        "cut_type": "establish",
                        "locked_by_human": False,
                        "pieces": [
                            {
                                "clip_id": cam_a_clip["clip_id"],
                                "camera_id": "cam_a",
                                "media_path": cam_a_clip["path"],
                                "output_start_ms": 0,
                                "output_end_ms": 4000,
                                "source_start_ms": 0,
                                "source_end_ms": 4000,
                                "session_start_ms": 0,
                                "session_end_ms": 4000,
                            }
                        ],
                    }
                ],
            }
            transcript = Transcript(
                segments=[
                    TranscriptSegment(
                        id="s1",
                        start_ms=100,
                        end_ms=3900,
                        text="第一个就是说核心判断很重要。",
                        tokens=[
                            TranscriptToken(text="第一个", start_ms=100, end_ms=900),
                            TranscriptToken(text="就是说", start_ms=1000, end_ms=1800),
                            TranscriptToken(text="核心判断", start_ms=1900, end_ms=2900),
                            TranscriptToken(text="很重要。", start_ms=3000, end_ms=3900),
                        ],
                    )
                ],
                selected_segment_ids=["s1"],
                duration_ms=4000,
            )

            # 1) 默认开启 trim_fillers=True：自动切掉 800ms「就是说」
            out_on = root / "out_on"
            res_on = render_multicam_video(
                sync_manifest,
                plan,
                out_on / "edited.mp4",
                output_srt=out_on / "edited.srt",
                handoff_out=out_on / "handoff.json",
                transcript=transcript,
                encoder="libx264",
                jobs=1,
            )
            self.assertTrue(res_on["filler_trim"]["enabled"])
            self.assertTrue(res_on["filler_trim"]["applied"])
            self.assertEqual(res_on["filler_trim"]["audio_cut_count"], 1)
            self.assertLess(res_on["duration_ms"], 3500)
            self.assertTrue((out_on / "edited.raw.mp4").is_file())
            self.assertTrue((out_on / "filler_trim_report.json").is_file())
            self.assertNotIn("就是说", (out_on / "edited.srt").read_text(encoding="utf-8"))

            # 2) 显式关闭 trim_fillers=False：保持原始 4000ms 且不生成备份
            out_off = root / "out_off"
            res_off = render_multicam_video(
                sync_manifest,
                plan,
                out_off / "edited.mp4",
                output_srt=out_off / "edited.srt",
                handoff_out=out_off / "handoff.json",
                transcript=transcript,
                encoder="libx264",
                jobs=1,
                trim_fillers=False,
            )
            self.assertFalse(res_off["filler_trim"]["enabled"])
            self.assertFalse(res_off["filler_trim"]["applied"])
            self.assertGreaterEqual(res_off["duration_ms"], 3900)
            self.assertFalse((out_off / "edited.raw.mp4").exists())
            self.assertIn("就是说", (out_off / "edited.srt").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
