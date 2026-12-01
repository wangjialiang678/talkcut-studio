"""物理多机位确定性导播状态机、Paper Edit 桥接、跳切遮罩与执行片段编译器（Layer 1 纯 stdlib）。

架构职责：
- 严格区分 `source` / `session` / `output` 三套时间坐标；
- 支持从 TalkCut `handoff.json`（含 `source_spans[]` 与 `prep` `source_time_map`）桥接至多机位导播，
  精确识别所有 Paper Edit 内部跳切缝 `splices[]`；
- 确定性导播优先级：`隐私与机位可用性 > 人工锁镜 > 跳切遮罩 > 双人抢话 > 稳定主讲 > 呼吸切镜 > 保持当前`；
- 将逻辑 `Shot` 自动拆分为满足 ① Paper Edit span、② 分卷边界、③ 漂移误差预算的 `pieces[]` 执行单元；
- 输出严格通过 `talkcut.multicam_plan/v1` 契约校验的 `multicam_plan.json`，并支持 `apply_shot_override`。
"""

from __future__ import annotations

import copy
import math
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from ..contracts import (
    SCHEMA_MULTICAM_PLAN,
    SCHEMA_MULTICAM_SYNC,
    atomic_write_json,
    canonical_sha256,
    validate_contract,
)
from .activity import ActivitySegment, extract_speaker_activity
from .privacy import get_forbidden_reaction_ranges, scan_redaction_candidates
from .timebase import (
    clamp_source_window,
    interpolate_offset_us,
    is_interval_overlapping_any,
    max_piece_duration_for_drift_budget,
    resolve_angle_clip_at_session,
)

_ROLE_SPEAKER_PRIORITY = {
    "host": 0,
    "guest": 1,
    "speaker_close": 2,
    "aux": 3,
    "alternate": 4,
    "detail": 5,
    "wide": 99,
}

_VALID_PACKAGE_MODES = frozenset({"trusted-edit", "sanitized"})


@dataclass(frozen=True)
class MulticamDirectorPolicy:
    """物理多机位确定性导播策略参数（全部毫秒整数 / 安全阈值）。"""

    min_shot_ms: int = 2500
    hard_min_shot_ms: int = 1200
    confirm_ms: int = 450
    short_backchannel_ms: int = 1000
    overlap_confirm_ms: int = 300
    max_single_shot_ms: int = 16000
    breather_ms: int = 3000
    opening_wide_ms: int = 3000
    closing_wide_ms: int = 3000
    l_cut_lead_ms: int = 200
    j_cut_lag_ms: int = 250
    hide_jumpcuts: bool = True
    reaction_bridge: bool = False
    max_drift_piece_error_ms: float = 12.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class _OutputSpan:
    span_index: int
    session_start_ms: int
    session_end_ms: int
    output_start_ms: int
    output_end_ms: int
    speed: float = 1.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "span_index": int(self.span_index),
            "session_start_ms": int(self.session_start_ms),
            "session_end_ms": int(self.session_end_ms),
            "source_start_ms": int(self.session_start_ms),
            "source_end_ms": int(self.session_end_ms),
            "out_start_ms": int(self.output_start_ms),
            "out_end_ms": int(self.output_end_ms),
            "output_start_ms": int(self.output_start_ms),
            "output_end_ms": int(self.output_end_ms),
            "speed": round(float(self.speed), 6),
        }


@dataclass
class _OutActivity:
    output_start_ms: int
    output_end_ms: int
    speaker_id: str | None
    state: str
    confidence: float

    @property
    def duration_ms(self) -> int:
        return max(0, self.output_end_ms - self.output_start_ms)


@dataclass
class _DraftShot:
    output_start_ms: int
    output_end_ms: int
    camera_id: str
    sync_mode: str = "locked"
    cut_type: str = "speaker"
    locked_by_human: bool = False
    active_speaker_id: str | None = None
    reason_code: str = "active_speaker"
    reason_text: str = ""
    hides_splice_ms: int | None = None
    j_l_cut_ms: int = 0
    borrowed_session_start_ms: int | None = None
    borrowed_session_end_ms: int | None = None
    is_gap_black: bool = False

    @property
    def duration_ms(self) -> int:
        return max(0, self.output_end_ms - self.output_start_ms)


# ============ Paper Edit 桥接与三坐标投影 ============


def _extract_source_time_map(handoff: Mapping[str, Any] | None) -> list[Mapping[str, Any]]:
    """从 handoff（支持顶层 `source_time_map` 或 `source.source_time_map`）提取 prep 时间映射表。"""

    if not isinstance(handoff, Mapping):
        return []
    raw = handoff.get("source_time_map")
    if not raw and isinstance(handoff.get("source"), Mapping):
        raw = handoff["source"].get("source_time_map")
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return []
    return [item for item in raw if isinstance(item, Mapping)]


def _parse_time_map_entries(
    time_map: Sequence[Mapping[str, Any]],
) -> list[tuple[int, int, int, int]]:
    entries: list[tuple[int, int, int, int]] = []
    for item in time_map:
        if not isinstance(item, Mapping):
            continue
        ps = int(item.get("prepped_start_ms", item.get("trimmed_start_ms", 0)))
        pe = int(item.get("prepped_end_ms", item.get("trimmed_end_ms", 0)))
        rs = int(item.get("raw_start_ms", item.get("original_start_ms", 0)))
        re_ = int(item.get("raw_end_ms", item.get("original_end_ms", 0)))
        if pe > ps and re_ > rs:
            entries.append((ps, pe, rs, re_))
    entries.sort(key=lambda x: (x[0], x[1]))
    return entries


def _map_prepped_range_via_time_map(
    prepped_s: int,
    prepped_e: int,
    time_map: Sequence[Mapping[str, Any]],
) -> list[tuple[int, int, int, int]]:
    """通过 prep 死区时间映射将 prepped 区间展开为若干 `(prepped_sub_s, prepped_sub_e, raw_s, raw_e)`。"""

    entries = _parse_time_map_entries(time_map)
    if not entries:
        return [(prepped_s, prepped_e, prepped_s, prepped_e)]

    mapped: list[tuple[int, int, int, int]] = []
    for ps, pe, rs, re_ in entries:
        ov_s = max(prepped_s, ps)
        ov_e = min(prepped_e, pe)
        if ov_e <= ov_s:
            continue
        scale = (re_ - rs) / float(max(1, pe - ps))
        raw_s = rs + int(round((ov_s - ps) * scale))
        raw_e = max(raw_s + 1, rs + int(round((ov_e - ps) * scale)))
        mapped.append((ov_s, ov_e, raw_s, raw_e))

    return mapped or [(prepped_s, prepped_e, prepped_s, prepped_e)]


def _transcript_has_session_coords(transcript: Any) -> bool:
    """判断转写对象是否已显式携带 `session_start_ms`（若仅含 `start_ms` 则处于 prep 坐标）。"""

    if transcript is None:
        return False
    items: Sequence[Any]
    if isinstance(transcript, Mapping):
        items = transcript.get("segments") or transcript.get("words") or []
    elif isinstance(transcript, Sequence) and not isinstance(transcript, (str, bytes)):
        items = transcript
    else:
        return False
    for item in items:
        if isinstance(item, Mapping) and item.get("session_start_ms") is not None:
            return True
    return False


def _remap_redaction_zones_via_time_map(
    zones: Sequence[Mapping[str, Any]],
    time_map: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """将 prep 坐标系下扫描出的敏感红区映射回真实原始 `session` 坐标（跨越死区缝时自动拆分）。"""

    entries = _parse_time_map_entries(time_map)
    if not entries or not zones:
        return [copy.deepcopy(dict(z)) for z in zones]

    remapped_zones: list[dict[str, Any]] = []
    used_ids: set[str] = set()

    def _alloc_zone_id(base_id: str, split_idx: int | None) -> str:
        cand = base_id if split_idx is None else f"{base_id}_p{split_idx}"
        if cand not in used_ids:
            used_ids.add(cand)
            return cand
        k = 2
        while f"{cand}_{k}" in used_ids:
            k += 1
        final_id = f"{cand}_{k}"
        used_ids.add(final_id)
        return final_id

    for raw_zone in zones:
        if not isinstance(raw_zone, Mapping):
            continue
        zs = int(raw_zone.get("session_start_ms", 0))
        ze = int(raw_zone.get("session_end_ms", 0))
        if ze <= zs:
            continue

        raw_pieces: list[tuple[int, int]] = []
        for ps, pe, rs, re_ in entries:
            ov_s = max(zs, ps)
            ov_e = min(ze, pe)
            if ov_e <= ov_s:
                continue
            scale = (re_ - rs) / float(max(1, pe - ps))
            mapped_s = max(0, rs + int(round((ov_s - ps) * scale)))
            mapped_e = max(mapped_s + 1, rs + int(round((ov_e - ps) * scale)))
            if raw_pieces and mapped_s <= raw_pieces[-1][1]:
                raw_pieces[-1] = (raw_pieces[-1][0], max(raw_pieces[-1][1], mapped_e))
            else:
                raw_pieces.append((mapped_s, mapped_e))

        if not raw_pieces:
            # 极端边界兜底：若区间略超出映射表首尾，按最近端偏移平移，绝不悄悄丢弃红区
            if ze <= entries[0][0]:
                shift = entries[0][2] - entries[0][0]
            else:
                shift = entries[-1][3] - entries[-1][1]
            ms = max(0, zs + shift)
            me = max(ms + 1, ze + shift)
            raw_pieces = [(ms, me)]

        base_id = str(raw_zone.get("zone_id") or f"red_{len(remapped_zones) + 1:02d}")
        is_split = len(raw_pieces) > 1
        for p_idx, (ms, me) in enumerate(raw_pieces, start=1):
            z_copy = copy.deepcopy(dict(raw_zone))
            z_copy["zone_id"] = _alloc_zone_id(base_id, p_idx if is_split else None)
            z_copy["session_start_ms"] = int(ms)
            z_copy["session_end_ms"] = int(me)
            remapped_zones.append(z_copy)

    remapped_zones.sort(key=lambda z: (int(z["session_start_ms"]), int(z["session_end_ms"]), str(z["zone_id"])))
    return remapped_zones


def _remap_activity_segments_via_time_map(
    segments: Sequence[ActivitySegment],
    time_map: Sequence[Mapping[str, Any]],
    *,
    session_duration_ms: int,
) -> list[ActivitySegment]:
    """将 prep 坐标系下基于转写提取的 `ActivitySegment` 映射回真实 `session` 坐标（死区缝自动拆分并补静默）。"""

    entries = _parse_time_map_entries(time_map)
    if not entries or not segments:
        return list(segments)
    if all(seg.state == "unknown" and seg.speaker_id is None for seg in segments):
        return [
            ActivitySegment(
                session_start_ms=0,
                session_end_ms=max(1, int(session_duration_ms)),
                speaker_id=None,
                state="unknown",
                confidence=0.0,
                energies={},
            )
        ]

    mapped_raw: list[ActivitySegment] = []
    for seg in segments:
        s0 = int(seg.session_start_ms)
        s1 = int(seg.session_end_ms)
        if s1 <= s0:
            continue
        for ps, pe, rs, re_ in entries:
            ov_s = max(s0, ps)
            ov_e = min(s1, pe)
            if ov_e <= ov_s:
                continue
            scale = (re_ - rs) / float(max(1, pe - ps))
            raw_s = max(0, rs + int(round((ov_s - ps) * scale)))
            raw_e = max(raw_s + 1, rs + int(round((ov_e - ps) * scale)))
            mapped_raw.append(
                ActivitySegment(
                    session_start_ms=raw_s,
                    session_end_ms=raw_e,
                    speaker_id=seg.speaker_id,
                    state=seg.state,
                    confidence=seg.confidence,
                    energies=dict(seg.energies),
                )
            )

    if not mapped_raw:
        return list(segments)

    mapped_raw.sort(key=lambda seg: (seg.session_start_ms, seg.session_end_ms))
    total_ms = max(int(session_duration_ms), mapped_raw[-1].session_end_ms)

    filled: list[ActivitySegment] = []
    cursor = 0
    for seg in mapped_raw:
        cur_s = max(cursor, seg.session_start_ms)
        if cur_s > cursor:
            filled.append(ActivitySegment(cursor, cur_s, None, "silence", 0.5, {}))
        if seg.session_end_ms > cur_s:
            if (
                filled
                and filled[-1].state == seg.state
                and filled[-1].speaker_id == seg.speaker_id
                and filled[-1].session_end_ms == cur_s
            ):
                prev = filled[-1]
                filled[-1] = ActivitySegment(
                    session_start_ms=prev.session_start_ms,
                    session_end_ms=seg.session_end_ms,
                    speaker_id=prev.speaker_id,
                    state=prev.state,
                    confidence=round(0.5 * (prev.confidence + seg.confidence), 4),
                    energies=prev.energies,
                )
            else:
                filled.append(
                    ActivitySegment(
                        session_start_ms=cur_s,
                        session_end_ms=seg.session_end_ms,
                        speaker_id=seg.speaker_id,
                        state=seg.state,
                        confidence=seg.confidence,
                        energies=dict(seg.energies),
                    )
                )
            cursor = seg.session_end_ms

    if cursor < total_ms:
        if filled and filled[-1].state == "silence" and filled[-1].speaker_id is None:
            prev = filled[-1]
            filled[-1] = ActivitySegment(prev.session_start_ms, total_ms, None, "silence", prev.confidence, {})
        else:
            filled.append(ActivitySegment(cursor, total_ms, None, "silence", 0.5, {}))
    return filled


def _build_output_spans_and_splices(
    sync_manifest: Mapping[str, Any],
    handoff: Mapping[str, Any] | None,
) -> tuple[list[_OutputSpan], list[dict[str, Any]], int]:
    """解析 `handoff.source_spans[]`（含 `prep` 时间映射）为连续输出区间与内部跳切缝。"""

    session_duration_ms = max(1, int((sync_manifest.get("master_clock") or {}).get("session_duration_ms", 1)))
    raw_spans = (handoff.get("source_spans") if isinstance(handoff, Mapping) else None) or []
    source_time_map = _extract_source_time_map(handoff)

    raw_pacing_speed: Any = None
    if isinstance(handoff, Mapping):
        pacing_obj = handoff.get("pacing")
        if isinstance(pacing_obj, Mapping) and pacing_obj.get("speed") is not None:
            raw_pacing_speed = pacing_obj.get("speed")
        elif handoff.get("pacing_speed") is not None:
            raw_pacing_speed = handoff.get("pacing_speed")
    default_speed = float(raw_pacing_speed) if raw_pacing_speed is not None else 1.0
    if default_speed <= 0:
        default_speed = 1.0

    spans: list[_OutputSpan] = []
    if raw_spans:
        cursor_out = 0
        for item in raw_spans:
            if not isinstance(item, Mapping):
                continue
            raw_s = item.get("session_start_ms", item.get("source_start_ms"))
            raw_e = item.get("session_end_ms", item.get("source_end_ms"))
            if raw_s is None or raw_e is None:
                continue
            s0 = max(0, int(round(float(raw_s))))
            s1 = max(0, int(round(float(raw_e))))
            if s1 <= s0:
                continue

            o_raw_s = item.get("output_start_ms", item.get("out_start_ms"))
            o_raw_e = item.get("output_end_ms", item.get("out_end_ms"))
            explicit_out_dur: int | None = None
            if o_raw_s is not None and o_raw_e is not None and int(round(float(o_raw_e))) > int(round(float(o_raw_s))):
                explicit_out_dur = max(1, int(round(float(o_raw_e))) - int(round(float(o_raw_s))))

            if item.get("speed") is not None and float(item["speed"]) > 0:
                spd = float(item["speed"])
            elif raw_pacing_speed is not None:
                spd = default_speed
            elif explicit_out_dur is not None:
                inferred = (s1 - s0) / float(explicit_out_dur)
                spd = round(inferred, 6) if abs(inferred - 1.0) > 0.02 else 1.0
            else:
                spd = 1.0
            if spd <= 0:
                spd = 1.0

            if explicit_out_dur is not None:
                out_dur_total = explicit_out_dur
            else:
                out_dur_total = max(1, int(round((s1 - s0) / spd)))

            if source_time_map and "session_start_ms" not in item:
                sub_maps = _map_prepped_range_via_time_map(s0, s1, source_time_map)
                total_prepped = max(1, sum(pe - ps for ps, pe, _, _ in sub_maps))
                rem_out = out_dur_total
                for idx_m, (ps, pe, rs, re_) in enumerate(sub_maps):
                    if idx_m == len(sub_maps) - 1:
                        sub_out_dur = max(1, rem_out)
                    else:
                        sub_out_dur = max(1, int(round(out_dur_total * (pe - ps) / float(total_prepped))))
                        rem_out = max(1, rem_out - sub_out_dur)
                    spans.append(
                        _OutputSpan(
                            span_index=len(spans),
                            session_start_ms=max(0, rs),
                            session_end_ms=max(rs + 1, re_),
                            output_start_ms=cursor_out,
                            output_end_ms=cursor_out + sub_out_dur,
                            speed=spd,
                        )
                    )
                    cursor_out += sub_out_dur
            else:
                spans.append(
                    _OutputSpan(
                        span_index=len(spans),
                        session_start_ms=s0,
                        session_end_ms=s1,
                        output_start_ms=cursor_out,
                        output_end_ms=cursor_out + out_dur_total,
                        speed=spd,
                    )
                )
                cursor_out += out_dur_total

    if not spans:
        default_out_dur = max(1, int(round(session_duration_ms / default_speed)))
        spans = [
            _OutputSpan(
                span_index=0,
                session_start_ms=0,
                session_end_ms=session_duration_ms,
                output_start_ms=0,
                output_end_ms=default_out_dur,
                speed=default_speed,
            )
        ]

    output_duration_ms = max(1, spans[-1].output_end_ms)

    splices: list[dict[str, Any]] = []
    for idx in range(1, len(spans)):
        prev_sp = spans[idx - 1]
        cur_sp = spans[idx]
        gap_ms = cur_sp.session_start_ms - prev_sp.session_end_ms
        if gap_ms > 200 or gap_ms < -200:
            splices.append(
                {
                    "splice_id": f"sp_{len(splices) + 1:02d}",
                    "output_ms": int(cur_sp.output_start_ms),
                    "prev_session_end_ms": int(prev_sp.session_end_ms),
                    "next_session_start_ms": int(cur_sp.session_start_ms),
                    "gap_removed_ms": int(gap_ms),
                    "same_speaker": False,
                    "hidden_by": None,
                }
            )
    return spans, splices, output_duration_ms


def _span_output_to_session(span: _OutputSpan, output_ms: int) -> int:
    out_dur = max(1, span.output_end_ms - span.output_start_ms)
    sess_dur = max(1, span.session_end_ms - span.session_start_ms)
    clamped = max(span.output_start_ms, min(span.output_end_ms, int(output_ms)))
    frac = (clamped - span.output_start_ms) / float(out_dur)
    return int(round(span.session_start_ms + frac * sess_dur))


def _output_interval_to_session_slices(
    out_s: int,
    out_e: int,
    spans: Sequence[_OutputSpan],
) -> list[tuple[int, int, int, int, float]]:
    """将输出区间 `[out_s, out_e)` 按 `spans` 拆分为 `(po_s, po_e, ps_s, ps_e, speed)` 列表。"""

    slices: list[tuple[int, int, int, int, float]] = []
    for sp in spans:
        ov_s = max(out_s, sp.output_start_ms)
        ov_e = min(out_e, sp.output_end_ms)
        if ov_e <= ov_s:
            continue
        ps_s = _span_output_to_session(sp, ov_s)
        ps_e = max(ps_s + 1, _span_output_to_session(sp, ov_e))
        slices.append((ov_s, ov_e, ps_s, ps_e, sp.speed))
    return slices


def _project_session_range_to_output(
    sess_s: int,
    sess_e: int,
    spans: Sequence[_OutputSpan],
) -> list[tuple[int, int]]:
    """将 `session` 坐标区间投影到 `output` 坐标（可能映射到 0/1/多个输出片段）。"""

    out_ranges: list[tuple[int, int]] = []
    for sp in spans:
        ov_s = max(sess_s, sp.session_start_ms)
        ov_e = min(sess_e, sp.session_end_ms)
        if ov_e <= ov_s:
            continue
        sess_dur = max(1, sp.session_end_ms - sp.session_start_ms)
        out_dur = max(1, sp.output_end_ms - sp.output_start_ms)
        po_s = sp.output_start_ms + int(round((ov_s - sp.session_start_ms) * out_dur / float(sess_dur)))
        po_e = sp.output_start_ms + int(round((ov_e - sp.session_start_ms) * out_dur / float(sess_dur)))
        po_s = max(sp.output_start_ms, min(sp.output_end_ms - 1, po_s))
        po_e = max(po_s + 1, min(sp.output_end_ms, po_e))
        out_ranges.append((po_s, po_e))
    return out_ranges


def _extract_and_project_chapters(
    handoff: Mapping[str, Any] | None,
    spans: Sequence[_OutputSpan],
    output_duration_ms: int,
    source_time_map: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """从输入 Paper Edit handoff 提取章节并重映射/钳位到多机位输出时间轴 `[0, output_duration_ms]`。"""

    if not isinstance(handoff, Mapping):
        return []
    raw_chapters = handoff.get("chapters")
    if not isinstance(raw_chapters, Sequence) or isinstance(raw_chapters, (str, bytes)):
        return []

    def _project_session_bounds(sess_s: int, sess_e: int) -> tuple[int, int] | None:
        if sess_e <= sess_s:
            return None
        projected = _project_session_range_to_output(sess_s, sess_e, spans)
        if not projected:
            return None
        return projected[0][0], projected[-1][1]

    def _project_source_bounds(src_s: int, src_e: int) -> tuple[int, int] | None:
        if src_e <= src_s:
            return None
        if source_time_map:
            mapped = _map_prepped_range_via_time_map(src_s, src_e, source_time_map)
            all_proj: list[tuple[int, int]] = []
            for _, _, rs, re_ in mapped:
                all_proj.extend(_project_session_range_to_output(rs, re_, spans))
            if not all_proj:
                return None
            return min(p[0] for p in all_proj), max(p[1] for p in all_proj)
        return _project_session_bounds(src_s, src_e)

    resolved: list[dict[str, Any]] = []
    for raw_idx, ch in enumerate(raw_chapters, start=1):
        if not isinstance(ch, Mapping):
            continue
        has_output_bounds = ch.get("start_ms") is not None or ch.get("end_ms") is not None
        has_session_bounds = ch.get("session_start_ms") is not None and ch.get("session_end_ms") is not None
        has_source_bounds = ch.get("source_start_ms") is not None and ch.get("source_end_ms") is not None

        bounds: tuple[int, int] | None = None
        if has_session_bounds and not has_output_bounds:
            bounds = _project_session_bounds(int(ch["session_start_ms"]), int(ch["session_end_ms"]))
        elif has_source_bounds and not has_output_bounds:
            bounds = _project_source_bounds(int(ch["source_start_ms"]), int(ch["source_end_ms"]))
        elif has_output_bounds:
            raw_s = int(ch.get("start_ms", 0))
            raw_e = int(ch.get("end_ms", raw_s))
            if raw_s >= output_duration_ms or (raw_e > output_duration_ms + 500 and spans):
                proj = _project_session_bounds(raw_s, raw_e)
                if proj is None and source_time_map:
                    proj = _project_source_bounds(raw_s, raw_e)
                bounds = proj
            if bounds is None:
                cs = max(0, min(output_duration_ms, raw_s))
                ce = max(cs, min(output_duration_ms, raw_e))
                if ce > cs:
                    bounds = (cs, ce)
                elif raw_s < output_duration_ms and raw_e <= raw_s:
                    bounds = (cs, min(output_duration_ms, cs + 1))

        if bounds is None:
            continue
        cs, ce = bounds
        title = str(ch.get("title") or ch.get("short_title") or ch.get("chapter_id") or f"章节 {raw_idx}").strip()
        short_title = str(ch.get("short_title") or title).strip()[:10]
        entry = copy.deepcopy(dict(ch))
        entry["chapter_id"] = str(ch.get("chapter_id") or f"ch_{len(resolved) + 1:02d}")
        entry["index"] = int(ch.get("index") or (len(resolved) + 1))
        entry["title"] = title
        entry["short_title"] = short_title or title[:10]
        entry["start_ms"] = int(cs)
        entry["end_ms"] = int(ce)
        entry["summary"] = str(ch.get("summary") or "").strip()
        if not isinstance(entry.get("segment_ids"), list):
            entry["segment_ids"] = []
        resolved.append(entry)

    resolved.sort(key=lambda item: (int(item["start_ms"]), int(item["end_ms"]), int(item["index"])))
    for idx, ch in enumerate(resolved, start=1):
        ch["index"] = idx
        if not str(ch.get("chapter_id") or "").strip():
            ch["chapter_id"] = f"ch_{idx:02d}"
    return resolved


# ============ 机位角色、可用性与静默校验 ============


def _resolve_target_size(
    sync_manifest: Mapping[str, Any],
    target_size: Sequence[int] | None,
) -> list[int]:
    if target_size is not None and len(target_size) == 2:
        w = max(64, int(target_size[0]))
        h = max(64, int(target_size[1]))
        w -= w % 2
        h -= h % 2
        return [max(64, w), max(64, h)]

    for angle in sync_manifest.get("angles") or []:
        if not isinstance(angle, Mapping):
            continue
        w = int(angle.get("width", 0) or 0)
        h = int(angle.get("height", 0) or 0)
        if w >= 64 and h >= 64:
            return [max(64, w - (w % 2)), max(64, h - (h % 2))]
        for clip in angle.get("clips") or []:
            if isinstance(clip, Mapping):
                cw = int(clip.get("width", 0) or 0)
                ch = int(clip.get("height", 0) or 0)
                if cw >= 64 and ch >= 64:
                    return [max(64, cw - (cw % 2)), max(64, ch - (ch % 2))]
    return [1920, 1080]


def _resolve_camera_roles(
    angles: Sequence[Mapping[str, Any]],
    activity_segments: Sequence[ActivitySegment],
    speaker_map: Mapping[str, str] | None,
) -> tuple[dict[str, str], dict[str, str], str | None, list[str]]:
    """解析 `speaker_id -> camera_id`、`camera_id -> speaker_id`、全景机位与特写机位列表。"""

    angle_by_id: dict[str, Mapping[str, Any]] = {}
    ordered_angles = sorted(
        enumerate(angles),
        key=lambda pair: (int(pair[1].get("priority", 0)), pair[0]),
    )
    for _, ang in ordered_angles:
        angle_by_id[str(ang["camera_id"])] = ang

    wide_cam: str | None = None
    closeup_cams: list[str] = []
    for _, ang in ordered_angles:
        cid = str(ang["camera_id"])
        if ang.get("role") == "wide" and wide_cam is None:
            wide_cam = cid
        elif ang.get("role") != "wide":
            closeup_cams.append(cid)

    speaker_to_cam: dict[str, str] = {}
    cam_to_speaker: dict[str, str] = {}

    # 1. 显式 speaker_map 最高优先
    if speaker_map:
        for raw_spk, raw_target in speaker_map.items():
            spk = str(raw_spk).strip()
            tgt = str(raw_target).strip()
            if not spk or not tgt:
                continue
            if tgt in angle_by_id:
                speaker_to_cam[spk] = tgt
                cam_to_speaker.setdefault(tgt, spk)
            else:
                # 若目标是 speaker_id 或 role，再解析到对应机位
                for _, ang in ordered_angles:
                    cid = str(ang["camera_id"])
                    if str(ang.get("speaker_id") or "").strip() == tgt or str(ang.get("role") or "") == tgt:
                        speaker_to_cam[spk] = cid
                        cam_to_speaker.setdefault(cid, spk)
                        break

    # 2. angles[].speaker_id 显式绑定
    for _, ang in ordered_angles:
        cid = str(ang["camera_id"])
        spk = str(ang.get("speaker_id") or "").strip()
        if spk:
            speaker_to_cam.setdefault(spk, cid)
            cam_to_speaker.setdefault(cid, spk)

    # 3. 活跃段中剩余未绑定的 speaker_id，按角色顺序（host -> guest -> speaker_close -> aux）自动绑定
    observed_speakers: list[str] = []
    for seg in activity_segments:
        if seg.state == "speaker" and seg.speaker_id and seg.speaker_id not in observed_speakers:
            observed_speakers.append(seg.speaker_id)

    role_sorted_closeups = sorted(
        closeup_cams,
        key=lambda cid: (
            _ROLE_SPEAKER_PRIORITY.get(str(angle_by_id[cid].get("role") or ""), 50),
            int(angle_by_id[cid].get("priority", 0)),
        ),
    )

    # 先按同名角色直连（如 speaker_id == "host" / "guest" / camera_id）
    for spk in observed_speakers:
        if spk in speaker_to_cam:
            continue
        if spk in angle_by_id:
            speaker_to_cam[spk] = spk
            cam_to_speaker.setdefault(spk, spk)
            continue
        for cid in role_sorted_closeups:
            if str(angle_by_id[cid].get("role") or "") == spk.lower() and cid not in cam_to_speaker:
                speaker_to_cam[spk] = cid
                cam_to_speaker[cid] = spk
                break

    # 再按空余特写机位顺序分配
    free_closeups = [cid for cid in role_sorted_closeups if cid not in cam_to_speaker]
    for spk in observed_speakers:
        if spk in speaker_to_cam:
            continue
        if free_closeups:
            cid = free_closeups.pop(0)
            speaker_to_cam[spk] = cid
            cam_to_speaker[cid] = spk
        elif role_sorted_closeups:
            speaker_to_cam[spk] = role_sorted_closeups[0]
        elif wide_cam is not None:
            speaker_to_cam[spk] = wide_cam

    return speaker_to_cam, cam_to_speaker, wide_cam, closeup_cams


def _angle_available_in_session(
    angle: Mapping[str, Any],
    sess_s: int,
    sess_e: int,
    *,
    tolerance_ms: int = 80,
) -> bool:
    """检查机位在 `session` 区间 `[sess_s, sess_e)` 是否无录制空洞且被分卷覆盖。"""

    if sess_e <= sess_s:
        return True
    gaps = angle.get("coverage_gaps_ms") or []
    if is_interval_overlapping_any(sess_s, sess_e, gaps):
        return False

    clips = [c for c in (angle.get("clips") or []) if isinstance(c, Mapping)]
    if not clips:
        return False

    # 检查并集覆盖 [sess_s, sess_e)（允许边界 tolerance_ms 容差）
    intervals = sorted(
        (int(c.get("session_start_ms", 0)) - tolerance_ms, int(c.get("session_end_ms", 0)) + tolerance_ms)
        for c in clips
    )
    covered_until = sess_s
    for cs, ce in intervals:
        if ce <= covered_until:
            continue
        if cs > covered_until:
            return False
        covered_until = max(covered_until, ce)
        if covered_until >= sess_e:
            return True
    return covered_until >= sess_e


def _angle_available_for_output_range(
    angle: Mapping[str, Any],
    out_s: int,
    out_e: int,
    spans: Sequence[_OutputSpan],
    *,
    tolerance_ms: int = 80,
) -> bool:
    slices = _output_interval_to_session_slices(out_s, out_e, spans)
    if not slices:
        return False
    return all(
        _angle_available_in_session(angle, ps_s, ps_e, tolerance_ms=tolerance_ms)
        for _, _, ps_s, ps_e, _ in slices
    )


def _angle_single_clip_covers(
    angle: Mapping[str, Any],
    sess_s: int,
    sess_e: int,
    *,
    tolerance_ms: int = 40,
) -> bool:
    """检查机位是否存在单个连续未中断分卷覆盖 `[sess_s, sess_e)`（用于无声反应借镜）。"""

    if is_interval_overlapping_any(sess_s, sess_e, angle.get("coverage_gaps_ms") or []):
        return False
    for clip in angle.get("clips") or []:
        if not isinstance(clip, Mapping):
            continue
        cs = int(clip.get("session_start_ms", 0)) - tolerance_ms
        ce = int(clip.get("session_end_ms", 0)) + tolerance_ms
        if cs <= sess_s and ce >= sess_e:
            return True
    return False


def _is_listener_silent_in_session(
    listener_speaker: str | None,
    sess_s: int,
    sess_e: int,
    activity_segments: Sequence[ActivitySegment],
) -> bool:
    """验证听者在 `session` 区间 `[sess_s, sess_e)` 内严格静默（绝不借用张嘴/重叠/存疑画面）。"""

    if not activity_segments:
        return False
    covered = 0
    for seg in activity_segments:
        ov_s = max(sess_s, seg.session_start_ms)
        ov_e = min(sess_e, seg.session_end_ms)
        if ov_e <= ov_s:
            continue
        covered += ov_e - ov_s
        if seg.state in {"overlap", "unknown"}:
            return False
        if seg.state == "speaker" and listener_speaker is not None and seg.speaker_id == listener_speaker:
            return False
    return covered >= max(1, int((sess_e - sess_s) * 0.8))


def _pick_fallback_camera(
    out_s: int,
    out_e: int,
    spans: Sequence[_OutputSpan],
    angles_by_id: Mapping[str, Mapping[str, Any]],
    wide_cam: str | None,
    preferred_order: Sequence[str],
    exclude_cam: str | None = None,
) -> str | None:
    """在备选机位中查找完整覆盖 `[out_s, out_e)` 的机位；若全机位均无覆盖则返回 `None`。"""

    candidates: list[str] = []
    if wide_cam and wide_cam != exclude_cam:
        candidates.append(wide_cam)
    for cid in preferred_order:
        if cid != exclude_cam and cid not in candidates:
            candidates.append(cid)
    if exclude_cam and exclude_cam not in candidates:
        candidates.append(exclude_cam)

    for cid in candidates:
        ang = angles_by_id.get(cid)
        if ang is not None and _angle_available_for_output_range(ang, out_s, out_e, spans):
            return cid
    return None


# ============ 输出活跃段构建与回声短附和抑制 ============


def _project_activity_to_output(
    activity_segments: Sequence[ActivitySegment],
    spans: Sequence[_OutputSpan],
    output_duration_ms: int,
) -> list[_OutActivity]:
    raw: list[_OutActivity] = []
    for sp in spans:
        sp_segs: list[_OutActivity] = []
        sess_dur = max(1, sp.session_end_ms - sp.session_start_ms)
        out_dur = max(1, sp.output_end_ms - sp.output_start_ms)
        for seg in activity_segments:
            ov_s = max(sp.session_start_ms, seg.session_start_ms)
            ov_e = min(sp.session_end_ms, seg.session_end_ms)
            if ov_e <= ov_s:
                continue
            po_s = sp.output_start_ms + int(round((ov_s - sp.session_start_ms) * out_dur / float(sess_dur)))
            po_e = sp.output_start_ms + int(round((ov_e - sp.session_start_ms) * out_dur / float(sess_dur)))
            po_s = max(sp.output_start_ms, min(sp.output_end_ms, po_s))
            po_e = max(sp.output_start_ms, min(sp.output_end_ms, po_e))
            if po_e > po_s:
                sp_segs.append(_OutActivity(po_s, po_e, seg.speaker_id, seg.state, seg.confidence))

        if not sp_segs:
            raw.append(_OutActivity(sp.output_start_ms, sp.output_end_ms, None, "unknown", 0.0))
            continue

        # 收口相邻四舍五入缝隙与微小重叠，保证严格铺满 [sp.output_start_ms, sp.output_end_ms)
        sp_segs.sort(key=lambda x: (x.output_start_ms, x.output_end_ms))
        cursor = sp.output_start_ms
        for seg in sp_segs:
            s0 = max(cursor, seg.output_start_ms)
            if s0 > cursor:
                raw.append(_OutActivity(cursor, s0, None, "silence", 0.5))
            if seg.output_end_ms > s0:
                raw.append(_OutActivity(s0, seg.output_end_ms, seg.speaker_id, seg.state, seg.confidence))
                cursor = seg.output_end_ms
        if cursor < sp.output_end_ms:
            raw.append(_OutActivity(cursor, sp.output_end_ms, None, "silence", 0.5))

    return _coalesce_out_activity(raw, output_duration_ms)


def _coalesce_out_activity(items: Sequence[_OutActivity], output_duration_ms: int) -> list[_OutActivity]:
    merged: list[_OutActivity] = []
    for item in items:
        if item.output_end_ms <= item.output_start_ms:
            continue
        if merged and merged[-1].state == item.state and merged[-1].speaker_id == item.speaker_id:
            prev = merged[-1]
            prev.output_end_ms = max(prev.output_end_ms, item.output_end_ms)
            prev.confidence = round(0.5 * (prev.confidence + item.confidence), 4)
        else:
            merged.append(
                _OutActivity(
                    output_start_ms=item.output_start_ms,
                    output_end_ms=item.output_end_ms,
                    speaker_id=item.speaker_id,
                    state=item.state,
                    confidence=item.confidence,
                )
            )
    if not merged:
        return [_OutActivity(0, output_duration_ms, None, "unknown", 0.0)]
    merged[0].output_start_ms = 0
    merged[-1].output_end_ms = output_duration_ms
    return merged


def _suppress_short_backchannels(
    out_activity: list[_OutActivity],
    *,
    short_backchannel_ms: int,
    output_duration_ms: int,
) -> list[_OutActivity]:
    """抑制短附和（如“嗯/对/没错” < short_backchannel_ms），防止前后同一主讲时镜头鬼畜乒乓。"""

    if short_backchannel_ms <= 0 or len(out_activity) < 3:
        return out_activity

    items = [copy.copy(x) for x in out_activity]
    changed = True
    while changed:
        changed = False
        for i in range(len(items)):
            cur = items[i]
            if cur.state not in {"speaker", "overlap"} or cur.duration_ms >= short_backchannel_ms:
                continue

            # 向左找最近的非静音段（允许中间间隔 <= 600ms 短停顿）
            left_idx = i - 1
            left_sil = 0
            while left_idx >= 0 and items[left_idx].state == "silence":
                left_sil += items[left_idx].duration_ms
                left_idx -= 1
            if left_idx < 0 or left_sil > 600:
                continue

            right_idx = i + 1
            right_sil = 0
            while right_idx < len(items) and items[right_idx].state == "silence":
                right_sil += items[right_idx].duration_ms
                right_idx += 1
            if right_idx >= len(items) or right_sil > 600:
                continue

            left_seg = items[left_idx]
            right_seg = items[right_idx]
            if (
                left_seg.state == "speaker"
                and right_seg.state == "speaker"
                and left_seg.speaker_id is not None
                and left_seg.speaker_id == right_seg.speaker_id
                and cur.speaker_id != left_seg.speaker_id
            ):
                for k in range(left_idx + 1, right_idx):
                    items[k].state = "speaker"
                    items[k].speaker_id = left_seg.speaker_id
                changed = True
                break
        if changed:
            items = _coalesce_out_activity(items, output_duration_ms)
    return items


# ============ 镜头覆盖与后处理辅助 ============


def _overlay_shot(shots: list[_DraftShot], new_shot: _DraftShot) -> list[_DraftShot]:
    """将 `new_shot` 无缝覆盖到 `shots` 时间轴上，自动裁剪左右相交镜头。"""

    ns, ne = new_shot.output_start_ms, new_shot.output_end_ms
    if ne <= ns:
        return shots

    out: list[_DraftShot] = []
    inserted = False
    for sh in shots:
        if sh.output_end_ms <= ns:
            out.append(sh)
            continue
        if sh.output_start_ms >= ne:
            if not inserted:
                out.append(new_shot)
                inserted = True
            out.append(sh)
            continue

        # 左侧残留
        if sh.output_start_ms < ns:
            left = copy.copy(sh)
            left.output_end_ms = ns
            out.append(left)

        if not inserted:
            out.append(new_shot)
            inserted = True

        # 右侧残留
        if sh.output_end_ms > ne:
            right = copy.copy(sh)
            right.output_start_ms = ne
            out.append(right)

    if not inserted:
        out.append(new_shot)
    out.sort(key=lambda s: (s.output_start_ms, s.output_end_ms))
    return out


def _merge_adjacent_shots(shots: list[_DraftShot]) -> list[_DraftShot]:
    merged: list[_DraftShot] = []
    for sh in shots:
        if sh.output_end_ms <= sh.output_start_ms:
            continue
        if (
            merged
            and merged[-1].camera_id == sh.camera_id
            and merged[-1].sync_mode == "locked"
            and sh.sync_mode == "locked"
            and merged[-1].locked_by_human == sh.locked_by_human
            and merged[-1].is_gap_black == sh.is_gap_black
        ):
            merged[-1].output_end_ms = sh.output_end_ms
            if sh.hides_splice_ms is not None and merged[-1].hides_splice_ms is None:
                merged[-1].hides_splice_ms = sh.hides_splice_ms
        else:
            merged.append(sh)
    return merged


def _dominant_speaker_at_output(
    out_activity: Sequence[_OutActivity],
    out_s: int,
    out_e: int,
) -> str | None:
    totals: dict[str, int] = {}
    for seg in out_activity:
        if seg.state != "speaker" or not seg.speaker_id:
            continue
        ov = min(out_e, seg.output_end_ms) - max(out_s, seg.output_start_ms)
        if ov > 0:
            totals[seg.speaker_id] = totals.get(seg.speaker_id, 0) + ov
    if not totals:
        return None
    return max(totals.items(), key=lambda kv: kv[1])[0]


def _shot_at_time(shots: Sequence[_DraftShot], t_ms: int) -> _DraftShot | None:
    for sh in shots:
        if sh.output_start_ms <= t_ms < sh.output_end_ms:
            return sh
    return shots[-1] if shots else None


def _record_all_cameras_gap_review(
    a: int,
    b: int,
    markers: list[dict[str, Any]] | None,
    review_flags: list[dict[str, Any]] | None,
) -> None:
    """记录全机位无覆盖黑屏缺口的 RED camera_review marker 与 review_flags 条目（去重防重复写入）。"""

    if markers is not None:
        already_m = any(
            m.get("kind") == "camera_review"
            and m.get("name") == "全机位无画面缺口"
            and int(m.get("output_start_ms", -1)) == int(a)
            and int(m.get("duration_ms", -1)) == int(b - a)
            for m in markers
        )
        if not already_m:
            markers.append(
                {
                    "name": "全机位无画面缺口",
                    "output_start_ms": int(a),
                    "duration_ms": max(0, int(b - a)),
                    "color": "RED",
                    "kind": "camera_review",
                    "note": f"区间 [{int(a)}ms, {int(b)}ms) 内全机位均无有效画面覆盖，已生成黑屏占位片段",
                }
            )
    if review_flags is not None:
        already_f = any(
            f.get("code") == "all_cameras_gap"
            and int(f.get("output_start_ms", -1)) == int(a)
            and int(f.get("output_end_ms", -1)) == int(b)
            for f in review_flags
        )
        if not already_f:
            review_flags.append(
                {
                    "flag_id": f"gap_black_{len(review_flags) + 1:02d}",
                    "kind": "camera_review",
                    "code": "all_cameras_gap",
                    "severity": "RED",
                    "output_start_ms": int(a),
                    "output_end_ms": int(b),
                    "message": f"全机位无画面缺口：[{int(a)}ms, {int(b)}ms) 无任何机位素材覆盖",
                }
            )


def _enforce_camera_availability(
    shots: list[_DraftShot],
    spans: Sequence[_OutputSpan],
    angles_by_id: Mapping[str, Mapping[str, Any]],
    wide_cam: str | None,
    preferred_order: Sequence[str],
    markers: list[dict[str, Any]],
    review_flags: list[dict[str, Any]],
) -> list[_DraftShot]:
    """按物理机位分卷与 `coverage_gaps_ms` 强制拆分不可用区间并切换备选机位；全机位无覆盖时标黑屏占位。"""

    default_cam = wide_cam or preferred_order[0]
    result: list[_DraftShot] = []
    for sh in shots:
        ang = angles_by_id.get(sh.camera_id)

        if ang is not None and sh.sync_mode == "borrowed_silent_reaction":
            rs = sh.borrowed_session_start_ms
            re_ = sh.borrowed_session_end_ms
            if rs is not None and re_ is not None and _angle_single_clip_covers(ang, rs, re_):
                result.append(sh)
                continue
            sh.sync_mode = "locked"
            sh.borrowed_session_start_ms = None
            sh.borrowed_session_end_ms = None

        if ang is not None and _angle_available_for_output_range(ang, sh.output_start_ms, sh.output_end_ms, spans):
            result.append(sh)
            continue

        # 收集全部机位在当前镜头内的缺口与分卷边界，最大化有效备选覆盖并精确隔离全机位无覆盖黑屏区间
        split_pts: set[int] = {sh.output_start_ms, sh.output_end_ms}
        for candidate_ang in angles_by_id.values():
            for gap in candidate_ang.get("coverage_gaps_ms") or []:
                if len(gap) >= 2:
                    for po_s, po_e in _project_session_range_to_output(int(gap[0]), int(gap[1]), spans):
                        if sh.output_start_ms < po_s < sh.output_end_ms:
                            split_pts.add(po_s)
                        if sh.output_start_ms < po_e < sh.output_end_ms:
                            split_pts.add(po_e)
            for clip in candidate_ang.get("clips") or []:
                if isinstance(clip, Mapping):
                    cs = int(clip.get("session_start_ms", 0))
                    ce = int(clip.get("session_end_ms", 0))
                    for po_s, po_e in _project_session_range_to_output(cs, ce, spans):
                        if sh.output_start_ms < po_s < sh.output_end_ms:
                            split_pts.add(po_s)
                        if sh.output_start_ms < po_e < sh.output_end_ms:
                            split_pts.add(po_e)

        ordered_pts = sorted(split_pts)
        for i in range(len(ordered_pts) - 1):
            a, b = ordered_pts[i], ordered_pts[i + 1]
            if b <= a:
                continue
            sub = copy.copy(sh)
            sub.output_start_ms = a
            sub.output_end_ms = b
            if ang is not None and _angle_available_for_output_range(ang, a, b, spans):
                sub.is_gap_black = False
                result.append(sub)
                continue

            fb = _pick_fallback_camera(
                a,
                b,
                spans,
                angles_by_id,
                wide_cam,
                preferred_order,
                exclude_cam=sh.camera_id if ang is not None else None,
            )
            if fb is not None:
                markers.append(
                    {
                        "name": f"机位缺口兜底 ({sh.camera_id}->{fb})",
                        "output_start_ms": int(a),
                        "duration_ms": int(b - a),
                        "color": "RED",
                        "kind": "warning",
                        "note": f"机位 {sh.camera_id} 在该区间存在录制缺口或无分卷，已自动回退至 {fb}",
                    }
                )
                sub.camera_id = fb
                sub.cut_type = "fallback"
                sub.sync_mode = "locked"
                sub.is_gap_black = False
                sub.reason_code = "coverage_gap_fallback"
                sub.reason_text = f"原机位 {sh.camera_id} 缺口回退至 {fb}"
            else:
                # 全部物理机位均无有效覆盖：显式标记黑屏占位，绝不回夹旧片段导致画面错播或泄露红区素材
                _record_all_cameras_gap_review(a, b, markers, review_flags)
                sub.camera_id = sh.camera_id if sh.camera_id in angles_by_id else default_cam
                sub.cut_type = "fallback"
                sub.sync_mode = "locked"
                sub.is_gap_black = True
                sub.reason_code = "all_cameras_gap"
                sub.reason_text = "全机位无画面缺口（黑屏占位）"
            result.append(sub)
    return _merge_adjacent_shots(result)


# ============ 执行单元 pieces[] 编译器 ============


def _make_gap_black_piece(
    camera_id: str,
    po_s: int,
    po_e: int,
    ps_s: int,
    ps_e: int,
    speed: float,
) -> dict[str, Any]:
    """生成显式黑屏缺口执行单元（绝不回夹到历史片段）。"""

    dur_ms = max(1, int(ps_e) - int(ps_s))
    return {
        "clip_id": "__gap_black__",
        "camera_id": str(camera_id),
        "media_path": "__black__",
        "is_gap_black": True,
        "output_start_ms": int(po_s),
        "output_end_ms": int(po_e),
        "session_start_ms": int(ps_s),
        "session_end_ms": int(ps_e),
        "source_start_ms": 0,
        "source_end_ms": dur_ms,
        "drift_compensated_us": 0,
        "speed": round(float(speed), 6),
    }


def _split_piece_by_drift_budget(
    clip: Mapping[str, Any],
    camera_id: str,
    po_s: int,
    po_e: int,
    ps_s: int,
    ps_e: int,
    speed: float,
    max_drift_piece_error_ms: float,
    *,
    markers: list[dict[str, Any]] | None = None,
    review_flags: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """根据 `max_piece_duration_for_drift_budget` 自动拆分超预算漂移段并做中点重锚。"""

    drift_ppm = float(clip.get("drift_ppm", 0.0) or 0.0)
    budget_ms = max_piece_duration_for_drift_budget(drift_ppm, max_error_ms=max_drift_piece_error_ms)
    sess_dur = max(1, ps_e - ps_s)
    out_dur = max(1, po_e - po_s)
    n_parts = max(1, int(math.ceil(sess_dur / float(budget_ms))))

    base_off_us = int(clip.get("offset_us", 0))
    src_total_ms = max(1, int(clip.get("source_duration_ms", 1)))
    pieces: list[dict[str, Any]] = []

    for idx in range(n_parts):
        sub_po_s = po_s + int(round(out_dur * idx / float(n_parts)))
        sub_po_e = po_e if idx == n_parts - 1 else po_s + int(round(out_dur * (idx + 1) / float(n_parts)))
        if sub_po_e <= sub_po_s:
            continue

        frac_s = (sub_po_s - po_s) / float(out_dur)
        frac_e = (sub_po_e - po_s) / float(out_dur)
        sub_ps_s = max(0, ps_s + int(round(sess_dur * frac_s)))
        sub_ps_e = max(sub_ps_s + 1, ps_s + int(round(sess_dur * frac_e)))

        # 中点漂移查表重锚：误差上界 <= |drift_ppm| * piece_dur / 2 <= max_drift_piece_error_ms
        mid_sess_ms = (sub_ps_s + sub_ps_e) // 2
        mid_off_us = interpolate_offset_us(clip, mid_sess_ms)
        drift_comp_us = int(mid_off_us - base_off_us)

        raw_src_s = int(round((sub_ps_s * 1000 - mid_off_us) / 1000.0))
        req_src_dur = max(1, sub_ps_e - sub_ps_s)
        # 若请求区间越出物理媒体边界（包括短尾隙 >1 帧），绝不回夹重播历史受保护画面，直接发射黑屏缺口单元
        if raw_src_s >= src_total_ms or (raw_src_s + req_src_dur) <= 0 or raw_src_s < -40 or (raw_src_s + req_src_dur) > src_total_ms + 40:
            _record_all_cameras_gap_review(sub_po_s, sub_po_e, markers, review_flags)
            pieces.append(_make_gap_black_piece(camera_id, sub_po_s, sub_po_e, sub_ps_s, sub_ps_e, speed))
            continue

        src_s, src_e = clamp_source_window(raw_src_s, req_src_dur, src_total_ms)

        pieces.append(
            {
                "clip_id": str(clip["clip_id"]),
                "camera_id": str(camera_id),
                "media_path": str(clip["path"]),
                "output_start_ms": int(sub_po_s),
                "output_end_ms": int(sub_po_e),
                "session_start_ms": int(sub_ps_s),
                "session_end_ms": int(sub_ps_e),
                "source_start_ms": int(src_s),
                "source_end_ms": int(src_e),
                "drift_compensated_us": int(drift_comp_us),
                "speed": round(float(speed), 6),
            }
        )
    return pieces


def _pick_clip_for_session(
    angle: Mapping[str, Any],
    ps_s: int,
    ps_e: int,
    *,
    tolerance_ms: int = 0,
) -> Mapping[str, Any] | None:
    """查找真实覆盖 `[ps_s, ps_e)` 且不在录制缺口中的物理分卷；无覆盖时返回 `None`（严禁回退历史分卷）。"""

    if is_interval_overlapping_any(ps_s, ps_e, angle.get("coverage_gaps_ms") or []):
        return None
    found = resolve_angle_clip_at_session(angle, ps_s, ps_e, tolerance_ms=tolerance_ms)
    if found is None:
        return None
    cs = int(found.get("session_start_ms", 0)) - tolerance_ms
    ce = int(found.get("session_end_ms", 0)) + tolerance_ms
    if cs <= ps_s and ce >= ps_e:
        return found
    return None


def _compile_shot_pieces(
    shot: _DraftShot,
    angle: Mapping[str, Any],
    spans: Sequence[_OutputSpan],
    policy: MulticamDirectorPolicy,
    *,
    markers: list[dict[str, Any]] | None = None,
    review_flags: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """将逻辑 `Shot` 编译为满足 span 边界、分卷边界与漂移重锚预算的 `pieces[]` 执行单元。"""

    pieces: list[dict[str, Any]] = []

    if shot.is_gap_black:
        span_slices = _output_interval_to_session_slices(shot.output_start_ms, shot.output_end_ms, spans)
        if span_slices:
            for po_s, po_e, ps_s, ps_e, speed in span_slices:
                pieces.append(_make_gap_black_piece(shot.camera_id, po_s, po_e, ps_s, ps_e, speed))
        else:
            dur = max(1, shot.output_end_ms - shot.output_start_ms)
            pieces.append(_make_gap_black_piece(shot.camera_id, shot.output_start_ms, shot.output_end_ms, 0, dur, 1.0))
    elif (
        shot.sync_mode == "borrowed_silent_reaction"
        and shot.borrowed_session_start_ms is not None
        and shot.borrowed_session_end_ms is not None
    ):
        rs = max(0, int(shot.borrowed_session_start_ms))
        re_ = max(rs + 1, int(shot.borrowed_session_end_ms))
        clip = _pick_clip_for_session(angle, rs, re_)
        spd = (re_ - rs) / float(max(1, shot.output_end_ms - shot.output_start_ms))
        if clip is None:
            _record_all_cameras_gap_review(shot.output_start_ms, shot.output_end_ms, markers, review_flags)
            pieces = [_make_gap_black_piece(shot.camera_id, shot.output_start_ms, shot.output_end_ms, rs, re_, spd)]
        else:
            pieces = _split_piece_by_drift_budget(
                clip,
                shot.camera_id,
                shot.output_start_ms,
                shot.output_end_ms,
                rs,
                re_,
                spd,
                policy.max_drift_piece_error_ms,
                markers=markers,
                review_flags=review_flags,
            )
    else:
        span_slices = _output_interval_to_session_slices(shot.output_start_ms, shot.output_end_ms, spans)
        for po_s, po_e, ps_s, ps_e, speed in span_slices:
            # 收集落在此 span slice 内的机位分卷边界与缺口边界
            clip_splits_sess: list[int] = [ps_s, ps_e]
            for clip in angle.get("clips") or []:
                if not isinstance(clip, Mapping):
                    continue
                for bnd in (int(clip.get("session_start_ms", 0)), int(clip.get("session_end_ms", 0))):
                    if ps_s < bnd < ps_e:
                        clip_splits_sess.append(bnd)
            for gap in angle.get("coverage_gaps_ms") or []:
                if len(gap) >= 2:
                    for bnd in (int(gap[0]), int(gap[1])):
                        if ps_s < bnd < ps_e:
                            clip_splits_sess.append(bnd)
            clip_splits_sess = sorted(set(clip_splits_sess))

            sess_span_dur = max(1, ps_e - ps_s)
            out_span_dur = max(1, po_e - po_s)
            prev_out = po_s
            for idx in range(len(clip_splits_sess) - 1):
                cs_s = clip_splits_sess[idx]
                cs_e = clip_splits_sess[idx + 1]
                if cs_e <= cs_s:
                    continue
                if idx == len(clip_splits_sess) - 2:
                    co_e = po_e
                else:
                    co_e = po_s + int(round((cs_e - ps_s) * out_span_dur / float(sess_span_dur)))
                    co_e = max(prev_out + 1, min(po_e - 1, co_e))
                if co_e <= prev_out:
                    continue
                clip = _pick_clip_for_session(angle, cs_s, cs_e)
                if clip is None:
                    _record_all_cameras_gap_review(prev_out, co_e, markers, review_flags)
                    pieces.append(_make_gap_black_piece(shot.camera_id, prev_out, co_e, cs_s, cs_e, speed))
                else:
                    pieces.extend(
                        _split_piece_by_drift_budget(
                            clip,
                            shot.camera_id,
                            prev_out,
                            co_e,
                            cs_s,
                            cs_e,
                            speed,
                            policy.max_drift_piece_error_ms,
                            markers=markers,
                            review_flags=review_flags,
                        )
                    )
                prev_out = co_e

    # 严格校准首尾衔接，确保 pieces[0].output_start_ms == shot.output_start_ms 且完全连续
    if not pieces:
        dur = max(1, shot.output_end_ms - shot.output_start_ms)
        _record_all_cameras_gap_review(shot.output_start_ms, shot.output_end_ms, markers, review_flags)
        pieces = [_make_gap_black_piece(shot.camera_id, shot.output_start_ms, shot.output_end_ms, 0, dur, 1.0)]

    pieces[0]["output_start_ms"] = int(shot.output_start_ms)
    for i in range(1, len(pieces)):
        if pieces[i]["output_start_ms"] != pieces[i - 1]["output_end_ms"]:
            pieces[i]["output_start_ms"] = pieces[i - 1]["output_end_ms"]
            if pieces[i]["output_end_ms"] <= pieces[i]["output_start_ms"]:
                pieces[i]["output_end_ms"] = pieces[i]["output_start_ms"] + 1
    pieces[-1]["output_end_ms"] = int(shot.output_end_ms)
    return pieces


def _compute_plan_summary(
    shots: Sequence[Mapping[str, Any]],
    splices: Sequence[Mapping[str, Any]],
    redaction_zones: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    cam_dur: dict[str, int] = {}
    piece_count = 0
    for sh in shots:
        cid = str(sh["camera_id"])
        dur = int(sh["output_end_ms"]) - int(sh["output_start_ms"])
        cam_dur[cid] = cam_dur.get(cid, 0) + dur
        piece_count += len(sh.get("pieces") or [])

    same_spk_splices = [sp for sp in splices if sp.get("same_speaker")]
    hidden_splices = [sp for sp in same_spk_splices if sp.get("hidden_by")]
    pending_red = sum(1 for z in redaction_zones if isinstance(z, Mapping) and z.get("status") == "pending")
    return {
        "shot_count": len(shots),
        "piece_count": piece_count,
        "camera_duration_ms": cam_dur,
        "jumpcut_total": len(same_spk_splices),
        "jumpcut_hidden": len(hidden_splices),
        "redaction_count": len(redaction_zones),
        "pending_redaction_count": pending_red,
    }


# ============ 主入口：build_multicam_plan ============


def _will_use_iso_mics(sync_manifest: Mapping[str, Any]) -> bool:
    """判断 `extract_speaker_activity` 是否会实际使用物理 ISO 音轨文件（该路径原生处于 session 坐标）。"""

    if str(sync_manifest.get("topology") or "") != "iso_mics":
        return False
    routing = sync_manifest.get("audio_routing") or {}
    tracks = list(routing.get("program_tracks") or [])
    return bool(tracks) and all(
        isinstance(t, Mapping) and t.get("path") and Path(str(t["path"])).exists()
        for t in tracks
    )


def compute_plan_sha256(plan: Mapping[str, Any]) -> str:
    """计算导播计划语义快照的规范化 SHA-256（用于覆写防并发覆盖与微切指纹刷新校验）。"""

    core = {
        "project_id": plan.get("project_id"),
        "cut_name": plan.get("cut_name"),
        "sync_manifest_sha256": plan.get("sync_manifest_sha256"),
        "edit_sha256": plan.get("edit_sha256"),
        "plan_revision": int(plan.get("plan_revision", plan.get("revision", 1))),
        "package_mode": plan.get("package_mode"),
        "source_spans": plan.get("source_spans") or [],
        "shots": plan.get("shots") or [],
        "redaction_zones": plan.get("redaction_zones") or [],
    }
    return canonical_sha256(core, strip_volatile=True)


def _compute_plan_sha256(plan: Mapping[str, Any]) -> str:
    return compute_plan_sha256(plan)


def _mint_unique_shot_id(base_id: str, suffix: str, used_ids: set[str]) -> str:
    """基于原镜头 ID 与后缀派生全局唯一 `shot_id`，绝不重排无关镜头编号。"""

    clean_base = str(base_id or "shot").strip() or "shot"
    cand = f"{clean_base}_{suffix}"
    if cand not in used_ids:
        used_ids.add(cand)
        return cand
    k = 2
    while f"{cand}{k}" in used_ids:
        k += 1
    final_id = f"{cand}{k}"
    used_ids.add(final_id)
    return final_id


def _should_remap_transcript(
    transcript: Any,
    handoff: Mapping[str, Any] | None,
    source_time_map: Sequence[Mapping[str, Any]],
    transcript_coord: str = "auto",
) -> bool:
    """精确判定转写是否处于 prep 坐标系（防止将已是原始 session 坐标的转写二次平移）。"""

    coord_norm = str(transcript_coord or "auto").strip().lower()
    if coord_norm == "session":
        return False
    if coord_norm == "prep":
        return bool(source_time_map)
    if not source_time_map or transcript is None:
        return False
    if isinstance(transcript, Mapping):
        explicit_coord = str(transcript.get("coord_space") or transcript.get("time_coord") or "").strip().lower()
        if explicit_coord == "session":
            return False
        if explicit_coord == "prep":
            return True
    if _transcript_has_session_coords(transcript):
        return False
    # 若 transcript.source_video 显式指向原始母片 original_path（且与 prep path 不同），说明已在原始 session 坐标，禁止二次平移
    src_video = ""
    if isinstance(transcript, Mapping):
        src_video = str(transcript.get("source_video") or "").strip()
    elif hasattr(transcript, "source_video"):
        src_video = str(getattr(transcript, "source_video") or "").strip()
    if src_video and isinstance(handoff, Mapping) and isinstance(handoff.get("source"), Mapping):
        h_src = handoff["source"]
        orig_p = str(h_src.get("original_path") or "").strip()
        prep_p = str(h_src.get("path") or "").strip()
        if orig_p and orig_p != prep_p and (src_video == orig_p or Path(src_video).name == Path(orig_p).name):
            return False
    return True


def build_multicam_plan(
    sync_manifest: Mapping[str, Any],
    *,
    activity_segments: Sequence[ActivitySegment] | None = None,
    handoff: Mapping[str, Any] | None = None,
    transcript: Any = None,
    transcript_coord: str = "auto",
    policy: MulticamDirectorPolicy | None = None,
    cut_name: str = "multicam",
    target_size: Sequence[int] | None = None,
    speaker_map: Mapping[str, str] | None = None,
    redaction_zones: Sequence[Mapping[str, Any]] | None = None,
    existing_overrides: Sequence[Mapping[str, Any]] | None = None,
    base_plan_revision: int = 0,
    package_mode: str = "trusted-edit",
    out_path: str | Path | None = None,
) -> dict[str, Any]:
    """根据同步清单、说话人活动与可选 Paper Edit handoff 生成 `talkcut.multicam_plan/v1` 导播计划。"""

    sync_errors = validate_contract(sync_manifest, SCHEMA_MULTICAM_SYNC)
    if sync_errors:
        raise ValueError("输入 sync_manifest 未通过契约校验：" + "; ".join(sync_errors))
    if package_mode not in _VALID_PACKAGE_MODES:
        raise ValueError(f"非法 package_mode={package_mode!r}，允许：{sorted(_VALID_PACKAGE_MODES)}")

    pol = policy or MulticamDirectorPolicy()
    project_id = str(sync_manifest["project_id"])
    clock = sync_manifest["master_clock"]
    fps_num = int(clock["fps_num"])
    fps_den = int(clock["fps_den"])
    session_duration_ms = max(1, int(clock["session_duration_ms"]))
    resolved_size = _resolve_target_size(sync_manifest, target_size)

    angles = list(sync_manifest["angles"])
    angles_by_id = {str(a["camera_id"]): a for a in angles}
    preferred_order = [
        str(a["camera_id"])
        for _, a in sorted(enumerate(angles), key=lambda pair: (int(pair[1].get("priority", 0)), pair[0]))
    ]

    # 1. Paper Edit 桥接与内部跳切缝识别
    source_time_map = _extract_source_time_map(handoff)
    spans, splices, output_duration_ms = _build_output_spans_and_splices(sync_manifest, handoff)
    splice_output_positions = {int(sp["output_ms"]) for sp in splices}
    need_transcript_time_remap = _should_remap_transcript(transcript, handoff, source_time_map, transcript_coord)

    # 2. 敏感红区（显式传入优先，否则从 transcript 自动扫描；若存在 prep source_time_map 则映射回真实 session 坐标）
    if redaction_zones is not None:
        resolved_redactions = [copy.deepcopy(dict(z)) for z in redaction_zones]
    elif transcript is not None:
        scanned_redactions = scan_redaction_candidates(transcript)
        if need_transcript_time_remap:
            resolved_redactions = _remap_redaction_zones_via_time_map(scanned_redactions, source_time_map)
        else:
            resolved_redactions = scanned_redactions
    else:
        resolved_redactions = []
    forbidden_reaction_ranges = get_forbidden_reaction_ranges(resolved_redactions)

    # 3. 提取说话人活动（注意区分 speaker->speaker 与 speaker->camera 映射；转写源在 prep 坐标下同步映射回 session）
    cam_id_set = set(angles_by_id.keys())
    speaker_alias_map = (
        {k: v for k, v in speaker_map.items() if v not in cam_id_set}
        if speaker_map
        else None
    )
    if activity_segments is not None:
        resolved_activity = list(activity_segments)
    else:
        used_iso_mics = _will_use_iso_mics(sync_manifest)
        resolved_activity = extract_speaker_activity(
            sync_manifest,
            transcript=transcript,
            speaker_map=speaker_alias_map,
        )
        if not used_iso_mics and transcript is not None and need_transcript_time_remap:
            resolved_activity = _remap_activity_segments_via_time_map(
                resolved_activity,
                source_time_map,
                session_duration_ms=session_duration_ms,
            )

    speaker_to_cam, cam_to_speaker, wide_cam, closeup_cams = _resolve_camera_roles(
        angles,
        resolved_activity,
        speaker_map,
    )
    default_cam = wide_cam or (closeup_cams[0] if closeup_cams else preferred_order[0])

    # 4. 投影说话人活动到 output 坐标并抑制短附和
    out_activity = _project_activity_to_output(resolved_activity, spans, output_duration_ms)
    out_activity = _suppress_short_backchannels(
        out_activity,
        short_backchannel_ms=pol.short_backchannel_ms,
        output_duration_ms=output_duration_ms,
    )

    # 5. 基础确定性状态机生成原始镜头序列
    first_speaker_cam = next(
        (speaker_to_cam[seg.speaker_id] for seg in out_activity if seg.state == "speaker" and seg.speaker_id in speaker_to_cam),
        default_cam,
    )
    cur_cam = first_speaker_cam
    cur_cut_type = "speaker" if cur_cam != wide_cam else "establish"
    cur_spk = cam_to_speaker.get(cur_cam)
    cur_reason_code = "active_speaker"
    cur_reason_text = f"主讲机位 {cur_cam}"
    cur_start = 0

    draft_shots: list[_DraftShot] = []

    for seg in out_activity:
        desired_cam = cur_cam
        desired_cut = cur_cut_type
        desired_spk = cur_spk
        desired_rc = cur_reason_code
        desired_rt = cur_reason_text

        if seg.state == "speaker" and seg.speaker_id and seg.speaker_id in speaker_to_cam:
            cand_cam = speaker_to_cam[seg.speaker_id]
            if cand_cam != cur_cam and (seg.duration_ms >= pol.confirm_ms or seg.output_end_ms >= output_duration_ms):
                desired_cam = cand_cam
                desired_cut = "speaker"
                desired_spk = seg.speaker_id
                desired_rc = "active_speaker"
                desired_rt = f"说话人 {seg.speaker_id} 稳定发言，切至 {cand_cam}"
        elif seg.state in {"overlap", "unknown"}:
            if (
                wide_cam is not None
                and wide_cam != cur_cam
                and (seg.duration_ms >= pol.overlap_confirm_ms or seg.output_end_ms >= output_duration_ms)
            ):
                desired_cam = wide_cam
                desired_cut = "crosstalk_wide"
                desired_spk = None
                desired_rc = "crosstalk_overlap" if seg.state == "overlap" else "ambiguous_wide"
                desired_rt = "双人重叠抢话切全景" if seg.state == "overlap" else "说话归因存疑保守切全景"

        if desired_cam != cur_cam:
            held_ms = seg.output_start_ms - cur_start
            if held_ms >= pol.min_shot_ms:
                cut_t = seg.output_start_ms
            else:
                cut_t = cur_start + pol.min_shot_ms
                if cut_t >= seg.output_end_ms or (seg.output_end_ms - cut_t) < pol.confirm_ms:
                    continue

            if cut_t > cur_start:
                draft_shots.append(
                    _DraftShot(
                        output_start_ms=cur_start,
                        output_end_ms=cut_t,
                        camera_id=cur_cam,
                        sync_mode="locked",
                        cut_type=cur_cut_type,
                        active_speaker_id=cur_spk,
                        reason_code=cur_reason_code,
                        reason_text=cur_reason_text,
                    )
                )
            cur_start = cut_t
            cur_cam = desired_cam
            cur_cut_type = desired_cut
            cur_spk = desired_spk
            cur_reason_code = desired_rc
            cur_reason_text = desired_rt

    if cur_start < output_duration_ms:
        draft_shots.append(
            _DraftShot(
                output_start_ms=cur_start,
                output_end_ms=output_duration_ms,
                camera_id=cur_cam,
                sync_mode="locked",
                cut_type=cur_cut_type,
                active_speaker_id=cur_spk,
                reason_code=cur_reason_code,
                reason_text=cur_reason_text,
            )
        )
    draft_shots = _merge_adjacent_shots(draft_shots)

    # 6. J-Cut / L-Cut 画面边界微移（严格不触碰主音频、严格钳位在同 span 与最短镜头内）
    for idx in range(1, len(draft_shots)):
        prev_sh = draft_shots[idx - 1]
        cur_sh = draft_shots[idx]
        if prev_sh.camera_id == cur_sh.camera_id:
            continue
        if prev_sh.cut_type != "speaker" or cur_sh.cut_type != "speaker":
            continue
        cut_t = cur_sh.output_start_ms
        if any(abs(cut_t - sp_ms) < 500 for sp_ms in splice_output_positions):
            continue

        containing_span = next(
            (sp for sp in spans if sp.output_start_ms <= cut_t <= sp.output_end_ms),
            None,
        )
        if containing_span is None:
            continue

        # 检查切点前 300ms 是否存在短重叠（抢话用 J-Cut 晚切，普通换轮用 L-Cut 提前切）
        had_overlap = any(
            seg.state == "overlap" and seg.output_end_ms > cut_t - 350 and seg.output_start_ms < cut_t
            for seg in out_activity
        )
        raw_shift = int(pol.j_cut_lag_ms) if had_overlap else -int(pol.l_cut_lead_ms)
        min_allowed = max(containing_span.output_start_ms, prev_sh.output_start_ms + pol.min_shot_ms)
        max_allowed = min(containing_span.output_end_ms, cur_sh.output_end_ms - pol.min_shot_ms)
        if min_allowed >= max_allowed:
            continue
        new_cut_t = max(min_allowed, min(max_allowed, cut_t + raw_shift))
        actual_shift = new_cut_t - cut_t
        if actual_shift != 0:
            prev_sh.output_end_ms = new_cut_t
            cur_sh.output_start_ms = new_cut_t
            cur_sh.j_l_cut_ms = actual_shift

    # 7. 开场 / 结尾全景镜头（仅当存在 wide 机位且总时长 >= 3 * opening_wide_ms）
    if wide_cam is not None:
        if (
            pol.opening_wide_ms > 0
            and output_duration_ms >= 3 * pol.opening_wide_ms
            and _angle_available_for_output_range(angles_by_id[wide_cam], 0, pol.opening_wide_ms, spans)
        ):
            draft_shots = _overlay_shot(
                draft_shots,
                _DraftShot(
                    output_start_ms=0,
                    output_end_ms=pol.opening_wide_ms,
                    camera_id=wide_cam,
                    sync_mode="locked",
                    cut_type="establish",
                    active_speaker_id=None,
                    reason_code="opening_wide",
                    reason_text="开场全景建立空间感",
                ),
            )
        if (
            pol.closing_wide_ms > 0
            and output_duration_ms >= 3 * pol.closing_wide_ms
            and _angle_available_for_output_range(
                angles_by_id[wide_cam],
                output_duration_ms - pol.closing_wide_ms,
                output_duration_ms,
                spans,
            )
        ):
            draft_shots = _overlay_shot(
                draft_shots,
                _DraftShot(
                    output_start_ms=output_duration_ms - pol.closing_wide_ms,
                    output_end_ms=output_duration_ms,
                    camera_id=wide_cam,
                    sync_mode="locked",
                    cut_type="closing_wide",
                    active_speaker_id=None,
                    reason_code="closing_wide",
                    reason_text="结尾全景自然收束",
                ),
            )

    # 8. 长独白呼吸切镜（单镜 > max_single_shot_ms 时切全景或无声听者，绝不碰缺口与敏感红区）
    if pol.max_single_shot_ms > 0 and pol.breather_ms > 0:
        max_guard = 64
        for _ in range(max_guard):
            inserted_breather = False
            for sh in list(draft_shots):
                if sh.locked_by_human or sh.duration_ms <= pol.max_single_shot_ms:
                    continue
                if sh.cut_type not in {"speaker", "establish"}:
                    continue
                min_needed = 2 * pol.min_shot_ms + pol.hard_min_shot_ms
                if sh.duration_ms < min_needed:
                    continue

                b_dur = min(pol.breather_ms, sh.duration_ms - 2 * pol.min_shot_ms)
                if b_dur < pol.hard_min_shot_ms:
                    continue
                preferred_offset = max(pol.min_shot_ms, min(int(pol.max_single_shot_ms * 0.7), sh.duration_ms - pol.min_shot_ms - b_dur))
                b_s = sh.output_start_ms + preferred_offset
                b_e = b_s + b_dur

                breather_cam: str | None = None
                breather_type = "breather_wide"
                breather_reason = "长独白插入全景呼吸镜"

                if (
                    wide_cam is not None
                    and sh.camera_id != wide_cam
                    and _angle_available_for_output_range(angles_by_id[wide_cam], b_s, b_e, spans)
                ):
                    breather_cam = wide_cam
                    breather_type = "breather_wide"
                    breather_reason = "长独白超限，切全景呼吸镜缓解视觉疲劳"
                else:
                    b_slices = _output_interval_to_session_slices(b_s, b_e, spans)
                    for l_cam in closeup_cams:
                        if l_cam == sh.camera_id:
                            continue
                        if not _angle_available_for_output_range(angles_by_id[l_cam], b_s, b_e, spans):
                            continue
                        l_spk = cam_to_speaker.get(l_cam)
                        safe_listener = True
                        for _, _, ps_s, ps_e, _ in b_slices:
                            if is_interval_overlapping_any(ps_s, ps_e, forbidden_reaction_ranges):
                                safe_listener = False
                                break
                            if not _is_listener_silent_in_session(l_spk, ps_s, ps_e, resolved_activity):
                                safe_listener = False
                                break
                        if safe_listener:
                            breather_cam = l_cam
                            breather_type = "breather_reaction"
                            breather_reason = f"长独白超限，切无声听者机位 {l_cam} 呼吸镜"
                            break

                if breather_cam is not None:
                    draft_shots = _overlay_shot(
                        draft_shots,
                        _DraftShot(
                            output_start_ms=b_s,
                            output_end_ms=b_e,
                            camera_id=breather_cam,
                            sync_mode="locked",
                            cut_type=breather_type,
                            active_speaker_id=sh.active_speaker_id,
                            reason_code=breather_type,
                            reason_text=breather_reason,
                        ),
                    )
                    inserted_breather = True
                    break
            if not inserted_breather:
                break

    markers: list[dict[str, Any]] = []

    # 9. Paper Edit 内部精剪缝处理：跨说话人缝精准对齐切镜；同说话人跳切缝无痕遮罩（jumpcut_reaction / jumpcut_wide）
    if splices:
        for sp in splices:
            sp_out = int(sp["output_ms"])
            if sp_out <= 0 or sp_out >= output_duration_ms:
                continue

            sh_before = _shot_at_time(draft_shots, max(0, sp_out - 1))
            sh_after = _shot_at_time(draft_shots, min(output_duration_ms - 1, sp_out))
            if sh_before is None or sh_after is None:
                continue

            spk_before = _dominant_speaker_at_output(out_activity, max(0, sp_out - 1500), sp_out)
            spk_after = _dominant_speaker_at_output(out_activity, sp_out, min(output_duration_ms, sp_out + 1500))
            is_cross_speaker = (
                spk_before is not None
                and spk_after is not None
                and spk_before != spk_after
            )
            same_speaker = (
                (spk_before is not None and spk_after is not None and spk_before == spk_after)
                or ((spk_before is None or spk_after is None) and sh_before.camera_id == sh_after.camera_id)
            )
            sp["same_speaker"] = bool(same_speaker)

            # 跨说话人精剪缝：绝不按同说话人跳切借镜遮罩，而是绕过 confirm_ms 滞后直接将切镜对齐至 sp_out
            if is_cross_speaker:
                target_cam = speaker_to_cam.get(spk_after) if spk_after is not None else None
                if (
                    target_cam is not None
                    and target_cam in angles_by_id
                    and target_cam != sh_after.camera_id
                    and not sh_after.locked_by_human
                    and not sh_after.is_gap_black
                    and sh_after.cut_type not in {"establish", "closing_wide"}
                ):
                    idx_after = next((i for i, s in enumerate(draft_shots) if s is sh_after), None)
                    turn_end = sp_out
                    seen_target_spk = False
                    for seg in out_activity:
                        if seg.output_end_ms <= sp_out:
                            continue
                        if seg.state == "speaker" and seg.speaker_id == spk_after:
                            seen_target_spk = True
                            turn_end = seg.output_end_ms
                        elif seg.state == "silence":
                            if not seen_target_spk and (seg.output_end_ms - sp_out) <= 1500:
                                continue
                            if seen_target_spk and seg.duration_ms <= 1500:
                                continue
                            break
                        else:
                            break

                    next_is_target = (
                        idx_after is not None
                        and idx_after + 1 < len(draft_shots)
                        and draft_shots[idx_after + 1].camera_id == target_cam
                    )
                    if next_is_target and sh_after.output_end_ms <= max(turn_end, sp_out + pol.confirm_ms + pol.min_shot_ms):
                        snap_end = sh_after.output_end_ms
                    else:
                        snap_end = min(sh_after.output_end_ms, turn_end)

                    if snap_end > sp_out and _angle_available_for_output_range(
                        angles_by_id[target_cam], sp_out, snap_end, spans
                    ):
                        draft_shots = _overlay_shot(
                            draft_shots,
                            _DraftShot(
                                output_start_ms=sp_out,
                                output_end_ms=snap_end,
                                camera_id=target_cam,
                                sync_mode="locked",
                                cut_type="speaker",
                                active_speaker_id=spk_after,
                                reason_code="cross_speaker_splice_snap",
                                reason_text=f"跨说话人精剪缝 {sp_out}ms 精准切至 {spk_after} 机位 {target_cam}",
                            ),
                        )
                        draft_shots = _merge_adjacent_shots(draft_shots)
                continue

            if not pol.hide_jumpcuts:
                continue
            if not same_speaker or sh_before.camera_id != sh_after.camera_id:
                continue

            hidden = False
            prev_sess_end = int(sp["prev_session_end_ms"])
            next_sess_start = int(sp["next_session_start_ms"])

            # 9A：可选听者无声反应镜桥接（严禁跨越缺口，严禁触碰任何敏感红区，严禁腹语错口型与自跳切！）
            if pol.reaction_bridge:
                b_s = max(0, sp_out - 900)
                b_e = min(output_duration_ms, sp_out + 1400)
                req_dur = b_e - b_s
                if req_dur >= pol.hard_min_shot_ms:
                    lead_in = sp_out - b_s
                    candidate_starts = [
                        max(0, prev_sess_end - lead_in),
                        max(0, next_sess_start),
                        max(0, prev_sess_end - req_dur),
                    ]
                    pre_bridge_shot = _shot_at_time(draft_shots, b_s - 1) if b_s > 0 else None
                    post_bridge_shot = _shot_at_time(draft_shots, b_e) if b_e < output_duration_ms else None
                    post_bridge_next_shot: _DraftShot | None = None
                    if post_bridge_shot is not None and (post_bridge_shot.output_end_ms - b_e) < pol.hard_min_shot_ms:
                        post_bridge_next_shot = (
                            _shot_at_time(draft_shots, post_bridge_shot.output_end_ms)
                            if post_bridge_shot.output_end_ms < output_duration_ms
                            else None
                        )
                    for l_cam in closeup_cams:
                        if l_cam == sh_before.camera_id:
                            continue
                        l_ang = angles_by_id[l_cam]
                        l_spk = cam_to_speaker.get(l_cam)
                        # 硬安全边界 0A：绝不借用即将发言者的静默画面覆盖其本人声音（防腹语口型错位）
                        if l_spk is not None and spk_after is not None and l_spk == spk_after:
                            continue
                        if l_spk is not None and any(
                            seg.state == "speaker"
                            and seg.speaker_id == l_spk
                            and seg.output_end_ms > sp_out
                            and seg.output_start_ms < b_e
                            for seg in out_activity
                        ):
                            continue
                        # 硬安全边界 0B：严禁在反应桥前后造成 l_cam -> l_cam 同机位自跳切
                        if pre_bridge_shot is not None and pre_bridge_shot.camera_id == l_cam:
                            continue
                        if post_bridge_shot is not None and post_bridge_shot.camera_id == l_cam:
                            continue
                        if post_bridge_next_shot is not None and post_bridge_next_shot.camera_id == l_cam:
                            continue
                        chosen_win: tuple[int, int] | None = None
                        for cand_s in candidate_starts:
                            cand_e = cand_s + req_dur
                            # 硬安全边界 1：严禁借用任何敏感红区区间
                            if is_interval_overlapping_any(cand_s, cand_e, forbidden_reaction_ranges):
                                continue
                            # 硬安全边界 2：必须位于单一连续未中断分卷内
                            if not _angle_single_clip_covers(l_ang, cand_s, cand_e):
                                continue
                            # 硬安全边界 3：听者嘴部/音频必须严格验证为静默
                            if not _is_listener_silent_in_session(l_spk, cand_s, cand_e, resolved_activity):
                                continue
                            chosen_win = (cand_s, cand_e)
                            break
                        if chosen_win is not None:
                            candidate_shots = _overlay_shot(
                                draft_shots,
                                _DraftShot(
                                    output_start_ms=b_s,
                                    output_end_ms=b_e,
                                    camera_id=l_cam,
                                    sync_mode="borrowed_silent_reaction",
                                    cut_type="jumpcut_reaction",
                                    active_speaker_id=spk_after or spk_before,
                                    reason_code="jumpcut_reaction_bridge",
                                    reason_text=f"借用无声听者机位 {l_cam} 连续画面无痕桥接跳切缝",
                                    hides_splice_ms=sp_out,
                                    borrowed_session_start_ms=chosen_win[0],
                                    borrowed_session_end_ms=chosen_win[1],
                                ),
                            )
                            after_overlay = (
                                _shot_at_time(candidate_shots, b_e) if b_e < output_duration_ms else None
                            )
                            if after_overlay is not None and after_overlay.camera_id == l_cam:
                                continue
                            draft_shots = candidate_shots
                            sp["hidden_by"] = "jumpcut_reaction"
                            hidden = True
                            break

            # 9B：默认最稳妥方案——在跳切缝精准瞬间切换全景 / 特写反打景别
            if not hidden:
                alt_cam: str | None = None
                if sh_before.camera_id != wide_cam and wide_cam is not None:
                    alt_cam = wide_cam
                elif sh_before.camera_id == wide_cam:
                    spk_cam = speaker_to_cam.get(spk_after or spk_before or "")
                    if spk_cam and spk_cam != wide_cam:
                        alt_cam = spk_cam
                    elif closeup_cams:
                        alt_cam = closeup_cams[0]
                else:
                    alt_cam = next((c for c in preferred_order if c != sh_before.camera_id), None)

                if alt_cam is not None:
                    post_end = min(output_duration_ms, sp_out + max(pol.min_shot_ms, 3000))
                    # 若距当前镜头末尾剩余不足 hard_min_shot_ms，则顺延至镜头末尾防碎片
                    if sh_after.output_end_ms > post_end and (sh_after.output_end_ms - post_end) < pol.hard_min_shot_ms:
                        post_end = sh_after.output_end_ms
                    if post_end > sp_out and _angle_available_for_output_range(angles_by_id[alt_cam], sp_out, post_end, spans):
                        is_wide_cutaway = wide_cam is not None and alt_cam == wide_cam
                        cut_type_9b = "jumpcut_wide" if is_wide_cutaway else "jumpcut_reaction"
                        reason_code_9b = "jumpcut_wide_cut" if is_wide_cutaway else "jumpcut_reaction_cut"
                        reason_text_9b = (
                            f"在精剪跳切缝 {sp_out}ms 处精准切至全景机位 {alt_cam} 隐藏跳切"
                            if is_wide_cutaway
                            else f"在精剪跳切缝 {sp_out}ms 处精准切至同期反打机位 {alt_cam} 隐藏跳切"
                        )
                        draft_shots = _overlay_shot(
                            draft_shots,
                            _DraftShot(
                                output_start_ms=sp_out,
                                output_end_ms=post_end,
                                camera_id=alt_cam,
                                sync_mode="locked",
                                cut_type=cut_type_9b,
                                active_speaker_id=spk_after or spk_before,
                                reason_code=reason_code_9b,
                                reason_text=reason_text_9b,
                                hides_splice_ms=sp_out,
                            ),
                        )
                        sp["hidden_by"] = cut_type_9b
                        hidden = True

            if not hidden:
                markers.append(
                    {
                        "name": f"未遮罩跳切 ({sp['splice_id']})",
                        "output_start_ms": sp_out,
                        "duration_ms": 0,
                        "color": "RED",
                        "kind": "warning",
                        "note": f"同机位 {sh_before.camera_id} 在 {sp_out}ms 存在精剪跳切，无可用替代机位",
                    }
                )

    # 10. 应用既有的人工锁镜覆盖（优先级高于自动导播，但仍受机位可用性护栏约束）
    for ov in existing_overrides or ():
        if not isinstance(ov, Mapping):
            continue
        ov_cam = str(ov.get("camera_id") or "").strip()
        if ov_cam not in angles_by_id:
            continue
        ov_s = max(0, int(ov.get("output_start_ms", 0)))
        ov_e = min(output_duration_ms, int(ov.get("output_end_ms", 0)))
        if ov_e <= ov_s:
            continue
        draft_shots = _overlay_shot(
            draft_shots,
            _DraftShot(
                output_start_ms=ov_s,
                output_end_ms=ov_e,
                camera_id=ov_cam,
                sync_mode="locked",
                cut_type="manual_override",
                locked_by_human=bool(ov.get("locked_by_human", True)),
                active_speaker_id=cam_to_speaker.get(ov_cam),
                reason_code="manual_override",
                reason_text=f"人工锁定机位 {ov_cam}",
            ),
        )

    review_flags: list[dict[str, Any]] = []

    # 11. 最高优先级护栏：强制机位物理可用性（避开 coverage_gaps_ms；全机位无覆盖时显式黑屏占位）
    draft_shots = _enforce_camera_availability(
        draft_shots,
        spans,
        angles_by_id,
        wide_cam,
        preferred_order,
        markers,
        review_flags,
    )

    # 12. 确定性后处理：合并同机位、清理微镜头 (< hard_min_shot_ms)、消除 A->B->A 抖动
    draft_shots = _merge_adjacent_shots(draft_shots)

    # 12A：清理非强制微镜头
    protected_types = {"fallback", "jumpcut_wide", "jumpcut_reaction", "manual_override"}
    changed = True
    while changed and len(draft_shots) > 1:
        changed = False
        for i, sh in enumerate(draft_shots):
            if (
                sh.duration_ms >= pol.hard_min_shot_ms
                or sh.locked_by_human
                or sh.is_gap_black
                or sh.cut_type in protected_types
                or sh.reason_code == "cross_speaker_splice_snap"
            ):
                continue
            neighbors: list[int] = []
            if i > 0:
                neighbors.append(i - 1)
            if i + 1 < len(draft_shots):
                neighbors.append(i + 1)
            neighbors.sort(key=lambda idx: draft_shots[idx].duration_ms, reverse=True)
            for nb_idx in neighbors:
                nb = draft_shots[nb_idx]
                if nb.sync_mode == "locked" and not nb.is_gap_black and _angle_available_for_output_range(
                    angles_by_id[nb.camera_id], sh.output_start_ms, sh.output_end_ms, spans
                ):
                    if nb_idx < i:
                        nb.output_end_ms = sh.output_end_ms
                    else:
                        nb.output_start_ms = sh.output_start_ms
                    draft_shots.pop(i)
                    draft_shots = _merge_adjacent_shots(draft_shots)
                    changed = True
                    break
            if changed:
                break

    # 12B：消除 A -> B -> A 短暂微抖动
    changed = True
    while changed and len(draft_shots) >= 3:
        changed = False
        for i in range(1, len(draft_shots) - 1):
            prev_sh = draft_shots[i - 1]
            mid_sh = draft_shots[i]
            next_sh = draft_shots[i + 1]
            if (
                prev_sh.camera_id == next_sh.camera_id
                and mid_sh.duration_ms < pol.min_shot_ms
                and not mid_sh.locked_by_human
                and not mid_sh.is_gap_black
                and not prev_sh.is_gap_black
                and not next_sh.is_gap_black
                and mid_sh.cut_type not in protected_types
                and mid_sh.reason_code != "cross_speaker_splice_snap"
                and prev_sh.sync_mode == "locked"
                and next_sh.sync_mode == "locked"
                and _angle_available_for_output_range(
                    angles_by_id[prev_sh.camera_id], mid_sh.output_start_ms, mid_sh.output_end_ms, spans
                )
            ):
                prev_sh.output_end_ms = next_sh.output_end_ms
                draft_shots.pop(i + 1)
                draft_shots.pop(i)
                draft_shots = _merge_adjacent_shots(draft_shots)
                changed = True
                break

    draft_shots = _merge_adjacent_shots(draft_shots)
    if not draft_shots:
        draft_shots = [
            _DraftShot(
                output_start_ms=0,
                output_end_ms=output_duration_ms,
                camera_id=default_cam,
                sync_mode="locked",
                cut_type="fallback",
                reason_code="empty_fallback",
                reason_text="兜底默认机位",
            )
        ]
    draft_shots[0].output_start_ms = 0
    draft_shots[-1].output_end_ms = output_duration_ms

    # 13. 编译逻辑 Shot -> 执行单元 pieces[]
    compiled_shots: list[dict[str, Any]] = []
    for idx, sh in enumerate(draft_shots, start=1):
        ang = angles_by_id[sh.camera_id]
        pieces = _compile_shot_pieces(
            sh,
            ang,
            spans,
            pol,
            markers=markers,
            review_flags=review_flags,
        )
        compiled_shots.append(
            {
                "shot_id": f"shot_{idx:04d}",
                "camera_id": sh.camera_id,
                "output_start_ms": int(sh.output_start_ms),
                "output_end_ms": int(sh.output_end_ms),
                "sync_mode": sh.sync_mode,
                "cut_type": sh.cut_type,
                "locked_by_human": bool(sh.locked_by_human),
                "active_speaker_id": sh.active_speaker_id,
                "reason_code": sh.reason_code,
                "reason_text": sh.reason_text or f"机位 {sh.camera_id}",
                "hides_splice_ms": sh.hides_splice_ms,
                "j_l_cut_ms": int(sh.j_l_cut_ms),
                "pieces": pieces,
            }
        )

    # 14. 汇总四色语义 Markers（BLUE 章节 / YELLOW 金句 / RED 风险告警 / PURPLE 敏感红区）并透传结构化 chapters
    resolved_chapters = _extract_and_project_chapters(
        handoff,
        spans,
        output_duration_ms,
        source_time_map,
    )
    for ch in resolved_chapters:
        cs = int(ch["start_ms"])
        ce = int(ch["end_ms"])
        title = str(ch.get("title") or ch.get("short_title") or ch.get("chapter_id") or "章节").strip()
        markers.append(
            {
                "name": title,
                "output_start_ms": cs,
                "duration_ms": max(0, ce - cs),
                "color": "BLUE",
                "kind": "chapter",
                "note": str(ch.get("summary") or "").strip(),
            }
        )
    if isinstance(handoff, Mapping):
        for q in handoff.get("quotes") or []:
            if not isinstance(q, Mapping):
                continue
            qs = max(0, min(output_duration_ms, int(q.get("start_ms", 0))))
            qe = max(qs, min(output_duration_ms, int(q.get("end_ms", qs))))
            qtext = str(q.get("text") or q.get("quote_id") or "金句").strip()
            markers.append(
                {
                    "name": qtext[:48],
                    "output_start_ms": qs,
                    "duration_ms": max(0, qe - qs),
                    "color": "YELLOW",
                    "kind": "quote",
                    "note": qtext[:200],
                }
            )

    # 同步不可靠告警 -> RED marker
    for ang in angles:
        for clip in ang.get("clips") or []:
            if isinstance(clip, Mapping) and not bool(clip.get("reliable", True)):
                cs = max(0, int(clip.get("session_start_ms", 0)))
                ce = max(cs + 1, int(clip.get("session_end_ms", cs + 1)))
                projected = _project_session_range_to_output(cs, ce, spans)
                at_ms = projected[0][0] if projected else 0
                markers.append(
                    {
                        "name": f"同步低置信 ({clip.get('clip_id')})",
                        "output_start_ms": int(at_ms),
                        "duration_ms": 0,
                        "color": "RED",
                        "kind": "warning",
                        "note": f"分卷 {clip.get('clip_id')} 声学同步不可靠，建议核查或注入手动锚点",
                    }
                )

    # 全部敏感红区投影到输出时间轴 -> PURPLE marker
    for rz in resolved_redactions:
        if not isinstance(rz, Mapping):
            continue
        rs = int(rz.get("session_start_ms", 0))
        re_ = int(rz.get("session_end_ms", 0))
        if re_ <= rs:
            continue
        for po_s, po_e in _project_session_range_to_output(rs, re_, spans):
            markers.append(
                {
                    "name": f"[敏感红区:{rz.get('zone_id')}] {rz.get('trigger', 'redaction')}",
                    "output_start_ms": int(po_s),
                    "duration_ms": max(0, int(po_e - po_s)),
                    "color": "PURPLE",
                    "kind": "redaction",
                    "note": str(rz.get("excerpt") or "").strip(),
                }
            )

    markers.sort(key=lambda m: (int(m["output_start_ms"]), str(m["color"]), str(m["name"])))

    sync_sha = canonical_sha256(sync_manifest, strip_volatile=True)
    spans_dicts = [sp.to_dict() for sp in spans]
    edit_sha = canonical_sha256({"sync_manifest_sha256": sync_sha, "source_spans": spans_dicts})

    span_speeds = [round(float(sp.speed), 6) for sp in spans]
    uniform_speed = span_speeds[0] if len(set(span_speeds)) == 1 else None

    next_revision = max(1, int(base_plan_revision) + 1) if int(base_plan_revision) > 0 else 1
    plan: dict[str, Any] = {
        "schema_version": SCHEMA_MULTICAM_PLAN,
        "project_id": project_id,
        "cut_name": str(cut_name),
        "sync_manifest_sha256": sync_sha,
        "edit_sha256": edit_sha,
        "revision": next_revision,
        "plan_revision": next_revision,
        "plan_version": next_revision,
        "fps_num": fps_num,
        "fps_den": fps_den,
        "output_duration_ms": int(output_duration_ms),
        "target_size": resolved_size,
        "package_mode": package_mode,
        "policy": pol.to_dict(),
        "speaker_camera_map": dict(speaker_to_cam),
        "source_spans": spans_dicts,
        "source_time_map": [dict(m) for m in source_time_map],
        "transcript_needs_time_remap": bool(need_transcript_time_remap),
        "splices": splices,
        "redaction_zones": resolved_redactions,
        "chapters": resolved_chapters,
        "shots": compiled_shots,
        "markers": markers,
        "review_flags": review_flags,
        "warnings": list(sync_manifest.get("warnings") or []),
        "summary": _compute_plan_summary(compiled_shots, splices, resolved_redactions),
    }
    if uniform_speed is not None:
        plan["pacing_speed"] = uniform_speed
        plan["speed"] = uniform_speed
    plan_sha = _compute_plan_sha256(plan)
    plan["plan_sha256"] = plan_sha
    plan["plan_fingerprint"] = plan_sha

    plan_errors = validate_contract(plan, SCHEMA_MULTICAM_PLAN)
    if plan_errors:
        raise ValueError("生成的 talkcut.multicam_plan/v1 未通过契约校验：" + "; ".join(plan_errors))

    if out_path is not None:
        atomic_write_json(out_path, plan)
    return plan


# ============ 人工切镜覆写与版本防冲突 ============


def apply_shot_override(
    plan: Mapping[str, Any],
    sync_manifest: Mapping[str, Any],
    *,
    camera_id: str,
    shot_id: str | None = None,
    output_start_ms: int | None = None,
    output_end_ms: int | None = None,
    lock: bool = True,
    expect_edit_sha: str | None = None,
    expect_plan_revision: int | None = None,
    expect_plan_version: int | None = None,
    expect_plan_sha: str | None = None,
    expect_plan_fingerprint: str | None = None,
) -> dict[str, Any]:
    """人工指定目标镜头或时间区间的机位并重新编译 `pieces[]`，附带版本哈希、单调修订号与缺口可用性校验。"""

    if expect_edit_sha is not None and str(expect_edit_sha) != str(plan.get("edit_sha256") or ""):
        raise ValueError(
            f"edit_sha256 冲突：期望 {expect_edit_sha!r}，当前计划为 {plan.get('edit_sha256')!r}，拒绝应用过期锁镜覆盖"
        )

    cur_plan_rev = int(plan.get("plan_revision", plan.get("revision", 1)))
    if expect_plan_revision is not None and cur_plan_rev != int(expect_plan_revision):
        raise ValueError(
            f"plan_revision 冲突：期望 {expect_plan_revision!r}，当前计划为 {cur_plan_rev!r}，拒绝应用过期锁镜覆盖"
        )

    cur_plan_ver = int(plan.get("plan_version", cur_plan_rev))
    if expect_plan_version is not None and cur_plan_ver != int(expect_plan_version):
        raise ValueError(
            f"plan_version 冲突：期望 {expect_plan_version!r}，当前计划为 {cur_plan_ver!r}，拒绝应用过期锁镜覆盖"
        )

    live_plan_sha = _compute_plan_sha256(plan)
    if expect_plan_sha is not None:
        stored_plan_sha = str(plan.get("plan_sha256") or live_plan_sha)
        if str(expect_plan_sha) != stored_plan_sha or str(expect_plan_sha) != live_plan_sha:
            raise ValueError(
                f"plan_sha256 冲突：期望 {expect_plan_sha!r}，当前计划为 {live_plan_sha!r} (stored={stored_plan_sha!r})，拒绝应用过期锁镜覆盖"
            )

    if expect_plan_fingerprint is not None:
        stored_plan_fp = str(plan.get("plan_fingerprint") or plan.get("plan_sha256") or live_plan_sha)
        if str(expect_plan_fingerprint) != stored_plan_fp or str(expect_plan_fingerprint) != live_plan_sha:
            raise ValueError(
                f"plan_fingerprint 冲突：期望 {expect_plan_fingerprint!r}，当前计划为 {live_plan_sha!r} (stored={stored_plan_fp!r})，拒绝应用过期锁镜覆盖"
            )

    angles_by_id = {str(a["camera_id"]): a for a in (sync_manifest.get("angles") or []) if isinstance(a, Mapping)}
    if camera_id not in angles_by_id:
        raise ValueError(f"未知目标机位：{camera_id!r}，可用机位：{sorted(angles_by_id)}")

    updated = copy.deepcopy(dict(plan))
    output_duration_ms = int(updated["output_duration_ms"])
    shots_list = list(updated.get("shots") or [])
    if not shots_list:
        raise ValueError("计划 shots 为空，无法应用人工覆盖")

    if shot_id is not None:
        target = next((s for s in shots_list if s.get("shot_id") == shot_id), None)
        if target is None:
            raise ValueError(f"未找到目标镜头：{shot_id!r}")
        ov_s = int(output_start_ms) if output_start_ms is not None else int(target["output_start_ms"])
        ov_e = int(output_end_ms) if output_end_ms is not None else int(target["output_end_ms"])
    else:
        if output_start_ms is None or output_end_ms is None:
            raise ValueError("未指定 shot_id 时必须同时提供 output_start_ms 与 output_end_ms")
        ov_s = int(output_start_ms)
        ov_e = int(output_end_ms)

    if ov_s < 0 or ov_e > output_duration_ms or ov_e <= ov_s:
        raise ValueError(
            f"目标覆盖区间 [{ov_s}, {ov_e}) 非法，必须在 [0, {output_duration_ms}] 范围内且终点大于起点"
        )

    raw_spans = updated.get("source_spans") or []
    spans: list[_OutputSpan] = []
    for idx, sp in enumerate(raw_spans):
        spans.append(
            _OutputSpan(
                span_index=idx,
                session_start_ms=int(sp.get("session_start_ms", sp.get("source_start_ms", 0))),
                session_end_ms=int(sp.get("session_end_ms", sp.get("source_end_ms", output_duration_ms))),
                output_start_ms=int(sp.get("output_start_ms", sp.get("out_start_ms", 0))),
                output_end_ms=int(sp.get("output_end_ms", sp.get("out_end_ms", output_duration_ms))),
                speed=float(sp.get("speed", 1.0) or 1.0),
            )
        )
    if not spans:
        spans = [_OutputSpan(0, 0, output_duration_ms, 0, output_duration_ms, 1.0)]

    # 校验目标机位在覆盖区间是否存在录制缺口
    target_angle = angles_by_id[camera_id]
    if not _angle_available_for_output_range(target_angle, ov_s, ov_e, spans):
        raise ValueError(f"机位 {camera_id!r} 在目标区间 [{ov_s}, {ov_e}) 存在录制缺口或无素材覆盖，拒绝覆盖")

    raw_pol = updated.get("policy") if isinstance(updated.get("policy"), Mapping) else {}
    pol_kwargs = {k: raw_pol[k] for k in MulticamDirectorPolicy.__dataclass_fields__ if k in raw_pol}
    pol = MulticamDirectorPolicy(**pol_kwargs)

    # 保留全部未改动镜头的原始 shot_id，仅对受拆分的子段与新增覆写段派生唯一后缀 ID
    used_shot_ids: set[str] = {str(s.get("shot_id") or "") for s in shots_list if s.get("shot_id")}
    exact_match_shot = next(
        (s for s in shots_list if int(s["output_start_ms"]) == ov_s and int(s["output_end_ms"]) == ov_e),
        None,
    )
    first_overlap_shot = next(
        (s for s in shots_list if int(s["output_end_ms"]) > ov_s and int(s["output_start_ms"]) < ov_e),
        None,
    )
    if exact_match_shot is not None and exact_match_shot.get("shot_id"):
        override_shot_id = str(exact_match_shot["shot_id"])
    else:
        anchor_base = str((first_overlap_shot or {}).get("shot_id") or "shot")
        override_shot_id = _mint_unique_shot_id(anchor_base, "ov", used_shot_ids)

    new_shots: list[dict[str, Any]] = []
    inserted = False

    def _recompile_trimmed(orig_shot: Mapping[str, Any], ns: int, ne: int, *, side_suffix: str) -> dict[str, Any]:
        cid = str(orig_shot["camera_id"])
        ds = _DraftShot(
            output_start_ms=ns,
            output_end_ms=ne,
            camera_id=cid,
            sync_mode="locked",
            cut_type=str(orig_shot.get("cut_type") or "speaker"),
            locked_by_human=bool(orig_shot.get("locked_by_human", False)),
            active_speaker_id=orig_shot.get("active_speaker_id"),
            reason_code=str(orig_shot.get("reason_code") or "speaker"),
            reason_text=str(orig_shot.get("reason_text") or ""),
            hides_splice_ms=orig_shot.get("hides_splice_ms"),
            j_l_cut_ms=int(orig_shot.get("j_l_cut_ms", 0)),
        )
        copy_sh = copy.deepcopy(dict(orig_shot))
        copy_sh["shot_id"] = _mint_unique_shot_id(str(orig_shot.get("shot_id") or "shot"), side_suffix, used_shot_ids)
        copy_sh["output_start_ms"] = ns
        copy_sh["output_end_ms"] = ne
        copy_sh["sync_mode"] = "locked"
        copy_sh["pieces"] = _compile_shot_pieces(ds, angles_by_id[cid], spans, pol)
        return copy_sh

    override_draft = _DraftShot(
        output_start_ms=ov_s,
        output_end_ms=ov_e,
        camera_id=camera_id,
        sync_mode="locked",
        cut_type="manual_override",
        locked_by_human=bool(lock),
        active_speaker_id=None,
        reason_code="manual_override",
        reason_text=f"人工覆盖指定机位 {camera_id}",
    )
    override_compiled: dict[str, Any] = {
        "shot_id": override_shot_id,
        "camera_id": camera_id,
        "output_start_ms": ov_s,
        "output_end_ms": ov_e,
        "sync_mode": "locked",
        "cut_type": "manual_override",
        "locked_by_human": bool(lock),
        "active_speaker_id": None,
        "reason_code": "manual_override",
        "reason_text": f"人工覆盖指定机位 {camera_id}",
        "hides_splice_ms": None,
        "j_l_cut_ms": 0,
        "pieces": _compile_shot_pieces(override_draft, target_angle, spans, pol),
    }

    for sh in shots_list:
        s0 = int(sh["output_start_ms"])
        s1 = int(sh["output_end_ms"])
        if s1 <= ov_s:
            new_shots.append(sh)
            continue
        if s0 >= ov_e:
            if not inserted:
                new_shots.append(override_compiled)
                inserted = True
            new_shots.append(sh)
            continue
        if s0 < ov_s:
            new_shots.append(_recompile_trimmed(sh, s0, ov_s, side_suffix="a"))
        if not inserted:
            new_shots.append(override_compiled)
            inserted = True
        if s1 > ov_e:
            new_shots.append(_recompile_trimmed(sh, ov_e, s1, side_suffix="b"))

    if not inserted:
        new_shots.append(override_compiled)

    new_shots.sort(key=lambda item: (int(item["output_start_ms"]), int(item["output_end_ms"])))
    for sh in new_shots:
        cam_id = str(sh["camera_id"])
        for piece in sh.get("pieces") or []:
            if isinstance(piece, dict) and "camera_id" not in piece:
                piece["camera_id"] = cam_id

    next_rev = cur_plan_rev + 1
    updated["shots"] = new_shots
    updated["revision"] = next_rev
    updated["plan_revision"] = next_rev
    updated["plan_version"] = next_rev
    updated["summary"] = _compute_plan_summary(
        new_shots,
        updated.get("splices") or [],
        updated.get("redaction_zones") or [],
    )
    new_plan_sha = _compute_plan_sha256(updated)
    updated["plan_sha256"] = new_plan_sha
    updated["plan_fingerprint"] = new_plan_sha

    errs = validate_contract(updated, SCHEMA_MULTICAM_PLAN)
    if errs:
        raise ValueError("应用人工覆盖后的 talkcut.multicam_plan/v1 未通过契约校验：" + "; ".join(errs))
    return updated


__all__ = [
    "MulticamDirectorPolicy",
    "apply_shot_override",
    "build_multicam_plan",
    "compute_plan_sha256",
]
