"""媒体毫秒级探针：ffprobe 元数据、Dolby Vision / HLG / PQ 识别、旋转矩阵与稀疏亮度诊断。"""

from __future__ import annotations

import json
import math
import re
import shutil
import statistics
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

HdrKind = Literal["sdr", "dovi", "hlg", "pq"]

_YAVG_RE = re.compile(r"lavfi\.signalstats\.YAVG=([0-9]+(?:\.[0-9]+)?)")


def resolve_media_tool(name: str) -> str:
    """定位 ffmpeg / ffprobe / avconvert 等系统媒体工具。"""

    found = shutil.which(name)
    if found:
        return found
    for prefix in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin"):
        candidate = Path(prefix) / name
        if candidate.is_file():
            return str(candidate)
    raise RuntimeError(f"找不到必需工具 {name}，请先安装并确保其在 PATH 中。")


@dataclass(frozen=True)
class DolbyVisionInfo:
    """Dolby Vision (DOVI) 配置元数据。"""

    dv_profile: int | None
    dv_level: int | None
    bl_signal_compatibility_id: int | None
    rpu_present: bool
    el_present: bool
    bl_present: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "dv_profile": self.dv_profile,
            "dv_level": self.dv_level,
            "bl_signal_compatibility_id": self.bl_signal_compatibility_id,
            "rpu_present": self.rpu_present,
            "el_present": self.el_present,
            "bl_present": self.bl_present,
        }


@dataclass(frozen=True)
class LumaDiagnosis:
    """稀疏采样帧的亮度统计与暗光/过曝判定。"""

    sample_count: int
    median_yavg: float
    min_yavg: float
    black_frame_ratio: float
    is_dark: bool
    is_overexposed: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "sample_count": self.sample_count,
            "median_yavg": round(self.median_yavg, 2),
            "min_yavg": round(self.min_yavg, 2),
            "black_frame_ratio": round(self.black_frame_ratio, 4),
            "is_dark": self.is_dark,
            "is_overexposed": self.is_overexposed,
        }


@dataclass(frozen=True)
class MediaProbeReport:
    """毫秒级媒体探针结构化报告。"""

    path: str
    size_bytes: int
    duration_ms: int
    width: int
    height: int
    fps_num: int
    fps_den: int
    fps: float
    video_codec: str
    pix_fmt: str
    bit_rate: int | None
    color_primaries: str
    color_transfer: str
    color_space: str
    hdr_kind: HdrKind
    dolby_vision: DolbyVisionInfo | None
    has_audio: bool
    audio_codec: str | None
    audio_sample_rate: int | None
    audio_channels: int | None
    video_start_s: float
    audio_start_s: float | None
    rotation: int
    luma: LumaDiagnosis | None = None
    recommended_actions: list[str] = field(default_factory=list)
    nb_frames: int | None = None
    video_duration_ms: int | None = None
    audio_duration_ms: int | None = None

    @property
    def has_video(self) -> bool:
        return self.width > 0 and self.height > 0 and bool(self.video_codec)

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "size_bytes": self.size_bytes,
            "duration_ms": self.duration_ms,
            "width": self.width,
            "height": self.height,
            "fps_num": self.fps_num,
            "fps_den": self.fps_den,
            "fps": round(self.fps, 6),
            "video_codec": self.video_codec,
            "pix_fmt": self.pix_fmt,
            "bit_rate": self.bit_rate,
            "color_primaries": self.color_primaries,
            "color_transfer": self.color_transfer,
            "color_space": self.color_space,
            "hdr_kind": self.hdr_kind,
            "dolby_vision": self.dolby_vision.to_dict() if self.dolby_vision else None,
            "has_audio": self.has_audio,
            "audio_codec": self.audio_codec,
            "audio_sample_rate": self.audio_sample_rate,
            "audio_channels": self.audio_channels,
            "video_start_s": round(self.video_start_s, 6),
            "audio_start_s": round(self.audio_start_s, 6) if self.audio_start_s is not None else None,
            "rotation": self.rotation,
            "luma": self.luma.to_dict() if self.luma else None,
            "recommended_actions": list(self.recommended_actions),
            "nb_frames": self.nb_frames,
            "video_duration_ms": self.video_duration_ms,
            "audio_duration_ms": self.audio_duration_ms,
        }


def _safe_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _safe_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(str(value).strip())
        return parsed if math.isfinite(parsed) else None
    except (TypeError, ValueError):
        return None


def _parse_bool_flag(mapping: dict[str, Any], *keys: str) -> bool:
    for key in keys:
        if key in mapping:
            raw = mapping[key]
            if isinstance(raw, bool):
                return raw
            if isinstance(raw, (int, float)):
                return raw != 0
            if isinstance(raw, str):
                return raw.strip().lower() in {"1", "true", "yes"}
    return False


def _parse_fps(video_stream: dict[str, Any]) -> tuple[int, int, float]:
    for field_name in ("avg_frame_rate", "r_frame_rate"):
        raw = str(video_stream.get(field_name) or "").strip()
        if not raw or raw in {"0/0", "0/1", "N/A"}:
            continue
        if "/" in raw:
            num_s, den_s = raw.split("/", 1)
            num = _safe_int(num_s)
            den = _safe_int(den_s)
            if num and den and num > 0 and den > 0:
                return num, den, num / den
        else:
            val = _safe_float(raw)
            if val and val > 0:
                return round(val * 1000), 1000, val
    return 0, 1, 0.0


def _extract_rotation(video_stream: dict[str, Any]) -> int:
    """读取 displaymatrix side_data 或 tags.rotate 并归一化到 {0, 90, 180, 270}。"""

    raw_rot: float | None = None
    for side in video_stream.get("side_data_list") or []:
        if not isinstance(side, dict):
            continue
        side_type = str(side.get("side_data_type") or "").lower()
        if "display matrix" in side_type or "rotation" in side:
            rot = _safe_float(side.get("rotation"))
            if rot is not None:
                raw_rot = rot
                break
    if raw_rot is None:
        tags = video_stream.get("tags")
        if isinstance(tags, dict):
            raw_rot = _safe_float(tags.get("rotate"))
    if raw_rot is None:
        return 0
    # 归约到最近的 90° 倍数并映射到 [0, 360)
    snapped = int(round(raw_rot / 90.0) * 90) % 360
    return snapped if snapped in {0, 90, 180, 270} else 0


def _normalize_color_tag(raw: Any) -> str:
    val = str(raw or "").strip().lower()
    if not val or val in {"unknown", "unspecified", "reserved"}:
        return "unknown"
    return val


def detect_dolby_vision(video_stream: dict[str, Any]) -> DolbyVisionInfo | None:
    """从视频流 side_data_list 探测 Dolby Vision (DOVI) 配置记录。"""

    for side in video_stream.get("side_data_list") or []:
        if not isinstance(side, dict):
            continue
        side_type = str(side.get("side_data_type") or "").lower()
        if "dovi" in side_type and "configuration" in side_type:
            return DolbyVisionInfo(
                dv_profile=_safe_int(side.get("dv_profile")),
                dv_level=_safe_int(side.get("dv_level")),
                bl_signal_compatibility_id=_safe_int(side.get("dv_bl_signal_compatibility_id")),
                rpu_present=_parse_bool_flag(side, "rpu_present_flag", "rpu_present"),
                el_present=_parse_bool_flag(side, "el_present_flag", "el_present"),
                bl_present=_parse_bool_flag(side, "bl_present_flag", "bl_present"),
            )
    # 兼容 codec_tag_string 显式标记为 dvh1 / dvhe / dvav 的情形
    codec_tag = str(video_stream.get("codec_tag_string") or "").strip().lower()
    if codec_tag.startswith(("dvh", "dvav", "dva1")):
        return DolbyVisionInfo(
            dv_profile=None,
            dv_level=None,
            bl_signal_compatibility_id=None,
            rpu_present=True,
            el_present=False,
            bl_present=True,
        )
    return None


def detect_hdr_kind(
    video_stream: dict[str, Any],
    dovi: DolbyVisionInfo | None,
) -> HdrKind:
    """根据 DOVI side_data 与 color_transfer 判定 HDR 类型。"""

    if dovi is not None:
        return "dovi"
    transfer = _normalize_color_tag(video_stream.get("color_transfer"))
    if transfer == "arib-std-b67":
        return "hlg"
    if transfer == "smpte2084":
        return "pq"
    return "sdr"


def _run_ffprobe_json(path: Path, *, timeout_seconds: int = 30) -> dict[str, Any]:
    ffprobe = resolve_media_tool("ffprobe")
    cmd = [
        ffprobe,
        "-v",
        "error",
        "-show_format",
        "-show_streams",
        "-show_entries",
        "stream_side_data",
        "-of",
        "json",
        str(path),
    ]
    res = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout_seconds,
    )
    if res.returncode != 0:
        detail = (res.stderr or "").strip()
        raise RuntimeError(f"ffprobe 执行失败（exit {res.returncode}）：{detail}")
    try:
        parsed = json.loads(res.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"ffprobe 返回非合法 JSON：{exc}") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError("ffprobe 返回结构异常（非 JSON 对象）")
    return parsed


def measure_sample_luma(
    path: str | Path,
    duration_ms: int,
    *,
    sample_count: int = 5,
    timeout_seconds: int = 30,
) -> LumaDiagnosis:
    """在视频 [10%, 30%, 50%, 70%, 90%] 等时间点抽单帧跑 FFmpeg signalstats 测量 YAVG。"""

    media_path = Path(path)
    ffmpeg = resolve_media_tool("ffmpeg")
    count = max(1, int(sample_count))
    if count == 5:
        ratios = [0.10, 0.30, 0.50, 0.70, 0.90]
    else:
        ratios = [(i + 0.5) / count for i in range(count)]

    dur_s = max(0.0, duration_ms / 1000.0)
    yavg_values: list[float] = []
    for ratio in ratios:
        ts = max(0.0, min(dur_s * ratio, max(0.0, dur_s - 0.05))) if dur_s > 0.1 else 0.0
        cmd = [
            ffmpeg,
            "-hide_banner",
            "-nostdin",
            "-v",
            "error",
            "-ss",
            f"{ts:.3f}",
            "-i",
            str(media_path),
            "-frames:v",
            "1",
            "-vf",
            "scale=320:-2,signalstats,metadata=mode=print:file=-",
            "-an",
            "-f",
            "null",
            "-",
        ]
        res = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout_seconds,
        )
        combined = (res.stdout or "") + "\n" + (res.stderr or "")
        match = _YAVG_RE.search(combined)
        if match:
            yavg_values.append(float(match.group(1)))

    if not yavg_values:
        raise RuntimeError(f"未能从 {media_path} 采样到有效帧亮度（signalstats YAVG）")

    median_y = float(statistics.median(yavg_values))
    min_y = min(yavg_values)
    black_ratio = sum(1 for v in yavg_values if v < 22.0) / len(yavg_values)
    return LumaDiagnosis(
        sample_count=len(yavg_values),
        median_yavg=median_y,
        min_yavg=min_y,
        black_frame_ratio=black_ratio,
        is_dark=median_y < 65.0,
        is_overexposed=median_y > 215.0,
    )


def parse_probe_payload(
    path: str | Path,
    payload: dict[str, Any],
    *,
    size_bytes: int | None = None,
    luma: LumaDiagnosis | None = None,
) -> MediaProbeReport:
    """将 ffprobe JSON 解析为 MediaProbeReport（纯数据函数，便于零二进制单测）。"""

    media_path = Path(path)
    fmt = payload.get("format") if isinstance(payload.get("format"), dict) else {}
    streams = [s for s in (payload.get("streams") or []) if isinstance(s, dict)]

    video_stream = next(
        (
            s
            for s in streams
            if s.get("codec_type") == "video"
            and not (isinstance(s.get("disposition"), dict) and s["disposition"].get("attached_pic") == 1)
        ),
        None,
    )
    audio_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)

    resolved_size = size_bytes
    if resolved_size is None:
        resolved_size = _safe_int(fmt.get("size"))
    if resolved_size is None:
        try:
            resolved_size = media_path.stat().st_size
        except OSError:
            resolved_size = 0

    fmt_dur_s = _safe_float(fmt.get("duration"))
    vid_dur_s = _safe_float(video_stream.get("duration")) if video_stream else None
    aud_dur_s = _safe_float(audio_stream.get("duration")) if audio_stream else None

    dur_candidates = [d for d in (fmt_dur_s, vid_dur_s, aud_dur_s) if d is not None and d >= 0]
    duration_ms = round(dur_candidates[0] * 1000.0) if dur_candidates else 0
    video_duration_ms = round(vid_dur_s * 1000.0) if vid_dur_s is not None and vid_dur_s >= 0 else None
    audio_duration_ms = round(aud_dur_s * 1000.0) if aud_dur_s is not None and aud_dur_s >= 0 else None

    if video_stream is not None:
        raw_w = _safe_int(video_stream.get("width")) or 0
        raw_h = _safe_int(video_stream.get("height")) or 0
        rotation = _extract_rotation(video_stream)
        # 旋转 90/270° 竖拍视频输出展示宽高，防止下游误判横竖屏
        if rotation in {90, 270} and raw_w > 0 and raw_h > 0:
            width, height = raw_h, raw_w
        else:
            width, height = raw_w, raw_h
        fps_num, fps_den, fps = _parse_fps(video_stream)
        video_codec = str(video_stream.get("codec_name") or "")
        pix_fmt = str(video_stream.get("pix_fmt") or "")
        bit_rate = _safe_int(video_stream.get("bit_rate")) or _safe_int(fmt.get("bit_rate"))
        color_primaries = _normalize_color_tag(video_stream.get("color_primaries"))
        color_transfer = _normalize_color_tag(video_stream.get("color_transfer"))
        color_space = _normalize_color_tag(video_stream.get("color_space"))
        dovi = detect_dolby_vision(video_stream)
        hdr_kind = detect_hdr_kind(video_stream, dovi)
        video_start_s = _safe_float(video_stream.get("start_time")) or 0.0
        nb_frames = _safe_int(video_stream.get("nb_frames"))
    else:
        width, height = 0, 0
        fps_num, fps_den, fps = 0, 1, 0.0
        video_codec = ""
        pix_fmt = ""
        bit_rate = _safe_int(fmt.get("bit_rate"))
        color_primaries = "unknown"
        color_transfer = "unknown"
        color_space = "unknown"
        dovi = None
        hdr_kind = "sdr"
        video_start_s = 0.0
        rotation = 0
        nb_frames = None

    has_audio = audio_stream is not None
    audio_codec = str(audio_stream.get("codec_name")) if audio_stream and audio_stream.get("codec_name") else None
    audio_sample_rate = _safe_int(audio_stream.get("sample_rate")) if audio_stream else None
    audio_channels = _safe_int(audio_stream.get("channels")) if audio_stream else None
    audio_start_s = _safe_float(audio_stream.get("start_time")) if audio_stream else None

    recommended_actions: list[str] = []
    if video_stream is not None and hdr_kind != "sdr":
        recommended_actions.append("hdr_to_sdr")
    if luma is not None and luma.is_dark:
        recommended_actions.append("brighten")

    return MediaProbeReport(
        path=str(media_path),
        size_bytes=resolved_size,
        duration_ms=duration_ms,
        width=width,
        height=height,
        fps_num=fps_num,
        fps_den=fps_den,
        fps=fps,
        video_codec=video_codec,
        pix_fmt=pix_fmt,
        bit_rate=bit_rate,
        color_primaries=color_primaries,
        color_transfer=color_transfer,
        color_space=color_space,
        hdr_kind=hdr_kind,
        dolby_vision=dovi,
        has_audio=has_audio,
        audio_codec=audio_codec,
        audio_sample_rate=audio_sample_rate,
        audio_channels=audio_channels,
        video_start_s=video_start_s,
        audio_start_s=audio_start_s,
        rotation=rotation,
        luma=luma,
        recommended_actions=recommended_actions,
        nb_frames=nb_frames,
        video_duration_ms=video_duration_ms,
        audio_duration_ms=audio_duration_ms,
    )


def probe_media(
    path: str | Path,
    *,
    sample_luma: bool = False,
    luma_samples: int = 5,
    timeout_seconds: int = 30,
) -> MediaProbeReport:
    """单次 ffprobe 毫秒级探针；仅当 sample_luma=True 且含视频流时执行稀疏亮度诊断。"""

    media_path = Path(path)
    if not media_path.exists():
        raise FileNotFoundError(f"媒体文件不存在：{media_path}")
    payload = _run_ffprobe_json(media_path, timeout_seconds=timeout_seconds)
    report = parse_probe_payload(media_path, payload)
    if sample_luma and report.has_video:
        luma = measure_sample_luma(
            media_path,
            report.duration_ms,
            sample_count=luma_samples,
            timeout_seconds=timeout_seconds,
        )
        recommended = list(report.recommended_actions)
        if luma.is_dark and "brighten" not in recommended:
            recommended.append("brighten")
        return MediaProbeReport(
            **{
                **report.__dict__,
                "luma": luma,
                "recommended_actions": recommended,
            }
        )
    return report


__all__ = [
    "DolbyVisionInfo",
    "HdrKind",
    "LumaDiagnosis",
    "MediaProbeReport",
    "detect_dolby_vision",
    "detect_hdr_kind",
    "measure_sample_luma",
    "parse_probe_payload",
    "probe_media",
    "resolve_media_tool",
]
