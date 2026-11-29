from __future__ import annotations

import json
import math
import os
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

try:
    from .spec_compiler import ASS_SUPPRESS_DEFAULT_KINDS, normalize_overlay_spec
except ImportError:
    from spec_compiler import ASS_SUPPRESS_DEFAULT_KINDS, normalize_overlay_spec  # type: ignore[no-redef]


# 与 03-polish §1.2.1 一致的安全区禁区参数（不依赖 visual_ass，保持插件间零交叉导入）
_SAFE_ZONES: dict[str, dict[str, Any]] = {
    "universal_cn": {
        "top_px": 168,
        "bottom_px": 290,
        "left_px": 64,
        "right_px": 64,
        "right_rail_x": 920,
        "right_rail_y_min": 760,
        "right_rail_y_max": 1630,
    },
    "wechat_channels": {
        "top_px": 160,
        "bottom_px": 260,
        "left_px": 56,
        "right_px": 56,
        "right_rail_x": 940,
        "right_rail_y_min": 860,
        "right_rail_y_max": 1660,
    },
    "douyin": {
        "top_px": 168,
        "bottom_px": 300,
        "left_px": 64,
        "right_px": 64,
        "right_rail_x": 920,
        "right_rail_y_min": 760,
        "right_rail_y_max": 1620,
    },
    "xiaohongshu": {
        "top_px": 152,
        "bottom_px": 260,
        "left_px": 56,
        "right_px": 56,
        "right_rail_x": 930,
        "right_rail_y_min": 880,
        "right_rail_y_max": 1660,
    },
    "archive_clean": {
        "top_px": 80,
        "bottom_px": 60,
        "left_px": 48,
        "right_px": 48,
        "right_rail_x": None,
        "right_rail_y_min": None,
        "right_rail_y_max": None,
    },
    "landscape_169": {
        "top_px": 32,
        "bottom_px": 92,
        "left_px": 96,
        "right_px": 96,
        "right_rail_x": 1824,
        "right_rail_y_min": 0,
        "right_rail_y_max": 1080,
    },
}

# 容易在同一区域打架的时间轴互斥卡片组
_MUTUALLY_EXCLUSIVE_PAIRS: frozenset[frozenset[str]] = frozenset(
    {
        frozenset({"lowerThird", "stamp"}),
        frozenset({"lowerThird", "dataCounter"}),
        frozenset({"lowerThird", "slam"}),
        frozenset({"stamp", "dataCounter"}),
        frozenset({"slam", "stamp"}),
    }
)


def compute_peak_time_ms(event: Mapping[str, Any]) -> int:
    """按 03-polish §2.4 #1 规则计算每个动效事件的最佳视觉目检峰值时刻 t_peak(ms)。"""

    start_ms = int(event["start_ms"])
    end_ms = int(event["end_ms"])
    dur_ms = max(1, end_ms - start_ms)
    kind = str(event.get("kind", ""))
    payload = event.get("payload") if isinstance(event.get("payload"), Mapping) else {}

    if kind == "slam":
        entrance = str(payload.get("entrance") or ("sweep" if payload.get("gold_sheen") else "slam"))
        offset = 350 if entrance == "sweep" else 180
        return min(end_ms - 1, start_ms + min(offset, max(1, dur_ms // 2)))

    if kind == "stamp":
        return min(end_ms - 1, start_ms + min(180, max(1, dur_ms // 2)))

    if kind == "equation":
        steps = payload.get("steps")
        if isinstance(steps, list) and steps:
            max_at = max(int(st.get("at_ms", 0)) for st in steps if isinstance(st, Mapping))
            # 判断 at_ms 是局部偏移还是全局时间戳
            peak = (max_at + 250) if max_at >= start_ms else (start_ms + max_at + 250)
            return max(start_ms, min(end_ms - 1, peak))
        return start_ms + int(round(dur_ms * 0.75))

    if kind in {"typewriter", "dataCounter"}:
        return min(end_ms - 1, start_ms + int(round(dur_ms * 0.85)))

    # wordKaraoke / highlightPill / qaCard / lowerThird / chapterCard / popIn / graphicCard
    return start_ms + dur_ms // 2


def compute_iou(box_a: Sequence[float], box_b: Sequence[float]) -> float:
    """计算两个 [x1, y1, x2, y2] 像素包围盒的交并比 IoU ∈ [0.0, 1.0]。"""

    ax1, ay1, ax2, ay2 = (float(v) for v in box_a[:4])
    bx1, by1, bx2, by2 = (float(v) for v in box_b[:4])
    ix1 = max(ax1, bx1)
    iy1 = max(ay1, by1)
    ix2 = min(ax2, bx2)
    iy2 = min(ay2, by2)
    iw = max(0.0, ix2 - ix1)
    ih = max(0.0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0.0:
        return 0.0
    area_a = max(0.0, ax2 - ax1) * max(0.0, ay2 - ay1)
    area_b = max(0.0, bx2 - bx1) * max(0.0, by2 - by1)
    union = area_a + area_b - inter
    return inter / union if union > 0.0 else 0.0


def compute_alpha_bbox(png_path: str | Path, *, alpha_threshold: int = 16) -> tuple[int, int, int, int] | None:
    """从透明 PNG 精确扫描非透明像素（alpha > threshold）包围盒 (x1, y1, x2, y2)；全透明返回 None。"""

    from PIL import Image

    with Image.open(png_path) as img:
        rgba = img.convert("RGBA")
        alpha = rgba.getchannel("A")
        mask = alpha.point(lambda p: 255 if p > alpha_threshold else 0)
        bbox = mask.getbbox()
        if bbox is None:
            return None
        return (int(bbox[0]), int(bbox[1]), int(bbox[2]), int(bbox[3]))


def _resolve_coord(val: Any, total: int, default_val: int) -> int:
    if val is None:
        return default_val
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return int(round(val))
    s = str(val).strip().lower()
    if s == "center":
        return total // 2
    if s.endswith("%"):
        try:
            return int(round(total * float(s[:-1]) / 100.0))
        except ValueError:
            return default_val
    try:
        return int(round(float(s)))
    except ValueError:
        return default_val


def estimate_event_bbox(event: Mapping[str, Any], canvas: Mapping[str, Any]) -> tuple[int, int, int, int]:
    """纯 Python 几何包围盒估算器（在未渲染 PNG 或无 Pillow 环境中提前拦截越界/重叠/撞脸）。"""

    w = int(canvas.get("width", 1080))
    h = int(canvas.get("height", 1920))
    kind = str(event.get("kind", ""))
    pos = event.get("position") if isinstance(event.get("position"), Mapping) else {}
    size = event.get("size") if isinstance(event.get("size"), Mapping) else {}
    style = event.get("style") if isinstance(event.get("style"), Mapping) else {}
    payload = event.get("payload") if isinstance(event.get("payload"), Mapping) else {}

    cx = _resolve_coord(pos.get("x"), w, w // 2)
    cy = _resolve_coord(pos.get("y"), h, h // 2)
    anchor = str(pos.get("anchor") or "center")

    default_sizes: dict[str, tuple[int, int]] = {
        "popIn": (760, 140),
        "wordKaraoke": (760, 140),
        "typewriter": (740, 120),
        "highlightPill": (760, 130),
        "slam": (min(860, max(240, len(str(payload.get("text", "字"))) * int(style.get("font_size", 118)))), 190),
        "stamp": (700, 180),
        "equation": (840, 150),
        "qaCard": (820, 180),
        "lowerThird": (540, 160),
        "chapterCard": (w, h) if payload.get("mode") == "fullscreen" else (860, 260),
        "dataCounter": (760, 260),
        "graphicCard": (860, 420),
    }
    dw, dh = default_sizes.get(kind, (600, 160))
    ew = _resolve_coord(size.get("width"), w, dw) if size.get("width") is not None else dw
    eh = _resolve_coord(size.get("height"), h, dh) if size.get("height") is not None else dh

    if anchor == "topLeft":
        x1, y1 = cx, cy
        x2, y2 = cx + ew, cy + eh
    elif anchor == "bottomCenter":
        x1, y1 = cx - ew // 2, cy - eh
        x2, y2 = cx + ew // 2, cy
    else:  # center / auto
        x1, y1 = cx - ew // 2, cy - eh // 2
        x2, y2 = cx + ew // 2, cy + eh // 2

    return (int(x1), int(y1), int(x2), int(y2))


def _resolve_safe_zone(canvas: Mapping[str, Any], theme_tokens: Mapping[str, Any], safe_zone_preset: str | None) -> dict[str, Any]:
    w = int(canvas.get("width", 1080))
    h = int(canvas.get("height", 1920))
    is_portrait = h >= w

    if safe_zone_preset and safe_zone_preset in _SAFE_ZONES:
        sz = dict(_SAFE_ZONES[safe_zone_preset])
    else:
        sz = dict(_SAFE_ZONES["universal_cn" if is_portrait else "landscape_169"])

    token_sz = theme_tokens.get("safe_zone") if isinstance(theme_tokens, Mapping) else None
    if isinstance(token_sz, Mapping):
        for k in ("top_px", "bottom_px", "left_px", "right_px"):
            if isinstance(token_sz.get(k), int):
                sz[k] = int(token_sz[k])
        if is_portrait and isinstance(token_sz.get("right_px"), int) and token_sz["right_px"] >= 120:
            sz["right_rail_x"] = w - int(token_sz["right_px"])
    return sz


def check_safe_zone_violation(
    bbox: Sequence[int],
    canvas: Mapping[str, Any],
    safe_zone: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """检查包围盒是否侵入平台顶部/底部/左侧/右侧图标栏禁区。"""

    x1, y1, x2, y2 = (int(v) for v in bbox[:4])
    w = int(canvas["width"])
    h = int(canvas["height"])
    violations: list[dict[str, Any]] = []

    top_lim = int(safe_zone.get("top_px", 0))
    bot_lim = h - int(safe_zone.get("bottom_px", 0))
    left_lim = int(safe_zone.get("left_px", 0))
    right_lim = w - int(safe_zone.get("right_px", 0))
    rail_x = safe_zone.get("right_rail_x")
    rail_y_min = safe_zone.get("right_rail_y_min", 0)
    rail_y_max = safe_zone.get("right_rail_y_max", h)

    if y1 < top_lim:
        violations.append({"zone": "top", "overflow_px": top_lim - y1})
    if y2 > bot_lim:
        violations.append({"zone": "bottom", "overflow_px": y2 - bot_lim})
    if x1 < left_lim:
        violations.append({"zone": "left", "overflow_px": left_lim - x1})
    if rail_x is not None and y2 > int(rail_y_min) and y1 < int(rail_y_max) and x2 > int(rail_x):
        violations.append({"zone": "right_rail", "overflow_px": x2 - int(rail_x)})
    elif x2 > right_lim:
        violations.append({"zone": "right", "overflow_px": x2 - right_lim})

    return violations


def check_edge_clipping(bbox: Sequence[int], width: int, height: int, *, margin: int = 2) -> list[str]:
    """检测透明图层非透明像素是否紧贴/越出画布四边发生截断。"""

    x1, y1, x2, y2 = (int(v) for v in bbox[:4])
    clipped: list[str] = []
    if x1 <= margin:
        clipped.append("left")
    if y1 <= margin:
        clipped.append("top")
    if x2 >= width - margin:
        clipped.append("right")
    if y2 >= height - margin:
        clipped.append("bottom")
    return clipped


def check_timeline_conflicts(
    events: Sequence[Mapping[str, Any]],
    canvas: Mapping[str, Any],
    bboxes_by_id: Mapping[str, Sequence[int]] | None = None,
) -> list[dict[str, Any]]:
    """检测时间轴上的卡片互斥碰撞、双字幕重叠与空间重叠冲突。"""

    alpha_events = [e for e in events if e.get("renderer_track") == "overlay_alpha"]
    conflicts: list[dict[str, Any]] = []

    for i in range(len(alpha_events)):
        ea = alpha_events[i]
        sa, ea_end = int(ea["start_ms"]), int(ea["end_ms"])
        ka = str(ea["kind"])
        ida = str(ea["event_id"])
        box_a = (bboxes_by_id or {}).get(ida) or estimate_event_bbox(ea, canvas)

        for j in range(i + 1, len(alpha_events)):
            eb = alpha_events[j]
            sb, eb_end = int(eb["start_ms"]), int(eb["end_ms"])
            if sb >= ea_end or sa >= eb_end:
                continue

            overlap_ms = min(ea_end, eb_end) - max(sa, sb)
            kb = str(eb["kind"])
            idb = str(eb["event_id"])
            box_b = (bboxes_by_id or {}).get(idb) or estimate_event_bbox(eb, canvas)

            if frozenset({ka, kb}) in _MUTUALLY_EXCLUSIVE_PAIRS:
                conflicts.append(
                    {
                        "code": "timeline_overlap",
                        "severity": "warn",
                        "event_ids": [ida, idb],
                        "kinds": [ka, kb],
                        "overlap_ms": overlap_ms,
                        "message": f"{ka}({ida}) 与 {kb}({idb}) 在同一时间窗重叠 {overlap_ms}ms，存在视觉互斥风险",
                    }
                )
            elif ka in ASS_SUPPRESS_DEFAULT_KINDS and kb in ASS_SUPPRESS_DEFAULT_KINDS:
                conflicts.append(
                    {
                        "code": "caption_track_overlap",
                        "severity": "warn",
                        "event_ids": [ida, idb],
                        "kinds": [ka, kb],
                        "overlap_ms": overlap_ms,
                        "message": f"字幕特效 {ka}({ida}) 与 {kb}({idb}) 重叠 {overlap_ms}ms，可能导致双层重影",
                    }
                )
            else:
                iou = compute_iou(box_a, box_b)
                if iou > 0.05:
                    conflicts.append(
                        {
                            "code": "spatial_card_overlap",
                            "severity": "warn",
                            "event_ids": [ida, idb],
                            "kinds": [ka, kb],
                            "overlap_ms": overlap_ms,
                            "iou": round(iou, 4),
                            "message": f"卡片 {ka}({ida}) 与 {kb}({idb}) 同时显示且空间重叠 IoU={iou:.2f}",
                        }
                    )

    return conflicts


def _draw_dashed_rect(
    draw: Any,
    box: Sequence[int],
    color: tuple[int, int, int, int],
    *,
    dash: int = 12,
    gap: int = 8,
    width: int = 3,
) -> None:
    x1, y1, x2, y2 = (int(v) for v in box)
    step = dash + gap
    for x in range(x1, x2, step):
        draw.line([(x, y1), (min(x + dash, x2), y1)], fill=color, width=width)
        draw.line([(x, y2), (min(x + dash, x2), y2)], fill=color, width=width)
    for y in range(y1, y2, step):
        draw.line([(x1, y), (x1, min(y + dash, y2))], fill=color, width=width)
        draw.line([(x2, y), (x2, min(y + dash, y2))], fill=color, width=width)


def build_contact_sheet(
    items: Sequence[Mapping[str, Any]],
    *,
    canvas: Mapping[str, Any],
    safe_zone: Mapping[str, Any],
    output_path: str | Path,
    columns: int = 3,
    tile_width: int = 360,
) -> Path | None:
    """合成渲染前静帧目检 3×N 接触表（叠加红虚线安全区 + 绿虚线人脸框 + 状态标签）。"""

    if not items:
        return None
    from PIL import Image, ImageDraw

    w = int(canvas["width"])
    h = int(canvas["height"])
    scale = tile_width / max(1, w)
    tile_h = max(64, int(round(h * scale)))
    header_h = 34
    cols = max(1, min(int(columns), len(items)))
    rows = int(math.ceil(len(items) / cols))
    pad = 12

    sheet_w = cols * tile_width + (cols + 1) * pad
    sheet_h = rows * (tile_h + header_h) + (rows + 1) * pad
    sheet = Image.new("RGB", (sheet_w, sheet_h), (18, 20, 26))
    sheet_draw = ImageDraw.Draw(sheet)

    for idx, item in enumerate(items):
        r_idx = idx // cols
        c_idx = idx % cols
        ox = pad + c_idx * (tile_width + pad)
        oy = pad + r_idx * (tile_h + header_h + pad)

        # 底帧（背景静帧或深色棋盘格）
        bg_path = item.get("bg_frame_path")
        if bg_path and Path(str(bg_path)).is_file():
            with Image.open(str(bg_path)) as bg_img:
                tile = bg_img.convert("RGBA").resize((w, h), Image.Resampling.BILINEAR)
        else:
            tile = Image.new("RGBA", (w, h), (22, 26, 36, 255))

        # 叠加透明动效静帧 PNG
        still_path = item.get("still_png_path")
        if still_path and Path(str(still_path)).is_file():
            with Image.open(str(still_path)) as st_img:
                ov = st_img.convert("RGBA")
                if ov.size != (w, h):
                    ov = ov.resize((w, h), Image.Resampling.BILINEAR)
                tile.alpha_composite(ov)

        td = ImageDraw.Draw(tile, "RGBA")
        # 红虚线平台禁区安全框
        safe_box = [
            int(safe_zone.get("left_px", 0)),
            int(safe_zone.get("top_px", 0)),
            int(safe_zone.get("right_rail_x") or (w - int(safe_zone.get("right_px", 0)))),
            h - int(safe_zone.get("bottom_px", 0)),
        ]
        _draw_dashed_rect(td, safe_box, (239, 68, 68, 210), width=4)

        # 绿虚线人脸框
        face_box = item.get("face_bbox_px")
        if isinstance(face_box, Sequence) and len(face_box) == 4:
            _draw_dashed_rect(td, face_box, (34, 197, 94, 220), width=4)

        # 琥珀色实线标注实际非透明包围盒
        bbox = item.get("alpha_bbox")
        if isinstance(bbox, Sequence) and len(bbox) == 4:
            td.rectangle([int(v) for v in bbox], outline=(245, 197, 66, 220), width=3)

        thumb = tile.convert("RGB").resize((tile_width, tile_h), Image.Resampling.LANCZOS)
        sheet.paste(thumb, (ox, oy + header_h))

        status = str(item.get("status", "pass")).upper()
        badge_col = (34, 197, 94) if status == "PASS" else ((245, 158, 11) if status == "WARN" else (239, 68, 68))
        sheet_draw.rectangle([ox, oy, ox + tile_width, oy + header_h - 2], fill=(30, 34, 44))
        label = f"[{status}] {item.get('event_id')} ({item.get('kind')}) @{item.get('peak_time_ms')}ms"
        sheet_draw.text((ox + 8, oy + 9), label[:46], fill=badge_col)

    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp.jpg")
    sheet.save(tmp, format="JPEG", quality=88)
    os.replace(tmp, out)
    return out


def _normalize_face_box_px(
    face_box: Sequence[float] | Mapping[str, Any] | None,
    width: int,
    height: int,
) -> list[int] | None:
    if face_box is None:
        return None
    if isinstance(face_box, Mapping):
        if "x1" in face_box and "x2" in face_box:
            vals = [float(face_box["x1"]), float(face_box["y1"]), float(face_box["x2"]), float(face_box["y2"])]
        else:
            x = float(face_box.get("x", 0.0))
            y = float(face_box.get("y", 0.0))
            bw = float(face_box.get("w", face_box.get("width", 0.0)))
            bh = float(face_box.get("h", face_box.get("height", 0.0)))
            vals = [x, y, x + bw, y + bh]
    else:
        raw = [float(v) for v in face_box[:4]]
        # 约定：若值都在 [0, 1] 视为归一化 [x, y, w, h]；否则视为像素 [x1, y1, x2, y2]
        if all(0.0 <= v <= 1.0 for v in raw):
            vals = [raw[0] * width, raw[1] * height, (raw[0] + raw[2]) * width, (raw[1] + raw[3]) * height]
        else:
            vals = raw

    if all(0.0 <= v <= 1.0 for v in vals):
        vals = [vals[0] * width, vals[1] * height, vals[2] * width, vals[3] * height]
    return [int(round(v)) for v in vals]


def run_visual_qc(
    spec: Mapping[str, Any],
    *,
    still_paths: Mapping[str, str | Path] | None = None,
    bg_frame_paths: Mapping[str, str | Path] | None = None,
    face_boxes: Mapping[str, Sequence[float] | Mapping[str, Any]] | Sequence[float] | None = None,
    safe_zone_preset: str | None = None,
    contact_sheet_path: str | Path | None = None,
    qc_json_path: str | Path | None = None,
    face_iou_threshold: float = 0.05,
    alpha_threshold: int = 16,
) -> dict[str, Any]:
    """执行渲染前静帧目检闸门（Visual QC Gate）：空透明/边截断 FAIL + 安全区越界/撞脸/时间重叠 WARN + 接触表。"""

    norm = normalize_overlay_spec(spec)
    canvas = norm["canvas"]
    w = int(canvas["width"])
    h = int(canvas["height"])
    safe_zone = _resolve_safe_zone(canvas, norm["theme_tokens"], safe_zone_preset)

    alpha_events = [e for e in norm["events"] if e["renderer_track"] == "overlay_alpha"]
    still_map = still_paths or {}
    bg_map = bg_frame_paths or {}

    global_face_px = (
        _normalize_face_box_px(face_boxes, w, h)
        if (face_boxes is not None and not isinstance(face_boxes, Mapping))
        else None
    )

    event_reports: list[dict[str, Any]] = []
    bboxes_by_id: dict[str, Sequence[int]] = {}
    contact_items: list[dict[str, Any]] = []

    fail_count = 0
    warn_count = 0
    pass_count = 0

    for ev in alpha_events:
        eid = str(ev["event_id"])
        kind = str(ev["kind"])
        peak_ms = compute_peak_time_ms(ev)
        is_fullscreen = kind == "chapterCard" and ev.get("payload", {}).get("mode") == "fullscreen"

        issues: list[dict[str, Any]] = []
        still_p = still_map.get(eid)
        bbox_source = "estimated_geometry"
        bbox: tuple[int, int, int, int] | None = None

        if still_p is not None and Path(str(still_p)).is_file():
            bbox_source = "alpha_png"
            bbox = compute_alpha_bbox(str(still_p), alpha_threshold=alpha_threshold)
            if bbox is None:
                issues.append(
                    {
                        "code": "empty_alpha",
                        "severity": "fail",
                        "message": f"事件 {eid}({kind}) 在峰值帧 @{peak_ms}ms 渲染结果全透明（空帧）",
                    }
                )
        else:
            bbox = estimate_event_bbox(ev, canvas)

        face_raw = face_boxes.get(eid) if isinstance(face_boxes, Mapping) else None
        face_px = _normalize_face_box_px(face_raw, w, h) if face_raw is not None else global_face_px
        face_iou = 0.0

        if bbox is not None:
            bboxes_by_id[eid] = bbox
            if not is_fullscreen:
                clipped_edges = check_edge_clipping(bbox, w, h)
                if clipped_edges:
                    issues.append(
                        {
                            "code": "edge_clipping",
                            "severity": "fail",
                            "edges": clipped_edges,
                            "message": f"事件 {eid}({kind}) 像素紧贴画布边界 {clipped_edges}，存在截断风险",
                        }
                    )

                sz_violations = check_safe_zone_violation(bbox, canvas, safe_zone)
                for viol in sz_violations:
                    issues.append(
                        {
                            "code": "safe_zone_violation",
                            "severity": "warn",
                            "zone": viol["zone"],
                            "overflow_px": viol["overflow_px"],
                            "message": f"事件 {eid}({kind}) 侵入平台 {viol['zone']} 禁区 {viol['overflow_px']}px",
                        }
                    )

                if face_px is not None:
                    face_iou = compute_iou(bbox, face_px)
                    if face_iou > face_iou_threshold:
                        issues.append(
                            {
                                "code": "face_collision",
                                "severity": "warn",
                                "iou": round(face_iou, 4),
                                "face_bbox_px": face_px,
                                "message": f"事件 {eid}({kind}) 与人脸框重叠 IoU={face_iou:.3f} > {face_iou_threshold}",
                            }
                        )

        has_fail = any(i["severity"] == "fail" for i in issues)
        has_warn = any(i["severity"] == "warn" for i in issues)
        ev_status = "fail" if has_fail else ("warn" if has_warn else "pass")
        if ev_status == "fail":
            fail_count += 1
        elif ev_status == "warn":
            warn_count += 1
        else:
            pass_count += 1

        report = {
            "event_id": eid,
            "kind": kind,
            "start_ms": int(ev["start_ms"]),
            "end_ms": int(ev["end_ms"]),
            "peak_time_ms": peak_ms,
            "status": ev_status,
            "bbox_source": bbox_source,
            "alpha_bbox": list(bbox) if bbox is not None else None,
            "face_bbox_px": face_px,
            "face_iou": round(face_iou, 4),
            "issues": issues,
            "still_png_path": str(still_p) if still_p else None,
        }
        event_reports.append(report)
        contact_items.append(
            {
                **report,
                "bg_frame_path": str(bg_map[eid]) if eid in bg_map else None,
            }
        )

    timeline_conflicts = check_timeline_conflicts(alpha_events, canvas, bboxes_by_id)
    if timeline_conflicts:
        warn_count += len(timeline_conflicts)

    overall = "fail" if fail_count > 0 else ("warn" if warn_count > 0 else "pass")

    written_contact: str | None = None
    if contact_sheet_path is not None and contact_items:
        try:
            cs_path = build_contact_sheet(
                contact_items,
                canvas=canvas,
                safe_zone=safe_zone,
                output_path=contact_sheet_path,
            )
            if cs_path is not None:
                written_contact = str(cs_path)
        except ImportError:
            written_contact = None

    result: dict[str, Any] = {
        "schema_version": "talkcut.overlay_qc/v1",
        "status": overall,
        "safe_zone": safe_zone,
        "summary": {
            "total_checked": len(event_reports),
            "passed": pass_count,
            "warned": warn_count,
            "failed": fail_count,
            "timeline_conflict_count": len(timeline_conflicts),
            "auto_approve_allowed": fail_count == 0,
        },
        "events": event_reports,
        "timeline_conflicts": timeline_conflicts,
        "contact_sheet_path": written_contact,
    }

    if qc_json_path is not None:
        qp = Path(qc_json_path)
        qp.parent.mkdir(parents=True, exist_ok=True)
        tmp: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=qp.parent, prefix=f".{qp.name}.", suffix=".tmp", delete=False
            ) as handle:
                tmp = Path(handle.name)
                handle.write(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, qp)
            tmp = None
        finally:
            if tmp is not None and tmp.exists():
                tmp.unlink(missing_ok=True)

    return result


__all__ = [
    "build_contact_sheet",
    "check_edge_clipping",
    "check_safe_zone_violation",
    "check_timeline_conflicts",
    "compute_alpha_bbox",
    "compute_iou",
    "compute_peak_time_ms",
    "estimate_event_bbox",
    "run_visual_qc",
]
