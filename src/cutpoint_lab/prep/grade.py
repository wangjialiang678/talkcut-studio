"""暗光提亮与色彩微调：curves + colorbalance 预设、参数单调性校验与无损原声导出。"""

from __future__ import annotations

import math
import os
import subprocess
from pathlib import Path
from typing import Any, Literal

from ..hw_encoder import pick_video_encoder
from .probe import probe_media, resolve_media_tool

GradePresetName = Literal["neutral", "bright-documentary", "warm-studio", "custom"]

DEFAULT_BRIGHT_CURVE: tuple[tuple[float, float], ...] = (
    (0.0, 0.0),
    (0.05, 0.02),
    (0.10, 0.15),
    (0.20, 0.40),
    (0.30, 0.58),
    (0.50, 0.75),
    (0.70, 0.86),
    (0.90, 0.95),
    (1.0, 1.0),
)

DEFAULT_BRIGHT_BALANCE: dict[str, float] = {
    "rs": 0.015,
    "bs": -0.02,
    "rm": 0.015,
    "bm": -0.02,
    "rh": 0.01,
    "bh": -0.03,
}

WARM_STUDIO_CURVE: tuple[tuple[float, float], ...] = (
    (0.0, 0.0),
    (0.08, 0.05),
    (0.25, 0.34),
    (0.50, 0.62),
    (0.75, 0.83),
    (1.0, 1.0),
)

WARM_STUDIO_BALANCE: dict[str, float] = {
    "rs": 0.025,
    "gs": 0.005,
    "bs": -0.03,
    "rm": 0.02,
    "bm": -0.025,
    "rh": 0.015,
    "bh": -0.02,
}

_ALLOWED_BALANCE_KEYS: frozenset[str] = frozenset(
    {"rs", "gs", "bs", "rm", "gm", "bm", "rh", "gh", "bh"}
)
_BALANCE_LIMIT = 0.15


def validate_curve(curve: list[tuple[float, float]] | tuple[tuple[float, float], ...]) -> list[tuple[float, float]]:
    """严格校验曲线控制点：2–16 点、起点 (0,0)、终点 (1,1)、x 严格递增、y 单调非递减。"""

    if not isinstance(curve, (list, tuple)):
        raise ValueError("curve 必须为控制点列表 [(x, y), ...]")
    if not (2 <= len(curve) <= 16):
        raise ValueError(f"curve 控制点数量须在 2–16 之间，当前为 {len(curve)}")

    points: list[tuple[float, float]] = []
    for idx, pt in enumerate(curve):
        if not isinstance(pt, (list, tuple)) or len(pt) != 2:
            raise ValueError(f"curve[{idx}] 必须为二元组 (x, y)")
        x_raw, y_raw = pt
        if isinstance(x_raw, bool) or isinstance(y_raw, bool):
            raise ValueError(f"curve[{idx}] 坐标不能为布尔值")
        try:
            x = float(x_raw)
            y = float(y_raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"curve[{idx}] 坐标必须为数值") from exc
        if not (math.isfinite(x) and math.isfinite(y)):
            raise ValueError(f"curve[{idx}] 坐标必须为有限数值")
        if not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0):
            raise ValueError(f"curve[{idx}] 坐标须在 [0.0, 1.0] 内，当前为 ({x}, {y})")
        points.append((x, y))

    if abs(points[0][0] - 0.0) > 1e-6 or abs(points[0][1] - 0.0) > 1e-6:
        raise ValueError(f"curve 起点必须为 (0, 0)，当前为 {points[0]}")
    if abs(points[-1][0] - 1.0) > 1e-6 or abs(points[-1][1] - 1.0) > 1e-6:
        raise ValueError(f"curve 终点必须为 (1, 1)，当前为 {points[-1]}")

    for idx in range(1, len(points)):
        prev_x, prev_y = points[idx - 1]
        cur_x, cur_y = points[idx]
        if cur_x <= prev_x:
            raise ValueError(f"curve x 坐标必须严格单调递增：index {idx - 1} ({prev_x}) >= index {idx} ({cur_x})")
        if cur_y < prev_y:
            raise ValueError(f"curve y 坐标必须单调非递减：index {idx - 1} ({prev_y}) > index {idx} ({cur_y})")
    return points


def validate_balance(balance: dict[str, float]) -> dict[str, float]:
    """校验 colorbalance 参数仅限 rs/gs/bs/rm/gm/bm/rh/gh/bh 且范围在 [-0.15, 0.15]。"""

    if not isinstance(balance, dict):
        raise ValueError("balance 必须为字典")
    cleaned: dict[str, float] = {}
    for key, raw in balance.items():
        if key not in _ALLOWED_BALANCE_KEYS:
            raise ValueError(f"非法的 colorbalance 字段 {key!r}，允许字段：{sorted(_ALLOWED_BALANCE_KEYS)}")
        if isinstance(raw, bool):
            raise ValueError(f"colorbalance.{key} 不能为布尔值")
        try:
            val = float(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"colorbalance.{key} 必须为数值") from exc
        if not math.isfinite(val) or not (-_BALANCE_LIMIT <= val <= _BALANCE_LIMIT):
            raise ValueError(
                f"colorbalance.{key}={val} 越界，允许范围 [{-_BALANCE_LIMIT}, {_BALANCE_LIMIT}]"
            )
        cleaned[key] = val
    return cleaned


def _format_num(value: float) -> str:
    return f"{value:.4f}".rstrip("0").rstrip(".") or "0"


def build_grade_filter(
    preset: GradePresetName = "bright-documentary",
    *,
    curve: list[tuple[float, float]] | None = None,
    balance: dict[str, float] | None = None,
) -> str:
    """生成 FFmpeg curves + colorbalance 提亮滤镜字符串。"""

    if preset == "bright-documentary":
        base_curve: list[tuple[float, float]] | tuple[tuple[float, float], ...] = DEFAULT_BRIGHT_CURVE
        base_balance: dict[str, float] = dict(DEFAULT_BRIGHT_BALANCE)
    elif preset == "warm-studio":
        base_curve = WARM_STUDIO_CURVE
        base_balance = dict(WARM_STUDIO_BALANCE)
    elif preset == "neutral":
        base_curve = ((0.0, 0.0), (1.0, 1.0))
        base_balance = {}
    elif preset == "custom":
        base_curve = ((0.0, 0.0), (1.0, 1.0))
        base_balance = {}
    else:
        raise ValueError(f"未知提亮预设：{preset!r}")

    final_curve = validate_curve(curve if curve is not None else base_curve)
    final_balance = validate_balance(balance if balance is not None else base_balance)

    curve_points = " ".join(f"{_format_num(x)}/{_format_num(y)}" for x, y in final_curve)
    parts = [f"curves=master='{curve_points}'"]
    if final_balance:
        bal_items = [f"{k}={_format_num(v)}" for k, v in final_balance.items()]
        bal_items.append("pl=1")
        parts.append("colorbalance=" + ":".join(bal_items))
    return ",".join(parts)


def apply_grade(
    source: str | Path,
    output: str | Path,
    *,
    preset: GradePresetName = "bright-documentary",
    curve: list[tuple[float, float]] | None = None,
    balance: dict[str, float] | None = None,
    preview_seconds: float | None = None,
    preview_start_s: float = 0.0,
    encoder: str = "auto",
    timeout_seconds: int = 3600,
) -> dict[str, Any]:
    """对 SDR 视频施加提亮曲线并保持原音频流 -c:a copy 无损透传。"""

    src_path = Path(source)
    out_path = Path(output)
    probe = probe_media(src_path)

    if not probe.has_video:
        raise ValueError(f"纯音频文件不支持画面提亮：{src_path}")
    if probe.hdr_kind != "sdr":
        raise ValueError(f"HDR 素材（{probe.hdr_kind}）须先转 SDR bt709 再执行提亮")

    if preview_seconds is not None and preview_seconds <= 0:
        raise ValueError("preview_seconds 必须大于 0")
    if preview_start_s < 0:
        raise ValueError("preview_start_s 不能为负数")

    vf = build_grade_filter(preset, curve=curve, balance=balance)
    ffmpeg = resolve_media_tool("ffmpeg")
    selected_encoder = pick_video_encoder(ffmpeg, override=None if encoder == "auto" else encoder)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    suffix = out_path.suffix or ".mp4"
    part_path = out_path.with_name(f".{out_path.stem}.part{suffix}")

    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-y"]
    if preview_seconds is not None and preview_start_s > 0:
        cmd.extend(["-ss", f"{preview_start_s:.3f}"])
    cmd.extend(["-i", str(src_path)])
    if preview_seconds is not None:
        cmd.extend(["-t", f"{preview_seconds:.3f}"])

    cmd.extend(
        [
            "-vf",
            vf,
            "-pix_fmt",
            "yuv420p",
            "-color_primaries",
            "bt709",
            "-color_trc",
            "bt709",
            "-colorspace",
            "bt709",
            "-c:v",
            selected_encoder,
        ]
    )
    if selected_encoder == "libx264":
        cmd.extend(["-preset", "fast", "-crf", "18"])
    elif selected_encoder == "h264_videotoolbox":
        cmd.extend(["-q:v", "65"])

    if probe.has_audio:
        cmd.extend(["-c:a", "copy"])
    else:
        cmd.append("-an")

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
            raise RuntimeError(f"视频提亮失败（exit {proc.returncode}）：{tail}")
        os.replace(part_path, out_path)
    finally:
        if part_path.exists():
            try:
                part_path.unlink()
            except OSError:
                pass

    return {
        "source_path": str(src_path),
        "output_path": str(out_path),
        "preset": preset,
        "filter": vf,
        "encoder": selected_encoder,
        "preview_seconds": preview_seconds,
        "size_bytes": out_path.stat().st_size,
    }


__all__ = [
    "DEFAULT_BRIGHT_BALANCE",
    "DEFAULT_BRIGHT_CURVE",
    "GradePresetName",
    "WARM_STUDIO_BALANCE",
    "WARM_STUDIO_CURVE",
    "apply_grade",
    "build_grade_filter",
    "validate_balance",
    "validate_curve",
]
