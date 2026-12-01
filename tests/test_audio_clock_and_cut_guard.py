from __future__ import annotations

import json
import math
import shutil
import struct
import subprocess
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

from cutpoint_lab.features import (
    AudioFrame,
    extract_audio,
    load_rms_frames,
    probe_audio_start_offset_ms,
)
from cutpoint_lab.models import Transcript, TranscriptSegment, TranscriptToken, VadData
from cutpoint_lab.paper_edit.state import (
    apply_editor_rows,
    build_plan_from_editor_rows,
    build_plan_from_selection,
    segment_subsplits,
)
from cutpoint_lab.studio.asr_runner import Qwen3AsrRunner
from cutpoint_lab.studio.plans import build_ordered_plan
from cutpoint_lab.video_exporter import export_video_plan


def _write_tone_burst_wav(
    path: Path,
    *,
    duration_s: float = 2.0,
    burst_start_s: float = 0.5,
    burst_end_s: float = 0.6,
    sample_rate: int = 16000,
    freq_hz: float = 1000.0,
) -> None:
    total = int(round(duration_s * sample_rate))
    samples: list[int] = []
    for index in range(total):
        t = index / sample_rate
        if burst_start_s <= t < burst_end_s:
            samples.append(int(0.8 * 32767 * math.sin(2.0 * math.pi * freq_hz * t)))
        else:
            samples.append(0)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))


def _case_a_transcript() -> Transcript:
    """还原专题案例 A（句首「然后」+ 句中连读「呢」+ 句尾「啊」+ 前后相邻句）。"""
    return Transcript(
        source_video="case_a.mp4",
        duration_ms=10500,
        selected_segment_ids=["sentence_0001", "sentence_0002", "sentence_0003"],
        segments=[
            TranscriptSegment(
                id="sentence_0001",
                start_ms=5000,
                end_ms=6100,
                text="大家好",
                tokens=[
                    TranscriptToken(text="大家", start_ms=5000, end_ms=5500),
                    TranscriptToken(text="好", start_ms=5500, end_ms=6100),
                ],
            ),
            TranscriptSegment(
                id="sentence_0002",
                start_ms=6200,
                end_ms=8500,
                text="然后我们今天呢是第四课啊",
                tokens=[
                    TranscriptToken(text="然后", start_ms=6200, end_ms=6400),
                    TranscriptToken(text="我们今天", start_ms=6400, end_ms=6880),
                    TranscriptToken(text="呢", start_ms=6880, end_ms=7120),
                    TranscriptToken(text="是", start_ms=7120, end_ms=7720),
                    TranscriptToken(text="第四课", start_ms=7720, end_ms=8200),
                    TranscriptToken(text="啊", start_ms=8200, end_ms=8500),
                ],
            ),
            TranscriptSegment(
                id="sentence_0003",
                start_ms=8650,
                end_ms=9600,
                text="下面开始",
                tokens=[
                    TranscriptToken(text="下面", start_ms=8650, end_ms=9100),
                    TranscriptToken(text="开始", start_ms=9100, end_ms=9600),
                ],
            ),
        ],
    )


def _frames_with_valleys(
    *,
    duration_ms: int = 10500,
    frame_ms: int = 20,
    low_ranges: list[tuple[int, int]],
    speech_db: float = -8.0,
    valley_db: float = -42.0,
) -> list[AudioFrame]:
    frames: list[AudioFrame] = []
    for start in range(0, duration_ms, frame_ms):
        end = start + frame_ms
        is_low = any(start >= lo and end <= hi for lo, hi in low_ranges)
        frames.append(AudioFrame(start_ms=start, end_ms=end, rms_db=valley_db if is_low else speech_db))
    return frames


class AudioClockAlignmentTests(unittest.TestCase):
    @unittest.skipUnless(
        shutil.which("ffmpeg") and shutil.which("ffprobe"),
        "requires real ffmpeg and ffprobe",
    )
    def test_extract_audio_aligns_positive_150ms_mp4_audio_offset_within_20ms(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            beep_wav = root / "beep.wav"
            _write_tone_burst_wav(
                beep_wav,
                duration_s=2.0,
                burst_start_s=0.5,
                burst_end_s=0.6,
            )
            offset_mp4 = root / "offset_150ms.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-y",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=black:s=320x240:r=25:d=2.5",
                    "-itsoffset",
                    "0.150",
                    "-i",
                    str(beep_wav),
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    "-c:a",
                    "aac",
                    "-ar",
                    "48000",
                    "-shortest",
                    str(offset_mp4),
                ],
                check=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )

            offset_ms = probe_audio_start_offset_ms(offset_mp4)
            # AAC 含 ~21ms priming 帧，stream start_time 约 +129ms（正偏移）
            self.assertGreaterEqual(offset_ms, 100)
            self.assertLessEqual(offset_ms, 170)

            extracted_wav = root / "extracted.wav"
            extract_audio(offset_mp4, extracted_wav)

            frames = load_rms_frames(extracted_wav, frame_ms=10)
            loud = [frame for frame in frames if frame.rms_db > -20.0]
            self.assertTrue(loud, "expected extracted wav to preserve tone burst energy")
            burst_start_ms = loud[0].start_ms
            burst_end_ms = loud[-1].end_ms
            # 视频展示时间下 tone burst 位于 [650ms, 750ms]，允许 ±20ms
            self.assertLessEqual(abs(burst_start_ms - 650), 20)
            self.assertLessEqual(abs(burst_end_ms - 750), 20)
            # 原本未对齐位置 [500ms, 600ms] 应为静音
            unaligned_window = [
                frame.rms_db for frame in frames if 500 <= frame.start_ms and frame.end_ms <= 600
            ]
            self.assertTrue(unaligned_window)
            self.assertLess(max(unaligned_window), -30.0)

    @unittest.skipUnless(
        shutil.which("ffmpeg") and shutil.which("ffprobe"),
        "requires real ffmpeg and ffprobe",
    )
    def test_extract_audio_and_probe_handle_pure_audio_and_no_audio_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pure_wav = root / "pure.wav"
            _write_tone_burst_wav(pure_wav, duration_s=1.5, burst_start_s=0.5, burst_end_s=0.6)

            self.assertEqual(probe_audio_start_offset_ms(pure_wav), 0)
            out_wav = root / "pure_out.wav"
            extract_audio(pure_wav, out_wav)
            loud = [frame for frame in load_rms_frames(out_wav, frame_ms=10) if frame.rms_db > -20.0]
            self.assertTrue(loud)
            self.assertLessEqual(abs(loud[0].start_ms - 500), 20)
            self.assertLessEqual(abs(loud[-1].end_ms - 600), 20)

            video_only = root / "video_only.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=black:s=160x120:r=10:d=0.5",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    str(video_only),
                ],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            self.assertEqual(probe_audio_start_offset_ms(video_only), 0)
            with self.assertRaises(subprocess.CalledProcessError):
                extract_audio(video_only, root / "video_only.wav")

            self.assertEqual(probe_audio_start_offset_ms(root / "does_not_exist.mp4"), 0)

    def test_extract_audio_retries_without_filter_only_on_aresample_filter_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out_wav = root / "fallback.wav"
            calls: list[list[str]] = []

            def fake_run(cmd, **kwargs):
                calls.append(list(cmd))
                if "-af" in cmd:
                    raise subprocess.CalledProcessError(
                        1,
                        cmd,
                        output=b"",
                        stderr=b"No such filter: 'aresample'",
                    )
                _write_tone_burst_wav(out_wav, duration_s=0.5, burst_start_s=0.1, burst_end_s=0.2)
                return subprocess.CompletedProcess(cmd, 0, b"", b"")

            with (
                patch("cutpoint_lab.features.shutil.which", return_value="/usr/bin/ffmpeg"),
                patch("cutpoint_lab.features.subprocess.run", side_effect=fake_run),
            ):
                extract_audio(root / "in.mp4", out_wav)

            self.assertEqual(len(calls), 2)
            self.assertIn("-af", calls[0])
            self.assertIn("aresample=async=1:first_pts=0", calls[0])
            self.assertNotIn("-af", calls[1])

    @unittest.skipUnless(
        shutil.which("ffmpeg") and shutil.which("ffprobe"),
        "requires real ffmpeg and ffprobe",
    )
    def test_dashscope_prepare_audio_uses_aresample_and_aligns_positive_150ms_mp4(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            beep_wav = root / "beep.wav"
            _write_tone_burst_wav(
                beep_wav,
                duration_s=2.0,
                burst_start_s=0.5,
                burst_end_s=0.6,
            )
            offset_mp4 = root / "offset_150ms.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-y",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=black:s=320x240:r=25:d=2.5",
                    "-itsoffset",
                    "0.150",
                    "-i",
                    str(beep_wav),
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    "-c:a",
                    "aac",
                    "-ar",
                    "48000",
                    "-shortest",
                    str(offset_mp4),
                ],
                check=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )

            run_root = root / "asr_run"
            run_root.mkdir(parents=True, exist_ok=True)
            captured_cmds: list[list[str]] = []
            real_run = subprocess.run

            def spy_run(cmd, *args, **kwargs):
                captured_cmds.append(list(cmd))
                return real_run(cmd, *args, **kwargs)

            runner = Qwen3AsrRunner()
            with patch("cutpoint_lab.studio.asr_runner.subprocess.run", side_effect=spy_run):
                m4a_path = runner._prepare_audio(offset_mp4, run_root)

            self.assertTrue(m4a_path.exists())
            self.assertEqual(m4a_path.suffix, ".m4a")
            self.assertEqual(len(captured_cmds), 1)
            self.assertIn("-af", captured_cmds[0])
            self.assertIn("aresample=async=1:first_pts=0", captured_cmds[0])

            # 将生成的 .m4a 直接解码为 WAV（不加额外 aresample 滤镜），验证其自身已对齐视频 t=0
            decoded_wav = root / "decoded_asr.wav"
            subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-y",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-i",
                    str(m4a_path),
                    "-ac",
                    "1",
                    "-ar",
                    "16000",
                    "-sample_fmt",
                    "s16",
                    str(decoded_wav),
                ],
                check=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            frames = load_rms_frames(decoded_wav, frame_ms=10)
            loud = [frame for frame in frames if frame.rms_db > -20.0]
            self.assertTrue(loud, "expected prepared m4a to preserve tone burst energy")
            burst_start_ms = loud[0].start_ms
            burst_end_ms = loud[-1].end_ms
            self.assertLessEqual(abs(burst_start_ms - 650), 25)
            self.assertLessEqual(abs(burst_end_ms - 750), 25)
            unaligned_window = [
                frame.rms_db for frame in frames if 500 <= frame.start_ms and frame.end_ms <= 600
            ]
            self.assertTrue(unaligned_window)
            self.assertLess(max(unaligned_window), -30.0)

    @unittest.skipUnless(
        shutil.which("ffmpeg") and shutil.which("ffprobe"),
        "requires real ffmpeg and ffprobe",
    )
    def test_dashscope_prepare_audio_uses_hide_banner_and_does_not_retry_hard_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            video_only = root / "video_only.mp4"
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
                    "color=c=black:s=160x120:r=10:d=0.5",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    str(video_only),
                ],
                check=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )

            run_root = root / "asr_no_audio"
            run_root.mkdir(parents=True, exist_ok=True)
            captured_cmds: list[list[str]] = []
            real_run = subprocess.run

            def spy_run(cmd, *args, **kwargs):
                captured_cmds.append(list(cmd))
                return real_run(cmd, *args, **kwargs)

            runner = Qwen3AsrRunner()
            with patch("cutpoint_lab.studio.asr_runner.subprocess.run", side_effect=spy_run):
                with self.assertRaises(RuntimeError):
                    runner._prepare_audio(video_only, run_root)

            # 无音轨属于硬错误：加 -hide_banner -loglevel error 后不应因横幅 libavfilter 误重试
            self.assertEqual(len(captured_cmds), 1)
            self.assertIn("-hide_banner", captured_cmds[0])
            self.assertIn("-loglevel", captured_cmds[0])
            self.assertEqual(
                captured_cmds[0][captured_cmds[0].index("-loglevel") + 1],
                "error",
            )

        # 确认真实滤镜不支持错误仍可正常回退无滤镜重试
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run_root = root / "asr_filter_fallback"
            run_root.mkdir(parents=True, exist_ok=True)
            fallback_calls: list[list[str]] = []

            def fake_run(cmd, *args, **kwargs):
                fallback_calls.append(list(cmd))
                if "-af" in cmd:
                    return subprocess.CompletedProcess(
                        cmd, 1, stdout="", stderr="No such filter: 'aresample'"
                    )
                Path(cmd[-1]).write_bytes(b"fake-m4a")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            runner = Qwen3AsrRunner()
            with (
                patch("cutpoint_lab.studio.asr_runner._resolve_ffmpeg", return_value="ffmpeg"),
                patch("cutpoint_lab.studio.asr_runner.subprocess.run", side_effect=fake_run),
            ):
                out_m4a = runner._prepare_audio(root / "in.mp4", run_root)

            self.assertTrue(out_m4a.exists())
            self.assertEqual(len(fallback_calls), 2)
            self.assertIn("-af", fallback_calls[0])
            self.assertNotIn("-af", fallback_calls[1])

    @unittest.skipUnless(
        shutil.which("ffmpeg") and shutil.which("ffprobe"),
        "requires real ffmpeg and ffprobe",
    )
    def test_multi_segment_reencode_preserves_200ms_delayed_audio_sync(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sr = 48000
            duration_s = 4.5
            total = int(round(duration_s * sr))
            samples: list[int] = []
            # 音轨内两段 100ms 1kHz 脉冲：[0.50, 0.60]s 与 [2.80, 2.90]s
            # 叠加 +200ms itsoffset 后，在视频展示时间中位于 [700, 800]ms 与 [3000, 3100]ms
            for index in range(total):
                t = index / sr
                if (0.50 <= t < 0.60) or (2.80 <= t < 2.90):
                    samples.append(int(0.8 * 32767 * math.sin(2.0 * math.pi * 1000.0 * t)))
                else:
                    samples.append(0)
            src_wav = root / "two_bursts.wav"
            with wave.open(str(src_wav), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(sr)
                wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))

            delayed_mp4 = root / "delayed_200ms.mp4"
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
                    "color=c=black:s=320x240:r=25:d=4.8",
                    "-itsoffset",
                    "0.200",
                    "-i",
                    str(src_wav),
                    "-c:v",
                    "libx264",
                    "-preset",
                    "ultrafast",
                    "-pix_fmt",
                    "yuv420p",
                    "-c:a",
                    "aac",
                    "-ar",
                    "48000",
                    "-ac",
                    "2",
                    "-shortest",
                    str(delayed_mp4),
                ],
                check=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )

            # 源视频音轨确有正偏移（+200ms 扣除 ~21ms AAC priming 约 +179ms）
            self.assertGreaterEqual(probe_audio_start_offset_ms(delayed_mp4), 150)

            out_mp4 = root / "multi_reencode.mp4"
            clip_plan = {
                "ranges": [
                    {"start_ms": 0, "end_ms": 1500},
                    {"start_ms": 2500, "end_ms": 4000},
                ]
            }
            export_video_plan(
                delayed_mp4,
                clip_plan,
                out_mp4,
                mode="reencode",
                encoder="libx264",
            )

            probe = subprocess.run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-show_streams",
                    "-of",
                    "json",
                    str(out_mp4),
                ],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            streams = json.loads(probe.stdout).get("streams", [])
            video_start_ms = 0
            for stream in streams:
                if stream.get("codec_type") == "video" and stream.get("start_time") is not None:
                    video_start_ms = round(float(stream["start_time"]) * 1000)
                    break

            decoded_wav = root / "exported_check.wav"
            extract_audio(out_mp4, decoded_wav)
            frames = load_rms_frames(decoded_wav, frame_ms=10)

            # 按 20ms 间隔聚合成脉冲区
            bursts: list[list[int]] = []
            for frame in frames:
                if frame.rms_db > -20.0:
                    if not bursts or frame.start_ms > bursts[-1][1] + 20:
                        bursts.append([frame.start_ms, frame.end_ms])
                    else:
                        bursts[-1][1] = frame.end_ms

            self.assertEqual(len(bursts), 2, f"expected 2 bursts in exported audio, got {bursts}")
            # 首段脉冲相对视频 t=0 必须仍落在 ~700ms（不得被 asetpts 提前至 ~500ms）
            first_rel_start_ms = bursts[0][0] - video_start_ms
            self.assertLessEqual(abs(first_rel_start_ms - 700), 30, f"bursts={bursts}, video_start={video_start_ms}")
            # 旧 Bug 位置 [480, 620]ms 必须保持静音
            early_bug_window = [
                frame.rms_db
                for frame in frames
                if (video_start_ms + 480) <= frame.start_ms and frame.end_ms <= (video_start_ms + 620)
            ]
            self.assertTrue(early_bug_window)
            self.assertLess(max(early_bug_window), -30.0)
            # 第二段脉冲（原视频 3000ms -> 第二段起 2500ms -> 拼在 1500ms 之后 => 约 2000ms）
            second_rel_start_ms = bursts[1][0] - video_start_ms
            self.assertLessEqual(abs(second_rel_start_ms - 2000), 60, f"bursts={bursts}, video_start={video_start_ms}")


class HeadTailCutGuardTests(unittest.TestCase):
    def test_delete_head_token_blocks_padding_and_allows_in_window_valley_tuning(self):
        transcript = _case_a_transcript()
        rows = [
            {"id": "sentence_0001", "checked": True, "text": "大家好"},
            {
                "id": "sentence_0002",
                "checked": True,
                "cuts": [{"start_token": 0, "end_token": 0, "mode": "audio_cut"}],
            },
            {"id": "sentence_0003", "checked": False, "text": "下面开始"},
        ]
        # 6000-6200 是已删「然后」之前的深静音（绝对不可回退侵入）；
        # 6540-6580 是「然后」与「我们今天」之间的真实声学深谷（应在 [6400, 6600] 窗内微调命中）；
        # 8580-8760 是句尾静音谷。
        frames = _frames_with_valleys(
            low_ranges=[(4800, 4940), (6000, 6200), (6540, 6580), (8580, 8760)]
        )

        # 1. token_padding
        edited_tp, plan_tp = build_plan_from_editor_rows(
            transcript,
            rows,
            strategy="token_padding",
        )
        seg2 = next(seg for seg in edited_tp.segments if seg.id == "sentence_0002")
        self.assertEqual(seg2.explicit_start_floor_ms, 6400)
        self.assertIsNone(seg2.explicit_end_ceiling_ms)
        self.assertEqual(len(plan_tp["ranges"]), 2)
        r1_tp, r2_tp = plan_tp["ranges"]
        self.assertEqual(r1_tp["source_segment_ids"], ["sentence_0001"])
        self.assertEqual(r2_tp["source_segment_ids"], ["sentence_0002"])
        self.assertLessEqual(r1_tp["end_ms"], 6200)
        self.assertGreaterEqual(r2_tp["start_ms"], 6400)

        # 2. hybrid_valley：既绝不回退侵入 [6200, 6400)，又能在 [6400, 6600] 窗内吸附至 6540-6580 真实谷底
        _, plan_hv = build_plan_from_editor_rows(
            transcript,
            rows,
            strategy="hybrid_valley",
            frames=frames,
        )
        self.assertEqual(len(plan_hv["ranges"]), 2)
        r1_hv, r2_hv = plan_hv["ranges"]
        self.assertLessEqual(r1_hv["end_ms"], 6200)
        self.assertGreaterEqual(r2_hv["start_ms"], 6400)
        self.assertGreaterEqual(r2_hv["start_ms"], 6540)
        self.assertLessEqual(r2_hv["start_ms"], 6580)
        self.assertEqual(r2_hv["adjustment_reason"], "hybrid_valley")

        # 3. build_ordered_plan（token_padding 与 hybrid_valley 均不侵入）
        ordered_tp = build_ordered_plan(
            edited_tp,
            [{"purpose": "body", "segment_ids": ["sentence_0002"]}],
            strategy="token_padding",
        )
        self.assertGreaterEqual(ordered_tp["ranges"][0]["start_ms"], 6400)

        ordered_hv = build_ordered_plan(
            edited_tp,
            [{"purpose": "body", "segment_ids": ["sentence_0002"]}],
            strategy="hybrid_valley",
            frames=frames,
        )
        self.assertGreaterEqual(ordered_hv["ranges"][0]["start_ms"], 6540)
        self.assertLessEqual(ordered_hv["ranges"][0]["start_ms"], 6580)

        # 4. build_plan_from_selection 带 order（重排/逐句组）也不侵入
        _, ordered_sel = build_plan_from_selection(
            transcript,
            {"rows": rows, "order": ["sentence_0001", "sentence_0002"]},
            strategy="hybrid_valley",
            frames=frames,
        )
        self.assertLessEqual(ordered_sel["ranges"][0]["end_ms"], 6200)
        self.assertGreaterEqual(ordered_sel["ranges"][1]["start_ms"], 6400)

        # 5. vad_snap 也不跨已删句首词合并两句
        vad = VadData(
            duration_ms=10500,
            speech_intervals=[
                {"start_ms": 5000, "end_ms": 6100},
                {"start_ms": 6200, "end_ms": 8500},
            ],
        )
        _, plan_vad = build_plan_from_editor_rows(
            transcript,
            rows,
            strategy="vad_snap",
            vad=vad,
        )
        self.assertEqual(len(plan_vad["ranges"]), 2)
        self.assertGreaterEqual(plan_vad["ranges"][1]["start_ms"], 6400)

    def test_delete_tail_token_blocks_post_roll_across_strategies_and_ordered_plan(self):
        transcript = _case_a_transcript()
        rows = [
            {"id": "sentence_0001", "checked": False, "text": "大家好"},
            {
                "id": "sentence_0002",
                "checked": True,
                "cuts": [{"start_token": 5, "end_token": 5, "mode": "force_audio_cut"}],
            },
            {"id": "sentence_0003", "checked": True, "text": "下面开始"},
        ]
        # 8120-8160 是「第四课」与已删尾词「啊」之前的真实声学谷底；8520-8640 是「啊」之后的静音（不可向后侵入）
        frames = _frames_with_valleys(
            low_ranges=[(6000, 6140), (8120, 8160), (8520, 8640), (9700, 9900)]
        )

        edited_tp, plan_tp = build_plan_from_editor_rows(
            transcript,
            rows,
            strategy="token_padding",
        )
        seg2 = next(seg for seg in edited_tp.segments if seg.id == "sentence_0002")
        self.assertEqual(seg2.explicit_end_ceiling_ms, 8200)
        self.assertIsNone(seg2.explicit_start_floor_ms)
        self.assertEqual(len(plan_tp["ranges"]), 2)
        r2_tp, r3_tp = plan_tp["ranges"]
        self.assertLessEqual(r2_tp["end_ms"], 8200)
        self.assertGreaterEqual(r3_tp["start_ms"], 8500)

        _, plan_hv = build_plan_from_editor_rows(
            transcript,
            rows,
            strategy="hybrid_valley",
            frames=frames,
        )
        self.assertEqual(len(plan_hv["ranges"]), 2)
        r2_hv, r3_hv = plan_hv["ranges"]
        self.assertLessEqual(r2_hv["end_ms"], 8200)
        self.assertGreaterEqual(r2_hv["end_ms"], 8120)
        self.assertLessEqual(r2_hv["end_ms"], 8160)
        self.assertGreaterEqual(r3_hv["start_ms"], 8500)

        ordered_tp = build_ordered_plan(
            edited_tp,
            [{"purpose": "body", "segment_ids": ["sentence_0002"]}],
            strategy="token_padding",
        )
        self.assertLessEqual(ordered_tp["ranges"][0]["end_ms"], 8200)

        ordered_hv = build_ordered_plan(
            edited_tp,
            [{"purpose": "body", "segment_ids": ["sentence_0002"]}],
            strategy="hybrid_valley",
            frames=frames,
        )
        self.assertLessEqual(ordered_hv["ranges"][0]["end_ms"], 8200)
        self.assertGreaterEqual(ordered_hv["ranges"][0]["end_ms"], 8120)

    def test_trim_head_and_tail_records_explicit_guards(self):
        transcript = _case_a_transcript()
        rows = [
            {
                "id": "sentence_0002",
                "checked": True,
                "trim": {"start_token": 1, "end_token": 4},
            }
        ]
        edited, plan = build_plan_from_editor_rows(transcript, rows, strategy="token_padding")
        seg = next(item for item in edited.segments if item.id == "sentence_0002")
        self.assertEqual(seg.explicit_start_floor_ms, 6400)
        self.assertEqual(seg.explicit_end_ceiling_ms, 8200)
        self.assertGreaterEqual(plan["ranges"][0]["start_ms"], 6400)
        self.assertLessEqual(plan["ranges"][0]["end_ms"], 8200)

    def test_explicit_bounds_are_clamped_when_deleted_tokens_overlap_kept_tokens(self):
        transcript = Transcript(
            source_video="overlap.mp4",
            duration_ms=4000,
            selected_segment_ids=["s1"],
            segments=[
                TranscriptSegment(
                    id="s1",
                    start_ms=1000,
                    end_ms=2200,
                    text="然后保留啊",
                    tokens=[
                        TranscriptToken(text="然后", start_ms=1000, end_ms=1260),
                        TranscriptToken(text="保留", start_ms=1200, end_ms=1800),
                        TranscriptToken(text="啊", start_ms=1750, end_ms=2100),
                    ],
                )
            ],
        )
        edited = apply_editor_rows(
            transcript,
            [
                {
                    "id": "s1",
                    "checked": True,
                    "cuts": [
                        {"start_token": 0, "end_token": 0},
                        {"start_token": 2, "end_token": 2},
                    ],
                }
            ],
        )
        seg = edited.segments[0]
        # explicit_start_floor_ms 不大于保留首词 start_ms；explicit_end_ceiling_ms 不小于保留尾词 end_ms
        self.assertEqual(seg.explicit_start_floor_ms, 1200)
        self.assertEqual(seg.explicit_end_ceiling_ms, 1800)

    def test_hybrid_valley_locks_start_floor_when_no_valley_exists_in_start_window(self):
        transcript = _case_a_transcript()
        rows = [
            {
                "id": "sentence_0002",
                "checked": True,
                "cuts": [{"start_token": 0, "end_token": 0}],
            }
        ]
        # 仅在已删词前（6000-6200）和句尾（8580-8760）有静音，[6400, 6600] 持续高能无谷底
        frames = _frames_with_valleys(low_ranges=[(6000, 6200), (8580, 8760)])
        _, plan = build_plan_from_editor_rows(
            transcript,
            rows,
            strategy="hybrid_valley",
            frames=frames,
        )
        cut = plan["ranges"][0]
        self.assertEqual(cut["start_ms"], 6400)
        self.assertGreater(cut["end_ms"], 8500)
        self.assertEqual(cut["adjustment_reason"], "hybrid_valley")


class SubtitleOnlyContractTests(unittest.TestCase):
    def test_subtitle_only_keeps_audio_continuous_and_hides_word_in_text(self):
        transcript = _case_a_transcript()
        rows_no_cut = [{"id": "sentence_0002", "checked": True}]
        rows_sub_only = [
            {
                "id": "sentence_0002",
                "checked": True,
                "cuts": [{"start_token": 2, "end_token": 2, "mode": "subtitle_only"}],
            }
        ]
        frames = _frames_with_valleys(low_ranges=[(6000, 6120), (8580, 8760)])

        _, plan_baseline_tp = build_plan_from_editor_rows(
            transcript, rows_no_cut, strategy="token_padding"
        )
        edited_sub, plan_sub_tp = build_plan_from_editor_rows(
            transcript, rows_sub_only, strategy="token_padding"
        )

        self.assertEqual(segment_subsplits(edited_sub), {})
        seg2 = next(seg for seg in edited_sub.segments if seg.id == "sentence_0002")
        self.assertEqual(seg2.text, "然后我们今天是第四课啊")
        # 音频 token 保持完整连续，不拆分、不缩窄音频边界
        self.assertEqual(len(seg2.tokens), 6)
        self.assertIsNone(seg2.explicit_start_floor_ms)
        self.assertIsNone(seg2.explicit_end_ceiling_ms)
        self.assertEqual(plan_sub_tp["ranges"], plan_baseline_tp["ranges"])

        _, plan_baseline_hv = build_plan_from_editor_rows(
            transcript, rows_no_cut, strategy="hybrid_valley", frames=frames
        )
        _, plan_sub_hv = build_plan_from_editor_rows(
            transcript, rows_sub_only, strategy="hybrid_valley", frames=frames
        )
        self.assertEqual(plan_sub_hv["ranges"], plan_baseline_hv["ranges"])

        ordered_sub = build_ordered_plan(
            edited_sub,
            [{"purpose": "body", "segment_ids": ["sentence_0002"]}],
            strategy="token_padding",
        )
        self.assertEqual(len(ordered_sub["ranges"]), 1)
        self.assertEqual(ordered_sub["ranges"][0]["source_segment_ids"], ["sentence_0002"])

    def test_subtitle_only_cleans_leading_and_duplicate_punctuation(self):
        transcript = Transcript(
            source_video="punct.mp4",
            duration_ms=5000,
            selected_segment_ids=["p1", "p2"],
            segments=[
                TranscriptSegment(
                    id="p1",
                    start_ms=100,
                    end_ms=1500,
                    text="然后，我们今天呢，讲第四课。",
                    tokens=[
                        TranscriptToken(text="然后", start_ms=100, end_ms=300),
                        TranscriptToken(text="，", start_ms=300, end_ms=340),
                        TranscriptToken(text="我们今天", start_ms=340, end_ms=700),
                        TranscriptToken(text="，", start_ms=700, end_ms=740),
                        TranscriptToken(text="呢", start_ms=740, end_ms=900),
                        TranscriptToken(text="，", start_ms=900, end_ms=940),
                        TranscriptToken(text="讲第四课。", start_ms=940, end_ms=1500),
                    ],
                ),
                TranscriptSegment(
                    id="p2",
                    start_ms=2000,
                    end_ms=3500,
                    text="我们今天呢，讲什么呢？",
                    tokens=[
                        TranscriptToken(text="我们今天", start_ms=2000, end_ms=2400),
                        TranscriptToken(text="呢", start_ms=2400, end_ms=2550),
                        TranscriptToken(text="，", start_ms=2550, end_ms=2600),
                        TranscriptToken(text="讲什么", start_ms=2600, end_ms=3100),
                        TranscriptToken(text="呢", start_ms=3100, end_ms=3300),
                        TranscriptToken(text="？", start_ms=3300, end_ms=3500),
                    ],
                ),
            ],
        )

        edited = apply_editor_rows(
            transcript,
            [
                {
                    "id": "p1",
                    "checked": True,
                    "cuts": [
                        {"start_token": 0, "end_token": 0, "mode": "subtitle_only"},
                        {"start_token": 4, "end_token": 4, "mode": "subtitle_only"},
                    ],
                },
                {
                    "id": "p2",
                    "checked": True,
                    "text": "我们今天，讲啥呢？",
                    "cuts": [
                        {"start_token": 1, "end_token": 1, "mode": "subtitle_only"},
                    ],
                },
            ],
        )

        self.assertEqual(segment_subsplits(edited), {})
        # 孤立前导"，"被清除，重复"，，"被折叠为单个"，"
        self.assertEqual(edited.segments[0].text, "我们今天，讲第四课。")
        # 句末保留的同名"呢"不被误删，同时保留行级改字"什么->啥"
        self.assertEqual(edited.segments[1].text, "我们今天，讲啥呢？")

    def test_mixed_head_audio_cut_and_mid_subtitle_only_cut(self):
        transcript = _case_a_transcript()
        rows = [
            {
                "id": "sentence_0002",
                "checked": True,
                "cuts": [
                    {"start_token": 0, "end_token": 0, "mode": "audio_cut"},
                    {"start_token": 2, "end_token": 2, "mode": "subtitle_only"},
                ],
            }
        ]
        edited, plan = build_plan_from_editor_rows(transcript, rows, strategy="token_padding")
        self.assertEqual(segment_subsplits(edited), {})
        seg2 = next(seg for seg in edited.segments if seg.id == "sentence_0002")
        self.assertEqual(seg2.text, "我们今天是第四课啊")
        self.assertEqual(seg2.explicit_start_floor_ms, 6400)
        self.assertEqual(len(plan["ranges"]), 1)
        self.assertGreaterEqual(plan["ranges"][0]["start_ms"], 6400)
        self.assertGreaterEqual(plan["ranges"][0]["end_ms"], 8500)

    def test_snapped_cut_bounds_never_eat_short_edge_tokens_or_invert_order(self):
        # 首保留词「好」仅 50ms（[300, 350]），尾保留词「呢」仅 50ms（[700, 750]）；
        # 若相邻删词携带越界 snapped 坐标（360 / 690），必须拒绝/夹紧避免吃光短词或造成 token 倒挂。
        transcript = Transcript(
            source_video="short_edge.mp4",
            duration_ms=2000,
            selected_segment_ids=["s1"],
            segments=[
                TranscriptSegment(
                    id="s1",
                    start_ms=0,
                    end_ms=1000,
                    text="嗯好今天呢啊",
                    tokens=[
                        TranscriptToken(text="嗯", start_ms=0, end_ms=300),
                        TranscriptToken(text="好", start_ms=300, end_ms=350),
                        TranscriptToken(text="今天", start_ms=350, end_ms=700),
                        TranscriptToken(text="呢", start_ms=700, end_ms=750),
                        TranscriptToken(text="啊", start_ms=750, end_ms=1000),
                    ],
                )
            ],
        )
        edited, plan = build_plan_from_editor_rows(
            transcript,
            [
                {
                    "id": "s1",
                    "checked": True,
                    "cuts": [
                        {
                            "start_token": 0,
                            "end_token": 0,
                            "mode": "audio_cut",
                            "snapped_start_ms": 0,
                            "snapped_end_ms": 360,
                        },
                        {
                            "start_token": 4,
                            "end_token": 4,
                            "mode": "audio_cut",
                            "snapped_start_ms": 690,
                            "snapped_end_ms": 1000,
                        },
                    ],
                }
            ],
            strategy="token_padding",
        )
        seg = edited.segments[0]
        self.assertEqual([tok.text for tok in seg.tokens], ["好", "今天", "呢"])
        # 绝不吃光首/尾短词，也绝不出现 audio_tokens[0].start_ms > audio_tokens[1].start_ms
        self.assertLessEqual(seg.tokens[0].start_ms, seg.tokens[0].end_ms - 20)
        self.assertLessEqual(seg.tokens[0].start_ms, seg.tokens[1].start_ms)
        self.assertGreaterEqual(seg.tokens[-1].end_ms, seg.tokens[-1].start_ms + 20)
        self.assertGreaterEqual(seg.tokens[-1].end_ms, seg.tokens[-2].end_ms)
        self.assertEqual((seg.start_ms, seg.end_ms), (300, 750))
        self.assertGreaterEqual(plan["ranges"][0]["start_ms"], 300)
        self.assertLessEqual(plan["ranges"][0]["end_ms"], 750)

        # 重叠词场景：第一词 [300, 420]、第二词 [340, 600]，snapped_end_ms=360 虽满足 <= 400 但大于第二词 start_ms=340，必须拦下防倒挂
        overlap_tr = Transcript(
            source_video="overlap_snap.mp4",
            duration_ms=1500,
            selected_segment_ids=["s2"],
            segments=[
                TranscriptSegment(
                    id="s2",
                    start_ms=0,
                    end_ms=900,
                    text="嗯我们讲",
                    tokens=[
                        TranscriptToken(text="嗯", start_ms=0, end_ms=300),
                        TranscriptToken(text="我们", start_ms=300, end_ms=420),
                        TranscriptToken(text="讲", start_ms=340, end_ms=600),
                    ],
                )
            ],
        )
        edited_ov = apply_editor_rows(
            overlap_tr,
            [
                {
                    "id": "s2",
                    "checked": True,
                    "cuts": [
                        {
                            "start_token": 0,
                            "end_token": 0,
                            "mode": "audio_cut",
                            "snapped_start_ms": 0,
                            "snapped_end_ms": 360,
                        }
                    ],
                }
            ],
        )
        seg_ov = edited_ov.segments[0]
        self.assertLessEqual(seg_ov.tokens[0].start_ms, seg_ov.tokens[1].start_ms)
        self.assertEqual(seg_ov.tokens[0].start_ms, 300)

        # 合法空隙吸附仍正常生效
        gap_tr = Transcript(
            source_video="gap_snap.mp4",
            duration_ms=1500,
            selected_segment_ids=["s3"],
            segments=[
                TranscriptSegment(
                    id="s3",
                    start_ms=0,
                    end_ms=1000,
                    text="嗯好今天啊",
                    tokens=[
                        TranscriptToken(text="嗯", start_ms=0, end_ms=240),
                        TranscriptToken(text="好", start_ms=300, end_ms=400),
                        TranscriptToken(text="今天", start_ms=420, end_ms=700),
                        TranscriptToken(text="啊", start_ms=760, end_ms=1000),
                    ],
                )
            ],
        )
        edited_gap = apply_editor_rows(
            gap_tr,
            [
                {
                    "id": "s3",
                    "checked": True,
                    "cuts": [
                        {
                            "start_token": 0,
                            "end_token": 0,
                            "mode": "audio_cut",
                            "snapped_start_ms": 0,
                            "snapped_end_ms": 270,
                        },
                        {
                            "start_token": 3,
                            "end_token": 3,
                            "mode": "audio_cut",
                            "snapped_start_ms": 730,
                            "snapped_end_ms": 1000,
                        },
                    ],
                }
            ],
        )
        seg_gap = edited_gap.segments[0]
        self.assertEqual((seg_gap.start_ms, seg_gap.end_ms), (270, 730))
        self.assertEqual(seg_gap.tokens[0].start_ms, 270)
        self.assertEqual(seg_gap.tokens[-1].end_ms, 730)

    def test_edited_text_insertions_preserved_with_subtitle_only_and_audio_cuts(self):
        # 1. subtitle_only + 句中/句首/句尾新增字必须完整保留
        tr_sub = Transcript(
            source_video="insert_sub.mp4",
            duration_ms=5000,
            selected_segment_ids=["s1", "s2"],
            segments=[
                TranscriptSegment(
                    id="s1",
                    start_ms=100,
                    end_ms=1500,
                    text="我们今天呢讲第四课",
                    tokens=[
                        TranscriptToken(text="我们今天", start_ms=100, end_ms=500),
                        TranscriptToken(text="呢", start_ms=500, end_ms=700),
                        TranscriptToken(text="讲", start_ms=700, end_ms=950),
                        TranscriptToken(text="第四课", start_ms=950, end_ms=1500),
                    ],
                ),
                TranscriptSegment(
                    id="s2",
                    start_ms=2000,
                    end_ms=3500,
                    text="我们今天呢，讲什么呢？",
                    tokens=[
                        TranscriptToken(text="我们今天", start_ms=2000, end_ms=2400),
                        TranscriptToken(text="呢", start_ms=2400, end_ms=2550),
                        TranscriptToken(text="，", start_ms=2550, end_ms=2600),
                        TranscriptToken(text="讲什么", start_ms=2600, end_ms=3100),
                        TranscriptToken(text="呢", start_ms=3100, end_ms=3300),
                        TranscriptToken(text="？", start_ms=3300, end_ms=3500),
                    ],
                ),
            ],
        )
        edited_sub = apply_editor_rows(
            tr_sub,
            [
                {
                    "id": "s1",
                    "checked": True,
                    "text": "各位，我们今天讲的是第四课吧！",
                    "cuts": [{"start_token": 1, "end_token": 1, "mode": "subtitle_only"}],
                },
                {
                    "id": "s2",
                    "checked": True,
                    "text": "我们今天先，讲啥呢？",
                    "cuts": [{"start_token": 1, "end_token": 1, "mode": "subtitle_only"}],
                },
            ],
        )
        self.assertEqual(edited_sub.segments[0].text, "各位，我们今天讲的是第四课吧！")
        # 在已删首个「呢」处插字「先」时，不得把句尾保留的第二个「呢」误替换成「先」
        self.assertEqual(edited_sub.segments[1].text, "我们今天先，讲啥呢？")

        # 2. 句中物理 audio_cut 拆成双子段时，各自位置的新增字精确投影且不跨段重复
        tr_split = Transcript(
            source_video="insert_split.mp4",
            duration_ms=4000,
            selected_segment_ids=["s3", "s4"],
            segments=[
                TranscriptSegment(
                    id="s3",
                    start_ms=100,
                    end_ms=1600,
                    text="我们今天呃开始讲第四课",
                    tokens=[
                        TranscriptToken(text="我们今天", start_ms=100, end_ms=500),
                        TranscriptToken(text="呃", start_ms=520, end_ms=720),
                        TranscriptToken(text="开始", start_ms=740, end_ms=1000),
                        TranscriptToken(text="讲", start_ms=1000, end_ms=1200),
                        TranscriptToken(text="第四课", start_ms=1200, end_ms=1600),
                    ],
                ),
                TranscriptSegment(
                    id="s4",
                    start_ms=2000,
                    end_ms=3200,
                    text="今天我们呃讲课",
                    tokens=[
                        TranscriptToken(text="今天", start_ms=2000, end_ms=2300),
                        TranscriptToken(text="我们", start_ms=2300, end_ms=2600),
                        TranscriptToken(text="呃", start_ms=2620, end_ms=2820),
                        TranscriptToken(text="讲课", start_ms=2840, end_ms=3200),
                    ],
                ),
            ],
        )
        edited_split = apply_editor_rows(
            tr_split,
            [
                {
                    "id": "s3",
                    "checked": True,
                    "text": "各位，我们今天开始先讲第四课吧！",
                    "cuts": [{"start_token": 1, "end_token": 1, "mode": "audio_cut"}],
                },
                {
                    "id": "s4",
                    "checked": True,
                    "text": "今天我们一起讲课",
                    "cuts": [{"start_token": 2, "end_token": 2, "mode": "audio_cut"}],
                },
            ],
        )
        by_id = {seg.id: seg.text for seg in edited_split.segments}
        self.assertEqual(by_id["s3"], "各位，我们今天")
        self.assertEqual(by_id["s3#2"], "开始先讲第四课吧！")
        self.assertEqual(by_id["s4"] + by_id["s4#2"], "今天我们一起讲课")


if __name__ == "__main__":
    unittest.main()
