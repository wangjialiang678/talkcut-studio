from __future__ import annotations

import copy
import os
import re
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .contracts import (
    SCHEMA_BRAND_PROFILE,
    atomic_write_json,
    canonical_sha256,
    read_json,
    validate_contract,
)


DEFAULT_BRANDS_DIR = Path.home() / ".talkcut" / "brands"
DEFAULT_CONFIG_PATH = Path.home() / ".talkcut" / "config.json"


class SecretFirewallError(ValueError):
    """品牌配置命中双层密钥防火墙（键名或值疑似包含凭据/密钥）时抛出。"""


class ConfirmationRequiredError(ValueError):
    """持久化写回品牌配置缺少 confirm=True 显式确认时抛出。"""


# 第一层：键名敏感词（经下划线/连字符/驼峰分词后精确匹配，避免误杀 highlight_keywords / author）
_SENSITIVE_KEY_TOKENS: frozenset[str] = frozenset(
    {
        "key",
        "keys",
        "apikey",
        "token",
        "tokens",
        "secret",
        "secrets",
        "password",
        "passwords",
        "passwd",
        "pwd",
        "cookie",
        "cookies",
        "auth",
        "authorization",
        "credential",
        "credentials",
        "bearer",
    }
)

# 额外对无分隔符拼接的常见敏感键名做子串匹配
_SENSITIVE_KEY_COMPOUND_RE = re.compile(
    r"(?:api|access|secret|private|client|session|refresh|auth)key"
    r"|(?:access|refresh|auth|session|bearer|api)token"
    r"|password|passwd|secret|cookie|credential|authorization",
    re.IGNORECASE,
)

# 驼峰切分正则
_CAMEL_SPLIT_RE = re.compile(r"([a-z0-9])([A-Z])")

# 第二层：字符串值密钥特征正则（严禁回显匹配值本身）
_SECRET_VALUE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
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

# 切片哈希映射（对齐 01-contracts-and-platform.md §4.1 / §4.3）
_SLICE_GROUPS: dict[str, tuple[str, ...]] = {
    "visual": ("palette", "typography", "safe_zones", "subtitle_style", "watermark"),
    "visual_slice": ("palette", "typography", "safe_zones", "subtitle_style", "watermark"),
    "camera": ("camera",),
    "camera_slice": ("camera",),
    "audio": ("audio_defaults",),
    "audio_slice": ("audio_defaults",),
    "copy": ("copy_policy",),
    "copy_slice": ("copy_policy",),
    "engines": ("engines",),
    "identity": ("identity",),
    "palette": ("palette",),
    "typography": ("typography",),
    "safe_zones": ("safe_zones",),
    "subtitle_style": ("subtitle_style",),
    "watermark": ("watermark",),
    "audio_defaults": ("audio_defaults",),
    "copy_policy": ("copy_policy",),
    "cover": ("cover",),
    "cover_slice": ("cover",),
    "records": ("records",),
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def default_brand_profile(brand_id: str = "default") -> dict[str, Any]:
    """返回一份完整、零密钥、可直接通过 talkcut.brand_profile/v1 校验的内置默认配置。"""

    return {
        "schema_version": SCHEMA_BRAND_PROFILE,
        "brand_id": brand_id,
        "display_name": "默认品牌配置" if brand_id == "default" else brand_id,
        "revision": 1,
        "updated_at": _utc_now_iso(),
        "identity": {
            "channel_name": "",
            "host_name": "",
            "host_title": "",
            "tagline": "",
            "website": "",
            "default_speakers": [],
        },
        "palette": {
            "mode": "auto_from_frame",
            "primary": "#D4AF37",
            "accent": "#E5A84B",
            "text_primary": "#F2ECE3",
            "text_secondary": "#C4BBB0",
            "bg_dark": "#0E0D0C",
            "bg_gradient_top": "#0E0D0C",
            "bg_gradient_bottom": "#1C1A18",
            "subtitle_highlight": "#F5C542",
            "progress_bar_active": "#E5A84B",
            "progress_bar_track": "rgba(245,238,228,0.20)",
            "badge_bg": "#24221F",
            "danger_accent": "#E05A4F",
        },
        "typography": {
            "title_font": "PingFang SC",
            "body_font": "PingFang SC",
            "mono_font": "SF Mono",
            "font_fallback_chain": [
                "PingFang SC",
                "Hiragino Sans GB",
                "Source Han Sans SC",
                "Noto Sans SC",
                "sans-serif",
            ],
            "title_weight": 800,
            "subtitle_size_9x16": 54,
            "subtitle_size_16x9": 46,
            "stroke_width": 3,
            "stroke_color": "#000000",
            "shadow_depth": 2,
        },
        "safe_zones": {
            "9x16": {
                "width": 1080,
                "height": 1920,
                "top_px": 168,
                "bottom_px": 290,
                "left_px": 64,
                "right_px": 160,
                "subtitle_y_px": 1510,
                "progress_bar_y_px": 218,
                "title_y_px": 286,
            },
            "16x9": {
                "width": 1920,
                "height": 1080,
                "top_px": 32,
                "bottom_px": 92,
                "left_px": 96,
                "right_px": 96,
                "subtitle_y_px": 975,
                "progress_bar_y_px": 76,
                "title_y_px": 80,
            },
            "face_avoidance_margin_px": 24,
        },
        "subtitle_style": {
            "preset": "chaobai_gold",
            "max_lines": 2,
            "max_width_ratio": 0.84,
            "highlight_keywords": True,
            "progress_bar_enabled": True,
            "progress_bar_position": "top",
            "background_pill": False,
            "track_b_word_karaoke": False,
        },
        "watermark": {
            "enabled": False,
            "logo_path": None,
            "text": None,
            "corner": "tr",
            "opacity": 0.78,
            "scale_ratio": 0.08,
            "margin_px": 40,
        },
        "camera": {
            "default_aspect": "9x16",
            "framing_mode": "auto",
            "interview_auto_camera": False,
            "interview_default_tier": "light-director",
            "face_y_ratio": 0.32,
            "jump_cut_zoom": True,
            "jump_cut_scale": 1.14,
            "min_shot_ms": 2200,
            "breather_interval_ms": 20000,
            "breather_duration_ms": 2000,
        },
        "engines": {
            "asr_mode": "cloud",
            "local_asr_engine": "auto",
            "local_asr_model": "0.6b-8bit",
            "overlay_backend": "auto",
            "cover_cutout": "auto",
            "vlm_mode": "cloud",
        },
        "audio_defaults": {
            "target_lufs": -16.0,
            "target_true_peak_dbtp": -3.0,
            "default_speed": 1.0,
            "bgm_path": None,
            "bgm_volume_db": -20.0,
            "sfx_enabled": True,
            "sfx_master_gain_db": -6.0,
        },
        "copy_policy": {
            "brand_role": "",
            "target_audience": "",
            "tone": ["克制", "具体", "讲事实不煽情"],
            "forbidden_phrases": ["重磅来袭", "史诗级", "颠覆一切", "震惊", "官方出品", "精心打造"],
            "internal_jargon_blocklist": ["正文首图", "封面图", "渲染导出", "Prompt", "上一稿", "按你的要求"],
            "enforce_visibility_firewall": True,
            "enforce_cold_reader_check": True,
            "zero_copy_when_redundant": True,
        },
        "cover": {
            "default_template": "scene-dual-blue",
            "embed_first_frame": True,
            "palette": {
                "accent": "#4CE0FF",
                "text_primary": "#FFFFFF",
                "stroke": "#040912",
                "bg_dark": "#070F1D",
            },
            "default_scene_prefix": "",
        },
        "records": {},
    }


DEFAULT_BRAND_PROFILE: dict[str, Any] = default_brand_profile("default")


# ============ 双层密钥防火墙 ============


def _tokenize_key_name(key: str) -> list[str]:
    spaced = _CAMEL_SPLIT_RE.sub(r"\1_\2", key)
    return [tok for tok in re.split(r"[^a-zA-Z0-9]+", spaced.lower()) if tok]


def _is_sensitive_key(key: str) -> bool:
    tokens = _tokenize_key_name(key)
    if any(tok in _SENSITIVE_KEY_TOKENS for tok in tokens):
        return True
    return bool(_SENSITIVE_KEY_COMPOUND_RE.search(key))


def _match_secret_value(value: str) -> str | None:
    for rule_name, pattern in _SECRET_VALUE_PATTERNS:
        if pattern.search(value):
            return rule_name
    return None


def scan_for_secrets(payload: Any, *, _path: str = "$") -> list[str]:
    """递归扫描任意配置结构，返回命中双层密钥防火墙的违规位置列表（不回显明文）。"""

    violations: list[str] = []
    if isinstance(payload, Mapping):
        for raw_key, val in payload.items():
            key = str(raw_key)
            child_path = f"{_path}.{key}"
            if _is_sensitive_key(key):
                violations.append(f"{child_path}: 禁止在品牌配置中写入疑似凭据键名 ({key!r})")
            violations.extend(scan_for_secrets(val, _path=child_path))
    elif isinstance(payload, (list, tuple)):
        for idx, item in enumerate(payload):
            violations.extend(scan_for_secrets(item, _path=f"{_path}[{idx}]"))
    elif isinstance(payload, str):
        rule = _match_secret_value(payload)
        if rule is not None:
            violations.append(f"{_path}: 禁止写入疑似密钥/令牌值（命中规则 {rule}）")
    return violations


def assert_no_secrets(payload: Any) -> None:
    """若配置结构命中密钥防火墙，立刻硬拒绝并抛出 SecretFirewallError。"""

    violations = scan_for_secrets(payload)
    if violations:
        summary = "; ".join(violations[:5])
        raise SecretFirewallError(f"品牌配置密钥防火墙拦截：{summary}")


# ============ 多层深度合并与读写 API ============


def deep_merge(base: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    """递归深度合并两层字典（不修改输入对象，嵌套 dict 合并，列表与标量由高层覆盖）。"""

    merged: dict[str, Any] = copy.deepcopy(dict(base))
    for key, val in override.items():
        if isinstance(val, Mapping) and isinstance(merged.get(key), Mapping):
            merged[key] = deep_merge(merged[key], val)
        else:
            merged[key] = copy.deepcopy(val)
    return merged


def _resolve_brands_dir(brands_dir: str | Path | None = None) -> Path:
    if brands_dir is not None:
        return Path(brands_dir).expanduser()
    env_dir = os.environ.get("TALKCUT_BRANDS_DIR")
    if env_dir:
        return Path(env_dir).expanduser()
    return DEFAULT_BRANDS_DIR


def _sync_typography_size_aliases(merged: dict[str, Any], override: Mapping[str, Any]) -> None:
    """兼容 subtitle_size_9_16 / subtitle_size_9x16 与 subtitle_size_16_9 / subtitle_size_16x9 键名别名。"""

    ov_typo = override.get("typography")
    cur_typo = merged.get("typography")
    if not isinstance(ov_typo, Mapping) or not isinstance(cur_typo, dict):
        return
    for underscore_key, x_key in (
        ("subtitle_size_9_16", "subtitle_size_9x16"),
        ("subtitle_size_16_9", "subtitle_size_16x9"),
    ):
        has_u = underscore_key in ov_typo
        has_x = x_key in ov_typo
        if has_u and not has_x:
            cur_typo[x_key] = copy.deepcopy(cur_typo[underscore_key])
        elif has_x and not has_u and underscore_key in cur_typo:
            cur_typo[underscore_key] = copy.deepcopy(cur_typo[x_key])


def _resolve_active_brand_name(
    brand_name: str | None,
    *,
    config_path: str | Path | None = None,
) -> str:
    if brand_name is not None and brand_name.strip():
        return brand_name.strip()
    cfg_file = Path(config_path).expanduser() if config_path is not None else DEFAULT_CONFIG_PATH
    if cfg_file.is_file():
        try:
            cfg = read_json(cfg_file)
            if isinstance(cfg, Mapping):
                for key in ("active_brand", "default_brand"):
                    active = cfg.get(key)
                    if isinstance(active, str) and active.strip():
                        return active.strip()
        except (OSError, ValueError, TypeError):
            pass
    return "default"


def _load_json_dict(path: Path) -> dict[str, Any]:
    data = read_json(path)
    if not isinstance(data, dict):
        raise ValueError(f"品牌配置文件根节点必须为 JSON 对象: {path}")
    return data


def load_brand_profile(
    brand_name: str | None = None,
    *,
    project_dir: str | Path | None = None,
    cli_overrides: Mapping[str, Any] | None = None,
    brands_dir: str | Path | None = None,
    config_path: str | Path | None = None,
) -> dict[str, Any]:
    """按优先级多层深度合并品牌配置：
    内置默认 → ~/.talkcut/brands/<name>.json → 项目 brand_profile.json / brand_override.json → CLI 覆盖。
    """

    resolved_name = _resolve_active_brand_name(brand_name, config_path=config_path)
    explicit_path = Path(resolved_name).expanduser()
    is_file_spec = resolved_name.endswith(".json") or "/" in resolved_name or "\\" in resolved_name

    if is_file_spec:
        brand_file = explicit_path
        logical_id = brand_file.stem
    else:
        brand_file = _resolve_brands_dir(brands_dir) / f"{resolved_name}.json"
        logical_id = resolved_name

    merged = default_brand_profile(brand_id=logical_id)

    # 层 2：全局品牌文件 ~/.talkcut/brands/<name>.json（或显式 JSON 路径）
    if brand_file.is_file():
        global_data = _load_json_dict(brand_file)
        assert_no_secrets(global_data)
        merged = deep_merge(merged, global_data)
        _sync_typography_size_aliases(merged, global_data)
    elif is_file_spec:
        raise FileNotFoundError(f"指定的品牌配置文件不存在: {brand_file}")

    # 层 3：项目级覆盖（同时兼容 brand_profile.json 与 brand_override.json）
    if project_dir is not None:
        proj_path = Path(project_dir).expanduser()
        for filename in ("brand_profile.json", "brand_override.json"):
            candidate = proj_path / filename
            if candidate.is_file():
                proj_data = _load_json_dict(candidate)
                assert_no_secrets(proj_data)
                merged = deep_merge(merged, proj_data)
                _sync_typography_size_aliases(merged, proj_data)

    # 层 4：CLI 显式覆盖
    if cli_overrides:
        assert_no_secrets(cli_overrides)
        merged = deep_merge(merged, cli_overrides)
        _sync_typography_size_aliases(merged, cli_overrides)

    merged["schema_version"] = SCHEMA_BRAND_PROFILE
    if not merged.get("brand_id"):
        merged["brand_id"] = logical_id
    return merged


def save_brand_profile(
    profile: Mapping[str, Any],
    brand_name: str | None = None,
    *,
    confirm: bool = False,
    brands_dir: str | Path | None = None,
    target_path: str | Path | None = None,
) -> Path:
    """持久化保存品牌配置（强制 confirm=True + 双层密钥防火墙 + 契约校验 + 0o600 原子写）。"""

    if confirm is not True:
        raise ConfirmationRequiredError(
            "保存品牌配置需要显式传入 confirm=True（确认用户同意持久化写回）。"
        )

    # 第一道防线：先扫描原始输入，确保含任何密钥字段/值立即硬拒绝
    assert_no_secrets(profile)

    resolved_id = (
        brand_name.strip()
        if isinstance(brand_name, str) and brand_name.strip()
        else str(profile.get("brand_id") or "default").strip()
    )
    if target_path is not None:
        dest = Path(target_path).expanduser()
    else:
        dest = _resolve_brands_dir(brands_dir) / f"{resolved_id}.json"

    base = default_brand_profile(brand_id=resolved_id)
    prev_revision = 0
    if dest.is_file():
        try:
            existing = _load_json_dict(dest)
            if isinstance(existing.get("revision"), int) and not isinstance(existing.get("revision"), bool):
                prev_revision = existing["revision"]
        except (OSError, ValueError):
            prev_revision = 0

    merged = deep_merge(base, profile)
    _sync_typography_size_aliases(merged, profile)
    merged["schema_version"] = SCHEMA_BRAND_PROFILE
    merged["brand_id"] = resolved_id
    merged["updated_at"] = _utc_now_iso()

    incoming_rev = merged.get("revision")
    if isinstance(incoming_rev, int) and not isinstance(incoming_rev, bool) and incoming_rev > prev_revision:
        merged["revision"] = incoming_rev
    else:
        merged["revision"] = max(1, prev_revision + 1)

    # 合并后复检一次密钥防火墙与 Schema 契约
    assert_no_secrets(merged)
    errors = validate_contract(merged, SCHEMA_BRAND_PROFILE)
    if errors:
        raise ValueError(f"品牌配置未通过契约校验: {'; '.join(errors)}")

    return atomic_write_json(dest, merged, indent=2, mode=0o600)


def list_brands(
    *,
    brands_dir: str | Path | None = None,
    include_builtin: bool = True,
) -> list[dict[str, Any]]:
    """列出全部可用品牌配置摘要（~/.talkcut/brands/*.json + 可选内置 default）。"""

    directory = _resolve_brands_dir(brands_dir)
    found: dict[str, dict[str, Any]] = {}

    if directory.is_dir():
        for path in sorted(directory.glob("*.json")):
            try:
                data = _load_json_dict(path)
            except (OSError, ValueError):
                continue
            bid = str(data.get("brand_id") or path.stem)
            found[bid] = {
                "brand_id": bid,
                "display_name": str(data.get("display_name") or bid),
                "revision": data.get("revision", 1),
                "source": "user",
                "path": str(path),
            }

    if include_builtin and "default" not in found:
        builtin = default_brand_profile("default")
        found["default"] = {
            "brand_id": "default",
            "display_name": builtin["display_name"],
            "revision": builtin["revision"],
            "source": "builtin",
            "path": None,
        }

    return [found[key] for key in sorted(found)]


def brand_slice_hash(profile: Mapping[str, Any], section: str) -> str:
    """按品牌配置指定切片计算确定性 SHA-256，防止无关字段变动触发缓存伪失效。

    支持：
    - 聚合切片：`"visual"` / `"visual_slice"`（palette+typography+safe_zones+subtitle_style+watermark）、
      `"camera_slice"`、`"audio"` / `"audio_slice"`、`"copy"` / `"copy_slice"`、`"all"`
    - 单节切片：`"palette"`、`"typography"`、`"safe_zones"`、`"subtitle_style"`、
      `"watermark"`、`"camera"`、`"engines"`、`"audio_defaults"`、`"copy_policy"`、`"identity"`、`"records"`
    """

    if section == "all":
        body = {
            k: v
            for k, v in profile.items()
            if k not in {"updated_at", "created_at", "revision"}
        }
        return canonical_sha256(body, strip_volatile=True)

    keys = _SLICE_GROUPS.get(section)
    if keys is None:
        if section in profile:
            keys = (section,)
        else:
            valid = ", ".join(sorted(_SLICE_GROUPS))
            raise KeyError(f"未知的品牌配置切片 {section!r}，可选: {valid}")

    sliced = {k: profile.get(k) for k in keys}
    return canonical_sha256({"section": sorted(keys), "data": sliced}, strip_volatile=True)


__all__ = [
    "ConfirmationRequiredError",
    "DEFAULT_BRANDS_DIR",
    "DEFAULT_BRAND_PROFILE",
    "DEFAULT_CONFIG_PATH",
    "SecretFirewallError",
    "assert_no_secrets",
    "brand_slice_hash",
    "deep_merge",
    "default_brand_profile",
    "list_brands",
    "load_brand_profile",
    "save_brand_profile",
    "scan_for_secrets",
]
