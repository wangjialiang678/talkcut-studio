"""广电声学母带（audio_master）、微加速投影（pacing）、handoff v1 与导出回检（export_qa）测试。"""

from __future__ import annotations

import array
import json
import math
import shutil
import subprocess
import tempfile
import unittest
import wave
from pathlib import Path

from cutpoint_lab.contracts import SCHEMA_HANDOFF, file_sha256, read_json, validate_contract
from cutpoint_lab.export.audio_master import (
    AudioMasterConfig,
    assemble_pcm_segments,
    build_pcm_assemble_filtergraph,
    ensure_source_pcm48k,
    master_audio_linear,
    measure_ebur128,
)
from cutpoint_lab.export.handoff import build_handoff_v1, update_handoff_qc, write_handoff_v1
from cutpoint_lab.export.pacing import (
    build_audio_speed_filter,
    build_video_speed_filter,
    project_output_timeline,
    validate_speed,
    validate_speed_with_mode,
    write_retimed_srt,
)
from cutpoint_lab.models import Transcript, TranscriptSegment, TranscriptToken
from cutpoint_lab.quality.export_qa import (
    build_seam_windows,
    check_decode_integrity,
    compare_seam_window,
    concat_wavs_with_silence,
    map_batch_tokens_to_windows,
    run_export_qa,
    verify_seams_with_asr,
)
from cutpoint_lab.studio.workspace import Workspace

HAS_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


def _write_stereo_wav(path: Path, *, duration_s: float, amplitude: float, sr: int = 48000, freq: float = 320.0) -> Path:
    n = int(round(duration_s * sr))
    samples = array.array("h")
    for i in range(n):
        t = i / float(sr)
        # 模拟语音动态（周期性包络 + 谐波），避免稳态正弦过于单调
        env = 0.35 + 0.65 * abs(math.sin(2.0 * math.pi * 1.8 * t))
        v = amplitude * env * (0.7 * math.sin(2.0 * math.pi * freq * t) + 0.3 * math.sin(2.0 * math.pi * (2.5 * freq) * t))
        iv = max(-32767, min(32767, int(v * 32767.0)))
        samples.append(iv)
        samples.append(iv)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(samples.tobytes())
    return path


def _write_mono_16k_wav(path: Path, *, duration_s: float, amplitude: float = 0.2) -> Path:
    sr = 16000
    n = int(round(duration_s * sr))
    samples = array.array("h", (int(amplitude * 32767 * math.sin(2.0 * math.pi * 440.0 * i / sr)) for i in range(n)))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(samples.tobytes())
    return path


def _make_sample_transcript_and_plan() -> tuple[Transcript, dict, dict, dict]:
    segs = [
        TranscriptSegment(
            id="sentence_0001",
            start_ms=1000,
            end_ms=3000,
            text="今天我们聊工程架构。",
            speaker_id="0",
            tokens=[
                TranscriptToken(text="今天", start_ms=1000, end_ms=1500, confidence=0.98),
                TranscriptToken(text="我们", start_ms=1500, end_ms=2000, confidence=0.97),
                TranscriptToken(text="聊工程架构。", start_ms=2000, end_ms=3000, confidence=0.96),
            ],
        ),
        TranscriptSegment(
            id="sentence_0002",
            start_ms=5000,
            end_ms=7000,
            text="好工具是消除返工。",
            speaker_id="1",
            tokens=[
                TranscriptToken(text="好工具", start_ms=5000, end_ms=5800, confidence=0.95),
                TranscriptToken(text="是消除返工。", start_ms=5800, end_ms=7000, confidence=0.99),
            ],
        ),
        TranscriptSegment(
            id="sentence_0002#2",
            start_ms=7400,
            end_ms=8400,
            text="绝不偷懒。",
            speaker_id="1",
            tokens=[
                TranscriptToken(text="绝不", start_ms=7400, end_ms=7900, confidence=0.95),
                TranscriptToken(text="偷懒。", start_ms=7900, end_ms=8400, confidence=0.96),
            ],
        ),
        TranscriptSegment(
            id="sentence_0003",
            start_ms=8800,
            end_ms=10800,
            text="记得自动化回检。",
            speaker_id="0",
            tokens=[
                TranscriptToken(text="记得", start_ms=8800, end_ms=9400, confidence=0.97),
                TranscriptToken(text="自动化回检。", start_ms=9400, end_ms=10800, confidence=0.98),
            ],
        ),
    ]
    tr = Transcript(
        segments=segs,
        selected_segment_ids=[s.id for s in segs],
        source_video="raw.mp4",
        duration_ms=12000,
    )
    clip_plan = {
        "strategy": "hybrid_valley",
        "reordered": False,
        "ranges": [
            {
                "start_ms": 1000,
                "end_ms": 3000,
                "original_start_ms": 1000,
                "original_end_ms": 3000,
                "source_segment_ids": ["sentence_0001"],
                "adjustment_reason": "hybrid_valley",
                "confidence": 0.95,
            },
            {
                "start_ms": 5000,
                "end_ms": 7000,
                "original_start_ms": 5000,
                "original_end_ms": 7000,
                "source_segment_ids": ["sentence_0002"],
                "adjustment_reason": "hybrid_valley",
                "confidence": 0.94,
            },
            {
                "start_ms": 7400,
                "end_ms": 8400,
                "original_start_ms": 7400,
                "original_end_ms": 8400,
                "source_segment_ids": ["sentence_0002#2"],
                "adjustment_reason": "word_cut_split",
                "confidence": 0.92,
            },
            {
                "start_ms": 8800,
                "end_ms": 10800,
                "original_start_ms": 8800,
                "original_end_ms": 10800,
                "source_segment_ids": ["sentence_0003"],
                "adjustment_reason": "gap_compact_intra",
                "confidence": 0.93,
            },
        ],
    }
    content_map = {
        "title": "工程架构实战",
        "summary": "讨论契约与自动回检",
        "topics": [
            {
                "id": "t1",
                "name": "开场与核心判断",
                "segment_ids": ["sentence_0001", "sentence_0002"],
                "summary": "提出核心观点",
                "status": "confirmed",
            },
            {
                "id": "t2",
                "name": "质量闭环",
                "segment_ids": ["sentence_0003"],
                "summary": "自动化回检",
                "status": "confirmed",
            },
        ],
    }
    quotes = {
        "candidates": [
            {
                "id": "q1",
                "segment_id": "sentence_0002",
                "text": "好工具是消除返工。",
                "type": "claim",
                "highlight_keywords": ["消除返工"],
                "score": 0.95,
                "status": "accepted",
            }
        ]
    }
    return tr, clip_plan, content_map, quotes


class PacingAndQaUnitTests(unittest.TestCase):
    def test_audio_filtergraph_clamps_short_fade_and_handles_250_ranges(self) -> None:
        # 15ms 极短片段 fade 自动缩减至 15ms / 3 = 5ms = 0.005000s
        short_graph = build_pcm_assemble_filtergraph([{"start_ms": 0, "end_ms": 15}], fade_ms=6.0)
        self.assertIn("afade=t=in:d=0.005000", short_graph)
        self.assertIn("afade=t=out:st=0.010000:d=0.005000", short_graph)

        # 250 段滤镜图生成无压力，且 speed=1.2 含 atempo
        many = [{"start_ms": i * 100, "end_ms": i * 100 + 80} for i in range(250)]
        graph_250 = build_pcm_assemble_filtergraph(many, fade_ms=6.0, speed=1.2)
        self.assertIn("concat=n=250:v=0:a=1[raw]", graph_250)
        self.assertIn("atempo=1.200000", graph_250)

    def test_pacing_validation_and_single_source_retime_projection(self) -> None:
        self.assertEqual(validate_speed(1.25), 1.25)
        with self.assertRaises(ValueError):
            validate_speed(1.6)
        with self.assertRaises(ValueError):
            validate_speed(0.8)
        with self.assertRaises(ValueError):
            validate_speed_with_mode(1.2, "direct_copy")
        self.assertEqual(validate_speed_with_mode(1.2, None), "reencode")
        self.assertIsNone(build_video_speed_filter(1.0))
        self.assertIn("setpts=(PTS-STARTPTS)/1.250000", build_video_speed_filter(1.25, target_fps=30) or "")
        self.assertIn("atempo=1.250000", build_audio_speed_filter(1.25) or "")

        tr, plan, cmap, quotes = _make_sample_transcript_and_plan()
        tl = project_output_timeline(tr, plan, speed=1.25, content_map=cmap, quote_candidates=quotes)

        # 未加速总长 2000+2000+1000+2000 = 7000ms -> 1.25x 后 = 5600ms
        self.assertEqual(tl["unpaced_duration_ms"], 7000)
        self.assertEqual(tl["duration_ms"], 5600)
        self.assertEqual(len(tl["source_spans"]), 4)
        self.assertEqual(len(tl["cuts"]), 3)
        self.assertEqual(tl["cuts_ms"], [1600, 3200, 4000])
        self.assertEqual([c["kind"] for c in tl["cuts"]], ["sentence_cut", "word_cut", "gap_compact"])
        self.assertEqual(tl["cuts_ms"], [c["timeline_ms"] for c in tl["cuts"]])

        # 说话人比例之和 ≈ 1.0
        ratio_sum = sum(s["ratio"] for s in tl["speakers"])
        self.assertAlmostEqual(ratio_sum, 1.0, places=2)
        self.assertEqual(len(tl["chapters"]), 2)
        self.assertEqual(len(tl["quotes"]), 1)
        self.assertEqual(tl["quotes"][0]["start_ms"], 1600)

        # 导出重定时 SRT 零重叠且与 segments 毫秒一致
        with tempfile.TemporaryDirectory() as tmp:
            srt_path = Path(tmp) / "edited.srt"
            cues = write_retimed_srt(tr, plan, srt_path, speed=1.25)
            self.assertTrue(srt_path.is_file())
            self.assertEqual(len(cues), len(tl["segments"]))
            for cue, seg in zip(cues, tl["segments"]):
                self.assertEqual(cue.start_ms, seg["start_ms"])
                self.assertEqual(cue.end_ms, seg["end_ms"])
            for a, b in zip(cues, cues[1:]):
                self.assertLessEqual(a.end_ms, b.start_ms)

    def test_seam_windows_merge_and_diff_detects_swallowed_and_residual_with_nudge(self) -> None:
        handoff = {
            "edited": {"duration_ms": 10000},
            "cuts": [
                {
                    "cut_index": 0,
                    "timeline_ms": 3000,
                    "kind": "sentence_cut",
                    "source_segment_before": "sentence_0001",
                    "source_segment_after": "sentence_0003",
                    "gap_removed_ms": 2000,
                },
                {
                    "cut_index": 1,
                    "timeline_ms": 4000,
                    "kind": "sentence_cut",
                    "source_segment_before": "sentence_0003",
                    "source_segment_after": "sentence_0004",
                    "gap_removed_ms": 1500,
                },
            ],
            "segments": [
                {
                    "id": "seg_0001",
                    "source_segment_id": "sentence_0001",
                    "start_ms": 1800,
                    "end_ms": 3000,
                    "text": "我们有二十五个案例",
                    "tokens": [
                        {"text": "我们有", "start_ms": 1800, "end_ms": 2200},
                        {"text": "二十五", "start_ms": 2200, "end_ms": 2600},
                        {"text": "个案例", "start_ms": 2600, "end_ms": 3000},
                    ],
                },
                {
                    "id": "seg_0002",
                    "source_segment_id": "sentence_0003",
                    "start_ms": 3000,
                    "end_ms": 4000,
                    "text": "她做得很稳",
                    "tokens": [
                        {"text": "她做的", "start_ms": 3000, "end_ms": 3500},
                        {"text": "很稳", "start_ms": 3500, "end_ms": 4000},
                    ],
                },
                {
                    "id": "seg_0003",
                    "source_segment_id": "sentence_0004",
                    "start_ms": 4000,
                    "end_ms": 5200,
                    "text": "直接上线",
                    "tokens": [{"text": "直接上线", "start_ms": 4000, "end_ms": 5200}],
                },
            ],
        }
        # 相距 1.0s 的两处接缝（±1.5s）自动合并为 1 个窗且保留全部 cut_indices
        windows = build_seam_windows(handoff, window_ms=1500)
        self.assertEqual(len(windows), 1)
        self.assertEqual(windows[0].cut_indices, [0, 1])

        # 情况 A：同音字 + 中文数字差异不误报（25 vs 二十五，他作的 vs 她做的）
        clean_heard = [
            {"text": "我们有25个案例", "start_ms": 1800, "end_ms": 3000},
            {"text": "他作的很稳", "start_ms": 3000, "end_ms": 4000},
            {"text": "直接上线", "start_ms": 4000, "end_ms": 5200},
        ]
        defects_clean, _, _ = compare_seam_window(windows[0], clean_heard, handoff["cuts"])
        self.assertEqual(defects_clean, [])

        # 情况 B：接缝 0 左侧吃掉「案例」(2字) -> error + end_ms:+60；接缝 1 处冒出 2 字残音「那个」 -> warn residual_tail
        buggy_heard = [
            {"text": "我们有25个", "start_ms": 1800, "end_ms": 2700},
            {"text": "他作的很稳", "start_ms": 3000, "end_ms": 3900},
            {"text": "那个", "start_ms": 3950, "end_ms": 4050},
            {"text": "直接上线", "start_ms": 4050, "end_ms": 5200},
        ]
        defects, _, _ = compare_seam_window(windows[0], buggy_heard, handoff["cuts"])
        kinds = {d.kind for d in defects}
        self.assertIn("swallowed_word", kinds)
        self.assertIn("residual_tail", kinds)
        sw = next(d for d in defects if d.kind == "swallowed_word")
        self.assertEqual(sw.severity, "error")
        self.assertEqual(sw.suggest_nudge, {"segment_id": "sentence_0001", "end_ms": 60})

    def test_cloud_batch_silence_concat_maps_tokens_back_to_windows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            w1 = _write_mono_16k_wav(root / "w1.wav", duration_s=1.0)
            w2 = _write_mono_16k_wav(root / "w2.wav", duration_s=1.0)
            batch = root / "batch.wav"
            slots = concat_wavs_with_silence([w1, w2], batch, separator_ms=1200)
            self.assertEqual(slots, [(0, 1000), (2200, 3200)])

            handoff = {
                "edited": {"duration_ms": 10000},
                "cuts": [
                    {"cut_index": 0, "timeline_ms": 1000},
                    {"cut_index": 1, "timeline_ms": 7000},
                ],
                "segments": [],
            }
            windows = build_seam_windows(handoff, window_ms=500)
            # windows[0]: [500, 1500], windows[1]: [6500, 7500]
            batch_tokens = [
                {"text": "前段", "start_ms": 200, "end_ms": 500},
                {"text": "后段", "start_ms": 2400, "end_ms": 2700},
            ]
            mapped = map_batch_tokens_to_windows(batch_tokens, windows, slots)
            self.assertEqual(mapped[0][0]["text"], "前段")
            self.assertEqual(mapped[0][0]["start_ms"], 700)
            self.assertEqual(mapped[1][0]["text"], "后段")
            self.assertEqual(mapped[1][0]["start_ms"], 6700)


@unittest.skipUnless(HAS_FFMPEG, "需要系统安装 ffmpeg/ffprobe 才能运行真实集成测试")
class AudioMasterHandoffQaIntegrationTests(unittest.TestCase):
    def test_ebur128_linear_master_hits_minus16_lufs_and_rejects_silence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. 合成 4 秒约 -26 LUFS 动态音频 -> 真实跑 ensure_source_pcm48k + assemble + master_audio_linear
            src_wav = _write_stereo_wav(root / "src.wav", duration_s=4.0, amplitude=0.10)
            cached_48k = root / "source_48k.wav"
            p1 = ensure_source_pcm48k(src_wav, cached_48k)
            self.assertTrue(p1.is_file())
            mtime1 = p1.stat().st_mtime_ns
            # 二次调用命中 SHA-256 缓存零重解码
            p2 = ensure_source_pcm48k(src_wav, cached_48k)
            self.assertEqual(p2.stat().st_mtime_ns, mtime1)

            assembled = assemble_pcm_segments(
                cached_48k,
                [{"start_ms": 200, "end_ms": 1800}, {"start_ms": 2000, "end_ms": 3600}],
                root / "assembled.wav",
                fade_ms=6.0,
                speed=1.0,
                work_dir=root / "work",
            )
            self.assertTrue((root / "work" / "audio_assemble.ffgraph").is_file())

            out_m4a = root / "master.m4a"
            res = master_audio_linear(
                assembled,
                out_m4a,
                target_duration_s=3.2,
                config=AudioMasterConfig(target_lufs=-16.0, true_peak_dbtp=-3.0),
                work_dir=root / "work",
            )
            self.assertTrue(out_m4a.is_file())
            self.assertGreaterEqual(res.measured_lufs_i, -17.0)
            self.assertLessEqual(res.measured_lufs_i, -15.0)
            self.assertLessEqual(res.measured_true_peak_dbtp, -1.0)
            # 复测真实落盘 m4a
            check_meas = measure_ebur128(out_m4a)
            self.assertGreaterEqual(check_meas.integrated_lufs, -17.0)
            self.assertLessEqual(check_meas.integrated_lufs, -15.0)

            # 2. 纯数字静音必须拒绝盲目放大
            silent_wav = _write_stereo_wav(root / "silent.wav", duration_s=1.5, amplitude=0.0)
            with self.assertRaisesRegex(ValueError, "静音"):
                master_audio_linear(
                    silent_wav,
                    root / "silent.m4a",
                    target_duration_s=1.5,
                    config=AudioMasterConfig(),
                    work_dir=root / "work",
                )

    def test_handoff_v1_contract_validation_and_qa_fast_and_full_real_ffmpeg(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 构造一条响度达标 (-16 LUFS) 的 2.0s 合成 MP4
            wav_2s = _write_stereo_wav(root / "voice.wav", duration_s=2.0, amplitude=0.10)
            m4a_2s = root / "voice_master.m4a"
            master_res = master_audio_linear(
                wav_2s,
                m4a_2s,
                target_duration_s=2.0,
                config=AudioMasterConfig(),
                work_dir=root / "work",
            )
            edited_mp4 = root / "edited.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-nostdin",
                    "-loglevel",
                    "error",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=navy:s=640x360:r=25:d=2.0",
                    "-i",
                    str(m4a_2s),
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    "-color_primaries",
                    "bt709",
                    "-color_trc",
                    "bt709",
                    "-colorspace",
                    "bt709",
                    "-c:a",
                    "copy",
                    "-shortest",
                    str(edited_mp4),
                ],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )

            ws = Workspace(root / "ws")
            proj = ws.create_project("demo-handoff", source_path=edited_mp4, imported_via="cli")
            proj.update_state(
                asr={
                    "mode": "local",
                    "engine": "mlx-qwen3",
                    "model": "0.6b-8bit",
                    "cache_namespace": "local-mlx-qwen3-0.6b-8bit",
                    "language": "zh",
                    "diarize": False,
                }
            )
            tr, plan, cmap, quotes = _make_sample_transcript_and_plan()
            # 调整 plan 区间匹配 2s 合成片（2 段各 1000ms，接缝在 1000ms）
            short_plan = {
                "strategy": "hybrid_valley",
                "ranges": [
                    {"start_ms": 1000, "end_ms": 2000, "original_start_ms": 1000, "original_end_ms": 2000, "source_segment_ids": ["sentence_0001"], "adjustment_reason": "hybrid_valley", "confidence": 0.95},
                    {"start_ms": 5000, "end_ms": 6000, "original_start_ms": 5000, "original_end_ms": 6000, "source_segment_ids": ["sentence_0002"], "adjustment_reason": "hybrid_valley", "confidence": 0.94},
                ],
            }
            srt_path = proj.cut_exports_dir("default") / "edited.srt"
            write_retimed_srt(tr, short_plan, srt_path, speed=1.0)

            # fast QA 实跑正常 MP4
            qa_fast = run_export_qa(edited_mp4, mode="fast")
            self.assertTrue(qa_fast["decode_ok"])
            self.assertTrue(qa_fast["loudness_ok"])
            self.assertTrue(qa_fast["av_sync_ok"])
            self.assertEqual(qa_fast["status"], "pass")

            # 构建并通过 contracts.validate_contract 强校验 talkcut.handoff/v1
            handoff = build_handoff_v1(
                proj,
                cut="default",
                edited_transcript=tr,
                clip_plan=short_plan,
                output_video=edited_mp4,
                output_srt=srt_path,
                speed=1.0,
                audio_master=master_res,
                qa_fast_result=qa_fast,
                content_map=cmap,
                quote_candidates=quotes,
            )
            self.assertEqual(validate_contract(handoff, SCHEMA_HANDOFF), [])
            self.assertEqual(handoff["edited"]["sha256"], file_sha256(edited_mp4))
            self.assertEqual(len(handoff["source_spans"]), 2)
            self.assertEqual(len(handoff["cuts"]), 1)
            self.assertEqual(handoff["cuts"][0]["kind"], "sentence_cut")
            self.assertEqual(handoff["cuts_ms"], [1000])
            self.assertEqual(len(handoff["speakers"]), 2)
            self.assertEqual(len(handoff["chapters"]), 1)
            self.assertEqual(len(handoff["quotes"]), 1)

            ver_path = proj.cut_exports_dir("default") / "handoff-20261130.json"
            latest_path = proj.cut_dir("default") / "handoff.json"
            write_handoff_v1(handoff, ver_path, latest_path)
            self.assertTrue(ver_path.is_file())
            self.assertTrue(latest_path.is_file())

            # full QA（云端单次批处理 mock AsrRunner）+ 原子更新 handoff 四态 QC
            class FakeCloudAsr:
                def __init__(self) -> None:
                    self.calls = 0

                def transcribe(self, media_path: Path, run_root: Path, *, source_video: str) -> dict:
                    self.calls += 1
                    return {
                        "transcript": {
                            "segments": [
                                {
                                    "id": "s1",
                                    "start_ms": 0,
                                    "end_ms": 2000,
                                    "text": "今天我们好工具是消除返工",
                                    "tokens": [
                                        {"text": "今天", "start_ms": 0, "end_ms": 500},
                                        {"text": "我们", "start_ms": 500, "end_ms": 1000},
                                        {"text": "好工具", "start_ms": 1000, "end_ms": 1800},
                                        {"text": "是消除返工", "start_ms": 1800, "end_ms": 2000},
                                    ],
                                }
                            ]
                        }
                    }

            fake_cloud = FakeCloudAsr()
            qa_full = run_export_qa(edited_mp4, handoff=handoff, mode="full", asr_runner=fake_cloud)
            self.assertEqual(fake_cloud.calls, 1)
            self.assertEqual(qa_full["status"], "pass")
            self.assertEqual(qa_full["seam_asr"]["windows_checked"], 1)

            updated_ho = update_handoff_qc(
                latest_path,
                machine_qc=qa_full,
                semantic_review={"status": "pass", "issues": []},
            )
            self.assertEqual(validate_contract(updated_ho, SCHEMA_HANDOFF), [])
            self.assertEqual(read_json(latest_path)["qc"]["semantic_review"]["status"], "pass")

            # 损坏/截断 MP4 通过 -xerror 必须被拦下
            corrupt_mp4 = root / "corrupt.mp4"
            raw_bytes = edited_mp4.read_bytes()
            corrupt_mp4.write_bytes(raw_bytes[: len(raw_bytes) // 3])
            dec = check_decode_integrity(corrupt_mp4)
            self.assertFalse(dec["decode_ok"])


if __name__ == "__main__":
    unittest.main()
