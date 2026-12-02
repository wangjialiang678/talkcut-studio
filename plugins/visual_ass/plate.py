from __future__ import annotations

import hashlib
import math
import os
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

try:
    from .palette import parse_hex_color, parse_rgba_color
except ImportError:  # 直接作为脚本目录运行或单文件加载时兼容
    from palette import parse_hex_color, parse_rgba_color  # type: ignore[no-redef]


# ============ 平台遮挡安全区预设（严格对齐 03-polish-motion-sfx-cover.md §1.2.1） ============


@dataclass(frozen=True)
class SafeZoneSpec:
    name: str
    width: int
    height: int
    top_px: int
    bottom_px: int  # 距底边禁区高度（禁区为 y > height - bottom_px）
    left_px: int
    right_px: int  # 距右边安全边距
    right_rail_x: int | None  # 右侧交互图标栏禁区起始 x（None 表示无）
    right_rail_y_min: int | None
    right_rail_y_max: int | None

    @property
    def bottom_limit_y(self) -> int:
        return self.height - self.bottom_px

    @property
    def safe_width(self) -> int:
        return max(64, self.width - self.left_px - self.right_px)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "width": self.width,
            "height": self.height,
            "top_px": self.top_px,
            "bottom_px": self.bottom_px,
            "left_px": self.left_px,
            "right_px": self.right_px,
            "bottom_limit_y": self.bottom_limit_y,
            "right_rail_x": self.right_rail_x,
            "right_rail_y_min": self.right_rail_y_min,
            "right_rail_y_max": self.right_rail_y_max,
        }


SAFE_ZONE_PRESETS: dict[str, SafeZoneSpec] = {
    "universal_cn": SafeZoneSpec(
        name="universal_cn",
        width=1080,
        height=1920,
        top_px=168,
        bottom_px=290,  # y > 1630
        left_px=64,
        right_px=64,
        right_rail_x=920,
        right_rail_y_min=760,
        right_rail_y_max=1630,
    ),
    "wechat_channels": SafeZoneSpec(
        name="wechat_channels",
        width=1080,
        height=1920,
        top_px=160,
        bottom_px=260,  # y > 1660
        left_px=56,
        right_px=56,
        right_rail_x=940,
        right_rail_y_min=860,
        right_rail_y_max=1660,
    ),
    "douyin": SafeZoneSpec(
        name="douyin",
        width=1080,
        height=1920,
        top_px=168,
        bottom_px=300,  # y > 1620
        left_px=64,
        right_px=64,
        right_rail_x=920,
        right_rail_y_min=760,
        right_rail_y_max=1620,
    ),
    "xiaohongshu": SafeZoneSpec(
        name="xiaohongshu",
        width=1080,
        height=1920,
        top_px=152,
        bottom_px=260,  # y > 1660
        left_px=56,
        right_px=56,
        right_rail_x=930,
        right_rail_y_min=880,
        right_rail_y_max=1660,
    ),
    "archive_clean": SafeZoneSpec(
        name="archive_clean",
        width=1080,
        height=1920,
        top_px=80,
        bottom_px=60,  # y > 1860
        left_px=48,
        right_px=48,
        right_rail_x=None,
        right_rail_y_min=None,
        right_rail_y_max=None,
    ),
    "landscape_169": SafeZoneSpec(
        name="landscape_169",
        width=1920,
        height=1080,
        top_px=32,
        bottom_px=92,  # y > 988
        left_px=96,
        right_px=96,
        right_rail_x=1824,
        right_rail_y_min=0,
        right_rail_y_max=1080,
    ),
}


@dataclass(frozen=True)
class FadeConfig:
    top_solid_end: int
    top_fade_end: int
    top_alpha_max: int
    top_exp: float
    bottom_fade_start: int
    bottom_solid_start: int
    bottom_alpha_max: int
    bottom_exp: float


@dataclass(frozen=True)
class LayoutSpec:
    mode: str
    aspect_ratio: str  # "9x16" | "16x9"
    width: int
    height: int
    main_rect: tuple[int, int, int, int]
    nav_text_y: int
    nav_bar_y: int
    nav_bar_h: int
    nav_x_left: int
    nav_x_right: int
    show_top_title_default: bool
    title_y: int | None
    title_size: int
    subtitle_y: int | None
    subtitle_size: int
    desc_y: int | None
    desc_size: int
    footer_y: int | None
    footer_size: int
    caption_x: int
    caption_y: int
    caption_max_w: int
    caption_size: int
    caption_outline: float
    caption_shadow: float
    fade: FadeConfig
    safe_zone: SafeZoneSpec

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "aspect_ratio": self.aspect_ratio,
            "width": self.width,
            "height": self.height,
            "main_rect": list(self.main_rect),
            "nav": {
                "text_y": self.nav_text_y,
                "bar_y": self.nav_bar_y,
                "bar_h": self.nav_bar_h,
                "x_left": self.nav_x_left,
                "x_right": self.nav_x_right,
            },
            "caption": {
                "x": self.caption_x,
                "y": self.caption_y,
                "max_w": self.caption_max_w,
                "size": self.caption_size,
                "outline": self.caption_outline,
                "shadow": self.caption_shadow,
            },
            "safe_zone": self.safe_zone.to_dict(),
        }


# 精确元素坐标矩阵（对齐 03-polish-motion-sfx-cover.md §1.2.2 与 Sprint 3 刘擎原片 1:1 视觉基准）
LAYOUT_PRESETS: dict[str, LayoutSpec] = {
    "wide_in_vertical": LayoutSpec(
        mode="wide_in_vertical",
        aspect_ratio="9x16",
        width=1080,
        height=1920,
        main_rect=(0, 620, 1080, 608),
        nav_text_y=180,
        nav_bar_y=208,
        nav_bar_h=8,
        nav_x_left=40,
        nav_x_right=1040,
        show_top_title_default=True,
        title_y=286,
        title_size=64,
        subtitle_y=372,
        subtitle_size=68,
        desc_y=468,
        desc_size=28,
        footer_y=None,
        footer_size=26,
        caption_x=540,
        caption_y=1420,
        caption_max_w=936,
        caption_size=88,
        caption_outline=3.2,
        caption_shadow=2.2,
        fade=FadeConfig(
            top_solid_end=480,
            top_fade_end=640,
            top_alpha_max=255,
            top_exp=1.7,
            bottom_fade_start=1210,
            bottom_solid_start=1460,
            bottom_alpha_max=255,
            bottom_exp=1.4,
        ),
        safe_zone=SAFE_ZONE_PRESETS["universal_cn"],
    ),
    "portrait_full": LayoutSpec(
        mode="portrait_full",
        aspect_ratio="9x16",
        width=1080,
        height=1920,
        main_rect=(0, 0, 1080, 1920),
        nav_text_y=80,
        nav_bar_y=108,
        nav_bar_h=8,
        nav_x_left=40,
        nav_x_right=1040,
        show_top_title_default=False,
        title_y=148,
        title_size=74,
        subtitle_y=308,
        subtitle_size=36,
        desc_y=None,
        desc_size=28,
        footer_y=None,
        footer_size=26,
        caption_x=540,
        caption_y=1480,
        caption_max_w=936,
        caption_size=88,
        caption_outline=3.2,
        caption_shadow=2.2,
        fade=FadeConfig(
            top_solid_end=170,
            top_fade_end=340,
            top_alpha_max=175,
            top_exp=1.6,
            bottom_fade_start=1320,
            bottom_solid_start=1680,
            bottom_alpha_max=210,
            bottom_exp=1.5,
        ),
        safe_zone=SAFE_ZONE_PRESETS["universal_cn"],
    ),
    "archive_clean": LayoutSpec(
        mode="archive_clean",
        aspect_ratio="9x16",
        width=1080,
        height=1920,
        main_rect=(0, 656, 1080, 608),
        nav_text_y=111,
        nav_bar_y=150,
        nav_bar_h=6,
        nav_x_left=40,
        nav_x_right=1040,
        show_top_title_default=True,
        title_y=218,
        title_size=66,
        subtitle_y=316,
        subtitle_size=72,
        desc_y=425,
        desc_size=29,
        footer_y=1825,
        footer_size=27,
        caption_x=540,
        caption_y=1660,
        caption_max_w=936,
        caption_size=74,
        caption_outline=3.0,
        caption_shadow=2.0,
        fade=FadeConfig(
            top_solid_end=380,
            top_fade_end=550,
            top_alpha_max=255,
            top_exp=1.7,
            bottom_fade_start=1280,
            bottom_solid_start=1670,
            bottom_alpha_max=255,
            bottom_exp=1.4,
        ),
        safe_zone=SAFE_ZONE_PRESETS["archive_clean"],
    ),
    "landscape_169": LayoutSpec(
        mode="landscape_169",
        aspect_ratio="16x9",
        width=1920,
        height=1080,
        main_rect=(0, 0, 1920, 1080),
        nav_text_y=46,
        nav_bar_y=72,
        nav_bar_h=6,
        nav_x_left=60,
        nav_x_right=1860,
        show_top_title_default=False,
        title_y=106,
        title_size=62,
        subtitle_y=184,
        subtitle_size=30,
        desc_y=None,
        desc_size=28,
        footer_y=None,
        footer_size=26,
        caption_x=960,
        caption_y=975,
        caption_max_w=1560,
        caption_size=70,
        caption_outline=3.2,
        caption_shadow=2.2,
        fade=FadeConfig(
            top_solid_end=40,
            top_fade_end=155,
            top_alpha_max=165,
            top_exp=1.6,
            bottom_fade_start=810,
            bottom_solid_start=1080,
            bottom_alpha_max=195,
            bottom_exp=1.5,
        ),
        safe_zone=SAFE_ZONE_PRESETS["landscape_169"],
    ),
}


DEFAULT_SAFE_AREA_9_16: dict[str, float] = {
    "x_min": 0.05,
    "x_max": 0.85,
    "y_min": 0.08,
    "y_max": 0.78,
}

VALID_TITLE_APPEAR_SECTIONS: frozenset[str] = frozenset({"opening", "body", "never"})
VALID_PROGRESS_BAR_APPEAR_SECTIONS: frozenset[str] = frozenset({"opening", "body", "never"})
VALID_SAFE_AREA_POLICIES: frozenset[str] = frozenset({"clamp", "strict"})


class SafeAreaViolationError(ValueError):
    """显式坐标超出 9:16 像素级安全区且策略为 strict 时抛出。"""

    code = "SAFE_AREA_VIOLATION"

    def __init__(self, *, field: str, axis: str, value: int, min_px: int, max_px: int) -> None:
        self.field = field
        self.axis = axis
        self.value = value
        self.min_px = min_px
        self.max_px = max_px
        super().__init__(
            f"{self.code}: 字段 {field!r} 的 {axis}={value}px 越过安全区 [{min_px}, {max_px}]px"
        )


def normalize_safe_area_9_16(
    raw: Mapping[str, Any] | None = None,
    *,
    caption_bottom_limit_y: int | None = None,
) -> dict[str, float]:
    """归一化 9:16 安全区。统一字幕的下沿按当前平台底栏计算。"""

    limits = dict(DEFAULT_SAFE_AREA_9_16)
    if caption_bottom_limit_y is not None:
        limits["y_max"] = caption_bottom_limit_y / 1920
    merged = dict(limits)
    if isinstance(raw, Mapping):
        for key in ("x_min", "x_max", "y_min", "y_max"):
            if key in raw and raw[key] is not None:
                val = raw[key]
                if isinstance(val, bool) or not isinstance(val, (int, float)):
                    raise ValueError(f"无效 safe_area_9_16.{key}: 必须为有限数值，当前为 {val!r}")
                fval = float(val)
                if not math.isfinite(fval):
                    raise ValueError(f"无效 safe_area_9_16.{key}: 不能为 NaN/Inf")
                # 旧风格包的默认 0.78 仍用于上部视觉元素，字幕采用平台底栏上沿。
                if key != "y_max" or caption_bottom_limit_y is None or fval != DEFAULT_SAFE_AREA_9_16["y_max"]:
                    merged[key] = fval

    x_min, x_max = merged["x_min"], merged["x_max"]
    y_min, y_max = merged["y_min"], merged["y_max"]
    if not (0.0 <= x_min < x_max <= 1.0):
        raise ValueError(f"无效 safe_area_9_16 水平范围: x_min={x_min}, x_max={x_max}")
    if not (0.0 <= y_min < y_max <= 1.0):
        raise ValueError(f"无效 safe_area_9_16 垂直范围: y_min={y_min}, y_max={y_max}")

    # 与平台硬安全区求交，绝不允许自定义 safe_area 放宽超出 9:16 平台互动栏红线
    inter_x_min = max(DEFAULT_SAFE_AREA_9_16["x_min"], x_min)
    inter_x_max = min(DEFAULT_SAFE_AREA_9_16["x_max"], x_max)
    inter_y_min = max(DEFAULT_SAFE_AREA_9_16["y_min"], y_min)
    inter_y_max = min(limits["y_max"], y_max)
    if inter_x_min >= inter_x_max:
        raise SafeAreaViolationError(
            field="safe_area_9_16",
            axis="x",
            value=int(round(x_min * 1080)),
            min_px=int(math.ceil(DEFAULT_SAFE_AREA_9_16["x_min"] * 1080)),
            max_px=int(math.floor(DEFAULT_SAFE_AREA_9_16["x_max"] * 1080)),
        )
    if inter_y_min >= inter_y_max:
        raise SafeAreaViolationError(
            field="safe_area_9_16",
            axis="y",
            value=int(round(y_min * 1920)),
            min_px=int(math.ceil(DEFAULT_SAFE_AREA_9_16["y_min"] * 1920)),
            max_px=int(math.floor(DEFAULT_SAFE_AREA_9_16["y_max"] * 1920)),
        )
    return {
        "x_min": inter_x_min,
        "x_max": inter_x_max,
        "y_min": inter_y_min,
        "y_max": inter_y_max,
    }


def safe_area_to_pixels(
    safe_area: Mapping[str, float],
    width: int,
    height: int,
) -> tuple[int, int, int, int]:
    """将归一化比例安全区转为严格向内取整的像素边界 (x_min_px, x_max_px, y_min_px, y_max_px)。"""

    x_min_px = max(0, int(math.ceil(float(safe_area["x_min"]) * width)))
    x_max_px = min(width, int(math.floor(float(safe_area["x_max"]) * width)))
    y_min_px = max(0, int(math.ceil(float(safe_area["y_min"]) * height)))
    y_max_px = min(height, int(math.floor(float(safe_area["y_max"]) * height)))
    return x_min_px, x_max_px, y_min_px, y_max_px


class TitleOverflowError(ValueError):
    """标题在缩放到最小比例（0.78x）后依然超过平台安全宽度时抛出。"""

    code = "TITLE_EXCEEDS_SAFE_WIDTH"

    def __init__(
        self,
        *,
        field: str,
        text: str,
        measured_width: float,
        max_width: int,
        min_font_size: int,
        suggested_max_chars: int,
    ) -> None:
        self.field = field
        self.text = text
        self.measured_width = round(measured_width, 1)
        self.max_width = max_width
        self.min_font_size = min_font_size
        self.suggested_max_chars = suggested_max_chars
        super().__init__(
            f"{self.code}: 字段 {field!r} 文案 {text!r} 在最小字号 {min_font_size}px 下宽度 "
            f"{self.measured_width}px 超过安全宽 {max_width}px，建议精简至 ≤{suggested_max_chars} 字"
        )


def _coerce_font_size(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    fval = float(value)
    if not math.isfinite(fval):
        return None
    ival = int(round(fval))
    if ival < 12 or ival > 180:
        return None
    return ival


def _pick_font_size(
    keys: Sequence[str],
    sources: Sequence[Mapping[str, Any] | None],
    default: int,
) -> int:
    for src in sources:
        if not isinstance(src, Mapping):
            continue
        for key in keys:
            if key in src:
                parsed = _coerce_font_size(src[key])
                if parsed is not None:
                    return parsed
    return default


def resolve_font_sizes(
    base: LayoutSpec,
    *,
    brand_profile: Mapping[str, Any] | None = None,
    typography: Mapping[str, Any] | None = None,
    font_sizes: Mapping[str, Any] | None = None,
) -> dict[str, int]:
    """统一解析顶标/副标/字幕字号（优先级：`font_sizes` > `typography` > `brand_profile.typography` > 布局默认）。"""

    brand_typo = (
        brand_profile.get("typography")
        if isinstance(brand_profile, Mapping) and isinstance(brand_profile.get("typography"), Mapping)
        else None
    )
    sources: list[Mapping[str, Any] | None] = [font_sizes, typography, brand_typo]

    if base.aspect_ratio == "16x9":
        title_keys = ("title_size_16_9", "title_size_16x9", "title_size", "title")
        caption_keys = (
            "subtitle_size_16_9",
            "subtitle_size_16x9",
            "caption_size_16_9",
            "caption_size_16x9",
            "caption_size",
            "caption",
        )
        subhead_keys = ("subhead_size_16_9", "subhead_size_16x9", "subtitle_top_size", "subtitle")
    else:
        title_keys = ("title_size_9_16", "title_size_9x16", "title_size", "title")
        caption_keys = (
            "subtitle_size_9_16",
            "subtitle_size_9x16",
            "caption_size_9_16",
            "caption_size_9x16",
            "caption_size",
            "caption",
        )
        subhead_keys = ("subhead_size_9_16", "subhead_size_9x16", "subtitle_top_size", "subtitle")

    return {
        "title_size": _pick_font_size(title_keys, sources, base.title_size),
        "subtitle_size": _pick_font_size(subhead_keys, sources, base.subtitle_size),
        "caption_size": _pick_font_size(caption_keys, sources, base.caption_size),
        "desc_size": _pick_font_size(("desc_size", "descriptor_size", "descriptor"), sources, base.desc_size),
        "footer_size": _pick_font_size(("footer_size", "footer"), sources, base.footer_size),
    }


def resolve_layout(
    layout_mode: str = "wide_in_vertical",
    *,
    safe_zone_preset: str | None = None,
    brand_profile: Mapping[str, Any] | None = None,
    typography: Mapping[str, Any] | None = None,
    font_sizes: Mapping[str, Any] | None = None,
    safe_area_9_16: Mapping[str, Any] | None = None,
    safe_area_policy: str = "clamp",
    uniform_subtitle_lock: bool | None = None,
    warnings: list[str] | None = None,
) -> LayoutSpec:
    """解析布局规格，融合安全区预设、v3 `safe_area_9_16` 硬锁、`typography`/`font_sizes` 与 `brand_profile` 覆盖。"""

    if layout_mode not in LAYOUT_PRESETS:
        valid = ", ".join(sorted(LAYOUT_PRESETS))
        raise ValueError(f"未知布局模式 {layout_mode!r}，允许范围 [{valid}]")
    if safe_area_policy not in VALID_SAFE_AREA_POLICIES:
        raise ValueError(
            f"未知 safe_area_policy {safe_area_policy!r}，允许范围 {sorted(VALID_SAFE_AREA_POLICIES)}"
        )

    base = LAYOUT_PRESETS[layout_mode]

    # 选择安全区预设
    if safe_zone_preset is not None:
        if safe_zone_preset not in SAFE_ZONE_PRESETS:
            valid_sz = ", ".join(sorted(SAFE_ZONE_PRESETS))
            raise ValueError(f"未知安全区预设 {safe_zone_preset!r}，允许范围 [{valid_sz}]")
        safe_zone = SAFE_ZONE_PRESETS[safe_zone_preset]
    else:
        safe_zone = base.safe_zone

    nav_text_y = base.nav_text_y
    nav_bar_y = base.nav_bar_y
    nav_x_left = base.nav_x_left
    nav_x_right = base.nav_x_right
    caption_x = base.caption_x
    caption_y = base.caption_y
    caption_max_w = base.caption_max_w
    title_y = base.title_y
    explicit_subtitle_y = False
    typo = typography if isinstance(typography, Mapping) else {}
    uniform_portrait = base.aspect_ratio == "9x16" and (
        typo.get("uniform_subtitle_lock", True) if uniform_subtitle_lock is None else uniform_subtitle_lock
    )

    if isinstance(brand_profile, Mapping):
        sz_map = brand_profile.get("safe_zones")
        if isinstance(sz_map, Mapping):
            aspect_sz = sz_map.get(base.aspect_ratio)
            if isinstance(aspect_sz, Mapping):
                # 仅在显式提供且与当前构图模式语义兼容时覆盖：
                # default_brand_profile 的 9x16 默认值 (progress_bar_y_px=218, title_y_px=286, subtitle_y_px=1510)
                # 面向旧版 wide_in_vertical 上下留黑构图，严禁将全屏竖屏 portrait_full 的顶栏/顶标压进人脸区！
                if isinstance(aspect_sz.get("subtitle_y_px"), int):
                    sub_y_cand = int(aspect_sz["subtitle_y_px"])
                    if not (base.mode == "portrait_full" and sub_y_cand == 1510):
                        caption_y = sub_y_cand
                        explicit_subtitle_y = True
                if isinstance(aspect_sz.get("progress_bar_y_px"), int):
                    pb_y_cand = int(aspect_sz["progress_bar_y_px"])
                    if base.mode != "portrait_full" or pb_y_cand <= 150:
                        nav_bar_y = pb_y_cand
                        nav_text_y = max(20, nav_bar_y - (base.nav_bar_y - base.nav_text_y))
                if isinstance(aspect_sz.get("title_y_px"), int) and title_y is not None:
                    ty_cand = int(aspect_sz["title_y_px"])
                    if base.mode == "portrait_full":
                        if nav_bar_y + base.nav_bar_h + 20 <= ty_cand <= 200:
                            title_y = ty_cand
                    elif base.mode == "landscape_169":
                        # 16:9 顶标绝不与顶部进度条碰撞，至少留 24px 呼吸间距
                        if ty_cand >= nav_bar_y + base.nav_bar_h + 24:
                            title_y = ty_cand
                    else:
                        title_y = ty_cand

    if uniform_portrait:
        caption_y = int(typo.get("subtitle_y_9_16", 1620))
        explicit_subtitle_y = "subtitle_y_9_16" in typo

    if isinstance(brand_profile, Mapping):
        sub_style = brand_profile.get("subtitle_style")
        if isinstance(sub_style, Mapping):
            if sub_style.get("progress_bar_position") == "above_subtitle":
                # 若品牌声明进度条置于字幕上方且 safe_zones 未覆写到顶部区，对齐字幕上方
                if nav_bar_y < caption_y - 260:
                    nav_bar_y = max(safe_zone.top_px + 48, caption_y - 110)
                    nav_text_y = nav_bar_y - 34

    resolved_sizes = resolve_font_sizes(
        replace(base, caption_size=62) if uniform_portrait else base,
        brand_profile=brand_profile,
        typography=typography,
        font_sizes=font_sizes,
    )
    title_size = resolved_sizes["title_size"]
    subtitle_size = resolved_sizes["subtitle_size"]
    caption_size = resolved_sizes["caption_size"]
    desc_size = resolved_sizes["desc_size"]
    footer_size = resolved_sizes["footer_size"]

    # 竖屏底栏限定字幕锚点。旧版模式额外预留 40px，统一模式由 ASS 校验描边与底盒。
    if base.aspect_ratio == "9x16":
        caption_y = min(caption_y, safe_zone.bottom_limit_y - (0 if uniform_portrait else 40))

    # v3 / Sprint 3 9:16 像素级安全区校验：
    # - 统一字幕以下方平台安全区为界，旧模式沿用 [0.08, 0.78]；
    # - 水平方向：默认标准 safe_area (x_min<=0.05, x_max>=0.85) 下，居中字幕使用左右对称留白 MarginL=72 / MarginR=72 (center_x=540)，
    #   仅当调用方显式收窄自定义水平 safe_area 时才按自定义水平边界夹紧；
    # - 顶部区域 (y < 0.25) 视频号无右侧交互按钮遮挡，严禁拿 x_max=0.85 裁剪顶部章节进度条宽度。
    if base.aspect_ratio == "9x16" and (safe_area_9_16 is not None or base.mode != "archive_clean"):
        norm_sa = normalize_safe_area_9_16(
            safe_area_9_16,
            caption_bottom_limit_y=safe_zone.bottom_limit_y if uniform_portrait else None,
        )
        x_min_px, x_max_px, y_min_px, y_max_px = safe_area_to_pixels(norm_sa, base.width, base.height)
        sa_width = x_max_px - x_min_px
        sa_height = y_max_px - y_min_px
        if sa_width <= 8 or sa_height <= 8:
            raise SafeAreaViolationError(
                field="safe_area_9_16",
                axis="x" if sa_width <= 8 else "y",
                value=x_max_px if sa_width <= 8 else y_max_px,
                min_px=x_min_px if sa_width <= 8 else y_min_px,
                max_px=x_max_px if sa_width <= 8 else y_max_px,
            )

        custom_narrow_x = bool(
            isinstance(safe_area_9_16, Mapping)
            and (
                norm_sa["x_min"] > DEFAULT_SAFE_AREA_9_16["x_min"] + 1e-6
                or norm_sa["x_max"] < DEFAULT_SAFE_AREA_9_16["x_max"] - 1e-6
            )
        )
        if custom_narrow_x:
            if caption_max_w > sa_width:
                caption_max_w = sa_width
            half_w = caption_max_w // 2
            if caption_x - half_w < x_min_px:
                caption_x = x_min_px + half_w
            if caption_x + half_w > x_max_px:
                caption_x = max(x_min_px + half_w, x_max_px - half_w)
        else:
            # 标准 9:16 居中字幕：左右对称留白 72px，中心精确锁死 x = 540
            sym_margin = 72
            sym_max_w = max(64, base.width - 2 * sym_margin)
            caption_max_w = min(caption_max_w, sym_max_w)
            caption_x = base.width // 2

        if caption_y < y_min_px or caption_y > y_max_px:
            if explicit_subtitle_y and safe_area_policy == "strict":
                raise SafeAreaViolationError(
                    field="caption",
                    axis="y",
                    value=caption_y,
                    min_px=y_min_px,
                    max_px=y_max_px,
                )
            old_y = caption_y
            caption_y = max(y_min_px, min(y_max_px, caption_y))
            if warnings is not None and old_y != caption_y:
                warnings.append(
                    f"WARN: safe_area_clamped: caption_y={old_y} clamped to {caption_y} ([{y_min_px}, {y_max_px}])"
                )

        if safe_area_9_16 is not None and nav_bar_y >= int(base.height * 0.25):
            nav_x_left = max(nav_x_left, x_min_px)
            nav_x_right = min(nav_x_right, x_max_px)

    return LayoutSpec(
        mode=base.mode,
        aspect_ratio=base.aspect_ratio,
        width=base.width,
        height=base.height,
        main_rect=base.main_rect,
        nav_text_y=nav_text_y,
        nav_bar_y=nav_bar_y,
        nav_bar_h=base.nav_bar_h,
        nav_x_left=nav_x_left,
        nav_x_right=nav_x_right,
        show_top_title_default=base.show_top_title_default,
        title_y=title_y,
        title_size=title_size,
        subtitle_y=base.subtitle_y,
        subtitle_size=subtitle_size,
        desc_y=base.desc_y,
        desc_size=desc_size,
        footer_y=base.footer_y,
        footer_size=footer_size,
        caption_x=caption_x,
        caption_y=caption_y,
        caption_max_w=caption_max_w,
        caption_size=caption_size,
        caption_outline=base.caption_outline,
        caption_shadow=base.caption_shadow,
        fade=base.fade,
        safe_zone=safe_zone,
    )


def compute_progress_backing_strip_box(
    layout: LayoutSpec,
    *,
    safe_bounds: tuple[int, int, int, int] | None = None,
) -> tuple[int, int, int, int]:
    """计算无顶黑模式（scrim_enabled=False）下包覆金色章节进度条的深灰半透明衬条坐标 `(x0, y0, x1, y1)`。

    - 9:16 竖屏：全宽居中对称（`center_x=540`），背景条高 `76px`，顶部区域 (`y < 0.25`) 严禁被 `x_max=0.85` 裁切；
    - 16:9 横屏：全宽对称大气，高度严格控制在 `48–64px` 之间，绝不压脸。
    """

    in_top_zone = layout.nav_bar_y < int(layout.height * 0.25)
    if layout.aspect_ratio == "9x16":
        target_h = 76
        min_h, max_h = 72, 80
        raw_y0 = max(0, layout.nav_text_y - 32)
        raw_y1 = min(layout.height, layout.nav_bar_y + layout.nav_bar_h + 8)
        height = raw_y1 - raw_y0
        if height < min_h:
            pad = target_h - height
            raw_y0 = max(0, raw_y0 - pad // 2)
            raw_y1 = min(layout.height, raw_y0 + target_h)
        elif height > max_h:
            raw_y0 = max(0, raw_y1 - target_h)
        x0 = max(0, layout.nav_x_left - 16)
        x1 = min(layout.width, layout.nav_x_right + 16)
    else:
        min_h, max_h = 48, 64
        raw_y0 = max(0, layout.nav_text_y - 26)
        raw_y1 = min(layout.height, layout.nav_bar_y + layout.nav_bar_h + 6)
        height = raw_y1 - raw_y0
        if height < min_h:
            pad = min_h - height
            raw_y0 = max(0, raw_y0 - pad // 2)
            raw_y1 = min(layout.height, raw_y0 + min_h)
        elif height > max_h:
            raw_y0 = max(0, raw_y1 - max_h)
        x0 = max(0, layout.nav_x_left - 18)
        x1 = min(layout.width, layout.nav_x_right + 18)

    if safe_bounds is not None and not in_top_zone:
        sx0, sx1, sy0, sy1 = safe_bounds
        x0 = max(sx0, x0)
        x1 = min(sx1, x1)
        if raw_y0 < sy0:
            raw_y0 = sy0
        if raw_y1 > sy1:
            raw_y1 = sy1
        if raw_y1 - raw_y0 > max_h:
            raw_y0 = max(sy0, raw_y1 - max_h)
    return x0, raw_y0, max(x0 + 8, x1), max(raw_y0 + 8, raw_y1)


def compute_chapter_segments(chapter_count: int, x_left: int, x_right: int) -> list[tuple[int, int]]:
    """计算 1..6 章进度条各分段精确 (x_i, seg_w) 像素坐标（供底图底槽与 ASS 进度条共用）。"""

    if chapter_count <= 0:
        return []
    total_w = x_right - x_left
    if total_w <= 0:
        raise ValueError(f"无效进度条水平范围: [{x_left}, {x_right}]")
    gap = 24 if chapter_count <= 3 else (16 if chapter_count == 4 else 10)
    seg_w = math.floor((total_w - gap * (chapter_count - 1)) / chapter_count)
    if seg_w <= 8:
        raise ValueError(f"章节数 {chapter_count} 过多，单段宽度仅 {seg_w}px")
    return [(x_left + i * (seg_w + gap), seg_w) for i in range(chapter_count)]


# 跨平台清晰粗体中文字体探测表（优先 macOS 清晰 Semibold/Bold 粗体，不硬编码个人绝对路径）
_SYSTEM_FONT_CANDIDATES: tuple[str, ...] = (
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/System/Library/Fonts/Supplemental/Songti.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSerifCJK-Bold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/System/Library/Fonts/STHeiti Light.ttc",
    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
    "/Library/Fonts/Arial Unicode.ttf",
)

_SERIF_FONT_CANDIDATES: tuple[str, ...] = (
    "/System/Library/Fonts/Supplemental/Songti.ttc",
    "/usr/share/fonts/opentype/noto/NotoSerifCJK-Bold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc",
)

_MACOS_PINGFANG_CACHE: tuple[Path, ...] | None = None
_TTC_INDEX_CACHE: dict[tuple[str, bool, str], int] = {}


def _discover_macos_pingfang_fonts() -> tuple[Path, ...]:
    """动态发现 macOS 系统 PingFang.ttc（含 Sequoia/Tahoe MobileAsset AssetsV2 目录）。"""

    global _MACOS_PINGFANG_CACHE
    if _MACOS_PINGFANG_CACHE is not None:
        return _MACOS_PINGFANG_CACHE

    found: list[Path] = []
    direct = Path("/System/Library/Fonts/PingFang.ttc")
    if direct.is_file():
        found.append(direct)

    assets_v2 = Path("/System/Library/AssetsV2")
    if assets_v2.is_dir():
        try:
            for cand in sorted(assets_v2.glob("com_apple_MobileAsset_Font*/*/AssetData/PingFang*.ttc")):
                if cand.is_file() and cand not in found:
                    found.append(cand)
        except OSError:
            pass

    _MACOS_PINGFANG_CACHE = tuple(found)
    return _MACOS_PINGFANG_CACHE


def _match_font_by_family_name(family_name: str) -> Path | None:
    norm = family_name.strip().lower()
    if not norm:
        return None
    if any(tok in norm for tok in ("pingfang", "苹方")):
        for pf in _discover_macos_pingfang_fonts():
            if pf.is_file():
                return pf
    if any(tok in norm for tok in ("songti", "stsong", "宋体", "serif", "思源宋体", "notoserif")):
        for cand in _SERIF_FONT_CANDIDATES:
            p = Path(cand)
            if p.is_file():
                return p
    if any(tok in norm for tok in ("hiragino", "冬青")):
        p = Path("/System/Library/Fonts/Hiragino Sans GB.ttc")
        if p.is_file():
            return p
    if any(tok in norm for tok in ("stheiti", "heiti", "黑体")):
        p = Path("/System/Library/Fonts/STHeiti Medium.ttc")
        if p.is_file():
            return p
    return None


def find_system_font(
    preferred: str | Path | Sequence[str] | None = None,
    *,
    font_family: str | None = None,
    prefer_serif: bool = False,
) -> Path | None:
    """定位本机可用的清晰粗体 CJK TrueType/OpenType 字体文件（支持显式路径、字体族名与 macOS AssetsV2 探测）。"""

    if isinstance(preferred, Path) and preferred.is_file():
        return preferred
    if isinstance(preferred, str) and preferred.strip():
        p = Path(preferred).expanduser()
        if p.is_file():
            return p
        by_fam = _match_font_by_family_name(preferred)
        if by_fam is not None:
            return by_fam
    elif isinstance(preferred, Sequence):
        for item in preferred:
            item_s = str(item).strip()
            if not item_s:
                continue
            p = Path(item_s).expanduser()
            if p.is_file():
                return p
            by_fam = _match_font_by_family_name(item_s)
            if by_fam is not None:
                return by_fam

    if isinstance(font_family, str) and font_family.strip():
        by_fam = _match_font_by_family_name(font_family)
        if by_fam is not None:
            return by_fam

    if prefer_serif:
        for cand in _SERIF_FONT_CANDIDATES:
            p = Path(cand)
            if p.is_file():
                return p

    # 优先清晰粗体链：PingFang SC (含 AssetsV2) -> STHeiti Medium -> Hiragino Sans GB (W6) -> Songti SC (Bold)
    for pf in _discover_macos_pingfang_fonts():
        if pf.is_file():
            return pf

    for candidate in _SYSTEM_FONT_CANDIDATES:
        p = Path(candidate)
        if p.is_file():
            return p
    return None


def resolve_ttc_font_index(
    font_path: Path,
    *,
    prefer_bold: bool = True,
    preferred_family: str | None = None,
) -> int:
    """为 `.ttc`/`.otc` 多字重字体集合自动挑选最清晰的简体粗体索引（如 PingFang SC Semibold / Hiragino W6 / Songti Bold）。"""

    if font_path.suffix.lower() not in {".ttc", ".otc"}:
        return 0
    fam_key = (preferred_family or "").strip().lower()
    cache_key = (str(font_path), bool(prefer_bold), fam_key)
    if cache_key in _TTC_INDEX_CACHE:
        return _TTC_INDEX_CACHE[cache_key]

    best_idx = 0
    best_score = -10**9
    try:
        from PIL import ImageFont

        for idx in range(28):
            try:
                f = ImageFont.truetype(str(font_path), size=32, index=idx)
            except Exception:
                break
            fam, style = f.getname()
            fam_l = str(fam or "").lower()
            sty_l = str(style or "").lower()

            score = 0
            if fam_l.startswith("."):
                score -= 60
            if any(tag in fam_l for tag in (" sc", "gb", "hans")):
                score += 40
            elif any(tag in fam_l for tag in (" tc", " hk", " mo")):
                score -= 18

            if fam_key and fam_key in fam_l:
                score += 30

            if prefer_bold:
                if any(w in sty_l for w in ("semibold", "demibold", "bold", "w6")):
                    score += 38
                elif any(w in sty_l for w in ("medium", "w5", "w7", "heavy", "black")):
                    score += 24
                elif any(w in sty_l for w in ("regular", "normal", "w4")):
                    score += 2
                elif any(w in sty_l for w in ("ultralight", "extralight", "thin", "light", "w3", "w2", "w1")):
                    score -= 32
            else:
                if any(w in sty_l for w in ("regular", "normal", "medium", "w4")):
                    score += 20

            if score > best_score:
                best_score = score
                best_idx = idx
    except Exception:
        best_idx = 0

    _TTC_INDEX_CACHE[cache_key] = best_idx
    return best_idx


def build_gradient_strip_rgba(
    height: int,
    *,
    top_rgb: tuple[int, int, int],
    bottom_rgb: tuple[int, int, int],
    fade: FadeConfig,
) -> bytes:
    """按 §1.3.2 分段指数公式构造 1×H RGBA 渐变条带 bytes（O(H) 零逐行绘制开销）。"""

    buf = bytearray(height * 4)
    tr, tg, tb = top_rgb
    br, bg, bb = bottom_rgb

    top_span = max(1, fade.top_fade_end - fade.top_solid_end)
    bot_span = max(1, fade.bottom_solid_start - fade.bottom_fade_start)

    for y in range(height):
        if y < fade.top_solid_end:
            alpha = fade.top_alpha_max
            r, g, b = tr, tg, tb
        elif y < fade.top_fade_end:
            ratio = 1.0 - (y - fade.top_solid_end) / top_span
            alpha = int(round(fade.top_alpha_max * (max(0.0, ratio) ** fade.top_exp)))
            r, g, b = tr, tg, tb
        elif y > fade.bottom_fade_start:
            ratio = min(1.0, (y - fade.bottom_fade_start) / bot_span)
            alpha = int(round(fade.bottom_alpha_max * (max(0.0, ratio) ** fade.bottom_exp)))
            r, g, b = br, bg, bb
        else:
            alpha = 0
            r, g, b = 0, 0, 0

        idx = y * 4
        buf[idx] = r
        buf[idx + 1] = g
        buf[idx + 2] = b
        buf[idx + 3] = max(0, min(255, alpha))

    return bytes(buf)


def render_gradient_layer(
    width: int,
    height: int,
    *,
    top_rgb: tuple[int, int, int],
    bottom_rgb: tuple[int, int, int],
    fade: FadeConfig,
) -> Any:
    """构造 1×H 渐变条并单次 NEAREST 拉伸至 W×H（15× 提速，实测 < 4ms）。"""

    from PIL import Image

    strip = build_gradient_strip_rgba(height, top_rgb=top_rgb, bottom_rgb=bottom_rgb, fade=fade)
    return Image.frombytes("RGBA", (1, height), strip).resize((width, height), Image.Resampling.NEAREST)


def _load_pil_font(
    font_path: Path | None,
    size: int,
    *,
    prefer_bold: bool = True,
    preferred_family: str | None = None,
) -> Any:
    from PIL import ImageFont

    if font_path is not None and font_path.is_file():
        idx = resolve_ttc_font_index(font_path, prefer_bold=prefer_bold, preferred_family=preferred_family)
        return ImageFont.truetype(str(font_path), size=size, index=idx)
    return ImageFont.load_default(size=size)


def fit_text_to_safe_width(
    text: str,
    *,
    field: str,
    font_path: Path | None,
    base_size: int,
    max_width: int,
    min_scale: float = 0.78,
    step: int = 2,
) -> tuple[Any, int, float, bool]:
    """按 -2px 步进自适应缩放标题字号，超过最小下限 0.78x 时抛 TITLE_EXCEEDS_SAFE_WIDTH。"""

    min_size = max(14, int(math.floor(base_size * min_scale)))
    size = int(base_size)
    last_width = 0.0
    last_font = None

    while size >= min_size:
        font = _load_pil_font(font_path, size)
        width = float(font.getlength(text))
        last_width = width
        last_font = font
        if width <= max_width:
            return font, size, width, (size != base_size)
        size -= step

    # 确保在精确 min_size 再测一次
    if size + step != min_size:
        font = _load_pil_font(font_path, min_size)
        width = float(font.getlength(text))
        last_width = width
        last_font = font
        if width <= max_width:
            return font, min_size, width, True

    avg_char_w = last_width / max(1, len(text))
    suggested_chars = max(1, int(math.floor(max_width / max(1.0, avg_char_w))))
    raise TitleOverflowError(
        field=field,
        text=text,
        measured_width=last_width,
        max_width=max_width,
        min_font_size=min_size,
        suggested_max_chars=suggested_chars,
    )


def _wrap_text_lines_to_width(text: str, font: Any, max_width: int) -> list[str]:
    """将文本按像素宽度折行，确保每一行实测宽度均不超过 max_width。"""

    lines: list[str] = []
    for paragraph in str(text).splitlines() or [""]:
        para = paragraph.strip()
        if not para:
            continue
        cur = ""
        for ch in para:
            candidate = cur + ch
            if cur and float(font.getlength(candidate)) > max_width:
                lines.append(cur.rstrip())
                cur = ch.lstrip()
            else:
                cur = candidate
        if cur.strip():
            lines.append(cur.strip())
    return lines or [str(text).strip()]


def fit_text_lines_to_safe_width(
    text: str,
    *,
    field: str,
    font_path: Path | None,
    base_size: int,
    max_width: int,
    max_lines: int = 3,
    min_scale: float = 0.50,
    step: int = 2,
) -> tuple[Any, int, list[str], float, bool]:
    """9:16 安全区自适应字号 + 自动折行求解器，确保任意长度文本均零越界；若最小字号仍无法容纳单字宽度则抛 TitleOverflowError。"""

    if max_width <= 4:
        raise TitleOverflowError(
            field=field,
            text=text,
            measured_width=float(base_size),
            max_width=max(0, max_width),
            min_font_size=max(12, int(math.floor(base_size * min_scale))),
            suggested_max_chars=0,
        )

    min_single_size = max(16, int(math.floor(base_size * 0.78)))
    size = int(base_size)
    while size >= min_single_size:
        font = _load_pil_font(font_path, size)
        width = float(font.getlength(text))
        if width <= max_width:
            return font, size, [text], width, (size != base_size)
        size -= step

    # 单行放不下时，按字号由大到小尝试折行至 <= max_lines
    min_wrap_size = max(14, int(math.floor(base_size * min_scale)))
    size = int(base_size)
    best_result: tuple[Any, int, list[str], float] | None = None
    while size >= min_wrap_size:
        font = _load_pil_font(font_path, size)
        lines = _wrap_text_lines_to_width(text, font, max_width)
        max_w = max((float(font.getlength(ln)) for ln in lines), default=0.0)
        best_result = (font, size, lines, max_w)
        if len(lines) <= max_lines and max_w <= max_width:
            return font, size, lines, max_w, True
        size -= step

    assert best_result is not None
    font, final_sz, lines, max_w = best_result
    if max_w > max_width:
        avg_char_w = max_w / max(1, max(len(ln) for ln in lines))
        suggested_chars = max(1, int(math.floor(max_width / max(1.0, avg_char_w))))
        raise TitleOverflowError(
            field=field,
            text=text,
            measured_width=max_w,
            max_width=max_width,
            min_font_size=final_sz,
            suggested_max_chars=suggested_chars,
        )
    return font, final_sz, lines, max_w, True


def _draw_watermark(
    canvas: Any,
    *,
    watermark: Mapping[str, Any],
    layout: LayoutSpec,
    font_path: Path | None,
    text_color: tuple[int, int, int],
    safe_bounds: tuple[int, int, int, int] | None = None,
    safe_area_policy: str = "clamp",
    warnings: list[str] | None = None,
) -> dict[str, Any] | None:
    from PIL import Image, ImageDraw

    if not watermark.get("enabled"):
        return None

    corner = str(watermark.get("corner") or "tr").lower()
    opacity = max(0.0, min(1.0, float(watermark.get("opacity", 0.78))))
    scale_ratio = max(0.02, min(0.35, float(watermark.get("scale_ratio", 0.08))))
    margin_px = max(8, int(watermark.get("margin_px", 40)))

    logo_path_raw = watermark.get("logo_path")
    wm_text = watermark.get("text")

    overlay_item: Any | None = None
    kind = "none"

    if isinstance(logo_path_raw, str) and logo_path_raw.strip():
        lp = Path(logo_path_raw).expanduser()
        if lp.is_file():
            with Image.open(lp) as logo_src:
                logo = logo_src.convert("RGBA")
                target_w = max(24, int(round(layout.width * scale_ratio)))
                target_h = max(16, int(round(logo.height * (target_w / max(1, logo.width)))))
                logo = logo.resize((target_w, target_h), Image.Resampling.LANCZOS)
                if opacity < 1.0:
                    r, g, b, a = logo.split()
                    a = a.point(lambda px: int(round(px * opacity)))
                    logo = Image.merge("RGBA", (r, g, b, a))
                overlay_item = logo
                kind = "logo"

    if overlay_item is None and isinstance(wm_text, str) and wm_text.strip():
        font_sz = max(18, int(round(layout.width * 0.024)))
        font = _load_pil_font(font_path, font_sz)
        txt = wm_text.strip()
        tmp = Image.new("RGBA", (1, 1), (0, 0, 0, 0))
        d = ImageDraw.Draw(tmp)
        bbox = d.textbbox((0, 0), txt, font=font)
        tw = max(1, int(math.ceil(bbox[2] - bbox[0])) + 8)
        th = max(1, int(math.ceil(bbox[3] - bbox[1])) + 8)
        txt_img = Image.new("RGBA", (tw, th), (0, 0, 0, 0))
        td = ImageDraw.Draw(txt_img)
        td.text((4 - bbox[0], 4 - bbox[1]), txt, font=font, fill=(*text_color, int(round(255 * opacity))))
        overlay_item = txt_img
        kind = "text"

    if overlay_item is None:
        return None

    iw, ih = overlay_item.size
    explicit_x = watermark.get("x_px")
    explicit_y = watermark.get("y_px")
    if isinstance(explicit_x, int) and isinstance(explicit_y, int):
        px, py = explicit_x, explicit_y
    elif corner == "tl":
        px, py = margin_px, max(margin_px, layout.safe_zone.top_px // 2)
    elif corner == "bl":
        px, py = margin_px, layout.height - ih - max(margin_px, layout.safe_zone.bottom_px)
    elif corner == "br":
        px, py = layout.width - iw - margin_px, layout.height - ih - max(margin_px, layout.safe_zone.bottom_px)
    else:  # "tr"
        px, py = layout.width - iw - margin_px, max(margin_px, layout.safe_zone.top_px // 2)

    clamped = False
    if safe_bounds is not None:
        x_min_px, x_max_px, y_min_px, y_max_px = safe_bounds
        avail_w = max(1, x_max_px - x_min_px)
        avail_h = max(1, y_max_px - y_min_px)
        if iw > avail_w or ih > avail_h:
            if safe_area_policy == "strict":
                raise SafeAreaViolationError(
                    field="watermark",
                    axis="x" if iw > avail_w else "y",
                    value=x_min_px + iw if iw > avail_w else y_min_px + ih,
                    min_px=x_min_px if iw > avail_w else y_min_px,
                    max_px=x_max_px if iw > avail_w else y_max_px,
                )
            ratio = min(avail_w / max(1, iw), avail_h / max(1, ih))
            new_w = max(1, int(math.floor(iw * ratio)))
            new_h = max(1, int(math.floor(ih * ratio)))
            overlay_item = overlay_item.resize((new_w, new_h), Image.Resampling.LANCZOS)
            iw, ih = overlay_item.size
            clamped = True
            if warnings is not None:
                warnings.append(f"WARN: safe_area_clamped: watermark resized to {iw}x{ih} to fit safe area")
        max_px = max(x_min_px, x_max_px - iw)
        max_py = max(y_min_px, y_max_px - ih)
        if px < x_min_px or px > max_px:
            if isinstance(explicit_x, int) and safe_area_policy == "strict":
                raise SafeAreaViolationError(
                    field="watermark",
                    axis="x",
                    value=px,
                    min_px=x_min_px,
                    max_px=max_px,
                )
            old_px = px
            px = max(x_min_px, min(max_px, px))
            if px != old_px:
                clamped = True
                if warnings is not None:
                    warnings.append(
                        f"WARN: safe_area_clamped: watermark_x={old_px} clamped to {px} ([{x_min_px}, {max_px}])"
                    )
        if py < y_min_px or py > max_py:
            if isinstance(explicit_y, int) and safe_area_policy == "strict":
                raise SafeAreaViolationError(
                    field="watermark",
                    axis="y",
                    value=py,
                    min_px=y_min_px,
                    max_px=max_py,
                )
            old_py = py
            py = max(y_min_px, min(max_py, py))
            if py != old_py:
                clamped = True
                if warnings is not None:
                    warnings.append(
                        f"WARN: safe_area_clamped: watermark_y={old_py} clamped to {py} ([{y_min_px}, {max_py}])"
                    )

    px = max(0, min(layout.width - iw, px))
    py = max(0, min(layout.height - ih, py))
    canvas.alpha_composite(overlay_item, dest=(px, py))
    return {
        "kind": kind,
        "corner": corner,
        "box": [px, py, iw, ih],
        "opacity": opacity,
        "clamped": clamped,
    }


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def _save_png_atomic(canvas: Any, out: Path) -> str:
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=out.parent,
            prefix=f".{out.name}.",
            suffix=".tmp.png",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
        canvas.save(tmp_path, format="PNG", compress_level=6)
        os.replace(tmp_path, out)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
    return _file_sha256(out)


def _measure_multiline_block_bbox(
    draw: Any,
    lines: Sequence[str],
    *,
    font: Any,
    anchor_x: int,
    start_y: int,
    line_step: int,
) -> tuple[int, int, int, int]:
    cur_y = start_y
    min_x, min_y, max_x, max_y = 10**9, 10**9, -(10**9), -(10**9)
    for line in lines:
        b = draw.textbbox((anchor_x, cur_y), line, font=font, anchor="mt")
        min_x = min(min_x, int(math.floor(b[0])))
        min_y = min(min_y, int(math.floor(b[1])))
        max_x = max(max_x, int(math.ceil(b[2])))
        max_y = max(max_y, int(math.ceil(b[3])))
        cur_y += line_step
    return min_x, min_y, max_x, max_y


def _draw_text_with_soft_shadow(
    canvas: Any,
    pos: tuple[int, int],
    text: str,
    *,
    font: Any,
    fill_rgba: tuple[int, int, int, int],
    anchor: str = "lt",
    shadow_offset: tuple[int, int] = (0, 4),
    shadow_radius: float = 6.0,
    shadow_alpha: int = 180,
) -> list[int]:
    """在局部紧凑画布上绘制电影级柔和暗影并合成暖白前景字（零笨重黑框、极速 < 2ms）。"""

    from PIL import Image, ImageDraw, ImageFilter

    draw = ImageDraw.Draw(canvas)
    bbox = draw.textbbox(pos, text, font=font, anchor=anchor)
    bx0 = int(math.floor(bbox[0]))
    by0 = int(math.floor(bbox[1]))
    bx1 = int(math.ceil(bbox[2]))
    by1 = int(math.ceil(bbox[3]))

    pad = max(12, int(math.ceil(shadow_radius * 2.5)) + max(abs(shadow_offset[0]), abs(shadow_offset[1])) + 4)
    pw = max(1, (bx1 - bx0) + 2 * pad)
    ph = max(1, (by1 - by0) + 2 * pad)
    ox = pos[0] - (bx0 - pad)
    oy = pos[1] - (by0 - pad)

    # 双层柔影：底层宽柔晕影 + 近景柔和贴边暗影，在亮天与暗景下皆清晰高级
    shadow_patch = Image.new("RGBA", (pw, ph), (0, 0, 0, 0))
    sdraw = ImageDraw.Draw(shadow_patch)
    sdraw.text(
        (ox + shadow_offset[0], oy + shadow_offset[1]),
        text,
        font=font,
        fill=(8, 10, 14, max(0, min(255, int(shadow_alpha)))),
        anchor=anchor,
    )
    blurred_wide = shadow_patch.filter(ImageFilter.GaussianBlur(radius=max(1.0, float(shadow_radius))))

    tight_patch = Image.new("RGBA", (pw, ph), (0, 0, 0, 0))
    tdraw = ImageDraw.Draw(tight_patch)
    tdraw.text(
        (ox, oy + max(1, shadow_offset[1] // 2)),
        text,
        font=font,
        fill=(6, 8, 12, max(0, min(255, int(shadow_alpha * 0.78)))),
        anchor=anchor,
    )
    blurred_tight = tight_patch.filter(ImageFilter.GaussianBlur(radius=max(0.8, float(shadow_radius) * 0.42)))

    dest_x = bx0 - pad
    dest_y = by0 - pad
    # 裁剪可能略越出画布边界的局部柔影块
    crop_l = max(0, -dest_x)
    crop_t = max(0, -dest_y)
    crop_r = min(pw, canvas.width - dest_x)
    crop_b = min(ph, canvas.height - dest_y)
    if crop_r > crop_l and crop_b > crop_t:
        paste_xy = (max(0, dest_x), max(0, dest_y))
        canvas.alpha_composite(blurred_wide.crop((crop_l, crop_t, crop_r, crop_b)), dest=paste_xy)
        canvas.alpha_composite(blurred_tight.crop((crop_l, crop_t, crop_r, crop_b)), dest=paste_xy)

    draw.text(pos, text, font=font, fill=fill_rgba, anchor=anchor)
    return [bx0, by0, bx1, by1]


_EDITORIAL_HEAD_FORBIDDEN: frozenset[str] = frozenset("，。！？；：、）】》”’」』,.!?;:)]}")
_EDITORIAL_TAIL_FORBIDDEN: frozenset[str] = frozenset("（【《“‘「『([{")


_EDITORIAL_SPLIT_AFTER_SUFFIXES: tuple[str, ...] = (
    "时代",
    "到底",
    "为什么",
    "为什么说",
    "其实",
    "背后",
    "真相",
    "之后",
    "之前",
    "如何",
    "怎么",
    "什么",
    "未来",
    "觉醒",
    "反思",
)
_EDITORIAL_SPLIT_BEFORE_PREFIXES: tuple[str, ...] = (
    "该不该",
    "要不要",
    "能不能",
    "值不值",
    "为什么",
    "到底",
    "如何",
    "怎么",
    "还能",
    "还要",
    "还用",
    "不用",
    "不要",
    "才是",
    "而是",
    "还是",
    "但是",
    "却",
    "让",
)
_EDITORIAL_NO_BREAK_WORDS: tuple[str, ...] = (
    "该不该",
    "要不要",
    "能不能",
    "值不值",
    "为什么",
    "不该",
    "不用",
    "不要",
    "到底",
    "时代",
    "孩子",
    "名校",
    "大学",
    "教育",
    "学习",
    "工作",
    "未来",
    "技术",
    "能力",
    "人生",
    "世界",
    "社会",
    "问题",
    "选择",
    "思考",
    "竞争",
    "觉醒",
    "破茧",
)


def _editorial_split_semantic_factor(raw: str, idx: int) -> float:
    """为标题双行切点提供轻量语义加权：<1.0 鼓励在短语边界切分，>1.0 惩罚劈断完整词组。"""

    if idx <= 0 or idx >= len(raw):
        return 1.5
    if raw[idx - 1] in "，。！？；：、｜| ":
        return 0.72
    factor = 1.0
    # 严禁劈断常见 2–3 字完整词（如 绝不把「该不该」劈成「该不|该」）
    for w in _EDITORIAL_NO_BREAK_WORDS:
        wlen = len(w)
        start_lo = max(0, idx - wlen + 1)
        start_hi = min(len(raw) - wlen, idx - 1)
        for st in range(start_lo, start_hi + 1):
            if raw[st : st + wlen] == w:
                factor *= 1.45
                break
    left = raw[:idx]
    right = raw[idx:]
    if any(left.endswith(suf) for suf in _EDITORIAL_SPLIT_AFTER_SUFFIXES):
        factor *= 0.80
    if any(right.startswith(pre) for pre in _EDITORIAL_SPLIT_BEFORE_PREFIXES):
        factor *= 0.80
    return factor


def _split_editorial_title_two_lines(
    text: str,
    font: Any,
    max_width: int,
    *,
    prefer_two_lines: bool = True,
) -> list[str]:
    """将无框编辑态主标优雅拆分为 1–2 行（对齐 ref_liuqin_2x3.jpg 格 2/3/5/6 双行阶梯构图）。"""

    raw = str(text or "").strip()
    if not raw:
        return []
    if "\n" in raw:
        explicit = [ln.strip() for ln in raw.splitlines() if ln.strip()]
        if explicit:
            out: list[str] = []
            for ln in explicit:
                if float(font.getlength(ln)) <= max_width:
                    out.append(ln)
                else:
                    out.extend(_wrap_text_lines_to_width(ln, font, max_width))
            return out[:2]

    # 若包含自然分句符（｜/:/：/，）且总长 >= 9 字（如「女性在觉醒，男性也需要一场破茧」「AI时代：孩子还用读大学吗」），在 9:16 优先拆双行
    if prefer_two_lines and len(raw) >= 9:
        for sep in ("｜", "|", "：", "，", ","):
            pos = raw.find(sep)
            if 2 <= pos <= len(raw) - 3:
                left = raw[:pos].strip()
                right = raw[pos + 1 :].strip()
                if left and right and float(font.getlength(left)) <= max_width and float(font.getlength(right)) <= max_width:
                    return [left, right]

    total_w = float(font.getlength(raw))
    if total_w <= max_width:
        # 9:16 超过 11 字且无标点时，按刘擎双行上短下长（约 40%/60%）+ 语义词界优雅分两行
        if prefer_two_lines and len(raw) >= 12:
            target = max(4, min(len(raw) - 4, int(round(len(raw) * 0.42))))
            best_i: int | None = None
            best_score = float("inf")
            for i in range(3, len(raw) - 3):
                if raw[i] in _EDITORIAL_HEAD_FORBIDDEN or raw[i - 1] in _EDITORIAL_TAIL_FORBIDDEN:
                    continue
                if raw[i - 1].isascii() and raw[i - 1].isalnum() and raw[i].isascii() and raw[i].isalnum():
                    continue
                sem = _editorial_split_semantic_factor(raw, i)
                score = (abs(i - target) + 1.5) * sem
                if score < best_score:
                    best_score = score
                    best_i = i
            if best_i is not None:
                l1, l2 = raw[:best_i].strip(), raw[best_i:].strip()
                if l1 and l2 and float(font.getlength(l1)) <= max_width and float(font.getlength(l2)) <= max_width:
                    return [l1, l2]
        return [raw]

    # 超出一行宽度：找最优语义 2 行切点（绝不劈开英文/数字、常见词组与避头尾标点）
    best_idx: int | None = None
    best_cost = float("inf")
    for i in range(2, len(raw) - 1):
        if raw[i] in _EDITORIAL_HEAD_FORBIDDEN or raw[i - 1] in _EDITORIAL_TAIL_FORBIDDEN:
            continue
        if raw[i - 1].isascii() and raw[i - 1].isalnum() and raw[i].isascii() and raw[i].isalnum():
            continue
        left = raw[:i].rstrip()
        right = raw[i:].lstrip()
        if not left or not right:
            continue
        wl = float(font.getlength(left))
        wr = float(font.getlength(right))
        if wl > max_width or wr > max_width:
            overflow_pen = max(wl, wr) * 3.0
        else:
            overflow_pen = 0.0
        sem = _editorial_split_semantic_factor(raw, i)
        # 轻微偏好上短下长（接近刘擎原片构图）
        asym = 0.08 * abs(wl - wr * 0.82)
        cost = (max(wl, wr) + asym) * sem + overflow_pen
        if cost < best_cost:
            best_cost = cost
            best_idx = i

    if best_idx is not None:
        return [raw[:best_idx].rstrip(), raw[best_idx:].lstrip()]
    return _wrap_text_lines_to_width(raw, font, max_width)


def _fit_editorial_title(
    text: str,
    *,
    font_path: Path | None,
    preferred_family: str | None,
    base_size: int,
    max_width: int,
    prefer_two_lines: bool,
    min_scale: float = 0.62,
) -> tuple[Any, int, list[str], float, bool]:
    """自适应拟合无框粗衬线主标至 1–2 行且严格不越出安全宽。"""

    min_sz = max(24, int(math.floor(base_size * min_scale)))
    size = int(base_size)
    best: tuple[Any, int, list[str], float] | None = None
    while size >= min_sz:
        font = _load_pil_font(font_path, size, prefer_bold=True, preferred_family=preferred_family)
        lines = _split_editorial_title_two_lines(text, font, max_width, prefer_two_lines=prefer_two_lines)
        max_w = max((float(font.getlength(ln)) for ln in lines), default=0.0)
        best = (font, size, lines, max_w)
        if len(lines) <= 2 and max_w <= max_width:
            return font, size, lines, max_w, (size != base_size)
        size -= 2

    assert best is not None
    font, final_sz, lines, max_w = best
    if max_w > max_width:
        lines = _wrap_text_lines_to_width(text, font, max_width)[:2]
        max_w = max((float(font.getlength(ln)) for ln in lines), default=0.0)
    return font, final_sz, lines, max_w, (final_sz != base_size)


def _draw_editorial_frameless_header(
    title_canvas: Any,
    *,
    layout: LayoutSpec,
    title: str,
    subtitle: str | None,
    title_font_path: Path | None,
    title_family_pref: str | None,
    subhead_font_path: Path | None,
    subhead_family_pref: str | None,
    drawn_texts: dict[str, dict[str, Any]],
    adjusted_font_sizes: dict[str, int],
) -> None:
    """1:1 复刻刘擎原片（ref_liuqin_2x3.jpg 格 2/3/5/6）无框暖白粗衬线双行顶标 + 右对齐细副标。

    - 9:16 `portrait_full`：置于金色章节条正下方 `y = 148..320+`（24px 呼吸间距），双行左对齐暖白 `#F9F9F8`
      粗衬线（`Songti SC` Bold 74px）+ 柔暗影，下面一行右对齐细无衬线栏目名（`PingFang SC` Regular 36px）；
    - 16:9 `landscape_169`：左上角暖白粗衬线主标（62px）+ 柔暗影 + 细无衬线副标（30px）。
    """

    warm_white_rgba = (249, 249, 248, 255)  # #F9F9F8
    subhead_rgba = (245, 244, 240, 238)

    cleaned_title = str(title).strip()
    cleaned_sub = str(subtitle or "").strip()

    if layout.aspect_ratio == "9x16":
        max_title_w = layout.width - 152  # 对称左右 76px -> 928px（顶部 y < 0.25 无右侧按钮遮挡）
        title_top_y = layout.title_y if layout.title_y is not None else 148
        t_font, t_size, t_lines, t_max_w, t_adj = _fit_editorial_title(
            cleaned_title,
            font_path=title_font_path,
            preferred_family=title_family_pref or "Songti SC",
            base_size=layout.title_size,
            max_width=max_title_w,
            prefer_two_lines=True,
        )
        # 参照 ref_liuqin_2x3.jpg 格 2/3/5/6：整块水平居中、行内严格左对齐、副标右对齐块右沿
        block_w = min(max_title_w, max(int(math.ceil(t_max_w)), 760))
        block_x_left = max(76, (layout.width - block_w) // 2)
        block_x_right = layout.width - block_x_left

        line_step = max(t_size + 6, int(round(t_size * 1.15)))
        cur_y = title_top_y
        overall_bbox: list[int] | None = None
        for ln in t_lines:
            ib = _draw_text_with_soft_shadow(
                title_canvas,
                (block_x_left, cur_y),
                ln,
                font=t_font,
                fill_rgba=warm_white_rgba,
                anchor="lt",
                shadow_offset=(0, 4),
                shadow_radius=7.0,
                shadow_alpha=185,
            )
            if overall_bbox is None:
                overall_bbox = ib
            else:
                overall_bbox = [
                    min(overall_bbox[0], ib[0]),
                    min(overall_bbox[1], ib[1]),
                    max(overall_bbox[2], ib[2]),
                    max(overall_bbox[3], ib[3]),
                ]
            cur_y += line_step

        assert overall_bbox is not None
        if t_adj:
            adjusted_font_sizes["title"] = t_size
        drawn_texts["title"] = {
            "text": cleaned_title,
            "lines": t_lines,
            "font_size": t_size,
            "adjusted": t_adj,
            "measured_width": round(t_max_w, 1),
            "bbox": overall_bbox,
            "align": "left",
            "style": "editorial_frameless",
            "color": "#F9F9F8",
            "layer": "title",
        }

        if cleaned_sub:
            sub_sz = int(layout.subtitle_size)
            min_sub_sz = max(22, int(math.floor(sub_sz * 0.65)))
            sub_font = _load_pil_font(
                subhead_font_path, sub_sz, prefer_bold=False, preferred_family=subhead_family_pref or "PingFang SC"
            )
            sub_w = float(sub_font.getlength(cleaned_sub))
            sub_adj = False
            while sub_w > block_w and sub_sz > min_sub_sz:
                sub_sz -= 2
                sub_adj = True
                sub_font = _load_pil_font(
                    subhead_font_path, sub_sz, prefer_bold=False, preferred_family=subhead_family_pref or "PingFang SC"
                )
                sub_w = float(sub_font.getlength(cleaned_sub))
            sub_y = overall_bbox[3] + 12
            sub_bbox = _draw_text_with_soft_shadow(
                title_canvas,
                (block_x_right, sub_y),
                cleaned_sub,
                font=sub_font,
                fill_rgba=subhead_rgba,
                anchor="rt",
                shadow_offset=(0, 3),
                shadow_radius=5.0,
                shadow_alpha=175,
            )
            if sub_adj:
                adjusted_font_sizes["subtitle"] = sub_sz
            drawn_texts["subtitle"] = {
                "text": cleaned_sub,
                "lines": [cleaned_sub],
                "font_size": sub_sz,
                "adjusted": sub_adj,
                "measured_width": round(sub_w, 1),
                "bbox": sub_bbox,
                "align": "right",
                "style": "editorial_frameless",
                "color": "#F5F4F0",
                "layer": "title",
            }
        return

    # 16:9 `landscape_169`：左上角简洁大气暖白粗衬线主标 (62px) + 细无衬线副标 (30px)
    block_x_left = 68
    title_top_y = layout.title_y if layout.title_y is not None else 106
    max_title_w = 1040
    t_font, t_size, t_lines, t_max_w, t_adj = _fit_editorial_title(
        cleaned_title,
        font_path=title_font_path,
        preferred_family=title_family_pref or "Songti SC",
        base_size=layout.title_size,
        max_width=max_title_w,
        prefer_two_lines=False,
    )
    line_step = max(t_size + 6, int(round(t_size * 1.18)))
    cur_y = title_top_y
    overall_bbox = None
    for ln in t_lines:
        ib = _draw_text_with_soft_shadow(
            title_canvas,
            (block_x_left, cur_y),
            ln,
            font=t_font,
            fill_rgba=warm_white_rgba,
            anchor="lt",
            shadow_offset=(0, 4),
            shadow_radius=6.0,
            shadow_alpha=180,
        )
        if overall_bbox is None:
            overall_bbox = ib
        else:
            overall_bbox = [
                min(overall_bbox[0], ib[0]),
                min(overall_bbox[1], ib[1]),
                max(overall_bbox[2], ib[2]),
                max(overall_bbox[3], ib[3]),
            ]
        cur_y += line_step

    assert overall_bbox is not None
    if t_adj:
        adjusted_font_sizes["title"] = t_size
    drawn_texts["title"] = {
        "text": cleaned_title,
        "lines": t_lines,
        "font_size": t_size,
        "adjusted": t_adj,
        "measured_width": round(t_max_w, 1),
        "bbox": overall_bbox,
        "align": "left",
        "style": "editorial_frameless",
        "color": "#F9F9F8",
        "layer": "title",
    }

    if cleaned_sub:
        sub_sz = int(layout.subtitle_size)
        min_sub_sz = max(20, int(math.floor(sub_sz * 0.65)))
        sub_font = _load_pil_font(
            subhead_font_path, sub_sz, prefer_bold=False, preferred_family=subhead_family_pref or "PingFang SC"
        )
        sub_w = float(sub_font.getlength(cleaned_sub))
        sub_adj = False
        while sub_w > max_title_w and sub_sz > min_sub_sz:
            sub_sz -= 2
            sub_adj = True
            sub_font = _load_pil_font(
                subhead_font_path, sub_sz, prefer_bold=False, preferred_family=subhead_family_pref or "PingFang SC"
            )
            sub_w = float(sub_font.getlength(cleaned_sub))
        sub_y = overall_bbox[3] + 10
        sub_bbox = _draw_text_with_soft_shadow(
            title_canvas,
            (block_x_left, sub_y),
            cleaned_sub,
            font=sub_font,
            fill_rgba=subhead_rgba,
            anchor="lt",
            shadow_offset=(0, 3),
            shadow_radius=5.0,
            shadow_alpha=170,
        )
        if sub_adj:
            adjusted_font_sizes["subtitle"] = sub_sz
        drawn_texts["subtitle"] = {
            "text": cleaned_sub,
            "lines": [cleaned_sub],
            "font_size": sub_sz,
            "adjusted": sub_adj,
            "measured_width": round(sub_w, 1),
            "bbox": sub_bbox,
            "align": "left",
            "style": "editorial_frameless",
            "color": "#F5F4F0",
            "layer": "title",
        }


def render_plate(
    output_path: str | Path,
    *,
    layout_mode: str = "wide_in_vertical",
    safe_zone_preset: str | None = None,
    palette: Mapping[str, Any] | None = None,
    brand_profile: Mapping[str, Any] | None = None,
    typography: Mapping[str, Any] | None = None,
    font_sizes: Mapping[str, Any] | None = None,
    title: str | None = None,
    subtitle: str | None = None,
    descriptor: str | None = None,
    footer: str | None = None,
    chapter_count: int = 0,
    font_path: str | Path | None = None,
    force_show_titles: bool = False,
    scrim_enabled: bool = True,
    progress_bar_enabled: bool | None = None,
    progress_bar_style: str | None = None,
    progress_bar_appear_section: str = "opening",
    title_appear_section: str = "opening",
    body_start_ms: int | None = None,
    title_delay_s: float | None = None,
    title_hold_s: float | None = None,
    title_disable_from_ms: int | None = None,
    title_style: str | None = None,
    suppress_static_title_plate: bool = False,
    title_output_path: str | Path | None = None,
    safe_area_9_16: Mapping[str, Any] | None = None,
    safe_area_policy: str = "clamp",
    allow_multiline_titles: bool = False,
    explicit_coords: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """生成 Track A 静态 RGBA 底图：常驻层（渐变/精致进度衬条/底槽/页脚/水印）与可定时无框顶标层解耦 + 安全区硬锁。"""

    from PIL import Image, ImageDraw

    if title_appear_section not in VALID_TITLE_APPEAR_SECTIONS:
        raise ValueError(
            f"未知 title_appear_section {title_appear_section!r}，允许范围 {sorted(VALID_TITLE_APPEAR_SECTIONS)}"
        )
    if progress_bar_appear_section not in VALID_PROGRESS_BAR_APPEAR_SECTIONS:
        raise ValueError(
            f"未知 progress_bar_appear_section {progress_bar_appear_section!r}，允许范围 {sorted(VALID_PROGRESS_BAR_APPEAR_SECTIONS)}"
        )
    if safe_area_policy not in VALID_SAFE_AREA_POLICIES:
        raise ValueError(
            f"未知 safe_area_policy {safe_area_policy!r}，允许范围 {sorted(VALID_SAFE_AREA_POLICIES)}"
        )

    t0 = time.perf_counter()
    warnings: list[str] = []
    safe_area_clamped = False

    layout = resolve_layout(
        layout_mode,
        safe_zone_preset=safe_zone_preset,
        brand_profile=brand_profile,
        typography=typography,
        font_sizes=font_sizes,
        safe_area_9_16=safe_area_9_16,
        safe_area_policy=safe_area_policy,
        warnings=warnings,
    )
    if warnings:
        safe_area_clamped = True

    pal = dict(palette or {})
    top_rgb = parse_hex_color(str(pal.get("bg_gradient_top") or pal.get("background") or "#0E0D0C"))
    bot_rgb = parse_hex_color(str(pal.get("bg_gradient_bottom") or pal.get("background") or "#0E0D0C"))
    text_primary_rgb = parse_hex_color(str(pal.get("text_primary") or "#FFFFFF"))
    text_secondary_rgb = parse_hex_color(str(pal.get("text_secondary") or "#D6DCE5"))
    accent_rgb = parse_hex_color(str(pal.get("accent") or "#F5C451"))
    track_rgba = parse_rgba_color(str(pal.get("progress_bar_track") or "rgba(255,255,255,0.22)"))

    # 1. 常驻层画布（顶黑渐变 / 章节进度底槽 / 页脚 / 水印）与可定时标题层画布严格分离
    eff_scrim = bool(scrim_enabled)
    if eff_scrim:
        persistent_canvas = render_gradient_layer(
            layout.width,
            layout.height,
            top_rgb=top_rgb,
            bottom_rgb=bot_rgb,
            fade=layout.fade,
        )
    else:
        persistent_canvas = Image.new("RGBA", (layout.width, layout.height), (0, 0, 0, 0))
    persistent_draw = ImageDraw.Draw(persistent_canvas)

    title_canvas = Image.new("RGBA", (layout.width, layout.height), (0, 0, 0, 0))
    title_draw = ImageDraw.Draw(title_canvas)

    title_family_pref: str | None = None
    subhead_family_pref: str | None = None
    if isinstance(typography, Mapping):
        for k in ("font_family_title", "title_font", "font_family"):
            if isinstance(typography.get(k), str) and typography[k].strip():
                title_family_pref = typography[k].strip()
                break
        for k in ("font_family_subhead", "subhead_font", "body_font"):
            if isinstance(typography.get(k), str) and typography[k].strip():
                subhead_family_pref = typography[k].strip()
                break
    if not title_family_pref and isinstance(brand_profile, Mapping):
        b_typo = brand_profile.get("typography")
        if isinstance(b_typo, Mapping) and isinstance(b_typo.get("title_font"), str) and b_typo["title_font"].strip():
            title_family_pref = b_typo["title_font"].strip()
    use_editorial_frameless = (
        layout.mode in ("portrait_full", "landscape_169")
        and (title_style is None or str(title_style).strip().lower() == "editorial_frameless")
        and not (
            isinstance(explicit_coords, Mapping)
            and any(k in explicit_coords for k in ("title", "subtitle"))
        )
    )
    if use_editorial_frameless and not title_family_pref:
        title_family_pref = "Songti SC"
    if not subhead_family_pref:
        subhead_family_pref = "PingFang SC"

    prefer_serif = bool(
        use_editorial_frameless
        or (title_family_pref and any(tok in title_family_pref.lower() for tok in ("songti", "serif", "宋体", "stsong")))
    )
    resolved_font = find_system_font(font_path, font_family=title_family_pref, prefer_serif=prefer_serif)
    subhead_font_path = find_system_font(None, font_family=subhead_family_pref, prefer_serif=False)

    # 先计算 9:16 像素级安全区边界，确保非顶区元素/水印共享同一安全边界
    enforce_safe_area = layout.aspect_ratio == "9x16" and (
        safe_area_9_16 is not None or layout.mode != "archive_clean"
    )
    norm_safe_area: dict[str, float] | None = None
    safe_bounds: tuple[int, int, int, int] | None = None
    if enforce_safe_area:
        norm_safe_area = normalize_safe_area_9_16(safe_area_9_16)
        safe_bounds = safe_area_to_pixels(norm_safe_area, layout.width, layout.height)
        x_min_px, x_max_px, y_min_px, y_max_px = safe_bounds
        # 两侧各留 2px 抗锯齿余量，严禁强行放大到 64px 越过窄安全区
        safe_max_w = (x_max_px - x_min_px) - 4
        safe_max_h = (y_max_px - y_min_px) - 4
        if safe_max_w <= 4 or safe_max_h <= 4:
            raise SafeAreaViolationError(
                field="safe_area_9_16",
                axis="x" if safe_max_w <= 4 else "y",
                value=x_max_px if safe_max_w <= 4 else y_max_px,
                min_px=x_min_px if safe_max_w <= 4 else y_min_px,
                max_px=x_max_px if safe_max_w <= 4 else y_max_px,
            )
        center_x = (x_min_px + x_max_px) // 2
    else:
        x_min_px, x_max_px, y_min_px, y_max_px = 0, layout.width, 0, layout.height
        safe_max_w = layout.safe_zone.safe_width
        safe_max_h = layout.height
        center_x = layout.width // 2

    # 2. 独立章节进度底槽开关（支持 progress_bar_appear_section="body" 冷开场隐藏 & 9:16 全宽 76px alpha≈0.62 衬条）
    progress_segments: list[list[int]] = []
    progress_backing_strip: list[int] | None = None
    progress_bar_deferred_to_ass = False
    if progress_bar_enabled is not None:
        progress_enabled = bool(progress_bar_enabled)
    else:
        progress_enabled = True
        if isinstance(brand_profile, Mapping):
            sub_style = brand_profile.get("subtitle_style")
            if isinstance(sub_style, Mapping) and "progress_bar_enabled" in sub_style:
                progress_enabled = bool(sub_style["progress_bar_enabled"])

    if progress_bar_appear_section == "never":
        progress_enabled = False
        progress_enable_from_ms: int | None = None
    elif progress_bar_appear_section == "body":
        progress_enable_from_ms = max(0, int(body_start_ms)) if body_start_ms is not None else 0
    else:
        progress_enable_from_ms = 0

    if progress_enabled and chapter_count > 0:
        if progress_bar_appear_section == "body" and progress_enable_from_ms and progress_enable_from_ms > 0:
            # 冷开场阶段（0..body_start_ms）保持底图完全干净，进度衬条与底槽统一下沉至 ASS 从 body_start_ms 起显
            progress_bar_deferred_to_ass = True
        else:
            if not eff_scrim:
                # 顶部区域 (y < 0.25) 绝不拿 x_max=0.85 砍进度条衬条宽度
                in_top_zone = layout.nav_bar_y < int(layout.height * 0.25)
                strip_bounds = safe_bounds if (safe_area_9_16 is not None and not in_top_zone) else None
                bx0, by0, bx1, by1 = compute_progress_backing_strip_box(layout, safe_bounds=strip_bounds)
                strip_alpha = 158 if layout.aspect_ratio == "9x16" else 148  # 9:16 alpha ≈ 0.62
                strip_radius = 14 if layout.aspect_ratio == "9x16" else 12
                persistent_draw.rounded_rectangle(
                    [bx0, by0, bx1, by1],
                    radius=strip_radius,
                    fill=(18, 20, 24, strip_alpha),
                )
                progress_backing_strip = [bx0, by0, bx1 - bx0, by1 - by0]
            segments = compute_chapter_segments(chapter_count, layout.nav_x_left, layout.nav_x_right)
            radius = max(1, layout.nav_bar_h // 2)
            for seg_x, seg_w in segments:
                box = [seg_x, layout.nav_bar_y, seg_x + seg_w, layout.nav_bar_y + layout.nav_bar_h]
                persistent_draw.rounded_rectangle(box, radius=radius, fill=track_rgba)
                progress_segments.append([seg_x, layout.nav_bar_y, seg_w, layout.nav_bar_h])

    # 3. 标题起显时机（opening / body / never）+ 进正片延迟 title_delay_s + suppress_static_title_plate + title_hold_s
    if suppress_static_title_plate:
        show_titles = False
        title_enable_from_ms: int | None = None
        resolved_title_disable_ms: int | None = None
    elif title_appear_section == "never":
        show_titles = False
        title_enable_from_ms = None
        resolved_title_disable_ms = None
    elif title_appear_section == "body":
        show_titles = True
        delay_ms = (
            max(0, int(round(float(title_delay_s) * 1000.0)))
            if title_delay_s is not None and not isinstance(title_delay_s, bool) and float(title_delay_s) > 0
            else 0
        )
        base_body_ms = max(0, int(body_start_ms)) if body_start_ms is not None else 0
        title_enable_from_ms = (base_body_ms + delay_ms) if base_body_ms > 0 else delay_ms
        resolved_title_disable_ms = (
            max(title_enable_from_ms + 1, int(title_disable_from_ms))
            if isinstance(title_disable_from_ms, int) and not isinstance(title_disable_from_ms, bool)
            else None
        )
    else:  # "opening"
        show_titles = layout.show_top_title_default or force_show_titles
        title_enable_from_ms = 0
        resolved_title_disable_ms = (
            max(1, int(title_disable_from_ms))
            if isinstance(title_disable_from_ms, int) and not isinstance(title_disable_from_ms, bool) and title_disable_from_ms > 0
            else None
        )

    if (
        show_titles
        and resolved_title_disable_ms is None
        and title_hold_s is not None
        and not isinstance(title_hold_s, bool)
        and float(title_hold_s) > 0
    ):
        hold_ms = int(round(float(title_hold_s) * 1000.0))
        resolved_title_disable_ms = max(1, (title_enable_from_ms or 0) + hold_ms)

    adjusted_font_sizes: dict[str, int] = {}
    drawn_texts: dict[str, dict[str, Any]] = {}

    if use_editorial_frameless and show_titles and title and str(title).strip():
        _draw_editorial_frameless_header(
            title_canvas,
            layout=layout,
            title=str(title),
            subtitle=subtitle,
            title_font_path=resolved_font,
            title_family_pref=title_family_pref,
            subhead_font_path=subhead_font_path,
            subhead_family_pref=subhead_family_pref,
            drawn_texts=drawn_texts,
            adjusted_font_sizes=adjusted_font_sizes,
        )
        text_items: list[tuple[str, str | None, int | None, int, tuple[int, int, int], bool]] = [
            ("descriptor", descriptor if show_titles else None, layout.desc_y, layout.desc_size, text_secondary_rgb, True),
            ("footer", footer, layout.footer_y, layout.footer_size, text_secondary_rgb, False),
        ]
    else:
        text_items = [
            ("title", title if show_titles else None, layout.title_y, layout.title_size, text_primary_rgb, True),
            ("subtitle", subtitle if show_titles else None, layout.subtitle_y, layout.subtitle_size, accent_rgb, True),
            ("descriptor", descriptor if show_titles else None, layout.desc_y, layout.desc_size, text_secondary_rgb, True),
            ("footer", footer, layout.footer_y, layout.footer_size, text_secondary_rgb, False),
        ]

    prev_bottom_y: int | None = None
    left_limit = x_min_px + 2 if enforce_safe_area else 0
    right_limit = x_max_px - 2 if enforce_safe_area else layout.width
    top_limit = y_min_px + 2 if enforce_safe_area else 0
    bottom_limit = y_max_px - 2 if enforce_safe_area else layout.height

    for field_name, raw_text, y_pos, base_sz, fill_rgb, is_title_layer in text_items:
        if not raw_text or not str(raw_text).strip():
            continue

        target_draw = title_draw if is_title_layer else persistent_draw
        field_coords = (
            explicit_coords.get(field_name)
            if isinstance(explicit_coords, Mapping) and isinstance(explicit_coords.get(field_name), Mapping)
            else None
        )
        eff_x = center_x
        eff_y = y_pos
        explicit_x_given = False
        explicit_y_given = False
        if field_coords is not None:
            if isinstance(field_coords.get("x"), int):
                eff_x = int(field_coords["x"])
                explicit_x_given = True
            if isinstance(field_coords.get("y"), int):
                eff_y = int(field_coords["y"])
                explicit_y_given = True
        if eff_y is None:
            continue

        # 校验/钳制显式锚点坐标
        if enforce_safe_area:
            if eff_x < x_min_px or eff_x > x_max_px:
                if explicit_x_given and safe_area_policy == "strict":
                    raise SafeAreaViolationError(
                        field=field_name,
                        axis="x",
                        value=eff_x,
                        min_px=x_min_px,
                        max_px=x_max_px,
                    )
                old_x = eff_x
                eff_x = max(x_min_px, min(x_max_px, eff_x))
                safe_area_clamped = True
                warnings.append(
                    f"WARN: safe_area_clamped: {field_name}.x={old_x} clamped to {eff_x} ([{x_min_px}, {x_max_px}])"
                )
            if eff_y < y_min_px or eff_y > y_max_px:
                if explicit_y_given and safe_area_policy == "strict":
                    raise SafeAreaViolationError(
                        field=field_name,
                        axis="y",
                        value=eff_y,
                        min_px=y_min_px,
                        max_px=y_max_px,
                    )
                old_y = eff_y
                eff_y = max(y_min_px, min(y_max_px, eff_y))
                safe_area_clamped = True
                warnings.append(
                    f"WARN: safe_area_clamped: {field_name}.y={old_y} clamped to {eff_y} ([{y_min_px}, {y_max_px}])"
                )

        if prev_bottom_y is not None and not explicit_y_given and field_name in {"subtitle", "descriptor"}:
            eff_y = max(eff_y, prev_bottom_y + 12)

        cleaned = str(raw_text).strip()
        use_multiline = (field_name != "title") or (safe_area_9_16 is not None) or allow_multiline_titles
        if use_multiline:
            pil_font, final_sz, lines, measured_w, adjusted = fit_text_lines_to_safe_width(
                cleaned,
                field=field_name,
                font_path=resolved_font,
                base_size=base_sz,
                max_width=safe_max_w,
            )
        else:
            pil_font, final_sz, measured_w, adjusted = fit_text_to_safe_width(
                cleaned,
                field=field_name,
                font_path=resolved_font,
                base_size=base_sz,
                max_width=safe_max_w,
            )
            lines = [cleaned]

        line_step = max(final_sz + 8, int(round(final_sz * 1.24)))

        # 先求整块文本的真实可见 bbox（含全部行距与字形上下左右边缘），再决定整体位移、缩放或结构化拒绝
        bx0, by0, bx1, by1 = _measure_multiline_block_bbox(
            target_draw, lines, font=pil_font, anchor_x=eff_x, start_y=eff_y, line_step=line_step
        )
        if enforce_safe_area:
            avail_w = right_limit - left_limit
            avail_h = bottom_limit - top_limit

            # 若整块宽/高超过安全区容量，尝试逐步缩小字号以容纳；仍无法容纳则硬报错
            min_shrink_sz = max(12, int(math.floor(base_sz * 0.45)))
            while ((bx1 - bx0) > avail_w or (by1 - by0) > avail_h) and final_sz > min_shrink_sz:
                final_sz = max(min_shrink_sz, final_sz - 2)
                adjusted = True
                pil_font = _load_pil_font(resolved_font, final_sz)
                lines = _wrap_text_lines_to_width(cleaned, pil_font, safe_max_w) if use_multiline else [cleaned]
                measured_w = max((float(pil_font.getlength(ln)) for ln in lines), default=0.0)
                line_step = max(final_sz + 6, int(round(final_sz * 1.22)))
                bx0, by0, bx1, by1 = _measure_multiline_block_bbox(
                    target_draw, lines, font=pil_font, anchor_x=eff_x, start_y=eff_y, line_step=line_step
                )

            if (bx1 - bx0) > avail_w:
                raise TitleOverflowError(
                    field=field_name,
                    text=cleaned,
                    measured_width=float(bx1 - bx0),
                    max_width=avail_w,
                    min_font_size=final_sz,
                    suggested_max_chars=max(1, int(math.floor(avail_w / max(1.0, float(final_sz))))),
                )
            if (by1 - by0) > avail_h:
                raise SafeAreaViolationError(
                    field=field_name,
                    axis="y",
                    value=by1,
                    min_px=top_limit,
                    max_px=bottom_limit,
                )

            # 整块水平与垂直越界检查（捕获诸如两行标题起笔 y=y_max 导致整块向下越界的场景）
            if bx1 > right_limit or bx0 < left_limit:
                if explicit_x_given and safe_area_policy == "strict":
                    raise SafeAreaViolationError(
                        field=field_name,
                        axis="x",
                        value=bx1 if bx1 > right_limit else bx0,
                        min_px=left_limit,
                        max_px=right_limit,
                    )
                if bx1 > right_limit:
                    shift_x = bx1 - right_limit
                    eff_x -= shift_x
                    bx0 -= shift_x
                    bx1 -= shift_x
                if bx0 < left_limit:
                    shift_x = left_limit - bx0
                    eff_x += shift_x
                    bx0 += shift_x
                    bx1 += shift_x
                safe_area_clamped = True
                warnings.append(
                    f"WARN: safe_area_clamped: {field_name} horizontal block shifted to [{bx0}, {bx1}] within [{left_limit}, {right_limit}]"
                )

            if by1 > bottom_limit or by0 < top_limit:
                if explicit_y_given and safe_area_policy == "strict":
                    raise SafeAreaViolationError(
                        field=field_name,
                        axis="y",
                        value=by1 if by1 > bottom_limit else by0,
                        min_px=top_limit,
                        max_px=bottom_limit,
                    )
                if by1 > bottom_limit:
                    shift_y = by1 - bottom_limit
                    eff_y -= shift_y
                    by0 -= shift_y
                    by1 -= shift_y
                if by0 < top_limit:
                    shift_y = top_limit - by0
                    eff_y += shift_y
                    by0 += shift_y
                    by1 += shift_y
                safe_area_clamped = True
                warnings.append(
                    f"WARN: safe_area_clamped: {field_name} vertical block shifted to [{by0}, {by1}] within [{top_limit}, {bottom_limit}]"
                )

            # 最终复核整块可见 bbox 严禁越出像素安全区
            bx0, by0, bx1, by1 = _measure_multiline_block_bbox(
                target_draw, lines, font=pil_font, anchor_x=eff_x, start_y=eff_y, line_step=line_step
            )
            if bx0 < x_min_px or bx1 > x_max_px:
                raise SafeAreaViolationError(
                    field=field_name,
                    axis="x",
                    value=bx1 if bx1 > x_max_px else bx0,
                    min_px=x_min_px,
                    max_px=x_max_px,
                )
            if by0 < y_min_px or by1 > y_max_px:
                raise SafeAreaViolationError(
                    field=field_name,
                    axis="y",
                    value=by1 if by1 > y_max_px else by0,
                    min_px=y_min_px,
                    max_px=y_max_px,
                )

        if adjusted:
            adjusted_font_sizes[field_name] = final_sz

        cur_y = eff_y
        overall_bbox: list[int] | None = None
        for line in lines:
            draw_x = eff_x
            bbox = target_draw.textbbox((draw_x, cur_y), line, font=pil_font, anchor="mt")
            if enforce_safe_area:
                if bbox[2] > right_limit:
                    draw_x -= int(math.ceil(bbox[2] - right_limit))
                    bbox = target_draw.textbbox((draw_x, cur_y), line, font=pil_font, anchor="mt")
                    safe_area_clamped = True
                if bbox[0] < left_limit:
                    draw_x += int(math.ceil(left_limit - bbox[0]))
                    bbox = target_draw.textbbox((draw_x, cur_y), line, font=pil_font, anchor="mt")
                    safe_area_clamped = True
            target_draw.text((draw_x, cur_y), line, font=pil_font, fill=(*fill_rgb, 255), anchor="mt")
            ib = [int(round(v)) for v in bbox]
            if overall_bbox is None:
                overall_bbox = ib
            else:
                overall_bbox = [
                    min(overall_bbox[0], ib[0]),
                    min(overall_bbox[1], ib[1]),
                    max(overall_bbox[2], ib[2]),
                    max(overall_bbox[3], ib[3]),
                ]
            cur_y += line_step

        assert overall_bbox is not None
        prev_bottom_y = overall_bbox[3]
        drawn_texts[field_name] = {
            "text": cleaned,
            "lines": lines,
            "font_size": final_sz,
            "adjusted": adjusted,
            "measured_width": round(measured_w, 1),
            "bbox": overall_bbox,
            "layer": "title" if is_title_layer else "persistent",
        }

    # 4. 品牌水印（属于常驻层，9:16 模式下同样受安全区约束，绝不随正文起显延迟）
    wm_meta = None
    if isinstance(brand_profile, Mapping) and isinstance(brand_profile.get("watermark"), Mapping):
        wm_meta = _draw_watermark(
            persistent_canvas,
            watermark=brand_profile["watermark"],
            layout=layout,
            font_path=resolved_font,
            text_color=text_primary_rgb,
            safe_bounds=safe_bounds,
            safe_area_policy=safe_area_policy,
            warnings=warnings,
        )
        if isinstance(wm_meta, dict) and wm_meta.get("clamped"):
            safe_area_clamped = True

    # 5. 原子落盘：当标题需要定时起显/隐去且存在常驻底图元素时，分离常驻层与标题层 PNG
    out = Path(output_path)
    has_title_pixels = any(k in drawn_texts for k in ("title", "subtitle", "descriptor"))
    has_persistent_pixels = bool(
        eff_scrim
        or progress_segments
        or (progress_backing_strip is not None)
        or ("footer" in drawn_texts)
        or (wm_meta is not None)
    )
    title_is_timed = bool(
        show_titles
        and has_title_pixels
        and (
            (title_enable_from_ms is not None and title_enable_from_ms > 0)
            or (resolved_title_disable_ms is not None)
        )
    )

    split_title_layer = bool(title_is_timed and has_persistent_pixels)
    title_plate_path: str | None = None
    title_plate_sha256: str | None = None

    if split_title_layer:
        out_sha = _save_png_atomic(persistent_canvas, out)
        resolved_title_out = (
            Path(title_output_path)
            if title_output_path is not None
            else out.with_name(f"{out.stem}_title{out.suffix}")
        )
        title_plate_sha256 = _save_png_atomic(title_canvas, resolved_title_out)
        title_plate_path = str(resolved_title_out)
    else:
        combined_canvas = persistent_canvas.copy()
        combined_canvas.alpha_composite(title_canvas)
        out_sha = _save_png_atomic(combined_canvas, out)

    render_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "output_path": str(out),
        "width": layout.width,
        "height": layout.height,
        "layout_mode": layout.mode,
        "aspect_ratio": layout.aspect_ratio,
        "safe_zone_preset": layout.safe_zone.name,
        "font_used": str(resolved_font) if resolved_font else "pillow_default",
        "title_font_size": layout.title_size,
        "caption_font_size": layout.caption_size,
        "font_sizes_resolved": {
            "title": layout.title_size,
            "subtitle": layout.subtitle_size,
            "caption": layout.caption_size,
            "descriptor": layout.desc_size,
            "footer": layout.footer_size,
        },
        "scrim_enabled": eff_scrim,
        "progress_bar_enabled": progress_enabled,
        "progress_bar_appear_section": progress_bar_appear_section,
        "progress_enable_from_ms": progress_enable_from_ms,
        "progress_bar_deferred_to_ass": progress_bar_deferred_to_ass,
        "progress_backing_strip": progress_backing_strip,
        "title_appear_section": title_appear_section,
        "title_enable_from_ms": title_enable_from_ms,
        "title_disable_from_ms": resolved_title_disable_ms,
        "title_style": "editorial_frameless" if use_editorial_frameless else (str(title_style) if title_style else "classic"),
        "static_title_plate_suppressed": bool(suppress_static_title_plate),
        "split_title_layer": split_title_layer,
        "title_plate_path": title_plate_path,
        "title_plate_sha256": title_plate_sha256,
        "safe_area_9_16": norm_safe_area,
        "safe_area_clamped": safe_area_clamped,
        "warnings": warnings,
        "progress_segments": progress_segments,
        "drawn_texts": drawn_texts,
        "adjusted_font_sizes": adjusted_font_sizes,
        "watermark": wm_meta,
        "render_ms": render_ms,
        "sha256": out_sha,
    }


# 兼容设计文档 08-v3 命名约定
render_static_plate = render_plate


__all__ = [
    "DEFAULT_SAFE_AREA_9_16",
    "FadeConfig",
    "LAYOUT_PRESETS",
    "LayoutSpec",
    "SAFE_ZONE_PRESETS",
    "SafeAreaViolationError",
    "SafeZoneSpec",
    "TitleOverflowError",
    "VALID_PROGRESS_BAR_APPEAR_SECTIONS",
    "VALID_SAFE_AREA_POLICIES",
    "VALID_TITLE_APPEAR_SECTIONS",
    "build_gradient_strip_rgba",
    "compute_chapter_segments",
    "compute_progress_backing_strip_box",
    "find_system_font",
    "fit_text_lines_to_safe_width",
    "fit_text_to_safe_width",
    "normalize_safe_area_9_16",
    "render_gradient_layer",
    "render_plate",
    "render_static_plate",
    "resolve_font_sizes",
    "resolve_layout",
    "resolve_ttc_font_index",
    "safe_area_to_pixels",
]
