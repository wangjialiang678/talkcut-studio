"""物理多机位纯 stdlib 窗口化互相关同步、VFR/HDR 探测与自适应漂移锚点引擎（Layer 1）。

严守架构红线：
- 仅使用 Python 3.11+ 标准库 + `ffmpeg`/`ffprobe`，零 NumPy / SciPy / CV 依赖；
- 统一采用三坐标命名与整数时间基：`offset_us = t_session_us - t_source_us`；
- 短片执行「首锚 + 廉价尾部核验（偏差 > 15ms 自动升级多锚点）」，长片按 `anchor_interval_s` 窄窗追踪；
- 严禁静默抹除分卷换电池空洞，所有超过 2 帧的真实缺口显式写入 `coverage_gaps_ms`。
"""

from __future__ import annotations

import array
import math
import os
import subprocess
import sys
import tempfile
import uuid
import wave
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..contracts import (
    SCHEMA_MULTICAM_SYNC,
    atomic_write_json,
    validate_contract,
)
from ..prep.probe import (
    MediaProbeReport,
    _run_ffprobe_json,
    parse_probe_payload,
    probe_media,
    resolve_media_tool,
)
from .timebase import (
    SyncAnchor,
    estimate_drift_ppm_from_anchors,
    interpolate_offset_us,
    resolve_rational_fps,
)

_SUMPROD = getattr(math, "sumprod", None)
_ISO_ROLES = frozenset({"host", "guest", "iso"})
_VALID_ANGLE_ROLES = frozenset({"host", "guest", "wide", "aux", "speaker_close", "alternate", "detail"})
_LOG_KEYWORDS = ("slog", "s-log", "clog", "c-log", "vlog", "v-log", "flog", "f-log", "nlog", "n-log", "apple log", "logc")
_MP4_COMPAT_AUDIO_CODECS = frozenset({"aac", "alac", "mp3"})
_STILL_IMAGE_VIDEO_CODECS = frozenset({"mjpeg", "png", "bmp", "gif", "webp"})


def _dot(a: Sequence[float | int], b: Sequence[float | int]) -> float:
    if _SUMPROD is not None:
        return float(_SUMPROD(a, b))
    return float(sum(x * y for x, y in zip(a, b)))


@dataclass(frozen=True)
class CameraAngleInput:
    """单个物理机位的输入描述（支持多段 30 分钟分卷 / 换电池切段）。"""

    camera_id: str
    role: str
    clip_paths: list[str]
    speaker_id: str | None = None
    priority: int = 0


@dataclass(frozen=True)
class AudioTrackInput:
    """独立外录音轨输入描述（ISO 分轨麦或单路 Master 混音轨）。"""

    track_id: str
    path: str
    role: str = "master"
    speaker_id: str | None = None


@dataclass(frozen=True)
class _ClipProbeDetails:
    report: MediaProbeReport
    r_fps: float
    avg_fps: float
    is_vfr: bool
    is_log: bool
    fps_num: int
    fps_den: int


def _parse_rate_float(raw: Any) -> float:
    text = str(raw or "").strip()
    if not text or text in {"0/0", "0/1", "N/A"}:
        return 0.0
    if "/" in text:
        num_s, den_s = text.split("/", 1)
        try:
            num = float(num_s)
            den = float(den_s)
            return num / den if num > 0 and den > 0 else 0.0
        except ValueError:
            return 0.0
    try:
        val = float(text)
        return val if math.isfinite(val) and val > 0 else 0.0
    except ValueError:
        return 0.0


def _select_primary_video_stream(streams: Sequence[dict[str, Any]]) -> dict[str, Any] | None:
    """选择主视频流（0:v:0），显式忽略 attached_pic 及 DJI stream #5 等单帧 mjpeg 缩略图。"""

    candidates = [
        s
        for s in streams
        if s.get("codec_type") == "video"
        and not (isinstance(s.get("disposition"), dict) and s["disposition"].get("attached_pic") == 1)
    ]
    if not candidates:
        return None
    for s in candidates:
        codec = str(s.get("codec_name") or "").strip().lower()
        nb_frames = str(s.get("nb_frames") or "").strip()
        avg_fps = _parse_rate_float(s.get("avg_frame_rate"))
        if codec in _STILL_IMAGE_VIDEO_CODECS and (nb_frames == "1" or avg_fps <= 0.0):
            continue
        return s
    return candidates[0]


def _probe_video_clip(path: Path, *, timeout_seconds: int = 30) -> _ClipProbeDetails:
    """单次 ffprobe 同时获取主视频流 0:v:0 元数据、VFR（r_frame_rate vs avg_frame_rate）与 HDR/Log 信息。"""

    if not path.exists():
        raise FileNotFoundError(f"媒体文件不存在：{path}")
    payload = _run_ffprobe_json(path, timeout_seconds=timeout_seconds)

    streams = [s for s in (payload.get("streams") or []) if isinstance(s, dict)]
    video_stream = _select_primary_video_stream(streams)
    audio_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)

    filtered_streams: list[dict[str, Any]] = []
    if video_stream is not None:
        filtered_streams.append(video_stream)
    if audio_stream is not None:
        filtered_streams.append(audio_stream)
    filtered_payload = {**payload, "streams": filtered_streams}
    report = parse_probe_payload(path, filtered_payload)

    r_fps = 0.0
    avg_fps = 0.0
    is_vfr = False
    is_log = False
    if video_stream is not None:
        r_fps = _parse_rate_float(video_stream.get("r_frame_rate"))
        avg_fps = _parse_rate_float(video_stream.get("avg_frame_rate"))
        if r_fps > 0 and avg_fps > 0:
            diff_ratio = abs(r_fps - avg_fps) / max(r_fps, avg_fps)
            is_vfr = diff_ratio > 0.01

        trc = str(video_stream.get("color_transfer") or "").lower()
        tags = video_stream.get("tags") if isinstance(video_stream.get("tags"), dict) else {}
        fmt_tags = (payload.get("format") or {}).get("tags") if isinstance(payload.get("format"), dict) else {}
        blob = " ".join(
            [
                trc,
                *(f"{k}={v}" for k, v in tags.items()),
                *(f"{k}={v}" for k, v in (fmt_tags.items() if isinstance(fmt_tags, dict) else ())),
            ]
        ).lower()
        if trc in {"log", "log100", "log316"} or any(kw in blob for kw in _LOG_KEYWORDS):
            is_log = True

    if report.fps_num > 0 and report.fps_den > 0:
        fps_num, fps_den = resolve_rational_fps((report.fps_num, report.fps_den))
    elif report.fps > 0:
        fps_num, fps_den = resolve_rational_fps(report.fps)
    else:
        fps_num, fps_den = (30, 1)

    return _ClipProbeDetails(
        report=report,
        r_fps=r_fps,
        avg_fps=avg_fps,
        is_vfr=is_vfr,
        is_log=is_log,
        fps_num=fps_num,
        fps_den=fps_den,
    )


def read_pcm16_window(
    path: str | Path,
    *,
    start_s: float = 0.0,
    duration_s: float = 60.0,
    sample_rate: int = 16000,
    timeout_seconds: int = 120,
) -> tuple[array.array, int]:
    """按窗口读取单声道 s16 PCM；若为匹配采样率的 mono s16 WAV 则零 FFmpeg 直读。"""

    media_path = Path(path)
    if not media_path.exists():
        raise FileNotFoundError(f"音频源不存在：{media_path}")

    start_sec = max(0.0, float(start_s))
    dur_sec = max(0.05, float(duration_s))
    target_sr = int(sample_rate)

    if media_path.suffix.lower() == ".wav":
        try:
            with wave.open(str(media_path), "rb") as wf:
                sr = wf.getframerate()
                ch = wf.getnchannels()
                sw = wf.getsampwidth()
                if sr == target_sr and ch == 1 and sw == 2:
                    total_frames = wf.getnframes()
                    start_frame = int(round(start_sec * sr))
                    if start_frame >= total_frames:
                        return array.array("h"), sr
                    wf.setpos(start_frame)
                    max_frames = min(total_frames - start_frame, int(round(dur_sec * sr)))
                    raw = wf.readframes(max_frames)
                    samples = array.array("h")
                    samples.frombytes(raw)
                    if sys.byteorder != "little":
                        samples.byteswap()
                    return samples, sr
        except (OSError, wave.Error):
            pass

    ffmpeg = resolve_media_tool("ffmpeg")
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-ss",
        f"{start_sec:.6f}",
        "-i",
        str(media_path),
        "-t",
        f"{dur_sec:.6f}",
        "-vn",
        "-map",
        "0:a:0",
        "-ac",
        "1",
        "-ar",
        str(target_sr),
        "-sample_fmt",
        "s16",
        "-f",
        "s16le",
        "pipe:1",
    ]
    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout_seconds,
    )
    if proc.returncode != 0:
        err_text = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
        tail = "\n".join(err_text.splitlines()[-8:])
        raise RuntimeError(f"提取窗口音频失败（{media_path}, exit {proc.returncode}）：{tail}")

    raw = proc.stdout or b""
    if len(raw) % 2 == 1:
        raw = raw[:-1]
    samples = array.array("h")
    samples.frombytes(raw)
    if sys.byteorder != "little":
        samples.byteswap()
    return samples, target_sr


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
    cand: Sequence[float | int],
    ref_ps: list[float],
    ref_pss: list[float],
    cand_ps: list[float],
    cand_pss: list[float],
    lag: int,
    min_overlap: int,
) -> float:
    """计算 ref[t] 与 cand[t - lag] 在公共重叠区的归一化 Pearson 互相关系数。"""

    n_ref = len(ref)
    n_cand = len(cand)
    if lag >= 0:
        r0 = lag
        e0 = 0
        overlap = min(n_ref - r0, n_cand)
    else:
        r0 = 0
        e0 = -lag
        overlap = min(n_ref, n_cand - e0)
    if overlap < min_overlap:
        return 0.0

    r1 = r0 + overlap
    e1 = e0 + overlap

    sum_a = ref_ps[r1] - ref_ps[r0]
    sum_aa = ref_pss[r1] - ref_pss[r0]
    sum_b = cand_ps[e1] - cand_ps[e0]
    sum_bb = cand_pss[e1] - cand_pss[e0]

    var_a = sum_aa - (sum_a * sum_a) / overlap
    var_b = sum_bb - (sum_b * sum_b) / overlap
    if var_a <= 1e-12 or var_b <= 1e-12:
        return 0.0

    sum_ab = _dot(ref[r0:r1], cand[e0:e1])
    cov = sum_ab - (sum_a * sum_b) / overlap
    return cov / math.sqrt(var_a * var_b)


def _select_active_window_start(env: list[float], win_frames: int) -> int:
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
    out = array.array("h")
    n = len(samples) - (len(samples) % factor)
    for i in range(0, n, factor):
        total = 0
        for k in range(factor):
            total += samples[i + k]
        out.append(total // factor)
    return out


def _parabolic_peak_delta(y_left: float, y_mid: float, y_right: float) -> float:
    denom = y_left - 2.0 * y_mid + y_right
    if abs(denom) < 1e-12:
        return 0.0
    delta = 0.5 * (y_left - y_right) / denom
    return max(-0.5, min(0.5, delta))


def _refine_pcm_segment(
    ref_pcm: array.array,
    cand_pcm: array.array,
    sr: int,
    abs_ref_start_f: int,
    active_len_frames: int,
    coarse_offset_ms: float,
) -> tuple[float, float]:
    """在指定活跃语音段上执行 4kHz -> 16kHz 两级波形互相关精搜，返回 `(offset_ms, fine_r)`。"""

    frame_samples = sr // 100
    ref_s0 = abs_ref_start_f * frame_samples
    ref_s1 = min(len(ref_pcm), ref_s0 + active_len_frames * frame_samples)
    ref_seg = ref_pcm[ref_s0:ref_s1]

    margin_samples = int(round(0.08 * sr))
    expected_cand_s0 = ref_s0 - int(round(coarse_offset_ms * sr / 1000.0))
    cand_crop_s0 = max(0, expected_cand_s0 - margin_samples)
    cand_crop_s1 = min(len(cand_pcm), expected_cand_s0 + len(ref_seg) + margin_samples)
    cand_seg = cand_pcm[cand_crop_s0:cand_crop_s1]

    base_shift_samples = ref_s0 - cand_crop_s0
    coarse_local_lag = int(round(coarse_offset_ms * sr / 1000.0)) - base_shift_samples

    if len(ref_seg) < 1600 or len(cand_seg) < 1600:
        return coarse_offset_ms, 0.0

    # Stage 2A：4kHz 下采样精扫 ±40ms（±160 lags @ 4kHz）
    ref_4k = _downsample_boxcar(ref_seg, 4)
    cand_4k = _downsample_boxcar(cand_seg, 4)
    r4_ps, r4_pss = _prefix_stats(ref_4k)
    e4_ps, e4_pss = _prefix_stats(cand_4k)
    center_4k = coarse_local_lag // 4
    radius_4k = 160
    min_ov_4k = max(400, len(ref_4k) // 2)

    best_lag_4k = center_4k
    best_abs_r_4k = -1.0
    for lag4 in range(center_4k - radius_4k, center_4k + radius_4k + 1):
        r4 = _pearson_over_lag(ref_4k, cand_4k, r4_ps, r4_pss, e4_ps, e4_pss, lag4, min_ov_4k)
        if abs(r4) > best_abs_r_4k:
            best_abs_r_4k = abs(r4)
            best_lag_4k = lag4

    # Stage 2B：16kHz 原始样本精扫 ±5ms（±80 lags @ 16kHz）
    r16_ps, r16_pss = _prefix_stats(ref_seg)
    e16_ps, e16_pss = _prefix_stats(cand_seg)
    center_16k = best_lag_4k * 4
    radius_16k = 80
    min_ov_16k = max(1600, len(ref_seg) // 2)

    best_lag_16k = center_16k
    best_abs_r_16k = -1.0
    for lag16 in range(center_16k - radius_16k, center_16k + radius_16k + 1):
        r16 = _pearson_over_lag(
            ref_seg,
            cand_seg,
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
    total_samples_offset = base_shift_samples + best_lag_16k
    refined_offset_ms = total_samples_offset * 1000.0 / float(sr)
    return refined_offset_ms, fine_r


def estimate_window_offset_us(
    ref_path: str | Path,
    cand_path: str | Path,
    *,
    ref_start_s: float = 0.0,
    cand_start_s: float = 0.0,
    window_s: float = 45.0,
    search_radius_s: float = 30.0,
    min_confidence: float = 0.60,
    min_overlap_s: float | None = None,
    timeout_seconds: int = 120,
) -> SyncAnchor:
    """在指定时间窗口内执行两阶段归一化互相关，返回微秒精度 `SyncAnchor`。

    符号约定：`offset_us = t_session_us - t_source_us`。
    当 `ref_start_s != cand_start_s` 时自动累加窗口起点差值：
    `offset_us = round((ref_start_s - cand_start_s) * 1_000_000 + local_offset_us)`。
    """

    r_path = Path(ref_path)
    c_path = Path(cand_path)
    if not r_path.exists():
        raise FileNotFoundError(f"参考音频不存在：{r_path}")
    if not c_path.exists():
        raise FileNotFoundError(f"候选媒体不存在：{c_path}")
    if search_radius_s < 0 or window_s <= 0:
        raise ValueError("search_radius_s 须 >= 0 且 window_s 须 > 0")

    r_start = max(0.0, float(ref_start_s))
    c_start = max(0.0, float(cand_start_s))
    read_dur_s = float(window_s) + float(search_radius_s)

    ref_pcm, sr_ref = read_pcm16_window(
        r_path,
        start_s=r_start,
        duration_s=read_dur_s,
        sample_rate=16000,
        timeout_seconds=timeout_seconds,
    )
    cand_pcm, sr_cand = read_pcm16_window(
        c_path,
        start_s=c_start,
        duration_s=read_dur_s,
        sample_rate=16000,
        timeout_seconds=timeout_seconds,
    )
    if sr_ref != sr_cand or sr_ref <= 0:
        raise RuntimeError(f"窗口同步采样率不一致：{sr_ref} vs {sr_cand}")
    sr = sr_ref

    env_ref = _linear_rms_envelope(ref_pcm, sr, frame_ms=10)
    env_cand = _linear_rms_envelope(cand_pcm, sr, frame_ms=10)
    base_offset_us = int(round((r_start - c_start) * 1_000_000.0))

    req_overlap_frames = 20
    if min_overlap_s is not None and float(min_overlap_s) > 0.0:
        req_overlap_frames = max(20, int(round(float(min_overlap_s) * 100.0)))

    if len(env_ref) < req_overlap_frames or len(env_cand) < req_overlap_frames:
        return SyncAnchor(
            session_ms=int(round(r_start * 1000.0)),
            source_ms=int(round(c_start * 1000.0)),
            offset_us=base_offset_us,
            confidence=0.0,
            peak_ratio=0.0,
            reliable=False,
        )

    # Stage 1：10ms RMS 包络互相关粗搜
    ref_ps, ref_pss = _prefix_stats(env_ref)
    cand_ps, cand_pss = _prefix_stats(env_cand)

    max_lag_frames = min(
        int(round(search_radius_s * 100.0)),
        max(0, len(env_ref) - req_overlap_frames),
        max(0, len(env_cand) - req_overlap_frames),
    )
    min_overlap_frames = max(req_overlap_frames, int(min(len(env_ref), len(env_cand)) * 0.25))

    coarse_scores: list[tuple[int, float]] = []
    score_by_lag: dict[int, float] = {}
    best_lag_frames = 0
    best_coarse_r = -1.0
    for lag in range(-max_lag_frames, max_lag_frames + 1):
        r = _pearson_over_lag(
            env_ref,
            env_cand,
            ref_ps,
            ref_pss,
            cand_ps,
            cand_pss,
            lag,
            min_overlap_frames,
        )
        coarse_scores.append((lag, r))
        score_by_lag[lag] = r
        if r > best_coarse_r:
            best_coarse_r = r
            best_lag_frames = lag

    guard_frames = min(50, max(5, max_lag_frames // 3))
    off_peak_scores = [r for lag, r in coarse_scores if abs(lag - best_lag_frames) > guard_frames]
    second_peak = max(off_peak_scores, default=0.0)
    if best_coarse_r <= 0:
        peak_ratio = 0.0
    elif second_peak <= 0.02:
        peak_ratio = min(20.0, best_coarse_r / 0.05)
    else:
        peak_ratio = best_coarse_r / second_peak

    # 粗包络抛物线插值（作为异麦相位退化兜底）
    parabolic_delta = 0.0
    if (best_lag_frames - 1) in score_by_lag and (best_lag_frames + 1) in score_by_lag:
        parabolic_delta = _parabolic_peak_delta(
            score_by_lag[best_lag_frames - 1],
            best_coarse_r,
            score_by_lag[best_lag_frames + 1],
        )
    coarse_offset_ms = (best_lag_frames + parabolic_delta) * 10.0

    # Stage 2：在公共重叠区的最活跃语音窗口执行 4kHz -> 16kHz PCM 精搜
    overlap_ref_start_f = max(0, best_lag_frames)
    overlap_ref_end_f = min(len(env_ref), len(env_cand) + best_lag_frames)
    overlap_frames = max(0, overlap_ref_end_f - overlap_ref_start_f)
    active_len_frames = min(600, overlap_frames)  # 最多 6 秒

    local_offset_ms = coarse_offset_ms
    fine_r = 0.0
    active_center_ref_s = (overlap_ref_start_f + 0.5 * overlap_frames) * 0.01

    if active_len_frames >= 50:
        sub_env = env_ref[overlap_ref_start_f:overlap_ref_end_f]
        rel_active_f = _select_active_window_start(sub_env, active_len_frames)
        abs_ref_start_f = overlap_ref_start_f + rel_active_f
        active_center_ref_s = (abs_ref_start_f + 0.5 * active_len_frames) * 0.01

        refined_ms, fine_r = _refine_pcm_segment(
            ref_pcm,
            cand_pcm,
            sr,
            abs_ref_start_f,
            active_len_frames,
            best_lag_frames * 10.0,
        )

        # 若长 6s 窗受高漂移轻微抹平，再用 2s 核心语音段复核（抵抗高 ppm 漂移相消）
        if fine_r < 0.45 and active_len_frames > 220:
            short_len = 200
            short_rel = _select_active_window_start(sub_env, short_len)
            short_abs = overlap_ref_start_f + short_rel
            short_ms, short_r = _refine_pcm_segment(
                ref_pcm,
                cand_pcm,
                sr,
                short_abs,
                short_len,
                best_lag_frames * 10.0,
            )
            if short_r > fine_r:
                refined_ms = short_ms
                fine_r = short_r
                active_center_ref_s = (short_abs + 0.5 * short_len) * 0.01

        if fine_r >= 0.35:
            local_offset_ms = refined_ms

    local_offset_us = int(round(local_offset_ms * 1000.0))
    total_offset_us = int(round((r_start - c_start) * 1_000_000.0 + local_offset_us))

    anchor_session_ms = int(round((r_start + active_center_ref_s) * 1000.0))
    anchor_source_ms = max(0, int(round(anchor_session_ms - total_offset_us / 1000.0)))

    confidence = max(0.0, min(1.0, max(best_coarse_r, fine_r)))
    reliable = (
        (confidence >= min_confidence)
        and (peak_ratio >= 1.35)
        and (overlap_frames >= req_overlap_frames)
    )

    return SyncAnchor(
        session_ms=anchor_session_ms,
        source_ms=anchor_source_ms,
        offset_us=total_offset_us,
        confidence=confidence,
        peak_ratio=peak_ratio,
        reliable=reliable,
        manual=False,
    )


def _wide_coarse_scan_candidates(
    ref_path: Path,
    cand_path: Path,
    *,
    ref_dur_s: float,
    cand_dur_s: float,
    scan_start_s: float = 0.0,
    max_span_s: float = 600.0,
    frame_ms: int = 40,
    timeout_seconds: int = 120,
) -> list[tuple[float, float, float]]:
    """当常规窗口失配且媒体较长时，从 `scan_start_s` 起按窗口前向步进 4kHz 40ms 包络粗扫，提议候选起点。"""

    start_base = max(0.0, float(scan_start_s))
    total_ref_s = max(0.0, float(ref_dur_s))
    min_overlap_s = min(15.0, max(1.0, float(cand_dur_s) * 0.5))
    if total_ref_s - start_base < min_overlap_s:
        return []

    span_cand_s = min(60.0, max(1.0, float(cand_dur_s)))
    cand_pcm, sr_c = read_pcm16_window(
        cand_path,
        start_s=0.0,
        duration_s=span_cand_s,
        sample_rate=4000,
        timeout_seconds=timeout_seconds,
    )
    if len(cand_pcm) < 800:
        return []

    env_cand = _linear_rms_envelope(cand_pcm, sr_c, frame_ms=frame_ms)
    min_ov = max(15, int(round(min_overlap_s * 1000.0 / frame_ms)))
    if len(env_cand) < min_ov:
        return []

    cand_ps, cand_pss = _prefix_stats(env_cand)
    win_span_s = max(10.0, float(max_span_s))
    overlap_s = min(span_cand_s, win_span_s * 0.25)
    step_s = max(1.0, win_span_s - overlap_s)
    min_sep_frames = max(1, int(round(5000.0 / frame_ms)))
    guard_frames = max(1, int(round(2000.0 / frame_ms)))

    all_scored: list[tuple[float, float, float]] = []
    cur_start = start_base
    while cur_start < total_ref_s:
        cur_dur = min(win_span_s, total_ref_s - cur_start)
        if cur_dur < min_overlap_s:
            break

        ref_pcm, sr_r = read_pcm16_window(
            ref_path,
            start_s=cur_start,
            duration_s=cur_dur,
            sample_rate=4000,
            timeout_seconds=timeout_seconds,
        )
        if sr_r == sr_c and len(ref_pcm) >= 800:
            env_ref = _linear_rms_envelope(ref_pcm, sr_r, frame_ms=frame_ms)
            if len(env_ref) >= min_ov:
                ref_ps, ref_pss = _prefix_stats(env_ref)
                # 仅当窗口起点为 0 时扫描负偏移（机位早开机）；前向分卷扫描（cur_start > 0）只扫正向偏移
                min_lag = -max(0, len(env_cand) - min_ov) if cur_start <= 0.0 else 0
                max_lag = max(0, len(env_ref) - min_ov)
                win_scored: list[tuple[float, int]] = []
                best_win_r = -1.0
                best_win_lag = 0
                for lag in range(min_lag, max_lag + 1):
                    r = _pearson_over_lag(env_ref, env_cand, ref_ps, ref_pss, cand_ps, cand_pss, lag, min_ov)
                    if r > best_win_r:
                        best_win_r = r
                        best_win_lag = lag
                    if r > 0.25:
                        win_scored.append((r, lag))

                if win_scored:
                    win_scored.sort(key=lambda item: item[0], reverse=True)
                    chosen_lags: list[int] = []
                    for r_val, lag in win_scored:
                        if any(abs(lag - prev) < min_sep_frames for prev in chosen_lags):
                            continue
                        chosen_lags.append(lag)
                        offset_s = cur_start + lag * (frame_ms / 1000.0)
                        if offset_s >= 0.0:
                            all_scored.append((r_val, offset_s, 0.0))
                        else:
                            all_scored.append((r_val, 0.0, -offset_s))
                        if len(chosen_lags) >= 3:
                            break

                    # 当前窗口已检出清晰强峰时提前结束后续长尾窗口扫描
                    if best_win_r >= 0.70:
                        second_r = max(
                            (r for r, lag in win_scored if abs(lag - best_win_lag) > guard_frames),
                            default=0.0,
                        )
                        if best_win_r / max(0.05, second_r) >= 1.6:
                            break

        if cur_start + cur_dur >= total_ref_s:
            break
        cur_start += step_s

    if not all_scored:
        return []
    all_scored.sort(key=lambda item: item[0], reverse=True)

    # 选出间隔 >= 5s 的前 3 个峰作为候选起点
    proposals: list[tuple[float, float, float]] = []
    chosen_offsets: list[float] = []
    for r_val, prop_ref_s, prop_cand_s in all_scored:
        off = prop_ref_s - prop_cand_s
        if any(abs(off - prev) < 5.0 for prev in chosen_offsets):
            continue
        chosen_offsets.append(off)
        proposals.append((prop_ref_s, prop_cand_s, r_val))
        if len(proposals) >= 3:
            break
    return proposals


def _is_same_path(a: Path, b: Path) -> bool:
    """判定两个路径是否指向同一物理文件（含符号链接/硬链接校验）。"""

    try:
        if a.exists() and b.exists() and os.path.samefile(a, b):
            return True
    except OSError:
        pass
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return str(a) == str(b)


def _allocate_unique_sync_ref_path(base_dir: Path, protected_paths: Sequence[Path]) -> Path:
    """在独立临时子目录内分配绝不与任何输入媒体冲突的唯一同步参考音轨路径。"""

    ref_dir = base_dir / ".talkcut_sync_ref"
    ref_dir.mkdir(parents=True, exist_ok=True)
    for _ in range(32):
        cand = ref_dir / f".talkcut_sync_ref_{uuid.uuid4().hex[:8]}.wav"
        if not cand.exists() and not any(_is_same_path(cand, p) for p in protected_paths):
            return cand
    raise RuntimeError(f"无法在 {ref_dir} 分配唯一的 ISO 同步参考音轨文件名")


def _build_iso_sync_ref_wav(
    audio_tracks: Sequence[AudioTrackInput],
    out_wav: Path,
    *,
    protected_paths: Sequence[Path] | None = None,
    timeout_seconds: int = 300,
) -> Path:
    """使用流式 FFmpeg `amix` 将多路 ISO 独立麦混成 16kHz 单声道参考 WAV（O(1) 内存，严禁覆盖任何输入文件）。"""

    if not audio_tracks:
        raise ValueError("audio_tracks 不能为空")

    all_protected: list[Path] = [Path(tr.path) for tr in audio_tracks]
    if protected_paths:
        all_protected.extend(Path(p) for p in protected_paths)
    for src_path in all_protected:
        if _is_same_path(out_wav, src_path):
            raise ValueError(f"拒绝覆盖输入源音频文件：{out_wav} 与输入源 {src_path} 指向同一文件")

    out_wav.parent.mkdir(parents=True, exist_ok=True)
    tmp_wav = out_wav.with_name(f".{out_wav.stem}.{uuid.uuid4().hex[:8]}.part.wav")

    ffmpeg = resolve_media_tool("ffmpeg")
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-y"]
    for tr in audio_tracks:
        cmd.extend(["-i", str(tr.path)])
    n = len(audio_tracks)
    norm_chains = [
        f"[{i}:a:0]aresample=16000,aformat=sample_fmts=fltp:sample_rates=16000:channel_layouts=mono[a{i}]"
        for i in range(n)
    ]
    if n == 1:
        filt = norm_chains[0].replace("[a0]", "[out]")
    else:
        inputs_tag = "".join(f"[a{i}]" for i in range(n))
        filt = ";".join(norm_chains) + f";{inputs_tag}amix=inputs={n}:duration=longest:dropout_transition=0:normalize=1[out]"
    cmd.extend(
        [
            "-vn",
            "-filter_complex",
            filt,
            "-map",
            "[out]",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "pcm_s16le",
            str(tmp_wav),
        ]
    )
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout_seconds,
        )
        if proc.returncode != 0 or not tmp_wav.exists():
            tail = "\n".join((proc.stderr or "").strip().splitlines()[-8:])
            raise RuntimeError(f"生成 ISO 同步参考音轨失败（exit {proc.returncode}）：{tail}")
        # 原子替换前再次校验绝不覆盖任何输入源
        for src_path in all_protected:
            if _is_same_path(out_wav, src_path):
                raise ValueError(f"拒绝覆盖输入源音频文件：{out_wav} 与输入源 {src_path} 指向同一文件")
        os.replace(tmp_wav, out_wav)
        return out_wav
    finally:
        if tmp_wav.exists():
            try:
                tmp_wav.unlink()
            except OSError:
                pass


def _escape_ffmpeg_concat_path(path: Path) -> str:
    """对 FFmpeg concat demuxer 清单中的路径执行单引号安全转义。"""

    return str(path.resolve()).replace("'", "'\\''")


def _resolve_camera_master_audio_path(
    ext: str,
    *,
    project_id: str,
    work_dir: Path | None,
    out_path: Path | None,
    protected_paths: Sequence[Path],
) -> Path:
    """为多卷 camera_only 主参考音轨分配持久化路径，绝不落入临时目录且绝不覆盖任何输入文件。"""

    clean_ext = ext if ext.startswith(".") else f".{ext}"
    safe_pid = "".join(ch if (ch.isalnum() or ch in "._-") else "_" for ch in str(project_id).strip()) or "multicam"
    if work_dir is not None:
        base_dir = Path(work_dir)
        preferred = base_dir / f"{safe_pid}_camera_master_audio{clean_ext}"
    elif out_path is not None:
        op = Path(out_path)
        base_dir = op.parent
        preferred = base_dir / f"{op.stem}_master_audio{clean_ext}"
    else:
        base_dir = Path(tempfile.gettempdir())
        preferred = base_dir / f"talkcut_camera_master_{safe_pid}_{uuid.uuid4().hex[:8]}{clean_ext}"

    base_dir.mkdir(parents=True, exist_ok=True)
    if not any(_is_same_path(preferred, p) for p in protected_paths):
        return preferred
    for _ in range(32):
        alt = base_dir / f"{preferred.stem}_{uuid.uuid4().hex[:8]}{clean_ext}"
        if not alt.exists() and not any(_is_same_path(alt, p) for p in protected_paths):
            return alt
    raise RuntimeError(f"无法在 {base_dir} 分配不与输入冲突的主参考音轨文件名")


def _stitch_camera_master_audio(
    clip_entries: Sequence[tuple[str, Path, _ClipProbeDetails]],
    *,
    project_id: str,
    work_dir: Path | None,
    out_path: Path | None,
    protected_paths: Sequence[Path],
    timeout_seconds: int = 300,
) -> tuple[Path, MediaProbeReport]:
    """将多卷参考机位的音频无缝拼接为持久化整场主参考音轨（优先无损 concat copy，失败回退 48kHz PCM WAV）。"""

    if len(clip_entries) < 2:
        raise ValueError("_stitch_camera_master_audio 至少需要 2 段含音轨分卷")

    all_protected: list[Path] = [Path(p) for p in protected_paths]
    all_protected.extend(Path(cp) for _, cp, _ in clip_entries)

    codecs = {str(det.report.audio_codec or "").strip().lower() for _, _, det in clip_entries}
    sample_rates = {int(det.report.audio_sample_rate or 0) for _, _, det in clip_entries}
    channels_set = {int(det.report.audio_channels or 0) for _, _, det in clip_entries}
    expected_sum_ms = sum(
        max(0, int(det.report.audio_duration_ms or det.report.duration_ms or 0))
        for _, _, det in clip_entries
    )

    can_stream_copy = (
        len(codecs) == 1
        and "" not in codecs
        and len(sample_rates) == 1
        and 0 not in sample_rates
        and len(channels_set) == 1
        and 0 not in channels_set
    )

    ffmpeg = resolve_media_tool("ffmpeg")

    # 路径 1：同编码/同采样率/同声道时优先执行超快无损 FFmpeg concat stream copy
    if can_stream_copy:
        only_codec = next(iter(codecs))
        copy_ext = ".m4a" if only_codec in _MP4_COMPAT_AUDIO_CODECS else ".mkv"
        target_copy = _resolve_camera_master_audio_path(
            copy_ext,
            project_id=project_id,
            work_dir=work_dir,
            out_path=out_path,
            protected_paths=all_protected,
        )
        for src_p in all_protected:
            if _is_same_path(target_copy, src_p):
                raise ValueError(f"拒绝覆盖输入源媒体文件：{target_copy} 与 {src_p} 指向同一文件")

        tmp_copy = target_copy.with_name(f".{target_copy.stem}.{uuid.uuid4().hex[:8]}.part{copy_ext}")
        list_file: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=target_copy.parent,
                prefix=".talkcut_concat_",
                suffix=".txt",
                delete=False,
            ) as fh:
                list_file = Path(fh.name)
                for _, cp, _ in clip_entries:
                    fh.write(f"file '{_escape_ffmpeg_concat_path(cp)}'\n")

            cmd = [
                ffmpeg,
                "-hide_banner",
                "-nostdin",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(list_file),
                "-vn",
                "-map",
                "0:a:0",
                "-c:a",
                "copy",
                str(tmp_copy),
            ]
            proc = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=timeout_seconds,
            )
            if proc.returncode == 0 and tmp_copy.exists() and tmp_copy.stat().st_size > 0:
                probed = probe_media(tmp_copy, timeout_seconds=min(timeout_seconds, 60))
                stitched_dur_ms = int(probed.audio_duration_ms or probed.duration_ms or 0)
                if probed.has_audio and (expected_sum_ms <= 0 or stitched_dur_ms >= int(expected_sum_ms * 0.85)):
                    for src_p in all_protected:
                        if _is_same_path(target_copy, src_p):
                            raise ValueError(f"拒绝覆盖输入源媒体文件：{target_copy} 与 {src_p} 指向同一文件")
                    os.replace(tmp_copy, target_copy)
                    final_probe = probe_media(target_copy, timeout_seconds=min(timeout_seconds, 60))
                    return target_copy, final_probe
        except (OSError, RuntimeError, subprocess.SubprocessError):
            pass
        finally:
            if list_file is not None and list_file.exists():
                try:
                    list_file.unlink()
                except OSError:
                    pass
            if tmp_copy.exists():
                try:
                    tmp_copy.unlink()
                except OSError:
                    pass

    # 路径 2：混合编码/采样率或无损拼接失败时，自动回退为 48kHz pcm_s16le WAV
    target_wav = _resolve_camera_master_audio_path(
        ".wav",
        project_id=project_id,
        work_dir=work_dir,
        out_path=out_path,
        protected_paths=all_protected,
    )
    for src_p in all_protected:
        if _is_same_path(target_wav, src_p):
            raise ValueError(f"拒绝覆盖输入源媒体文件：{target_wav} 与 {src_p} 指向同一文件")

    tmp_wav = target_wav.with_name(f".{target_wav.stem}.{uuid.uuid4().hex[:8]}.part.wav")
    max_ch = max((int(det.report.audio_channels or 2) for _, _, det in clip_entries), default=2)
    out_ch = 1 if max_ch == 1 else 2
    out_layout = "mono" if out_ch == 1 else "stereo"

    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-y"]
    for _, cp, _ in clip_entries:
        cmd.extend(["-i", str(cp)])
    n = len(clip_entries)
    norm_chains = [
        f"[{i}:a:0]aresample=48000,aformat=sample_fmts=s16:sample_rates=48000:channel_layouts={out_layout}[a{i}]"
        for i in range(n)
    ]
    concat_in = "".join(f"[a{i}]" for i in range(n))
    filt = ";".join(norm_chains) + f";{concat_in}concat=n={n}:v=0:a=1[out]"
    cmd.extend(
        [
            "-vn",
            "-filter_complex",
            filt,
            "-map",
            "[out]",
            "-ac",
            str(out_ch),
            "-ar",
            "48000",
            "-c:a",
            "pcm_s16le",
            "-rf64",
            "auto",
            str(tmp_wav),
        ]
    )
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout_seconds,
        )
        if proc.returncode != 0 or not tmp_wav.exists() or tmp_wav.stat().st_size == 0:
            tail = "\n".join((proc.stderr or "").strip().splitlines()[-8:])
            raise RuntimeError(f"拼接多卷主参考音轨失败（exit {proc.returncode}）：{tail}")
        for src_p in all_protected:
            if _is_same_path(target_wav, src_p):
                raise ValueError(f"拒绝覆盖输入源媒体文件：{target_wav} 与 {src_p} 指向同一文件")
        os.replace(tmp_wav, target_wav)
        final_probe = probe_media(target_wav, timeout_seconds=min(timeout_seconds, 60))
        return target_wav, final_probe
    finally:
        if tmp_wav.exists():
            try:
                tmp_wav.unlink()
            except OSError:
                pass


def _order_and_guard_angle_clips(
    camera_id: str,
    clips_out: list[dict[str, Any]],
    global_warnings: list[str],
) -> list[dict[str, Any]]:
    """按同步结果排序同机位分卷：可靠分卷按 session_start_ms 升序，不可靠分卷严格按输入顺序接续且绝不压扁至 1ms。"""

    if not clips_out:
        return []

    reliable_items = [(idx, c) for idx, c in enumerate(clips_out) if c.get("reliable")]
    unreliable_items = [(idx, c) for idx, c in enumerate(clips_out) if not c.get("reliable")]

    reliable_items.sort(key=lambda pair: (pair[1]["session_start_ms"], pair[1]["session_end_ms"], pair[1]["clip_id"]))
    placed: list[dict[str, Any]] = [c for _, c in reliable_items]

    # 仅在两个可靠分卷存在真实重叠时执行顺延钳位
    for idx in range(1, len(placed)):
        prev_c = placed[idx - 1]
        cur_c = placed[idx]
        if cur_c["session_start_ms"] < prev_c["session_end_ms"] - 200:
            warn = (
                f"{camera_id}: 分卷 {cur_c['clip_id']} 与 {prev_c['clip_id']} 存在时间重叠"
                f"（{cur_c['session_start_ms']} < {prev_c['session_end_ms']}），已按顺序防倒退钳位"
            )
            cur_c["warnings"].append(warn)
            global_warnings.append(warn)
            cur_c["session_start_ms"] = prev_c["session_end_ms"]
            cur_c["session_end_ms"] = max(cur_c["session_start_ms"] + 1, cur_c["session_end_ms"])

    if not unreliable_items:
        return placed

    placed_by_orig_idx: dict[int, dict[str, Any]] = {orig_idx: c for orig_idx, c in reliable_items}
    for orig_idx, clip in unreliable_items:
        src_dur = max(1, int(clip["source_duration_ms"]))
        prev_clip = placed_by_orig_idx.get(orig_idx - 1) if orig_idx > 0 else None
        preferred_start = int(prev_clip["session_end_ms"]) if prev_clip is not None else 0
        preferred_end = preferred_start + src_dur

        fits_cleanly = all(
            int(existing["session_end_ms"]) <= preferred_start or preferred_end <= int(existing["session_start_ms"])
            for existing in placed
        )
        if fits_cleanly:
            actual_start = preferred_start
        else:
            actual_start = max((int(existing["session_end_ms"]) for existing in placed), default=0)
        actual_end = actual_start + src_dur

        clip["session_start_ms"] = int(actual_start)
        clip["session_end_ms"] = int(actual_end)
        clip["offset_us"] = int(actual_start * 1000)

        seq_warn = (
            f"{camera_id}: 分卷 {clip['clip_id']} 无法声学同步，未参与乱序重排，"
            f"已按输入顺序接续排列于 [{actual_start}ms, {actual_end}ms)（保留完整时长 {src_dur}ms）"
        )
        clip["warnings"].append(seq_warn)
        global_warnings.append(seq_warn)

        placed.append(clip)
        placed.sort(key=lambda item: (item["session_start_ms"], item["session_end_ms"], item["clip_id"]))
        placed_by_orig_idx[orig_idx] = clip

    return placed


def _detect_topology(audio_tracks: Sequence[AudioTrackInput] | None) -> str:
    tracks = list(audio_tracks or ())
    if not tracks:
        return "camera_only"
    if len(tracks) >= 2:
        distinct_speakers = {str(t.speaker_id).strip() for t in tracks if t.speaker_id and str(t.speaker_id).strip()}
        iso_role_count = sum(1 for t in tracks if str(t.role or "").strip().lower() in _ISO_ROLES)
        if len(distinct_speakers) >= 2 or iso_role_count >= 2:
            return "iso_mics"
    return "mixed_audio"


def _parse_manual_anchors(raw_items: Sequence[Mapping[str, Any]]) -> list[SyncAnchor]:
    anchors: list[SyncAnchor] = []
    for item in raw_items:
        session_ms = int(round(float(item.get("session_ms", 0))))
        if "offset_us" in item and item["offset_us"] is not None:
            offset_us = int(round(float(item["offset_us"])))
            source_ms = max(0, int(round(session_ms - offset_us / 1000.0)))
        else:
            source_ms = max(0, int(round(float(item.get("source_ms", 0)))))
            offset_us = int(round((session_ms - source_ms) * 1000.0))
        anchors.append(
            SyncAnchor(
                session_ms=session_ms,
                source_ms=source_ms,
                offset_us=offset_us,
                confidence=1.0,
                peak_ratio=99.0,
                reliable=True,
                manual=True,
            )
        )
    anchors.sort(key=lambda a: a.session_ms)
    return anchors


def _dedupe_anchors(anchors: Sequence[SyncAnchor]) -> list[SyncAnchor]:
    by_session: dict[int, SyncAnchor] = {}
    for anc in anchors:
        prev = by_session.get(anc.session_ms)
        if prev is None or anc.manual or (anc.reliable and not prev.reliable) or (
            anc.reliable == prev.reliable and anc.confidence > prev.confidence
        ):
            by_session[anc.session_ms] = anc
    return sorted(by_session.values(), key=lambda a: a.session_ms)


def _sync_single_clip(
    *,
    clip_id: str,
    clip_path: Path,
    clip_dur_s: float,
    has_audio: bool,
    ref_path: Path,
    ref_dur_s: float,
    is_identity_ref: bool,
    prev_session_end_s: float | None,
    anchor_interval_s: float,
    short_clip_threshold_s: float,
    search_radius_s: float,
    window_s: float,
    min_confidence: float,
    manual_raw: Sequence[Mapping[str, Any]] | None,
    timeout_seconds: int = 120,
) -> tuple[list[SyncAnchor], list[str]]:
    """对单段机位分卷执行自适应锚点同步，返回 `(anchors, warnings)`。"""

    warnings: list[str] = []

    if manual_raw:
        manual = _parse_manual_anchors(manual_raw)
        if manual:
            return manual, warnings

    if is_identity_ref:
        dur_ms = max(1, int(round(clip_dur_s * 1000.0)))
        anchors = [
            SyncAnchor(session_ms=0, source_ms=0, offset_us=0, confidence=1.0, peak_ratio=99.0, reliable=True),
            SyncAnchor(
                session_ms=dur_ms,
                source_ms=dur_ms,
                offset_us=0,
                confidence=1.0,
                peak_ratio=99.0,
                reliable=True,
            ),
        ]
        return anchors, warnings

    if not has_audio:
        warnings.append(f"{clip_id}: 视频无音轨，无法执行声学互相关同步，已退化为 offset=0（unreliable）")
        return [
            SyncAnchor(
                session_ms=0,
                source_ms=0,
                offset_us=0,
                confidence=0.0,
                peak_ratio=0.0,
                reliable=False,
            )
        ], warnings

    # Step 1：初始同步发现（要求足够公共重叠，避免残尾 2s 误匹配；多卷优先紧随前段结束处前向搜索）
    eff_win = min(float(window_s), max(4.0, clip_dur_s))
    eff_rad = float(search_radius_s)
    min_req_overlap_s = min(15.0, max(0.2, clip_dur_s * 0.5), max(0.2, eff_win * 0.75))
    has_prev = prev_session_end_s is not None and prev_session_end_s > 0.0

    def _anchor_has_sufficient_overlap(anc: SyncAnchor) -> bool:
        off_s = anc.offset_us / 1_000_000.0
        ov_s = min(clip_dur_s, ref_dur_s - off_s) - max(0.0, -off_s)
        return ov_s >= min_req_overlap_s

    def _demote_unreliable(anc: SyncAnchor) -> SyncAnchor:
        return SyncAnchor(
            session_ms=anc.session_ms,
            source_ms=anc.source_ms,
            offset_us=anc.offset_us,
            confidence=anc.confidence,
            peak_ratio=anc.peak_ratio,
            reliable=False,
            manual=anc.manual,
        )

    anchor0: SyncAnchor
    if has_prev:
        assert prev_session_end_s is not None
        remaining_after_prev = ref_dur_s - max(0.0, prev_session_end_s - 2.0)
        if remaining_after_prev < min_req_overlap_s:
            warnings.append(
                f"{clip_id}: 前卷结束位置 ({prev_session_end_s:.1f}s) 距主参考音频末尾 ({ref_dur_s:.1f}s) "
                f"剩余不足最小可靠重叠窗 ({min_req_overlap_s:.1f}s)，跳过尾段误匹配并标记为 unreliable"
            )
            return [
                SyncAnchor(
                    session_ms=int(round(prev_session_end_s * 1000.0)),
                    source_ms=0,
                    offset_us=int(round(prev_session_end_s * 1_000_000.0)),
                    confidence=0.0,
                    peak_ratio=0.0,
                    reliable=False,
                )
            ], warnings

        hint_ref_s = max(0.0, prev_session_end_s - min(2.0, eff_rad * 0.2))
        cand_hint = estimate_window_offset_us(
            ref_path,
            clip_path,
            ref_start_s=hint_ref_s,
            cand_start_s=0.0,
            window_s=eff_win,
            search_radius_s=eff_rad,
            min_confidence=min_confidence,
            min_overlap_s=min_req_overlap_s,
            timeout_seconds=timeout_seconds,
        )
        if cand_hint.reliable and not _anchor_has_sufficient_overlap(cand_hint):
            cand_hint = _demote_unreliable(cand_hint)
        anchor0 = cand_hint

        # Step 2（多卷前向粗扫）：若紧贴前卷末尾的窄窗失配（如换电池暂停 > 30s），
        # 从 max(0, prev_session_end_s - 30) 起沿参考音轨余量分窗前向扫描，绝不回扫 0..600s
        if not anchor0.reliable:
            wide_scan_start = max(0.0, prev_session_end_s - 30.0)
            proposals = _wide_coarse_scan_candidates(
                ref_path,
                clip_path,
                ref_dur_s=ref_dur_s,
                cand_dur_s=clip_dur_s,
                scan_start_s=wide_scan_start,
                max_span_s=600.0,
                frame_ms=40,
                timeout_seconds=timeout_seconds,
            )
            min_allowed_off_s = max(0.0, prev_session_end_s - max(30.0, eff_rad))
            best_candidate = anchor0
            for prop_ref_s, prop_cand_s, _score in proposals:
                verified = estimate_window_offset_us(
                    ref_path,
                    clip_path,
                    ref_start_s=prop_ref_s,
                    cand_start_s=prop_cand_s,
                    window_s=eff_win,
                    search_radius_s=min(10.0, max(3.0, eff_rad * 0.5)),
                    min_confidence=min_confidence,
                    min_overlap_s=min_req_overlap_s,
                    timeout_seconds=timeout_seconds,
                )
                ver_off_s = verified.offset_us / 1_000_000.0
                if verified.reliable and (not _anchor_has_sufficient_overlap(verified) or ver_off_s < min_allowed_off_s):
                    verified = _demote_unreliable(verified)
                if verified.reliable and (not best_candidate.reliable or verified.confidence > best_candidate.confidence):
                    best_candidate = verified
                    break
                if verified.confidence > best_candidate.confidence and ver_off_s >= min_allowed_off_s:
                    best_candidate = verified
            anchor0 = best_candidate
    else:
        anchor0 = estimate_window_offset_us(
            ref_path,
            clip_path,
            ref_start_s=0.0,
            cand_start_s=0.0,
            window_s=eff_win,
            search_radius_s=eff_rad,
            min_confidence=min_confidence,
            min_overlap_s=min_req_overlap_s,
            timeout_seconds=timeout_seconds,
        )
        if anchor0.reliable and not _anchor_has_sufficient_overlap(anchor0):
            anchor0 = _demote_unreliable(anchor0)

        # Step 2（首卷大范围粗扫）：仅在无前卷约束（prev_session_end_s <= 0）时从 0.0 起步进扫整场
        if not anchor0.reliable and max(ref_dur_s, clip_dur_s) > 2.0 * eff_rad:
            proposals = _wide_coarse_scan_candidates(
                ref_path,
                clip_path,
                ref_dur_s=ref_dur_s,
                cand_dur_s=clip_dur_s,
                scan_start_s=0.0,
                max_span_s=600.0,
                frame_ms=40,
                timeout_seconds=timeout_seconds,
            )
            best_candidate = anchor0
            for prop_ref_s, prop_cand_s, _score in proposals:
                verified = estimate_window_offset_us(
                    ref_path,
                    clip_path,
                    ref_start_s=prop_ref_s,
                    cand_start_s=prop_cand_s,
                    window_s=eff_win,
                    search_radius_s=min(10.0, max(3.0, eff_rad * 0.5)),
                    min_confidence=min_confidence,
                    min_overlap_s=min_req_overlap_s,
                    timeout_seconds=timeout_seconds,
                )
                if verified.reliable and not _anchor_has_sufficient_overlap(verified):
                    verified = _demote_unreliable(verified)
                if verified.reliable and (not best_candidate.reliable or verified.confidence > best_candidate.confidence):
                    best_candidate = verified
                    break
                if verified.confidence > best_candidate.confidence:
                    best_candidate = verified
            anchor0 = best_candidate

    if not anchor0.reliable:
        warnings.append(
            f"{clip_id}: 声学同步置信度不足（confidence={anchor0.confidence:.3f}, "
            f"peak_ratio={anchor0.peak_ratio:.2f}），建议提供手动锚点"
        )
        return [anchor0], warnings

    # 计算该分卷与参考时钟在 source 坐标下的有效重叠区间
    offset0_s = anchor0.offset_us / 1_000_000.0
    ov_cand_start = max(0.0, -offset0_s)
    ov_cand_end = min(clip_dur_s, ref_dur_s - offset0_s)
    ov_dur = max(0.0, ov_cand_end - ov_cand_start)

    collected: list[SyncAnchor] = [anchor0]
    narrow_radius_s = 3.0

    def _measure_narrow(
        cand_s: float,
        pred_off_s: float,
        win_len: float,
        *,
        max_rad_s: float = narrow_radius_s,
    ) -> SyncAnchor | None:
        r_s = cand_s + pred_off_s
        if cand_s < 0.0 or r_s < 0.0:
            return None
        avail = min(clip_dur_s - cand_s, ref_dur_s - r_s)
        if avail < 2.5:
            return None
        actual_win = min(win_len, max(2.0, avail * 0.75))
        actual_rad = min(max_rad_s, max(0.5, min(avail * 0.25, actual_win * 0.35)))
        return estimate_window_offset_us(
            ref_path,
            clip_path,
            ref_start_s=r_s,
            cand_start_s=cand_s,
            window_s=actual_win,
            search_radius_s=actual_rad,
            min_confidence=min_confidence,
            timeout_seconds=timeout_seconds,
        )

    if clip_dur_s < float(short_clip_threshold_s):
        # 短片模式：头锚 + 廉价尾部核验；若头尾偏移差 > 15ms（15_000 us）自动升级为多锚点
        if ov_dur >= 10.0:
            sub_win = min(float(window_s), max(4.0, ov_dur * 0.25))

            # 若初始粗窗落点偏后（> 25% 处），在紧贴首部的小窗补测头锚拉大基线
            head_anchor = anchor0
            if (anchor0.source_ms / 1000.0) > ov_cand_start + 0.25 * ov_dur:
                head_win = min(6.0, max(3.0, ov_dur * 0.20))
                measured_head = _measure_narrow(ov_cand_start, offset0_s, head_win, max_rad_s=1.5)
                if measured_head is not None and measured_head.reliable:
                    collected.append(measured_head)
                    head_anchor = measured_head

            tail_cand_s = max(ov_cand_start, ov_cand_end - sub_win)
            tail_anchor = _measure_narrow(
                tail_cand_s,
                head_anchor.offset_us / 1_000_000.0,
                sub_win,
                max_rad_s=2.0,
            )
            if tail_anchor is not None and tail_anchor.reliable:
                collected.append(tail_anchor)
                # 尾部漂移 > 15ms：自动升级多锚点
                if abs(tail_anchor.offset_us - head_anchor.offset_us) > 15_000 and ov_dur >= 18.0:
                    step_s = max(sub_win, min(float(anchor_interval_s), ov_dur / 4.0))
                    dt_ht = max(1.0, (tail_anchor.source_ms - head_anchor.source_ms) / 1000.0)
                    slope_s_per_s = ((tail_anchor.offset_us - head_anchor.offset_us) / 1_000_000.0) / dt_ht
                    cur_s = ov_cand_start + step_s
                    while cur_s < tail_cand_s - sub_win * 0.4:
                        pred_s = (head_anchor.offset_us / 1_000_000.0) + slope_s_per_s * (
                            cur_s - head_anchor.source_ms / 1000.0
                        )
                        mid_anc = _measure_narrow(cur_s, pred_s, sub_win, max_rad_s=2.0)
                        if mid_anc is not None and mid_anc.reliable:
                            collected.append(mid_anc)
                        cur_s += step_s
    else:
        # 长片模式：首锚 + 每 anchor_interval_s 窄窗锚点 + 尾锚
        sub_win = min(float(window_s), 30.0, max(4.0, ov_dur * 0.30))
        interval = max(5.0, float(anchor_interval_s))
        tail_cand_s = max(ov_cand_start, ov_cand_end - sub_win)

        # 首部窄窗复核（保证首锚紧贴开头）
        if (anchor0.source_ms / 1000.0) > ov_cand_start + sub_win:
            head_anc = _measure_narrow(ov_cand_start, offset0_s, sub_win, max_rad_s=2.0)
            if head_anc is not None and head_anc.reliable:
                collected.append(head_anc)

        sample_positions: list[float] = []
        pos = ov_cand_start + interval
        while pos < tail_cand_s - sub_win * 0.4:
            sample_positions.append(pos)
            pos += interval
        if tail_cand_s > ov_cand_start + sub_win * 0.4:
            sample_positions.append(tail_cand_s)

        for cand_pos_s in sample_positions:
            rel_pts = sorted((a for a in collected if a.reliable), key=lambda a: a.session_ms)
            if len(rel_pts) >= 2:
                ppm = estimate_drift_ppm_from_anchors(rel_pts)
                last_a = rel_pts[-1]
                pred_off_s = (last_a.offset_us / 1_000_000.0) + (ppm * 1e-6) * (
                    cand_pos_s - last_a.source_ms / 1000.0
                )
            else:
                pred_off_s = offset0_s
            anc = _measure_narrow(cand_pos_s, pred_off_s, sub_win)
            if anc is not None and anc.reliable:
                collected.append(anc)

    return _dedupe_anchors(collected), warnings


def sync_multicam_sources(
    angles: Sequence[CameraAngleInput],
    *,
    audio_tracks: Sequence[AudioTrackInput] | None = None,
    project_id: str = "multicam",
    anchor_interval_s: float = 900.0,
    short_clip_threshold_s: float = 1200.0,
    search_radius_s: float = 30.0,
    window_s: float = 45.0,
    min_confidence: float = 0.60,
    manual_anchors: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    out_path: str | Path | None = None,
    work_dir: str | Path | None = None,
    timeout_seconds: int = 120,
) -> dict[str, Any]:
    """多机位素材探针、拓扑识别、自适应漂移同步与 `talkcut.multicam_sync/v1` 契约生成。"""

    if not angles:
        raise ValueError("angles 不能为空，至少需要 1 个机位")
    if not str(project_id).strip():
        raise ValueError("project_id 不能为空")

    seen_cam_ids: set[str] = set()
    for angle in angles:
        if not str(angle.camera_id).strip():
            raise ValueError("camera_id 不能为空")
        if angle.camera_id in seen_cam_ids:
            raise ValueError(f"重复的机位 ID：{angle.camera_id!r}")
        seen_cam_ids.add(angle.camera_id)
        if angle.role not in _VALID_ANGLE_ROLES:
            raise ValueError(f"机位 {angle.camera_id} 的 role={angle.role!r} 非法，允许：{sorted(_VALID_ANGLE_ROLES)}")
        if not angle.clip_paths:
            raise ValueError(f"机位 {angle.camera_id} 的 clip_paths 不能为空")

    ext_tracks = list(audio_tracks or ())
    topology = _detect_topology(ext_tracks)
    global_warnings: list[str] = []

    # 预先探测全部机位分卷（一次 ffprobe 拿全 VFR / HDR / 分辨率 / 音轨状态）
    probed_angles: dict[str, list[tuple[str, Path, _ClipProbeDetails]]] = {}
    for angle in angles:
        entries: list[tuple[str, Path, _ClipProbeDetails]] = []
        for idx, raw_path in enumerate(angle.clip_paths, start=1):
            c_path = Path(raw_path)
            clip_id = f"{angle.camera_id}_{idx:02d}"
            details = _probe_video_clip(c_path, timeout_seconds=min(timeout_seconds, 60))
            entries.append((clip_id, c_path, details))
        probed_angles[angle.camera_id] = entries

    # 确定主帧率（采用首个含有效视频流的分卷有理数帧率）
    master_fps_num, master_fps_den = 30, 1
    for angle in angles:
        first_det = probed_angles[angle.camera_id][0][2]
        if first_det.report.has_video and first_det.fps_num > 0:
            master_fps_num, master_fps_den = first_det.fps_num, first_det.fps_den
            break

    # 确定主参考时钟与 program_tracks
    program_tracks: list[dict[str, Any]] = []
    temp_dir_ctx: tempfile.TemporaryDirectory[str] | None = None
    ref_sync_path: Path
    reported_ref_audio_path: str
    master_sample_rate = 48000
    ref_dur_ms = 1
    identity_ref_clip_id: str | None = None

    try:
        if topology in {"iso_mics", "mixed_audio"}:
            track_probes: list[tuple[AudioTrackInput, MediaProbeReport]] = []
            for tr in ext_tracks:
                tp = Path(tr.path)
                rep = probe_media(tp, timeout_seconds=min(timeout_seconds, 60))
                track_probes.append((tr, rep))
                if rep.audio_sample_rate and rep.audio_sample_rate >= 8000:
                    master_sample_rate = max(master_sample_rate, int(rep.audio_sample_rate))
                dur_ms = max(1, int(rep.audio_duration_ms or rep.duration_ms or 1))
                ref_dur_ms = max(ref_dur_ms, dur_ms)

            if topology == "iso_mics":
                protected_inputs: list[Path] = [Path(tr.path) for tr in ext_tracks]
                for angle in angles:
                    protected_inputs.extend(Path(p) for p in angle.clip_paths)
                if work_dir is not None:
                    sync_ref_wav = _allocate_unique_sync_ref_path(Path(work_dir), protected_inputs)
                    _build_iso_sync_ref_wav(
                        ext_tracks,
                        sync_ref_wav,
                        protected_paths=protected_inputs,
                        timeout_seconds=max(timeout_seconds, 180),
                    )
                    ref_sync_path = sync_ref_wav
                    reported_ref_audio_path = str(sync_ref_wav)
                elif out_path is not None:
                    sync_ref_wav = _allocate_unique_sync_ref_path(Path(out_path).parent, protected_inputs)
                    _build_iso_sync_ref_wav(
                        ext_tracks,
                        sync_ref_wav,
                        protected_paths=protected_inputs,
                        timeout_seconds=max(timeout_seconds, 180),
                    )
                    ref_sync_path = sync_ref_wav
                    reported_ref_audio_path = str(sync_ref_wav)
                else:
                    temp_dir_ctx = tempfile.TemporaryDirectory(prefix="talkcut-mc-sync-")
                    sync_ref_wav = _allocate_unique_sync_ref_path(Path(temp_dir_ctx.name), protected_inputs)
                    _build_iso_sync_ref_wav(
                        ext_tracks,
                        sync_ref_wav,
                        protected_paths=protected_inputs,
                        timeout_seconds=max(timeout_seconds, 180),
                    )
                    ref_sync_path = sync_ref_wav
                    reported_ref_audio_path = str(ext_tracks[0].path)
            else:
                ref_sync_path = Path(ext_tracks[0].path)
                reported_ref_audio_path = str(ext_tracks[0].path)

            for tr, rep in track_probes:
                tr_manual = (manual_anchors or {}).get(tr.track_id)
                tr_offset_us = 0
                if tr_manual:
                    parsed_m = _parse_manual_anchors(tr_manual)
                    if parsed_m:
                        tr_offset_us = parsed_m[0].offset_us
                program_tracks.append(
                    {
                        "track_id": str(tr.track_id),
                        "path": str(tr.path),
                        "role": str(tr.role or "master"),
                        "speaker_id": tr.speaker_id,
                        "offset_us": int(tr_offset_us),
                        "drift_ppm": 0.0,
                        "sample_rate": int(rep.audio_sample_rate or 48000),
                        "channels": int(rep.audio_channels or 1),
                        "duration_ms": max(1, int(rep.audio_duration_ms or rep.duration_ms or 1)),
                        "reliable": True,
                    }
                )
        else:
            # camera_only：按优先级挑选最佳带音轨的机位作为参考时钟；多卷参考机位自动拼接持久化整场主音轨
            role_rank = {"host": 0, "wide": 1, "speaker_close": 2, "guest": 3, "aux": 4, "alternate": 5, "detail": 6}
            best_choice: tuple[int, int, int, int, str, str, Path, _ClipProbeDetails] | None = None
            for idx_a, angle in enumerate(angles):
                entries = probed_angles[angle.camera_id]
                cid, cpath, det = entries[0]
                if all(d.report.has_audio for _, _, d in entries):
                    has_a_rank = 0
                elif any(d.report.has_audio for _, _, d in entries):
                    has_a_rank = 1
                else:
                    has_a_rank = 2
                key = (has_a_rank, int(angle.priority), role_rank.get(angle.role, 9), idx_a)
                if best_choice is None or key < best_choice[:4]:
                    best_choice = (*key, angle.camera_id, cid, cpath, det)

            assert best_choice is not None
            ref_cam_id, first_ref_clip_id, first_ref_path, ref_det = best_choice[4:]
            ref_entries = probed_angles[ref_cam_id]
            audio_ref_entries = [entry for entry in ref_entries if entry[2].report.has_audio]

            if len(ref_entries) > 1 and len(audio_ref_entries) >= 2:
                if len(audio_ref_entries) < len(ref_entries):
                    global_warnings.append(
                        f"camera_only 模式下参考机位 {ref_cam_id} 部分分卷缺少音轨，已基于 {len(audio_ref_entries)}/{len(ref_entries)} 段含音轨分卷拼接主参考音轨"
                    )
                protected_inputs = [Path(p) for a in angles for p in a.clip_paths]
                stitched_path, stitched_probe = _stitch_camera_master_audio(
                    audio_ref_entries,
                    project_id=str(project_id),
                    work_dir=Path(work_dir) if work_dir is not None else None,
                    out_path=Path(out_path) if out_path is not None else None,
                    protected_paths=protected_inputs,
                    timeout_seconds=max(timeout_seconds, 300),
                )
                # 多卷拼接主音轨模式下，参考机位各分卷均相对整场主音轨执行声学同步，精准检出真实分卷视频间隙
                identity_ref_clip_id = None
                ref_sync_path = stitched_path
                reported_ref_audio_path = str(stitched_path)
                master_sample_rate = max(
                    8000,
                    int(stitched_probe.audio_sample_rate or ref_det.report.audio_sample_rate or 48000),
                )
                ref_dur_ms = max(1, int(stitched_probe.audio_duration_ms or stitched_probe.duration_ms or 1))
                ref_channels = int(stitched_probe.audio_channels or ref_det.report.audio_channels or 2)
                ref_track_reliable = bool(stitched_probe.has_audio)
            else:
                if len(audio_ref_entries) == 1:
                    chosen_cid, chosen_path, chosen_det = audio_ref_entries[0]
                    identity_ref_clip_id = chosen_cid
                    ref_sync_path = chosen_path
                    ref_det = chosen_det
                else:
                    identity_ref_clip_id = first_ref_clip_id
                    ref_sync_path = first_ref_path
                reported_ref_audio_path = str(ref_sync_path)
                if not ref_det.report.has_audio:
                    global_warnings.append(f"camera_only 模式下参考机位 {ref_cam_id} 无音轨，所有机位同步将降级")
                elif len(ref_entries) > 1:
                    global_warnings.append(
                        f"camera_only 模式下参考机位 {ref_cam_id} 仅 1 段分卷含音轨，其余分卷无法拼入主参考音轨"
                    )
                master_sample_rate = max(8000, int(ref_det.report.audio_sample_rate or 48000))
                ref_dur_ms = max(1, int(ref_det.report.audio_duration_ms or ref_det.report.duration_ms or 1))
                ref_channels = int(ref_det.report.audio_channels or 2)
                ref_track_reliable = bool(ref_det.report.has_audio)

            program_tracks.append(
                {
                    "track_id": f"{ref_cam_id}_audio",
                    "path": str(ref_sync_path),
                    "role": "primary_camera",
                    "speaker_id": next((a.speaker_id for a in angles if a.camera_id == ref_cam_id), None),
                    "offset_us": 0,
                    "drift_ppm": 0.0,
                    "sample_rate": master_sample_rate,
                    "channels": ref_channels,
                    "duration_ms": ref_dur_ms,
                    "reliable": ref_track_reliable,
                }
            )

        ref_dur_s = max(0.05, ref_dur_ms / 1000.0)
        two_frames_ms = max(1, int(round(2000.0 * master_fps_den / master_fps_num)))
        angles_out: list[dict[str, Any]] = []
        mixed_fps_seen: set[tuple[int, int]] = set()

        for angle in angles:
            clip_entries = probed_angles[angle.camera_id]
            clips_out: list[dict[str, Any]] = []
            prev_end_s: float | None = None

            for clip_id, c_path, det in clip_entries:
                rep = det.report
                clip_warnings: list[str] = []
                if det.is_vfr:
                    msg = f"{clip_id}: 检测到可变帧率 VFR (r={det.r_fps:.3f} vs avg={det.avg_fps:.3f})，建议先转为 CFR"
                    clip_warnings.append(msg)
                    global_warnings.append(msg)
                if rep.hdr_kind != "sdr" or det.is_log:
                    tag = rep.hdr_kind if rep.hdr_kind != "sdr" else "log"
                    clip_warnings.append(f"{clip_id}: 检测到 HDR/Log 色彩曲线 ({tag})")
                if not rep.has_audio:
                    clip_warnings.append(f"{clip_id}: 缺少机内参考音轨")
                if rep.has_video:
                    mixed_fps_seen.add((det.fps_num, det.fps_den))

                src_dur_ms = max(1, int(rep.video_duration_ms or rep.duration_ms or 1))
                clip_dur_s = src_dur_ms / 1000.0

                manual_raw = None
                if manual_anchors:
                    if clip_id in manual_anchors:
                        manual_raw = manual_anchors[clip_id]
                    elif len(clip_entries) == 1 and angle.camera_id in manual_anchors:
                        manual_raw = manual_anchors[angle.camera_id]

                anchors, sync_warns = _sync_single_clip(
                    clip_id=clip_id,
                    clip_path=c_path,
                    clip_dur_s=clip_dur_s,
                    has_audio=rep.has_audio,
                    ref_path=ref_sync_path,
                    ref_dur_s=ref_dur_s,
                    is_identity_ref=(clip_id == identity_ref_clip_id),
                    prev_session_end_s=prev_end_s,
                    anchor_interval_s=anchor_interval_s,
                    short_clip_threshold_s=short_clip_threshold_s,
                    search_radius_s=search_radius_s,
                    window_s=window_s,
                    min_confidence=min_confidence,
                    manual_raw=manual_raw,
                    timeout_seconds=timeout_seconds,
                )
                clip_warnings.extend(sync_warns)
                global_warnings.extend(sync_warns)

                reliable_anchors = [a for a in anchors if a.reliable or a.manual]
                clip_reliable = len(reliable_anchors) > 0
                drift_ppm = estimate_drift_ppm_from_anchors(anchors)

                anchor_dicts = [a.to_dict() for a in anchors]
                primary_anchor = reliable_anchors[0] if reliable_anchors else anchors[0]
                stub = {"offset_us": primary_anchor.offset_us, "anchors": anchor_dicts}

                # 计算分卷在主轴上的起止时间；若不可靠则暂按前卷末尾顺延，绝不以随机低置信偏移污染后续分卷前向搜索
                if clip_reliable:
                    start_off_us = interpolate_offset_us(stub, primary_anchor.session_ms - primary_anchor.source_ms)
                    session_start_ms = int(round(start_off_us / 1000.0))
                    end_off_us = interpolate_offset_us(stub, session_start_ms + src_dur_ms)
                    session_end_ms = max(session_start_ms + 1, int(round(src_dur_ms + end_off_us / 1000.0)))
                else:
                    session_start_ms = int(round(prev_end_s * 1000.0)) if prev_end_s is not None else 0
                    start_off_us = session_start_ms * 1000
                    session_end_ms = session_start_ms + src_dur_ms

                avg_conf = (
                    sum(a.confidence for a in reliable_anchors) / len(reliable_anchors)
                    if reliable_anchors
                    else primary_anchor.confidence
                )
                avg_peak = (
                    sum(a.peak_ratio for a in reliable_anchors) / len(reliable_anchors)
                    if reliable_anchors
                    else primary_anchor.peak_ratio
                )

                clips_out.append(
                    {
                        "clip_id": clip_id,
                        "path": str(c_path),
                        "source_duration_ms": src_dur_ms,
                        "width": int(rep.width),
                        "height": int(rep.height),
                        "fps_num": int(det.fps_num),
                        "fps_den": int(det.fps_den),
                        "fps": round(det.fps_num / float(det.fps_den), 6),
                        "is_vfr": bool(det.is_vfr),
                        "is_log": bool(det.is_log),
                        "hdr_kind": str(rep.hdr_kind),
                        "color_primaries": str(rep.color_primaries),
                        "color_transfer": str(rep.color_transfer),
                        "color_space": str(rep.color_space),
                        "has_audio": bool(rep.has_audio),
                        "offset_us": int(start_off_us),
                        "drift_ppm": round(float(drift_ppm), 3),
                        "session_start_ms": int(session_start_ms),
                        "session_end_ms": int(session_end_ms),
                        "confidence": round(float(avg_conf), 4),
                        "peak_ratio": round(float(avg_peak), 3),
                        "reliable": bool(clip_reliable),
                        "anchors": anchor_dicts,
                        "warnings": clip_warnings,
                    }
                )
                prev_end_s = session_end_ms / 1000.0

            # 可靠分卷按 session_start_ms 升序排列，不可靠分卷严格按输入顺序顺延且保留完整原时长
            clips_out = _order_and_guard_angle_clips(angle.camera_id, clips_out, global_warnings)

            coverage_gaps_ms: list[list[int]] = []
            for idx in range(1, len(clips_out)):
                gap_s = int(clips_out[idx - 1]["session_end_ms"])
                gap_e = int(clips_out[idx]["session_start_ms"])
                if gap_e - gap_s > two_frames_ms:
                    coverage_gaps_ms.append([gap_s, gap_e])

            first_clip = clips_out[0]
            angles_out.append(
                {
                    "camera_id": angle.camera_id,
                    "role": angle.role,
                    "speaker_id": angle.speaker_id,
                    "priority": int(angle.priority),
                    "width": int(first_clip["width"]),
                    "height": int(first_clip["height"]),
                    "fps_num": int(first_clip["fps_num"]),
                    "fps_den": int(first_clip["fps_den"]),
                    "clips": clips_out,
                    "coverage_gaps_ms": coverage_gaps_ms,
                }
            )

        if len(mixed_fps_seen) > 1:
            rates_str = ", ".join(f"{n}/{d}" for n, d in sorted(mixed_fps_seen))
            global_warnings.append(f"检测到多机位混帧率（{rates_str}），导出至 NLE 前请注意统一时间基")

        session_duration_ms = ref_dur_ms
        if topology == "camera_only":
            max_cam_end = max(
                (int(c["session_end_ms"]) for a in angles_out for c in a["clips"]),
                default=ref_dur_ms,
            )
            session_duration_ms = max(1, ref_dur_ms, max_cam_end)

        result: dict[str, Any] = {
            "schema_version": SCHEMA_MULTICAM_SYNC,
            "project_id": str(project_id),
            "topology": topology,
            "master_clock": {
                "reference_audio_path": reported_ref_audio_path,
                "sample_rate": int(master_sample_rate),
                "fps_num": int(master_fps_num),
                "fps_den": int(master_fps_den),
                "session_duration_ms": int(max(1, session_duration_ms)),
            },
            "angles": angles_out,
            "audio_routing": {
                "mode": topology,
                "camera_audio_policy": "sync_only" if topology != "camera_only" else "primary_fallback",
                "program_tracks": program_tracks,
            },
            "warnings": global_warnings,
        }

        errors = validate_contract(result, SCHEMA_MULTICAM_SYNC)
        if errors:
            raise ValueError("生成的 talkcut.multicam_sync/v1 未通过契约校验：" + "; ".join(errors))

        if out_path is not None:
            atomic_write_json(out_path, result)
        return result
    finally:
        if temp_dir_ctx is not None:
            temp_dir_ctx.cleanup()


__all__ = [
    "AudioTrackInput",
    "CameraAngleInput",
    "estimate_window_offset_us",
    "read_pcm16_window",
    "sync_multicam_sources",
]
