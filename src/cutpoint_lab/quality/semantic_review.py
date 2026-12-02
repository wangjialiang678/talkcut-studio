from __future__ import annotations

import copy
import json
import math
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from ..models import Transcript, TranscriptSegment
from ..paper_edit.state import apply_editor_rows
from .corrections import new_changeset

SemanticVerdict = Literal["pass", "repair", "manual"]
SemanticIssueKind = Literal[
    "subject",
    "negation",
    "condition",
    "scope",
    "contrast",
    "causation",
    "attribution",
    "reference",
]

SEMANTIC_ISSUE_KINDS: frozenset[str] = frozenset(
    {
        "subject",
        "negation",
        "condition",
        "scope",
        "contrast",
        "causation",
        "attribution",
        "reference",
    }
)

_FORBIDDEN_REWRITE_KEYS: frozenset[str] = frozenset(
    {"new_text", "rewrite", "rewritten_text", "edited_text", "replace_text", "suggested_text"}
)


@dataclass(frozen=True)
class SemanticReviewPolicy:
    """语义反审硬护栏与迭代预算配置。"""

    max_repairs: int = 2
    format_retries: int = 1
    max_restore_segments: int = 2
    max_restore_seconds: float = 12.0
    context_padding_segments: int = 3
    chunk_max_segments: int = 120
    max_total_seconds: float | None = None
    max_restore_ids: int | None = field(default=None, kw_only=True, repr=False, compare=False)

    def __post_init__(self) -> None:
        # 兼容 CLI、Studio 与旧调用传入的关键字。
        if self.max_restore_ids is not None:
            object.__setattr__(self, "max_restore_segments", self.max_restore_ids)
        if self.max_total_seconds is not None and (
            not math.isfinite(self.max_total_seconds) or self.max_total_seconds < 0
        ):
            raise ValueError("max_total_seconds 必须是有限非负秒数")


def _normalize_selection_rows(transcript: Transcript, selection: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str] | None]:
    raw_rows = selection.get("rows") if isinstance(selection, dict) else None
    if not isinstance(raw_rows, list):
        raise ValueError("selection 缺少 rows 列表")

    updates = {
        str(row.get("id")): row
        for row in raw_rows
        if isinstance(row, dict) and row.get("id") is not None
    }
    order_raw = selection.get("order")
    order: list[str] | None = None
    if order_raw is not None:
        if not isinstance(order_raw, list):
            raise ValueError("selection.order 必须是数组")
        if order_raw:
            order = [str(item) for item in order_raw]

    ordered_set = set(order) if order is not None else None
    rows: list[dict[str, Any]] = []
    for seg in transcript.segments:
        upd = updates.get(seg.id, {})
        row = copy.deepcopy(upd) if isinstance(upd, dict) else {}
        row["id"] = seg.id
        if ordered_set is not None:
            row["checked"] = seg.id in ordered_set
        else:
            row["checked"] = bool(row.get("checked", False))
        rows.append(row)
    return rows, order


def _base_segment_id(segment_id: str) -> str:
    return segment_id.partition("#")[0]


def _playback_duration_ms(
    transcript: Transcript,
    rows: list[dict[str, Any]],
    order: list[str] | None,
) -> int:
    """按实际保留的词区间估时，显式 order 中的复播逐次计入。"""
    edited = apply_editor_rows(transcript, rows)
    play_counts = Counter(order) if order is not None else None
    return sum(
        max(0, segment.end_ms - segment.start_ms)
        * (1 if play_counts is None else play_counts[_base_segment_id(segment.id)])
        for segment in edited.selected_segments()
    )


def build_semantic_review_payload(
    transcript: Transcript,
    selection: dict[str, Any],
    *,
    context_padding: int = 3,
) -> dict[str, Any]:
    """构造独立反审输入：source[]、playback（含句内 cuts 真实播出文本）、gaps[]、token_cuts[]、restorable_ids[]。"""

    rows, order = _normalize_selection_rows(transcript, selection)
    rows_by_id = {row["id"]: row for row in rows}
    segments_by_id: dict[str, TranscriptSegment] = {seg.id: seg for seg in transcript.segments}
    index_by_id = {seg.id: idx for idx, seg in enumerate(transcript.segments)}

    edited = apply_editor_rows(transcript, rows)
    # 按 base_id 汇总应用 trim/cuts 后的真实播出文本
    played_by_base: dict[str, list[str]] = {}
    for seg in edited.segments:
        if seg.id not in set(edited.selected_segment_ids):
            continue
        base_id = _base_segment_id(seg.id)
        played_by_base.setdefault(base_id, []).append(seg.text)

    if order is not None:
        playback_ids = [sid for sid in order if sid in segments_by_id]
        reordered = True
    else:
        playback_ids = [seg.id for seg in transcript.segments if rows_by_id[seg.id].get("checked")]
        reordered = False

    selected_set = set(playback_ids)
    playback_items: list[dict[str, Any]] = []
    token_cuts: list[dict[str, Any]] = []
    restorable_token_cuts: dict[str, list[int]] = {}

    for sid in playback_ids:
        src_seg = segments_by_id[sid]
        row = rows_by_id[sid]
        raw_cuts = row.get("cuts") if isinstance(row.get("cuts"), list) else []
        valid_tokens = src_seg.valid_tokens
        has_token_cuts = bool(raw_cuts)
        if has_token_cuts and valid_tokens:
            for c_idx, cut in enumerate(raw_cuts):
                if not isinstance(cut, dict):
                    continue
                try:
                    st = max(0, int(cut["start_token"]))
                    en = min(len(valid_tokens) - 1, int(cut["end_token"]))
                except (KeyError, TypeError, ValueError):
                    continue
                if st > en:
                    st, en = en, st
                cut_text = "".join(tok.text for tok in valid_tokens[st : en + 1])
                token_cuts.append(
                    {
                        "segment_id": sid,
                        "cut_index": c_idx,
                        "start_token": st,
                        "end_token": en,
                        "cut_text": cut_text,
                        "full_text": src_seg.text,
                    }
                )
                restorable_token_cuts.setdefault(sid, []).append(c_idx)

        played_text = "".join(played_by_base.get(sid, [src_seg.text]))
        playback_items.append(
            {
                "segment_id": sid,
                "speaker_id": src_seg.speaker_id,
                "played_text": played_text,
                "has_token_cuts": has_token_cuts,
            }
        )

    # 扫描相邻播出句之间的删减空隙（gaps）
    gaps: list[dict[str, Any]] = []
    for left_id, right_id in zip(playback_ids, playback_ids[1:]):
        li = index_by_id[left_id]
        ri = index_by_id[right_id]
        if ri > li + 1:
            omitted = transcript.segments[li + 1 : ri]
            omitted_ids = [s.id for s in omitted if s.id not in selected_set]
            if omitted_ids:
                gaps.append(
                    {
                        "left_segment_id": left_id,
                        "right_segment_id": right_id,
                        "reordered_jump": reordered and (ri != li + 1),
                        "omitted_ids": omitted_ids,
                        "omitted_texts": [{"id": s.id, "text": s.text} for s in omitted if s.id not in selected_set],
                    }
                )
        elif ri < li:
            gaps.append(
                {
                    "left_segment_id": left_id,
                    "right_segment_id": right_id,
                    "reordered_jump": True,
                    "omitted_ids": [],
                    "omitted_texts": [],
                }
            )

    # 计算上下文窗口：选区首尾各外扩 context_padding 句，确保首尾前置/收尾丢失也能被审出
    if playback_ids:
        sel_indices = [index_by_id[sid] for sid in playback_ids]
        ctx_start = max(0, min(sel_indices) - max(0, context_padding))
        ctx_end = min(len(transcript.segments), max(sel_indices) + max(0, context_padding) + 1)
    else:
        ctx_start, ctx_end = 0, len(transcript.segments)

    # 首尾被裁掉的紧邻句也记录到边界 gap 中
    if playback_ids:
        first_idx = index_by_id[playback_ids[0]]
        if first_idx > ctx_start:
            leading_omitted = [s for s in transcript.segments[ctx_start:first_idx] if s.id not in selected_set]
            if leading_omitted:
                gaps.insert(
                    0,
                    {
                        "left_segment_id": None,
                        "right_segment_id": playback_ids[0],
                        "reordered_jump": reordered,
                        "omitted_ids": [s.id for s in leading_omitted],
                        "omitted_texts": [{"id": s.id, "text": s.text} for s in leading_omitted],
                    },
                )
        last_idx = index_by_id[playback_ids[-1]]
        if last_idx + 1 < ctx_end:
            trailing_omitted = [s for s in transcript.segments[last_idx + 1 : ctx_end] if s.id not in selected_set]
            if trailing_omitted:
                gaps.append(
                    {
                        "left_segment_id": playback_ids[-1],
                        "right_segment_id": None,
                        "reordered_jump": reordered,
                        "omitted_ids": [s.id for s in trailing_omitted],
                        "omitted_texts": [{"id": s.id, "text": s.text} for s in trailing_omitted],
                    }
                )

    source_window: list[dict[str, Any]] = []
    restorable_ids: list[str] = []
    for seg in transcript.segments[ctx_start:ctx_end]:
        is_sel = seg.id in selected_set
        source_window.append(
            {
                "id": seg.id,
                "speaker_id": seg.speaker_id,
                "start_ms": seg.start_ms,
                "end_ms": seg.end_ms,
                "text": seg.text,
                "selected": is_sel,
            }
        )
        if not is_sel:
            restorable_ids.append(seg.id)

    return {
        "reordered": reordered,
        "selected_ids": playback_ids,
        "source": source_window,
        "playback": playback_items,
        "gaps": gaps,
        "token_cuts": token_cuts,
        "restorable_ids": restorable_ids,
        "restorable_token_cuts": restorable_token_cuts,
    }


def validate_review_response(
    raw: Any,
    payload: dict[str, Any],
) -> tuple[dict[str, Any] | None, list[str]]:
    """纯 stdlib 严格 Schema 与四条硬护栏校验（零 jsonschema 依赖）。"""

    errors: list[str] = []
    if not isinstance(raw, dict):
        return None, ["顶层返回必须为 JSON 对象 (dict)"]

    # 硬护栏 1：绝不改写原字（顶层与 issue 内均严禁出现任何 rewrite 字段）
    forbidden_top = _FORBIDDEN_REWRITE_KEYS.intersection(raw.keys())
    if forbidden_top:
        errors.append(f"触发零改字硬护栏：禁止返回改写字段 {sorted(forbidden_top)}")

    verdict = raw.get("verdict")
    if not isinstance(verdict, str) or verdict not in {"pass", "repair", "manual"}:
        errors.append(f"verdict 非法：{verdict!r}（允许 pass | repair | manual）")

    raw_issues = raw.get("issues")
    if not isinstance(raw_issues, list):
        errors.append("issues 必须为数组 (list)")
        return None, errors

    source_ids = {str(s["id"]) for s in payload.get("source") or [] if isinstance(s, dict) and s.get("id")}
    restorable_ids = set(payload.get("restorable_ids") or [])
    restorable_cuts: dict[str, set[int]] = {
        str(k): {int(v) for v in vs}
        for k, vs in (payload.get("restorable_token_cuts") or {}).items()
    }

    cleaned_issues: list[dict[str, Any]] = []
    total_restore_actions = 0

    for idx, issue in enumerate(raw_issues):
        ip = f"issues[{idx}]"
        if not isinstance(issue, dict):
            errors.append(f"{ip} 必须为对象 (dict)")
            continue
        forbidden_in = _FORBIDDEN_REWRITE_KEYS.intersection(issue.keys())
        if forbidden_in:
            errors.append(f"{ip} 触发零改字硬护栏：禁止包含改写字段 {sorted(forbidden_in)}")

        kind = issue.get("kind")
        if not isinstance(kind, str) or kind not in SEMANTIC_ISSUE_KINDS:
            errors.append(f"{ip}.kind 非法：{kind!r}（允许 {sorted(SEMANTIC_ISSUE_KINDS)}）")

        ev_ids = issue.get("evidence_segment_ids")
        if not isinstance(ev_ids, list) or not ev_ids or not all(isinstance(x, str) and x in source_ids for x in ev_ids):
            errors.append(f"{ip}.evidence_segment_ids 必须为当前窗口内存在的非空 segment_id 数组")

        orig_meaning = issue.get("original_meaning")
        edit_meaning = issue.get("edited_meaning")
        if not isinstance(orig_meaning, str) or not orig_meaning.strip():
            errors.append(f"{ip}.original_meaning 必须为非空字符串")
        if not isinstance(edit_meaning, str) or not edit_meaning.strip():
            errors.append(f"{ip}.edited_meaning 必须为非空字符串")

        # 硬护栏 2：restore_segment_ids 仅限本次 restorable_ids 集合（不可幻觉、不可重复捞已选句）
        raw_restore_ids = issue.get("restore_segment_ids", [])
        if not isinstance(raw_restore_ids, list):
            errors.append(f"{ip}.restore_segment_ids 必须为数组")
            raw_restore_ids = []
        valid_r_ids: list[str] = []
        for rid in raw_restore_ids:
            if not isinstance(rid, str) or rid not in restorable_ids:
                errors.append(f"{ip}.restore_segment_ids 包含非法或不可恢复 ID：{rid!r}")
            elif rid not in valid_r_ids:
                valid_r_ids.append(rid)

        raw_restore_cuts = issue.get("restore_token_cuts", [])
        if not isinstance(raw_restore_cuts, list):
            errors.append(f"{ip}.restore_token_cuts 必须为数组")
            raw_restore_cuts = []
        valid_r_cuts: list[dict[str, Any]] = []
        for rc in raw_restore_cuts:
            if not isinstance(rc, dict):
                errors.append(f"{ip}.restore_token_cuts 元素必须为对象")
                continue
            sid = rc.get("segment_id")
            c_idx = rc.get("cut_index")
            if (
                not isinstance(sid, str)
                or isinstance(c_idx, bool)
                or not isinstance(c_idx, int)
                or c_idx not in restorable_cuts.get(sid, set())
            ):
                errors.append(f"{ip}.restore_token_cuts 引用不存在的句内裁切：{rc!r}")
            else:
                valid_r_cuts.append({"segment_id": sid, "cut_index": c_idx})

        total_restore_actions += len(valid_r_ids) + len(valid_r_cuts)
        cleaned_issues.append(
            {
                "kind": kind,
                "evidence_segment_ids": list(ev_ids) if isinstance(ev_ids, list) else [],
                "original_meaning": str(orig_meaning or "").strip(),
                "edited_meaning": str(edit_meaning or "").strip(),
                "restore_segment_ids": valid_r_ids,
                "restore_token_cuts": valid_r_cuts,
            }
        )

    raw_reason = raw.get("reason")
    if raw_reason is not None and not isinstance(raw_reason, str):
        errors.append(f"reason 必须为字符串：{raw_reason!r}")

    # 一致性硬护栏
    if verdict == "pass" and cleaned_issues:
        errors.append("verdict 为 pass 时 issues 必须为空")
    if verdict == "repair" and total_restore_actions == 0:
        errors.append("verdict 为 repair 时必须至少包含 1 个有效可恢复原句 ID 或句内裁切")
    if verdict == "manual" and not cleaned_issues and not (isinstance(raw_reason, str) and raw_reason.strip()):
        errors.append("verdict 为 manual 时必须提供 issues 或明确 reason")

    if errors:
        return None, errors

    cleaned: dict[str, Any] = {
        "verdict": verdict,
        "issues": cleaned_issues,
    }
    if isinstance(raw_reason, str) and raw_reason:
        cleaned["reason"] = raw_reason
    return cleaned, []


def apply_semantic_restores(
    transcript: Transcript,
    selection: dict[str, Any],
    issues: list[dict[str, Any]],
    *,
    policy: SemanticReviewPolicy,
) -> tuple[dict[str, Any], dict[str, Any] | None, str | None]:
    """应用最小捞回，保持原有顺序并产出可撤回 changeset。

    若触发捞回预算熔断或重排模式无法唯一确定安全插入点，回滚原 selection 并返回降级 manual 原因。
    """

    segments_by_id = {seg.id: seg for seg in transcript.segments}
    index_by_id = {seg.id: idx for idx, seg in enumerate(transcript.segments)}

    restore_ids: list[str] = []
    restore_cuts_by_seg: dict[str, set[int]] = {}
    for issue in issues:
        if not isinstance(issue, dict):
            continue
        for sid in issue.get("restore_segment_ids") or []:
            if isinstance(sid, str) and sid in segments_by_id and sid not in restore_ids:
                restore_ids.append(sid)
        for rc in issue.get("restore_token_cuts") or []:
            if not isinstance(rc, dict):
                continue
            rc_sid = rc.get("segment_id")
            rc_idx = rc.get("cut_index")
            if (
                isinstance(rc_sid, str)
                and rc_sid in segments_by_id
                and isinstance(rc_idx, int)
                and not isinstance(rc_idx, bool)
            ):
                restore_cuts_by_seg.setdefault(rc_sid, set()).add(rc_idx)

    if not restore_ids and not restore_cuts_by_seg:
        return copy.deepcopy(selection), None, None

    # 硬护栏 4：最小恢复预算熔断
    restore_count = len(set(restore_ids).union(restore_cuts_by_seg))
    if restore_count > policy.max_restore_segments:
        return (
            copy.deepcopy(selection),
            None,
            f"单次建议恢复涉及句数超限（{restore_count} > max_restore_segments={policy.max_restore_segments}），已转人工",
        )

    rows_init, order_init = _normalize_selection_rows(transcript, selection)
    updated = copy.deepcopy(selection)
    rows_list = updated.get("rows")
    if not isinstance(rows_list, list):
        rows_list = copy.deepcopy(rows_init)
        updated["rows"] = rows_list
    row_by_id = {str(r["id"]): r for r in rows_list if isinstance(r, dict) and r.get("id") is not None}

    # 硬护栏 3：重排模式安全保序插回检验
    new_order: list[str] | None = None
    if order_init is not None:
        new_order = list(order_init)
        # 按原时间轴升序依次验证每个待捞回句能否唯一安全插回
        for sid in sorted(restore_ids, key=lambda x: index_by_id[x]):
            if sid in new_order:
                continue
            target_src_idx = index_by_id[sid]
            # 寻找原文中在 sid 之前/之后最近的已选句
            prev_sel = next(
                (
                    transcript.segments[k].id
                    for k in range(target_src_idx - 1, -1, -1)
                    if transcript.segments[k].id in new_order
                ),
                None,
            )
            next_sel = next(
                (
                    transcript.segments[k].id
                    for k in range(target_src_idx + 1, len(transcript.segments))
                    if transcript.segments[k].id in new_order
                ),
                None,
            )
            if prev_sel is not None and next_sel is not None:
                p_pos = new_order.index(prev_sel)
                n_pos = new_order.index(next_sel)
                if n_pos == p_pos + 1:
                    new_order.insert(n_pos, sid)
                else:
                    return (
                        copy.deepcopy(selection),
                        None,
                        f"重排模式下邻句 {prev_sel} 与 {next_sel} 在 order 中不紧邻，无法唯一确定 {sid} 安全插回位置，已降级为 manual",
                    )
            elif prev_sel is None and next_sel is not None:
                n_pos = new_order.index(next_sel)
                if n_pos == 0:
                    new_order.insert(0, sid)
                else:
                    return (
                        copy.deepcopy(selection),
                        None,
                        f"重排模式下无法唯一确定前置句 {sid} 的安全插回位置，已降级为 manual",
                    )
            elif prev_sel is not None and next_sel is None:
                p_pos = new_order.index(prev_sel)
                if p_pos == len(new_order) - 1:
                    new_order.append(sid)
                else:
                    return (
                        copy.deepcopy(selection),
                        None,
                        f"重排模式下无法唯一确定尾随句 {sid} 的安全插回位置，已降级为 manual",
                    )
            else:
                new_order.append(sid)

    changes: list[dict[str, Any]] = []
    for sid in restore_ids:
        row = row_by_id.get(sid)
        if row is None:
            row = {"id": sid, "checked": False}
            rows_list.append(row)
            row_by_id[sid] = row
        old_checked = bool(row.get("checked", False))
        if not old_checked:
            row["checked"] = True
            changes.append(
                {
                    "segment_id": sid,
                    "field": "checked",
                    "old": old_checked,
                    "new": True,
                }
            )

    for sid, cut_indices in restore_cuts_by_seg.items():
        row = row_by_id.get(sid)
        if row is None or not isinstance(row.get("cuts"), list):
            continue
        old_cuts = copy.deepcopy(row["cuts"])
        new_cuts = [c for idx, c in enumerate(old_cuts) if idx not in cut_indices]
        if new_cuts != old_cuts:
            row["cuts"] = new_cuts
            changes.append(
                {
                    "segment_id": sid,
                    "field": "cuts",
                    "old": old_cuts,
                    "new": copy.deepcopy(new_cuts),
                }
            )

    if new_order is not None:
        updated["order"] = new_order

    rows_next, order_next = _normalize_selection_rows(transcript, updated)
    before_ms = _playback_duration_ms(transcript, rows_init, order_init)
    after_ms = _playback_duration_ms(transcript, rows_next, order_next)
    restored_seconds = (after_ms - before_ms) / 1000
    if restored_seconds > policy.max_restore_seconds:
        return (
            copy.deepcopy(selection),
            None,
            f"单次建议恢复总时长超限（{restored_seconds:g}s > max_restore_seconds={policy.max_restore_seconds:g}s），已转人工",
        )
    if policy.max_total_seconds is not None and after_ms / 1000 > policy.max_total_seconds:
        return (
            copy.deepcopy(selection),
            None,
            f"建议恢复后总时长超限（{after_ms / 1000:g}s > max_total_seconds={policy.max_total_seconds:g}s），已转人工",
        )

    changeset = new_changeset(
        f"语义反审最小捞回 {len(restore_ids)} 句 / {sum(len(v) for v in restore_cuts_by_seg.values())} 处词裁切",
        changes,
    )
    if new_order is not None:
        changeset["order_change"] = {"old": list(order_init or []), "new": list(new_order)}
    return updated, changeset, None


def _review_single_chunk(
    payload: dict[str, Any],
    *,
    chat_json_fn: Callable[[str, str], dict[str, Any]],
    system_prompt: str,
    format_retries: int,
) -> dict[str, Any]:
    base_user_prompt = json.dumps(payload, ensure_ascii=False)
    last_errors: list[str] = []

    for attempt in range(max(0, format_retries) + 1):
        user_msg = base_user_prompt
        if attempt > 0 and last_errors:
            user_msg = (
                base_user_prompt
                + "\n\n上次输出未通过确定性护栏校验，请严格修正以下错误并只输出合法 JSON：\n- "
                + "\n- ".join(last_errors)
            )
        raw = chat_json_fn(system_prompt, user_msg)
        cleaned, errors = validate_review_response(raw, payload)
        if cleaned is not None:
            return cleaned
        last_errors = errors

    raise ValueError("SEMANTIC_REVIEW_INVALID: " + "; ".join(last_errors))


def _chunk_selection(
    transcript: Transcript,
    selection: dict[str, Any],
    *,
    max_segments: int,
    overlap: int = 10,
) -> list[dict[str, Any]]:
    """长视频按连续播放选段分块，每块 <= max_segments，块间重叠 overlap 句。"""

    rows, order = _normalize_selection_rows(transcript, selection)
    if order is not None:
        selected_ids = list(order)
    else:
        selected_ids = [r["id"] for r in rows if r.get("checked")]

    if len(selected_ids) <= max_segments:
        return [selection]

    chunks: list[dict[str, Any]] = []
    step = max(1, max_segments - overlap)
    for start in range(0, len(selected_ids), step):
        sub_ids = selected_ids[start : start + max_segments]
        sub_set = set(sub_ids)
        sub_sel = copy.deepcopy(selection)
        if order is not None:
            sub_sel["order"] = sub_ids
        else:
            for r in sub_sel.get("rows") or []:
                if isinstance(r, dict):
                    r["checked"] = r.get("id") in sub_set
        chunks.append(sub_sel)
        if start + max_segments >= len(selected_ids):
            break
    return chunks


def _review_one_round(
    transcript: Transcript,
    selection: dict[str, Any],
    *,
    chat_json_fn: Callable[[str, str], dict[str, Any]],
    system_prompt: str,
    policy: SemanticReviewPolicy,
) -> tuple[dict[str, Any], dict[str, Any]]:
    full_payload = build_semantic_review_payload(
        transcript,
        selection,
        context_padding=policy.context_padding_segments,
    )
    if not full_payload["gaps"] and not full_payload["token_cuts"]:
        return {"verdict": "pass", "issues": [], "skipped_reason": "no_edits"}, full_payload

    sub_selections = _chunk_selection(
        transcript,
        selection,
        max_segments=policy.chunk_max_segments,
        overlap=10,
    )
    merged_issues: list[dict[str, Any]] = []
    seen_issue_keys: set[tuple[Any, ...]] = set()
    verdicts: list[str] = []
    reasons: list[str] = []

    for sub_sel in sub_selections:
        sub_payload = (
            full_payload
            if len(sub_selections) == 1
            else build_semantic_review_payload(
                transcript,
                sub_sel,
                context_padding=policy.context_padding_segments,
            )
        )
        if not sub_payload["gaps"] and not sub_payload["token_cuts"]:
            verdicts.append("pass")
            continue
        ans = _review_single_chunk(
            sub_payload,
            chat_json_fn=chat_json_fn,
            system_prompt=system_prompt,
            format_retries=policy.format_retries,
        )
        verdicts.append(ans["verdict"])
        if ans.get("reason"):
            reasons.append(str(ans["reason"]))
        for issue in ans.get("issues") or []:
            key = (
                issue["kind"],
                tuple(issue["evidence_segment_ids"]),
                tuple(issue["restore_segment_ids"]),
                tuple((c["segment_id"], c["cut_index"]) for c in issue["restore_token_cuts"]),
            )
            if key not in seen_issue_keys:
                seen_issue_keys.add(key)
                merged_issues.append(issue)

    if "manual" in verdicts:
        final_verdict = "manual"
    elif "repair" in verdicts:
        final_verdict = "repair"
    else:
        final_verdict = "pass"

    result: dict[str, Any] = {"verdict": final_verdict, "issues": merged_issues}
    if reasons:
        result["reason"] = "; ".join(reasons)
    return result, full_payload


def run_semantic_review(
    transcript: Transcript,
    selection: dict[str, Any],
    *,
    chat_json_fn: Callable[[str, str], dict[str, Any]],
    assemble_prompt_fn: Callable[[], str],
    auto_apply: bool = False,
    policy: SemanticReviewPolicy | None = None,
    max_total_seconds: float | None = None,
) -> dict[str, Any]:
    """执行独立语义反审。

    - auto_apply=False：单轮审查，不修改 selection，返回建议捞回清单；
    - auto_apply=True：最多迭代 policy.max_repairs 轮，直到 pass 或 manual；产出可撤回 changeset。
    - max_total_seconds：覆盖 policy 中的恢复后总播放时长上限。
    """

    pol = policy or SemanticReviewPolicy()
    if max_total_seconds is not None:
        pol = replace(pol, max_total_seconds=max_total_seconds)
    system_prompt = (
        str(assemble_prompt_fn())
        + "\n\n仅在缺主语、跨句断头，或核心原意被实质反转时建议最小恢复并返回 repair。"
        "请指出具体的接缝、受影响的语义以及恢复所需的最少原声。"
        "单纯让背景更丰满或过渡更圆顺不构成恢复理由。其他需要人工裁决的语义风险可返回 manual。"
    )
    cur_selection = copy.deepcopy(selection)

    # 无任何删减直接短路零费用通过
    initial_payload = build_semantic_review_payload(
        transcript,
        cur_selection,
        context_padding=pol.context_padding_segments,
    )
    if not initial_payload["gaps"] and not initial_payload["token_cuts"]:
        return {
            "verdict": "pass",
            "status": "pass",
            "issues": [],
            "skipped_reason": "no_edits",
            "rounds": 0,
            "auto_restored_ids": [],
            "changesets": [],
            "selection": cur_selection,
        }

    if not auto_apply:
        ans, _ = _review_one_round(
            transcript,
            cur_selection,
            chat_json_fn=chat_json_fn,
            system_prompt=system_prompt,
            policy=pol,
        )
        verdict = ans["verdict"]
        return {
            "verdict": verdict,
            "status": "pass" if verdict == "pass" else ("warn" if verdict == "repair" else "flagged"),
            "issues": ans["issues"],
            "reason": ans.get("reason"),
            "rounds": 1,
            "auto_restored_ids": [],
            "changesets": [],
            "selection": cur_selection,
        }

    changesets: list[dict[str, Any]] = []
    auto_restored_ids: list[str] = []
    last_issues: list[dict[str, Any]] = []
    last_verdict: SemanticVerdict = "pass"
    downgrade_reason: str | None = None
    rounds = 0

    for _round in range(pol.max_repairs + 1):
        rounds += 1
        ans, _ = _review_one_round(
            transcript,
            cur_selection,
            chat_json_fn=chat_json_fn,
            system_prompt=system_prompt,
            policy=pol,
        )
        last_verdict = ans["verdict"]
        last_issues = ans["issues"]

        if last_verdict == "pass":
            break
        if last_verdict == "manual":
            downgrade_reason = ans.get("reason") or "反审员判定需人工拍板"
            break
        # verdict == "repair"
        if rounds > pol.max_repairs:
            last_verdict = "manual"
            downgrade_reason = f"达到最大自动修复轮数（max_repairs={pol.max_repairs}）后仍有未消解风险，已转人工"
            break

        next_sel, changeset, manual_reason = apply_semantic_restores(
            transcript,
            cur_selection,
            last_issues,
            policy=pol,
        )
        if manual_reason is not None:
            last_verdict = "manual"
            downgrade_reason = manual_reason
            break

        cur_selection = next_sel
        if changeset is not None:
            changesets.append(changeset)
            for ch in changeset.get("changes") or []:
                if ch.get("field") == "checked" and ch.get("new") is True:
                    sid = str(ch["segment_id"])
                    if sid not in auto_restored_ids:
                        auto_restored_ids.append(sid)

    status = "pass" if last_verdict == "pass" else ("warn" if last_verdict == "repair" else "flagged")
    return {
        "verdict": last_verdict,
        "status": status,
        "issues": last_issues,
        "reason": downgrade_reason,
        "rounds": rounds,
        "auto_restored_ids": auto_restored_ids,
        "changesets": changesets,
        "selection": cur_selection,
    }


__all__ = [
    "SEMANTIC_ISSUE_KINDS",
    "SemanticIssueKind",
    "SemanticReviewPolicy",
    "SemanticVerdict",
    "apply_semantic_restores",
    "build_semantic_review_payload",
    "run_semantic_review",
    "validate_review_response",
]
