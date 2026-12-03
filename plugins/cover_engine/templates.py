"""可扩展视频封面风格模板引擎（Layer 2 插件，仅在 cover_engine 沙箱内运行）。

内置两套统一蓝白风格模板（可扩展注册）：
1. `scene-dual-blue`（默认 · 方案 A）：真实实拍现场 + 左上角多行「场景标题」+ 底部蓝白微斜粗体双行主标题；
   原生支持 3:4（视频号）、9:16（无黑边视频第 1 帧母版，内容严格落入居中 3:4 安全窗）、4:3、16:9。
2. `poster-cutout-blue`（备选 · 方案 E 手工川风）：深蓝渐变聚光底 + 可选实景斜切证据卡 + macOS Vision 人物抠像
   + 顶部单一冰蓝实心「场景标题」胶囊 + 非对称微斜三行兰亭特黑巨字；支持 3:4 / 4:3 / 16:9 / 9:16。
"""

from __future__ import annotations

import glob
import math
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

# 统一蓝白品牌色默认基线（可由 brand_profile.palette 或 cover_spec.palette 覆写）
DEFAULT_BLUE_WHITE_PALETTE: dict[str, tuple[int, int, int]] = {
    "accent": (76, 224, 255),        # #4CE0FF 亮冰蓝
    "accent_soft": (128, 235, 255),  # #80EBFF 柔和冰蓝（场景标题次行）
    "text_primary": (255, 255, 255), # #FFFFFF 纯白
    "stroke": (4, 9, 18),            # #040912 深蓝黑粗描边
    "bg_dark": (7, 15, 29),          # #070F1D 深海夜蓝底
}

DEFAULT_COVER_TEMPLATE = "scene-dual-blue"
SUPPORTED_TEMPLATES: tuple[str, ...] = ("scene-dual-blue", "poster-cutout-blue")

_FONT_CACHE: dict[str, tuple[str, int] | None] = {}


def _discover_font(role: str) -> tuple[str, int] | None:
    """跨平台动态查找展示粗体（兰亭特黑优先）与无衬线正文字体（苹方 Semibold 优先），零个人绝对路径硬编码。"""
    if role in _FONT_CACHE:
        return _FONT_CACHE[role]

    if role == "display":
        # 1. macOS MobileAsset 动态扫描 Lantinghei.ttc (index 2 = Lantinghei SC Heavy)
        for pattern, idx in (
            ("/System/Library/AssetsV2/com_apple_MobileAsset_Font*/**/Lantinghei.ttc", 2),
            ("/System/Library/Fonts/Supplemental/Lantinghei.ttc", 2),
            ("/Library/Fonts/Lantinghei.ttc", 2),
            ("/System/Library/Fonts/Hiragino Sans GB.ttc", 1),
            ("/System/Library/Fonts/STHeiti Medium.ttc", 0),
            ("/System/Library/AssetsV2/com_apple_MobileAsset_Font*/**/PingFang.ttc", 11),
            ("/System/Library/Fonts/PingFang.ttc", 0),
            ("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc", 0),
            ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 0),
        ):
            for hit in sorted(glob.glob(pattern, recursive=True)):
                if Path(hit).is_file():
                    _FONT_CACHE[role] = (hit, idx)
                    return _FONT_CACHE[role]
    else:
        # 场景标题 / 胶囊标签（清晰易读的现代黑体）
        for pattern, idx in (
            ("/System/Library/AssetsV2/com_apple_MobileAsset_Font*/**/PingFang.ttc", 11),
            ("/System/Library/Fonts/PingFang.ttc", 0),
            ("/System/Library/Fonts/Hiragino Sans GB.ttc", 1),
            ("/System/Library/Fonts/STHeiti Medium.ttc", 0),
            ("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc", 0),
            ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 0),
        ):
            for hit in sorted(glob.glob(pattern, recursive=True)):
                if Path(hit).is_file():
                    _FONT_CACHE[role] = (hit, idx)
                    return _FONT_CACHE[role]

    _FONT_CACHE[role] = None
    return None


def _load_role_font(size: int, role: str = "display", preferred_path: str | None = None) -> Any:
    from PIL import ImageFont

    px = max(12, int(round(size)))
    if preferred_path and Path(preferred_path).is_file():
        try:
            return ImageFont.truetype(str(preferred_path), size=px)
        except OSError:
            pass
    found = _discover_font(role)
    if found is not None:
        path, idx = found
        try:
            return ImageFont.truetype(path, size=px, index=idx)
        except OSError:
            try:
                return ImageFont.truetype(path, size=px)
            except OSError:
                pass
    return ImageFont.load_default()


def _parse_rgb(hex_color: str | None, fallback: tuple[int, int, int]) -> tuple[int, int, int]:
    if not hex_color:
        return fallback
    cleaned = str(hex_color).strip().lstrip("#")
    if len(cleaned) == 3:
        cleaned = "".join(c * 2 for c in cleaned)
    if len(cleaned) != 6:
        return fallback
    try:
        return (int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16))
    except ValueError:
        return fallback


def _soften_accent_rgb(rgb: tuple[int, int, int]) -> tuple[int, int, int]:
    """根据自定义强调色推导柔和次行色（与纯白按 32% 混色），保证场景标题次行清晰协调。"""
    return (
        min(255, int(round(rgb[0] * 0.68 + 255 * 0.32))),
        min(255, int(round(rgb[1] * 0.68 + 255 * 0.32))),
        min(255, int(round(rgb[2] * 0.68 + 255 * 0.32))),
    )


def _resolve_palette(
    cover_spec: Mapping[str, Any],
    brand_profile: Mapping[str, Any] | None,
) -> dict[str, tuple[int, int, int]]:
    """封面配色优先级：cover_spec.palette > brand_profile.cover.palette > 默认蓝白基线。"""
    spec_pal = cover_spec.get("palette") if isinstance(cover_spec.get("palette"), Mapping) else {}
    brand_cover = (
        brand_profile.get("cover")
        if isinstance(brand_profile, Mapping) and isinstance(brand_profile.get("cover"), Mapping)
        else {}
    )
    brand_pal = brand_cover.get("palette") if isinstance(brand_cover.get("palette"), Mapping) else {}

    def _pick(key: str) -> tuple[int, int, int]:
        raw = spec_pal.get(key)
        if raw is None or not str(raw).strip():
            raw = brand_pal.get(key)
        return _parse_rgb(str(raw) if raw is not None else None, DEFAULT_BLUE_WHITE_PALETTE[key])

    accent_rgb = _pick("accent")
    raw_soft = spec_pal.get("accent_soft")
    if raw_soft is None or not str(raw_soft).strip():
        raw_soft = brand_pal.get("accent_soft")
    if raw_soft is not None and str(raw_soft).strip():
        accent_soft_rgb = _parse_rgb(str(raw_soft), DEFAULT_BLUE_WHITE_PALETTE["accent_soft"])
    elif accent_rgb != DEFAULT_BLUE_WHITE_PALETTE["accent"]:
        accent_soft_rgb = _soften_accent_rgb(accent_rgb)
    else:
        accent_soft_rgb = DEFAULT_BLUE_WHITE_PALETTE["accent_soft"]

    return {
        "accent": accent_rgb,
        "accent_soft": accent_soft_rgb,
        "text_primary": _pick("text_primary"),
        "stroke": _pick("stroke"),
        "bg_dark": _pick("bg_dark"),
    }


def _split_multiline(text: str | Sequence[str] | None) -> list[str]:
    if text is None:
        return []
    if isinstance(text, str):
        normalized = text.replace("<br/>", "\n").replace("<br />", "\n").replace("<br>", "\n").replace("\\n", "\n")
        return [line.strip() for line in normalized.splitlines() if line.strip()]
    if isinstance(text, Sequence):
        out: list[str] = []
        for item in text:
            out.extend(_split_multiline(str(item)))
        return out
    return []


def _extract_scene_and_title(cover_spec: Mapping[str, Any]) -> tuple[list[str], list[str], list[str]]:
    """提取 (scene_lines, hook_lines, answer_lines)。

    - `scene_title`（兼容 `badge` / `tag_pill`）→ 左上角场景标题（支持多行）
    - 主标题双行（方案 A）：第一行冰蓝钩子（`accent_lines` 或 `headline` 首行），第二行纯白答案（`small_lines` 或 `subhead`）
    - 方案 E（三行）：`small_lines[0]` / `accent_lines[0]` / `small_lines[1]` 或智能 3 行拆分
    """
    scene_raw = cover_spec.get("scene_title")
    if not scene_raw:
        scene_raw = cover_spec.get("tag_pill") or cover_spec.get("badge")
    scene_lines = [s for s in _split_multiline(scene_raw) if s not in ("[留空]", "留空", "none", "null")]

    accent_lines = _split_multiline(cover_spec.get("accent_lines"))
    small_lines = _split_multiline(cover_spec.get("small_lines"))
    headline_lines = _split_multiline(cover_spec.get("headline") or cover_spec.get("title"))
    subhead_lines = _split_multiline(cover_spec.get("subhead"))

    if not accent_lines and headline_lines:
        accent_lines = [headline_lines[0]]
        if len(headline_lines) > 1 and not small_lines:
            small_lines = headline_lines[1:]
    if not small_lines and subhead_lines:
        small_lines = subhead_lines
    if not accent_lines and small_lines:
        accent_lines = [small_lines.pop(0)]
    if not accent_lines:
        accent_lines = ["AI 时代最关键"]
    return scene_lines, accent_lines, small_lines


def _fit_font_size(
    text: str,
    max_width: int,
    *,
    role: str,
    max_size: int,
    min_size: int,
    stroke_ratio: float = 0.09,
    preferred_path: str | None = None,
) -> tuple[Any, int, int, int, int]:
    """二分/递减拟合字号，确保在含描边条件下单行宽度严格不超过 max_width。"""
    from PIL import Image, ImageDraw

    probe = ImageDraw.Draw(Image.new("RGBA", (max(400, max_width + 200), 400), (0, 0, 0, 0)))
    fs = max_size
    while fs >= min_size:
        font = _load_role_font(fs, role=role, preferred_path=preferred_path)
        sw = max(2, int(round(fs * stroke_ratio))) if stroke_ratio > 0 else 0
        bb = probe.textbbox((0, 0), text, font=font, stroke_width=sw)
        tw = bb[2] - bb[0]
        th = bb[3] - bb[1]
        if tw <= max_width or fs == min_size:
            return font, fs, sw, tw, th
        fs = max(min_size, int(fs * 0.92) - 1)
    font = _load_role_font(min_size, role=role, preferred_path=preferred_path)
    sw = max(2, int(round(min_size * stroke_ratio))) if stroke_ratio > 0 else 0
    bb = probe.textbbox((0, 0), text, font=font, stroke_width=sw)
    return font, min_size, sw, bb[2] - bb[0], bb[3] - bb[1]


def _draw_scene_title_card(
    canvas: Any,
    scene_lines: Sequence[str],
    *,
    x: int,
    y: int,
    max_width: int,
    palette: Mapping[str, tuple[int, int, int]],
    line1_size: int = 44,
    line2_size: int = 38,
    preferred_path: str | None = None,
) -> tuple[int, int, int, int] | None:
    """绘制左上角多行「场景标题」毛玻璃深蓝圆角牌（支持 1-3 行，左侧冰蓝竖条提神，清晰醒目）。"""
    from PIL import Image, ImageDraw, ImageFilter

    clean_lines = [s.strip() for s in scene_lines if s and s.strip()][:3]
    if not clean_lines:
        return None

    probe = ImageDraw.Draw(Image.new("RGBA", (max_width + 200, 400), (0, 0, 0, 0)))
    pad_x = 26
    pad_y = 18
    accent_bar_w = 7
    accent_gap = 16
    line_gap = 10
    inner_max_w = max(160, max_width - pad_x * 2 - accent_bar_w - accent_gap)

    rendered_metrics: list[tuple[str, Any, tuple[int, int, int], tuple[int, int, int, int], int, int]] = []
    max_tw = 0
    total_h = 0
    for idx, line in enumerate(clean_lines):
        base_fs = line1_size if idx == 0 else line2_size
        font, _fs, _sw, tw, th = _fit_font_size(
            line,
            inner_max_w,
            role="ui",
            max_size=base_fs,
            min_size=max(22, int(base_fs * 0.62)),
            stroke_ratio=0.0,
            preferred_path=preferred_path,
        )
        bb = probe.textbbox((0, 0), line, font=font)
        color = palette["text_primary"] if idx == 0 else palette["accent_soft"]
        rendered_metrics.append((line, font, color, bb, tw, th))
        max_tw = max(max_tw, tw)
        total_h += th + (line_gap if idx < len(clean_lines) - 1 else 0)

    box_w = pad_x * 2 + accent_bar_w + accent_gap + max_tw
    box_h = pad_y * 2 + total_h
    radius = 18

    # 阴影层
    shadow_pad = 20
    card = Image.new("RGBA", (box_w + shadow_pad * 2, box_h + shadow_pad * 2), (0, 0, 0, 0))
    sdraw = ImageDraw.Draw(card)
    sdraw.rounded_rectangle(
        [shadow_pad + 3, shadow_pad + 6, shadow_pad + box_w + 3, shadow_pad + box_h + 6],
        radius=radius,
        fill=(2, 8, 18, 170),
    )
    card = card.filter(ImageFilter.GaussianBlur(7))

    cdraw = ImageDraw.Draw(card)
    bg = palette["bg_dark"]
    acc = palette["accent"]
    cdraw.rounded_rectangle(
        [shadow_pad, shadow_pad, shadow_pad + box_w, shadow_pad + box_h],
        radius=radius,
        fill=(bg[0], bg[1], bg[2], 210),
        outline=(acc[0], acc[1], acc[2], 215),
        width=3,
    )
    # 左侧冰蓝竖条
    bar_x0 = shadow_pad + pad_x - 4
    bar_y0 = shadow_pad + pad_y - 1
    bar_y1 = shadow_pad + box_h - pad_y + 1
    cdraw.rounded_rectangle([bar_x0, bar_y0, bar_x0 + accent_bar_w, bar_y1], radius=4, fill=acc + (255,))

    cur_y = shadow_pad + pad_y
    text_x = bar_x0 + accent_bar_w + accent_gap
    for line, font, color, bb, _tw, th in rendered_metrics:
        cdraw.text((text_x - bb[0] + 1, cur_y - bb[1] + 2), line, font=font, fill=(2, 8, 18, 180))
        cdraw.text((text_x - bb[0], cur_y - bb[1]), line, font=font, fill=color + (255,))
        cur_y += th + line_gap

    canvas.alpha_composite(card, (x - shadow_pad, y - shadow_pad))
    return (x, y, x + box_w, y + box_h)


def _render_tilted_title_block(
    lines_spec: Sequence[tuple[str, int, int, tuple[int, int, int], float, int]],
    *,
    max_width: int,
    align: str = "center",
    angle: float = -2.0,
    stroke_color: tuple[int, int, int] = (4, 9, 18),
    preferred_path: str | None = None,
) -> Any:
    """渲染微斜厚描边+硬投影艺术字块。
    lines_spec 项: (text, max_fs, min_fs, color_rgb, stroke_ratio, gap_after)
    """
    from PIL import Image, ImageDraw

    probe = ImageDraw.Draw(Image.new("RGBA", (max_width + 400, 500), (0, 0, 0, 0)))
    metrics: list[tuple[str, Any, int, tuple[int, int, int], tuple[int, int, int, int], int, int, int]] = []
    block_w = 0
    for text, max_fs, min_fs, color, stroke_ratio, gap in lines_spec:
        font, _fs, sw, tw, th = _fit_font_size(
            text,
            max_width,
            role="display",
            max_size=max_fs,
            min_size=min_fs,
            stroke_ratio=stroke_ratio,
            preferred_path=preferred_path,
        )
        bb = probe.textbbox((0, 0), text, font=font, stroke_width=sw)
        metrics.append((text, font, sw, color, bb, tw, th, gap))
        block_w = max(block_w, tw)

    if not metrics:
        return Image.new("RGBA", (1, 1), (0, 0, 0, 0))

    total_h = sum(m[6] + m[7] for m in metrics) - metrics[-1][7]
    pad = 72
    layer = Image.new("RGBA", (block_w + pad * 2 + 40, total_h + pad * 2 + 40), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    cur_y = pad
    for text, font, sw, color, bb, tw, th, gap in metrics:
        tx = (pad + (block_w - tw) // 2 - bb[0]) if align == "center" else (pad - bb[0])
        ty = cur_y - bb[1]
        # 硬投影增强信息流可读性
        sh_dx = max(5, int(round(sw * 0.55)))
        sh_dy = max(8, int(round(sw * 0.85)))
        draw.text(
            (tx + sh_dx, ty + sh_dy),
            text,
            font=font,
            fill=(2, 6, 14, 218),
            stroke_width=sw,
            stroke_fill=(2, 6, 14, 218),
        )
        draw.text(
            (tx, ty),
            text,
            font=font,
            fill=color + (255,),
            stroke_width=sw,
            stroke_fill=stroke_color + (255,),
        )
        cur_y += th + gap

    if abs(angle) > 0.05:
        layer = layer.rotate(angle, resample=Image.Resampling.BICUBIC, expand=True)
    bbox = layer.getbbox()
    return layer.crop(bbox) if bbox else layer


def _add_bottom_scrim(canvas: Any, *, start_ratio: float, max_alpha: int, bg_rgb: tuple[int, int, int]) -> Any:
    from PIL import Image

    w, h = canvas.size
    strip = bytearray(h * 4)
    start_y = int(h * start_ratio)
    span = max(1, h - start_y)
    for y in range(h):
        if y < start_y:
            a = 0
        else:
            p = (y - start_y) / span
            a = int((p ** 1.35) * max_alpha)
        strip[y * 4 : y * 4 + 4] = bytes((bg_rgb[0], bg_rgb[1], bg_rgb[2], a))
    scrim = Image.frombytes("RGBA", (1, h), bytes(strip)).resize((w, h), Image.Resampling.NEAREST)
    return Image.alpha_composite(canvas, scrim)


def _crop_portrait_background(src_img: Any, target_w: int, target_h: int, *, y_bias: float = 0.05) -> tuple[Any, float]:
    """按目标画幅无变形裁切实拍画面；竖屏源裁 3:4 时可偏上留白以避开底部双行主标题。"""
    from PIL import Image

    sw, sh = src_img.size
    scale = max(target_w / max(1, sw), target_h / max(1, sh))
    rw = max(target_w, int(round(sw * scale)))
    rh = max(target_h, int(round(sh * scale)))
    resized = src_img.convert("RGBA").resize((rw, rh), Image.Resampling.LANCZOS)
    x0 = (rw - target_w) // 2
    max_y0 = max(0, rh - target_h)
    y0 = int(round(max_y0 * max(0.0, min(1.0, y_bias))))
    return resized.crop((x0, y0, x0 + target_w, y0 + target_h)), round(scale, 4)


def _make_studio_blue_backdrop(
    w: int,
    h: int,
    cx: float,
    cy: float,
    rx: float,
    ry: float,
    *,
    bg_dark: tuple[int, int, int] = DEFAULT_BLUE_WHITE_PALETTE["bg_dark"],
    accent: tuple[int, int, int] = DEFAULT_BLUE_WHITE_PALETTE["accent"],
) -> Any:
    """深色垂直渐变 + 人物背后品牌强调色径向聚光灯（默认深海蓝基线，支持 brand_profile.cover.palette 零代码换色）。"""
    from PIL import Image

    is_default = (
        bg_dark == DEFAULT_BLUE_WHITE_PALETTE["bg_dark"]
        and accent == DEFAULT_BLUE_WHITE_PALETTE["accent"]
    )
    grad = Image.new("RGB", (1, 256))
    for y in range(256):
        t = y / 255.0
        factor = max(0.0, 1.0 - abs(t - 0.45) * 1.4)
        if is_default:
            r = max(4, int(6 + 10 * factor))
            g = max(10, int(14 + 24 * factor))
            b = max(22, int(28 + 44 * factor))
        else:
            r = min(255, max(4, int(bg_dark[0] + (accent[0] * 0.14) * factor)))
            g = min(255, max(4, int(bg_dark[1] + (accent[1] * 0.14) * factor)))
            b = min(255, max(4, int(bg_dark[2] + (accent[2] * 0.14) * factor)))
        grad.putpixel((0, y), (r, g, b))
    base = grad.resize((w, h), Image.Resampling.BILINEAR).convert("RGBA")

    spot1_rgb = (34, 156, 224) if is_default else (
        max(12, int(accent[0] * 0.72)),
        max(12, int(accent[1] * 0.72)),
        max(12, int(accent[2] * 0.72)),
    )
    spot2_rgb = (20, 96, 172) if is_default else (
        max(8, int(accent[0] * 0.46)),
        max(8, int(accent[1] * 0.46)),
        max(8, int(accent[2] * 0.46)),
    )

    gw, gh = 220, max(120, int(220 * h / max(1, w)))
    glow = Image.new("RGBA", (gw, gh), (0, 0, 0, 0))
    gcx, gcy = cx * gw / w, cy * gh / h
    grx, gry = max(8.0, rx * gw / w), max(8.0, ry * gh / h)
    px = glow.load()
    for y in range(gh):
        dy = (y - gcy) / gry
        for x in range(gw):
            dx = (x - gcx) / grx
            d = math.hypot(dx, dy)
            if d < 1.0:
                px[x, y] = (spot1_rgb[0], spot1_rgb[1], spot1_rgb[2], int(195 * ((1.0 - d) ** 1.75)))
    base = Image.alpha_composite(base, glow.resize((w, h), Image.Resampling.BICUBIC))

    glow2 = Image.new("RGBA", (gw, gh), (0, 0, 0, 0))
    px2 = glow2.load()
    tcx, tcy = 0.28 * gw, 0.25 * gh
    for y in range(gh):
        dy = (y - tcy) / (0.42 * gh)
        for x in range(gw):
            dx = (x - tcx) / (0.48 * gw)
            d = math.hypot(dx, dy)
            if d < 1.0:
                px2[x, y] = (spot2_rgb[0], spot2_rgb[1], spot2_rgb[2], int(90 * ((1.0 - d) ** 2.2)))
    return Image.alpha_composite(base, glow2.resize((w, h), Image.Resampling.BICUBIC))


def _prepare_feathered_cutout(
    cutout_img: Any,
    target_h: int,
    *,
    glow_rgb: tuple[int, int, int] = (84, 215, 255),
) -> tuple[Any, tuple[int, int], float]:
    """抠像缩放 + 自动检测原片左缘裁肩并施加平滑羽化 + 品牌背光轮廓。"""
    from PIL import Image, ImageFilter

    im = cutout_img.convert("RGBA")
    alpha0 = im.split()[-1]
    bbox = alpha0.getbbox()
    if bbox:
        im = im.crop(bbox)
    w, h = im.size
    alpha = im.split()[-1].copy()
    apx = alpha.load()

    # 若原竖屏画面左边界直接切到肩膀（左边缘像素不透明数 > 20% 高度），对下半身左缘做柔和羽化避免硬直断层
    left_opaque = sum(1 for y in range(h) if apx[0, y] > 25)
    if left_opaque > int(h * 0.18):
        feather_w = min(max(36, int(w * 0.115)), w // 3)
        start_y = int(h * 0.32)
        for x in range(feather_w):
            t = x / float(feather_w)
            factor = t * t * (3.0 - 2.0 * t)
            for y in range(start_y, h):
                apx[x, y] = int(apx[x, y] * factor)
        im.putalpha(alpha)

    scale = target_h / max(1.0, float(h))
    nw = max(1, int(round(w * scale)))
    im = im.resize((nw, target_h), Image.Resampling.LANCZOS)

    a = im.split()[-1]
    pad = 30
    glow_layer = Image.new("RGBA", (nw + pad * 2, target_h + pad * 2), (0, 0, 0, 0))
    gmask = Image.new("L", glow_layer.size, 0)
    gmask.paste(a, (pad, pad))
    gmask = gmask.filter(ImageFilter.GaussianBlur(18))
    glow_color = Image.new("RGBA", glow_layer.size, (glow_rgb[0], glow_rgb[1], glow_rgb[2], 130))
    glow_layer = Image.composite(glow_color, glow_layer, gmask)
    glow_layer.alpha_composite(im, (pad, pad))
    return glow_layer, (pad, pad), round(scale, 4)


def _make_evidence_card(evidence_path: Path, width: int, angle: float, accent: tuple[int, int, int]) -> Any:
    from PIL import Image, ImageDraw, ImageFilter

    with Image.open(evidence_path) as raw_im:
        raw = raw_im.convert("RGBA")
    rw, rh = raw.size
    target_h = int(round(width * 0.72))
    cur_ratio = rw / max(1, rh)
    tgt_ratio = width / max(1, target_h)
    if cur_ratio > tgt_ratio:
        new_w = int(round(rh * tgt_ratio))
        x0 = (rw - new_w) // 2
        raw = raw.crop((x0, 0, x0 + new_w, rh))
    else:
        new_h = int(round(rw / tgt_ratio))
        y0 = max(0, (rh - new_h) // 2)
        raw = raw.crop((0, y0, rw, y0 + new_h))
    raw = raw.resize((width, target_h), Image.Resampling.LANCZOS)

    pad = 24
    card = Image.new("RGBA", (width + pad * 2, target_h + pad * 2), (0, 0, 0, 0))
    mask = Image.new("L", (width, target_h), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, width - 1, target_h - 1], radius=22, fill=255)

    sh = Image.new("RGBA", card.size, (0, 0, 0, 0))
    ImageDraw.Draw(sh).rounded_rectangle(
        [pad + 6, pad + 12, pad + width + 6, pad + target_h + 12],
        radius=22,
        fill=(2, 8, 20, 185),
    )
    sh = sh.filter(ImageFilter.GaussianBlur(12))
    card = Image.alpha_composite(card, sh)

    rounded = Image.new("RGBA", (width, target_h), (0, 0, 0, 0))
    rounded.paste(raw, (0, 0), mask)
    card.alpha_composite(rounded, (pad, pad))
    ImageDraw.Draw(card).rounded_rectangle(
        [pad, pad, pad + width - 1, pad + target_h - 1],
        radius=22,
        outline=accent + (220,),
        width=5,
    )
    return card.rotate(angle, resample=Image.Resampling.BICUBIC, expand=True)


def _draw_solid_pill(
    lines: Sequence[str],
    *,
    font_size: int,
    max_width: int,
    accent: tuple[int, int, int],
    angle: float = -2.2,
    preferred_path: str | None = None,
) -> Any | None:
    from PIL import Image, ImageDraw

    clean = [s.strip() for s in lines if s and s.strip()][:2]
    if not clean:
        return None
    joined = " · ".join(clean) if len(clean) == 2 and len(" · ".join(clean)) <= 22 else "\n".join(clean)
    draw_lines = joined.splitlines()

    probe = ImageDraw.Draw(Image.new("RGBA", (max_width + 200, 300), (0, 0, 0, 0)))
    px, py = int(font_size * 0.65), int(font_size * 0.34)
    inner_max = max(140, max_width - px * 2)
    metrics = []
    max_tw = 0
    total_h = 0
    line_gap = 8
    for idx, line in enumerate(draw_lines):
        fs0 = font_size if idx == 0 else max(24, int(font_size * 0.88))
        font, _fs, _sw, tw, th = _fit_font_size(
            line, inner_max, role="ui", max_size=fs0, min_size=20, stroke_ratio=0.0, preferred_path=preferred_path
        )
        bb = probe.textbbox((0, 0), line, font=font)
        metrics.append((line, font, bb, tw, th))
        max_tw = max(max_tw, tw)
        total_h += th + (line_gap if idx < len(draw_lines) - 1 else 0)

    pw = max_tw + px * 2
    ph = total_h + py * 2
    card = Image.new("RGBA", (pw + 24, ph + 24), (0, 0, 0, 0))
    cd = ImageDraw.Draw(card)
    cd.rounded_rectangle([12, 12, 12 + pw, 12 + ph], radius=16, fill=accent + (255,))
    cy = 12 + py
    accent_luma = 0.299 * accent[0] + 0.587 * accent[1] + 0.114 * accent[2]
    pill_ink = (5, 16, 32, 255) if accent_luma >= 115 else (255, 255, 255, 255)
    for line, font, bb, _tw, th in metrics:
        cd.text((12 + px - bb[0], cy - bb[1]), line, font=font, fill=pill_ink)
        cy += th + line_gap
    if abs(angle) > 0.05:
        card = card.rotate(angle, resample=Image.Resampling.BICUBIC, expand=True)
    bbox = card.getbbox()
    return card.crop(bbox) if bbox else card


# ============ 模板 1：scene-dual-blue（默认 · 方案 A 蓝白实拍双行） ============


def render_scene_dual_blue(
    aspect: str,
    *,
    src_img: Any,
    canvas_size: tuple[int, int],
    cover_spec: Mapping[str, Any],
    brand_profile: Mapping[str, Any] | None = None,
    face_bbox_norm: Sequence[float] | None = None,
) -> tuple[Any, dict[str, Any]]:
    from PIL import Image, ImageEnhance, ImageFilter

    w, h = canvas_size
    pal = _resolve_palette(cover_spec, brand_profile)
    scene_lines, accent_lines, small_lines = _extract_scene_and_title(cover_spec)
    typo = (brand_profile or {}).get("typography") if isinstance(brand_profile, Mapping) else {}
    pref_font = (typo or {}).get("display_font_path") if isinstance(typo, Mapping) else None

    line1 = accent_lines[0]
    line2 = small_lines[0] if small_lines else (accent_lines[1] if len(accent_lines) > 1 else "")

    if aspect in ("34", "916"):
        # 3:4 直接用实拍图（偏底/面部居中偏上避让底字）；9:16 全屏实拍，文字精确落在居中 3:4 (y=240..1680) 窗内
        # 这样视频号用第 1 帧全屏播放无黑边，同时信息流自动居中裁切 3:4 与 cover_34 像素级一致！
        y_bias = 0.04 if (face_bbox_norm and len(face_bbox_norm) == 4 and float(face_bbox_norm[1]) < 0.25) else 0.96
        if aspect == "916":
            # 轻度 1.09x 偏底裁切（裁掉头顶多余天花板空白），让人物脸部自然上抬，与 3:4 居中视窗构图对齐且底字绝不压下巴
            sw0, sh0 = src_img.size
            zoom_scale = max(w / max(1, sw0), h / max(1, sh0)) * (1.09 if sh0 > sw0 else 1.0)
            rw0, rh0 = max(w, int(round(sw0 * zoom_scale))), max(h, int(round(sh0 * zoom_scale)))
            resized916 = src_img.convert("RGBA").resize((rw0, rh0), Image.Resampling.LANCZOS)
            x0_916 = (rw0 - w) // 2
            y0_916 = int(round(max(0, rh0 - h) * y_bias))
            canvas = resized916.crop((x0_916, y0_916, x0_916 + w, y0_916 + h))
            actual_scale = round(zoom_scale, 4)
            safe_top = (h - 1440) // 2  # 240
            safe_bottom = safe_top + 1440  # 1680
        else:
            canvas, actual_scale = _crop_portrait_background(src_img, w, h, y_bias=y_bias)
            safe_top = 0
            safe_bottom = h

        # 底部渐变深蓝黑托底（只压底部，不暗脸）
        scrim_start = (safe_bottom - 560) / float(h)
        canvas = _add_bottom_scrim(canvas, start_ratio=max(0.42, scrim_start), max_alpha=210, bg_rgb=pal["bg_dark"])

        # 左上角两行「场景标题」（字体更大更清晰，避开底部与主体脸部）
        scene_box = _draw_scene_title_card(
            canvas,
            scene_lines,
            x=44,
            y=safe_top + 38,
            max_width=w - 88,
            palette=pal,
            line1_size=44,
            line2_size=38,
            preferred_path=pref_font,
        )

        # 底部微斜蓝白双行兰亭特黑大字
        title_lines: list[tuple[str, int, int, tuple[int, int, int], float, int]] = [
            (line1, 154, 72, pal["accent"], 0.095, 16),
        ]
        if line2:
            title_lines.append((line2, 102, 54, pal["text_primary"], 0.095, 0))
        title_img = _render_tilted_title_block(
            title_lines,
            max_width=w - 96,
            align="center",
            angle=-2.0,
            stroke_color=pal["stroke"],
            preferred_path=pref_font,
        )
        tx = (w - title_img.width) // 2
        # 3:4 留足视频号底栏角标 94px；9:16 居中 3:4 视窗内适当下沉避开下巴同时严格留在 safe_bottom (1680) 之内
        bottom_margin = 30 if aspect == "916" else 94
        ty = safe_bottom - bottom_margin - title_img.height
        canvas.alpha_composite(title_img, (tx, max(safe_top + 220, ty)))
        text_box = (tx, max(safe_top + 220, ty), tx + title_img.width, max(safe_top + 220, ty) + title_img.height)
        return canvas, {
            "mode": "template:scene-dual-blue",
            "template": "scene-dual-blue",
            "upscale_ratio": actual_scale,
            "text_side": "bottom",
            "mirrored": False,
            "rendered_text_box": text_box,
            "scene_box": scene_box,
            "bottom_clearance_ok": text_box[3] <= (safe_bottom - (20 if aspect == "916" else 60)),
        }

    # 4:3 / 16:9 横幅：模糊暗底 + 右侧原清实拍人像羽化 + 左侧「场景标题」与蓝白双行大字（全部 <= y=896）
    bg_dark = pal["bg_dark"]
    sw, sh = src_img.size
    bg_scale = max(w / max(1, sw), h / max(1, sh))
    bg_resized = src_img.convert("RGB").resize((int(sw * bg_scale), int(sh * bg_scale)), Image.Resampling.LANCZOS)
    bx0 = (bg_resized.width - w) // 2
    by0 = (bg_resized.height - h) // 2
    bg_blur = bg_resized.crop((bx0, by0, bx0 + w, by0 + h)).filter(ImageFilter.GaussianBlur(42))
    canvas = ImageEnhance.Brightness(bg_blur).enhance(0.28).convert("RGBA")
    canvas = Image.alpha_composite(canvas, Image.new("RGBA", (w, h), bg_dark + (182,)))

    # 原清人像靠右并左缘柔和羽化
    p_scale = min((w * 0.56) / max(1, sw), h / max(1, sh))
    pw, ph = max(1, int(round(sw * p_scale))), max(1, int(round(sh * p_scale)))
    sharp = src_img.convert("RGBA").resize((pw, ph), Image.Resampling.LANCZOS)
    feather_px = min(170, pw // 3)
    row = bytearray(pw)
    for x in range(pw):
        row[x] = int(255 * (x / feather_px)) if x < feather_px else 255
    mask = Image.frombytes("L", (pw, 1), bytes(row)).resize((pw, ph), Image.Resampling.NEAREST)
    sharp.putalpha(mask)
    canvas.alpha_composite(sharp, (w - pw, (h - ph) // 2))

    left_x = 76 if aspect == "169" else 56
    col_w = int(w * 0.54)
    scene_box = _draw_scene_title_card(
        canvas,
        scene_lines,
        x=left_x,
        y=66,
        max_width=col_w,
        palette=pal,
        line1_size=40 if aspect == "169" else 34,
        line2_size=34 if aspect == "169" else 30,
        preferred_path=pref_font,
    )
    title_lines = [(line1, 168 if aspect == "169" else 134, 64, pal["accent"], 0.095, 22)]
    if line2:
        title_lines.append((line2, 110 if aspect == "169" else 90, 52, pal["text_primary"], 0.095, 0))
    title_img = _render_tilted_title_block(
        title_lines,
        max_width=col_w,
        align="left",
        angle=-2.0,
        stroke_color=pal["stroke"],
        preferred_path=pref_font,
    )
    top_bound = (scene_box[3] + 44) if scene_box else 160
    ty = min(876 - title_img.height, max(top_bound, (top_bound + 876 - title_img.height) // 2))
    canvas.alpha_composite(title_img, (left_x, ty))
    text_box = (left_x, ty, left_x + title_img.width, ty + title_img.height)
    return canvas, {
        "mode": "template:scene-dual-blue",
        "template": "scene-dual-blue",
        "upscale_ratio": round(p_scale, 4),
        "text_side": "left",
        "mirrored": False,
        "rendered_text_box": text_box,
        "scene_box": scene_box,
        "bottom_clearance_ok": text_box[3] <= 896,
    }


# ============ 模板 2：poster-cutout-blue（备选 · 方案 E 手工川蓝白抠图海报） ============


def render_poster_cutout_blue(
    aspect: str,
    *,
    src_img: Any,
    cutout_img: Any | None,
    canvas_size: tuple[int, int],
    cover_spec: Mapping[str, Any],
    brand_profile: Mapping[str, Any] | None = None,
) -> tuple[Any, dict[str, Any]]:
    w, h = canvas_size
    pal = _resolve_palette(cover_spec, brand_profile)
    scene_lines, accent_lines, small_lines = _extract_scene_and_title(cover_spec)
    typo = (brand_profile or {}).get("typography") if isinstance(brand_profile, Mapping) else {}
    pref_font = (typo or {}).get("display_font_path") if isinstance(typo, Mapping) else None

    # 组织 2-3 行非对称标题：若提供 2 条 small_lines + 1 条 accent_lines → 白/巨蓝/白；若 1 条钩子+1 条答案 → 巨蓝/白
    if len(small_lines) >= 2:
        t_lines = [
            (small_lines[0], 106, 52, pal["text_primary"], 0.10, 16),
            (accent_lines[0], 210, 88, pal["accent"], 0.095, 14),
            (small_lines[1], 116, 56, pal["text_primary"], 0.10, 0),
        ]
    elif len(small_lines) == 1:
        t_lines = [
            (accent_lines[0], 196, 84, pal["accent"], 0.095, 16),
            (small_lines[0], 118, 56, pal["text_primary"], 0.10, 0),
        ]
    else:
        t_lines = [(accent_lines[0], 196, 84, pal["accent"], 0.095, 0)]

    ev_raw = cover_spec.get("evidence_image_path")
    ev_path = Path(str(ev_raw)) if ev_raw and Path(str(ev_raw)).is_file() else None
    portrait_source = cutout_img if cutout_img is not None else src_img

    cutout_glow_rgb = (84, 215, 255) if pal["accent"] == DEFAULT_BLUE_WHITE_PALETTE["accent"] else pal["accent"]

    if aspect in ("34", "916"):
        safe_top = (h - 1440) // 2 if aspect == "916" else 0
        safe_bottom = safe_top + 1440 if aspect == "916" else h
        canvas = _make_studio_blue_backdrop(
            w,
            h,
            cx=w * 0.68,
            cy=safe_top + 1440 * 0.74,
            rx=w * 0.58,
            ry=1440 * 0.44,
            bg_dark=pal["bg_dark"],
            accent=pal["accent"],
        )

        pill = _draw_solid_pill(
            scene_lines, font_size=34, max_width=w - 120, accent=pal["accent"], angle=-2.2, preferred_path=pref_font
        )
        pill_bottom = safe_top + 46
        if pill is not None:
            canvas.alpha_composite(pill, (58, safe_top + 42))
            pill_bottom = safe_top + 42 + pill.height

        title_img = _render_tilted_title_block(
            t_lines, max_width=w - 104, align="center", angle=-2.4, stroke_color=pal["stroke"], preferred_path=pref_font
        )
        tx = (w - title_img.width) // 2 - 10
        ty = pill_bottom + 24 if pill is not None else safe_top + 88

        # 根据标题实际底边自适应人像高度，确保多行场景胶囊时标题底边与人像头顶永远留出呼吸间距
        avail_port_h = max(560, min(725, (safe_bottom + 12) - (ty + title_img.height + 24)))
        if ev_path is not None:
            card = _make_evidence_card(ev_path, width=440, angle=6.5, accent=pal["accent"])
            canvas.alpha_composite(card, (46, safe_bottom - 548))

        port_layer, (pox, poy), actual_scale = _prepare_feathered_cutout(
            portrait_source, target_h=avail_port_h, glow_rgb=cutout_glow_rgb
        )
        px = w - (port_layer.width - pox) + 24
        py = safe_bottom - (port_layer.height - poy) + 8
        canvas.alpha_composite(port_layer, (px - pox, py - poy))
        canvas.alpha_composite(title_img, (tx, ty))
        text_box = (tx, ty, tx + title_img.width, ty + title_img.height)
        return canvas, {
            "mode": "template:poster-cutout-blue",
            "template": "poster-cutout-blue",
            "upscale_ratio": actual_scale,
            "text_side": "top",
            "mirrored": False,
            "rendered_text_box": text_box,
            "bottom_clearance_ok": True,
        }

    # 4:3 / 16:9 横版海报
    canvas = _make_studio_blue_backdrop(
        w,
        h,
        cx=w * 0.77,
        cy=h * 0.56,
        rx=w * 0.36,
        ry=h * 0.58,
        bg_dark=pal["bg_dark"],
        accent=pal["accent"],
    )
    if ev_path is not None:
        ev_w = 500 if aspect == "169" else 380
        card = _make_evidence_card(ev_path, width=ev_w, angle=-5.5, accent=pal["accent"])
        canvas.alpha_composite(card, (int(w * 0.49), 118))

    port_layer, (pox, poy), actual_scale = _prepare_feathered_cutout(
        portrait_source, target_h=int(h * 0.90), glow_rgb=cutout_glow_rgb
    )
    px = w - (port_layer.width - pox) + 24
    py = h - (port_layer.height - poy) + 8
    canvas.alpha_composite(port_layer, (px - pox, py - poy))

    left_x = 104 if aspect == "169" else 68
    col_w = int(w * (0.52 if aspect == "169" else 0.54))
    pill = _draw_solid_pill(
        scene_lines,
        font_size=42 if aspect == "169" else 34,
        max_width=col_w,
        accent=pal["accent"],
        angle=-2.0,
        preferred_path=pref_font,
    )
    if pill is not None:
        canvas.alpha_composite(pill, (left_x, 68))

    title_img = _render_tilted_title_block(
        t_lines, max_width=col_w, align="left", angle=-2.2, stroke_color=pal["stroke"], preferred_path=pref_font
    )
    ty = 204 if pill is not None else 118
    ty = min(876 - title_img.height, ty)
    canvas.alpha_composite(title_img, (left_x, ty))
    text_box = (left_x, ty, left_x + title_img.width, ty + title_img.height)
    return canvas, {
        "mode": "template:poster-cutout-blue",
        "template": "poster-cutout-blue",
        "upscale_ratio": actual_scale,
        "text_side": "left",
        "mirrored": False,
        "rendered_text_box": text_box,
        "bottom_clearance_ok": text_box[3] <= 896,
    }


def render_template_aspect(
    template_id: str,
    aspect: str,
    *,
    src_img: Any,
    cutout_img: Any | None,
    canvas_size: tuple[int, int],
    cover_spec: Mapping[str, Any],
    brand_profile: Mapping[str, Any] | None = None,
    face_bbox_norm: Sequence[float] | None = None,
) -> tuple[Any, dict[str, Any]]:
    tid = str(template_id or "").strip().lower()
    if tid == "scene-dual-blue":
        return render_scene_dual_blue(
            aspect,
            src_img=src_img,
            canvas_size=canvas_size,
            cover_spec=cover_spec,
            brand_profile=brand_profile,
            face_bbox_norm=face_bbox_norm,
        )
    if tid == "poster-cutout-blue":
        return render_poster_cutout_blue(
            aspect,
            src_img=src_img,
            cutout_img=cutout_img,
            canvas_size=canvas_size,
            cover_spec=cover_spec,
            brand_profile=brand_profile,
        )
    raise ValueError(f"未知封面风格模板: {template_id!r}（可选: {', '.join(SUPPORTED_TEMPLATES)}）")
