from __future__ import annotations

import unicodedata
from collections.abc import Sequence
from typing import AbstractSet, Any

from .filler_detect import STUTTER_SINGLE_CHARS

_REPEAT_CONTRACTION_EXCEPTIONS = {"最"}


def join_tokens(tokens: Sequence[Any]) -> str:
    """按编辑器 valid_tokens 约定拼回句子文本。"""
    output = ""
    for token in tokens:
        text = _token_text(token)
        if (
            output
            and _is_ascii_letter(output[-1])
            and text
            and _is_ascii_letter(text[0])
        ):
            output += " "
        output += text
    return output


def match_span(
    tokens: Sequence[Any],
    span_text: str,
    occupied: AbstractSet[int] | None = None,
) -> tuple[int, int] | None:
    """把逐字 span 映射为首个未占用的 valid_tokens 闭区间。"""
    if not isinstance(span_text, str) or not span_text:
        return None

    located = _locate_span(tokens, span_text, occupied)
    return None if located is None else located[2]


def sanitize_cut(
    tokens: Sequence[Any],
    span_text: str,
    occupied: AbstractSet[int] | None = None,
) -> tuple[int, int] | None:
    """定位 AI 剪除文本，并保护合法叠词与重复内容的最后一份。"""
    if not isinstance(span_text, str) or not span_text:
        return None

    repeat_unit, repeat_count = _shortest_repeat(span_text.strip())
    if repeat_count >= 2 and len(repeat_unit) == 1:
        if repeat_unit.isdigit() or (
            repeat_unit not in STUTTER_SINGLE_CHARS
            and repeat_unit not in _REPEAT_CONTRACTION_EXCEPTIONS
        ):
            return None

    located = _locate_span(tokens, span_text, occupied)
    if located is None:
        return None
    span_start, span_end, matched, token_ranges = located
    if repeat_count < 2 and _exact_token_interval(
        token_ranges,
        span_start,
        span_end,
    ) is None:
        return None

    deletion_unit = span_text
    if repeat_count >= 2:
        contracted_text = _repeat_text(repeat_unit, repeat_count - 1)
        if not contracted_text or not span_text.startswith(contracted_text):
            return None
        contracted_end = span_start + len(contracted_text)
        contracted = _exact_token_interval(
            token_ranges,
            span_start,
            contracted_end,
        )
        if contracted is None:
            return None
        matched = contracted
        deletion_unit = repeat_unit

    start_token, end_token = matched
    occupied_tokens = occupied or set()
    if _has_legal_adjacent_reduplication(
        tokens,
        start_token,
        end_token,
        deletion_unit,
    ):
        return None
    if _has_occupied_adjacent_copy(
        tokens,
        start_token,
        end_token,
        deletion_unit,
        occupied_tokens,
    ):
        return None
    return matched


def _joined_text_and_ranges(
    tokens: Sequence[Any],
) -> tuple[str, list[tuple[int, int]]]:
    output = ""
    ranges: list[tuple[int, int]] = []
    for token in tokens:
        text = _token_text(token)
        if (
            output
            and _is_ascii_letter(output[-1])
            and text
            and _is_ascii_letter(text[0])
        ):
            output += " "
        start = len(output)
        output += text
        ranges.append((start, len(output)))
    return output, ranges


def _token_text(token: Any) -> str:
    if isinstance(token, dict):
        value = token.get("text", "")
    elif isinstance(token, str):
        value = token
    else:
        value = getattr(token, "text", "")
    return "" if value is None else str(value)


def _is_ascii_letter(character: str) -> bool:
    return "A" <= character <= "Z" or "a" <= character <= "z"


def _shortest_repeat(text: str) -> tuple[str, int]:
    for unit_length in range(1, len(text) // 2 + 1):
        if len(text) % unit_length:
            continue
        unit = text[:unit_length]
        copies = len(text) // unit_length
        if copies >= 2 and unit * copies == text:
            return unit, copies

    words = text.split(" ")
    for unit_word_count in range(1, len(words) // 2 + 1):
        if len(words) % unit_word_count:
            continue
        unit_words = words[:unit_word_count]
        copies = len(words) // unit_word_count
        unit = " ".join(unit_words)
        if copies >= 2 and _repeat_text(unit, copies) == text:
            return unit, copies
    return text, 1


def _repeat_text(unit: str, copies: int) -> str:
    separator = " " if _is_ascii_letter(unit[-1]) and _is_ascii_letter(unit[0]) else ""
    return separator.join([unit] * copies)


def _locate_span(
    tokens: Sequence[Any],
    span_text: str,
    occupied: AbstractSet[int] | None,
) -> tuple[int, int, tuple[int, int], list[tuple[int, int]]] | None:
    joined, token_ranges = _joined_text_and_ranges(tokens)
    occupied_tokens = occupied or set()
    search_from = 0
    while True:
        span_start = joined.find(span_text, search_from)
        if span_start < 0:
            return None
        span_end = span_start + len(span_text)
        covered = _covered_token_interval(token_ranges, span_start, span_end)
        if covered is not None and not any(
            index in occupied_tokens
            for index in range(covered[0], covered[1] + 1)
        ):
            return span_start, span_end, covered, token_ranges
        search_from = span_start + 1


def _covered_token_interval(
    token_ranges: Sequence[tuple[int, int]],
    span_start: int,
    span_end: int,
) -> tuple[int, int] | None:
    covered = [
        index
        for index, (token_start, token_end) in enumerate(token_ranges)
        if token_start < span_end and token_end > span_start
    ]
    if not covered:
        return None
    return covered[0], covered[-1]


def _exact_token_interval(
    token_ranges: Sequence[tuple[int, int]],
    span_start: int,
    span_end: int,
) -> tuple[int, int] | None:
    covered = _covered_token_interval(token_ranges, span_start, span_end)
    if covered is None:
        return None
    start_token, end_token = covered
    if token_ranges[start_token][0] != span_start:
        return None
    if token_ranges[end_token][1] != span_end:
        return None
    return covered


def _has_legal_adjacent_reduplication(
    tokens: Sequence[Any],
    start_token: int,
    end_token: int,
    deletion_unit: str,
) -> bool:
    unit = _strip_boundary_punctuation(deletion_unit)
    if (
        len(unit) != 1
        or unit in STUTTER_SINGLE_CHARS
        or unit in _REPEAT_CONTRACTION_EXCEPTIONS
    ):
        return False
    joined, token_ranges = _joined_text_and_ranges(tokens)
    span_start = token_ranges[start_token][0]
    span_end = token_ranges[end_token][1]
    return _adjacent_character_is(
        joined,
        span_start - 1,
        -1,
        unit,
    ) or _adjacent_character_is(
        joined,
        span_end,
        1,
        unit,
    )


def _adjacent_character_is(
    text: str,
    start_index: int,
    step: int,
    target: str,
) -> bool:
    index = start_index
    while 0 <= index < len(text):
        character = text[index]
        if not _is_boundary_character(character):
            return character == target
        index += step
    return False


def _has_occupied_adjacent_copy(
    tokens: Sequence[Any],
    start_token: int,
    end_token: int,
    deletion_unit: str,
    occupied: AbstractSet[int],
) -> bool:
    return _adjacent_copy_is_occupied(
        tokens,
        start_token - 1,
        -1,
        deletion_unit,
        occupied,
    ) or _adjacent_copy_is_occupied(
        tokens,
        end_token + 1,
        1,
        deletion_unit,
        occupied,
    )


def _adjacent_copy_is_occupied(
    tokens: Sequence[Any],
    start_index: int,
    step: int,
    deletion_unit: str,
    occupied: AbstractSet[int],
) -> bool:
    return _adjacent_copy_matches(
        tokens,
        start_index,
        step,
        deletion_unit,
        occupied=occupied,
    )


def _adjacent_copy_matches(
    tokens: Sequence[Any],
    start_index: int,
    step: int,
    deletion_unit: str,
    occupied: AbstractSet[int] | None,
) -> bool:
    texts: list[str] = []
    indexes: list[int] = []
    index = start_index
    while 0 <= index < len(tokens):
        text = _strip_boundary_punctuation(_token_text(tokens[index]))
        if text:
            if step < 0:
                texts.insert(0, text)
            else:
                texts.append(text)
            indexes.append(index)
            candidate = join_tokens(texts)
            if len(candidate) >= len(deletion_unit):
                if candidate != deletion_unit:
                    return False
                return occupied is None or all(
                    token_index in occupied for token_index in indexes
                )
        index += step
    return False


def _strip_boundary_punctuation(text: str) -> str:
    start = 0
    end = len(text)
    while start < end and _is_boundary_character(text[start]):
        start += 1
    while end > start and _is_boundary_character(text[end - 1]):
        end -= 1
    return text[start:end]


def _is_boundary_character(character: str) -> bool:
    return character.isspace() or unicodedata.category(character).startswith("P")
