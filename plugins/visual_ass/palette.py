from __future__ import annotations

import colorsys
import json
import math
import re
import shutil
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any


# 内置 4 套兜底高亮主题（Priority 4，对齐 03-polish-motion-sfx-cover.md §1.3.1）
BUILTIN_THEMES: dict[str, dict[str, str]] = {
    "dark_gold": {
        "primary": "#D4AF37",
        "accent": "#E7C86F",
        "subtitle_highlight": "#F5C542",
        "progress_bar_active": "#E7C86F",
        "progress_bar_track": "rgba(255,255,255,0.22)",
        "text_primary": "#FFFFFF",
        "text_secondary": "#D6DCE5",
        "background": "#0E0D0C",
        "bg_gradient_top": "#0E0D0C",
        "bg_gradient_bottom": "#1C1A18",
    },
    "tech_indigo": {
        "primary": "#38BDF8",
        "accent": "#59E0FF",
        "subtitle_highlight": "#59E0FF",
        "progress_bar_active": "#59E0FF",
        "progress_bar_track": "rgba(255,255,255,0.22)",
        "text_primary": "#FFFFFF",
        "text_secondary": "#CBD5E1",
        "background": "#0B0F1A",
        "bg_gradient_top": "#0B0F1A",
        "bg_gradient_bottom": "#151D30",
    },
    "warm_amber": {
        "primary": "#F59E0B",
        "accent": "#FFC23D",
        "subtitle_highlight": "#FFC23D",
        "progress_bar_active": "#FFC23D",
        "progress_bar_track": "rgba(255,255,255,0.22)",
        "text_primary": "#FFFFFF",
        "text_secondary": "#E5DDD3",
        "background": "#120F0B",
        "bg_gradient_top": "#120F0B",
        "bg_gradient_bottom": "#211B13",
    },
    "editorial_coral": {
        "primary": "#FB7185",
        "accent": "#FF7A45",
        "subtitle_highlight": "#FF9466",
        "progress_bar_active": "#FF7A45",
        "progress_bar_track": "rgba(255,255,255,0.22)",
        "text_primary": "#FFFFFF",
        "text_secondary": "#E2D9D5",
        "background": "#120E10",
        "bg_gradient_top": "#120E10",
        "bg_gradient_bottom": "#22181C",
    },
}

_RGBA_RE = re.compile(
    r"^rgba?\(\s*([0-9.]+)\s*,\s*([0-9.]+)\s*,\s*([0-9.]+)(?:\s*,\s*([0-9.]+))?\s*\)$",
    re.IGNORECASE,
)


def parse_rgba_color(color: str | Sequence[int], default_alpha: int = 255) -> tuple[int, int, int, int]:
    """将 #RGB / #RRGGBB / #RRGGBBAA / rgba(...) / tuple 规范解析为 0..255 的 (R, G, B, A)。"""

    if isinstance(color, (list, tuple)):
        if len(color) == 3:
            r, g, b = (max(0, min(255, int(c))) for c in color)
            return r, g, b, max(0, min(255, int(default_alpha)))
        if len(color) == 4:
            r, g, b, a = (max(0, min(255, int(c))) for c in color)
            return r, g, b, a
        raise ValueError(f"颜色元组长度必须为 3 或 4，实际为 {len(color)}")

    raw = str(color).strip()
    if raw.startswith("#"):
        body = raw[1:]
        if len(body) == 3:
            r, g, b = (int(ch * 2, 16) for ch in body)
            return r, g, b, max(0, min(255, int(default_alpha)))
        if len(body) == 6:
            return (
                int(body[0:2], 16),
                int(body[2:4], 16),
                int(body[4:6], 16),
                max(0, min(255, int(default_alpha))),
            )
        if len(body) == 8:
            return (
                int(body[0:2], 16),
                int(body[2:4], 16),
                int(body[4:6], 16),
                int(body[6:8], 16),
            )
        raise ValueError(f"非法十六进制颜色值: {color!r}")

    m = _RGBA_RE.match(raw)
    if m:
        r = max(0, min(255, int(round(float(m.group(1))))))
        g = max(0, min(255, int(round(float(m.group(2))))))
        b = max(0, min(255, int(round(float(m.group(3))))))
        if m.group(4) is None:
            a = max(0, min(255, int(default_alpha)))
        else:
            alpha_val = float(m.group(4))
            a = int(round(alpha_val * 255)) if alpha_val <= 1.0 else int(round(alpha_val))
            a = max(0, min(255, a))
        return r, g, b, a

    raise ValueError(f"无法解析颜色值: {color!r}")


def parse_hex_color(color: str | Sequence[int]) -> tuple[int, int, int]:
    """解析任意支持格式的颜色并返回 (R, G, B)。"""

    r, g, b, _ = parse_rgba_color(color)
    return r, g, b


def rgb_to_hex(rgb: Sequence[int]) -> str:
    """将 (R, G, B) 转换为大写 #RRGGBB 字符串。"""

    r, g, b = (max(0, min(255, int(round(c)))) for c in rgb[:3])
    return f"#{r:02X}{g:02X}{b:02X}"


def _srgb_channel_to_linear(channel_8bit: int) -> float:
    c = max(0.0, min(1.0, channel_8bit / 255.0))
    if c <= 0.04045:
        return c / 12.92
    return ((c + 0.055) / 1.055) ** 2.4


def relative_luminance(rgb: Sequence[int]) -> float:
    """按 WCAG 2.1 标准计算 sRGB 相对亮度 L ∈ [0, 1]。"""

    r_lin = _srgb_channel_to_linear(int(rgb[0]))
    g_lin = _srgb_channel_to_linear(int(rgb[1]))
    b_lin = _srgb_channel_to_linear(int(rgb[2]))
    return 0.2126 * r_lin + 0.7152 * g_lin + 0.0722 * b_lin


def contrast_ratio(rgb1: Sequence[int], rgb2: Sequence[int]) -> float:
    """按 WCAG 2.1 标准计算两色对比度 CR ∈ [1.0, 21.0]。"""

    l1 = relative_luminance(rgb1)
    l2 = relative_luminance(rgb2)
    hi = max(l1, l2)
    lo = min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def circular_hue_distance(h1: float, h2: float) -> float:
    """计算 [0, 1) 色相环上的最短环形距离 ∈ [0.0, 0.5]。"""

    diff = abs((h1 % 1.0) - (h2 % 1.0))
    return min(diff, 1.0 - diff)


def is_skin_tone_hsv(h: float, s: float, v: float) -> bool:
    """判断 HSV 颜色是否落入亚洲/通用肤色锥区（用于降权防肤色误采）。"""

    h_mod = h % 1.0
    return (0.015 <= h_mod <= 0.115) and (0.16 <= s <= 0.58) and (0.35 <= v <= 0.92)


def ensure_wcag_aa(
    fg_rgb: Sequence[int],
    bg_rgb: Sequence[int],
    *,
    min_contrast: float = 4.5,
) -> tuple[tuple[int, int, int], float, bool]:
    """确保前景色相对背景色满足 WCAG 2.1 AA（默认 >= 4.5:1）。

    若对比度不足，固定色相 H，沿步长 t ∈ [0.01, 1.0] 收缩饱和度 S' = S * (1 - 0.55 * t)
    并向背景亮度反侧推演明度 V'，直至 CR >= min_contrast。
    """

    orig = (int(fg_rgb[0]), int(fg_rgb[1]), int(fg_rgb[2]))
    bg = (int(bg_rgb[0]), int(bg_rgb[1]), int(bg_rgb[2]))
    base_cr = contrast_ratio(orig, bg)
    if base_cr >= min_contrast:
        return orig, base_cr, False

    h, s, v = colorsys.rgb_to_hsv(orig[0] / 255.0, orig[1] / 255.0, orig[2] / 255.0)
    bg_lum = relative_luminance(bg)
    push_bright = bg_lum < 0.5

    best_rgb = orig
    best_cr = base_cr

    for step in range(1, 101):
        t = step / 100.0
        s_prime = max(0.0, s * (1.0 - 0.55 * t))
        if push_bright:
            v_prime = min(1.0, v + (1.0 - v) * t)
        else:
            v_prime = max(0.0, v * (1.0 - t))
        rf, gf, bf = colorsys.hsv_to_rgb(h, s_prime, v_prime)
        cand = (int(round(rf * 255)), int(round(gf * 255)), int(round(bf * 255)))
        cr = contrast_ratio(cand, bg)
        if cr > best_cr:
            best_rgb = cand
            best_cr = cr
        if cr >= min_contrast:
            return cand, cr, True

    # 极端中灰背景时继续线性推向纯白或纯黑保底
    extreme = (255, 255, 255) if contrast_ratio((255, 255, 255), bg) >= contrast_ratio((0, 0, 0), bg) else (0, 0, 0)
    for step in range(1, 101):
        t = step / 100.0
        cand = (
            int(round(best_rgb[0] + (extreme[0] - best_rgb[0]) * t)),
            int(round(best_rgb[1] + (extreme[1] - best_rgb[1]) * t)),
            int(round(best_rgb[2] + (extreme[2] - best_rgb[2]) * t)),
        )
        cr = contrast_ratio(cand, bg)
        if cr > best_cr:
            best_rgb = cand
            best_cr = cr
        if cr >= min_contrast:
            return cand, cr, True

    return best_rgb, best_cr, True


def _probe_video_duration_s(video_path: Path) -> float:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise RuntimeError("未找到 ffprobe，无法采样视频帧")
    cmd = [
        ffprobe,
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "json",
        str(video_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe 探测时长失败: {proc.stderr.strip()}")
    data = json.loads(proc.stdout or "{}")
    dur = float(data.get("format", {}).get("duration", 0.0) or 0.0)
    return max(0.0, dur)


def sample_video_montage(
    video_path: str | Path,
    *,
    sample_ratios: Sequence[float] = (0.10, 0.30, 0.50, 0.70, 0.90),
    frame_width: int = 320,
) -> Any:
    """均匀采样视频 5 帧（10%/30%/50%/70%/90%）缩至 320px 宽拼接为单张 RGB montage。"""

    from PIL import Image

    vpath = Path(video_path)
    if not vpath.is_file():
        raise FileNotFoundError(f"视频文件不存在: {vpath}")
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("未找到 ffmpeg，无法抽取视频帧")

    duration_s = _probe_video_duration_s(vpath)
    if duration_s <= 0.05:
        timestamps = [0.0]
    else:
        timestamps = [max(0.0, min(duration_s - 0.05, duration_s * float(r))) for r in sample_ratios]

    frames: list[Any] = []
    with tempfile.TemporaryDirectory(prefix="visual-ass-palette-") as tmp_dir:
        tmp_root = Path(tmp_dir)
        for idx, ts in enumerate(timestamps):
            out_png = tmp_root / f"frame_{idx:02d}.png"
            cmd = [
                ffmpeg,
                "-v",
                "error",
                "-y",
                "-ss",
                f"{ts:.3f}",
                "-i",
                str(vpath),
                "-frames:v",
                "1",
                "-vf",
                f"scale={int(frame_width)}:-2",
                str(out_png),
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
            if proc.returncode == 0 and out_png.is_file():
                with Image.open(out_png) as img:
                    frames.append(img.convert("RGB").copy())

    if not frames:
        raise RuntimeError(f"未能从视频抽取任何有效采样帧: {vpath}")

    total_w = sum(f.width for f in frames)
    max_h = max(f.height for f in frames)
    montage = Image.new("RGB", (total_w, max_h), (0, 0, 0))
    offset_x = 0
    for f in frames:
        montage.paste(f, (offset_x, 0))
        offset_x += f.width
    return montage


def extract_palette_candidates(
    image: Any,
    *,
    bg_color: str | Sequence[int] = "#0E0D0C",
    max_candidates: int = 3,
    min_contrast: float = 4.5,
    min_hue_distance: float = 0.08,
    skin_weight: float = 0.25,
    quantize_colors: int = 32,
) -> list[dict[str, Any]]:
    """对输入 Pillow Image 或路径执行 MedianCut 聚类取色 + 肤色降权 + 色相分离 + WCAG AA 抬亮。"""

    from PIL import Image

    if isinstance(image, (str, Path)):
        with Image.open(image) as opened:
            rgb_img = opened.convert("RGB").copy()
    else:
        rgb_img = image.convert("RGB")

    # 限制过大分辨率保证毫秒级完成
    if rgb_img.width > 960:
        new_h = max(1, int(round(rgb_img.height * (960.0 / rgb_img.width))))
        rgb_img = rgb_img.resize((960, new_h), Image.Resampling.BILINEAR)

    bg_rgb = parse_hex_color(bg_color)
    quantized = rgb_img.quantize(colors=max(8, int(quantize_colors)), method=Image.Quantize.MEDIANCUT)
    palette_data = quantized.getpalette() or []
    color_counts = quantized.getcolors(maxcolors=max(64, int(quantize_colors) * 2)) or []

    scored: list[dict[str, Any]] = []
    for count, pal_idx in color_counts:
        base = pal_idx * 3
        if base + 2 >= len(palette_data):
            continue
        r, g, b = palette_data[base], palette_data[base + 1], palette_data[base + 2]
        h, s, v = colorsys.rgb_to_hsv(r / 255.0, g / 255.0, b / 255.0)

        # 过滤低饱和/极暗/极亮杂色（对齐 §1.3.1）
        if s < 0.15 or v <= 0.12 or v >= 0.98:
            continue

        is_skin = is_skin_tone_hsv(h, s, v)
        weight = skin_weight if is_skin else 1.0
        score = float(count) * s * weight

        scored.append(
            {
                "raw_rgb": (r, g, b),
                "hsv": (round(h, 4), round(s, 4), round(v, 4)),
                "hue": h,
                "pixel_count": int(count),
                "is_skin_tone": is_skin,
                "skin_weight": weight,
                "score": score,
            }
        )

    scored.sort(key=lambda item: item["score"], reverse=True)

    selected: list[dict[str, Any]] = []
    for item in scored:
        if len(selected) >= max_candidates:
            break
        if any(circular_hue_distance(item["hue"], prev["hue"]) < min_hue_distance for prev in selected):
            continue
        adj_rgb, cr, adjusted = ensure_wcag_aa(item["raw_rgb"], bg_rgb, min_contrast=min_contrast)
        adj_h, adj_s, adj_v = colorsys.rgb_to_hsv(adj_rgb[0] / 255.0, adj_rgb[1] / 255.0, adj_rgb[2] / 255.0)
        selected.append(
            {
                "hex": rgb_to_hex(adj_rgb),
                "raw_hex": rgb_to_hex(item["raw_rgb"]),
                "rgb": list(adj_rgb),
                "hsv": [round(adj_h, 4), round(adj_s, 4), round(adj_v, 4)],
                "hue": adj_h,
                "score": round(item["score"], 3),
                "pixel_count": item["pixel_count"],
                "is_skin_tone": item["is_skin_tone"],
                "wcag_contrast": round(cr, 2),
                "wcag_adjusted": adjusted,
                "fallback": False,
            }
        )

    # 若画面极简/单色导致候选不足，从内置主题补足并保证色相距离与 WCAG AA
    if len(selected) < max_candidates:
        for theme_name, theme_cfg in BUILTIN_THEMES.items():
            if len(selected) >= max_candidates:
                break
            rgb = parse_hex_color(theme_cfg["accent"])
            h, s, v = colorsys.rgb_to_hsv(rgb[0] / 255.0, rgb[1] / 255.0, rgb[2] / 255.0)
            if any(circular_hue_distance(h, prev["hue"]) < min_hue_distance for prev in selected):
                continue
            adj_rgb, cr, adjusted = ensure_wcag_aa(rgb, bg_rgb, min_contrast=min_contrast)
            adj_h, adj_s, adj_v = colorsys.rgb_to_hsv(adj_rgb[0] / 255.0, adj_rgb[1] / 255.0, adj_rgb[2] / 255.0)
            selected.append(
                {
                    "hex": rgb_to_hex(adj_rgb),
                    "raw_hex": rgb_to_hex(rgb),
                    "rgb": list(adj_rgb),
                    "hsv": [round(adj_h, 4), round(adj_s, 4), round(adj_v, 4)],
                    "hue": adj_h,
                    "score": 0.0,
                    "pixel_count": 0,
                    "is_skin_tone": False,
                    "wcag_contrast": round(cr, 2),
                    "wcag_adjusted": adjusted,
                    "fallback": True,
                    "fallback_theme": theme_name,
                }
            )

    # 移除内部临时键 hue 前先保留给调用方用干净字段
    for cand in selected:
        cand.pop("hue", None)
    return selected


def _pick_best_candidate_for_brand(
    candidates: Sequence[dict[str, Any]],
    brand_accent_hex: str | None,
) -> dict[str, Any]:
    if not candidates:
        raise ValueError("候选色列表不能为空")
    if not brand_accent_hex:
        return dict(candidates[0])

    br, bg, bb = parse_hex_color(brand_accent_hex)
    brand_h, _, _ = colorsys.rgb_to_hsv(br / 255.0, bg / 255.0, bb / 255.0)
    max_score = max((float(c.get("score", 0.0)) for c in candidates), default=0.0)

    best_item = candidates[0]
    best_combined = -1.0
    for idx, cand in enumerate(candidates):
        cand_h = float(cand["hsv"][0])
        prox = 1.0 - (circular_hue_distance(cand_h, brand_h) / 0.5)  # 0..1
        norm_score = (float(cand.get("score", 0.0)) / max_score) if max_score > 0 else (1.0 / (idx + 1))
        combined = 0.55 * norm_score + 0.45 * prox
        if combined > best_combined:
            best_combined = combined
            best_item = cand
    return dict(best_item)


def resolve_palette(
    *,
    brand_profile: Mapping[str, Any] | None = None,
    cli_accent: str | None = None,
    brand_override: Mapping[str, Any] | None = None,
    image: Any | None = None,
    video_path: str | Path | None = None,
    theme_fallback: str = "dark_gold",
    min_contrast: float = 4.5,
) -> dict[str, Any]:
    """按 4 级配色决策链解析最终调色板（对齐 03-polish-motion-sfx-cover.md §1.3.1）。

    Priority 1: CLI --accent 或 brand_override.palette.accent
    Priority 2: brand_profile.palette.mode == "fixed"
    Priority 3: brand_profile.palette.mode == "auto_from_frame"（画面采样 + 品牌色相贴近度加权）
    Priority 4: 内置主题兜底（dark_gold / tech_indigo / warm_amber / editorial_coral）
    """

    base_theme = BUILTIN_THEMES.get(theme_fallback, BUILTIN_THEMES["dark_gold"])
    bp_palette = dict(brand_profile.get("palette", {})) if isinstance(brand_profile, Mapping) else {}
    ov_palette = dict(brand_override.get("palette", {})) if isinstance(brand_override, Mapping) else {}

    merged_bp = {**bp_palette, **ov_palette}
    bg_hex = str(merged_bp.get("bg_dark") or merged_bp.get("background") or base_theme["background"])
    bg_rgb = parse_hex_color(bg_hex)
    bg_top = str(merged_bp.get("bg_gradient_top") or bg_hex)
    bg_bottom = str(merged_bp.get("bg_gradient_bottom") or base_theme["bg_gradient_bottom"])
    text_primary = str(merged_bp.get("text_primary") or base_theme["text_primary"])
    text_secondary = str(merged_bp.get("text_secondary") or base_theme["text_secondary"])
    track_color = str(merged_bp.get("progress_bar_track") or base_theme["progress_bar_track"])
    mode = str(merged_bp.get("mode") or "auto_from_frame").strip().lower()

    # Priority 1: 显式 CLI --accent 或项目 brand_override.palette.accent
    override_accent = cli_accent or ov_palette.get("accent")
    if isinstance(override_accent, str) and override_accent.strip():
        raw_rgb = parse_hex_color(override_accent.strip())
        adj_rgb, cr, adjusted = ensure_wcag_aa(raw_rgb, bg_rgb, min_contrast=min_contrast)
        accent_hex = rgb_to_hex(adj_rgb)
        return {
            "source": "cli_accent" if cli_accent else "brand_override",
            "mode": "fixed",
            "accent": accent_hex,
            "raw_accent": rgb_to_hex(raw_rgb),
            "primary": str(ov_palette.get("primary") or accent_hex),
            "subtitle_highlight": str(ov_palette.get("subtitle_highlight") or accent_hex),
            "progress_bar_active": str(ov_palette.get("progress_bar_active") or accent_hex),
            "progress_bar_track": track_color,
            "text_primary": text_primary,
            "text_secondary": text_secondary,
            "background": rgb_to_hex(bg_rgb),
            "bg_gradient_top": bg_top,
            "bg_gradient_bottom": bg_bottom,
            "wcag_contrast": round(cr, 2),
            "wcag_adjusted": adjusted,
            "candidates": [],
        }

    # Priority 2: brand_profile.palette.mode == "fixed"
    if mode == "fixed" and bp_palette:
        raw_accent = str(bp_palette.get("accent") or bp_palette.get("primary") or base_theme["accent"])
        accent_rgb, cr, adjusted = ensure_wcag_aa(parse_hex_color(raw_accent), bg_rgb, min_contrast=min_contrast)
        accent_hex = rgb_to_hex(accent_rgb)
        hl_raw = str(bp_palette.get("subtitle_highlight") or accent_hex)
        hl_rgb, _, _ = ensure_wcag_aa(parse_hex_color(hl_raw), bg_rgb, min_contrast=min_contrast)
        bar_raw = str(bp_palette.get("progress_bar_active") or accent_hex)
        bar_rgb, _, _ = ensure_wcag_aa(parse_hex_color(bar_raw), bg_rgb, min_contrast=min_contrast)
        return {
            "source": "brand_fixed",
            "mode": "fixed",
            "accent": accent_hex,
            "raw_accent": raw_accent.upper(),
            "primary": str(bp_palette.get("primary") or accent_hex),
            "subtitle_highlight": rgb_to_hex(hl_rgb),
            "progress_bar_active": rgb_to_hex(bar_rgb),
            "progress_bar_track": track_color,
            "text_primary": text_primary,
            "text_secondary": text_secondary,
            "background": rgb_to_hex(bg_rgb),
            "bg_gradient_top": bg_top,
            "bg_gradient_bottom": bg_bottom,
            "wcag_contrast": round(cr, 2),
            "wcag_adjusted": adjusted,
            "candidates": [],
        }

    # Priority 3: auto_from_frame（画面采样自动取色 + 品牌色相贴近度加权）
    sampled_img = image
    if sampled_img is None and video_path is not None:
        sampled_img = sample_video_montage(video_path)

    if sampled_img is not None:
        candidates = extract_palette_candidates(
            sampled_img,
            bg_color=bg_rgb,
            max_candidates=3,
            min_contrast=min_contrast,
        )
        brand_hint = bp_palette.get("accent") if isinstance(bp_palette.get("accent"), str) else None
        chosen = _pick_best_candidate_for_brand(candidates, brand_hint)
        accent_hex = chosen["hex"]
        return {
            "source": "auto_from_frame",
            "mode": "auto_from_frame",
            "accent": accent_hex,
            "raw_accent": chosen["raw_hex"],
            "primary": accent_hex,
            "subtitle_highlight": accent_hex,
            "progress_bar_active": accent_hex,
            "progress_bar_track": track_color,
            "text_primary": text_primary,
            "text_secondary": text_secondary,
            "background": rgb_to_hex(bg_rgb),
            "bg_gradient_top": bg_top,
            "bg_gradient_bottom": bg_bottom,
            "wcag_contrast": chosen["wcag_contrast"],
            "wcag_adjusted": chosen["wcag_adjusted"],
            "candidates": candidates,
        }

    # Priority 4: 内置主题兜底
    fallback_accent = str(bp_palette.get("accent") or base_theme["accent"])
    adj_rgb, cr, adjusted = ensure_wcag_aa(parse_hex_color(fallback_accent), bg_rgb, min_contrast=min_contrast)
    accent_hex = rgb_to_hex(adj_rgb)
    return {
        "source": f"builtin_fallback:{theme_fallback}",
        "mode": mode,
        "accent": accent_hex,
        "raw_accent": fallback_accent.upper(),
        "primary": str(bp_palette.get("primary") or base_theme["primary"]),
        "subtitle_highlight": str(bp_palette.get("subtitle_highlight") or accent_hex),
        "progress_bar_active": str(bp_palette.get("progress_bar_active") or accent_hex),
        "progress_bar_track": track_color,
        "text_primary": text_primary,
        "text_secondary": text_secondary,
        "background": rgb_to_hex(bg_rgb),
        "bg_gradient_top": bg_top,
        "bg_gradient_bottom": bg_bottom,
        "wcag_contrast": round(cr, 2),
        "wcag_adjusted": adjusted,
        "candidates": [],
    }


__all__ = [
    "BUILTIN_THEMES",
    "circular_hue_distance",
    "contrast_ratio",
    "ensure_wcag_aa",
    "extract_palette_candidates",
    "is_skin_tone_hsv",
    "parse_hex_color",
    "parse_rgba_color",
    "relative_luminance",
    "resolve_palette",
    "rgb_to_hex",
    "sample_video_montage",
]
