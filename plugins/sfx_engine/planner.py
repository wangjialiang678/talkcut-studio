"""反吵闹音效编排器（planner.py → talkcut.sfx_plan/v1）。

消费 handoff.json + overlay_spec.json + 已锁定 broll_plan.json，执行：
- 密度预算与最小冷却（standard >= 1200ms / minimal >= 2500ms / energetic >= 800ms）；
- 跳切默认静音（仅 energetic 档且间隔 > 12s 可选轻风）；
- VAD 人声活跃段非重击音效自动 -3.0 dB 退让；
- 400ms 冲突窗口按优先级仲裁；
- `t_hit_ms` 峰值帧对齐（play_at_ms = max(0, trigger_ms - t_hit_ms)）；
- 按 `origin` 幂等合并（如 polish / video-broll / manual 互不覆盖）；
- 通过 `cutpoint_lab.contracts.validate_contract(..., SCHEMA_SFX_PLAN)` 强校验。
"""

from __future__ import annotations

import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

try:
    from .synth_pack import CORE_SFX_IDS, load_core_manifest
except ImportError:
    from synth_pack import CORE_SFX_IDS, load_core_manifest  # type: ignore[no-redef]


SCHEMA_SFX_PLAN = "talkcut.sfx_plan/v1"
SCHEMA_SFX_PLAN_V2 = "talkcut.sfx_plan/v2"
VALID_GAIN_MODES: frozenset[str] = frozenset({"static", "sidechain", "macro_swell"})
VALID_WHOOSH_SCOPES: frozenset[str] = frozenset({"all", "opening_only", "opening_and_chapter", "none"})

# 兼容设计文档别名 → 12 枚核心拟音 ID
CATEGORY_ALIASES: dict[str, str] = {
    "pop_clean": "pop_bright",
    "pop_subtle": "pop_soft",
    "subtle_riser": "riser_short",
    "camera_click": "camera_shutter",
    "brush_swipe": "page_flip",
    "chime_chapter": "chapter_chime",
    "swoosh_out": "whoosh_soft",
}

# 密度预算配置
DENSITY_CONFIG: dict[str, dict[str, Any]] = {
    "off": {"max_per_min": 0, "min_spacing_ms": 999999, "allow_jump_cut": False},
    "minimal": {"max_per_min": 6, "min_spacing_ms": 2500, "allow_jump_cut": False},
    "standard": {"max_per_min": 12, "min_spacing_ms": 1200, "allow_jump_cut": False},
    "energetic": {"max_per_min": 18, "min_spacing_ms": 800, "allow_jump_cut": True},
}

# 冲突窗口内优先级（数值越大越优先保留）
PRIORITY_MAP: dict[str, int] = {
    "slam": 100,
    "stamp": 95,
    "frostedTitleCard": 90,
    "chapterCard": 90,
    "chapter_start": 88,
    "qaCard": 80,
    "dataCounter": 75,
    "equation": 70,
    "graphicCard": 65,
    "lowerThird": 60,
    "highlightPill": 55,
    "broll_in": 50,
    "transition": 45,
    "popIn": 40,
    "typewriter": 20,
    "cut_zoom": 10,
}

# 重击类音效（不在人声活跃段额外降 -3dB）
IMPACT_CATEGORIES: frozenset[str] = frozenset({"stamp_thud", "impact_sub"})

# minimal 档仅保留的高价值事件类型
MINIMAL_ALLOWED_KINDS: frozenset[str] = frozenset(
    {"slam", "stamp", "frostedTitleCard", "chapterCard", "chapter_start", "qaCard"}
)

# overlay kind → 默认拟音类目与触发偏移（ms）
OVERLAY_KIND_TO_SFX: dict[str, tuple[str, int, float]] = {
    "slam": ("stamp_thud", 100, -12.0),
    "stamp": ("stamp_thud", 90, -13.0),
    "frostedTitleCard": ("whoosh_soft", 0, -18.0),
    "chapterCard": ("chapter_chime", 0, -16.0),
    "qaCard": ("pop_soft", 0, -18.0),
    "dataCounter": ("ding_warm", 850, -16.0),
    "equation": ("ding_warm", 0, -15.0),
    "graphicCard": ("pop_bright", 0, -17.0),
    "lowerThird": ("whoosh_soft", 0, -19.0),
    "highlightPill": ("page_flip", 0, -17.0),
    "popIn": ("pop_bright", 0, -18.0),
    "typewriter": ("typewriter_tick", 0, -24.0),
    "transition": ("whoosh_fast", 0, -18.0),
}

# 模板自然联动默认映射（Sprint 4 刘擎标尺：开场 liuqin-hook-burst whoosh_fast -160ms @ -9.5dB + impact_sub -11.5dB；
# gold-seal-slam stamp_thud -9.0dB + impact_sub -11.0dB；章节切换 -13.5dB；胸口 S4 名牌 -16.5dB）
STYLE_OVERLAY_SFX_DEFAULTS: dict[str, tuple[str, int, float]] = {
    "slam": ("stamp_thud", 133, -9.0),
    "gold-seal-slam": ("stamp_thud", 133, -9.0),
    "opening_hook": ("whoosh_fast", -160, -9.5),
    "liuqin-hook-burst": ("whoosh_fast", -160, -9.5),
    "popIn": ("pop_soft", 0, -16.5),
    "frostedTitleCard": ("whoosh_soft", 0, -16.0),
    "lowerThird": ("pop_soft", 0, -16.5),
    "chapter_start": ("chapter_chime", 0, -13.5),
}

# 震撼叠层辅音配置（主音 + 低频托底同步触发，不因最小冷却互相淘汰，且全部豁免 VAD 压低）
LAYERED_SFX_COMPANIONS: dict[str, tuple[dict[str, Any], ...]] = {
    "liuqin-hook-burst": (
        {
            "suffix": "__sub",
            "category": "impact_sub",
            "trigger_offset_ms": 0,
            "explicit_offset_ms": 0,
            "gain_db": -11.5,
            "vad_exempt": True,
        },
    ),
    "gold-seal-slam": (
        {
            "suffix": "__sub",
            "category": "impact_sub",
            "trigger_offset_ms": 133,
            "explicit_offset_ms": None,
            "gain_db": -11.0,
            "vad_exempt": True,
        },
    ),
}


def resolve_category(raw_category: str) -> str:
    """将输入音效类目规范化到 12 枚核心拟音 ID。"""
    cat = (raw_category or "").strip()
    if cat in CORE_SFX_IDS:
        return cat
    if cat in CATEGORY_ALIASES:
        return CATEGORY_ALIASES[cat]
    return "pop_soft"


def _extract_speech_intervals(handoff: Mapping[str, Any]) -> list[tuple[int, int]]:
    """从 handoff.json 提取人声活跃区间（优先词级 tokens，回退句级 segments）。"""
    intervals: list[tuple[int, int]] = []
    for seg in handoff.get("segments") or []:
        if not isinstance(seg, Mapping):
            continue
        tokens = seg.get("tokens")
        if isinstance(tokens, list) and tokens:
            for tok in tokens:
                if not isinstance(tok, Mapping):
                    continue
                s = tok.get("start_ms")
                e = tok.get("end_ms")
                if isinstance(s, int) and isinstance(e, int) and e > s:
                    intervals.append((s, e))
        else:
            s = seg.get("start_ms")
            e = seg.get("end_ms")
            if isinstance(s, int) and isinstance(e, int) and e > s:
                intervals.append((s, e))
    return intervals


def _is_in_active_speech(ms: int, speech_intervals: list[tuple[int, int]]) -> bool:
    """判断给定时刻是否落入说话人密集发音段内（非停顿缝隙）。"""
    for s, e in speech_intervals:
        # 避开起止边缘 60ms 气口，只对明显落在句中/词中的时刻退让
        if s + 60 <= ms <= e - 60:
            return True
        if e - s < 120 and s <= ms <= e:
            return True
    return False


def _build_asset_ref(category: str, manifest: Mapping[str, Any], assets_dir: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    resolved = resolve_category(category)
    meta = manifest["assets"][resolved]
    wav_path = (assets_dir / meta["filename"]).resolve()
    asset_obj = {
        "origin": "builtin_core_cc0",
        "asset_id": meta["asset_id"],
        "local_path": str(wav_path),
        "sha256": meta["sha256"],
        "license": meta.get("license", "CC0-1.0"),
        "attribution": None,
    }
    return asset_obj, meta


def _resolve_opening_end_ms(
    handoff: Mapping[str, Any],
    duration_ms: int,
    *,
    opening_end_ms: int | None = None,
    effective_plan: Mapping[str, Any] | None = None,
    style_audio: Mapping[str, Any] | None = None,
) -> int:
    """推导开场段结束时间点（毫秒），用于 `transition_whoosh_scope == 'opening_only'` 判定。"""
    if isinstance(opening_end_ms, int) and opening_end_ms >= 0:
        return opening_end_ms
    for src in (style_audio, effective_plan):
        if isinstance(src, Mapping) and isinstance(src.get("opening_end_ms"), int):
            val = int(src["opening_end_ms"])
            if val >= 0:
                return val
    chapters = [ch for ch in (handoff.get("chapters") or []) if isinstance(ch, Mapping)]
    if chapters:
        first_end = chapters[0].get("end_ms")
        if isinstance(first_end, int) and first_end > 0:
            return first_end
        if len(chapters) >= 2:
            second_start = chapters[1].get("start_ms")
            if isinstance(second_start, int) and second_start > 0:
                return second_start
    return min(15000, max(1000, duration_ms // 4))


def _resolve_event_section(
    trigger_ms: int,
    opening_end_ms: int,
    explicit_section: str | None = None,
) -> str:
    if isinstance(explicit_section, str) and explicit_section.strip().lower() in ("opening", "body"):
        return explicit_section.strip().lower()
    return "opening" if trigger_ms < opening_end_ms else "body"


def _is_transition_whoosh_allowed(
    *,
    scope: str,
    trigger_ms: int,
    opening_end_ms: int,
    section: str | None = None,
    sections: Mapping[str, Any] | None = None,
    is_chapter_boundary: bool = False,
) -> bool:
    sec_name = _resolve_event_section(trigger_ms, opening_end_ms, section)
    sec_enabled: bool | None = None
    if isinstance(sections, Mapping):
        sec_cfg = sections.get(sec_name)
        if isinstance(sec_cfg, Mapping):
            sec_audio = sec_cfg.get("audio") if isinstance(sec_cfg.get("audio"), Mapping) else {}
            sec_scope = sec_audio.get("transition_whoosh_scope")
            if isinstance(sec_scope, str) and sec_scope in VALID_WHOOSH_SCOPES:
                scope = sec_scope
            if isinstance(sec_audio.get("transition_whoosh_enabled"), bool):
                sec_enabled = sec_audio["transition_whoosh_enabled"]

    # 先执行 scope 全局硬禁用与段落显式关闭，再严守 opening_and_chapter 范围守卫（绝不被 body.transition_whoosh_enabled=True 短路）
    if scope == "none":
        return False
    if sec_enabled is False:
        return False
    if scope == "opening_and_chapter":
        return sec_name == "opening" or bool(is_chapter_boundary)
    if sec_enabled is True:
        return True
    if scope == "opening_only":
        return sec_name == "opening"
    return True


def _lookup_sfx_map_entry(
    sfx_event_map: Mapping[str, Any] | None,
    keys: Sequence[str],
    *,
    default_offset: int,
    default_gain: float,
) -> tuple[str, int, float] | None:
    if not isinstance(sfx_event_map, Mapping):
        return None
    for k in keys:
        if k not in sfx_event_map or sfx_event_map[k] is None:
            continue
        raw = sfx_event_map[k]
        if isinstance(raw, str) and raw.strip():
            return resolve_category(raw), default_offset, default_gain
        if isinstance(raw, Mapping):
            raw_cat = str(raw.get("category") or raw.get("sfx_category") or "").strip()
            if raw_cat:
                off = int(raw.get("offset_ms", default_offset))
                gain = float(raw.get("gain_db", default_gain))
                return resolve_category(raw_cat), off, gain
    return None


def _compute_gold_seal_impact_offset_ms(
    ev: Mapping[str, Any],
    payload: Mapping[str, Any],
) -> int:
    """计算 gold-seal-slam 的真实视觉砸落击点偏移（ms），严格对齐 HyperFrames `dropS = stopS * 0.78`。

    优先级：事件/载荷显式 `impact_offset_ms` > `round(max(80, stop_ms) * 0.78)`（默认 stop_ms=170 -> 133ms）。
    """

    for src in (ev, payload):
        raw_imp = src.get("impact_offset_ms")
        if isinstance(raw_imp, (int, float)) and not isinstance(raw_imp, bool) and float(raw_imp) >= 0.0:
            return int(round(float(raw_imp)))

    raw_stop = payload.get("stop_ms")
    if raw_stop is None:
        motion = ev.get("motion") if isinstance(ev.get("motion"), Mapping) else {}
        raw_stop = motion.get("in_ms")
    if isinstance(raw_stop, (int, float)) and not isinstance(raw_stop, bool) and float(raw_stop) > 0.0:
        stop_ms = max(80.0, float(raw_stop))
    else:
        stop_ms = 170.0
    return int(round(stop_ms * 0.78))


def _resolve_overlay_event_sfx(
    ev: Mapping[str, Any],
    *,
    sec_name: str,
    sfx_event_map: Mapping[str, Any] | None,
    use_style_defaults: bool,
) -> dict[str, Any] | None:
    """按 显式 sfx_cue_hint > 声明式 emphasis_preset / 模板 sfx_event_map > 风格默认映射 > 历史 OVERLAY_KIND_TO_SFX 匹配内置 WAV。"""

    kind = str(ev.get("kind") or "")
    payload = ev.get("payload") if isinstance(ev.get("payload"), Mapping) else {}
    preset_id = str(payload.get("emphasis_preset") or "").strip()

    hint = ev.get("sfx_cue_hint") if isinstance(ev.get("sfx_cue_hint"), Mapping) else None
    if hint and hint.get("sfx_category"):
        cat = resolve_category(str(hint["sfx_category"]))
        return {
            "category": cat,
            "trigger_offset_ms": int(hint.get("offset_ms", 0)),
            "explicit_offset_ms": None,
            "gain_db": float(hint.get("gain_db", -16.0)),
            "vad_exempt": bool(hint.get("vad_exempt", cat in IMPACT_CATEGORIES)),
            "priority": PRIORITY_MAP.get(kind, 50),
            "companion_layers": [],
        }

    is_frosted_title = kind == "frostedTitleCard" or (
        kind == "chapterCard"
        and (
            bool(payload.get("frosted_backdrop"))
            or payload.get("mode") == "frosted_title"
            or payload.get("card_style") == "frostedTitleCard"
        )
    )
    has_explicit_impact_flag = bool(
        payload.get("impact_sfx")
        or payload.get("dual_layer_sfx")
        or ev.get("impact_sfx")
        or ev.get("dual_layer_sfx")
    )
    # 严禁仅凭 section == "opening" 就把旧版普通 popIn 升级为刘擎双层震撼音效与 vad_exempt；
    # 仅显式带旗舰 preset / opening_hook / craft_style 或震撼音效标记的事件走双层与 vad_exempt。
    is_opening_hook = kind == "popIn" and (
        preset_id == "liuqin-hook-burst"
        or payload.get("role") == "opening_hook"
        or payload.get("craft_style") in ("editorial_hook", "liuqin_hook_burst")
        or has_explicit_impact_flag
    )
    is_craft_lower_third = kind == "lowerThird" and (
        bool(payload.get("frosted_backdrop")) or payload.get("craft_style") == "s4_glass"
    )
    is_gold_seal_slam = kind == "slam" and (
        preset_id == "gold-seal-slam"
        or bool(payload.get("double_gold_frame"))
        or payload.get("craft_style") == "s3_gold_stamp"
        or has_explicit_impact_flag
        or use_style_defaults
    )

    if is_frosted_title:
        mapped = _lookup_sfx_map_entry(
            sfx_event_map,
            ("frostedTitleCard", "frosted_title", "opening_frosted_title", "chapterCard"),
            default_offset=0,
            default_gain=-16.0,
        )
        cat, off, gain = mapped if mapped is not None else STYLE_OVERLAY_SFX_DEFAULTS["frostedTitleCard"]
        return {
            "category": cat,
            "trigger_offset_ms": off,
            "explicit_offset_ms": None,
            "gain_db": gain,
            "vad_exempt": cat in IMPACT_CATEGORIES,
            "priority": PRIORITY_MAP["frostedTitleCard"],
            "companion_layers": [],
        }

    if is_opening_hook:
        mapped = _lookup_sfx_map_entry(
            sfx_event_map,
            ("liuqin-hook-burst", "opening_hook", "opening_hook_pop", "editorialHook", "editorial_hook", "popIn"),
            default_offset=-160,
            default_gain=-9.5,
        )
        if mapped is not None:
            cat, off, gain = mapped
        else:
            cat, off, gain = STYLE_OVERLAY_SFX_DEFAULTS["liuqin-hook-burst"]
        # 负偏移（如 -160ms）直接作为起音前置偏移，同步在视觉峰值点 offset_ms=0 叠一记 impact_sub (-11.5 dB)
        return {
            "category": cat,
            "trigger_offset_ms": 0 if off < 0 else off,
            "explicit_offset_ms": off if off < 0 else None,
            "gain_db": gain,
            "vad_exempt": True,
            "priority": 92,
            "companion_layers": [dict(layer) for layer in LAYERED_SFX_COMPANIONS["liuqin-hook-burst"]],
        }

    if kind == "slam":
        if is_gold_seal_slam:
            slam_default_off = _compute_gold_seal_impact_offset_ms(ev, payload)
            mapped = _lookup_sfx_map_entry(
                sfx_event_map,
                ("gold-seal-slam", "slam", "body_keypoint_slam"),
                default_offset=slam_default_off,
                default_gain=-9.0,
            )
            cat, off, gain = mapped if mapped is not None else ("stamp_thud", slam_default_off, -9.0)
            if ev.get("impact_offset_ms") is not None or payload.get("impact_offset_ms") is not None:
                off = slam_default_off
            companions = [
                {**dict(layer), "trigger_offset_ms": off}
                for layer in LAYERED_SFX_COMPANIONS["gold-seal-slam"]
            ]
            return {
                "category": cat,
                "trigger_offset_ms": off,
                "explicit_offset_ms": None,
                "gain_db": gain,
                "vad_exempt": True,
                "priority": PRIORITY_MAP["slam"],
                "companion_layers": companions,
            }
        # 兼容无模板纯 v1 历史 slam（单层 stamp_thud @ -12dB）
        def_cat, def_off, def_gain = OVERLAY_KIND_TO_SFX["slam"]
        return {
            "category": def_cat,
            "trigger_offset_ms": def_off,
            "explicit_offset_ms": None,
            "gain_db": def_gain,
            "vad_exempt": True,
            "priority": PRIORITY_MAP["slam"],
            "companion_layers": [],
        }

    if kind == "lowerThird":
        mapped = _lookup_sfx_map_entry(
            sfx_event_map,
            ("lowerThird", "lower_third"),
            default_offset=0,
            default_gain=-16.5,
        )
        if mapped is not None:
            cat, off, gain = mapped
            return {
                "category": cat,
                "trigger_offset_ms": off,
                "explicit_offset_ms": None,
                "gain_db": gain,
                "vad_exempt": cat in IMPACT_CATEGORIES,
                "priority": PRIORITY_MAP["lowerThird"],
                "companion_layers": [],
            }
        if use_style_defaults or is_craft_lower_third:
            cat, off, gain = STYLE_OVERLAY_SFX_DEFAULTS["lowerThird"]
            return {
                "category": cat,
                "trigger_offset_ms": off,
                "explicit_offset_ms": None,
                "gain_db": gain,
                "vad_exempt": False,
                "priority": PRIORITY_MAP["lowerThird"],
                "companion_layers": [],
            }

    if kind == "popIn":
        mapped = _lookup_sfx_map_entry(
            sfx_event_map,
            ("popIn",),
            default_offset=0,
            default_gain=-16.5,
        )
        if mapped is not None:
            cat, off, gain = mapped
            return {
                "category": cat,
                "trigger_offset_ms": off,
                "explicit_offset_ms": None,
                "gain_db": gain,
                "vad_exempt": cat in IMPACT_CATEGORIES,
                "priority": PRIORITY_MAP["popIn"],
                "companion_layers": [],
            }
        if use_style_defaults:
            cat, off, gain = STYLE_OVERLAY_SFX_DEFAULTS["popIn"]
            return {
                "category": cat,
                "trigger_offset_ms": off,
                "explicit_offset_ms": None,
                "gain_db": gain,
                "vad_exempt": False,
                "priority": PRIORITY_MAP["popIn"],
                "companion_layers": [],
            }

    if kind in OVERLAY_KIND_TO_SFX:
        def_cat, def_off, def_gain = OVERLAY_KIND_TO_SFX[kind]
        mapped = _lookup_sfx_map_entry(
            sfx_event_map,
            (kind,),
            default_offset=def_off,
            default_gain=def_gain,
        )
        cat, off, gain = mapped if mapped is not None else (def_cat, def_off, def_gain)
        return {
            "category": cat,
            "trigger_offset_ms": off,
            "explicit_offset_ms": None,
            "gain_db": gain,
            "vad_exempt": cat in IMPACT_CATEGORIES,
            "priority": PRIORITY_MAP.get(kind, 50),
            "companion_layers": [],
        }

    return None


def _is_overlay_sfx_allowed(
    *,
    default_enabled: bool,
    trigger_ms: int,
    opening_end_ms: int,
    section: str | None = None,
    sections: Mapping[str, Any] | None = None,
) -> bool:
    sec_name = _resolve_event_section(trigger_ms, opening_end_ms, section)
    if isinstance(sections, Mapping):
        sec_cfg = sections.get(sec_name)
        if isinstance(sec_cfg, Mapping):
            sec_audio = sec_cfg.get("audio") if isinstance(sec_cfg.get("audio"), Mapping) else {}
            if isinstance(sec_audio.get("overlay_sfx_enabled"), bool):
                return bool(sec_audio["overlay_sfx_enabled"])
    return bool(default_enabled)


def _collect_candidates(
    *,
    handoff: Mapping[str, Any],
    overlay_spec: Mapping[str, Any] | None,
    broll_plan: Mapping[str, Any] | None,
    density: str,
    duration_ms: int = 0,
    overlay_sfx_enabled: bool = True,
    transition_whoosh_scope: str = "all",
    opening_end_ms: int = 15000,
    sections: Mapping[str, Any] | None = None,
    sfx_event_map: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    use_style_defaults = bool(sfx_event_map) or transition_whoosh_scope in ("opening_and_chapter", "opening_only")
    chapter_starts = [
        int(ch["start_ms"])
        for ch in (handoff.get("chapters") or [])
        if isinstance(ch, Mapping) and isinstance(ch.get("start_ms"), int) and int(ch["start_ms"]) > 0
    ]

    # 1. 消费 overlay_spec.json 事件
    if isinstance(overlay_spec, Mapping):
        for ev in overlay_spec.get("events") or []:
            if not isinstance(ev, Mapping):
                continue
            kind = str(ev.get("kind") or "")
            if kind in ("wordKaraoke", "jumpCutZoom", "kenBurns"):
                # 逐词卡拉OK与常规跳切默认静音
                continue
            start_ms = ev.get("start_ms")
            if not isinstance(start_ms, int) or start_ms < 0:
                continue

            ev_section = str(ev["section"]) if ev.get("section") is not None else None
            prelim_sec = _resolve_event_section(start_ms, opening_end_ms, ev_section)
            resolved_sfx = _resolve_overlay_event_sfx(
                ev,
                sec_name=prelim_sec,
                sfx_event_map=sfx_event_map,
                use_style_defaults=use_style_defaults,
            )
            if resolved_sfx is None:
                continue
            cat = str(resolved_sfx["category"])
            hint_offset = int(resolved_sfx["trigger_offset_ms"])
            explicit_offset_ms = resolved_sfx.get("explicit_offset_ms")
            base_gain = float(resolved_sfx["gain_db"])
            vad_exempt = bool(resolved_sfx.get("vad_exempt", False))
            prio = int(resolved_sfx.get("priority", PRIORITY_MAP.get(kind, 50)))
            companions = list(resolved_sfx.get("companion_layers") or [])

            # 先计算最终触发时刻并过滤越出片长的候选，再按最终时间做范围与段落开关判定
            trigger_ms = max(0, start_ms + hint_offset)
            if duration_ms > 0 and trigger_ms >= duration_ms:
                continue

            is_transition = kind == "transition"
            if is_transition:
                ev_payload = ev.get("payload") if isinstance(ev.get("payload"), Mapping) else {}
                is_ch_trans = (
                    bool(ev.get("is_chapter_transition"))
                    or str(ev_payload.get("trigger") or "").lower() == "chapter"
                    or any(abs(trigger_ms - cs) <= 800 for cs in chapter_starts)
                )
                if not _is_transition_whoosh_allowed(
                    scope=transition_whoosh_scope,
                    trigger_ms=trigger_ms,
                    opening_end_ms=opening_end_ms,
                    section=ev_section,
                    sections=sections,
                    is_chapter_boundary=is_ch_trans,
                ):
                    continue
            else:
                if not _is_overlay_sfx_allowed(
                    default_enabled=overlay_sfx_enabled,
                    trigger_ms=trigger_ms,
                    opening_end_ms=opening_end_ms,
                    section=ev_section,
                    sections=sections,
                ):
                    continue
                if density == "minimal" and kind not in MINIMAL_ALLOWED_KINDS:
                    continue

            resolved_companions: list[dict[str, Any]] = []
            for layer in companions:
                comp_trig = max(0, start_ms + int(layer.get("trigger_offset_ms", 0)))
                if duration_ms > 0 and comp_trig >= duration_ms:
                    continue
                resolved_companions.append(
                    {
                        "suffix": str(layer.get("suffix") or "__sub"),
                        "category": resolve_category(str(layer["category"])),
                        "trigger_ms": comp_trig,
                        "explicit_offset_ms": layer.get("explicit_offset_ms"),
                        "gain_db": float(layer["gain_db"]),
                        "vad_exempt": bool(layer.get("vad_exempt", True)),
                    }
                )

            candidates.append(
                {
                    "origin": "polish",
                    "trigger_source": "overlay_event",
                    "trigger_ref_id": str(ev.get("event_id") or f"ov_{start_ms}"),
                    "trigger_ms": trigger_ms,
                    "explicit_offset_ms": explicit_offset_ms,
                    "event_kind": kind,
                    "category": cat,
                    "gain_db": base_gain,
                    "vad_exempt": vad_exempt,
                    "priority": prio,
                    "companion_layers": resolved_companions,
                }
            )

    # 2. 消费 handoff.json 章节切点（仅在 overlay_spec 未已有同位置 chapterCard / frostedTitleCard 时补充）
    existing_chapter_times = [
        c["trigger_ms"]
        for c in candidates
        if c.get("event_kind") in ("chapterCard", "frostedTitleCard")
    ]
    for idx, ch in enumerate(handoff.get("chapters") or []):
        if not isinstance(ch, Mapping):
            continue
        start_ms = ch.get("start_ms")
        if not isinstance(start_ms, int) or start_ms <= 0:
            continue
        mapped_ch = _lookup_sfx_map_entry(
            sfx_event_map,
            ("chapter_start", "chapter"),
            default_offset=0,
            default_gain=-13.5,
        )
        if mapped_ch is not None:
            cat, ch_offset, ch_gain = mapped_ch
        elif use_style_defaults:
            cat, ch_offset, ch_gain = STYLE_OVERLAY_SFX_DEFAULTS["chapter_start"]
        else:
            cat = "chapter_chime" if idx % 2 == 0 else "ding_warm"
            ch_offset = 0
            ch_gain = -16.0

        ch_trigger_ms = max(0, start_ms + ch_offset)
        if duration_ms > 0 and ch_trigger_ms >= duration_ms:
            continue

        ch_section = str(ch["section"]) if ch.get("section") is not None else None
        ch_overlay_allowed = _is_overlay_sfx_allowed(
            default_enabled=overlay_sfx_enabled,
            trigger_ms=ch_trigger_ms,
            opening_end_ms=opening_end_ms,
            section=ch_section,
            sections=sections,
        )
        if transition_whoosh_scope == "none" and not ch_overlay_allowed:
            continue
        if (
            transition_whoosh_scope == "opening_only"
            and ch_trigger_ms >= opening_end_ms
            and not ch_overlay_allowed
        ):
            continue
        if any(abs(ch_trigger_ms - t) <= 600 for t in existing_chapter_times):
            continue

        candidates.append(
            {
                "origin": "polish",
                "trigger_source": "chapter_start",
                "trigger_ref_id": str(ch.get("id") or f"ch_{idx + 1}"),
                "trigger_ms": ch_trigger_ms,
                "category": cat,
                "gain_db": ch_gain,
                "priority": PRIORITY_MAP["chapter_start"],
            }
        )

    # 3. 消费已锁定的 broll_plan.json（仅 status == "locked" 且 assets_ready == True）
    if (
        isinstance(broll_plan, Mapping)
        and broll_plan.get("status") == "locked"
        and broll_plan.get("assets_ready", True) is True
        and density != "minimal"
    ):
        for slot in broll_plan.get("slots") or []:
            if not isinstance(slot, Mapping) or slot.get("enabled") is not True:
                continue
            start_ms = slot.get("start_ms")
            if not isinstance(start_ms, int) or start_ms < 0:
                continue
            if duration_ms > 0 and start_ms >= duration_ms:
                continue
            if (
                transition_whoosh_scope == "opening_only"
                and start_ms >= opening_end_ms
                and not _is_overlay_sfx_allowed(
                    default_enabled=overlay_sfx_enabled,
                    trigger_ms=start_ms,
                    opening_end_ms=opening_end_ms,
                    section=str(slot["section"]) if slot.get("section") is not None else None,
                    sections=sections,
                )
            ):
                continue
            sfx_cue = slot.get("sfx_cue") if isinstance(slot.get("sfx_cue"), Mapping) else {}
            raw_cat = str(sfx_cue.get("category") or "")
            if not raw_cat:
                mode = str(slot.get("mode") or "overlay")
                source_type = str(slot.get("source_type") or "")
                if source_type in ("webpage_proof", "screenshot", "playwright"):
                    raw_cat = "camera_shutter"
                elif mode == "cover":
                    raw_cat = "whoosh_soft"
                else:
                    raw_cat = "pop_soft"
            cat = resolve_category(raw_cat)
            base_gain = float(sfx_cue.get("gain_db", -19.0))
            candidates.append(
                {
                    "origin": "video-broll",
                    "trigger_source": "broll_in",
                    "trigger_ref_id": str(slot.get("slot_id") or f"br_{start_ms}"),
                    "trigger_ms": start_ms,
                    "category": cat,
                    "gain_db": base_gain,
                    "priority": PRIORITY_MAP["broll_in"],
                }
            )

    # 4. 跳切：默认静音！仅 energetic 档且相邻推近间隔 > 12000ms 允许轻风（并受 sections / transition_whoosh_scope 约束）
    if DENSITY_CONFIG[density]["allow_jump_cut"]:
        last_cut_ms = -999999
        for idx, cut in enumerate(handoff.get("cuts") or []):
            if not isinstance(cut, Mapping):
                continue
            kind = str(cut.get("kind") or "sentence_cut")
            if kind not in ("sentence_cut", "reorder"):
                continue
            tms = cut.get("timeline_ms")
            if not isinstance(tms, int) or tms <= 0:
                continue
            if duration_ms > 0 and tms >= duration_ms:
                continue
            cut_section = str(cut["section"]) if cut.get("section") is not None else None
            is_ch_cut = any(abs(tms - cs) <= 800 for cs in chapter_starts)
            if not _is_transition_whoosh_allowed(
                scope=transition_whoosh_scope,
                trigger_ms=tms,
                opening_end_ms=opening_end_ms,
                section=cut_section,
                sections=sections,
                is_chapter_boundary=is_ch_cut,
            ):
                continue
            if tms - last_cut_ms > 12000:
                candidates.append(
                    {
                        "origin": "polish",
                        "trigger_source": "cut_zoom",
                        "trigger_ref_id": f"cut_{idx}",
                        "trigger_ms": tms,
                        "category": "whoosh_fast",
                        "gain_db": -21.0,
                        "priority": PRIORITY_MAP["cut_zoom"],
                    }
                )
                last_cut_ms = tms

    return candidates


def _apply_anti_noise_rules(
    candidates: list[dict[str, Any]],
    *,
    density: str,
    duration_ms: int,
) -> list[dict[str, Any]]:
    """执行 400ms 冲突仲裁 + 最小冷却间隔 + 每分钟密度上限裁剪。"""
    if density == "off" or not candidates:
        return []

    cfg = DENSITY_CONFIG[density]
    min_spacing_ms = int(cfg["min_spacing_ms"])
    max_per_min = int(cfg["max_per_min"])

    # 步骤 A：按优先级降序做 400ms 冲突仲裁 + 最小冷却距离过滤
    ordered_by_prio = sorted(candidates, key=lambda c: (-c["priority"], c["trigger_ms"]))
    kept: list[dict[str, Any]] = []
    for cand in ordered_by_prio:
        t = cand["trigger_ms"]
        # 400ms 内已有更高优先级事件则直接淘汰；全局最小冷却 min_spacing_ms 同样生效
        if any(abs(t - existing["trigger_ms"]) < min_spacing_ms for existing in kept):
            continue
        kept.append(cand)

    # 步骤 B：按每分钟密度上限裁剪（保留最高优先级）
    max_total = max(1, int(round(max(duration_ms, 60000) / 60000.0 * max_per_min)))
    if len(kept) > max_total:
        kept = sorted(kept, key=lambda c: (-c["priority"], c["trigger_ms"]))[:max_total]

    kept.sort(key=lambda c: c["trigger_ms"])
    return kept


def _validate_with_layer1_contracts(plan: dict[str, Any], expected_schema: str = SCHEMA_SFX_PLAN) -> list[str]:
    """调用 Layer 1 `cutpoint_lab.contracts.validate_contract(...)` 校验 v1 或 v2 契约。"""
    try:
        from cutpoint_lab.contracts import validate_contract
    except ImportError:
        repo_src = Path(__file__).resolve().parents[2] / "src"
        if repo_src.is_dir() and str(repo_src) not in sys.path:
            sys.path.insert(0, str(repo_src))
        from cutpoint_lab.contracts import validate_contract

    return validate_contract(plan, expected_schema)


def _normalize_bgm_segments(
    bgm_segments: Sequence[Mapping[str, Any]] | None,
    bgm_block: Mapping[str, Any],
    *,
    bgm_mode: str | None = None,
) -> list[dict[str, Any]]:
    if bgm_segments is not None:
        normalized: list[dict[str, Any]] = []
        for idx, seg in enumerate(bgm_segments, start=1):
            if not isinstance(seg, Mapping):
                continue
            item = dict(seg)
            item.setdefault("segment_id", f"bgm_{idx:02d}")
            item["start_ms"] = max(0, int(item.get("start_ms", 0)))
            if item.get("end_ms") is not None:
                item["end_ms"] = int(item["end_ms"])
            item["track_path"] = str(item.get("track_path") or "")
            item["fade_in_ms"] = max(0, int(item.get("fade_in_ms", 800)))
            item["fade_out_ms"] = max(0, int(item.get("fade_out_ms", 1600)))
            normalized.append(item)
        return normalized

    if bgm_mode == "none":
        return []

    track_path = bgm_block.get("track_path")
    if bgm_block.get("enabled") and isinstance(track_path, str) and track_path.strip():
        seg_item: dict[str, Any] = {
            "segment_id": "bgm_01",
            "start_ms": max(0, int(bgm_block.get("start_ms", 0))) if isinstance(bgm_block.get("start_ms"), int) else 0,
            "end_ms": int(bgm_block["end_ms"]) if isinstance(bgm_block.get("end_ms"), int) else None,
            "track_path": track_path,
            "fade_in_ms": max(0, int(bgm_block.get("fade_in_ms", 800))),
            "fade_out_ms": max(0, int(bgm_block.get("fade_out_ms", 1600))),
            "loop": bool(bgm_block.get("loop", True)),
            "offset_ms": max(0, int(bgm_block.get("offset_ms", 0))),
        }
        if bgm_block.get("volume_db") is not None:
            seg_item["volume_db"] = float(bgm_block["volume_db"])
        if bgm_block.get("base_volume_db") is not None:
            seg_item["base_volume_db"] = float(bgm_block["base_volume_db"])
        if bgm_block.get("target_lufs") is not None:
            seg_item["target_lufs"] = float(bgm_block["target_lufs"])
        return [seg_item]
    return []


def _normalize_dry_windows(dry_windows: Sequence[Mapping[str, Any]] | None) -> list[dict[str, Any]]:
    if not dry_windows:
        return []
    out: list[dict[str, Any]] = []
    for win in dry_windows:
        if not isinstance(win, Mapping):
            continue
        s = max(0, int(win.get("start_ms", 0)))
        e = int(win.get("end_ms", 0))
        if e <= s:
            continue
        out.append(
            {
                "start_ms": s,
                "end_ms": e,
                "fade_ms": max(0, int(win.get("fade_ms", 200))),
            }
        )
    return out


def build_sfx_plan(
    handoff: Mapping[str, Any],
    *,
    overlay_spec: Mapping[str, Any] | None = None,
    broll_plan: Mapping[str, Any] | None = None,
    existing_plan: Mapping[str, Any] | None = None,
    managed_origins: set[str] | None = None,
    density: str = "standard",
    bgm: Mapping[str, Any] | None = None,
    assets_dir: Path | None = None,
    validate: bool = True,
    effective_plan: Mapping[str, Any] | None = None,
    style_audio: Mapping[str, Any] | None = None,
    sections: Mapping[str, Any] | None = None,
    bgm_segments: Sequence[Mapping[str, Any]] | None = None,
    dry_windows: Sequence[Mapping[str, Any]] | None = None,
    gain_mode: str | None = None,
    opening_end_ms: int | None = None,
    schema_version: str | None = None,
) -> dict[str, Any]:
    """生成并校验 `talkcut.sfx_plan/v1` 或 `talkcut.sfx_plan/v2` 契约对象，支持按 `origin` 幂等合并。

    - 传入 `effective_plan` / `style_audio` / `bgm_segments` / `dry_windows` / `gain_mode` 或
      `schema_version="talkcut.sfx_plan/v2"` 时，输出合法 `talkcut.sfx_plan/v2`；
    - 未传上述 v2 参数时，保持 `talkcut.sfx_plan/v1` 历史行为 100% 兼容。
    """
    if density not in DENSITY_CONFIG:
        raise ValueError(f"不支持的音效密度档位: {density!r}，可选 {sorted(DENSITY_CONFIG)}")

    # 合并 effective_plan["audio"] 与显式 style_audio，并透传 sections（opening/body）覆盖策略与 sfx_event_map
    resolved_audio: dict[str, Any] = {}
    if isinstance(effective_plan, Mapping):
        ep_defaults = effective_plan.get("defaults") if isinstance(effective_plan.get("defaults"), Mapping) else {}
        if isinstance(ep_defaults.get("audio"), Mapping):
            resolved_audio.update(dict(ep_defaults["audio"]))
        if isinstance(effective_plan.get("audio"), Mapping):
            resolved_audio.update(dict(effective_plan["audio"]))
    if isinstance(style_audio, Mapping):
        resolved_audio.update(dict(style_audio))

    sfx_event_map: Mapping[str, Any] | None = (
        resolved_audio.get("sfx_event_map")
        if isinstance(resolved_audio.get("sfx_event_map"), Mapping)
        else None
    )

    resolved_sections: Mapping[str, Any] | None = None
    if isinstance(sections, Mapping):
        resolved_sections = sections
    elif isinstance(effective_plan, Mapping) and isinstance(effective_plan.get("sections"), Mapping):
        resolved_sections = effective_plan["sections"]

    emit_v2 = (
        effective_plan is not None
        or style_audio is not None
        or resolved_sections is not None
        or bgm_segments is not None
        or dry_windows is not None
        or gain_mode is not None
        or (isinstance(schema_version, str) and schema_version.strip() in (SCHEMA_SFX_PLAN_V2, "sfx_plan/v2"))
    )

    overlay_sfx_enabled = bool(resolved_audio.get("overlay_sfx_enabled", True))
    transition_whoosh_scope = str(resolved_audio.get("transition_whoosh_scope") or "all")
    if transition_whoosh_scope not in VALID_WHOOSH_SCOPES:
        raise ValueError(
            f"不支持的 transition_whoosh_scope: {transition_whoosh_scope!r}，可选 {sorted(VALID_WHOOSH_SCOPES)}"
        )

    resolved_assets_dir = assets_dir or (Path(__file__).resolve().parent / "assets")
    manifest = load_core_manifest(resolved_assets_dir)

    project_id = str(handoff.get("project_id") or "unknown-project")
    cut_name = str(handoff.get("cut_name") or "default")
    edited = handoff.get("edited") if isinstance(handoff.get("edited"), Mapping) else {}
    source = handoff.get("source") if isinstance(handoff.get("source"), Mapping) else {}
    duration_ms = int(edited.get("duration_ms") or source.get("duration_ms") or 60000)

    resolved_opening_end_ms = _resolve_opening_end_ms(
        handoff,
        duration_ms,
        opening_end_ms=opening_end_ms,
        effective_plan=effective_plan,
        style_audio=resolved_audio,
    )

    speech_intervals = _extract_speech_intervals(handoff)
    raw_candidates = _collect_candidates(
        handoff=handoff,
        overlay_spec=overlay_spec,
        broll_plan=broll_plan,
        density=density,
        duration_ms=duration_ms,
        overlay_sfx_enabled=overlay_sfx_enabled,
        transition_whoosh_scope=transition_whoosh_scope,
        opening_end_ms=resolved_opening_end_ms,
        sections=resolved_sections,
        sfx_event_map=sfx_event_map,
    )

    # 确定本次负责重算的 origin 集合（用于按 origin 幂等合并）
    active_origins = set(managed_origins) if managed_origins is not None else {"polish"}
    if broll_plan is not None:
        active_origins.add("video-broll")

    # 仅保留属于 active_origins 且未越出片长的有效候选（防止越界事件占用密度配额）
    scoped_candidates = [
        c
        for c in raw_candidates
        if c["origin"] in active_origins and 0 <= int(c["trigger_ms"]) < duration_ms
    ]
    selected = _apply_anti_noise_rules(scoped_candidates, density=density, duration_ms=duration_ms)

    # 组装新事件（含 t_hit_ms 峰点对齐 / 显式起音前置偏移 + vad_exempt 豁免 + 双层冲击辅音展开）
    def _materialize_sfx_event(
        *,
        origin: str,
        trigger_source: str,
        trigger_ref_id: str,
        trigger_ms: int,
        category: str,
        base_gain_db: float,
        vad_exempt: bool,
        explicit_offset_ms: int | None = None,
        parent_ref_id: str | None = None,
        layer_role: str = "primary",
    ) -> dict[str, Any]:
        asset_obj, meta = _build_asset_ref(category, manifest, resolved_assets_dir)
        t_hit_ms = int(meta["t_hit_ms"])
        offset_ms = int(explicit_offset_ms) if explicit_offset_ms is not None else -t_hit_ms
        play_at_ms = max(0, int(trigger_ms) + offset_ms)

        eff_vad_exempt = bool(vad_exempt) or (category in IMPACT_CATEGORIES)
        gain_db = float(base_gain_db)
        vad_ducked = False
        if not eff_vad_exempt and _is_in_active_speech(int(trigger_ms), speech_intervals):
            gain_db = round(gain_db - 3.0, 2)
            vad_ducked = True

        ev_obj: dict[str, Any] = {
            "sfx_id": "",  # 合并后统一分配唯一 ID
            "enabled": True,
            "origin": origin,
            "trigger_source": trigger_source,
            "trigger_ref_id": trigger_ref_id,
            "trigger_ms": int(trigger_ms),
            "offset_ms": offset_ms,
            "play_at_ms": play_at_ms,
            "category": category,
            "vad_exempt": eff_vad_exempt,
            "vad_ducked": vad_ducked,
            "layer_role": layer_role,
            "asset": asset_obj,
            "envelope": {
                "gain_db": gain_db,
                "rate": 1.0,
                "t_hit_ms": t_hit_ms,
                "trim_start_ms": 0,
                "trim_end_ms": int(meta["duration_ms"]),
                "raw_duration_ms": int(meta["duration_ms"]),
                "effective_tail_ms": int(meta["effective_tail_ms"]),
                "fade_in_ms": 0,
                "fade_out_ms": 35,
                "pan": 0.0,
            },
        }
        if parent_ref_id is not None:
            ev_obj["parent_ref_id"] = parent_ref_id
        return ev_obj

    new_events: list[dict[str, Any]] = []
    for cand in selected:
        base_ref = str(cand["trigger_ref_id"])
        new_events.append(
            _materialize_sfx_event(
                origin=str(cand["origin"]),
                trigger_source=str(cand["trigger_source"]),
                trigger_ref_id=base_ref,
                trigger_ms=int(cand["trigger_ms"]),
                category=str(cand["category"]),
                base_gain_db=float(cand["gain_db"]),
                vad_exempt=bool(cand.get("vad_exempt", False)),
                explicit_offset_ms=cand.get("explicit_offset_ms"),
                layer_role="primary",
            )
        )
        for comp in cand.get("companion_layers") or []:
            suffix = str(comp.get("suffix") or "__sub")
            new_events.append(
                _materialize_sfx_event(
                    origin=str(cand["origin"]),
                    trigger_source=str(cand["trigger_source"]),
                    trigger_ref_id=f"{base_ref}{suffix}",
                    trigger_ms=int(comp["trigger_ms"]),
                    category=str(comp["category"]),
                    base_gain_db=float(comp["gain_db"]),
                    vad_exempt=bool(comp.get("vad_exempt", True)),
                    explicit_offset_ms=comp.get("explicit_offset_ms"),
                    parent_ref_id=base_ref,
                    layer_role="sub_layer",
                )
            )

    # 按 origin 幂等合并：保留 existing_plan 中不属于 active_origins 的事件（如 manual / 未重跑的 video-broll）
    preserved_events: list[dict[str, Any]] = []
    if isinstance(existing_plan, Mapping):
        for old_ev in existing_plan.get("events") or []:
            if not isinstance(old_ev, Mapping):
                continue
            old_origin = str(old_ev.get("origin") or "manual")
            if old_origin not in active_origins:
                preserved_events.append(dict(old_ev))

    merged_events = preserved_events + new_events
    merged_events.sort(key=lambda e: (int(e.get("play_at_ms", 0)), str(e.get("origin", ""))))

    # 分配唯一且确定性的 sfx_id（保留已有非冲突 ID，其余按序生成）
    used_ids: set[str] = set()
    seq = 1
    for ev in merged_events:
        existing_id = str(ev.get("sfx_id") or "").strip()
        if existing_id and existing_id not in used_ids:
            used_ids.add(existing_id)
            continue
        while f"sfx_{seq:02d}" in used_ids:
            seq += 1
        ev["sfx_id"] = f"sfx_{seq:02d}"
        used_ids.add(ev["sfx_id"])
        seq += 1

    bgm_cfg = dict(bgm) if isinstance(bgm, Mapping) else {}
    bgm_track = bgm_cfg.get("track_path")
    bgm_block = {
        "enabled": bool(bgm_cfg.get("enabled", bool(bgm_track))),
        "track_path": bgm_track,
        "track_sha256": bgm_cfg.get("track_sha256"),
        "offset_ms": int(bgm_cfg.get("offset_ms", 0)),
        "loop": bool(bgm_cfg.get("loop", True)),
        "target_lufs": float(bgm_cfg.get("target_lufs", -32.0)),
        "base_volume_db": float(bgm_cfg.get("base_volume_db", -20.0)),
        "fade_in_ms": int(bgm_cfg.get("fade_in_ms", 800)),
        "fade_out_ms": int(bgm_cfg.get("fade_out_ms", 1600)),
        "sidechain_ducking": {
            "enabled": bool(bgm_cfg.get("sidechain_ducking", {}).get("enabled", True))
            if isinstance(bgm_cfg.get("sidechain_ducking"), Mapping)
            else True,
            "threshold_db": -34.0,
            "ratio": 2.5,
            "attack_ms": 20,
            "release_ms": 350,
            "makeup_db": 0.0,
            "knee_db": 4.0,
        },
    }

    if emit_v2:
        raw_gm = gain_mode or resolved_audio.get("gain_mode") or resolved_audio.get("ducking_mode")
        resolved_gain_mode = str(raw_gm) if isinstance(raw_gm, str) and raw_gm in VALID_GAIN_MODES else "static"
        bgm_mode = str(resolved_audio.get("bgm_mode") or "") or None
        normalized_segments = _normalize_bgm_segments(bgm_segments, bgm_block, bgm_mode=bgm_mode)
        normalized_dry = _normalize_dry_windows(dry_windows)

        target_lufs = float(resolved_audio.get("target_lufs", -16.0))
        target_lufs = max(-24.0, min(-9.0, target_lufs))
        true_peak_dbtp = float(resolved_audio.get("true_peak_dbtp", -1.0))
        if true_peak_dbtp > -0.5:
            true_peak_dbtp = -1.0
        raw_outro = resolved_audio.get("outro_fade_sec")
        if raw_outro is None:
            raw_outro = resolved_audio.get("outro_fade_s", 1.2)
        outro_fade_sec = max(0.0, float(raw_outro))

        plan = {
            "schema": SCHEMA_SFX_PLAN_V2,
            "schema_version": SCHEMA_SFX_PLAN_V2,
            "project_id": project_id,
            "cut_name": cut_name,
            "enabled": density != "off" or bool(normalized_segments) or bool(merged_events),
            "density": density,
            "gain_mode": resolved_gain_mode,
            "bgm_segments": normalized_segments,
            "dry_windows": normalized_dry,
            "target_lufs": target_lufs,
            "true_peak_dbtp": true_peak_dbtp,
            "outro_fade_sec": outro_fade_sec,
            "style_audio_applied": {
                "overlay_sfx_enabled": overlay_sfx_enabled,
                "transition_whoosh_scope": transition_whoosh_scope,
                "opening_end_ms": resolved_opening_end_ms,
                "bgm_mode": bgm_mode,
                "sfx_event_map": dict(sfx_event_map) if isinstance(sfx_event_map, Mapping) else {},
                "sections_applied": sorted(resolved_sections.keys()) if isinstance(resolved_sections, Mapping) else [],
            },
            "master_limits": {
                "target_lufs": target_lufs,
                "max_true_peak_dbtp": true_peak_dbtp,
                "sfx_master_gain_db": -6.0,
                "min_event_spacing_ms": int(DENSITY_CONFIG[density]["min_spacing_ms"]),
                "max_concurrent_sfx": 2,
            },
            "bgm": bgm_block,
            "events": merged_events,
            "post_mix_verification": {
                "verified": False,
                "measured_lufs": None,
                "measured_true_peak_dbtp": None,
                "clipped_events": 0,
                "phone_audibility_warnings": [],
            },
        }
        expected_schema = SCHEMA_SFX_PLAN_V2
    else:
        plan = {
            "schema_version": SCHEMA_SFX_PLAN,
            "project_id": project_id,
            "cut_name": cut_name,
            "enabled": density != "off" or bgm_block["enabled"],
            "density": density,
            "master_limits": {
                "target_lufs": -16.0,
                "max_true_peak_dbtp": -3.0,
                "pre_encode_limiter_dbtp": -3.5,
                "sfx_master_gain_db": -6.0,
                "min_event_spacing_ms": int(DENSITY_CONFIG[density]["min_spacing_ms"]),
                "max_concurrent_sfx": 2,
            },
            "bgm": bgm_block,
            "events": merged_events,
            "post_mix_verification": {
                "verified": False,
                "measured_lufs": None,
                "measured_true_peak_dbtp": None,
                "clipped_events": 0,
                "phone_audibility_warnings": [],
            },
        }
        expected_schema = SCHEMA_SFX_PLAN

    if validate:
        errors = _validate_with_layer1_contracts(plan, expected_schema)
        if errors:
            raise ValueError("sfx_plan.json 契约校验失败: " + "; ".join(errors))

    return plan
