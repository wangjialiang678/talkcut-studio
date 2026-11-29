from __future__ import annotations

import hashlib
import math
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    from .palette import parse_hex_color, parse_rgba_color
    from .plate import LayoutSpec, compute_chapter_segments, find_system_font, resolve_layout
except ImportError:
    from palette import parse_hex_color, parse_rgba_color  # type: ignore[no-redef]
    from plate import LayoutSpec, compute_chapter_segments, find_system_font, resolve_layout  # type: ignore[no-redef]


# 行首避头禁则 & 行尾避尾禁则（严格对齐 03-polish-motion-sfx-cover.md §1.5.1）
HEAD_FORBIDDEN: frozenset[str] = frozenset("，。！？；：、）】》”’」』,.!?;:)]}")
TAIL_FORBIDDEN: frozenset[str] = frozenset("（【《“‘「『([{")
CLAUSE_PAUSE_CHARS: frozenset[str] = frozenset("，、；：—。！？,;: ")

_LATIN_TOKEN_RE = re.compile(r"[A-Za-z0-9._+\-/%]")
_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]")
_NUMBER_TOKEN_RE = re.compile(r"\d+(?:\.\d+)?%?")
_SRT_TIME_RE = re.compile(
    r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d{1,2}):(\d{2}):(\d{2})[,.](\d{3})"
)


class ChapterLabelOverflowError(ValueError):
    """章节短标题在降到最小 21px 字号后仍超出分段宽度时抛出。"""

    code = "CHAPTER_LABEL_OVERFLOW"

    def __init__(self, label: str, measured_w: float, max_w: int) -> None:
        self.label = label
        self.measured_w = round(measured_w, 1)
        self.max_w = max_w
        super().__init__(
            f"{self.code}: 章节标签 {label!r} 在最小 21px 字号下宽度 {self.measured_w}px "
            f"超过允许宽度 {max_w}px，请精简章节短标题（建议 ≤6 汉字）"
        )


def is_latin_token_char(ch: str) -> bool:
    """判断字符是否属于需原子保护的英文/数字/版本号/百分比单元。"""

    return bool(ch and _LATIN_TOKEN_RE.match(ch))


def is_cjk_char(ch: str) -> bool:
    return bool(ch and _CJK_RE.match(ch))


def sanitize_ass_text(text: str) -> str:
    """强制清洗 ASS 控制字符（{ } \\ 与换行），防止字幕文本注入或破坏渲染。"""

    cleaned = str(text or "")
    cleaned = cleaned.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    # 移除或替换破坏 ASS override tag 的裸控制符
    cleaned = cleaned.replace("{", "（").replace("}", "）").replace("\\", "/")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def hex_to_ass_bgr(color: str | Sequence[int], *, include_alpha: bool = False, alpha_override: int | None = None) -> str:
    """将颜色转换为 ASS BGR 格式。

    - override tag（include_alpha=False）：`&HBBGGRR&`
    - Style 颜色（include_alpha=True）：`&HAABBGGRR`（ASS 中 AA=00 全不透明，FF 全透明！）
    """

    r, g, b, a = parse_rgba_color(color)
    if include_alpha:
        eff_a = a if alpha_override is None else max(0, min(255, int(alpha_override)))
        ass_alpha = 255 - eff_a
        return f"&H{ass_alpha:02X}{b:02X}{g:02X}{r:02X}"
    return f"&H{b:02X}{g:02X}{r:02X}&"


def format_ass_time(ms: int) -> str:
    """将毫秒转换为 ASS 时间戳格式 `H:MM:SS.cc`（百分秒）。"""

    total_cs = max(0, int(round(max(0, int(ms)) / 10.0)))
    cs = total_cs % 100
    total_s = total_cs // 100
    sec = total_s % 60
    total_m = total_s // 60
    minute = total_m % 60
    hour = total_m // 60
    return f"{hour}:{minute:02d}:{sec:02d}.{cs:02d}"


class TextMeasurer:
    """像素级真实文本测宽器：优先使用 PIL ImageFont.truetype().getlength()，缺 Pillow 时平滑回退标定估算。"""

    def __init__(self, font_path: str | Path | None = None) -> None:
        self.font_path: Path | None = find_system_font(font_path)
        self._font_cache: dict[int, Any] = {}
        self.backend: str = self._detect_backend()

    def _detect_backend(self) -> str:
        try:
            from PIL import ImageFont  # noqa: F401

            if self.font_path is not None and self.font_path.is_file():
                return "pil_truetype"
            return "pil_default"
        except ImportError:
            return "heuristic"

    def _get_font(self, size: int) -> Any | None:
        sz = max(8, int(size))
        if sz in self._font_cache:
            return self._font_cache[sz]
        try:
            from PIL import ImageFont

            if self.font_path is not None and self.font_path.is_file():
                font = ImageFont.truetype(str(self.font_path), size=sz)
            else:
                font = ImageFont.load_default(size=sz)
            self._font_cache[sz] = font
            return font
        except Exception:
            return None

    def measure(self, text: str, size: int) -> float:
        """测量单行字符串在指定字号下的真实像素宽度。"""

        if not text:
            return 0.0
        font = self._get_font(size)
        if font is not None:
            return float(font.getlength(text))

        # 标定纯 Python 回退测宽（无 Pillow 环境纯逻辑单测用）
        width = 0.0
        for ch in text:
            if ch == " ":
                width += size * 0.30
            elif is_cjk_char(ch) or ch in "，。！？；：、（）【】《》“”‘’「」『』—…":
                width += size * 1.00
            elif ch in "ilI1.,!|':;":
                width += size * 0.32
            elif ch in "MWmw@#%&":
                width += size * 0.82
            elif ch.isupper():
                width += size * 0.66
            else:
                width += size * 0.56
        return width


def find_best_split(
    text: str,
    measurer: TextMeasurer,
    font_size: int,
    max_width: int,
) -> tuple[int | None, int]:
    """像素级双行最优断句求解器（对齐 03-polish-motion-sfx-cover.md §1.5.1）。

    返回 `(split_idx, scale_pct)`:
    - `split_idx is None`: 单行即可完整容纳，无需断行；
    - `scale_pct`: 行级微缩百分比（默认 100；轻微超宽 ≤14% 返回 90；极端超宽按比例兜底防溢屏）。
    """

    total_w = measurer.measure(text, font_size)
    if total_w <= max_width or len(text) < 2:
        return None, 100

    best_idx: int | None = None
    best_cost = float("inf")
    best_max_w = float("inf")

    for i in range(1, len(text)):
        left_ch = text[i - 1]
        right_ch = text[i]

        # 硬约束 1：英文/数字/版本号/百分比原子保护
        if is_latin_token_char(left_ch) and is_latin_token_char(right_ch):
            continue
        # 硬约束 2：行首避头禁则
        if right_ch in HEAD_FORBIDDEN:
            continue
        # 硬约束 3：行尾避尾禁则
        if left_ch in TAIL_FORBIDDEN:
            continue

        left_str = text[:i].rstrip()
        right_str = text[i:].lstrip()
        if not left_str or not right_str:
            continue

        w_left = measurer.measure(left_str, font_size)
        w_right = measurer.measure(right_str, font_size)
        max_line_w = max(w_left, w_right)

        if left_ch in CLAUSE_PAUSE_CHARS or right_ch == " ":
            factor = 0.82
        elif is_cjk_char(left_ch) != is_cjk_char(right_ch):
            factor = 0.92
        else:
            factor = 1.00

        cost = max_line_w * factor + 0.15 * abs(w_left - w_right)
        if cost < best_cost:
            best_cost = cost
            best_idx = i
            best_max_w = max_line_w

    # 若字符串全为不可拆的连续拉丁长词（极罕见），退回微缩单行而不强拆单词
    if best_idx is None:
        if total_w <= max_width:
            return None, 100
        ratio = total_w / max(1.0, float(max_width))
        if ratio <= 1.14:
            return None, 90
        return None, max(68, int(math.floor(max_width / total_w * 100)))

    if best_max_w <= max_width:
        return best_idx, 100
    if best_max_w <= max_width * 1.14:
        return best_idx, 90
    return best_idx, max(72, int(math.floor(max_width / best_max_w * 100)))


def _split_cue_once(
    cue: dict[str, Any],
    measurer: TextMeasurer,
    font_size: int,
    warnings: list[str],
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """将超过两行容量的长 cue 拆为 2 条时间严格连续（cue1.end_ms == cue2.start_ms）的子 cue。"""

    text = str(cue.get("text", "")).strip()
    start_ms = int(cue["start_ms"])
    end_ms = int(cue["end_ms"])
    if len(text) < 4 or end_ms - start_ms < 240:
        return None

    tokens = cue.get("tokens")
    if isinstance(tokens, list) and len(tokens) >= 2:
        # 寻找最接近中点且优先在标点或停顿 >= 80ms 处的 token 边界
        total_chars = sum(len(str(tok.get("text", ""))) for tok in tokens)
        if total_chars >= 2:
            best_k: int | None = None
            best_score = float("inf")
            acc = 0
            for k in range(1, len(tokens)):
                prev_tok = tokens[k - 1]
                cur_tok = tokens[k]
                prev_text = str(prev_tok.get("text", ""))
                cur_text = str(cur_tok.get("text", ""))
                acc += len(prev_text)
                if prev_text and cur_text:
                    if is_latin_token_char(prev_text[-1]) and is_latin_token_char(cur_text[0]):
                        continue
                    if cur_text[0] in HEAD_FORBIDDEN or prev_text[-1] in TAIL_FORBIDDEN:
                        continue
                dist_ratio = abs(acc / total_chars - 0.5)
                gap_ms = int(cur_tok.get("start_ms", start_ms)) - int(prev_tok.get("end_ms", start_ms))
                bonus = 0.0
                if prev_text and prev_text[-1] in CLAUSE_PAUSE_CHARS:
                    bonus -= 0.18
                if gap_ms >= 80:
                    bonus -= 0.14
                score = dist_ratio + bonus
                if score < best_score:
                    best_score = score
                    best_k = k

            if best_k is not None:
                left_toks = tokens[:best_k]
                right_toks = tokens[best_k:]
                left_text = "".join(str(t.get("text", "")) for t in left_toks).strip()
                right_text = "".join(str(t.get("text", "")) for t in right_toks).strip()
                if left_text and right_text:
                    mid_ms = int(left_toks[-1].get("end_ms", (start_ms + end_ms) // 2))
                    next_start = int(right_toks[0].get("start_ms", mid_ms))
                    split_ms = max(start_ms + 100, min(end_ms - 100, (mid_ms + next_start) // 2))
                    cue1 = {
                        **cue,
                        "id": f"{cue.get('id', 'seg')}_a",
                        "start_ms": start_ms,
                        "end_ms": split_ms,
                        "text": left_text,
                        "tokens": left_toks,
                    }
                    cue2 = {
                        **cue,
                        "id": f"{cue.get('id', 'seg')}_b",
                        "start_ms": split_ms,
                        "end_ms": end_ms,
                        "text": right_text,
                        "tokens": right_toks,
                    }
                    return cue1, cue2

    # 无词级时间戳（如外部纯 SRT）：按字符比例寻找合法切点
    if "WARN: caption_auto_split_no_tokens" not in warnings:
        warnings.append("WARN: caption_auto_split_no_tokens")
    mid_idx = len(text) // 2
    split_idx: int | None = None
    best_dist = float("inf")
    for i in range(1, len(text)):
        if is_latin_token_char(text[i - 1]) and is_latin_token_char(text[i]):
            continue
        if text[i] in HEAD_FORBIDDEN or text[i - 1] in TAIL_FORBIDDEN:
            continue
        bonus = -2.5 if text[i - 1] in CLAUSE_PAUSE_CHARS else 0.0
        dist = abs(i - mid_idx) + bonus
        if dist < best_dist:
            best_dist = dist
            split_idx = i

    if split_idx is None:
        return None

    left_text = text[:split_idx].strip()
    right_text = text[split_idx:].strip()
    if not left_text or not right_text:
        return None

    ratio = len(left_text) / max(1, len(left_text) + len(right_text))
    split_ms = start_ms + int(round((end_ms - start_ms) * ratio))
    split_ms = max(start_ms + 100, min(end_ms - 100, split_ms))
    cue1 = {**cue, "id": f"{cue.get('id', 'seg')}_a", "start_ms": start_ms, "end_ms": split_ms, "text": left_text, "tokens": []}
    cue2 = {**cue, "id": f"{cue.get('id', 'seg')}_b", "start_ms": split_ms, "end_ms": end_ms, "text": right_text, "tokens": []}
    return cue1, cue2


def split_long_cue(
    cue: dict[str, Any],
    measurer: TextMeasurer,
    font_size: int,
    max_width: int,
    warnings: list[str],
    *,
    _depth: int = 0,
) -> list[dict[str, Any]]:
    """递归拆分像素宽度超过 1.92 * max_width 的超长字幕 cue。"""

    text = sanitize_ass_text(str(cue.get("text", "")))
    normalized = {**cue, "text": text}
    if _depth >= 3 or measurer.measure(text, font_size) <= 1.92 * max_width:
        return [normalized]

    pair = _split_cue_once(normalized, measurer, font_size, warnings)
    if pair is None:
        return [normalized]
    c1, c2 = pair
    return (
        split_long_cue(c1, measurer, font_size, max_width, warnings, _depth=_depth + 1)
        + split_long_cue(c2, measurer, font_size, max_width, warnings, _depth=_depth + 1)
    )


def merge_suppress_ranges(ranges: Sequence[Sequence[int] | Mapping[str, Any]]) -> list[tuple[int, int]]:
    """归一化并合并 Track B 字幕挖空时间区间 [(start_ms, end_ms), ...]。"""

    intervals: list[tuple[int, int]] = []
    for item in ranges:
        if isinstance(item, Mapping):
            s = int(item.get("start_ms", 0))
            e = int(item.get("end_ms", 0))
        else:
            s, e = int(item[0]), int(item[1])
        if e > s:
            intervals.append((max(0, s), e))
    if not intervals:
        return []
    intervals.sort()
    merged: list[tuple[int, int]] = [intervals[0]]
    for s, e in intervals[1:]:
        ps, pe = merged[-1]
        if s <= pe:
            merged[-1] = (ps, max(pe, e))
        else:
            merged.append((s, e))
    return merged


def apply_suppress_ranges(
    segments: Sequence[dict[str, Any]],
    suppress_ranges: Sequence[Sequence[int] | Mapping[str, Any]],
    *,
    min_sliver_ms: int = 120,
) -> tuple[list[dict[str, Any]], int]:
    """对 Track A 字幕列表执行 Track B `suppress_ranges` 挖空，杜绝双字幕重影。

    返回 `(surviving_segments, suppressed_or_trimmed_count)`。
    """

    merged = merge_suppress_ranges(suppress_ranges)
    if not merged:
        return [dict(s) for s in segments], 0

    result: list[dict[str, Any]] = []
    affected = 0

    for seg in segments:
        s0 = int(seg["start_ms"])
        e0 = int(seg["end_ms"])
        if e0 <= s0:
            continue

        pieces: list[tuple[int, int]] = [(s0, e0)]
        touched = False
        for sup_s, sup_e in merged:
            next_pieces: list[tuple[int, int]] = []
            for ps, pe in pieces:
                if sup_e <= ps or sup_s >= pe:
                    next_pieces.append((ps, pe))
                else:
                    touched = True
                    if ps < sup_s:
                        next_pieces.append((ps, sup_s))
                    if sup_e < pe:
                        next_pieces.append((sup_e, pe))
            pieces = next_pieces
            if not pieces:
                break

        if touched:
            affected += 1

        tokens = seg.get("tokens")
        has_tokens = isinstance(tokens, list) and len(tokens) > 0

        for idx, (ps, pe) in enumerate(pieces):
            if pe - ps < min_sliver_ms:
                continue
            if not touched:
                result.append(dict(seg))
            else:
                sub_tokens = (
                    [
                        t
                        for t in tokens
                        if int(t.get("end_ms", 0)) > ps and int(t.get("start_ms", 0)) < pe
                    ]
                    if has_tokens
                    else []
                )
                sub_text = "".join(str(t.get("text", "")) for t in sub_tokens).strip() if sub_tokens else str(seg.get("text", ""))
                if not sub_text.strip():
                    continue
                result.append(
                    {
                        **seg,
                        "id": f"{seg.get('id', 'seg')}_sup{idx}",
                        "start_ms": ps,
                        "end_ms": pe,
                        "text": sub_text,
                        "tokens": sub_tokens,
                    }
                )

    return result, affected


def _find_non_overlapping_spans(
    text: str,
    terms: Sequence[tuple[str, str]],
) -> list[tuple[int, int, str]]:
    """最长优先非重叠关键词区间匹配，返回有序 [(start, end, ass_color), ...]。"""

    cleaned_terms = [(sanitize_ass_text(t), col) for t, col in terms if sanitize_ass_text(t)]
    cleaned_terms.sort(key=lambda item: len(item[0]), reverse=True)

    spans: list[tuple[int, int, str]] = []
    occupied = [False] * len(text)

    for term, col in cleaned_terms:
        search_from = 0
        while search_from < len(text):
            pos = text.find(term, search_from)
            if pos < 0:
                break
            end = pos + len(term)
            if not any(occupied[pos:end]):
                for k in range(pos, end):
                    occupied[k] = True
                spans.append((pos, end, col))
            search_from = end

    spans.sort(key=lambda s: s[0])
    return spans


def inject_highlights_across_newline(
    text: str,
    split_idx: int | None,
    terms: Sequence[tuple[str, str]],
    base_ass_color: str,
    *,
    base_scale_pct: int = 100,
) -> tuple[str, list[str]]:
    """跨 \\N 安全多词高亮注入（对齐 03-polish-motion-sfx-cover.md §1.5.2）。

    高亮词施加 `\\c<hl>\\fscx<106%>\\fscy<106%>`，闭合精准复位颜色与缩放，绝不污染同行后续文字。
    """

    spans = _find_non_overlapping_spans(text, terms)
    matched_terms = [text[a:b] for a, b, _ in spans]

    # 切分跨越 split_idx 的高亮区间
    split_spans: list[tuple[int, int, str]] = []
    for a, b, col in spans:
        if split_idx is not None and a < split_idx < b:
            split_spans.append((a, split_idx, col))
            split_spans.append((split_idx, b, col))
        else:
            split_spans.append((a, b, col))

    hl_scale = int(round(base_scale_pct * 1.06))

    def _render_slice(slice_start: int, slice_end: int) -> str:
        out_parts: list[str] = []
        cursor = slice_start
        for a, b, col in split_spans:
            if b <= slice_start or a >= slice_end:
                continue
            sa = max(a, slice_start)
            sb = min(b, slice_end)
            if sa > cursor:
                out_parts.append(text[cursor:sa])
            piece = text[sa:sb]
            if piece:
                out_parts.append(
                    f"{{\\c{col}\\fscx{hl_scale}\\fscy{hl_scale}}}{piece}"
                    f"{{\\c{base_ass_color}\\fscx{base_scale_pct}\\fscy{base_scale_pct}}}"
                )
            cursor = sb
        if cursor < slice_end:
            out_parts.append(text[cursor:slice_end])
        return "".join(out_parts)

    if split_idx is None:
        rendered = _render_slice(0, len(text)).strip()
    else:
        line1 = _render_slice(0, split_idx).rstrip()
        line2 = _render_slice(split_idx, len(text)).lstrip()
        rendered = f"{line1}\\N{line2}"

    if base_scale_pct != 100:
        rendered = f"{{\\fscx{base_scale_pct}\\fscy{base_scale_pct}}}{rendered}"
    return rendered, matched_terms


def _score_highlight_priority(terms: Sequence[str], is_explicit: bool) -> float:
    score = 10.0 if is_explicit else 1.0
    for t in terms:
        if _NUMBER_TOKEN_RE.search(t):
            score += 3.0
        if any("A" <= ch <= "Z" for ch in t):
            score += 1.5
        score += min(2.0, len(t) * 0.25)
    return score


def parse_srt_segments(srt_text: str) -> list[dict[str, Any]]:
    """解析标准外部 SRT 字幕文本为统一 segment 列表（无词级 tokens）。"""

    segments: list[dict[str, Any]] = []
    blocks = re.split(r"\r?\n\s*\r?\n", srt_text.strip())
    for idx, block in enumerate(blocks, start=1):
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if not lines:
            continue
        time_idx = -1
        match = None
        for li, ln in enumerate(lines):
            m = _SRT_TIME_RE.search(ln)
            if m:
                time_idx = li
                match = m
                break
        if match is None or time_idx < 0:
            continue
        h1, m1, s1, ms1, h2, m2, s2, ms2 = (int(g) for g in match.groups())
        start_ms = ((h1 * 60 + m1) * 60 + s1) * 1000 + ms1
        end_ms = ((h2 * 60 + m2) * 60 + s2) * 1000 + ms2
        text = " ".join(lines[time_idx + 1 :]).strip()
        if end_ms > start_ms and text:
            segments.append(
                {
                    "id": f"srt_{idx:04d}",
                    "start_ms": start_ms,
                    "end_ms": end_ms,
                    "text": text,
                    "tokens": [],
                }
            )
    return segments


def prepare_fontsdir_symlink(font_path: str | Path | None, workdir: str | Path) -> dict[str, Any]:
    """将字体软链至 workdir/fonts/<safe_ascii>.<ext>，彻底规避 FFmpeg filtergraph 路径转义问题。"""

    resolved = find_system_font(font_path)
    fonts_dir = Path(workdir) / "fonts"
    fonts_dir.mkdir(parents=True, exist_ok=True)
    if resolved is None or not resolved.is_file():
        return {"fontsdir": str(fonts_dir), "symlink_path": None, "ffmpeg_filter_hint": "ass=filename=captions.ass:fontsdir=fonts"}

    ext = resolved.suffix.lower() or ".ttf"
    safe_stem = re.sub(r"[^A-Za-z0-9_-]+", "_", resolved.stem).strip("_") or "brand_font"
    link_path = fonts_dir / f"{safe_stem}{ext}"
    if link_path.is_symlink() or link_path.exists():
        try:
            link_path.unlink()
        except OSError:
            pass
    try:
        os.symlink(resolved, link_path)
    except OSError:
        # 无法创建软链的平台回退直接复制
        import shutil

        shutil.copy2(resolved, link_path)
    return {
        "fontsdir": str(fonts_dir),
        "symlink_path": str(link_path),
        "source_font": str(resolved),
        "ffmpeg_filter_hint": "ass=filename=captions.ass:fontsdir=fonts",
    }


def _resolve_chapter_nav_events(
    chapters: Sequence[Mapping[str, Any]],
    *,
    layout: LayoutSpec,
    duration_ms: int,
    tail_hold_ms: int,
    measurer: TextMeasurer,
    accent_ass: str,
    done_text_ass: str,
    done_bar_ass: str,
) -> tuple[list[str], int]:
    """生成 1–6 章动态金色进度条 ASS Dialogue 事件（Layer 1 标题 + Layer 2 \\p1+\\t(\\clip) 向量条）。"""

    count = len(chapters)
    if count == 0:
        return [], 29
    if count > 6:
        raise ValueError(f"章节进度条仅支持 1–6 章，当前传入 {count} 章")

    total_ms = max(duration_ms, 100) + max(0, int(tail_hold_ms))
    segments_geo = compute_chapter_segments(count, layout.nav_x_left, layout.nav_x_right)

    # 归一化标签文本
    labels: list[str] = []
    for i, ch in enumerate(chapters):
        raw_label = str(ch.get("short_title") or ch.get("label") or ch.get("title") or f"章节{i + 1}")
        clean_label = sanitize_ass_text(raw_label)
        formatted = f"{i + 1:02d} {clean_label}" if count <= 4 else f"{i + 1}.{clean_label}"
        labels.append(formatted)

    # 按 29 -> 24 -> 21px 阶梯自适应实测字宽
    seg_w = segments_geo[0][1]
    max_label_w = seg_w - 6
    chosen_nav_size: int | None = None
    for candidate_size in (29, 24, 21):
        if all(measurer.measure(lbl, candidate_size) <= max_label_w for lbl in labels):
            chosen_nav_size = candidate_size
            break

    if chosen_nav_size is None:
        widest_label = max(labels, key=lambda lbl: measurer.measure(lbl, 21))
        raise ChapterLabelOverflowError(
            widest_label,
            measurer.measure(widest_label, 21),
            max_label_w,
        )

    events: list[str] = []
    bar_y = layout.nav_bar_y
    bar_h = layout.nav_bar_h
    text_y = layout.nav_text_y

    for i, ch in enumerate(chapters):
        s_i = max(0, int(ch.get("start_ms", 0)))
        if i == count - 1:
            e_i = max(s_i + 100, int(ch.get("end_ms", duration_ms) or duration_ms))
            if duration_ms > s_i:
                e_i = duration_ms
        else:
            next_start = int(chapters[i + 1].get("start_ms", s_i + 1000))
            e_i = max(s_i + 100, int(ch.get("end_ms", next_start) or next_start))

        x_i, seg_w_i = segments_geo[i]
        cx_i = x_i + seg_w_i // 2
        label = labels[i]

        # Layer 1: 章节标签三态（未激活 / 当前高亮 / 已读或末章常亮）
        if s_i > 0:
            events.append(
                f"Dialogue: 1,{format_ass_time(0)},{format_ass_time(s_i)},Nav,,0,0,0,,"
                f"{{\\pos({cx_i},{text_y})}}{label}"
            )
        events.append(
            f"Dialogue: 1,{format_ass_time(s_i)},{format_ass_time(e_i)},Nav,,0,0,0,,"
            f"{{\\pos({cx_i},{text_y})\\c{accent_ass}\\b1}}{label}"
        )
        if e_i < total_ms:
            if i == count - 1:
                events.append(
                    f"Dialogue: 1,{format_ass_time(e_i)},{format_ass_time(total_ms)},Nav,,0,0,0,,"
                    f"{{\\pos({cx_i},{text_y})\\c{accent_ass}\\b1}}{label}"
                )
            else:
                events.append(
                    f"Dialogue: 1,{format_ass_time(e_i)},{format_ass_time(total_ms)},Nav,,0,0,0,,"
                    f"{{\\pos({cx_i},{text_y})\\c{done_text_ass}}}{label}"
                )

        # Layer 2: \p1 + \t(\clip) 实时推进金色进度条 + 已满常驻条
        dur_ms = max(1, e_i - s_i)
        y2 = bar_y + bar_h + 1
        events.append(
            f"Dialogue: 2,{format_ass_time(s_i)},{format_ass_time(e_i)},Nav,,0,0,0,,"
            f"{{\\an7\\pos({x_i},{bar_y})\\p1\\bord0\\shad0\\c{accent_ass}"
            f"\\clip({x_i},{bar_y},{x_i},{y2})"
            f"\\t(0,{dur_ms},\\clip({x_i},{bar_y},{x_i + seg_w_i},{y2}))}}"
            f"m 0 0 l {seg_w_i} 0 {seg_w_i} {bar_h} 0 {bar_h}"
        )
        if e_i < total_ms:
            events.append(
                f"Dialogue: 2,{format_ass_time(e_i)},{format_ass_time(total_ms)},Nav,,0,0,0,,"
                f"{{\\an7\\pos({x_i},{bar_y})\\p1\\bord0\\shad0\\c{done_bar_ass}}}"
                f"m 0 0 l {seg_w_i} 0 {seg_w_i} {bar_h} 0 {bar_h}"
            )

    return events, chosen_nav_size


def build_ass(
    output_path: str | Path,
    *,
    segments: Sequence[Mapping[str, Any]],
    chapters: Sequence[Mapping[str, Any]] = (),
    duration_ms: int | None = None,
    tail_hold_ms: int = 0,
    layout_mode: str = "wide_in_vertical",
    safe_zone_preset: str | None = None,
    palette: Mapping[str, Any] | None = None,
    brand_profile: Mapping[str, Any] | None = None,
    highlights: Sequence[Mapping[str, Any]] = (),
    highlight_terms: Sequence[str] = (),
    suppress_ranges: Sequence[Sequence[int] | Mapping[str, Any]] = (),
    font_path: str | Path | None = None,
    font_family: str | None = None,
    max_highlight_ratio: float = 0.50,
    target_highlight_ratio: float = 0.40,
) -> dict[str, Any]:
    """构建 Track A 动态 ASS 文件（1–6 章金色进度条 + 像素级双行断句 + 多词高亮 + Track B 挖空）。"""

    layout = resolve_layout(layout_mode, safe_zone_preset=safe_zone_preset, brand_profile=brand_profile)
    measurer = TextMeasurer(font_path=font_path)
    warnings: list[str] = []

    pal = dict(palette or {})
    accent_hex = str(pal.get("progress_bar_active") or pal.get("accent") or "#E7C86F")
    hl_hex = str(pal.get("subtitle_highlight") or pal.get("accent") or "#F5C542")
    text_white_hex = str(pal.get("text_primary") or "#FFFFFF")
    muted_nav_color = str(pal.get("nav_muted") or "rgba(255,255,255,0.52)")
    done_text_color = str(pal.get("nav_done") or "rgba(255,255,255,0.78)")

    family = font_family
    if not family and isinstance(brand_profile, Mapping):
        typo = brand_profile.get("typography")
        if isinstance(typo, Mapping) and isinstance(typo.get("body_font"), str):
            family = typo["body_font"].strip()
    if not family:
        family = "PingFang SC"

    # 计算总时长
    inferred_dur = 0
    for seg in segments:
        inferred_dur = max(inferred_dur, int(seg.get("end_ms", 0)))
    for ch in chapters:
        inferred_dur = max(inferred_dur, int(ch.get("end_ms", 0)))
    eff_duration_ms = int(duration_ms) if duration_ms is not None and int(duration_ms) > 0 else max(1000, inferred_dur)

    # 1. Track B 挖空（杜绝与 Track B wordKaraoke / highlightPill / qaCard 双字幕重影）
    surviving_segments, suppressed_count = apply_suppress_ranges(
        [dict(s) for s in segments],
        suppress_ranges,
    )

    # 2. 长 cue 词级/比例拆分
    expanded_cues: list[dict[str, Any]] = []
    for seg in surviving_segments:
        expanded_cues.extend(
            split_long_cue(seg, measurer, layout.caption_size, layout.caption_max_w, warnings)
        )

    # 3. 整理关键词高亮映射（handoff 显式 highlights > 全局 highlight_terms）
    explicit_by_seg: dict[str, list[tuple[str, str]]] = {}
    for hl in highlights:
        sid = str(hl.get("segment_id") or "")
        col = hex_to_ass_bgr(str(hl.get("color") or hl_hex))
        terms = [str(t) for t in (hl.get("terms") or []) if str(t).strip()]
        if sid and terms:
            explicit_by_seg.setdefault(sid, []).extend((t, col) for t in terms)

    global_terms: list[tuple[str, str]] = [
        (str(t), hex_to_ass_bgr(hl_hex)) for t in highlight_terms if str(t).strip()
    ]

    hl_enabled = True
    if isinstance(brand_profile, Mapping):
        sub_style = brand_profile.get("subtitle_style")
        if isinstance(sub_style, Mapping) and "highlight_keywords" in sub_style:
            hl_enabled = bool(sub_style["highlight_keywords"])

    # 先为每条 cue 计算候选高亮，用于执行密度节制门禁（>50% 裁剪至 40%）
    cue_candidates: list[dict[str, Any]] = []
    for idx, cue in enumerate(expanded_cues):
        text = sanitize_ass_text(str(cue.get("text", "")))
        if not text:
            continue
        raw_id = str(cue.get("id") or "")
        base_id = raw_id.split("_a")[0].split("_b")[0].split("_sup")[0]
        terms_for_cue: list[tuple[str, str]] = []
        is_explicit = False
        if hl_enabled:
            if raw_id in explicit_by_seg:
                terms_for_cue = list(explicit_by_seg[raw_id])
                is_explicit = True
            elif base_id in explicit_by_seg:
                terms_for_cue = list(explicit_by_seg[base_id])
                is_explicit = True
            elif isinstance(cue.get("highlight_terms"), list) and cue["highlight_terms"]:
                terms_for_cue = [(str(t), hex_to_ass_bgr(hl_hex)) for t in cue["highlight_terms"] if str(t).strip()]
                is_explicit = True
            elif global_terms:
                terms_for_cue = list(global_terms)

        # 每句最多保留 2 个命中高亮词
        matched_spans = _find_non_overlapping_spans(text, terms_for_cue)[:2] if terms_for_cue else []
        matched_terms = [text[a:b] for a, b, _ in matched_spans]
        trimmed_terms = [(text[a:b], col) for a, b, col in matched_spans]

        cue_candidates.append(
            {
                "idx": idx,
                "cue": cue,
                "text": text,
                "terms": trimmed_terms,
                "matched": matched_terms,
                "is_explicit": is_explicit,
                "priority": _score_highlight_priority(matched_terms, is_explicit) if matched_terms else 0.0,
            }
        )

    total_cues = len(cue_candidates)
    highlighted_items = [item for item in cue_candidates if item["matched"]]
    density_trimmed = 0
    if total_cues > 0 and (len(highlighted_items) / total_cues) > max_highlight_ratio:
        max_keep = max(1, int(math.floor(total_cues * target_highlight_ratio)))
        ranked = sorted(highlighted_items, key=lambda x: (x["priority"], -x["idx"]), reverse=True)
        keep_indices = {item["idx"] for item in ranked[:max_keep]}
        for item in highlighted_items:
            if item["idx"] not in keep_indices:
                item["terms"] = []
                item["matched"] = []
                density_trimmed += 1
        warnings.append(f"INFO: highlight_density_capped_to_{target_highlight_ratio:.0%}_trimmed_{density_trimmed}")

    # 4. 生成章节导航事件
    accent_ass = hex_to_ass_bgr(accent_hex)
    white_ass_override = hex_to_ass_bgr(text_white_hex)
    done_text_ass = hex_to_ass_bgr(done_text_color)
    done_bar_ass = accent_ass

    progress_enabled = True
    if isinstance(brand_profile, Mapping):
        sub_style = brand_profile.get("subtitle_style")
        if isinstance(sub_style, Mapping) and "progress_bar_enabled" in sub_style:
            progress_enabled = bool(sub_style["progress_bar_enabled"])

    nav_events: list[str] = []
    nav_font_size = 29
    if progress_enabled and chapters:
        nav_events, nav_font_size = _resolve_chapter_nav_events(
            chapters,
            layout=layout,
            duration_ms=eff_duration_ms,
            tail_hold_ms=tail_hold_ms,
            measurer=measurer,
            accent_ass=accent_ass,
            done_text_ass=done_text_ass,
            done_bar_ass=done_bar_ass,
        )

    # 5. 生成双行防溢屏字幕事件（Layer 3）
    caption_events: list[str] = []
    caption_debug: list[dict[str, Any]] = []
    final_highlighted_count = 0

    for item in cue_candidates:
        cue = item["cue"]
        text = item["text"]
        split_idx, scale_pct = find_best_split(text, measurer, layout.caption_size, layout.caption_max_w)
        rendered_text, matched = inject_highlights_across_newline(
            text,
            split_idx,
            item["terms"],
            white_ass_override,
            base_scale_pct=scale_pct,
        )
        if matched:
            final_highlighted_count += 1

        start_s = format_ass_time(int(cue["start_ms"]))
        end_s = format_ass_time(int(cue["end_ms"]))
        dialogue = (
            f"Dialogue: 3,{start_s},{end_s},Cap,,0,0,0,,"
            f"{{\\an2\\pos({layout.caption_x},{layout.caption_y})}}{rendered_text}"
        )
        caption_events.append(dialogue)

        lines = rendered_text.split("\\N")
        caption_debug.append(
            {
                "id": cue.get("id"),
                "start_ms": int(cue["start_ms"]),
                "end_ms": int(cue["end_ms"]),
                "raw_text": text,
                "split_idx": split_idx,
                "scale_pct": scale_pct,
                "line_count": len(lines),
                "highlights": matched,
            }
        )

    # 6. 组装完整 ASS 文本（统一 \r\n 行尾）
    muted_style_ass = hex_to_ass_bgr(muted_nav_color, include_alpha=True)
    white_style_ass = hex_to_ass_bgr(text_white_hex, include_alpha=True, alpha_override=255)

    header_lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {layout.width}",
        f"PlayResY: {layout.height}",
        "WrapStyle: 2",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
        "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Nav,{family},{nav_font_size},{muted_style_ass},{muted_style_ass},&H80000000,&HFF000000,"
        f"0,0,0,0,100,100,0,0,1,1.2,0.5,5,0,0,0,1",
        f"Style: Cap,{family},{layout.caption_size},{white_style_ass},{white_style_ass},&H40121413,&HC0121413,"
        f"1,0,0,0,100,100,0,0,1,{layout.caption_outline:.1f},{layout.caption_shadow:.1f},2,64,64,180,1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    all_lines = header_lines + nav_events + caption_events
    ass_content = "\r\n".join(all_lines) + "\r\n"

    # 7. 原子落盘
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            dir=out.parent,
            prefix=f".{out.name}.",
            suffix=".tmp.ass",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(ass_content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, out)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass

    sha256 = hashlib.sha256(ass_content.encode("utf-8")).hexdigest()
    highlight_ratio = round(final_highlighted_count / max(1, total_cues), 4) if total_cues > 0 else 0.0

    return {
        "output_path": str(out),
        "play_res_x": layout.width,
        "play_res_y": layout.height,
        "layout_mode": layout.mode,
        "safe_zone_preset": layout.safe_zone.name,
        "measurer_backend": measurer.backend,
        "font_used": str(measurer.font_path) if measurer.font_path else "default",
        "font_family": family,
        "nav_font_size": nav_font_size,
        "chapter_count": len(chapters) if progress_enabled else 0,
        "nav_event_count": len(nav_events),
        "caption_count": len(caption_events),
        "suppressed_count": suppressed_count,
        "highlighted_caption_count": final_highlighted_count,
        "highlight_ratio": highlight_ratio,
        "density_trimmed": density_trimmed,
        "warnings": warnings,
        "captions": caption_debug,
        "sha256": sha256,
    }


__all__ = [
    "ChapterLabelOverflowError",
    "HEAD_FORBIDDEN",
    "TAIL_FORBIDDEN",
    "TextMeasurer",
    "apply_suppress_ranges",
    "build_ass",
    "find_best_split",
    "format_ass_time",
    "hex_to_ass_bgr",
    "inject_highlights_across_newline",
    "is_cjk_char",
    "is_latin_token_char",
    "merge_suppress_ranges",
    "parse_srt_segments",
    "prepare_fontsdir_symlink",
    "sanitize_ass_text",
    "split_long_cue",
]
