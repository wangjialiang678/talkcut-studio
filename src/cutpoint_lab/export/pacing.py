"""1.0–1.5x 保音高微加速滤镜与全量单源时间轴投影（SRT / cuts / tokens / speakers / chapters / quotes 零漂移）。"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from ..models import Transcript, TranscriptSegment
from ..subtitle_exporter import SubtitleCue, _format_srt_time

MIN_SPEED = 1.0
MAX_SPEED = 1.5


def validate_speed(speed: float) -> float:
    """强制校验微加速倍率 ∈ [1.0, 1.5]；布尔值、非有限数或越界抛 ValueError。"""

    if isinstance(speed, bool):
        raise ValueError("微加速倍率不能为布尔值")
    try:
        val = float(speed)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"微加速倍率非法：{speed!r}") from exc
    if not math.isfinite(val) or val < MIN_SPEED or val > MAX_SPEED:
        raise ValueError(f"微加速倍率须在 {MIN_SPEED}–{MAX_SPEED} 之间，当前为 {speed}")
    return val


def validate_speed_with_mode(speed: float, mode: str | None = None) -> str:
    """当 speed > 1.0 时强制校验导出模式：拒绝 direct_copy/smartcut，未指定时自动选用 reencode。"""

    spd = validate_speed(speed)
    if abs(spd - 1.0) <= 1e-6:
        return mode or "smartcut"
    if mode is None:
        return "reencode"
    if mode != "reencode":
        raise ValueError(f"加速导出（speed={spd}）不支持 {mode}，请改用 reencode 或移除 --mode")
    return "reencode"


def build_video_speed_filter(speed: float, *, target_fps: float | None = None) -> str | None:
    """speed == 1.0 返回 None；否则返回 setpts=(PTS-STARTPTS)/{speed}[,fps=target_fps]。"""

    spd = validate_speed(speed)
    if abs(spd - 1.0) <= 1e-6:
        return None
    expr = f"setpts=(PTS-STARTPTS)/{spd:.6f}"
    if target_fps is not None and target_fps > 0:
        expr += f",fps={target_fps:.6g}"
    return expr


def build_audio_speed_filter(speed: float) -> str | None:
    """speed == 1.0 返回 None；否则返回保音高 atempo 滤镜。"""

    spd = validate_speed(speed)
    if abs(spd - 1.0) <= 1e-6:
        return None
    return f"atempo={spd:.6f},asetpts=N/SR/TB"


def retime_ms(value_ms: int | float, speed: float) -> int:
    """将未加速拼接轴毫秒坐标按 speed 映射到最终成片毫秒坐标。"""

    spd = validate_speed(speed)
    return max(0, int(round(float(value_ms) / spd)))


def _extract_ranges(clip_plan: dict[str, Any]) -> list[dict[str, Any]]:
    container = clip_plan.get("clip_plan") if isinstance(clip_plan.get("clip_plan"), dict) else clip_plan
    ranges = container.get("actual_ranges")
    if not isinstance(ranges, list):
        ranges = container.get("ranges", [])
    return [r for r in ranges if isinstance(r, dict) and float(r.get("end_ms", 0)) > float(r.get("start_ms", 0))]


def _base_seg_id(segment_id: str) -> str:
    return segment_id.partition("#")[0]


def _segments_for_range(
    transcript: Transcript,
    clip_range: dict[str, Any],
    segments_by_id: dict[str, TranscriptSegment],
) -> list[TranscriptSegment]:
    explicit = [str(x) for x in clip_range.get("source_segment_ids") or []]
    if explicit:
        found = [segments_by_id[sid] for sid in explicit if sid in segments_by_id]
        if found:
            return found
    rs = float(clip_range["start_ms"])
    re_ = float(clip_range["end_ms"])
    return [seg for seg in transcript.segments if seg.end_ms > rs and seg.start_ms < re_]


def _classify_cut_kind(
    prev_span: dict[str, Any],
    next_span: dict[str, Any],
    *,
    reordered: bool,
    seg_index_by_base: dict[str, int],
) -> str:
    prev_reason = str(prev_span.get("adjustment_reason") or "")
    next_reason = str(next_span.get("adjustment_reason") or "")
    if next_reason.startswith("gap_compact") or prev_reason.startswith("gap_compact"):
        return "gap_compact"

    prev_sids = prev_span.get("source_segment_ids") or []
    next_sids = next_span.get("source_segment_ids") or []
    prev_last = str(prev_sids[-1]) if prev_sids else ""
    next_first = str(next_sids[0]) if next_sids else ""

    if prev_last and next_first and _base_seg_id(prev_last) == _base_seg_id(next_first):
        return "word_cut"

    if next_span["source_start_ms"] < prev_span["source_end_ms"]:
        return "reorder"
    if reordered and prev_last and next_first:
        pi = seg_index_by_base.get(_base_seg_id(prev_last))
        ni = seg_index_by_base.get(_base_seg_id(next_first))
        if pi is not None and ni is not None and ni < pi:
            return "reorder"
    return "sentence_cut"


def _normalize_speaker_id(raw: str | None) -> str:
    if raw is None or not str(raw).strip():
        return "spk_0"
    cleaned = str(raw).strip()
    if cleaned.startswith("spk_"):
        return cleaned
    return f"spk_{cleaned}"


def project_output_timeline(
    edited_transcript: Transcript,
    clip_plan: dict[str, Any],
    *,
    speed: float = 1.0,
    content_map: dict[str, Any] | None = None,
    quote_candidates: dict[str, Any] | None = None,
    splice_fade_ms: int = 6,
) -> dict[str, Any]:
    """统一投影输出时间轴（单源数学投影，供 edited.srt 与 handoff.json 共同消费，杜绝字幕与接缝漂移）。"""

    spd = validate_speed(speed)
    ranges = _extract_ranges(clip_plan)
    segments_by_id = {seg.id: seg for seg in edited_transcript.segments}
    seg_index_by_base: dict[str, int] = {}
    for idx, seg in enumerate(edited_transcript.segments):
        base = _base_seg_id(seg.id)
        seg_index_by_base.setdefault(base, idx)

    reordered = bool(clip_plan.get("reordered", False))
    source_spans: list[dict[str, Any]] = []
    projected_segments: list[dict[str, Any]] = []
    unpaced_cursor_ms = 0.0

    for span_idx, rng in enumerate(ranges):
        rs = int(round(float(rng["start_ms"])))
        re_ = int(round(float(rng["end_ms"])))
        span_dur = max(0, re_ - rs)
        if span_dur <= 0:
            continue

        out_start_ms = retime_ms(unpaced_cursor_ms, spd)
        out_end_ms = max(out_start_ms + 1, retime_ms(unpaced_cursor_ms + span_dur, spd))
        sids = [str(s) for s in rng.get("source_segment_ids") or []]
        source_spans.append(
            {
                "span_index": len(source_spans),
                "source_start_ms": rs,
                "source_end_ms": re_,
                "out_start_ms": out_start_ms,
                "out_end_ms": out_end_ms,
                "speed": round(spd, 6),
                "source_segment_ids": sids,
                "adjustment_reason": str(rng.get("adjustment_reason") or "selected"),
                "confidence": round(float(rng.get("confidence", 1.0)), 3),
            }
        )

        # 投影该 span 内的每个 segment 与其词级 tokens
        span_segs = _segments_for_range(edited_transcript, rng, segments_by_id)
        for seg in span_segs:
            s_src = max(seg.start_ms, rs)
            e_src = min(seg.end_ms, re_)
            if e_src <= s_src or not seg.text.strip():
                continue

            seg_out_start = retime_ms(unpaced_cursor_ms + (s_src - rs), spd)
            seg_out_end = max(seg_out_start + 1, retime_ms(unpaced_cursor_ms + (e_src - rs), spd))

            proj_tokens: list[dict[str, Any]] = []
            for tok in seg.valid_tokens:
                ts_src = max(tok.start_ms, rs)
                te_src = min(tok.end_ms, re_)
                if te_src <= ts_src:
                    continue
                t_out_s = retime_ms(unpaced_cursor_ms + (ts_src - rs), spd)
                t_out_e = retime_ms(unpaced_cursor_ms + (te_src - rs), spd)
                if t_out_e <= t_out_s:
                    t_out_e = t_out_s + 1
                # 防相邻词四舍五入重叠
                if proj_tokens and t_out_s < proj_tokens[-1]["end_ms"]:
                    prev_s = proj_tokens[-1]["start_ms"]
                    if t_out_s > prev_s:
                        proj_tokens[-1]["end_ms"] = t_out_s
                    else:
                        t_out_s = proj_tokens[-1]["end_ms"]
                        t_out_e = max(t_out_s + 1, t_out_e)
                tok_dict: dict[str, Any] = {
                    "text": tok.text,
                    "start_ms": t_out_s,
                    "end_ms": t_out_e,
                    "source_start_ms": ts_src,
                    "source_end_ms": te_src,
                }
                if tok.confidence is not None:
                    tok_dict["confidence"] = round(float(tok.confidence), 4)
                proj_tokens.append(tok_dict)

            projected_segments.append(
                {
                    "id": f"seg_{len(projected_segments) + 1:04d}",
                    "source_segment_id": seg.id,
                    "speaker_id": _normalize_speaker_id(seg.speaker_id),
                    "start_ms": seg_out_start,
                    "end_ms": seg_out_end,
                    "source_start_ms": s_src,
                    "source_end_ms": e_src,
                    "text": seg.text.strip(),
                    "tokens": proj_tokens,
                }
            )

        unpaced_cursor_ms += span_dur

    # 收口相邻句防止四舍五入产生 SRT / 时间轴重叠（同时保持 end_ms > start_ms）
    for idx in range(len(projected_segments) - 1):
        cur = projected_segments[idx]
        nxt = projected_segments[idx + 1]
        if cur["end_ms"] > nxt["start_ms"]:
            if nxt["start_ms"] > cur["start_ms"]:
                cur["end_ms"] = nxt["start_ms"]
            else:
                nxt["start_ms"] = cur["end_ms"]
                nxt["end_ms"] = max(nxt["start_ms"] + 1, nxt["end_ms"])

    unpaced_duration_ms = int(round(unpaced_cursor_ms))
    duration_ms = retime_ms(unpaced_duration_ms, spd)
    if source_spans:
        duration_ms = max(duration_ms, source_spans[-1]["out_end_ms"])

    # 构建相邻 span 接缝 cuts[] 与 cuts_ms[]
    cuts: list[dict[str, Any]] = []
    for idx in range(len(source_spans) - 1):
        prev_sp = source_spans[idx]
        next_sp = source_spans[idx + 1]
        timeline_ms = next_sp["out_start_ms"]
        kind = _classify_cut_kind(
            prev_sp,
            next_sp,
            reordered=reordered,
            seg_index_by_base=seg_index_by_base,
        )
        prev_sids = prev_sp["source_segment_ids"]
        next_sids = next_sp["source_segment_ids"]
        seg_before = prev_sids[-1] if prev_sids else None
        seg_after = next_sids[0] if next_sids else None

        spk_before = (
            _normalize_speaker_id(segments_by_id[seg_before].speaker_id)
            if seg_before and seg_before in segments_by_id
            else None
        )
        spk_after = (
            _normalize_speaker_id(segments_by_id[seg_after].speaker_id)
            if seg_after and seg_after in segments_by_id
            else None
        )
        speaker_changed = (
            spk_before is not None and spk_after is not None and spk_before != spk_after
        )
        gap_removed_ms = max(0, next_sp["source_start_ms"] - prev_sp["source_end_ms"])
        jump_eligible = kind in {"sentence_cut", "reorder"}

        cuts.append(
            {
                "cut_index": idx,
                "timeline_ms": timeline_ms,
                "kind": kind,
                "prev_span_index": prev_sp["span_index"],
                "next_span_index": next_sp["span_index"],
                "source_out_ms": prev_sp["source_end_ms"],
                "source_in_ms": next_sp["source_start_ms"],
                "gap_removed_ms": gap_removed_ms,
                "source_segment_before": seg_before,
                "source_segment_after": seg_after,
                "speaker_changed": speaker_changed,
                "jump_cut_eligible": jump_eligible,
                "recommended_zoom_toggle": jump_eligible and (not speaker_changed),
                "seam_fade_ms": int(splice_fade_ms),
            }
        )
    cuts_ms = [c["timeline_ms"] for c in cuts]

    # 聚合说话人统计 speakers[]
    spk_stats: dict[str, dict[str, Any]] = {}
    for seg in projected_segments:
        sid = seg["speaker_id"]
        dur = max(0, seg["end_ms"] - seg["start_ms"])
        entry = spk_stats.setdefault(
            sid,
            {
                "speaker_id": sid,
                "label": sid,
                "role": "unknown",
                "total_ms": 0,
                "segment_count": 0,
                "ratio": 0.0,
                "default_side": None,
                "turns": [],
            },
        )
        entry["total_ms"] += dur
        entry["segment_count"] += 1
        entry["turns"].append(
            {"start_ms": seg["start_ms"], "end_ms": seg["end_ms"], "segment_id": seg["id"]}
        )

    total_spk_ms = sum(item["total_ms"] for item in spk_stats.values())
    speakers = sorted(spk_stats.values(), key=lambda x: x["speaker_id"])
    for idx, spk in enumerate(speakers):
        spk["ratio"] = round(spk["total_ms"] / total_spk_ms, 4) if total_spk_ms > 0 else 0.0
        if len(speakers) == 1:
            spk["role"] = "narrator"
            spk["default_side"] = "center"
        elif len(speakers) == 2:
            spk["role"] = "host" if idx == 0 else "guest"
            spk["default_side"] = "left" if idx == 0 else "right"

    # 映射章节 chapters[]（源自 content_map.topics）
    seg_by_base_proj: dict[str, list[dict[str, Any]]] = {}
    for seg in projected_segments:
        base = _base_seg_id(seg["source_segment_id"])
        seg_by_base_proj.setdefault(base, []).append(seg)

    chapters: list[dict[str, Any]] = []
    raw_topics = (content_map.get("topics") if isinstance(content_map, dict) else None) or []
    for topic in raw_topics:
        if not isinstance(topic, dict):
            continue
        topic_sids = [_base_seg_id(str(x)) for x in topic.get("segment_ids") or []]
        matched_segs: list[dict[str, Any]] = []
        for tsid in topic_sids:
            matched_segs.extend(seg_by_base_proj.get(tsid, []))
        if not matched_segs:
            continue
        matched_segs.sort(key=lambda item: item["start_ms"])
        title = str(topic.get("name") or topic.get("title") or f"章节 {len(chapters) + 1}").strip()
        short_title = str(topic.get("short_title") or title)[:10]
        chapters.append(
            {
                "chapter_id": f"ch_{len(chapters) + 1:02d}",
                "index": len(chapters) + 1,
                "title": title,
                "short_title": short_title,
                "start_ms": matched_segs[0]["start_ms"],
                "end_ms": matched_segs[-1]["end_ms"],
                "segment_ids": [s["id"] for s in matched_segs],
                "summary": str(topic.get("summary") or "").strip(),
            }
        )
    chapters.sort(key=lambda ch: ch["start_ms"])
    for idx, ch in enumerate(chapters, start=1):
        ch["chapter_id"] = f"ch_{idx:02d}"
        ch["index"] = idx

    # 映射金句 quotes[]（源自 quote_candidates.candidates）
    quotes: list[dict[str, Any]] = []
    raw_quotes = (
        (quote_candidates.get("candidates") or quote_candidates.get("quotes"))
        if isinstance(quote_candidates, dict)
        else None
    ) or []
    for item in raw_quotes:
        if not isinstance(item, dict):
            continue
        if item.get("status") == "rejected":
            continue
        src_sid = _base_seg_id(str(item.get("segment_id") or ""))
        matched = seg_by_base_proj.get(src_sid)
        if not matched:
            continue
        first_seg = matched[0]
        last_seg = matched[-1]
        qtype = str(item.get("type") or "claim")
        if qtype not in {"claim", "hook", "background", "question", "action"}:
            qtype = "claim"
        quotes.append(
            {
                "quote_id": f"q_{len(quotes) + 1:02d}",
                "text": str(item.get("text") or first_seg["text"]).strip(),
                "start_ms": first_seg["start_ms"],
                "end_ms": last_seg["end_ms"],
                "segment_id": first_seg["id"],
                "speaker_id": first_seg["speaker_id"],
                "type": qtype,
                "highlight_keywords": [str(k) for k in item.get("highlight_keywords") or []],
                "score": float(item["score"]) if item.get("score") is not None else None,
            }
        )
    quotes.sort(key=lambda q: q["start_ms"])
    for idx, q in enumerate(quotes, start=1):
        q["quote_id"] = f"q_{idx:02d}"

    return {
        "speed": spd,
        "unpaced_duration_ms": unpaced_duration_ms,
        "duration_ms": duration_ms,
        "source_spans": source_spans,
        "cuts": cuts,
        "cuts_ms": cuts_ms,
        "segments": projected_segments,
        "speakers": speakers,
        "chapters": chapters,
        "quotes": quotes,
    }


def retimed_subtitle_cues(
    edited_transcript: Transcript,
    clip_plan: dict[str, Any],
    *,
    speed: float = 1.0,
) -> list[SubtitleCue]:
    """基于单源时间轴投影生成同步重定时后的字幕列表（保证与 handoff.json 毫秒对齐且零重叠）。"""

    timeline = project_output_timeline(edited_transcript, clip_plan, speed=speed)
    return [
        SubtitleCue(
            start_ms=seg["start_ms"],
            end_ms=seg["end_ms"],
            text=seg["text"],
            source_segment_id=seg["source_segment_id"],
        )
        for seg in timeline["segments"]
    ]


def write_retimed_srt(
    edited_transcript: Transcript,
    clip_plan: dict[str, Any],
    output_path: str | Path,
    *,
    speed: float = 1.0,
) -> list[SubtitleCue]:
    """写出按 speed 同步重定时的 edited.srt 字幕文件。"""

    cues = retimed_subtitle_cues(edited_transcript, clip_plan, speed=speed)
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    for index, cue in enumerate(cues, start=1):
        lines.extend(
            [
                str(index),
                f"{_format_srt_time(cue.start_ms)} --> {_format_srt_time(cue.end_ms)}",
                cue.text,
                "",
            ]
        )
    out.write_text("\n".join(lines), encoding="utf-8")
    return cues


__all__ = [
    "MAX_SPEED",
    "MIN_SPEED",
    "build_audio_speed_filter",
    "build_video_speed_filter",
    "project_output_timeline",
    "retime_ms",
    "retimed_subtitle_cues",
    "validate_speed",
    "validate_speed_with_mode",
    "write_retimed_srt",
]
