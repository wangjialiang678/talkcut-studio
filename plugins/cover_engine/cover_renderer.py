"""多画幅并行封面渲染引擎（3:4 + 4:3 + 16:9 + 25% 缩略图 + 防压脸布局求解）。

核心不变量：
- 并行输出三画幅正图：
  - `34` : `1080×1440` + `270×360` 缩略图
  - `43` : `1440×1080` + `360×270` 缩略图（严禁侵入底 17% `y > 896`）
  - `169`: `1920×1080` + `480×270` 缩略图（严禁侵入底 17% `y > 896` 及右下时长角标 `[1640..1920, 940..1080]`）
- 严格执行 `MAX_UPSCALE = 1.10` 防糊脸铁律；
- 碰撞求解器：`IoU(text_box, face_safe) == 0.0`，4:3/16:9 按人脸重心自动左右镜像防压脸；
- 双渲染模式：`cutout_poster`（人像透明 PNG 可用时）与 `editorial_frame`（非 macOS/无抠图优雅降级）。
"""

from __future__ import annotations

import concurrent.futures
import math
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

MAX_UPSCALE = 1.10

ASPECT_SPECS: dict[str, dict[str, Any]] = {
    "34": {
        "width": 1080,
        "height": 1440,
        "thumb_size": (270, 360),
        "safe_top": 56,
        "safe_bottom": 1340,
        "safe_left": 46,
        "safe_right": 1034,
        "series_strip_h": 72,
        "badge_rect": None,
    },
    "43": {
        "width": 1440,
        "height": 1080,
        "thumb_size": (360, 270),
        "safe_top": 64,
        "safe_bottom": 896,  # 避让底 17% (1080 * 0.83 = 896.4)
        "safe_left": 52,
        "safe_right": 1388,
        "series_strip_h": 68,
        "badge_rect": None,
    },
    "169": {
        "width": 1920,
        "height": 1080,
        "thumb_size": (480, 270),
        "safe_top": 72,
        "safe_bottom": 896,  # 避让底 17%
        "safe_left": 76,
        "safe_right": 1844,
        "series_strip_h": 68,
        "badge_rect": (1640, 940, 1920, 1080),  # YouTube / B站右下时长角标禁区
    },
    "916": {
        "width": 1080,
        "height": 1920,
        "thumb_size": (270, 480),
        "safe_top": 276,      # 严格落入居中 3:4 (240..1680) 视窗内，视频号首帧自动裁切零截断
        "safe_bottom": 1620,
        "safe_left": 46,
        "safe_right": 1034,
        "series_strip_h": 72,
        "badge_rect": None,
    },
}

_FONT_CANDIDATES: tuple[str, ...] = (
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/Library/Fonts/Arial Unicode.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
)


# ============ 纯几何防压脸碰撞求解器（零第三方依赖） ============


def compute_face_safe_box(
    face_bbox_norm: Sequence[float] | None,
    canvas_w: int,
    canvas_h: int,
) -> tuple[int, int, int, int] | None:
    """将归一化人脸框 [x, y, w, h] 映射至像素并外扩安全护脸盒（top+18%, bottom+12%, lr+15%）。"""
    if not face_bbox_norm or len(face_bbox_norm) != 4:
        return None
    fx, fy, fw, fh = [float(v) for v in face_bbox_norm]
    if fw <= 0.0 or fh <= 0.0:
        return None

    x0 = (fx - 0.15 * fw) * canvas_w
    y0 = (fy - 0.18 * fh) * canvas_h
    x1 = (fx + 1.15 * fw) * canvas_w
    y1 = (fy + 1.12 * fh) * canvas_h
    return (
        max(0, int(math.floor(x0))),
        max(0, int(math.floor(y0))),
        min(canvas_w, int(math.ceil(x1))),
        min(canvas_h, int(math.ceil(y1))),
    )


def rect_iou(box_a: tuple[int, int, int, int] | None, box_b: tuple[int, int, int, int] | None) -> float:
    """计算两个像素矩形 `(x0, y0, x1, y1)` 的交并比 IoU。"""
    if box_a is None or box_b is None:
        return 0.0
    ix0 = max(box_a[0], box_b[0])
    iy0 = max(box_a[1], box_b[1])
    ix1 = min(box_a[2], box_b[2])
    iy1 = min(box_a[3], box_b[3])
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    inter = (ix1 - ix0) * (iy1 - iy0)
    area_a = max(0, box_a[2] - box_a[0]) * max(0, box_a[3] - box_a[1])
    area_b = max(0, box_b[2] - box_b[0]) * max(0, box_b[3] - box_b[1])
    union = area_a + area_b - inter
    if union <= 0:
        return 0.0
    return inter / union


def compute_clamped_portrait_size(
    orig_w: int,
    orig_h: int,
    slot_w: int,
    slot_h: int,
    *,
    max_upscale: float = MAX_UPSCALE,
) -> tuple[int, int, float]:
    """按 `MAX_UPSCALE=1.10` 防糊脸铁律计算人像缩放目标尺寸与实际缩放比。"""
    if orig_w <= 0 or orig_h <= 0:
        return max(1, slot_w), max(1, slot_h), 1.0
    scale = min(slot_w / orig_w, slot_h / orig_h, max_upscale)
    scale = max(0.1, scale)
    return max(1, int(round(orig_w * scale))), max(1, int(round(orig_h * scale))), round(scale, 4)


def solve_cover_layout(
    aspect: str,
    face_bbox_norm: Sequence[float] | None,
) -> dict[str, Any]:
    """根据画幅与人脸框求解零压脸（IoU == 0.0）文字槽位、人像槽位与系列底条位置。

    - 4:3 / 16:9：若人脸重心 `face_cx < 0.48`（人在左侧）自动镜像，文字移至右侧列；
      全部文字与系列底条严守 `y <= 896`（避让底 17% 与 16:9 右下角标）。
    - 3:4：依次评估 `top_left` / `bottom_above_strip` / `upper_band` 槽位，锁定 `IoU == 0.0`。
    """
    spec = ASPECT_SPECS[aspect]
    w = spec["width"]
    h = spec["height"]
    safe_top = spec["safe_top"]
    safe_bottom = spec["safe_bottom"]
    safe_left = spec["safe_left"]
    safe_right = spec["safe_right"]
    strip_h = spec["series_strip_h"]

    # 系列底条严格停靠在 safe_bottom 之上
    strip_box = (safe_left, safe_bottom - strip_h, safe_right, safe_bottom)
    content_bottom = strip_box[1] - 18

    face_safe = compute_face_safe_box(face_bbox_norm, w, h)
    face_cx = (float(face_bbox_norm[0]) + float(face_bbox_norm[2]) * 0.5) if (face_bbox_norm and len(face_bbox_norm) == 4) else 0.65

    if aspect in ("43", "169"):
        mirrored = face_cx < 0.48
        if not mirrored:
            # 常态：人在中右，文字居左
            text_side = "left"
            max_tx1 = int(w * (0.58 if aspect == "169" else 0.56))
            if face_safe is not None and face_safe[0] > safe_left + 260:
                max_tx1 = min(max_tx1, face_safe[0] - 20)
            text_box = (safe_left, safe_top + 16, max(safe_left + 240, max_tx1), content_bottom)
            portrait_box = (max(text_box[2] + 12, int(w * 0.46)), safe_top, w, h)
        else:
            # 自动镜像：人在左侧，文字居右
            text_side = "right"
            min_tx0 = int(w * (0.42 if aspect == "169" else 0.44))
            if face_safe is not None and face_safe[2] < safe_right - 260:
                min_tx0 = max(min_tx0, face_safe[2] + 20)
            text_box = (min(safe_right - 240, min_tx0), safe_top + 16, safe_right, content_bottom)
            portrait_box = (0, safe_top, min(text_box[0] - 12, int(w * 0.54)), h)

        # 若极端大脸导致左右列仍有微重叠，尝试在护脸盒上方/下方找不重叠带
        iou = rect_iou(text_box, face_safe)
        if iou > 0.0 and face_safe is not None:
            alt_candidates = []
            if face_safe[0] - safe_left >= 220:
                alt_candidates.append(("left", (safe_left, safe_top + 16, face_safe[0] - 12, content_bottom)))
            if safe_right - face_safe[2] >= 220:
                alt_candidates.append(("right", (face_safe[2] + 12, safe_top + 16, safe_right, content_bottom)))
            if face_safe[1] - safe_top >= 180:
                alt_candidates.append(("top", (safe_left, safe_top, safe_right, face_safe[1] - 12)))
            if content_bottom - face_safe[3] >= 180:
                alt_candidates.append(("bottom", (safe_left, face_safe[3] + 12, safe_right, content_bottom)))
            for side_name, box in alt_candidates:
                if rect_iou(box, face_safe) == 0.0:
                    text_side = side_name
                    text_box = box
                    iou = 0.0
                    break

        return {
            "aspect": aspect,
            "canvas_size": (w, h),
            "text_side": text_side,
            "mirrored": mirrored,
            "text_box": text_box,
            "portrait_box": portrait_box,
            "series_strip_box": strip_box,
            "face_safe_box": face_safe,
            "iou": round(iou, 6),
            "bottom_clearance_ok": text_box[3] <= safe_bottom and strip_box[3] <= safe_bottom,
        }

    # 3:4 竖幅候选槽位评估（优先顶部错落巨字，若压脸则切底部或对侧）
    candidates_34: list[tuple[str, tuple[int, int, int, int]]] = [
        ("top_left", (safe_left, safe_top + 12, safe_right, min(520, content_bottom))),
        ("bottom_above_strip", (safe_left, max(safe_top + 480, content_bottom - 380), safe_right, content_bottom)),
    ]
    if face_safe is not None:
        if face_safe[1] - safe_top >= 200:
            candidates_34.insert(0, ("above_face", (safe_left, safe_top + 12, safe_right, face_safe[1] - 16)))
        if content_bottom - face_safe[3] >= 200:
            candidates_34.append(("below_face", (safe_left, face_safe[3] + 16, safe_right, content_bottom)))
        if face_safe[0] - safe_left >= 300:
            candidates_34.append(("left_of_face", (safe_left, safe_top + 24, face_safe[0] - 16, content_bottom)))
        if safe_right - face_safe[2] >= 300:
            candidates_34.append(("right_of_face", (face_safe[2] + 16, safe_top + 24, safe_right, content_bottom)))

    best_slot = candidates_34[0]
    best_iou = rect_iou(best_slot[1], face_safe)
    for cand in candidates_34:
        c_iou = rect_iou(cand[1], face_safe)
        if c_iou < best_iou:
            best_slot = cand
            best_iou = c_iou
        if best_iou == 0.0:
            break

    portrait_box_34 = (int(w * 0.16), int(h * 0.30), w, h)
    return {
        "aspect": aspect,
        "canvas_size": (w, h),
        "text_side": best_slot[0],
        "mirrored": False,
        "text_box": best_slot[1],
        "portrait_box": portrait_box_34,
        "series_strip_box": strip_box,
        "face_safe_box": face_safe,
        "iou": round(best_iou, 6),
        "bottom_clearance_ok": best_slot[1][3] <= safe_bottom and strip_box[3] <= safe_bottom,
    }


# ============ Pillow 图像与艺术字渲染实现 ============


def _hex_to_rgba(hex_color: str, alpha: int = 255) -> tuple[int, int, int, int]:
    cleaned = (hex_color or "#F5C542").strip().lstrip("#")
    if len(cleaned) == 3:
        cleaned = "".join(c * 2 for c in cleaned)
    if len(cleaned) != 6:
        return (245, 197, 66, alpha)
    try:
        return (int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16), alpha)
    except ValueError:
        return (245, 197, 66, alpha)


def _load_font(size: int, preferred_path: str | None = None) -> Any:
    from PIL import ImageFont

    candidates: list[str] = []
    if preferred_path:
        candidates.append(str(preferred_path))
    candidates.extend(_FONT_CANDIDATES)
    for path in candidates:
        if Path(path).is_file():
            try:
                return ImageFont.truetype(path, size=max(12, int(size)))
            except OSError:
                continue
    return ImageFont.load_default()


def _make_blurred_backdrop(src_img: Any, target_w: int, target_h: int, bg_dark: tuple[int, int, int, int]) -> Any:
    from PIL import Image, ImageEnhance, ImageFilter

    sw, sh = src_img.size
    scale = max(target_w / max(1, sw), target_h / max(1, sh))
    rw, rh = max(target_w, int(round(sw * scale))), max(target_h, int(round(sh * scale)))
    resized = src_img.convert("RGB").resize((rw, rh), Image.Resampling.LANCZOS)
    x0 = (rw - target_w) // 2
    y0 = (rh - target_h) // 2
    cropped = resized.crop((x0, y0, x0 + target_w, y0 + target_h))
    blurred = cropped.filter(ImageFilter.GaussianBlur(radius=14))
    darkened = ImageEnhance.Brightness(blurred).enhance(0.38).convert("RGBA")
    tint = Image.new("RGBA", (target_w, target_h), (bg_dark[0], bg_dark[1], bg_dark[2], 125))
    return Image.alpha_composite(darkened, tint)


def _add_radial_spotlight(canvas: Any, cx: int, cy: int, radius: int, accent_rgba: tuple[int, int, int, int]) -> Any:
    from PIL import Image

    w, h = canvas.size
    # 低分辨率生成径向光晕再双线性放大，速度提升 20x
    lw, lh = max(64, w // 8), max(64, h // 8)
    lcx, lcy, lr = cx / 8.0, cy / 8.0, max(8.0, radius / 8.0)
    buf = bytearray(lw * lh * 4)
    r_c, g_c, b_c, _ = accent_rgba
    idx = 0
    for y in range(lh):
        dy = y - lcy
        for x in range(lw):
            dx = x - lcx
            dist = math.hypot(dx, dy) / lr
            a = int(max(0.0, (1.0 - dist) ** 2.2) * 115) if dist < 1.0 else 0
            buf[idx] = r_c
            buf[idx + 1] = g_c
            buf[idx + 2] = b_c
            buf[idx + 3] = a
            idx += 4
    glow = Image.frombytes("RGBA", (lw, lh), bytes(buf)).resize((w, h), Image.Resampling.BILINEAR)
    return Image.alpha_composite(canvas, glow)


def _add_directional_scrim(canvas: Any, text_side: str, bg_dark: tuple[int, int, int, int]) -> Any:
    from PIL import Image

    w, h = canvas.size
    r_c, g_c, b_c, _ = bg_dark
    if text_side in ("left", "right"):
        strip = bytearray(w * 4)
        for x in range(w):
            p = x / max(1, w - 1)
            strength = (1.0 - p) if text_side == "left" else p
            a = int(max(0.0, min(1.0, (strength - 0.15) / 0.85)) ** 1.3 * 195)
            strip[x * 4 : x * 4 + 4] = bytes((r_c, g_c, b_c, a))
        scrim = Image.frombytes("RGBA", (w, 1), bytes(strip)).resize((w, h), Image.Resampling.NEAREST)
    else:
        strip = bytearray(h * 4)
        for y in range(h):
            p = y / max(1, h - 1)
            strength = (1.0 - p) if text_side in ("top_left", "above_face", "top") else p
            a = int(max(0.0, min(1.0, (strength - 0.25) / 0.75)) ** 1.3 * 195)
            strip[y * 4 : y * 4 + 4] = bytes((r_c, g_c, b_c, a))
        scrim = Image.frombytes("RGBA", (1, h), bytes(strip)).resize((w, h), Image.Resampling.NEAREST)
    return Image.alpha_composite(canvas, scrim)


def _apply_horizontal_feather(img_rgba: Any, feather_px: int, edge: str = "left") -> Any:
    from PIL import Image

    w, h = img_rgba.size
    f_px = max(1, min(feather_px, w // 2))
    alpha_row = bytearray(w)
    for x in range(w):
        if edge == "left":
            val = int(255 * (x / f_px)) if x < f_px else 255
        else:
            rem = w - 1 - x
            val = int(255 * (rem / f_px)) if rem < f_px else 255
        alpha_row[x] = max(0, min(255, val))
    mask = Image.frombytes("L", (w, 1), bytes(alpha_row)).resize((w, h), Image.Resampling.NEAREST)
    out = img_rgba.copy()
    out.putalpha(mask)
    return out


def _compose_editorial_frame(
    src_img: Any,
    layout: Mapping[str, Any],
    bg_dark: tuple[int, int, int, int],
) -> tuple[Any, float]:
    from PIL import Image

    w, h = layout["canvas_size"]
    aspect = layout["aspect"]
    sw, sh = src_img.size

    if aspect in ("34", "916"):
        # 16:9 实拍图 → 3:4 / 9:16：以人脸中心裁切（不拉伸变形），配合模糊深底衔接
        scale = h / max(1, sh)
        if scale <= MAX_UPSCALE and sw * scale >= w:
            nw, nh = int(round(sw * scale)), h
            resized = src_img.convert("RGBA").resize((nw, nh), Image.Resampling.LANCZOS)
            face_safe = layout.get("face_safe_box")
            cx_ratio = 0.5
            if face_safe is not None:
                cx_ratio = ((face_safe[0] + face_safe[2]) * 0.5) / max(1, w)
            x0 = max(0, min(nw - w, int(round(nw * cx_ratio - w * 0.5))))
            return resized.crop((x0, 0, x0 + w, h)), round(scale, 4)

        canvas = _make_blurred_backdrop(src_img, w, h, bg_dark)
        pw, ph, actual_scale = compute_clamped_portrait_size(sw, sh, w, int(h * 0.72), max_upscale=MAX_UPSCALE)
        sharp = src_img.convert("RGBA").resize((pw, ph), Image.Resampling.LANCZOS)
        canvas.alpha_composite(sharp, ((w - pw) // 2, (h - ph) // 2))
        return canvas, actual_scale

    # 4:3 / 16:9：模糊暗底 + 原清人像停靠文字对侧并施加 160px 边缘羽化
    canvas = _make_blurred_backdrop(src_img, w, h, bg_dark)
    slot_w = int(w * 0.62)
    pw, ph, actual_scale = compute_clamped_portrait_size(sw, sh, slot_w, h, max_upscale=MAX_UPSCALE)
    sharp = src_img.convert("RGBA").resize((pw, ph), Image.Resampling.LANCZOS)
    if layout["text_side"] == "left":
        feathered = _apply_horizontal_feather(sharp, min(160, pw // 3), edge="left")
        px = w - pw
    else:
        feathered = _apply_horizontal_feather(sharp, min(160, pw // 3), edge="right")
        px = 0
    py = max(0, (h - ph) // 2)
    canvas.alpha_composite(feathered, (px, py))
    return canvas, actual_scale


def _compose_cutout_poster(
    src_img: Any,
    cutout_img: Any,
    layout: Mapping[str, Any],
    bg_dark: tuple[int, int, int, int],
    accent_rgba: tuple[int, int, int, int],
) -> tuple[Any, float]:
    from PIL import Image, ImageFilter

    w, h = layout["canvas_size"]
    canvas = _make_blurred_backdrop(src_img, w, h, bg_dark)
    px0, py0, px1, py1 = layout["portrait_box"]
    slot_w = max(120, px1 - px0)
    slot_h = max(120, py1 - py0)

    cw, ch = cutout_img.size
    pw, ph, actual_scale = compute_clamped_portrait_size(cw, ch, slot_w, slot_h, max_upscale=MAX_UPSCALE)
    resized = cutout_img.convert("RGBA").resize((pw, ph), Image.Resampling.LANCZOS)

    # 贴底放置人像
    paste_x = px0 + (slot_w - pw) // 2
    paste_y = h - ph

    # 在人像肩部后方加品牌径向聚光灯
    canvas = _add_radial_spotlight(canvas, paste_x + pw // 2, paste_y + int(ph * 0.35), int(max(pw, ph) * 0.72), accent_rgba)

    # 人像背光轮廓阴影
    alpha_ch = resized.getchannel("A")
    glow_layer = Image.new("RGBA", (pw, ph), (accent_rgba[0], accent_rgba[1], accent_rgba[2], 145))
    glow_layer.putalpha(alpha_ch.filter(ImageFilter.GaussianBlur(radius=12)))
    canvas.alpha_composite(glow_layer, (max(0, paste_x - 4), max(0, paste_y - 4)))
    canvas.alpha_composite(resized, (paste_x, paste_y))
    return canvas, actual_scale


_PLACEHOLDER_SERIES_NAMES: frozenset[str] = frozenset(
    {
        "",
        "[留空]",
        "留空",
        "none",
        "null",
        "default",
        "default brand",
        "默认品牌",
        "默认品牌配置",
    }
)


def _is_placeholder_cover_label(value: Any) -> bool:
    if value is None:
        return True
    cleaned = str(value).strip()
    return cleaned.lower() in _PLACEHOLDER_SERIES_NAMES


def _resolve_series_name(cover_spec: Mapping[str, Any], brand_profile: Mapping[str, Any]) -> str:
    """解析封面底栏文案：若 footer/series_name 显式为空或 [留空]，或品牌名为「默认品牌配置」，直接隐藏底栏。"""

    if "footer" in cover_spec:
        raw_footer = cover_spec.get("footer")
        if _is_placeholder_cover_label(raw_footer):
            return ""
        return str(raw_footer).strip()

    if "series_name" in cover_spec:
        raw_series = cover_spec.get("series_name")
        if _is_placeholder_cover_label(raw_series):
            return ""
        return str(raw_series).strip()

    raw_brand = brand_profile.get("display_name")
    if _is_placeholder_cover_label(raw_brand):
        return ""
    return str(raw_brand).strip()


def _draw_typography_and_strip(
    canvas: Any,
    layout: Mapping[str, Any],
    cover_spec: Mapping[str, Any],
    brand_profile: Mapping[str, Any],
) -> dict[str, Any]:
    from PIL import Image, ImageDraw

    w, h = layout["canvas_size"]
    tx0, ty0, tx1, ty1 = layout["text_box"]
    box_w = max(160, tx1 - tx0)
    box_h = max(120, ty1 - ty0)

    palette = brand_profile.get("palette") if isinstance(brand_profile.get("palette"), Mapping) else {}
    typo = brand_profile.get("typography") if isinstance(brand_profile.get("typography"), Mapping) else {}
    watermark = brand_profile.get("watermark") if isinstance(brand_profile.get("watermark"), Mapping) else {}

    accent_rgba = _hex_to_rgba(str(palette.get("accent") or "#F5C542"))
    text_rgba = _hex_to_rgba(str(palette.get("text_primary") or "#FFFFFF"))
    ink_rgba = _hex_to_rgba(str(palette.get("bg_dark") or "#0B0F1A"))
    font_path = typo.get("display_font_path") or typo.get("font_path")

    small_lines = [str(s).strip() for s in (cover_spec.get("small_lines") or []) if str(s).strip()]
    accent_lines = [str(s).strip() for s in (cover_spec.get("accent_lines") or []) if str(s).strip()]
    if not small_lines and not accent_lines:
        fallback_title = str(cover_spec.get("title") or "AI 视频精剪实战").strip()
        accent_lines = [fallback_title]
    raw_tag_pill = cover_spec.get("tag_pill")
    tag_pill = "" if _is_placeholder_cover_label(raw_tag_pill) else str(raw_tag_pill).strip()

    # 2x 超采样图层绘制艺术字
    ss = 2
    layer = Image.new("RGBA", (w * ss, h * ss), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)

    base_small_fs = 68 if layout["aspect"] == "169" else (58 if layout["aspect"] == "43" else 60)
    base_accent_fs = int(round(base_small_fs * 1.50))

    # 结合槽位宽高自适应缩放字号，绝不改写文案且绝不溢出 text_box
    scale_factor = 1.0
    lines_plan: list[tuple[str, bool, int]] = []
    for _ in range(12):
        s_fs = max(24, int(round(base_small_fs * scale_factor)))
        a_fs = max(32, int(round(base_accent_fs * scale_factor)))
        f_small = _load_font(s_fs * ss, font_path)
        f_accent = _load_font(a_fs * ss, font_path)

        total_h_px = (54 if tag_pill else 0)
        max_line_w_px = 0.0
        cur_plan: list[tuple[str, bool, int]] = []
        for txt in small_lines:
            bb = draw.textbbox((0, 0), txt, font=f_small, stroke_width=max(2, int(s_fs * ss * 0.08)))
            lw = (bb[2] - bb[0]) / ss
            lh = (bb[3] - bb[1]) / ss
            max_line_w_px = max(max_line_w_px, lw)
            total_h_px += int(lh * 1.24)
            cur_plan.append((txt, False, s_fs))
        for txt in accent_lines:
            bb = draw.textbbox((0, 0), txt, font=f_accent, stroke_width=max(3, int(a_fs * ss * 0.08)))
            lw = (bb[2] - bb[0]) / ss
            lh = (bb[3] - bb[1]) / ss
            max_line_w_px = max(max_line_w_px, lw)
            total_h_px += int(lh * 1.22)
            cur_plan.append((txt, True, a_fs))

        lines_plan = cur_plan
        if max_line_w_px <= box_w - 20 and total_h_px <= box_h - 12:
            break
        scale_factor *= 0.86

    cur_y = ty0 + 8
    actual_x0, actual_y0, actual_x1, actual_y1 = tx1, ty1, tx0, ty0

    # 可选角标 pill
    if tag_pill:
        pill_fs = max(22, int(round(28 * scale_factor)))
        f_pill = _load_font(pill_fs * ss, font_path)
        pbb = draw.textbbox((0, 0), tag_pill, font=f_pill)
        pw = int((pbb[2] - pbb[0]) / ss) + 34
        ph = int((pbb[3] - pbb[1]) / ss) + 18
        px = tx0 if layout["text_side"] != "right" else max(tx0, tx1 - pw)
        draw.rounded_rectangle(
            [px * ss, cur_y * ss, (px + pw) * ss, (cur_y + ph) * ss],
            radius=12 * ss,
            fill=accent_rgba,
        )
        draw.text((px * ss + 17 * ss, cur_y * ss + 7 * ss), tag_pill, font=f_pill, fill=ink_rgba)
        actual_x0 = min(actual_x0, px)
        actual_y0 = min(actual_y0, cur_y)
        actual_x1 = max(actual_x1, px + pw)
        actual_y1 = max(actual_y1, cur_y + ph)
        cur_y += ph + 16

    for txt, is_accent, fs in lines_plan:
        font = _load_font(fs * ss, font_path)
        stroke_w = max(2, int(round(fs * ss * 0.08)))
        bb = draw.textbbox((0, 0), txt, font=font, stroke_width=stroke_w)
        lw = int(math.ceil((bb[2] - bb[0]) / ss))
        lh = int(math.ceil((bb[3] - bb[1]) / ss))
        x = tx0 if layout["text_side"] != "right" else max(tx0, tx1 - lw)
        fill = accent_rgba if is_accent else text_rgba
        dx = int(round(fs * 0.05 * ss))
        dy = int(round(fs * 0.06 * ss))
        # 硬投影
        draw.text((x * ss + dx, cur_y * ss + dy), txt, font=font, fill=(10, 13, 36, 215), stroke_width=stroke_w, stroke_fill=(10, 13, 36, 215))
        # 主字 + 深描边
        draw.text((x * ss, cur_y * ss), txt, font=font, fill=fill, stroke_width=stroke_w, stroke_fill=ink_rgba)
        actual_x0 = min(actual_x0, x)
        actual_y0 = min(actual_y0, cur_y)
        actual_x1 = max(actual_x1, min(tx1, x + lw))
        actual_y1 = max(actual_y1, min(ty1, cur_y + lh))
        cur_y += int(lh * 1.18) + 6

    downsampled = layer.resize((w, h), Image.Resampling.LANCZOS)
    canvas.alpha_composite(downsampled)

    # 绘制系列锚点条 SeriesStrip（严格停靠在 safe_bottom 之上；留空/占位默认品牌名直接隐藏底栏）
    sx0, sy0, sx1, sy1 = layout["series_strip_box"]
    series_name = _resolve_series_name(cover_spec, brand_profile)
    logo_path = watermark.get("logo_path") or brand_profile.get("logo_path")
    if series_name or (logo_path and Path(str(logo_path)).is_file()):
        strip_draw = ImageDraw.Draw(canvas)
        strip_draw.rounded_rectangle(
            [sx0, sy0, sx1, sy1],
            radius=12,
            fill=(ink_rgba[0], ink_rgba[1], ink_rgba[2], 175),
            outline=(accent_rgba[0], accent_rgba[1], accent_rgba[2], 200),
            width=2,
        )
        cur_sx = sx0 + 18
        if logo_path and Path(str(logo_path)).is_file():
            try:
                with Image.open(str(logo_path)) as logo_im:
                    lh_target = max(24, (sy1 - sy0) - 18)
                    lw_target = max(24, int(round(logo_im.width * lh_target / max(1, logo_im.height))))
                    logo_rgba = logo_im.convert("RGBA").resize((lw_target, lh_target), Image.Resampling.LANCZOS)
                    canvas.alpha_composite(logo_rgba, (cur_sx, sy0 + ((sy1 - sy0) - lh_target) // 2))
                    cur_sx += lw_target + 14
            except OSError:
                pass
        if series_name:
            f_strip = _load_font(28, font_path)
            strip_draw.text((cur_sx, sy0 + 16), series_name, font=f_strip, fill=text_rgba)

    rendered_text_box = (actual_x0, actual_y0, actual_x1, actual_y1) if actual_x1 > actual_x0 else layout["text_box"]
    actual_iou = rect_iou(rendered_text_box, layout.get("face_safe_box"))
    return {
        "rendered_text_box": rendered_text_box,
        "font_scale_factor": round(scale_factor, 3),
        "actual_iou": round(actual_iou, 6),
    }


def render_single_aspect(
    aspect: str,
    *,
    source_image_path: str | Path,
    out_dir: str | Path,
    cover_spec: Mapping[str, Any],
    brand_profile: Mapping[str, Any] | None = None,
    cutout_image_path: str | Path | None = None,
    face_bbox_norm: Sequence[float] | None = None,
) -> dict[str, Any]:
    """渲染单画幅封面正图与 25% 缩略图。"""
    from PIL import Image

    brand = dict(brand_profile) if isinstance(brand_profile, Mapping) else {}
    palette = brand.get("palette") if isinstance(brand.get("palette"), Mapping) else {}
    bg_dark = _hex_to_rgba(str(palette.get("bg_dark") or "#0B0F1A"))
    accent_rgba = _hex_to_rgba(str(palette.get("accent") or "#F5C542"))

    out_root = Path(out_dir)
    out_root.mkdir(parents=True, exist_ok=True)
    spec_aspect = ASPECT_SPECS[aspect]
    canvas_size = (spec_aspect["width"], spec_aspect["height"])

    # 可扩展风格模板路由：当 cover_spec 声明 template（如 scene-dual-blue / poster-cutout-blue）时启用
    template_id = str(cover_spec.get("template") or "").strip().lower()
    if template_id and template_id not in ("legacy", "auto"):
        import templates as cover_templates  # type: ignore[import-not-found]

        if template_id in cover_templates.SUPPORTED_TEMPLATES:
            with Image.open(source_image_path) as src_im:
                cut_im_loaded = None
                if cutout_image_path is not None and Path(cutout_image_path).is_file():
                    cut_im_loaded = Image.open(cutout_image_path).convert("RGBA")
                try:
                    canvas, meta = cover_templates.render_template_aspect(
                        template_id,
                        aspect,
                        src_img=src_im,
                        cutout_img=cut_im_loaded,
                        canvas_size=canvas_size,
                        cover_spec=cover_spec,
                        brand_profile=brand,
                        face_bbox_norm=face_bbox_norm,
                    )
                finally:
                    if cut_im_loaded is not None:
                        cut_im_loaded.close()

            cover_path = out_root / f"cover_{aspect}.png"
            thumb_path = out_root / f"cover_{aspect}_thumb.png"
            rgb_final = canvas.convert("RGB")
            rgb_final.save(cover_path, format="PNG")
            thumb_size = spec_aspect["thumb_size"]
            rgb_final.resize(thumb_size, Image.Resampling.LANCZOS).save(thumb_path, format="PNG")

            face_safe = compute_face_safe_box(face_bbox_norm, canvas_size[0], canvas_size[1])
            actual_iou = round(rect_iou(meta.get("rendered_text_box"), face_safe), 6)
            return {
                "aspect": aspect,
                "mode": meta["mode"],
                "template": template_id,
                "width": canvas_size[0],
                "height": canvas_size[1],
                "thumb_width": thumb_size[0],
                "thumb_height": thumb_size[1],
                "cover_path": str(cover_path),
                "thumb_path": str(thumb_path),
                "upscale_ratio": meta["upscale_ratio"],
                "text_side": meta["text_side"],
                "mirrored": meta["mirrored"],
                "layout_iou": actual_iou,
                "actual_iou": actual_iou,
                "face_collision": actual_iou > 0.0,
                "bottom_clearance_ok": bool(meta.get("bottom_clearance_ok", True)),
                "font_scale_factor": 1.0,
            }

    layout = solve_cover_layout(aspect, face_bbox_norm)

    with Image.open(source_image_path) as src_im:
        use_cutout = cutout_image_path is not None and Path(cutout_image_path).is_file()
        if use_cutout:
            with Image.open(cutout_image_path) as cut_im:
                canvas, actual_scale = _compose_cutout_poster(src_im, cut_im, layout, bg_dark, accent_rgba)
            mode_used = "cutout_poster"
        else:
            canvas, actual_scale = _compose_editorial_frame(src_im, layout, bg_dark)
            canvas = _add_directional_scrim(canvas, layout["text_side"], bg_dark)
            mode_used = "editorial_frame"

    typo_meta = _draw_typography_and_strip(canvas, layout, cover_spec, brand)

    cover_path = out_root / f"cover_{aspect}.png"
    thumb_path = out_root / f"cover_{aspect}_thumb.png"
    rgb_final = canvas.convert("RGB")
    rgb_final.save(cover_path, format="PNG")

    thumb_size = ASPECT_SPECS[aspect]["thumb_size"]
    rgb_final.resize(thumb_size, Image.Resampling.LANCZOS).save(thumb_path, format="PNG")

    return {
        "aspect": aspect,
        "mode": mode_used,
        "width": layout["canvas_size"][0],
        "height": layout["canvas_size"][1],
        "thumb_width": thumb_size[0],
        "thumb_height": thumb_size[1],
        "cover_path": str(cover_path),
        "thumb_path": str(thumb_path),
        "upscale_ratio": actual_scale,
        "text_side": layout["text_side"],
        "mirrored": layout["mirrored"],
        "layout_iou": layout["iou"],
        "actual_iou": typo_meta["actual_iou"],
        "face_collision": typo_meta["actual_iou"] > 0.0,
        "bottom_clearance_ok": layout["bottom_clearance_ok"],
        "font_scale_factor": typo_meta["font_scale_factor"],
    }


def render_all_covers(
    *,
    source_image_path: str | Path,
    out_dir: str | Path,
    cover_spec: Mapping[str, Any],
    brand_profile: Mapping[str, Any] | None = None,
    cutout_image_path: str | Path | None = None,
    face_bbox_norm: Sequence[float] | None = None,
    aspects: Sequence[str] = ("34", "43", "169"),
) -> dict[str, Any]:
    """并行生成 3:4 + 4:3 + 16:9 三画幅封面与 25% 缩略图。"""
    results: dict[str, dict[str, Any]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, max(1, len(aspects)))) as pool:
        future_map = {
            pool.submit(
                render_single_aspect,
                aspect,
                source_image_path=source_image_path,
                out_dir=out_dir,
                cover_spec=cover_spec,
                brand_profile=brand_profile,
                cutout_image_path=cutout_image_path,
                face_bbox_norm=face_bbox_norm,
            ): aspect
            for aspect in aspects
        }
        for fut in concurrent.futures.as_completed(future_map):
            aspect = future_map[fut]
            results[aspect] = fut.result()

    ordered = {a: results[a] for a in aspects if a in results}
    return {
        "ok": True,
        "mode": next((v["mode"] for v in ordered.values()), "editorial_frame"),
        "covers": ordered,
        "any_face_collision": any(v["face_collision"] for v in ordered.values()),
        "all_bottom_clearance_ok": all(v["bottom_clearance_ok"] for v in ordered.values()),
    }
