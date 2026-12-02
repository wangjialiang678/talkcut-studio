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
    from .plate import (
        DEFAULT_SAFE_AREA_9_16,
        LayoutSpec,
        SafeAreaViolationError,
        VALID_PROGRESS_BAR_APPEAR_SECTIONS,
        compute_chapter_segments,
        compute_progress_backing_strip_box,
        find_system_font,
        normalize_safe_area_9_16,
        resolve_layout,
        resolve_ttc_font_index,
        safe_area_to_pixels,
    )
except ImportError:
    from palette import parse_hex_color, parse_rgba_color  # type: ignore[no-redef]
    from plate import (  # type: ignore[no-redef]
        DEFAULT_SAFE_AREA_9_16,
        LayoutSpec,
        SafeAreaViolationError,
        VALID_PROGRESS_BAR_APPEAR_SECTIONS,
        compute_chapter_segments,
        compute_progress_backing_strip_box,
        find_system_font,
        normalize_safe_area_9_16,
        resolve_layout,
        resolve_ttc_font_index,
        safe_area_to_pixels,
    )


VALID_SUBTITLE_BACKDROPS: frozenset[str] = frozenset({"none", "soft_plate", "pill"})


# 行首避头禁则 & 行尾避尾禁则（严格对齐 03-polish-motion-sfx-cover.md §1.5.1）
HEAD_FORBIDDEN: frozenset[str] = frozenset("，。！？；：、）】》”’」』,.!?;:)]}")
TAIL_FORBIDDEN: frozenset[str] = frozenset("（【《“‘「『([{")
CLAUSE_PAUSE_CHARS: frozenset[str] = frozenset("，、；：—。！？,;: ")

_LATIN_TOKEN_RE = re.compile(r"[A-Za-z0-9._+\-/%]")
_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]")
_NUMBER_TOKEN_RE = re.compile(r"\d+(?:[./]\d+)?(?:[%倍万亿xX]|年前?|个月|小时)?")
_QUOTED_CORE_RE = re.compile(r"[「『“《\"]([^「」『』“”《》\"\n]{2,12})[」』”》\"]")
_ENGLISH_TERM_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z][A-Za-z0-9.+-]{1,}(?![A-Za-z0-9])")
_ENGLISH_STOPWORDS: frozenset[str] = frozenset(
    {
        "the",
        "and",
        "for",
        "are",
        "but",
        "not",
        "you",
        "all",
        "can",
        "had",
        "her",
        "was",
        "one",
        "our",
        "out",
        "this",
        "that",
        "with",
        "from",
        "they",
        "have",
        "been",
        "just",
        "into",
        "over",
        "then",
        "than",
        "only",
        "very",
    }
)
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
    """像素级真实文本测宽器：优先使用 PIL ImageFont.truetype().getlength()（自动匹配清晰粗体 TTC 索引），缺 Pillow 时平滑回退标定估算。"""

    def __init__(
        self,
        font_path: str | Path | None = None,
        *,
        font_family: str | None = None,
        prefer_bold: bool = True,
    ) -> None:
        self.font_family: str | None = font_family
        self.prefer_bold: bool = bool(prefer_bold)
        self.font_path: Path | None = find_system_font(font_path, font_family=font_family)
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
                idx = resolve_ttc_font_index(
                    self.font_path,
                    prefer_bold=self.prefer_bold,
                    preferred_family=self.font_family,
                )
                font = ImageFont.truetype(str(self.font_path), size=sz, index=idx)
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


_DIGIT_UNIT_RIGHT_CHARS: frozenset[str] = frozenset("年月日天岁倍万亿个次名家位件句条页%％")
_HANGING_TAIL_CHARS: frozenset[str] = frozenset("的得地个这那很没不在把被给让跟和与于为向从将")
_HANGING_HEAD_CHARS: frozenset[str] = frozenset("了的得地着过们嘛呢吧啊呀哦")
_SEMANTIC_BREAK_RIGHT_PREFIXES: tuple[str, ...] = (
    "然后", "但是", "因为", "所以", "其实", "已经", "而且", "或者",
    "不过", "如果", "包括", "当时", "现在", "他们", "大家", "我们",
)
# 高频双字实词/虚词保护表（避免 9:16 自动折行从词中硬劈，如 `其|实`、`已|经`、`技|校`）
_PROTECTED_2CHAR_WORDS: frozenset[str] = frozenset(
    {
        "其实", "已经", "技校", "大学", "经济", "学生", "教育", "时候", "工作", "问题",
        "开始", "觉得", "我们", "他们", "大家", "现在", "当时", "未来", "因为", "所以",
        "但是", "如果", "然后", "而且", "或者", "不是", "就是", "这个", "那个", "什么",
        "怎么", "可以", "应该", "需要", "可能", "非常", "特别", "很多", "硅谷", "国内",
        "美国", "中国", "世界", "社会", "人生", "思考", "判断", "逻辑", "就业", "专业",
        "学校", "老师", "孩子", "朋友", "创业", "投资", "科技", "技术", "模型", "编程",
        "代码", "行业", "市场", "公司", "项目", "产品", "系统", "能力", "方法", "机会",
        "时间", "地方", "东西", "事情", "背景", "底层", "第一", "第二", "本科", "名校",
        "宏观", "码农", "赛道", "目的", "清楚", "赚钱", "原理", "状态", "主席", "方向",
        "岗位", "审批", "国民", "国籍", "各国", "保留", "身边", "年初", "反应", "重构",
        "一切", "背后", "下滑", "超前", "沸腾", "热血", "相当", "大量", "找到", "读大",
    }
)


def find_best_split(
    text: str,
    measurer: TextMeasurer,
    font_size: int,
    max_width: int,
    *,
    uniform_subtitle_lock: bool = False,
) -> tuple[int | None, int]:
    """像素级双行最优断句求解器（对齐 03-polish-motion-sfx-cover.md §1.5.1）。

    返回 `(split_idx, scale_pct)`:
    - `split_idx is None`: 单行即可完整容纳，无需断行；
    - `scale_pct`: 统一模式始终为 100，旧模式保留行级微缩。
    - 统一模式下超宽且没有合适断点时，由调用方按时间拆 cue。
    """

    total_w = measurer.measure(text, font_size)
    if total_w <= max_width or len(text) < 2:
        return None, 100

    best_idx: int | None = None
    best_cost = float("inf")
    best_max_w = float("inf")
    emergency_idx: int | None = None
    emergency_cost = float("inf")

    for i in range(1, len(text)):
        left_ch = text[i - 1]
        right_ch = text[i]

        splits_token = (
            (is_latin_token_char(left_ch) and is_latin_token_char(right_ch))
            or (left_ch.isdigit() and right_ch in _DIGIT_UNIT_RIGHT_CHARS)
        )
        if splits_token and not uniform_subtitle_lock:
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
        if uniform_subtitle_lock:
            if max_line_w > max_width:
                continue
            if splits_token:
                if abs(w_left - w_right) < emergency_cost:
                    emergency_idx = i
                    emergency_cost = abs(w_left - w_right)
                continue

        if left_ch in CLAUSE_PAUSE_CHARS or right_ch == " ":
            factor = 0.76
        elif is_cjk_char(left_ch) != is_cjk_char(right_ch):
            factor = 0.90
        else:
            factor = 1.00

        # 语义语块边界加分，双字词中硬劈与孤立虚词悬挂重罚
        if right_str.startswith(_SEMANTIC_BREAK_RIGHT_PREFIXES):
            factor *= 0.86
        if (left_ch + right_ch) in _PROTECTED_2CHAR_WORDS:
            factor *= 1.48
        if left_ch in _HANGING_TAIL_CHARS:
            factor *= 1.22
        if right_ch in _HANGING_HEAD_CHARS:
            factor *= 1.22

        cost = max_line_w * factor + 0.15 * abs(w_left - w_right)
        if cost < best_cost:
            best_cost = cost
            best_idx = i
            best_max_w = max_line_w

    if uniform_subtitle_lock:
        return (best_idx if best_idx is not None else emergency_idx), 100

    # 旧版排版允许缩放以保留不可拆的长词。
    if best_idx is None:
        if total_w <= max_width:
            return None, 100
        ratio = total_w / max(1.0, float(max_width))
        if ratio <= 1.14:
            return None, 90
        return None, max(20, int(math.floor(max_width / total_w * 100)))

    if best_max_w <= max_width:
        return best_idx, 100
    if best_max_w <= max_width * 1.14:
        return best_idx, 90
    return best_idx, max(20, int(math.floor(max_width / best_max_w * 100)))


def _tokens_match_text(text: str, tokens: Sequence[Mapping[str, Any]]) -> bool:
    """校验词级 tokens 拼接后是否与当前展示文案完全一致（防止精校删词后旧 tokens 复活口吃词）。"""

    joined = sanitize_ass_text("".join(str(t.get("text", "")) for t in tokens))
    target = sanitize_ass_text(text)
    return bool(joined) and joined == target


def _split_cue_once(
    cue: dict[str, Any],
    measurer: TextMeasurer,
    font_size: int,
    warnings: list[str],
    *,
    uniform_subtitle_lock: bool = False,
    protected_terms: Sequence[tuple[str, str]] = (),
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """将超过两行容量的长 cue 拆为 2 条时间严格连续（cue1.end_ms == cue2.start_ms）的子 cue。"""

    text = str(cue.get("text", "")).strip()
    start_ms = int(cue["start_ms"])
    end_ms = int(cue["end_ms"])
    min_piece_ms = 20 if uniform_subtitle_lock else 100
    min_duration_ms = 2 * min_piece_ms if uniform_subtitle_lock else 240
    if len(text) < (2 if uniform_subtitle_lock else 4) or end_ms - start_ms < min_duration_ms:
        return None

    protected_splits = {
        idx
        for start, end, _ in _find_non_overlapping_spans(text, protected_terms)
        for idx in range(start + 1, end)
    }
    tokens = cue.get("tokens")
    tokens_valid = isinstance(tokens, list) and len(tokens) >= 2 and _tokens_match_text(text, tokens)
    if tokens_valid:
        assert isinstance(tokens, list)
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
                score = dist_ratio + bonus + (1.0 if acc in protected_splits else 0.0)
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
                    split_ms = max(start_ms + min_piece_ms, min(end_ms - min_piece_ms, (mid_ms + next_start) // 2))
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
        if text[i - 1].isdigit() and text[i] in _DIGIT_UNIT_RIGHT_CHARS:
            continue
        if text[i] in HEAD_FORBIDDEN or text[i - 1] in TAIL_FORBIDDEN:
            continue
        bonus = -2.5 if text[i - 1] in CLAUSE_PAUSE_CHARS else 0.0
        if (text[i - 1] + text[i]) in _PROTECTED_2CHAR_WORDS:
            bonus += 4.5
        if i in protected_splits:
            bonus += len(text)
        dist = abs(i - mid_idx) + bonus
        if dist < best_dist:
            best_dist = dist
            split_idx = i

    if split_idx is None:
        if not uniform_subtitle_lock:
            return None
        split_idx = mid_idx

    left_text = text[:split_idx].strip()
    right_text = text[split_idx:].strip()
    if not left_text or not right_text:
        return None

    ratio = len(left_text) / max(1, len(left_text) + len(right_text))
    split_ms = start_ms + int(round((end_ms - start_ms) * ratio))
    split_ms = max(start_ms + min_piece_ms, min(end_ms - min_piece_ms, split_ms))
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
    uniform_subtitle_lock: bool = False,
    protected_terms: Sequence[tuple[str, str]] = (),
    _depth: int = 0,
) -> list[dict[str, Any]]:
    """递归拆分双行容不下的长字幕，旧模式保留原有测宽阈值。"""

    text = sanitize_ass_text(str(cue.get("text", "")))
    normalized = {**cue, "text": text}
    if uniform_subtitle_lock:
        if measurer.measure(text, font_size) <= max_width:
            return [normalized]
        split_idx, _ = find_best_split(text, measurer, font_size, max_width, uniform_subtitle_lock=True)
        if split_idx is not None:
            return [normalized]
    elif _depth >= 3 or measurer.measure(text, font_size) <= 1.92 * max_width:
        return [normalized]

    pair = _split_cue_once(
        normalized, measurer, font_size, warnings,
        uniform_subtitle_lock=uniform_subtitle_lock, protected_terms=protected_terms,
    )
    if pair is None:
        if uniform_subtitle_lock:
            raise SafeAreaViolationError(
                field="caption", axis="x",
                value=math.ceil(measurer.measure(text, font_size)), min_px=0, max_px=2 * max_width,
            )
        return [normalized]
    c1, c2 = pair
    return (
        split_long_cue(
            c1, measurer, font_size, max_width, warnings,
            uniform_subtitle_lock=uniform_subtitle_lock, protected_terms=protected_terms, _depth=_depth + 1,
        )
        + split_long_cue(
            c2, measurer, font_size, max_width, warnings,
            uniform_subtitle_lock=uniform_subtitle_lock, protected_terms=protected_terms, _depth=_depth + 1,
        )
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
        has_matching_tokens = (
            isinstance(tokens, list)
            and len(tokens) > 0
            and _tokens_match_text(str(seg.get("text", "")), tokens)
        )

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
                    if has_matching_tokens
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
    uniform_subtitle_lock: bool = False,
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

    if uniform_subtitle_lock:
        highlight_scale_tag = reset_scale_tag = ""
    else:
        hl_scale = int(round(base_scale_pct * 1.06))
        highlight_scale_tag = f"\\fscx{hl_scale}\\fscy{hl_scale}"
        reset_scale_tag = f"\\fscx{base_scale_pct}\\fscy{base_scale_pct}"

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
                    f"{{\\c{col}{highlight_scale_tag}}}{piece}"
                    f"{{\\c{base_ass_color}{reset_scale_tag}}}"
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

    if not uniform_subtitle_lock and base_scale_pct != 100:
        rendered = f"{{\\fscx{base_scale_pct}\\fscy{base_scale_pct}}}{rendered}"
    return rendered, matched_terms


def _extract_auto_highlight_terms(text: str) -> list[str]:
    """模板 3 朝白风自动关键词提取：优先引号内核心词、英文专词、醒目数字/比例（绝不逐词弹跳）。"""

    candidates: list[str] = []
    seen: set[str] = set()

    def _add(tok: str) -> None:
        cleaned = tok.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            candidates.append(cleaned)

    # 1. 引号内核心短词
    for m in _QUOTED_CORE_RE.finditer(text):
        _add(m.group(1))
    # 2. 英文专词/技术名词（排除常见虚词）
    for m in _ENGLISH_TERM_RE.finditer(text):
        tok = m.group(0)
        if tok.lower() in _ENGLISH_STOPWORDS:
            continue
        if len(tok) >= 2 and (any("A" <= ch <= "Z" for ch in tok) or len(tok) >= 4):
            _add(tok)
    # 3. 关键数字/百分比/分数/年份（如 23年、1/3、210.5%、10x）
    for m in _NUMBER_TOKEN_RE.finditer(text):
        tok = m.group(0)
        if len(tok) >= 2 or tok.isdigit():
            _add(tok)

    return candidates[:4]


def _normalize_fade_pair(subtitle_fade_ms: Any) -> tuple[int, int]:
    """解析 `subtitle_fade_ms` 为 `(fade_in_ms, fade_out_ms)`；例如 `120` -> `(120, 80)`。"""

    if subtitle_fade_ms is None or isinstance(subtitle_fade_ms, bool):
        return 0, 0
    if isinstance(subtitle_fade_ms, (int, float)):
        fi = max(0, int(round(float(subtitle_fade_ms))))
        if fi <= 0:
            return 0, 0
        fo = max(40, int(round(fi * 2.0 / 3.0)))
        return fi, fo
    if isinstance(subtitle_fade_ms, Sequence) and not isinstance(subtitle_fade_ms, (str, bytes)) and len(subtitle_fade_ms) >= 2:
        fi = max(0, int(round(float(subtitle_fade_ms[0]))))
        fo = max(0, int(round(float(subtitle_fade_ms[1]))))
        return fi, fo
    return 0, 0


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


def prepare_fontsdir_symlink(
    font_path: str | Path | None,
    workdir: str | Path,
    *,
    font_family: str | None = None,
) -> dict[str, Any]:
    """将字体软链至 workdir/fonts/<safe_ascii>.<ext>，彻底规避 FFmpeg filtergraph 路径转义问题。"""

    resolved = find_system_font(font_path, font_family=font_family)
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


def normalize_visible_chapters_for_progress_bar(
    chapters: Sequence[Mapping[str, Any]],
    *,
    appear_section: str,
    body_start_ms: int,
    duration_ms: int,
) -> tuple[list[dict[str, Any]], int]:
    """过滤冷开场章节并钳位可见章节起点，彻底修复正片第 1 格一出现就满格的 Bug。

    - 当 `appear_section == "body"` 且 `body_start_ms > 0` 时：
      1) 自动过滤掉完全在 `body_start_ms` 之前结束的冷开场章节（`end_ms <= body_start_ms`）；
      2) 若首条可见正文章节的 `start_ms < body_start_ms`，将其 `start_ms` 钳位对齐 `body_start_ms`，
         确保进入正片时第 1 格进度条 100% 从 0% 平滑推进。
    返回 `(visible_chapters, filtered_count)`。
    """

    raw = [dict(ch) for ch in chapters if isinstance(ch, Mapping)]
    if not raw:
        return [], 0

    count = len(raw)
    resolved: list[dict[str, Any]] = []
    for i, ch in enumerate(raw):
        s_i = max(0, int(ch.get("start_ms", 0) or 0))
        if i == count - 1:
            e_i = max(s_i + 100, int(ch.get("end_ms", duration_ms) or duration_ms))
            if duration_ms > s_i:
                e_i = duration_ms
        else:
            next_start = int(raw[i + 1].get("start_ms", s_i + 1000) or (s_i + 1000))
            e_i = max(s_i + 100, int(ch.get("end_ms", next_start) or next_start))
        resolved.append({**ch, "start_ms": s_i, "end_ms": e_i})

    if appear_section != "body" or body_start_ms <= 0:
        return resolved, 0

    body_chapters = [ch for ch in resolved if int(ch["end_ms"]) > body_start_ms]
    if not body_chapters:
        # 极端兜底：所有传入章节都在冷开场之前时保留末章并对齐 body_start_ms
        fallback = dict(resolved[-1])
        fallback["start_ms"] = body_start_ms
        fallback["end_ms"] = max(body_start_ms + 100, int(duration_ms))
        return [fallback], max(0, len(resolved) - 1)

    filtered_count = len(resolved) - len(body_chapters)
    # 钳位所有跨过冷开场边界的可见章节起点到 body_start_ms，确保进正片时第 1 格永远从 0% 起跑
    for ch in body_chapters:
        if int(ch["start_ms"]) < body_start_ms:
            ch["start_ms"] = body_start_ms
        if int(ch["end_ms"]) <= int(ch["start_ms"]):
            ch["end_ms"] = int(ch["start_ms"]) + 100
    return body_chapters, filtered_count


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
    appear_from_ms: int = 0,
    emit_backing_strip: bool = False,
    backing_strip_box: tuple[int, int, int, int] | None = None,
    emit_track_slots: bool = False,
    track_rgba_color: str = "rgba(255,255,255,0.22)",
) -> tuple[list[str], int]:
    """生成 1–6 章动态朝白金色进度条 ASS Dialogue 事件（40px 清晰大标 + 9:16 全宽 76px alpha≈0.62 衬条 + 0% 平滑起跑）。"""

    count = len(chapters)
    if count == 0:
        return [], 40
    if count > 6:
        raise ValueError(f"章节进度条仅支持 1–6 章，当前传入 {count} 章")

    total_ms = max(duration_ms, 100) + max(0, int(tail_hold_ms))
    nav_start = max(0, min(total_ms, int(appear_from_ms)))
    if nav_start >= total_ms:
        return [], 40

    segments_geo = compute_chapter_segments(count, layout.nav_x_left, layout.nav_x_right)

    # 归一化标签文本
    labels: list[str] = []
    for i, ch in enumerate(chapters):
        raw_label = str(ch.get("short_title") or ch.get("label") or ch.get("title") or f"章节{i + 1}")
        clean_label = sanitize_ass_text(raw_label)
        formatted = f"{i + 1:02d} {clean_label}" if count <= 4 else f"{i + 1}.{clean_label}"
        labels.append(formatted)

    # Sprint 3：章节标签默认 40px 醒目清晰，超宽逐级自动微缩绝不裁断
    seg_w = segments_geo[0][1]
    max_label_w = max(24, seg_w - 6)
    chosen_nav_size: int | None = None
    for candidate_size in (40, 38, 36, 34, 32, 30, 28, 26, 24, 22, 21):
        if all(measurer.measure(lbl, candidate_size) <= max_label_w for lbl in labels):
            chosen_nav_size = candidate_size
            break

    label_scales: list[int] = [100] * count
    if chosen_nav_size is None:
        widest_label = max(labels, key=lambda lbl: measurer.measure(lbl, 21))
        widest_w = measurer.measure(widest_label, 21)
        if widest_w > max_label_w * 1.35:
            raise ChapterLabelOverflowError(
                widest_label,
                widest_w,
                max_label_w,
            )
        chosen_nav_size = 21
        for idx_l, lbl in enumerate(labels):
            lw = measurer.measure(lbl, chosen_nav_size)
            if lw > max_label_w:
                label_scales[idx_l] = max(72, int(math.floor((max_label_w / max(1.0, lw)) * 100.0)))

    events: list[str] = []
    bar_y = layout.nav_bar_y
    bar_h = layout.nav_bar_h
    text_y = layout.nav_text_y
    fade_tag = "\\fad(160,0)" if nav_start > 0 else ""

    # Layer 0a: 无整屏顶黑时的深灰半透明衬条（9:16 76px alpha≈0.62 -> \1a&H61&；16:9 48–64px -> \1a&H6B&）
    if emit_backing_strip and backing_strip_box is not None:
        bx0, by0, bx1, by1 = backing_strip_box
        bw = max(8, bx1 - bx0)
        bh = max(8, by1 - by0)
        strip_ass_alpha = "&H61&" if layout.aspect_ratio == "9x16" else "&H6B&"
        events.append(
            f"Dialogue: 0,{format_ass_time(nav_start)},{format_ass_time(total_ms)},Nav,,0,0,0,,"
            f"{{\\an7\\pos({bx0},{by0})\\p1\\bord0\\shad0\\1c&H181412&\\1a{strip_ass_alpha}{fade_tag}}}"
            f"m 0 0 l {bw} 0 {bw} {bh} 0 {bh}"
        )

    # Layer 0b: 当冷开场隐藏（nav_start > 0）时，进度条未填充底槽同样延迟至 nav_start 起显
    if emit_track_slots:
        tr, tg, tb, ta = parse_rgba_color(track_rgba_color)
        track_ass_bgr = f"&H{tb:02X}{tg:02X}{tr:02X}&"
        track_ass_alpha = f"&H{max(0, min(255, 255 - ta)):02X}&"
        for x_i, seg_w_i in segments_geo:
            events.append(
                f"Dialogue: 0,{format_ass_time(nav_start)},{format_ass_time(total_ms)},Nav,,0,0,0,,"
                f"{{\\an7\\pos({x_i},{bar_y})\\p1\\bord0\\shad0\\1c{track_ass_bgr}\\1a{track_ass_alpha}{fade_tag}}}"
                f"m 0 0 l {seg_w_i} 0 {seg_w_i} {bar_h} 0 {bar_h}"
            )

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
        scale_tag = f"\\fscx{label_scales[i]}\\fscy{label_scales[i]}" if label_scales[i] < 100 else ""
        y2 = bar_y + bar_h + 1

        # 该章节在冷开场阶段已结束（e_i <= nav_start）：从 nav_start 起直接以“已完成”态呈现，冷开场零事件
        if e_i <= nav_start:
            if i == count - 1:
                events.append(
                    f"Dialogue: 1,{format_ass_time(nav_start)},{format_ass_time(total_ms)},Nav,,0,0,0,,"
                    f"{{\\pos({cx_i},{text_y}){scale_tag}\\c{accent_ass}\\1a&H00&\\b1{fade_tag}}}{label}"
                )
            else:
                events.append(
                    f"Dialogue: 1,{format_ass_time(nav_start)},{format_ass_time(total_ms)},Nav,,0,0,0,,"
                    f"{{\\pos({cx_i},{text_y}){scale_tag}\\c{done_text_ass}\\1a&H14&{fade_tag}}}{label}"
                )
            events.append(
                f"Dialogue: 2,{format_ass_time(nav_start)},{format_ass_time(total_ms)},Nav,,0,0,0,,"
                f"{{\\an7\\pos({x_i},{bar_y})\\p1\\bord0\\shad0\\c{done_bar_ass}\\1a&H00&{fade_tag}}}"
                f"m 0 0 l {seg_w_i} 0 {seg_w_i} {bar_h} 0 {bar_h}"
            )
            continue

        # 裁剪起始时间，确保所有事件严格 >= nav_start（冷开场 0..nav_start 零事件）
        eff_start = max(s_i, nav_start)

        # Layer 1: 章节标签三态（未激活浅暖灰高可读 / 当前高亮 100% 不透明纯亮金 #F5C451 / 已读暖白）
        if eff_start > nav_start:
            events.append(
                f"Dialogue: 1,{format_ass_time(nav_start)},{format_ass_time(eff_start)},Nav,,0,0,0,,"
                f"{{\\pos({cx_i},{text_y}){scale_tag}{fade_tag}}}{label}"
            )
        active_fade = fade_tag if eff_start == nav_start else ""
        events.append(
            f"Dialogue: 1,{format_ass_time(eff_start)},{format_ass_time(e_i)},Nav,,0,0,0,,"
            f"{{\\pos({cx_i},{text_y}){scale_tag}\\c{accent_ass}\\1a&H00&\\b1{active_fade}}}{label}"
        )
        if e_i < total_ms:
            if i == count - 1:
                events.append(
                    f"Dialogue: 1,{format_ass_time(e_i)},{format_ass_time(total_ms)},Nav,,0,0,0,,"
                    f"{{\\pos({cx_i},{text_y}){scale_tag}\\c{accent_ass}\\1a&H00&\\b1}}{label}"
                )
            else:
                events.append(
                    f"Dialogue: 1,{format_ass_time(e_i)},{format_ass_time(total_ms)},Nav,,0,0,0,,"
                    f"{{\\pos({cx_i},{text_y}){scale_tag}\\c{done_text_ass}\\1a&H14&}}{label}"
                )

        # Layer 2: \p1 + \t(\clip) 实时推进金色进度条 + 已满常驻条
        full_dur = max(1, e_i - s_i)
        vis_dur = max(1, e_i - eff_start)
        init_px = int(round(seg_w_i * max(0.0, (eff_start - s_i) / float(full_dur))))
        events.append(
            f"Dialogue: 2,{format_ass_time(eff_start)},{format_ass_time(e_i)},Nav,,0,0,0,,"
            f"{{\\an7\\pos({x_i},{bar_y})\\p1\\bord0\\shad0\\c{accent_ass}\\1a&H00&"
            f"\\clip({x_i},{bar_y},{x_i + init_px},{y2})"
            f"\\t(0,{vis_dur},\\clip({x_i},{bar_y},{x_i + seg_w_i},{y2}))}}"
            f"m 0 0 l {seg_w_i} 0 {seg_w_i} {bar_h} 0 {bar_h}"
        )
        if e_i < total_ms:
            events.append(
                f"Dialogue: 2,{format_ass_time(e_i)},{format_ass_time(total_ms)},Nav,,0,0,0,,"
                f"{{\\an7\\pos({x_i},{bar_y})\\p1\\bord0\\shad0\\c{done_bar_ass}\\1a&H00&}}"
                f"m 0 0 l {seg_w_i} 0 {seg_w_i} {bar_h} 0 {bar_h}"
            )

    return events, chosen_nav_size


def _caption_box_padding(layout: LayoutSpec, subtitle_backdrop: str) -> tuple[int, int, int]:
    """返回字幕描边/阴影/底盒向外扩展的像素余量 `(pad_x, pad_y_top, pad_y_bottom)`。"""

    if subtitle_backdrop == "soft_plate":
        return 10, 10, 10
    if subtitle_backdrop == "pill":
        return 16, 14, 16
    pad = max(1, int(math.ceil(float(layout.caption_outline) + float(layout.caption_shadow))))
    return pad, pad, pad


def _build_cap_style_line(
    *,
    family: str,
    layout: LayoutSpec,
    white_style_ass: str,
    subtitle_backdrop: str,
    margin_l: int,
    margin_r: int,
    margin_v: int,
) -> str:
    """根据 subtitle_backdrop 模式构建 ASS `Style: Cap` 定义行。"""

    if subtitle_backdrop == "soft_plate":
        # 半透明柔和暗衬底（BorderStyle=3）：专治亮衣/印花背景撞白字
        outline_col = "&H59101214"
        back_col = "&H99000000"
        border_style = 3
        outline = 10.0
        shadow = 0.0
    elif subtitle_backdrop == "pill":
        # 胶囊高亮框（BorderStyle=3）：高密口播醒目衬底 + 立体投影
        outline_col = "&H260D1117"
        back_col = "&H80000000"
        border_style = 3
        outline = 14.0
        shadow = 2.0
    else:
        # "none"：无底框细黑描边 (3.2) + 柔阴影 (2.2)（1:1 刘擎原片清晰电影感）
        outline_col = "&H180B0C0E"
        back_col = "&H78000000"
        border_style = 1
        outline = layout.caption_outline
        shadow = layout.caption_shadow

    return (
        f"Style: Cap,{family},{layout.caption_size},{white_style_ass},{white_style_ass},"
        f"{outline_col},{back_col},"
        f"1,0,0,0,100,100,0,0,{border_style},{outline:.1f},{shadow:.1f},2,"
        f"{margin_l},{margin_r},{margin_v},1"
    )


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
    typography: Mapping[str, Any] | None = None,
    font_sizes: Mapping[str, Any] | None = None,
    highlights: Sequence[Mapping[str, Any]] = (),
    highlight_terms: Sequence[str] = (),
    suppress_ranges: Sequence[Sequence[int] | Mapping[str, Any]] = (),
    font_path: str | Path | None = None,
    font_family: str | None = None,
    max_highlight_ratio: float = 0.50,
    target_highlight_ratio: float = 0.40,
    progress_bar_enabled: bool | None = None,
    progress_bar_style: str | None = None,
    progress_bar_appear_section: str = "opening",
    body_start_ms: int | None = None,
    title_enable_from_ms: int | None = None,
    scrim_enabled: bool = True,
    plate_has_progress_backing: bool = False,
    subtitle_backdrop: str = "none",
    keyword_highlight_enabled: bool | None = None,
    keyword_highlight_color: str | None = None,
    secondary_accent_color: str | None = None,
    subtitle_fade_ms: int | Sequence[int] | None = None,
    uniform_subtitle_lock: bool | None = None,
    safe_area_9_16: Mapping[str, Any] | None = None,
    safe_area_policy: str = "clamp",
) -> dict[str, Any]:
    """构建 Track A 动态 ASS 文件（朝白金色进度条全宽 40px + 0% 平滑推进 + 纯白粗体大字居中对称字幕 + Track B 挖空）。"""

    if subtitle_backdrop not in VALID_SUBTITLE_BACKDROPS:
        raise ValueError(
            f"未知 subtitle_backdrop {subtitle_backdrop!r}，允许范围 {sorted(VALID_SUBTITLE_BACKDROPS)}"
        )
    if progress_bar_appear_section not in VALID_PROGRESS_BAR_APPEAR_SECTIONS:
        raise ValueError(
            f"未知 progress_bar_appear_section {progress_bar_appear_section!r}，允许范围 {sorted(VALID_PROGRESS_BAR_APPEAR_SECTIONS)}"
        )

    typo_map = typography if isinstance(typography, Mapping) else {}
    if uniform_subtitle_lock is None:
        uniform_subtitle_lock = bool(typo_map.get("uniform_subtitle_lock", True))
    warnings: list[str] = []
    layout = resolve_layout(
        layout_mode,
        safe_zone_preset=safe_zone_preset,
        brand_profile=brand_profile,
        typography=typography,
        font_sizes=font_sizes,
        safe_area_9_16=safe_area_9_16,
        safe_area_policy=safe_area_policy,
        uniform_subtitle_lock=uniform_subtitle_lock,
        warnings=warnings,
    )
    safe_area_clamped = bool(warnings)

    family = font_family
    if not family:
        for k in ("font_family_subtitle", "subtitle_font", "body_font", "font_family"):
            if isinstance(typo_map.get(k), str) and typo_map[k].strip():
                family = typo_map[k].strip()
                break
    if not family and isinstance(brand_profile, Mapping):
        typo = brand_profile.get("typography")
        if isinstance(typo, Mapping) and isinstance(typo.get("body_font"), str) and typo["body_font"].strip():
            bp_body = typo["body_font"].strip()
            # 仅当品牌显式指定非默认占位字体时才覆盖默认 Songti SC 优先策略
            if bp_body.lower() != "pingfang sc" or str(brand_profile.get("brand_id") or "default") != "default":
                family = bp_body
    if not family:
        family = "Songti SC" if find_system_font(font_family="Songti SC", prefer_serif=True) is not None else "PingFang SC"

    measurer = TextMeasurer(font_path=font_path, font_family=family, prefer_bold=True)

    pal = dict(palette or {})
    if str(progress_bar_style or "").strip().lower() == "chaobai_gold":
        accent_hex = "#F5C451"
    else:
        accent_hex = str(pal.get("progress_bar_active") or pal.get("accent") or "#F5C451")
    hl_hex = str(
        keyword_highlight_color
        or typo_map.get("keyword_highlight_color")
        or pal.get("subtitle_highlight")
        or pal.get("accent")
        or "#F5C451"
    )
    sec_accent_raw = secondary_accent_color or typo_map.get("secondary_accent_color")
    sec_accent_hex = str(sec_accent_raw) if sec_accent_raw else None
    # 主字幕强制纯正高亮白 #FFFFFF (&H00FFFFFF)，告别发灰的 #E3ECF2 / #F2ECE3；仅当显式声明 subtitle_color 时覆盖
    explicit_sub_color = typo_map.get("subtitle_color") or pal.get("subtitle_text")
    text_white_hex = str(explicit_sub_color).strip() if isinstance(explicit_sub_color, str) and explicit_sub_color.strip() else "#FFFFFF"
    # 未激活章浅暖灰高可读，已读章暖白高对比
    muted_nav_color = str(pal.get("nav_muted") or "rgba(236,232,224,0.85)")
    done_text_color = str(pal.get("nav_done") or "rgba(249,249,248,0.94)")
    track_rgba_color = str(pal.get("progress_bar_track") or "rgba(255,255,255,0.24)")

    # 跳过被精校层标记 hidden: true 的极短捧哏字幕
    visible_input_segments = [dict(s) for s in segments if not s.get("hidden")]

    # 计算总时长
    inferred_dur = 0
    for seg in visible_input_segments:
        inferred_dur = max(inferred_dur, int(seg.get("end_ms", 0)))
    for ch in chapters:
        inferred_dur = max(inferred_dur, int(ch.get("end_ms", 0)))
    eff_duration_ms = int(duration_ms) if duration_ms is not None and int(duration_ms) > 0 else max(1000, inferred_dur)

    # 计算 9:16 字幕完整可见框（居中对称留白 MarginL=72, MarginR=72, x=540；垂直严格遵守 y∈[y_min, y_max]）
    enforce_safe_area = layout.aspect_ratio == "9x16" and (
        safe_area_9_16 is not None or layout.mode != "archive_clean"
    )
    eff_caption_x = layout.caption_x
    eff_caption_y = layout.caption_y
    eff_caption_max_w = layout.caption_max_w
    norm_safe_area: dict[str, float] | None = None
    safe_bounds_px: tuple[int, int, int, int] | None = None
    custom_narrow_x = False
    pad_x, pad_y_top, pad_y_bottom = _caption_box_padding(layout, subtitle_backdrop)
    explicit_brand_sub_y = bool(
        isinstance(brand_profile, Mapping)
        and isinstance((brand_profile.get("safe_zones") or {}).get(layout.aspect_ratio), Mapping)
        and isinstance((brand_profile.get("safe_zones") or {})[layout.aspect_ratio].get("subtitle_y_px"), int)
    )
    if enforce_safe_area:
        norm_safe_area = normalize_safe_area_9_16(
            safe_area_9_16,
            caption_bottom_limit_y=layout.safe_zone.bottom_limit_y if uniform_subtitle_lock else None,
        )
        safe_bounds_px = safe_area_to_pixels(norm_safe_area, layout.width, layout.height)
        x_min_px, x_max_px, y_min_px, y_max_px = safe_bounds_px
        custom_narrow_x = bool(
            isinstance(safe_area_9_16, Mapping)
            and (
                norm_safe_area["x_min"] > DEFAULT_SAFE_AREA_9_16["x_min"] + 1e-6
                or norm_safe_area["x_max"] < DEFAULT_SAFE_AREA_9_16["x_max"] - 1e-6
            )
        )
        if custom_narrow_x:
            avail_text_w = (x_max_px - x_min_px) - 2 * pad_x
            if avail_text_w < 24:
                raise SafeAreaViolationError(
                    field="caption",
                    axis="x",
                    value=x_max_px,
                    min_px=x_min_px,
                    max_px=x_max_px,
                )
            eff_caption_max_w = min(layout.caption_max_w, avail_text_w)
            half_w = eff_caption_max_w // 2
            min_cx = x_min_px + pad_x + half_w
            max_cx = x_max_px - pad_x - half_w
            if eff_caption_x < min_cx:
                eff_caption_x = min_cx
                safe_area_clamped = True
            if eff_caption_x > max_cx:
                eff_caption_x = max(min_cx, max_cx)
                safe_area_clamped = True
        else:
            # 标准 9:16 居中主字幕：左右对称留白 MarginL=72, MarginR=72，中心精确锁死 x=540
            sym_margin = 72
            avail_text_w = max(24, (layout.width - 2 * sym_margin) - 2 * pad_x)
            eff_caption_max_w = min(layout.caption_max_w, avail_text_w)
            eff_caption_x = layout.width // 2

        # \an2 锚定在字幕底部：底盒下沿为 eff_caption_y + pad_y_bottom，两行顶沿约为 eff_caption_y - 2.3*caption_size - pad_y_top
        max_cap_y = y_max_px - pad_y_bottom
        est_block_h = math.ceil(layout.caption_size * (2.3 if uniform_subtitle_lock else 1.15)) + pad_y_top
        min_cap_y = y_min_px + est_block_h
        if min_cap_y > max_cap_y:
            raise SafeAreaViolationError(
                field="caption",
                axis="y",
                value=min_cap_y,
                min_px=y_min_px,
                max_px=y_max_px,
            )
        if eff_caption_y > max_cap_y or eff_caption_y < min_cap_y:
            explicit_y = "subtitle_y_9_16" in typo_map if uniform_subtitle_lock else explicit_brand_sub_y
            if explicit_y and safe_area_policy == "strict":
                raise SafeAreaViolationError(
                    field="caption",
                    axis="y",
                    value=eff_caption_y + pad_y_bottom if eff_caption_y > max_cap_y else eff_caption_y - est_block_h,
                    min_px=y_min_px,
                    max_px=y_max_px,
                )
            old_cy = eff_caption_y
            eff_caption_y = max(min_cap_y, min(max_cap_y, eff_caption_y))
            if eff_caption_y != old_cy:
                safe_area_clamped = True
                warnings.append(
                    f"WARN: safe_area_clamped: caption_y={old_cy} clamped to {eff_caption_y} (box pad={pad_y_bottom}px, y_max={y_max_px})"
                )

    # 1. Track B 挖空（杜绝与 Track B highlightPill / qaCard 双字幕重影）
    surviving_segments, suppressed_count = apply_suppress_ranges(
        visible_input_segments,
        suppress_ranges,
    )

    # 2. 整理关键词高亮映射（handoff 显式 highlights > 全局 highlight_terms > 朝白自动核心词提取）
    explicit_by_seg: dict[str, list[tuple[str, str]]] = {}
    for hl in highlights:
        sid = str(hl.get("segment_id") or "")
        col = hex_to_ass_bgr(str(hl.get("color") or hl_hex))
        terms = [str(t) for t in (hl.get("terms") or []) if str(t).strip()]
        if sid and terms:
            explicit_by_seg.setdefault(sid, []).extend((t, col) for t in terms)

    hl_ass_primary = hex_to_ass_bgr(hl_hex)
    hl_ass_secondary = hex_to_ass_bgr(sec_accent_hex) if sec_accent_hex else hl_ass_primary
    global_terms: list[tuple[str, str]] = [
        (str(t), hl_ass_primary) for t in highlight_terms if str(t).strip()
    ]

    # 3. 长 cue 词级/比例拆分。优先在完整高亮词之外换 cue。
    expanded_cues: list[dict[str, Any]] = []
    for seg in surviving_segments:
        protected_terms = explicit_by_seg.get(str(seg.get("id") or ""), global_terms) if uniform_subtitle_lock else ()
        expanded_cues.extend(
            split_long_cue(
                seg, measurer, layout.caption_size, eff_caption_max_w, warnings,
                uniform_subtitle_lock=uniform_subtitle_lock, protected_terms=protected_terms,
            )
        )

    explicit_kh = keyword_highlight_enabled
    if explicit_kh is None and "keyword_highlight_enabled" in typo_map and isinstance(typo_map["keyword_highlight_enabled"], bool):
        explicit_kh = bool(typo_map["keyword_highlight_enabled"])

    if explicit_kh is not None:
        hl_enabled = bool(explicit_kh)
        auto_highlight = bool(explicit_kh)
    else:
        hl_enabled = True
        auto_highlight = False
        if isinstance(brand_profile, Mapping):
            sub_style = brand_profile.get("subtitle_style")
            if isinstance(sub_style, Mapping) and "highlight_keywords" in sub_style:
                hl_enabled = bool(sub_style["highlight_keywords"])

    eff_body_start_ms = 0
    if body_start_ms is not None and int(body_start_ms) > 0:
        eff_body_start_ms = int(body_start_ms)
    elif title_enable_from_ms is not None and int(title_enable_from_ms) > 0:
        eff_body_start_ms = int(title_enable_from_ms)

    # 先为每条 cue 计算候选高亮，用于执行密度节制门禁（>50% 裁剪至 40%）
    cue_candidates: list[dict[str, Any]] = []
    for idx, cue in enumerate(expanded_cues):
        text = sanitize_ass_text(str(cue.get("text", "")))
        if not text:
            continue
        raw_id = str(cue.get("id") or "")
        base_id = raw_id.split("_a")[0].split("_b")[0].split("_sup")[0]
        cue_start_ms = int(cue.get("start_ms", 0))
        in_cold_open = bool(eff_body_start_ms > 0 and cue_start_ms < eff_body_start_ms)
        cue_hl_ass = hl_ass_secondary if (in_cold_open and sec_accent_hex and not keyword_highlight_color) else hl_ass_primary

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
                terms_for_cue = [(str(t), cue_hl_ass) for t in cue["highlight_terms"] if str(t).strip()]
                is_explicit = True
            elif global_terms:
                terms_for_cue = [(t, cue_hl_ass) for t, _ in global_terms]
            if auto_highlight and not _find_non_overlapping_spans(text, terms_for_cue):
                auto_toks = _extract_auto_highlight_terms(text)
                if auto_toks:
                    terms_for_cue = [(tok, cue_hl_ass) for tok in auto_toks]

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

    # 4. 生成章节导航事件（支持 progress_bar_appear_section="body" 冷开场隐藏与无顶黑精致衬条）
    accent_ass = hex_to_ass_bgr(accent_hex)
    white_ass_override = hex_to_ass_bgr(text_white_hex)
    done_text_ass = hex_to_ass_bgr(done_text_color)
    done_bar_ass = accent_ass

    if progress_bar_enabled is not None:
        progress_enabled = bool(progress_bar_enabled)
    else:
        progress_enabled = True
        if isinstance(brand_profile, Mapping):
            sub_style = brand_profile.get("subtitle_style")
            if isinstance(sub_style, Mapping) and "progress_bar_enabled" in sub_style:
                progress_enabled = bool(sub_style["progress_bar_enabled"])

    nav_start_ms = 0
    if progress_bar_appear_section == "never":
        progress_enabled = False
    elif progress_bar_appear_section == "body":
        nav_start_ms = eff_body_start_ms

    nav_events: list[str] = []
    nav_font_size = 40
    ass_backing_strip_wh: list[int] | None = None
    visible_chapters: list[dict[str, Any]] = []
    filtered_cold_open_chapters = 0
    if progress_enabled and chapters:
        visible_chapters, filtered_cold_open_chapters = normalize_visible_chapters_for_progress_bar(
            chapters,
            appear_section=progress_bar_appear_section,
            body_start_ms=nav_start_ms,
            duration_ms=eff_duration_ms,
        )
        emit_track_slots = nav_start_ms > 0
        emit_backing_strip = (not bool(scrim_enabled)) and (nav_start_ms > 0 or not bool(plate_has_progress_backing))
        backing_box: tuple[int, int, int, int] | None = None
        if emit_backing_strip:
            # 9:16 顶部区域 (y < 0.25) 无右侧交互按钮遮挡，严禁拿 x_max=0.85 砍进度条衬条宽度
            in_top_zone = layout.nav_bar_y < int(layout.height * 0.25)
            strip_bounds = safe_bounds_px if (safe_area_9_16 is not None and not in_top_zone) else None
            backing_box = compute_progress_backing_strip_box(layout, safe_bounds=strip_bounds)
            ass_backing_strip_wh = [
                backing_box[0],
                backing_box[1],
                backing_box[2] - backing_box[0],
                backing_box[3] - backing_box[1],
            ]

        nav_events, nav_font_size = _resolve_chapter_nav_events(
            visible_chapters,
            layout=layout,
            duration_ms=eff_duration_ms,
            tail_hold_ms=tail_hold_ms,
            measurer=measurer,
            accent_ass=accent_ass,
            done_text_ass=done_text_ass,
            done_bar_ass=done_bar_ass,
            appear_from_ms=nav_start_ms,
            emit_backing_strip=emit_backing_strip,
            backing_strip_box=backing_box,
            emit_track_slots=emit_track_slots,
            track_rgba_color=track_rgba_color,
        )

    # 5. 生成双行防溢屏字幕事件（Layer 3 + 可选柔和渐入 \fad，绝不做 wordKaraoke）
    raw_fade = subtitle_fade_ms if subtitle_fade_ms is not None else typo_map.get("subtitle_fade_ms")
    fade_in_ms, fade_out_ms = _normalize_fade_pair(raw_fade)

    caption_events: list[str] = []
    caption_debug: list[dict[str, Any]] = []
    final_highlighted_count = 0

    for item in cue_candidates:
        cue = item["cue"]
        text = item["text"]
        split_idx, scale_pct = find_best_split(
            text, measurer, layout.caption_size, eff_caption_max_w, uniform_subtitle_lock=uniform_subtitle_lock,
        )
        cue_y = eff_caption_y
        if not uniform_subtitle_lock and enforce_safe_area and safe_bounds_px is not None:
            _, _, y_min_px, y_max_px = safe_bounds_px
            max_cap_y = y_max_px - pad_y_bottom
            line_count_est = 2 if split_idx is not None else 1
            hl_factor = 1.06 if item["terms"] else 1.0
            height_mult = 2.3 if line_count_est == 2 else 1.15
            needed_h = int(math.ceil(layout.caption_size * (scale_pct / 100.0) * hl_factor * height_mult)) + pad_y_top
            if cue_y - needed_h < y_min_px:
                avail_total_h = max_cap_y - y_min_px
                if avail_total_h >= needed_h:
                    cue_y = min(max_cap_y, y_min_px + needed_h)
                elif safe_area_policy == "strict":
                    raise SafeAreaViolationError(
                        field="caption",
                        axis="y",
                        value=cue_y - needed_h,
                        min_px=y_min_px,
                        max_px=y_max_px,
                    )
                else:
                    avail_text_h = avail_total_h - pad_y_top
                    if avail_text_h <= 0:
                        raise SafeAreaViolationError(
                            field="caption",
                            axis="y",
                            value=y_min_px,
                            min_px=y_min_px,
                            max_px=y_max_px,
                        )
                    fit_scale = int(
                        math.floor(
                            (avail_text_h / max(1.0, layout.caption_size * hl_factor * height_mult)) * 100.0
                        )
                    )
                    if fit_scale < 20:
                        raise SafeAreaViolationError(
                            field="caption",
                            axis="y",
                            value=cue_y - needed_h,
                            min_px=y_min_px,
                            max_px=y_max_px,
                        )
                    scale_pct = min(scale_pct, fit_scale)
                    cue_y = max_cap_y
                    safe_area_clamped = True

        rendered_text, matched = inject_highlights_across_newline(
            text,
            split_idx,
            item["terms"],
            white_ass_override,
            base_scale_pct=scale_pct,
            uniform_subtitle_lock=uniform_subtitle_lock,
        )
        if matched:
            final_highlighted_count += 1

        c_start = int(cue["start_ms"])
        c_end = int(cue["end_ms"])
        start_s = format_ass_time(c_start)
        end_s = format_ass_time(c_end)

        fad_override = ""
        if fade_in_ms > 0:
            cue_dur = max(1, c_end - c_start)
            eff_fi = min(fade_in_ms, max(1, cue_dur // 3))
            eff_fo = min(fade_out_ms, max(1, cue_dur // 3))
            fad_override = f"\\fad({eff_fi},{eff_fo})"

        dialogue = (
            f"Dialogue: 3,{start_s},{end_s},Cap,,0,0,0,,"
            f"{{\\an2\\pos({eff_caption_x},{cue_y}){fad_override}}}{rendered_text}"
        )
        caption_events.append(dialogue)

        lines = rendered_text.split("\\N")
        caption_debug.append(
            {
                "id": cue.get("id"),
                "start_ms": c_start,
                "end_ms": c_end,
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

    if enforce_safe_area:
        assert norm_safe_area is not None
        if custom_narrow_x:
            x_min_px, x_max_px, _, _ = safe_area_to_pixels(norm_safe_area, layout.width, layout.height)
            cap_margin_l = x_min_px
            cap_margin_r = max(0, layout.width - x_max_px)
        else:
            # 9:16 居中主字幕采用严格左右对称留白 MarginL=72, MarginR=72，中心精确锁死 x=540
            cap_margin_l = 72
            cap_margin_r = 72
        cap_margin_v = max(60, layout.height - eff_caption_y)
    elif layout.aspect_ratio == "9x16":
        cap_margin_l = 72
        cap_margin_r = 72
        cap_margin_v = max(60, layout.height - eff_caption_y)
    else:
        cap_margin_l = 64
        cap_margin_r = 64
        cap_margin_v = max(60, layout.height - eff_caption_y)

    cap_style_line = _build_cap_style_line(
        family=family,
        layout=layout,
        white_style_ass=white_style_ass,
        subtitle_backdrop=subtitle_backdrop,
        margin_l=cap_margin_l,
        margin_r=cap_margin_r,
        margin_v=cap_margin_v,
    )

    header_lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {layout.width}",
        f"PlayResY: {layout.height}",
        "WrapStyle: 2",
        "ScaledBorderAndShadow: yes",
        f"; subtitle_backdrop: {subtitle_backdrop}",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
        "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Nav,{family},{nav_font_size},{muted_style_ass},{muted_style_ass},&H38000000,&H99000000,"
        f"0,0,0,0,100,100,0,0,1,1.8,1.0,5,0,0,0,1",
        cap_style_line,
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
        "caption_font_size": layout.caption_size,
        "title_font_size": layout.title_size,
        "nav_font_size": nav_font_size,
        "progress_bar_enabled": progress_enabled,
        "progress_bar_appear_section": progress_bar_appear_section,
        "progress_bar_start_ms": nav_start_ms,
        "progress_backing_strip": ass_backing_strip_wh,
        "filtered_cold_open_chapters": filtered_cold_open_chapters,
        "subtitle_backdrop": subtitle_backdrop,
        "uniform_subtitle_lock": uniform_subtitle_lock,
        "keyword_highlight_enabled": bool(hl_enabled),
        "auto_keyword_highlight": bool(auto_highlight),
        "subtitle_fade_ms": [fade_in_ms, fade_out_ms] if fade_in_ms > 0 else None,
        "word_karaoke_enabled": False,
        "caption_x": eff_caption_x,
        "caption_y": eff_caption_y,
        "caption_y_ratio": round(eff_caption_y / max(1, layout.height), 4),
        "caption_max_w": eff_caption_max_w,
        "safe_area_9_16": norm_safe_area,
        "safe_area_clamped": safe_area_clamped,
        "chapter_count": len(visible_chapters) if progress_enabled else 0,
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
    "VALID_SUBTITLE_BACKDROPS",
    "apply_suppress_ranges",
    "build_ass",
    "find_best_split",
    "format_ass_time",
    "hex_to_ass_bgr",
    "inject_highlights_across_newline",
    "is_cjk_char",
    "is_latin_token_char",
    "merge_suppress_ranges",
    "normalize_visible_chapters_for_progress_bar",
    "parse_srt_segments",
    "prepare_fontsdir_symlink",
    "sanitize_ass_text",
    "split_long_cue",
]
