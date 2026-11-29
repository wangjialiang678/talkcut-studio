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
from collections.abc import Mapping
from pathlib import Path
from typing import Any

try:
    from .synth_pack import CORE_SFX_IDS, load_core_manifest
except ImportError:
    from synth_pack import CORE_SFX_IDS, load_core_manifest  # type: ignore[no-redef]


SCHEMA_SFX_PLAN = "talkcut.sfx_plan/v1"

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
MINIMAL_ALLOWED_KINDS: frozenset[str] = frozenset({"slam", "stamp", "chapterCard", "chapter_start", "qaCard"})

# overlay kind → 默认拟音类目与触发偏移（ms）
OVERLAY_KIND_TO_SFX: dict[str, tuple[str, int, float]] = {
    "slam": ("stamp_thud", 100, -12.0),
    "stamp": ("stamp_thud", 90, -13.0),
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


def _collect_candidates(
    *,
    handoff: Mapping[str, Any],
    overlay_spec: Mapping[str, Any] | None,
    broll_plan: Mapping[str, Any] | None,
    density: str,
) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []

    # 1. 消费 overlay_spec.json 事件
    if isinstance(overlay_spec, Mapping):
        for ev in overlay_spec.get("events") or []:
            if not isinstance(ev, Mapping):
                continue
            kind = str(ev.get("kind") or "")
            if kind in ("wordKaraoke", "jumpCutZoom", "kenBurns"):
                # 逐词卡拉OK与常规跳切默认静音
                continue
            if density == "minimal" and kind not in MINIMAL_ALLOWED_KINDS:
                continue
            start_ms = ev.get("start_ms")
            if not isinstance(start_ms, int) or start_ms < 0:
                continue

            hint = ev.get("sfx_cue_hint") if isinstance(ev.get("sfx_cue_hint"), Mapping) else None
            if hint and hint.get("sfx_category"):
                cat = resolve_category(str(hint["sfx_category"]))
                hint_offset = int(hint.get("offset_ms", 0))
                base_gain = float(hint.get("gain_db", -16.0))
            elif kind in OVERLAY_KIND_TO_SFX:
                cat, hint_offset, base_gain = OVERLAY_KIND_TO_SFX[kind]
            else:
                continue

            # equation 多步骤或 dataCounter 特殊处理
            trigger_ms = max(0, start_ms + hint_offset)
            candidates.append(
                {
                    "origin": "polish",
                    "trigger_source": "overlay_event",
                    "trigger_ref_id": str(ev.get("event_id") or f"ov_{start_ms}"),
                    "trigger_ms": trigger_ms,
                    "category": cat,
                    "gain_db": base_gain,
                    "priority": PRIORITY_MAP.get(kind, 50),
                }
            )

    # 2. 消费 handoff.json 章节切点（仅在 overlay_spec 未已有同位置 chapterCard 时补充）
    existing_chapter_times = [c["trigger_ms"] for c in candidates if c["priority"] >= 88]
    for idx, ch in enumerate(handoff.get("chapters") or []):
        if not isinstance(ch, Mapping):
            continue
        start_ms = ch.get("start_ms")
        if not isinstance(start_ms, int) or start_ms <= 0:
            continue
        if any(abs(start_ms - t) <= 600 for t in existing_chapter_times):
            continue
        cat = "chapter_chime" if idx % 2 == 0 else "ding_warm"
        candidates.append(
            {
                "origin": "polish",
                "trigger_source": "chapter_start",
                "trigger_ref_id": str(ch.get("id") or f"ch_{idx + 1}"),
                "trigger_ms": start_ms,
                "category": cat,
                "gain_db": -16.0,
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

    # 4. 跳切：默认静音！仅 energetic 档且相邻推近间隔 > 12000ms 允许轻风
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


def _validate_with_layer1_contracts(plan: dict[str, Any]) -> list[str]:
    """调用 Layer 1 `cutpoint_lab.contracts.validate_contract(..., SCHEMA_SFX_PLAN)` 校验。"""
    try:
        from cutpoint_lab.contracts import SCHEMA_SFX_PLAN as CANONICAL_SCHEMA, validate_contract
    except ImportError:
        repo_src = Path(__file__).resolve().parents[2] / "src"
        if repo_src.is_dir() and str(repo_src) not in sys.path:
            sys.path.insert(0, str(repo_src))
        from cutpoint_lab.contracts import SCHEMA_SFX_PLAN as CANONICAL_SCHEMA, validate_contract

    return validate_contract(plan, CANONICAL_SCHEMA)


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
) -> dict[str, Any]:
    """生成并校验 `talkcut.sfx_plan/v1` 契约对象，支持按 `origin` 幂等合并。"""
    if density not in DENSITY_CONFIG:
        raise ValueError(f"不支持的音效密度档位: {density!r}，可选 {sorted(DENSITY_CONFIG)}")

    resolved_assets_dir = assets_dir or (Path(__file__).resolve().parent / "assets")
    manifest = load_core_manifest(resolved_assets_dir)

    project_id = str(handoff.get("project_id") or "unknown-project")
    cut_name = str(handoff.get("cut_name") or "default")
    edited = handoff.get("edited") if isinstance(handoff.get("edited"), Mapping) else {}
    duration_ms = int(edited.get("duration_ms") or 60000)

    speech_intervals = _extract_speech_intervals(handoff)
    raw_candidates = _collect_candidates(
        handoff=handoff,
        overlay_spec=overlay_spec,
        broll_plan=broll_plan,
        density=density,
    )

    # 确定本次负责重算的 origin 集合（用于按 origin 幂等合并）
    active_origins = set(managed_origins) if managed_origins is not None else {"polish"}
    if broll_plan is not None:
        active_origins.add("video-broll")

    # 仅保留属于 active_origins 的新候选
    scoped_candidates = [c for c in raw_candidates if c["origin"] in active_origins]
    selected = _apply_anti_noise_rules(scoped_candidates, density=density, duration_ms=duration_ms)

    # 组装新事件（含 t_hit_ms 峰点对齐与 VAD 人声 -3dB 退让）
    new_events: list[dict[str, Any]] = []
    for cand in selected:
        asset_obj, meta = _build_asset_ref(cand["category"], manifest, resolved_assets_dir)
        t_hit_ms = int(meta["t_hit_ms"])
        offset_ms = -t_hit_ms
        play_at_ms = max(0, int(cand["trigger_ms"]) + offset_ms)

        gain_db = float(cand["gain_db"])
        vad_ducked = False
        if cand["category"] not in IMPACT_CATEGORIES and _is_in_active_speech(cand["trigger_ms"], speech_intervals):
            gain_db = round(gain_db - 3.0, 2)
            vad_ducked = True

        new_events.append(
            {
                "sfx_id": "",  # 合并后统一分配唯一 ID
                "enabled": True,
                "origin": cand["origin"],
                "trigger_source": cand["trigger_source"],
                "trigger_ref_id": cand["trigger_ref_id"],
                "trigger_ms": int(cand["trigger_ms"]),
                "offset_ms": offset_ms,
                "play_at_ms": play_at_ms,
                "category": cand["category"],
                "vad_ducked": vad_ducked,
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

    plan: dict[str, Any] = {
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

    if validate:
        errors = _validate_with_layer1_contracts(plan)
        if errors:
            raise ValueError("sfx_plan.json 契约校验失败: " + "; ".join(errors))

    return plan
