"""多机位色彩一致性分析与保守肤色安全滤镜生成（Layer 1 纯 stdlib + FFmpeg）。

支持三种模式：
- `off`：零额外开销，不注入任何色彩滤镜；
- `lut`：为指定机位加载技术还原 `.cube` 3D LUT（带 SHA-256 缓存指纹）；
- `match`：先应用技术 LUT（如已配置），再基于 FFmpeg `signalstats` 采样参考机位与目标机位，
  以严格钳位的保守 `eq` + `colorbalance` 增量对齐亮度、对比度与冷暖偏移，防止过度校正破坏肤色。
"""

from __future__ import annotations

import re
import statistics
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..contracts import compute_stage_fingerprint, file_sha256
from ..prep.probe import probe_media, resolve_media_tool

_VALID_COLOR_MODES: frozenset[str] = frozenset({"off", "lut", "match"})

_STAT_PATTERNS: dict[str, re.Pattern[str]] = {
    "yavg": re.compile(r"lavfi\.signalstats\.YAVG=([0-9]+(?:\.[0-9]+)?)"),
    "ymin": re.compile(r"lavfi\.signalstats\.YMIN=([0-9]+(?:\.[0-9]+)?)"),
    "ymax": re.compile(r"lavfi\.signalstats\.YMAX=([0-9]+(?:\.[0-9]+)?)"),
    "uavg": re.compile(r"lavfi\.signalstats\.UAVG=([0-9]+(?:\.[0-9]+)?)"),
    "vavg": re.compile(r"lavfi\.signalstats\.VAVG=([0-9]+(?:\.[0-9]+)?)"),
    "satavg": re.compile(r"lavfi\.signalstats\.SATAVG=([0-9]+(?:\.[0-9]+)?)"),
}

# 肤色安全硬钳位边界（防过度校正导致皮肤发绿/死白/死黑）
_BRIGHTNESS_MIN = -0.12
_BRIGHTNESS_MAX = 0.12
_CONTRAST_MIN = 0.88
_CONTRAST_MAX = 1.15
_BALANCE_MIN = -0.08
_BALANCE_MAX = 0.08

# 剔除黑场与严重过曝帧的 YAVG 阈值
_MIN_VALID_YAVG = 12.0
_MAX_VALID_YAVG = 242.0


@dataclass
class ColorMatchConfig:
    """多机位色彩匹配配置。"""

    mode: str = "off"
    reference_camera_id: str | None = None
    camera_luts: dict[str, str] = field(default_factory=dict)
    roi: tuple[int, int, int, int] | None = None

    def __post_init__(self) -> None:
        self.mode = str(self.mode or "off").strip().lower()
        if self.mode not in _VALID_COLOR_MODES:
            allowed = ", ".join(sorted(_VALID_COLOR_MODES))
            raise ValueError(f"不支持的色彩匹配模式 {self.mode!r}，可选范围：[{allowed}]")
        if self.camera_luts is None:
            self.camera_luts = {}
        else:
            self.camera_luts = {str(k): str(v) for k, v in self.camera_luts.items()}
        if self.roi is not None:
            if len(self.roi) != 4:
                raise ValueError("roi 必须为 4 元组 (x, y, w, h)")
            rx, ry, rw, rh = (int(v) for v in self.roi)
            if rx < 0 or ry < 0 or rw < 2 or rh < 2:
                raise ValueError(f"roi 坐标须非负且宽高 >= 2，当前为 {self.roi}")
            self.roi = (rx, ry, rw, rh)


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(value)))


def _escape_ffmpeg_filter_path(path: Path) -> str:
    """将文件路径安全转义用于 FFmpeg `lut3d=file='...'` 滤镜参数。"""

    posix = path.resolve().as_posix()
    # FFmpeg 单引号内需转义反斜杠与单引号，冒号在 Windows/部分解析器下也需防误解析
    escaped = posix.replace("\\", "\\\\").replace("'", "\\'").replace(":", "\\:")
    return escaped


def _resolve_sample_timestamps(
    sample_times_s: Sequence[float],
    duration_s: float,
) -> list[float]:
    """根据素材实际时长自适应调整最多 3 个采样时间点，避免短片越界。"""

    requested = [max(0.0, float(t)) for t in list(sample_times_s)[:3]]
    if not requested:
        requested = [1.0, 5.0, 10.0]

    if duration_s <= 0.15:
        return [0.0]

    max_ts = max(0.0, duration_s - 0.08)
    # 若所有采样点都在素材时长范围内，直接使用；否则按比例分布到有效区间
    if all(ts <= max_ts for ts in requested):
        return requested

    count = min(3, len(requested))
    if count == 1:
        return [round(min(requested[0], max_ts), 3)]
    ratios = [0.2, 0.5, 0.8][:count]
    resolved: list[float] = []
    for ratio in ratios:
        ts = round(min(max_ts, max(0.0, duration_s * ratio)), 3)
        if not resolved or abs(ts - resolved[-1]) >= 0.02:
            resolved.append(ts)
    return resolved or [0.0]


def _build_roi_crop_filter(
    roi: tuple[int, int, int, int] | None,
    width: int,
    height: int,
) -> str:
    """将 `(x, y, w, h)` 规范化并钳位至画面尺寸内，生成 FFmpeg `crop=w:h:x:y`。"""

    if roi is None:
        return ""
    rx, ry, rw, rh = roi
    if width > 0 and height > 0:
        rx = max(0, min(rx, max(0, width - 2)))
        ry = max(0, min(ry, max(0, height - 2)))
        rw = max(2, min(rw, width - rx))
        rh = max(2, min(rh, height - ry))
    return f"crop={rw}:{rh}:{rx}:{ry}"


def _parse_signalstats_output(output: str) -> dict[str, float] | None:
    """解析单帧 FFmpeg `signalstats` + `metadata=mode=print` 文本输出。"""

    parsed: dict[str, float] = {}
    for key, pattern in _STAT_PATTERNS.items():
        match = pattern.search(output)
        if match:
            parsed[key] = float(match.group(1))
    if "yavg" not in parsed:
        return None
    return parsed


def measure_camera_signalstats(
    media_path: str | Path,
    *,
    sample_times_s: Sequence[float] = (1.0, 5.0, 10.0),
    roi: tuple[int, int, int, int] | None = None,
    prefilter: str = "",
    timeout_seconds: int = 60,
) -> dict[str, Any]:
    """抽样最多 3 帧运行 FFmpeg `signalstats`，过滤黑场与过曝帧后返回各指标中位数。"""

    path = Path(media_path)
    if not path.is_file():
        raise FileNotFoundError(f"待测色彩机位文件不存在：{path}")

    report = probe_media(path, timeout_seconds=min(30, max(5, int(timeout_seconds))))
    duration_s = max(0.0, report.duration_ms / 1000.0)
    timestamps = _resolve_sample_timestamps(sample_times_s, duration_s)
    crop_vf = _build_roi_crop_filter(roi, report.width, report.height)

    vf_parts: list[str] = []
    if prefilter.strip():
        vf_parts.append(prefilter.strip())
    if crop_vf:
        vf_parts.append(crop_vf)
        vf_parts.append("scale=iw:ih:out_range=full")
    else:
        vf_parts.append("scale=320:-2:out_range=full")
    # 强制降为 8-bit yuv420p 再进入 signalstats，避免 10-bit HEVC (yuv420p10le) 输出 0-1023 标尺被 242 阈值误杀
    vf_parts.extend(["format=yuv420p", "signalstats", "metadata=mode=print:file=-"])
    vf_expr = ",".join(vf_parts)

    ffmpeg = resolve_media_tool("ffmpeg")
    valid_frames: list[dict[str, float]] = []

    for ts in timestamps:
        cmd = [
            ffmpeg,
            "-hide_banner",
            "-nostdin",
            "-v",
            "error",
            "-ss",
            f"{ts:.3f}",
            "-i",
            str(path),
            "-map",
            "0:v:0",
            "-frames:v",
            "1",
            "-vf",
            vf_expr,
            "-an",
            "-f",
            "null",
            "-",
        ]
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout_seconds,
        )
        if proc.returncode != 0:
            continue
        combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
        stats = _parse_signalstats_output(combined)
        if stats is None:
            continue
        # 剔除纯黑帧（YAVG < 12）与严重过曝帧（YAVG > 242）
        yavg = stats["yavg"]
        if yavg < _MIN_VALID_YAVG or yavg > _MAX_VALID_YAVG:
            continue
        valid_frames.append(stats)

    if not valid_frames:
        return {
            "yavg": None,
            "ymin": None,
            "ymax": None,
            "uavg": None,
            "vavg": None,
            "satavg": None,
            "valid_samples": 0,
        }

    result: dict[str, Any] = {"valid_samples": len(valid_frames)}
    for key in ("yavg", "ymin", "ymax", "uavg", "vavg", "satavg"):
        vals = [frame[key] for frame in valid_frames if key in frame]
        result[key] = round(float(statistics.median(vals)), 3) if vals else None
    return result


def _validate_and_hash_lut(lut_path_raw: str | Path) -> tuple[Path, str, str]:
    """校验 `.cube` LUT 文件可读，返回 `(解析路径, sha256, lut3d 滤镜串)`。"""

    lut_path = Path(lut_path_raw)
    if not lut_path.is_file():
        raise FileNotFoundError(f"指定的 .cube LUT 文件不存在：{lut_path}")
    if lut_path.stat().st_size <= 0:
        raise ValueError(f"指定的 .cube LUT 文件为空：{lut_path}")
    lut_sha = file_sha256(lut_path)
    escaped = _escape_ffmpeg_filter_path(lut_path)
    return lut_path.resolve(), lut_sha, f"lut3d=file='{escaped}'"


def _compute_conservative_match_params(
    ref_stats: Mapping[str, Any],
    cam_stats: Mapping[str, Any],
) -> dict[str, float]:
    """基于参考机位与目标机位中位统计，计算带肤色安全硬钳位的保守调色参数。"""

    ref_y = float(ref_stats["yavg"])
    cam_y = float(cam_stats["yavg"])
    brightness = _clamp((ref_y - cam_y) / 255.0 * 0.75, _BRIGHTNESS_MIN, _BRIGHTNESS_MAX)

    ref_ymin = float(ref_stats.get("ymin") if ref_stats.get("ymin") is not None else 16.0)
    ref_ymax = float(ref_stats.get("ymax") if ref_stats.get("ymax") is not None else 235.0)
    cam_ymin = float(cam_stats.get("ymin") if cam_stats.get("ymin") is not None else 16.0)
    cam_ymax = float(cam_stats.get("ymax") if cam_stats.get("ymax") is not None else 235.0)

    ref_span = max(24.0, ref_ymax - ref_ymin)
    cam_span = max(24.0, cam_ymax - cam_ymin)
    raw_contrast = 1.0 + 0.35 * ((ref_span / cam_span) - 1.0)
    contrast = _clamp(raw_contrast, _CONTRAST_MIN, _CONTRAST_MAX)

    # YUV 中 V 为红差、U 为蓝差，按保守比例映射到 colorbalance 的 rs/bs
    ref_v = float(ref_stats.get("vavg") if ref_stats.get("vavg") is not None else 128.0)
    cam_v = float(cam_stats.get("vavg") if cam_stats.get("vavg") is not None else 128.0)
    ref_u = float(ref_stats.get("uavg") if ref_stats.get("uavg") is not None else 128.0)
    cam_u = float(cam_stats.get("uavg") if cam_stats.get("uavg") is not None else 128.0)

    rs = _clamp((ref_v - cam_v) / 128.0 * 0.6, _BALANCE_MIN, _BALANCE_MAX)
    bs = _clamp((ref_u - cam_u) / 128.0 * 0.6, _BALANCE_MIN, _BALANCE_MAX)

    return {
        "brightness": round(brightness, 4),
        "contrast": round(contrast, 4),
        "rs": round(rs, 4),
        "bs": round(bs, 4),
    }


def _make_entry(
    *,
    camera_id: str,
    mode: str,
    status: str,
    vf: str,
    lut_sha256: str | None,
    params: dict[str, Any],
) -> dict[str, Any]:
    fp = compute_stage_fingerprint(
        {
            "camera_id": camera_id,
            "mode": mode,
            "status": status,
            "vf": vf,
            "lut_sha256": lut_sha256,
            "params": params,
        },
        stage_name="multicam_color",
        algo_version="1",
    )
    return {
        "camera_id": camera_id,
        "mode": mode,
        "status": status,
        "vf": vf,
        "lut_sha256": lut_sha256,
        "params": params,
        "fingerprint": fp,
    }


def build_camera_color_filters(
    sync_manifest: Mapping[str, Any],
    config: ColorMatchConfig | None = None,
) -> dict[str, Any]:
    """为 `sync_manifest` 中的每个机位生成色彩滤镜描述与确定性缓存指纹（并附带 `warnings` 列表）。"""

    cfg = config or ColorMatchConfig()
    angles = list(sync_manifest.get("angles") or [])
    result: dict[str, Any] = {}
    color_warnings: list[str] = []

    if not angles:
        result["warnings"] = color_warnings
        return result

    if cfg.mode == "off":
        for angle in angles:
            cam_id = str(angle["camera_id"])
            result[cam_id] = _make_entry(
                camera_id=cam_id,
                mode="off",
                status="skipped",
                vf="",
                lut_sha256=None,
                params={},
            )
        result["warnings"] = color_warnings
        return result

    # 预先校验并哈希所有已配置 LUT（lut 与 match 模式共享）
    lut_info: dict[str, tuple[Path, str, str]] = {}
    angle_ids = {str(angle["camera_id"]) for angle in angles}
    for cam_id, raw_lut in cfg.camera_luts.items():
        if cam_id in angle_ids and raw_lut:
            lut_info[cam_id] = _validate_and_hash_lut(raw_lut)

    if cfg.mode == "lut":
        for angle in angles:
            cam_id = str(angle["camera_id"])
            if cam_id in lut_info:
                lut_path, lut_sha, lut_vf = lut_info[cam_id]
                result[cam_id] = _make_entry(
                    camera_id=cam_id,
                    mode="lut",
                    status="applied",
                    vf=lut_vf,
                    lut_sha256=lut_sha,
                    params={"lut_path": lut_path.as_posix()},
                )
            else:
                result[cam_id] = _make_entry(
                    camera_id=cam_id,
                    mode="lut",
                    status="skipped",
                    vf="",
                    lut_sha256=None,
                    params={},
                )
        result["warnings"] = color_warnings
        return result

    # mode == "match"：先应用技术 LUT 再对参考机位与其他机位做保守肤色安全对齐
    ref_cam_id = (
        cfg.reference_camera_id
        if cfg.reference_camera_id and cfg.reference_camera_id in angle_ids
        else str(angles[0]["camera_id"])
    )

    stats_by_cam: dict[str, dict[str, Any]] = {}
    for angle in angles:
        cam_id = str(angle["camera_id"])
        clips = list(angle.get("clips") or [])
        if not clips:
            stats_by_cam[cam_id] = {"valid_samples": 0}
            continue
        clip_path = str(clips[0]["path"])
        prefilter = lut_info[cam_id][2] if cam_id in lut_info else ""
        stats_by_cam[cam_id] = measure_camera_signalstats(
            clip_path,
            roi=cfg.roi,
            prefilter=prefilter,
        )

    ref_stats = stats_by_cam.get(ref_cam_id) or {"valid_samples": 0}
    ref_valid = int(ref_stats.get("valid_samples") or 0) > 0
    if not ref_valid:
        color_warnings.append(
            f"色彩匹配降级（insufficient_reference）：参考机位 {ref_cam_id} 有效采样帧为 0"
            "（可能为纯黑帧、严重过曝或视频流解码失败），已跳过全机位自动色彩匹配；"
            "请检查原片或通过 --ref-cam / --color-roi 指定有效参考画面"
        )

    for angle in angles:
        cam_id = str(angle["camera_id"])
        cam_stats = stats_by_cam.get(cam_id) or {"valid_samples": 0}
        cam_valid = int(cam_stats.get("valid_samples") or 0) > 0
        lut_entry = lut_info.get(cam_id)
        lut_sha = lut_entry[1] if lut_entry else None
        lut_vf = lut_entry[2] if lut_entry else ""

        if cam_id == ref_cam_id:
            if not ref_valid:
                result[cam_id] = _make_entry(
                    camera_id=cam_id,
                    mode="match",
                    status="insufficient_reference",
                    vf="",
                    lut_sha256=lut_sha,
                    params={
                        "reference_camera_id": ref_cam_id,
                        "is_reference": True,
                        "camera_stats": cam_stats,
                    },
                )
            elif lut_vf:
                result[cam_id] = _make_entry(
                    camera_id=cam_id,
                    mode="match",
                    status="applied",
                    vf=lut_vf,
                    lut_sha256=lut_sha,
                    params={
                        "reference_camera_id": ref_cam_id,
                        "is_reference": True,
                        "lut_path": lut_entry[0].as_posix() if lut_entry else None,
                        "camera_stats": cam_stats,
                    },
                )
            else:
                result[cam_id] = _make_entry(
                    camera_id=cam_id,
                    mode="match",
                    status="skipped",
                    vf="",
                    lut_sha256=None,
                    params={
                        "reference_camera_id": ref_cam_id,
                        "is_reference": True,
                        "camera_stats": cam_stats,
                    },
                )
            continue

        if not ref_valid or not cam_valid:
            if not cam_valid:
                color_warnings.append(
                    f"色彩匹配降级（insufficient_reference）：机位 {cam_id} 有效采样帧为 0"
                    "（可能为纯黑帧、严重过曝或视频流解码失败），已跳过该机位自动色彩匹配；"
                    "请检查素材或调整 --color-roi"
                )
            result[cam_id] = _make_entry(
                camera_id=cam_id,
                mode="match",
                status="insufficient_reference",
                vf="",
                lut_sha256=lut_sha,
                params={
                    "reference_camera_id": ref_cam_id,
                    "ref_stats": ref_stats,
                    "camera_stats": cam_stats,
                },
            )
            continue

        deltas = _compute_conservative_match_params(ref_stats, cam_stats)
        vf_parts: list[str] = []
        if lut_vf:
            vf_parts.append(lut_vf)

        brightness = deltas["brightness"]
        contrast = deltas["contrast"]
        rs = deltas["rs"]
        bs = deltas["bs"]

        if abs(brightness) >= 0.005 or abs(contrast - 1.0) >= 0.005:
            vf_parts.append(f"eq=brightness={brightness:.4f}:contrast={contrast:.4f}")
        if abs(rs) >= 0.004 or abs(bs) >= 0.004:
            vf_parts.append(f"colorbalance=rs={rs:.4f}:bs={bs:.4f}")

        vf = ",".join(vf_parts)
        status = "applied" if vf else "skipped"
        params: dict[str, Any] = {
            "reference_camera_id": ref_cam_id,
            **deltas,
            "ref_stats": ref_stats,
            "camera_stats": cam_stats,
        }
        if lut_entry:
            params["lut_path"] = lut_entry[0].as_posix()

        result[cam_id] = _make_entry(
            camera_id=cam_id,
            mode="match",
            status=status,
            vf=vf,
            lut_sha256=lut_sha,
            params=params,
        )

    result["warnings"] = color_warnings
    return result


__all__ = [
    "ColorMatchConfig",
    "build_camera_color_filters",
    "measure_camera_signalstats",
]
