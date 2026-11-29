"""10ms RMS 自适应底噪死气检测与句间/句内停顿自动压实（含自然呼吸爬坡保护）。"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any

from ..features import AudioFrame
from ..models import Transcript


@dataclass(frozen=True)
class GapCompactConfig:
    """死气压实参数配置。"""

    max_inter_gap_ms: int = 280
    max_intra_gap_ms: int = 180
    noise_floor_percentile: float = 8.0
    silence_margin_db: float = 7.0
    min_dynamic_range_db: float = 10.0
    breath_guard_ms: int = 85
    edge_guard_ms: int = 50
    min_fragment_ms: int = 120
    compact_intra_sentence: bool = True

    def validate(self) -> None:
        if self.max_inter_gap_ms < 60 or self.max_intra_gap_ms < 60:
            raise ValueError("max_inter_gap_ms 与 max_intra_gap_ms 不得小于 60ms（推荐范围 [80, 1000]ms）")
        if self.min_fragment_ms < 40:
            raise ValueError("min_fragment_ms 不得小于 40ms")
        if self.breath_guard_ms < 0 or self.edge_guard_ms < 0:
            raise ValueError("breath_guard_ms 与 edge_guard_ms 不能为负数")


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return -120.0
    ordered = sorted(values)
    idx = (len(ordered) - 1) * (max(0.0, min(100.0, pct)) / 100.0)
    lo = int(idx)
    hi = min(len(ordered) - 1, lo + 1)
    frac = idx - lo
    return ordered[lo] * (1.0 - frac) + ordered[hi] * frac


def find_quiet_gaps(
    frames_10ms: list[AudioFrame],
    start_ms: int,
    end_ms: int,
    threshold_db: float,
    *,
    min_len_ms: int = 60,
) -> list[tuple[int, int]]:
    """在 [start_ms, end_ms] 内查找全部连续低于 threshold_db 且时长 >= min_len_ms 的静音段。"""

    if end_ms <= start_ms or not frames_10ms:
        return []

    gaps: list[tuple[int, int]] = []
    run_start: int | None = None
    run_end = 0

    for frame in frames_10ms:
        if frame.end_ms <= start_ms:
            continue
        if frame.start_ms >= end_ms:
            break
        fs = max(start_ms, frame.start_ms)
        fe = min(end_ms, frame.end_ms)
        if fe <= fs:
            continue
        if frame.rms_db < threshold_db:
            if run_start is None:
                run_start = fs
            run_end = fe
        else:
            if run_start is not None and (run_end - run_start) >= min_len_ms:
                gaps.append((run_start, run_end))
            run_start = None

    if run_start is not None and (run_end - run_start) >= min_len_ms:
        gaps.append((run_start, run_end))
    return gaps


def find_longest_quiet_gap(
    frames_10ms: list[AudioFrame],
    start_ms: int,
    end_ms: int,
    threshold_db: float,
    *,
    min_len_ms: int = 60,
) -> tuple[int, int] | None:
    """在 [start_ms, end_ms] 内返回最长的静音区间 (gap_start_ms, gap_end_ms)。"""

    gaps = find_quiet_gaps(frames_10ms, start_ms, end_ms, threshold_db, min_len_ms=min_len_ms)
    if not gaps:
        return None
    return max(gaps, key=lambda item: item[1] - item[0])


def _has_soft_breath_ramp(
    frames_10ms: list[AudioFrame],
    gap_end_ms: int,
    silence_th_db: float,
) -> bool:
    """检查静音段右侧 [ge - 140ms, ge + 40ms] 是否存在柔和吸气爬坡，避免把吸气起音硬切掉。"""

    win_start = gap_end_ms - 140
    win_end = gap_end_ms + 40
    low_db = min(-38.0, silence_th_db - 4.0)
    high_db = max(-32.0, silence_th_db + 12.0)
    ramp_hits = 0
    for frame in frames_10ms:
        if frame.end_ms <= win_start:
            continue
        if frame.start_ms >= win_end:
            break
        if low_db <= frame.rms_db <= high_db:
            ramp_hits += 1
    return ramp_hits >= 2


def _trailing_quiet_ms(frames_10ms: list[AudioFrame], start_ms: int, end_ms: int, threshold_db: float) -> int:
    """测量区间尾部紧贴 end_ms 的连续静音时长。"""

    quiet_start = end_ms
    for frame in reversed(frames_10ms):
        if frame.start_ms >= end_ms:
            continue
        if frame.end_ms <= start_ms:
            break
        if frame.rms_db < threshold_db:
            quiet_start = max(start_ms, frame.start_ms)
        else:
            break
    return max(0, end_ms - quiet_start)


def _leading_quiet_ms(frames_10ms: list[AudioFrame], start_ms: int, end_ms: int, threshold_db: float) -> int:
    """测量区间头部紧贴 start_ms 的连续静音时长。"""

    quiet_end = start_ms
    for frame in frames_10ms:
        if frame.end_ms <= start_ms:
            continue
        if frame.start_ms >= end_ms:
            break
        if frame.rms_db < threshold_db:
            quiet_end = min(end_ms, frame.end_ms)
        else:
            break
    return max(0, quiet_end - start_ms)


def _clone_range(
    base: dict[str, Any],
    *,
    start_ms: int,
    end_ms: int,
    source_segment_ids: list[str] | None = None,
    adjustment_reason: str | None = None,
) -> dict[str, Any]:
    item = copy.deepcopy(base)
    item["start_ms"] = int(start_ms)
    item["end_ms"] = int(end_ms)
    if source_segment_ids is not None:
        item["source_segment_ids"] = list(source_segment_ids)
    if adjustment_reason is not None:
        item["adjustment_reason"] = adjustment_reason
    return item


def _split_segment_ids_at(
    seg_ids: list[str],
    split_ms: int,
    segments_by_id: dict[str, Any],
) -> tuple[list[str], list[str]]:
    if not seg_ids or not segments_by_id:
        return list(seg_ids), list(seg_ids)
    left: list[str] = []
    right: list[str] = []
    for sid in seg_ids:
        seg = segments_by_id.get(sid)
        if seg is None:
            left.append(sid)
            right.append(sid)
            continue
        if seg.start_ms < split_ms:
            left.append(sid)
        if seg.end_ms > split_ms:
            right.append(sid)
    return left or [seg_ids[0]], right or [seg_ids[-1]]


def compact_plan_gaps(
    plan: dict[str, Any],
    frames_10ms: list[AudioFrame],
    *,
    config: GapCompactConfig | None = None,
    transcript: Transcript | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """对 ClipPlan 的 ranges 执行自适应底噪句间 + 句内死气压实，返回 (new_plan, stats)。"""

    cfg = config or GapCompactConfig()
    cfg.validate()

    new_plan = copy.deepcopy(plan)
    container = new_plan.get("clip_plan") if isinstance(new_plan.get("clip_plan"), dict) else new_plan
    raw_ranges = container.get("ranges")
    if not isinstance(raw_ranges, list) or not raw_ranges:
        return new_plan, {
            "skipped_reason": "empty_ranges",
            "inter_gaps_compacted": 0,
            "intra_gaps_compacted": 0,
            "total_saved_ms": 0,
        }

    if not frames_10ms:
        return new_plan, {
            "skipped_reason": "no_audio_frames",
            "inter_gaps_compacted": 0,
            "intra_gaps_compacted": 0,
            "total_saved_ms": 0,
        }

    rms_list = [f.rms_db for f in frames_10ms]
    p8_db = _percentile(rms_list, cfg.noise_floor_percentile)
    p80_db = _percentile(rms_list, 80.0)
    dynamic_range_db = p80_db - p8_db

    if dynamic_range_db < cfg.min_dynamic_range_db:
        return new_plan, {
            "skipped_reason": "low_dynamic_range",
            "p8_db": round(p8_db, 2),
            "p80_db": round(p80_db, 2),
            "dynamic_range_db": round(dynamic_range_db, 2),
            "inter_gaps_compacted": 0,
            "intra_gaps_compacted": 0,
            "total_saved_ms": 0,
        }

    silence_th_db = p8_db + cfg.silence_margin_db
    segments_by_id = {seg.id: seg for seg in transcript.segments} if transcript is not None else {}

    inter_compacted = 0
    intra_compacted = 0
    total_saved_ms = 0
    breath_protections = 0

    # 阶段 1：处理每个 range 内部的句间停顿（合并在同一 range 内的多句之间）与句内停顿
    expanded_ranges: list[dict[str, Any]] = []
    for rng in raw_ranges:
        r_start = int(rng["start_ms"])
        r_end = int(rng["end_ms"])
        if r_end <= r_start:
            continue

        seg_ids = [str(s) for s in rng.get("source_segment_ids", [])]
        # 收集需要被切掉的死气子区间 (cut_start, cut_end, reason)
        cuts_to_apply: list[tuple[int, int, str]] = []

        # 1A. 若提供 transcript 且单 range 跨多句，先检查相邻句之间的句间停顿
        inter_gap_windows: list[tuple[int, int]] = []
        if segments_by_id and len(seg_ids) > 1:
            for a_id, b_id in zip(seg_ids, seg_ids[1:]):
                sa = segments_by_id.get(a_id)
                sb = segments_by_id.get(b_id)
                if sa is None or sb is None:
                    continue
                if sb.start_ms > sa.end_ms:
                    inter_gap_windows.append((max(r_start, sa.end_ms), min(r_end, sb.start_ms)))

        for ig_s, ig_e in inter_gap_windows:
            quiet = find_longest_quiet_gap(frames_10ms, ig_s, ig_e, silence_th_db, min_len_ms=60)
            if quiet is None:
                continue
            gs, ge = quiet
            gap_dur = ge - gs
            if gap_dur <= cfg.max_inter_gap_ms:
                continue
            tail_keep = int(round(cfg.max_inter_gap_ms * 0.45))
            head_keep = cfg.max_inter_gap_ms - tail_keep
            if _has_soft_breath_ramp(frames_10ms, ge, silence_th_db):
                breath_protections += 1
                head_keep = min(gap_dur - tail_keep, head_keep + 25)
                tail_keep = max(40, cfg.max_inter_gap_ms - head_keep)
            cut_s = gs + tail_keep
            cut_e = ge - head_keep
            if cut_e > cut_s:
                cuts_to_apply.append((cut_s, cut_e, "gap_compact_inter"))

        # 1B. 句内死气压实（仅限被左右人声夹住的真正句内静音，跳过首尾句间静音以免切出纯静音碎段）
        if cfg.compact_intra_sentence:
            lead_q = _leading_quiet_ms(frames_10ms, r_start, r_end, silence_th_db)
            trail_q = _trailing_quiet_ms(frames_10ms, r_start, r_end, silence_th_db)
            interior_start = r_start + max(cfg.edge_guard_ms, lead_q)
            interior_end = r_end - max(cfg.edge_guard_ms, trail_q)
            all_quiet = (
                find_quiet_gaps(
                    frames_10ms,
                    interior_start,
                    interior_end,
                    silence_th_db,
                    min_len_ms=cfg.max_intra_gap_ms + 60,
                )
                if interior_end > interior_start
                else []
            )
            for gs, ge in all_quiet:
                # 跳过与已登记句间切口重叠的区域
                if any(not (ge <= cs or gs >= ce) for cs, ce, _ in cuts_to_apply):
                    continue
                gap_dur = ge - gs
                if gap_dur <= cfg.max_intra_gap_ms + 60:
                    continue
                keep_left = max(min(cfg.breath_guard_ms, cfg.max_intra_gap_ms // 2), cfg.max_intra_gap_ms // 2)
                keep_right = cfg.max_intra_gap_ms - keep_left
                if _has_soft_breath_ramp(frames_10ms, ge, silence_th_db):
                    breath_protections += 1
                    keep_right = min(gap_dur - 40, keep_right + 25)
                    keep_left = max(45, cfg.max_intra_gap_ms - keep_right)
                cut_s = gs + keep_left
                cut_e = ge - keep_right
                if cut_e > cut_s:
                    cuts_to_apply.append((cut_s, cut_e, "gap_compact_intra"))

        if not cuts_to_apply:
            expanded_ranges.append(rng)
            continue

        cuts_to_apply.sort(key=lambda item: item[0])
        # 逐个验证子段时长 >= min_fragment_ms，剔除会产生碎渣的切口
        pieces: list[tuple[int, int, str | None]] = []
        cursor = r_start
        cur_reason: str | None = None
        for cut_s, cut_e, reason in cuts_to_apply:
            if cut_s <= cursor or cut_e >= r_end:
                continue
            if (cut_s - cursor) < cfg.min_fragment_ms:
                continue
            if (r_end - cut_e) < cfg.min_fragment_ms:
                continue
            pieces.append((cursor, cut_s, cur_reason))
            total_saved_ms += cut_e - cut_s
            if reason == "gap_compact_inter":
                inter_compacted += 1
            else:
                intra_compacted += 1
            cursor = cut_e
            cur_reason = reason
        pieces.append((cursor, r_end, cur_reason))

        for ps, pe, reason in pieces:
            sub_sids = seg_ids
            if segments_by_id and len(seg_ids) > 1:
                sub_sids = [
                    sid
                    for sid in seg_ids
                    if sid in segments_by_id
                    and segments_by_id[sid].end_ms > ps
                    and segments_by_id[sid].start_ms < pe
                ] or seg_ids
            expanded_ranges.append(
                _clone_range(
                    rng,
                    start_ms=ps,
                    end_ms=pe,
                    source_segment_ids=sub_sids,
                    adjustment_reason=reason if reason is not None else rng.get("adjustment_reason"),
                )
            )

    # 阶段 2：相邻两个独立 range 之间的句间停顿压实（尾静音 + 头静音 > max_inter_gap_ms）
    for idx in range(len(expanded_ranges) - 1):
        left_r = expanded_ranges[idx]
        right_r = expanded_ranges[idx + 1]
        ls, le = int(left_r["start_ms"]), int(left_r["end_ms"])
        rs, re_ = int(right_r["start_ms"]), int(right_r["end_ms"])

        tail_q = _trailing_quiet_ms(frames_10ms, ls, le, silence_th_db)
        head_q = _leading_quiet_ms(frames_10ms, rs, re_, silence_th_db)
        combined_gap = tail_q + head_q
        if combined_gap <= cfg.max_inter_gap_ms + 20:
            continue

        tail_keep = int(round(cfg.max_inter_gap_ms * 0.45))
        head_keep = cfg.max_inter_gap_ms - tail_keep
        if head_q > 0 and _has_soft_breath_ramp(frames_10ms, rs + head_q, silence_th_db):
            breath_protections += 1
            head_keep = min(head_q, head_keep + 25)
            tail_keep = max(40, cfg.max_inter_gap_ms - head_keep)

        trim_left = max(0, tail_q - tail_keep)
        trim_right = max(0, head_q - head_keep)

        new_le = le - trim_left
        new_rs = rs + trim_right
        if (new_le - ls) < cfg.min_fragment_ms:
            trim_left = max(0, (le - ls) - cfg.min_fragment_ms)
            new_le = le - trim_left
        if (re_ - new_rs) < cfg.min_fragment_ms:
            trim_right = max(0, (re_ - rs) - cfg.min_fragment_ms)
            new_rs = rs + trim_right

        saved = trim_left + trim_right
        if saved >= 20:
            left_r["end_ms"] = new_le
            right_r["start_ms"] = new_rs
            if right_r.get("adjustment_reason") != "gap_compact_intra":
                right_r["adjustment_reason"] = "gap_compact_inter"
            inter_compacted += 1
            total_saved_ms += saved

    container["ranges"] = expanded_ranges
    metrics = dict(container.get("metrics") or {})
    metrics["range_count"] = len(expanded_ranges)
    metrics["total_duration_ms"] = sum(max(0, int(r["end_ms"]) - int(r["start_ms"])) for r in expanded_ranges)
    container["metrics"] = metrics

    stats = {
        "skipped_reason": None,
        "p8_db": round(p8_db, 2),
        "p80_db": round(p80_db, 2),
        "dynamic_range_db": round(dynamic_range_db, 2),
        "silence_th_db": round(silence_th_db, 2),
        "inter_gaps_compacted": inter_compacted,
        "intra_gaps_compacted": intra_compacted,
        "breath_protections": breath_protections,
        "total_saved_ms": total_saved_ms,
        "original_range_count": len(raw_ranges),
        "compacted_range_count": len(expanded_ranges),
    }
    return new_plan, stats


__all__ = [
    "GapCompactConfig",
    "compact_plan_gaps",
    "find_longest_quiet_gap",
    "find_quiet_gaps",
]
