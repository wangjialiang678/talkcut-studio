from __future__ import annotations

__doc__ = """声学可切性门控（Layer 1 纯标准库）。

基于 10–20ms RMS 能量包络判定句内口癖是否具备物理硬切条件（双侧能量谷峰比 + 最小时长 + 底噪参考），
防止对强连读无谷底虚词（如「我们今天呢」中的「呢」）强行硬切造成吃字或声调断崖。
"""

import bisect
import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from .features import AudioFrame


DEFAULT_MIN_DURATION_MS = 120
MIN_SAFE_CUT_MS = 80
DEFAULT_MIN_VALLEY_CONTRAST_DB = 12.0
DEFAULT_SEARCH_WINDOW_MS = 60
DEFAULT_NOISE_FLOOR_MARGIN_DB = 8.0
_MAX_INTERWORD_GAP_SEARCH_MS = 250
_ABSOLUTE_SILENCE_DB = -45.0
_QUIET_PAUSE_CEILING_DB = -32.0
_VALLEY_FLAT_TOLERANCE_DB = 1.5
_NEIGHBOR_PEAK_WINDOW_MS = 200


def clamp_cut_to_neighbors(
    start_ms: int,
    end_ms: int,
    left_end_ms: int | None,
    right_start_ms: int | None,
    *,
    min_safe_ms: int = MIN_SAFE_CUT_MS,
) -> tuple[int, int] | None:
    """夹紧删切区间以保住原始邻词，过短或倒挂时跳过切音。"""
    if left_end_ms is not None:
        start_ms = max(start_ms, left_end_ms)
    if right_start_ms is not None:
        end_ms = min(end_ms, right_start_ms)
    return (start_ms, end_ms) if end_ms - start_ms >= min_safe_ms else None


@dataclass(frozen=True)
class CutabilityVerdict:
    """单个待切口癖区间的声学可切性判定结果。"""

    mode: str  # "audio_cut" | "subtitle_only"
    reason: str
    duration_ms: int
    left_contrast_db: float
    right_contrast_db: float
    valley_contrast_db: float
    snapped_start_ms: int
    snapped_end_ms: int


class _FrameIndex:
    """对 `AudioFrame` 序列做一次性轻量索引与全片底噪/语音参考电平统计。"""

    __slots__ = (
        "frames",
        "starts",
        "ends",
        "noise_floor_db",
        "speech_ref_db",
        "typical_step_ms",
    )

    def __init__(self, frames: Sequence[AudioFrame]) -> None:
        if _is_sorted_frames(frames):
            ordered = list(frames)
        else:
            ordered = sorted(frames, key=lambda f: (f.start_ms, f.end_ms))
        self.frames: list[AudioFrame] = ordered
        self.starts: list[int] = [int(f.start_ms) for f in ordered]
        self.ends: list[int] = [int(f.end_ms) for f in ordered]

        rms_sorted = sorted(float(f.rms_db) for f in ordered)
        self.noise_floor_db: float = _percentile(rms_sorted, 0.10)
        self.speech_ref_db: float = _percentile(rms_sorted, 0.90)

        if len(ordered) >= 2:
            step = ordered[1].start_ms - ordered[0].start_ms
            if step <= 0:
                step = ordered[0].end_ms - ordered[0].start_ms
            self.typical_step_ms: int = max(1, int(step))
        elif ordered:
            self.typical_step_ms = max(1, int(ordered[0].end_ms - ordered[0].start_ms))
        else:
            self.typical_step_ms = 20

    def frames_touching(self, lo_ms: int, hi_ms: int) -> list[AudioFrame]:
        """返回与 `[lo_ms, hi_ms]` 重叠或相接的所有帧（`f.end_ms >= lo_ms and f.start_ms <= hi_ms`）。"""
        if not self.frames:
            return []
        lo = int(lo_ms)
        hi = max(lo, int(hi_ms))
        # 找到第一个 start_ms > hi 的位置作为上界
        right_idx = bisect.bisect_right(self.starts, hi)
        if right_idx <= 0:
            return []
        # 向前扫描覆盖所有可能 end_ms >= lo 的帧；多数帧等长，向左回溯步数很少
        left_idx = bisect.bisect_left(self.starts, lo)
        scan = max(0, left_idx - 4)
        while scan > 0 and self.ends[scan - 1] >= lo:
            scan -= 1
        return [
            self.frames[i]
            for i in range(scan, right_idx)
            if self.ends[i] >= lo and self.starts[i] <= hi
        ]

    def frames_overlapping(self, lo_ms: int, hi_ms: int) -> list[AudioFrame]:
        """返回与 `(lo_ms, hi_ms)` 严格正交叠的所有帧（`f.end_ms > lo_ms and f.start_ms < hi_ms`）。"""
        if not self.frames or hi_ms <= lo_ms:
            return []
        lo = int(lo_ms)
        hi = int(hi_ms)
        right_idx = bisect.bisect_left(self.starts, hi)
        if right_idx <= 0:
            return []
        left_idx = bisect.bisect_left(self.starts, lo)
        scan = max(0, left_idx - 4)
        while scan > 0 and self.ends[scan - 1] > lo:
            scan -= 1
        return [
            self.frames[i]
            for i in range(scan, right_idx)
            if self.ends[i] > lo and self.starts[i] < hi
        ]


def _is_sorted_frames(frames: Sequence[AudioFrame]) -> bool:
    prev_start: int | None = None
    for frame in frames:
        s = int(frame.start_ms)
        if prev_start is not None and s < prev_start:
            return False
        prev_start = s
    return True


def _percentile(sorted_vals: Sequence[float], q: float) -> float:
    if not sorted_vals:
        return -120.0
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    pos = max(0.0, min(1.0, float(q))) * (len(sorted_vals) - 1)
    lo = int(math.floor(pos))
    hi = min(len(sorted_vals) - 1, lo + 1)
    frac = pos - lo
    return float(sorted_vals[lo]) * (1.0 - frac) + float(sorted_vals[hi]) * frac


def _is_near_noise_floor(
    valley_db: float,
    *,
    noise_floor_db: float,
    speech_ref_db: float,
    min_valley_contrast_db: float,
    noise_margin_db: float = DEFAULT_NOISE_FLOOR_MARGIN_DB,
) -> bool:
    """判定谷底是否接近真实全片底噪（同时防御纯连续高能片段把 p10 误当作底噪）。"""
    if valley_db > noise_floor_db + noise_margin_db:
        return False
    if valley_db <= _ABSOLUTE_SILENCE_DB:
        return True
    return (speech_ref_db - noise_floor_db) >= min_valley_contrast_db and (
        speech_ref_db - valley_db
    ) >= min_valley_contrast_db


def _is_silent_level(
    level_db: float,
    *,
    noise_floor_db: float,
    speech_ref_db: float,
    min_valley_contrast_db: float,
    other_peak_db: float,
) -> bool:
    if _is_near_noise_floor(
        level_db,
        noise_floor_db=noise_floor_db,
        speech_ref_db=speech_ref_db,
        min_valley_contrast_db=min_valley_contrast_db,
    ):
        return True
    return level_db <= _QUIET_PAUSE_CEILING_DB and (other_peak_db - level_db) >= min_valley_contrast_db


def _pick_snapped_ms(
    frames: Sequence[AudioFrame],
    valley_db: float,
    *,
    target_ms: int,
    clamp_lo: int,
    clamp_hi: int,
) -> int:
    """在谷底平坦区内选取距离原始边界 `target_ms` 最近的帧中点（并约束在 `[clamp_lo, clamp_hi]`）。"""
    if not frames:
        return max(clamp_lo, min(clamp_hi, target_ms))
    ceiling_db = valley_db + _VALLEY_FLAT_TOLERANCE_DB
    candidates: list[tuple[int, float, int]] = []
    for frame in frames:
        rms = float(frame.rms_db)
        if rms <= ceiling_db:
            mid = (int(frame.start_ms) + int(frame.end_ms)) // 2
            clamped = max(clamp_lo, min(clamp_hi, mid))
            # 若目标点正好落在此平坦谷底帧内，优先贴近原边界避免无谓位移
            if int(frame.start_ms) <= target_ms <= int(frame.end_ms):
                pos = max(clamp_lo, min(clamp_hi, target_ms))
            else:
                pos = clamped
            candidates.append((abs(pos - target_ms), rms, pos))
    if not candidates:
        best = min(frames, key=lambda f: float(f.rms_db))
        mid = (int(best.start_ms) + int(best.end_ms)) // 2
        return max(clamp_lo, min(clamp_hi, mid))
    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    return int(candidates[0][2])


def _boundary_free_contrast(
    token_peak_db: float,
    *,
    noise_floor_db: float,
    min_valley_contrast_db: float,
) -> float:
    floor_ref = noise_floor_db if noise_floor_db <= -30.0 else _ABSOLUTE_SILENCE_DB
    return round(max(min_valley_contrast_db, token_peak_db - floor_ref), 1)


def _evaluate_with_index(
    index: _FrameIndex,
    token_start_ms: int,
    token_end_ms: int,
    *,
    prev_end_ms: int | None = None,
    next_start_ms: int | None = None,
    min_duration_ms: int = DEFAULT_MIN_DURATION_MS,
    min_valley_contrast_db: float = DEFAULT_MIN_VALLEY_CONTRAST_DB,
    search_window_ms: int = DEFAULT_SEARCH_WINDOW_MS,
) -> CutabilityVerdict:
    start_ms = max(0, int(token_start_ms))
    end_ms = max(start_ms, int(token_end_ms))
    duration_ms = end_ms - start_ms
    min_dur = max(1, int(min_duration_ms))
    min_contrast = max(0.0, float(min_valley_contrast_db))
    search_win = max(1, int(search_window_ms))

    if not index.frames:
        return CutabilityVerdict(
            mode="subtitle_only",
            reason="too_short" if duration_ms < min_dur else "missing_audio_frames",
            duration_ms=duration_ms,
            left_contrast_db=0.0,
            right_contrast_db=0.0,
            valley_contrast_db=0.0,
            snapped_start_ms=start_ms,
            snapped_end_ms=end_ms,
        )

    noise_floor_db = index.noise_floor_db
    speech_ref_db = index.speech_ref_db
    clip_start_ms = int(index.frames[0].start_ms)
    clip_end_ms = int(index.frames[-1].end_ms)
    boundary_eps = max(10, index.typical_step_ms // 2)

    token_frames = index.frames_overlapping(start_ms, end_ms)
    if not token_frames:
        token_frames = index.frames_touching(start_ms, end_ms)
    token_peak_db = max((float(f.rms_db) for f in token_frames), default=noise_floor_db)

    # 多词长口癖/假启动（>=360ms）允许在待删词内部放宽搜索窗至 120ms，捕获真实静音谷底且绝不侵入邻词
    inner_search_win = max(search_win, 120) if duration_ms >= 360 else search_win
    inner_cap = min(inner_search_win, max(10, duration_ms // 3))

    # ---- 左边界评估 ----
    left_at_clip_start = (prev_end_ms is None) and (start_ms <= clip_start_ms + boundary_eps)
    if left_at_clip_start:
        left_contrast_db = _boundary_free_contrast(
            token_peak_db,
            noise_floor_db=noise_floor_db,
            min_valley_contrast_db=min_contrast,
        )
        left_ok = True
        snapped_start = start_ms
    else:
        left_hi = min(end_ms, start_ms + inner_cap)
        if prev_end_ms is None:
            left_lo = max(clip_start_ms, start_ms - search_win)
        elif prev_end_ms < start_ms:
            # 存在显式词间空隙 [prev_end_ms, start_ms]：可在该空隙内（最多回看 250ms）寻找真实谷底，绝不侵入前词
            gap_cap = max(search_win, _MAX_INTERWORD_GAP_SEARCH_MS)
            left_lo = max(clip_start_ms, int(prev_end_ms), start_ms - gap_cap)
        else:
            # 紧贴或重叠词界（prev_end_ms >= start_ms，无显式空隙）：
            # 严禁外扩侵入紧贴保留前词，仅允许在待删词内部搜索与吸附；若无达标谷底则降级 subtitle_only
            left_lo = max(clip_start_ms, min(end_ms, int(prev_end_ms)))
        if left_hi < left_lo:
            left_hi = left_lo

        left_frames = index.frames_overlapping(left_lo, left_hi)
        if not left_frames:
            left_frames = index.frames_touching(left_lo, left_hi)
        if not left_frames:
            left_valley_db = noise_floor_db
            snapped_start = start_ms
        else:
            left_valley_db = min(float(f.rms_db) for f in left_frames)
            snapped_start = _pick_snapped_ms(
                left_frames,
                left_valley_db,
                target_ms=start_ms,
                clamp_lo=left_lo,
                clamp_hi=left_hi,
            )

        nb_hi = int(prev_end_ms) if (prev_end_ms is not None and int(prev_end_ms) <= start_ms) else start_ms
        nb_lo = max(clip_start_ms, nb_hi - _NEIGHBOR_PEAK_WINDOW_MS)
        left_nb_frames = index.frames_overlapping(nb_lo, nb_hi)
        left_nb_peak = max((float(f.rms_db) for f in left_nb_frames), default=None)

        left_nb_silent = (left_nb_peak is None) or _is_silent_level(
            left_nb_peak,
            noise_floor_db=noise_floor_db,
            speech_ref_db=speech_ref_db,
            min_valley_contrast_db=min_contrast,
            other_peak_db=token_peak_db,
        )
        token_silent_left = _is_silent_level(
            token_peak_db,
            noise_floor_db=noise_floor_db,
            speech_ref_db=speech_ref_db,
            min_valley_contrast_db=min_contrast,
            other_peak_db=left_nb_peak if left_nb_peak is not None else speech_ref_db,
        )
        if left_nb_silent:
            left_ref_peak = token_peak_db
        elif token_silent_left and left_nb_peak is not None:
            left_ref_peak = left_nb_peak
        else:
            left_ref_peak = min(token_peak_db, float(left_nb_peak))

        left_contrast_db = round(max(0.0, left_ref_peak - left_valley_db), 1)
        left_near_floor = _is_near_noise_floor(
            left_valley_db,
            noise_floor_db=noise_floor_db,
            speech_ref_db=speech_ref_db,
            min_valley_contrast_db=min_contrast,
        )
        left_ok = (left_contrast_db >= min_contrast) or left_near_floor

    # ---- 右边界评估 ----
    right_at_clip_end = (next_start_ms is None) and (end_ms >= clip_end_ms - boundary_eps)
    if right_at_clip_end:
        right_contrast_db = _boundary_free_contrast(
            token_peak_db,
            noise_floor_db=noise_floor_db,
            min_valley_contrast_db=min_contrast,
        )
        right_ok = True
        snapped_end = end_ms
    else:
        right_lo = max(start_ms, end_ms - inner_cap)
        if next_start_ms is None:
            right_hi = min(clip_end_ms, end_ms + search_win)
        elif next_start_ms > end_ms:
            # 存在显式词间空隙 [end_ms, next_start_ms]：可在该空隙内（最多前看 250ms）寻找真实谷底，绝不侵入后词
            gap_cap = max(search_win, _MAX_INTERWORD_GAP_SEARCH_MS)
            right_hi = min(clip_end_ms, int(next_start_ms), end_ms + gap_cap)
        else:
            # 紧贴或重叠词界（next_start_ms <= end_ms，无显式空隙）：
            # 严禁外扩侵入紧贴保留后词，仅允许在待删词内部搜索与吸附；若无达标谷底则降级 subtitle_only
            right_hi = min(clip_end_ms, max(start_ms, int(next_start_ms)))
        if right_hi < right_lo:
            right_lo = right_hi

        right_frames = index.frames_overlapping(right_lo, right_hi)
        if not right_frames:
            right_frames = index.frames_touching(right_lo, right_hi)
        if not right_frames:
            right_valley_db = noise_floor_db
            snapped_end = end_ms
        else:
            right_valley_db = min(float(f.rms_db) for f in right_frames)
            snapped_end = _pick_snapped_ms(
                right_frames,
                right_valley_db,
                target_ms=end_ms,
                clamp_lo=right_lo,
                clamp_hi=right_hi,
            )

        nb_lo = int(next_start_ms) if (next_start_ms is not None and int(next_start_ms) >= end_ms) else end_ms
        nb_hi = min(clip_end_ms, nb_lo + _NEIGHBOR_PEAK_WINDOW_MS)
        right_nb_frames = index.frames_overlapping(nb_lo, nb_hi)
        right_nb_peak = max((float(f.rms_db) for f in right_nb_frames), default=None)

        right_nb_silent = (right_nb_peak is None) or _is_silent_level(
            right_nb_peak,
            noise_floor_db=noise_floor_db,
            speech_ref_db=speech_ref_db,
            min_valley_contrast_db=min_contrast,
            other_peak_db=token_peak_db,
        )
        token_silent_right = _is_silent_level(
            token_peak_db,
            noise_floor_db=noise_floor_db,
            speech_ref_db=speech_ref_db,
            min_valley_contrast_db=min_contrast,
            other_peak_db=right_nb_peak if right_nb_peak is not None else speech_ref_db,
        )
        if right_nb_silent:
            right_ref_peak = token_peak_db
        elif token_silent_right and right_nb_peak is not None:
            right_ref_peak = right_nb_peak
        else:
            right_ref_peak = min(token_peak_db, float(right_nb_peak))

        right_contrast_db = round(max(0.0, right_ref_peak - right_valley_db), 1)
        right_near_floor = _is_near_noise_floor(
            right_valley_db,
            noise_floor_db=noise_floor_db,
            speech_ref_db=speech_ref_db,
            min_valley_contrast_db=min_contrast,
        )
        right_ok = (right_contrast_db >= min_contrast) or right_near_floor

    valley_contrast_db = round(min(left_contrast_db, right_contrast_db), 1)

    if duration_ms < min_dur:
        return CutabilityVerdict(
            mode="subtitle_only",
            reason="too_short",
            duration_ms=duration_ms,
            left_contrast_db=left_contrast_db,
            right_contrast_db=right_contrast_db,
            valley_contrast_db=valley_contrast_db,
            snapped_start_ms=start_ms,
            snapped_end_ms=end_ms,
        )

    invaded_neighbor = (
        (prev_end_ms is not None and snapped_start < prev_end_ms)
        or (next_start_ms is not None and snapped_end > next_start_ms)
    )
    guarded = clamp_cut_to_neighbors(
        snapped_start,
        snapped_end,
        prev_end_ms,
        next_start_ms,
        min_safe_ms=MIN_SAFE_CUT_MS if invaded_neighbor else 1,
    )
    if left_ok and right_ok and guarded is not None:
        return CutabilityVerdict(
            mode="audio_cut",
            reason="clear_valley",
            duration_ms=duration_ms,
            left_contrast_db=left_contrast_db,
            right_contrast_db=right_contrast_db,
            valley_contrast_db=valley_contrast_db,
            snapped_start_ms=guarded[0],
            snapped_end_ms=guarded[1],
        )

    return CutabilityVerdict(
        mode="subtitle_only",
        reason="too_short" if left_ok and right_ok else "coarticulated_no_valley",
        duration_ms=duration_ms,
        left_contrast_db=left_contrast_db,
        right_contrast_db=right_contrast_db,
        valley_contrast_db=valley_contrast_db,
        snapped_start_ms=start_ms,
        snapped_end_ms=end_ms,
    )


def evaluate_token_cutability(
    frames: Sequence[AudioFrame],
    token_start_ms: int,
    token_end_ms: int,
    *,
    prev_end_ms: int | None = None,
    next_start_ms: int | None = None,
    min_duration_ms: int = DEFAULT_MIN_DURATION_MS,
    min_valley_contrast_db: float = DEFAULT_MIN_VALLEY_CONTRAST_DB,
    search_window_ms: int = DEFAULT_SEARCH_WINDOW_MS,
) -> CutabilityVerdict:
    """评估待切词区间的双侧声学可切性（谷峰比 + 最小时长 + 底噪参考）并返回谷底吸附坐标。"""
    index = _FrameIndex(frames)
    return _evaluate_with_index(
        index,
        token_start_ms,
        token_end_ms,
        prev_end_ms=prev_end_ms,
        next_start_ms=next_start_ms,
        min_duration_ms=min_duration_ms,
        min_valley_contrast_db=min_valley_contrast_db,
        search_window_ms=search_window_ms,
    )


def _extract_token_ms(token: Any) -> tuple[int | None, int | None]:
    if isinstance(token, dict):
        s = token.get("start_ms")
        e = token.get("end_ms")
        if s is None and token.get("start") is not None:
            s = int(round(float(token["start"]) * 1000.0))
        if e is None and token.get("end") is not None:
            e = int(round(float(token["end"]) * 1000.0))
    else:
        s = getattr(token, "start_ms", None)
        e = getattr(token, "end_ms", None)
    if s is None or e is None:
        return None, None
    try:
        si = int(round(float(s)))
        ei = int(round(float(e)))
    except (TypeError, ValueError):
        return None, None
    if ei < si:
        return None, None
    return si, ei


def annotate_row_cuts_cutability(
    rows: Sequence[dict[str, Any]],
    frames: Sequence[AudioFrame] | None,
    *,
    min_duration_ms: int = DEFAULT_MIN_DURATION_MS,
    min_valley_contrast_db: float = DEFAULT_MIN_VALLEY_CONTRAST_DB,
    search_window_ms: int = DEFAULT_SEARCH_WINDOW_MS,
) -> dict[str, int]:
    """就地标注每行 `row["cuts"]` 中各 span 的 `mode`、`valley_contrast_db` 与 `cutability_reason`。

    - 尊重人工强制覆写 `mode == "force_audio_cut"`，绝不覆盖为 `subtitle_only`；
    - 无 `frames` 或对应行缺少有效词级时间戳时安全跳过；
    - 返回统计字典 `{"audio_cut": n1, "subtitle_only": n2, "forced": n3}`。
    """
    stats: dict[str, int] = {"audio_cut": 0, "subtitle_only": 0, "forced": 0}
    if not rows or not frames:
        return stats

    index = _FrameIndex(frames)
    if not index.frames:
        return stats

    for row in rows:
        if not isinstance(row, dict):
            continue
        cuts = row.get("cuts")
        tokens = row.get("tokens")
        if not isinstance(cuts, list) or not cuts or not isinstance(tokens, list) or not tokens:
            continue

        token_times = [_extract_token_ms(tok) for tok in tokens]
        n_tokens = len(token_times)

        for span in cuts:
            if not isinstance(span, dict):
                continue
            try:
                s_tok = int(span.get("start_token"))
                e_tok = int(span.get("end_token"))
            except (TypeError, ValueError):
                continue
            if s_tok > e_tok:
                s_tok, e_tok = e_tok, s_tok
            if s_tok < 0 or e_tok >= n_tokens:
                continue

            span_starts: list[int] = []
            span_ends: list[int] = []
            for idx in range(s_tok, e_tok + 1):
                ts, te = token_times[idx]
                if ts is not None and te is not None and te >= ts:
                    span_starts.append(ts)
                    span_ends.append(te)
            if not span_starts or not span_ends:
                continue

            tok_start_ms = min(span_starts)
            tok_end_ms = max(span_ends)
            if tok_end_ms <= tok_start_ms:
                continue

            prev_end_ms: int | None = None
            for idx in range(s_tok - 1, -1, -1):
                _ps, pe = token_times[idx]
                if pe is not None:
                    prev_end_ms = pe
                    break

            next_start_ms: int | None = None
            for idx in range(e_tok + 1, n_tokens):
                ns, _ne = token_times[idx]
                if ns is not None:
                    next_start_ms = ns
                    break

            verdict = _evaluate_with_index(
                index,
                tok_start_ms,
                tok_end_ms,
                prev_end_ms=prev_end_ms,
                next_start_ms=next_start_ms,
                min_duration_ms=min_duration_ms,
                min_valley_contrast_db=min_valley_contrast_db,
                search_window_ms=search_window_ms,
            )

            contrast = round(float(verdict.valley_contrast_db), 1)
            span["valley_contrast_db"] = contrast
            if verdict.snapped_end_ms > verdict.snapped_start_ms:
                span["snapped_start_ms"] = int(verdict.snapped_start_ms)
                span["snapped_end_ms"] = int(verdict.snapped_end_ms)

            if span.get("mode") == "force_audio_cut":
                span["cutability_reason"] = verdict.reason
                stats["forced"] += 1
            elif (
                span.get("mode") == "subtitle_only"
                and span.get("cutability_reason") == "user_subtitle_only"
            ):
                stats["subtitle_only"] += 1
            else:
                span["cutability_reason"] = verdict.reason
                span["mode"] = verdict.mode
                stats[verdict.mode] = stats.get(verdict.mode, 0) + 1

    return stats


__all__ = [
    "CutabilityVerdict",
    "DEFAULT_MIN_DURATION_MS",
    "DEFAULT_MIN_VALLEY_CONTRAST_DB",
    "DEFAULT_NOISE_FLOOR_MARGIN_DB",
    "DEFAULT_SEARCH_WINDOW_MS",
    "annotate_row_cuts_cutability",
    "evaluate_token_cutability",
]
