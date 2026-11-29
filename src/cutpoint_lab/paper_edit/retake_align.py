"""纯 stdlib difflib 多遍重读择优引擎（模式 A 有提词脚本 DP + 模式 B 无脚本重复检测）。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Literal

from ..contracts import atomic_write_json
from ..models import Transcript, TranscriptSegment
from ..quality.text_norm import canonical_text

_SCALE_FACTORS: tuple[float, ...] = (0.75, 0.85, 0.95, 1.0, 1.1, 1.2, 1.3)
_LEADING_FILLER_RE = re.compile(r"^(?:呃|嗯|那个|就是|然后|啊|哎|其实|那么|对吧|就是说)+")
_ENUM_MARKER_RE = re.compile(
    r"^(?:第[一二三四五六七八九十0-9]+(?:点|个|步|条|种|方面)?|首先|其次|再次|最后|一方面|另一方面|其一|其二|其三|[1-9][\.、\)）])"
)
_TERMINAL_PUNCT_RE = re.compile(r"[。！？!?；;]$")
_MD_LIST_PREFIX_RE = re.compile(r"^\s*(?:[-*+]\s+|\d+[\.、\)]\s+)")


@dataclass(frozen=True)
class ScriptLine:
    """解析后的单条提词器脚本行。"""

    id: str
    text: str
    normalized: str

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "text": self.text, "normalized": self.normalized}


@dataclass(frozen=True)
class TakeMatch:
    """模式 A 中单条脚本行对应的最优重读 take 及落选 take 列表。"""

    line_id: str
    status: Literal["ok", "low", "missing"]
    score: float
    segment_ids: list[str]
    token_spans: dict[str, tuple[int, int]]
    start_ms: int | None
    end_ms: int | None
    heard_text: str
    discarded_takes: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "line_id": self.line_id,
            "status": self.status,
            "score": round(self.score, 4),
            "segment_ids": list(self.segment_ids),
            "token_spans": {k: [v[0], v[1]] for k, v in self.token_spans.items()},
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "heard_text": self.heard_text,
            "discarded_takes": list(self.discarded_takes),
        }


@dataclass(frozen=True)
class RetakeCluster:
    """模式 B 中无脚本重复簇（保留最后念对的一遍，记录被取代的早先句子）。"""

    kept_segment_id: str
    dropped_segment_ids: list[str]
    kind: Literal["prefix_restart", "full_reread"]
    similarity: float
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "kept_segment_id": self.kept_segment_id,
            "dropped_segment_ids": list(self.dropped_segment_ids),
            "kind": self.kind,
            "similarity": round(self.similarity, 4),
            "reason": self.reason,
        }


def parse_script_lines(script_text_or_lines: str | list[dict[str, Any]] | dict[str, Any]) -> list[ScriptLine]:
    """解析 Markdown/纯文本或 JSON 结构的提词器脚本行。"""

    lines: list[ScriptLine] = []
    if isinstance(script_text_or_lines, dict):
        raw_items = script_text_or_lines.get("lines")
        if not isinstance(raw_items, list):
            raise ValueError("脚本 JSON 必须包含 lines 数组")
        script_text_or_lines = raw_items

    if isinstance(script_text_or_lines, list):
        for idx, item in enumerate(script_text_or_lines, start=1):
            if isinstance(item, str):
                text = item.strip()
                line_id = f"line_{idx:03d}"
            elif isinstance(item, dict):
                text = str(item.get("text") or "").strip()
                line_id = str(item.get("id") or f"line_{idx:03d}")
            else:
                continue
            norm = canonical_text(text)
            if norm:
                lines.append(ScriptLine(id=line_id, text=text, normalized=norm))
        return lines

    if not isinstance(script_text_or_lines, str):
        raise ValueError("script_text_or_lines 必须为字符串或列表")

    idx = 0
    for raw_line in script_text_or_lines.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        cleaned = _MD_LIST_PREFIX_RE.sub("", stripped).strip()
        norm = canonical_text(cleaned)
        if not norm:
            continue
        idx += 1
        lines.append(ScriptLine(id=f"line_{idx:03d}", text=cleaned, normalized=norm))
    return lines


@dataclass(frozen=True)
class _CharOrigin:
    seg_id: str
    token_index: int  # valid_tokens 下标，无 token 时为 -1
    start_ms: int
    end_ms: int
    raw_char: str


def _project_transcript_chars(transcript: Transcript) -> tuple[str, list[_CharOrigin], list[int]]:
    """将全片字幕投影到规范化字符流，保留每个字符回溯到 (segment_id, token_index, ms) 的指针。"""

    chars: list[str] = []
    origins: list[_CharOrigin] = []
    word_starts: list[int] = []

    for seg in transcript.segments:
        valid_tokens = seg.valid_tokens
        if valid_tokens:
            for tok_idx, tok in enumerate(valid_tokens):
                norm = canonical_text(tok.text)
                if not norm:
                    continue
                word_starts.append(len(chars))
                dur = max(1, tok.end_ms - tok.start_ms)
                n_ch = len(norm)
                for ci, ch in enumerate(norm):
                    cs = tok.start_ms + int(round(dur * ci / n_ch))
                    ce = tok.start_ms + int(round(dur * (ci + 1) / n_ch))
                    ce = max(cs + 1, ce)
                    chars.append(ch)
                    origins.append(
                        _CharOrigin(
                            seg_id=seg.id,
                            token_index=tok_idx,
                            start_ms=cs,
                            end_ms=ce,
                            raw_char=ch,
                        )
                    )
        else:
            norm = canonical_text(seg.text)
            if not norm:
                continue
            word_starts.append(len(chars))
            dur = max(1, seg.end_ms - seg.start_ms)
            n_ch = len(norm)
            for ci, ch in enumerate(norm):
                cs = seg.start_ms + int(round(dur * ci / n_ch))
                ce = seg.start_ms + int(round(dur * (ci + 1) / n_ch))
                ce = max(cs + 1, ce)
                chars.append(ch)
                origins.append(
                    _CharOrigin(
                        seg_id=seg.id,
                        token_index=-1,
                        start_ms=cs,
                        end_ms=ce,
                        raw_char=ch,
                    )
                )

    return "".join(chars), origins, word_starts


def _recall_candidates_for_line(
    full_text: str,
    word_starts: list[int],
    line_norm: str,
    *,
    min_score: float,
    max_candidates: int,
) -> list[tuple[int, int, float]]:
    """7 档多尺度滑窗 + SequenceMatcher 剪枝 + 非极大值抑制（NMS）召回候选 take。"""

    m = len(line_norm)
    n = len(full_text)
    if m == 0 or n == 0 or not word_starts:
        return []

    win_lengths = sorted({max(1, int(round(m * f))) for f in _SCALE_FACTORS})
    prune_th = max(0.35, min_score * 0.80)

    matcher = SequenceMatcher(autojunk=False)
    matcher.set_seq2(line_norm)

    raw_hits: list[tuple[float, int, int]] = []
    for start_pos in word_starts:
        if start_pos >= n:
            continue
        best_r = 0.0
        best_end = start_pos
        for wlen in win_lengths:
            end_pos = min(n, start_pos + wlen)
            if end_pos <= start_pos:
                continue
            sub = full_text[start_pos:end_pos]
            matcher.set_seq1(sub)
            if matcher.real_quick_ratio() < prune_th:
                continue
            if matcher.quick_ratio() < prune_th:
                continue
            r = matcher.ratio()
            if r > best_r:
                best_r = r
                best_end = end_pos
        if best_r >= prune_th:
            raw_hits.append((best_r, start_pos, best_end))

    # 非极大值抑制：按得分降序，非重叠区间入选
    raw_hits.sort(key=lambda item: (-item[0], item[1]))
    selected: list[tuple[int, int, float]] = []
    for score, a, b in raw_hits:
        if any(not (b <= sa or a >= sb) for sa, sb, _ in selected):
            continue
        selected.append((a, b, score))
        if len(selected) >= max_candidates:
            break

    # 按起始位置升序排列，便于 DP 中 k 递增奖励靠后的完整重读
    selected.sort(key=lambda item: item[0])
    return selected


def _tighten_span(full_text: str, a: int, b: int, line_norm: str) -> tuple[int, int]:
    """用 MatchingBlocks 将候选窗口收紧到首尾真实匹配字符区间。"""

    sub = full_text[a:b]
    blocks = [
        blk
        for blk in SequenceMatcher(None, sub, line_norm, autojunk=False).get_matching_blocks()
        if blk.size > 0
    ]
    if not blocks:
        return a, b
    a0 = a + blocks[0].a
    b0 = a + blocks[-1].a + blocks[-1].size
    return (a0, b0) if b0 > a0 else (a, b)


def _describe_span(
    origins: list[_CharOrigin],
    segments_by_id: dict[str, TranscriptSegment],
    a: int,
    b: int,
) -> tuple[list[str], dict[str, tuple[int, int]], int | None, int | None, str]:
    """将字符区间 [a, b) 映射回 segment_ids、逐句 token_spans、毫秒起止与实际口播文本。"""

    if b <= a or a < 0 or b > len(origins):
        return [], {}, None, None, ""

    seg_order: list[str] = []
    seg_tok_bounds: dict[str, list[int]] = {}
    for pos in range(a, b):
        ori = origins[pos]
        if ori.seg_id not in seg_tok_bounds:
            seg_order.append(ori.seg_id)
            seg_tok_bounds[ori.seg_id] = []
        if ori.token_index >= 0:
            seg_tok_bounds[ori.seg_id].append(ori.token_index)

    token_spans: dict[str, tuple[int, int]] = {}
    heard_pieces: list[str] = []
    for seg_id in seg_order:
        seg = segments_by_id[seg_id]
        idxs = seg_tok_bounds[seg_id]
        valid = seg.valid_tokens
        if idxs and valid:
            lo = min(idxs)
            hi = max(idxs)
            token_spans[seg_id] = (lo, hi)
            heard_pieces.append("".join(tok.text for tok in valid[lo : hi + 1]))
        else:
            heard_pieces.append(seg.text)

    start_ms = origins[a].start_ms
    end_ms = origins[b - 1].end_ms
    return seg_order, token_spans, start_ms, end_ms, "".join(heard_pieces)


def align_retakes_with_script(
    transcript: Transcript,
    script_text_or_lines: str | list[dict[str, Any]] | dict[str, Any],
    *,
    min_score: float = 0.60,
    later_bonus: float = 0.06,
    max_candidates_per_line: int = 6,
) -> dict[str, Any]:
    """模式 A（有提词器脚本）：纯 stdlib difflib + NMS + 单调 DP，偏好靠后完整重读。

    返回 {"edl": {"order": [...], "rows": [...]}, "report": {...}, "decisions": {...}}。
    """

    script_lines = parse_script_lines(script_text_or_lines)
    if not script_lines:
        raise ValueError("提词器脚本为空，无法执行重读对齐")

    full_text, origins, word_starts = _project_transcript_chars(transcript)
    segments_by_id = {seg.id: seg for seg in transcript.segments}

    # Step 1：为每条脚本行召回多遍重读候选（按出现顺序升序）
    all_cands: list[list[tuple[int, int, float]]] = []
    eligible_cands: list[list[tuple[int, int, float, int]]] = []
    for line in script_lines:
        cands = _recall_candidates_for_line(
            full_text,
            word_starts,
            line.normalized,
            min_score=min_score,
            max_candidates=max_candidates_per_line,
        )
        all_cands.append(cands)
        # 仅保留 >= min_score 的合格候选参与 DP 得分；k 为在合格候选中的顺序（奖励靠后完整重读）
        passing = [(a, b, r, k) for k, (a, b, r) in enumerate([c for c in cands if c[2] >= min_score])]
        eligible_cands.append(passing)

    # Step 2：全局单调动态规划 choose_takes（允许跳过漏念句，保持严格时间前进）
    n_lines = len(script_lines)
    dp_score: list[list[float]] = []
    dp_prev: list[list[tuple[int, int] | None]] = []

    for i in range(n_lines):
        row_scores: list[float] = []
        row_prevs: list[tuple[int, int] | None] = []
        for k, (a_k, _b_k, r_k, rank_k) in enumerate(eligible_cands[i]):
            gain = r_k + later_bonus * rank_k
            best_total = gain
            best_back: tuple[int, int] | None = None
            for p in range(i):
                for m_idx, (_pa, pb, _pr, _prank) in enumerate(eligible_cands[p]):
                    if a_k >= pb - 1:
                        cand_total = dp_score[p][m_idx] + gain
                        if cand_total > best_total:
                            best_total = cand_total
                            best_back = (p, m_idx)
            row_scores.append(best_total)
            row_prevs.append(best_back)
        dp_score.append(row_scores)
        dp_prev.append(row_prevs)

    # 回溯全局最优选择
    best_end_score = -1.0
    best_end_state: tuple[int, int] | None = None
    for i in range(n_lines):
        for k, sc in enumerate(dp_score[i]):
            if sc > best_end_score:
                best_end_score = sc
                best_end_state = (i, k)

    chosen_idx: dict[int, int] = {}
    cur = best_end_state
    while cur is not None:
        ci, ck = cur
        chosen_idx[ci] = ck
        cur = dp_prev[ci][ck]

    # Step 3：精确收紧边界，构造 TakeMatch、discarded_takes 与标准可回退 EDL
    matches: list[TakeMatch] = []
    review_needed: list[dict[str, Any]] = []
    kept_tokens_by_seg: dict[str, set[int]] = {}
    kept_seg_order: list[str] = []

    for i, line in enumerate(script_lines):
        if i in chosen_idx:
            a, b, r, _rank = eligible_cands[i][chosen_idx[i]]
            a0, b0 = _tighten_span(full_text, a, b, line.normalized)
            seg_ids, tok_spans, s_ms, e_ms, heard = _describe_span(origins, segments_by_id, a0, b0)

            discarded: list[dict[str, Any]] = []
            for ca, cb, cr in all_cands[i]:
                if ca == a and cb == b:
                    continue
                d_sids, _d_spans, d_s, d_e, d_heard = _describe_span(origins, segments_by_id, ca, cb)
                discarded.append(
                    {
                        "start_ms": d_s,
                        "end_ms": d_e,
                        "score": round(cr, 4),
                        "segment_ids": d_sids,
                        "heard_text": d_heard,
                    }
                )

            for sid in seg_ids:
                if sid not in kept_tokens_by_seg:
                    kept_seg_order.append(sid)
                    kept_tokens_by_seg[sid] = set()
                if sid in tok_spans:
                    lo, hi = tok_spans[sid]
                    kept_tokens_by_seg[sid].update(range(lo, hi + 1))

            matches.append(
                TakeMatch(
                    line_id=line.id,
                    status="ok",
                    score=r,
                    segment_ids=seg_ids,
                    token_spans=tok_spans,
                    start_ms=s_ms,
                    end_ms=e_ms,
                    heard_text=heard,
                    discarded_takes=discarded,
                )
            )
        else:
            # 未进入最优序列：检查是否有低于 min_score 的弱候选
            best_low = max(all_cands[i], key=lambda item: item[2], default=None)
            status: Literal["low", "missing"] = "low" if best_low is not None else "missing"
            low_score = best_low[2] if best_low is not None else 0.0
            discarded = []
            for ca, cb, cr in all_cands[i]:
                d_sids, _d_spans, d_s, d_e, d_heard = _describe_span(origins, segments_by_id, ca, cb)
                discarded.append(
                    {
                        "start_ms": d_s,
                        "end_ms": d_e,
                        "score": round(cr, 4),
                        "segment_ids": d_sids,
                        "heard_text": d_heard,
                    }
                )
            tm = TakeMatch(
                line_id=line.id,
                status=status,
                score=low_score,
                segment_ids=[],
                token_spans={},
                start_ms=None,
                end_ms=None,
                heard_text="",
                discarded_takes=discarded,
            )
            matches.append(tm)
            review_needed.append(
                {
                    "line_id": line.id,
                    "script_text": line.text,
                    "status": status,
                    "best_score": round(low_score, 4),
                }
            )

    # 构造兼容 cutpoint_lab 原生 rows[].trim / rows[].cuts 的 selection.json (EDL)
    rows: list[dict[str, Any]] = []
    decisions: dict[str, dict[str, Any]] = {}
    kept_set = set(kept_seg_order)

    for seg in transcript.segments:
        if seg.id not in kept_set:
            rows.append({"id": seg.id, "checked": False})
            decisions[seg.id] = {
                "action": "drop",
                "reason": "重读择优（有脚本）：非最优重读片段或脚本外内容",
            }
            continue

        row: dict[str, Any] = {"id": seg.id, "checked": True}
        valid_tokens = seg.valid_tokens
        kept_idxs = sorted(kept_tokens_by_seg.get(seg.id) or set())
        if valid_tokens and kept_idxs:
            n_tok = len(valid_tokens)
            lo = kept_idxs[0]
            hi = kept_idxs[-1]
            if lo > 0 or hi < n_tok - 1:
                row["trim"] = {"start_token": lo, "end_token": hi}
            # 若区间内还有被跳过的词，转换为原生 cuts 区间
            kept_idx_set = set(kept_idxs)
            cuts: list[dict[str, int]] = []
            cut_start: int | None = None
            for ti in range(lo, hi + 1):
                if ti not in kept_idx_set:
                    if cut_start is None:
                        cut_start = ti
                elif cut_start is not None:
                    cuts.append({"start_token": cut_start, "end_token": ti - 1})
                    cut_start = None
            if cut_start is not None:
                cuts.append({"start_token": cut_start, "end_token": hi})
            if cuts:
                row["cuts"] = cuts
        rows.append(row)
        decisions[seg.id] = {"action": "keep", "reason": "重读择优（有脚本）：命中脚本最优 take"}

    edl: dict[str, Any] = {
        "order": kept_seg_order,
        "rows": rows,
        "decisions": decisions,
    }
    report: dict[str, Any] = {
        "schema_version": "talkcut.retake_report/v1",
        "mode": "script",
        "min_score": min_score,
        "later_bonus": later_bonus,
        "line_count": len(script_lines),
        "matched_count": sum(1 for m in matches if m.status == "ok"),
        "missing_count": sum(1 for m in matches if m.status == "missing"),
        "low_count": sum(1 for m in matches if m.status == "low"),
        "discarded_takes_count": sum(len(m.discarded_takes) for m in matches),
        "matches": [m.to_dict() for m in matches],
        "review_needed": review_needed,
    }
    return {"edl": edl, "report": report, "decisions": decisions}


def _strip_leading_fillers(norm_text: str) -> str:
    stripped = _LEADING_FILLER_RE.sub("", norm_text)
    return stripped or norm_text


def _extract_enum_marker(raw_text: str) -> str | None:
    cleaned = raw_text.strip()
    m = _ENUM_MARKER_RE.match(cleaned)
    return m.group(0) if m else None


def detect_scriptless_retakes(
    transcript: Transcript,
    *,
    lookahead_segments: int = 5,
    max_window_ms: int = 25_000,
    full_similarity_threshold: float = 0.72,
    prefix_similarity_threshold: float = 0.75,
    min_prefix_chars: int = 4,
) -> dict[str, Any]:
    """模式 B（无脚本口播）：自动识别起句重来与整句重念簇，保留最后念对的一遍。

    内建三重排错护栏：不同说话人绝不互删、序号排比句不被误删、过短叹词跳过。
    """

    segments = list(transcript.segments)
    n = len(segments)

    norm_texts = [canonical_text(seg.text) for seg in segments]
    core_texts = [_strip_leading_fillers(t) for t in norm_texts]
    enum_markers = [_extract_enum_marker(seg.text) for seg in segments]

    # replaced_by[i] = (j, kind, similarity)
    replaced_by: dict[int, tuple[int, Literal["prefix_restart", "full_reread"], float]] = {}

    for i in range(n):
        core_i = core_texts[i]
        if len(core_i) < min_prefix_chars:
            continue
        seg_i = segments[i]
        enum_i = enum_markers[i]
        has_terminal_i = bool(_TERMINAL_PUNCT_RE.search(seg_i.text.strip()))

        max_j = min(n, i + 1 + max(1, lookahead_segments))
        for j in range(i + 1, max_j):
            seg_j = segments[j]
            if seg_j.start_ms - seg_i.end_ms > max_window_ms:
                break

            # 护栏 1：不同说话人绝不判为重读（防误删访谈复述确认）
            if (
                seg_i.speaker_id is not None
                and seg_j.speaker_id is not None
                and seg_i.speaker_id != seg_j.speaker_id
            ):
                continue

            core_j = core_texts[j]
            if len(core_j) < min_prefix_chars:
                continue

            # 护栏 2：刻意排比 / 列举句（如 第一点... 第二点...、首先... 其次...）序号不同绝不误删
            enum_j = enum_markers[j]
            if enum_i is not None and enum_j is not None and enum_i != enum_j:
                continue

            # 规则 2（整句重念 full_reread）
            full_ratio = SequenceMatcher(None, core_i, core_j, autojunk=False).ratio()
            if full_ratio >= full_similarity_threshold:
                replaced_by[i] = (j, "full_reread", full_ratio)
                break

            # 规则 1（起句重来 prefix_restart）
            if len(core_j) >= len(core_i) and (len(core_i) <= 16 or not has_terminal_i):
                prefix_len = max(len(core_i), int(round(len(core_i) * 1.25)))
                prefix_j = core_j[:prefix_len]
                prefix_ratio = SequenceMatcher(None, core_i, prefix_j, autojunk=False).ratio()
                if prefix_ratio >= prefix_similarity_threshold:
                    replaced_by[i] = (j, "prefix_restart", prefix_ratio)
                    break

    # 传递闭包成簇：S1 -> S2 -> S3 归入同一个以 S3 为 kept 的簇
    cluster_members: dict[int, list[tuple[int, Literal["prefix_restart", "full_reread"], float]]] = {}
    for i in sorted(replaced_by):
        cur = i
        kind_first = replaced_by[i][1]
        sim_first = replaced_by[i][2]
        visited = {cur}
        while cur in replaced_by:
            nxt = replaced_by[cur][0]
            if nxt in visited:
                break
            visited.add(nxt)
            cur = nxt
        cluster_members.setdefault(cur, []).append((i, kind_first, sim_first))

    clusters: list[RetakeCluster] = []
    dropped_reasons: dict[str, str] = {}
    for kept_idx in sorted(cluster_members):
        kept_seg = segments[kept_idx]
        items = cluster_members[kept_idx]
        dropped_ids = [segments[idx].id for idx, _, _ in items]
        best_sim = max(sim for _, _, sim in items)
        # 若簇内含整句重念则标 full_reread，否则标 prefix_restart
        cluster_kind: Literal["prefix_restart", "full_reread"] = (
            "full_reread" if any(k == "full_reread" for _, k, _ in items) else "prefix_restart"
        )
        reason = f"重读择优：已被后续句 {kept_seg.id} 替代（相似度 {best_sim:.2f}）"
        clusters.append(
            RetakeCluster(
                kept_segment_id=kept_seg.id,
                dropped_segment_ids=dropped_ids,
                kind=cluster_kind,
                similarity=best_sim,
                reason=reason,
            )
        )
        for idx, _k, sim in items:
            dropped_reasons[segments[idx].id] = (
                f"重读择优：已被后续句 {kept_seg.id} 替代（相似度 {sim:.2f}）"
            )

    rows: list[dict[str, Any]] = []
    decisions: dict[str, dict[str, Any]] = {}
    for seg in segments:
        if seg.id in dropped_reasons:
            rows.append({"id": seg.id, "checked": False})
            decisions[seg.id] = {"action": "drop", "reason": dropped_reasons[seg.id]}
        else:
            rows.append({"id": seg.id, "checked": True})
            decisions[seg.id] = {"action": "keep", "reason": "保留"}

    edl = {"rows": rows, "decisions": decisions}
    report = {
        "schema_version": "talkcut.retake_report/v1",
        "mode": "scriptless",
        "segment_count": n,
        "cluster_count": len(clusters),
        "dropped_count": len(dropped_reasons),
        "clusters": [c.to_dict() for c in clusters],
    }
    return {
        "edl": edl,
        "clusters": clusters,
        "decisions": decisions,
        "report": report,
    }


def write_retake_report(report: dict[str, Any], output_path: str | Path) -> Path:
    """原子落盘 retake_report.json。"""

    return atomic_write_json(output_path, report)


__all__ = [
    "RetakeCluster",
    "ScriptLine",
    "TakeMatch",
    "align_retakes_with_script",
    "detect_scriptless_retakes",
    "parse_script_lines",
    "write_retake_report",
]
