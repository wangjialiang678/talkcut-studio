from __future__ import annotations

import copy
import logging
import math
import re
import unicodedata
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

from ._common import (
    alias_map,
    now_iso,
    resolve_id,
    segment_duration_ms,
    segment_id,
    segment_text,
)
from ._workers import plan_workers
from .content_map import analyze_content_map
from .quotes import analyze_quote_candidates, merge_topic_candidates

logger = logging.getLogger(__name__)

INTENT_PRESETS = (
    {
        "key": "cut_fillers",
        "label": "删口癖 / 废话 / 重复",
        "brief": "删口癖、废话、重复表达和说错重来的句子",
        "default": True,
    },
    {
        "key": "hook_first",
        "label": "开头放钩子金句",
        "brief": "开头放钩子金句，优先挑选无需前文也能成立的最强一句",
        "default": True,
    },
    {
        "key": "keep_insights",
        "label": "保留干货观点",
        "brief": "优先保留有信息增量的观点、判断和方法",
        "default": True,
    },
    {
        "key": "keep_stories",
        "label": "保留案例 / 故事",
        "brief": "保留能支撑观点的案例、故事和关键过程",
        "default": True,
    },
    {
        "key": "cut_smalltalk",
        "label": "删寒暄 / 开场闲聊",
        "brief": "删掉寒暄、客套和与主题无关的开场闲聊",
        "default": True,
    },
    {
        "key": "keep_data",
        "label": "保留数据 / 结论",
        "brief": "优先保留具体数据、对比和明确结论",
        "default": True,
    },
)

_INTENT_BY_KEY = {str(item["key"]): item for item in INTENT_PRESETS}
_CUT_SLUG_PATTERN = re.compile(r"[^a-z0-9-]+")
_TIGHTNESS_RATIOS = {"standard": (60, 70, 70), "tight": (45, 60, 62)}

CUT_SCHEME_PRESETS: tuple[dict[str, Any], ...] = (
    {
        "key": "default_3_5m",
        "label": "默认精选（3-5m·金句）",
        "short_label": "默认精选 · 3-5m",
        "badge": "推荐默认",
        "desc": "AI 挑金句置顶并精剪 3–5 分钟核心干货、案例与结论，适合主频道发布",
        "mode": "ai_plan",
        "duration_min_s": 180,
        "duration_max_s": 300,
        "split_topics": False,
        "intents": [
            "cut_fillers",
            "hook_first",
            "keep_insights",
            "keep_stories",
            "cut_smalltalk",
            "keep_data",
        ],
        "default": True,
    },
    {
        "key": "viral_1m",
        "label": "1 分钟爆款切片",
        "short_label": "1m 爆款切片",
        "badge": "短平快",
        "desc": "高密度提炼 50–90 秒爆款钩子与核心观点，适合短视频平台传播",
        "mode": "ai_plan",
        "duration_min_s": 50,
        "duration_max_s": 90,
        "split_topics": False,
        "intents": [
            "cut_fillers",
            "hook_first",
            "keep_insights",
            "cut_smalltalk",
            "keep_data",
        ],
        "default": False,
    },
    {
        "key": "full_clean",
        "label": "完整去口癖（保原序）",
        "short_label": "完整去口癖",
        "badge": "秒出",
        "desc": "保留全部句子原序，自动套用规则与声学可切性门控清理口癖与口吃",
        "mode": "instant_clean",
        "duration_min_s": 60,
        "duration_max_s": 3600,
        "split_topics": False,
        "intents": ["cut_fillers"],
        "default": False,
    },
    {
        "key": "raw_polish",
        "label": "原片直包装（零删剪）",
        "short_label": "原片直包装",
        "badge": "秒出",
        "desc": "保留全部原句零删剪、原序直通空镜编排与视觉包装",
        "mode": "instant_raw",
        "duration_min_s": 60,
        "duration_max_s": 3600,
        "split_topics": False,
        "intents": [],
        "default": False,
    },
    {
        "key": "retake_best",
        "label": "重读择优（NG/提词版）",
        "short_label": "重读择优",
        "badge": "NG 去重",
        "desc": "不强行砍主题，重点去除说错重来、多遍重读与口误废句",
        "mode": "ai_plan",
        "duration_min_s": 120,
        "duration_max_s": 1800,
        "split_topics": False,
        "intents": [
            "cut_fillers",
            "keep_insights",
            "keep_stories",
            "keep_data",
        ],
        "default": False,
    },
)

_PRESET_BY_KEY: dict[str, dict[str, Any]] = {
    str(item["key"]): item for item in CUT_SCHEME_PRESETS
}


def get_cut_scheme_preset(preset_key: str | None) -> dict[str, Any] | None:
    """按 preset_key 查询方案预设；空值返回 None，未知 key 抛 ValueError。"""
    if preset_key is None:
        return None
    if not isinstance(preset_key, str):
        raise ValueError("preset_key 必须是字符串")
    cleaned = preset_key.strip()
    if not cleaned:
        return None
    preset = _PRESET_BY_KEY.get(cleaned)
    if preset is None:
        raise ValueError(f"未知方案预设：{cleaned}")
    return copy.deepcopy(preset)


def next_cut_label(base_label: str, existing_labels: Iterable[str | None]) -> str:
    """生成简洁不重名的方案 Tab 显示标签：同项目已存在时自动加 ' #2'、' #3'。"""
    cleaned = str(base_label or "").strip() or "AI 剪辑方案"
    occupied = {
        str(label).strip()
        for label in existing_labels
        if label is not None and str(label).strip()
    }
    if cleaned not in occupied:
        return cleaned
    suffix = 2
    while True:
        candidate = f"{cleaned} #{suffix}"
        if candidate not in occupied:
            return candidate
        suffix += 1


class PlanPipelineError(RuntimeError):
    def __init__(self, message: str, *, warnings: list[str] | None = None):
        super().__init__(message)
        self.warnings = list(warnings or [])


class CutNameConflict(RuntimeError):
    """Cut 名称在分配后被并发任务占用，调用方可安全重试。"""


def validate_plan_request(payload: dict[str, Any]) -> dict[str, Any]:
    preset = get_cut_scheme_preset(payload.get("preset_key"))
    preset_key = str(preset["key"]) if preset is not None else None

    default_intents = (
        list(preset["intents"])
        if preset is not None
        else [str(item["key"]) for item in INTENT_PRESETS if item["default"]]
    )
    raw_intent = payload.get("intent", default_intents)
    if raw_intent is None:
        raw_intent = default_intents
    if not isinstance(raw_intent, list):
        raise ValueError("intent 必须是 key 数组")
    intent: list[str] = []
    for raw_key in raw_intent:
        if not isinstance(raw_key, str) or raw_key not in _INTENT_BY_KEY:
            raise ValueError(f"未知 plan intent：{raw_key}")
        if raw_key not in intent:
            intent.append(raw_key)

    raw_extra = payload.get("intent_extra", "")
    if raw_extra is None:
        raw_extra = ""
    if not isinstance(raw_extra, str):
        raise ValueError("intent_extra 必须是字符串")
    default_min_s = preset["duration_min_s"] if preset is not None else 180
    default_max_s = preset["duration_max_s"] if preset is not None else 300
    duration_min_s = _positive_number(
        payload.get("duration_min_s", default_min_s),
        "duration_min_s",
    )
    duration_max_s = _positive_number(
        payload.get("duration_max_s", default_max_s),
        "duration_max_s",
    )
    if duration_min_s > duration_max_s:
        raise ValueError("duration_min_s 不能大于 duration_max_s")
    default_split = bool(preset["split_topics"]) if preset is not None else True
    split_topics = payload.get("split_topics", default_split)
    if not isinstance(split_topics, bool):
        raise ValueError("split_topics 必须是 JSON boolean")
    return {
        "preset_key": preset_key,
        "intent": intent,
        "intent_extra": raw_extra.strip(),
        "duration_min_s": duration_min_s,
        "duration_max_s": duration_max_s,
        "split_topics": split_topics,
    }


def generate_plans(
    segments: list[Any],
    *,
    intent: list[str],
    intent_extra: str,
    duration_min_s: int | float,
    duration_max_s: int | float,
    split_topics: bool,
    chat_json_fn: Callable[[str, str], dict],
    assemble_prompt_fn: Callable[[str], str],
    list_cut_names_fn: Callable[[], Iterable[str]],
    create_cut_fn: Callable[[str, str, dict[str, Any]], Any],
    write_content_map_fn: Callable[[dict[str, Any]], Any],
    write_quote_candidates_fn: Callable[[dict[str, Any]], Any],
    progress_fn: Callable[[dict[str, Any]], Any] | None = None,
    model: str = "",
    preset_key: str | None = None,
    list_cut_labels_fn: Callable[[], Iterable[str | None]] | None = None,
    tightness: str = "standard",
    repeat_hook: bool = False,
) -> dict[str, Any]:
    if not isinstance(tightness, str) or tightness not in _TIGHTNESS_RATIOS:
        raise ValueError("tightness 只能是 standard 或 tight")
    request = validate_plan_request(
        {
            "preset_key": preset_key,
            "intent": intent,
            "intent_extra": intent_extra,
            "duration_min_s": duration_min_s,
            "duration_max_s": duration_max_s,
            "split_topics": split_topics,
        }
    )
    source_segments = list(segments or [])
    if not source_segments:
        raise ValueError("字幕没有可用于出方案的句子")
    by_id = {segment_id(segment): segment for segment in source_segments}
    warnings: list[str] = []

    if request["split_topics"]:
        _progress(
            progress_fn,
            stage="topics",
            detail="正在划分大主题…",
            topics_total=0,
            topics_done=0,
        )
        content_map = analyze_content_map(
            source_segments,
            chat_json_fn=chat_json_fn,
            assemble_prompt_fn=lambda: assemble_prompt_fn("content_map"),
            model=model,
        )
        content_map["status"] = "draft"
        topics = [
            topic
            for topic in content_map.get("topics") or []
            if isinstance(topic, dict) and topic.get("segment_ids")
        ]
        for topic in topics:
            # 管线会立即消费这些主题；整份地图仍保持 draft，供用户后续修订。
            topic["status"] = "confirmed"
        content_map["topics"] = topics
        if not topics:
            raise PlanPipelineError("大主题分析没有返回可用主题")
        write_content_map_fn(copy.deepcopy(content_map))
        _progress(
            progress_fn,
            stage="topics",
            detail=f"已划分 {len(topics)} 个大主题",
            topics_total=len(topics),
            topics_done=0,
        )
    else:
        content_map = None
        topics = [
            {
                "id": "whole",
                "name": "",
                "summary": _plan_short_label(request),
                "segment_ids": list(by_id),
                "status": "confirmed",
            }
        ]

    topics_total = len(topics)
    workers = min(plan_workers(), topics_total)
    logger.info(
        "plan topics start: topics=%s workers=%s split=%s",
        topics_total,
        workers,
        request["split_topics"],
    )
    quote_document: dict[str, Any] | None = None
    best_by_topic: dict[str, dict[str, Any]] = {}
    _progress(
        progress_fn,
        stage="quotes",
        detail=f"并行给 {topics_total} 个主题挑金句…",
        topics_total=topics_total,
        topics_done=0,
    )
    quote_map = {
        "status": "draft",
        "topics": topics,
    }
    quote_results: list[dict[str, Any] | None] = [None for _ in topics]
    quote_errors: list[Exception | None] = [None for _ in topics]

    def analyze_topic_quotes(
        topic_index: int,
        topic: dict[str, Any],
    ) -> dict[str, Any]:
        topic_id = str(topic.get("id") or f"t{topic_index + 1}")
        return analyze_quote_candidates(
            quote_map,
            source_segments,
            chat_json_fn=chat_json_fn,
            assemble_prompt_fn=lambda: assemble_prompt_fn(
                "quote_candidates"
            ),
            topic_id=topic_id,
            model=model,
        )

    # LlmClient.chat_json 的配置读取有锁，请求体与 HTTP 连接均为调用内局部变量；
    # PromptStore.assemble 只读文件，因此同步 CLI 与异步 Web 入口可安全共享 callable。
    with ThreadPoolExecutor(
        max_workers=workers,
        thread_name_prefix="pe-plan-quotes",
    ) as executor:
        future_indexes = {
            executor.submit(analyze_topic_quotes, index, topic): index
            for index, topic in enumerate(topics)
        }
        for future in as_completed(future_indexes):
            index = future_indexes[future]
            try:
                quote_results[index] = future.result()
            except Exception as exc:  # noqa: BLE001 - 单主题金句失败按契约降级。
                quote_errors[index] = exc

    for index, topic in enumerate(topics, start=1):
        topic_id = str(topic.get("id") or f"t{index}")
        result = quote_results[index - 1]
        error = quote_errors[index - 1]
        if error is not None:
            warnings.append(
                f"主题「{_topic_label(topic, index)}」金句分析失败：{error}"
            )
            continue
        if result is None:
            continue
        quote_document = merge_topic_candidates(
            quote_document,
            result,
            topic_id,
        )
        best = next(
            (
                candidate
                for candidate in quote_document.get("candidates") or []
                if isinstance(candidate, dict)
                and str(candidate.get("topic_id") or "") == topic_id
            ),
            None,
        )
        if best is not None:
            best_by_topic[topic_id] = best

    if quote_document is None:
        quote_document = {
            "generated_at": now_iso(),
            "candidates": [],
            "meta": {
                "source": "ai",
                "model": model,
                "warnings": list(warnings),
            },
        }
    _progress(
        progress_fn,
        stage="quotes",
        detail="金句分析完成，准备并行筛句…",
        topics_total=topics_total,
        topics_done=0,
    )
    write_quote_candidates_fn(copy.deepcopy(quote_document))

    cuts: list[str] = []
    _progress(
        progress_fn,
        stage="select",
        detail=f"并行处理 {topics_total} 个主题：已完成 0 个…",
        topics_total=topics_total,
        topics_done=0,
    )
    selection_specs = []
    for index, topic in enumerate(topics, start=1):
        topic_segments = [
            by_id[str(raw_id)]
            for raw_id in topic.get("segment_ids") or []
            if str(raw_id) in by_id
        ]
        selection_specs.append(
            (index, topic, topic_segments, _topic_label(topic, index))
        )

    def select_topic(spec):
        index, topic, topic_segments, label = spec
        topic_id = str(topic.get("id") or f"t{index}")
        raw = _select_topic(
            topic,
            topic_segments,
            request=request,
            chat_json_fn=chat_json_fn,
            assemble_prompt_fn=assemble_prompt_fn,
            tightness=tightness,
        )
        effective_label = label or _plan_short_label(request)
        best = (
            best_by_topic.get(topic_id) if "hook_first" in request["intent"] else None
        )
        edl = _build_edl(
            topic_segments,
            raw,
            best=best,
            label=effective_label,
            request=request,
            tightness=tightness,
            repeat_hook=repeat_hook,
        )
        return topic_id, effective_label, edl, best

    selection_results = [None for _ in topics]
    selection_errors: list[Exception | None] = [None for _ in topics]
    completed = 0
    with ThreadPoolExecutor(
        max_workers=workers,
        thread_name_prefix="pe-plan-select",
    ) as executor:
        future_indexes = {
            executor.submit(select_topic, spec): index
            for index, spec in enumerate(selection_specs)
        }
        for future in as_completed(future_indexes):
            index = future_indexes[future]
            try:
                selection_results[index] = future.result()
            except Exception as exc:  # noqa: BLE001 - 单主题筛选失败按契约降级。
                selection_errors[index] = exc
            completed += 1
            _progress(
                progress_fn,
                stage="select",
                detail=(
                    f"并行处理 {topics_total} 个主题："
                    f"已完成 {completed} 个…"
                ),
                topics_total=topics_total,
                topics_done=completed,
            )

    used_labels: list[str] = []
    for result_index, spec in enumerate(selection_specs):
        index, _topic, _topic_segments, label = spec
        error = selection_errors[result_index]
        if error is not None:
            warnings.append(f"主题「{label}」筛选失败，已跳过：{error}")
            continue
        try:
            topic_id, label, edl, best = selection_results[result_index]
            base_name = (
                _topic_cut_name(topic_id, index)
                if request["split_topics"]
                else _preset_cut_name(request.get("preset_key"))
            )
            existing_labels: list[str | None] = list(used_labels)
            if list_cut_labels_fn is not None:
                existing_labels.extend(list_cut_labels_fn())
            unique_label = next_cut_label(label, existing_labels)
            edl = dict(edl)
            edl["label"] = unique_label
            cut_name = _create_unique_cut(
                base_name,
                unique_label,
                edl,
                list_cut_names_fn=list_cut_names_fn,
                create_cut_fn=create_cut_fn,
            )
            used_labels.append(unique_label)
            cuts.append(cut_name)
            if best is not None:
                best_id = str(best.get("id") or "")
                for candidate in quote_document.get("candidates") or []:
                    if (
                        isinstance(candidate, dict)
                        and str(candidate.get("id") or "") == best_id
                    ):
                        candidate["status"] = "accepted"
                        break
        except Exception as exc:  # noqa: BLE001 - 单主题落盘失败跳过，其他主题继续。
            warnings.append(f"主题「{label}」筛选失败，已跳过：{exc}")

    write_quote_candidates_fn(copy.deepcopy(quote_document))
    if not cuts:
        raise PlanPipelineError(
            "全部主题的句子筛选均失败",
            warnings=warnings,
        )
    logger.info(
        "plan topics done: topics=%s cuts=%s warnings=%s",
        topics_total,
        len(cuts),
        len(warnings),
    )
    return {
        "cuts": cuts,
        "warnings": warnings,
        "content_map": content_map,
        "quote_candidates": quote_document,
    }


def next_cut_name(base: str, existing: Iterable[str]) -> str:
    occupied = {str(name) for name in existing}
    if base not in occupied:
        return base
    suffix = 2
    while True:
        marker = f"-{suffix}"
        candidate = f"{base[: 32 - len(marker)].rstrip('-')}{marker}"
        if candidate not in occupied:
            return candidate
        suffix += 1


def _select_topic(
    topic: dict[str, Any],
    segments: list[Any],
    *,
    request: dict[str, Any],
    chat_json_fn: Callable[[str, str], dict],
    assemble_prompt_fn: Callable[[str], str],
    tightness: str = "standard",
) -> dict[str, Any]:
    if not segments:
        raise ValueError("主题没有有效字幕句子")
    intent_lines = [
        f"- {_INTENT_BY_KEY[key]['brief']}"
        for key in request["intent"]
    ]
    if request.get("preset_key") == "retake_best":
        intent_lines.append(
            "- 重读择优模式：不强行砍掉原有主题，重点去除说错重来、提词器多遍重读与口误废句，每组重读优先保留最后念顺的一遍"
        )
    if request["intent_extra"]:
        intent_lines.append(f"- 用户补充：{request['intent_extra']}")
    source_ms, minimum_ms, goal_ms, limit_ms = _selection_budget(
        segments, request, tightness,
    )
    min_s = _format_number(minimum_ms / 1000)
    max_s = _format_number(goal_ms / 1000)
    topic_name = str(topic.get("name") or "")
    char_budget_line = _topic_char_budget_line(
        segments,
        duration_min_s=minimum_ms / 1000,
        duration_max_s=goal_ms / 1000,
    )
    low_pct, goal_pct, _ = _TIGHTNESS_RATIOS[tightness]
    ratio_line = f"- {tightness} 档目标保留 {low_pct}–{goal_pct}%，按每条原句的实际秒数核算。"
    if tightness == "tight":
        ratio_line += "严格朝区间删减，先去旁支和可替换的例子。"
    extra = (
        "\n\n## 本主题出片要求\n\n"
        f"主题：{topic_name or '整片'}\n"
        + "\n".join(intent_lines)
        + f"\n{ratio_line}"
        + f"\n- 保留句总时长目标为 {min_s}–{max_s} 秒，宁紧勿超。"
        + f"上限为 {_format_number(limit_ms / 1000)} 秒。"
        + ("素材短于目标时，保住主线即可。" if source_ms < minimum_ms else "")
        + "\n- 同义论点和同类举例各只留最具体的一句。优先删无事实的自评、未落实的未来设想和重复渲染气氛。"
        + "\n- 本规划对输出格式补充一个可选字段 trim_first。若仍有可替换的保留句，请按可删程度将其 ID 列入该数组。"
        + char_budget_line
    )
    system = str(assemble_prompt_fn("koubo_tighten"))
    system = system.replace("{{USER_BRIEF}}", extra)
    system = system.replace(
        "{{TARGET_DURATION}}",
        f"{min_s}–{max_s} 秒",
    )
    if extra not in system:
        system += extra
    user = "\n".join(
        ["以下是本主题字幕（每句格式为 [segment_id | 实际秒数] 文本）："]
        + [
            f"[{segment_id(segment)} | {segment_duration_ms(segment) / 1000:.3f}s] {segment_text(segment)}"
            for segment in segments
        ]
    )
    last_error: Exception | None = None
    for _attempt in (1, 2):
        try:
            raw = chat_json_fn(system, user)
            if not isinstance(raw, dict):
                raise ValueError("句子筛选 AI 返回值必须是 JSON object")
            if not isinstance(raw.get("drop"), list):
                raise ValueError("句子筛选 AI 返回值缺少 drop 数组")
            return raw
        except Exception as exc:  # noqa: BLE001 - 每主题最多重试一次。
            last_error = exc
    assert last_error is not None
    raise last_error


def _topic_char_budget_line(
    segments: list[Any],
    *,
    duration_min_s: int | float,
    duration_max_s: int | float,
) -> str:
    duration_ms = sum(segment_duration_ms(segment) for segment in segments)
    character_count = sum(
        _effective_character_count(segment_text(segment))
        for segment in segments
    )
    if duration_ms <= 0 or character_count <= 0:
        return ""
    characters_per_second = character_count / (duration_ms / 1000)
    minimum = _round_to_tens(float(duration_min_s) * characters_per_second)
    maximum = _round_to_tens(float(duration_max_s) * characters_per_second)
    return (
        "\n- 按本片语速换算，保留句总字数应落在约 "
        f"{minimum}–{maximum} 字。"
    )


def _effective_character_count(text: str) -> int:
    return sum(
        1
        for character in text
        if not character.isspace()
        and not unicodedata.category(character).startswith("P")
    )


def _round_to_tens(value: float) -> int:
    return int(value / 10 + 0.5) * 10


def _selection_budget(
    segments: list[Any],
    request: dict[str, Any],
    tightness: str,
) -> tuple[int, int, int, int]:
    source_ms = sum(segment_duration_ms(segment) for segment in segments)
    requested_min = round(request["duration_min_s"] * 1000)
    requested_max = math.floor(request["duration_max_s"] * 1000)
    low_pct, goal_pct, limit_pct = _TIGHTNESS_RATIOS[tightness]
    if tightness == "standard" and (
        source_ms <= requested_min or request.get("preset_key") == "retake_best"
    ):
        # 素材已短于目标或只需清理重读时，沿用原有绝对时长区间。
        return source_ms, min(requested_min, requested_max), requested_max, requested_max
    ratio_limit = source_ms * limit_pct // 100
    if tightness == "standard":
        ratio_limit = max(ratio_limit, requested_min)
    limit_ms = min(requested_max, ratio_limit)
    goal_ms = (
        min(limit_ms, source_ms * goal_pct // 100) if tightness == "tight" else limit_ms
    )
    minimum_ms = min(goal_ms, max(min(requested_min, limit_ms), source_ms * low_pct // 100))
    return source_ms, minimum_ms, goal_ms, limit_ms


def _build_edl(
    segments: list[Any],
    raw: dict[str, Any],
    *,
    best: dict[str, Any] | None,
    label: str,
    request: dict[str, Any],
    tightness: str = "standard",
    repeat_hook: bool = False,
) -> dict[str, Any]:
    ids = [segment_id(segment) for segment in segments]
    aliases = alias_map(ids)
    drops: dict[str, dict[str, Any]] = {}
    for item in raw.get("drop") or []:
        # 协议只回纯 id 字符串（通用剪辑方案，无理由）；容忍旧 {id, ...} 对象格式。
        if isinstance(item, dict):
            raw_id = item.get("id")
        elif isinstance(item, str):
            raw_id, item = item, {}
        else:
            continue
        canonical = resolve_id(raw_id, aliases)
        if canonical is None:
            continue
        drops[canonical] = item
    kept = {item for item in ids if item not in drops}
    best_segment_id = (
        str(best.get("segment_id") or "")
        if "hook_first" in request["intent"] and isinstance(best, dict)
        else ""
    )
    if best_segment_id in ids:
        kept.add(best_segment_id)
    order = [item for item in ids if item in kept]
    if best_segment_id in order:
        if not repeat_hook:
            order.remove(best_segment_id)
        order.insert(0, best_segment_id)

    source_ms, minimum_ms, _goal_ms, limit_ms = _selection_budget(
        segments, request, tightness,
    )
    durations = {segment_id(segment): segment_duration_ms(segment) for segment in segments}
    before_ms = after_ms = sum(durations[item] for item in order)
    trimmed_ids: list[str] = []
    if after_ms > limit_ms:
        # 沿用预算工具的低优先项先删和锁定保护。新 EDL 没有词级裁切，直接累计原句区间。
        trim_first = raw.get("trim_first")
        priorities = {}
        if isinstance(trim_first, list):
            for item in trim_first:
                if isinstance(item, str):
                    canonical = resolve_id(item, aliases)
                    if canonical in kept:
                        priorities.setdefault(canonical, len(priorities))
        candidates = sorted(
            (item for item in order if item != best_segment_id and durations[item] > 0),
            key=lambda item: (
                durations[item] <= limit_ms,
                priorities.get(item, len(priorities)),
                -durations[item],
            ),
        )
        for item in candidates:
            if after_ms <= limit_ms:
                break
            trimmed_ids.append(item)
            after_ms -= durations[item]
        if not 0 < after_ms <= limit_ms:
            raise ValueError(f"已选整句无法满足 {_format_number(limit_ms / 1000)} 秒的时长上限")
    trimmed = set(trimmed_ids)
    kept.difference_update(trimmed)
    order = [item for item in order if item not in trimmed]

    rows: list[dict[str, Any]] = []
    for segment in segments:
        item_id = segment_id(segment)
        row: dict[str, Any] = {
            "id": item_id,
            "checked": item_id in kept,
            "text": segment_text(segment),
        }
        drop = drops.get(item_id)
        if item_id in trimmed:
            row["reason"] = "超时预算裁剪"
        elif item_id not in kept and drop is not None and drop.get("reason"):
            row["reason"] = str(drop["reason"])[:15]
        if item_id == best_segment_id:
            row["role"] = "quote"
            row["locked"] = True
        rows.append(row)

    brief: dict[str, Any] = {
        "claim": label,
        "intent": list(request["intent"]),
        "intent_extra": request["intent_extra"],
        "target_duration_s": _clean_number((minimum_ms + limit_ms) / 2000),
        "tolerance_s": _clean_number((limit_ms - minimum_ms) / 2000),
        "title_suggestions": [],
        "budget": {
            "tightness": tightness,
            "source_ms": source_ms,
            "limit_ms": limit_ms,
            "before_ms": before_ms,
            "after_ms": after_ms,
            "trimmed_ids": trimmed_ids,
        },
    }
    if request.get("preset_key"):
        brief["preset_key"] = str(request["preset_key"])
    return {
        "label": label,
        "rows": rows,
        "order": order,
        "brief": brief,
        "source": "ai_plan_pipeline",
    }


def _create_unique_cut(
    base_name: str,
    label: str,
    edl: dict[str, Any],
    *,
    list_cut_names_fn: Callable[[], Iterable[str]],
    create_cut_fn: Callable[[str, str, dict[str, Any]], Any],
) -> str:
    for _attempt in range(100):
        name = next_cut_name(base_name, list_cut_names_fn())
        try:
            create_cut_fn(name, label, edl)
            return name
        except CutNameConflict:
            continue
    raise RuntimeError(f"无法为 {base_name} 分配可用 Cut 名称")


def _topic_cut_name(topic_id: str, index: int) -> str:
    slug = _CUT_SLUG_PATTERN.sub("-", topic_id.lower()).strip("-")
    return f"topic-{slug or index}"[:32].rstrip("-")


def _preset_cut_name(preset_key: str | None) -> str:
    if not preset_key:
        return "ai-plan"
    slug = _CUT_SLUG_PATTERN.sub("-", str(preset_key).lower().replace("_", "-")).strip("-")
    return (slug[:32].rstrip("-")) or "ai-plan"


def _topic_label(topic: dict[str, Any], index: int) -> str:
    return str(topic.get("name") or topic.get("summary") or f"主题 {index}").strip()


def _format_duration_range(min_s: int | float, max_s: int | float) -> str:
    min_val = float(min_s)
    max_val = float(max_s)
    if max_val < 120:
        return f"{int(round(min_val))}-{int(round(max_val))}s"
    min_m = _format_number(round(min_val / 60.0, 1))
    max_m = _format_number(round(max_val / 60.0, 1))
    return f"{min_m}m" if min_m == max_m else f"{min_m}-{max_m}m"


def _plan_short_label(request: dict[str, Any]) -> str:
    preset = get_cut_scheme_preset(request.get("preset_key"))
    if preset is not None:
        return str(preset["short_label"])
    extra = str(request.get("intent_extra") or "").strip()
    if extra:
        return extra[:80]
    min_s = float(request.get("duration_min_s") or 180)
    max_s = float(request.get("duration_max_s") or 300)
    if max_s <= 95:
        return "1m 爆款切片"
    if 150 <= min_s <= 210 and 240 <= max_s <= 360:
        return "默认精选 · 3-5m"
    return f"AI 精选 · {_format_duration_range(min_s, max_s)}"


def _intent_summary(intent: list[str], intent_extra: str) -> str:
    if intent_extra.strip():
        return intent_extra.strip()[:80]
    labels = [
        str(_INTENT_BY_KEY[key]["label"])
        for key in intent
        if key in _INTENT_BY_KEY
    ]
    return "、".join(labels) or "AI 剪辑方案"


def _positive_number(value: Any, field: str) -> int | float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        raise ValueError(f"{field} 必须是大于 0 的数字")
    return _clean_number(value)


def _clean_number(value: int | float) -> int | float:
    number = float(value)
    return int(number) if number.is_integer() else number


def _format_number(value: int | float) -> str:
    return str(_clean_number(value))


def _progress(
    progress_fn: Callable[[dict[str, Any]], Any] | None,
    *,
    stage: str,
    detail: str,
    topics_total: int,
    topics_done: int,
) -> None:
    if progress_fn is not None:
        progress_fn(
            {
                "stage": stage,
                "detail": detail,
                "topics_total": topics_total,
                "topics_done": topics_done,
            }
        )


__all__ = [
    "CUT_SCHEME_PRESETS",
    "CutNameConflict",
    "INTENT_PRESETS",
    "PlanPipelineError",
    "generate_plans",
    "get_cut_scheme_preset",
    "next_cut_label",
    "next_cut_name",
    "validate_plan_request",
]
