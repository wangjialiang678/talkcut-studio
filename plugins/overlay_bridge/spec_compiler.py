from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

try:
    from .auto_spec import ensure_valid_highlights
except ImportError:
    from auto_spec import ensure_valid_highlights  # type: ignore[no-redef]


SCHEMA_OVERLAY_SPEC = "talkcut.overlay_spec/v1"
SCHEMA_OVERLAY_ALIASES: frozenset[str] = frozenset(
    {
        SCHEMA_OVERLAY_SPEC,
        "talkcut-overlay-spec/v1",
        "talkcut-overlay_spec/v1",
        "overlay-spec/v1",
    }
)

# 全部 14+1 = 15 种特效事件分类（严格对齐 01-contracts §3.3 & 03-polish §2.1-2.2）
CAPTION_FX_KINDS: frozenset[str] = frozenset(
    {
        "popIn",
        "wordKaraoke",
        "typewriter",
        "highlightPill",
    }
)
CARD_FX_KINDS: frozenset[str] = frozenset(
    {
        "slam",
        "stamp",
        "equation",
        "qaCard",
        "lowerThird",
        "chapterCard",
        "frostedTitleCard",
        "dataCounter",
        "graphicCard",
    }
)
FFMPEG_FX_KINDS: frozenset[str] = frozenset(
    {
        "jumpCutZoom",
        "kenBurns",
        "transition",
    }
)
ALPHA_FX_KINDS: frozenset[str] = CAPTION_FX_KINDS | CARD_FX_KINDS
ALL_FX_KINDS: frozenset[str] = ALPHA_FX_KINDS | FFMPEG_FX_KINDS

GRAPHIC_CARD_TEMPLATES: frozenset[str] = frozenset(
    {
        "compare_2col",
        "flow_steps",
        "metric_callout",
        "quote_card",
        "architecture",
    }
)
TRANSITION_MODES: frozenset[str] = frozenset({"flash_white", "zoom_cut", "pip_slide"})
OVERLAY_BACKENDS: frozenset[str] = frozenset({"auto", "rk", "hyperframes"})
RENDERER_TRACKS: frozenset[str] = frozenset({"overlay_alpha", "ffmpeg_native", "ass"})

# 默认在 Track B 启用时向 Track A ASS 打挖空 suppress_ranges 的字幕替代类特效
ASS_SUPPRESS_DEFAULT_KINDS: frozenset[str] = frozenset(
    {
        "popIn",
        "wordKaraoke",
        "typewriter",
        "highlightPill",
        "qaCard",
    }
)

# 哈希规范化需剔除的易变字段
_VOLATILE_HASH_FIELDS: frozenset[str] = frozenset(
    {
        "created_at",
        "updated_at",
        "checked_at",
        "confirmed_at",
        "reviewed_at",
        "cached",
        "stage_timings_ms",
        "abs_path",
        "visual_qc",
        "still_png_rel_path",
    }
)


class OverlaySpecError(ValueError):
    """talkcut.overlay_spec/v1 契约校验失败时抛出。"""

    def __init__(self, errors: Sequence[str]) -> None:
        self.errors = list(errors)
        super().__init__("overlay_spec 校验失败: " + "; ".join(self.errors[:8]))


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _strip_volatile(obj: Any) -> Any:
    if isinstance(obj, Path):
        return obj.as_posix()
    if isinstance(obj, Mapping):
        return {
            str(k): _strip_volatile(v)
            for k, v in obj.items()
            if str(k) not in _VOLATILE_HASH_FIELDS
        }
    if isinstance(obj, (list, tuple)):
        return [_strip_volatile(item) for item in obj]
    return obj


def canonical_sha256(obj: Any) -> str:
    """计算规范化对象的确定性 SHA-256（剔除时间戳/QC/缓存等易变字段）。"""

    cleaned = _strip_volatile(obj)
    raw = json.dumps(cleaned, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def quantize_ms_to_frame(t_ms: int, fps: float) -> int:
    """将毫秒时间戳对齐到主视频精确帧网格，杜绝跨帧 1 帧闪烁。"""

    safe_fps = max(1.0, float(fps))
    frame_idx = max(0, int(round(max(0, int(t_ms)) * safe_fps / 1000.0)))
    return int(round(frame_idx * 1000.0 / safe_fps))


def _default_renderer_track(kind: str) -> str:
    if kind in FFMPEG_FX_KINDS:
        return "ffmpeg_native"
    return "overlay_alpha"


def validate_overlay_spec(spec: Mapping[str, Any]) -> list[str]:
    """强校验 `talkcut.overlay_spec/v1` 载荷，返回结构化错误列表（空列表表示通过）。"""

    errors: list[str] = []
    if not isinstance(spec, Mapping):
        return ["$: overlay_spec 根节点必须为对象 (dict)"]

    raw_ver = spec.get("schema_version")
    if not isinstance(raw_ver, str) or raw_ver.strip() not in SCHEMA_OVERLAY_ALIASES:
        errors.append(f"schema_version: 期望 {SCHEMA_OVERLAY_SPEC!r}，实际为 {raw_ver!r}")

    for req_key in ("project_id", "cut_name"):
        val = spec.get(req_key)
        if not isinstance(val, str) or not val.strip():
            errors.append(f"{req_key}: 必须为非空字符串")

    canvas = spec.get("canvas")
    duration_ms = 0
    if not isinstance(canvas, Mapping):
        errors.append("canvas: 必填对象缺失")
    else:
        for k in ("width", "height", "duration_ms"):
            if not _is_int(canvas.get(k)) or int(canvas[k]) <= 0:
                errors.append(f"canvas.{k}: 必须为正整数")
        if not _is_number(canvas.get("fps")) or not (1.0 <= float(canvas["fps"]) <= 240.0):
            errors.append("canvas.fps: 必须为 [1.0, 240.0] 范围内的数值")
        if _is_int(canvas.get("duration_ms")):
            duration_ms = int(canvas["duration_ms"])

    backend = spec.get("backend")
    if not isinstance(backend, Mapping):
        errors.append("backend: 必填对象缺失")
    else:
        pref = backend.get("preferred")
        if not isinstance(pref, str) or pref not in OVERLAY_BACKENDS:
            errors.append(f"backend.preferred: 非法值 {pref!r}，允许 {sorted(OVERLAY_BACKENDS)}")
        codec = backend.get("codec")
        if codec is not None and codec not in {"prores_4444", "vp9_alpha"}:
            errors.append(f"backend.codec: 不支持的编码器 {codec!r}")

    events = spec.get("events")
    if not isinstance(events, list):
        errors.append("events: 必须为数组 (list)")
    else:
        seen_ids: set[str] = set()
        for idx, ev in enumerate(events):
            ep = f"events[{idx}]"
            if not isinstance(ev, Mapping):
                errors.append(f"{ep}: 必须为对象 (dict)")
                continue
            eid = ev.get("event_id")
            if not isinstance(eid, str) or not eid.strip():
                errors.append(f"{ep}.event_id: 必须为非空字符串")
            elif eid in seen_ids:
                errors.append(f"{ep}.event_id: 重复的事件 ID {eid!r}")
            else:
                seen_ids.add(eid)

            kind = ev.get("kind")
            if not isinstance(kind, str) or kind not in ALL_FX_KINDS:
                errors.append(f"{ep}.kind: 非法特效类型 {kind!r}")
                continue

            track = ev.get("renderer_track")
            if track is not None and (not isinstance(track, str) or track not in RENDERER_TRACKS):
                errors.append(f"{ep}.renderer_track: 非法轨道 {track!r}")

            s = ev.get("start_ms")
            e = ev.get("end_ms")
            if not _is_int(s) or int(s) < 0:
                errors.append(f"{ep}.start_ms: 必须为非负整数")
            if not _is_int(e) or int(e) < 0:
                errors.append(f"{ep}.end_ms: 必须为非负整数")
            if _is_int(s) and _is_int(e) and int(e) <= int(s):
                errors.append(f"{ep}: end_ms ({e}) 必须大于 start_ms ({s})")
            if duration_ms > 0 and _is_int(s) and int(s) >= duration_ms:
                errors.append(f"{ep}.start_ms ({s}) 超出画布总时长 ({duration_ms})")

            payload = ev.get("payload")
            if payload is not None and not isinstance(payload, Mapping):
                errors.append(f"{ep}.payload: 必须为对象 (dict)")
            elif isinstance(payload, Mapping):
                if kind == "graphicCard":
                    tpl = payload.get("template")
                    if tpl is not None and tpl not in GRAPHIC_CARD_TEMPLATES:
                        errors.append(f"{ep}.payload.template: 不支持的图解模板 {tpl!r}")
                elif kind == "transition":
                    tmode = payload.get("type") or payload.get("mode") or payload.get("transition")
                    if tmode is not None and tmode not in TRANSITION_MODES:
                        errors.append(f"{ep}.payload.type: 不支持的转场类型 {tmode!r}")

    return errors


def _normalize_event_payload(kind: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    """统一 01-contracts §3.3 与 03-polish §2.2 两套字段别名，下游双后端只认规范化载荷。"""

    p = copy.deepcopy(dict(payload))

    if kind == "popIn":
        if "highlights" not in p and isinstance(p.get("emphasis_words"), list):
            p["highlights"] = [{"text": str(w)} for w in p["emphasis_words"]]
        p.setdefault("text", "")
        p.setdefault("highlights", [])
        is_burst = (
            p.get("emphasis_preset") == "liuqin-hook-burst"
            or p.get("craft_style") == "liuqin_hook_burst"
        )
        is_editorial = (
            is_burst
            or p.get("role") == "opening_hook"
            or p.get("craft_style") == "editorial_hook"
        )
        if is_editorial:
            p.setdefault("craft_style", "liuqin_hook_burst" if is_burst else "editorial_hook")
            p.setdefault("color", "#FFFFFF")
            p.setdefault("accent_color", "#2EC9F3")
            if is_burst:
                p.setdefault("emphasis_preset", "liuqin-hook-burst")
                p.setdefault("staggered_diagonal", True)
                p.setdefault("stagger_min_chars", 7)
                p.setdefault("stagger_max_chars", 14)
                p.setdefault("start_scale", 1.35)
                p.setdefault("overshoot_scale", 0.97)
                p.setdefault("end_scale", 1.0)
                p.setdefault("in_ms", 150)
                p.setdefault("shimmer_sweep", True)
                p.setdefault("accent_glow", "0 0 28px rgba(46,201,243,0.48)")
                p.setdefault("text_shadow", "0 8px 26px rgba(0,0,0,0.88)")
            p["highlights"] = ensure_valid_highlights(
                str(p.get("text") or ""),
                p.get("highlights"),
                accent_color=str(p.get("accent_color") or "#2EC9F3"),
            )

    elif kind == "wordKaraoke":
        p.setdefault("style", "glow")
        p.setdefault("tokens", [])
        p.setdefault("active_scale", 1.13)
        p.setdefault("max_chars_per_line", 13)

    elif kind == "typewriter":
        if "cps" not in p and _is_number(p.get("chars_per_sec")):
            p["cps"] = float(p["chars_per_sec"])
        p.setdefault("cps", 14.0)
        p.setdefault("cursor_style", "bar" if p.get("show_cursor", True) else "none")
        p.setdefault("text", "")

    elif kind == "highlightPill":
        if not p.get("target_phrase") and isinstance(p.get("emphasis_words"), list) and p["emphasis_words"]:
            p["target_phrase"] = str(p["emphasis_words"][0])
        p.setdefault("text", "")
        p.setdefault("target_phrase", "")
        p.setdefault("pill_color", "#FFC23D")
        p.setdefault("pill_text_color", "#0A0D24")
        p.setdefault("wipe_ms", 220)
        p.setdefault("radius", 14)

    elif kind == "slam":
        p.setdefault("text", "")
        p.setdefault("subtext", None)
        lead_val = p.get("lead_in_text") if p.get("lead_in_text") not in (None, "") else p.get("lead_text")
        p["lead_in_text"] = str(lead_val).strip() if isinstance(lead_val, str) and lead_val.strip() else None
        p["lead_text"] = p["lead_in_text"]
        is_s3 = (
            p.get("emphasis_preset") == "gold-seal-slam"
            or bool(p.get("double_gold_frame"))
            or p.get("craft_style") == "s3_gold_stamp"
        )
        p.setdefault("entrance", "sweep" if p.get("gold_sheen", False) else "slam")
        p.setdefault("orientation", "horizontal")
        p.setdefault("start_scale", 1.72 if is_s3 else 1.35)
        p.setdefault("end_scale", 1.0)
        p.setdefault("stop_ms", 170 if is_s3 else 125)
        p.setdefault("motion_blur_px", 3.0)
        p.setdefault("gold_sheen", p.get("entrance") == "sweep")
        if is_s3:
            p.setdefault("emphasis_preset", "gold-seal-slam")
            p.setdefault("craft_style", "s3_gold_stamp")
            p.setdefault("double_gold_frame", True)
            p.setdefault("tilt_deg", -2.0)
            p.setdefault("overshoot_scale", 0.95)
            p.setdefault("shockwave", True)
            p.setdefault("micro_shake", True)

    elif kind == "stamp":
        if "text" not in p and isinstance(p.get("label"), str):
            p["text"] = p["label"]
        if "tilt_deg" not in p and _is_number(p.get("angle_deg")):
            p["tilt_deg"] = float(p["angle_deg"])
        p.setdefault("text", "")
        p.setdefault("tilt_deg", -5.0)
        p.setdefault("border_px", 8)
        p.setdefault("border_style", "solid")
        p.setdefault("bg_alpha", 0.72)

    elif kind == "equation":
        raw_steps = p.get("steps")
        norm_steps: list[dict[str, Any]] = []
        if isinstance(raw_steps, list):
            for idx, st in enumerate(raw_steps):
                if not isinstance(st, Mapping):
                    continue
                if "text" in st:
                    at_ms = int(st.get("at_ms", st.get("reveal_at_ms", idx * 350)))
                    norm_steps.append(
                        {
                            "op": st.get("op"),
                            "text": str(st.get("text", "")),
                            "at_ms": at_ms,
                            "hl": bool(st.get("hl", st.get("op") == "=")),
                        }
                    )
                else:
                    # 兼容 01-contracts {left, operator, right, reveal_at_ms} 格式
                    at_ms = int(st.get("reveal_at_ms", st.get("at_ms", idx * 400)))
                    if st.get("left"):
                        norm_steps.append({"op": None, "text": str(st["left"]), "at_ms": at_ms, "hl": False})
                    if st.get("right"):
                        norm_steps.append(
                            {
                                "op": str(st.get("operator") or "+"),
                                "text": str(st["right"]),
                                "at_ms": at_ms + 120,
                                "hl": str(st.get("operator")) == "=",
                            }
                        )
        if p.get("result") and not any(st.get("op") == "=" for st in norm_steps):
            last_at = norm_steps[-1]["at_ms"] + 250 if norm_steps else 300
            norm_steps.append({"op": "=", "text": str(p["result"]), "at_ms": last_at, "hl": True})
        p["steps"] = norm_steps

    elif kind == "qaCard":
        p.setdefault("question", "")
        p.setdefault("badge", "核心问题")
        p.setdefault("en", None)
        p.setdefault("asker_name", p.get("speaker_hint"))
        p.setdefault("bar_glow", True)

    elif kind == "lowerThird":
        p.setdefault("name", "")
        raw_en = p.get("en_name")
        p["en_name"] = str(raw_en).strip() if isinstance(raw_en, str) and raw_en.strip() else None
        raw_title = str(p.get("title") or "").strip()
        raw_org = str(p.get("org") or "").strip()
        p["title"] = raw_title
        p["org"] = raw_org or None
        p.setdefault("side", "left")
        raw_role_badge = str(p.get("role_badge") or "").strip()
        raw_badge = str(p.get("badge") or "").strip()
        if raw_role_badge:
            p["role_badge"] = raw_role_badge
        elif raw_badge:
            p["role_badge"] = raw_badge
        # S4 名牌文案同步规则：当 title/org 与 title_lines 不一致（且未显式锁定自定义分行）时，
        # 以 title/org 派生显示行，避免残留旧 title_lines 遮盖 Gate 2 修改后的职务/机构。
        derived_lines = [s for s in (raw_title, raw_org) if s][:2]
        raw_lines = (
            [str(line).strip() for line in p["title_lines"] if str(line).strip()][:2]
            if isinstance(p.get("title_lines"), (list, tuple))
            else []
        )
        lock_custom_lines = bool(p.get("title_lines_locked") or p.get("lock_title_lines"))
        if derived_lines and not lock_custom_lines:
            p["title_lines"] = derived_lines
        elif raw_lines:
            p["title_lines"] = raw_lines
        else:
            p["title_lines"] = []
        if p.get("frosted_backdrop") or p.get("craft_style") == "s4_glass":
            p.setdefault("craft_style", "s4_glass")
            p.setdefault("radius", 14)
            p.setdefault("border_color", "rgba(255,255,255,0.24)")
            p.setdefault("accent_color", "#E7C86F")

    elif kind == "chapterCard":
        idx = int(p.get("index", p.get("chapter_index", 1)))
        p["index"] = idx
        p.setdefault("number_label", f"{idx:02d}")
        p.setdefault("title", "")
        p.setdefault("subtitle", None)
        p.setdefault("mode", "frosted_title" if p.get("frosted_backdrop") else "overlay")
        if p.get("frosted_backdrop"):
            p.setdefault("card_style", "frostedTitleCard")
            p.setdefault("border_color", "rgba(255,255,255,0.34)")
            p.setdefault("divider_color", "#F5C451")
            p.setdefault("title_color", "#F9F6F0")
            p.setdefault("radius", 20)
            p.setdefault("blur_sigma", 18.0)
            p.setdefault("tint_hex", "#12161E")
            p.setdefault("tint_alpha", 0.42)
            p.setdefault("fade_in_ms", 320)
            p.setdefault("fade_out_ms", 420)

    elif kind == "frostedTitleCard":
        p.setdefault("title", "")
        p.setdefault("subtitle", None)
        p.setdefault("badge", None)
        p.setdefault("card_style", "frostedTitleCard")
        p.setdefault("mode", "frosted_title")
        p.setdefault("frosted_backdrop", True)
        p.setdefault("border_color", "rgba(255,255,255,0.34)")
        p.setdefault("divider_color", "#F5C451")
        p.setdefault("title_color", "#F9F6F0")
        p.setdefault("radius", 20)
        p.setdefault("blur_sigma", 18.0)
        p.setdefault("tint_hex", "#12161E")
        p.setdefault("tint_alpha", 0.42)
        p.setdefault("fade_in_ms", 320)
        p.setdefault("fade_out_ms", 420)

    elif kind == "dataCounter":
        mode = str(p.get("mode") or ("delta" if ("from_text" in p or "to_text" in p) else "counter"))
        p["mode"] = mode
        if mode == "counter":
            p.setdefault("from", float(p.get("from_value", 0.0)))
            p.setdefault("to", float(p.get("to_value", 100.0)))
            p.setdefault("decimals", 0)
            p.setdefault("prefix", "")
            p.setdefault("suffix", "")
            p.setdefault("label", "")
            p.setdefault("ramp_ms", 850)
        else:
            p.setdefault("from_text", str(p.get("from", "")))
            p.setdefault("to_text", str(p.get("to", "")))
            p.setdefault("label", "")
            p.setdefault("font_size", 132)

    elif kind == "graphicCard":
        p.setdefault("template", "metric_callout")
        p.setdefault("title", "")
        p.setdefault("items", [])
        p.setdefault("footnote", None)

    elif kind == "jumpCutZoom":
        p.setdefault("source", "handoff_cuts_ms")
        p.setdefault("zoom_normal", 1.14)
        p.setdefault("zoom_closeup", 1.07)
        p.setdefault("zoom_no_face", 1.06)
        p.setdefault("drift_ratio", 0.0)
        p.setdefault("reset_on_chapter", True)

    elif kind == "kenBurns":
        p.setdefault("motion", "zoom_in")
        p.setdefault("zoom_range", [1.0, 1.12])
        p.setdefault("focus_xy", [0.5, 0.45])

    elif kind == "transition":
        tmode = p.get("type") or p.get("mode") or p.get("transition") or "flash_white"
        p["type"] = str(tmode)

    return p


def _default_position_for_kind(kind: str, canvas: Mapping[str, Any]) -> dict[str, Any]:
    w = int(canvas.get("width", 1080))
    h = int(canvas.get("height", 1920))
    is_portrait = h >= w
    if kind in {"popIn", "wordKaraoke", "typewriter", "highlightPill"}:
        return {"x": 500 if is_portrait else w // 2, "y": 1470 if is_portrait else 940, "anchor": "bottomCenter", "safe_zone_clamped": True}
    if kind == "qaCard":
        return {"x": 500 if is_portrait else w // 2, "y": 1420 if is_portrait else 860, "anchor": "center", "safe_zone_clamped": True}
    if kind == "equation":
        return {"x": "center", "y": 330 if is_portrait else 180, "anchor": "center", "safe_zone_clamped": True}
    if kind == "lowerThird":
        return {"x": 64 if is_portrait else 96, "y": 1152 if is_portrait else 700, "anchor": "topLeft", "safe_zone_clamped": True}
    if kind in {"slam", "stamp"}:
        return {"x": "center", "y": 1240 if is_portrait else 660, "anchor": "center", "safe_zone_clamped": True}
    if kind == "dataCounter":
        return {"x": "center", "y": 1000 if is_portrait else 520, "anchor": "center", "safe_zone_clamped": True}
    if kind == "frostedTitleCard":
        return {"x": 72 if is_portrait else 112, "y": 216 if is_portrait else 108, "anchor": "topLeft", "safe_zone_clamped": True}
    if kind in {"chapterCard", "graphicCard"}:
        return {"x": "center", "y": h // 2, "anchor": "center", "safe_zone_clamped": True}
    return {"x": "center", "y": h // 2, "anchor": "center", "safe_zone_clamped": True}


def normalize_overlay_spec(spec: Mapping[str, Any]) -> dict[str, Any]:
    """校验并规范化 `talkcut.overlay_spec/v1`，补齐默认值与字段别名。"""

    errors = validate_overlay_spec(spec)
    if errors:
        raise OverlaySpecError(errors)

    out = copy.deepcopy(dict(spec))
    out["schema_version"] = SCHEMA_OVERLAY_SPEC

    canvas = dict(out["canvas"])
    w = int(canvas["width"])
    h = int(canvas["height"])
    canvas["width"] = w
    canvas["height"] = h
    canvas["fps"] = float(canvas["fps"])
    canvas["duration_ms"] = int(canvas["duration_ms"])
    canvas.setdefault("aspect_ratio", "9x16" if h >= w else "16x9")
    out["canvas"] = canvas

    backend = dict(out["backend"])
    backend.setdefault("preferred", "auto")
    backend.setdefault("resolved", None)
    backend.setdefault("render_mode", "sparse_windows")
    backend.setdefault("merge_window_gap_ms", 1500)
    backend.setdefault("pad_ms", 100)
    codec = str(backend.get("codec") or "prores_4444")
    backend["codec"] = codec
    if codec == "vp9_alpha":
        backend.setdefault("pixel_format", "yuva420p")
        backend.setdefault("container", "webm")
    else:
        backend.setdefault("pixel_format", "yuva444p10le")
        backend.setdefault("container", "mov")
    out["backend"] = backend

    is_portrait = h >= w
    default_safe = (
        {"top_px": 168, "bottom_px": 290, "left_px": 64, "right_px": 160}
        if is_portrait
        else {"top_px": 32, "bottom_px": 92, "left_px": 96, "right_px": 96}
    )
    tokens = dict(out.get("theme_tokens") or {})
    tokens.setdefault("primary", "#D4AF37")
    tokens.setdefault("accent", "#F5C542")
    tokens.setdefault("text_primary", "#FFFFFF")
    tokens.setdefault("bg_dark", "#0B0F1A")
    tokens.setdefault("font_family", ["PingFang SC", "Hiragino Sans GB", "Noto Sans SC", "sans-serif"])
    tokens.setdefault("safe_zone", default_safe)
    out["theme_tokens"] = tokens

    normalized_events: list[dict[str, Any]] = []
    for raw_ev in out.get("events", []):
        ev = copy.deepcopy(dict(raw_ev))
        kind = str(ev["kind"])
        ev["start_ms"] = int(ev["start_ms"])
        ev["end_ms"] = min(int(ev["end_ms"]), canvas["duration_ms"]) if canvas["duration_ms"] > 0 else int(ev["end_ms"])
        if ev["end_ms"] <= ev["start_ms"]:
            ev["end_ms"] = ev["start_ms"] + 1
        ev.setdefault("renderer_track", _default_renderer_track(kind))
        # 双向兼容 origin / source_owner
        origin = ev.get("origin") or ev.get("source_owner") or ("video-broll" if kind == "graphicCard" else "video-polish")
        ev["origin"] = str(origin)
        ev.setdefault("z_index", 0 if ev["renderer_track"] == "ffmpeg_native" else 20)
        ev.setdefault("position", _default_position_for_kind(kind, canvas))
        ev.setdefault("size", {"width": None, "height": None})
        ev.setdefault(
            "motion",
            {
                "in_preset": kind,
                "out_preset": "fade",
                "in_ms": 125 if kind == "slam" else 220,
                "out_ms": 120 if kind in CAPTION_FX_KINDS or kind == "slam" else 220,
                "easing": "slam_stop" if kind == "slam" else "spring",
                "spring_config": None if kind == "slam" else {"damping": 14, "stiffness": 220, "mass": 0.9},
            },
        )
        ev.setdefault("style", {})
        ev["payload"] = _normalize_event_payload(kind, ev.get("payload") or {})
        normalized_events.append(ev)

    out["events"] = normalized_events
    return out


def extract_ass_suppress_ranges(
    events: Sequence[Mapping[str, Any]],
    *,
    pad_ms: int = 0,
) -> list[dict[str, Any]]:
    """根据 Track B 字幕替代类事件生成传给 Track A `ass_builder.py` 的 `suppress_ranges` 挖空区间。"""

    raw_ranges: list[tuple[int, int, str]] = []
    for ev in events:
        if ev.get("renderer_track", _default_renderer_track(str(ev.get("kind", "")))) != "overlay_alpha":
            continue
        kind = str(ev.get("kind", ""))
        explicit = ev.get("suppress_ass")
        should_suppress = (explicit is True) or (explicit is not False and kind in ASS_SUPPRESS_DEFAULT_KINDS)
        if not should_suppress:
            continue
        s = max(0, int(ev["start_ms"]) - max(0, int(pad_ms)))
        e = int(ev["end_ms"]) + max(0, int(pad_ms))
        if e > s:
            raw_ranges.append((s, e, str(ev.get("event_id", ""))))

    if not raw_ranges:
        return []

    raw_ranges.sort(key=lambda item: (item[0], item[1]))
    merged: list[dict[str, Any]] = []
    for s, e, eid in raw_ranges:
        if merged and s <= merged[-1]["end_ms"]:
            merged[-1]["end_ms"] = max(merged[-1]["end_ms"], e)
            if eid and eid not in merged[-1]["event_ids"]:
                merged[-1]["event_ids"].append(eid)
        else:
            merged.append({"start_ms": s, "end_ms": e, "event_ids": [eid] if eid else []})
    return merged


def _rebase_event_to_window(event: Mapping[str, Any], window_start_ms: int) -> dict[str, Any]:
    """将事件的绝对时间戳（含嵌套 tokens[] 与 equation steps[]）归零到窗口局部时间轴。"""

    ev = copy.deepcopy(dict(event))
    ev["global_start_ms"] = int(ev["start_ms"])
    ev["global_end_ms"] = int(ev["end_ms"])
    ev["start_ms"] = max(0, int(ev["start_ms"]) - window_start_ms)
    ev["end_ms"] = max(ev["start_ms"] + 1, int(ev["end_ms"]) - window_start_ms)

    payload = ev.get("payload")
    if isinstance(payload, dict):
        # wordKaraoke / typewriter sync_tokens 时间戳归零
        for tok_key in ("tokens", "sync_tokens"):
            toks = payload.get(tok_key)
            if isinstance(toks, list):
                rebased_toks = []
                for tok in toks:
                    if not isinstance(tok, Mapping):
                        continue
                    nt = dict(tok)
                    if _is_int(nt.get("start_ms")):
                        nt["start_ms"] = max(0, int(nt["start_ms"]) - window_start_ms)
                    if _is_int(nt.get("end_ms")):
                        nt["end_ms"] = max(nt.get("start_ms", 0) + 1, int(nt["end_ms"]) - window_start_ms)
                    rebased_toks.append(nt)
                payload[tok_key] = rebased_toks

        # equation steps 若使用全局绝对时间戳，自动判断是否需要归零（相对事件起点则保持局部）
        if ev.get("kind") == "equation" and isinstance(payload.get("steps"), list):
            g_start = ev["global_start_ms"]
            for st in payload["steps"]:
                if isinstance(st, dict) and _is_int(st.get("at_ms")):
                    at_val = int(st["at_ms"])
                    if g_start > 0 and at_val >= g_start:
                        st["at_ms"] = max(0, at_val - g_start)

    return ev


def plan_render_windows(
    spec: Mapping[str, Any],
    *,
    merge_gap_ms: int | None = None,
    pad_ms: int | None = None,
    backend_name: str | None = None,
    plugin_version: str = "1.0.0",
) -> list[dict[str, Any]]:
    """将 `overlay_alpha` 邻近事件聚类合并为稀疏透明渲染窗 `render_windows[]`，带帧网格对齐与窗口级 SHA-256 缓存键。"""

    norm = normalize_overlay_spec(spec)
    canvas = norm["canvas"]
    backend = norm["backend"]
    fps = float(canvas["fps"])
    duration_ms = int(canvas["duration_ms"])
    container = str(backend.get("container") or "mov")
    render_mode = str(backend.get("render_mode") or "sparse_windows")
    eff_gap_ms = int(merge_gap_ms if merge_gap_ms is not None else backend.get("merge_window_gap_ms", 1500))
    eff_pad_ms = int(pad_ms if pad_ms is not None else backend.get("pad_ms", 100))
    eff_backend = str(backend_name or backend.get("resolved") or backend.get("preferred") or "auto")

    alpha_events = [
        ev for ev in norm["events"] if ev.get("renderer_track") == "overlay_alpha"
    ]
    if not alpha_events:
        return []

    alpha_events.sort(key=lambda e: (int(e["start_ms"]), int(e["end_ms"]), int(e.get("z_index", 0)), str(e["event_id"])))

    clusters: list[dict[str, Any]] = []
    if render_mode == "full_track":
        clusters.append({"start_ms": 0, "end_ms": duration_ms, "events": alpha_events})
    else:
        for ev in alpha_events:
            s = max(0, int(ev["start_ms"]) - eff_pad_ms)
            e = min(duration_ms, int(ev["end_ms"]) + eff_pad_ms)
            if e <= s:
                e = min(duration_ms, s + int(round(1000.0 / fps)))
            if clusters and (s - clusters[-1]["end_ms"]) <= eff_gap_ms:
                clusters[-1]["end_ms"] = max(clusters[-1]["end_ms"], e)
                clusters[-1]["events"].append(ev)
            else:
                clusters.append({"start_ms": s, "end_ms": e, "events": [ev]})

    windows: list[dict[str, Any]] = []
    frame_ms = max(1, int(round(1000.0 / fps)))

    for idx, cl in enumerate(clusters):
        win_id = f"win_{idx + 1:02d}"
        q_start = quantize_ms_to_frame(cl["start_ms"], fps)
        q_end = quantize_ms_to_frame(cl["end_ms"], fps)
        if q_end <= q_start:
            q_end = q_start + frame_ms
        if q_end > duration_ms:
            q_end = duration_ms
        if q_end <= q_start:
            q_start = max(0, q_end - frame_ms)

        win_dur_ms = q_end - q_start
        frame_count = max(1, int(round(win_dur_ms * fps / 1000.0)))
        local_events = [_rebase_event_to_window(ev, q_start) for ev in cl["events"]]

        # 窗口级 SHA-256 仅绑定局部归零事件 + 画布 + 主题 + 编码参数 + 后端，改其他窗口 0 失效！
        hash_payload = {
            "window_duration_ms": win_dur_ms,
            "frame_count": frame_count,
            "canvas": {
                "width": canvas["width"],
                "height": canvas["height"],
                "fps": fps,
                "aspect_ratio": canvas["aspect_ratio"],
            },
            "theme_tokens": norm["theme_tokens"],
            "codec": backend["codec"],
            "pixel_format": backend["pixel_format"],
            "backend": eff_backend,
            "plugin_version": plugin_version,
            "local_events": [
                {k: v for k, v in lev.items() if k not in {"global_start_ms", "global_end_ms"}}
                for lev in local_events
            ],
        }
        win_sha = canonical_sha256(hash_payload)

        windows.append(
            {
                "window_id": win_id,
                "start_ms": q_start,
                "end_ms": q_end,
                "duration_ms": win_dur_ms,
                "frame_count": frame_count,
                "event_ids": [str(ev["event_id"]) for ev in cl["events"]],
                "local_events": local_events,
                "output_rel_path": f"work/overlays/{win_id}.{container}",
                "window_sha256": win_sha,
                "backend_used": eff_backend,
                "cached": False,
            }
        )

    return windows


def build_overlay_composite_filters(
    render_windows: Sequence[Mapping[str, Any]],
    *,
    base_video_label: str = "v_ass",
    first_input_idx: int = 2,
    output_label: str = "v_ov_final",
) -> dict[str, Any]:
    """为稀疏透明渲染窗生成单遍 FFmpeg 合成滤镜表达式（强制 setpts + enable 防首尾帧泄漏）。"""

    if not render_windows:
        return {
            "filter_complex": f"[{base_video_label}]null[{output_label}]",
            "input_files": [],
            "output_label": output_label,
        }

    lines: list[str] = []
    input_files: list[str] = []
    prev = base_video_label

    for idx, win in enumerate(render_windows):
        in_idx = first_input_idx + idx
        start_s = int(win["start_ms"]) / 1000.0
        end_s = int(win["end_ms"]) / 1000.0
        ov_label = f"ov{idx}"
        out_lbl = output_label if idx == len(render_windows) - 1 else f"ov_out{idx}"
        lines.append(
            f"[{in_idx}:v]setpts=PTS-STARTPTS+{start_s:.6f}/TB,format=yuva444p[{ov_label}];"
        )
        lines.append(
            f"[{prev}][{ov_label}]overlay=0:0:eof_action=pass:shortest=0:"
            f"enable='between(t,{start_s:.6f},{end_s:.6f})'[{out_lbl}]"
            + (";" if idx < len(render_windows) - 1 else "")
        )
        prev = out_lbl
        input_files.append(str(win.get("output_path") or win.get("output_rel_path") or ""))

    return {
        "filter_complex": "\n".join(lines),
        "input_files": input_files,
        "output_label": output_label,
    }


def _even_px(val: float) -> int:
    return int(round(val / 2.0)) * 2


def _resolve_px_coord(val: Any, total: int, fallback: int) -> int:
    if val is None:
        return fallback
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return int(round(val))
    s = str(val).strip().lower()
    if s == "center":
        return total // 2
    if s.endswith("%"):
        try:
            return int(round(total * float(s[:-1]) / 100.0))
        except ValueError:
            return fallback
    try:
        return int(round(float(s)))
    except ValueError:
        return fallback


def extract_frosted_regions(
    spec: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """提取并规范化真毛玻璃底层视频模糊区 `frosted_regions[]`。

    每条输出保证包含像素偶数对齐且边界钳制的字段：
    `{id, event_id, kind, x, y, w, h, radius, blur_sigma, tint_hex, tint_alpha, start_ms, end_ms, fade_in_ms, fade_out_ms}`，
    供 FFmpeg 单遍合成直接对底层动态视频画面执行 `crop + gblur` 真毛玻璃衬底。
    """

    canvas = spec.get("canvas") if isinstance(spec.get("canvas"), Mapping) else {}
    cw = max(16, int(canvas.get("width", 1080)))
    ch = max(16, int(canvas.get("height", 1920)))
    is_portrait = ch >= cw

    by_id: dict[str, dict[str, Any]] = {}

    def _clamp_region(raw: Mapping[str, Any], *, fallback_id: str, fallback_ev_id: str, fallback_kind: str) -> dict[str, Any]:
        rx = max(0, min(cw - 4, _even_px(float(raw.get("x", 0)))))
        ry = max(0, min(ch - 4, _even_px(float(raw.get("y", 0)))))
        rw = max(4, min(cw - rx, _even_px(float(raw.get("w", raw.get("width", 640))))))
        rh = max(4, min(ch - ry, _even_px(float(raw.get("h", raw.get("height", 180))))))
        s_ms = max(0, int(raw.get("start_ms", 0)))
        e_ms = max(s_ms + 1, int(raw.get("end_ms", s_ms + 1000)))
        rid = str(raw.get("id") or fallback_id)
        return {
            "id": rid,
            "event_id": str(raw.get("event_id") or fallback_ev_id),
            "kind": str(raw.get("kind") or fallback_kind),
            "x": rx,
            "y": ry,
            "w": rw,
            "h": rh,
            "radius": max(0, int(raw.get("radius", 18))),
            "blur_sigma": round(max(1.0, float(raw.get("blur_sigma", 16.0))), 2),
            "tint_hex": str(raw.get("tint_hex") or "#12161E"),
            "tint_alpha": round(max(0.0, min(1.0, float(raw.get("tint_alpha", 0.42)))), 4),
            "start_ms": s_ms,
            "end_ms": e_ms,
            "fade_in_ms": max(0, int(raw.get("fade_in_ms", 280))),
            "fade_out_ms": max(0, int(raw.get("fade_out_ms", 360))),
        }

    # 1. 先收集顶层已显式声明的 frosted_regions
    for idx, reg in enumerate(spec.get("frosted_regions") or [], start=1):
        if not isinstance(reg, Mapping):
            continue
        rid = str(reg.get("id") or f"fr_{idx:02d}")
        ev_id = str(reg.get("event_id") or rid)
        by_id[ev_id] = _clamp_region(
            reg,
            fallback_id=rid,
            fallback_ev_id=ev_id,
            fallback_kind=str(reg.get("kind") or "frostedTitleCard"),
        )

    # 2. 扫描事件，为带有 frosted_region / frosted_backdrop=True / kind==frostedTitleCard 的事件补齐坐标
    for ev in spec.get("events") or []:
        if not isinstance(ev, Mapping):
            continue
        eid = str(ev.get("event_id") or "")
        if not eid or eid in by_id:
            continue
        kind = str(ev.get("kind") or "")
        payload = ev.get("payload") if isinstance(ev.get("payload"), Mapping) else {}
        explicit_reg = ev.get("frosted_region")
        is_frosted = (
            isinstance(explicit_reg, Mapping)
            or kind == "frostedTitleCard"
            or bool(payload.get("frosted_backdrop"))
        )
        if not is_frosted:
            continue

        effective_kind = "frostedTitleCard" if (kind == "frostedTitleCard" or payload.get("card_style") == "frostedTitleCard") else kind
        if isinstance(explicit_reg, Mapping):
            by_id[eid] = _clamp_region(
                explicit_reg,
                fallback_id=f"fr_{eid}",
                fallback_ev_id=eid,
                fallback_kind=effective_kind,
            )
            continue

        pos = ev.get("position") if isinstance(ev.get("position"), Mapping) else {}
        size = ev.get("size") if isinstance(ev.get("size"), Mapping) else {}
        motion = ev.get("motion") if isinstance(ev.get("motion"), Mapping) else {}
        default_w = (852 if is_portrait else 760) if kind == "lowerThird" else (820 if is_portrait else 820)
        default_h = (228 if is_portrait else 180) if kind == "lowerThird" else (228 if is_portrait else 204)
        bw = _resolve_px_coord(size.get("width"), cw, default_w)
        bh = _resolve_px_coord(size.get("height"), ch, default_h)
        px = _resolve_px_coord(pos.get("x"), cw, cw // 2)
        py = _resolve_px_coord(pos.get("y"), ch, ch // 2)
        anchor = str(pos.get("anchor") or "center")
        if anchor == "topLeft":
            x1, y1 = px, py
        elif anchor == "bottomCenter":
            x1, y1 = px - bw // 2, py - bh
        else:
            x1, y1 = px - bw // 2, py - bh // 2

        by_id[eid] = _clamp_region(
            {
                "id": f"fr_{eid}",
                "event_id": eid,
                "kind": effective_kind,
                "x": x1,
                "y": y1,
                "w": bw,
                "h": bh,
                "radius": int(payload.get("radius", 14 if kind == "lowerThird" else 20)),
                "blur_sigma": float(payload.get("blur_sigma", 14.0 if kind == "lowerThird" else 18.0)),
                "tint_hex": str(payload.get("tint_hex") or "#12161E"),
                "tint_alpha": float(payload.get("tint_alpha", 0.28 if kind == "lowerThird" else 0.42)),
                "start_ms": int(ev.get("start_ms", 0)),
                "end_ms": int(ev.get("end_ms", int(ev.get("start_ms", 0)) + 1000)),
                "fade_in_ms": int(payload.get("fade_in_ms", motion.get("in_ms", 280))),
                "fade_out_ms": int(payload.get("fade_out_ms", motion.get("out_ms", 360))),
            },
            fallback_id=f"fr_{eid}",
            fallback_ev_id=eid,
            fallback_kind=effective_kind,
        )

    out = list(by_id.values())
    out.sort(key=lambda r: (int(r["start_ms"]), str(r["id"])))
    return out


def compile_overlay_spec(
    spec: Mapping[str, Any],
    *,
    merge_gap_ms: int | None = None,
    pad_ms: int | None = None,
    backend_name: str | None = None,
    plugin_version: str = "1.0.0",
) -> dict[str, Any]:
    """完整编译 `talkcut.overlay_spec/v1`：校验规范化 + 轨道分流 + 稀疏窗规划 + ASS 挖空区间 + 毛玻璃坐标区 + FFmpeg 叠层滤镜。"""

    norm = normalize_overlay_spec(spec)
    alpha_events = [e for e in norm["events"] if e["renderer_track"] == "overlay_alpha"]
    ffmpeg_events = [e for e in norm["events"] if e["renderer_track"] == "ffmpeg_native"]
    ass_events = [e for e in norm["events"] if e["renderer_track"] == "ass"]

    windows = plan_render_windows(
        norm,
        merge_gap_ms=merge_gap_ms,
        pad_ms=pad_ms,
        backend_name=backend_name,
        plugin_version=plugin_version,
    )
    suppress_ranges = extract_ass_suppress_ranges(alpha_events)
    frosted_regions = extract_frosted_regions(norm)
    composite = build_overlay_composite_filters(windows)

    total_win_ms = sum(int(w["duration_ms"]) for w in windows)
    canvas_dur_ms = int(norm["canvas"]["duration_ms"])
    savings_ratio = round(1.0 - (total_win_ms / max(1, canvas_dur_ms)), 4) if canvas_dur_ms > 0 else 0.0

    # 将非内部字段版 render_windows 与 frosted_regions 写回规范化 spec
    norm["render_windows"] = [
        {
            "window_id": w["window_id"],
            "start_ms": w["start_ms"],
            "end_ms": w["end_ms"],
            "event_ids": w["event_ids"],
            "output_rel_path": w["output_rel_path"],
            "window_sha256": w["window_sha256"],
            "backend_used": w["backend_used"],
            "cached": w["cached"],
        }
        for w in windows
    ]
    norm["frosted_regions"] = frosted_regions
    norm["suppress_ranges"] = suppress_ranges

    return {
        "spec": norm,
        "alpha_events": alpha_events,
        "ffmpeg_events": ffmpeg_events,
        "ass_events": ass_events,
        "render_windows": windows,
        "suppress_ranges": suppress_ranges,
        "frosted_regions": frosted_regions,
        "composite_filters": composite,
        "stats": {
            "total_events": len(norm["events"]),
            "alpha_event_count": len(alpha_events),
            "ffmpeg_event_count": len(ffmpeg_events),
            "ass_event_count": len(ass_events),
            "window_count": len(windows),
            "total_window_ms": total_win_ms,
            "canvas_duration_ms": canvas_dur_ms,
            "sparse_savings_ratio": max(0.0, savings_ratio),
            "suppress_range_count": len(suppress_ranges),
            "frosted_region_count": len(frosted_regions),
        },
    }


__all__ = [
    "ALL_FX_KINDS",
    "ALPHA_FX_KINDS",
    "ASS_SUPPRESS_DEFAULT_KINDS",
    "CAPTION_FX_KINDS",
    "CARD_FX_KINDS",
    "FFMPEG_FX_KINDS",
    "GRAPHIC_CARD_TEMPLATES",
    "OVERLAY_BACKENDS",
    "OverlaySpecError",
    "RENDERER_TRACKS",
    "SCHEMA_OVERLAY_SPEC",
    "TRANSITION_MODES",
    "build_overlay_composite_filters",
    "canonical_sha256",
    "compile_overlay_spec",
    "extract_ass_suppress_ranges",
    "extract_frosted_regions",
    "normalize_overlay_spec",
    "plan_render_windows",
    "quantize_ms_to_frame",
    "validate_overlay_spec",
]
