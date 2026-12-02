"""Track B 动效自动编排器（纯标准库，产出 talkcut.overlay_spec/v1 + frosted_regions）。

根据 handoff.json + effective_plan（overlay.auto_overlay_rules / forbidden_overlay_types）
+ aspect（16:9 / 9:16）+ copy_sheet / brand_profile / broll_plan，自动编排 4 类核心动效：
1. 开场/正文毛玻璃半透明标题卡（body_start_ms + 400ms，停留 4.8s，同步输出 frosted_regions）；
2. 左下毛玻璃人物抬头名牌（lowerThird，9:16 默认置于字幕上方，每主要人物首次出场 1 次，停留 5.5s，输出 frosted_regions）；
3. 显式开启时生成冷开场金句弹入（popIn，0..body_start_ms 挑 1–2 个 ≤14 字短句）；
4. 正文核心金句「咚一下」重击盖章（slam，正文挑 2–3 处，间距 ≥45s，避开空镜、标题卡与 lowerThird）。

硬守卫：
- 严格执行 `forbidden_overlay_types`（及 `typography.word_karaoke_enabled == False`），禁用类型 100% 绝不生成；
- 产出的 overlay_spec 100% 通过 Layer 1 `cutpoint_lab.contracts.validate_contract(..., SCHEMA_OVERLAY_SPEC)` 与 `visual_qc`；
- 所有 `frosted_regions` 坐标与对应前景事件像素精确对齐且偶数对齐，供 FFmpeg 单遍局部 crop+gblur 真毛玻璃衬底使用。
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any


SCHEMA_OVERLAY_SPEC = "talkcut.overlay_spec/v1"
AUTO_PLAN_SOURCE = "auto_plan"

# 朝白金色章节进度条底部安全留白下限（含 backing strip 与清晰呼吸间距）：
# - 9:16: nav_bar_y=218, h=6, backing_strip_bottom=232 -> frostedTitleCard y >= 264 (留白 >= 32px)
# - 16:9: nav_bar_y=76,  h=4, backing_strip_bottom=88  -> frostedTitleCard y >= 136 (留白 >= 48px，严格 > 120)
CHAPTER_NAV_CLEARANCE_Y_PORTRAIT = 264
CHAPTER_NAV_CLEARANCE_Y_LANDSCAPE = 136

_DEFAULT_BRAND_PLACEHOLDERS: frozenset[str] = frozenset(
    {"default", "default brand", "默认品牌", "默认品牌配置"}
)
_OPENING_TITLE_KEYWORDS = ("开场", "金句", "导语", "引子", "钩子", "片头", "序幕", "opening", "hook", "intro")
_RGBA_RE = re.compile(
    r"rgba?\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})(?:\s*,\s*([0-9]*\.?[0-9]+))?\s*\)",
    re.IGNORECASE,
)
_HEX_RE = re.compile(r"^#?([0-9a-fA-F]{6})$")
_CLAUSE_SPLIT_RE = re.compile(r"[。！？!?；;\n]+")
_SUBCLAUSE_SPLIT_RE = re.compile(r"[，,、：:\s]+")
_FILLER_ONLY_RE = re.compile(r"^[嗯啊哦呃那对是的好吧呢呀嘛哈嘿喂]+$")
_STRONG_SIGNAL_RE = re.compile(r"(\d+[%％倍万亿年天小时月次]|[A-Za-z]{2,}|核心|关键|本质|真相|第一|唯一|真正|不要|不能|必须|机会|红利|底层|逻辑|颠覆|护城河|杠杆|危机|重构|跃迁|效率|成本|破局|认知|规律|能力)")
# 严禁作为截断或自动抽取短语结尾的虚词/助词/连词/代词
_DANGLING_TAIL_CHARS: frozenset[str] = frozenset(
    "的了就是呢把在从和这那吗啊吧呀着过很都也还但而与及或之所地得为被让给向往对跟比"
)
# 严禁保留在自动金句开头的口语过渡废话
_LEADING_FILLER_RE = re.compile(
    r"^(?:我记得(?:那个时候|当时|以前)?(?:是)?|那个时候(?:是)?|当时(?:是)?|"
    r"然后(?:呢)?|其实(?:呢)?|我觉得(?:吧|呢)?|也就是说|怎么说呢|换句话说|"
    r"你看(?:啊|呢)?|所以(?:说|呢)?|因为(?:呢)?|就是(?:说)?|"
    r"第[一二三四五六七八九十]+件事(?:呢)?|我的第[一二三]个反应(?:就|就是)?|"
    r"那对于|我们来看|今天我们|那(?:个)?|嗯|啊|呃|对)[，,、\s]*"
)
_LOW_VALUE_TRANSITION_RE = re.compile(
    r"^(?:我记得|那个时候|然后|其实|我觉得|也就是说|怎么说呢|换句话说|当时是|后来就|接下来|那对于|我们来看|今天我们|我的第一个反应)"
)

# 2 套可复用声明式重点强调动效形态模板（与 style_pack.BUILTIN_EMPHASIS_PRESETS 保持 1:1 契约一致）
SUPPORTED_EMPHASIS_EVENT_KINDS: frozenset[str] = frozenset({"popIn", "slam"})

DEFAULT_EMPHASIS_PRESETS: dict[str, dict[str, Any]] = {
    "liuqin-hook-burst": {
        "preset_id": "liuqin-hook-burst",
        "display_name": "刘擎冲击大花字",
        "event_kind": "popIn",
        "craft_style": "liuqin_hook_burst",
        "font_family": "Songti SC",
        "font_weight": 900,
        "font_scale_ratio": 1.6,
        "font_size_9_16": 144,
        "font_size_9_16_range": [136, 152],
        "font_size_16_9": 112,
        "font_size_16_9_range": [104, 118],
        "y_9_16": 1080,
        "y_16_9": 600,
        "staggered_diagonal": True,
        "stagger_min_chars": 7,
        "stagger_max_chars": 14,
        "stagger_offset_x_9_16": 44,
        "stagger_offset_x_16_9": 56,
        "color": "#FFFFFF",
        "accent_color": "#2EC9F3",
        "accent_glow": "0 0 28px rgba(46,201,243,0.48)",
        "text_shadow": "0 8px 26px rgba(0,0,0,0.88)",
        "stroke_width": 0,
        "start_scale": 1.35,
        "overshoot_scale": 0.97,
        "end_scale": 1.0,
        "in_ms": 150,
        "shimmer_sweep": True,
        "suppress_ass": True,
    },
    "gold-seal-slam": {
        "preset_id": "gold-seal-slam",
        "display_name": "博物馆级双金框盖章",
        "event_kind": "slam",
        "craft_style": "s3_gold_stamp",
        "font_family": "Songti SC",
        "font_weight": 900,
        "double_gold_frame": True,
        "tilt_deg": -2.0,
        "color": "#F5D67B",
        "border_color": "#E7C86F",
        "lead_in_enabled": True,
        "lead_in_color": "rgba(250,246,238,0.95)",
        "y_9_16": 1136,
        "y_16_9": 660,
        "start_scale": 1.72,
        "overshoot_scale": 0.95,
        "end_scale": 1.0,
        "stop_ms": 170,
        "duration_s": 2.4,
        "micro_shake": True,
        "shockwave": True,
        "gold_sheen": True,
        "suppress_ass": False,
    },
}

# 默认旗舰自动动效规则（未传 effective_plan.overlay 时使用）
DEFAULT_AUTO_OVERLAY_RULES: dict[str, dict[str, Any]] = {
    "opening_frosted_title": {
        "enabled": True,
        "frosted_backdrop": True,
        "appear_section": "body",
        "delay_s": 0.4,
        "duration_s": 4.8,
        "blur_sigma": 18.0,
        "tint_rgba": "rgba(18,22,30,0.42)",
    },
    "lower_third": {
        "enabled": True,
        "frosted_backdrop": True,
        "duration_s": 5.5,
        "min_first_shot_s": 2.6,
        "entry_settle_ms": 250,
        "cut_margin_ms": 250,
        "max_per_speaker": 1,
        "blur_sigma": 14.0,
        "tint_rgba": "rgba(18,22,30,0.28)",
    },
    "opening_hook_pop": {
        "enabled": True,
        "event_type": "popIn",
        "preset": "liuqin-hook-burst",
        "accent_color": "#2EC9F3",
        "max_count": 2,
    },
    "body_keypoint_slam": {
        "enabled": True,
        "event_type": "slam",
        "preset": "gold-seal-slam",
        "accent_color": "#F5D67B",
        "border_color": "#E7C86F",
        "min_gap_s": 45.0,
        "duration_s": 2.4,
        "max_count": 3,
    },
}

_HOST_ROLE_KEYWORDS = ("主持", "主播", "主理人", "访谈主持", "host", "interviewer", "大树", "joan")
_GUEST_ROLE_KEYWORDS = ("嘉宾", "特邀", "教授", "创始人", "ceo", "博士", "合伙人", "学者", "专家", "guest", "老师")
_HOOK_KW_PATTERNS: tuple[re.Pattern[str], ...] = (
    # 强否定/断言核心短语（如 孩子不用读大学了 -> 不用读大学）
    re.compile(r"不(?:用|要|能|再|必|需要)(?:是)?[\u4e00-\u9fff]{1,3}"),
    # 年份+时间节点（如 23年初、2023年初）
    re.compile(r"\d{2,4}年(?:初|底|中|前|后)?"),
    # 数字+单位（如 90%、10倍、3年前）
    re.compile(r"\d+(?:\.\d+)?[%％倍万亿条个次年天小时月]"),
    # 中文数词+核心名词（如 两条预言、三条铁律）
    re.compile(r"[一两二三四五六七八九十百千万][条个项次种件步大][\u4e00-\u9fff]{1,2}"),
    # 英文/AI+中文核心动词/名词（如 AI重构、AI时代）
    re.compile(r"[A-Za-z]{2,8}[\u4e00-\u9fff]{1,2}"),
    # 高能母题词
    re.compile(
        r"护城河|底层逻辑|分水岭|时代课题|认知升级|核心能力|独立审美|创造力|"
        r"破局|真相|颠覆|重构|跃迁|红利|淘汰|孤独|觉醒|破茧|效率翻倍|算力暴跌"
    ),
)
_CREDENTIAL_SPLIT_RE = re.compile(r"\s*[·•|/｜；;]\s*")
_SPEAKER_ID_NUM_RE = re.compile(r"^(?:spk|speaker|s)[_-]?(\d+)$", re.IGNORECASE)


def _even(val: float) -> int:
    return int(round(val / 2.0)) * 2


def _clamp_int(val: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, val))


def parse_tint_color(
    tint_rgba: str | None = None,
    *,
    tint_hex: str | None = None,
    tint_alpha: float | None = None,
    default_hex: str = "#12161E",
    default_alpha: float = 0.42,
) -> tuple[str, float]:
    """解析 `rgba(r,g,b,a)` 或显式 `tint_hex`/`tint_alpha` 为标准 `(#RRGGBB, alpha)`。"""

    resolved_hex = default_hex
    resolved_alpha = float(default_alpha)

    if isinstance(tint_rgba, str) and tint_rgba.strip():
        m = _RGBA_RE.match(tint_rgba.strip())
        if m:
            r = _clamp_int(int(m.group(1)), 0, 255)
            g = _clamp_int(int(m.group(2)), 0, 255)
            b = _clamp_int(int(m.group(3)), 0, 255)
            resolved_hex = f"#{r:02X}{g:02X}{b:02X}"
            if m.group(4) is not None:
                resolved_alpha = max(0.0, min(1.0, float(m.group(4))))

    if isinstance(tint_hex, str) and tint_hex.strip():
        hm = _HEX_RE.match(tint_hex.strip())
        if hm:
            resolved_hex = f"#{hm.group(1).upper()}"

    if isinstance(tint_alpha, (int, float)) and not isinstance(tint_alpha, bool):
        resolved_alpha = max(0.0, min(1.0, float(tint_alpha)))

    return resolved_hex, round(resolved_alpha, 4)


def _normalize_kind_token(raw: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(raw or "").strip().lower())


def _extract_overlay_config(effective_plan: Mapping[str, Any] | None) -> dict[str, Any]:
    """从 effective_plan（或原始 style_pack）提取 overlay/motion 配置、自动规则与禁用集合。"""

    overlay_block: dict[str, Any] = {}
    typography_block: dict[str, Any] = {}
    pacing_block: dict[str, Any] = {}

    if isinstance(effective_plan, Mapping):
        defaults = effective_plan.get("defaults") if isinstance(effective_plan.get("defaults"), Mapping) else {}
        for src in (defaults, effective_plan):
            if isinstance(src.get("motion"), Mapping):
                overlay_block.update(dict(src["motion"]))
            if isinstance(src.get("overlay"), Mapping):
                overlay_block.update(dict(src["overlay"]))
            if isinstance(src.get("typography"), Mapping):
                typography_block.update(dict(src["typography"]))
            if isinstance(src.get("pacing"), Mapping):
                pacing_block.update(dict(src["pacing"]))

    auto_enabled = overlay_block.get("auto_overlay_enabled")
    if auto_enabled is None:
        auto_enabled = True

    forbidden_raw: list[str] = []
    raw_forb = overlay_block.get("forbidden_overlay_types")
    if isinstance(raw_forb, Sequence) and not isinstance(raw_forb, (str, bytes)):
        forbidden_raw.extend(str(item) for item in raw_forb if str(item).strip())
    if typography_block.get("word_karaoke_enabled") is False:
        forbidden_raw.append("wordKaraoke")
    if not forbidden_raw and effective_plan is None:
        # 旗舰默认禁止逐词弹跳 wordKaraoke
        forbidden_raw.append("wordKaraoke")

    forbidden_norm = {_normalize_kind_token(k) for k in forbidden_raw if _normalize_kind_token(k)}

    # 合并规则（同时兼容 overlay.auto_overlay_rules.<name> 与直接挂在 overlay.<name> 下的配置）
    rules: dict[str, dict[str, Any]] = {k: dict(v) for k, v in DEFAULT_AUTO_OVERLAY_RULES.items()}
    for rname in tuple(DEFAULT_AUTO_OVERLAY_RULES.keys()):
        direct_cfg = overlay_block.get(rname)
        if isinstance(direct_cfg, Mapping):
            base = dict(rules[rname])
            base.update(dict(direct_cfg))
            rules[rname] = base
    raw_rules = overlay_block.get("auto_overlay_rules")
    if isinstance(raw_rules, Mapping):
        for rname, rcfg in raw_rules.items():
            if isinstance(rcfg, Mapping):
                base = dict(rules.get(str(rname), {}))
                base.update(dict(rcfg))
                rules[str(rname)] = base

    # 合并声明式重点动效形态模板（emphasis_presets）与开场组合序列（opening_hook_presets）
    emphasis_presets: dict[str, dict[str, Any]] = {
        pid: dict(cfg) for pid, cfg in DEFAULT_EMPHASIS_PRESETS.items()
    }
    raw_presets = overlay_block.get("emphasis_presets")
    if isinstance(raw_presets, Mapping):
        for pid, pcfg in raw_presets.items():
            if isinstance(pcfg, Mapping):
                base_p = dict(emphasis_presets.get(str(pid), {}))
                base_p.update(dict(pcfg))
                base_p.setdefault("preset_id", str(pid))
                emphasis_presets[str(pid)] = base_p

    raw_hook_presets = overlay_block.get("opening_hook_presets")
    if not isinstance(raw_hook_presets, Sequence) or isinstance(raw_hook_presets, (str, bytes)):
        raw_hook_presets = rules.get("opening_hook_pop", {}).get("presets")
    opening_hook_presets: list[str] | None = None
    if isinstance(raw_hook_presets, Sequence) and not isinstance(raw_hook_presets, (str, bytes)):
        cleaned_hp = [str(p).strip() for p in raw_hook_presets if str(p).strip()]
        if cleaned_hp:
            opening_hook_presets = cleaned_hp

    return {
        "auto_overlay_enabled": bool(auto_enabled),
        "opening_captions_enabled": overlay_block.get("opening_captions_enabled") is True,
        "backend": str(overlay_block.get("backend") or "").strip().lower(),
        "forbidden_raw": sorted(set(forbidden_raw)),
        "forbidden_norm": forbidden_norm,
        "rules": rules,
        "emphasis_presets": emphasis_presets,
        "opening_hook_presets": opening_hook_presets,
        "typography": typography_block,
        "pacing": pacing_block,
    }


def _resolve_validated_emphasis_preset(
    preset_id: str,
    emphasis_presets: Mapping[str, Mapping[str, Any]],
    *,
    field_path: str,
    expected_event_kind: str | None = None,
) -> tuple[dict[str, Any], str]:
    """严格校验并解析 emphasis_preset：拒绝未定义引用、显式 null / <=0 数值、未实现或与规则不匹配的 event_kind。"""

    pid = str(preset_id or "").strip()
    if not pid or pid not in emphasis_presets:
        raise ValueError(
            f"{field_path}: 引用了未定义的 emphasis_preset {preset_id!r}，可用 {sorted(emphasis_presets)}"
        )
    raw_cfg = emphasis_presets[pid]
    if not isinstance(raw_cfg, Mapping):
        raise ValueError(f"{field_path} ({pid!r}): emphasis_preset 必须为对象 (dict)")
    cfg = dict(raw_cfg)

    ev_kind = cfg.get("event_kind")
    if not isinstance(ev_kind, str) or ev_kind not in SUPPORTED_EMPHASIS_EVENT_KINDS:
        raise ValueError(
            f"{field_path} ({pid!r}).event_kind: 不支持的事件类型 {ev_kind!r}，"
            f"执行器仅支持 {sorted(SUPPORTED_EMPHASIS_EVENT_KINDS)}"
        )
    if expected_event_kind is not None and ev_kind != expected_event_kind:
        raise ValueError(
            f"{field_path} ({pid!r}).event_kind: 与规则期望事件类型 {expected_event_kind!r} 不一致（实际为 {ev_kind!r}）"
        )

    for num_k in ("duration_s", "font_scale_ratio", "start_scale", "overshoot_scale", "end_scale", "stop_ms", "in_ms"):
        if num_k in cfg:
            raw_v = cfg[num_k]
            if (
                raw_v is None
                or isinstance(raw_v, bool)
                or not isinstance(raw_v, (int, float))
                or float(raw_v) <= 0.0
            ):
                raise ValueError(
                    f"{field_path} ({pid!r}).{num_k}: 必须为正有限数值（不允许 null 或 <= 0），实际为 {raw_v!r}"
                )

    return cfg, ev_kind


def _is_kind_forbidden(kind: str, forbidden_norm: set[str], *, aliases: Sequence[str] = ()) -> bool:
    tokens = [_normalize_kind_token(kind), *(_normalize_kind_token(a) for a in aliases)]
    return any(tok in forbidden_norm for tok in tokens if tok)


def _resolve_canvas(
    handoff: Mapping[str, Any],
    aspect: str | None,
    canvas_override: Mapping[str, Any] | None,
) -> dict[str, Any]:
    edited = handoff.get("edited") if isinstance(handoff.get("edited"), Mapping) else {}
    source = handoff.get("source") if isinstance(handoff.get("source"), Mapping) else {}

    norm_aspect = str(aspect or "").strip().lower().replace("×", "x").replace(":", "x")
    if norm_aspect in ("16x9", "landscape", "horizontal", "16_9"):
        w, h, ar = 1920, 1080, "16x9"
    elif norm_aspect in ("9x16", "portrait", "vertical", "9_16"):
        w, h, ar = 1080, 1920, "9x16"
    else:
        ew = int(edited.get("width") or 1080)
        eh = int(edited.get("height") or 1920)
        if ew >= eh:
            w, h, ar = (ew if ew >= 320 else 1920), (eh if eh >= 180 else 1080), "16x9"
        else:
            w, h, ar = (ew if ew >= 180 else 1080), (eh if eh >= 320 else 1920), "9x16"

    fps = float(edited.get("fps") or source.get("fps") or 30.0)
    duration_ms = int(edited.get("duration_ms") or 0)
    if duration_ms <= 0:
        segs = handoff.get("segments") or []
        max_end = max((int(s.get("end_ms") or 0) for s in segs if isinstance(s, Mapping)), default=0)
        duration_ms = max(1000, max_end)

    if isinstance(canvas_override, Mapping):
        if isinstance(canvas_override.get("width"), int) and canvas_override["width"] > 0:
            w = int(canvas_override["width"])
        if isinstance(canvas_override.get("height"), int) and canvas_override["height"] > 0:
            h = int(canvas_override["height"])
        if isinstance(canvas_override.get("fps"), (int, float)) and float(canvas_override["fps"]) > 0:
            fps = float(canvas_override["fps"])
        if isinstance(canvas_override.get("duration_ms"), int) and canvas_override["duration_ms"] > 0:
            duration_ms = int(canvas_override["duration_ms"])
        ar = "9x16" if h >= w else "16x9"

    return {
        "width": w,
        "height": h,
        "fps": fps,
        "duration_ms": duration_ms,
        "aspect_ratio": ar,
    }


def _resolve_body_start_ms(
    handoff: Mapping[str, Any],
    duration_ms: int,
    *,
    explicit_body_start_ms: int | None,
    effective_plan: Mapping[str, Any] | None,
    pacing: Mapping[str, Any],
) -> int:
    if isinstance(explicit_body_start_ms, int) and not isinstance(explicit_body_start_ms, bool) and explicit_body_start_ms >= 0:
        return explicit_body_start_ms if explicit_body_start_ms < duration_ms else 0

    # 直接调用插件时也从剪辑时间轴识别前置金句，避免依赖包装层传 body_start_ms。
    cuts = handoff.get("cuts") or ()
    limit = min(30_000, duration_ms * 35 // 100)
    reorder_times = [
        cut["timeline_ms"]
        for cut in cuts
        if isinstance(cut, Mapping)
        and cut.get("kind") == "reorder"
        and type(cut.get("timeline_ms")) is int
        and 0 < cut["timeline_ms"] <= limit
    ]
    if reorder_times:
        return min(reorder_times)
    for spans, time_key in ((cuts, "timeline_ms"), (handoff.get("segments") or (), "start_ms")):
        previous_source = None
        for span in spans:
            if not isinstance(span, Mapping):
                previous_source = None
                continue
            source_start = span.get("source_start_ms")
            timeline = span.get(time_key)
            if (
                type(source_start) is int
                and previous_source is not None
                and source_start < previous_source
                and type(timeline) is int
                and 0 < timeline <= limit
            ):
                return timeline
            previous_source = source_start if type(source_start) is int else None

    plan = effective_plan or {}
    audio = plan.get("audio") if isinstance(plan.get("audio"), Mapping) else {}
    for val in (plan.get("body_start_ms"), plan.get("opening_end_ms"), audio.get("opening_end_ms"), pacing.get("body_start_ms")):
        if type(val) is int and 0 <= val < duration_ms:
            return val

    chapters = [c for c in (handoff.get("chapters") or []) if isinstance(c, Mapping)]
    if chapters:
        ch0 = chapters[0]
        ch0_title = str(ch0.get("title") or ch0.get("label") or ch0.get("short_title") or "").lower()
        ch0_start = ch0.get("start_ms", 0)
        if ch0.get("kind") == "body":
            return ch0_start if type(ch0_start) is int and 0 < ch0_start < duration_ms * 0.4 else 0
        if ch0_start != 0:
            return 0
        ch0_end = ch0.get("end_ms")
        is_opening_label = any(kw in ch0_title for kw in _OPENING_TITLE_KEYWORDS)
        if len(chapters) >= 2:
            ch1_start = chapters[1].get("start_ms")
            chapter_limit = min(35_000, duration_ms // 2 if is_opening_label else duration_ms * 35 // 100)
            if type(ch1_start) is int and 0 < ch1_start <= chapter_limit:
                return ch1_start
        elif is_opening_label and type(ch0_end) is int and 0 < ch0_end <= limit:
            return ch0_end

    return 0


def _clean_phrase(text: str) -> str:
    cleaned = re.sub(r"[\r\n\t]+", " ", str(text or "")).strip()
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    cleaned = cleaned.strip("，,。！？!?;；：:、\"'“”‘’()（）[]【】")
    return cleaned


def _is_placeholder_brand(value: str | None) -> bool:
    if not isinstance(value, str):
        return True
    norm = value.strip().lower()
    return (not norm) or (norm in _DEFAULT_BRAND_PLACEHOLDERS)


def _strip_leading_fillers(text: str) -> str:
    cur = _clean_phrase(text)
    for _ in range(4):
        nxt = _LEADING_FILLER_RE.sub("", cur).strip()
        nxt = _clean_phrase(nxt)
        if nxt == cur:
            break
        cur = nxt
    return cur


def _has_dangling_tail(text: str) -> bool:
    s = _clean_phrase(text)
    return (not s) or (s[-1] in _DANGLING_TAIL_CHARS)


def _extract_clean_punch_phrase(
    text: str,
    *,
    min_chars: int = 3,
    max_chars: int = 8,
    allow_verbatim: bool = False,
) -> str:
    """提取高信息密度短语：仅在标点/完整语块切分，绝不机械截断成半截话或以虚词结尾。"""

    cleaned = _clean_phrase(text)
    if not cleaned or _FILLER_ONLY_RE.match(cleaned):
        return ""

    # 显式作者编订短语（如 copy_sheet / short_title / quotes.short_text）若本已在字数上限内，保留语义完整句
    if allow_verbatim and min_chars <= len(cleaned) <= max_chars:
        if cleaned[-1] not in frozenset("的就是呢把在从和这那"):
            return cleaned

    # 先按句末标点与逗号/顿号/冒号/空格拆分成完整语块，去除开头口语过渡废话
    raw_clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(cleaned) if c.strip()]
    subclauses: list[str] = []
    for cl in raw_clauses:
        parts = [p.strip() for p in _SUBCLAUSE_SPLIT_RE.split(cl) if p.strip()]
        if parts:
            subclauses.extend(parts)
        else:
            subclauses.append(cl)

    candidates: list[str] = []
    # 1) 单语块（去开头口语废话后）
    cleaned_subs: list[str] = []
    for sc in subclauses:
        stripped = _strip_leading_fillers(sc)
        if not stripped or _FILLER_ONLY_RE.match(stripped):
            continue
        if _LOW_VALUE_TRANSITION_RE.match(sc) and len(stripped) < min_chars:
            continue
        cleaned_subs.append(stripped)
        if min_chars <= len(stripped) <= max_chars and not _has_dangling_tail(stripped):
            candidates.append(stripped)

    # 2) 相邻短语块自然组合（仅当总长仍在 max_chars 内且结尾完整）
    for idx in range(len(cleaned_subs) - 1):
        p1, p2 = cleaned_subs[idx], cleaned_subs[idx + 1]
        sep = " " if (p1[-1].isascii() and p2[0].isascii()) else ""
        joined = f"{p1}{sep}{p2}"
        if min_chars <= len(joined) <= max_chars and not _has_dangling_tail(joined):
            candidates.append(joined)

    # 3) 对整句去口语废话后若本身已完整落入范围
    whole_stripped = _strip_leading_fillers(cleaned)
    if min_chars <= len(whole_stripped) <= max_chars and not _has_dangling_tail(whole_stripped):
        candidates.append(whole_stripped)

    if candidates:
        # 优先信息密度最高且长度靠近目标区间的完整语块
        ideal_lo = min(max_chars, max(min_chars, 5))
        return max(
            candidates,
            key=lambda c: (
                _score_phrase(c, ideal_min=ideal_lo, ideal_max=max_chars),
                len(c),
            ),
        )

    # 4) 仅在有明确核心锚词/中文完整词段时按锚点提取，严禁机械 p[:max_chars] 硬截半截话
    for sub in cleaned_subs:
        # 尝试从"是/在于/核心是/其实是"等谓词后取表语宾语（如「真正的分水岭在于组织认知升级」->「组织认知升级」）
        for pivot in ("在于", "就是", "其实是", "核心是", "关键是", "本质是", "成了", "变成"):
            if pivot in sub:
                tail = _clean_phrase(sub.split(pivot, 1)[1])
                if min_chars <= len(tail) <= max_chars and not _has_dangling_tail(tail):
                    return tail
        # 去掉前缀「的」定语保留中心词组（如「亲密关系的底层逻辑」->「底层逻辑」）
        if "的" in sub:
            head_tail = _clean_phrase(sub.rsplit("的", 1)[-1])
            if min_chars <= len(head_tail) <= max_chars and not _has_dangling_tail(head_tail):
                return head_tail
    return ""


def _trim_chars(text: str, max_chars: int) -> str:
    cleaned = _clean_phrase(text)
    if len(cleaned) <= max_chars:
        return cleaned
    # 尽量在标点或空格处截断
    parts = [p.strip() for p in _SUBCLAUSE_SPLIT_RE.split(cleaned) if p.strip()]
    acc = ""
    for p in parts:
        cand = f"{acc} {p}".strip() if (acc and acc[-1].isascii() and p[0].isascii()) else (acc + p)
        if len(cand) <= max_chars:
            acc = cand
        elif not acc:
            return p[:max_chars]
        else:
            break
    return acc if acc else cleaned[:max_chars]


def _extract_title_info(
    handoff: Mapping[str, Any],
    copy_sheet: Mapping[str, Any] | None,
    brand_profile: Mapping[str, Any] | None,
) -> tuple[str, str, str]:
    """提取开场/正文毛玻璃标题卡的 `(title, subtitle, badge)`；绝不把「默认品牌配置」占位符印到画面上。"""

    cs = copy_sheet if isinstance(copy_sheet, Mapping) else {}
    theme = handoff.get("theme") if isinstance(handoff.get("theme"), Mapping) else {}
    bp = brand_profile if isinstance(brand_profile, Mapping) else {}
    identity = bp.get("identity") if isinstance(bp.get("identity"), Mapping) else {}

    cover_block = cs.get("cover") if isinstance(cs.get("cover"), Mapping) else {}
    title = str(
        cs.get("title")
        or cs.get("headline")
        or cover_block.get("headline")
        or ""
    ).strip()
    if not title:
        title = str(theme.get("title") or "").strip()
    if not title:
        chapters = [c for c in (handoff.get("chapters") or []) if isinstance(c, Mapping)]
        for ch in chapters:
            t = str(ch.get("title") or ch.get("label") or ch.get("short_title") or "").strip()
            if t and not any(kw in t.lower() for kw in _OPENING_TITLE_KEYWORDS):
                title = t
                break
        if not title and chapters:
            title = str(chapters[0].get("title") or chapters[0].get("short_title") or "").strip()
    if not title:
        segs = [s for s in (handoff.get("segments") or []) if isinstance(s, Mapping)]
        if segs:
            title = _trim_chars(str(segs[0].get("text") or ""), 16)
    if not title:
        title = str(handoff.get("project_id") or "深度对话")

    subtitle = str(
        cs.get("subtitle")
        or cs.get("descriptor")
        or cs.get("subhead")
        or theme.get("subtitle")
        or ""
    ).strip()
    if not subtitle:
        speakers = _extract_speakers(handoff, copy_sheet, brand_profile)
        if len(speakers) >= 2:
            subtitle = f"{speakers[0]['name']} × {speakers[1]['name']}"
        elif len(speakers) == 1 and speakers[0].get("title"):
            subtitle = f"{speakers[0]['name']} · {speakers[0]['title']}"

    badge = ""
    badge_candidates = (
        cs.get("badge"),
        cs.get("column_tag"),
        cs.get("series"),
        cs.get("series_name"),
        cover_block.get("badge"),
        cover_block.get("series_name"),
        theme.get("badge"),
        identity.get("column_name"),
        identity.get("channel_name"),
        identity.get("org"),
        bp.get("display_name"),
    )
    for raw_b in badge_candidates:
        if isinstance(raw_b, str) and not _is_placeholder_brand(raw_b):
            badge = raw_b.strip()
            break

    return (
        _trim_chars(title, 24),
        _trim_chars(subtitle, 34) if subtitle else "",
        _trim_chars(badge, 14) if badge else "",
    )


def extract_hook_highlight_term(text: str) -> str:
    """从冷开场金句中抽取 2–5 字核心关键词标青蓝 #2EC9F3，其余保持纯白 #FFFFFF（绝不整句变青）。"""

    cleaned = _clean_phrase(text)
    if len(cleaned) < 4:
        return ""

    for pat in _HOOK_KW_PATTERNS:
        m = pat.search(cleaned)
        if m:
            cand = m.group(0).strip()
            # 去掉误捕获末尾助词（如 孩子不用读大学了 -> 不用读大学）
            while len(cand) > 3 and cand[-1] in frozenset("的了呢吗啊吧呀"):
                cand = cand[:-1]
            vis_units = sum(0.55 if ch.isascii() else 1.0 for ch in cand)
            if 2 <= len(cand) <= 7 and vis_units <= 5.5 and len(cand) < len(cleaned):
                return cand

    # 回退：取句首主语 2–4 字（非贪婪，确保 `男性也是男权文化的` 命中 `男性` 而非 `男性也`）
    subj = re.match(r"^([\u4e00-\u9fffA-Za-z0-9]{2,4}?)(?:也是|就是|不是|才是|已经|正在|真的|其实|的|是|也|都|不)", cleaned)
    if subj:
        cand = subj.group(1)
        if 2 <= len(cand) <= 4 and len(cand) < len(cleaned):
            return cand

    trimmed_tail = cleaned.rstrip("的了呢吗啊吧呀")
    if len(trimmed_tail) >= 4:
        return trimmed_tail[-2:]
    return cleaned[:2]


def ensure_valid_highlights(
    text: str,
    highlights: Sequence[Any] | None = None,
    accent_color: str = "#2EC9F3",
) -> list[dict[str, str]]:
    """校验并自愈重点强调高亮词：若 highlights 为空或旧词均不在当前 text 内，自动重算 2–5 字核心词。"""

    raw_text = str(text or "").strip()
    compact_text = re.sub(r"[\r\n]+", "", raw_text)
    if not compact_text:
        return []

    accent = str(accent_color or "#2EC9F3").strip() or "#2EC9F3"
    valid: list[dict[str, str]] = []
    seen: set[str] = set()

    if isinstance(highlights, Sequence) and not isinstance(highlights, (str, bytes)):
        for item in highlights:
            if isinstance(item, Mapping):
                term = str(item.get("text") or "").strip()
                col = str(item.get("color") or accent).strip() or accent
            else:
                term = str(item or "").strip()
                col = accent
            if not term or term in seen:
                continue
            if (term in raw_text or term in compact_text) and len(term) < len(compact_text):
                valid.append({"text": term, "color": col})
                seen.add(term)

    if valid:
        return valid

    auto_kw = extract_hook_highlight_term(compact_text)
    if auto_kw and (auto_kw in raw_text or auto_kw in compact_text) and len(auto_kw) < len(compact_text):
        return [{"text": auto_kw, "color": accent}]
    return []


def _split_speaker_title_lines(
    title: str,
    org: str | None = None,
    explicit_lines: Sequence[Any] | None = None,
) -> list[str]:
    """将嘉宾头衔拆分为至多 2 行清晰无衬线文案（绝不挤成一长串）。"""

    if isinstance(explicit_lines, Sequence) and not isinstance(explicit_lines, (str, bytes)):
        cleaned_explicit = [_trim_chars(str(item), 26) for item in explicit_lines if str(item or "").strip()]
        if cleaned_explicit:
            return cleaned_explicit[:2]

    parts: list[str] = []
    raw_title = str(title or "").strip()
    if raw_title:
        for seg in _CREDENTIAL_SPLIT_RE.split(raw_title):
            s = seg.strip()
            if s and s not in parts:
                parts.append(s)
    raw_org = str(org or "").strip()
    if raw_org:
        for seg in _CREDENTIAL_SPLIT_RE.split(raw_org):
            s = seg.strip()
            if s and s not in parts:
                parts.append(s)

    if not parts:
        return []
    if len(parts) == 1:
        line = parts[0]
        if len(line) > 22:
            for sep in ("，", ",", "、", " "):
                if sep in line:
                    idx = line.find(sep)
                    if 4 <= idx <= len(line) - 4:
                        return [_trim_chars(line[:idx], 26), _trim_chars(line[idx + 1 :], 26)]
        return [_trim_chars(line, 26)]
    if len(parts) == 2:
        return [_trim_chars(parts[0], 26), _trim_chars(parts[1], 26)]
    # 3 段及以上：第 1 段主头衔独立占行 1，其余拼合为行 2
    line2 = " · ".join(parts[1:])
    return [_trim_chars(parts[0], 26), _trim_chars(line2, 30)]


def _infer_speaker_role_badge(
    raw: Mapping[str, Any],
    *,
    name: str,
    title: str,
    org: str | None,
    speaker_id: str,
    total_speakers: int,
) -> str | None:
    for key in ("role_badge", "badge", "tag"):
        val = str(raw.get(key) or "").strip()
        if val and not _is_placeholder_brand(val):
            return _trim_chars(val, 12)

    combined = " ".join(str(x or "") for x in (raw.get("role"), speaker_id, name, title, org)).lower()
    if any(kw in combined for kw in _HOST_ROLE_KEYWORDS):
        return "访谈主持"
    if any(kw in combined for kw in _GUEST_ROLE_KEYWORDS) or total_speakers >= 2:
        return "特邀嘉宾"
    return None


def _extract_speakers(
    handoff: Mapping[str, Any],
    copy_sheet: Mapping[str, Any] | None,
    brand_profile: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    """按优先级 `copy_sheet > handoff.speakers > brand_profile.identity > segments` 汇总人物名牌信息。"""

    cs = copy_sheet if isinstance(copy_sheet, Mapping) else {}
    bp = brand_profile if isinstance(brand_profile, Mapping) else {}
    identity = bp.get("identity") if isinstance(bp.get("identity"), Mapping) else {}

    raw_items: list[Mapping[str, Any]] = []
    for key in ("speakers", "guests", "lower_thirds"):
        raw_list = cs.get(key)
        if isinstance(raw_list, Sequence) and not isinstance(raw_list, (str, bytes)):
            for item in raw_list:
                if isinstance(item, Mapping):
                    raw_items.append(item)

    for item in handoff.get("speakers") or []:
        if isinstance(item, Mapping):
            raw_items.append(item)

    ordered: list[dict[str, Any]] = []
    seen_keys: set[str] = set()

    def _add_speaker(raw: Mapping[str, Any], *, total_hint: int = 1) -> None:
        name = str(
            raw.get("name")
            or raw.get("display_name")
            or raw.get("speaker_name")
            or raw.get("label")
            or ""
        ).strip()
        if (
            not name
            or name.lower() in ("unknown", "speaker", "speaker_0", "speaker_1")
            or re.match(r"^(?:spk|speaker)[_-]?\d+$", name, re.IGNORECASE)
        ):
            return
        sid = str(raw.get("speaker_id") or raw.get("id") or name).strip()
        dedup_key = name.lower()
        if dedup_key in seen_keys:
            return
        seen_keys.add(dedup_key)
        raw_title = str(raw.get("title") or raw.get("role") or raw.get("credentials") or "").strip()
        raw_org = str(raw.get("org") or raw.get("organization") or "").strip() or None
        raw_en = str(raw.get("en_name") or raw.get("pinyin") or raw.get("english_name") or "").strip() or None
        title_lines = _split_speaker_title_lines(
            raw_title,
            raw_org,
            explicit_lines=raw.get("title_lines") or raw.get("credentials_lines"),
        )
        role_badge = _infer_speaker_role_badge(
            raw,
            name=name,
            title=raw_title,
            org=raw_org,
            speaker_id=sid,
            total_speakers=total_hint,
        )
        ordered.append(
            {
                "speaker_id": sid,
                "name": _trim_chars(name, 16),
                "en_name": raw_en,
                "role_badge": role_badge,
                "role": str(raw.get("role") or "").strip() or None,
                "camera_id": str(raw.get("camera_id") or raw.get("angle") or "").strip() or None,
                "title": title_lines[0] if title_lines else _trim_chars(raw_title, 28),
                "org": title_lines[1] if len(title_lines) >= 2 else (_trim_chars(raw_org, 24) if raw_org else None),
                "title_lines": title_lines,
                "first_appearance_ms": int(raw["first_appearance_ms"])
                if isinstance(raw.get("first_appearance_ms"), int)
                else None,
            }
        )

    total_hint = max(1, len(raw_items))
    for item in raw_items:
        _add_speaker(item, total_hint=total_hint)

    if not ordered:
        host_name = str(
            identity.get("host_name")
            or identity.get("speaker_name")
            or identity.get("creator_name")
            or identity.get("name")
            or ""
        ).strip()
        if host_name:
            _add_speaker(
                {
                    "speaker_id": "host",
                    "name": host_name,
                    "en_name": identity.get("en_name"),
                    "role_badge": identity.get("role_badge"),
                    "title": identity.get("host_title") or identity.get("title") or identity.get("credentials") or "",
                    "org": identity.get("org") or identity.get("organization"),
                },
                total_hint=1,
            )

    # 若仍为空但 segments 带具名 speaker 字段（排除纯匿名 SPEAKER_00）
    if not ordered:
        for seg in handoff.get("segments") or []:
            if not isinstance(seg, Mapping):
                continue
            sp = str(seg.get("speaker_name") or seg.get("speaker") or "").strip()
            if sp and not re.match(r"^(?:spk|speaker)[_-]?\d+$", sp, re.IGNORECASE):
                _add_speaker({"speaker_id": sp, "name": sp, "title": str(seg.get("speaker_title") or "")}, total_hint=1)

    if not ordered:
        # TalkCut 单讲者的匿名 ASR 编号只能确定角色，可先给 Gate 2 一条可改的角色名牌。
        source_speakers = [sp for sp in handoff.get("speakers") or [] if isinstance(sp, Mapping)]
        if len(source_speakers) == 1:
            speaker = source_speakers[0]
            speaker_id = str(speaker.get("speaker_id") or "").strip()
            if speaker_id and speaker.get("role") == "narrator":
                _add_speaker({**speaker, "name": "主讲人"})

    return ordered


def _load_multicam_shots_and_map(
    handoff: Mapping[str, Any],
    multicam_plan: Mapping[str, Any] | None = None,
    shots: Sequence[Mapping[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, str], dict[str, str], bool]:
    """提取多机位真实出镜镜头列表、`speaker_camera_map`、显式 `cam_role_map` 与多机位上下文标志。

    优先级：显式 `multicam_plan` > `handoff["multicam_plan"]` > `handoff["x_multicam"]["multicam_plan_path"]`。
    """

    plan_obj: Mapping[str, Any] | None = None
    is_multicam_context = False
    if isinstance(multicam_plan, Mapping):
        plan_obj = multicam_plan
        is_multicam_context = True
    elif isinstance(handoff.get("multicam_plan"), Mapping):
        plan_obj = handoff["multicam_plan"]
        is_multicam_context = True
    else:
        x_mc = handoff.get("x_multicam") if isinstance(handoff.get("x_multicam"), Mapping) else None
        if x_mc is not None:
            is_multicam_context = True
            mc_path_raw = x_mc.get("multicam_plan_path")
            if isinstance(mc_path_raw, str) and mc_path_raw.strip():
                mc_path = Path(mc_path_raw).expanduser()
                if mc_path.is_file():
                    try:
                        loaded = json.loads(mc_path.read_text(encoding="utf-8"))
                        if isinstance(loaded, Mapping):
                            plan_obj = loaded
                    except (OSError, ValueError):
                        plan_obj = None

    speaker_cam_map: dict[str, str] = {}
    cam_role_map: dict[str, str] = {}
    if isinstance(plan_obj, Mapping):
        if isinstance(plan_obj.get("speaker_camera_map"), Mapping):
            for k, v in plan_obj["speaker_camera_map"].items():
                ks = str(k).strip()
                vs = str(v).strip()
                if ks and vs:
                    speaker_cam_map[ks] = vs
        for role_map_key in ("camera_roles", "angle_roles"):
            rmap = plan_obj.get(role_map_key)
            if isinstance(rmap, Mapping):
                for cid, role in rmap.items():
                    cs = str(cid).strip()
                    rs = str(role or "").strip().lower()
                    if cs and rs:
                        cam_role_map[cs] = rs
        for cams_key in ("cameras", "angles"):
            cams_val = plan_obj.get(cams_key)
            if isinstance(cams_val, Mapping):
                for cid, cinfo in cams_val.items():
                    if isinstance(cinfo, Mapping):
                        cs = str(cinfo.get("camera_id") or cid).strip()
                        rs = str(cinfo.get("angle_role") or cinfo.get("camera_role") or cinfo.get("role") or "").strip().lower()
                        if cs and rs:
                            cam_role_map[cs] = rs
                        sp_bind = str(cinfo.get("speaker_id") or "").strip()
                        if cs and sp_bind and sp_bind not in speaker_cam_map:
                            speaker_cam_map[sp_bind] = cs
            elif isinstance(cams_val, Sequence) and not isinstance(cams_val, (str, bytes)):
                for cinfo in cams_val:
                    if isinstance(cinfo, Mapping):
                        cs = str(cinfo.get("camera_id") or cinfo.get("id") or cinfo.get("angle") or "").strip()
                        rs = str(cinfo.get("angle_role") or cinfo.get("camera_role") or cinfo.get("role") or "").strip().lower()
                        if cs and rs:
                            cam_role_map[cs] = rs
                        sp_bind = str(cinfo.get("speaker_id") or "").strip()
                        if cs and sp_bind and sp_bind not in speaker_cam_map:
                            speaker_cam_map[sp_bind] = cs

    raw_shots: Sequence[Any] = ()
    if isinstance(shots, Sequence) and not isinstance(shots, (str, bytes)) and len(shots) > 0:
        raw_shots = shots
        is_multicam_context = True
    elif isinstance(plan_obj, Mapping) and isinstance(plan_obj.get("shots"), Sequence):
        raw_shots = plan_obj["shots"]
    elif isinstance(handoff.get("shots"), Sequence) and len(handoff["shots"]) > 0:
        raw_shots = handoff["shots"]
        is_multicam_context = True

    parsed: list[dict[str, Any]] = []
    for sh in raw_shots:
        if not isinstance(sh, Mapping):
            continue
        s_raw = sh.get("output_start_ms") if sh.get("output_start_ms") is not None else sh.get("start_ms")
        e_raw = sh.get("output_end_ms") if sh.get("output_end_ms") is not None else sh.get("end_ms")
        if not isinstance(s_raw, int) or not isinstance(e_raw, int) or e_raw <= s_raw:
            continue
        cam_id = str(sh.get("camera_id") or sh.get("angle") or sh.get("camera") or "").strip()
        sp_label = str(sh.get("speaker") or sh.get("speaker_name") or "").strip()
        sp_id = str(sh.get("speaker_id") or "").strip()
        active_sp_id = str(sh.get("active_speaker_id") or sh.get("speaker_id") or "").strip()
        cut_type = str(sh.get("cut_type") or "").strip().lower()
        angle_role = str(sh.get("angle_role") or sh.get("camera_role") or sh.get("role") or "").strip().lower()
        if cam_id and angle_role and cam_id not in cam_role_map:
            cam_role_map[cam_id] = angle_role
        parsed.append(
            {
                "start_ms": int(s_raw),
                "end_ms": int(e_raw),
                "camera_id": cam_id,
                "speaker": sp_label,
                "speaker_id": sp_id,
                "active_speaker_id": active_sp_id,
                "cut_type": cut_type,
                "angle_role": angle_role,
            }
        )

    parsed.sort(key=lambda s: (s["start_ms"], s["end_ms"]))
    return parsed, speaker_cam_map, cam_role_map, is_multicam_context


def _normalize_speaker_id_keys(raw_id: str) -> set[str]:
    s = str(raw_id or "").strip().lower()
    if not s:
        return set()
    keys = {s}
    m = _SPEAKER_ID_NUM_RE.match(s)
    if m:
        num = m.group(1)
        keys.update({num, f"spk_{num}", f"speaker_{num}", f"s{num}"})
    elif s.isdigit():
        keys.update({f"spk_{s}", f"speaker_{s}", f"s{s}"})
    return keys


def _classify_speaker_role(speaker: Mapping[str, Any]) -> str | None:
    """识别说话人的显式角色（host | guest | None），用于与显式 angle_role 对齐。"""

    explicit_role = str(speaker.get("role") or "").strip().lower()
    if explicit_role in ("host", "interviewer", "anchor"):
        return "host"
    if explicit_role in ("guest", "interviewee"):
        return "guest"
    role_text = " ".join(
        str(speaker.get(k) or "") for k in ("role_badge", "role", "title", "org")
    ).lower()
    is_host = any(kw in role_text for kw in _HOST_ROLE_KEYWORDS)
    if is_host:
        return "host"
    is_guest = any(kw in role_text for kw in _GUEST_ROLE_KEYWORDS)
    if is_guest:
        return "guest"
    return None


def _resolve_speaker_camera_id(
    speaker: Mapping[str, Any],
    *,
    speaker_cam_map: Mapping[str, str],
    available_cameras: Sequence[str],
    used_cameras: set[str],
    cam_role_map: Mapping[str, str] | None = None,
) -> str | None:
    """将嘉宾/主持人精准映射至其真实出镜机位 ID（仅凭显式映射或显式 angle_role，绝不靠相机名子串瞎猜）。"""

    explicit_cam = str(speaker.get("camera_id") or "").strip()
    if explicit_cam:
        return explicit_cam

    name_l = str(speaker.get("name") or "").strip().lower()
    sid_keys = _normalize_speaker_id_keys(str(speaker.get("speaker_id") or ""))
    if name_l:
        sid_keys.add(name_l)

    for map_k, cam_id in speaker_cam_map.items():
        if _normalize_speaker_id_keys(map_k) & sid_keys:
            return cam_id

    # 仅消费显式声明的 angle_role（如 multicam_plan.cameras[*].angle_role 或 shots[*].angle_role），
    # 严禁从 camera_id 字符串子串瞎猜归属，也严禁在缺少显式映射时盲配剩余机位。
    sp_role = _classify_speaker_role(speaker)
    if sp_role and isinstance(cam_role_map, Mapping):
        for cam in available_cameras:
            role_val = str(cam_role_map.get(cam) or "").strip().lower()
            if not role_val or "wide" in role_val:
                continue
            if role_val == sp_role and cam not in used_cameras:
                return cam
        for cam in available_cameras:
            role_val = str(cam_role_map.get(cam) or "").strip().lower()
            if role_val == sp_role and "wide" not in role_val:
                return cam

    return None


def _pick_speaker_oncamera_window(
    speaker: Mapping[str, Any],
    *,
    shots: Sequence[Mapping[str, Any]],
    speaker_cam_map: Mapping[str, str],
    used_cameras: set[str],
    min_start_ms: int,
    hold_ms: int,
    duration_ms: int,
    blocked_windows: Sequence[tuple[int, int]],
    cut_margin_ms: int = 250,
    entry_settle_ms: int = 250,
    min_first_shot_ms: int = 2600,
    cam_role_map: Mapping[str, str] | None = None,
) -> tuple[int, int, str | None] | None:
    """在真实出镜机位的单个连续镜头内安排人物名牌（首镜自适应优先，严守单镜不跨切、绝不张冠李戴）。

    策略：
    - 优先匹配该发言人真实出镜且正在发言的单人镜头（避开反打倾听镜头）；
    - 首镜自适应优先：只要正片首个真实出镜镜头扣除起止缓冲（默认 250ms / 250ms）后可用时长 >= 2.6s，
      立即在该首镜弹出名牌（时长自适应取 `min(hold_ms, avail_ms)`），不再为硬凑 5.5s 跳过首秀推迟到 30 秒后。
    """

    if not shots:
        return None

    available_cams: list[str] = []
    for sh in shots:
        cid = str(sh.get("camera_id") or "").strip()
        if cid and cid not in available_cams:
            available_cams.append(cid)

    target_cam = _resolve_speaker_camera_id(
        speaker,
        speaker_cam_map=speaker_cam_map,
        available_cameras=available_cams,
        used_cameras=used_cameras,
        cam_role_map=cam_role_map,
    )
    sp_name_l = str(speaker.get("name") or "").strip().lower()
    sp_id_keys = _normalize_speaker_id_keys(str(speaker.get("speaker_id") or ""))
    sp_role = _classify_speaker_role(speaker)

    def _shot_matches(sh: Mapping[str, Any]) -> bool:
        cid = str(sh.get("camera_id") or "").strip()
        cut_t = str(sh.get("cut_type") or "").lower()
        sh_role = str(sh.get("angle_role") or "").strip().lower()
        if "wide" in cut_t or "wide" in sh_role:
            return False
        if target_cam:
            return cid == target_cam
        # 无显式 speaker_camera_map 时，仅接受镜头本身显式标注的 speaker_id / speaker 姓名 / angle_role
        sh_sp = str(sh.get("speaker") or "").strip().lower()
        sh_sid = _normalize_speaker_id_keys(str(sh.get("speaker_id") or ""))
        if sp_name_l and sh_sp == sp_name_l:
            return True
        if sp_id_keys and (sh_sid & sp_id_keys):
            return True
        if sp_role and sh_role == sp_role:
            return True
        return False

    def _is_own_speaking_shot(sh: Mapping[str, Any]) -> bool:
        cut_type = str(sh.get("cut_type") or "").lower()
        if "reaction" in cut_type or "wide" in cut_type:
            return False
        active_sp = str(sh.get("active_speaker_id") or "").strip()
        if active_sp and sp_id_keys:
            active_keys = _normalize_speaker_id_keys(active_sp)
            if not (active_keys & sp_id_keys):
                return False
        sh_sp = str(sh.get("speaker") or "").strip().lower()
        if sh_sp and sp_name_l and sh_sp != sp_name_l and not (
            _normalize_speaker_id_keys(sh_sp) & sp_id_keys
        ):
            return False
        return True

    def _merge_spans(filtered_shots: Sequence[Mapping[str, Any]]) -> list[tuple[int, int]]:
        spans: list[tuple[int, int]] = []
        for sh in filtered_shots:
            s_ms = int(sh["start_ms"])
            e_ms = min(duration_ms, int(sh["end_ms"]))
            if e_ms <= s_ms:
                continue
            if spans and s_ms <= spans[-1][1] + 40:
                spans[-1] = (spans[-1][0], max(spans[-1][1], e_ms))
            else:
                spans.append((s_ms, e_ms))
        return spans

    matching_shots = [sh for sh in shots if _shot_matches(sh)]
    if not matching_shots:
        return None

    own_shots = [sh for sh in matching_shots if _is_own_speaking_shot(sh)]
    candidate_span_lists: list[list[tuple[int, int]]] = []
    if own_shots:
        candidate_span_lists.append(_merge_spans(own_shots))
    all_spans = _merge_spans(matching_shots)
    if not own_shots or len(all_spans) != len(candidate_span_lists[0]):
        candidate_span_lists.append(all_spans)

    eff_min_first = max(1500, int(min_first_shot_ms))

    for merged_spans in candidate_span_lists:
        short_fallback: list[tuple[int, int]] = []
        for sp_s, sp_e in merged_spans:
            safe_end = min(duration_ms - cut_margin_ms, sp_e - cut_margin_ms)
            safe_start = max(min_start_ms, sp_s + entry_settle_ms)
            if safe_end - safe_start < 1500:
                continue

            # 在该镜头内避开已占用窗口（标题卡/其他名牌/空镜）
            cand_start = safe_start
            for bs, be in sorted(blocked_windows):
                avail_probe = max(0, safe_end - cand_start)
                if cand_start < be + 300 and cand_start + min(hold_ms, avail_probe) > bs - 250:
                    cand_start = max(cand_start, be + 350)
            avail_ms = safe_end - cand_start
            if avail_ms < 1500:
                continue

            # 首镜自适应优先：首个可用时长 >= 2.6s 的正片真实出镜镜头立即弹出，时长自适应取 min(hold_ms, avail_ms)
            if avail_ms >= eff_min_first:
                cand_end = cand_start + min(hold_ms, avail_ms)
                if not _overlaps_any(cand_start, cand_end, blocked_windows, pad_ms=200):
                    return cand_start, cand_end, target_cam
            else:
                cand_end = safe_end
                if not _overlaps_any(cand_start, cand_end, blocked_windows, pad_ms=180):
                    short_fallback.append((cand_start, cand_end))

        if short_fallback:
            best = max(short_fallback, key=lambda pair: (pair[1] - pair[0], -pair[0]))
            return best[0], best[1], target_cam

    return None


def _find_speaker_first_ms(
    speaker: Mapping[str, Any],
    segments: Sequence[Mapping[str, Any]],
    *,
    body_start_ms: int,
    fallback_ms: int,
) -> int:
    if isinstance(speaker.get("first_appearance_ms"), int) and speaker["first_appearance_ms"] >= 0:
        return int(speaker["first_appearance_ms"])

    sid = str(speaker.get("speaker_id") or "").strip().lower()
    sname = str(speaker.get("name") or "").strip().lower()
    targets = {t for t in (sid, sname) if t}

    body_hit: int | None = None
    any_hit: int | None = None
    for seg in segments:
        s_start = int(seg.get("start_ms") or 0)
        seg_sp = str(seg.get("speaker") or seg.get("speaker_id") or "").strip().lower()
        seg_name = str(seg.get("speaker_name") or "").strip().lower()
        if targets and ({seg_sp, seg_name} & targets):
            if any_hit is None:
                any_hit = s_start
            if s_start >= body_start_ms:
                body_hit = s_start
                break

    if body_hit is not None:
        return body_hit
    if any_hit is not None and any_hit >= body_start_ms:
        return any_hit
    return fallback_ms


def _extract_broll_busy_windows(broll_plan: Mapping[str, Any] | None) -> list[tuple[int, int]]:
    if not isinstance(broll_plan, Mapping):
        return []
    out: list[tuple[int, int]] = []
    for slot in broll_plan.get("slots") or []:
        if not isinstance(slot, Mapping):
            continue
        if slot.get("enabled") is False:
            continue
        s = slot.get("start_ms")
        e = slot.get("end_ms")
        if isinstance(s, int) and isinstance(e, int) and e > s:
            out.append((s, e))
    return out


def _overlaps_any(start_ms: int, end_ms: int, windows: Sequence[tuple[int, int]], *, pad_ms: int = 0) -> bool:
    for ws, we in windows:
        if start_ms < (we + pad_ms) and end_ms > (ws - pad_ms):
            return True
    return False


def _score_phrase(text: str, *, ideal_min: int, ideal_max: int) -> float:
    cleaned = _clean_phrase(text)
    if not cleaned or _FILLER_ONLY_RE.match(cleaned):
        return -10.0
    if _LOW_VALUE_TRANSITION_RE.match(cleaned):
        stripped = _strip_leading_fillers(cleaned)
        if not stripped or len(stripped) < 3:
            return -10.0
    n = len(cleaned)
    if n < 2:
        return -10.0
    score = 0.0
    if ideal_min <= n <= ideal_max:
        score += 4.0
    elif n <= ideal_max + 4:
        score += 2.0
    else:
        score += 0.5
    if _STRONG_SIGNAL_RE.search(cleaned):
        score += 3.5
    if any(ch in text for ch in ("！", "!", "？", "?", "“", "”", "「", "」")):
        score += 1.5
    if _has_dangling_tail(cleaned):
        score -= 5.0
    return score


def _extract_lead_in_text(
    target_text: str,
    target_start_ms: int,
    segments: Sequence[Mapping[str, Any]],
    *,
    explicit_lead: str | None = None,
    current_seg_text: str | None = None,
) -> str | None:
    """为 `gold-seal-slam` 提取上方 6–12 字银白衬线引导半句（优先显式配置，次选当前句前半句或前一小句，绝不杜撰原话）。"""

    if isinstance(explicit_lead, str) and explicit_lead.strip():
        return _trim_chars(explicit_lead.strip(), 16)

    clean_target = _clean_phrase(target_text)
    if not clean_target:
        return None

    def _clean_lead_candidate(raw: str) -> str | None:
        s = _strip_leading_fillers(raw)
        s = _clean_phrase(s)
        if not s or s == clean_target or clean_target in s or s in clean_target:
            return None
        if 6 <= len(s) <= 12 and not _has_dangling_tail(s):
            return s
        # 若略长，尝试在子句中提取 6–12 字干净半句
        phrase = _extract_clean_punch_phrase(s, min_chars=6, max_chars=12, allow_verbatim=True)
        if phrase and phrase != clean_target and clean_target not in phrase and 6 <= len(phrase) <= 12:
            return phrase
        return None

    # 1. 优先从同一 segment 的前半句抽取（例如「23年初我的第一个判断，孩子不用读大学了」）
    seg_text = str(current_seg_text or "").strip()
    if not seg_text:
        for seg in segments:
            ss = int(seg.get("start_ms") or 0)
            se = int(seg.get("end_ms") or 0)
            if ss - 400 <= target_start_ms <= se + 400:
                seg_text = str(seg.get("text") or "").strip()
                break
    if seg_text and clean_target in seg_text:
        prefix = seg_text.split(clean_target, 1)[0].strip()
        cand = _clean_lead_candidate(prefix)
        if cand:
            return cand

    # 2. 次选紧邻前一小句（间距 <= 8s），提取 6–12 字银白引导句
    prev_seg: Mapping[str, Any] | None = None
    for seg in segments:
        se = int(seg.get("end_ms") or 0)
        ss = int(seg.get("start_ms") or 0)
        if se <= target_start_ms + 300 and ss < target_start_ms and (target_start_ms - se) <= 8000:
            if prev_seg is None or se > int(prev_seg.get("end_ms") or 0):
                prev_seg = seg
    if prev_seg is not None:
        cand = _clean_lead_candidate(str(prev_seg.get("text") or ""))
        if cand:
            return cand
    return None


def _calc_burst_font_size(
    text: str,
    *,
    is_portrait: bool,
    preset: Mapping[str, Any],
    typography: Mapping[str, Any] | None = None,
) -> int:
    """按声明式 `liuqin-hook-burst` 模板与 1.6× 常规字幕比例计算实渲大花字字号（9:16 136–152px / 16:9 104–118px）。"""

    typo = typography if isinstance(typography, Mapping) else {}
    raw_range = preset.get("font_size_9_16_range" if is_portrait else "font_size_16_9_range")
    if isinstance(raw_range, Sequence) and not isinstance(raw_range, (str, bytes)) and len(raw_range) >= 2:
        lo_fs, hi_fs = int(raw_range[0]), int(raw_range[1])
    else:
        lo_fs, hi_fs = (136, 152) if is_portrait else (104, 118)

    default_fs = int(preset.get("font_size_9_16" if is_portrait else "font_size_16_9") or (144 if is_portrait else 112))
    sub_key = "subtitle_size_9_16" if is_portrait else "subtitle_size_16_9"
    sub_fs = typo.get(sub_key)
    ratio = float(preset.get("font_scale_ratio") or 1.6)
    if isinstance(sub_fs, (int, float)) and not isinstance(sub_fs, bool) and float(sub_fs) > 0:
        scaled = int(round(float(sub_fs) * ratio))
        # 以 1.6× 常规字幕与模板默认字号共同锚定，锁死在目标区间内
        base_fs = max(lo_fs, min(hi_fs, max(scaled, default_fs)))
    else:
        base_fs = max(lo_fs, min(hi_fs, default_fs))

    n = len(_clean_phrase(text))
    if n <= 5:
        return min(hi_fs, max(base_fs, hi_fs - 4))
    if n <= 10:
        return max(lo_fs, min(hi_fs, default_fs))
    return max(lo_fs, min(hi_fs, lo_fs + 4))


def _pick_opening_pop_candidates(
    handoff: Mapping[str, Any],
    copy_sheet: Mapping[str, Any] | None,
    *,
    body_start_ms: int,
    max_count: int,
    max_chars: int = 14,
) -> list[dict[str, Any]]:
    """在冷开场 [0, body_start_ms] 内挑选 1–2 个高能短金句（≤14 字，严禁口语废话与虚词断尾）。"""

    if body_start_ms < 2200 or max_count <= 0:
        return []

    cs = copy_sheet if isinstance(copy_sheet, Mapping) else {}
    picked: list[dict[str, Any]] = []

    # 1. 优先从 copy_sheet 显式指定的开场钩子金句提取
    for key in ("opening_hooks", "hook_phrases", "hook_quotes", "cold_open_quotes"):
        raw = cs.get(key)
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
            for idx, item in enumerate(raw):
                if len(picked) >= max_count:
                    break
                lead_in: str | None = None
                explicit_hl: Any = None
                explicit_preset: str | None = None
                if isinstance(item, Mapping):
                    raw_t = str(item.get("text") or item.get("title") or "")
                    s_ms = item.get("start_ms")
                    e_ms = item.get("end_ms")
                    lead_in = str(item.get("lead_in_text") or item.get("lead_text") or "").strip() or None
                    explicit_hl = item.get("highlights")
                    explicit_preset = str(item.get("preset") or item.get("emphasis_preset") or "").strip() or None
                else:
                    raw_t = str(item)
                    s_ms = None
                    e_ms = None
                txt = _extract_clean_punch_phrase(raw_t, min_chars=2, max_chars=max_chars, allow_verbatim=True)
                if not txt:
                    continue
                if not isinstance(s_ms, int):
                    slot_span = max(2000, body_start_ms // max(1, max_count))
                    s_ms = min(body_start_ms - 1800, 600 + idx * slot_span)
                s_ms = max(300, int(s_ms))
                opening_ceiling = max(0, body_start_ms - 150) if body_start_ms > 0 else (s_ms + 2200)
                raw_e = int(e_ms) if isinstance(e_ms, int) and e_ms > s_ms else (s_ms + 2200)
                e_ms = min(raw_e, opening_ceiling)
                if e_ms >= s_ms + 500 and s_ms < opening_ceiling:
                    picked.append(
                        {
                            "text": txt,
                            "start_ms": s_ms,
                            "end_ms": e_ms,
                            "score": 10.0,
                            "lead_in_text": lead_in,
                            "highlights": explicit_hl,
                            "preset": explicit_preset,
                            "source_text": raw_t,
                        }
                    )

    # 2. 次选 handoff.quotes 落在冷开场区间内的条目
    if len(picked) < max_count:
        for q in handoff.get("quotes") or []:
            if not isinstance(q, Mapping):
                continue
            qs = q.get("start_ms")
            if not isinstance(qs, int) or qs < 0 or qs >= body_start_ms - 600:
                continue
            raw_t = str(q.get("short_text") or q.get("text") or q.get("quote") or "")
            txt = _extract_clean_punch_phrase(raw_t, min_chars=2, max_chars=max_chars, allow_verbatim=True)
            if not txt:
                continue
            qe = int(q.get("end_ms") or (qs + 2200))
            qe = min(body_start_ms - 150, max(qs + 1000, min(qe, qs + 2600)))
            if qe > qs + 400:
                picked.append(
                    {
                        "text": txt,
                        "start_ms": qs,
                        "end_ms": qe,
                        "score": 8.0,
                        "lead_in_text": str(q.get("lead_in_text") or q.get("lead_text") or "").strip() or None,
                        "highlights": q.get("highlights"),
                        "preset": str(q.get("preset") or q.get("emphasis_preset") or "").strip() or None,
                        "source_text": str(q.get("text") or raw_t),
                    }
                )

    # 3. 回退从冷开场 segments 中抽取高能完整短语（优先 6–10 字，去开头口语废话、禁虚词结尾）
    if len(picked) < max_count:
        seg_cands: list[dict[str, Any]] = []
        seg_max = min(max_chars, 12)
        for seg in handoff.get("segments") or []:
            if not isinstance(seg, Mapping):
                continue
            ss = int(seg.get("start_ms") or 0)
            se = int(seg.get("end_ms") or 0)
            if se <= ss or ss >= body_start_ms - 800:
                continue
            raw_text = str(seg.get("text") or "")
            phrase = _extract_clean_punch_phrase(raw_text, min_chars=4, max_chars=seg_max, allow_verbatim=False)
            if not phrase or len(phrase) < 4:
                continue
            sc = _score_phrase(phrase, ideal_min=6, ideal_max=10)
            if sc <= 0:
                continue
            start_cand = max(350, ss)
            end_cand = min(body_start_ms - 150, min(se, start_cand + 2200))
            if end_cand - start_cand < 1400:
                end_cand = min(body_start_ms - 150, start_cand + 1800)
            if end_cand > start_cand + 500:
                seg_cands.append(
                    {
                        "text": phrase,
                        "start_ms": start_cand,
                        "end_ms": end_cand,
                        "score": sc,
                        "lead_in_text": None,
                        "highlights": None,
                        "preset": None,
                        "source_text": raw_text,
                    }
                )

        seg_cands.sort(key=lambda c: (-c["score"], c["start_ms"]))
        picked.extend(seg_cands)

    # 去重 + 最小间隔 ≥ 2400ms 筛选
    picked.sort(key=lambda c: (-c["score"], c["start_ms"]))
    chosen: list[dict[str, Any]] = []
    seen_txt: set[str] = set()
    for cand in picked:
        if len(chosen) >= max_count:
            break
        if cand["text"] in seen_txt:
            continue
        if any(abs(cand["start_ms"] - ex["start_ms"]) < 2400 for ex in chosen):
            continue
        if any(cand["start_ms"] < ex["end_ms"] + 400 and cand["end_ms"] > ex["start_ms"] - 400 for ex in chosen):
            continue
        chosen.append(cand)
        seen_txt.add(cand["text"])

    chosen.sort(key=lambda c: c["start_ms"])
    return chosen


def _calc_slam_font_size(text: str, *, is_portrait: bool) -> int:
    """按字符数精准计算 S3 金框盖章字号，确保严格单行居中、零孤字折行。"""

    n = len(str(text or "").strip())
    if is_portrait:
        if n <= 4:
            return 92
        if n <= 6:
            return 84
        if n <= 8:
            return 70
        return 60
    if n <= 4:
        return 88
    if n <= 6:
        return 80
    if n <= 8:
        return 68
    return 58


def _pick_body_slam_candidates(
    handoff: Mapping[str, Any],
    copy_sheet: Mapping[str, Any] | None,
    *,
    body_start_ms: int,
    duration_ms: int,
    busy_windows: Sequence[tuple[int, int]],
    min_gap_ms: int,
    max_count: int,
    hold_ms: int = 2400,
) -> list[dict[str, Any]]:
    """在正文段按不同正文章节分布挑选 2–3 处「咚一下」重击盖章（停留 2.4s，间距 ≥ min_gap_ms，避开空镜与名牌）。"""

    if max_count <= 0 or duration_ms <= body_start_ms + 3000:
        return []

    cs = copy_sheet if isinstance(copy_sheet, Mapping) else {}
    raw_cs_chapters = cs.get("chapters") if isinstance(cs.get("chapters"), Sequence) else ()
    raw_hf_chapters = handoff.get("chapters") if isinstance(handoff.get("chapters"), Sequence) else ()
    chapters = [c for c in (raw_cs_chapters or raw_hf_chapters) if isinstance(c, Mapping)]
    segments = [s for s in (handoff.get("segments") or []) if isinstance(s, Mapping)]
    body_chapters = [c for c in chapters if int(c.get("start_ms") or 0) >= body_start_ms]
    if not body_chapters:
        body_chapters = [{"start_ms": body_start_ms, "end_ms": duration_ms, "title": ""}]

    chapter_spans: list[tuple[int, int]] = []
    for ch in body_chapters:
        cs_ms = max(body_start_ms, int(ch.get("start_ms") or body_start_ms))
        ce_ms = int(ch.get("end_ms") or duration_ms)
        if ce_ms <= cs_ms:
            ce_ms = duration_ms
        chapter_spans.append((cs_ms, ce_ms))

    def _chapter_idx_for(t_ms: int) -> int:
        for idx, (cs_ms, ce_ms) in enumerate(chapter_spans):
            if cs_ms <= t_ms < ce_ms:
                return idx
        return max(0, len(chapter_spans) - 1)

    eff_hold = max(1200, int(hold_ms))
    pool: list[dict[str, Any]] = []

    def _push(
        text: str,
        start_ms: int,
        score: float,
        subtext: str | None = None,
        *,
        lead_text: str | None = None,
        source_text: str | None = None,
        allow_verbatim: bool = False,
    ) -> None:
        cleaned = _extract_clean_punch_phrase(
            text,
            min_chars=3,
            max_chars=8,
            allow_verbatim=allow_verbatim,
        )
        if len(cleaned) < 2:
            return
        s = max(body_start_ms + 1200, int(start_ms))
        e = min(duration_ms - 800, s + eff_hold)
        if e - s < 900:
            return
        if _overlaps_any(s, e, busy_windows, pad_ms=600):
            return
        resolved_lead = _extract_lead_in_text(
            cleaned,
            s,
            segments,
            explicit_lead=lead_text,
            current_seg_text=source_text,
        )
        pool.append(
            {
                "text": cleaned,
                "lead_in_text": resolved_lead,
                "lead_text": resolved_lead,
                "subtext": _trim_chars(subtext, 18) if subtext else None,
                "start_ms": s,
                "end_ms": e,
                "score": score,
                "chapter_idx": _chapter_idx_for(s),
            }
        )

    # 1. 优先消费 copy_sheet 显式金句/要点（支持 slam_quotes / keypoints / key_points / punchlines / hook_phrases）
    for key in ("slam_quotes", "keypoints", "key_points", "punchlines", "hook_phrases"):
        raw = cs.get(key)
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
            for idx, item in enumerate(raw):
                span = max(min_gap_ms, (duration_ms - body_start_ms) // max(1, max_count + 1))
                default_ms = body_start_ms + 8000 + idx * span
                if isinstance(item, Mapping):
                    s_ms = item.get("start_ms")
                    if not isinstance(s_ms, int):
                        s_ms = default_ms
                    _push(
                        str(item.get("text") or item.get("title") or ""),
                        int(s_ms),
                        12.0,
                        str(item.get("subtext") or "") or None,
                        lead_text=str(item.get("lead_in_text") or item.get("lead_text") or "") or None,
                        allow_verbatim=True,
                    )
                elif isinstance(item, str) and item.strip():
                    _push(item, default_ms, 12.0, allow_verbatim=True)

    # 2. 消费 handoff.quotes 正文金句
    for q in handoff.get("quotes") or []:
        if not isinstance(q, Mapping):
            continue
        qs = q.get("start_ms")
        if isinstance(qs, int) and qs >= body_start_ms + 1000:
            short_t = str(q.get("short_text") or "").strip()
            raw_t = short_t or str(q.get("text") or q.get("quote") or "")
            _push(
                raw_t,
                qs,
                10.0,
                lead_text=str(q.get("lead_in_text") or q.get("lead_text") or "") or None,
                source_text=str(q.get("text") or "") or None,
                allow_verbatim=bool(short_t),
            )

    # 3. 消费正文章节 short_title 与各章口播语块（确保每章均有代表候选）
    for ch, (ch_s, ch_e) in zip(body_chapters, chapter_spans):
        short_label = str(ch.get("short_title") or ch.get("label") or "").strip()
        if (
            short_label
            and not re.fullmatch(r"第\d+节", short_label)
            and not any(kw in short_label.lower() for kw in _OPENING_TITLE_KEYWORDS)
        ):
            # 依次探测章节内多个无冲突空窗落点（避免被名牌/空镜恰好挡住整章）
            for frac in (0.35, 0.60, 0.78, 0.22):
                cand_ms = ch_s + max(1800, int((ch_e - ch_s) * frac))
                if not _overlaps_any(cand_ms, cand_ms + eff_hold, busy_windows, pad_ms=600):
                    _push(short_label, cand_ms, 8.5, allow_verbatim=True)
                    break

        ch_segs = [s for s in segments if ch_s <= int(s.get("start_ms") or 0) < ch_e]
        for seg in ch_segs:
            raw_text = str(seg.get("text") or "")
            phrase = _extract_clean_punch_phrase(raw_text, min_chars=4, max_chars=8, allow_verbatim=False)
            if not phrase:
                continue
            sc = _score_phrase(phrase, ideal_min=4, ideal_max=8)
            if sc > 0:
                _push(
                    phrase,
                    int(seg.get("start_ms") or ch_s),
                    sc + 1.0,
                    source_text=raw_text,
                    allow_verbatim=False,
                )

    if not pool:
        return []

    # 4. 章节分层组合搜索：优先把 max_count 处盖章均匀分布在不同正文章节，严格满足 min_gap_ms
    by_chapter: dict[int, list[dict[str, Any]]] = {}
    for cand in sorted(pool, key=lambda c: (-c["score"], c["start_ms"])):
        cidx = int(cand["chapter_idx"])
        bucket = by_chapter.setdefault(cidx, [])
        # 同章保留高分且时间点错开的至多 6 个候选，便于跨章凑足 min_gap_ms
        if len(bucket) < 6 and all(
            c["text"] != cand["text"] or abs(c["start_ms"] - cand["start_ms"]) >= 8000 for c in bucket
        ):
            bucket.append(cand)

    chapter_keys = sorted(by_chapter.keys())
    best_combo: list[dict[str, Any]] = []
    best_metric: tuple[int, float] = (0, -1e9)

    if len(chapter_keys) >= 2 and max_count >= 2:
        def _dfs(pos: int, cur: list[dict[str, Any]], used_txt: set[str], score_sum: float) -> None:
            nonlocal best_combo, best_metric
            metric = (len(cur), score_sum)
            if metric > best_metric:
                best_metric = metric
                best_combo = list(cur)
            if pos >= len(chapter_keys) or len(cur) >= max_count:
                return
            # 上界剪枝：剩余章节全选也无法超越已有最优个数且非同数更优
            rem_ch = len(chapter_keys) - pos
            if len(cur) + rem_ch < best_metric[0]:
                return
            # 分支 1：从当前章节挑一个与已选无文本重复且满足 min_gap_ms 的候选
            for cand in by_chapter[chapter_keys[pos]]:
                if cand["text"] in used_txt:
                    continue
                if any(abs(cand["start_ms"] - ex["start_ms"]) < min_gap_ms for ex in cur):
                    continue
                cur.append(cand)
                used_txt.add(cand["text"])
                _dfs(pos + 1, cur, used_txt, score_sum + float(cand["score"]))
                used_txt.remove(cand["text"])
                cur.pop()
            # 分支 2：跳过当前章节（允许后一章高分项满足间距）
            _dfs(pos + 1, cur, used_txt, score_sum)

        _dfs(0, [], set(), 0.0)

    chosen: list[dict[str, Any]] = list(best_combo)
    seen_txt: set[str] = {c["text"] for c in chosen}

    # 5. 若章节分层未填满 max_count，再从全池贪心补齐（仍严格守 min_gap_ms）
    if len(chosen) < max_count:
        for cand in sorted(pool, key=lambda c: (-c["score"], c["start_ms"])):
            if len(chosen) >= max_count:
                break
            if cand["text"] in seen_txt:
                continue
            if any(abs(cand["start_ms"] - ex["start_ms"]) < min_gap_ms for ex in chosen):
                continue
            chosen.append(cand)
            seen_txt.add(cand["text"])

    chosen.sort(key=lambda c: c["start_ms"])
    return chosen


def compute_auto_plan_fingerprint(
    *,
    style_id: str | None,
    aspect: str,
    canvas: Mapping[str, Any],
    body_start_ms: int,
    ov_cfg: Mapping[str, Any],
    preview_window: float | None = None,
    copy_hash: str | None = None,
    copy_sheet: Mapping[str, Any] | None = None,
    brand_profile: Mapping[str, Any] | None = None,
    broll_busy_windows: Sequence[tuple[int, int]] = (),
    handoff: Mapping[str, Any] | None = None,
) -> str:
    """计算自动编排 overlay_spec 的确定性指纹（仅含视觉/文案/画幅/预演因子，不含音频，确保仅换 BGM 零失效）。"""

    bp = brand_profile if isinstance(brand_profile, Mapping) else {}
    hf = handoff if isinstance(handoff, Mapping) else {}
    payload = {
        "source": AUTO_PLAN_SOURCE,
        "style_id": str(style_id or ""),
        "aspect": str(aspect),
        "canvas": {
            "width": int(canvas.get("width", 0)),
            "height": int(canvas.get("height", 0)),
            "fps": round(float(canvas.get("fps", 30.0)), 4),
            "duration_ms": int(canvas.get("duration_ms", 0)),
        },
        "body_start_ms": int(body_start_ms),
        "preview_window": round(float(preview_window), 4) if preview_window is not None else None,
        "copy_hash": str(copy_hash) if copy_hash is not None else None,
        "copy_sheet": copy_sheet if (copy_hash is None and isinstance(copy_sheet, Mapping)) else None,
        "overlay_rules": ov_cfg.get("rules"),
        "emphasis_presets": ov_cfg.get("emphasis_presets"),
        "opening_hook_presets": ov_cfg.get("opening_hook_presets"),
        "opening_captions_enabled": ov_cfg.get("opening_captions_enabled"),
        "forbidden_overlay_types": ov_cfg.get("forbidden_raw"),
        "auto_overlay_enabled": bool(ov_cfg.get("auto_overlay_enabled", True)),
        "typography": ov_cfg.get("typography"),
        "pacing": ov_cfg.get("pacing"),
        "brand_visual": {
            "display_name": bp.get("display_name"),
            "identity": bp.get("identity"),
            "palette": bp.get("palette"),
        },
        "broll_busy_windows": [[int(s), int(e)] for s, e in broll_busy_windows],
        "handoff_digest": {
            "theme": hf.get("theme"),
            "speakers": hf.get("speakers"),
            "chapters": hf.get("chapters"),
            "quotes": hf.get("quotes"),
            "segments": [
                {
                    "start_ms": int(s.get("start_ms") or 0),
                    "end_ms": int(s.get("end_ms") or 0),
                    "speaker": s.get("speaker") or s.get("speaker_id"),
                    "text": str(s.get("text") or ""),
                }
                for s in (hf.get("segments") or [])
                if isinstance(s, Mapping)
            ],
        },
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _make_frosted_region(
    *,
    region_id: str,
    event_id: str,
    kind: str,
    x: int,
    y: int,
    w: int,
    h: int,
    radius: int,
    blur_sigma: float,
    tint_hex: str,
    tint_alpha: float,
    start_ms: int,
    end_ms: int,
    fade_in_ms: int,
    fade_out_ms: int,
    canvas_w: int,
    canvas_h: int,
) -> dict[str, Any]:
    """构造偶数像素对齐、画布边界钳制的标准 frosted_regions 条目。"""

    rx = _clamp_int(_even(x), 0, max(0, canvas_w - 4))
    ry = _clamp_int(_even(y), 0, max(0, canvas_h - 4))
    rw = _clamp_int(_even(w), 4, canvas_w - rx)
    rh = _clamp_int(_even(h), 4, canvas_h - ry)
    return {
        "id": region_id,
        "event_id": event_id,
        "kind": kind,
        "x": rx,
        "y": ry,
        "w": rw,
        "h": rh,
        "radius": max(0, int(radius)),
        "blur_sigma": round(max(1.0, float(blur_sigma)), 2),
        "tint_hex": tint_hex,
        "tint_alpha": round(max(0.0, min(1.0, float(tint_alpha))), 4),
        "start_ms": max(0, int(start_ms)),
        "end_ms": max(int(start_ms) + 1, int(end_ms)),
        "fade_in_ms": max(0, int(fade_in_ms)),
        "fade_out_ms": max(0, int(fade_out_ms)),
    }


def auto_plan_overlay_spec(
    handoff: Mapping[str, Any],
    *,
    effective_plan: Mapping[str, Any] | None = None,
    aspect: str | None = None,
    copy_sheet: Mapping[str, Any] | None = None,
    brand_profile: Mapping[str, Any] | None = None,
    broll_plan: Mapping[str, Any] | None = None,
    multicam_plan: Mapping[str, Any] | None = None,
    shots: Sequence[Mapping[str, Any]] | None = None,
    body_start_ms: int | None = None,
    backend_preferred: str = "auto",
    codec: str = "prores_4444",
    canvas_override: Mapping[str, Any] | None = None,
    style_id: str | None = None,
    preview_window: float | None = None,
    copy_hash: str | None = None,
    plan_fingerprint: str | None = None,
) -> dict[str, Any]:
    """根据 handoff + 模板配置自动生成合法 `talkcut.overlay_spec/v1` 与精确 `frosted_regions`（含来源与指纹）。"""

    if not isinstance(handoff, Mapping):
        raise ValueError("handoff 必须为对象 (dict/Mapping)")

    canvas = _resolve_canvas(handoff, aspect, canvas_override)
    cw, ch = int(canvas["width"]), int(canvas["height"])
    dur_ms = int(canvas["duration_ms"])
    is_portrait = ch >= cw
    aspect_label = "9:16" if is_portrait else "16:9"

    ov_cfg = _extract_overlay_config(effective_plan)
    rules = ov_cfg["rules"]
    emphasis_presets: dict[str, dict[str, Any]] = ov_cfg["emphasis_presets"]
    opening_hook_presets: list[str] | None = ov_cfg["opening_hook_presets"]
    forbidden_norm: set[str] = ov_cfg["forbidden_norm"]
    typography = ov_cfg["typography"]
    pacing = ov_cfg["pacing"]

    resolved_body_start = _resolve_body_start_ms(
        handoff,
        dur_ms,
        explicit_body_start_ms=body_start_ms,
        effective_plan=effective_plan,
        pacing=pacing,
    )

    resolved_style_id = str(
        style_id
        or (effective_plan.get("pack_id") if isinstance(effective_plan, Mapping) else "")
        or ""
    ).strip()
    broll_busy_windows = _extract_broll_busy_windows(broll_plan)
    resolved_fp = (
        str(plan_fingerprint).strip()
        if isinstance(plan_fingerprint, str) and plan_fingerprint.strip()
        else compute_auto_plan_fingerprint(
            style_id=resolved_style_id,
            aspect=aspect_label,
            canvas=canvas,
            body_start_ms=resolved_body_start,
            ov_cfg=ov_cfg,
            preview_window=preview_window,
            copy_hash=copy_hash,
            copy_sheet=copy_sheet,
            brand_profile=brand_profile,
            broll_busy_windows=broll_busy_windows,
            handoff=handoff,
        )
    )

    bp = brand_profile if isinstance(brand_profile, Mapping) else {}
    palette = bp.get("palette") if isinstance(bp.get("palette"), Mapping) else {}
    primary_hex = str(typography.get("keyword_highlight_color") or palette.get("primary") or "#F5C451")
    accent_hex = str(typography.get("secondary_accent_color") or palette.get("accent") or "#24CDFB")

    title_font = str(typography.get("font_family_title") or "Songti SC")
    sub_font = str(typography.get("font_family_subtitle") or "PingFang SC")
    font_chain = [sub_font, title_font, "Hiragino Sans GB", "Noto Sans SC", "sans-serif"]
    # 去重保序
    dedup_fonts: list[str] = []
    for f in font_chain:
        if f and f not in dedup_fonts:
            dedup_fonts.append(f)

    scale_x = cw / (1080.0 if is_portrait else 1920.0)
    scale_y = ch / (1920.0 if is_portrait else 1080.0)
    scale_min = min(scale_x, scale_y)

    if is_portrait:
        if cw == 1080 and ch == 1920:
            safe_zone = {"top_px": 168, "bottom_px": 290, "left_px": 64, "right_px": 160}
        else:
            safe_zone = {
                "top_px": _even(168 * scale_y),
                "bottom_px": _even(290 * scale_y),
                "left_px": max(_even(64 * scale_x), _even(cw * 0.05)),
                "right_px": max(_even(160 * scale_x), cw - _even(cw * 0.85)),
            }
    else:
        if cw == 1920 and ch == 1080:
            safe_zone = {"top_px": 32, "bottom_px": 92, "left_px": 96, "right_px": 96}
        else:
            safe_zone = {
                "top_px": _even(32 * scale_y),
                "bottom_px": _even(92 * scale_y),
                "left_px": _even(96 * scale_x),
                "right_px": _even(96 * scale_x),
            }

    raw_pref = str(backend_preferred or "auto").strip().lower()
    if raw_pref not in {"auto", "rk", "hyperframes"}:
        raw_pref = "auto"
    if raw_pref == "auto":
        plan_backend = str(ov_cfg.get("backend") or "").strip().lower()
        pref = plan_backend if plan_backend in {"hyperframes", "rk"} else "hyperframes"
    else:
        pref = raw_pref

    spec: dict[str, Any] = {
        "schema_version": SCHEMA_OVERLAY_SPEC,
        "project_id": str(handoff.get("project_id") or "auto-project"),
        "cut_name": str(handoff.get("cut_name") or "default"),
        "source": AUTO_PLAN_SOURCE,
        "plan_fingerprint": resolved_fp,
        "canvas": canvas,
        "backend": {
            "preferred": pref,
            "resolved": None,
            "render_mode": "sparse_windows",
            "merge_window_gap_ms": 1500,
            "pad_ms": 100,
            "codec": "vp9_alpha" if codec == "vp9_alpha" else "prores_4444",
            "pixel_format": "yuva420p" if codec == "vp9_alpha" else "yuva444p10le",
            "container": "webm" if codec == "vp9_alpha" else "mov",
        },
        "theme_tokens": {
            "primary": primary_hex,
            "accent": accent_hex,
            "text_primary": "#F9F6F0",
            "bg_dark": str(palette.get("bg_dark") or "#0B0F1A"),
            "font_family": dedup_fonts,
            "title_font_family": title_font,
            "safe_zone": safe_zone,
        },
        "auto_plan_meta": {
            "source": AUTO_PLAN_SOURCE,
            "plan_fingerprint": resolved_fp,
            "style_id": resolved_style_id or None,
            "body_start_ms": resolved_body_start,
            "aspect": aspect_label,
            "preview_window": float(preview_window) if preview_window is not None else None,
            "copy_hash": str(copy_hash) if copy_hash is not None else None,
            "forbidden_overlay_types": ov_cfg["forbidden_raw"],
            "auto_overlay_enabled": ov_cfg["auto_overlay_enabled"],
            "uniform_subtitle_lock": bool(typography.get("uniform_subtitle_lock", True)),
        },
        "events": [],
        "frosted_regions": [],
    }

    if not ov_cfg["auto_overlay_enabled"]:
        return spec

    events: list[dict[str, Any]] = []
    frosted_regions: list[dict[str, Any]] = []
    busy_for_slam: list[tuple[int, int]] = list(broll_busy_windows)
    segments = [s for s in (handoff.get("segments") or []) if isinstance(s, Mapping)]

    # ===== 1. 开场/正文毛玻璃半透明标题卡（kind="chapterCard" + frosted_backdrop=True，100% 过 contracts） =====
    ft_rule = rules.get("opening_frosted_title") or {}
    title_window: tuple[int, int] | None = None
    if ft_rule.get("enabled", True) and not _is_kind_forbidden(
        "chapterCard", forbidden_norm, aliases=("frostedTitleCard", "frosted_title", "opening_frosted_title")
    ):
        appear_sec = str(ft_rule.get("appear_section") or "body").strip().lower()
        delay_ms = max(0, int(round(float(ft_rule.get("delay_s", 0.4)) * 1000)))
        hold_ms = max(1200, int(round(float(ft_rule.get("duration_s", 4.8)) * 1000)))
        base_anchor_ms = resolved_body_start if appear_sec == "body" else 0
        ft_start = min(max(0, base_anchor_ms + delay_ms), max(0, dur_ms - 800))
        ft_end = min(dur_ms, ft_start + hold_ms)

        if ft_end - ft_start >= 600:
            title_txt, subtitle_txt, badge_txt = _extract_title_info(handoff, copy_sheet, brand_profile)
            use_frosted = bool(ft_rule.get("frosted_backdrop", True))
            tint_hex, tint_alpha = parse_tint_color(
                ft_rule.get("tint_rgba"),
                tint_hex=ft_rule.get("tint_hex"),
                tint_alpha=ft_rule.get("tint_alpha"),
                default_hex="#12161E",
                default_alpha=0.42,
            )
            blur_sigma = float(ft_rule.get("blur_sigma", 18.0))
            fade_in_ms = int(ft_rule.get("fade_in_ms", 320))
            fade_out_ms = int(ft_rule.get("fade_out_ms", 420))

            if is_portrait:
                # 9:16 严格在 x∈[0.05, 0.85] 安全区，按画布比例自适应（1080p 保持 x=72, y=264, w=820, h=228）
                rx = _even(72 * scale_x)
                ry = _even(CHAPTER_NAV_CLEARANCE_Y_PORTRAIT * scale_y)
                max_title_x2 = min(_even(cw * 0.85), cw - safe_zone["right_px"])
                rw = min(_even(820 * scale_x), max(160, max_title_x2 - rx))
                rh = _even(228 * scale_y)
                radius = max(10, int(round(20 * scale_min)))
            else:
                # 16:9 按画布比例自适应（1080p 保持 x=112, y=136, w=820, h=204）
                rx = _even(112 * scale_x)
                ry = _even(CHAPTER_NAV_CLEARANCE_Y_LANDSCAPE * scale_y)
                rw = min(_even(820 * scale_x), max(160, cw - safe_zone["right_px"] - rx))
                rh = _even(204 * scale_y)
                radius = max(10, int(round(18 * scale_min)))

            ev_id = "ov_frosted_title_01"
            region = None
            if use_frosted:
                region = _make_frosted_region(
                    region_id=f"fr_{ev_id}",
                    event_id=ev_id,
                    kind="frostedTitleCard",
                    x=rx,
                    y=ry,
                    w=rw,
                    h=rh,
                    radius=radius,
                    blur_sigma=blur_sigma,
                    tint_hex=tint_hex,
                    tint_alpha=tint_alpha,
                    start_ms=ft_start,
                    end_ms=ft_end,
                    fade_in_ms=fade_in_ms,
                    fade_out_ms=fade_out_ms,
                    canvas_w=cw,
                    canvas_h=ch,
                )
                frosted_regions.append(region)
                rx, ry, rw, rh = region["x"], region["y"], region["w"], region["h"]

            title_ev: dict[str, Any] = {
                "event_id": ev_id,
                "kind": "chapterCard",
                "origin": "video-polish",
                "renderer_track": "overlay_alpha",
                "section": "body" if appear_sec == "body" else "opening",
                "start_ms": ft_start,
                "end_ms": ft_end,
                "z_index": 24,
                "suppress_ass": False,
                "position": {"x": rx, "y": ry, "anchor": "topLeft", "safe_zone_clamped": True},
                "size": {"width": rw, "height": rh},
                "motion": {
                    "in_preset": "fade",
                    "out_preset": "fade",
                    "in_ms": fade_in_ms,
                    "out_ms": fade_out_ms,
                    "easing": "spring",
                    "spring_config": {"damping": 16, "stiffness": 180, "mass": 0.9},
                },
                "style": {
                    "color": "#F9F6F0",
                    "accent_color": primary_hex,
                    "font_size": 52 if is_portrait else 48,
                    "font_family": title_font,
                },
                "payload": {
                    "index": 1,
                    "number_label": "01",
                    "card_style": "frostedTitleCard",
                    "mode": "frosted_title",
                    "frosted_backdrop": use_frosted,
                    "title": title_txt,
                    "subtitle": subtitle_txt or None,
                    "badge": badge_txt or None,
                    "border_color": "rgba(255,255,255,0.34)",
                    "divider_color": primary_hex,
                    "title_color": "#F9F6F0",
                    "radius": radius,
                    "blur_sigma": blur_sigma,
                    "tint_hex": tint_hex,
                    "tint_alpha": tint_alpha,
                    "fade_in_ms": fade_in_ms,
                    "fade_out_ms": fade_out_ms,
                },
            }
            if region is not None:
                title_ev["frosted_region"] = dict(region)
            events.append(title_ev)
            title_window = (ft_start, ft_end)
            busy_for_slam.append((ft_start, ft_end))

    def _build_liuqin_hook_burst_event(
        ev_id: str,
        cand: Mapping[str, Any],
        *,
        preset_id: str,
        preset_cfg: Mapping[str, Any],
        accent_override: str,
        start_ms_override: int | None = None,
        end_ms_override: int | None = None,
    ) -> dict[str, Any]:
        eff_accent = str(accent_override or preset_cfg.get("accent_color") or "#2EC9F3")
        px = cw // 2
        base_py = int(preset_cfg.get("y_9_16", 1080) if is_portrait else preset_cfg.get("y_16_9", 600))
        py = int(round(base_py * scale_y))
        pw = _even((756 if is_portrait else 1240) * scale_x)
        if is_portrait:
            max_half_w = min(px - safe_zone["left_px"], cw - safe_zone["right_px"] - px)
            if max_half_w > 80:
                pw = min(pw, _even(max_half_w * 2))
        ph = _even((340 if is_portrait else 280) * scale_y)
        burst_fs = _calc_burst_font_size(
            str(cand["text"]),
            is_portrait=is_portrait,
            preset=preset_cfg,
            typography=typography,
        )
        if abs(scale_min - 1.0) > 0.01:
            burst_fs = max(48, int(round(burst_fs * scale_min)))
        highlights = ensure_valid_highlights(
            str(cand["text"]),
            cand.get("highlights"),
            accent_color=eff_accent,
        )
        in_ms = int(preset_cfg.get("in_ms", 150))
        stagger_offset = int(
            round(
                (
                    preset_cfg.get("stagger_offset_x_9_16", 44)
                    if is_portrait
                    else preset_cfg.get("stagger_offset_x_16_9", 56)
                )
                * scale_x
            )
        )
        fs_range = list(
            preset_cfg.get("font_size_9_16_range", [136, 152])
            if is_portrait
            else preset_cfg.get("font_size_16_9_range", [104, 118])
        )
        s_val = int(start_ms_override if start_ms_override is not None else cand["start_ms"])
        e_val = int(end_ms_override if end_ms_override is not None else cand["end_ms"])
        return {
            "event_id": ev_id,
            "kind": "popIn",
            "origin": "video-polish",
            "renderer_track": "overlay_alpha",
            "section": "opening",
            "start_ms": s_val,
            "end_ms": e_val,
            "z_index": 26,
            "suppress_ass": bool(preset_cfg.get("suppress_ass", True)),
            "position": {"x": px, "y": py, "anchor": "center", "safe_zone_clamped": True},
            "size": {"width": pw, "height": ph},
            "motion": {
                "in_preset": "popIn",
                "out_preset": "fade",
                "in_ms": in_ms,
                "out_ms": 110,
                "easing": "spring",
                "spring_config": {"damping": 16, "stiffness": 320, "mass": 0.7},
            },
            "style": {
                "color": str(preset_cfg.get("color") or "#FFFFFF"),
                "accent_color": eff_accent,
                "font_family": str(preset_cfg.get("font_family") or title_font),
                "font_weight": int(preset_cfg.get("font_weight", 900)),
                "stroke_width": int(preset_cfg.get("stroke_width", 0)),
                "font_size": burst_fs,
            },
            "payload": {
                "text": str(cand["text"]),
                "highlights": highlights,
                "role": "opening_hook",
                "emphasis_preset": preset_id,
                "craft_style": str(preset_cfg.get("craft_style") or "liuqin_hook_burst"),
                "staggered_diagonal": bool(preset_cfg.get("staggered_diagonal", True)),
                "stagger_min_chars": int(preset_cfg.get("stagger_min_chars", 7)),
                "stagger_max_chars": int(preset_cfg.get("stagger_max_chars", 14)),
                "stagger_offset_x": stagger_offset,
                "font_size_range": fs_range,
                "color": str(preset_cfg.get("color") or "#FFFFFF"),
                "accent_color": eff_accent,
                "accent_glow": str(preset_cfg.get("accent_glow") or "0 0 28px rgba(46,201,243,0.48)"),
                "text_shadow": str(preset_cfg.get("text_shadow") or "0 8px 26px rgba(0,0,0,0.88)"),
                "start_scale": float(preset_cfg.get("start_scale", 1.35)),
                "overshoot_scale": float(preset_cfg.get("overshoot_scale", 0.97)),
                "end_scale": float(preset_cfg.get("end_scale", 1.0)),
                "in_ms": in_ms,
                "shimmer_sweep": bool(preset_cfg.get("shimmer_sweep", True)),
            },
        }

    def _build_gold_seal_slam_event(
        ev_id: str,
        *,
        text: str,
        start_ms: int,
        end_ms: int,
        section: str,
        preset_id: str,
        preset_cfg: Mapping[str, Any],
        text_color: str,
        border_color: str,
        lead_in_text: str | None = None,
        subtext: str | None = None,
        suppress_ass: bool = False,
        role: str | None = None,
    ) -> dict[str, Any]:
        sx = cw // 2
        base_sy = int(preset_cfg.get("y_9_16", 1136) if is_portrait else preset_cfg.get("y_16_9", 660))
        sy = int(round(base_sy * scale_y))
        sw = _even((756 if is_portrait else 880) * scale_x)
        if is_portrait:
            max_half_w = min(sx - safe_zone["left_px"], cw - safe_zone["right_px"] - sx)
            if max_half_w > 80:
                sw = min(sw, _even(max_half_w * 2))
        base_sh = 250 if (is_portrait and lead_in_text) else (212 if is_portrait else 220)
        sh = _even(base_sh * scale_y)
        slam_fs = _calc_slam_font_size(text, is_portrait=is_portrait)
        if abs(scale_min - 1.0) > 0.01:
            slam_fs = max(36, int(round(slam_fs * scale_min)))
        stop_ms = int(preset_cfg.get("stop_ms", 170))
        payload_obj: dict[str, Any] = {
            "text": text,
            "lead_in_text": lead_in_text,
            "lead_text": lead_in_text,
            "subtext": subtext,
            "emphasis_preset": preset_id,
            "craft_style": str(preset_cfg.get("craft_style") or "s3_gold_stamp"),
            "double_gold_frame": bool(preset_cfg.get("double_gold_frame", True)),
            "tilt_deg": float(preset_cfg.get("tilt_deg", -2.0)),
            "entrance": "sweep",
            "orientation": "horizontal",
            "start_scale": float(preset_cfg.get("start_scale", 1.72)),
            "overshoot_scale": float(preset_cfg.get("overshoot_scale", 0.95)),
            "end_scale": float(preset_cfg.get("end_scale", 1.0)),
            "stop_ms": stop_ms,
            "motion_blur_px": 3.0,
            "gold_sheen": bool(preset_cfg.get("gold_sheen", True)),
            "shockwave": bool(preset_cfg.get("shockwave", True)),
            "micro_shake": bool(preset_cfg.get("micro_shake", True)),
            "color": text_color,
            "border_color": border_color,
            "lead_in_color": str(preset_cfg.get("lead_in_color") or "rgba(250,246,238,0.95)"),
        }
        if role:
            payload_obj["role"] = role
        return {
            "event_id": ev_id,
            "kind": "slam",
            "origin": "video-polish",
            "renderer_track": "overlay_alpha",
            "section": section,
            "start_ms": int(start_ms),
            "end_ms": int(end_ms),
            "z_index": 28,
            "suppress_ass": bool(suppress_ass),
            "position": {"x": sx, "y": sy, "anchor": "center", "safe_zone_clamped": True},
            "size": {"width": sw, "height": sh},
            "motion": {
                "in_preset": "slam",
                "out_preset": "fade",
                "in_ms": stop_ms,
                "out_ms": 260,
                "easing": "slam_stop",
                "spring_config": None,
            },
            "style": {
                "color": text_color,
                "accent_color": border_color,
                "font_family": str(preset_cfg.get("font_family") or title_font),
                "font_size": slam_fs,
            },
            "payload": payload_obj,
        }

    # ===== 2. 冷开场重点强调动效（先于 S4 名牌排程，严禁压入正文首镜，确保与 S4 留足 >=150ms 安全间隙） =====
    pop_rule = rules.get("opening_hook_pop") or {}
    pop_kind = str(pop_rule.get("event_type") or "popIn").strip()
    if pop_kind not in SUPPORTED_EMPHASIS_EVENT_KINDS:
        raise ValueError(
            f"overlay.auto_overlay_rules.opening_hook_pop.event_type: 不支持的事件类型 {pop_kind!r}，"
            f"执行器仅支持 {sorted(SUPPORTED_EMPHASIS_EVENT_KINDS)}"
        )
    slam_rule = rules.get("body_keypoint_slam") or {}
    slam_kind = str(slam_rule.get("event_type") or "slam").strip()
    if slam_kind != "slam":
        raise ValueError(
            f"overlay.auto_overlay_rules.body_keypoint_slam.event_type: 规则槽位仅允许 'slam'，实际为 {slam_kind!r}"
        )
    raw_slam_col = str(slam_rule.get("accent_color") or "").strip()
    slam_preset_id_default = str(slam_rule.get("preset") or "gold-seal-slam").strip()
    gold_preset_default, slam_preset_event_kind = _resolve_validated_emphasis_preset(
        slam_preset_id_default,
        emphasis_presets,
        field_path="overlay.auto_overlay_rules.body_keypoint_slam.preset",
        expected_event_kind=slam_kind,
    )
    slam_text_color = (
        str(gold_preset_default.get("color") or "#F5D67B")
        if raw_slam_col.upper() in {"", "#F5C451"}
        else raw_slam_col
    )
    slam_border_color = str(slam_rule.get("border_color") or gold_preset_default.get("border_color") or "#E7C86F")

    if opening_hook_presets:
        for hp_idx, hp_id in enumerate(opening_hook_presets):
            _resolve_validated_emphasis_preset(
                hp_id,
                emphasis_presets,
                field_path=f"overlay.opening_hook_presets[{hp_idx}]",
            )

    opening_windows: list[tuple[int, int]] = []
    pop_enabled = pop_rule.get("enabled", True) and not _is_kind_forbidden(
        pop_kind, forbidden_norm, aliases=("opening_hook_pop",)
    )
    default_hook_preset_id = str(pop_rule.get("preset") or "liuqin-hook-burst").strip()
    if pop_enabled:
        _resolve_validated_emphasis_preset(
            default_hook_preset_id,
            emphasis_presets,
            field_path="overlay.auto_overlay_rules.opening_hook_pop.preset",
            expected_event_kind=pop_kind,
        )
    if pop_enabled and ov_cfg["opening_captions_enabled"]:
        raw_pop_accent = str(pop_rule.get("accent_color") or "").strip()
        hook_accent = "#2EC9F3" if raw_pop_accent.upper() in {"", "#24CDFB"} else raw_pop_accent
        pop_max = max(0, int(pop_rule.get("max_count", 2)))
        pop_cands = _pick_opening_pop_candidates(
            handoff,
            copy_sheet,
            body_start_ms=resolved_body_start,
            max_count=pop_max,
            max_chars=14,
        )
        opening_ceiling = max(0, resolved_body_start - 150) if resolved_body_start > 0 else dur_ms

        for idx, cand in enumerate(pop_cands, start=1):
            # 按候选显式 preset > overlay.opening_hook_presets[idx-1] > pop_rule.preset 决定形态模板
            chosen_preset_id = str(cand.get("preset") or "").strip()
            if not chosen_preset_id:
                if opening_hook_presets:
                    chosen_preset_id = opening_hook_presets[min(idx - 1, len(opening_hook_presets) - 1)]
                else:
                    chosen_preset_id = default_hook_preset_id
            preset_cfg, preset_event_kind = _resolve_validated_emphasis_preset(
                chosen_preset_id,
                emphasis_presets,
                field_path=f"opening_hook[{idx - 1}].preset",
            )

            s_open = int(cand["start_ms"])
            if preset_event_kind == "slam":
                if _is_kind_forbidden("slam", forbidden_norm, aliases=("gold-seal-slam",)):
                    continue
                # 开场重磅核心结论使用 gold-seal-slam（严格单行 ≤8 字 + 上方银白引导句 lead_in_text + 静默下方字幕）
                raw_hook_text = str(cand["text"])
                slam_text = (
                    raw_hook_text
                    if len(raw_hook_text) <= 8
                    else (_extract_clean_punch_phrase(raw_hook_text, min_chars=3, max_chars=8, allow_verbatim=True) or _trim_chars(raw_hook_text, 8))
                )
                lead_in = _extract_lead_in_text(
                    slam_text,
                    s_open,
                    segments,
                    explicit_lead=cand.get("lead_in_text"),
                    current_seg_text=cand.get("source_text") or raw_hook_text,
                )
                hold_open_ms = int(round(float(preset_cfg.get("duration_s", 2.4)) * 1000))
                # 严禁压入正文首镜：硬封顶在 resolved_body_start - 150ms 之前
                e_open = min(max(int(cand["end_ms"]), s_open + hold_open_ms), opening_ceiling)
                if e_open - s_open < 500:
                    continue
                events.append(
                    _build_gold_seal_slam_event(
                        f"ov_hook_slam_{idx:02d}",
                        text=slam_text,
                        start_ms=s_open,
                        end_ms=e_open,
                        section="opening",
                        preset_id=chosen_preset_id,
                        preset_cfg=preset_cfg,
                        text_color=str(preset_cfg.get("color") or slam_text_color),
                        border_color=str(preset_cfg.get("border_color") or slam_border_color),
                        lead_in_text=lead_in,
                        suppress_ass=True,
                        role="opening_hook",
                    )
                )
                opening_windows.append((s_open, e_open))
                busy_for_slam.append((s_open, e_open))
            elif preset_event_kind == "popIn":
                e_open = min(int(cand["end_ms"]), opening_ceiling)
                if e_open - s_open < 500:
                    continue
                events.append(
                    _build_liuqin_hook_burst_event(
                        f"ov_hook_pop_{idx:02d}",
                        cand,
                        preset_id=chosen_preset_id,
                        preset_cfg=preset_cfg,
                        accent_override=hook_accent,
                        start_ms_override=s_open,
                        end_ms_override=e_open,
                    )
                )
                opening_windows.append((s_open, e_open))
                busy_for_slam.append((s_open, e_open))
            else:
                raise ValueError(
                    f"opening_hook[{idx - 1}].preset ({chosen_preset_id!r}): 不支持的 event_kind={preset_event_kind!r}"
                )

    # ===== 3. S4 胸口真毛玻璃嘉宾名牌（lowerThird，严格绑定真实出镜机位，支持任意画幅按比例缩放，严禁与开场卡重叠） =====
    lt_rule = rules.get("lower_third") or {}
    if lt_rule.get("enabled", True) and not _is_kind_forbidden("lowerThird", forbidden_norm, aliases=("lower_third",)):
        speakers = _extract_speakers(handoff, copy_sheet, brand_profile)
        mc_shots, speaker_cam_map, cam_role_map, is_multicam_context = _load_multicam_shots_and_map(
            handoff, multicam_plan=multicam_plan, shots=shots
        )
        max_per_speaker = max(1, int(lt_rule.get("max_per_speaker", 1)))
        hold_ms = max(2000, int(round(float(lt_rule.get("duration_s", 5.5)) * 1000)))
        use_frosted = bool(lt_rule.get("frosted_backdrop", True))
        blur_sigma = float(lt_rule.get("blur_sigma", 14.0))
        tint_hex, tint_alpha = parse_tint_color(
            lt_rule.get("tint_rgba"),
            tint_hex=lt_rule.get("tint_hex"),
            tint_alpha=lt_rule.get("tint_alpha"),
            default_hex="#12161E",
            default_alpha=0.28,
        )
        fade_in_ms = int(lt_rule.get("fade_in_ms", 360))
        fade_out_ms = int(lt_rule.get("fade_out_ms", 420))

        if is_portrait:
            # 9:16 名牌按画布等比缩放，右边缘留在平台互动栏内侧。
            lx = _even(64 * scale_x)
            max_lt_x2 = min(_even(cw * 0.85), cw - safe_zone["right_px"])
            lw = min(_even(852 * scale_x), max(120, max_lt_x2 - lx))
            uniform_subtitles = typography.get("uniform_subtitle_lock", True)
            lh = _even((158 if uniform_subtitles else 212) * scale_y)
            ly = _even((1280 if uniform_subtitles else 1044) * scale_y)
            l_radius = max(8, int(round(14 * scale_min)))
            glass_offset_x = max(8, _even(18 * scale_x))
            lt_font_size = max(28, int(round((48 if uniform_subtitles else 66) * scale_min)))
        else:
            # 16:9 左下胸口安全区（1920×1080 保持 x=96, y=700, w=760, h=180；非 1080p 等比缩放）
            lx = _even(96 * scale_x)
            lw = min(_even(760 * scale_x), max(120, cw - safe_zone["right_px"] - lx))
            lh = _even(180 * scale_y)
            ly = _even(700 * scale_y)
            l_radius = max(8, int(round(14 * scale_min)))
            glass_offset_x = max(8, _even(16 * scale_x))
            lt_font_size = max(24, int(round(54 * scale_min)))

        placed_lt_windows: list[tuple[int, int]] = []
        used_cameras: set[str] = set()
        lt_seq = 0
        lt_entry_settle_ms = max(0, int(lt_rule.get("entry_settle_ms", 250)))
        lt_cut_margin_ms = max(0, int(lt_rule.get("cut_margin_ms", 250)))
        lt_min_first_shot_ms = max(1500, int(round(float(lt_rule.get("min_first_shot_s", 2.6)) * 1000)))
        latest_opening_end = max((oe for _, oe in opening_windows), default=0)
        min_lt_start = (
            (title_window[1] + 600)
            if title_window is not None
            else (resolved_body_start + lt_entry_settle_ms)
        )
        if latest_opening_end > 0:
            min_lt_start = max(min_lt_start, latest_opening_end + 150)

        for sp_idx, sp in enumerate(speakers[:3]):
            if max_per_speaker <= 0:
                break
            bound_cam: str | None = None
            if is_multicam_context:
                if not mc_shots:
                    # 多机位上下文缺失有效镜头表时，严禁退回发言时间盲挂 S4 名牌
                    continue
                blocked = list(broll_busy_windows) + list(placed_lt_windows) + list(opening_windows)
                if title_window is not None:
                    blocked.append(title_window)
                picked_win = _pick_speaker_oncamera_window(
                    sp,
                    shots=mc_shots,
                    speaker_cam_map=speaker_cam_map,
                    used_cameras=used_cameras,
                    min_start_ms=min_lt_start,
                    hold_ms=hold_ms,
                    duration_ms=dur_ms,
                    blocked_windows=blocked,
                    cut_margin_ms=lt_cut_margin_ms,
                    entry_settle_ms=lt_entry_settle_ms,
                    min_first_shot_ms=lt_min_first_shot_ms,
                    cam_role_map=cam_role_map,
                )
                if picked_win is None:
                    # 未确认本人出镜镜头时绝不乱挂 S4 名牌
                    continue
                raw_start, lt_end, bound_cam = picked_win
                if bound_cam:
                    used_cameras.add(bound_cam)
            else:
                default_ms = min_lt_start + sp_idx * (hold_ms + 2200)
                raw_start = _find_speaker_first_ms(sp, segments, body_start_ms=resolved_body_start, fallback_ms=default_ms)
                if latest_opening_end > 0 and raw_start < latest_opening_end + 150:
                    raw_start = latest_opening_end + 150
                if title_window is not None and raw_start < title_window[1] + 600:
                    raw_start = title_window[1] + 800
                for ps, pe in placed_lt_windows:
                    if raw_start < pe + 1200 and raw_start + hold_ms > ps - 600:
                        raw_start = pe + 1400
                if raw_start >= dur_ms - 1200:
                    continue
                lt_end = min(dur_ms - 300, raw_start + hold_ms)
                if lt_end - raw_start < 1200:
                    continue

            lt_seq += 1
            ev_id = f"ov_lt_{lt_seq:02d}"
            region = None
            if use_frosted:
                region = _make_frosted_region(
                    region_id=f"fr_{ev_id}",
                    event_id=ev_id,
                    kind="lowerThird",
                    x=lx + glass_offset_x,
                    y=ly,
                    w=lw - glass_offset_x,
                    h=lh,
                    radius=l_radius,
                    blur_sigma=blur_sigma,
                    tint_hex=tint_hex,
                    tint_alpha=tint_alpha,
                    start_ms=raw_start,
                    end_ms=lt_end,
                    fade_in_ms=fade_in_ms,
                    fade_out_ms=fade_out_ms,
                    canvas_w=cw,
                    canvas_h=ch,
                )
                frosted_regions.append(region)

            box_x, box_y, box_w, box_h = lx, ly, lw, lh
            title_lines = list(sp.get("title_lines") or [])
            if not title_lines:
                title_lines = _split_speaker_title_lines(str(sp.get("title") or ""), sp.get("org"))

            lt_ev: dict[str, Any] = {
                "event_id": ev_id,
                "kind": "lowerThird",
                "origin": "video-polish",
                "renderer_track": "overlay_alpha",
                "section": "body" if raw_start >= resolved_body_start else "opening",
                "start_ms": raw_start,
                "end_ms": lt_end,
                "z_index": 22,
                "suppress_ass": False,
                "position": {"x": box_x, "y": box_y, "anchor": "topLeft", "safe_zone_clamped": True},
                "size": {"width": box_w, "height": box_h},
                "motion": {
                    "in_preset": "slideLeft",
                    "out_preset": "fade",
                    "in_ms": fade_in_ms,
                    "out_ms": fade_out_ms,
                    "easing": "spring",
                    "spring_config": {"damping": 15, "stiffness": 170, "mass": 0.9},
                },
                "style": {
                    "color": "#FAF6EE",
                    "accent_color": "#E7C86F",
                    "font_size": lt_font_size,
                    "font_family": title_font,
                },
                "payload": {
                    "name": sp["name"],
                    "en_name": sp.get("en_name"),
                    "role_badge": sp.get("role_badge"),
                    "title": title_lines[0] if title_lines else (sp.get("title") or None),
                    "org": title_lines[1] if len(title_lines) >= 2 else sp.get("org"),
                    "title_lines": title_lines,
                    "camera_id": bound_cam,
                    "craft_style": "s4_glass",
                    "side": "left",
                    "accent_color": "#E7C86F",
                    "frosted_backdrop": use_frosted,
                    "border_color": "rgba(255,255,255,0.24)",
                    "radius": l_radius,
                    "blur_sigma": blur_sigma,
                    "tint_hex": tint_hex,
                    "tint_alpha": tint_alpha,
                    "fade_in_ms": fade_in_ms,
                    "fade_out_ms": fade_out_ms,
                },
            }
            if region is not None:
                lt_ev["frosted_region"] = dict(region)
            events.append(lt_ev)
            placed_lt_windows.append((raw_start, lt_end))
            busy_for_slam.append((raw_start, lt_end))

    # ===== 4. S3 正文核心金句「咚一下」双层倾斜金框盖章（沿用声明式 gold-seal-slam，跨 3 章分布，停留 2.4s） =====
    if slam_rule.get("enabled", True) and not _is_kind_forbidden(slam_kind, forbidden_norm, aliases=("body_keypoint_slam",)):
        if slam_preset_event_kind != "slam":
            raise ValueError(
                f"overlay.auto_overlay_rules.body_keypoint_slam.preset ({slam_preset_id_default!r}): "
                f"event_kind={slam_preset_event_kind!r} 与正文盖章事件类型 'slam' 不一致"
            )
        min_gap_ms = max(1000, int(round(float(slam_rule.get("min_gap_s", 45.0)) * 1000)))
        raw_slam_dur = slam_rule.get("duration_s", gold_preset_default.get("duration_s", 2.4))
        if raw_slam_dur is None or isinstance(raw_slam_dur, bool) or float(raw_slam_dur) <= 0.0:
            raise ValueError(f"overlay.auto_overlay_rules.body_keypoint_slam.duration_s: 必须为正有限数值，实际为 {raw_slam_dur!r}")
        slam_hold_ms = max(
            1400,
            int(round(float(raw_slam_dur) * 1000)),
        )
        slam_max = max(0, int(slam_rule.get("max_count", 3)))
        slam_cands = _pick_body_slam_candidates(
            handoff,
            copy_sheet,
            body_start_ms=resolved_body_start,
            duration_ms=dur_ms,
            busy_windows=busy_for_slam,
            min_gap_ms=min_gap_ms,
            max_count=slam_max,
            hold_ms=slam_hold_ms,
        )
        for idx, cand in enumerate(slam_cands, start=1):
            lead_in = cand.get("lead_in_text") or cand.get("lead_text")
            if not gold_preset_default.get("lead_in_enabled", True):
                lead_in = None
            events.append(
                _build_gold_seal_slam_event(
                    f"ov_slam_{idx:02d}",
                    text=str(cand["text"]),
                    start_ms=int(cand["start_ms"]),
                    end_ms=int(cand["end_ms"]),
                    section="body",
                    preset_id=slam_preset_id_default,
                    preset_cfg=gold_preset_default,
                    text_color=slam_text_color,
                    border_color=slam_border_color,
                    lead_in_text=lead_in,
                    subtext=cand.get("subtext"),
                    suppress_ass=bool(gold_preset_default.get("suppress_ass", False)),
                )
            )

    # 双重硬守卫：按 forbidden_overlay_types 终审过滤，并按时间排序
    filtered_events: list[dict[str, Any]] = []
    for ev in events:
        aliases = [str(ev.get("payload", {}).get("card_style") or "")]
        if _is_kind_forbidden(str(ev["kind"]), forbidden_norm, aliases=aliases):
            continue
        filtered_events.append(ev)

    kept_ids = {ev["event_id"] for ev in filtered_events}
    filtered_regions = [r for r in frosted_regions if r.get("event_id") in kept_ids]

    filtered_events.sort(key=lambda e: (int(e["start_ms"]), int(e["end_ms"]), str(e["event_id"])))
    filtered_regions.sort(key=lambda r: (int(r["start_ms"]), str(r["id"])))

    spec["events"] = filtered_events
    spec["frosted_regions"] = filtered_regions
    return spec


__all__ = [
    "AUTO_PLAN_SOURCE",
    "CHAPTER_NAV_CLEARANCE_Y_LANDSCAPE",
    "CHAPTER_NAV_CLEARANCE_Y_PORTRAIT",
    "DEFAULT_AUTO_OVERLAY_RULES",
    "DEFAULT_EMPHASIS_PRESETS",
    "SCHEMA_OVERLAY_SPEC",
    "auto_plan_overlay_spec",
    "compute_auto_plan_fingerprint",
    "ensure_valid_highlights",
    "extract_hook_highlight_term",
    "parse_tint_color",
]
