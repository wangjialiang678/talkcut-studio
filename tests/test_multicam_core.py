"""多机位核心引擎（timebase / sync / activity / privacy / director）全量单元与集成测试。

全部合成音频与视频夹具均使用纯 Python 标准库（`wave` / `math` / `random`）+ `ffmpeg` 在
`tempfile.TemporaryDirectory` 中生成，严守 Layer 1 零重依赖隔离红线。
"""

from __future__ import annotations

import array
from fractions import Fraction
import hashlib
import math
import os
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
import wave

from cutpoint_lab.contracts import (
    SCHEMA_MULTICAM_PLAN,
    SCHEMA_MULTICAM_SYNC,
    validate_contract,
)
from cutpoint_lab.models import Transcript, TranscriptSegment
from cutpoint_lab.multicam.activity import (
    ActivitySegment,
    analyze_iso_activity,
    analyze_transcript_activity,
    extract_speaker_activity,
)
from cutpoint_lab.multicam.director import (
    MulticamDirectorPolicy,
    apply_shot_override,
    build_multicam_plan,
)
from cutpoint_lab.multicam.privacy import (
    DEFAULT_REDACTION_KEYWORDS,
    PrivacyGateError,
    assert_publish_privacy_safe,
    get_forbidden_reaction_ranges,
    scan_redaction_candidates,
    update_redaction_zone,
)
from cutpoint_lab.multicam.sync import (
    AudioTrackInput,
    CameraAngleInput,
    _build_iso_sync_ref_wav,
    _order_and_guard_angle_clips,
    _sync_single_clip,
    _wide_coarse_scan_candidates,
    estimate_window_offset_us,
    read_pcm16_window,
    sync_multicam_sources,
)
from cutpoint_lab.multicam.timebase import (
    SyncAnchor,
    clamp_source_window,
    estimate_drift_ppm_from_anchors,
    fps_fraction,
    frames_to_ms,
    interpolate_offset_us,
    is_interval_overlapping_any,
    max_drift_error_ms,
    max_piece_duration_for_drift_budget,
    ms_to_frames,
    resolve_angle_clip_at_session,
    resolve_rational_fps,
    session_to_source_ms,
)
from cutpoint_lab.prep.probe import resolve_media_tool


# ============ 纯 stdlib 合成语音与 MP4 测试夹具辅助 ============


def _synth_speech_like_samples(
    duration_s: float,
    *,
    sr: int = 16000,
    active_windows_s: list[tuple[float, float]],
    seed: int = 101,
    amplitude: float = 0.45,
    base_pitch_hz: float = 145.0,
) -> list[float]:
    """生成宽带类语音波形（多谐波 + 随机调制音节包络 + 辅音宽带噪声），互相关峰极锐利。"""

    n = int(round(duration_s * sr))
    out = [0.0] * n
    rng = random.Random(seed)

    # 预先生成 25ms 随机音节调制与音高漂移，确保整段波形非周期、唯一互相关峰
    step = max(1, sr // 40)
    n_blocks = (n + step - 1) // step
    block_gain = [rng.uniform(0.18, 1.0) if rng.random() > 0.12 else 0.03 for _ in range(n_blocks)]
    block_f0 = [base_pitch_hz * rng.uniform(0.85, 1.25) for _ in range(n_blocks)]
    block_noise = [rng.uniform(0.15, 0.55) for _ in range(n_blocks)]

    for ws, we in active_windows_s:
        i0 = max(0, int(round(ws * sr)))
        i1 = min(n, int(round(we * sr)))
        phase = 0.0
        for i in range(i0, i1):
            b = i // step
            f0 = block_f0[b]
            phase += 2.0 * math.pi * f0 / sr
            voiced = (
                0.50 * math.sin(phase)
                + 0.30 * math.sin(2.0 * phase + 0.4)
                + 0.20 * math.sin(3.0 * phase + 1.1)
                + 0.12 * math.sin(5.0 * phase + 0.7)
            )
            consonant = rng.uniform(-1.0, 1.0) * block_noise[b]
            # 窗边缘 15ms 软斜坡防爆音
            fade = 1.0
            edge = int(0.015 * sr)
            if i - i0 < edge:
                fade = (i - i0) / float(max(1, edge))
            elif i1 - i < edge:
                fade = (i1 - i) / float(max(1, edge))
            out[i] += amplitude * block_gain[b] * fade * (0.65 * voiced + 0.35 * consonant)
    return out


def _write_wav_mono_16k(path: Path, samples: list[float], *, sr: int = 16000) -> Path:
    pcm = array.array("h")
    for v in samples:
        clamped = max(-1.0, min(1.0, float(v)))
        pcm.append(int(round(clamped * 32767.0)))
    if sys.byteorder != "little":
        pcm.byteswap()
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())
    return path


def _shift_and_drift_samples(
    ref_samples: list[float],
    *,
    sr: int = 16000,
    offset_s: float = 0.0,
    drift_ppm: float = 0.0,
    out_duration_s: float | None = None,
    noise_level: float = 0.002,
    seed: int = 7,
) -> list[float]:
    """按精确公式 `t_session = offset_s + t_source * (1 + drift_ppm * 1e-6)` 采样源机位波形。

    满足 `offset_us(t_session) = t_session - t_source = offset_0 + (drift_ppm * 1e-6) * t_source`。
    """

    dur_s = out_duration_s if out_duration_s is not None else len(ref_samples) / float(sr)
    n_out = int(round(dur_s * sr))
    n_ref = len(ref_samples)
    rate = 1.0 + drift_ppm * 1e-6
    rng = random.Random(seed)
    out = [0.0] * n_out
    for i in range(n_out):
        t_src = i / float(sr)
        t_sess = offset_s + t_src * rate
        ref_idx = t_sess * sr
        lo = int(math.floor(ref_idx))
        if 0 <= lo < n_ref - 1:
            frac = ref_idx - lo
            val = ref_samples[lo] * (1.0 - frac) + ref_samples[lo + 1] * frac
        elif lo == n_ref - 1:
            val = ref_samples[lo]
        else:
            val = 0.0
        out[i] = val + (rng.uniform(-noise_level, noise_level) if noise_level > 0 else 0.0)
    return out


def _make_synthetic_mp4(
    out_mp4: Path,
    *,
    duration_s: float,
    audio_wav: Path | None,
    color: str = "0x1e293b",
    fps: int = 25,
    size: str = "320x180",
) -> Path:
    ffmpeg = resolve_media_tool("ffmpeg")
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
        f"color=c={color}:s={size}:r={fps}:d={duration_s:.3f}",
    ]
    if audio_wav is not None:
        cmd.extend(["-i", str(audio_wav), "-map", "0:v:0", "-map", "1:a:0", "-c:a", "aac", "-b:a", "128k"])
    else:
        cmd.extend(["-map", "0:v:0", "-an"])
    cmd.extend(
        [
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-shortest",
            str(out_mp4),
        ]
    )
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60)
    if proc.returncode != 0 or not out_mp4.exists():
        raise RuntimeError(f"生成测试 MP4 失败：{proc.stderr}")
    return out_mp4


def _mock_sync_manifest(
    *,
    duration_ms: int = 30000,
    cam_b_gaps: list[list[int]] | None = None,
    cam_a_clips: list[dict] | None = None,
    cam_a_drift_ppm: float = 0.0,
    include_wide: bool = True,
) -> dict:
    """构建纯数据结构 `talkcut.multicam_sync/v1`（用于快速确定性测试导播逻辑）。"""

    if cam_a_clips is None:
        anchors = [
            {
                "session_ms": 0,
                "source_ms": 0,
                "offset_us": 0,
                "confidence": 0.99,
                "peak_ratio": 12.0,
                "reliable": True,
                "manual": False,
            },
            {
                "session_ms": duration_ms,
                "source_ms": max(0, int(round(duration_ms * (1.0 - cam_a_drift_ppm * 1e-6)))),
                "offset_us": int(round(duration_ms * cam_a_drift_ppm * 1e-3)),
                "confidence": 0.99,
                "peak_ratio": 12.0,
                "reliable": True,
                "manual": False,
            },
        ]
        cam_a_clips = [
            {
                "clip_id": "cam_a_01",
                "path": "cam_a_01.mp4",
                "source_duration_ms": duration_ms + 5000,
                "width": 1920,
                "height": 1080,
                "fps_num": 25,
                "fps_den": 1,
                "fps": 25.0,
                "is_vfr": False,
                "hdr_kind": "sdr",
                "has_audio": True,
                "offset_us": 0,
                "drift_ppm": cam_a_drift_ppm,
                "session_start_ms": 0,
                "session_end_ms": duration_ms,
                "reliable": True,
                "anchors": anchors,
                "warnings": [],
            }
        ]

    if cam_b_gaps:
        # 根据 gap 拆分 cam_b 分卷
        b_clips = []
        cursor = 0
        for idx, (gs, ge) in enumerate(cam_b_gaps, start=1):
            if gs > cursor:
                b_clips.append(
                    {
                        "clip_id": f"cam_b_{idx:02d}",
                        "path": f"cam_b_{idx:02d}.mp4",
                        "source_duration_ms": gs - cursor,
                        "width": 1920,
                        "height": 1080,
                        "fps_num": 25,
                        "fps_den": 1,
                        "offset_us": cursor * 1000,
                        "drift_ppm": 0.0,
                        "session_start_ms": cursor,
                        "session_end_ms": gs,
                        "reliable": True,
                        "anchors": [],
                    }
                )
            cursor = max(cursor, ge)
        if cursor < duration_ms:
            idx = len(b_clips) + 1
            b_clips.append(
                {
                    "clip_id": f"cam_b_{idx:02d}",
                    "path": f"cam_b_{idx:02d}.mp4",
                    "source_duration_ms": duration_ms - cursor,
                    "width": 1920,
                    "height": 1080,
                    "fps_num": 25,
                    "fps_den": 1,
                    "offset_us": cursor * 1000,
                    "drift_ppm": 0.0,
                    "session_start_ms": cursor,
                    "session_end_ms": duration_ms,
                    "reliable": True,
                    "anchors": [],
                }
            )
    else:
        b_clips = [
            {
                "clip_id": "cam_b_01",
                "path": "cam_b_01.mp4",
                "source_duration_ms": duration_ms + 5000,
                "width": 1920,
                "height": 1080,
                "fps_num": 25,
                "fps_den": 1,
                "offset_us": 0,
                "drift_ppm": 0.0,
                "session_start_ms": 0,
                "session_end_ms": duration_ms,
                "reliable": True,
                "anchors": [],
            }
        ]

    angles = [
        {
            "camera_id": "cam_a",
            "role": "host",
            "speaker_id": "host",
            "priority": 0,
            "width": 1920,
            "height": 1080,
            "fps_num": 25,
            "fps_den": 1,
            "clips": cam_a_clips,
            "coverage_gaps_ms": [],
        },
        {
            "camera_id": "cam_b",
            "role": "guest",
            "speaker_id": "guest",
            "priority": 1,
            "width": 1920,
            "height": 1080,
            "fps_num": 25,
            "fps_den": 1,
            "clips": b_clips,
            "coverage_gaps_ms": list(cam_b_gaps or []),
        },
    ]
    if include_wide:
        angles.append(
            {
                "camera_id": "cam_c",
                "role": "wide",
                "speaker_id": None,
                "priority": 2,
                "width": 1920,
                "height": 1080,
                "fps_num": 25,
                "fps_den": 1,
                "clips": [
                    {
                        "clip_id": "cam_c_01",
                        "path": "cam_c_01.mp4",
                        "source_duration_ms": duration_ms + 5000,
                        "width": 1920,
                        "height": 1080,
                        "fps_num": 25,
                        "fps_den": 1,
                        "offset_us": 0,
                        "drift_ppm": 0.0,
                        "session_start_ms": 0,
                        "session_end_ms": duration_ms,
                        "reliable": True,
                        "anchors": [],
                    }
                ],
                "coverage_gaps_ms": [],
            }
        )

    manifest = {
        "schema_version": SCHEMA_MULTICAM_SYNC,
        "project_id": "test_multicam",
        "topology": "iso_mics",
        "master_clock": {
            "reference_audio_path": "ref.wav",
            "sample_rate": 48000,
            "fps_num": 25,
            "fps_den": 1,
            "session_duration_ms": duration_ms,
        },
        "angles": angles,
        "audio_routing": {
            "mode": "iso_mics",
            "camera_audio_policy": "sync_only",
            "program_tracks": [
                {"track_id": "a1_host", "path": "mic_host.wav", "role": "host", "speaker_id": "host", "offset_us": 0},
                {"track_id": "a2_guest", "path": "mic_guest.wav", "role": "guest", "speaker_id": "guest", "offset_us": 0},
            ],
        },
        "warnings": [],
    }
    assert validate_contract(manifest, SCHEMA_MULTICAM_SYNC) == []
    return manifest


# ============ 1. Timebase 测试 ============


class MulticamTimebaseTests(unittest.TestCase):
    def test_rational_fps_and_frame_conversions(self) -> None:
        self.assertEqual(resolve_rational_fps(23.976), (24000, 1001))
        self.assertEqual(resolve_rational_fps(29.97), (30000, 1001))
        self.assertEqual(resolve_rational_fps(59.94), (60000, 1001))
        self.assertEqual(resolve_rational_fps(25.0), (25, 1))
        self.assertEqual(resolve_rational_fps((50, 2)), (25, 1))
        self.assertEqual(resolve_rational_fps(Fraction(30000, 1001)), (30000, 1001))
        self.assertEqual(fps_fraction(24000, 1001), Fraction(24000, 1001))

        self.assertEqual(ms_to_frames(1000, 25, 1), 25)
        self.assertEqual(frames_to_ms(25, 25, 1), 1000)
        # 29.97fps 下 1001 秒恰好 30000 帧
        self.assertEqual(ms_to_frames(1_001_000, 30000, 1001), 30000)
        self.assertEqual(frames_to_ms(30000, 30000, 1001), 1_001_000)

    def test_drift_estimation_and_piecewise_interpolation(self) -> None:
        # 50 ppm 线性漂移 + 1 个不可靠离群锚点
        anchors = [
            SyncAnchor(session_ms=0, source_ms=0, offset_us=1_000_000, confidence=0.95, peak_ratio=10.0, reliable=True),
            SyncAnchor(session_ms=600_000, source_ms=598_970, offset_us=1_030_000, confidence=0.95, peak_ratio=10.0, reliable=True),
            SyncAnchor(session_ms=1_200_000, source_ms=1_198_940, offset_us=1_060_000, confidence=0.95, peak_ratio=10.0, reliable=True),
            SyncAnchor(session_ms=900_000, source_ms=0, offset_us=9_999_999, confidence=0.10, peak_ratio=1.0, reliable=False),
        ]
        ppm = estimate_drift_ppm_from_anchors(anchors)
        self.assertAlmostEqual(ppm, 50.0, places=2)

        clip = {"offset_us": 1_000_000, "anchors": [a.to_dict() for a in anchors]}
        self.assertEqual(interpolate_offset_us(clip, 300_000), 1_015_000)
        src_ms, off_us = session_to_source_ms(clip, 300_000)
        self.assertEqual(off_us, 1_015_000)
        self.assertEqual(src_ms, 298_985)

        # 误差上界与重锚预算检查
        self.assertAlmostEqual(max_drift_error_ms(50.0, 20_000), 0.5, places=6)
        budget_ms = max_piece_duration_for_drift_budget(3000.0, max_error_ms=12.0)
        self.assertEqual(budget_ms, 8000)
        self.assertLessEqual(max_drift_error_ms(3000.0, budget_ms), 12.0 + 1e-6)

        # 辅助区间工具
        self.assertEqual(clamp_source_window(-50, 500, 2000), (0, 500))
        self.assertEqual(clamp_source_window(1800, 500, 2000), (1500, 2000))
        self.assertTrue(is_interval_overlapping_any(100, 200, [[150, 300]]))
        self.assertFalse(is_interval_overlapping_any(100, 150, [[150, 300]]))

        angle = {
            "clips": [
                {"clip_id": "c1", "session_start_ms": 0, "session_end_ms": 5000},
                {"clip_id": "c2", "session_start_ms": 8000, "session_end_ms": 15000},
            ]
        }
        chosen = resolve_angle_clip_at_session(angle, 9000, 11000)
        self.assertIsNotNone(chosen)
        assert chosen is not None
        self.assertEqual(chosen["clip_id"], "c2")

    def test_extrapolation_continuity_at_head_and_tail_anchors(self) -> None:
        """P1 #7：斜率超 ±500ppm 时首尾外推必须锚定首/末锚点，严格连续绝不跳变。"""

        # 原始斜率 = +10000ppm（远超 ±500ppm 钳位上限）
        clip_tail = {
            "offset_us": 0,
            "anchors": [
                {"session_ms": 0, "source_ms": 0, "offset_us": 0, "reliable": True},
                {"session_ms": 1000, "source_ms": 990, "offset_us": 10_000, "reliable": True},
            ],
        }
        self.assertEqual(interpolate_offset_us(clip_tail, 1000), 10_000)
        # 右外推 t=1001 必须紧贴 10000（差值 <= 1us），绝不能回跳至旧 bug 的 500！
        val_1001 = interpolate_offset_us(clip_tail, 1001)
        self.assertLessEqual(abs(val_1001 - 10_000), 1, msg=f"右外推在 t=1001 发生断层跳变：{val_1001}")
        self.assertGreater(val_1001, 9_990)
        # +1000ms 右外推按 +500ppm 钳位：10_000 + 500 = 10_500
        self.assertEqual(interpolate_offset_us(clip_tail, 2000), 10_500)
        # 左外推 t=-1 紧贴 0，t=-1000 按 +500ppm 钳位至 -500
        self.assertLessEqual(abs(interpolate_offset_us(clip_tail, -1) - 0), 1)
        self.assertEqual(interpolate_offset_us(clip_tail, -1000), -500)

        # 非零首锚 + 负陡斜率（-10000ppm）左右双端连续性校验
        clip_neg = {
            "offset_us": 20_000,
            "anchors": [
                {"session_ms": 1000, "source_ms": 980, "offset_us": 20_000, "reliable": True},
                {"session_ms": 2000, "source_ms": 1990, "offset_us": 10_000, "reliable": True},
            ],
        }
        self.assertEqual(interpolate_offset_us(clip_neg, 1000), 20_000)
        self.assertLessEqual(abs(interpolate_offset_us(clip_neg, 999) - 20_000), 1)
        self.assertEqual(interpolate_offset_us(clip_neg, 0), 20_500)
        self.assertEqual(interpolate_offset_us(clip_neg, 2000), 10_000)
        self.assertLessEqual(abs(interpolate_offset_us(clip_neg, 2001) - 10_000), 1)
        self.assertEqual(interpolate_offset_us(clip_neg, 3000), 9_500)


# ============ 2. Sync 引擎集成测试 ============


class MulticamSyncTests(unittest.TestCase):
    def test_sync_offsets_split_gap_and_manual_anchor(self) -> None:
        with tempfile.TemporaryDirectory(prefix="tc-mc-sync-") as tmp_str:
            tmp = Path(tmp_str)
            sr = 16000
            dur_s = 16.0
            host_sig = _synth_speech_like_samples(
                dur_s, sr=sr, active_windows_s=[(0.5, 4.5), (8.0, 11.5)], seed=11, base_pitch_hz=130.0
            )
            guest_sig = _synth_speech_like_samples(
                dur_s, sr=sr, active_windows_s=[(4.2, 8.2), (11.2, 15.5)], seed=22, base_pitch_hz=210.0
            )
            mix_sig = [0.6 * (a + b) for a, b in zip(host_sig, guest_sig)]

            mic_host = _write_wav_mono_16k(tmp / "mic_host.wav", host_sig, sr=sr)
            mic_guest = _write_wav_mono_16k(tmp / "mic_guest.wav", guest_sig, sr=sr)

            # 检验 read_pcm16_window 16kHz WAV 零 FFmpeg 快路径
            win_pcm, win_sr = read_pcm16_window(mic_host, start_s=2.0, duration_s=1.5)
            self.assertEqual(win_sr, 16000)
            self.assertEqual(len(win_pcm), 24000)

            # cam_a：正偏移 +1200ms（晚开机 1.2s）
            cam_a_wav = _write_wav_mono_16k(
                tmp / "cam_a.wav",
                _shift_and_drift_samples(mix_sig, sr=sr, offset_s=1.2, out_duration_s=14.5, seed=1),
                sr=sr,
            )
            cam_a_mp4 = _make_synthetic_mp4(tmp / "cam_a.mp4", duration_s=14.5, audio_wav=cam_a_wav, color="0x7f1d1d")

            # cam_c：负偏移 -800ms（早开机 0.8s）
            cam_c_wav = _write_wav_mono_16k(
                tmp / "cam_c.wav",
                _shift_and_drift_samples(mix_sig, sr=sr, offset_s=-0.8, out_duration_s=16.0, seed=2),
                sr=sr,
            )
            cam_c_mp4 = _make_synthetic_mp4(tmp / "cam_c.mp4", duration_s=16.0, audio_wav=cam_c_wav, color="0x064e3b")

            # cam_b：双分卷 + 真实 3.5s 换电池空洞（clip1: 0~5.5s, clip2: 9.0~15.5s）
            cam_b1_wav = _write_wav_mono_16k(
                tmp / "cam_b1.wav",
                _shift_and_drift_samples(mix_sig, sr=sr, offset_s=0.0, out_duration_s=5.5, seed=3),
                sr=sr,
            )
            cam_b1_mp4 = _make_synthetic_mp4(tmp / "cam_b_01.mp4", duration_s=5.5, audio_wav=cam_b1_wav, color="0x1e3a8a")
            cam_b2_wav = _write_wav_mono_16k(
                tmp / "cam_b2.wav",
                _shift_and_drift_samples(mix_sig, sr=sr, offset_s=9.0, out_duration_s=6.5, seed=4),
                sr=sr,
            )
            cam_b2_mp4 = _make_synthetic_mp4(tmp / "cam_b_02.mp4", duration_s=6.5, audio_wav=cam_b2_wav, color="0x1e3a8a")

            # cam_aux：无音轨 + 手动锚点注入
            cam_aux_mp4 = _make_synthetic_mp4(tmp / "cam_aux.mp4", duration_s=10.0, audio_wav=None, color="0x334155")

            out_json = tmp / "multicam_sync.json"
            result = sync_multicam_sources(
                [
                    CameraAngleInput("cam_a", "host", [str(cam_a_mp4)], speaker_id="host", priority=0),
                    CameraAngleInput("cam_b", "guest", [str(cam_b1_mp4), str(cam_b2_mp4)], speaker_id="guest", priority=1),
                    CameraAngleInput("cam_c", "wide", [str(cam_c_mp4)], priority=2),
                    CameraAngleInput("cam_aux", "aux", [str(cam_aux_mp4)], priority=3),
                ],
                audio_tracks=[
                    AudioTrackInput("a1_host", str(mic_host), role="host", speaker_id="host"),
                    AudioTrackInput("a2_guest", str(mic_guest), role="guest", speaker_id="guest"),
                ],
                project_id="ep_sync_test",
                search_radius_s=5.0,
                window_s=12.0,
                manual_anchors={"cam_aux_01": [{"session_ms": 2000, "offset_us": 500_000}]},
                out_path=out_json,
                work_dir=tmp / "work",
            )

            self.assertEqual(validate_contract(result, SCHEMA_MULTICAM_SYNC), [])
            self.assertTrue(out_json.is_file())
            self.assertEqual(result["topology"], "iso_mics")
            self.assertEqual(result["audio_routing"]["camera_audio_policy"], "sync_only")

            by_cam = {a["camera_id"]: a for a in result["angles"]}
            # 正偏移误差 <= 10ms
            cam_a_clip = by_cam["cam_a"]["clips"][0]
            self.assertTrue(cam_a_clip["reliable"])
            self.assertLessEqual(abs(cam_a_clip["offset_us"] - 1_200_000), 10_000)

            # 负偏移误差 <= 10ms
            cam_c_clip = by_cam["cam_c"]["clips"][0]
            self.assertTrue(cam_c_clip["reliable"])
            self.assertLessEqual(abs(cam_c_clip["offset_us"] - (-800_000)), 10_000)

            # 分卷空洞完整保留（约 [5500, 9000]，误差容忍编码尾帧）
            self.assertEqual(len(by_cam["cam_b"]["clips"]), 2)
            self.assertEqual(len(by_cam["cam_b"]["coverage_gaps_ms"]), 1)
            gap_s, gap_e = by_cam["cam_b"]["coverage_gaps_ms"][0]
            self.assertGreater(gap_e - gap_s, 3000)
            self.assertLess(abs(gap_s - 5500), 250)
            self.assertLess(abs(gap_e - 9000), 250)

            # 手动锚点覆盖无音轨机位
            aux_clip = by_cam["cam_aux"]["clips"][0]
            self.assertTrue(aux_clip["reliable"])
            self.assertTrue(aux_clip["anchors"][0]["manual"])
            self.assertEqual(aux_clip["offset_us"], 500_000)

    def test_sync_simulated_drift_multi_anchor_upgrade_and_late_scan(self) -> None:
        with tempfile.TemporaryDirectory(prefix="tc-mc-drift-") as tmp_str:
            tmp = Path(tmp_str)
            sr = 16000
            dur_s = 32.0
            # 全时段宽带语音确保首/中/尾各锚点窗口均有高 SNR 语音
            ref_sig = _synth_speech_like_samples(
                dur_s,
                sr=sr,
                active_windows_s=[(0.3, 31.7)],
                seed=77,
                base_pitch_hz=155.0,
            )
            ref_wav = _write_wav_mono_16k(tmp / "master.wav", ref_sig, sr=sr)

            # 注入 +900ppm 漂移（30s 内漂移约 27ms > 15ms 触发短片自动升级多锚点）
            drifted_sig = _shift_and_drift_samples(
                ref_sig,
                sr=sr,
                offset_s=0.4,
                drift_ppm=900.0,
                out_duration_s=30.0,
                seed=88,
            )
            drifted_wav = _write_wav_mono_16k(tmp / "drifted.wav", drifted_sig, sr=sr)
            drifted_mp4 = _make_synthetic_mp4(tmp / "cam_drift.mp4", duration_s=30.0, audio_wav=drifted_wav)

            # 晚开分卷（从 t_session = 14.0s 开始，远超 search_radius_s = 2.5s，验证 40ms 宽范围粗扫）
            late_sig = _shift_and_drift_samples(
                ref_sig,
                sr=sr,
                offset_s=14.0,
                drift_ppm=0.0,
                out_duration_s=10.0,
                seed=99,
            )
            late_wav = _write_wav_mono_16k(tmp / "late.wav", late_sig, sr=sr)
            late_mp4 = _make_synthetic_mp4(tmp / "cam_late.mp4", duration_s=10.0, audio_wav=late_wav)

            result = sync_multicam_sources(
                [
                    CameraAngleInput("cam_a", "host", [str(drifted_mp4)]),
                    CameraAngleInput("cam_b", "guest", [str(late_mp4)]),
                ],
                audio_tracks=[AudioTrackInput("master", str(ref_wav), role="master")],
                project_id="drift_test",
                search_radius_s=2.5,
                window_s=10.0,
                short_clip_threshold_s=1200.0,
            )

            self.assertEqual(validate_contract(result, SCHEMA_MULTICAM_SYNC), [])
            self.assertEqual(result["topology"], "mixed_audio")
            by_cam = {a["camera_id"]: a for a in result["angles"]}

            drift_clip = by_cam["cam_a"]["clips"][0]
            self.assertTrue(drift_clip["reliable"])
            self.assertGreaterEqual(len(drift_clip["anchors"]), 3)
            self.assertGreater(drift_clip["drift_ppm"], 650.0)
            self.assertLess(drift_clip["drift_ppm"], 1150.0)

            # 在未参与拟合的中间点 t=15s 验证插值偏移误差 <= 10ms
            true_mid_offset_us = int(round((0.4 + 14.6 * 900e-6) * 1_000_000))
            est_mid_offset_us = interpolate_offset_us(drift_clip, 15_000)
            self.assertLessEqual(abs(est_mid_offset_us - true_mid_offset_us), 10_000)

            # 晚开分卷应通过大跨度粗扫准确对齐至 +14_000_000 us（误差 <= 15ms）
            late_clip = by_cam["cam_b"]["clips"][0]
            self.assertTrue(late_clip["reliable"])
            self.assertLessEqual(abs(late_clip["offset_us"] - 14_000_000), 15_000)

    def test_window_offset_with_different_start_times(self) -> None:
        with tempfile.TemporaryDirectory(prefix="tc-mc-win-") as tmp_str:
            tmp = Path(tmp_str)
            sr = 16000
            ref_sig = _synth_speech_like_samples(12.0, sr=sr, active_windows_s=[(0.2, 11.8)], seed=55)
            cand_sig = _shift_and_drift_samples(ref_sig, sr=sr, offset_s=3.25, out_duration_s=8.0, seed=56)
            ref_wav = _write_wav_mono_16k(tmp / "ref.wav", ref_sig, sr=sr)
            cand_wav = _write_wav_mono_16k(tmp / "cand.wav", cand_sig, sr=sr)

            anc = estimate_window_offset_us(
                ref_wav,
                cand_wav,
                ref_start_s=4.0,
                cand_start_s=1.0,
                window_s=4.0,
                search_radius_s=1.5,
            )
            self.assertTrue(anc.reliable)
            self.assertLessEqual(abs(anc.offset_us - 3_250_000), 3_000)

    def test_camera_only_topology_and_long_clip_multi_anchor(self) -> None:
        with tempfile.TemporaryDirectory(prefix="tc-mc-camonly-") as tmp_str:
            tmp = Path(tmp_str)
            sr = 16000
            ref_sig = _synth_speech_like_samples(20.0, sr=sr, active_windows_s=[(0.2, 19.8)], seed=61)
            cam_a_wav = _write_wav_mono_16k(tmp / "cam_a.wav", ref_sig, sr=sr)
            cam_b_wav = _write_wav_mono_16k(
                tmp / "cam_b.wav",
                _shift_and_drift_samples(ref_sig, sr=sr, offset_s=0.6, drift_ppm=200.0, out_duration_s=18.5, seed=62),
                sr=sr,
            )
            cam_a_mp4 = _make_synthetic_mp4(tmp / "cam_a.mp4", duration_s=20.0, audio_wav=cam_a_wav)
            cam_b_mp4 = _make_synthetic_mp4(tmp / "cam_b.mp4", duration_s=18.5, audio_wav=cam_b_wav)

            result = sync_multicam_sources(
                [
                    CameraAngleInput("cam_a", "host", [str(cam_a_mp4)], speaker_id="host", priority=0),
                    CameraAngleInput("cam_b", "guest", [str(cam_b_mp4)], speaker_id="guest", priority=1),
                ],
                audio_tracks=None,
                project_id="cam_only_test",
                short_clip_threshold_s=10.0,
                anchor_interval_s=6.0,
                search_radius_s=3.0,
                window_s=6.0,
            )
            self.assertEqual(validate_contract(result, SCHEMA_MULTICAM_SYNC), [])
            self.assertEqual(result["topology"], "camera_only")
            self.assertEqual(result["audio_routing"]["camera_audio_policy"], "primary_fallback")
            by_cam = {a["camera_id"]: a for a in result["angles"]}
            self.assertEqual(by_cam["cam_a"]["clips"][0]["offset_us"], 0)
            self.assertTrue(by_cam["cam_b"]["clips"][0]["reliable"])
            self.assertGreaterEqual(len(by_cam["cam_b"]["clips"][0]["anchors"]), 3)
            self.assertLessEqual(abs(by_cam["cam_b"]["clips"][0]["offset_us"] - 600_000), 10_000)

    def test_iso_sync_ref_never_overwrites_input_wav_and_refuses_collision(self) -> None:
        """P0 #7 & P2 #1：work_dir 内存在同名输入 sync_ref.wav 时绝不覆盖，且直调碰撞显式拒写。"""

        with tempfile.TemporaryDirectory(prefix="tc-mc-noclobber-") as tmp_str:
            tmp = Path(tmp_str)
            sr = 16000
            dur_s = 8.0
            host_sig = _synth_speech_like_samples(
                dur_s, sr=sr, active_windows_s=[(0.3, 4.0)], seed=121, base_pitch_hz=135.0
            )
            guest_sig = _synth_speech_like_samples(
                dur_s, sr=sr, active_windows_s=[(4.0, 7.6)], seed=122, base_pitch_hz=210.0
            )
            mix_sig = [0.5 * (a + b) for a, b in zip(host_sig, guest_sig)]

            # 故意将输入 ISO 音轨命名为 work_dir 下的 sync_ref.wav
            mic_host = _write_wav_mono_16k(tmp / "sync_ref.wav", host_sig, sr=sr)
            mic_guest = _write_wav_mono_16k(tmp / "mic_guest.wav", guest_sig, sr=sr)
            orig_bytes = mic_host.read_bytes()
            orig_sha = hashlib.sha256(orig_bytes).hexdigest()

            cam_a_wav = _write_wav_mono_16k(
                tmp / "cam_a.wav",
                _shift_and_drift_samples(mix_sig, sr=sr, offset_s=0.5, out_duration_s=7.2, seed=123),
                sr=sr,
            )
            cam_a_mp4 = _make_synthetic_mp4(tmp / "cam_a.mp4", duration_s=7.2, audio_wav=cam_a_wav)

            tr_host = AudioTrackInput("a1_host", str(mic_host), role="host", speaker_id="host")
            tr_guest = AudioTrackInput("a2_guest", str(mic_guest), role="guest", speaker_id="guest")

            # 1) 直接传入与源音轨相同的输出路径必须抛出 ValueError 拒绝覆盖
            with self.assertRaises(ValueError):
                _build_iso_sync_ref_wav([tr_host, tr_guest], mic_host)
            self.assertEqual(hashlib.sha256(mic_host.read_bytes()).hexdigest(), orig_sha)

            # 2) sync_multicam_sources 以同一目录作 work_dir 时绝不覆盖输入 sync_ref.wav
            result = sync_multicam_sources(
                [CameraAngleInput("cam_a", "host", [str(cam_a_mp4)], speaker_id="host")],
                audio_tracks=[tr_host, tr_guest],
                project_id="noclobber_test",
                search_radius_s=2.0,
                window_s=6.0,
                work_dir=tmp,
            )
            self.assertEqual(validate_contract(result, SCHEMA_MULTICAM_SYNC), [])
            self.assertEqual(hashlib.sha256(mic_host.read_bytes()).hexdigest(), orig_sha)
            ref_out = Path(result["master_clock"]["reference_audio_path"])
            self.assertTrue(ref_out.is_file())
            self.assertFalse(os.path.samefile(ref_out, mic_host))
            cam_clip = result["angles"][0]["clips"][0]
            self.assertTrue(cam_clip["reliable"])
            self.assertLessEqual(abs(cam_clip["offset_us"] - 500_000), 10_000)

    def test_camera_only_multiclip_stitched_master_and_span_gap(self) -> None:
        """P0：camera_only 多卷参考机位自动拼接持久化整场主音轨，各机位后续分卷均可靠对齐且检出真实分卷间隙。"""

        with tempfile.TemporaryDirectory(prefix="tc-mc-span-") as tmp_str:
            tmp = Path(tmp_str)
            sr = 16000
            full_sig = _synth_speech_like_samples(20.0, sr=sr, active_windows_s=[(0.1, 19.9)], seed=701)

            # 模拟 DJI 双分卷：视频 8.0s、音频 8.2s（形成真实 ~200ms 分卷视频间隙）+ 附带 mjpeg 缩略图流
            ffmpeg = resolve_media_tool("ffmpeg")
            thumb_jpg = tmp / "thumb.jpg"
            subprocess.run(
                [
                    ffmpeg,
                    "-y",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=blue:s=160x90:d=0.04",
                    "-frames:v",
                    "1",
                    str(thumb_jpg),
                ],
                check=True,
            )

            def _make_spanned_dji_mp4(out_mp4: Path, wav_path: Path, video_dur_s: float, *, ar: int = 48000) -> Path:
                subprocess.run(
                    [
                        ffmpeg,
                        "-y",
                        "-hide_banner",
                        "-nostdin",
                        "-loglevel",
                        "error",
                        "-f",
                        "lavfi",
                        "-i",
                        f"color=c=0x1e293b:s=320x180:r=25:d={video_dur_s:.3f}",
                        "-i",
                        str(wav_path),
                        "-i",
                        str(thumb_jpg),
                        "-map",
                        "0:v:0",
                        "-map",
                        "1:a:0",
                        "-map",
                        "2:v:0",
                        "-c:v:0",
                        "libx264",
                        "-preset",
                        "ultrafast",
                        "-pix_fmt",
                        "yuv420p",
                        "-c:a:0",
                        "aac",
                        "-ar",
                        str(ar),
                        "-ac",
                        "2",
                        "-b:a",
                        "128k",
                        "-c:v:1",
                        "copy",
                        "-disposition:v:1",
                        "attached_pic",
                        str(out_mp4),
                    ],
                    check=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=60,
                )
                return out_mp4

            host1_wav = _write_wav_mono_16k(tmp / "h1.wav", full_sig[: int(8.2 * sr)], sr=sr)
            host2_wav = _write_wav_mono_16k(tmp / "h2.wav", full_sig[int(8.2 * sr) : int(16.4 * sr)], sr=sr)
            host1_mp4 = _make_spanned_dji_mp4(tmp / "DJI_0010.MP4", host1_wav, video_dur_s=8.0)
            host2_mp4 = _make_spanned_dji_mp4(tmp / "DJI_0011.MP4", host2_wav, video_dur_s=8.0)

            # cam_guest 两段分卷：clip #1 从 +0.5s 开始，clip #2 从 +9.0s（超出 clip #1 长度！）开始
            g1_wav = _write_wav_mono_16k(
                tmp / "g1.wav",
                _shift_and_drift_samples(full_sig, sr=sr, offset_s=0.5, out_duration_s=7.2, seed=702),
                sr=sr,
            )
            g2_wav = _write_wav_mono_16k(
                tmp / "g2.wav",
                _shift_and_drift_samples(full_sig, sr=sr, offset_s=9.0, out_duration_s=6.8, seed=703),
                sr=sr,
            )
            g1_mp4 = _make_synthetic_mp4(tmp / "guest_01.mp4", duration_s=7.2, audio_wav=g1_wav)
            g2_mp4 = _make_synthetic_mp4(tmp / "guest_02.mp4", duration_s=6.8, audio_wav=g2_wav)

            work_dir = tmp / "work_out"
            result = sync_multicam_sources(
                [
                    CameraAngleInput("cam_host", "host", [str(host1_mp4), str(host2_mp4)], speaker_id="host", priority=0),
                    CameraAngleInput("cam_guest", "guest", [str(g1_mp4), str(g2_mp4)], speaker_id="guest", priority=1),
                ],
                audio_tracks=None,
                project_id="dji_span",
                search_radius_s=3.0,
                window_s=6.0,
                work_dir=work_dir,
            )

            self.assertEqual(validate_contract(result, SCHEMA_MULTICAM_SYNC), [])
            self.assertEqual(result["topology"], "camera_only")

            master_audio = Path(result["master_clock"]["reference_audio_path"])
            self.assertTrue(master_audio.is_file(), msg=f"拼接主参考音轨必须持久化存在：{master_audio}")
            self.assertEqual(master_audio.parent.resolve(), work_dir.resolve())
            self.assertTrue(master_audio.name.startswith("dji_span_camera_master_audio."))
            for inp in (host1_mp4, host2_mp4, g1_mp4, g2_mp4):
                self.assertFalse(os.path.samefile(master_audio, inp))

            # program_tracks[0] 必须指向完整拼接主参考音轨并覆盖整场时长
            prog0 = result["audio_routing"]["program_tracks"][0]
            self.assertEqual(prog0["path"], str(master_audio))
            self.assertEqual(prog0["offset_us"], 0)
            self.assertGreaterEqual(prog0["duration_ms"], 16_000)

            by_cam = {a["camera_id"]: a for a in result["angles"]}
            # 参考机位两段分卷均可靠对齐，且检出真实 ~200ms 分卷视频空洞
            host_clips = by_cam["cam_host"]["clips"]
            self.assertEqual(len(host_clips), 2)
            self.assertTrue(all(c["reliable"] for c in host_clips))
            self.assertEqual(host_clips[0]["width"], 320)
            self.assertEqual(host_clips[0]["height"], 180)
            self.assertGreater(host_clips[1]["session_start_ms"], 8_100)
            self.assertLess(host_clips[1]["session_start_ms"], 8_400)
            self.assertEqual(len(by_cam["cam_host"]["coverage_gaps_ms"]), 1)
            gap_s, gap_e = by_cam["cam_host"]["coverage_gaps_ms"][0]
            self.assertGreaterEqual(gap_e - gap_s, 150)
            self.assertLessEqual(gap_e - gap_s, 350)

            # 副机位 clip #1 与 clip #2（位于 9.0s，远超 clip #1 长度）均可靠对齐
            guest_clips = by_cam["cam_guest"]["clips"]
            self.assertEqual(len(guest_clips), 2)
            self.assertTrue(all(c["reliable"] for c in guest_clips))
            self.assertLessEqual(abs(guest_clips[0]["session_start_ms"] - 500), 120)
            self.assertLessEqual(abs(guest_clips[1]["session_start_ms"] - 9_000), 150)

            # 混合采样率（44.1kHz + 48kHz）自动回退为持久化 48kHz PCM WAV，并测试 out_path 定位
            host2_44k = _make_spanned_dji_mp4(tmp / "DJI_0011_44k.MP4", host2_wav, video_dur_s=8.0, ar=44100)
            out_json = tmp / "out_dir" / "sync_mixed.json"
            res_fb = sync_multicam_sources(
                [CameraAngleInput("cam_host", "host", [str(host1_mp4), str(host2_44k)], speaker_id="host", priority=0)],
                audio_tracks=None,
                project_id="dji_fb",
                search_radius_s=3.0,
                window_s=6.0,
                out_path=out_json,
            )
            self.assertEqual(validate_contract(res_fb, SCHEMA_MULTICAM_SYNC), [])
            fb_audio = Path(res_fb["master_clock"]["reference_audio_path"])
            self.assertTrue(fb_audio.is_file())
            self.assertEqual(fb_audio.suffix.lower(), ".wav")
            self.assertEqual(fb_audio.name, "sync_mixed_master_audio.wav")
            self.assertTrue(all(c["reliable"] for c in res_fb["angles"][0]["clips"]))

    def test_wide_coarse_scan_forward_past_600s_and_tail_overlap_guard(self) -> None:
        """P0：_wide_coarse_scan_candidates 从 prev_session_end_s 前向步进扫描（超过 600s），且拒绝残尾短重叠误匹配。"""

        sr = 4000
        # 构造 40s 候选宽带语音，嵌入模拟 2.5h (9000s) 主参考轨的 t=3680s 与 t=4850s（20 分钟停机后）
        cand_floats = _synth_speech_like_samples(40.0, sr=sr, active_windows_s=[(0.5, 39.5)], seed=808)
        cand_pcm = array.array("h", (int(round(max(-1.0, min(1.0, v)) * 32767.0)) for v in cand_floats))
        bg_unit = _synth_speech_like_samples(20.0, sr=sr, active_windows_s=[(0.2, 19.8)], seed=809, amplitude=0.15)
        bg_pcm = array.array("h", (int(round(max(-1.0, min(1.0, v)) * 32767.0)) for v in bg_unit))

        def _make_virtual_reader(embed_at_s: float) -> tuple[list[tuple[float, float]], object]:
            ref_reads: list[tuple[float, float]] = []

            def _fake_read(
                path: str | Path,
                *,
                start_s: float = 0.0,
                duration_s: float = 60.0,
                sample_rate: int = 16000,
                timeout_seconds: int = 120,
            ) -> tuple[array.array, int]:
                p = Path(path)
                if p.name == "cand.mp4":
                    n = min(len(cand_pcm), int(round(duration_s * sample_rate)))
                    return cand_pcm[:n], sample_rate

                ref_reads.append((float(start_s), float(duration_s)))
                total_dur = max(0.0, min(duration_s, 9000.0 - start_s))
                n = int(round(total_dur * sample_rate))
                # 快速平铺非相关背景，再在 embed_at_s 覆盖候选音频
                reps = (n // len(bg_pcm)) + 2
                buf = (bg_pcm * reps)[:n]
                ov_s = max(start_s, embed_at_s)
                ov_e = min(start_s + total_dur, embed_at_s + 40.0)
                if ov_e > ov_s:
                    r0 = int(round((ov_s - start_s) * sample_rate))
                    c0 = int(round((ov_s - embed_at_s) * sample_rate))
                    cnt = min(int(round((ov_e - ov_s) * sample_rate)), n - r0, len(cand_pcm) - c0)
                    if cnt > 0:
                        buf[r0 : r0 + cnt] = cand_pcm[c0 : c0 + cnt]
                return buf, sample_rate

            return ref_reads, _fake_read

        with tempfile.TemporaryDirectory(prefix="tc-mc-widescan-") as tmp_str:
            tmp = Path(tmp_str)
            ref_p = tmp / "ref.m4a"
            cand_p = tmp / "cand.mp4"
            ref_p.write_bytes(b"stub")
            cand_p.write_bytes(b"stub")

            # 1) 45s 换电池后（t=3680s，远超 600s）：必须从 scan_start_s=3594s 前向扫并命中 3680s，绝不扫 0..600s
            reads1, reader1 = _make_virtual_reader(3680.0)
            with mock.patch("cutpoint_lab.multicam.sync.read_pcm16_window", side_effect=reader1):
                props1 = _wide_coarse_scan_candidates(
                    ref_p,
                    cand_p,
                    ref_dur_s=9000.0,
                    cand_dur_s=40.0,
                    scan_start_s=3594.0,
                    max_span_s=600.0,
                    frame_ms=40,
                )
            self.assertTrue(props1)
            self.assertTrue(all(st >= 3594.0 for st, _ in reads1), msg=f"不应回扫 0..600s：{reads1}")
            self.assertLessEqual(abs(props1[0][0] - 3680.0), 0.15)
            self.assertEqual(props1[0][1], 0.0)

            # 2) 20 分钟长暂停（t=4850s，超出单个 600s 窗口）：自动分窗步进仍精确命中 4850s
            reads2, reader2 = _make_virtual_reader(4850.0)
            with mock.patch("cutpoint_lab.multicam.sync.read_pcm16_window", side_effect=reader2):
                props2 = _wide_coarse_scan_candidates(
                    ref_p,
                    cand_p,
                    ref_dur_s=9000.0,
                    cand_dur_s=40.0,
                    scan_start_s=3594.0,
                    max_span_s=600.0,
                    frame_ms=40,
                )
            self.assertTrue(props2)
            self.assertGreaterEqual(len(reads2), 3)
            self.assertTrue(all(st >= 3594.0 for st, _ in reads2))
            self.assertLessEqual(abs(props2[0][0] - 4850.0), 0.15)

            # 3) 残尾保护：prev_session_end_s=3624.0 距 ref_dur_s=3624.2 仅剩 0.2s（不足 15s 最小重叠）-> 直接判 unreliable
            with mock.patch("cutpoint_lab.multicam.sync.read_pcm16_window", side_effect=reader1):
                anchors, warns = _sync_single_clip(
                    clip_id="cam_host_02",
                    clip_path=cand_p,
                    clip_dur_s=3600.0,
                    has_audio=True,
                    ref_path=ref_p,
                    ref_dur_s=3624.2,
                    is_identity_ref=False,
                    prev_session_end_s=3624.0,
                    anchor_interval_s=900.0,
                    short_clip_threshold_s=1200.0,
                    search_radius_s=30.0,
                    window_s=45.0,
                    min_confidence=0.60,
                    manual_raw=None,
                )
            self.assertEqual(len(anchors), 1)
            self.assertFalse(anchors[0].reliable)
            self.assertTrue(any("最小可靠重叠" in w for w in warns))

    def test_unreliable_clip_preserves_order_and_full_duration_never_crushed(self) -> None:
        """P0：unreliable 分卷绝不因失败随机偏移跳至可靠分卷之前，也绝不被钳位压扁至 1ms。"""

        # 1) 单元测试 _order_and_guard_angle_clips：典型 3 分卷中第 2/3 段同步失败且随机偏移落入 0..600s
        clips_in = [
            {
                "clip_id": "cam_host_01",
                "source_duration_ms": 3_624_000,
                "offset_us": 0,
                "session_start_ms": 0,
                "session_end_ms": 3_624_000,
                "reliable": True,
                "warnings": [],
            },
            {
                "clip_id": "cam_host_02",
                "source_duration_ms": 3_600_000,
                "offset_us": 120_000_000,
                "session_start_ms": 120_000,
                "session_end_ms": 3_720_000,
                "reliable": False,
                "warnings": [],
            },
            {
                "clip_id": "cam_host_03",
                "source_duration_ms": 1_800_000,
                "offset_us": 50_000_000,
                "session_start_ms": 50_000,
                "session_end_ms": 1_850_000,
                "reliable": False,
                "warnings": [],
            },
        ]
        g_warns: list[str] = []
        ordered = _order_and_guard_angle_clips("cam_host", clips_in, g_warns)
        self.assertEqual([c["clip_id"] for c in ordered], ["cam_host_01", "cam_host_02", "cam_host_03"])
        self.assertEqual(ordered[1]["session_start_ms"], 3_624_000)
        self.assertEqual(ordered[1]["session_end_ms"], 7_224_000)
        self.assertEqual(ordered[1]["offset_us"], 3_624_000_000)
        self.assertEqual(ordered[2]["session_start_ms"], 7_224_000)
        self.assertEqual(ordered[2]["session_end_ms"], 9_024_000)
        self.assertEqual(ordered[2]["offset_us"], 7_224_000_000)
        self.assertTrue(any("cam_host_02" in w and "接续排列" in w for w in g_warns))

        # 2) 中间分卷 unreliable 且与后续可靠分卷存在充足空档时，应自然保留原序并完整保留时长
        clips_mid = [
            {
                "clip_id": "cam_01",
                "source_duration_ms": 10_000,
                "offset_us": 0,
                "session_start_ms": 0,
                "session_end_ms": 10_000,
                "reliable": True,
                "warnings": [],
            },
            {
                "clip_id": "cam_02",
                "source_duration_ms": 5_000,
                "offset_us": 1_000_000,
                "session_start_ms": 1_000,
                "session_end_ms": 6_000,
                "reliable": False,
                "warnings": [],
            },
            {
                "clip_id": "cam_03",
                "source_duration_ms": 10_000,
                "offset_us": 20_000_000,
                "session_start_ms": 20_000,
                "session_end_ms": 30_000,
                "reliable": True,
                "warnings": [],
            },
        ]
        ordered_mid = _order_and_guard_angle_clips("cam", clips_mid, [])
        self.assertEqual([c["clip_id"] for c in ordered_mid], ["cam_01", "cam_02", "cam_03"])
        self.assertEqual((ordered_mid[1]["session_start_ms"], ordered_mid[1]["session_end_ms"]), (10_000, 15_000))

        # 3) 端到端 sync_multicam_sources：可靠 clip #1 + 无音轨 clip #2 必须通过契约校验且完整保留原时长
        with tempfile.TemporaryDirectory(prefix="tc-mc-unrel-") as tmp_str:
            tmp = Path(tmp_str)
            sr = 16000
            sig = _synth_speech_like_samples(10.0, sr=sr, active_windows_s=[(0.2, 9.8)], seed=812)
            ref_wav = _write_wav_mono_16k(tmp / "ref.wav", sig, sr=sr)
            c1_wav = _write_wav_mono_16k(
                tmp / "c1.wav",
                _shift_and_drift_samples(sig, sr=sr, offset_s=1.0, out_duration_s=6.0, seed=813),
                sr=sr,
            )
            c1_mp4 = _make_synthetic_mp4(tmp / "c1.mp4", duration_s=6.0, audio_wav=c1_wav)
            c2_mp4 = _make_synthetic_mp4(tmp / "c2.mp4", duration_s=5.0, audio_wav=None)

            res = sync_multicam_sources(
                [CameraAngleInput("cam_a", "host", [str(c1_mp4), str(c2_mp4)], speaker_id="host")],
                audio_tracks=[AudioTrackInput("master", str(ref_wav), role="master")],
                project_id="unrel_guard",
                search_radius_s=3.0,
                window_s=5.0,
            )
            self.assertEqual(validate_contract(res, SCHEMA_MULTICAM_SYNC), [])
            clips = res["angles"][0]["clips"]
            self.assertEqual([c["clip_id"] for c in clips], ["cam_a_01", "cam_a_02"])
            self.assertTrue(clips[0]["reliable"])
            self.assertFalse(clips[1]["reliable"])
            self.assertEqual(clips[1]["session_start_ms"], clips[0]["session_end_ms"])
            self.assertEqual(
                clips[1]["session_end_ms"] - clips[1]["session_start_ms"],
                clips[1]["source_duration_ms"],
            )
            self.assertGreaterEqual(clips[1]["session_end_ms"] - clips[1]["session_start_ms"], 4_500)


# ============ 3. Activity 说话人活跃与去串音测试 ============


class MulticamActivityTests(unittest.TestCase):
    def test_iso_activity_alternating_bleed_rejection_and_true_crosstalk(self) -> None:
        with tempfile.TemporaryDirectory(prefix="tc-mc-act-") as tmp_str:
            tmp = Path(tmp_str)
            sr = 16000
            dur_s = 12.0
            n = int(dur_s * sr)

            # 0-4s Host 独讲；4-8s Guest 独讲；8-10.5s 真双人抢话（互不相关）；10.5-12s 双静音
            clean_host = _synth_speech_like_samples(
                dur_s, sr=sr, active_windows_s=[(0.2, 3.8), (8.0, 10.5)], seed=301, base_pitch_hz=128.0
            )
            clean_guest = _synth_speech_like_samples(
                dur_s, sr=sr, active_windows_s=[(4.2, 7.8), (8.0, 10.5)], seed=402, base_pitch_hz=215.0
            )

            # 注入强相关声学串音：-8 dB (gain ≈ 0.398)，4.4ms 声学传播延迟 (70 样本 @ 16kHz)
            bleed_gain = 10.0 ** (-8.0 / 20.0)
            delay_samples = 70
            mic_host_sig = [0.0] * n
            mic_guest_sig = [0.0] * n
            for i in range(n):
                prev_idx = i - delay_samples
                bleed_from_guest = bleed_gain * clean_guest[prev_idx] if prev_idx >= 0 else 0.0
                bleed_from_host = bleed_gain * clean_host[prev_idx] if prev_idx >= 0 else 0.0
                mic_host_sig[i] = clean_host[i] + bleed_from_guest
                mic_guest_sig[i] = clean_guest[i] + bleed_from_host

            p_host = _write_wav_mono_16k(tmp / "host.wav", mic_host_sig, sr=sr)
            p_guest = _write_wav_mono_16k(tmp / "guest.wav", mic_guest_sig, sr=sr)

            tracks = [
                {"track_id": "a1", "path": str(p_host), "speaker_id": "host", "offset_us": 0},
                {"track_id": "a2", "path": str(p_guest), "speaker_id": "guest", "offset_us": 0},
            ]
            segs = analyze_iso_activity(tracks, session_duration_ms=12_000)

            # 连续覆盖 [0, 12000) 无缝无重叠
            self.assertEqual(segs[0].session_start_ms, 0)
            self.assertEqual(segs[-1].session_end_ms, 12_000)
            for i in range(1, len(segs)):
                self.assertEqual(segs[i].session_start_ms, segs[i - 1].session_end_ms)

            def _dur_in_window(ws: int, we: int, state: str, speaker_id: str | None = None) -> int:
                total = 0
                for seg in segs:
                    if seg.state != state:
                        continue
                    if speaker_id is not None and seg.speaker_id != speaker_id:
                        continue
                    total += max(0, min(we, seg.session_end_ms) - max(ws, seg.session_start_ms))
                return total

            # 1. Host 独讲段（0.4-3.6s）主体应判为 host，串音假 overlap < 2%
            self.assertGreater(_dur_in_window(400, 3600, "speaker", "host"), 2800)
            # 2. Guest 独讲段（4.4-7.6s）主体应判为 guest，串音假 overlap < 2%
            self.assertGreater(_dur_in_window(4400, 7600, "speaker", "guest"), 2800)

            false_overlap_ms = _dur_in_window(400, 3600, "overlap") + _dur_in_window(4400, 7600, "overlap")
            self.assertLess(false_overlap_ms / 6400.0, 0.02, msg=f"串音误判 overlap 过多：{false_overlap_ms}ms")

            # 3. 真双人抢话段（8.2-10.3s）必须检出显著 overlap
            true_overlap_ms = _dur_in_window(8200, 10300, "overlap")
            self.assertGreater(true_overlap_ms, 1400)

            # 4. 结尾双静音段（10.8-12.0s）应判为 silence
            self.assertGreater(_dur_in_window(10800, 12000, "silence"), 900)

    def test_iso_activity_ambiguous_equal_correlated_marked_unknown(self) -> None:
        with tempfile.TemporaryDirectory(prefix="tc-mc-unk-") as tmp_str:
            tmp = Path(tmp_str)
            sr = 16000
            sig = _synth_speech_like_samples(4.0, sr=sr, active_windows_s=[(0.2, 3.8)], seed=501)
            # 同一信号等幅录在两轨上 -> 强相关且无能量差 -> 判为 unknown
            p1 = _write_wav_mono_16k(tmp / "m1.wav", sig, sr=sr)
            p2 = _write_wav_mono_16k(tmp / "m2.wav", sig, sr=sr)
            segs = analyze_iso_activity(
                [
                    {"track_id": "t1", "path": str(p1), "speaker_id": "host", "offset_us": 0},
                    {"track_id": "t2", "path": str(p2), "speaker_id": "guest", "offset_us": 0},
                ],
                session_duration_ms=4000,
            )
            unk_ms = sum(s.session_end_ms - s.session_start_ms for s in segs if s.state == "unknown")
            self.assertGreater(unk_ms, 2800)

    def test_transcript_activity_and_dispatch(self) -> None:
        tr = Transcript(
            segments=[
                TranscriptSegment(id="s1", start_ms=0, end_ms=3000, text="你好", speaker_id="SPEAKER_00"),
                TranscriptSegment(id="s2", start_ms=2500, end_ms=5500, text="欢迎", speaker_id="SPEAKER_01"),
                TranscriptSegment(id="s3", start_ms=7000, end_ms=9000, text="谢谢", speaker_id="SPEAKER_00"),
            ],
            selected_segment_ids=["s1", "s2", "s3"],
            duration_ms=10000,
        )
        segs = analyze_transcript_activity(
            tr,
            speaker_to_participant={"SPEAKER_00": "host", "SPEAKER_01": "guest"},
            session_duration_ms=10000,
        )
        states = [(s.session_start_ms, s.session_end_ms, s.state, s.speaker_id) for s in segs]
        self.assertEqual(
            states,
            [
                (0, 2500, "speaker", "host"),
                (2500, 3000, "overlap", None),
                (3000, 5500, "speaker", "guest"),
                (5500, 7000, "silence", None),
                (7000, 9000, "speaker", "host"),
                (9000, 10000, "silence", None),
            ],
        )

        # mixed_audio 拓扑走 transcript 分发
        sync = _mock_sync_manifest(duration_ms=10000)
        sync["topology"] = "mixed_audio"
        dispatched = extract_speaker_activity(sync, transcript=tr, speaker_map={"SPEAKER_00": "host", "SPEAKER_01": "guest"})
        self.assertEqual(len(dispatched), len(segs))

    def test_sparse_iso_speaker_100s_with_5s_speech_detected(self) -> None:
        """P1 #9：100s 访谈中嘉宾仅在 5s 内高声发言（全局 P90 < -55dB），仍必须检出嘉宾说话而非归零静音。"""

        with tempfile.TemporaryDirectory(prefix="tc-mc-sparse-") as tmp_str:
            tmp = Path(tmp_str)
            sr = 16000
            dur_s = 100.0
            n = int(dur_s * sr)

            # 快速构造 100s 波形：Host 0-88s 连续讲话（平铺 2s 语音段加速生成），Guest 仅在 90-95s 讲话 5s
            host_unit = _synth_speech_like_samples(
                2.0, sr=sr, active_windows_s=[(0.05, 1.95)], seed=601, amplitude=0.45, base_pitch_hz=130.0
            )
            host_sig = (host_unit * 44) + [0.0] * (n - len(host_unit) * 44)

            guest_burst = _synth_speech_like_samples(
                5.0, sr=sr, active_windows_s=[(0.1, 4.9)], seed=602, amplitude=0.45, base_pitch_hz=220.0
            )
            guest_sig = [0.0] * (90 * sr) + guest_burst + [0.0] * (n - 90 * sr - len(guest_burst))
            silent_sig = [0.0] * n

            p_host = _write_wav_mono_16k(tmp / "host_100s.wav", host_sig, sr=sr)
            p_guest = _write_wav_mono_16k(tmp / "guest_100s.wav", guest_sig, sr=sr)
            p_dead = _write_wav_mono_16k(tmp / "dead_100s.wav", silent_sig, sr=sr)

            segs = analyze_iso_activity(
                [
                    {"track_id": "a1", "path": str(p_host), "speaker_id": "host", "offset_us": 0},
                    {"track_id": "a2", "path": str(p_guest), "speaker_id": "guest", "offset_us": 0},
                    {"track_id": "a3", "path": str(p_dead), "speaker_id": "muted_cam", "offset_us": 0},
                ],
                session_duration_ms=100_000,
            )

            guest_ms = sum(
                max(0, min(95_000, s.session_end_ms) - max(90_000, s.session_start_ms))
                for s in segs
                if s.state == "speaker" and s.speaker_id == "guest"
            )
            self.assertGreater(guest_ms, 4000, msg=f"稀疏嘉宾 5s 发言被错误归零，仅检出 {guest_ms}ms")
            # 真正全静音轨绝不能被误判为说话人
            dead_ms = sum(
                s.session_end_ms - s.session_start_ms
                for s in segs
                if s.state == "speaker" and s.speaker_id == "muted_cam"
            )
            self.assertEqual(dead_ms, 0)

    def test_transcript_activity_sweep_line_large_input_fast_and_exact(self) -> None:
        """P2 #2：扫描线 O(N log N) 处理 6000 条词级区间应毫秒级完成且重叠/静默结果精确。"""

        words = []
        # 构造 3000 组 host/guest 交替 + 局部重叠（共 6000 区间，覆盖 600s）
        for i in range(3000):
            base = i * 200
            words.append({"start_ms": base, "end_ms": base + 120, "speaker_id": "host"})
            words.append({"start_ms": base + 100, "end_ms": base + 180, "speaker_id": "guest"})
        tr = {"words": words, "duration_ms": 600_000}

        t0 = time.monotonic()
        segs = analyze_transcript_activity(tr, session_duration_ms=600_000)
        elapsed = time.monotonic() - t0

        self.assertLess(elapsed, 1.5, msg=f"扫描线耗时过长（疑似回退 O(N^2)）：{elapsed:.3f}s")
        self.assertEqual(segs[0].session_start_ms, 0)
        self.assertEqual(segs[-1].session_end_ms, 600_000)
        for i in range(1, len(segs)):
            self.assertEqual(segs[i].session_start_ms, segs[i - 1].session_end_ms)

        totals: dict[tuple[str, str | None], int] = {}
        for seg in segs:
            key = (seg.state, seg.speaker_id)
            totals[key] = totals.get(key, 0) + (seg.session_end_ms - seg.session_start_ms)
        self.assertEqual(totals.get(("speaker", "host")), 3000 * 100)
        self.assertEqual(totals.get(("overlap", None)), 3000 * 20)
        self.assertEqual(totals.get(("speaker", "guest")), 3000 * 60)
        self.assertEqual(totals.get(("silence", None)), 3000 * 20)


# ============ 4. Privacy 红区与发布门禁测试 ============


class MulticamPrivacyTests(unittest.TestCase):
    def test_scan_update_forbidden_and_publish_gate(self) -> None:
        self.assertIn("打码", DEFAULT_REDACTION_KEYWORDS)
        tr = {
            "segments": [
                {"start_ms": 2000, "end_ms": 6000, "speaker_id": "guest", "text": "某未公开公司最近融资了三个亿"},
                {"start_ms": 6500, "end_ms": 8000, "speaker_id": "guest", "text": "对了这个名字回头帮我打码"},
                {"start_ms": 9000, "end_ms": 11000, "speaker_id": "host", "text": "好的这段掐掉或者匿名处理"},
                {"start_ms": 25000, "end_ms": 27000, "speaker_id": "guest", "text": "秘密代号 ProjectX 别放出去"},
            ]
        }
        zones = scan_redaction_candidates(tr, custom_keywords=["ProjectX"], lookback_ms=5000, pad_after_ms=1500)
        # 前两条相邻触发合并为一个红区，第 3 条为第二个红区
        self.assertEqual(len(zones), 2)
        self.assertEqual(zones[0]["zone_id"], "red_01")
        self.assertEqual(zones[0]["status"], "pending")
        self.assertEqual(zones[0]["action"], "review")
        self.assertTrue(zones[0]["forbid_reaction_reuse"])
        self.assertIn("host", zones[0]["affected_participants"])
        self.assertIn("guest", zones[0]["affected_participants"])

        ranges = get_forbidden_reaction_ranges(zones)
        self.assertEqual(len(ranges), 2)

        plan = {"package_mode": "trusted-edit", "redaction_zones": zones, "summary": {}}
        # preview + trusted-edit 允许存在 pending
        assert_publish_privacy_safe(plan, package_mode="trusted-edit", purpose="preview")

        # publish 强制拦截（exit_code == 3）
        with self.assertRaises(PrivacyGateError) as ctx:
            assert_publish_privacy_safe(plan, package_mode="trusted-edit", purpose="publish")
        self.assertEqual(ctx.exception.exit_code, 3)
        self.assertEqual(len(ctx.exception.pending_zones), 2)

        # sanitized 模式即使 preview 也强制拦截 pending
        with self.assertRaises(PrivacyGateError) as ctx2:
            assert_publish_privacy_safe(plan, package_mode="sanitized", purpose="preview")
        self.assertEqual(ctx2.exception.exit_code, 3)

        # 更新第一个红区为 confirmed + mute，第二个为 dismissed
        plan2 = update_redaction_zone(plan, "red_01", status="confirmed", action="mute")
        plan3 = update_redaction_zone(plan2, "red_02", status="dismissed")
        # 原对象不可变
        self.assertEqual(plan["redaction_zones"][0]["status"], "pending")

        # dismissed 红区不再计入借镜禁区
        ranges_after = get_forbidden_reaction_ranges(plan3["redaction_zones"])
        self.assertEqual(len(ranges_after), 1)

        # 全部处理完后，publish 与 sanitized 均放行
        assert_publish_privacy_safe(plan3, package_mode="trusted-edit", purpose="publish")
        assert_publish_privacy_safe(plan3, package_mode="sanitized", purpose="publish")

    def test_confirmed_review_rejected_and_blocked_by_publish_gate(self) -> None:
        """P0 #3：confirmed 状态严禁保持 review 动作，update_redaction_zone 与 publish/sanitized 门禁双重硬拦。"""

        base_plan = {
            "package_mode": "trusted-edit",
            "redaction_zones": [
                {
                    "zone_id": "red_01",
                    "session_start_ms": 2000,
                    "session_end_ms": 9000,
                    "trigger": "oral_cue:打码",
                    "excerpt": "这段打码",
                    "status": "pending",
                    "action": "review",
                    "forbid_reaction_reuse": True,
                    "affected_participants": ["guest"],
                }
            ],
            "summary": {},
        }

        # 1) 显式 confirmed + review 必须报错
        with self.assertRaises(ValueError) as ctx_explicit:
            update_redaction_zone(base_plan, "red_01", status="confirmed", action="review")
        self.assertIn("review", str(ctx_explicit.exception))

        # 2) 省略 action 但原动作为 review 时确认必须报错
        with self.assertRaises(ValueError) as ctx_omitted:
            update_redaction_zone(base_plan, "red_01", status="confirmed")
        self.assertIn("review", str(ctx_omitted.exception))

        # 3) 绕过 API 手改 JSON 为 confirmed + review 时，publish 与 sanitized 均触发 PrivacyGateError(exit_code=3)
        tampered = {
            "package_mode": "trusted-edit",
            "redaction_zones": [{**base_plan["redaction_zones"][0], "status": "confirmed", "action": "review"}],
        }
        with self.assertRaises(PrivacyGateError) as gate_pub:
            assert_publish_privacy_safe(tampered, package_mode="trusted-edit", purpose="publish")
        self.assertEqual(gate_pub.exception.exit_code, 3)
        self.assertEqual(len(gate_pub.exception.pending_zones), 1)

        with self.assertRaises(PrivacyGateError) as gate_san:
            assert_publish_privacy_safe(tampered, package_mode="sanitized", purpose="preview")
        self.assertEqual(gate_san.exception.exit_code, 3)

        # 4) 指定可执行动作后正常通过
        ok_plan = update_redaction_zone(base_plan, "red_01", status="confirmed", action="bleep")
        self.assertEqual(ok_plan["redaction_zones"][0]["action"], "bleep")
        assert_publish_privacy_safe(ok_plan, package_mode="sanitized", purpose="publish")


# ============ 5. Director 导播状态机、跳切遮罩与覆写测试 ============


class MulticamDirectorTests(unittest.TestCase):
    def test_paper_edit_projection_jumpcut_wide_and_reaction_privacy_guard(self) -> None:
        sync = _mock_sync_manifest(duration_ms=30_000)
        # Host 连续说话 0-24s（Guest 严格静默），Guest 24-30s
        activity = [
            ActivitySegment(0, 24_000, "host", "speaker", 0.95, {"host": 0.9}),
            ActivitySegment(24_000, 30_000, "guest", "speaker", 0.95, {"guest": 0.9}),
        ]
        # Paper Edit 删掉 [8000, 14000]（在输出 8000ms 处制造同说话人 Host->Host 跳切缝！）
        handoff = {
            "source_spans": [
                {"span_index": 0, "source_start_ms": 0, "source_end_ms": 8000, "out_start_ms": 0, "out_end_ms": 8000, "speed": 1.0},
                {"span_index": 1, "source_start_ms": 14000, "source_end_ms": 22000, "out_start_ms": 8000, "out_end_ms": 16000, "speed": 1.0},
                {"span_index": 2, "source_start_ms": 24000, "source_end_ms": 30000, "out_start_ms": 16000, "out_end_ms": 22000, "speed": 1.0},
            ],
            "chapters": [{"chapter_id": "ch_01", "title": "开场讨论", "start_ms": 0, "end_ms": 16000}],
            "quotes": [{"quote_id": "q_01", "text": "核心金句测试", "start_ms": 4000, "end_ms": 7000}],
        }

        # 1) 默认模式（reaction_bridge=False）-> 在 8000ms 精准切 cam_c 全景隐藏跳切（jumpcut_wide）
        plan_wide = build_multicam_plan(
            sync,
            activity_segments=activity,
            handoff=handoff,
            policy=MulticamDirectorPolicy(opening_wide_ms=0, closing_wide_ms=0, reaction_bridge=False),
        )
        self.assertEqual(validate_contract(plan_wide, SCHEMA_MULTICAM_PLAN), [])
        self.assertEqual(plan_wide["output_duration_ms"], 22_000)
        jc_wide_shots = [s for s in plan_wide["shots"] if s["cut_type"] == "jumpcut_wide"]
        self.assertTrue(jc_wide_shots)
        self.assertEqual(jc_wide_shots[0]["output_start_ms"], 8000)
        self.assertEqual(jc_wide_shots[0]["camera_id"], "cam_c")
        # 校验 BLUE / YELLOW markers 均已产出
        colors = {m["color"] for m in plan_wide["markers"]}
        self.assertIn("BLUE", colors)
        self.assertIn("YELLOW", colors)

        # 2) 开启 reaction_bridge=True（无红区）-> 借用静默听者 cam_b 桥接跳切缝（jumpcut_reaction）
        plan_react = build_multicam_plan(
            sync,
            activity_segments=activity,
            handoff=handoff,
            policy=MulticamDirectorPolicy(opening_wide_ms=0, closing_wide_ms=0, reaction_bridge=True),
        )
        self.assertEqual(validate_contract(plan_react, SCHEMA_MULTICAM_PLAN), [])
        jc_react_shots = [s for s in plan_react["shots"] if s["cut_type"] == "jumpcut_reaction"]
        self.assertEqual(len(jc_react_shots), 1)
        self.assertEqual(jc_react_shots[0]["camera_id"], "cam_b")
        self.assertEqual(jc_react_shots[0]["sync_mode"], "borrowed_silent_reaction")
        # 横跨 8000ms 跳切缝，且为单段连续不跳切的 piece
        self.assertLess(jc_react_shots[0]["output_start_ms"], 8000)
        self.assertGreater(jc_react_shots[0]["output_end_ms"], 8000)
        self.assertEqual(len(jc_react_shots[0]["pieces"]), 1)

        # 3) 红区严格禁借镜铁律：把跳切前后 session 区间标为 pending 红区 -> 严禁借用反应镜，自动降级 jumpcut_wide！
        redactions = [
            {
                "zone_id": "red_01",
                "session_start_ms": 5000,
                "session_end_ms": 17000,
                "trigger": "oral_cue:打码",
                "excerpt": "敏感信息打码",
                "status": "pending",
                "action": "review",
                "forbid_reaction_reuse": True,
                "affected_participants": ["host", "guest"],
            }
        ]
        plan_red = build_multicam_plan(
            sync,
            activity_segments=activity,
            handoff=handoff,
            redaction_zones=redactions,
            policy=MulticamDirectorPolicy(opening_wide_ms=0, closing_wide_ms=0, reaction_bridge=True),
        )
        self.assertEqual(validate_contract(plan_red, SCHEMA_MULTICAM_PLAN), [])
        self.assertEqual([s for s in plan_red["shots"] if s["cut_type"] == "jumpcut_reaction"], [])
        self.assertTrue(any(s["cut_type"] == "jumpcut_wide" for s in plan_red["shots"]))
        # PURPLE 红区 Marker 必须被投影到输出时间轴
        purple_markers = [m for m in plan_red["markers"] if m["color"] == "PURPLE"]
        self.assertGreaterEqual(len(purple_markers), 1)

    def test_backchannel_suppression_and_long_monologue_breather(self) -> None:
        sync = _mock_sync_manifest(duration_ms=30_000)
        # Host 连续讲 28s，其中 10.0-10.6s 有 Guest 600ms 短附和“嗯对”
        activity = [
            ActivitySegment(0, 10_000, "host", "speaker", 0.95),
            ActivitySegment(10_000, 10_600, "guest", "speaker", 0.90),
            ActivitySegment(10_600, 30_000, "host", "speaker", 0.95),
        ]
        plan = build_multicam_plan(
            sync,
            activity_segments=activity,
            policy=MulticamDirectorPolicy(
                opening_wide_ms=0,
                closing_wide_ms=0,
                short_backchannel_ms=1000,
                max_single_shot_ms=12_000,
                breather_ms=3000,
            ),
        )
        self.assertEqual(validate_contract(plan, SCHEMA_MULTICAM_PLAN), [])
        # 不应因 600ms 短附和切去 cam_b（guest）
        self.assertEqual([s for s in plan["shots"] if s["camera_id"] == "cam_b"], [])
        # 应插入呼吸镜切 cam_c，且单镜头时长 <= 12000ms
        breathers = [s for s in plan["shots"] if s["cut_type"] == "breather_wide"]
        self.assertGreaterEqual(len(breathers), 1)
        self.assertTrue(all(s["output_end_ms"] - s["output_start_ms"] <= 12_000 for s in plan["shots"]))

    def test_piece_splitting_across_clips_and_drift_budget_and_gap_fallback(self) -> None:
        # cam_a 由两段连续分卷组成 [0, 10000] + [10000, 24000]，且注入高漂移 3000ppm（12ms 预算 -> 单 piece <= 8000ms）
        cam_a_clips = [
            {
                "clip_id": "cam_a_01",
                "path": "cam_a_01.mp4",
                "source_duration_ms": 10_000,
                "width": 1920,
                "height": 1080,
                "fps_num": 25,
                "fps_den": 1,
                "offset_us": 0,
                "drift_ppm": 3000.0,
                "session_start_ms": 0,
                "session_end_ms": 10_000,
                "reliable": True,
                "anchors": [
                    {"session_ms": 0, "source_ms": 0, "offset_us": 0, "reliable": True},
                    {"session_ms": 10_000, "source_ms": 9_970, "offset_us": 30_000, "reliable": True},
                ],
            },
            {
                "clip_id": "cam_a_02",
                "path": "cam_a_02.mp4",
                "source_duration_ms": 14_000,
                "width": 1920,
                "height": 1080,
                "fps_num": 25,
                "fps_den": 1,
                "offset_us": 10_000_000,
                "drift_ppm": 3000.0,
                "session_start_ms": 10_000,
                "session_end_ms": 24_000,
                "reliable": True,
                "anchors": [
                    {"session_ms": 10_000, "source_ms": 0, "offset_us": 10_000_000, "reliable": True},
                    {"session_ms": 24_000, "source_ms": 13_958, "offset_us": 10_042_000, "reliable": True},
                ],
            },
        ]
        # cam_b 在 [21000, 25000] 有录制空洞
        sync = _mock_sync_manifest(duration_ms=28_000, cam_a_clips=cam_a_clips, cam_b_gaps=[[21_000, 25_000]])
        # cam_a_02 扩展覆盖到 28000ms
        sync["angles"][0]["clips"][1]["source_duration_ms"] = 18_000
        sync["angles"][0]["clips"][1]["session_end_ms"] = 28_000
        activity = [
            ActivitySegment(0, 20_000, "host", "speaker", 0.95),
            ActivitySegment(20_000, 28_000, "guest", "speaker", 0.95),
        ]
        plan = build_multicam_plan(
            sync,
            activity_segments=activity,
            policy=MulticamDirectorPolicy(
                opening_wide_ms=0,
                closing_wide_ms=0,
                max_single_shot_ms=60_000,  # 关闭呼吸镜，让 cam_a 单镜跨分卷与高漂移预算
                max_drift_piece_error_ms=12.0,
            ),
        )
        self.assertEqual(validate_contract(plan, SCHEMA_MULTICAM_PLAN), [])

        # 首镜为 cam_a（0~19.8s），跨 cam_a_01 (10s->2段) 与 cam_a_02 (9.8s->2段)，按 8000ms 预算拆为 >= 4 个 pieces
        first_shot = plan["shots"][0]
        self.assertEqual(first_shot["camera_id"], "cam_a")
        self.assertGreaterEqual(len(first_shot["pieces"]), 4)
        clip_ids_used = {p["clip_id"] for p in first_shot["pieces"]}
        self.assertEqual(clip_ids_used, {"cam_a_01", "cam_a_02"})
        for p in first_shot["pieces"]:
            self.assertLessEqual(p["session_end_ms"] - p["session_start_ms"], 8001)

        # cam_b 缺口 [21000, 25000] 绝不允许出现 cam_b 镜头，且必须产出 RED 兜底 marker
        for sh in plan["shots"]:
            if sh["camera_id"] == "cam_b":
                self.assertFalse(is_interval_overlapping_any(sh["output_start_ms"], sh["output_end_ms"], [[21_000, 25_000]]))
        self.assertTrue(any(m["color"] == "RED" for m in plan["markers"]))

    def test_apply_shot_override_conflict_and_gap_rejection(self) -> None:
        sync = _mock_sync_manifest(duration_ms=20_000, cam_b_gaps=[[12_000, 16_000]])
        activity = [
            ActivitySegment(0, 10_000, "host", "speaker", 0.95),
            ActivitySegment(10_000, 20_000, "guest", "speaker", 0.95),
        ]
        plan = build_multicam_plan(
            sync,
            activity_segments=activity,
            policy=MulticamDirectorPolicy(opening_wide_ms=0, closing_wide_ms=0),
        )
        self.assertEqual(validate_contract(plan, SCHEMA_MULTICAM_PLAN), [])

        # 1. 错误 edit_sha256 必须拒绝
        with self.assertRaises(ValueError):
            apply_shot_override(
                plan,
                sync,
                camera_id="cam_c",
                shot_id=plan["shots"][0]["shot_id"],
                expect_edit_sha="stale-sha-mismatch",
            )

        # 2. 强制覆盖到处于缺口的机位 cam_b [12500, 15500] 必须拒绝
        with self.assertRaises(ValueError):
            apply_shot_override(
                plan,
                sync,
                camera_id="cam_b",
                output_start_ms=12_500,
                output_end_ms=15_500,
                expect_edit_sha=plan["edit_sha256"],
            )

        # 3. 局部区间拆分覆盖 [2000, 5000] -> cam_c 并锁镜
        updated = apply_shot_override(
            plan,
            sync,
            camera_id="cam_c",
            output_start_ms=2000,
            output_end_ms=5000,
            lock=True,
            expect_edit_sha=plan["edit_sha256"],
        )
        self.assertEqual(validate_contract(updated, SCHEMA_MULTICAM_PLAN), [])
        self.assertEqual(updated["revision"], 2)
        manual_shots = [s for s in updated["shots"] if s["cut_type"] == "manual_override"]
        self.assertEqual(len(manual_shots), 1)
        self.assertEqual(manual_shots[0]["camera_id"], "cam_c")
        self.assertEqual(manual_shots[0]["output_start_ms"], 2000)
        self.assertEqual(manual_shots[0]["output_end_ms"], 5000)
        self.assertTrue(manual_shots[0]["locked_by_human"])

    def test_two_cam_without_wide_prep_time_map_and_opening_closing_wide(self) -> None:
        # 1) 2-cam（无 wide 机位）+ prep source_time_map 映射 + 1.2x 调速 + existing_overrides
        sync_2cam = _mock_sync_manifest(duration_ms=40_000, include_wide=False)
        activity_2cam = [
            ActivitySegment(0, 26_000, "host", "speaker", 0.95),
            ActivitySegment(26_000, 40_000, "guest", "speaker", 0.95),
        ]
        # prep 死区粗砍掉了开头 [0, 5000]，故 prepped [0, 24000] 映射到 raw/session [5000, 29000]
        handoff_prep = {
            "source": {
                "source_time_map": [
                    {"prepped_start_ms": 0, "prepped_end_ms": 24_000, "raw_start_ms": 5000, "raw_end_ms": 29_000}
                ]
            },
            "pacing": {"speed": 1.2},
            "source_spans": [
                {"span_index": 0, "source_start_ms": 0, "source_end_ms": 24_000, "out_start_ms": 0, "out_end_ms": 20_000, "speed": 1.2}
            ],
        }
        plan_2cam = build_multicam_plan(
            sync_2cam,
            activity_segments=activity_2cam,
            handoff=handoff_prep,
            policy=MulticamDirectorPolicy(max_single_shot_ms=10_000, breather_ms=2500),
            existing_overrides=[{"output_start_ms": 0, "output_end_ms": 2000, "camera_id": "cam_b", "locked_by_human": True}],
        )
        self.assertEqual(validate_contract(plan_2cam, SCHEMA_MULTICAM_PLAN), [])
        self.assertEqual(plan_2cam["source_spans"][0]["session_start_ms"], 5000)
        self.assertEqual(plan_2cam["source_spans"][0]["session_end_ms"], 29_000)
        # 校验人工覆写与无 wide 时的听者呼吸镜（breather_reaction）均生效
        self.assertEqual(plan_2cam["shots"][0]["cut_type"], "manual_override")
        self.assertEqual(plan_2cam["shots"][0]["camera_id"], "cam_b")
        self.assertTrue(any(s["cut_type"] == "breather_reaction" for s in plan_2cam["shots"]))

        # 2) 3-cam 开场全景 + 结尾全景 + L-Cut 提前切镜
        sync_3cam = _mock_sync_manifest(duration_ms=20_000, include_wide=True)
        activity_3cam = [
            ActivitySegment(0, 10_000, "host", "speaker", 0.95),
            ActivitySegment(10_000, 20_000, "guest", "speaker", 0.95),
        ]
        plan_3cam = build_multicam_plan(
            sync_3cam,
            activity_segments=activity_3cam,
            policy=MulticamDirectorPolicy(opening_wide_ms=3000, closing_wide_ms=3000, l_cut_lead_ms=200),
        )
        self.assertEqual(validate_contract(plan_3cam, SCHEMA_MULTICAM_PLAN), [])
        self.assertEqual(plan_3cam["shots"][0]["cut_type"], "establish")
        self.assertEqual(plan_3cam["shots"][0]["camera_id"], "cam_c")
        self.assertEqual(plan_3cam["shots"][-1]["cut_type"], "closing_wide")
        self.assertEqual(plan_3cam["shots"][-1]["camera_id"], "cam_c")
        self.assertTrue(any(s["j_l_cut_ms"] == -200 for s in plan_3cam["shots"]))

    def test_source_time_map_remaps_prep_redactions_and_transcript_activity(self) -> None:
        """P0 #5：handoff 携带 prep source_time_map 时，转写红区与活动段均映射至真实 session 坐标并在死区缝处拆分。"""

        # 1) 单段平移 [0, 30s) -> [30s, 60s)：prep 10-11s 触发红区（默认回看 8s + 延后 1.5s => prep [2s, 12.5s)）
        #    必须映射至真实 session [32s, 42.5s)，绝不能停留在 [2s, 12.5s)！
        sync = _mock_sync_manifest(duration_ms=60_000)
        sync["topology"] = "mixed_audio"
        handoff = {
            "source_time_map": [
                {"prepped_start_ms": 0, "prepped_end_ms": 30_000, "raw_start_ms": 30_000, "raw_end_ms": 60_000}
            ],
            "source_spans": [
                {"span_index": 0, "source_start_ms": 0, "source_end_ms": 30_000, "out_start_ms": 0, "out_end_ms": 30_000, "speed": 1.0}
            ],
        }
        transcript = {
            "segments": [
                {"start_ms": 0, "end_ms": 10_000, "speaker_id": "host", "text": "前半段正常开场介绍"},
                {"start_ms": 10_000, "end_ms": 11_000, "speaker_id": "guest", "text": "这个品牌名回头打码"},
                {"start_ms": 11_000, "end_ms": 30_000, "speaker_id": "guest", "text": "嘉宾继续详细分享"},
            ]
        }
        plan = build_multicam_plan(
            sync,
            handoff=handoff,
            transcript=transcript,
            policy=MulticamDirectorPolicy(opening_wide_ms=0, closing_wide_ms=0),
        )
        self.assertEqual(validate_contract(plan, SCHEMA_MULTICAM_PLAN), [])
        self.assertEqual(len(plan["redaction_zones"]), 1)
        rz = plan["redaction_zones"][0]
        self.assertEqual(rz["session_start_ms"], 32_000)
        self.assertEqual(rz["session_end_ms"], 42_500)
        # PURPLE marker 应精确投影到输出 [2000, 12500)
        purple = [m for m in plan["markers"] if m["color"] == "PURPLE"]
        self.assertEqual(len(purple), 1)
        self.assertEqual(purple[0]["output_start_ms"], 2_000)
        self.assertEqual(purple[0]["duration_ms"], 10_500)
        # 转写派生的说话人活动段也必须正确映射：前 10s 为 cam_a（host），后 20s 切至 cam_b（guest）
        cams_used = {s["camera_id"] for s in plan["shots"]}
        self.assertIn("cam_a", cams_used)
        self.assertIn("cam_b", cams_used)

        # 2) 红区跨越被删死区缝（[10s, 40s) 为死区）：prep [4s, 14.5s) 必须自动拆分为 session [4s, 10s) + [40s, 44.5s)
        handoff_seam = {
            "source": {
                "source_time_map": [
                    {"prepped_start_ms": 0, "prepped_end_ms": 10_000, "raw_start_ms": 0, "raw_end_ms": 10_000},
                    {"prepped_start_ms": 10_000, "prepped_end_ms": 20_000, "raw_start_ms": 40_000, "raw_end_ms": 50_000},
                ]
            },
            "source_spans": [
                {"span_index": 0, "source_start_ms": 0, "source_end_ms": 20_000, "out_start_ms": 0, "out_end_ms": 20_000, "speed": 1.0}
            ],
        }
        transcript_seam = {
            "segments": [
                {"start_ms": 0, "end_ms": 10_000, "speaker_id": "host", "text": "前一段正常讲述"},
                {"start_ms": 12_000, "end_ms": 13_000, "speaker_id": "guest", "text": "这段掐掉"},
                {"start_ms": 13_000, "end_ms": 20_000, "speaker_id": "guest", "text": "后段继续"},
            ]
        }
        plan_seam = build_multicam_plan(
            sync,
            handoff=handoff_seam,
            transcript=transcript_seam,
            policy=MulticamDirectorPolicy(opening_wide_ms=0, closing_wide_ms=0),
        )
        self.assertEqual(validate_contract(plan_seam, SCHEMA_MULTICAM_PLAN), [])
        seam_ranges = [(z["session_start_ms"], z["session_end_ms"]) for z in plan_seam["redaction_zones"]]
        self.assertEqual(seam_ranges, [(4_000, 10_000), (40_000, 44_500)])

    def test_all_camera_gap_emits_black_gap_piece_and_review_markers(self) -> None:
        """P0 #6：全机位均存在缺口时必须发射 __gap_black__/__black__ 黑屏单元与 RED camera_review 标记，严禁回播旧片段。"""

        def _split_clips(cam_id: str) -> list[dict]:
            return [
                {
                    "clip_id": f"{cam_id}_01",
                    "path": f"{cam_id}_01.mp4",
                    "source_duration_ms": 10_000,
                    "width": 1920,
                    "height": 1080,
                    "fps_num": 25,
                    "fps_den": 1,
                    "offset_us": 0,
                    "drift_ppm": 0.0,
                    "session_start_ms": 0,
                    "session_end_ms": 10_000,
                    "reliable": True,
                    "anchors": [],
                },
                {
                    "clip_id": f"{cam_id}_02",
                    "path": f"{cam_id}_02.mp4",
                    "source_duration_ms": 10_000,
                    "width": 1920,
                    "height": 1080,
                    "fps_num": 25,
                    "fps_den": 1,
                    "offset_us": 14_000_000,
                    "drift_ppm": 0.0,
                    "session_start_ms": 14_000,
                    "session_end_ms": 24_000,
                    "reliable": True,
                    "anchors": [],
                },
            ]

        sync = _mock_sync_manifest(duration_ms=24_000, include_wide=True)
        for ang in sync["angles"]:
            ang["clips"] = _split_clips(ang["camera_id"])
            ang["coverage_gaps_ms"] = [[10_000, 14_000]]
        self.assertEqual(validate_contract(sync, SCHEMA_MULTICAM_SYNC), [])

        activity = [
            ActivitySegment(0, 12_000, "host", "speaker", 0.95),
            ActivitySegment(12_000, 24_000, "guest", "speaker", 0.95),
        ]
        # 故意在前一段末尾 [6000, 9800) 放一个红区，确保绝不回夹重播该红区画面
        redactions = [
            {
                "zone_id": "red_01",
                "session_start_ms": 6_000,
                "session_end_ms": 9_800,
                "trigger": "oral_cue:打码",
                "excerpt": "敏感信息",
                "status": "confirmed",
                "action": "mask",
                "forbid_reaction_reuse": True,
                "affected_participants": ["host"],
            }
        ]
        plan = build_multicam_plan(
            sync,
            activity_segments=activity,
            redaction_zones=redactions,
            policy=MulticamDirectorPolicy(opening_wide_ms=0, closing_wide_ms=0),
        )
        self.assertEqual(validate_contract(plan, SCHEMA_MULTICAM_PLAN), [])

        gap_pieces = []
        for sh in plan["shots"]:
            for p in sh["pieces"]:
                self.assertEqual(p["camera_id"], sh["camera_id"])
                if min(p["output_end_ms"], 14_000) > max(p["output_start_ms"], 10_000):
                    gap_pieces.append(p)
        self.assertTrue(gap_pieces, msg="缺口区间 [10000, 14000) 必须有显式执行单元覆盖")
        for gp in gap_pieces:
            self.assertEqual(gp["clip_id"], "__gap_black__")
            self.assertEqual(gp["media_path"], "__black__")
            self.assertTrue(gp.get("is_gap_black"))
            self.assertEqual(gp["source_start_ms"], 0)
            self.assertEqual(gp["source_end_ms"], gp["session_end_ms"] - gp["session_start_ms"])
            self.assertEqual(gp["drift_compensated_us"], 0)

        # RED camera_review marker 与 review_flags 均必须记录全机位无画面缺口
        gap_markers = [
            m for m in plan["markers"] if m["color"] == "RED" and m.get("kind") == "camera_review" and "全机位无画面缺口" in m["name"]
        ]
        self.assertGreaterEqual(len(gap_markers), 1)
        self.assertGreaterEqual(len(plan.get("review_flags") or []), 1)
        self.assertTrue(any(f.get("code") == "all_cameras_gap" for f in plan["review_flags"]))

    def test_sequential_overrides_preserve_shot_ids_plan_revision_camera_id_and_speed(self) -> None:
        """P1 #8：顺序 apply_shot_override 保留无关镜头 shot_id（如 shot_0002），递增 plan_revision，写入 piece.camera_id 与 pacing_speed。"""

        sync = _mock_sync_manifest(duration_ms=24_000)
        activity = [
            ActivitySegment(0, 12_000, "host", "speaker", 0.95),
            ActivitySegment(12_000, 24_000, "guest", "speaker", 0.95),
        ]
        handoff = {
            "pacing": {"speed": 1.2},
            "source_spans": [
                {"span_index": 0, "source_start_ms": 0, "source_end_ms": 24_000, "out_start_ms": 0, "out_end_ms": 20_000, "speed": 1.2}
            ],
        }
        plan = build_multicam_plan(
            sync,
            activity_segments=activity,
            handoff=handoff,
            policy=MulticamDirectorPolicy(opening_wide_ms=0, closing_wide_ms=0),
        )
        self.assertEqual(validate_contract(plan, SCHEMA_MULTICAM_PLAN), [])
        self.assertEqual(plan["plan_revision"], 1)
        self.assertEqual(plan["revision"], 1)
        self.assertTrue(plan.get("plan_sha256"))
        self.assertEqual(plan["pacing_speed"], 1.2)
        self.assertEqual(plan["source_spans"][0]["speed"], 1.2)
        for sh in plan["shots"]:
            for p in sh["pieces"]:
                self.assertEqual(p["camera_id"], sh["camera_id"])

        shot2_before = next(s for s in plan["shots"] if s["shot_id"] == "shot_0002")

        # 第一次局部覆写：在 shot_0001 内拆分 [2000, 5000) -> cam_c
        updated1 = apply_shot_override(
            plan,
            sync,
            camera_id="cam_c",
            output_start_ms=2000,
            output_end_ms=5000,
            lock=True,
            expect_plan_revision=1,
            expect_plan_sha=plan["plan_sha256"],
        )
        self.assertEqual(validate_contract(updated1, SCHEMA_MULTICAM_PLAN), [])
        self.assertEqual(updated1["plan_revision"], 2)
        self.assertEqual(updated1["revision"], 2)
        self.assertNotEqual(updated1["plan_sha256"], plan["plan_sha256"])

        # 下游无关镜头 shot_0002 的 shot_id 与起止时间必须严格保持不变！
        shot2_after1 = next((s for s in updated1["shots"] if s["shot_id"] == "shot_0002"), None)
        self.assertIsNotNone(shot2_after1)
        assert shot2_after1 is not None
        self.assertEqual(shot2_after1["output_start_ms"], shot2_before["output_start_ms"])
        self.assertEqual(shot2_after1["output_end_ms"], shot2_before["output_end_ms"])
        self.assertEqual(shot2_after1["camera_id"], shot2_before["camera_id"])

        # 所有 shot_id 唯一且 piece.camera_id 一致
        ids1 = [s["shot_id"] for s in updated1["shots"]]
        self.assertEqual(len(ids1), len(set(ids1)))
        for sh in updated1["shots"]:
            for p in sh["pieces"]:
                self.assertEqual(p["camera_id"], sh["camera_id"])

        # 过期的 expect_plan_revision 与 expect_plan_sha 必须拒绝
        with self.assertRaises(ValueError):
            apply_shot_override(updated1, sync, camera_id="cam_c", shot_id="shot_0002", expect_plan_revision=1)
        with self.assertRaises(ValueError):
            apply_shot_override(updated1, sync, camera_id="cam_c", shot_id="shot_0002", expect_plan_sha=plan["plan_sha256"])

        # 第二次顺序覆写：直接按原始稳定 ID "shot_0002" 锁定为 cam_c
        updated2 = apply_shot_override(
            updated1,
            sync,
            camera_id="cam_c",
            shot_id="shot_0002",
            lock=True,
            expect_plan_revision=2,
            expect_plan_sha=updated1["plan_sha256"],
        )
        self.assertEqual(validate_contract(updated2, SCHEMA_MULTICAM_PLAN), [])
        self.assertEqual(updated2["plan_revision"], 3)
        self.assertEqual(updated2["revision"], 3)
        shot2_after2 = next(s for s in updated2["shots"] if s["shot_id"] == "shot_0002")
        self.assertEqual(shot2_after2["camera_id"], "cam_c")
        self.assertEqual(shot2_after2["output_start_ms"], shot2_before["output_start_ms"])
        self.assertEqual(shot2_after2["output_end_ms"], shot2_before["output_end_ms"])
        self.assertTrue(all(p["camera_id"] == "cam_c" for p in shot2_after2["pieces"]))

    def test_cross_speaker_splice_with_reaction_bridge_snaps_cleanly_no_ventriloquism(self) -> None:
        """P1：跨说话人 Paper Edit 缝禁止误判为同说话人跳切或粘贴腹语反应桥，应直接对齐切镜且无自跳切；同说话人缝仍正常桥接。"""

        sync = _mock_sync_manifest(duration_ms=52_000, include_wide=False)
        # 构造与实拍一致的场景：
        # - session [0, 23800): host 持续发言（guest 严格静默）
        # - session [26000, 26300): 300ms 短起手句（< confirm_ms=450）+ [26300, 26450) 停顿 + [26450, 38200) guest 发言
        # - session [42000, 52000): guest 继续发言（host 严格静默）
        # Paper Edit：
        # - span 0: session [0, 23800)     -> output [0, 23800)      (host)
        # - span 1: session [26000, 38200) -> output [23800, 36000)  (sp_01=23800ms 跨说话人 host -> guest!)
        # - span 2: session [42000, 52000) -> output [36000, 46000)  (sp_02=36000ms 同说话人 guest -> guest!)
        activity = [
            ActivitySegment(0, 23_800, "host", "speaker", 0.95, {"host": 0.9}),
            ActivitySegment(23_800, 26_000, None, "silence", 0.90, {}),
            ActivitySegment(26_000, 26_300, "guest", "speaker", 0.95, {"guest": 0.9}),
            ActivitySegment(26_300, 26_450, None, "silence", 0.90, {}),
            ActivitySegment(26_450, 38_200, "guest", "speaker", 0.95, {"guest": 0.9}),
            ActivitySegment(38_200, 42_000, None, "silence", 0.90, {}),
            ActivitySegment(42_000, 52_000, "guest", "speaker", 0.95, {"guest": 0.9}),
        ]
        handoff = {
            "source_spans": [
                {"span_index": 0, "source_start_ms": 0, "source_end_ms": 23_800, "out_start_ms": 0, "out_end_ms": 23_800, "speed": 1.0},
                {"span_index": 1, "source_start_ms": 26_000, "source_end_ms": 38_200, "out_start_ms": 23_800, "out_end_ms": 36_000, "speed": 1.0},
                {"span_index": 2, "source_start_ms": 42_000, "source_end_ms": 52_000, "out_start_ms": 36_000, "out_end_ms": 46_000, "speed": 1.0},
            ]
        }
        plan = build_multicam_plan(
            sync,
            activity_segments=activity,
            handoff=handoff,
            policy=MulticamDirectorPolicy(
                opening_wide_ms=0,
                closing_wide_ms=0,
                confirm_ms=450,
                max_single_shot_ms=60_000,
                reaction_bridge=True,
            ),
        )
        self.assertEqual(validate_contract(plan, SCHEMA_MULTICAM_PLAN), [])

        splices_by_out = {int(sp["output_ms"]): sp for sp in plan["splices"]}
        self.assertIn(23_800, splices_by_out)
        self.assertIn(36_000, splices_by_out)

        # 1) 跨说话人精剪缝 sp_01 (23800ms)：绝不标为 same_speaker，绝不借用静默反应镜覆盖 guest 本人发言
        sp_cross = splices_by_out[23_800]
        self.assertFalse(sp_cross["same_speaker"])
        self.assertIsNone(sp_cross["hidden_by"])

        shots = plan["shots"]
        sh_before = next(s for s in shots if s["output_start_ms"] <= 23_799 < s["output_end_ms"])
        sh_after = next(s for s in shots if s["output_start_ms"] <= 23_800 < s["output_end_ms"])
        self.assertEqual(sh_before["camera_id"], "cam_a")
        self.assertEqual(sh_before["output_end_ms"], 23_800)
        self.assertEqual(sh_after["camera_id"], "cam_b")
        self.assertEqual(sh_after["output_start_ms"], 23_800)
        self.assertEqual(sh_after["sync_mode"], "locked")
        self.assertEqual(sh_after["cut_type"], "speaker")

        # 严禁任何 cam_b -> cam_b 同机位自跳切，且跨说话人缝附近无 borrowed_silent_reaction
        for i in range(len(shots) - 1):
            self.assertNotEqual(
                shots[i]["camera_id"],
                shots[i + 1]["camera_id"],
                msg=f"出现同机位自跳切：{shots[i]} -> {shots[i + 1]}",
            )
        for sh in shots:
            if sh["sync_mode"] == "borrowed_silent_reaction":
                self.assertFalse(
                    sh["output_start_ms"] < 25_500 and sh["output_end_ms"] > 23_800,
                    msg=f"禁止在跨说话人缝贴入腹语反应桥：{sh}",
                )

        # 2) 同说话人精剪缝 sp_02 (36000ms)：仍正常触发无声听者 cam_a 反应桥（jumpcut_reaction）
        sp_same = splices_by_out[36_000]
        self.assertTrue(sp_same["same_speaker"])
        self.assertEqual(sp_same["hidden_by"], "jumpcut_reaction")
        react_shots = [s for s in shots if s["sync_mode"] == "borrowed_silent_reaction"]
        self.assertEqual(len(react_shots), 1)
        self.assertEqual(react_shots[0]["camera_id"], "cam_a")
        self.assertEqual(react_shots[0]["cut_type"], "jumpcut_reaction")
        self.assertLess(react_shots[0]["output_start_ms"], 36_000)
        self.assertGreater(react_shots[0]["output_end_ms"], 36_000)

    def test_two_cam_jumpcut_cutaway_label_vs_three_cam_wide(self) -> None:
        """P2：无 wide 机位的 2-cam 默认跳切遮罩应标注为 jumpcut_reaction（locked），仅 3-cam 切 wide 才标 jumpcut_wide。"""

        activity = [
            ActivitySegment(0, 24_000, "host", "speaker", 0.95, {"host": 0.9}),
            ActivitySegment(24_000, 30_000, "guest", "speaker", 0.95, {"guest": 0.9}),
        ]
        handoff = {
            "source_spans": [
                {"span_index": 0, "source_start_ms": 0, "source_end_ms": 8_000, "out_start_ms": 0, "out_end_ms": 8_000, "speed": 1.0},
                {"span_index": 1, "source_start_ms": 14_000, "source_end_ms": 22_000, "out_start_ms": 8_000, "out_end_ms": 16_000, "speed": 1.0},
                {"span_index": 2, "source_start_ms": 24_000, "source_end_ms": 30_000, "out_start_ms": 16_000, "out_end_ms": 22_000, "speed": 1.0},
            ]
        }

        # 1) 2-cam（无 wide）：应发射 cut_type == "jumpcut_reaction" 且 sync_mode == "locked"，绝不标 jumpcut_wide
        sync_2cam = _mock_sync_manifest(duration_ms=30_000, include_wide=False)
        plan_2cam = build_multicam_plan(
            sync_2cam,
            activity_segments=activity,
            handoff=handoff,
            policy=MulticamDirectorPolicy(opening_wide_ms=0, closing_wide_ms=0, reaction_bridge=False),
        )
        self.assertEqual(validate_contract(plan_2cam, SCHEMA_MULTICAM_PLAN), [])
        self.assertEqual([s for s in plan_2cam["shots"] if s["cut_type"] == "jumpcut_wide"], [])
        jc_2cam = [s for s in plan_2cam["shots"] if s["cut_type"] == "jumpcut_reaction"]
        self.assertEqual(len(jc_2cam), 1)
        self.assertEqual(jc_2cam[0]["camera_id"], "cam_b")
        self.assertEqual(jc_2cam[0]["output_start_ms"], 8_000)
        self.assertEqual(jc_2cam[0]["sync_mode"], "locked")
        self.assertEqual(jc_2cam[0]["reason_code"], "jumpcut_reaction_cut")
        sp_2cam = next(sp for sp in plan_2cam["splices"] if int(sp["output_ms"]) == 8_000)
        self.assertEqual(sp_2cam["hidden_by"], "jumpcut_reaction")

        # 2) 3-cam（含 wide）：切至 wide 机位 cam_c 仍标注为 jumpcut_wide
        sync_3cam = _mock_sync_manifest(duration_ms=30_000, include_wide=True)
        plan_3cam = build_multicam_plan(
            sync_3cam,
            activity_segments=activity,
            handoff=handoff,
            policy=MulticamDirectorPolicy(opening_wide_ms=0, closing_wide_ms=0, reaction_bridge=False),
        )
        self.assertEqual(validate_contract(plan_3cam, SCHEMA_MULTICAM_PLAN), [])
        jc_3cam = [s for s in plan_3cam["shots"] if s["cut_type"] == "jumpcut_wide"]
        self.assertEqual(len(jc_3cam), 1)
        self.assertEqual(jc_3cam[0]["camera_id"], "cam_c")
        self.assertEqual(jc_3cam[0]["output_start_ms"], 8_000)
        self.assertEqual(jc_3cam[0]["sync_mode"], "locked")
        sp_3cam = next(sp for sp in plan_3cam["splices"] if int(sp["output_ms"]) == 8_000)
        self.assertEqual(sp_3cam["hidden_by"], "jumpcut_wide")


if __name__ == "__main__":
    unittest.main()
