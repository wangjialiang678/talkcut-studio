"""统一中文文本规范化引擎（供 retake_align 与 export_qa 共享，纯 stdlib 零依赖）。"""

from __future__ import annotations

import re
import unicodedata

_CN_DIGITS: dict[str, int] = {
    "零": 0,
    "〇": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}

_CN_SMALL_UNITS: dict[str, int] = {
    "十": 10,
    "百": 100,
    "千": 1000,
}

_CN_LARGE_UNITS: dict[str, int] = {
    "万": 10_000,
    "亿": 100_000_000,
}

_CN_NUM_TOKEN_RE = re.compile(r"[零〇一二两三四五六七八九十百千万亿]+")

# 常见 ASR 同音字等价折叠表（仅用于对齐与切点回检对比，绝不改写原稿）
_HOMOPHONE_MAP: dict[str, str] = str.maketrans(
    {
        "她": "他",
        "它": "他",
        "牠": "他",
        "地": "的",
        "得": "的",
        "哪": "那",
        "作": "做",
        "再": "在",
        "象": "像",
        "既": "即",
    }
)

# 常见简繁高频字基础归一（防止部分本地模型偶发繁体字干扰比对）
_TRAD_TO_SIMP: dict[int, int] = str.maketrans(
    {
        "這": "这",
        "個": "个",
        "們": "们",
        "為": "为",
        "與": "与",
        "從": "从",
        "來": "来",
        "時": "时",
        "說": "说",
        "對": "对",
        "會": "会",
        "點": "点",
        "樣": "样",
        "實": "实",
        "際": "际",
        "問": "问",
        "題": "题",
        "經": "经",
        "過": "过",
        "還": "还",
        "進": "进",
        "開": "开",
        "關": "关",
        "學": "学",
        "習": "习",
        "應": "应",
        "該": "该",
        "現": "现",
        "發": "发",
        "變": "变",
        "體": "体",
        "業": "业",
        "兩": "两",
        "萬": "万",
        "億": "亿",
    }
)


def _parse_cn_number_chunk(token: str) -> str:
    """将单个中文数字串转为阿拉伯数字字符串。"""

    if not token:
        return token

    has_unit = any(ch in _CN_SMALL_UNITS or ch in _CN_LARGE_UNITS for ch in token)
    if not has_unit:
        # 纯逐位数字串（如 二〇二六 -> 2026、两 -> 2）
        return "".join(str(_CN_DIGITS[ch]) for ch in token)

    # 单个大单位（如“万一”中的“万”或“千万”作为副词）容易误伤，但独立“十/百”仍按数词处理
    if len(token) == 1 and token in _CN_LARGE_UNITS:
        return token

    total = 0
    section = 0
    current_digit: int | None = None
    last_unit = 1
    had_zero = False

    for ch in token:
        if ch in _CN_DIGITS:
            digit = _CN_DIGITS[ch]
            if digit == 0:
                had_zero = True
                current_digit = None
            else:
                current_digit = digit
        elif ch in _CN_SMALL_UNITS:
            unit = _CN_SMALL_UNITS[ch]
            multiplier = 1 if current_digit is None else current_digit
            section += multiplier * unit
            current_digit = None
            last_unit = unit
            had_zero = False
        elif ch in _CN_LARGE_UNITS:
            large = _CN_LARGE_UNITS[ch]
            if current_digit is not None:
                section += current_digit
                current_digit = None
            if section == 0:
                section = 1
            total += section * large
            section = 0
            last_unit = large
            had_zero = False

    if current_digit is not None:
        # 口语简写：如“一百五”=150、“两千三”=2300；若前有“零”如“一百零五”=105
        if not had_zero and last_unit >= 100:
            section += current_digit * (last_unit // 10)
        else:
            section += current_digit

    return str(total + section)


def cn_numbers_to_digits(text: str) -> str:
    """口语中文数字 → 阿拉伯数字（零/〇/一/二/两..亿），例：二十五→25、一百零五→105、二〇二六→2026。"""

    if not text:
        return ""
    text = text.translate(_TRAD_TO_SIMP)
    return _CN_NUM_TOKEN_RE.sub(lambda m: _parse_cn_number_chunk(m.group(0)), text)


def strip_punctuation_and_space(text: str) -> str:
    """去除全部空白、标点、符号、引号（含「」『』《》【】）与控制字符。"""

    out: list[str] = []
    for ch in text:
        cat = unicodedata.category(ch)
        if cat and cat[0] in {"P", "S", "Z", "C"}:
            continue
        out.append(ch)
    return "".join(out)


def canonical_qa_text(
    text: str,
    *,
    normalize_homophones: bool = True,
) -> str:
    """NFKC + 简繁归一 + 转小写 + 去标点空白 + 中文数字归一 + 可选同音字等价折叠。"""

    if not text:
        return ""
    norm = unicodedata.normalize("NFKC", text).translate(_TRAD_TO_SIMP).lower()
    norm = strip_punctuation_and_space(norm)
    norm = cn_numbers_to_digits(norm)
    if normalize_homophones:
        norm = norm.translate(_HOMOPHONE_MAP)
    return norm


def canonical_text(text: str, *, normalize_homophones: bool = True) -> str:
    """供重读对齐与比对调用的标准文本规范化入口。"""

    return canonical_qa_text(text, normalize_homophones=normalize_homophones)


__all__ = [
    "canonical_qa_text",
    "canonical_text",
    "cn_numbers_to_digits",
    "strip_punctuation_and_space",
]
