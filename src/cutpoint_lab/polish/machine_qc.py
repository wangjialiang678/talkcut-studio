"""渲染后全片机器质检与媒体探针模块（Layer 1 纯标准库）。

从 `polish/orchestrator.py` 手术刀式抽离的独立机检单元：
1. `probe_media_info`：`ffprobe` 探测分辨率、帧率、时长、色彩空间与音轨；
2. `parse_ebur128_summary`：解析 FFmpeg `ebur128=peak=true` Summary 区的综合响度与真峰值；
3. `evaluate_machine_qc_metrics`：确定性评估解码、分辨率、bt709 色彩、LUFS、真峰值与可验证静音；
4. `run_machine_qc`：执行 `-xerror` 空解码 + `ebur128` 响度/真峰值 + `bt709` 色彩核验。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import subprocess
from typing import Any


_EBUR128_I_RE = re.compile(r"\bI:\s*(-?\d+(?:\.\d+)?|-?inf)\s*LUFS", re.IGNORECASE)
_EBUR128_PEAK_RE = re.compile(r"\bPeak:\s*(-?\d+(?:\.\d+)?|-?inf)\s*dBFS", re.IGNORECASE)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def probe_media_info(
    video_path: str | Path,
    *,
    ffprobe_bin: str = "ffprobe",
    subprocess_run: Callable[..., Any] | None = None,
    error_cls: type[Exception] = RuntimeError,
) -> dict[str, Any]:
    """使用 `ffprobe` 探测媒体宽高、帧率、时长、色彩空间与音轨存在性。"""

    vpath = Path(video_path)
    if not vpath.is_file():
        raise error_cls(f"视频文件不存在: {vpath}")

    runner = subprocess_run or subprocess.run
    cmd = [
        ffprobe_bin,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(vpath),
    ]
    proc = runner(cmd, check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30)
    if proc.returncode != 0:
        raise error_cls(f"ffprobe 探测失败 ({vpath}): {proc.stderr.strip()}")

    data = json.loads(proc.stdout or "{}")
    streams = data.get("streams") or []
    fmt = data.get("format") or {}

    vstream = next((s for s in streams if s.get("codec_type") == "video"), None)
    astream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if vstream is None:
        raise error_cls(f"媒体文件不含视频轨: {vpath}")

    width = int(vstream.get("width") or 1920)
    height = int(vstream.get("height") or 1080)

    fps = 30.0
    for fps_key in ("avg_frame_rate", "r_frame_rate"):
        raw_rate = str(vstream.get(fps_key) or "")
        if "/" in raw_rate:
            num_s, den_s = raw_rate.split("/", 1)
            try:
                num_v, den_v = float(num_s), float(den_s)
                if num_v > 0 and den_v > 0:
                    fps = num_v / den_v
                    break
            except ValueError:
                continue

    dur_sec = 0.0
    for cand in (fmt.get("duration"), vstream.get("duration")):
        try:
            if cand is not None and float(cand) > 0:
                dur_sec = float(cand)
                break
        except (TypeError, ValueError):
            continue
    duration_ms = max(1, int(round(dur_sec * 1000.0)))

    return {
        "width": width,
        "height": height,
        "fps": round(fps, 4),
        "duration_ms": duration_ms,
        "has_audio": astream is not None,
        "codec": str(vstream.get("codec_name") or "h264"),
        "color_space": str(vstream.get("color_space") or "unknown"),
        "color_primaries": str(vstream.get("color_primaries") or "unknown"),
        "color_trc": str(vstream.get("color_transfer") or "unknown"),
        "bitrate_kbps": int(round(int(fmt.get("bit_rate") or 0) / 1000.0)) if fmt.get("bit_rate") else 0,
        "file_size_bytes": vpath.stat().st_size,
    }


def parse_ebur128_summary(stderr_text: str) -> tuple[str | None, str | None]:
    """从 FFmpeg `ebur128=peak=true` stderr 输出解析末尾 Summary 区的 `(I_lufs, peak_dbfs)` 字符串。"""

    raw = stderr_text or ""
    summary_idx = raw.rfind("Summary:")
    section = raw[summary_idx:] if summary_idx != -1 else raw
    tp_idx = section.find("True peak:")
    tp_slice = section[tp_idx:] if tp_idx != -1 else section

    i_matches = _EBUR128_I_RE.findall(section)
    p_matches = _EBUR128_PEAK_RE.findall(tp_slice)
    if not i_matches or not p_matches:
        return None, None
    return i_matches[-1].strip().lower(), p_matches[-1].strip().lower()


def evaluate_machine_qc_metrics(
    *,
    info: Mapping[str, Any],
    decode_ok: bool,
    decode_stderr: str = "",
    expected_size: tuple[int, int] | None = None,
    target_lufs: float = -16.0,
    max_true_peak_dbtp: float = -1.0,
    ebur128_returncode: int | None = None,
    ebur128_stderr: str = "",
) -> dict[str, Any]:
    """根据探针、空解码与 ebur128 测量结果评估完整机器质检报告（纯函数，无 IO）。"""

    warnings: list[str] = []
    if not decode_ok:
        warnings.append(f"空解码报错: {(decode_stderr or '').strip()[:200]}")

    if expected_size is not None and (info["width"], info["height"]) != expected_size:
        warnings.append(
            f"输出分辨率 {info['width']}x{info['height']} 与预期 {expected_size[0]}x{expected_size[1]} 不符"
        )
    color_bt709_ok = info.get("color_primaries") == "bt709" and info.get("color_space") == "bt709"
    if not color_bt709_ok:
        warnings.append(
            f"色彩空间非完整 bt709 (primaries={info.get('color_primaries')}, space={info.get('color_space')})"
        )

    measured_lufs: float | None = None
    measured_peak: float | None = None
    audio_lufs_ok = True
    true_peak_ok = True
    is_silence = False
    audio_measurement_failed = False
    audio_qc_status = "no_audio"

    if info.get("has_audio"):
        raw_i, raw_p = parse_ebur128_summary(ebur128_stderr)
        if ebur128_returncode != 0 or raw_i is None or raw_p is None:
            audio_lufs_ok = False
            true_peak_ok = False
            audio_measurement_failed = True
            audio_qc_status = "measurement_failed"
            warnings.append(f"ebur128 音频响度/真峰值测量失败 (exit={ebur128_returncode})，拒绝放行")
        elif raw_p in ("-inf", "inf") or raw_i in ("-inf", "inf"):
            is_silence = True
            measured_lufs = None
            measured_peak = None
            audio_lufs_ok = True
            true_peak_ok = True
            audio_qc_status = "verified_silence"
        else:
            measured_lufs = float(raw_i)
            measured_peak = float(raw_p)
            audio_qc_status = "measured"
            tp_ceiling = float(max_true_peak_dbtp)
            low_lufs = min(float(target_lufs) - 2.0, tp_ceiling - 3.5)
            high_lufs = float(target_lufs) + 2.0
            if not (low_lufs <= measured_lufs <= high_lufs):
                audio_lufs_ok = False
                warnings.append(f"综合响度 {measured_lufs:.1f} LUFS 偏离 {target_lufs:.1f}±2 LUFS 区间")
            if measured_peak > tp_ceiling + 0.05:
                true_peak_ok = False
                warnings.append(f"真峰值 {measured_peak:.2f} dBTP 超过 {tp_ceiling:.1f} dBTP 护栏")

    if not decode_ok or not true_peak_ok or audio_measurement_failed:
        status = "fail"
    elif warnings:
        status = "warn"
    else:
        status = "pass"

    return {
        "status": status,
        "checked_at": _utc_now_iso(),
        "decode_ok": decode_ok,
        "audio_lufs_ok": audio_lufs_ok,
        "true_peak_ok": true_peak_ok,
        "audio_measurement_failed": audio_measurement_failed,
        "audio_qc_status": audio_qc_status,
        "is_silence": is_silence,
        "color_bt709_ok": color_bt709_ok,
        "measured_lufs": measured_lufs,
        "measured_true_peak_dbtp": measured_peak,
        "video_info": dict(info),
        "warnings": warnings,
    }


def run_machine_qc(
    video_path: str | Path,
    *,
    expected_size: tuple[int, int] | None = None,
    target_lufs: float = -16.0,
    max_true_peak_dbtp: float = -1.0,
    ffmpeg_bin: str = "ffmpeg",
    ffprobe_bin: str = "ffprobe",
    media_prober: Callable[..., dict[str, Any]] | None = None,
    subprocess_run: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """执行渲染后全片机器质检：`-xerror` 空解码 + `ebur128` 响度/真峰值 + `bt709` 色彩核验。"""

    vpath = Path(video_path)
    runner = subprocess_run or subprocess.run
    if media_prober is not None:
        info = media_prober(vpath, ffprobe_bin=ffprobe_bin)
    else:
        info = probe_media_info(vpath, ffprobe_bin=ffprobe_bin, subprocess_run=runner)

    # 1. 全片 -xerror 空解码校验
    dec_cmd = [ffmpeg_bin, "-hide_banner", "-v", "error", "-xerror", "-i", str(vpath), "-f", "null", "-"]
    dec_proc = runner(dec_cmd, check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=120)
    decode_ok = dec_proc.returncode == 0

    # 2. ebur128 响度与真峰值测量（显式识别可验证全静音；解析失败或真峰超限严格判 fail，绝不误放行）
    eb_rc: int | None = None
    eb_stderr = ""
    if info["has_audio"]:
        eb_cmd = [
            ffmpeg_bin,
            "-hide_banner",
            "-nostats",
            "-i",
            str(vpath),
            "-vn",
            "-af",
            "ebur128=peak=true",
            "-f",
            "null",
            "-",
        ]
        eb_proc = runner(eb_cmd, check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=120)
        eb_rc = eb_proc.returncode
        eb_stderr = eb_proc.stderr or ""

    return evaluate_machine_qc_metrics(
        info=info,
        decode_ok=decode_ok,
        decode_stderr=dec_proc.stderr or "",
        expected_size=expected_size,
        target_lufs=target_lufs,
        max_true_peak_dbtp=max_true_peak_dbtp,
        ebur128_returncode=eb_rc,
        ebur128_stderr=eb_stderr,
    )


__all__ = [
    "_EBUR128_I_RE",
    "_EBUR128_PEAK_RE",
    "evaluate_machine_qc_metrics",
    "parse_ebur128_summary",
    "probe_media_info",
    "run_machine_qc",
]
