from __future__ import annotations

import copy
import hashlib
import json
import math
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

# 多机位物理导播扩展契约（保持 ALL_SCHEMAS 为既有 8 份核心契约，向后兼容）
SCHEMA_MULTICAM_SYNC = "talkcut.multicam_sync/v1"
SCHEMA_MULTICAM_PLAN = "talkcut.multicam_plan/v1"

# v3 风格解耦与音频收口扩展契约（保持 ALL_SCHEMAS 与 MULTICAM_SCHEMAS 向后兼容）
SCHEMA_STYLE_PACK = "talkcut.style_pack/v1"
SCHEMA_ANALYSIS_REPORT = "talkcut.analysis_report/v1"
SCHEMA_SFX_PLAN_V2 = "talkcut.sfx_plan/v2"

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

MULTICAM_SCHEMAS: frozenset[str] = frozenset(
    {
        SCHEMA_MULTICAM_SYNC,
        SCHEMA_MULTICAM_PLAN,
    }
)

V3_SCHEMAS: frozenset[str] = frozenset(
    {
        SCHEMA_STYLE_PACK,
        SCHEMA_ANALYSIS_REPORT,
        SCHEMA_SFX_PLAN_V2,
    }
)

EXTENDED_SCHEMAS: frozenset[str] = ALL_SCHEMAS | MULTICAM_SCHEMAS | V3_SCHEMAS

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
    "talkcut-multicam-sync/v1": SCHEMA_MULTICAM_SYNC,
    "talkcut-multicam_sync/v1": SCHEMA_MULTICAM_SYNC,
    "multicam-sync/v1": SCHEMA_MULTICAM_SYNC,
    "talkcut-multicam-plan/v1": SCHEMA_MULTICAM_PLAN,
    "talkcut-multicam_plan/v1": SCHEMA_MULTICAM_PLAN,
    "multicam-plan/v1": SCHEMA_MULTICAM_PLAN,
    "style_pack/v1": SCHEMA_STYLE_PACK,
    "style-pack/v1": SCHEMA_STYLE_PACK,
    "talkcut-style-pack/v1": SCHEMA_STYLE_PACK,
    "talkcut-style_pack/v1": SCHEMA_STYLE_PACK,
    "style_preset/v1": SCHEMA_STYLE_PACK,
    "style-preset/v1": SCHEMA_STYLE_PACK,
    "analysis_report/v1": SCHEMA_ANALYSIS_REPORT,
    "analysis-report/v1": SCHEMA_ANALYSIS_REPORT,
    "talkcut-analysis-report/v1": SCHEMA_ANALYSIS_REPORT,
    "talkcut-analysis_report/v1": SCHEMA_ANALYSIS_REPORT,
    "sfx_plan/v2": SCHEMA_SFX_PLAN_V2,
    "sfx-plan/v2": SCHEMA_SFX_PLAN_V2,
    "talkcut-sfx-plan/v2": SCHEMA_SFX_PLAN_V2,
    "talkcut-sfx_plan/v2": SCHEMA_SFX_PLAN_V2,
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
        "frostedTitleCard",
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
_MULTICAM_TOPOLOGIES = frozenset({"iso_mics", "mixed_audio", "camera_only"})
_MULTICAM_ANGLE_ROLES = frozenset({"host", "guest", "wide", "aux", "speaker_close", "alternate", "detail"})
_MULTICAM_SYNC_MODES = frozenset({"locked", "borrowed_silent_reaction"})
_MULTICAM_CUT_TYPES = frozenset(
    {
        "establish",
        "speaker",
        "crosstalk_wide",
        "breather_wide",
        "breather_reaction",
        "jumpcut_wide",
        "jumpcut_reaction",
        "closing_wide",
        "manual_override",
        "fallback",
    }
)
_MULTICAM_REDACTION_STATUSES = frozenset({"pending", "confirmed", "dismissed"})
_MULTICAM_REDACTION_ACTIONS = frozenset({"review", "mute", "bleep", "mask", "omit"})
_MULTICAM_PACKAGE_MODES = frozenset({"trusted-edit", "sanitized"})
_MULTICAM_MARKER_COLORS = frozenset({"BLUE", "YELLOW", "RED", "PURPLE"})

# v3 风格包与音频 v2 枚举及防火墙常量
_STYLE_PACK_ID_RE = re.compile(r"^[a-z0-9]+(?:[-_][a-z0-9]+)*$")
_STYLE_PACK_SECTIONS = frozenset({"visual", "camera", "audio", "pacing", "broll"})
_STYLE_OVERRIDE_SECTIONS = frozenset({"opening", "body"})
_STYLE_TITLE_APPEAR_SECTIONS = frozenset({"opening", "body", "never"})
_SFX_GAIN_MODES = frozenset({"static", "sidechain", "macro_swell"})
_STYLE_BGM_MODES = frozenset({"single", "segmented", "none"})
_STYLE_WHOOSH_SCOPES = frozenset({"all", "opening_only", "opening_and_chapter", "none"})
_STYLE_PAUSE_RETENTIONS = frozenset({"tight", "balanced", "reflective"})
_STYLE_BROLL_DENSITIES = frozenset({"none", "sparse", "balanced", "dense"})
_STYLE_BROLL_PLACEMENTS = frozenset({"letterbox_blur", "cover", "overlay", "split"})

_STYLE_FORBIDDEN_INHERITANCE_KEYS = frozenset(
    {
        "extends",
        "inherits",
        "inherit_from",
        "extends_from",
        "parent_pack",
        "base_pack",
    }
)
_STYLE_FORBIDDEN_APPROVAL_KEYS = frozenset(
    {
        "approved_bgm",
        "confirmed_sha256",
        "copy_confirmed",
        "bgm_confirm_sha256",
        "copy_confirmation",
        "human_review",
        "approved_at",
        "confirmed_at",
        "reviewed_at",
        "approved_by",
        "locked_by_human",
    }
)
_STYLE_SECRET_KEY_TOKENS = frozenset(
    {
        "apikey",
        "secret",
        "secrets",
        "token",
        "tokens",
        "password",
        "passwords",
        "passwd",
        "pwd",
        "cookie",
        "cookies",
        "authorization",
        "credential",
        "credentials",
        "bearer",
    }
)
_STYLE_SECRET_KEY_COMPOUND_RE = re.compile(
    r"(?:api|access|secret|private|client|session|refresh|auth)[_-]?key"
    r"|(?:access|refresh|auth|session|bearer|api)[_-]?token"
    r"|password|passwd|secret|cookie|credential|authorization",
    re.IGNORECASE,
)
_CAMEL_SPLIT_RE = re.compile(r"([a-z0-9])([A-Z])")
_STYLE_SECRET_VALUE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("sk_prefix", re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_\-]{4,}")),
    ("github_oauth", re.compile(r"(?<![A-Za-z0-9])gh[opusr]_[A-Za-z0-9_]{4,}")),
    ("aws_access_key", re.compile(r"(?<![A-Za-z0-9])AKIA[0-9A-Z]{6,}")),
    ("bearer_header", re.compile(r"\bBearer\s+\S+", re.IGNORECASE)),
    ("nvidia_api_key", re.compile(r"(?<![A-Za-z0-9])nvapi-[A-Za-z0-9_\-]{6,}")),
    ("google_api_key", re.compile(r"(?<![A-Za-z0-9])AIza[0-9A-Za-z_\-]{10,}")),
    ("ak_prefix", re.compile(r"(?<![A-Za-z0-9])ak-[A-Za-z0-9_\-]{6,}")),
    ("jwt_token", re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{4,}\b")),
    ("private_key_pem", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
)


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
        if cleaned in EXTENDED_SCHEMAS:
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
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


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


def _validate_multicam_sync(payload: Mapping[str, Any], errors: list[str]) -> None:
    _require_str(payload, "project_id", errors)
    _require_enum(payload, "topology", _MULTICAM_TOPOLOGIES, errors)

    clock = _require_dict(payload, "master_clock", errors)
    if clock is not None:
        _require_str(clock, "reference_audio_path", errors, prefix="master_clock")
        _require_int_range(clock, "sample_rate", errors, prefix="master_clock", min_value=8000)
        _require_int_range(clock, "fps_num", errors, prefix="master_clock", min_value=1)
        _require_int_range(clock, "fps_den", errors, prefix="master_clock", min_value=1)
        _require_int_range(clock, "session_duration_ms", errors, prefix="master_clock", min_value=1)

    angles = _require_list(payload, "angles", errors, non_empty=True)
    seen_cams: set[str] = set()
    if angles is not None:
        for idx, angle in enumerate(angles):
            ap = f"angles[{idx}]"
            if not isinstance(angle, Mapping):
                errors.append(f"{ap}: 必须为对象 (dict)")
                continue
            cam_id = _require_str(angle, "camera_id", errors, prefix=ap)
            if cam_id is not None:
                if cam_id in seen_cams:
                    errors.append(f"{ap}.camera_id: 重复的机位 ID {cam_id!r}")
                seen_cams.add(cam_id)
            _require_enum(angle, "role", _MULTICAM_ANGLE_ROLES, errors, prefix=ap)
            clips = _require_list(angle, "clips", errors, prefix=ap, non_empty=True)
            prev_session_end: int | None = None
            if clips is not None:
                for cidx, clip in enumerate(clips):
                    cp = f"{ap}.clips[{cidx}]"
                    if not isinstance(clip, Mapping):
                        errors.append(f"{cp}: 必须为对象 (dict)")
                        continue
                    _require_str(clip, "clip_id", errors, prefix=cp)
                    _require_str(clip, "path", errors, prefix=cp)
                    _require_int_range(clip, "source_duration_ms", errors, prefix=cp, min_value=1)
                    _require_int_range(clip, "offset_us", errors, prefix=cp)
                    s_start = _require_int_range(clip, "session_start_ms", errors, prefix=cp)
                    s_end = _require_int_range(clip, "session_end_ms", errors, prefix=cp)
                    if s_start is not None and s_end is not None:
                        if s_end <= s_start:
                            errors.append(f"{cp}: session_end_ms ({s_end}) 必须大于 session_start_ms ({s_start})")
                        if prev_session_end is not None and s_start < prev_session_end - 200:
                            errors.append(f"{cp}: 同机位分卷时间倒退 ({s_start} < {prev_session_end})")
                        prev_session_end = s_end
                    _require_bool(clip, "reliable", errors, prefix=cp)
                    anchors = clip.get("anchors")
                    if anchors is not None:
                        if not isinstance(anchors, list):
                            errors.append(f"{cp}.anchors: 必须为数组")
                        else:
                            for aidx, anc in enumerate(anchors):
                                anp = f"{cp}.anchors[{aidx}]"
                                if not isinstance(anc, Mapping):
                                    errors.append(f"{anp}: 必须为对象 (dict)")
                                    continue
                                _require_int_range(anc, "session_ms", errors, prefix=anp)
                                _require_int_range(anc, "source_ms", errors, prefix=anp, min_value=0)
                                _require_int_range(anc, "offset_us", errors, prefix=anp)
                                _require_bool(anc, "reliable", errors, prefix=anp)

    audio_routing = _require_dict(payload, "audio_routing", errors)
    if audio_routing is not None:
        _require_str(audio_routing, "camera_audio_policy", errors, prefix="audio_routing")
        tracks = _require_list(audio_routing, "program_tracks", errors, prefix="audio_routing", non_empty=True)
        if tracks is not None:
            for tidx, tr in enumerate(tracks):
                tp = f"audio_routing.program_tracks[{tidx}]"
                if not isinstance(tr, Mapping):
                    errors.append(f"{tp}: 必须为对象 (dict)")
                    continue
                _require_str(tr, "track_id", errors, prefix=tp)
                _require_str(tr, "path", errors, prefix=tp)
                _require_int_range(tr, "offset_us", errors, prefix=tp)


def _validate_multicam_plan(payload: Mapping[str, Any], errors: list[str]) -> None:
    _require_str(payload, "project_id", errors)
    _require_str(payload, "cut_name", errors)
    _require_str(payload, "sync_manifest_sha256", errors)
    _require_int_range(payload, "fps_num", errors, min_value=1)
    _require_int_range(payload, "fps_den", errors, min_value=1)
    duration_ms = _require_int_range(payload, "output_duration_ms", errors, min_value=1)

    target_size = payload.get("target_size")
    if not (
        isinstance(target_size, list)
        and len(target_size) == 2
        and all(_is_int(v) and v >= 64 and v % 2 == 0 for v in target_size)
    ):
        errors.append("target_size: 必须为长度为 2 的正偶数数组 [w, h]")

    pkg_mode = payload.get("package_mode")
    if pkg_mode is not None:
        _require_enum(payload, "package_mode", _MULTICAM_PACKAGE_MODES, errors)

    redactions = payload.get("redaction_zones")
    if redactions is not None:
        if not isinstance(redactions, list):
            errors.append("redaction_zones: 必须为数组")
        else:
            for ridx, rz in enumerate(redactions):
                rp = f"redaction_zones[{ridx}]"
                if not isinstance(rz, Mapping):
                    errors.append(f"{rp}: 必须为对象 (dict)")
                    continue
                _require_str(rz, "zone_id", errors, prefix=rp)
                rs = _require_int_range(rz, "session_start_ms", errors, prefix=rp, min_value=0)
                re_ = _require_int_range(rz, "session_end_ms", errors, prefix=rp, min_value=0)
                if rs is not None and re_ is not None and re_ <= rs:
                    errors.append(f"{rp}: session_end_ms ({re_}) 必须大于 session_start_ms ({rs})")
                rz_status = _require_enum(rz, "status", _MULTICAM_REDACTION_STATUSES, errors, prefix=rp)
                rz_action = _require_enum(rz, "action", _MULTICAM_REDACTION_ACTIONS, errors, prefix=rp)
                if rz_status == "confirmed" and rz_action == "review":
                    errors.append(f"{rp}: confirmed 红区必须指定可执行动作 (mute|bleep|mask|omit)，不能保持 review")
                _require_bool(rz, "forbid_reaction_reuse", errors, prefix=rp)

    shots = _require_list(payload, "shots", errors, non_empty=True)
    if shots is not None:
        prev_end: int | None = None
        for idx, shot in enumerate(shots):
            sp = f"shots[{idx}]"
            if not isinstance(shot, Mapping):
                errors.append(f"{sp}: 必须为对象 (dict)")
                continue
            _require_str(shot, "shot_id", errors, prefix=sp)
            shot_cam_id = _require_str(shot, "camera_id", errors, prefix=sp)
            o_start = _require_int_range(shot, "output_start_ms", errors, prefix=sp, min_value=0)
            o_end = _require_int_range(shot, "output_end_ms", errors, prefix=sp, min_value=0)
            _require_enum(shot, "sync_mode", _MULTICAM_SYNC_MODES, errors, prefix=sp)
            _require_enum(shot, "cut_type", _MULTICAM_CUT_TYPES, errors, prefix=sp)
            _require_bool(shot, "locked_by_human", errors, prefix=sp)

            if o_start is not None and o_end is not None:
                if o_end <= o_start:
                    errors.append(f"{sp}: output_end_ms ({o_end}) 必须大于 output_start_ms ({o_start})")
                if idx == 0 and o_start != 0:
                    errors.append(f"{sp}: 首段镜头必须从 0ms 开始，当前为 {o_start}ms")
                if prev_end is not None and o_start != prev_end:
                    errors.append(f"{sp}: 镜头时间轴存在空洞或重叠，output_start_ms ({o_start}) != 上一段 ({prev_end})")
                prev_end = o_end

            pieces = _require_list(shot, "pieces", errors, prefix=sp, non_empty=True)
            if pieces is not None:
                prev_p_end: int | None = None
                for pidx, piece in enumerate(pieces):
                    pp = f"{sp}.pieces[{pidx}]"
                    if not isinstance(piece, Mapping):
                        errors.append(f"{pp}: 必须为对象 (dict)")
                        continue
                    _require_str(piece, "clip_id", errors, prefix=pp)
                    _require_str(piece, "media_path", errors, prefix=pp)
                    if "camera_id" in piece and piece.get("camera_id") is not None:
                        piece_cam_id = _require_str(piece, "camera_id", errors, prefix=pp)
                        if piece_cam_id is not None and shot_cam_id is not None and piece_cam_id != shot_cam_id:
                            errors.append(
                                f"{pp}: piece.camera_id 与所属 shot.camera_id 不一致 ({piece_cam_id!r} != {shot_cam_id!r})"
                            )
                    po_s = _require_int_range(piece, "output_start_ms", errors, prefix=pp, min_value=0)
                    po_e = _require_int_range(piece, "output_end_ms", errors, prefix=pp, min_value=0)
                    ps_s = _require_int_range(piece, "source_start_ms", errors, prefix=pp, min_value=0)
                    ps_e = _require_int_range(piece, "source_end_ms", errors, prefix=pp, min_value=0)
                    _require_int_range(piece, "session_start_ms", errors, prefix=pp, min_value=0)
                    _require_int_range(piece, "session_end_ms", errors, prefix=pp, min_value=0)
                    if po_s is not None and po_e is not None:
                        if po_e <= po_s:
                            errors.append(f"{pp}: output_end_ms 必须大于 output_start_ms")
                        if pidx == 0 and o_start is not None and po_s != o_start:
                            errors.append(f"{pp}: 首执行单元起点 ({po_s}) 必须等于镜头起点 ({o_start})")
                        if prev_p_end is not None and po_s != prev_p_end:
                            errors.append(f"{pp}: 执行单元间存在空洞或重叠 ({po_s} != {prev_p_end})")
                        prev_p_end = po_e
                    if ps_s is not None and ps_e is not None and ps_e <= ps_s:
                        errors.append(f"{pp}: source_end_ms ({ps_e}) 必须大于 source_start_ms ({ps_s})")
                if o_end is not None and prev_p_end is not None and prev_p_end != o_end:
                    errors.append(f"{sp}.pieces: 末执行单元终点 ({prev_p_end}) 必须等于镜头终点 ({o_end})")

        if duration_ms is not None and prev_end is not None and abs(prev_end - duration_ms) > 50:
            errors.append(f"shots: 末段 output_end_ms ({prev_end}) 与 output_duration_ms ({duration_ms}) 偏差超过 50ms")

    markers = payload.get("markers")
    if markers is not None:
        if not isinstance(markers, list):
            errors.append("markers: 必须为数组")
        else:
            for midx, mk in enumerate(markers):
                mp = f"markers[{midx}]"
                if not isinstance(mk, Mapping):
                    errors.append(f"{mp}: 必须为对象 (dict)")
                    continue
                _require_str(mk, "name", errors, prefix=mp)
                _require_int_range(mk, "output_start_ms", errors, prefix=mp, min_value=0)
                _require_int_range(mk, "duration_ms", errors, prefix=mp, min_value=0)
                _require_enum(mk, "color", _MULTICAM_MARKER_COLORS, errors, prefix=mp)


def _tokenize_key_name(key: str) -> list[str]:
    """将下划线/连字符/驼峰键名拆分为小写词元，用于精确匹配敏感键名。"""

    snake = _CAMEL_SPLIT_RE.sub(r"\1_\2", key).lower()
    return [tok for tok in re.split(r"[^a-z0-9]+", snake) if tok]


def _scan_style_pack_forbidden(
    node: Any,
    errors: list[str],
    *,
    path: str = "",
) -> None:
    """递归扫描风格包载荷，拦截继承链键、审批态键与疑似密钥键/值。"""

    if isinstance(node, Mapping):
        for raw_key, value in node.items():
            key = str(raw_key)
            key_lower = key.lower()
            child_path = f"{path}.{key}" if path else key

            if key_lower in _STYLE_FORBIDDEN_INHERITANCE_KEYS:
                errors.append(f"{child_path}: 风格包严禁继承链键 {key!r}（仅允许平级配置 + 单层 opening/body 覆盖）")
            if key_lower in _STYLE_FORBIDDEN_APPROVAL_KEYS:
                errors.append(f"{child_path}: 风格包严禁包含审批态字段 {key!r}")

            tokens = _tokenize_key_name(key)
            if any(tok in _STYLE_SECRET_KEY_TOKENS for tok in tokens) or _STYLE_SECRET_KEY_COMPOUND_RE.search(key):
                errors.append(f"{child_path}: 键名疑似包含凭据/密钥词元，严禁写入风格包")

            _scan_style_pack_forbidden(value, errors, path=child_path)
    elif isinstance(node, list):
        for idx, item in enumerate(node):
            _scan_style_pack_forbidden(item, errors, path=f"{path}[{idx}]")
    elif isinstance(node, str):
        for rule_name, pattern in _STYLE_SECRET_VALUE_PATTERNS:
            if pattern.search(node):
                loc = path or "$"
                errors.append(f"{loc}: 字符串值命中密钥特征 ({rule_name})，严禁写入风格包")
                break


def _validate_style_pack_section_enums(
    section_name: str,
    section: Mapping[str, Any],
    errors: list[str],
    *,
    prefix: str,
) -> None:
    """校验风格包各配置段内的受控枚举字段。"""

    if section_name == "visual":
        if "title_appear_section" in section:
            _require_enum(section, "title_appear_section", _STYLE_TITLE_APPEAR_SECTIONS, errors, prefix=prefix)
    elif section_name == "audio":
        if "gain_mode" in section:
            _require_enum(section, "gain_mode", _SFX_GAIN_MODES, errors, prefix=prefix)
        if "bgm_mode" in section:
            _require_enum(section, "bgm_mode", _STYLE_BGM_MODES, errors, prefix=prefix)
        if "transition_whoosh_scope" in section:
            _require_enum(section, "transition_whoosh_scope", _STYLE_WHOOSH_SCOPES, errors, prefix=prefix)
    elif section_name == "pacing":
        if "pause_retention" in section:
            _require_enum(section, "pause_retention", _STYLE_PAUSE_RETENTIONS, errors, prefix=prefix)
    elif section_name == "broll":
        if "density" in section:
            _require_enum(section, "density", _STYLE_BROLL_DENSITIES, errors, prefix=prefix)
        if "placement" in section:
            _require_enum(section, "placement", _STYLE_BROLL_PLACEMENTS, errors, prefix=prefix)


def _validate_style_pack(payload: Mapping[str, Any], errors: list[str]) -> None:
    pack_id = _require_str(payload, "pack_id", errors)
    if pack_id is not None and not _STYLE_PACK_ID_RE.match(pack_id):
        errors.append(f"pack_id: {pack_id!r} 必须为小写 slug（仅含小写字母、数字、连字符或下划线）")
    _require_str(payload, "name", errors)
    _require_str(payload, "version", errors)

    scenes = _require_list(payload, "compatible_scenes", errors, non_empty=True)
    if scenes is not None:
        for idx, sc in enumerate(scenes):
            if not _is_non_empty_str(sc):
                errors.append(f"compatible_scenes[{idx}]: 必须为非空字符串")

    defaults = _require_dict(payload, "defaults", errors)
    if defaults is not None:
        valid_sections = 0
        for sec_name in sorted(_STYLE_PACK_SECTIONS):
            if sec_name not in defaults:
                continue
            sec_val = defaults[sec_name]
            if not isinstance(sec_val, Mapping):
                errors.append(f"defaults.{sec_name}: 必须为对象 (dict)")
                continue
            valid_sections += 1
            _validate_style_pack_section_enums(sec_name, sec_val, errors, prefix=f"defaults.{sec_name}")
        if valid_sections == 0:
            opts = ", ".join(sorted(_STYLE_PACK_SECTIONS))
            errors.append(f"defaults: 至少包含一个有效配置段 [{opts}]")

    section_overrides = payload.get("section_overrides")
    if section_overrides is not None:
        if not isinstance(section_overrides, Mapping):
            errors.append("section_overrides: 必须为对象 (dict)")
        else:
            for ov_key, ov_val in section_overrides.items():
                ov_name = str(ov_key)
                ov_prefix = f"section_overrides.{ov_name}"
                if ov_name not in _STYLE_OVERRIDE_SECTIONS:
                    opts = ", ".join(sorted(_STYLE_OVERRIDE_SECTIONS))
                    errors.append(f"{ov_prefix}: 顶层键非法，仅允许 [{opts}]")
                    continue
                if not isinstance(ov_val, Mapping):
                    errors.append(f"{ov_prefix}: 必须为对象 (dict)")
                    continue
                # 支持嵌套段（visual/camera/audio/pacing/broll）与段内平级枚举字段
                for sec_name in sorted(_STYLE_PACK_SECTIONS):
                    if sec_name in ov_val:
                        sub_val = ov_val[sec_name]
                        if not isinstance(sub_val, Mapping):
                            errors.append(f"{ov_prefix}.{sec_name}: 必须为对象 (dict)")
                        else:
                            _validate_style_pack_section_enums(
                                sec_name, sub_val, errors, prefix=f"{ov_prefix}.{sec_name}"
                            )
                for sec_name in ("visual", "audio", "pacing", "broll"):
                    _validate_style_pack_section_enums(sec_name, ov_val, errors, prefix=ov_prefix)

    # 全树防火墙扫描：禁止 extends 继承链、审批态字段与疑似密钥
    _scan_style_pack_forbidden(payload, errors)


def _validate_analysis_report(payload: Mapping[str, Any], errors: list[str]) -> None:
    source_info = _require_dict(payload, "source_info", errors)
    if source_info is not None and len(source_info) == 0:
        errors.append("source_info: 对象不能为空")
    for list_key in ("observations", "interpretations", "transfer_rules"):
        items = _require_list(payload, list_key, errors)
        if items is not None:
            for idx, item in enumerate(items):
                if not isinstance(item, Mapping):
                    errors.append(f"{list_key}[{idx}]: 必须为对象 (dict)")
    coverage = _require_dict(payload, "coverage", errors)
    if coverage is not None and len(coverage) == 0:
        errors.append("coverage: 对象不能为空")


def _validate_sfx_plan_v2(payload: Mapping[str, Any], errors: list[str]) -> None:
    _require_enum(payload, "gain_mode", _SFX_GAIN_MODES, errors)

    bgm_segments = _require_list(payload, "bgm_segments", errors)
    if bgm_segments is not None:
        for idx, seg in enumerate(bgm_segments):
            sp = f"bgm_segments[{idx}]"
            if not isinstance(seg, Mapping):
                errors.append(f"{sp}: 必须为对象 (dict)")
                continue
            start_ms = _require_int_range(seg, "start_ms", errors, prefix=sp, min_value=0)
            end_ms_raw = seg.get("end_ms")
            if end_ms_raw is not None:
                end_ms = _require_int_range(seg, "end_ms", errors, prefix=sp, min_value=0)
                if start_ms is not None and end_ms is not None and end_ms <= start_ms:
                    errors.append(f"{sp}: end_ms ({end_ms}) 必须大于 start_ms ({start_ms})")
            track_path = seg.get("track_path")
            if not isinstance(track_path, str) or not track_path.strip():
                errors.append(f"{sp}.track_path: 必须为非空字符串 (str)")
            _require_int_range(seg, "fade_in_ms", errors, prefix=sp, min_value=0)
            _require_int_range(seg, "fade_out_ms", errors, prefix=sp, min_value=0)
            if "offset_ms" in seg:
                _require_int_range(seg, "offset_ms", errors, prefix=sp, min_value=0)
            if "loop" in seg:
                _require_bool(seg, "loop", errors, prefix=sp)
            for vol_key in ("volume_db", "base_volume_db", "gain_db"):
                if vol_key in seg:
                    _require_num_range(seg, vol_key, errors, prefix=sp, min_value=-60.0, max_value=12.0)
            if "target_lufs" in seg:
                _require_num_range(seg, "target_lufs", errors, prefix=sp, min_value=-48.0, max_value=0.0)

    dry_windows = _require_list(payload, "dry_windows", errors)
    if dry_windows is not None:
        for idx, win in enumerate(dry_windows):
            wp = f"dry_windows[{idx}]"
            if not isinstance(win, Mapping):
                errors.append(f"{wp}: 必须为对象 (dict)")
                continue
            start_ms = _require_int_range(win, "start_ms", errors, prefix=wp, min_value=0)
            end_ms = _require_int_range(win, "end_ms", errors, prefix=wp, min_value=0)
            if start_ms is not None and end_ms is not None and end_ms <= start_ms:
                errors.append(f"{wp}: end_ms ({end_ms}) 必须大于 start_ms ({start_ms})")
            _require_int_range(win, "fade_ms", errors, prefix=wp, min_value=0)

    events = _require_list(payload, "events", errors)
    if events is not None:
        seen_ids: set[str] = set()
        for idx, ev in enumerate(events):
            ep = f"events[{idx}]"
            if not isinstance(ev, Mapping):
                errors.append(f"{ep}: 必须为对象 (dict)")
                continue
            if "sfx_id" in ev:
                sid = _require_str(ev, "sfx_id", errors, prefix=ep)
                if sid is not None:
                    if sid in seen_ids:
                        errors.append(f"{ep}.sfx_id: 重复的音效 ID {sid!r}")
                    seen_ids.add(sid)
            if "play_at_ms" in ev:
                _require_int_range(ev, "play_at_ms", errors, prefix=ep, min_value=0)

    # 显式传入 null / NaN / Inf 一律拦截，避免下沉至 mixer 触发 float(None) 或滤镜异常
    if "target_lufs" in payload:
        _require_num_range(payload, "target_lufs", errors, min_value=-24.0, max_value=-9.0)
    if "true_peak_dbtp" in payload:
        _require_num_range(payload, "true_peak_dbtp", errors, min_value=-36.0, max_value=-0.5)
    if "outro_fade_sec" in payload:
        _require_num_range(payload, "outro_fade_sec", errors, min_value=0.0, max_value=30.0)

    if "sidechain_ducking" in payload:
        sc = payload["sidechain_ducking"]
        if not isinstance(sc, Mapping):
            errors.append("sidechain_ducking: 必须为对象 (dict)")
        else:
            if "enabled" in sc:
                _require_bool(sc, "enabled", errors, prefix="sidechain_ducking")
            for k, lo, hi in (
                ("threshold_db", -60.0, 0.0),
                ("ratio", 1.0, 20.0),
                ("attack_ms", 1.0, 5000.0),
                ("release_ms", 1.0, 10000.0),
                ("duck_db", -48.0, 0.0),
            ):
                if k in sc:
                    _require_num_range(sc, k, errors, prefix="sidechain_ducking", min_value=lo, max_value=hi)


def upgrade_sfx_plan_v1_to_v2(payload: dict[str, Any]) -> dict[str, Any]:
    """将 `talkcut.sfx_plan/v1` 无损上转为 `talkcut.sfx_plan/v2`（纯函数、不修改入参、对 v2 幂等）。

    注：仅接受已识别的 v1 / v2（或缺失 schema 的旧版 v1 字典），拒绝未知 schema 版本。
    旧版超出 v2 门禁的 target_lufs / true_peak_dbtp 会在迁移时按 v2 门禁区间收敛。
    """

    if not isinstance(payload, Mapping):
        raise TypeError("payload 必须为映射对象 (dict/Mapping)")

    data: dict[str, Any] = copy.deepcopy(dict(payload))
    raw_schema = data.get("schema_version") if data.get("schema_version") is not None else data.get("schema")
    normalized = normalize_schema_version(raw_schema)

    if raw_schema is not None and normalized not in {SCHEMA_SFX_PLAN, SCHEMA_SFX_PLAN_V2}:
        raise ValueError(f"不支持的 sfx_plan 契约版本 {raw_schema!r}，仅支持 v1 或 v2 迁移")

    if normalized == SCHEMA_SFX_PLAN_V2:
        data["schema"] = SCHEMA_SFX_PLAN_V2
        data["schema_version"] = SCHEMA_SFX_PLAN_V2
        data.setdefault("gain_mode", "static")
        data.setdefault("bgm_segments", [])
        data.setdefault("dry_windows", [])
        data.setdefault("events", [])
        data.setdefault("target_lufs", -16.0)
        data.setdefault("true_peak_dbtp", -1.0)
        data.setdefault("outro_fade_sec", 1.2)
        errs = validate_contract(data, SCHEMA_SFX_PLAN_V2)
        if errs:
            raise ValueError("sfx_plan/v2 规范化失败: " + "; ".join(errs))
        return data

    bgm = data.get("bgm") if isinstance(data.get("bgm"), Mapping) else {}
    master_limits = data.get("master_limits") if isinstance(data.get("master_limits"), Mapping) else {}

    # 1. sidechain 布尔映射为 gain_mode（True -> "sidechain", False -> "static"）
    raw_gain_mode = data.get("gain_mode")
    if isinstance(raw_gain_mode, str) and raw_gain_mode in _SFX_GAIN_MODES:
        gain_mode = raw_gain_mode
    else:
        sidechain_flag: bool | None = None
        if isinstance(bgm.get("sidechain"), bool):
            sidechain_flag = bgm["sidechain"]
        elif isinstance(data.get("sidechain"), bool):
            sidechain_flag = data["sidechain"]
        elif isinstance(bgm.get("sidechain_ducking"), Mapping) and isinstance(
            bgm["sidechain_ducking"].get("enabled"), bool
        ):
            sidechain_flag = bgm["sidechain_ducking"]["enabled"]

        if sidechain_flag is not None:
            gain_mode = "sidechain" if sidechain_flag else "static"
        else:
            gain_mode = "sidechain" if bgm.get("enabled") is True else "static"

    # 2. 单曲 bgm 转为 1 条 bgm_segments（保留原有音量与播放属性）
    bgm_segments: list[dict[str, Any]]
    if isinstance(data.get("bgm_segments"), list) and len(data["bgm_segments"]) > 0:
        bgm_segments = data["bgm_segments"]
    else:
        bgm_enabled = bgm.get("enabled", True)
        track_path = bgm.get("track_path")
        if bgm_enabled is not False and isinstance(track_path, str) and track_path.strip():
            start_ms = max(0, int(bgm.get("start_ms", 0))) if _is_int(bgm.get("start_ms", 0)) else 0
            raw_end = bgm.get("end_ms")
            end_ms = int(raw_end) if _is_int(raw_end) and raw_end > start_ms else None
            fade_in_ms = max(0, int(bgm.get("fade_in_ms", 800))) if _is_int(bgm.get("fade_in_ms", 800)) else 800
            fade_out_ms = max(0, int(bgm.get("fade_out_ms", 1600))) if _is_int(bgm.get("fade_out_ms", 1600)) else 1600
            segment: dict[str, Any] = {
                "segment_id": "bgm_01",
                "start_ms": start_ms,
                "end_ms": end_ms,
                "track_path": track_path,
                "fade_in_ms": fade_in_ms,
                "fade_out_ms": fade_out_ms,
            }
            for vol_key in ("base_volume_db", "volume_db", "gain_db", "target_lufs"):
                if vol_key in bgm and _is_number(bgm[vol_key]):
                    segment[vol_key] = float(bgm[vol_key])
            if "offset_ms" in bgm and _is_int(bgm["offset_ms"]):
                segment["offset_ms"] = int(bgm["offset_ms"])
            if "loop" in bgm and isinstance(bgm["loop"], bool):
                segment["loop"] = bgm["loop"]
            if "track_sha256" in bgm and bgm["track_sha256"] is not None:
                segment["track_sha256"] = bgm["track_sha256"]
            bgm_segments = [segment]
        else:
            bgm_segments = []

    # 3. 提取响度、真峰值与尾音淡出参数（确保符合 v2 范围）
    raw_lufs = data.get("target_lufs", master_limits.get("target_lufs", -16.0))
    target_lufs = float(raw_lufs) if _is_number(raw_lufs) else -16.0
    target_lufs = max(-24.0, min(-9.0, target_lufs))

    raw_tp = data.get("true_peak_dbtp", master_limits.get("max_true_peak_dbtp", -1.0))
    true_peak_dbtp = float(raw_tp) if _is_number(raw_tp) else -1.0
    if true_peak_dbtp > -0.5:
        true_peak_dbtp = -1.0

    raw_outro = data.get("outro_fade_sec", 1.2)
    outro_fade_sec = max(0.0, float(raw_outro)) if _is_number(raw_outro) else 1.2

    dry_windows = data.get("dry_windows") if isinstance(data.get("dry_windows"), list) else []
    events = data.get("events") if isinstance(data.get("events"), list) else []

    data["schema"] = SCHEMA_SFX_PLAN_V2
    data["schema_version"] = SCHEMA_SFX_PLAN_V2
    data["gain_mode"] = gain_mode
    data["bgm_segments"] = bgm_segments
    data["dry_windows"] = dry_windows
    data["events"] = events
    data["target_lufs"] = target_lufs
    data["true_peak_dbtp"] = true_peak_dbtp
    data["outro_fade_sec"] = outro_fade_sec

    errs = validate_contract(data, SCHEMA_SFX_PLAN_V2)
    if errs:
        raise ValueError("sfx_plan v1→v2 上转后契约校验失败: " + "; ".join(errs))
    return data


_SCHEMA_VALIDATORS = {
    SCHEMA_HANDOFF: _validate_handoff,
    SCHEMA_BRAND_PROFILE: _validate_brand_profile,
    SCHEMA_OVERLAY_SPEC: _validate_overlay_spec,
    SCHEMA_BROLL_PLAN: _validate_broll_plan,
    SCHEMA_SFX_PLAN: _validate_sfx_plan,
    SCHEMA_POLISH_MANIFEST: _validate_polish_manifest,
    SCHEMA_CAMERA_PLAN: _validate_camera_plan,
    SCHEMA_REVIEW_DECISIONS: _validate_review_decisions,
    SCHEMA_MULTICAM_SYNC: _validate_multicam_sync,
    SCHEMA_MULTICAM_PLAN: _validate_multicam_plan,
    SCHEMA_STYLE_PACK: _validate_style_pack,
    SCHEMA_ANALYSIS_REPORT: _validate_analysis_report,
    SCHEMA_SFX_PLAN_V2: _validate_sfx_plan_v2,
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
    "EXTENDED_SCHEMAS",
    "MULTICAM_SCHEMAS",
    "SCHEMA_ALIASES",
    "SCHEMA_ANALYSIS_REPORT",
    "SCHEMA_BRAND_PROFILE",
    "SCHEMA_BROLL_PLAN",
    "SCHEMA_CAMERA_PLAN",
    "SCHEMA_HANDOFF",
    "SCHEMA_MULTICAM_PLAN",
    "SCHEMA_MULTICAM_SYNC",
    "SCHEMA_OVERLAY_SPEC",
    "SCHEMA_POLISH_MANIFEST",
    "SCHEMA_REVIEW_DECISIONS",
    "SCHEMA_SFX_PLAN",
    "SCHEMA_SFX_PLAN_V2",
    "SCHEMA_STYLE_PACK",
    "V3_SCHEMAS",
    "VOLATILE_FIELDS",
    "atomic_write_json",
    "canonical_json_bytes",
    "canonical_sha256",
    "compute_stage_fingerprint",
    "file_sha256",
    "normalize_schema_version",
    "read_json",
    "upgrade_sfx_plan_v1_to_v2",
    "validate_contract",
]
