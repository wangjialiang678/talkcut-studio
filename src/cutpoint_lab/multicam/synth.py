"""多机位独立真值测试夹具生成器（纯 Python stdlib + FFmpeg，零 NumPy/PIL 依赖）。

用于端到端验收多机位同步、串音隔离、导播切镜、色彩匹配与母带音频防污染铁律：
- 确定性双说话人宽带类语音音频（多谐波浊音脉冲 + 辅音包络，避免纯正弦导致相关峰模糊）；
- 可配置机位时间偏移、晶振漂移（ppm）、双麦串音（dB）、电池更换分卷断档、色偏；
- 相机内录音频污染指纹（Cam A 4200Hz / Cam B 4600Hz / Cam C 5000Hz），干净主麦/母带中完全不存在；
- 提供纯 stdlib Goertzel 窄带能量占比测量函数，校验成片音频零相机脏音泄漏。
"""

from __future__ import annotations

import array
import math
import os
import random
import struct
import subprocess
import wave
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..contracts import atomic_write_json
from ..prep.probe import resolve_media_tool

DEFAULT_OFFSETS_MS: dict[str, int] = {
    "cam_a": 0,
    "cam_b": 1200,
    "cam_c": -800,
}

CONTAMINATION_FREQS_HZ: dict[str, float] = {
    "cam_a": 4200.0,
    "cam_b": 4600.0,
    "cam_c": 5000.0,
}

_SAMPLE_RATE = 16000


def _clamp_int16(val: float) -> int:
    scaled = int(round(max(-1.0, min(1.0, val)) * 32767.0))
    return max(-32768, min(32767, scaled))


def _write_mono_wav_f32(path: Path, samples: list[float], sample_rate: int = _SAMPLE_RATE) -> Path:
    """将归一化浮点单声道样本原子写入 16-bit PCM WAV。"""

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.part.wav")
    pcm = array.array("h", (_clamp_int16(v) for v in samples))
    try:
        with wave.open(str(tmp_path), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(pcm.tobytes())
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
    return path


def _lowpass_3tap(samples: list[float], passes: int = 2) -> list[float]:
    """轻量 3 点低通平滑，压低 3.5kHz 以上宽带噪声底，使 4.2/4.6/5.0kHz 污染探针高信噪比可区分。"""

    buf = list(samples)
    n = len(buf)
    if n < 3:
        return buf
    for _ in range(passes):
        nxt = [0.0] * n
        nxt[0] = 0.75 * buf[0] + 0.25 * buf[1]
        for i in range(1, n - 1):
            nxt[i] = 0.25 * buf[i - 1] + 0.5 * buf[i] + 0.25 * buf[i + 1]
        nxt[n - 1] = 0.25 * buf[n - 2] + 0.75 * buf[n - 1]
        buf = nxt
    return buf


def _synthesize_speaker_track(
    num_samples: int,
    active_spans_s: list[tuple[float, float]],
    *,
    base_f0_hz: float,
    syllable_rate_hz: float,
    seed: int,
    sample_rate: int = _SAMPLE_RATE,
) -> list[float]:
    """合成带宽集中在 120Hz–2800Hz 的确定性类人声宽带信号（多谐波浊音 + 音节包络 + 低通辅音脉冲）。"""

    rng = random.Random(seed)
    out = [0.0] * num_samples
    two_pi = 2.0 * math.pi
    inv_sr = 1.0 / float(sample_rate)

    # 预先生成确定性低通辅音噪声底（保证 4200Hz 以上能量极低）
    raw_noise = [rng.uniform(-1.0, 1.0) for _ in range(num_samples)]
    soft_noise = _lowpass_3tap(raw_noise, passes=3)

    # 构建离散音节脉冲包络（确保不同时间窗口具备独特瞬态纹理，交叉相关尖峰唯一）
    for span_start_s, span_end_s in active_spans_s:
        i0 = max(0, int(round(span_start_s * sample_rate)))
        i1 = min(num_samples, int(round(span_end_s * sample_rate)))
        if i1 <= i0:
            continue

        # 在该发言段内随机排布非周期音节块（持续 110–260ms，间隔 30–110ms）
        cursor = i0
        phase = 0.0
        while cursor < i1:
            syl_len = int(rng.uniform(0.11, 0.26) * sample_rate)
            gap_len = int(rng.uniform(0.03, 0.11) * sample_rate)
            syl_end = min(i1, cursor + max(160, syl_len))
            f0_local = base_f0_hz * rng.uniform(0.86, 1.18)
            f0_slope = rng.uniform(-18.0, 18.0)
            amp = rng.uniform(0.32, 0.56)
            harm_w2 = rng.uniform(0.45, 0.72)
            harm_w3 = rng.uniform(0.28, 0.50)
            harm_w5 = rng.uniform(0.14, 0.28)
            harm_w7 = rng.uniform(0.06, 0.14)
            consonant_len = min(int(0.028 * sample_rate), max(32, (syl_end - cursor) // 5))
            span_len = max(1, syl_end - cursor)

            for idx in range(cursor, syl_end):
                rel = (idx - cursor) / float(span_len)
                # 平滑音节窗（快起慢落）
                env = math.sin(math.pi * rel) ** 0.75
                t_local = (idx - cursor) * inv_sr
                inst_f0 = max(80.0, f0_local + f0_slope * t_local)
                phase += two_pi * inst_f0 * inv_sr
                voiced = (
                    math.sin(phase)
                    + harm_w2 * math.sin(2.0 * phase)
                    + harm_w3 * math.sin(3.0 * phase)
                    + harm_w5 * math.sin(5.0 * phase)
                    + harm_w7 * math.sin(7.0 * phase)
                ) * 0.36
                cons = 0.42 * soft_noise[idx] if (idx - cursor) < consonant_len else 0.08 * soft_noise[idx]
                mod = 0.85 + 0.15 * math.sin(two_pi * syllable_rate_hz * (idx * inv_sr))
                out[idx] += amp * env * mod * (voiced + cons)

            cursor = syl_end + gap_len

    return _lowpass_3tap(out, passes=1)


def _sample_with_offset_and_drift(
    session_samples: list[float],
    *,
    source_start_s: float,
    source_duration_s: float,
    offset_ms: int,
    drift_ppm: float,
    contamination_hz: float | None,
    contamination_amp: float = 0.08,
    sample_rate: int = _SAMPLE_RATE,
) -> list[float]:
    """按 `t_session = offset_s + t_source * (1 + drift_ppm * 1e-6)` 采样相机内录音频并叠加污染指纹。"""

    n_src = max(1, int(round(source_duration_s * sample_rate)))
    n_sess = len(session_samples)
    offset_s = float(offset_ms) / 1000.0
    rate_scale = 1.0 + float(drift_ppm) * 1e-6
    two_pi = 2.0 * math.pi
    inv_sr = 1.0 / float(sample_rate)

    out = [0.0] * n_src
    for i in range(n_src):
        t_src = source_start_s + i * inv_sr
        t_sess = offset_s + t_src * rate_scale
        pos = t_sess * sample_rate
        val = 0.0
        if 0.0 <= pos < (n_sess - 1):
            idx0 = int(pos)
            frac = pos - idx0
            val = session_samples[idx0] * (1.0 - frac) + session_samples[idx0 + 1] * frac
        if contamination_hz is not None and contamination_hz > 0:
            val += contamination_amp * math.sin(two_pi * contamination_hz * t_src)
        out[i] = val
    return out


def _render_synthetic_camera_mp4(
    wav_path: Path,
    out_mp4: Path,
    *,
    duration_s: float,
    fps: int,
    width: int,
    height: int,
    bg_hex: str,
    box_colors: tuple[str, str, str],
    extra_vf: str = "",
    timeout_seconds: int = 120,
) -> Path:
    """用纯 FFmpeg lavfi 色块（含暗/中/亮三阶参考块）+ 机位内录音频生成真实 MP4。"""

    ffmpeg = resolve_media_tool("ffmpeg")
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    tmp_mp4 = out_mp4.with_name(f".{out_mp4.stem}.part.mp4")

    bx1 = max(2, width // 10)
    by1 = max(2, height // 6)
    bw = max(16, width // 4)
    bh = max(16, height // 2)

    vf_parts = [
        f"drawbox=x={bx1}:y={by1}:w={bw}:h={bh}:color={box_colors[0]}:t=fill",
        f"drawbox=x={bx1 + bw + max(4, width // 20)}:y={by1}:w={bw}:h={bh}:color={box_colors[1]}:t=fill",
        f"drawbox=x={bx1 + 2 * (bw + max(4, width // 20))}:y={by1}:w={bw}:h={bh}:color={box_colors[2]}:t=fill",
    ]
    if extra_vf.strip():
        vf_parts.append(extra_vf.strip())
    vf_parts.append("format=yuv420p")
    vf_expr = ",".join(vf_parts)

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
        f"color=c={bg_hex}:s={width}x{height}:r={fps}:d={duration_s:.6f}",
        "-i",
        str(wav_path),
        "-vf",
        vf_expr,
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-crf",
        "23",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-ar",
        str(_SAMPLE_RATE),
        "-ac",
        "1",
        "-shortest",
        str(tmp_mp4),
    ]
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout_seconds,
        )
        if proc.returncode != 0 or not tmp_mp4.exists():
            tail = "\n".join((proc.stderr or "").strip().splitlines()[-10:])
            raise RuntimeError(f"合成机位视频 {out_mp4.name} 失败（exit {proc.returncode}）：{tail}")
        os.replace(tmp_mp4, out_mp4)
    finally:
        if tmp_mp4.exists():
            try:
                tmp_mp4.unlink()
            except OSError:
                pass
    return out_mp4


def generate_synthetic_multicam_fixture(
    out_dir: str | Path,
    *,
    duration_s: float = 16.0,
    fps: int = 25,
    width: int = 640,
    height: int = 360,
    offsets_ms: Mapping[str, int] | None = None,
    drift_ppm: Mapping[str, float] | None = None,
    bleed_db: float = -10.0,
    include_split_gap: bool = False,
    include_color_shift: bool = False,
    include_camera_contamination: bool = True,
    seed: int = 42,
) -> dict[str, Any]:
    """生成独立真值 3 机位合成测试套件，并写出 `truth.json`。"""

    root = Path(out_dir)
    root.mkdir(parents=True, exist_ok=True)
    dur_s = max(4.0, float(duration_s))
    scale = dur_s / 16.0

    resolved_offsets: dict[str, int] = dict(DEFAULT_OFFSETS_MS)
    if offsets_ms:
        for k, v in offsets_ms.items():
            resolved_offsets[str(k)] = int(v)

    resolved_drift: dict[str, float] = {"cam_a": 0.0, "cam_b": 0.0, "cam_c": 0.0}
    if drift_ppm:
        for k, v in drift_ppm.items():
            resolved_drift[str(k)] = float(v)

    # 按 16s 基准等比例缩放五段经典播客发言轮次
    host_spans = [
        (0.0 * scale, 4.0 * scale),
        (8.0 * scale, 10.0 * scale),
        (10.0 * scale, 13.0 * scale),
    ]
    guest_spans = [
        (4.0 * scale, 8.0 * scale),
        (8.0 * scale, 10.0 * scale),
        (11.2 * scale, 11.6 * scale),
        (13.0 * scale, 16.0 * scale),
    ]

    speaker_turns = [
        {
            "turn_id": "turn_1",
            "speaker": "host",
            "kind": "solo",
            "start_ms": int(round(0.0 * scale * 1000)),
            "end_ms": int(round(4.0 * scale * 1000)),
        },
        {
            "turn_id": "turn_2",
            "speaker": "guest",
            "kind": "solo",
            "start_ms": int(round(4.0 * scale * 1000)),
            "end_ms": int(round(8.0 * scale * 1000)),
        },
        {
            "turn_id": "turn_3",
            "speaker": "both",
            "kind": "crosstalk",
            "start_ms": int(round(8.0 * scale * 1000)),
            "end_ms": int(round(10.0 * scale * 1000)),
        },
        {
            "turn_id": "turn_4",
            "speaker": "host",
            "kind": "solo_with_backchannel",
            "start_ms": int(round(10.0 * scale * 1000)),
            "end_ms": int(round(13.0 * scale * 1000)),
            "backchannel": {
                "speaker": "guest",
                "start_ms": int(round(11.2 * scale * 1000)),
                "end_ms": int(round(11.6 * scale * 1000)),
            },
        },
        {
            "turn_id": "turn_5",
            "speaker": "guest",
            "kind": "solo",
            "start_ms": int(round(13.0 * scale * 1000)),
            "end_ms": int(round(16.0 * scale * 1000)),
        },
    ]

    num_samples = int(round(dur_s * _SAMPLE_RATE))
    host_clean = _synthesize_speaker_track(
        num_samples,
        host_spans,
        base_f0_hz=142.0,
        syllable_rate_hz=3.8,
        seed=seed,
    )
    guest_clean = _synthesize_speaker_track(
        num_samples,
        guest_spans,
        base_f0_hz=224.0,
        syllable_rate_hz=4.4,
        seed=seed + 101,
    )

    # 房间声学串音（约 4ms 空气传播延迟）
    bleed_gain = 10.0 ** (float(bleed_db) / 20.0) if bleed_db is not None else 0.0
    bleed_delay = int(round(0.004 * _SAMPLE_RATE))
    mic_host = [0.0] * num_samples
    mic_guest = [0.0] * num_samples
    master_mix = [0.0] * num_samples
    for i in range(num_samples):
        g_del = guest_clean[i - bleed_delay] if i >= bleed_delay else 0.0
        h_del = host_clean[i - bleed_delay] if i >= bleed_delay else 0.0
        mic_host[i] = host_clean[i] + bleed_gain * g_del
        mic_guest[i] = guest_clean[i] + bleed_gain * h_del
        master_mix[i] = 0.65 * (host_clean[i] + guest_clean[i])

    mic_host_path = _write_mono_wav_f32(root / "mic_host.wav", mic_host)
    mic_guest_path = _write_mono_wav_f32(root / "mic_guest.wav", mic_guest)
    master_mix_path = _write_mono_wav_f32(root / "master_mix.wav", master_mix)

    # 各机位视觉色调（暗绯红 / 深海蓝 / 墨翡翠）与色偏选项
    cam_visuals: dict[str, tuple[str, tuple[str, str, str], str]] = {
        "cam_a": (
            "#6b2530",
            ("#321218", "#9c565e", "#d69da2"),
            "",
        ),
        "cam_b": (
            "#1e3058",
            ("#101b36", "#466399", "#8caad6"),
            "eq=brightness=-0.10:contrast=0.90,colorbalance=rs=-0.06:bs=0.06" if include_color_shift else "",
        ),
        "cam_c": (
            "#1f523e",
            ("#102c22", "#4b856b", "#92c4ac"),
            "eq=brightness=0.10:contrast=1.08,colorbalance=rs=0.06:bs=-0.05" if include_color_shift else "",
        ),
    }

    scratch_dir = root / "_scratch_audio"
    scratch_dir.mkdir(parents=True, exist_ok=True)

    cameras_truth: dict[str, dict[str, Any]] = {}
    gaps_truth: list[dict[str, Any]] = []

    for cam_id in ("cam_a", "cam_b", "cam_c"):
        off_ms = resolved_offsets.get(cam_id, 0)
        d_ppm = resolved_drift.get(cam_id, 0.0)
        contam_hz = CONTAMINATION_FREQS_HZ[cam_id] if include_camera_contamination else None
        bg_hex, boxes, shift_vf = cam_visuals[cam_id]

        # 机位录制总长度覆盖整场有效区间
        cam_full_dur_s = max(2.0, dur_s - (off_ms / 1000.0))

        if include_split_gap and cam_id == "cam_b" and cam_full_dur_s >= 6.0:
            # 模拟中途换电池造成的真实 2.0s 录制断档
            gap_dur_s = 2.0
            part1_dur_s = round((cam_full_dur_s - gap_dur_s) * 0.48, 3)
            part2_src_offset_s = part1_dur_s + gap_dur_s
            part2_dur_s = round(max(1.5, cam_full_dur_s - part2_src_offset_s), 3)

            part1_off_ms = off_ms
            part2_off_ms = int(round(off_ms + part2_src_offset_s * 1000.0 * (1.0 + d_ppm * 1e-6)))

            wav1 = _write_mono_wav_f32(
                scratch_dir / "cam_b_01.wav",
                _sample_with_offset_and_drift(
                    master_mix,
                    source_start_s=0.0,
                    source_duration_s=part1_dur_s,
                    offset_ms=part1_off_ms,
                    drift_ppm=d_ppm,
                    contamination_hz=contam_hz,
                ),
            )
            wav2 = _write_mono_wav_f32(
                scratch_dir / "cam_b_02.wav",
                _sample_with_offset_and_drift(
                    master_mix,
                    source_start_s=0.0,
                    source_duration_s=part2_dur_s,
                    offset_ms=part2_off_ms,
                    drift_ppm=d_ppm,
                    contamination_hz=contam_hz,
                ),
            )
            mp4_1 = _render_synthetic_camera_mp4(
                wav1,
                root / "cam_b_01.mp4",
                duration_s=part1_dur_s,
                fps=fps,
                width=width,
                height=height,
                bg_hex=bg_hex,
                box_colors=boxes,
                extra_vf=shift_vf,
            )
            mp4_2 = _render_synthetic_camera_mp4(
                wav2,
                root / "cam_b_02.mp4",
                duration_s=part2_dur_s,
                fps=fps,
                width=width,
                height=height,
                bg_hex=bg_hex,
                box_colors=boxes,
                extra_vf=shift_vf,
            )

            p1_sess_start = part1_off_ms
            p1_sess_end = int(round(part1_off_ms + part1_dur_s * 1000.0 * (1.0 + d_ppm * 1e-6)))
            p2_sess_start = part2_off_ms
            p2_sess_end = int(round(part2_off_ms + part2_dur_s * 1000.0 * (1.0 + d_ppm * 1e-6)))
            gaps_truth.append(
                {
                    "camera_id": cam_id,
                    "session_start_ms": p1_sess_end,
                    "session_end_ms": p2_sess_start,
                    "duration_ms": p2_sess_start - p1_sess_end,
                }
            )
            cameras_truth[cam_id] = {
                "camera_id": cam_id,
                "role": "guest",
                "offset_ms": off_ms,
                "drift_ppm": d_ppm,
                "contamination_hz": contam_hz,
                "clips": [
                    {
                        "clip_id": "cam_b_01",
                        "path": str(mp4_1),
                        "offset_us": part1_off_ms * 1000,
                        "source_duration_ms": int(round(part1_dur_s * 1000.0)),
                        "session_start_ms": p1_sess_start,
                        "session_end_ms": p1_sess_end,
                    },
                    {
                        "clip_id": "cam_b_02",
                        "path": str(mp4_2),
                        "offset_us": part2_off_ms * 1000,
                        "source_duration_ms": int(round(part2_dur_s * 1000.0)),
                        "session_start_ms": p2_sess_start,
                        "session_end_ms": p2_sess_end,
                    },
                ],
            }
            continue

        cam_wav = _write_mono_wav_f32(
            scratch_dir / f"{cam_id}.wav",
            _sample_with_offset_and_drift(
                master_mix,
                source_start_s=0.0,
                source_duration_s=cam_full_dur_s,
                offset_ms=off_ms,
                drift_ppm=d_ppm,
                contamination_hz=contam_hz,
            ),
        )
        cam_mp4 = _render_synthetic_camera_mp4(
            cam_wav,
            root / f"{cam_id}.mp4",
            duration_s=cam_full_dur_s,
            fps=fps,
            width=width,
            height=height,
            bg_hex=bg_hex,
            box_colors=boxes,
            extra_vf=shift_vf,
        )
        role = {"cam_a": "host", "cam_b": "guest", "cam_c": "wide"}[cam_id]
        sess_start = off_ms
        sess_end = int(round(off_ms + cam_full_dur_s * 1000.0 * (1.0 + d_ppm * 1e-6)))
        cameras_truth[cam_id] = {
            "camera_id": cam_id,
            "role": role,
            "offset_ms": off_ms,
            "drift_ppm": d_ppm,
            "contamination_hz": contam_hz,
            "clips": [
                {
                    "clip_id": f"{cam_id}_01",
                    "path": str(cam_mp4),
                    "offset_us": off_ms * 1000,
                    "source_duration_ms": int(round(cam_full_dur_s * 1000.0)),
                    "session_start_ms": sess_start,
                    "session_end_ms": sess_end,
                }
            ],
        }

    truth: dict[str, Any] = {
        "duration_s": dur_s,
        "duration_ms": int(round(dur_s * 1000.0)),
        "fps": int(fps),
        "width": int(width),
        "height": int(height),
        "sample_rate": _SAMPLE_RATE,
        "seed": int(seed),
        "bleed_db": float(bleed_db),
        "include_split_gap": bool(include_split_gap),
        "include_color_shift": bool(include_color_shift),
        "include_camera_contamination": bool(include_camera_contamination),
        "offsets_ms": resolved_offsets,
        "drift_ppm": resolved_drift,
        "contamination_freqs_hz": dict(CONTAMINATION_FREQS_HZ) if include_camera_contamination else {},
        "speaker_turns": speaker_turns,
        "gaps": gaps_truth,
        "audio": {
            "mic_host": str(mic_host_path),
            "mic_guest": str(mic_guest_path),
            "master_mix": str(master_mix_path),
        },
        "cameras": cameras_truth,
        "truth_path": str(root / "truth.json"),
    }
    atomic_write_json(root / "truth.json", truth)
    return truth


def _load_mono_pcm16_samples(media_path: Path, sample_rate: int) -> array.array:
    """读取单声道 16-bit PCM 样本；若非目标采样率单声道 WAV，自动通过 FFmpeg 解码到内存管道。"""

    if media_path.suffix.lower() == ".wav":
        try:
            with wave.open(str(media_path), "rb") as wf:
                if wf.getnchannels() == 1 and wf.getsampwidth() == 2 and wf.getframerate() == sample_rate:
                    raw = wf.readframes(wf.getnframes())
                    arr = array.array("h")
                    arr.frombytes(raw)
                    if struct.pack("=h", 1) != struct.pack("<h", 1):
                        arr.byteswap()
                    return arr
        except (wave.Error, OSError):
            pass

    ffmpeg = resolve_media_tool("ffmpeg")
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-i",
        str(media_path),
        "-vn",
        "-ac",
        "1",
        "-ar",
        str(sample_rate),
        "-f",
        "s16le",
        "pipe:1",
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"解码音频 {media_path} 失败：{detail}")
    arr = array.array("h")
    arr.frombytes(proc.stdout)
    if struct.pack("=h", 1) != struct.pack("<h", 1):
        arr.byteswap()
    return arr


def measure_tone_energy_ratio(
    wav_path: str | Path,
    target_hz: float,
    sample_rate: int = 16000,
) -> float:
    """纯 stdlib Goertzel 窄带 DFT 能量占比测量（目标频率功率 / 宽带总功率）。

    支持直接传入 WAV 或 MP4/M4A 媒体文件；对单频正弦返回 ~1.0，对无污染语音返回 < 0.005。
    """

    path = Path(wav_path)
    if not path.is_file():
        raise FileNotFoundError(f"待检测音频文件不存在：{path}")
    if target_hz <= 0 or target_hz >= sample_rate * 0.5:
        raise ValueError(f"target_hz ({target_hz}) 必须在 (0, {sample_rate * 0.5}) 范围内")

    samples = _load_mono_pcm16_samples(path, sample_rate)
    total_len = len(samples)
    if total_len < 64:
        return 0.0

    frame_len = min(1024, total_len)
    step = max(256, frame_len // 2)
    two_pi = 2.0 * math.pi
    # Hann 窗消除非整数周期频谱泄漏
    window = [0.5 * (1.0 - math.cos(two_pi * n / float(frame_len - 1))) for n in range(frame_len)]
    win_sum = sum(window)
    win_sum_sq = win_sum * win_sum

    omega = two_pi * float(target_hz) / float(sample_rate)
    coeff = 2.0 * math.cos(omega)

    tone_power_acc = 0.0
    total_power_acc = 0.0
    inv_scale = 1.0 / 32768.0

    pos = 0
    while pos + frame_len <= total_len:
        s_prev = 0.0
        s_prev2 = 0.0
        frame_energy = 0.0
        for i in range(frame_len):
            x = samples[pos + i] * inv_scale
            frame_energy += x * x
            xw = x * window[i]
            s = xw + coeff * s_prev - s_prev2
            s_prev2 = s_prev
            s_prev = s
        frame_power = frame_energy / float(frame_len)
        mag_sq = s_prev2 * s_prev2 + s_prev * s_prev - coeff * s_prev * s_prev2
        if mag_sq < 0.0:
            mag_sq = 0.0
        # 归算为该频率等效实正弦平均功率 A^2 / 2
        tone_power = (2.0 * mag_sq) / win_sum_sq
        tone_power_acc += tone_power
        total_power_acc += frame_power
        pos += step

    if total_power_acc <= 1e-12:
        return 0.0
    return float(tone_power_acc / total_power_acc)


__all__ = [
    "CONTAMINATION_FREQS_HZ",
    "DEFAULT_OFFSETS_MS",
    "generate_synthetic_multicam_fixture",
    "measure_tone_energy_ratio",
]
