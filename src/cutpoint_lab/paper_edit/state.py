from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any

from ..cutability import clamp_cut_to_neighbors
from ..features import AudioFrame
from ..models import SpeakerData, Transcript, TranscriptSegment, TranscriptToken, VadData
from ..strategies import (
    AnchoredRmsValleyStrategy,
    HybridValleyStrategy,
    RmsSnapStrategy,
    SpeakerAwareValleyStrategy,
    TokenPaddingStrategy,
    VadSnapStrategy,
    VoiceEnhancedRmsStrategy,
    WaveformVisualSnapStrategy,
)

CUT_MODE_AUDIO = "audio_cut"
CUT_MODE_FORCE_AUDIO = "force_audio_cut"
CUT_MODE_SUBTITLE_ONLY = "subtitle_only"


@dataclass(frozen=True)
class _EditedTokenRun:
    audio_tokens: list[TranscriptToken]
    display_tokens: list[TranscriptToken]
    start_ms: int
    end_ms: int
    explicit_start_floor_ms: int | None = None
    explicit_end_ceiling_ms: int | None = None
    deleted_head_start_ms: int | None = None
    deleted_tail_end_ms: int | None = None
    removed_token_texts: tuple[str, ...] = ()


def build_editor_state(
    transcript: Transcript,
    *,
    transcript_path: str | None = None,
    source_video: str | None = None,
    candidates_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    selected_ids = _default_selected_segment_ids(transcript, candidates_payload)
    selected_set = set(selected_ids)
    rows = [_row_payload(segment, checked=segment.id in selected_set, index=index) for index, segment in enumerate(transcript.segments, start=1)]
    selected_without_words = [
        row["id"] for row in rows if row["checked"] and row["token_count"] == 0
    ]
    return {
        "source_video": source_video or transcript.source_video,
        "transcript_path": transcript_path,
        "duration_ms": transcript.duration_ms,
        "rows": rows,
        "selected_segment_ids": [row["id"] for row in rows if row["checked"]],
        "selected_duration_ms": sum(row["end_ms"] - row["start_ms"] for row in rows if row["checked"]),
        "word_timestamps": {
            "required_for_export": True,
            "segment_count": len(rows),
            "segments_with_words": sum(1 for row in rows if row["token_count"] > 0),
            "selected_without_words": selected_without_words,
        },
    }


def _normalize_cut_mode(raw: Any) -> str:
    """规范化 row["cuts"] span 的 mode 契约：缺省或未知均按物理切音 audio_cut 处理。"""
    if raw is None:
        return CUT_MODE_AUDIO
    text = str(raw).strip().lower()
    if text == CUT_MODE_SUBTITLE_ONLY:
        return CUT_MODE_SUBTITLE_ONLY
    if text == CUT_MODE_FORCE_AUDIO:
        return CUT_MODE_FORCE_AUDIO
    return CUT_MODE_AUDIO


def apply_editor_rows(
    transcript: Transcript,
    rows_payload: Iterable[dict[str, Any]],
) -> Transcript:
    updates = {
        str(row.get("id")): row
        for row in rows_payload
        if isinstance(row, dict) and row.get("id") is not None
    }
    selected_ids = []
    segments = []
    for segment in transcript.segments:
        update = updates.get(segment.id, {})
        checked = bool(update.get("checked", False))
        text = str(update.get("text", segment.text))
        edited_runs = _resolve_edited_runs(segment, update.get("trim"), update.get("cuts"))
        if edited_runs is None:
            (
                start_ms,
                end_ms,
                tokens,
                explicit_start_floor_ms,
                explicit_end_ceiling_ms,
                deleted_head_start_ms,
                deleted_tail_end_ms,
            ) = _apply_trim_with_guards(segment, update.get("trim"))
            if checked:
                selected_ids.append(segment.id)
            segments.append(
                TranscriptSegment(
                    id=segment.id,
                    start_ms=start_ms,
                    end_ms=end_ms,
                    text=text,
                    tokens=tokens,
                    speaker_id=segment.speaker_id,
                    explicit_start_floor_ms=explicit_start_floor_ms,
                    explicit_end_ceiling_ms=explicit_end_ceiling_ms,
                    deleted_head_start_ms=deleted_head_start_ms,
                    deleted_tail_end_ms=deleted_tail_end_ms,
                )
            )
            continue
        for run_index, run in enumerate(edited_runs, start=1):
            child_id = segment.id if run_index == 1 else f"{segment.id}#{run_index}"
            if checked:
                selected_ids.append(child_id)
            segments.append(
                TranscriptSegment(
                    id=child_id,
                    start_ms=run.start_ms,
                    end_ms=run.end_ms,
                    text=_join_edited_token_text(
                        segment.text,
                        text,
                        run.display_tokens,
                        cleanup_punctuation=True,
                        removed_token_texts=run.removed_token_texts,
                    ),
                    tokens=list(run.audio_tokens),
                    speaker_id=segment.speaker_id,
                    explicit_start_floor_ms=run.explicit_start_floor_ms,
                    explicit_end_ceiling_ms=run.explicit_end_ceiling_ms,
                    deleted_head_start_ms=run.deleted_head_start_ms,
                    deleted_tail_end_ms=run.deleted_tail_end_ms,
                )
            )
    return Transcript(
        source_video=transcript.source_video,
        duration_ms=transcript.duration_ms,
        selected_segment_ids=selected_ids,
        segments=segments,
    )


def _apply_trim(
    segment: TranscriptSegment,
    trim: dict[str, Any] | None,
) -> tuple[int, int, list[TranscriptToken]]:
    """按 valid_tokens 索引裁掉句首/句尾的词；非法或无效 trim 一律忽略回退整句。"""
    start_ms, end_ms, tokens, _, _, _, _ = _apply_trim_with_guards(segment, trim)
    return start_ms, end_ms, tokens


def _apply_trim_with_guards(
    segment: TranscriptSegment,
    trim: dict[str, Any] | None,
) -> tuple[int, int, list[TranscriptToken], int | None, int | None, int | None, int | None]:
    """按 valid_tokens 索引应用 trim，并同步记录被裁句首/句尾词的外侧硬边界。"""
    tokens = list(segment.tokens)
    valid = segment.valid_tokens
    if not trim or not valid:
        return (
            segment.start_ms,
            segment.end_ms,
            tokens,
            segment.explicit_start_floor_ms,
            segment.explicit_end_ceiling_ms,
            segment.deleted_head_start_ms,
            segment.deleted_tail_end_ms,
        )
    start_index, end_index = _trim_token_bounds(len(valid), trim)
    if start_index == 0 and end_index == len(valid) - 1:
        return (
            segment.start_ms,
            segment.end_ms,
            tokens,
            segment.explicit_start_floor_ms,
            segment.explicit_end_ceiling_ms,
            segment.deleted_head_start_ms,
            segment.deleted_tail_end_ms,
        )
    kept = valid[start_index : end_index + 1]
    explicit_start_floor_ms = segment.explicit_start_floor_ms
    deleted_head_start_ms = segment.deleted_head_start_ms
    if start_index > 0:
        prev_del = valid[start_index - 1]
        explicit_start_floor_ms = min(prev_del.end_ms, kept[0].start_ms)
        deleted_head_start_ms = valid[0].start_ms
    explicit_end_ceiling_ms = segment.explicit_end_ceiling_ms
    deleted_tail_end_ms = segment.deleted_tail_end_ms
    if end_index < len(valid) - 1:
        next_del = valid[end_index + 1]
        explicit_end_ceiling_ms = max(next_del.start_ms, kept[-1].end_ms)
        deleted_tail_end_ms = valid[-1].end_ms
    return (
        kept[0].start_ms,
        kept[-1].end_ms,
        list(kept),
        explicit_start_floor_ms,
        explicit_end_ceiling_ms,
        deleted_head_start_ms,
        deleted_tail_end_ms,
    )


def _kept_token_runs(
    segment: TranscriptSegment,
    trim: dict[str, Any] | None,
    cuts: Any,
) -> list[list[TranscriptToken]] | None:
    """按 valid_tokens 原始索引应用 trim/cuts；无有效 cuts 时保持旧路径。"""
    edited_runs = _resolve_edited_runs(segment, trim, cuts)
    if edited_runs is None:
        return None
    return [list(run.audio_tokens) for run in edited_runs]


def _resolve_edited_runs(
    segment: TranscriptSegment,
    trim: dict[str, Any] | None,
    cuts: Any,
) -> list[_EditedTokenRun] | None:
    """按 valid_tokens 原始索引解析 trim 与 cuts（区分物理切音与 subtitle_only）。"""
    if not isinstance(cuts, list) or not cuts:
        return None
    valid = segment.valid_tokens
    if not valid:
        return None
    token_count = len(valid)
    trim_start, trim_end = _trim_token_bounds(token_count, trim)
    audio_cuts: list[tuple[int, int, str, int | None, int | None]] = []
    subtitle_only_intervals: list[tuple[int, int]] = []
    for item in cuts:
        if not isinstance(item, dict):
            continue
        try:
            start = int(item.get("start_token"))
            end = int(item.get("end_token"))
        except (TypeError, ValueError):
            continue
        if start > end:
            start, end = end, start
        start = min(trim_end, max(trim_start, start))
        end = min(trim_end, max(trim_start, end))
        mode = _normalize_cut_mode(item.get("mode"))
        if mode == CUT_MODE_SUBTITLE_ONLY:
            subtitle_only_intervals.append((start, end))
            continue
        raw_ss = item.get("snapped_start_ms")
        raw_se = item.get("snapped_end_ms")
        try:
            ss = int(raw_ss) if raw_ss is not None else None
            se = int(raw_se) if raw_se is not None else None
        except (TypeError, ValueError):
            ss, se = None, None
        audio_cuts.append((start, end, mode, ss, se))
    if not audio_cuts and not subtitle_only_intervals:
        return None

    # 降级的词恢复为音轨邻词，重检其余切口直到保留词稳定。
    while True:
        audio_removed = _expand_merged_intervals([(start, end) for start, end, *_ in audio_cuts])
        checked = []
        for start, end, mode, ss, se in audio_cuts:
            if mode != CUT_MODE_FORCE_AUDIO:
                left = next((i for i in range(start - 1, trim_start - 1, -1) if i not in audio_removed), None)
                right = next((i for i in range(end + 1, trim_end + 1) if i not in audio_removed), None)
                bounds = clamp_cut_to_neighbors(
                    valid[start].start_ms if ss is None else ss,
                    valid[end].end_ms if se is None else se,
                    valid[left].end_ms if left is not None else None,
                    valid[right].start_ms if right is not None else None,
                )
                if bounds is None:
                    subtitle_only_intervals.append((start, end))
                    continue
                if ss is not None:
                    ss = bounds[0]
                if se is not None:
                    se = bounds[1]
            checked.append((start, end, mode, ss, se))
        if len(checked) == len(audio_cuts):
            break
        audio_cuts = checked

    audio_snapped_bounds: dict[int, tuple[int | None, int | None]] = {}
    for start, end, _, ss, se in checked:
        if ss is not None or se is not None:
            for tok_idx in range(start, end + 1):
                audio_snapped_bounds[tok_idx] = (ss if tok_idx == start else None, se if tok_idx == end else None)
    subtitle_only_removed = _expand_merged_intervals(subtitle_only_intervals)
    kept_audio_indexes = [
        index for index in range(trim_start, trim_end + 1) if index not in audio_removed
    ]
    # 前端会拒绝删光整句；绕过前端的非法输入回退到 trim 结果。
    if not kept_audio_indexes:
        return None

    index_runs: list[list[int]] = []
    current: list[int] = []
    previous_index: int | None = None
    for index in kept_audio_indexes:
        if previous_index is not None and index != previous_index + 1:
            index_runs.append(current)
            current = []
        current.append(index)
        previous_index = index
    if current:
        index_runs.append(current)

    all_removed_indexes = audio_removed | subtitle_only_removed
    removed_token_texts = tuple(
        valid[idx].text for idx in sorted(all_removed_indexes) if valid[idx].text
    )
    has_audio_change = bool(audio_removed) or trim_start > 0 or trim_end < token_count - 1
    total_runs = len(index_runs)
    runs: list[_EditedTokenRun] = []
    for run_position, run_indexes in enumerate(index_runs, start=1):
        audio_tokens = [valid[idx] for idx in run_indexes]
        display_tokens = [valid[idx] for idx in run_indexes if idx not in subtitle_only_removed]
        first_idx = run_indexes[0]
        last_idx = run_indexes[-1]
        if total_runs == 1 and not has_audio_change:
            run_start_ms = segment.start_ms
            run_end_ms = segment.end_ms
        else:
            run_start_ms = audio_tokens[0].start_ms
            run_end_ms = audio_tokens[-1].end_ms
            # 若紧邻的物理删词带有声学谷底吸附坐标，精确落刀到真实谷底并严守首/尾词防吃光与防倒挂夹紧
            if first_idx > 0 and (first_idx - 1) in audio_removed:
                prev_snap = audio_snapped_bounds.get(first_idx - 1)
                if prev_snap and prev_snap[1] is not None:
                    cand_start = int(prev_snap[1])
                    first_tok = audio_tokens[0]
                    max_start = min(first_tok.end_ms - 20, run_end_ms - 20)
                    if len(audio_tokens) >= 2:
                        max_start = min(max_start, audio_tokens[1].start_ms)
                    if valid[first_idx - 1].start_ms <= cand_start <= max_start:
                        run_start_ms = cand_start
                        audio_tokens[0] = TranscriptToken(
                            text=first_tok.text,
                            start_ms=cand_start,
                            end_ms=max(cand_start + 1, first_tok.end_ms),
                        )
            if last_idx < token_count - 1 and (last_idx + 1) in audio_removed:
                next_snap = audio_snapped_bounds.get(last_idx + 1)
                if next_snap and next_snap[0] is not None:
                    cand_end = int(next_snap[0])
                    last_tok = audio_tokens[-1]
                    min_end = max(last_tok.start_ms + 20, run_start_ms + 20)
                    if len(audio_tokens) >= 2:
                        min_end = max(min_end, audio_tokens[-2].end_ms)
                    if min_end <= cand_end <= valid[last_idx + 1].end_ms:
                        run_end_ms = cand_end
                        audio_tokens[-1] = TranscriptToken(
                            text=last_tok.text,
                            start_ms=min(last_tok.start_ms, cand_end - 1),
                            end_ms=cand_end,
                        )

        explicit_start_floor_ms = segment.explicit_start_floor_ms if run_position == 1 else None
        deleted_head_start_ms = segment.deleted_head_start_ms if run_position == 1 else None
        if run_position == 1 and first_idx > 0:
            prev_del = valid[first_idx - 1]
            explicit_start_floor_ms = min(prev_del.end_ms, run_start_ms)
            deleted_head_start_ms = valid[0].start_ms

        explicit_end_ceiling_ms = (
            segment.explicit_end_ceiling_ms if run_position == total_runs else None
        )
        deleted_tail_end_ms = segment.deleted_tail_end_ms if run_position == total_runs else None
        if run_position == total_runs and last_idx < token_count - 1:
            next_del = valid[last_idx + 1]
            explicit_end_ceiling_ms = max(next_del.start_ms, run_end_ms)
            deleted_tail_end_ms = valid[-1].end_ms

        runs.append(
            _EditedTokenRun(
                audio_tokens=audio_tokens,
                display_tokens=display_tokens,
                start_ms=run_start_ms,
                end_ms=run_end_ms,
                explicit_start_floor_ms=explicit_start_floor_ms,
                explicit_end_ceiling_ms=explicit_end_ceiling_ms,
                deleted_head_start_ms=deleted_head_start_ms,
                deleted_tail_end_ms=deleted_tail_end_ms,
                removed_token_texts=removed_token_texts,
            )
        )
    return runs


def _expand_merged_intervals(intervals: list[tuple[int, int]]) -> set[int]:
    if not intervals:
        return set()
    merged: list[tuple[int, int]] = []
    for start, end in sorted(intervals):
        if not merged or start > merged[-1][1] + 1:
            merged.append((start, end))
            continue
        merged[-1] = (merged[-1][0], max(merged[-1][1], end))
    return {
        index
        for start, end in merged
        for index in range(start, end + 1)
    }


def _trim_token_bounds(
    token_count: int,
    trim: dict[str, Any] | None,
) -> tuple[int, int]:
    if not trim:
        return 0, token_count - 1
    try:
        start_index = int(trim.get("start_token", 0))
        end_index = int(trim.get("end_token", token_count - 1))
    except (TypeError, ValueError):
        return 0, token_count - 1
    start_index = max(0, start_index)
    end_index = min(token_count - 1, end_index)
    if start_index > end_index:
        return 0, token_count - 1
    return start_index, end_index


def _join_token_text(tokens: list[TranscriptToken]) -> str:
    """与前端 joinTokens 一致：相邻 ASCII 字母数字词块间补空格。"""
    output = ""
    for token in tokens:
        if output and re.search(r"[A-Za-z]$", output) and re.match(r"[A-Za-z]", token.text):
            output += " "
        output += token.text
    return output


def _cleanup_subtitle_punctuation(text: str) -> str:
    """清理删词后残留的孤立前导标点与重复/冲突标点。"""
    cleaned = text.strip()
    if not cleaned:
        return ""
    cleaned = re.sub(r"^[\s,，、;；:：。！？!?]+", "", cleaned)
    cleaned = re.sub(r"([,，、;；:：。！？!?])\s*\1+", r"\1", cleaned)
    cleaned = re.sub(r"[,，、;；:：]\s*([。！？!?])", r"\1", cleaned)
    cleaned = re.sub(r"([。！？!?])\s*[,，、;；:：]+", r"\1", cleaned)
    cleaned = re.sub(
        r"[,，、]\s*[,，、]+",
        lambda match: "，"
        if "，" in match.group(0)
        else ("," if "," in match.group(0) else match.group(0)[0]),
        cleaned,
    )
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"[ \t]+([,，、;；:：。！？!?])", r"\1", cleaned)
    return cleaned.strip()


_SOFT_PUNCT_STRIP_RE = re.compile(r"[\s,，、;；:：。！？!?\"'“”‘’()（）\[\]【】—\-…·]+")


def _only_removed_or_punct(text: str, removed_set: set[str]) -> bool:
    """判断给定片段是否仅由已删 cuts 词文本、空白或标点构成。"""
    rem = text
    for item in sorted(removed_set, key=len, reverse=True):
        if item:
            rem = rem.replace(item, "")
    return not _SOFT_PUNCT_STRIP_RE.sub("", rem)


def _ends_with_removed_or_punct(prefix: str, removed_set: set[str]) -> bool:
    """判断前缀尾部（忽略紧邻标点与空白）是否以某个已删 cuts 词收尾。"""
    if not prefix:
        return False
    stripped = _SOFT_PUNCT_STRIP_RE.sub("", prefix[-1:])
    if not stripped:
        return True
    trimmed = prefix.rstrip(" \t\r\n,，、;；:：。！？!?\"'“”‘’()（）[]【】—-…·")
    if not trimmed:
        return True
    return any(trimmed.endswith(item) for item in removed_set if item)


def _join_edited_token_text(
    original_text: str,
    edited_text: str,
    tokens: list[TranscriptToken],
    *,
    cleanup_punctuation: bool = False,
    removed_token_texts: tuple[str, ...] = (),
) -> str:
    """把行级文字修改（替换/删除/插入）按位置对齐投影到保留 token 文本，token 仍只负责时间定位。"""

    output = _join_token_text(tokens)
    if output and edited_text != original_text and edited_text != output:
        removed_set = {item.strip() for item in removed_token_texts if item.strip()}
        n_orig = len(original_text)
        kept_base_to_out: list[int | None] = [None] * n_orig
        for btag, b0, b1, o0, _o1 in SequenceMatcher(
            None,
            original_text,
            output,
            autojunk=False,
        ).get_opcodes():
            if btag == "equal":
                for offset in range(b1 - b0):
                    kept_base_to_out[b0 + offset] = o0 + offset

        kept_indices = [idx for idx, mapped in enumerate(kept_base_to_out) if mapped is not None]
        if kept_indices:
            first_kept = kept_indices[0]
            last_kept = kept_indices[-1]

            def _resolve_insert_out_pos(old_start: int, old_end: int) -> int | None:
                # 1. 紧贴本段保留字符之后（覆盖句中、句尾及双段切分时切口左侧段）
                if old_start > 0 and kept_base_to_out[old_start - 1] is not None:
                    return int(kept_base_to_out[old_start - 1]) + 1
                # 2. 紧贴本段保留字符之前（句首、本段内部或紧贴已删词之后的段首）
                if old_end < n_orig and kept_base_to_out[old_end] is not None:
                    if old_start == 0:
                        return int(kept_base_to_out[old_end])
                    if first_kept < old_end <= last_kept:
                        return int(kept_base_to_out[old_end])
                    if old_end == first_kept and _only_removed_or_punct(
                        original_text[:old_end], removed_set
                    ):
                        return int(kept_base_to_out[old_end])
                    if (
                        old_start == old_end
                        and old_start > 0
                        and kept_base_to_out[old_start - 1] is None
                        and _ends_with_removed_or_punct(original_text[:old_start], removed_set)
                    ):
                        return int(kept_base_to_out[old_end])
                # 3. 句首已删词之前/内部的新增字，仅由首段承接
                if old_end <= first_kept and _only_removed_or_punct(
                    original_text[:first_kept], removed_set
                ):
                    return int(kept_base_to_out[first_kept])
                # 4. 句尾已删词之后/内部的新增字，仅由尾段承接
                if old_start > last_kept and _only_removed_or_punct(
                    original_text[last_kept + 1 :], removed_set
                ):
                    return int(kept_base_to_out[last_kept]) + 1
                # 5. 落在本段内部的多字已删区间（如 subtitle_only）内
                if first_kept < old_start <= last_kept:
                    for probe in range(old_end, last_kept + 1):
                        if kept_base_to_out[probe] is not None:
                            return int(kept_base_to_out[probe])
                return None

            edits: list[tuple[int, int, str]] = []
            for tag, old_start, old_end, new_start, new_end in SequenceMatcher(
                None,
                original_text,
                edited_text,
                autojunk=False,
            ).get_opcodes():
                if tag == "equal":
                    continue
                old = original_text[old_start:old_end]
                new_text = edited_text[new_start:new_end]
                if tag == "insert":
                    if not new_text:
                        continue
                    insert_pos = _resolve_insert_out_pos(old_start, old_end)
                    if insert_pos is not None:
                        edits.append((insert_pos, insert_pos, new_text))
                    continue

                kept_slice = [
                    int(kept_base_to_out[idx])
                    for idx in range(old_start, old_end)
                    if kept_base_to_out[idx] is not None
                ]
                unkept_text = "".join(
                    original_text[idx]
                    for idx in range(old_start, old_end)
                    if kept_base_to_out[idx] is None
                )
                if tag == "delete":
                    if not kept_slice:
                        continue
                    if unkept_text and not _only_removed_or_punct(unkept_text, removed_set):
                        continue
                    if removed_set and old.strip() in removed_set:
                        # 避免把仅因 cuts 删掉的口癖词再次误删句中保留的同名词。
                        continue
                    run_lo = run_hi = kept_slice[0]
                    for out_idx in kept_slice[1:]:
                        if out_idx == run_hi + 1:
                            run_hi = out_idx
                        else:
                            edits.append((run_lo, run_hi + 1, ""))
                            run_lo = run_hi = out_idx
                    edits.append((run_lo, run_hi + 1, ""))
                    continue

                if tag == "replace":
                    if kept_slice:
                        # 若替换块跨出本段覆盖了其他保留子段（整句完全重写），不得复制到每个子段
                        if unkept_text and not _only_removed_or_punct(unkept_text, removed_set):
                            continue
                        edits.append((kept_slice[0], kept_slice[-1] + 1, new_text))
                    elif new_text and _only_removed_or_punct(old, removed_set):
                        insert_pos = _resolve_insert_out_pos(old_start, old_end)
                        if insert_pos is not None:
                            edits.append((insert_pos, insert_pos, new_text))

            if edits:
                edits.sort(key=lambda item: (item[0], item[1]))
                pieces: list[str] = []
                cursor = 0
                for start, end, repl in edits:
                    if start < cursor:
                        start = cursor
                    if end < start:
                        end = start
                    pieces.append(output[cursor:start])
                    pieces.append(repl)
                    cursor = end
                pieces.append(output[cursor:])
                output = "".join(pieces)
    if cleanup_punctuation:
        return _cleanup_subtitle_punctuation(output)
    return output


def segment_subsplits(transcript: Transcript) -> dict[str, list[str]]:
    """从已编辑 transcript 提取句内子片段映射，仅返回真正被拆分的句子。"""
    grouped: dict[str, list[str]] = {}
    for segment in transcript.segments:
        base_id, marker, suffix = segment.id.partition("#")
        if marker and suffix.isdigit():
            grouped.setdefault(base_id, [base_id]).append(segment.id)
    return {base_id: child_ids for base_id, child_ids in grouped.items() if len(child_ids) > 1}


def build_plan_from_editor_rows(
    transcript: Transcript,
    rows_payload: Iterable[dict[str, Any]],
    *,
    strategy: str = "token_padding",
    frames: list[AudioFrame] | None = None,
    voice_frames: list[AudioFrame] | None = None,
    vad: VadData | None = None,
    speaker_data: SpeakerData | None = None,
    require_word_timestamps: bool = True,
) -> tuple[Transcript, dict[str, Any]]:
    edited = apply_editor_rows(transcript, rows_payload)
    if not edited.selected_segment_ids:
        raise ValueError("At least one subtitle row must be selected")
    if require_word_timestamps:
        missing_words = [segment.id for segment in edited.selected_segments() if not segment.valid_tokens]
        if missing_words:
            raise ValueError(
                "Selected rows require word-level timestamps: " + ", ".join(missing_words)
            )
    clip_plan = _strategy(
        strategy=strategy,
        frames=frames or [],
        voice_frames=voice_frames or [],
        vad=vad,
        speaker_data=speaker_data,
    ).optimize(edited).to_dict()
    clip_plan.update(
        {
            "source_video": edited.source_video,
            "selected_segment_ids": list(edited.selected_segment_ids),
            "segment_subsplits": segment_subsplits(edited),
            "source": "paper_edit_web",
        }
    )
    return edited, clip_plan


def build_plan_from_selection(
    transcript: Transcript,
    selection: dict[str, Any],
    *,
    strategy: str = "hybrid_valley",
    frames: list[AudioFrame] | None = None,
    vad: VadData | None = None,
    require_word_timestamps: bool = True,
) -> tuple[Transcript, dict[str, Any]]:
    """从 selection.json 构建计划；非空 order 同时决定保留集合和输出顺序。"""

    rows_payload = selection.get("rows") if isinstance(selection, dict) else None
    if not isinstance(rows_payload, list):
        raise ValueError("selection 缺少 rows 列表")
    updates = {
        str(row.get("id")): row
        for row in rows_payload
        if isinstance(row, dict) and row.get("id") is not None
    }
    rows: list[dict[str, Any]] = []
    for segment in transcript.segments:
        update = updates.get(segment.id, {})
        row: dict[str, Any] = {"id": segment.id, "checked": False}
        for key in ("checked", "text", "cuts", "trim", "nudge"):
            if key in update:
                row[key] = update[key]
        rows.append(row)

    order_payload = selection.get("order")
    if order_payload is not None and not isinstance(order_payload, list):
        raise ValueError("selection 的 order 必须是列表")
    if order_payload:
        from ..studio.plans import build_ordered_plan

        order = [str(segment_id) for segment_id in order_payload]
        ordered_ids = set(order)
        for row in rows:
            row["checked"] = row["id"] in ordered_ids
        edited = apply_editor_rows(transcript, rows)
        known_ids = {segment.id for segment in transcript.segments}
        groups = [
            {"segment_ids": [segment_id]}
            for segment_id in order
            if segment_id in known_ids
        ]
        plan = build_ordered_plan(
            edited,
            groups,
            strategy=strategy,
            frames=frames or [],
            vad=vad,
            require_word_timestamps=require_word_timestamps,
        )
        plan["reordered"] = True
        return edited, plan

    edited, plan = build_plan_from_editor_rows(
        transcript,
        rows,
        strategy=strategy,
        frames=frames,
        vad=vad,
        require_word_timestamps=require_word_timestamps,
    )
    plan["reordered"] = False
    return edited, plan


def _normalize_speaker_id(raw: Any) -> str:
    if raw is None or not str(raw).strip():
        return "spk_0"
    text = str(raw).strip()
    return text if text.startswith("spk_") else f"spk_{text}"


def transcript_to_payload(transcript: Transcript) -> dict[str, Any]:
    segments_payload: list[dict[str, Any]] = []
    for segment in transcript.segments:
        item: dict[str, Any] = {
            "id": segment.id,
            "start_ms": segment.start_ms,
            "end_ms": segment.end_ms,
            "text": segment.text,
            "tokens": [_token_payload(token) for token in segment.tokens],
        }
        if segment.speaker_id is not None:
            item["speaker_id"] = segment.speaker_id
        if segment.explicit_start_floor_ms is not None:
            item["explicit_start_floor_ms"] = segment.explicit_start_floor_ms
        if segment.explicit_end_ceiling_ms is not None:
            item["explicit_end_ceiling_ms"] = segment.explicit_end_ceiling_ms
        segments_payload.append(item)
    return {
        "source_video": transcript.source_video,
        "duration_ms": transcript.duration_ms,
        "selected_segment_ids": list(transcript.selected_segment_ids),
        "segments": segments_payload,
    }


def _row_payload(segment: TranscriptSegment, *, checked: bool, index: int) -> dict[str, Any]:
    valid_tokens = segment.valid_tokens
    token_count = len(valid_tokens)
    return {
        "id": segment.id,
        "index": index,
        "start_ms": segment.start_ms,
        "end_ms": segment.end_ms,
        "start": _format_clock(segment.start_ms),
        "end": _format_clock(segment.end_ms),
        "text": segment.text,
        "original_text": segment.text,
        "checked": checked,
        "speaker_id": _normalize_speaker_id(segment.speaker_id),
        "token_count": token_count,
        "has_word_timestamps": token_count > 0,
        "tokens": [_token_payload(token) for token in valid_tokens],
    }


def _default_selected_segment_ids(
    transcript: Transcript,
    candidates_payload: dict[str, Any] | None,
) -> list[str]:
    if not candidates_payload:
        return list(transcript.selected_segment_ids)
    candidates = {str(item.get("id")): item for item in candidates_payload.get("candidates", [])}
    candidate_ids = [str(item) for item in candidates_payload.get("recommended_candidate_ids", [])]
    if not candidate_ids and candidates_payload.get("candidates"):
        candidate_ids = [str(candidates_payload["candidates"][0].get("id"))]
    selected = []
    seen = set()
    for candidate_id in candidate_ids:
        candidate = candidates.get(candidate_id)
        if not candidate:
            continue
        for segment_id in candidate.get("segment_ids", []):
            segment_id = str(segment_id)
            if segment_id in seen:
                continue
            seen.add(segment_id)
            selected.append(segment_id)
    known = {segment.id for segment in transcript.segments}
    return [segment_id for segment_id in selected if segment_id in known] or list(transcript.selected_segment_ids)


def _strategy(
    *,
    strategy: str,
    frames: list[AudioFrame],
    voice_frames: list[AudioFrame],
    vad: VadData | None,
    speaker_data: SpeakerData | None,
):
    if strategy == "token_padding":
        return TokenPaddingStrategy()
    if strategy == "rms_snap":
        return RmsSnapStrategy(frames=frames)
    if strategy == "anchored_rms":
        return AnchoredRmsValleyStrategy(frames=frames)
    if strategy == "visual_waveform":
        return WaveformVisualSnapStrategy(frames=frames)
    if strategy == "hybrid_valley":
        return HybridValleyStrategy(frames=frames)
    if strategy == "voice_enhanced_rms":
        if not voice_frames:
            raise ValueError("voice_enhanced_rms requires enhanced voice audio or voice RMS frames")
        return VoiceEnhancedRmsStrategy(frames=voice_frames)
    if strategy == "speaker_aware_valley":
        return SpeakerAwareValleyStrategy(frames=frames, speaker_data=speaker_data)
    if strategy == "vad_snap":
        return VadSnapStrategy(vad=vad)
    raise ValueError(f"Unknown strategy: {strategy}")


def _token_payload(token: TranscriptToken) -> dict[str, Any]:
    payload = {
        "text": token.text,
        "start_ms": token.start_ms,
        "end_ms": token.end_ms,
    }
    if token.confidence is not None:
        payload["confidence"] = token.confidence
    return payload


def _format_clock(value_ms: int) -> str:
    value_ms = max(0, int(value_ms))
    minutes, remainder = divmod(value_ms, 60_000)
    seconds, milliseconds = divmod(remainder, 1_000)
    return f"{minutes:02d}:{seconds:02d}.{milliseconds:03d}"
