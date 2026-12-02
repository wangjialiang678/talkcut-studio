from __future__ import annotations

import copy
import json
import logging
import math
import os
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .brand_profile import (
    assert_no_secrets,
    deep_merge,
    default_brand_profile,
    scan_for_secrets,
)
from .contracts import canonical_sha256, file_sha256, read_json
from .style_packs_builtin import BUILTIN_STYLE_PACK_IDS, BUILTIN_STYLE_PACKS_DIR

logger = logging.getLogger(__name__)

# ============ 契约常量与枚举（与 contracts.py 无缝互认） ============

STYLE_PACK_SCHEMA = "talkcut.style_pack/v1"
EFFECTIVE_PLAN_SCHEMA = "talkcut.effective_plan/v1"

STYLE_PACK_SCHEMA_ALIASES: frozenset[str] = frozenset(
    {
        STYLE_PACK_SCHEMA,
        "style_pack/v1",
        "talkcut-style-pack/v1",
        "style_preset/v1",
    }
)

DEFAULT_USER_STYLE_PACKS_DIR = Path.home() / ".talkcut" / "style-packs"
DEFAULT_STYLE_PACK_ID = "dense-knowledge-v2"

_PACK_ID_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")

_VALID_DEFAULT_SECTIONS: frozenset[str] = frozenset(
    {"visual", "camera", "audio", "pacing", "broll", "overlay", "typography", "motion"}
)
_VALID_SECTION_OVERRIDE_KEYS: frozenset[str] = frozenset({"opening", "body"})
_VALID_TWEAK_GROUPS: frozenset[str] = frozenset(
    {"camera", "text", "visual", "audio", "broll", "pacing", "overlay", "typography", "motion"}
)

_TITLE_APPEAR_SECTIONS: frozenset[str] = frozenset({"opening", "body", "never"})
_GAIN_MODES: frozenset[str] = frozenset({"static", "sidechain", "macro_swell"})
_BGM_MODES: frozenset[str] = frozenset({"single", "segmented", "none"})
_TRANSITION_WHOOSH_SCOPES: frozenset[str] = frozenset(
    {"all", "opening_only", "opening_and_chapter", "none"}
)
_PAUSE_RETENTIONS: frozenset[str] = frozenset({"tight", "balanced", "reflective"})
_BROLL_DENSITIES: frozenset[str] = frozenset({"none", "sparse", "balanced", "dense"})
_BROLL_PLACEMENTS: frozenset[str] = frozenset({"letterbox_blur", "cover", "overlay", "split"})
_EMPHASIS_EVENT_KINDS: frozenset[str] = frozenset({"popIn", "slam"})
_RULE_DEFAULT_EVENT_KINDS: dict[str, str] = {
    "opening_hook_pop": "popIn",
    "body_keypoint_slam": "slam",
}
_RULE_FIXED_EVENT_KINDS: dict[str, str] = {
    "body_keypoint_slam": "slam",
}

# 2 套内置可复用声明式重点强调动效形态模板（可在风格包 overlay.emphasis_presets 中覆写或扩展）
BUILTIN_EMPHASIS_PRESETS: dict[str, dict[str, Any]] = {
    "liuqin-hook-burst": {
        "preset_id": "liuqin-hook-burst",
        "display_name": "刘擎冲击大花字",
        "event_kind": "popIn",
        "craft_style": "liuqin_hook_burst",
        "font_family": "Songti SC",
        "font_weight": 900,
        "font_scale_ratio": 1.6,
        "font_size_9_16": 144,
        "font_size_9_16_range": [136, 152],
        "font_size_16_9": 112,
        "font_size_16_9_range": [104, 118],
        "y_9_16": 1080,
        "y_16_9": 600,
        "staggered_diagonal": True,
        "stagger_min_chars": 7,
        "stagger_max_chars": 14,
        "stagger_offset_x_9_16": 44,
        "stagger_offset_x_16_9": 56,
        "color": "#FFFFFF",
        "accent_color": "#2EC9F3",
        "accent_glow": "0 0 28px rgba(46,201,243,0.48)",
        "text_shadow": "0 8px 26px rgba(0,0,0,0.88)",
        "stroke_width": 0,
        "start_scale": 1.35,
        "overshoot_scale": 0.97,
        "end_scale": 1.0,
        "in_ms": 150,
        "shimmer_sweep": True,
        "suppress_ass": True,
    },
    "gold-seal-slam": {
        "preset_id": "gold-seal-slam",
        "display_name": "博物馆级双金框盖章",
        "event_kind": "slam",
        "craft_style": "s3_gold_stamp",
        "font_family": "Songti SC",
        "font_weight": 900,
        "double_gold_frame": True,
        "tilt_deg": -2.0,
        "color": "#F5D67B",
        "border_color": "#E7C86F",
        "lead_in_enabled": True,
        "lead_in_color": "rgba(250,246,238,0.95)",
        "y_9_16": 1136,
        "y_16_9": 660,
        "start_scale": 1.72,
        "overshoot_scale": 0.95,
        "end_scale": 1.0,
        "stop_ms": 170,
        "duration_s": 2.4,
        "micro_shake": True,
        "shockwave": True,
        "gold_sheen": True,
        "suppress_ass": False,
    },
}

# 严禁出现在风格包中的继承键（零继承铁律）
_FORBIDDEN_INHERITANCE_KEYS: frozenset[str] = frozenset(
    {
        "extends",
        "extend",
        "inherits",
        "inherit",
        "parent_pack",
        "base_pack",
        "super_pack",
    }
)

# 严禁出现在风格包中的审批态/运行态持久化键（不存审批态铁律）
_FORBIDDEN_APPROVAL_KEYS: frozenset[str] = frozenset(
    {
        "approved_bgm",
        "confirmed_sha256",
        "copy_confirmed",
        "bgm_confirm_sha256",
        "human_review",
        "review_decisions",
        "copy_confirmation",
        "approved_by",
        "approved_at",
    }
)


# ============ 异常定义 ============


class StylePackError(ValueError):
    """风格包发现、加载或解析过程中的通用错误。"""


class StylePackNotFoundError(StylePackError, KeyError):
    """指定 pack_id 的风格包不存在。"""


class StylePackValidationError(StylePackError):
    """风格包未通过契约校验、零继承红线、零审批态红线或密钥防火墙。"""

    def __init__(self, message: str, *, errors: list[str] | None = None) -> None:
        super().__init__(message)
        self.errors: list[str] = list(errors or [])


# ============ 轴 1 · Scene Format（5 类标准场景形态与物理护栏） ============

SCENE_FORMATS: dict[str, dict[str, Any]] = {
    "solo-talking-head": {
        "scene_id": "solo-talking-head",
        "display_name": "单人口播",
        "default_pack_id": "dense-knowledge-v2",
        "description": "单人正面固定机位口播，支持人脸居中与克制语义跳切微推。",
        "defaults": {
            "visual": {
                "center_mask_enabled": False,
            },
            "camera": {
                "face_crop_enabled": True,
                "face_tracking_enabled": True,
                "respect_picture_locked": True,
            },
        },
        "hard_guardrails": {
            "disable_face_crop": False,
            "disable_center_mask": False,
            "lock_zoom_when_picture_locked": True,
        },
    },
    "multi-person-interview": {
        "scene_id": "multi-person-interview",
        "display_name": "多人访谈",
        "default_pack_id": "ceibs-cinema-restraint",
        "description": "双人或多人对话访谈；多机位定剪锁画幅（picture_locked）后严禁二次缩放或人脸裁切。",
        "defaults": {
            "visual": {
                "center_mask_enabled": False,
            },
            "camera": {
                "face_crop_enabled": False,
                "face_tracking_enabled": False,
                "jump_cut_zoom": False,
                "zoom_scale": 1.0,
                "respect_picture_locked": True,
            },
            "pacing": {
                "pause_retention": "reflective",
            },
        },
        "hard_guardrails": {
            "disable_face_crop": False,
            "disable_center_mask": False,
            "lock_zoom_when_picture_locked": True,
        },
    },
    "keynote-clip": {
        "scene_id": "keynote-clip",
        "display_name": "演讲切片",
        "default_pack_id": "dense-knowledge-v2",
        "description": "舞台演讲或发布会精剪切片，兼顾讲者主体与大屏可读性。",
        "defaults": {
            "visual": {
                "center_mask_enabled": False,
            },
            "camera": {
                "face_crop_enabled": True,
                "face_tracking_enabled": True,
                "respect_picture_locked": True,
            },
        },
        "hard_guardrails": {
            "disable_face_crop": False,
            "disable_center_mask": False,
            "lock_zoom_when_picture_locked": True,
        },
    },
    "product-demo": {
        "scene_id": "product-demo",
        "display_name": "产品演示 / 录屏",
        "default_pack_id": "dense-knowledge-v2",
        "description": "软件录屏或界面操作演示；强硬护栏禁用人脸裁剪与居中大遮罩，避免裁切或遮挡关键 UI。",
        "defaults": {
            "visual": {
                "scrim_enabled": False,
                "center_mask_enabled": False,
            },
            "camera": {
                "face_crop_enabled": False,
                "face_tracking_enabled": False,
                "jump_cut_zoom": False,
                "zoom_scale": 1.0,
                "respect_picture_locked": True,
            },
        },
        "hard_guardrails": {
            "disable_face_crop": True,
            "disable_center_mask": True,
            "lock_zoom_when_picture_locked": True,
        },
    },
    "story-vlog": {
        "scene_id": "story-vlog",
        "display_name": "叙事 Vlog",
        "default_pack_id": "ceibs-cinema-restraint",
        "description": "生活纪实与故事叙事片，保留画面自然构图与环境呼吸感。",
        "defaults": {
            "visual": {
                "scrim_enabled": False,
                "center_mask_enabled": False,
            },
            "camera": {
                "face_crop_enabled": False,
                "face_tracking_enabled": False,
                "respect_picture_locked": True,
            },
            "pacing": {
                "pause_retention": "reflective",
            },
        },
        "hard_guardrails": {
            "disable_face_crop": False,
            "disable_center_mask": False,
            "lock_zoom_when_picture_locked": True,
        },
    },
}

# ============ 引擎安全保底配置（Layer 1 最低基线） ============

_ENGINE_SAFE_DEFAULTS: dict[str, dict[str, Any]] = {
    "visual": {
        "scrim_enabled": False,
        "progress_bar_enabled": False,
        "title_appear_section": "opening",
        "subtitle_backdrop": "none",
        "center_mask_enabled": False,
        "short_blur_transition": False,
        "safe_area_9_16": {
            "x_min": 0.05,
            "x_max": 0.85,
            "y_min": 0.08,
            "y_max": 0.78,
        },
    },
    "camera": {
        "jump_cut_zoom": False,
        "zoom_scale": 1.0,
        "respect_picture_locked": True,
        "picture_locked": False,
        "face_crop_enabled": True,
        "face_tracking_enabled": True,
    },
    "audio": {
        "gain_mode": "static",
        "bgm_mode": "single",
        "dry_windows_enabled": False,
        "overlay_sfx_enabled": False,
        "transition_whoosh_scope": "opening_only",
        "target_lufs": -16.0,
        "true_peak_dbtp": -1.0,
        "outro_fade_sec": 1.2,
    },
    "pacing": {
        "pause_retention": "balanced",
        "cold_open_enabled": False,
        "body_transition": "hard_cut",
        "transition": "hard_cut",
    },
    "broll": {
        "density": "balanced",
        "placement": "cover",
        "broll_letterbox_y_bottom": 0.62,
    },
    "typography": {
        "uniform_subtitle_lock": True,
        "subtitle_size_9_16": 62,
        "subtitle_y_9_16": 1620,
    },
    "overlay": {"opening_captions_enabled": False},
    "motion": {},
}

# 5 组人话微调快捷映射表（面向 Gate 2 轻量开关）
_CAMERA_MOTION_PRESETS: dict[str, dict[str, Any]] = {
    "static": {"jump_cut_zoom": False, "zoom_scale": 1.0},
    "locked": {"jump_cut_zoom": False, "zoom_scale": 1.0},
    "subtle": {"jump_cut_zoom": True, "zoom_scale": 1.08},
    "dynamic": {"jump_cut_zoom": True, "zoom_scale": 1.12},
}

_TEXT_DENSITY_PRESETS: dict[str, dict[str, Any]] = {
    "minimal": {
        "scrim_enabled": False,
        "progress_bar_enabled": False,
        "title_appear_section": "never",
    },
    "clean": {
        "scrim_enabled": False,
        "progress_bar_enabled": False,
        "title_appear_section": "body",
    },
    "structured": {
        "scrim_enabled": True,
        "progress_bar_enabled": True,
        "title_appear_section": "opening",
    },
}

_AUDIO_STYLE_PRESETS: dict[str, dict[str, Any]] = {
    "dry": {
        "bgm_mode": "none",
        "dry_windows_enabled": True,
        "overlay_sfx_enabled": False,
        "transition_whoosh_scope": "none",
    },
    "restraint": {
        "gain_mode": "macro_swell",
        "bgm_mode": "segmented",
        "dry_windows_enabled": True,
        "overlay_sfx_enabled": False,
        "transition_whoosh_scope": "opening_only",
    },
    "punchy": {
        "gain_mode": "sidechain",
        "bgm_mode": "single",
        "dry_windows_enabled": False,
        "overlay_sfx_enabled": True,
        "transition_whoosh_scope": "all",
    },
}

# 记录最近一次 discover_style_packs 扫描产生的诊断条目（供排障/测试查阅）
_LAST_DISCOVERY_DIAGNOSTICS: list[dict[str, Any]] = []


# ============ 确定性校验器（标准库实现，与 contracts.py 互认） ============


def _is_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def _scan_forbidden_keys(
    payload: Any,
    forbidden: frozenset[str],
    reason: str,
    *,
    _path: str = "$",
) -> list[str]:
    errors: list[str] = []
    if isinstance(payload, Mapping):
        for raw_key, val in payload.items():
            key = str(raw_key)
            child_path = f"{_path}.{key}"
            if key.lower() in forbidden:
                errors.append(f"{child_path}: {reason} ({key!r})")
            errors.extend(_scan_forbidden_keys(val, forbidden, reason, _path=child_path))
    elif isinstance(payload, (list, tuple)):
        for idx, item in enumerate(payload):
            errors.extend(_scan_forbidden_keys(item, forbidden, reason, _path=f"{_path}[{idx}]"))
    return errors


def _validate_defaults_block(
    block: Mapping[str, Any],
    errors: list[str],
    *,
    prefix: str,
    require_at_least_one_section: bool,
    inherited_preset_kinds: Mapping[str, str] | None = None,
) -> dict[str, str]:
    preset_event_kinds: dict[str, str] = (
        dict(inherited_preset_kinds)
        if inherited_preset_kinds is not None
        else {k: str(v["event_kind"]) for k, v in BUILTIN_EMPHASIS_PRESETS.items()}
    )
    valid_preset_ids: set[str] = set(preset_event_kinds.keys())
    present_sections = [sec for sec in _VALID_DEFAULT_SECTIONS if sec in block]
    if require_at_least_one_section and not present_sections:
        opts = ", ".join(sorted(_VALID_DEFAULT_SECTIONS))
        errors.append(f"{prefix}: 至少需包含 [{opts}] 中的一个有效段")
        return dict(preset_event_kinds)

    visual = block.get("visual")
    if visual is not None:
        if not isinstance(visual, Mapping):
            errors.append(f"{prefix}.visual: 必须为对象 (dict)")
        else:
            tas = visual.get("title_appear_section")
            if tas is not None and (not isinstance(tas, str) or tas not in _TITLE_APPEAR_SECTIONS):
                errors.append(
                    f"{prefix}.visual.title_appear_section: 值 {tas!r} 非法，允许 {sorted(_TITLE_APPEAR_SECTIONS)}"
                )
            pbas = visual.get("progress_bar_appear_section")
            if pbas is not None and (not isinstance(pbas, str) or pbas not in _TITLE_APPEAR_SECTIONS):
                errors.append(
                    f"{prefix}.visual.progress_bar_appear_section: 值 {pbas!r} 非法，允许 {sorted(_TITLE_APPEAR_SECTIONS)}"
                )
            for bkey in (
                "scrim_enabled",
                "progress_bar_enabled",
                "progress_bar_visible",
                "title_visible",
                "short_blur_transition",
            ):
                if bkey in visual and not isinstance(visual[bkey], bool):
                    errors.append(f"{prefix}.visual.{bkey}: 必须为布尔值 (bool)")
            safe_area = visual.get("safe_area_9_16")
            if safe_area is not None:
                if not isinstance(safe_area, Mapping):
                    errors.append(f"{prefix}.visual.safe_area_9_16: 必须为对象 (dict)")
                else:
                    for coord in ("x_min", "x_max", "y_min", "y_max"):
                        cval = safe_area.get(coord)
                        if not _is_number(cval) or not (0.0 <= float(cval) <= 1.0):
                            errors.append(f"{prefix}.visual.safe_area_9_16.{coord}: 必须为 [0.0, 1.0] 数值")
                    if all(_is_number(safe_area.get(c)) for c in ("x_min", "x_max", "y_min", "y_max")):
                        if float(safe_area["x_min"]) >= float(safe_area["x_max"]):
                            errors.append(f"{prefix}.visual.safe_area_9_16: x_min 必须小于 x_max")
                        if float(safe_area["y_min"]) >= float(safe_area["y_max"]):
                            errors.append(f"{prefix}.visual.safe_area_9_16: y_min 必须小于 y_max")

    camera = block.get("camera")
    if camera is not None:
        if not isinstance(camera, Mapping):
            errors.append(f"{prefix}.camera: 必须为对象 (dict)")
        else:
            for bkey in ("jump_cut_zoom", "respect_picture_locked", "face_crop_enabled", "face_tracking_enabled"):
                if bkey in camera and not isinstance(camera[bkey], bool):
                    errors.append(f"{prefix}.camera.{bkey}: 必须为布尔值 (bool)")
            if "zoom_scale" in camera:
                zs = camera["zoom_scale"]
                if not _is_number(zs) or not (1.0 <= float(zs) <= 1.5):
                    errors.append(f"{prefix}.camera.zoom_scale: 必须为 [1.0, 1.5] 范围内数值")

    audio = block.get("audio")
    if audio is not None:
        if not isinstance(audio, Mapping):
            errors.append(f"{prefix}.audio: 必须为对象 (dict)")
        else:
            gm = audio.get("gain_mode")
            if gm is not None and (not isinstance(gm, str) or gm not in _GAIN_MODES):
                errors.append(f"{prefix}.audio.gain_mode: 值 {gm!r} 非法，允许 {sorted(_GAIN_MODES)}")
            bm = audio.get("bgm_mode")
            if bm is not None and (not isinstance(bm, str) or bm not in _BGM_MODES):
                errors.append(f"{prefix}.audio.bgm_mode: 值 {bm!r} 非法，允许 {sorted(_BGM_MODES)}")
            tws = audio.get("transition_whoosh_scope")
            if tws is not None and (not isinstance(tws, str) or tws not in _TRANSITION_WHOOSH_SCOPES):
                errors.append(
                    f"{prefix}.audio.transition_whoosh_scope: 值 {tws!r} 非法，允许 {sorted(_TRANSITION_WHOOSH_SCOPES)}"
                )
            for bkey in ("dry_windows_enabled", "overlay_sfx_enabled", "transition_whoosh_enabled"):
                if bkey in audio and not isinstance(audio[bkey], bool):
                    errors.append(f"{prefix}.audio.{bkey}: 必须为布尔值 (bool)")
            if "target_lufs" in audio:
                lufs = audio["target_lufs"]
                if not _is_number(lufs) or not (-24.0 <= float(lufs) <= -9.0):
                    errors.append(f"{prefix}.audio.target_lufs: 必须为 [-24.0, -9.0] 范围内数值")
            if "true_peak_dbtp" in audio:
                tp = audio["true_peak_dbtp"]
                if not _is_number(tp) or float(tp) > -0.5:
                    errors.append(f"{prefix}.audio.true_peak_dbtp: 必须为 <= -0.5 的数值")
            if "outro_fade_sec" in audio:
                of = audio["outro_fade_sec"]
                if not _is_number(of) or float(of) < 0.0:
                    errors.append(f"{prefix}.audio.outro_fade_sec: 必须为 >= 0.0 的数值")

    pacing = block.get("pacing")
    if pacing is not None:
        if not isinstance(pacing, Mapping):
            errors.append(f"{prefix}.pacing: 必须为对象 (dict)")
        else:
            pr = pacing.get("pause_retention")
            if pr is not None and (not isinstance(pr, str) or pr not in _PAUSE_RETENTIONS):
                errors.append(
                    f"{prefix}.pacing.pause_retention: 值 {pr!r} 非法，允许 {sorted(_PAUSE_RETENTIONS)}"
                )
            if "cold_open_enabled" in pacing and not isinstance(pacing["cold_open_enabled"], bool):
                errors.append(f"{prefix}.pacing.cold_open_enabled: 必须为布尔值 (bool)")

    broll = block.get("broll")
    if broll is not None:
        if not isinstance(broll, Mapping):
            errors.append(f"{prefix}.broll: 必须为对象 (dict)")
        else:
            bd = broll.get("density")
            if bd is not None and (not isinstance(bd, str) or bd not in _BROLL_DENSITIES):
                errors.append(f"{prefix}.broll.density: 值 {bd!r} 非法，允许 {sorted(_BROLL_DENSITIES)}")
            bp = broll.get("placement")
            if bp is not None and (not isinstance(bp, str) or bp not in _BROLL_PLACEMENTS):
                errors.append(f"{prefix}.broll.placement: 值 {bp!r} 非法，允许 {sorted(_BROLL_PLACEMENTS)}")
            if "broll_letterbox_y_bottom" in broll:
                yb = broll["broll_letterbox_y_bottom"]
                if not _is_number(yb) or not (0.2 <= float(yb) <= 0.95):
                    errors.append(f"{prefix}.broll.broll_letterbox_y_bottom: 必须为 [0.2, 0.95] 范围内数值")

    for extra_sec in ("typography", "overlay", "motion"):
        extra_val = block.get(extra_sec)
        if extra_val is not None and not isinstance(extra_val, Mapping):
            errors.append(f"{prefix}.{extra_sec}: 必须为对象 (dict)")

    typography = block.get("typography")
    if isinstance(typography, Mapping):
        if "uniform_subtitle_lock" in typography and not isinstance(typography["uniform_subtitle_lock"], bool):
            errors.append(f"{prefix}.typography.uniform_subtitle_lock: 必须为布尔值 (bool)")
        if "subtitle_y_9_16" in typography:
            y = typography["subtitle_y_9_16"]
            if not _is_number(y) or not 0 < y < 1920:
                errors.append(f"{prefix}.typography.subtitle_y_9_16: 必须为 (0, 1920) 范围内数值")

    overlay_blk = block.get("overlay")
    if isinstance(overlay_blk, Mapping):
        if "opening_captions_enabled" in overlay_blk and not isinstance(overlay_blk["opening_captions_enabled"], bool):
            errors.append(f"{prefix}.overlay.opening_captions_enabled: 必须为布尔值 (bool)")
        presets = overlay_blk.get("emphasis_presets")
        if presets is not None:
            if not isinstance(presets, Mapping):
                errors.append(f"{prefix}.overlay.emphasis_presets: 必须为对象 (dict)")
            else:
                for preset_name, preset_cfg in presets.items():
                    valid_name = isinstance(preset_name, str) and bool(_PACK_ID_RE.match(preset_name))
                    if not valid_name:
                        errors.append(
                            f"{prefix}.overlay.emphasis_presets.{preset_name}: 形态模板名必须为小写连字符 slug"
                        )
                    if not isinstance(preset_cfg, Mapping):
                        errors.append(
                            f"{prefix}.overlay.emphasis_presets.{preset_name}: 必须为对象 (dict)"
                        )
                        continue
                    if valid_name:
                        valid_preset_ids.add(preset_name)
                    if "event_kind" in preset_cfg:
                        ev_kind = preset_cfg["event_kind"]
                        if not isinstance(ev_kind, str) or ev_kind not in _EMPHASIS_EVENT_KINDS:
                            errors.append(
                                f"{prefix}.overlay.emphasis_presets.{preset_name}.event_kind: "
                                f"值 {ev_kind!r} 非法，允许 {sorted(_EMPHASIS_EVENT_KINDS)}"
                            )
                        elif valid_name:
                            preset_event_kinds[preset_name] = ev_kind
                    elif valid_name and preset_name in BUILTIN_EMPHASIS_PRESETS:
                        preset_event_kinds[preset_name] = str(BUILTIN_EMPHASIS_PRESETS[preset_name]["event_kind"])
                    elif valid_name and preset_name not in BUILTIN_EMPHASIS_PRESETS:
                        errors.append(
                            f"{prefix}.overlay.emphasis_presets.{preset_name}.event_kind: "
                            f"自定义形态模板必须显式声明 event_kind，允许 {sorted(_EMPHASIS_EVENT_KINDS)}"
                        )
                    for num_k in (
                        "font_scale_ratio",
                        "start_scale",
                        "overshoot_scale",
                        "end_scale",
                        "duration_s",
                        "stop_ms",
                        "in_ms",
                    ):
                        if num_k in preset_cfg:
                            raw_num = preset_cfg[num_k]
                            if raw_num is None or not _is_number(raw_num) or float(raw_num) <= 0.0:
                                errors.append(
                                    f"{prefix}.overlay.emphasis_presets.{preset_name}.{num_k}: "
                                    f"必须为正有限数值（不允许为 null 或 <= 0），实际为 {raw_num!r}"
                                )

        hook_presets = overlay_blk.get("opening_hook_presets")
        if hook_presets is not None:
            if not isinstance(hook_presets, list) or not all(
                isinstance(item, str) and bool(item.strip()) for item in hook_presets
            ):
                errors.append(f"{prefix}.overlay.opening_hook_presets: 必须为非空字符串数组")
            else:
                for idx, item in enumerate(hook_presets):
                    pid = item.strip()
                    if pid not in valid_preset_ids:
                        errors.append(
                            f"{prefix}.overlay.opening_hook_presets[{idx}]: "
                            f"引用了未定义的 emphasis_preset {pid!r}，可用 {sorted(valid_preset_ids)}"
                        )

        def _validate_rule_preset_refs(rule_cfg: Any, rule_path: str, rule_name: str) -> None:
            if not isinstance(rule_cfg, Mapping):
                return
            slot_default_kind = _RULE_DEFAULT_EVENT_KINDS.get(rule_name)
            fixed_slot_kind = _RULE_FIXED_EVENT_KINDS.get(rule_name)
            expected_kind = fixed_slot_kind or slot_default_kind
            if "event_type" in rule_cfg:
                raw_et = rule_cfg["event_type"]
                if not isinstance(raw_et, str) or raw_et.strip() not in _EMPHASIS_EVENT_KINDS:
                    errors.append(
                        f"{rule_path}.event_type: 值 {raw_et!r} 非法，允许 {sorted(_EMPHASIS_EVENT_KINDS)}"
                    )
                else:
                    et_clean = raw_et.strip()
                    if fixed_slot_kind is not None and et_clean != fixed_slot_kind:
                        errors.append(
                            f"{rule_path}.event_type: 规则槽位 {rule_name!r} 仅允许事件类型 "
                            f"{fixed_slot_kind!r}，实际为 {et_clean!r}"
                        )
                    else:
                        expected_kind = et_clean
            if "preset" in rule_cfg:
                p_ref = rule_cfg["preset"]
                if not isinstance(p_ref, str) or not p_ref.strip():
                    errors.append(f"{rule_path}.preset: 必须为非空字符串，实际为 {p_ref!r}")
                else:
                    pid = p_ref.strip()
                    if pid not in valid_preset_ids:
                        errors.append(
                            f"{rule_path}.preset: 引用了未定义的 emphasis_preset {pid!r}，"
                            f"可用 {sorted(valid_preset_ids)}"
                        )
                    else:
                        actual_kind = preset_event_kinds.get(pid)
                        if expected_kind is not None and actual_kind is not None and actual_kind != expected_kind:
                            errors.append(
                                f"{rule_path}.preset: 引用的 emphasis_preset {pid!r} 的 "
                                f"event_kind={actual_kind!r} 与规则期望事件类型 {expected_kind!r} 不一致"
                            )
            if "presets" in rule_cfg:
                p_list = rule_cfg["presets"]
                if not isinstance(p_list, list) or not all(
                    isinstance(item, str) and bool(item.strip()) for item in p_list
                ):
                    errors.append(f"{rule_path}.presets: 必须为非空字符串数组")
                else:
                    for idx, item in enumerate(p_list):
                        pid = item.strip()
                        if pid not in valid_preset_ids:
                            errors.append(
                                f"{rule_path}.presets[{idx}]: 引用了未定义的 emphasis_preset {pid!r}，"
                                f"可用 {sorted(valid_preset_ids)}"
                            )
                        elif fixed_slot_kind is not None:
                            actual_kind = preset_event_kinds.get(pid)
                            if actual_kind is not None and actual_kind != fixed_slot_kind:
                                errors.append(
                                    f"{rule_path}.presets[{idx}]: 引用的 emphasis_preset {pid!r} 的 "
                                    f"event_kind={actual_kind!r} 与规则槽位期望事件类型 {fixed_slot_kind!r} 不一致"
                                )

        for direct_rule in ("opening_hook_pop", "body_keypoint_slam"):
            if direct_rule in overlay_blk:
                _validate_rule_preset_refs(overlay_blk.get(direct_rule), f"{prefix}.overlay.{direct_rule}", direct_rule)
        auto_rules = overlay_blk.get("auto_overlay_rules")
        if isinstance(auto_rules, Mapping):
            for rule_name in ("opening_hook_pop", "body_keypoint_slam"):
                if rule_name in auto_rules:
                    _validate_rule_preset_refs(
                        auto_rules.get(rule_name),
                        f"{prefix}.overlay.auto_overlay_rules.{rule_name}",
                        rule_name,
                    )

    return dict(preset_event_kinds)


def validate_style_pack(payload: Any) -> list[str]:
    """强校验 `talkcut.style_pack/v1` 载荷，返回错误列表（空列表表示通过）。"""

    if not isinstance(payload, Mapping):
        return ["$: 风格包根节点必须为 JSON 对象 (dict)"]

    errors: list[str] = []

    # 1. Schema 标识校验（兼容 schema 与 schema_version）
    raw_schema = payload.get("schema")
    if raw_schema is None:
        raw_schema = payload.get("schema_version")
    if not isinstance(raw_schema, str) or raw_schema.strip() not in STYLE_PACK_SCHEMA_ALIASES:
        errors.append(f"schema: 期望 {STYLE_PACK_SCHEMA!r}，实际为 {raw_schema!r}")

    # 2. 防继承、防审批态、防密钥红线
    errors.extend(
        _scan_forbidden_keys(
            payload,
            _FORBIDDEN_INHERITANCE_KEYS,
            "风格包严禁模板继承链（零继承红线）",
        )
    )
    errors.extend(
        _scan_forbidden_keys(
            payload,
            _FORBIDDEN_APPROVAL_KEYS,
            "风格包严禁存储项目审批态字段",
        )
    )
    errors.extend(scan_for_secrets(payload))

    # 3. 顶层必填元数据
    pack_id = payload.get("pack_id")
    if not isinstance(pack_id, str) or not _PACK_ID_RE.match(pack_id):
        errors.append(f"pack_id: {pack_id!r} 必须为非空小写连字符 slug")

    for field in ("name", "version"):
        val = payload.get(field)
        if not isinstance(val, str) or not val.strip():
            errors.append(f"{field}: 必须为非空字符串")

    if "display_name" in payload:
        dn = payload.get("display_name")
        if not isinstance(dn, str) or not dn.strip():
            errors.append("display_name: 必须为非空字符串")

    if "preview_meta" in payload:
        pm = payload.get("preview_meta")
        if not isinstance(pm, Mapping):
            errors.append("preview_meta: 必须为对象 (dict)")

    compat = payload.get("compatible_scenes")
    if not isinstance(compat, list) or len(compat) == 0 or not all(
        isinstance(s, str) and bool(s.strip()) for s in compat
    ):
        errors.append("compatible_scenes: 必须为非空字符串列表")

    # 4. defaults 校验
    defaults = payload.get("defaults")
    known_preset_kinds: dict[str, str] = {k: str(v["event_kind"]) for k, v in BUILTIN_EMPHASIS_PRESETS.items()}
    if not isinstance(defaults, Mapping):
        errors.append("defaults: 必填字段缺失或不是对象 (dict)")
    else:
        known_preset_kinds = _validate_defaults_block(
            defaults,
            errors,
            prefix="defaults",
            require_at_least_one_section=True,
        )

    # 5. section_overrides 校验（可选，仅允许 1 层 opening / body）
    overrides = payload.get("section_overrides")
    if overrides is not None:
        if not isinstance(overrides, Mapping):
            errors.append("section_overrides: 必须为对象 (dict)")
        else:
            for sec_key, sec_val in overrides.items():
                if sec_key not in _VALID_SECTION_OVERRIDE_KEYS:
                    errors.append(
                        f"section_overrides.{sec_key}: 仅允许 {sorted(_VALID_SECTION_OVERRIDE_KEYS)} 段落覆盖"
                    )
                    continue
                if not isinstance(sec_val, Mapping):
                    errors.append(f"section_overrides.{sec_key}: 必须为对象 (dict)")
                    continue
                if "section_overrides" in sec_val:
                    errors.append(f"section_overrides.{sec_key}: 禁止嵌套多层 section_overrides")
                _validate_defaults_block(
                    sec_val,
                    errors,
                    prefix=f"section_overrides.{sec_key}",
                    require_at_least_one_section=False,
                    inherited_preset_kinds=known_preset_kinds,
                )

    return errors


# ============ 热插拔发现与加载 ============


def _resolve_user_packs_dir(user_packs_dir: str | Path | None = None) -> Path:
    if user_packs_dir is not None:
        return Path(user_packs_dir).expanduser()
    env_dir = os.environ.get("TALKCUT_STYLE_PACKS_DIR")
    if env_dir:
        return Path(env_dir).expanduser()
    return DEFAULT_USER_STYLE_PACKS_DIR


def _normalize_loaded_pack(payload: Mapping[str, Any]) -> dict[str, Any]:
    normalized = copy.deepcopy(dict(payload))
    normalized["schema"] = STYLE_PACK_SCHEMA
    normalized.pop("schema_version", None)
    if not normalized.get("display_name") and normalized.get("name"):
        normalized["display_name"] = normalized["name"]
    return normalized


def _is_within_root(candidate: Path, root: Path) -> bool:
    """严格校验 candidate 解析后的真实路径必须落在 root 目录内部（防符号链接与 .. 逃逸）。"""

    try:
        resolved_root = root.resolve(strict=False)
        resolved_candidate = candidate.resolve(strict=False)
        return resolved_candidate.is_relative_to(resolved_root)
    except OSError:
        return False


def _iter_user_pack_candidates(user_dir: Path) -> list[tuple[str | None, Path]]:
    """按确定性顺序枚举用户目录下的候选风格包文件（子目录规范优先于扁平 JSON）。"""

    if not user_dir.is_dir():
        return []

    candidates: list[tuple[str | None, Path]] = []
    # 先扫描扁平 *.json（若存在），再扫描标准 <pack_id>/style_pack.json，确保标准目录优先
    for json_file in sorted(user_dir.glob("*.json")):
        if json_file.is_symlink() or json_file.is_file():
            candidates.append((None, json_file))
    for subdir in sorted(user_dir.iterdir()):
        if subdir.name.startswith("."):
            continue
        if subdir.is_symlink() and not _is_within_root(subdir, user_dir):
            # 保留越界符号链接条目交由 discover_style_packs 统一记录诊断并拦截
            candidates.append((subdir.name, subdir / "style_pack.json"))
            continue
        if not subdir.is_dir():
            continue
        pack_file = subdir / "style_pack.json"
        if pack_file.is_symlink() or pack_file.is_file():
            candidates.append((subdir.name, pack_file))
    return candidates


def last_discovery_diagnostics() -> list[dict[str, Any]]:
    """返回最近一次 discover_style_packs 扫描产生的诊断副本（非法包错误原因等）。"""

    return copy.deepcopy(_LAST_DISCOVERY_DIAGNOSTICS)


def discover_style_packs(
    user_packs_dir: Path | None = None,
    *,
    diagnostics: list[dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """扫描内置种子包与用户热插拔目录，返回 `{pack_id: pack_dict}`。

    - 内置目录：`src/cutpoint_lab/style_packs_builtin/*.json`
    - 用户目录：默认 `~/.talkcut/style-packs/<pack_id>/style_pack.json`（同 ID 覆盖内置种子）
    - 非法包（JSON 损坏、缺必填字段、含 `extends`、含密钥或审批态、符号链接逃逸）安全跳过并记录诊断。
    """

    packs: dict[str, dict[str, Any]] = {}
    local_diags: list[dict[str, Any]] = []

    def _record_error(path: Path, source: str, reason: str, errors: list[str] | None = None) -> None:
        entry: dict[str, Any] = {
            "source": source,
            "path": str(path),
            "reason": reason,
            "errors": list(errors or []),
        }
        local_diags.append(entry)
        if diagnostics is not None:
            diagnostics.append(copy.deepcopy(entry))
        logger.warning("跳过非法风格包 [%s] %s: %s", source, path, reason)

    def _ingest_file(
        path: Path,
        *,
        source: str,
        root_dir: Path,
        expected_dir_id: str | None = None,
    ) -> None:
        if not _is_within_root(path, root_dir):
            _record_error(
                path,
                source,
                "路径越出风格包根目录边界（禁止符号链接逃逸）",
                ["path: 越出风格包根目录边界"],
            )
            return
        if not path.is_file():
            _record_error(path, source, "风格包文件不存在或符号链接断裂")
            return
        try:
            raw = read_json(path)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            _record_error(path, source, f"JSON 读取/解析失败: {exc}")
            return

        errs = validate_style_pack(raw)
        if expected_dir_id is not None and isinstance(raw, Mapping):
            declared_id = raw.get("pack_id")
            if isinstance(declared_id, str) and declared_id != expected_dir_id:
                errs.append(
                    f"pack_id: 目录名 {expected_dir_id!r} 与文件内 pack_id {declared_id!r} 不一致"
                )
        if errs:
            _record_error(path, source, "; ".join(errs[:5]), errs)
            return

        normalized = _normalize_loaded_pack(raw)
        packs[normalized["pack_id"]] = normalized

    # 1. 扫描内置种子包
    if BUILTIN_STYLE_PACKS_DIR.is_dir():
        for builtin_file in sorted(BUILTIN_STYLE_PACKS_DIR.glob("*.json")):
            _ingest_file(builtin_file, source="builtin", root_dir=BUILTIN_STYLE_PACKS_DIR)

    # 2. 扫描用户热插拔目录（同 ID 覆盖内置）
    resolved_user_dir = _resolve_user_packs_dir(user_packs_dir)
    for expected_dir_id, user_file in _iter_user_pack_candidates(resolved_user_dir):
        _ingest_file(
            user_file,
            source="user",
            root_dir=resolved_user_dir,
            expected_dir_id=expected_dir_id,
        )

    _LAST_DISCOVERY_DIAGNOSTICS.clear()
    _LAST_DISCOVERY_DIAGNOSTICS.extend(local_diags)
    return packs


def list_style_packs(
    user_packs_dir: Path | None = None,
    *,
    diagnostics: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """按确定性展示顺序返回全部已发现的风格包列表（旗舰内置包置顶，随后其余内置包与用户包）。"""

    discovered = discover_style_packs(user_packs_dir=user_packs_dir, diagnostics=diagnostics)
    ordered_ids: list[str] = []
    seen: set[str] = set()
    for pid in BUILTIN_STYLE_PACK_IDS:
        if pid in discovered and pid not in seen:
            ordered_ids.append(pid)
            seen.add(pid)
    for pid in sorted(discovered):
        if pid not in seen:
            ordered_ids.append(pid)
            seen.add(pid)
    return [copy.deepcopy(discovered[pid]) for pid in ordered_ids]


def _find_explicit_pack_file(pack_id: str, user_dir: Path) -> tuple[str, Path] | None:
    """按优先级查找指定 pack_id 的物理文件（用户目录优先于内置目录），强制根目录边界校验。"""

    if not _PACK_ID_RE.fullmatch(pack_id):
        raise StylePackValidationError(
            f"pack_id {pack_id!r} 格式非法，必须为小写连字符 slug",
            errors=[f"pack_id: {pack_id!r} 格式非法"],
        )

    checks: list[tuple[str, Path, Path]] = [
        ("user", user_dir / pack_id / "style_pack.json", user_dir),
        ("user", user_dir / f"{pack_id}.json", user_dir),
        ("builtin", BUILTIN_STYLE_PACKS_DIR / f"{pack_id}.json", BUILTIN_STYLE_PACKS_DIR),
    ]
    for source, candidate, root_dir in checks:
        # 先检查符号链接自身或其父目录是否越界（在 stat 目标之前拦截）
        if os.path.lexists(candidate) or os.path.lexists(candidate.parent):
            if not _is_within_root(candidate, root_dir):
                raise StylePackValidationError(
                    f"风格包 {pack_id!r} ({source}) 路径越出根目录边界，已拒绝加载",
                    errors=[f"path: 风格包 {pack_id!r} 越出根目录边界"],
                )
        if _is_within_root(candidate, root_dir) and candidate.is_file():
            return (source, candidate)

    return None


def load_style_pack(
    pack_id: str,
    user_packs_dir: Path | None = None,
) -> dict[str, Any]:
    """加载单个风格包并执行严格校验（防路径越界、防继承、防密钥、防审批态、契约完整）。"""

    if not isinstance(pack_id, str) or not pack_id.strip():
        raise StylePackValidationError("pack_id 必须为非空字符串")
    cleaned_id = pack_id.strip()
    if not _PACK_ID_RE.fullmatch(cleaned_id):
        raise StylePackValidationError(
            f"pack_id {cleaned_id!r} 格式非法，必须为小写连字符 slug",
            errors=[f"pack_id: {cleaned_id!r} 格式非法"],
        )

    resolved_user_dir = _resolve_user_packs_dir(user_packs_dir)
    located = _find_explicit_pack_file(cleaned_id, resolved_user_dir)
    if located is not None:
        source, target_path = located
        try:
            raw = read_json(target_path)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            raise StylePackValidationError(
                f"风格包 {cleaned_id!r} ({source}) JSON 解析失败: {exc}",
                errors=[str(exc)],
            ) from exc

        errs = validate_style_pack(raw)
        if isinstance(raw, Mapping) and raw.get("pack_id") != cleaned_id:
            errs.append(f"pack_id: 请求 {cleaned_id!r} 与文件声明 {raw.get('pack_id')!r} 不一致")
        if errs:
            raise StylePackValidationError(
                f"风格包 {cleaned_id!r} 校验失败: {'; '.join(errs[:5])}",
                errors=errs,
            )
        return _normalize_loaded_pack(raw)

    # 兜底：若用户目录使用自定义文件名存放该 pack_id，则从已发现池查找
    discovered = discover_style_packs(user_packs_dir=resolved_user_dir)
    if cleaned_id in discovered:
        return copy.deepcopy(discovered[cleaned_id])

    raise StylePackNotFoundError(
        f"未找到风格包 {cleaned_id!r}，可用风格包: {sorted(discovered)}"
    )


# ============ Brand 兼容映射与 5 组人话微调 ============


def _extract_brand_axis(brand_profile: Mapping[str, Any] | None) -> dict[str, Any]:
    """从新旧 `brand_profile` 提取品牌身份轴（身份/色板/字体/水印/文案红线），保持三维正交解耦。"""

    base = default_brand_profile("default")
    if brand_profile is None:
        return {
            "brand_id": base["brand_id"],
            "display_name": base["display_name"],
            "identity": copy.deepcopy(base["identity"]),
            "palette": copy.deepcopy(base["palette"]),
            "typography": copy.deepcopy(base["typography"]),
            "watermark": copy.deepcopy(base["watermark"]),
            "copy_policy": copy.deepcopy(base["copy_policy"]),
            "legacy_compat_fields_ignored": [],
        }

    if not isinstance(brand_profile, Mapping):
        raise StylePackError("brand_profile 必须为映射对象 (dict)")

    assert_no_secrets(brand_profile)

    merged = deep_merge(base, brand_profile)
    # 识别旧版 brand_profile 中混装的非品牌轴字段，记录但不覆盖已选 Style Pack
    legacy_non_brand = [
        key
        for key in ("camera", "subtitle_style", "audio_defaults", "engines")
        if key in brand_profile
    ]

    return {
        "brand_id": str(merged.get("brand_id") or "default"),
        "display_name": str(merged.get("display_name") or merged.get("brand_id") or "default"),
        "identity": copy.deepcopy(merged["identity"]),
        "palette": copy.deepcopy(merged["palette"]),
        "typography": copy.deepcopy(merged["typography"]),
        "watermark": copy.deepcopy(merged["watermark"]),
        "copy_policy": copy.deepcopy(merged["copy_policy"]),
        "legacy_compat_fields_ignored": sorted(legacy_non_brand),
    }


def _apply_brand_safe_area_compat(
    visual: dict[str, Any],
    brand_profile: Mapping[str, Any] | None,
) -> None:
    """兼容旧版 `brand_profile.safe_zones.9x16`：仅在当前无安全区或显式缺省时安全换算，不破坏风格包安全区。"""

    if not isinstance(brand_profile, Mapping):
        return
    if "safe_area_9_16" in visual and isinstance(visual["safe_area_9_16"], Mapping):
        return
    safe_zones = brand_profile.get("safe_zones")
    if not isinstance(safe_zones, Mapping):
        return
    box = safe_zones.get("9x16")
    if not isinstance(box, Mapping):
        return
    w = box.get("width")
    h = box.get("height")
    if not (_is_number(w) and _is_number(h) and float(w) > 0 and float(h) > 0):
        return
    wf, hf = float(w), float(h)
    x_min = max(0.0, min(0.4, float(box.get("left_px", 0)) / wf))
    x_max = max(x_min + 0.1, min(1.0, 1.0 - float(box.get("right_px", 0)) / wf))
    y_min = max(0.0, min(0.4, float(box.get("top_px", 0)) / hf))
    y_max = max(y_min + 0.1, min(1.0, 1.0 - float(box.get("bottom_px", 0)) / hf))
    visual["safe_area_9_16"] = {
        "x_min": round(x_min, 4),
        "x_max": round(x_max, 4),
        "y_min": round(y_min, 4),
        "y_max": round(y_max, 4),
    }


def _normalize_tweaks(tweaks: Mapping[str, Any] | None) -> dict[str, dict[str, Any]]:
    """将 5 组人话微调（camera/text/audio/broll/pacing）归一化为标准 5 段覆盖字典。"""

    if tweaks is None:
        return {}
    if not isinstance(tweaks, Mapping):
        raise StylePackError("tweaks 必须为映射对象 (dict)")

    assert_no_secrets(tweaks)

    normalized: dict[str, dict[str, Any]] = {}
    for group, raw_cfg in tweaks.items():
        if group not in _VALID_TWEAK_GROUPS:
            raise StylePackError(
                f"tweaks 包含不支持的分组 {group!r}，允许: {sorted(_VALID_TWEAK_GROUPS)}"
            )
        if not isinstance(raw_cfg, Mapping):
            raise StylePackError(f"tweaks.{group} 必须为映射对象 (dict)")

        cfg = copy.deepcopy(dict(raw_cfg))
        if group in ("text", "visual"):
            target = normalized.setdefault("visual", {})
            density = cfg.pop("density", None)
            if isinstance(density, str) and density in _TEXT_DENSITY_PRESETS:
                target.update(_TEXT_DENSITY_PRESETS[density])
            header_timing = cfg.pop("header", None)
            if isinstance(header_timing, str) and header_timing in _TITLE_APPEAR_SECTIONS:
                target["title_appear_section"] = header_timing
            target.update(cfg)
        elif group == "camera":
            target = normalized.setdefault("camera", {})
            motion = cfg.pop("motion", None)
            if isinstance(motion, str) and motion in _CAMERA_MOTION_PRESETS:
                target.update(_CAMERA_MOTION_PRESETS[motion])
            target.update(cfg)
        elif group == "audio":
            target = normalized.setdefault("audio", {})
            style_preset = cfg.pop("style", None)
            if isinstance(style_preset, str) and style_preset in _AUDIO_STYLE_PRESETS:
                target.update(_AUDIO_STYLE_PRESETS[style_preset])
            bgm_style = cfg.pop("bgm_style", None)
            if isinstance(bgm_style, str) and bgm_style in _BGM_MODES:
                target["bgm_mode"] = bgm_style
            target.update(cfg)
        elif group == "broll":
            target = normalized.setdefault("broll", {})
            target.update(cfg)
        elif group == "pacing":
            target = normalized.setdefault("pacing", {})
            target.update(cfg)
        elif group in ("overlay", "typography", "motion"):
            target = normalized.setdefault(group, {})
            target.update(cfg)

    return normalized


# ============ Scene 硬护栏再锁与段落展开 ============


def _apply_scene_hard_guardrails(
    config: dict[str, dict[str, Any]],
    *,
    scene: str,
    picture_locked: bool,
) -> list[str]:
    """在所有软配置叠加完毕后，强制重新锁死不可突破的物理硬护栏。"""

    guardrails_applied: list[str] = []
    scene_spec = SCENE_FORMATS[scene]
    hard = scene_spec["hard_guardrails"]

    # 1. product-demo：强禁用人脸裁剪与居中大遮罩，防切/遮软件 UI
    if hard.get("disable_face_crop"):
        config["camera"]["face_crop_enabled"] = False
        config["camera"]["face_tracking_enabled"] = False
        guardrails_applied.append("product_demo_disable_face_crop")

    if hard.get("disable_center_mask"):
        config["visual"]["center_mask_enabled"] = False
        config["visual"]["scrim_enabled"] = False
        guardrails_applied.append("product_demo_disable_center_mask")

    # 2. picture_locked=True：多机位定剪锁画幅或启用 respect_picture_locked 时强锁零缩放
    respect_lock = bool(config["camera"].get("respect_picture_locked", True))
    if picture_locked and (hard.get("lock_zoom_when_picture_locked") or respect_lock):
        config["camera"]["picture_locked"] = True
        config["camera"]["jump_cut_zoom"] = False
        config["camera"]["zoom_scale"] = 1.0
        config["camera"]["face_crop_enabled"] = False
        guardrails_applied.append("picture_locked_zero_zoom")
    else:
        config["camera"]["picture_locked"] = bool(picture_locked)

    # 3. 音频出口物理真峰值硬限幅（绝不允许超过 -0.5 dBTP）
    tp = config["audio"].get("true_peak_dbtp", -1.0)
    if _is_number(tp) and float(tp) > -0.5:
        config["audio"]["true_peak_dbtp"] = -0.5
        guardrails_applied.append("audio_true_peak_clamped")

    return guardrails_applied


def _derive_section_defaults(
    base_config: dict[str, dict[str, Any]],
    section_name: str,
) -> dict[str, dict[str, Any]]:
    """根据平级默认参数推导 opening / body 两个段落的默认显隐与转场声状态。"""

    sec = copy.deepcopy(base_config)
    title_section = sec["visual"].get("title_appear_section", "opening")
    if title_section == "never":
        sec["visual"]["title_visible"] = False
    elif title_section == "body":
        sec["visual"]["title_visible"] = section_name == "body"
    else:
        sec["visual"]["title_visible"] = True

    pb_enabled = bool(sec["visual"].get("progress_bar_enabled", False))
    pb_section = sec["visual"].get("progress_bar_appear_section")
    if pb_section == "never":
        sec["visual"]["progress_bar_visible"] = False
    elif pb_section == "body":
        sec["visual"]["progress_bar_visible"] = pb_enabled and (section_name == "body")
    elif pb_section == "opening":
        sec["visual"]["progress_bar_visible"] = pb_enabled

    whoosh_scope = sec["audio"].get("transition_whoosh_scope", "opening_only")
    if whoosh_scope in ("all", "opening_and_chapter"):
        sec["audio"]["transition_whoosh_enabled"] = True
    elif whoosh_scope == "opening_only":
        sec["audio"]["transition_whoosh_enabled"] = section_name == "opening"
    else:
        sec["audio"]["transition_whoosh_enabled"] = False

    if section_name == "body":
        sec["pacing"]["transition"] = sec["pacing"].get("body_transition", "hard_cut")
    else:
        sec["pacing"]["transition"] = sec["pacing"].get("transition", "hard_cut")

    return sec


# ============ 单一确定性配置解析器 ============


def resolve_effective_plan(
    *,
    scene: str,
    pack_id: str | None = None,
    brand_profile: Mapping[str, Any] | None = None,
    tweaks: Mapping[str, Any] | None = None,
    picture_locked: bool = False,
    user_packs_dir: Path | None = None,
) -> dict[str, Any]:
    """纯函数单一确定性配置解析器，产出带 `plan_sha256` 指纹的 `effective_plan`。

    解析优先级：
    引擎安全保底 → Scene 物理护栏 → Style Pack `defaults` → Brand 身份映射
    → 5 组人话微调 `tweaks` → Scene 硬护栏再锁 → `sections: {opening, body}` 1 层展开。
    """

    if scene not in SCENE_FORMATS:
        raise ValueError(
            f"未知的 scene {scene!r}，允许范围: {sorted(SCENE_FORMATS)}"
        )

    scene_spec = SCENE_FORMATS[scene]
    resolved_pack_id = pack_id or scene_spec["default_pack_id"]
    style_pack = load_style_pack(resolved_pack_id, user_packs_dir=user_packs_dir)

    # Layer 1: 引擎安全保底
    merged: dict[str, dict[str, Any]] = copy.deepcopy(_ENGINE_SAFE_DEFAULTS)

    # Layer 2: Scene 物理基线
    merged = deep_merge(merged, scene_spec.get("defaults", {}))

    # Layer 3: Style Pack 平级 defaults
    pack_defaults = style_pack.get("defaults", {})
    merged = deep_merge(merged, pack_defaults)
    # 场景旧默认包仍带旧字号。迁移其隐式配置，同时保留主动声明字幕策略的风格包。
    default_pack_ids = {spec["default_pack_id"] for spec in SCENE_FORMATS.values()} | {DEFAULT_STYLE_PACK_ID}
    pack_typography = pack_defaults.get("typography")
    if resolved_pack_id in default_pack_ids and isinstance(pack_typography, Mapping):
        if "uniform_subtitle_lock" not in pack_typography:
            merged["typography"]["subtitle_size_9_16"] = _ENGINE_SAFE_DEFAULTS["typography"]["subtitle_size_9_16"]

    # Layer 4: Brand 身份轴映射（兼容旧 brand_profile，保持三维正交）
    brand_axis = _extract_brand_axis(brand_profile)
    _apply_brand_safe_area_compat(merged["visual"], brand_profile)

    # Layer 5: 5 组人话微调 tweaks
    normalized_tweaks = _normalize_tweaks(tweaks)
    if normalized_tweaks:
        merged = deep_merge(merged, normalized_tweaks)

    # Layer 6: Scene 硬护栏再锁
    guardrails_applied = _apply_scene_hard_guardrails(
        merged,
        scene=scene,
        picture_locked=picture_locked,
    )

    # Layer 7: 展开 1 层 opening / body 段落覆盖（先合 style_pack 段落覆盖，再覆本项目微调，最后锁硬护栏）
    raw_overrides = style_pack.get("section_overrides") or {}
    sections: dict[str, dict[str, Any]] = {}
    for sec_name in ("opening", "body"):
        sec_cfg = _derive_section_defaults(merged, sec_name)
        sec_override = raw_overrides.get(sec_name)
        if isinstance(sec_override, Mapping) and sec_override:
            sec_cfg = deep_merge(sec_cfg, sec_override)
        if normalized_tweaks:
            sec_cfg = deep_merge(sec_cfg, normalized_tweaks)
            if "title_appear_section" in normalized_tweaks.get("visual", {}):
                tas = sec_cfg["visual"]["title_appear_section"]
                sec_cfg["visual"]["title_visible"] = (
                    False if tas == "never" else (sec_name == "body" if tas == "body" else True)
                )
            if "transition_whoosh_scope" in normalized_tweaks.get("audio", {}):
                tws = sec_cfg["audio"]["transition_whoosh_scope"]
                sec_cfg["audio"]["transition_whoosh_enabled"] = (
                    True
                    if tws in ("all", "opening_and_chapter")
                    else (sec_name == "opening" if tws == "opening_only" else False)
                )
        _apply_scene_hard_guardrails(
            sec_cfg,
            scene=scene,
            picture_locked=picture_locked,
        )
        sections[sec_name] = sec_cfg

    plan: dict[str, Any] = {
        "schema": EFFECTIVE_PLAN_SCHEMA,
        "scene": scene,
        "pack_id": style_pack["pack_id"],
        "pack_version": style_pack["version"],
        "pack_name": style_pack["name"],
        "display_name": style_pack.get("display_name") or style_pack["name"],
        "preview_meta": copy.deepcopy(style_pack.get("preview_meta") or {}),
        "picture_locked": bool(picture_locked),
        "scene_compatible": scene in style_pack.get("compatible_scenes", []),
        "guardrails_applied": guardrails_applied,
        "visual": merged["visual"],
        "camera": merged["camera"],
        "audio": merged["audio"],
        "pacing": merged["pacing"],
        "broll": merged["broll"],
        "typography": merged["typography"],
        "overlay": merged["overlay"],
        "motion": merged["motion"],
        "brand": brand_axis,
        "tweaks_applied": normalized_tweaks,
        "sections": sections,
    }
    plan["plan_sha256"] = canonical_sha256(plan, strip_volatile=True)
    return plan


def get_emphasis_presets(
    plan_or_pack: Mapping[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """提取风格包或 effective_plan 中的声明式 `overlay.emphasis_presets`（自动合入内置两套基准模板）。"""

    merged: dict[str, dict[str, Any]] = copy.deepcopy(BUILTIN_EMPHASIS_PRESETS)
    if not isinstance(plan_or_pack, Mapping):
        return merged

    sources: list[Mapping[str, Any]] = []
    defaults_blk = plan_or_pack.get("defaults")
    if isinstance(defaults_blk, Mapping):
        sources.append(defaults_blk)
    sources.append(plan_or_pack)

    for src in sources:
        ov = src.get("overlay")
        if not isinstance(ov, Mapping):
            continue
        raw_presets = ov.get("emphasis_presets")
        if isinstance(raw_presets, Mapping):
            for pid, cfg in raw_presets.items():
                if isinstance(cfg, Mapping):
                    base = copy.deepcopy(merged.get(str(pid), {}))
                    merged[str(pid)] = deep_merge(base, dict(cfg))
    return merged


def compute_bgm_confirm_sha256(
    bgm_config: Mapping[str, Any] | None,
    project_dir: Path | None = None,
) -> tuple[str, dict[str, str]]:
    """单一真理源：计算 Gate 2 音乐确认锁哈希（规范化 bgm_config + 实际参混音频内容 SHA-256）。

    Studio (`studio/server.py`) 与渲染编排器 (`polish/orchestrator.py`) 共享此唯一实现，
    彻底消除单曲与多段曲目并存时的跨分支素材集合分歧：
    - `no_bgm=True` 或 `bgm_mode=="none"` -> `assets = {}`；
    - `bgm_segments` 非空 -> 仅对实际参混的 `bgm_segments[*].track_path` 计算内容 SHA-256；
    - 否则 -> 对单曲 `bgm_path` / `track_path` 计算内容 SHA-256。
    """

    cfg = copy.deepcopy(dict(bgm_config)) if isinstance(bgm_config, Mapping) else {}
    no_bgm = bool(cfg.get("no_bgm")) or str(cfg.get("bgm_mode") or "").strip().lower() == "none"
    asset_hashes: dict[str, str] = {}
    if not no_bgm:
        raw_paths: list[str] = []
        raw_segs = cfg.get("bgm_segments")
        if isinstance(raw_segs, Sequence) and not isinstance(raw_segs, (str, bytes)) and len(raw_segs) > 0:
            for seg in raw_segs:
                if isinstance(seg, Mapping):
                    tp = seg.get("track_path")
                    if isinstance(tp, str) and tp.strip():
                        raw_paths.append(tp.strip())
        else:
            for key in ("bgm_path", "track_path"):
                val = cfg.get(key)
                if isinstance(val, str) and val.strip():
                    raw_paths.append(val.strip())
                    break

        base_dir = Path(project_dir) if project_dir is not None else None
        for raw_p in sorted(set(raw_paths)):
            cand = Path(raw_p).expanduser()
            if not cand.is_absolute() and base_dir is not None:
                cand = base_dir / cand
            resolved = cand.resolve(strict=False)
            asset_hashes[str(resolved)] = file_sha256(resolved) if resolved.is_file() else "__missing__"

    digest = canonical_sha256({"bgm_config": cfg, "assets": asset_hashes}, strip_volatile=True)
    return digest, asset_hashes


__all__ = [
    "BUILTIN_EMPHASIS_PRESETS",
    "DEFAULT_STYLE_PACK_ID",
    "DEFAULT_USER_STYLE_PACKS_DIR",
    "EFFECTIVE_PLAN_SCHEMA",
    "SCENE_FORMATS",
    "STYLE_PACK_SCHEMA",
    "STYLE_PACK_SCHEMA_ALIASES",
    "StylePackError",
    "StylePackNotFoundError",
    "StylePackValidationError",
    "compute_bgm_confirm_sha256",
    "discover_style_packs",
    "get_emphasis_presets",
    "last_discovery_diagnostics",
    "list_style_packs",
    "load_style_pack",
    "resolve_effective_plan",
    "validate_style_pack",
]
