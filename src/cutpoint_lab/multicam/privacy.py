"""多机位访谈敏感内容红区扫描、借镜禁区与发布隐私门禁（纯 Python stdlib）。

核心安全边界：
- 敏感红区统一记录在 `session` 坐标（整场主时钟坐标系），跨音/画/字/借镜全局传播；
- 区分 `trusted-edit`（内部后期可逆工程）与 `sanitized`（脱敏交付）；
- 当 `purpose == "publish"` 或 `package_mode == "sanitized"` 时，若仍存在未裁决的
  `status == "pending"` 红区，强制抛出 `PrivacyGateError(exit_code=3)` 阻断发布。
"""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from typing import Any

from ..models import Transcript

DEFAULT_REDACTION_KEYWORDS: tuple[str, ...] = (
    "打码",
    "消音",
    "匿名",
    "别写名字",
    "不要写名字",
    "这段掐掉",
    "掐掉",
    "别播",
    "马赛克",
    "不方便说",
    "别放出去",
)

_VALID_STATUSES = frozenset({"pending", "confirmed", "dismissed"})
_VALID_ACTIONS = frozenset({"review", "mute", "bleep", "mask", "omit"})
_EXECUTABLE_ACTIONS = frozenset({"mute", "bleep", "mask", "omit"})


class PrivacyGateError(RuntimeError):
    """未处理敏感红区触发的发布/脱敏硬门禁异常（退出码 3）。"""

    exit_code: int = 3

    def __init__(
        self,
        message: str,
        *,
        pending_zones: Sequence[Mapping[str, Any]] | None = None,
    ) -> None:
        super().__init__(message)
        self.exit_code = 3
        self.pending_zones: list[dict[str, Any]] = [dict(z) for z in (pending_zones or [])]


def _extract_transcript_segments(transcript: Any) -> list[dict[str, Any]]:
    """统一抽取 Transcript 对象、dict 或分段列表为标准片段字典序列（session 坐标）。"""

    if transcript is None:
        return []

    raw_items: Sequence[Any]
    if isinstance(transcript, Transcript):
        raw_items = transcript.segments
    elif isinstance(transcript, Mapping):
        raw_items = transcript.get("segments") or []
    elif isinstance(transcript, Sequence) and not isinstance(transcript, (str, bytes)):
        raw_items = transcript
    else:
        return []

    normalized: list[dict[str, Any]] = []
    for item in raw_items:
        if isinstance(item, Mapping):
            start_raw = item.get("session_start_ms")
            if start_raw is None:
                start_raw = item.get("source_start_ms")
            if start_raw is None:
                start_raw = item.get("start_ms", 0)

            end_raw = item.get("session_end_ms")
            if end_raw is None:
                end_raw = item.get("source_end_ms")
            if end_raw is None:
                end_raw = item.get("end_ms", 0)

            text = str(item.get("text") or "").strip()
            speaker = item.get("speaker_id") or item.get("speaker")
            speaker_id = str(speaker).strip() if speaker is not None and str(speaker).strip() else None
        else:
            start_raw = getattr(item, "start_ms", 0)
            end_raw = getattr(item, "end_ms", 0)
            text = str(getattr(item, "text", "") or "").strip()
            speaker = getattr(item, "speaker_id", None)
            speaker_id = str(speaker).strip() if speaker is not None and str(speaker).strip() else None

        start_ms = max(0, int(round(float(start_raw))))
        end_ms = max(start_ms + 1, int(round(float(end_raw))))
        normalized.append(
            {
                "start_ms": start_ms,
                "end_ms": end_ms,
                "text": text,
                "speaker_id": speaker_id,
            }
        )

    normalized.sort(key=lambda seg: (seg["start_ms"], seg["end_ms"]))
    return normalized


def scan_redaction_candidates(
    transcript: Any,
    *,
    custom_keywords: Sequence[str] | None = None,
    lookback_ms: int = 8000,
    pad_after_ms: int = 1500,
) -> list[dict[str, Any]]:
    """扫描原始转写中的口头敏感提示词，生成 `session` 坐标候选红区并合并重叠段。"""

    segments = _extract_transcript_segments(transcript)
    if not segments:
        return []

    keywords: list[str] = []
    seen_kw: set[str] = set()
    for raw_kw in (*DEFAULT_REDACTION_KEYWORDS, *(custom_keywords or ())):
        kw = str(raw_kw or "").strip()
        if kw and kw.lower() not in seen_kw:
            seen_kw.add(kw.lower())
            keywords.append(kw)

    lookback = max(0, int(lookback_ms))
    pad_after = max(0, int(pad_after_ms))

    raw_candidates: list[dict[str, Any]] = []
    for seg in segments:
        text = seg["text"]
        if not text:
            continue
        text_lower = text.lower()
        matched = [kw for kw in keywords if kw.lower() in text_lower]
        if not matched:
            continue

        z_start = max(0, seg["start_ms"] - lookback)
        z_end = max(z_start + 1, seg["end_ms"] + pad_after)
        raw_candidates.append(
            {
                "session_start_ms": z_start,
                "session_end_ms": z_end,
                "keywords": matched,
                "excerpts": [text[:160]],
            }
        )

    if not raw_candidates:
        return []

    raw_candidates.sort(key=lambda item: (item["session_start_ms"], item["session_end_ms"]))
    merged: list[dict[str, Any]] = []
    for cand in raw_candidates:
        if not merged or cand["session_start_ms"] > merged[-1]["session_end_ms"]:
            merged.append(
                {
                    "session_start_ms": cand["session_start_ms"],
                    "session_end_ms": cand["session_end_ms"],
                    "keywords": list(cand["keywords"]),
                    "excerpts": list(cand["excerpts"]),
                }
            )
            continue

        prev = merged[-1]
        prev["session_end_ms"] = max(prev["session_end_ms"], cand["session_end_ms"])
        for kw in cand["keywords"]:
            if kw not in prev["keywords"]:
                prev["keywords"].append(kw)
        for ex in cand["excerpts"]:
            if ex not in prev["excerpts"]:
                prev["excerpts"].append(ex)

    zones: list[dict[str, Any]] = []
    for idx, item in enumerate(merged, start=1):
        zs = int(item["session_start_ms"])
        ze = max(zs + 1, int(item["session_end_ms"]))
        participants: list[str] = []
        seen_p: set[str] = set()
        for seg in segments:
            if min(ze, seg["end_ms"]) > max(zs, seg["start_ms"]):
                spk = seg["speaker_id"]
                if spk and spk not in seen_p:
                    seen_p.add(spk)
                    participants.append(spk)

        trigger_str = "oral_cue:" + ",".join(item["keywords"])
        excerpt_str = " / ".join(item["excerpts"])[:240]
        zones.append(
            {
                "zone_id": f"red_{idx:02d}",
                "session_start_ms": zs,
                "session_end_ms": ze,
                "trigger": trigger_str,
                "excerpt": excerpt_str,
                "status": "pending",
                "action": "review",
                "forbid_reaction_reuse": True,
                "affected_participants": participants,
            }
        )
    return zones


def update_redaction_zone(
    plan: Mapping[str, Any],
    zone_id: str,
    *,
    status: str,
    action: str | None = None,
) -> dict[str, Any]:
    """更新 `multicam_plan` 中指定敏感红区的审阅状态与处置动作，返回新副本。"""

    if status not in _VALID_STATUSES:
        raise ValueError(f"非法红区状态 {status!r}，允许范围：{sorted(_VALID_STATUSES)}")
    if action is not None and action not in _VALID_ACTIONS:
        raise ValueError(f"非法红区动作 {action!r}，允许范围：{sorted(_VALID_ACTIONS)}")

    updated = copy.deepcopy(dict(plan))
    zones = updated.get("redaction_zones")
    if not isinstance(zones, list):
        raise ValueError(f"计划中不存在敏感红区列表，无法更新 {zone_id!r}")

    found = False
    for zone in zones:
        if isinstance(zone, dict) and zone.get("zone_id") == zone_id:
            effective_action = action if action is not None else str(zone.get("action") or "review")
            if status == "confirmed" and effective_action not in _EXECUTABLE_ACTIONS:
                raise ValueError(
                    "确认敏感红区时必须指定可执行处置动作 (mute|bleep|mask|omit)，不能保持 review"
                )
            zone["status"] = status
            if action is not None:
                zone["action"] = action
            found = True
            break

    if not found:
        raise ValueError(f"未找到指定敏感红区：{zone_id!r}")

    summary = updated.get("summary")
    if isinstance(summary, dict):
        summary["redaction_count"] = len(zones)
        summary["pending_redaction_count"] = sum(
            1 for z in zones if isinstance(z, Mapping) and z.get("status") == "pending"
        )
    return updated


def get_forbidden_reaction_ranges(
    redaction_zones: Sequence[Mapping[str, Any]] | None,
) -> list[list[int]]:
    """提取所有未驳回且禁止借镜复用的敏感红区 `session` 坐标区间（排序并合并重叠）。"""

    if not redaction_zones:
        return []

    raw: list[tuple[int, int]] = []
    for zone in redaction_zones:
        if not isinstance(zone, Mapping):
            continue
        if zone.get("status") == "dismissed":
            continue
        if not bool(zone.get("forbid_reaction_reuse", True)):
            continue
        zs = int(zone.get("session_start_ms", 0))
        ze = int(zone.get("session_end_ms", 0))
        if ze > zs:
            raw.append((max(0, zs), ze))

    if not raw:
        return []

    raw.sort(key=lambda item: (item[0], item[1]))
    merged: list[list[int]] = []
    for zs, ze in raw:
        if not merged or zs > merged[-1][1]:
            merged.append([zs, ze])
        else:
            merged[-1][1] = max(merged[-1][1], ze)
    return merged


def assert_publish_privacy_safe(
    plan: Mapping[str, Any],
    *,
    package_mode: str = "trusted-edit",
    purpose: str = "publish",
) -> None:
    """校验发布或脱敏导出前的敏感红区门禁；存在未裁决 `pending` 红区时抛出 `PrivacyGateError`。"""

    effective_mode = str(package_mode or plan.get("package_mode") or "trusted-edit")
    plan_mode = str(plan.get("package_mode") or "trusted-edit")
    must_block = (purpose == "publish") or (effective_mode == "sanitized") or (plan_mode == "sanitized")
    if not must_block:
        return

    zones = plan.get("redaction_zones") or []
    blocking: list[dict[str, Any]] = []
    for z in zones:
        if not isinstance(z, Mapping):
            continue
        st = str(z.get("status") or "").strip().lower()
        act = str(z.get("action") or "").strip().lower()
        if st == "pending" or (st == "confirmed" and act not in _EXECUTABLE_ACTIONS):
            blocking.append(dict(z))
    if blocking:
        ids = ", ".join(str(z.get("zone_id") or "?") for z in blocking)
        raise PrivacyGateError(
            f"隐私安全门禁拦截：存在 {len(blocking)} 个未完成可执行处置的敏感红区（{ids}；pending 或 confirmed+review），"
            f"禁止在 purpose={purpose!r} / package_mode={effective_mode!r} 下继续操作。",
            pending_zones=blocking,
        )


__all__ = [
    "DEFAULT_REDACTION_KEYWORDS",
    "PrivacyGateError",
    "assert_publish_privacy_safe",
    "get_forbidden_reaction_ranges",
    "scan_redaction_candidates",
    "update_redaction_zone",
]
