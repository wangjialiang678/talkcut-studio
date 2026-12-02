"""展示字幕自动精校层（Layer 1 纯标准库）。

铁律：
- 绝不修改 `handoff.json` 原始口播真理源与 `edited.mp4` 底片音频；
- 本模块仅产出展示字幕层（`subtitle_polished.srt` + `subtitle_polish_diff.json`），
  供 Gate 2 高亮 diff 人工确认后喂给 `visual_ass` 渲染；
- 严格仅使用 Python 3.11+ 标准库，满足 Layer 1 AST 零重依赖红线。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import copy
import difflib
import html
import json
import math
import os
from pathlib import Path
import re
import tempfile
from typing import Any


SUBTITLE_POLISH_SCHEMA = "talkcut.subtitle_polish/v1"
DEFAULT_MAX_CHARS_PER_LINE = 18
DEFAULT_MIN_BACKCHANNEL_MS = 800
DEFAULT_MAX_DURATION_MS = 4500
DEFAULT_MERGE_GAP_MS = 450
DEFAULT_OVERLAP_MERGE_GAP_MS = 650

# ============ 标点、拉丁原子与中文词法表 ============

_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
_LATIN_ATOM_RE = re.compile(r"[A-Za-z0-9._+\-/%]")
_PUNCT_STRIP_RE = re.compile(r"[\s，。！？；：、,.!?;:~…—\-·\"'“”‘’「」『』【】（）()\[\]]+")
_TRAILING_PUNCT_RE = re.compile(r"[，。！？；：、,.!?;:~…—\s]+$")
_SRT_TIME_RE = re.compile(
    r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d{1,2}):(\d{2}):(\d{2})[,.](\d{3})"
)

_HEAD_FORBIDDEN: frozenset[str] = frozenset("，。！？；：、）】》”’」』,.!?;:)]}")
_TAIL_FORBIDDEN: frozenset[str] = frozenset("（【《“‘「『([{")
_CLAUSE_PUNCT: frozenset[str] = frozenset("，。！？；：,;!?:")

# 极短捧哏/纯应和词表（< min_backchannel_ms 时标记 hidden: true）
_PURE_BACKCHANNEL_EXACT: frozenset[str] = frozenset(
    {
        "哦",
        "哦哦",
        "哦哦哦",
        "噢",
        "噢噢",
        "对",
        "对对",
        "对对对",
        "对吧",
        "对的",
        "对呀",
        "对啊",
        "嗯",
        "嗯嗯",
        "嗯嗯嗯",
        "嗯哼",
        "啊",
        "啊啊",
        "啊对",
        "啊对对",
        "那",
        "是的",
        "是的是的",
        "是",
        "是啊",
        "是吧",
        "呃",
        "额",
        "唉",
        "哎",
    }
)

# 语义确认短词（如「好。」「好的。」「行。」）：仅在极短闪屏（< 450ms）时隐藏，绝不无条件吞掉 500ms+ 独白确认句
_SOFT_CONFIRMATION_BACKCHANNELS: frozenset[str] = frozenset({"好", "好的", "好好", "好吧", "行"})
_SOFT_CONFIRMATION_MAX_MS = 450

# 跨条硬劈句前段残缺虚词/连接短语
_INCOMPLETE_LEADINS: frozenset[str] = frozenset(
    {
        "也不是",
        "不是",
        "就是",
        "那",
        "然后",
        "因为",
        "所以",
        "但是",
        "而且",
        "其实",
        "比如说",
        "也就是说",
        "还有",
        "就是说",
        "甚至",
        "不过",
        "如果",
        "虽然",
    }
)

# 跨条劈句前段不完整动宾/助词收尾
_INCOMPLETE_PREDICATE_SUFFIXES: tuple[str, ...] = (
    "已经开始",
    "就已经开始",
    "开始",
    "正在",
    "将会",
    "就会",
    "准备",
    "想要",
    "觉得未来大学",
    "未来大学",
)

# 后段直接承接前句的谓语/续接开头
_CONTINUATION_PREFIXES: tuple[str, ...] = (
    "说，",
    "说,",
    "就会",
    "就能",
    "将会",
    "就已经",
    "就这个",
    "这个就业率",
    "已经开始",
)

# 高置信度中文单字口吃（仅针对明确口吃代词/虚词及已验证词首口吃，绝不误伤跨词同字如「各国国民」）
_ALWAYS_STUTTER_CHARS: frozenset[str] = frozenset(
    "从我你他她它没这那就去春返预炸很"
)

# 可判定重复「一」的数量短语。
_ONE_COUNT_PHRASES: tuple[str, ...] = ("部分", "个", "些", "件", "次", "种")

# 合法中文 AA 叠词白名单（绝不误删）
_VALID_AA_ALLOWLIST: frozenset[str] = frozenset(
    "常慢看想试天年人个家好刚渐仅往轻悄满等哈嘿谢爸妈哥姐弟妹爷奶宝星泡点微恰偏统通单独"
    "大小长短高低深早远紧真明甜静稳整密清白黑红绿蓝圆快老多少一二三四五六七八九十百千万"
    "层步次代件句字条声阵丝滴片群双对份种边面角处时日月岁分秒头前后左右上下里外源纷欣默堂"
    "津跃滔洋息赫耿窃啧喃走坐笑写读学算问找查听说聊玩吃喝尝摸拍敲擦洗转歇停帮拉推抱逛划画"
    "切折铺开关升降落浮漂飘荡绕闪眨盯瞧望喊唱念讲谈测验修改补搭做管护防躲追抓提扶牵带指流"
    "涌喷冒滚呼呜嗡哗咚砰啪叮当哒咔刷嘶滋哇呀哼嘘呵嘻越非是生世反复起伏曲折磕绊沟坎风雨山"
    "水花草瓶罐坛框道来进出"
)

# 合法中文 ABAB 叠词白名单（强调词/动词重叠，绝不误删）
_VALID_ABAB_ALLOWLIST: frozenset[str] = frozenset(
    {
        "非常非常",
        "特别特别",
        "很多很多",
        "很大很大",
        "很小很小",
        "很早很早",
        "很久很久",
        "一点一点",
        "一步一步",
        "一天一天",
        "一年一年",
        "一个一个",
        "一次一次",
        "研究研究",
        "讨论讨论",
        "考虑考虑",
        "商量商量",
        "沟通沟通",
        "交流交流",
        "了解了解",
        "学习学习",
        "练习练习",
        "准备准备",
        "整理整理",
        "休息休息",
        "活动活动",
        "收拾收拾",
        "观察观察",
        "体验体验",
        "感受感受",
        "体会体会",
        "反思反思",
        "总结总结",
        "检查检查",
        "测试测试",
        "调整调整",
        "打听打听",
    }
)

# 语义切分优先断点词（位于右侧句首或左侧句尾）
_SEMANTIC_SPLIT_RIGHT_PREFIXES: tuple[str, ...] = (
    "然后",
    "但是",
    "因为",
    "所以",
    "包括",
    "其实",
    "而且",
    "或者",
    "不过",
    "如果",
    "当然",
    "首先",
    "其次",
    "第二个",
    "第一件事",
    "但是当时",
    "但是互联网",
    "所以我",
    "就那个时候",
    "就大家",
    "就有点",
    "等到",
    "他们",
    "现在",
    "当时",
    "底",
)
_SEMANTIC_SPLIT_LEFT_SUFFIXES: tuple[str, ...] = (
    "的时候",
    "之后",
    "的话",
    "也好",
    "来讲",
    "来说",
    "思考的话",
    "出来",
)

# 句中常见孤立口癖与跨字短距抢改重复模式
_TRIPLE_CJK_RE = re.compile(r"([\u4e00-\u9fff])\1{2,}")
_MULTI_CJK_STUTTER_RE = re.compile(r"([\u4e00-\u9fff]{2,4})\1+")
_DOUBLE_CJK_RE = re.compile(r"([\u4e00-\u9fff])\1")
_CROSS_PRONOUN_RESTART_RE = re.compile(r"我(当时|觉得|其实|那个)我(?!们|的)")
_CROSS_QU_RESTART_RE = re.compile(r"(?<![过来回失离除删减省])去([\u4e00-\u9fff]{1,3})去(?=[\u4e00-\u9fff])")
_CROSS_QU_MID_FORBIDDEN: frozenset[str] = frozenset("去不没别能要想愿敢了过着的呢吧吗啊")
_CROSS_QU_NEXT_FORBIDDEN: frozenset[str] = frozenset("了过的吧吗啊呢年世向处留除掉")
_JIUSHI_JIUXIANG_RE = re.compile(r"就是[，,、]?就像")
_BROKEN_NUMERAL_TAIL_RE = re.compile(r"(差不多)?([一二三四五六七八九十])[。，,]?$")
_FRACTION_HEAD_RE = re.compile(r"^\d+/\d+")
_REPEATED_FILLER_RE = re.compile(r"(?:嗯{2,}|呃{2,}|额{2,})[，,、]?")
_LEADING_INTERJECTION_RE = re.compile(r"^(?:呃|额|嗯|啊)[，,、]+")
_MID_FILLER_PUNCT_RE = re.compile(r"([，,。！？；：、])(?:呃|额|嗯)[，,、]+")
_FILLER_DUNHAO_RE = re.compile(r"(?:呃|额|嗯)、")
_BARE_ER_WITH_COMMA_RE = re.compile(r"(?<!打)(?:呃|额)([，,])")
_BARE_ER_RE = re.compile(r"(?<!打)呃(?!逆)")
_TRAILING_EN_RE = re.compile(r"嗯([。！？.!?,，]?)$")
_DOUBLE_PUNCT_RE = re.compile(r"([，,、]){2,}")
_COMMA_BEFORE_END_RE = re.compile(r"[，,、]([。！？.!?])")


# ============ 基础工具函数 ============


def _is_cjk(ch: str) -> bool:
    return bool(ch and _CJK_CHAR_RE.match(ch))


def _is_latin_atom(ch: str) -> bool:
    return bool(ch and _LATIN_ATOM_RE.match(ch))


def _strip_punct_core(text: str) -> str:
    return _PUNCT_STRIP_RE.sub("", str(text or ""))


def _strip_trailing_punct(text: str) -> str:
    return _TRAILING_PUNCT_RE.sub("", str(text or "").strip())


def format_srt_timestamp(ms: int) -> str:
    """将毫秒转为标准 SRT 时间戳 `HH:MM:SS,mmm`。"""

    clamped = max(0, int(round(ms)))
    millis = clamped % 1000
    total_s = clamped // 1000
    sec = total_s % 60
    total_m = total_s // 60
    minute = total_m % 60
    hour = total_m // 60
    return f"{hour:02d}:{minute:02d}:{sec:02d},{millis:03d}"


def parse_srt(srt_text: str) -> list[dict[str, Any]]:
    """纯标准库 SRT 解析器，返回统一 segment 列表（方便测试与脚本直调）。"""

    segments: list[dict[str, Any]] = []
    blocks = re.split(r"\r?\n\s*\r?\n", str(srt_text or "").strip())
    for idx, block in enumerate(blocks, start=1):
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if not lines:
            continue
        match = None
        time_line_idx = -1
        for li, ln in enumerate(lines):
            m = _SRT_TIME_RE.search(ln)
            if m:
                match = m
                time_line_idx = li
                break
        if match is None or time_line_idx < 0:
            continue
        h1, m1, s1, ms1, h2, m2, s2, ms2 = (int(g) for g in match.groups())
        start_ms = ((h1 * 60 + m1) * 60 + s1) * 1000 + ms1
        end_ms = ((h2 * 60 + m2) * 60 + s2) * 1000 + ms2
        text = " ".join(lines[time_line_idx + 1 :]).strip()
        if end_ms > start_ms and text:
            segments.append(
                {
                    "id": f"seg_{idx:04d}",
                    "start_ms": start_ms,
                    "end_ms": end_ms,
                    "text": text,
                }
            )
    return segments


def _parse_optional_ms(val: Any, *, is_seconds: bool = False) -> int | None:
    """安全解析词级时间戳字段，跳过 None / bool / NaN / Inf / 非法字符串。"""

    if val is None or isinstance(val, bool):
        return None
    try:
        fval = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(fval):
        return None
    return int(round(fval * 1000.0)) if is_seconds else int(round(fval))


def _extract_word_items(seg: Mapping[str, Any]) -> tuple[list[dict[str, Any]], str]:
    """统一抽取词级时间戳列表，同时兼容 `words[]` 与 `tokens[]`。"""

    raw_list: Any = None
    source_key = "words"
    if isinstance(seg.get("words"), list) and seg["words"]:
        raw_list = seg["words"]
        source_key = "words"
    elif isinstance(seg.get("tokens"), list) and seg["tokens"]:
        raw_list = seg["tokens"]
        source_key = "tokens"
    else:
        return [], source_key

    out: list[dict[str, Any]] = []
    for item in raw_list:
        if not isinstance(item, Mapping):
            continue
        w_text = str(item.get("text") if item.get("text") is not None else (item.get("word") or ""))
        if not w_text:
            continue
        ws: int | None = None
        we: int | None = None
        if "start_ms" in item and "end_ms" in item:
            ws = _parse_optional_ms(item.get("start_ms"), is_seconds=False)
            we = _parse_optional_ms(item.get("end_ms"), is_seconds=False)
        elif "start" in item and "end" in item:
            ws = _parse_optional_ms(item.get("start"), is_seconds=True)
            we = _parse_optional_ms(item.get("end"), is_seconds=True)
        if ws is None or we is None:
            continue
        if we < ws:
            we = ws
        copied = dict(item)
        copied["text"] = w_text
        copied["start_ms"] = ws
        copied["end_ms"] = we
        out.append(copied)
    return out, source_key


# ============ 阶段 2：跨条硬劈句合并 ============


def _find_boundary_phrase_overlap(prev_core: str, curr_core: str) -> tuple[str | None, int]:
    """检测前句结尾 2..5 字短语是否在后句开头 12 字内重复出现（如 `已经开始。` + `这个就业率已经开始下滑了`）。"""

    max_len = min(5, len(prev_core))
    curr_head = curr_core[:14]
    for length in range(max_len, 1, -1):
        suffix = prev_core[-length:]
        if not all(_is_cjk(ch) for ch in suffix):
            continue
        pos = curr_head.find(suffix)
        if pos >= 0:
            return suffix, pos
    return None, -1


def _try_merge_broken_pair(
    prev: dict[str, Any],
    curr: dict[str, Any],
) -> tuple[dict[str, Any] | None, str | None]:
    """判断相邻两句是否为跨条硬劈句，若是则合并并去除跨界重复词。"""

    prev_text = str(prev["text"]).strip()
    curr_text = str(curr["text"]).strip()
    if not prev_text or not curr_text:
        return None, None

    # 完整疑问句/感叹句不强制向后合并
    if prev_text.endswith(("？", "?", "！", "!")):
        return None, None

    gap_ms = int(curr["start_ms"]) - int(prev["end_ms"])
    if gap_ms < -100 or gap_ms > DEFAULT_OVERLAP_MERGE_GAP_MS:
        return None, None

    prev_core = _strip_trailing_punct(prev_text)
    curr_core = curr_text.lstrip()
    if not prev_core or not curr_core:
        return None, None

    # 不同说话人原则上不跨人合并，仅豁免 ASR 说话人分离对极短 (<600ms) 残缺句首（如 `也不是。` + `说，...`）的误标
    sp_prev = str(prev.get("speaker_id") or "").strip()
    sp_curr = str(curr.get("speaker_id") or "").strip()
    if sp_prev and sp_curr and sp_prev != sp_curr:
        prev_dur = int(prev["end_ms"]) - int(prev["start_ms"])
        is_diarization_glitch = (
            prev_dur < 600
            and gap_ms < 200
            and prev_core in _INCOMPLETE_LEADINS
            and curr_core.startswith(("说，", "说,"))
        )
        if not is_diarization_glitch:
            return None, None

    merged_text: str | None = None
    reason: str | None = None

    # 情形 1：残缺数字 + 分数跨条劈断（如 `...差不多三。` + `1/3的时间在硅谷...`）
    if gap_ms < DEFAULT_MERGE_GAP_MS and _FRACTION_HEAD_RE.match(curr_core):
        m_num = _BROKEN_NUMERAL_TAIL_RE.search(prev_text)
        if m_num:
            prefix = prev_text[: m_num.start(2)]
            merged_text = f"{prefix}{curr_core}"
            reason = "broken_fraction_merge"

    # 情形 2：极短残缺虚词/连接短语（如 `也不是。` + `说，...`、`那。` + `那我我是觉得...`）
    if merged_text is None and gap_ms < DEFAULT_MERGE_GAP_MS and len(prev_core) <= 5:
        is_short_leadin = (
            prev_core in _INCOMPLETE_LEADINS
            or prev_text.endswith(("，", ",", "、"))
            or (len(prev_core) == 1 and curr_core.startswith(prev_core))
        )
        if is_short_leadin and (
            curr_core.startswith(_CONTINUATION_PREFIXES)
            or curr_core.startswith(prev_core)
            or prev_core in _INCOMPLETE_LEADINS
        ):
            # 若跨界首尾完全重字（如 `那。` + `那我...`），去重一次
            if curr_core.startswith(prev_core):
                merged_text = curr_core
            else:
                merged_text = f"{prev_core}{curr_core}"
            reason = "short_fragment_merge"

    # 情形 3：前句以不完整动宾/谓语句号截断，且与后句存在跨界短语重复（如 `...名校已经开始。` + `这个就业率已经开始下滑了。`）
    if merged_text is None and prev_text.endswith("。") and prev_core.endswith(_INCOMPLETE_PREDICATE_SUFFIXES):
        overlap_phrase, overlap_pos = _find_boundary_phrase_overlap(prev_core, curr_core)
        if overlap_phrase is not None:
            trimmed_prev = prev_core[: -len(overlap_phrase)].rstrip("，,、 ")
            trimmed_curr = curr_core
            if overlap_pos == 0:
                merged_text = f"{trimmed_prev}{trimmed_curr}"
            else:
                if trimmed_curr.startswith("这个") and len(trimmed_curr) > 3:
                    trimmed_curr = trimmed_curr[2:]
                sep = "，" if trimmed_prev and not trimmed_prev.endswith(("，", ",", "：")) else ""
                merged_text = f"{trimmed_prev}{sep}{trimmed_curr}"
            reason = "incomplete_predicate_overlap_merge"

    # 情形 4：间隙 < 450ms 且前句以不完整谓语/主语截断 + 后句以谓语续接（如 `...我觉得未来大学。` + `就会，就这个逻辑就不成立了`）
    if merged_text is None and gap_ms < DEFAULT_MERGE_GAP_MS and prev_text.endswith("。"):
        if prev_core.endswith(_INCOMPLETE_PREDICATE_SUFFIXES) or curr_core.startswith(_CONTINUATION_PREFIXES):
            if prev_core and curr_core.startswith(prev_core[-2:]):
                merged_text = f"{prev_core}{curr_core[2:]}"
            else:
                merged_text = f"{prev_core}{curr_core}"
            reason = "incomplete_clause_merge"

    if merged_text is None:
        return None, None

    merged_words = list(prev.get("_words", [])) + list(curr.get("_words", []))
    merged = {
        **prev,
        "id": prev["id"],
        "start_ms": int(prev["start_ms"]),
        "end_ms": max(int(prev["end_ms"]), int(curr["end_ms"])),
        "text": merged_text,
        "speaker_id": curr.get("speaker_id") if curr.get("speaker_id") is not None else prev.get("speaker_id"),
        "_original_text": f"{prev['_original_text']} / {curr['_original_text']}",
        "_source_ids": list(prev["_source_ids"]) + list(curr["_source_ids"]),
        "_words": merged_words,
        "_has_words_field": bool(prev.get("_has_words_field") or curr.get("_has_words_field")),
        "_has_tokens_field": bool(prev.get("_has_tokens_field") or curr.get("_has_tokens_field")),
        "_reasons": list(dict.fromkeys(list(prev.get("_reasons", [])) + ["merged_broken"])),
    }
    return merged, reason


# ============ 阶段 3：去口吃、去无义叹词、压缩高频口癖、词表纠偏 ============


def _clean_stutters(text: str) -> tuple[str, int]:
    """纯减法清理中文单字/双字/多字口吃重复，严守中文合法叠词白名单。"""

    changes = 0
    cur = text

    # 1. 三连及以上单字口吃（如 `从从从`、`就就就`、`我我我`），保留笑声 `哈哈哈`
    def _repl_triple(match: re.Match[str]) -> str:
        nonlocal changes
        ch = match.group(1)
        if ch == "哈":
            return match.group(0)
        changes += 1
        return ch

    cur = _TRIPLE_CJK_RE.sub(_repl_triple, cur)

    # 2. 双字~四字整词连读口吃（如 `只是只是`、`就是就是`、`这个这个`、`然后然后`、`已经开始已经开始`）
    #    循环至不动点以处理嵌套口吃
    for _ in range(3):
        prev_str = cur

        def _repl_multi(match: re.Match[str]) -> str:
            nonlocal changes
            full = match.group(0)
            unit = match.group(1)
            if full in _VALID_ABAB_ALLOWLIST:
                return full
            # 保护 4 字成语式 AABB（如 `高高兴兴` 不会匹配 ABAB，但 `是是` 类除外）
            if len(unit) == 2 and unit[0] == unit[1]:
                return full
            changes += 1
            return unit

        cur = _MULTI_CJK_STUTTER_RE.sub(_repl_multi, cur)
        if cur == prev_str:
            break

    # 3. 双连单字口吃（如 `我我`、`你你`、`没没`、`这这`、`美美`、`返返`、`预预`、`春春`、`炸炸`）
    out_chars: list[str] = []
    i = 0
    n = len(cur)
    while i < n:
        if i + 1 < n and _is_cjk(cur[i]) and cur[i] == cur[i + 1]:
            ch = cur[i]
            prev_is_double = len(out_chars) >= 2 and _is_cjk(out_chars[-1]) and out_chars[-1] == out_chars[-2]
            next_is_double = (i + 3 < n) and _is_cjk(cur[i + 2]) and cur[i + 2] == cur[i + 3]
            next_ch = cur[i + 2] if i + 2 < n else ""

            should_collapse = False
            if prev_is_double or next_is_double:
                # 保护 AABB 四字叠词（如 高高兴兴、平平安安、反反复复）
                should_collapse = False
            elif ch in _ALWAYS_STUTTER_CHARS:
                should_collapse = True
            elif ch == "美":
                # `美美的` / `美美地` / `美美哒` 保留；`美美国` / 独立口吃 `美美` 折叠为 `美`
                should_collapse = next_ch not in ("的", "地", "哒")
            elif ch == "一":
                # 数量短语（一部分、一个）内的重复可确认，保留「一一列出」等用法。
                should_collapse = cur.startswith(_ONE_COUNT_PHRASES, i + 2)
            elif ch not in _VALID_AA_ALLOWLIST:
                # 句首重起不会跨词。句中实词保守保留，例如「各国国民」「工作作风」。
                should_collapse = i == 0 or cur[i - 1] in "，。！？；：、,.!?;:"

            if should_collapse:
                out_chars.append(ch)
                changes += 1
                i += 2
                continue

        out_chars.append(cur[i])
        i += 1

    cur = "".join(out_chars)

    # 4. 跨字短距抢改重复（仅针对明确代词/介词 1–3 字重起与「就是就像」，严守「各国国民」「中国国家」等合法词保护）
    for _ in range(2):
        prev_cross = cur

        cur, c_pron = _CROSS_PRONOUN_RESTART_RE.subn(r"我\1", cur)
        changes += c_pron

        def _repl_cross_qu(match: re.Match[str]) -> str:
            nonlocal changes
            mid = match.group(1)
            if any(ch in _CROSS_QU_MID_FORBIDDEN for ch in mid):
                return match.group(0)
            next_idx = match.end()
            next_ch = cur[next_idx] if next_idx < len(cur) else ""
            if not next_ch or next_ch in _CROSS_QU_NEXT_FORBIDDEN:
                return match.group(0)
            changes += 1
            return f"去{mid}"

        cur = _CROSS_QU_RESTART_RE.sub(_repl_cross_qu, cur)

        cur, c_jj = _JIUSHI_JIUXIANG_RE.subn("就像", cur)
        changes += c_jj

        if cur == prev_cross:
            break

    return cur, changes


def _clean_fillers(text: str) -> tuple[str, int]:
    """清理句首/句中孤立无义叹词与单句内高频（>=3 次）填充词 `这个`。"""

    changes = 0
    cur = text

    def _sub_count(pattern: re.Pattern[str], repl: str, src: str) -> str:
        nonlocal changes
        nxt, cnt = pattern.subn(repl, src)
        changes += cnt
        return nxt

    # 1. 连续多字叹词（如 `嗯嗯嗯，`）
    cur = _sub_count(_REPEATED_FILLER_RE, "", cur)
    # 2. 句首孤立叹词（如 `啊，那你还是很超前的` -> `那你还是很超前的`）
    cur = _sub_count(_LEADING_INTERJECTION_RE, "", cur)
    # 3. 句中带顿号/逗号孤立叹词（如 `呃、`、`嗯、`、`说，呃，`）
    cur = _sub_count(_MID_FILLER_PUNCT_RE, r"\1", cur)
    cur = _sub_count(_FILLER_DUNHAO_RE, "", cur)
    cur = _sub_count(_BARE_ER_WITH_COMMA_RE, r"\1", cur)
    # 4. 句中裸 `呃`（避开 `打呃` / `呃逆`）
    cur = _sub_count(_BARE_ER_RE, "", cur)
    # 5. 句末拖尾 `嗯。`
    cur = _sub_count(_TRAILING_EN_RE, r"\1", cur)

    # 6. 单句内高频填充词 `这个` 压缩（仅清理明确口癖搭配 `的这个` / 虚词后冗余填充，绝不误删排比指代如 `这个项目、这个方向、这个岗位`）
    if cur.count("这个") >= 3:
        # 优先清理 `的这个` -> `的`
        cur, c_de = re.subn(r"的这个", "的", cur)
        changes += c_de
        # 若仍 >= 3 且非顿号排比结构，再清理 `就这个` / `那这个` 等虚词后冗余填充
        if cur.count("这个") >= 3 and "、" not in cur:
            cur, c_aux = re.subn(r"(?<=[就那跟在把])这个(?=[\u4e00-\u9fff])", "", cur)
            changes += c_aux

    # 清理残余双标点与句首残留逗号
    cur = _DOUBLE_PUNCT_RE.sub(r"\1", cur)
    cur = _COMMA_BEFORE_END_RE.sub(r"\1", cur)
    cur = re.sub(r"^[，,、\s]+", "", cur)

    return cur.strip(), changes


def _apply_corrections(text: str, corrections: Mapping[str, str] | None) -> tuple[str, int]:
    """按最长键优先应用可配置同音/术语纠偏词表。"""

    if not corrections:
        return text, 0

    cur = text
    applied = 0
    items = sorted(
        ((str(k), str(v)) for k, v in corrections.items() if str(k)),
        key=lambda kv: len(kv[0]),
        reverse=True,
    )
    for src, dst in items:
        if src == dst:
            continue
        if re.fullmatch(r"[A-Za-z0-9._+\-]+", src):
            # 英文/数字术语：忽略大小写并要求 ASCII 词边界（允许与中文直接相邻，如 `我是md毕业` -> `我是MIT毕业`）
            pat = re.compile(rf"(?<![A-Za-z0-9]){re.escape(src)}(?![A-Za-z0-9])", flags=re.IGNORECASE)
            cur, cnt = pat.subn(dst, cur)
        else:
            cnt = cur.count(src)
            if cnt > 0:
                cur = cur.replace(src, dst)
        applied += cnt
    return cur, applied


def _normalize_spacing(text: str) -> str:
    """保持中文/数字/英文紧凑排版（不插入多余空格，保留英文词间单空格）。"""

    cur = re.sub(r"[ \t\u3000]+", " ", str(text or "")).strip()
    # 移除汉字之间的误插空格
    cur = re.sub(r"(?<=[\u4e00-\u9fff]) (?=[\u4e00-\u9fff])", "", cur)
    # 移除汉字与中文标点之间的空格
    cur = re.sub(r"(?<=[\u4e00-\u9fff]) (?=[，。！？；：、）】》”’])", "", cur)
    cur = re.sub(r"(?<=[，。！？；：、（【《“‘]) (?=[\u4e00-\u9fffA-Za-z0-9])", "", cur)
    # 保持数字/英文与汉字紧凑无多余空格（如 `23 年` -> `23年`，`因为 Claude 这些` -> `因为Claude这些`）
    cur = re.sub(r"(?<=[A-Za-z0-9%]) (?=[\u4e00-\u9fff])", "", cur)
    cur = re.sub(r"(?<=[\u4e00-\u9fff]) (?=[A-Za-z0-9])", "", cur)
    return cur.strip()


# ============ 阶段 4：基于词级时间戳的短句重切 ============


# 切分时尽量不要挂在行尾或行首的黏着功能字
_HANGING_TAIL_CHARS: frozenset[str] = frozenset("的得地个这那很没不在把被给让跟和与于为向从将")
_HANGING_HEAD_CHARS: frozenset[str] = frozenset("了的得地着过们嘛呢吧啊呀哦")


def _build_char_timeline(
    cleaned_text: str,
    start_ms: int,
    end_ms: int,
    words: Sequence[Mapping[str, Any]],
) -> tuple[list[int], list[int], set[int], set[int], bool]:
    """将清洗后文本每个字符精准映射到词级时间戳，并标记真实停顿与词边界。

    返回 `(char_starts, char_ends, pause_boundaries, word_boundaries, used_word_timestamps)`。
    """

    n = len(cleaned_text)
    if n == 0:
        return [], [], set(), set(), False

    if not words:
        span = max(1, end_ms - start_ms)
        starts = [start_ms + int(math.floor(span * i / n)) for i in range(n)]
        ends = [start_ms + int(math.ceil(span * (i + 1) / n)) for i in range(n)]
        return starts, ends, set(), set(), False

    # 从 words[] 构建原始字符时间轴与词边界
    raw_chars: list[str] = []
    raw_starts: list[int] = []
    raw_ends: list[int] = []
    raw_pause_after: set[int] = set()
    raw_word_bounds: set[int] = set()

    prev_we: int | None = None
    for w in words:
        wt = str(w.get("text") or "")
        if not wt:
            continue
        ws = max(start_ms, min(end_ms, int(w["start_ms"])))
        we = max(ws, min(end_ms, int(w["end_ms"])))
        if raw_chars:
            raw_word_bounds.add(len(raw_chars))
            if prev_we is not None and (ws - prev_we) >= 80:
                raw_pause_after.add(len(raw_chars))
        wlen = len(wt)
        wspan = max(0, we - ws)
        for k, ch in enumerate(wt):
            cs = ws + int(math.floor(wspan * k / wlen))
            ce = ws + int(math.ceil(wspan * (k + 1) / wlen))
            raw_chars.append(ch)
            raw_starts.append(cs)
            raw_ends.append(max(cs, ce))
        prev_we = we

    raw_text = "".join(raw_chars)
    if not raw_text:
        span = max(1, end_ms - start_ms)
        starts = [start_ms + int(math.floor(span * i / n)) for i in range(n)]
        ends = [start_ms + int(math.ceil(span * (i + 1) / n)) for i in range(n)]
        return starts, ends, set(), set(), False

    # 用 SequenceMatcher 将 cleaned_text 精确对齐回 raw_text 的字符时间轴
    matcher = difflib.SequenceMatcher(None, raw_text, cleaned_text, autojunk=False)
    c_starts: list[int | None] = [None] * n
    c_ends: list[int | None] = [None] * n
    pause_boundaries: set[int] = set()
    word_boundaries: set[int] = set()

    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for offset in range(j2 - j1):
                ri = i1 + offset
                ji = j1 + offset
                c_starts[ji] = raw_starts[ri]
                c_ends[ji] = raw_ends[ri]
                if ri in raw_pause_after:
                    pause_boundaries.add(ji)
                if ri in raw_word_bounds:
                    word_boundaries.add(ji)
            if i2 in raw_pause_after and j2 < n:
                pause_boundaries.add(j2)
            if i2 in raw_word_bounds and j2 < n:
                word_boundaries.add(j2)
        elif tag == "replace":
            seg_s = raw_starts[i1] if i1 < len(raw_starts) else start_ms
            seg_e = raw_ends[i2 - 1] if i2 - 1 >= 0 and i2 - 1 < len(raw_ends) else end_ms
            seg_e = max(seg_s, seg_e)
            clen = max(1, j2 - j1)
            if j1 > 0:
                word_boundaries.add(j1)
            if j2 < n:
                word_boundaries.add(j2)
            for offset in range(j2 - j1):
                ji = j1 + offset
                c_starts[ji] = seg_s + int(math.floor((seg_e - seg_s) * offset / clen))
                c_ends[ji] = seg_s + int(math.ceil((seg_e - seg_s) * (offset + 1) / clen))

    # 填补极少数插入字符的插值时间
    for j in range(n):
        if c_starts[j] is None:
            left_t = start_ms
            for lj in range(j - 1, -1, -1):
                if c_ends[lj] is not None:
                    left_t = c_ends[lj]  # type: ignore[assignment]
                    break
            right_t = end_ms
            for rj in range(j + 1, n):
                if c_starts[rj] is not None:
                    right_t = c_starts[rj]  # type: ignore[assignment]
                    break
            c_starts[j] = left_t
            c_ends[j] = max(left_t, right_t)

    final_starts = [int(v) if v is not None else start_ms for v in c_starts]
    final_ends = [int(v) if v is not None else end_ms for v in c_ends]
    return final_starts, final_ends, pause_boundaries, word_boundaries, True


def _is_legal_split_index(text: str, idx: int) -> bool:
    if idx <= 0 or idx >= len(text):
        return False
    left_ch = text[idx - 1]
    right_ch = text[idx]
    # 英文/数字/分数原子保护（绝不劈开 ChatGPT、Claude、1/3、23年 的数字或英文）
    if _is_latin_atom(left_ch) and _is_latin_atom(right_ch):
        return False
    if left_ch.isdigit() and right_ch in "年月日天岁倍万亿":
        return False
    if right_ch in _HEAD_FORBIDDEN:
        return False
    if left_ch in _TAIL_FORBIDDEN:
        return False
    return True


def _boundary_break_cost(
    text: str,
    idx: int,
    *,
    pause_boundaries: set[int],
    word_boundaries: set[int],
    has_word_bounds: bool,
) -> float:
    """计算在字符索引 idx 处断句的语言学代价（越小越自然：逗号最优，切词中代价最高）。"""

    left_ch = text[idx - 1]
    right_ch = text[idx]
    cost = 18.0

    if left_ch in _CLAUSE_PUNCT:
        cost = 0.0
    else:
        if text[idx:].startswith(_SEMANTIC_SPLIT_RIGHT_PREFIXES):
            cost -= 8.0
        if text[:idx].endswith(_SEMANTIC_SPLIT_LEFT_SUFFIXES):
            cost -= 6.0
        if idx in pause_boundaries:
            cost -= 6.0
        if has_word_bounds:
            if idx in word_boundaries:
                cost -= 5.0
            else:
                # 严厉惩罚劈开 ASR 完整词（如 `意|义`、`到|底`、`计|算机`）
                cost += 28.0
        if left_ch in _HANGING_TAIL_CHARS:
            cost += 18.0
        if right_ch in _HANGING_HEAD_CHARS:
            cost += 18.0

    return max(0.0, cost)


def _choose_split_points(
    text: str,
    *,
    max_chars_per_line: int,
    duration_ms: int,
    pause_boundaries: set[int],
    word_boundaries: set[int],
) -> list[int]:
    """基于动态规划寻找全局最优切分点（优先逗号/词边界/停顿，每段目标 12–20 字）。"""

    n = len(text)
    if n <= max_chars_per_line and duration_ms <= DEFAULT_MAX_DURATION_MS:
        return []
    if n < 10:
        return []

    has_word_bounds = bool(word_boundaries)
    hard_max = max_chars_per_line + 2
    min_piece = max(4, min(6, max_chars_per_line // 3))

    # 若文本不超字数但超时（> 4.5s），仅在有自然逗号/停顿/语义断点且两半都 >= 6 字时才切
    if n <= max_chars_per_line and duration_ms > DEFAULT_MAX_DURATION_MS:
        if n < 14:
            return []
        best_idx: int | None = None
        best_score = float("inf")
        mid = n / 2.0
        for i in range(6, n - 5):
            if not _is_legal_split_index(text, i):
                continue
            is_clause = text[i - 1] in _CLAUSE_PUNCT
            is_pause = i in pause_boundaries
            is_semantic = text[i:].startswith(_SEMANTIC_SPLIT_RIGHT_PREFIXES)
            if not (is_clause or is_pause or is_semantic):
                continue
            bcost = _boundary_break_cost(
                text,
                i,
                pause_boundaries=pause_boundaries,
                word_boundaries=word_boundaries,
                has_word_bounds=has_word_bounds,
            )
            score = bcost + abs(i - mid) * 0.8
            if score < best_score:
                best_score = score
                best_idx = i
        return [best_idx] if best_idx is not None else []

    # 动态规划求全局最优切分：dp[j] = 将 text[:j] 切分为若干合适短句的最小总代价
    ideal_lo = max(min_piece, min(12, max_chars_per_line - 4))
    ideal_hi = max_chars_per_line
    dp = [float("inf")] * (n + 1)
    parent: list[int] = [-1] * (n + 1)
    dp[0] = 0.0

    # 预计算合法切分边界（含 0 和 n）
    legal_cuts = [0] + [i for i in range(1, n) if _is_legal_split_index(text, i)] + [n]
    break_costs: dict[int, float] = {
        i: _boundary_break_cost(
            text,
            i,
            pause_boundaries=pause_boundaries,
            word_boundaries=word_boundaries,
            has_word_bounds=has_word_bounds,
        )
        for i in legal_cuts[1:-1]
    }
    break_costs[0] = 0.0
    break_costs[n] = 0.0

    for idx_pos in range(1, len(legal_cuts)):
        j = legal_cuts[idx_pos]
        for prev_pos in range(idx_pos - 1, -1, -1):
            i = legal_cuts[prev_pos]
            if dp[i] == float("inf"):
                continue
            seg_len = j - i
            # 超过 hard_max + 6 直接剪枝（除极少数不可拆超长拉丁词）
            if seg_len > hard_max + 6 and prev_pos < idx_pos - 1:
                break
            # 计算单段长度代价
            if seg_len > hard_max:
                len_cost = 80.0 + (seg_len - hard_max) * 20.0
            elif seg_len > ideal_hi:
                len_cost = (seg_len - ideal_hi) * 4.5
            elif seg_len < min_piece:
                len_cost = 45.0 + (min_piece - seg_len) * 12.0
            elif seg_len < ideal_lo:
                len_cost = (ideal_lo - seg_len) * 2.2
            else:
                # 落在 [ideal_lo, ideal_hi] 黄金区间，轻微偏好 14–16 字
                len_cost = abs(seg_len - (ideal_lo + ideal_hi) / 2.0) * 0.35

            # 整句不切惩罚（因为此处明确已超出 max_chars_per_line）
            if i == 0 and j == n:
                len_cost += 200.0

            # 切分点代价（末段 j == n 不加断句代价）
            b_cost = break_costs[j] if j < n else 0.0
            # 段数微小正则项，避免无必要切太碎
            cand = dp[i] + len_cost + b_cost + 3.0
            if cand < dp[j]:
                dp[j] = cand
                parent[j] = i

    if parent[n] == -1:
        return []

    cuts: list[int] = []
    cur = parent[n]
    while cur > 0:
        cuts.append(cur)
        cur = parent[cur]
    cuts.reverse()
    return cuts


def _split_record_with_timestamps(
    rec: dict[str, Any],
    *,
    max_chars_per_line: int,
) -> list[dict[str, Any]]:
    """按词级时间戳（无词级时按有效字符比例）切分长句，严防时间倒挂与负时长。"""

    text = str(rec["text"]).strip()
    start_ms = int(rec["start_ms"])
    end_ms = int(rec["end_ms"])
    dur_ms = end_ms - start_ms
    words = list(rec.get("_words") or [])

    if not text or dur_ms <= 0:
        return []

    c_starts, c_ends, pause_boundaries, word_boundaries, used_words = _build_char_timeline(
        text, start_ms, end_ms, words
    )
    split_points = _choose_split_points(
        text,
        max_chars_per_line=max_chars_per_line,
        duration_ms=dur_ms,
        pause_boundaries=pause_boundaries,
        word_boundaries=word_boundaries,
    )

    if not split_points:
        return [rec]

    # 切出所有非空子片 (slice_start, slice_end)
    bounds = [0] + split_points + [len(text)]
    raw_slices: list[tuple[int, int]] = []
    for a, b in zip(bounds, bounds[1:]):
        # 去除切分边界空白
        sa, sb = a, b
        while sa < sb and text[sa].isspace():
            sa += 1
        while sb > sa and text[sb - 1].isspace():
            sb -= 1
        if sa < sb:
            raw_slices.append((sa, sb))

    if len(raw_slices) <= 1:
        return [rec]

    # 为每个切片计算严格单调不倒挂的 [t_start, t_end]
    k = len(raw_slices)
    if dur_ms < k:
        # 极端极短总时长不足以分给每片 1ms 时不强切
        return [rec]

    slice_starts: list[int] = []
    slice_ends: list[int] = []

    if used_words:
        for idx, (sa, sb) in enumerate(raw_slices):
            ts = c_starts[sa]
            te = c_ends[sb - 1]
            if idx == 0:
                ts = start_ms
            if idx == k - 1:
                te = end_ms
            slice_starts.append(ts)
            slice_ends.append(te)

        # 强制相邻切片单调且零倒挂、每片正时长
        for idx in range(k - 1):
            if slice_ends[idx] > slice_starts[idx + 1]:
                mid = (slice_ends[idx] + slice_starts[idx + 1]) // 2
                slice_ends[idx] = mid
                slice_starts[idx + 1] = mid
    else:
        # 无词级时间戳：按有效字符长度比例分配
        weights = [max(1, len(_strip_punct_core(text[sa:sb])) or (sb - sa)) for sa, sb in raw_slices]
        total_w = sum(weights)
        acc = 0
        cur_t = start_ms
        for idx, w in enumerate(weights):
            slice_starts.append(cur_t)
            acc += w
            if idx == k - 1:
                next_t = end_ms
            else:
                next_t = start_ms + int(round(dur_ms * acc / float(total_w)))
            slice_ends.append(next_t)
            cur_t = next_t

    # 最终单调与正时长守卫（同时约束起止上下界，保证每片严格单调、end_ms > start_ms 且绝不越出 [start_ms, end_ms]）
    min_step = min(100, max(1, dur_ms // k))
    slice_starts[0] = start_ms
    slice_ends[-1] = end_ms
    for idx in range(k):
        min_start = start_ms if idx == 0 else slice_ends[idx - 1]
        max_start = end_ms - (k - idx) * min_step
        if slice_starts[idx] < min_start:
            slice_starts[idx] = min_start
        if slice_starts[idx] > max_start:
            slice_starts[idx] = max_start

        min_end = slice_starts[idx] + min_step
        max_end = end_ms - (k - 1 - idx) * min_step
        if slice_ends[idx] < min_end:
            slice_ends[idx] = min_end
        if slice_ends[idx] > max_end:
            slice_ends[idx] = max_end
    slice_ends[-1] = end_ms

    children: list[dict[str, Any]] = []
    for idx, ((sa, sb), ts, te) in enumerate(zip(raw_slices, slice_starts, slice_ends)):
        piece_text = text[sa:sb].strip()
        # 非末片切点末尾的悬挂逗号清理掉，更贴合屏幕短字幕观感
        if idx < k - 1:
            piece_text = re.sub(r"[，,、]+$", "", piece_text).strip()
        if not piece_text:
            piece_text = text[sa:sb].strip()

        sub_words = [
            dict(w)
            for w in words
            if int(w["end_ms"]) > ts and int(w["start_ms"]) < te
        ]
        child = {
            **rec,
            "id": f"{rec['id']}_p{idx + 1}",
            "start_ms": int(ts),
            "end_ms": int(te),
            "text": piece_text,
            "_words": sub_words,
            "_reasons": list(dict.fromkeys(list(rec.get("_reasons", [])) + ["split_long"])),
        }
        children.append(child)

    return children


# ============ 公共入口 API ============


def polish_subtitles(
    segments: list[dict[str, Any]],
    *,
    corrections: dict[str, str] | None = None,
    max_chars_per_line: int = DEFAULT_MAX_CHARS_PER_LINE,
    min_backchannel_ms: int = DEFAULT_MIN_BACKCHANNEL_MS,
) -> dict[str, Any]:
    """对展示字幕执行非破坏性自动精校（严禁修改原始口播真理源）。

    处理流程：
    1. 隐去 `< min_backchannel_ms` 的极短纯捧哏/应和闪屏（记入 `diffs`）；
    2. 合并跨条硬劈句并去跨界重复词；
    3. 清理口吃重复字词、无义叹词、单句高频 `这个` 填充词与可配置术语纠偏；
    4. 基于词级时间戳（无词级时按字符比例回退）切分超长句，防止时间漂移与倒挂。
    """

    eff_max_chars = max(8, int(max_chars_per_line))
    eff_min_bc = max(0, int(min_backchannel_ms))

    stats: dict[str, int] = {
        "total_in": len(segments),
        "total_out": 0,
        "stutter_fixed": 0,
        "backchannel_hidden": 0,
        "splits": 0,
        "merged_broken": 0,
        "corrections": 0,
    }
    diffs: list[dict[str, Any]] = []
    active_records: list[dict[str, Any]] = []

    # 1. 深拷贝输入并筛选极短捧哏闪屏
    for idx, raw_seg in enumerate(segments, start=1):
        seg = copy.deepcopy(dict(raw_seg))
        seg_id = str(seg.get("id") or f"seg_{idx:04d}")
        start_ms = max(0, int(seg.get("start_ms", 0)))
        end_ms = max(start_ms, int(seg.get("end_ms", start_ms)))
        orig_text = str(seg.get("text") or "").strip()
        dur_ms = end_ms - start_ms

        core = _strip_punct_core(orig_text)
        is_pure_bc = dur_ms < eff_min_bc and (not core or core in _PURE_BACKCHANNEL_EXACT)
        is_ultra_brief_confirm = (
            dur_ms < min(eff_min_bc, _SOFT_CONFIRMATION_MAX_MS)
            and core in _SOFT_CONFIRMATION_BACKCHANNELS
        )
        if is_pure_bc or is_ultra_brief_confirm:
            stats["backchannel_hidden"] += 1
            diffs.append(
                {
                    "index": len(diffs) + 1,
                    "source_ids": [seg_id],
                    "output_ids": [],
                    "start_ms": start_ms,
                    "end_ms": end_ms,
                    "action": "backchannel_hidden",
                    "reasons": ["backchannel_hidden"],
                    "before": orig_text,
                    "after": "",
                    "chunks": [],
                    "hidden": True,
                }
            )
            continue

        if not orig_text or end_ms <= start_ms:
            continue

        word_items, _ = _extract_word_items(seg)
        active_records.append(
            {
                "id": seg_id,
                "start_ms": start_ms,
                "end_ms": end_ms,
                "text": orig_text,
                "speaker_id": seg.get("speaker_id"),
                "_raw_extra": {
                    k: v
                    for k, v in seg.items()
                    if k not in {"id", "start_ms", "end_ms", "text", "words", "tokens", "hidden"}
                },
                "_original_text": orig_text,
                "_source_ids": [seg_id],
                "_words": word_items,
                "_has_words_field": isinstance(seg.get("words"), list),
                "_has_tokens_field": isinstance(seg.get("tokens"), list),
                "_reasons": [],
            }
        )

    # 2. 跨条硬劈句合并
    merged_records: list[dict[str, Any]] = []
    for rec in active_records:
        if merged_records:
            combined, _ = _try_merge_broken_pair(merged_records[-1], rec)
            if combined is not None:
                merged_records[-1] = combined
                stats["merged_broken"] += 1
                continue
        merged_records.append(rec)

    # 3. 逐条去口吃、去叹词、纠偏与词级时间戳拆切
    polished_segments: list[dict[str, Any]] = []
    for rec in merged_records:
        before_clean = str(rec["text"])
        cleaned, stutter_cnt = _clean_stutters(before_clean)
        cleaned, filler_cnt = _clean_fillers(cleaned)
        if stutter_cnt + filler_cnt > 0:
            stats["stutter_fixed"] += 1
            rec["_reasons"].append("stutter_fixed")

        cleaned, corr_cnt = _apply_corrections(cleaned, corrections)
        if corr_cnt > 0:
            stats["corrections"] += corr_cnt
            rec["_reasons"].append("correction_applied")

        cleaned = _normalize_spacing(cleaned)
        if not cleaned:
            # 清理后若已为空（极端纯叹词段），记入 hidden diff
            stats["backchannel_hidden"] += 1
            diffs.append(
                {
                    "index": len(diffs) + 1,
                    "source_ids": list(rec["_source_ids"]),
                    "output_ids": [],
                    "start_ms": int(rec["start_ms"]),
                    "end_ms": int(rec["end_ms"]),
                    "action": "backchannel_hidden",
                    "reasons": list(dict.fromkeys(rec["_reasons"] + ["backchannel_hidden"])),
                    "before": rec["_original_text"],
                    "after": "",
                    "chunks": [],
                    "hidden": True,
                }
            )
            continue

        rec["text"] = cleaned
        children = _split_record_with_timestamps(rec, max_chars_per_line=eff_max_chars)
        if len(children) > 1:
            stats["splits"] += len(children) - 1

        out_ids: list[str] = []
        chunk_texts: list[str] = []
        for child in children:
            out_seg: dict[str, Any] = dict(child.get("_raw_extra") or {})
            out_seg["id"] = child["id"]
            out_seg["source_ids"] = list(child["_source_ids"])
            out_seg["start_ms"] = int(child["start_ms"])
            out_seg["end_ms"] = int(child["end_ms"])
            out_seg["text"] = child["text"]
            out_seg["original_text"] = child["_original_text"]
            out_seg["hidden"] = False
            if child.get("speaker_id") is not None:
                out_seg["speaker_id"] = child["speaker_id"]
            if child.get("_words"):
                if child.get("_has_words_field"):
                    out_seg["words"] = list(child["_words"])
                if child.get("_has_tokens_field") or not child.get("_has_words_field"):
                    out_seg["tokens"] = list(child["_words"])
            elif child.get("_has_words_field"):
                out_seg["words"] = []
            elif child.get("_has_tokens_field"):
                out_seg["tokens"] = []

            polished_segments.append(out_seg)
            out_ids.append(out_seg["id"])
            chunk_texts.append(out_seg["text"])

        reasons = list(dict.fromkeys(children[0].get("_reasons", []))) if children else list(rec["_reasons"])
        after_joined = " / ".join(chunk_texts)
        if reasons or after_joined != rec["_original_text"]:
            primary = reasons[0] if reasons else "polished"
            diffs.append(
                {
                    "index": len(diffs) + 1,
                    "source_ids": list(rec["_source_ids"]),
                    "output_ids": out_ids,
                    "start_ms": int(rec["start_ms"]),
                    "end_ms": int(rec["end_ms"]),
                    "action": primary,
                    "reasons": reasons or ["polished"],
                    "before": rec["_original_text"],
                    "after": after_joined,
                    "chunks": chunk_texts,
                    "hidden": False,
                }
            )

    # 最终跨段单调性兜底（确保任意前段 end_ms 不超过后段 start_ms，且绝不把字幕推过原始片尾）
    if polished_segments:
        deduped_monotonic: list[dict[str, Any]] = [polished_segments[0]]
        for nxt_s in polished_segments[1:]:
            cur_s = deduped_monotonic[-1]
            if cur_s["end_ms"] > nxt_s["start_ms"]:
                if nxt_s["start_ms"] > cur_s["start_ms"]:
                    cur_s["end_ms"] = nxt_s["start_ms"]
                elif nxt_s["end_ms"] > cur_s["start_ms"] + 1:
                    boundary = cur_s["start_ms"] + 1
                    cur_s["end_ms"] = boundary
                    nxt_s["start_ms"] = boundary
                else:
                    # 完全重合且无剩余时间窗可拆（例如多个 [0, 1]ms 极短重叠段）：并入前段，绝不推过片尾
                    nxt_text = str(nxt_s.get("text") or "").strip()
                    if nxt_text and nxt_text not in str(cur_s.get("text") or ""):
                        cur_s["text"] = f"{cur_s['text']} {nxt_text}".strip()
                    cur_s["end_ms"] = max(int(cur_s["end_ms"]), int(nxt_s["end_ms"]))
                    cur_s["source_ids"] = list(
                        dict.fromkeys(list(cur_s.get("source_ids") or []) + list(nxt_s.get("source_ids") or []))
                    )
                    stats["merged_broken"] += 1
                    continue
            deduped_monotonic.append(nxt_s)
        polished_segments = deduped_monotonic

    # 按时间排序 diffs 并重新编 1-based 序号
    diffs.sort(key=lambda d: (int(d["start_ms"]), int(d["end_ms"]), int(d["index"])))
    for i, item in enumerate(diffs, start=1):
        item["index"] = i

    stats["total_out"] = len(polished_segments)
    return {
        "schema": SUBTITLE_POLISH_SCHEMA,
        "polished_segments": polished_segments,
        "diffs": diffs,
        "stats": stats,
    }


def write_polished_srt(polished_segments: list[dict[str, Any]], out_path: Path) -> Path:
    """将精校后的可见展示字幕原子写入 `subtitle_polished.srt`（自动跳过 `hidden: true` 条目）。"""

    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)

    blocks: list[str] = []
    seq = 1
    for seg in polished_segments:
        if seg.get("hidden"):
            continue
        text = str(seg.get("text") or "").strip()
        start_ms = int(seg.get("start_ms", 0))
        end_ms = int(seg.get("end_ms", 0))
        if not text or end_ms <= start_ms:
            continue
        blocks.append(
            f"{seq}\n"
            f"{format_srt_timestamp(start_ms)} --> {format_srt_timestamp(end_ms)}\n"
            f"{text}\n"
        )
        seq += 1

    content = "\n".join(blocks)
    if content and not content.endswith("\n"):
        content += "\n"

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp.srt",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
    return target


def write_polish_diff_json(polish_result: Mapping[str, Any], out_path: Path) -> Path:
    """将精校结果原子写入 `subtitle_polish_diff.json`。"""

    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(polish_result, ensure_ascii=False, indent=2) + "\n"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp.json",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
    return target


def _escape_md_cell(text: str) -> str:
    return html.escape(text, quote=False).replace("|", "&#124;").replace("\n", "<br>")


def _format_inline_diff_html(before: str, after: str, *, hidden: bool = False) -> str:
    """生成直观的红删绿增行内 diff（`<del>` 标删、`<ins>` 标增），适配 Gate 2 编订表审阅。"""

    if hidden:
        return f"<del>{_escape_md_cell(before)}</del> → <em>[已隐去闪屏捧哏]</em>"

    matcher = difflib.SequenceMatcher(None, before, after, autojunk=False)
    parts: list[str] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            parts.append(_escape_md_cell(before[i1:i2]))
        elif tag == "delete":
            parts.append(f"<del>{_escape_md_cell(before[i1:i2])}</del>")
        elif tag == "insert":
            parts.append(f"<ins>{_escape_md_cell(after[j1:j2])}</ins>")
        elif tag == "replace":
            parts.append(f"<del>{_escape_md_cell(before[i1:i2])}</del>")
            parts.append(f"<ins>{_escape_md_cell(after[j1:j2])}</ins>")
    return "".join(parts)


def _format_mmss(ms: int) -> str:
    total_s = max(0, int(round(ms / 1000.0)))
    m, s = divmod(total_s, 60)
    h, m = divmod(m, 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


_REASON_LABELS: dict[str, str] = {
    "stutter_fixed": "去口吃/叹词",
    "backchannel_hidden": "隐去闪屏捧哏",
    "merged_broken": "跨条劈句合并",
    "split_long": "长句词级重切",
    "correction_applied": "术语/同音纠偏",
    "polished": "格式精校",
}


def render_diff_markdown(polish_result: dict[str, Any]) -> str:
    """渲染用于 Gate 2 `画面文字编订.md` 的红删绿增展示字幕精校对比表。"""

    stats = polish_result.get("stats") if isinstance(polish_result.get("stats"), Mapping) else {}
    diffs = polish_result.get("diffs") if isinstance(polish_result.get("diffs"), Sequence) else []

    lines: list[str] = [
        "## 展示字幕自动精校对比（仅影响展示字幕层，原片口播与 handoff.json 零改动）",
        "",
        (
            f"- 概览：原字幕 **{int(stats.get('total_in', 0))}** 条 → 展示字幕 **{int(stats.get('total_out', 0))}** 条"
            f" ｜ 去口吃 **{int(stats.get('stutter_fixed', 0))}** 处"
            f" ｜ 隐去捧哏 **{int(stats.get('backchannel_hidden', 0))}** 条"
            f" ｜ 跨条合并 **{int(stats.get('merged_broken', 0))}** 组"
            f" ｜ 长句重切 **{int(stats.get('splits', 0))}** 刀"
            f" ｜ 术语纠偏 **{int(stats.get('corrections', 0))}** 处"
        ),
        "",
    ]

    if not diffs:
        lines.append("> 本次无精校改动，展示字幕与原稿完全一致。")
        lines.append("")
        return "\n".join(lines)

    lines.extend(
        [
            "| # | 时间窗 | 处理类型 | 原口播字幕 | 精校展示对比（红删绿增） |",
            "|---|---|---|---|---|",
        ]
    )

    for idx, entry in enumerate(diffs, start=1):
        if not isinstance(entry, Mapping):
            continue
        start_ms = int(entry.get("start_ms", 0))
        end_ms = int(entry.get("end_ms", 0))
        t_win = f"{_format_mmss(start_ms)}-{_format_mmss(end_ms)}"
        raw_reasons = entry.get("reasons") if isinstance(entry.get("reasons"), Sequence) else [entry.get("action")]
        labels = [_REASON_LABELS.get(str(r), str(r)) for r in raw_reasons if r]
        badge = " + ".join(dict.fromkeys(labels)) or "精校"
        before = str(entry.get("before") or "")
        after = str(entry.get("after") or "")
        hidden = bool(entry.get("hidden", False))
        inline_diff = _format_inline_diff_html(before, after, hidden=hidden)
        lines.append(
            f"| {idx} | `{t_win}` | {badge} | {_escape_md_cell(before)} | {inline_diff} |"
        )

    lines.append("")
    return "\n".join(lines)


__all__ = [
    "DEFAULT_MAX_CHARS_PER_LINE",
    "DEFAULT_MIN_BACKCHANNEL_MS",
    "SUBTITLE_POLISH_SCHEMA",
    "format_srt_timestamp",
    "parse_srt",
    "polish_subtitles",
    "render_diff_markdown",
    "write_polish_diff_json",
    "write_polished_srt",
]
