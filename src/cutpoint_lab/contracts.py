from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any


# ============ 8 个 Canonical Schema 常量（统一收口为 talkcut.<name>/v1） ============

SCHEMA_HANDOFF = "talkcut.handoff/v1"
SCHEMA_BRAND_PROFILE = "talkcut.brand_profile/v1"
SCHEMA_OVERLAY_SPEC = "talkcut.overlay_spec/v1"
SCHEMA_BROLL_PLAN = "talkcut.broll_plan/v1"
SCHEMA_SFX_PLAN = "talkcut.sfx_plan/v1"
SCHEMA_POLISH_MANIFEST = "talkcut.polish_manifest/v1"
SCHEMA_CAMERA_PLAN = "talkcut.camera_plan/v1"
SCHEMA_REVIEW_DECISIONS = "talkcut.review_decisions/v1"

ALL_SCHEMAS: frozenset[str] = frozenset(
    {
        SCHEMA_HANDOFF,
        SCHEMA_BRAND_PROFILE,
        SCHEMA_OVERLAY_SPEC,
        SCHEMA_BROLL_PLAN,
        SCHEMA_SFX_PLAN,
        SCHEMA_POLISH_MANIFEST,
        SCHEMA_CAMERA_PLAN,
        SCHEMA_REVIEW_DECISIONS,
    }
)

# 读取端向后兼容别名映射（例如早期设计中的连字符命名）
SCHEMA_ALIASES: dict[str, str] = {
    "talkcut-handoff/v1": SCHEMA_HANDOFF,
    "handoff/v1": SCHEMA_HANDOFF,
    "talkcut-brand-profile/v1": SCHEMA_BRAND_PROFILE,
    "talkcut-brand_profile/v1": SCHEMA_BRAND_PROFILE,
    "brand-profile/v1": SCHEMA_BRAND_PROFILE,
    "talkcut-overlay-spec/v1": SCHEMA_OVERLAY_SPEC,
    "talkcut-overlay_spec/v1": SCHEMA_OVERLAY_SPEC,
    "overlay-spec/v1": SCHEMA_OVERLAY_SPEC,
    "broll-plan/v1": SCHEMA_BROLL_PLAN,
    "talkcut-broll-plan/v1": SCHEMA_BROLL_PLAN,
    "talkcut-broll_plan/v1": SCHEMA_BROLL_PLAN,
    "talkcut-sfx-plan/v1": SCHEMA_SFX_PLAN,
    "talkcut-sfx_plan/v1": SCHEMA_SFX_PLAN,
    "sfx-plan/v1": SCHEMA_SFX_PLAN,
    "talkcut-polish-manifest/v1": SCHEMA_POLISH_MANIFEST,
    "talkcut-polish_manifest/v1": SCHEMA_POLISH_MANIFEST,
    "polish-manifest/v1": SCHEMA_POLISH_MANIFEST,
    "talkcut-camera-plan/v1": SCHEMA_CAMERA_PLAN,
    "talkcut-camera_plan/v1": SCHEMA_CAMERA_PLAN,
    "camera-plan/v1": SCHEMA_CAMERA_PLAN,
    "talkcut-review-decisions/v1": SCHEMA_REVIEW_DECISIONS,
    "talkcut-review_decisions/v1": SCHEMA_REVIEW_DECISIONS,
    "review-decisions/v1": SCHEMA_REVIEW_DECISIONS,
}

# 规范化哈希计算时可剥离的易变元数据字段（防止时间戳/缓存标记导致伪失效）
VOLATILE_FIELDS: frozenset[str] = frozenset(
    {
        "created_at",
        "updated_at",
        "checked_at",
        "confirmed_at",
        "reviewed_at",
        "cached",
        "stage_timings_ms",
        "abs_path",
    }
)

_HASH_CHUNK_SIZE = 1024 * 1024
_BRAND_ID_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_CUT_NAME_RE = re.compile(r"^[a-z0-9_-]{1,64}$")

# 各类枚举集合
_OVERLAY_KINDS = frozenset(
    {
        "popIn",
        "wordKaraoke",
        "typewriter",
        "highlightPill",
        "slam",
        "stamp",
        "equation",
        "qaCard",
        "lowerThird",
        "chapterCard",
        "dataCounter",
        "graphicCard",
        "jumpCutZoom",
        "kenBurns",
        "transition",
    }
)
_OVERLAY_BACKENDS = frozenset({"auto", "rk", "hyperframes"})
_BROLL_STATUSES = frozenset({"draft", "reviewing", "locked"})
_BROLL_MODES = frozenset({"cover", "overlay", "split"})
_CAMERA_TIERS = frozenset({"center", "light-director", "heavy-director"})
_CAMERA_SHOT_MODES = frozenset({"wide", "focus"})
_HUMAN_REVIEW_STATUSES = frozenset({"pending", "approved", "changes_requested"})
_MACHINE_QC_STATUSES = frozenset({"pass", "passed", "warn", "fail", "failed", "pending"})
_SEMANTIC_REVIEW_STATUSES = frozenset({"pass", "passed", "warn", "flagged", "fail", "skipped", "pending"})
_COPY_CONFIRM_STATUSES = frozenset({"pending", "confirmed", "stale"})


# ============ 原子 I/O 与确定性内容指纹工具 ============


def atomic_write_json(
    path: str | Path,
    payload: Any,
    *,
    indent: int = 2,
    mode: int | None = None,
) -> Path:
    """使用同目录临时文件 + fsync + os.replace 原子写入 JSON，杜绝半截损坏文件。"""

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, ensure_ascii=False, indent=indent) + "\n"

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            os.chmod(tmp_path, mode)
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
    return target


def read_json(path: str | Path) -> Any:
    """读取 UTF-8 JSON 文件并反序列化。"""

    return json.loads(Path(path).read_text(encoding="utf-8"))


def _normalize_for_canonical(obj: Any, *, strip_volatile: bool) -> Any:
    if isinstance(obj, Path):
        return obj.as_posix()
    if isinstance(obj, Mapping):
        result: dict[str, Any] = {}
        for k, v in obj.items():
            key = str(k)
            if strip_volatile and key in VOLATILE_FIELDS:
                continue
            result[key] = _normalize_for_canonical(v, strip_volatile=strip_volatile)
        return result
    if isinstance(obj, (list, tuple)):
        return [_normalize_for_canonical(item, strip_volatile=strip_volatile) for item in obj]
    if isinstance(obj, (set, frozenset)):
        normalized = [_normalize_for_canonical(item, strip_volatile=strip_volatile) for item in obj]
        return sorted(normalized, key=lambda x: json.dumps(x, sort_keys=True, ensure_ascii=False))
    return obj


def canonical_json_bytes(obj: Any, *, strip_volatile: bool = False) -> bytes:
    """将任意 JSON 兼容对象编码为确定性 UTF-8 字节串（排序键 + 紧凑分隔符）。"""

    normalized = _normalize_for_canonical(obj, strip_volatile=strip_volatile)
    return json.dumps(
        normalized,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def canonical_sha256(obj: Any, *, strip_volatile: bool = False) -> str:
    """计算对象的规范化 SHA-256 十六进制指纹。"""

    return hashlib.sha256(canonical_json_bytes(obj, strip_volatile=strip_volatile)).hexdigest()


def file_sha256(path: str | Path, *, chunk_size: int = _HASH_CHUNK_SIZE) -> str:
    """分块流式计算文件 SHA-256 指纹，恒定内存开销。"""

    if chunk_size <= 0:
        raise ValueError("chunk_size 必须大于 0")
    digest = hashlib.sha256()
    with open(Path(path), "rb") as stream:
        while chunk := stream.read(chunk_size):
            digest.update(chunk)
    return digest.hexdigest()


def compute_stage_fingerprint(
    inputs_dict: Mapping[str, Any],
    *,
    stage_name: str | None = None,
    algo_version: str | None = None,
) -> str:
    """计算 12 节点 SHA-256 增量缓存 DAG 的阶段输入指纹。

    自动剥离易变元数据字段（created_at / updated_at / stage_timings_ms 等），
    并可选混入 stage_name 与 algo_version，确保算法升级或参数变更精准失效。
    """

    if not isinstance(inputs_dict, Mapping):
        raise TypeError("inputs_dict 必须为映射对象 (dict/Mapping)")
    envelope: dict[str, Any] = {"inputs": dict(inputs_dict)}
    if stage_name is not None:
        envelope["stage_name"] = str(stage_name)
    if algo_version is not None:
        envelope["algo_version"] = str(algo_version)
    return canonical_sha256(envelope, strip_volatile=True)


def normalize_schema_version(
    raw: Any,
    *,
    expected_schema: str | None = None,
) -> str | None:
    """将输入 schema 版本号规范化为 canonical `talkcut.<name>/v1`，兼容历史别名。"""

    if isinstance(raw, str):
        cleaned = raw.strip()
        if cleaned in ALL_SCHEMAS:
            return cleaned
        if cleaned in SCHEMA_ALIASES:
            return SCHEMA_ALIASES[cleaned]
        return cleaned
    # 兼容旧版 camera_plan.json 使用整数 1 的情况
    if _is_int(raw) and raw == 1 and expected_schema == SCHEMA_CAMERA_PLAN:
        return SCHEMA_CAMERA_PLAN
    return None


# ============ 纯 stdlib 契约校验引擎 ============


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _require_dict(
    parent: Mapping[str, Any],
    key: str,
    errors: list[str],
    *,
    prefix: str = "",
) -> Mapping[str, Any] | None:
    full = f"{prefix}.{key}" if prefix else key
    if key not in parent or not isinstance(parent[key], Mapping):
        errors.append(f"{full}: 必填字段缺失或不是对象 (dict)")
        return None
    return parent[key]


def _require_list(
    parent: Mapping[str, Any],
    key: str,
    errors: list[str],
    *,
    prefix: str = "",
    non_empty: bool = False,
) -> Sequence[Any] | None:
    full = f"{prefix}.{key}" if prefix else key
    value = parent.get(key)
    if not isinstance(value, list):
        errors.append(f"{full}: 必填字段缺失或不是数组 (list)")
        return None
    if non_empty and len(value) == 0:
        errors.append(f"{full}: 数组不能为空")
    return value


def _require_str(
    parent: Mapping[str, Any],
    key: str,
    errors: list[str],
    *,
    prefix: str = "",
    allow_empty: bool = False,
) -> str | None:
    full = f"{prefix}.{key}" if prefix else key
    value = parent.get(key)
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        errors.append(f"{full}: 必须为非空字符串")
        return None
    return value


def _require_bool(
    parent: Mapping[str, Any],
    key: str,
    errors: list[str],
    *,
    prefix: str = "",
) -> bool | None:
    full = f"{prefix}.{key}" if prefix else key
    value = parent.get(key)
    if not isinstance(value, bool):
        errors.append(f"{full}: 必须为布尔值 (bool)")
        return None
    return value


def _require_enum(
    parent: Mapping[str, Any],
    key: str,
    allowed: frozenset[str],
    errors: list[str],
    *,
    prefix: str = "",
) -> str | None:
    full = f"{prefix}.{key}" if prefix else key
    value = parent.get(key)
    if not isinstance(value, str) or value not in allowed:
        opts = ", ".join(sorted(allowed))
        errors.append(f"{full}: 值 {value!r} 非法，允许范围 [{opts}]")
        return None
    return value


def _require_int_range(
    parent: Mapping[str, Any],
    key: str,
    errors: list[str],
    *,
    prefix: str = "",
    min_value: int | None = None,
    max_value: int | None = None,
) -> int | None:
    full = f"{prefix}.{key}" if prefix else key
    value = parent.get(key)
    if not _is_int(value):
        errors.append(f"{full}: 必须为整数 (int)")
        return None
    if min_value is not None and value < min_value:
        errors.append(f"{full}: 值 {value} 小于下限 {min_value}")
    if max_value is not None and value > max_value:
        errors.append(f"{full}: 值 {value} 大于上限 {max_value}")
    return value


def _require_num_range(
    parent: Mapping[str, Any],
    key: str,
    errors: list[str],
    *,
    prefix: str = "",
    min_value: float | None = None,
    max_value: float | None = None,
) -> float | None:
    full = f"{prefix}.{key}" if prefix else key
    value = parent.get(key)
    if not _is_number(value):
        errors.append(f"{full}: 必须为数值 (int/float)")
        return None
    fval = float(value)
    if min_value is not None and fval < min_value:
        errors.append(f"{full}: 值 {fval} 小于下限 {min_value}")
    if max_value is not None and fval > max_value:
        errors.append(f"{full}: 值 {fval} 大于上限 {max_value}")
    return fval


def _validate_four_state_qc(qc: Mapping[str, Any], errors: list[str], *, prefix: str = "qc") -> None:
    """校验四态隔离 QC 结构（machine_qc / semantic_review / copy_confirmation / human_review）。"""

    checks = [
        ("machine_qc", _MACHINE_QC_STATUSES),
        ("semantic_review", _SEMANTIC_REVIEW_STATUSES),
        ("copy_confirmation", _COPY_CONFIRM_STATUSES),
        ("human_review", _HUMAN_REVIEW_STATUSES),
    ]
    for field, allowed in checks:
        block = _require_dict(qc, field, errors, prefix=prefix)
        if block is not None:
            _require_enum(block, "status", allowed, errors, prefix=f"{prefix}.{field}")


def _validate_handoff(payload: Mapping[str, Any], errors: list[str]) -> None:
    _require_enum(payload, "mode", frozenset({"from_talkcut", "standalone_video"}), errors)
    _require_str(payload, "project_id", errors)
    cut_name = _require_str(payload, "cut_name", errors)
    if cut_name is not None and not _CUT_NAME_RE.match(cut_name):
        errors.append(f"cut_name: {cut_name!r} 不符合格式要求")

    source = _require_dict(payload, "source", errors)
    if source is not None:
        _require_str(source, "path", errors, prefix="source")
        _require_int_range(source, "duration_ms", errors, prefix="source", min_value=0)
        _require_int_range(source, "width", errors, prefix="source", min_value=1)
        _require_int_range(source, "height", errors, prefix="source", min_value=1)

    edited = _require_dict(payload, "edited", errors)
    if edited is not None:
        _require_str(edited, "video_rel_path", errors, prefix="edited")
        _require_int_range(edited, "duration_ms", errors, prefix="edited", min_value=0)
        _require_int_range(edited, "width", errors, prefix="edited", min_value=1)
        _require_int_range(edited, "height", errors, prefix="edited", min_value=1)

    pacing = payload.get("pacing")
    if pacing is not None:
        if not isinstance(pacing, Mapping):
            errors.append("pacing: 必须为对象 (dict)")
        else:
            _require_num_range(pacing, "speed", errors, prefix="pacing", min_value=0.5, max_value=3.0)

    segments = _require_list(payload, "segments", errors)
    if segments is not None:
        for idx, seg in enumerate(segments):
            sp = f"segments[{idx}]"
            if not isinstance(seg, Mapping):
                errors.append(f"{sp}: 必须为对象 (dict)")
                continue
            _require_str(seg, "id", errors, prefix=sp)
            start_ms = _require_int_range(seg, "start_ms", errors, prefix=sp, min_value=0)
            end_ms = _require_int_range(seg, "end_ms", errors, prefix=sp, min_value=0)
            if start_ms is not None and end_ms is not None and end_ms <= start_ms:
                errors.append(f"{sp}: end_ms ({end_ms}) 必须大于 start_ms ({start_ms})")

    cuts = _require_list(payload, "cuts", errors)
    cuts_ms = payload.get("cuts_ms")
    if cuts is not None:
        cut_timelines: list[int] = []
        for idx, cut in enumerate(cuts):
            cp = f"cuts[{idx}]"
            if not isinstance(cut, Mapping):
                errors.append(f"{cp}: 必须为对象 (dict)")
                continue
            tms = _require_int_range(cut, "timeline_ms", errors, prefix=cp, min_value=0)
            if tms is not None:
                cut_timelines.append(tms)
        if cuts_ms is not None:
            if not isinstance(cuts_ms, list) or not all(_is_int(v) and v >= 0 for v in cuts_ms):
                errors.append("cuts_ms: 必须为非负整数数组")
            elif len(cut_timelines) == len(cuts) and cuts_ms != cut_timelines:
                errors.append("cuts_ms: 与 cuts[].timeline_ms 不一致")

    qc = _require_dict(payload, "qc", errors)
    if qc is not None:
        _validate_four_state_qc(qc, errors, prefix="qc")


def _validate_brand_profile(payload: Mapping[str, Any], errors: list[str]) -> None:
    brand_id = _require_str(payload, "brand_id", errors)
    if brand_id is not None and not _BRAND_ID_RE.match(brand_id):
        errors.append(f"brand_id: {brand_id!r} 必须仅含小写字母、数字与连字符")
    _require_str(payload, "display_name", errors)
    _require_int_range(payload, "revision", errors, min_value=1)

    palette = _require_dict(payload, "palette", errors)
    if palette is not None:
        _require_enum(palette, "mode", frozenset({"fixed", "auto_from_frame"}), errors, prefix="palette")
        for color_key in ("primary", "accent", "text_primary", "bg_dark"):
            _require_str(palette, color_key, errors, prefix="palette")

    safe_zones = _require_dict(payload, "safe_zones", errors)
    if safe_zones is not None:
        for aspect in ("9x16", "16x9"):
            box = _require_dict(safe_zones, aspect, errors, prefix="safe_zones")
            if box is not None:
                _require_int_range(box, "width", errors, prefix=f"safe_zones.{aspect}", min_value=1)
                _require_int_range(box, "height", errors, prefix=f"safe_zones.{aspect}", min_value=1)

    subtitle = _require_dict(payload, "subtitle_style", errors)
    if subtitle is not None:
        _require_int_range(subtitle, "max_lines", errors, prefix="subtitle_style", min_value=1, max_value=4)
        _require_num_range(
            subtitle, "max_width_ratio", errors, prefix="subtitle_style", min_value=0.3, max_value=1.0
        )

    watermark = _require_dict(payload, "watermark", errors)
    if watermark is not None:
        _require_bool(watermark, "enabled", errors, prefix="watermark")
        _require_enum(watermark, "corner", frozenset({"tl", "tr", "bl", "br"}), errors, prefix="watermark")
        _require_num_range(watermark, "opacity", errors, prefix="watermark", min_value=0.0, max_value=1.0)

    camera = _require_dict(payload, "camera", errors)
    if camera is not None:
        _require_bool(camera, "interview_auto_camera", errors, prefix="camera")
        _require_enum(
            camera,
            "interview_default_tier",
            frozenset({"light-director", "heavy-director"}),
            errors,
            prefix="camera",
        )
        _require_num_range(camera, "face_y_ratio", errors, prefix="camera", min_value=0.05, max_value=0.95)

    engines = _require_dict(payload, "engines", errors)
    if engines is not None:
        _require_enum(engines, "overlay_backend", _OVERLAY_BACKENDS, errors, prefix="engines")


def _validate_overlay_spec(payload: Mapping[str, Any], errors: list[str]) -> None:
    _require_str(payload, "project_id", errors)
    _require_str(payload, "cut_name", errors)

    canvas = _require_dict(payload, "canvas", errors)
    if canvas is not None:
        _require_int_range(canvas, "width", errors, prefix="canvas", min_value=1)
        _require_int_range(canvas, "height", errors, prefix="canvas", min_value=1)
        _require_num_range(canvas, "fps", errors, prefix="canvas", min_value=1.0, max_value=240.0)
        _require_int_range(canvas, "duration_ms", errors, prefix="canvas", min_value=1)

    backend = _require_dict(payload, "backend", errors)
    if backend is not None:
        _require_enum(backend, "preferred", _OVERLAY_BACKENDS, errors, prefix="backend")

    events = _require_list(payload, "events", errors)
    if events is not None:
        seen_ids: set[str] = set()
        for idx, ev in enumerate(events):
            ep = f"events[{idx}]"
            if not isinstance(ev, Mapping):
                errors.append(f"{ep}: 必须为对象 (dict)")
                continue
            eid = _require_str(ev, "event_id", errors, prefix=ep)
            if eid is not None:
                if eid in seen_ids:
                    errors.append(f"{ep}.event_id: 重复的事件 ID {eid!r}")
                seen_ids.add(eid)
            _require_enum(ev, "kind", _OVERLAY_KINDS, errors, prefix=ep)
            start_ms = _require_int_range(ev, "start_ms", errors, prefix=ep, min_value=0)
            end_ms = _require_int_range(ev, "end_ms", errors, prefix=ep, min_value=0)
            if start_ms is not None and end_ms is not None and end_ms <= start_ms:
                errors.append(f"{ep}: end_ms ({end_ms}) 必须大于 start_ms ({start_ms})")


def _validate_broll_plan(payload: Mapping[str, Any], errors: list[str]) -> None:
    _require_str(payload, "project_id", errors)
    _require_str(payload, "cut_name", errors)
    _require_enum(payload, "status", _BROLL_STATUSES, errors)
    if "assets_ready" in payload:
        _require_bool(payload, "assets_ready", errors)

    slots = _require_list(payload, "slots", errors)
    if slots is not None:
        seen_ids: set[str] = set()
        for idx, slot in enumerate(slots):
            sp = f"slots[{idx}]"
            if not isinstance(slot, Mapping):
                errors.append(f"{sp}: 必须为对象 (dict)")
                continue
            sid = _require_str(slot, "slot_id", errors, prefix=sp)
            if sid is not None:
                if sid in seen_ids:
                    errors.append(f"{sp}.slot_id: 重复的槽位 ID {sid!r}")
                seen_ids.add(sid)
            _require_bool(slot, "enabled", errors, prefix=sp)
            start_ms = _require_int_range(slot, "start_ms", errors, prefix=sp, min_value=0)
            end_ms = _require_int_range(slot, "end_ms", errors, prefix=sp, min_value=0)
            if start_ms is not None and end_ms is not None and end_ms <= start_ms:
                errors.append(f"{sp}: end_ms ({end_ms}) 必须大于 start_ms ({start_ms})")
            _require_enum(slot, "mode", _BROLL_MODES, errors, prefix=sp)

            # 硬不变量：空镜原声必须静音
            if "mute_audio" in slot and slot["mute_audio"] is not True:
                errors.append(f"{sp}.mute_audio: 空镜原声必须强制静音 (true)")

            # 硬不变量：防抢拍（start_ms >= trigger_word_start_ms）
            anchor = slot.get("anchor")
            if isinstance(anchor, Mapping):
                trig_start = anchor.get("trigger_word_start_ms")
                if _is_int(trig_start) and start_ms is not None and start_ms < trig_start:
                    errors.append(
                        f"{sp}: 触发词防抢拍违规，start_ms ({start_ms}) 小于 trigger_word_start_ms ({trig_start})"
                    )


def _validate_sfx_plan(payload: Mapping[str, Any], errors: list[str]) -> None:
    _require_str(payload, "project_id", errors)
    _require_str(payload, "cut_name", errors)
    _require_bool(payload, "enabled", errors)
    _require_dict(payload, "master_limits", errors)
    bgm = _require_dict(payload, "bgm", errors)
    if bgm is not None:
        _require_bool(bgm, "enabled", errors, prefix="bgm")

    events = _require_list(payload, "events", errors)
    if events is not None:
        seen_ids: set[str] = set()
        for idx, ev in enumerate(events):
            ep = f"events[{idx}]"
            if not isinstance(ev, Mapping):
                errors.append(f"{ep}: 必须为对象 (dict)")
                continue
            sid = _require_str(ev, "sfx_id", errors, prefix=ep)
            if sid is not None:
                if sid in seen_ids:
                    errors.append(f"{ep}.sfx_id: 重复的音效 ID {sid!r}")
                seen_ids.add(sid)
            _require_int_range(ev, "play_at_ms", errors, prefix=ep, min_value=0)
            _require_enum(
                ev,
                "trigger_source",
                frozenset({"cut_zoom", "overlay_event", "chapter_start", "broll_in", "manual"}),
                errors,
                prefix=ep,
            )


def _validate_polish_manifest(payload: Mapping[str, Any], errors: list[str]) -> None:
    _require_str(payload, "project_id", errors)
    _require_str(payload, "cut_name", errors)
    _require_enum(payload, "mode", frozenset({"from_handoff", "standalone_video"}), errors)
    _require_dict(payload, "inputs", errors)
    pipeline_cfg = _require_dict(payload, "pipeline_config", errors)
    if pipeline_cfg is not None:
        _require_enum(pipeline_cfg, "framing_tier", _CAMERA_TIERS, errors, prefix="pipeline_config")
    _require_dict(payload, "outputs", errors)
    qc = _require_dict(payload, "qc", errors)
    if qc is not None:
        _validate_four_state_qc(qc, errors, prefix="qc")


def _validate_camera_plan(payload: Mapping[str, Any], errors: list[str]) -> None:
    _require_enum(payload, "tier", _CAMERA_TIERS, errors)
    duration_ms = _require_int_range(payload, "duration_ms", errors, min_value=1)

    src_w: int | None = None
    src_h: int | None = None
    source_size = payload.get("source_size")
    if (
        isinstance(source_size, list)
        and len(source_size) == 2
        and _is_int(source_size[0])
        and _is_int(source_size[1])
        and source_size[0] >= 64
        and source_size[1] >= 64
    ):
        src_w, src_h = source_size[0], source_size[1]
    else:
        errors.append("source_size: 必须为长度为 2 的正整数数组 [width, height] (>= 64)")

    target_size = payload.get("target_size")
    if not (
        isinstance(target_size, list)
        and len(target_size) == 2
        and _is_int(target_size[0])
        and _is_int(target_size[1])
        and target_size[0] >= 64
        and target_size[1] >= 64
    ):
        errors.append("target_size: 必须为长度为 2 的正整数数组 [width, height] (>= 64)")

    shots = _require_list(payload, "shots", errors, non_empty=True)
    if shots is not None and len(shots) > 0:
        prev_end: int | None = None
        for idx, shot in enumerate(shots):
            sp = f"shots[{idx}]"
            if not isinstance(shot, Mapping):
                errors.append(f"{sp}: 必须为对象 (dict)")
                continue
            start_ms = _require_int_range(shot, "start_ms", errors, prefix=sp, min_value=0)
            end_ms = _require_int_range(shot, "end_ms", errors, prefix=sp, min_value=0)
            _require_enum(shot, "mode", _CAMERA_SHOT_MODES, errors, prefix=sp)

            if start_ms is not None and end_ms is not None:
                if end_ms <= start_ms:
                    errors.append(f"{sp}: end_ms ({end_ms}) 必须大于 start_ms ({start_ms})")
                if idx == 0 and start_ms != 0:
                    errors.append(f"{sp}: 首段镜头必须从 0ms 开始，当前为 {start_ms}ms")
                if prev_end is not None and start_ms != prev_end:
                    errors.append(
                        f"{sp}: 镜头时间轴存在空洞或重叠，start_ms ({start_ms}) != 上一段 end_ms ({prev_end})"
                    )
                prev_end = end_ms

            crop_rect = shot.get("crop_rect")
            if not (
                isinstance(crop_rect, list)
                and len(crop_rect) == 4
                and all(_is_int(v) for v in crop_rect)
            ):
                errors.append(f"{sp}.crop_rect: 必须为长度为 4 的整数数组 [x, y, w, h]")
            else:
                cx, cy, cw, ch = crop_rect
                if cx < 0 or cy < 0 or cw < 64 or ch < 64:
                    errors.append(f"{sp}.crop_rect: 坐标非负且宽高须 >= 64，当前为 {crop_rect}")
                if any(v % 2 != 0 for v in crop_rect):
                    errors.append(f"{sp}.crop_rect: 所有分量必须为偶数对齐，当前为 {crop_rect}")
                if src_w is not None and src_h is not None:
                    if cx + cw > src_w or cy + ch > src_h:
                        errors.append(
                            f"{sp}.crop_rect: 裁切框 {crop_rect} 越出源画面 [{src_w}, {src_h}]"
                        )

        if duration_ms is not None and prev_end is not None and abs(prev_end - duration_ms) > 50:
            errors.append(f"shots: 末段 end_ms ({prev_end}) 与 duration_ms ({duration_ms}) 偏差超过 50ms")


def _validate_review_decisions(payload: Mapping[str, Any], errors: list[str]) -> None:
    _require_str(payload, "manifest_sha256", errors)
    decisions = _require_list(payload, "decisions", errors)
    if decisions is not None:
        seen_clips: set[str] = set()
        for idx, item in enumerate(decisions):
            dp = f"decisions[{idx}]"
            if not isinstance(item, Mapping):
                errors.append(f"{dp}: 必须为对象 (dict)")
                continue
            clip_id = _require_str(item, "clip_id", errors, prefix=dp)
            if clip_id is not None:
                if clip_id in seen_clips:
                    errors.append(f"{dp}.clip_id: 重复的切片 ID {clip_id!r}")
                seen_clips.add(clip_id)
            _require_enum(item, "human_review", _HUMAN_REVIEW_STATUSES, errors, prefix=dp)
            checklist = item.get("checklist")
            if checklist is not None:
                if not isinstance(checklist, Mapping):
                    errors.append(f"{dp}.checklist: 必须为对象 (dict)")
                else:
                    for ck, cv in checklist.items():
                        if not isinstance(cv, bool):
                            errors.append(f"{dp}.checklist.{ck}: 必须为布尔值 (bool)")


_SCHEMA_VALIDATORS = {
    SCHEMA_HANDOFF: _validate_handoff,
    SCHEMA_BRAND_PROFILE: _validate_brand_profile,
    SCHEMA_OVERLAY_SPEC: _validate_overlay_spec,
    SCHEMA_BROLL_PLAN: _validate_broll_plan,
    SCHEMA_SFX_PLAN: _validate_sfx_plan,
    SCHEMA_POLISH_MANIFEST: _validate_polish_manifest,
    SCHEMA_CAMERA_PLAN: _validate_camera_plan,
    SCHEMA_REVIEW_DECISIONS: _validate_review_decisions,
}


def validate_contract(payload: Any, expected_schema: str) -> list[str]:
    """纯 stdlib 强校验契约载荷，返回结构化错误列表（空列表表示通过）。

    读取端自动向后兼容历史连字符别名（如 `talkcut-handoff/v1`、`broll-plan/v1`）
    以及旧版 `"schema"` 字段键名。
    """

    canonical_expected = normalize_schema_version(expected_schema)
    if canonical_expected not in _SCHEMA_VALIDATORS:
        return [f"expected_schema: 未知契约类型 {expected_schema!r}"]

    if not isinstance(payload, Mapping):
        return ["$: 契约根对象必须为 JSON 对象 (dict)"]

    errors: list[str] = []
    raw_version = payload.get("schema_version")
    if raw_version is None and "schema" in payload:
        # 向后兼容旧版 broll_plan 使用 "schema" 键
        raw_version = payload.get("schema")

    normalized_version = normalize_schema_version(raw_version, expected_schema=canonical_expected)
    if normalized_version != canonical_expected:
        errors.append(
            f"schema_version: 期望 {canonical_expected!r}，实际为 {raw_version!r}"
        )

    _SCHEMA_VALIDATORS[canonical_expected](payload, errors)
    return errors


__all__ = [
    "ALL_SCHEMAS",
    "SCHEMA_ALIASES",
    "SCHEMA_BRAND_PROFILE",
    "SCHEMA_BROLL_PLAN",
    "SCHEMA_CAMERA_PLAN",
    "SCHEMA_HANDOFF",
    "SCHEMA_OVERLAY_SPEC",
    "SCHEMA_POLISH_MANIFEST",
    "SCHEMA_REVIEW_DECISIONS",
    "SCHEMA_SFX_PLAN",
    "VOLATILE_FIELDS",
    "atomic_write_json",
    "canonical_json_bytes",
    "canonical_sha256",
    "compute_stage_fingerprint",
    "file_sha256",
    "normalize_schema_version",
    "read_json",
    "validate_contract",
]
