from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..brand_profile import default_brand_profile
from ..contracts import (
    SCHEMA_SFX_PLAN,
    atomic_write_json,
    read_json,
    validate_contract,
)


CROP_WARNING_THRESHOLD = 0.35
SPLIT_COVER_THRESHOLD = 0.25
MIN_FADE_MS = 150
MAX_FADE_MS = 250
DEFAULT_FADE_MS = 180
DEFAULT_SFX_COOLDOWN_MS = 10_000


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def clamp01(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def normalize_rect(rect: Sequence[float]) -> tuple[float, float, float, float]:
    """将 [x, y, w, h] 规范化并裁剪至 [0.0, 1.0]。"""

    x = clamp01(rect[0])
    y = clamp01(rect[1])
    w = max(0.0, min(1.0 - x, float(rect[2])))
    h = max(0.0, min(1.0 - y, float(rect[3])))
    return (round(x, 4), round(y, 4), round(w, 4), round(h, 4))


def rect_intersection_area(
    a: Sequence[float],
    b: Sequence[float],
) -> float:
    """计算两个归一化矩形 [x, y, w, h] 的相交面积。"""

    ax1, ay1, aw, ah = float(a[0]), float(a[1]), float(a[2]), float(a[3])
    bx1, by1, bw, bh = float(b[0]), float(b[1]), float(b[2]), float(b[3])
    ax2, ay2 = ax1 + aw, ay1 + ah
    bx2, by2 = bx1 + bw, by1 + bh
    ix = max(0.0, min(ax2, bx2) - max(ax1, bx1))
    iy = max(0.0, min(ay2, by2) - max(ay1, by1))
    return ix * iy


def rect_iou(a: Sequence[float], b: Sequence[float]) -> float:
    """计算两个归一化矩形 [x, y, w, h] 的交并比 IoU。"""

    inter = rect_intersection_area(a, b)
    if inter <= 1e-12:
        return 0.0
    area_a = max(0.0, float(a[2]) * float(a[3]))
    area_b = max(0.0, float(b[2]) * float(b[3]))
    union = area_a + area_b - inter
    if union <= 1e-12:
        return 0.0
    return inter / union


def compute_crop_loss(
    src_width: int | float,
    src_height: int | float,
    target_width: int | float,
    target_height: int | float,
) -> float:
    """按 05-skill-video-broll §1.4 计算铺满裁切损失 1 - min(ar/tar, tar/ar)。"""

    sw, sh = float(src_width or 0), float(src_height or 0)
    tw, th = float(target_width or 0), float(target_height or 0)
    if sw <= 0 or sh <= 0 or tw <= 0 or th <= 0:
        return 0.0
    src_ar = sw / sh
    target_ar = tw / th
    return round(max(0.0, min(1.0, 1.0 - min(src_ar / target_ar, target_ar / src_ar))), 4)


def _rect_dict_from_tuple(rect: tuple[float, float, float, float]) -> dict[str, float]:
    return {"x": rect[0], "y": rect[1], "w": rect[2], "h": rect[3]}


def _rect_px(rect: tuple[float, float, float, float], canvas_w: int, canvas_h: int) -> dict[str, int]:
    x = int(round(rect[0] * canvas_w))
    y = int(round(rect[1] * canvas_h))
    w = int(round(rect[2] * canvas_w))
    h = int(round(rect[3] * canvas_h))
    # 偶数对齐，适配 FFmpeg yuv420p
    w = max(2, w - (w % 2))
    h = max(2, h - (h % 2))
    return {"x": x, "y": y, "w": w, "h": h}


# ============ 平台安全区与人脸安全盒解析 ============


def get_safe_zones_norm(
    canvas_width: int,
    canvas_height: int,
    brand_profile: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """根据画幅与 brand_profile 计算平台 UI 禁区、字幕禁区与顶部标题带（归一化坐标）。"""

    profile = brand_profile if isinstance(brand_profile, Mapping) else default_brand_profile("default")
    is_portrait = canvas_height > canvas_width
    aspect_key = "9x16" if is_portrait else "16x9"
    sz = (profile.get("safe_zones") or {}).get(aspect_key) or {}

    w = max(64, int(canvas_width))
    h = max(64, int(canvas_height))

    if is_portrait:
        top_px = int(sz.get("top_px", 160))
        bottom_px = int(sz.get("bottom_px", 260))
        right_px = int(sz.get("right_px", 140))
        subtitle_y_px = int(sz.get("subtitle_y_px", 1480))
        header_zone = normalize_rect((0.0, 0.0, 1.0, top_px / h))
        bottom_ui = normalize_rect((0.0, (h - bottom_px) / h, 1.0, bottom_px / h))
        # 右侧抖音/视频号互动点赞栏（默认 x: 940..1080, y: 960..1660）
        right_ui = normalize_rect(((w - right_px) / w, 0.50, right_px / w, (h - bottom_px) / h - 0.50))
        subtitle_top = min(subtitle_y_px, h - bottom_px - 160) / h
        subtitle_zone = normalize_rect((0.04, subtitle_top, 0.92, (h - bottom_px) / h - subtitle_top))
        platform_ui_zones = [header_zone, bottom_ui, right_ui]
    else:
        top_px = int(sz.get("top_px", 64))
        bottom_px = int(sz.get("bottom_px", 110))
        subtitle_y_px = int(sz.get("subtitle_y_px", 910))
        header_zone = normalize_rect((0.0, 0.0, 1.0, top_px / h))
        bottom_ui = normalize_rect((0.0, (h - bottom_px) / h, 1.0, bottom_px / h))
        subtitle_top = min(subtitle_y_px, h - bottom_px - 90) / h
        subtitle_zone = normalize_rect((0.06, subtitle_top, 0.88, (h - bottom_px) / h - subtitle_top))
        platform_ui_zones = [header_zone, bottom_ui]

    return {
        "orientation": "portrait" if is_portrait else "landscape",
        "header_zone": header_zone,
        "subtitle_zone": subtitle_zone,
        "platform_ui_zones": platform_ui_zones,
        "top_px": top_px,
        "bottom_px": bottom_px,
    }


def _expand_face_box(box: Sequence[float], factor: float = 1.4) -> tuple[float, float, float, float]:
    bx, by, bw, bh = float(box[0]), float(box[1]), float(box[2]), float(box[3])
    cx = bx + bw / 2.0
    cy = by + bh / 2.0
    nw = min(1.0, bw * factor)
    nh = min(1.0, bh * factor)
    nx = max(0.0, min(1.0 - nw, cx - nw / 2.0))
    ny = max(0.0, min(1.0 - nh, cy - nh / 2.0))
    return normalize_rect((nx, ny, nw, nh))


def resolve_face_safe_box(
    slot_start_ms: int,
    slot_end_ms: int,
    *,
    camera_plan: Mapping[str, Any] | None = None,
    brand_profile: Mapping[str, Any] | None = None,
    face_box_override: Sequence[float] | None = None,
) -> tuple[float, float, float, float]:
    """按 §5.2 优先级获取归一化人脸安全盒 [x, y, w, h]：
    1) 显式 face_box_override；
    2) camera_plan.json 对应时间窗实测人脸包围盒（外扩 1.4x）；
    3) brand_profile.presenter.face_box 或 camera.face_y_ratio（默认 0.33）保守构造。
    """

    if face_box_override is not None and len(face_box_override) == 4:
        return normalize_rect(face_box_override)

    profile = brand_profile if isinstance(brand_profile, Mapping) else {}
    camera_cfg = profile.get("camera") if isinstance(profile.get("camera"), Mapping) else {}
    face_y = float(camera_cfg.get("face_y_ratio", 0.33))

    if isinstance(camera_plan, Mapping):
        shots = camera_plan.get("shots") or []
        src_size = camera_plan.get("source_size") or [1920, 1080]
        src_w = max(1.0, float(src_size[0]))
        src_h = max(1.0, float(src_size[1]))

        overlapping: list[Mapping[str, Any]] = []
        for shot in shots:
            if not isinstance(shot, Mapping):
                continue
            s0 = int(shot.get("start_ms", 0))
            s1 = int(shot.get("end_ms", 0))
            if s1 > slot_start_ms and s0 < slot_end_ms:
                overlapping.append(shot)

        if overlapping:
            # 合并该时间窗内所有镜头的人脸框（最保守并集）
            boxes: list[tuple[float, float, float, float]] = []
            for shot in overlapping:
                for key in ("face_box_norm", "face_box", "subject_box"):
                    fb = shot.get(key)
                    if isinstance(fb, Sequence) and len(fb) == 4:
                        vals = [float(v) for v in fb]
                        # 若为像素坐标（>1.0）则按 source_size 归一化
                        if any(v > 1.01 for v in vals):
                            vals = [vals[0] / src_w, vals[1] / src_h, vals[2] / src_w, vals[3] / src_h]
                        boxes.append(_expand_face_box(vals, factor=1.4))
                        break
                else:
                    # 若 camera_plan 无显式 face_box，按 focus 镜头中心推断人像安全区
                    crop_rect = shot.get("crop_rect")
                    if shot.get("mode") == "focus" and isinstance(crop_rect, Sequence) and len(crop_rect) == 4:
                        cx = (float(crop_rect[0]) + float(crop_rect[2]) / 2.0) / src_w
                        # focus 画面下主体被裁至中间
                        boxes.append(normalize_rect((max(0.05, 0.25 if 0.2 <= cx <= 0.8 else cx - 0.18), max(0.08, face_y - 0.14), 0.50, 0.30)))
            if boxes:
                x1 = min(b[0] for b in boxes)
                y1 = min(b[1] for b in boxes)
                x2 = max(b[0] + b[2] for b in boxes)
                y2 = max(b[1] + b[3] for b in boxes)
                return normalize_rect((x1, y1, x2 - x1, y2 - y1))

    presenter = profile.get("presenter") if isinstance(profile.get("presenter"), Mapping) else {}
    pres_box = presenter.get("face_box")
    if isinstance(pres_box, Sequence) and len(pres_box) == 4:
        return normalize_rect([float(v) for v in pres_box])

    # 零 CV 保守兜底：[0.22, max(0.08, face_y - 0.14), 0.56, 0.30]
    return normalize_rect((0.22, max(0.08, face_y - 0.14), 0.56, 0.30))


# ============ Overlay 人脸零碰撞求解器 ============


def _is_box_safe(
    box: tuple[float, float, float, float],
    face_box: tuple[float, float, float, float],
    forbidden_zones: Sequence[tuple[float, float, float, float]],
    *,
    min_w: float,
    min_h: float,
) -> bool:
    bx, by, bw, bh = box
    if bw < min_w - 1e-6 or bh < min_h - 1e-6:
        return False
    if bx < 0.0 or by < 0.0 or bx + bw > 1.0001 or by + bh > 1.0001:
        return False
    if rect_intersection_area(box, face_box) > 1e-9:
        return False
    for zone in forbidden_zones:
        if rect_intersection_area(box, zone) > 1e-9:
            return False
    return True


def _generate_overlay_candidates(
    orientation: str,
    face_box: tuple[float, float, float, float],
    zones: Mapping[str, Any],
) -> list[tuple[str, tuple[float, float, float, float]]]:
    """按视觉优先级生成预设候选盒 + 绕开 face_box 的动态自由空间候选盒。"""

    header = zones["header_zone"]
    sub = zones["subtitle_zone"]
    top_limit = header[1] + header[3] + 0.01
    bot_limit = sub[1] - 0.01
    fx1, fy1, fw, fh = face_box
    fx2, fy2 = fx1 + fw, fy1 + fh

    candidates: list[tuple[str, tuple[float, float, float, float]]] = []
    if orientation == "portrait":
        right_limit = 0.85  # 严格避开右侧互动按钮栏 (x: 940..1080)
        left_limit = 0.05
        presets = [
            ("top_wide_card", (0.06, max(top_limit, 0.095), 0.80, 0.25)),
            ("lower_chest_card", (0.06, max(top_limit, 0.51), 0.78, min(0.24, max(0.0, bot_limit - 0.51)))),
            ("top_right_pip", (0.50, max(top_limit, 0.095), 0.36, 0.20)),
            ("top_left_pip", (0.06, max(top_limit, 0.095), 0.36, 0.20)),
            ("lower_right_pip", (0.48, max(top_limit, 0.52), 0.36, min(0.22, max(0.0, bot_limit - 0.52)))),
            ("lower_left_pip", (0.06, max(top_limit, 0.52), 0.36, min(0.22, max(0.0, bot_limit - 0.52)))),
        ]
        candidates.extend((name, normalize_rect(b)) for name, b in presets)

        # 动态空隙：人脸上方的可用带 / 人脸下方的可用带 / 人脸左右侧
        gap_above = fy1 - 0.01 - top_limit
        if gap_above >= 0.12:
            candidates.append(
                ("dynamic_above", normalize_rect((left_limit, top_limit, right_limit - left_limit, min(0.28, gap_above))))
            )
        gap_below = bot_limit - (fy2 + 0.01)
        if gap_below >= 0.12:
            candidates.append(
                ("dynamic_below", normalize_rect((left_limit, fy2 + 0.01, right_limit - left_limit, min(0.26, gap_below))))
            )
        gap_right = right_limit - (fx2 + 0.01)
        if gap_right >= 0.22:
            candidates.append(
                ("dynamic_right", normalize_rect((fx2 + 0.01, top_limit, min(0.42, gap_right), min(0.28, bot_limit - top_limit))))
            )
        gap_left = (fx1 - 0.01) - left_limit
        if gap_left >= 0.22:
            candidates.append(
                ("dynamic_left", normalize_rect((left_limit, top_limit, min(0.42, gap_left), min(0.28, bot_limit - top_limit))))
            )
    else:
        left_limit = 0.04
        right_limit = 0.96
        usable_h = max(0.0, bot_limit - top_limit)
        presets = [
            ("right_half_card", (0.53, top_limit + 0.02, 0.42, min(0.64, usable_h - 0.04))),
            ("left_half_card", (0.05, top_limit + 0.02, 0.42, min(0.64, usable_h - 0.04))),
            ("top_right_pip", (0.60, top_limit + 0.01, 0.35, min(0.38, usable_h - 0.02))),
            ("top_left_pip", (0.05, top_limit + 0.01, 0.35, min(0.38, usable_h - 0.02))),
            ("bottom_right_pip", (0.60, max(top_limit, bot_limit - 0.38), 0.35, min(0.36, usable_h))),
            ("bottom_left_pip", (0.05, max(top_limit, bot_limit - 0.38), 0.35, min(0.36, usable_h))),
        ]
        candidates.extend((name, normalize_rect(b)) for name, b in presets)

        gap_right = right_limit - (fx2 + 0.015)
        if gap_right >= 0.22:
            candidates.append(
                ("dynamic_right", normalize_rect((fx2 + 0.015, top_limit + 0.02, min(0.44, gap_right), min(0.64, usable_h - 0.04))))
            )
        gap_left = (fx1 - 0.015) - left_limit
        if gap_left >= 0.22:
            candidates.append(
                ("dynamic_left", normalize_rect((left_limit, top_limit + 0.02, min(0.44, gap_left), min(0.64, usable_h - 0.04))))
            )
        gap_above = fy1 - 0.015 - top_limit
        if gap_above >= 0.16:
            candidates.append(
                ("dynamic_above", normalize_rect((0.10, top_limit, 0.80, min(0.34, gap_above))))
            )
        gap_below = bot_limit - (fy2 + 0.015)
        if gap_below >= 0.16:
            candidates.append(
                ("dynamic_below", normalize_rect((0.10, fy2 + 0.015, 0.80, min(0.34, gap_below))))
            )

    return candidates


def _scale_box_anchored(
    box: tuple[float, float, float, float],
    scale: float,
    face_box: tuple[float, float, float, float],
) -> tuple[float, float, float, float]:
    """向远离人脸中心的角落等比收缩候选盒。"""

    bx, by, bw, bh = box
    nw, nh = bw * scale, bh * scale
    fcx = face_box[0] + face_box[2] / 2.0
    fcy = face_box[1] + face_box[3] / 2.0
    bcx = bx + bw / 2.0
    bcy = by + bh / 2.0
    nx = bx if bcx < fcx else (bx + bw - nw)
    ny = by if bcy < fcy else (by + bh - nh)
    return normalize_rect((nx, ny, nw, nh))


def solve_overlay_box(
    canvas_width: int,
    canvas_height: int,
    face_box: tuple[float, float, float, float],
    *,
    brand_profile: Mapping[str, Any] | None = None,
) -> tuple[str | None, tuple[float, float, float, float] | None]:
    """求解满足 IoU_face == 0 且与字幕/平台 UI 禁区零碰撞的 Overlay 候选盒。"""

    zones = get_safe_zones_norm(canvas_width, canvas_height, brand_profile)
    orientation = zones["orientation"]
    forbidden = [zones["subtitle_zone"], *zones["platform_ui_zones"]]
    min_w = 0.24 if orientation == "portrait" else 0.20
    min_h = 0.12 if orientation == "portrait" else 0.16

    candidates = _generate_overlay_candidates(orientation, face_box, zones)

    # 第一轮：原始尺寸
    for name, box in candidates:
        if _is_box_safe(box, face_box, forbidden, min_w=min_w, min_h=min_h):
            return name, box

    # 第二轮：等比缩小至 80%（远离人脸锚点）
    for scale in (0.80, 0.65):
        for name, box in candidates:
            shrunk = _scale_box_anchored(box, scale, face_box)
            if _is_box_safe(shrunk, face_box, forbidden, min_w=min_w * 0.85, min_h=min_h * 0.85):
                return f"{name}_scaled_{int(scale * 100)}", shrunk

    return None, None


# ============ 铺放主入口：cover / overlay / split ============


def build_transition(mode: str, *, fade_ms: int = DEFAULT_FADE_MS) -> dict[str, Any]:
    clamped = max(MIN_FADE_MS, min(MAX_FADE_MS, int(fade_ms)))
    if mode == "cover":
        return {
            "in_type": "fade",
            "in_ms": clamped,
            "out_type": "fade",
            "out_ms": clamped,
        }
    return {
        "in_type": "scale_fade",
        "in_ms": clamped,
        "in_scale_from": 0.96,
        "out_type": "fade",
        "out_ms": clamped,
    }


def build_motion(
    media_type: str,
    *,
    focus: Sequence[float] | None = None,
    zoom_to: float = 1.10,
) -> dict[str, Any]:
    if media_type == "image":
        motion: dict[str, Any] = {
            "type": "kenBurns",
            "enabled": True,
            "zoom_from": 1.0,
            "zoom_to": round(float(zoom_to), 3),
            "start_scale": 1.0,
            "end_scale": round(float(zoom_to), 3),
            "pan_x": 0.0,
            "pan_y": 0.0,
        }
        if focus is not None and len(focus) == 4:
            motion["focus"] = [round(float(v), 4) for v in focus]
            motion["pan_x"] = round(float(focus[0]) + float(focus[2]) / 2.0 - 0.5, 4)
            motion["pan_y"] = round(float(focus[1]) + float(focus[3]) / 2.0 - 0.5, 4)
        return motion
    return {"type": "none", "enabled": False}


def compute_placement(
    mode: str,
    *,
    canvas_width: int,
    canvas_height: int,
    asset_width: int | None = None,
    asset_height: int | None = None,
    media_type: str = "video",
    source_kind: str = "local",
    slot_start_ms: int = 0,
    slot_end_ms: int = 3000,
    camera_plan: Mapping[str, Any] | None = None,
    brand_profile: Mapping[str, Any] | None = None,
    face_box_override: Sequence[float] | None = None,
    respect_header: bool = False,
    fallback_mode: str = "split",
    fade_ms: int = DEFAULT_FADE_MS,
    focus: Sequence[float] | None = None,
) -> dict[str, Any]:
    """统一计算 9:16 与 16:9 下的 cover / overlay / split 几何铺放、人脸避让与动效过渡。"""

    if mode not in {"cover", "overlay", "split"}:
        raise ValueError(f"不支持的铺放模式: {mode!r}")

    profile = brand_profile if isinstance(brand_profile, Mapping) else default_brand_profile("default")
    palette = profile.get("palette") if isinstance(profile.get("palette"), Mapping) else {}
    accent_color = str(palette.get("accent") or palette.get("primary") or "#E5A84B")
    camera_cfg = profile.get("camera") if isinstance(profile.get("camera"), Mapping) else {}
    face_y_ratio = float(camera_cfg.get("face_y_ratio", 0.33))

    zones = get_safe_zones_norm(canvas_width, canvas_height, profile)
    orientation = zones["orientation"]
    face_box = resolve_face_safe_box(
        slot_start_ms,
        slot_end_ms,
        camera_plan=camera_plan,
        brand_profile=profile,
        face_box_override=face_box_override,
    )

    aw = int(asset_width or canvas_width)
    ah = int(asset_height or canvas_height)

    effective_mode = mode
    adjusted_reason: str | None = None
    overlay_box_info: dict[str, Any] | None = None
    split_config: dict[str, Any] | None = None
    split_ratio_top: float | None = None
    fit_fallback: str | None = None

    if effective_mode == "overlay":
        anchor_name, solved_box = solve_overlay_box(
            canvas_width, canvas_height, face_box, brand_profile=profile
        )
        if solved_box is None:
            effective_mode = "cover" if fallback_mode == "cover" else "split"
            adjusted_reason = "face_collision_avoided"
        else:
            rect_norm = solved_box
            rect_pixels = _rect_px(rect_norm, canvas_width, canvas_height)
            crop_loss = compute_crop_loss(aw, ah, rect_pixels["w"], rect_pixels["h"])
            fit_mode = "contain" if source_kind in {"proof", "graphic"} else "cover"
            aspect_fit = "contain" if fit_mode == "contain" else "crop_smart"
            iou_val = round(rect_iou(rect_norm, face_box), 6)
            overlay_box_info = {
                "anchor_preset": anchor_name,
                "x_ratio": rect_norm[0],
                "y_ratio": rect_norm[1],
                "width_ratio": rect_norm[2],
                "height_ratio": rect_norm[3],
                "border_radius_px": 24,
                "border_color": accent_color,
                "shadow": True,
                "face_avoidance_applied": True,
                "face_iou": iou_val,
            }
            motion = build_motion(media_type, focus=focus)
            return {
                "mode": "overlay",
                "requested_mode": mode,
                "fit": fit_mode,
                "aspect_fit": aspect_fit,
                "fit_fallback": None,
                "rect_norm": _rect_dict_from_tuple(rect_norm),
                "rect_px": rect_pixels,
                "overlay_box": overlay_box_info,
                "split_config": None,
                "split_ratio_top": None,
                "face_safe_box_norm": list(face_box),
                "face_iou": iou_val,
                "crop_loss": crop_loss,
                "crop_warning": crop_loss > CROP_WARNING_THRESHOLD and fit_mode != "contain",
                "placement_adjusted_reason": adjusted_reason,
                "respect_header": False,
                "radius_px": 24,
                "border_px": 2,
                "border_color": accent_color,
                "shadow": True,
                "ken_burns": motion if motion.get("enabled") else None,
                "transition": build_transition("overlay", fade_ms=fade_ms),
                "mute_audio": True,
            }

    if effective_mode == "split":
        if orientation == "portrait":
            broll_top_px = max(140, int(zones["top_px"]))
            broll_bottom_px = int(round(canvas_height * (1000.0 / 1920.0)))
            if broll_bottom_px % 2 != 0:
                broll_bottom_px += 1
            box_h = max(64, broll_bottom_px - broll_top_px)
            rect_norm = normalize_rect((0.0, broll_top_px / canvas_height, 1.0, box_h / canvas_height))
            rect_pixels = {"x": 0, "y": broll_top_px, "w": canvas_width, "h": box_h}
            split_ratio_top = round(broll_bottom_px / canvas_height, 4)
            split_config = {
                "layout": "split_tb",
                "broll_top_px": broll_top_px,
                "broll_bottom_px": broll_bottom_px,
                "presenter_top_px": broll_bottom_px,
                "presenter_face_y": round(face_y_ratio, 3),
                "seam_feather_px": 60,
                "subtitle_y_px": min(canvas_height - 100, broll_bottom_px + 30),
            }
        else:
            broll_w = int(round(canvas_width * 0.58))
            if broll_w % 2 != 0:
                broll_w -= 1
            presenter_w = canvas_width - broll_w
            face_cx = face_box[0] + face_box[2] / 2.0
            broll_side = "right" if face_cx < 0.45 else "left"
            broll_x = presenter_w if broll_side == "right" else 0
            rect_norm = normalize_rect((broll_x / canvas_width, 0.0, broll_w / canvas_width, 1.0))
            rect_pixels = {"x": broll_x, "y": 0, "w": broll_w, "h": canvas_height}
            split_config = {
                "layout": "split_lr",
                "broll_side": broll_side,
                "broll_width_px": broll_w,
                "presenter_width_px": presenter_w,
                "presenter_face_x": round(face_cx, 3),
                "seam_feather_px": 40,
            }

        crop_loss = compute_crop_loss(aw, ah, rect_pixels["w"], rect_pixels["h"])
        fit_mode = "cover" if (crop_loss <= SPLIT_COVER_THRESHOLD and source_kind != "proof") else "contain"
        aspect_fit = "crop_smart" if fit_mode == "cover" else "contain"
        motion = build_motion(media_type, focus=focus)
        return {
            "mode": "split",
            "requested_mode": mode,
            "fit": fit_mode,
            "aspect_fit": aspect_fit,
            "fit_fallback": "contain" if crop_loss > SPLIT_COVER_THRESHOLD else None,
            "rect_norm": _rect_dict_from_tuple(rect_norm),
            "rect_px": rect_pixels,
            "overlay_box": None,
            "split_config": split_config,
            "split_ratio_top": split_ratio_top,
            "face_safe_box_norm": list(face_box),
            "face_iou": 0.0,
            "crop_loss": crop_loss,
            "crop_warning": crop_loss > CROP_WARNING_THRESHOLD,
            "placement_adjusted_reason": adjusted_reason,
            "respect_header": True,
            "radius_px": 18 if source_kind == "proof" else 0,
            "border_px": 2 if source_kind == "proof" else 0,
            "border_color": accent_color if source_kind == "proof" else None,
            "shadow": False,
            "ken_burns": motion if motion.get("enabled") else None,
            "transition": build_transition("split", fade_ms=fade_ms),
            "mute_audio": True,
        }

    # cover 全屏模式
    top_norm = zones["header_zone"][3] if (respect_header and orientation == "portrait") else 0.0
    rect_norm = normalize_rect((0.0, top_norm, 1.0, 1.0 - top_norm))
    rect_pixels = _rect_px(rect_norm, canvas_width, canvas_height)
    crop_loss = compute_crop_loss(aw, ah, rect_pixels["w"], rect_pixels["h"])
    crop_warning = crop_loss > CROP_WARNING_THRESHOLD
    fit_fallback = "blur_pillarbox"
    aspect_fit = "blur_pillarbox" if crop_warning else "crop_smart"
    motion = build_motion(media_type, focus=focus)

    return {
        "mode": "cover",
        "requested_mode": mode,
        "fit": "cover",
        "aspect_fit": aspect_fit,
        "fit_fallback": fit_fallback,
        "rect_norm": _rect_dict_from_tuple(rect_norm),
        "rect_px": rect_pixels,
        "overlay_box": None,
        "split_config": None,
        "split_ratio_top": None,
        "face_safe_box_norm": list(face_box),
        "face_iou": 0.0,
        "crop_loss": crop_loss,
        "crop_warning": crop_warning,
        "placement_adjusted_reason": adjusted_reason,
        "respect_header": bool(respect_header),
        "radius_px": 0,
        "border_px": 0,
        "border_color": None,
        "shadow": False,
        "ken_burns": motion if motion.get("enabled") else None,
        "transition": build_transition("cover", fade_ms=fade_ms),
        "mute_audio": True,
    }


# ============ 空镜轻音效映射与 sfx_plan.json 幂等合并 ============


def choose_sfx_cue_for_slot(slot: Mapping[str, Any]) -> dict[str, Any]:
    """按 §5.3 为单个空镜槽位映射克制轻音效。"""

    source_kind = str(slot.get("source_kind") or "local")
    mode = str(slot.get("mode") or "cover")
    start_ms = int(slot.get("start_ms") or 0)

    if source_kind == "proof":
        category = "camera_click"
        gain_db = -20.0
        offset_ms = -30
    elif source_kind == "graphic":
        category = "pop_clean"
        gain_db = -20.0
        offset_ms = 0
    elif mode == "overlay":
        category = "pop_clean"
        gain_db = -20.0
        offset_ms = -30
    else:
        category = "whoosh_soft"
        gain_db = -22.0
        offset_ms = -60

    at_ms = max(0, start_ms + offset_ms)
    return {
        "sfx_id": category,
        "sfx_category": category,
        "at_ms": at_ms,
        "offset_ms": offset_ms,
        "gain_db": gain_db,
    }


def assign_sfx_cues(
    slots: list[dict[str, Any]],
    *,
    enabled: bool = True,
    min_cooldown_ms: int = DEFAULT_SFX_COOLDOWN_MS,
) -> list[dict[str, Any]]:
    """为空镜槽位列表按最小冷却间隔（默认 10s）分配 sfx_cue。"""

    last_cue_ms: int | None = None
    for slot in sorted(slots, key=lambda s: int(s.get("start_ms", 0))):
        if not enabled or not slot.get("enabled", True):
            slot["sfx_cue"] = None
            continue
        cue = choose_sfx_cue_for_slot(slot)
        if last_cue_ms is not None and (cue["at_ms"] - last_cue_ms) < min_cooldown_ms:
            slot["sfx_cue"] = None
            continue
        slot["sfx_cue"] = cue
        last_cue_ms = cue["at_ms"]
    return slots


def merge_broll_sfx_plan(
    sfx_plan_path: str | Path,
    broll_plan: Mapping[str, Any],
    *,
    handoff_sha256: str = "",
) -> dict[str, Any]:
    """按 origin='video-broll' 幂等将空镜 sfx_cue 合并写入 sfx_plan.json（重复运行绝不叠加）。"""

    target = Path(sfx_plan_path)
    project_id = str(broll_plan.get("project_id") or "project")
    cut_name = str(broll_plan.get("cut_name") or "default")
    now = _utc_now_iso()

    if target.is_file():
        existing = read_json(target)
        if not isinstance(existing, dict):
            existing = {}
    else:
        existing = {}

    preserved_events = [
        ev
        for ev in (existing.get("events") or [])
        if isinstance(ev, dict) and ev.get("origin") != "video-broll"
    ]
    used_ids = {str(ev.get("sfx_id")) for ev in preserved_events if ev.get("sfx_id")}

    broll_events: list[dict[str, Any]] = []
    for idx, slot in enumerate(broll_plan.get("slots") or [], start=1):
        if not isinstance(slot, Mapping) or not slot.get("enabled", True):
            continue
        cue = slot.get("sfx_cue")
        if not isinstance(cue, Mapping):
            continue
        slot_id = str(slot.get("slot_id") or f"br_{idx:03d}")
        sfx_id = f"sfx_broll_{slot_id}"
        while sfx_id in used_ids:
            sfx_id = f"{sfx_id}_{idx}"
        used_ids.add(sfx_id)

        category = str(cue.get("sfx_category") or cue.get("sfx_id") or "whoosh_soft")
        offset_ms = int(cue.get("offset_ms", 0))
        trigger_ms = int(slot.get("start_ms", 0))
        play_at_ms = max(0, int(cue.get("at_ms", trigger_ms + offset_ms)))
        gain_db = float(cue.get("gain_db", -20.0))

        broll_events.append(
            {
                "sfx_id": sfx_id,
                "enabled": True,
                "origin": "video-broll",
                "trigger_source": "broll_in",
                "trigger_ref_id": slot_id,
                "trigger_ms": trigger_ms,
                "offset_ms": offset_ms,
                "play_at_ms": play_at_ms,
                "category": category,
                "asset": {
                    "origin": "builtin_core_cc0",
                    "asset_id": f"core_{category}_v1",
                    "local_path": f"assets/sfx/core_cc0/{category}.wav",
                    "sha256": None,
                    "license": "CC0-1.0",
                    "attribution": None,
                },
                "envelope": {
                    "gain_db": gain_db,
                    "trim_start_ms": 0,
                    "trim_end_ms": 350,
                    "raw_duration_ms": 420,
                    "effective_tail_ms": 310,
                    "fade_in_ms": 10,
                    "fade_out_ms": 40,
                    "pan": 0.0,
                },
            }
        )

    all_events = sorted(preserved_events + broll_events, key=lambda e: int(e.get("play_at_ms", 0)))
    merged: dict[str, Any] = {
        "schema_version": SCHEMA_SFX_PLAN,
        "created_at": existing.get("created_at") or now,
        "updated_at": now,
        "project_id": str(existing.get("project_id") or project_id),
        "cut_name": str(existing.get("cut_name") or cut_name),
        "handoff_sha256": str(existing.get("handoff_sha256") or handoff_sha256 or broll_plan.get("handoff_sha256") or ""),
        "enabled": bool(existing.get("enabled", True)),
        "master_limits": existing.get("master_limits")
        or {
            "target_lufs": -16.0,
            "max_true_peak_dbtp": -3.0,
            "sfx_master_gain_db": -6.0,
            "min_event_spacing_ms": 800,
            "max_concurrent_sfx": 2,
        },
        "bgm": existing.get("bgm") or {"enabled": False, "track_path": None},
        "events": all_events,
        "post_mix_verification": existing.get("post_mix_verification")
        or {
            "verified": False,
            "measured_lufs": None,
            "measured_true_peak_dbtp": None,
            "clipped_events": 0,
        },
    }

    errs = validate_contract(merged, SCHEMA_SFX_PLAN)
    if errs:
        raise ValueError(f"合并后的 sfx_plan.json 未通过契约校验: {'; '.join(errs)}")

    atomic_write_json(target, merged)
    return merged


__all__ = [
    "CROP_WARNING_THRESHOLD",
    "DEFAULT_FADE_MS",
    "DEFAULT_SFX_COOLDOWN_MS",
    "MAX_FADE_MS",
    "MIN_FADE_MS",
    "SPLIT_COVER_THRESHOLD",
    "assign_sfx_cues",
    "build_motion",
    "build_transition",
    "choose_sfx_cue_for_slot",
    "compute_crop_loss",
    "compute_placement",
    "get_safe_zones_norm",
    "merge_broll_sfx_plan",
    "normalize_rect",
    "rect_intersection_area",
    "rect_iou",
    "resolve_face_safe_box",
    "solve_overlay_box",
]
