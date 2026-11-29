"""纯 stdlib 两阶段归一化互相关音画偏移估算与无损合轨同步（零 NumPy，亚毫秒精度）。"""

from __future__ import annotations

import array
import math
import os
import subprocess
import sys
import tempfile
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from .probe import probe_media, resolve_media_tool

_SUMPROD = getattr(math, "sumprod", None)


def _dot(a: Sequence[float | int], b: Sequence[float | int]) -> float:
    if _SUMPROD is not None:
        return float(_SUMPROD(a, b))
    return float(sum(x * y for x, y in zip(a, b)))


@dataclass(frozen=True)
class AudioOffsetResult:
    """外录音频相对视频原声的互相关偏移估算结果。

    符号约定：offset_ms = t_video - t_ext。
    - offset_ms > 0：外录开机较晚，需对外部音频 adelay 延后 offset_ms 以对齐视频；
    - offset_ms < 0：外录开机更早，需从外部音频开头 atrim 裁掉 -offset_ms。
    """

    reference_path: str
    external_audio_path: str
    offset_ms: float
    confidence: float
    peak_ratio: float
    window_start_s: float
    window_duration_s: float
    reliable: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "reference_path": self.reference_path,
            "external_audio_path": self.external_audio_path,
            "offset_ms": round(self.offset_ms, 3),
            "confidence": round(self.confidence, 4),
            "peak_ratio": round(self.peak_ratio, 3),
            "window_start_s": round(self.window_start_s, 3),
            "window_duration_s": round(self.window_duration_s, 3),
            "reliable": self.reliable,
        }


def _read_pcm16_mono_16k(path: Path, max_seconds: float, timeout_seconds: int) -> tuple[array.array, int]:
    """读取最多 max_seconds 秒的 16kHz 单声道 PCM16；若已是 16kHz mono s16 WAV 则零 FFmpeg 直读。"""

    if path.suffix.lower() == ".wav":
        try:
            with wave.open(str(path), "rb") as wf:
                sr = wf.getframerate()
                ch = wf.getnchannels()
                sw = wf.getsampwidth()
                if sr == 16000 and ch == 1 and sw == 2:
                    max_frames = int(round(max_seconds * sr))
                    raw = wf.readframes(max_frames)
                    samples = array.array("h")
                    samples.frombytes(raw)
                    if sys.byteorder != "little":
                        samples.byteswap()
                    return samples, sr
        except (OSError, wave.Error):
            pass

    ffmpeg = resolve_media_tool("ffmpeg")
    with tempfile.TemporaryDirectory(prefix="talkcut-sync-pcm-") as tmp_dir:
        wav_out = Path(tmp_dir) / "audio_16k.wav"
        cmd = [
            ffmpeg,
            "-hide_banner",
            "-nostdin",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(path),
            "-t",
            f"{max_seconds:.3f}",
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-sample_fmt",
            "s16",
            str(wav_out),
        ]
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout_seconds,
        )
        if proc.returncode != 0 or not wav_out.exists():
            tail = "\n".join((proc.stderr or "").strip().splitlines()[-8:])
            raise RuntimeError(f"提取同步分析音频失败（{path}, exit {proc.returncode}）：{tail}")
        with wave.open(str(wav_out), "rb") as wf:
            raw = wf.readframes(wf.getnframes())
            samples = array.array("h")
            samples.frombytes(raw)
            if sys.byteorder != "little":
                samples.byteswap()
            return samples, wf.getframerate()


def _linear_rms_envelope(samples: array.array, sr: int, frame_ms: int = 10) -> list[float]:
    step = max(1, int(round(sr * frame_ms / 1000.0)))
    env: list[float] = []
    n = len(samples)
    for start in range(0, n - step + 1, step):
        chunk = samples[start : start + step]
        energy = _dot(chunk, chunk) / step
        env.append(math.sqrt(energy) / 32768.0)
    return env


def _prefix_stats(seq: Sequence[float | int]) -> tuple[list[float], list[float]]:
    n = len(seq)
    ps = [0.0] * (n + 1)
    pss = [0.0] * (n + 1)
    s = 0.0
    ss = 0.0
    for i, v in enumerate(seq):
        fv = float(v)
        s += fv
        ss += fv * fv
        ps[i + 1] = s
        pss[i + 1] = ss
    return ps, pss


def _pearson_over_lag(
    ref: Sequence[float | int],
    ext: Sequence[float | int],
    ref_ps: list[float],
    ref_pss: list[float],
    ext_ps: list[float],
    ext_pss: list[float],
    lag: int,
    min_overlap: int,
) -> float:
    """计算 ref[t] 与 ext[t - lag] 在公共重叠区的 Pearson 归一化互相关系数。"""

    n_ref = len(ref)
    n_ext = len(ext)
    if lag >= 0:
        r0 = lag
        e0 = 0
        overlap = min(n_ref - r0, n_ext)
    else:
        r0 = 0
        e0 = -lag
        overlap = min(n_ref, n_ext - e0)
    if overlap < min_overlap:
        return 0.0

    r1 = r0 + overlap
    e1 = e0 + overlap

    sum_a = ref_ps[r1] - ref_ps[r0]
    sum_aa = ref_pss[r1] - ref_pss[r0]
    sum_b = ext_ps[e1] - ext_ps[e0]
    sum_bb = ext_pss[e1] - ext_pss[e0]

    var_a = sum_aa - (sum_a * sum_a) / overlap
    var_b = sum_bb - (sum_b * sum_b) / overlap
    if var_a <= 1e-12 or var_b <= 1e-12:
        return 0.0

    sum_ab = _dot(ref[r0:r1], ext[e0:e1])
    cov = sum_ab - (sum_a * sum_b) / overlap
    return cov / math.sqrt(var_a * var_b)


def _select_active_window_start(env: list[float], win_frames: int) -> int:
    """在 10ms RMS 能量序列中挑选平均能量最高的连续窗口起点，避开开头静音。"""

    n = len(env)
    if n <= win_frames:
        return 0
    cur = sum(env[:win_frames])
    best = cur
    best_idx = 0
    for i in range(1, n - win_frames + 1):
        cur += env[i + win_frames - 1] - env[i - 1]
        if cur > best:
            best = cur
            best_idx = i
    return best_idx


def _downsample_boxcar(samples: array.array, factor: int) -> array.array:
    """纯 stdlib 整数盒式滤波下采样（用于 16kHz -> 4kHz 精搜阶段）。"""

    out = array.array("h")
    n = len(samples) - (len(samples) % factor)
    for i in range(0, n, factor):
        total = 0
        for k in range(factor):
            total += samples[i + k]
        out.append(total // factor)
    return out


def estimate_audio_offset_ms(
    video_or_ref: str | Path,
    external_audio: str | Path,
    *,
    max_offset_s: float = 30.0,
    window_s: float = 60.0,
    min_confidence: float = 0.65,
    timeout_seconds: int = 120,
) -> AudioOffsetResult:
    """纯 stdlib 两阶段互相关估算外录音频相对视频原声的精确偏移（毫秒）。

    - Stage 1：10ms RMS 能量包络粗搜，范围 [-max_offset_s, +max_offset_s]，精度 ±10ms；
    - Stage 2：挑选最活跃 6 秒语音段，先 4kHz 精扫 ±40ms，再 16kHz 原始 PCM 精扫 ±5ms（精度 0.0625ms）。
    """

    ref_path = Path(video_or_ref)
    ext_path = Path(external_audio)
    if not ref_path.exists():
        raise FileNotFoundError(f"参考媒体不存在：{ref_path}")
    if not ext_path.exists():
        raise FileNotFoundError(f"外录音频不存在：{ext_path}")
    if max_offset_s < 0 or window_s <= 0:
        raise ValueError("max_offset_s 须 >= 0 且 window_s 须 > 0")

    max_read_s = window_s + max_offset_s
    ref_pcm, sr_ref = _read_pcm16_mono_16k(ref_path, max_read_s, timeout_seconds)
    ext_pcm, sr_ext = _read_pcm16_mono_16k(ext_path, max_read_s, timeout_seconds)
    if sr_ref != sr_ext or sr_ref <= 0:
        raise RuntimeError(f"参考音频与外录音频采样率不一致：{sr_ref} vs {sr_ext}")
    sr = sr_ref

    env_ref = _linear_rms_envelope(ref_pcm, sr, frame_ms=10)
    env_ext = _linear_rms_envelope(ext_pcm, sr, frame_ms=10)
    if len(env_ref) < 20 or len(env_ext) < 20:
        return AudioOffsetResult(
            reference_path=str(ref_path),
            external_audio_path=str(ext_path),
            offset_ms=0.0,
            confidence=0.0,
            peak_ratio=0.0,
            window_start_s=0.0,
            window_duration_s=min(len(ref_pcm), len(ext_pcm)) / float(sr),
            reliable=False,
        )

    # 阶段 1：10ms RMS 包络粗搜
    ref_ps, ref_pss = _prefix_stats(env_ref)
    ext_ps, ext_pss = _prefix_stats(env_ext)

    max_lag_frames = min(
        int(round(max_offset_s * 100.0)),
        max(0, len(env_ref) - 20),
        max(0, len(env_ext) - 20),
    )
    min_overlap_frames = max(20, int(min(len(env_ref), len(env_ext)) * 0.25))

    coarse_scores: list[tuple[int, float]] = []
    best_lag_frames = 0
    best_coarse_r = -1.0
    for lag in range(-max_lag_frames, max_lag_frames + 1):
        r = _pearson_over_lag(
            env_ref,
            env_ext,
            ref_ps,
            ref_pss,
            ext_ps,
            ext_pss,
            lag,
            min_overlap_frames,
        )
        coarse_scores.append((lag, r))
        if r > best_coarse_r:
            best_coarse_r = r
            best_lag_frames = lag

    # 计算次峰（距离主峰 > 500ms，短音频自动缩减隔离带宽）
    guard_frames = min(50, max(5, max_lag_frames // 3))
    off_peak_scores = [r for lag, r in coarse_scores if abs(lag - best_lag_frames) > guard_frames]
    second_peak = max(off_peak_scores, default=0.0)
    if best_coarse_r <= 0:
        peak_ratio = 0.0
    elif second_peak <= 0.02:
        peak_ratio = min(20.0, best_coarse_r / 0.05)
    else:
        peak_ratio = best_coarse_r / second_peak

    coarse_offset_ms = best_lag_frames * 10.0

    # 阶段 2：在公共重叠的活跃语音段上做 4kHz → 16kHz PCM 波形精搜
    overlap_ref_start_f = max(0, best_lag_frames)
    overlap_ref_end_f = min(len(env_ref), len(env_ext) + best_lag_frames)
    overlap_frames = max(0, overlap_ref_end_f - overlap_ref_start_f)
    active_len_frames = min(600, overlap_frames)  # 最多 6 秒活跃语音

    refined_offset_ms = coarse_offset_ms
    fine_r = 0.0
    win_start_s = overlap_ref_start_f * 0.01
    win_dur_s = active_len_frames * 0.01

    if active_len_frames >= 50:
        sub_env = env_ref[overlap_ref_start_f:overlap_ref_end_f]
        rel_active_f = _select_active_window_start(sub_env, active_len_frames)
        abs_ref_start_f = overlap_ref_start_f + rel_active_f
        win_start_s = abs_ref_start_f * 0.01

        ref_s0 = abs_ref_start_f * (sr // 100)
        ref_s1 = min(len(ref_pcm), ref_s0 + active_len_frames * (sr // 100))
        ref_seg = ref_pcm[ref_s0:ref_s1]

        # 在 ext 中截取对应区间并向两侧各扩 80ms 裕量供 ±40ms 精扫
        margin_samples = int(round(0.08 * sr))
        expected_ext_s0 = ref_s0 - int(round(coarse_offset_ms * sr / 1000.0))
        ext_crop_s0 = max(0, expected_ext_s0 - margin_samples)
        ext_crop_s1 = min(len(ext_pcm), expected_ext_s0 + len(ref_seg) + margin_samples)
        ext_seg = ext_pcm[ext_crop_s0:ext_crop_s1]

        # 精确映射：ref_seg[i] 对应原 ref[ref_s0 + i]；ext_seg[j] 对应原 ext[ext_crop_s0 + j]
        # 若 ref_seg[i] 与 ext_seg[i - local_lag] 对齐，则 t_ref - t_ext = (ref_s0 - ext_crop_s0) + local_lag
        base_shift_samples = ref_s0 - ext_crop_s0
        coarse_local_lag = int(round(coarse_offset_ms * sr / 1000.0)) - base_shift_samples

        if len(ref_seg) >= 1600 and len(ext_seg) >= 1600:
            # Stage 2A：4kHz 下采样精扫 ±40ms（±160 lags @ 4kHz）
            ref_4k = _downsample_boxcar(ref_seg, 4)
            ext_4k = _downsample_boxcar(ext_seg, 4)
            r4_ps, r4_pss = _prefix_stats(ref_4k)
            e4_ps, e4_pss = _prefix_stats(ext_4k)
            center_4k = coarse_local_lag // 4
            radius_4k = 160
            min_ov_4k = max(400, len(ref_4k) // 2)

            best_lag_4k = center_4k
            best_abs_r_4k = -1.0
            for lag4 in range(center_4k - radius_4k, center_4k + radius_4k + 1):
                r4 = _pearson_over_lag(ref_4k, ext_4k, r4_ps, r4_pss, e4_ps, e4_pss, lag4, min_ov_4k)
                if abs(r4) > best_abs_r_4k:
                    best_abs_r_4k = abs(r4)
                    best_lag_4k = lag4

            # Stage 2B：16kHz 单样本精扫 ±5ms（±80 lags @ 16kHz）
            r16_ps, r16_pss = _prefix_stats(ref_seg)
            e16_ps, e16_pss = _prefix_stats(ext_seg)
            center_16k = best_lag_4k * 4
            radius_16k = 80
            min_ov_16k = max(1600, len(ref_seg) // 2)

            best_lag_16k = center_16k
            best_abs_r_16k = -1.0
            for lag16 in range(center_16k - radius_16k, center_16k + radius_16k + 1):
                r16 = _pearson_over_lag(
                    ref_seg,
                    ext_seg,
                    r16_ps,
                    r16_pss,
                    e16_ps,
                    e16_pss,
                    lag16,
                    min_ov_16k,
                )
                if abs(r16) > best_abs_r_16k:
                    best_abs_r_16k = abs(r16)
                    best_lag_16k = lag16

            fine_r = max(0.0, best_abs_r_16k)
            # 仅当波形精搜呈现明显峰值时采用亚毫秒结果；否则保持 10ms 包络结果（防异麦相位失真）
            if fine_r >= 0.35:
                total_samples_offset = base_shift_samples + best_lag_16k
                refined_offset_ms = total_samples_offset * 1000.0 / float(sr)

    confidence = max(0.0, min(1.0, max(best_coarse_r, fine_r)))
    reliable = (confidence >= min_confidence) and (peak_ratio >= 1.35)

    return AudioOffsetResult(
        reference_path=str(ref_path),
        external_audio_path=str(ext_path),
        offset_ms=refined_offset_ms,
        confidence=confidence,
        peak_ratio=peak_ratio,
        window_start_s=win_start_s,
        window_duration_s=win_dur_s,
        reliable=reliable,
    )


def sync_external_audio(
    video_path: str | Path,
    external_audio: str | Path,
    output_path: str | Path,
    *,
    offset_ms: float | None = None,
    max_offset_s: float = 30.0,
    keep_original_track: bool = False,
    timeout_seconds: int = 1800,
) -> dict[str, Any]:
    """将外录音频按估算（或手动指定）偏移无损合入视频（视频 -c:v copy，音频齐平视频时长）。"""

    vid_path = Path(video_path)
    ext_path = Path(external_audio)
    out_path = Path(output_path)

    vid_probe = probe_media(vid_path)
    if not vid_probe.has_video:
        raise ValueError(f"输入视频不含有效视频流：{vid_path}")

    est_result: AudioOffsetResult | None = None
    if offset_ms is None:
        est_result = estimate_audio_offset_ms(
            vid_path,
            ext_path,
            max_offset_s=max_offset_s,
            timeout_seconds=min(timeout_seconds, 300),
        )
        if not est_result.reliable:
            raise ValueError(
                f"外录音频与原视频相关性不足（confidence={est_result.confidence:.3f}, "
                f"peak_ratio={est_result.peak_ratio:.2f}），拒绝盲目同步，请检查文件或手动传入 --offset-ms"
            )
        applied_offset_ms = est_result.offset_ms
    else:
        applied_offset_ms = float(offset_ms)

    video_dur_s = max(0.05, vid_probe.duration_ms / 1000.0)
    if applied_offset_ms > 0.5:
        delay_ms = int(round(applied_offset_ms))
        af = f"[1:a]adelay={delay_ms}:all=1,apad,atrim=duration={video_dur_s:.9f},asetpts=N/SR/TB[synced_a]"
    elif applied_offset_ms < -0.5:
        trim_s = -applied_offset_ms / 1000.0
        af = f"[1:a]atrim=start={trim_s:.6f},asetpts=PTS-STARTPTS,apad,atrim=duration={video_dur_s:.9f},asetpts=N/SR/TB[synced_a]"
    else:
        af = f"[1:a]apad,atrim=duration={video_dur_s:.9f},asetpts=N/SR/TB[synced_a]"

    ffmpeg = resolve_media_tool("ffmpeg")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    suffix = out_path.suffix or ".mp4"
    part_path = out_path.with_name(f".{out_path.stem}.part{suffix}")

    cmd = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(vid_path),
        "-i",
        str(ext_path),
        "-filter_complex",
        af,
        "-map",
        "0:v:0",
        "-map",
        "[synced_a]",
        "-c:v",
        "copy",
        "-c:a:0",
        "aac",
        "-b:a:0",
        "256k",
        "-ar:a:0",
        "48000",
        "-ac:a:0",
        "2",
    ]
    if keep_original_track and vid_probe.has_audio:
        cmd.extend(["-map", "0:a:0", "-c:a:1", "copy"])
    if suffix.lower() in {".mp4", ".mov", ".m4v"}:
        cmd.extend(["-movflags", "+faststart"])
    cmd.append(str(part_path))

    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout_seconds,
        )
        if proc.returncode != 0 or not part_path.exists():
            tail = "\n".join((proc.stderr or "").strip().splitlines()[-10:])
            raise RuntimeError(f"音画同步合轨失败（exit {proc.returncode}）：{tail}")

        # 落盘前校验：音画时长差 <= 60ms 且主音轨空解码无错
        out_probe = probe_media(part_path)
        av_diff_ms = abs((out_probe.video_duration_ms or out_probe.duration_ms) - (out_probe.audio_duration_ms or out_probe.duration_ms))
        if av_diff_ms > 60:
            raise RuntimeError(f"同步输出音画时长偏差过大：{av_diff_ms}ms > 60ms")

        decode_chk = subprocess.run(
            [ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-xerror", "-i", str(part_path), "-map", "0:a:0", "-f", "null", "-"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=min(timeout_seconds, 300),
        )
        if decode_chk.returncode != 0:
            raise RuntimeError(f"同步输出音频解码校验失败：{decode_chk.stderr.strip()}")

        os.replace(part_path, out_path)
    finally:
        if part_path.exists():
            try:
                part_path.unlink()
            except OSError:
                pass

    return {
        "video_path": str(vid_path),
        "external_audio_path": str(ext_path),
        "output_path": str(out_path),
        "offset_ms": round(applied_offset_ms, 3),
        "estimated": est_result.to_dict() if est_result else None,
        "keep_original_track": keep_original_track,
        "av_diff_ms": av_diff_ms,
        "duration_ms": out_probe.duration_ms,
    }


__all__ = [
    "AudioOffsetResult",
    "estimate_audio_offset_ms",
    "sync_external_audio",
]
