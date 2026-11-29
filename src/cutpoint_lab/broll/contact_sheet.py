from __future__ import annotations

import base64
from collections.abc import Callable, Mapping
import copy
from datetime import datetime, timezone
import hashlib
import html
import http.server
import json
import mimetypes
from pathlib import Path
import re
import threading
from typing import Any
from urllib.parse import unquote, urlparse

from ..contracts import (
    SCHEMA_BROLL_PLAN,
    atomic_write_json,
    canonical_sha256,
    file_sha256,
    validate_contract,
)
from ..studio.theme_assets import SVG_ICONS, inline_tokens_style_tag, load_svg_sprite
from .library import ALLOWED_MEDIA_EXTENSIONS, IMAGE_EXTENSIONS, probe_media_file
from .placement import compute_placement


MAX_HTTP_BODY_BYTES = 10 * 1024 * 1024  # 10 MB
_TOKEN_RE = re.compile(r"^[a-zA-Z0-9_-]{8,64}$")
_EXTERNAL_URL_RE = re.compile(r"^https?://", re.IGNORECASE)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class ContactSheetValidationError(ValueError):
    """选片锁定提交触发硬护栏或 Schema 校验失败。"""


# ============ 锁定校验与原子归档（前端+后端双端硬护栏） ============


def lock_broll_plan(
    base_plan: Mapping[str, Any],
    *,
    overrides: Mapping[str, Any] | None = None,
    contact_sheet_rel_path: str | None = None,
) -> dict[str, Any]:
    """将选片修改合并到 broll_plan，强制执行全部硬护栏并过 SCHEMA_BROLL_PLAN 校验后锁定。"""

    plan = copy.deepcopy(dict(base_plan))
    canvas = plan.get("canvas") if isinstance(plan.get("canvas"), Mapping) else {}
    canvas_w = int(canvas.get("width") or 1080)
    canvas_h = int(canvas.get("height") or 1920)
    constraints = plan.get("constraints") if isinstance(plan.get("constraints"), Mapping) else {}
    min_dur = int(constraints.get("min_duration_ms", 2000))
    max_dur = int(constraints.get("max_duration_ms", 6000))

    override_slots_by_id: dict[str, Mapping[str, Any]] = {}
    if isinstance(overrides, Mapping):
        raw_ov_slots = overrides.get("slots")
        if isinstance(raw_ov_slots, list):
            for s in raw_ov_slots:
                if isinstance(s, Mapping) and s.get("slot_id"):
                    override_slots_by_id[str(s["slot_id"])] = s

    locked_slots: list[dict[str, Any]] = []
    for raw_slot in plan.get("slots") or []:
        if not isinstance(raw_slot, Mapping):
            continue
        slot = copy.deepcopy(dict(raw_slot))
        slot_id = str(slot.get("slot_id") or "")
        ov = override_slots_by_id.get(slot_id)
        if ov is not None:
            if "enabled" in ov:
                slot["enabled"] = bool(ov["enabled"])
            if "start_ms" in ov and isinstance(ov["start_ms"], (int, float)) and not isinstance(ov["start_ms"], bool):
                slot["start_ms"] = int(ov["start_ms"])
            if "end_ms" in ov and isinstance(ov["end_ms"], (int, float)) and not isinstance(ov["end_ms"], bool):
                slot["end_ms"] = int(ov["end_ms"])
            if "duration_ms" in ov and "end_ms" not in ov and isinstance(ov["duration_ms"], (int, float)):
                slot["end_ms"] = int(slot["start_ms"]) + int(ov["duration_ms"])
            if "mode" in ov and isinstance(ov["mode"], str):
                slot["mode"] = ov["mode"]
            if "source_kind" in ov and isinstance(ov["source_kind"], str):
                slot["source_kind"] = ov["source_kind"]
            if "selected_candidate_id" in ov:
                slot["selected_candidate_id"] = ov["selected_candidate_id"]
            if isinstance(ov.get("candidates"), list):
                slot["candidates"] = copy.deepcopy(list(ov["candidates"]))
            if "research_note" in ov:
                slot["research_note"] = ov["research_note"]
            if "status" in ov and isinstance(ov["status"], str):
                slot["status"] = ov["status"]

        # 强制静音（零例外）
        slot["mute_audio"] = True
        slot["audio"] = {"mute_audio": True}

        start_ms = int(slot.get("start_ms", 0))
        end_ms = int(slot.get("end_ms", start_ms))
        dur_ms = end_ms - start_ms
        slot["duration_ms"] = dur_ms

        anchor = slot.get("anchor") if isinstance(slot.get("anchor"), Mapping) else {}
        trig_start = anchor.get("trigger_word_start_ms")

        if slot.get("enabled", True):
            if isinstance(trig_start, int) and not isinstance(trig_start, bool) and start_ms < trig_start:
                raise ContactSheetValidationError(
                    f"槽位 {slot_id} 触发词防抢拍违规：start_ms ({start_ms}) < trigger_word_start_ms ({trig_start})"
                )
            if dur_ms < min_dur or dur_ms > max_dur:
                raise ContactSheetValidationError(
                    f"槽位 {slot_id} 时长越界：{dur_ms}ms 不在允许范围 [{min_dur}, {max_dur}]ms 内"
                )
            if slot.get("mode") not in {"cover", "overlay", "split"}:
                raise ContactSheetValidationError(f"槽位 {slot_id} 铺放模式非法: {slot.get('mode')!r}")

            # 同步所选候选元数据与铺放重算
            selected_cand = None
            sel_id = slot.get("selected_candidate_id")
            for cand in slot.get("candidates") or []:
                if isinstance(cand, Mapping) and str(cand.get("candidate_id")) == str(sel_id):
                    selected_cand = cand
                    break
            if selected_cand is None and slot.get("candidates"):
                selected_cand = slot["candidates"][0]
                slot["selected_candidate_id"] = selected_cand.get("candidate_id")

            if isinstance(selected_cand, Mapping):
                asset_w = int(selected_cand.get("width") or canvas_w)
                asset_h = int(selected_cand.get("height") or canvas_h)
                mtype = str(selected_cand.get("media_type") or "video")
                if selected_cand.get("local_path"):
                    slot["local_path"] = selected_cand.get("local_path")
                if selected_cand.get("sha256"):
                    slot["sha256"] = selected_cand.get("sha256")
                placement = compute_placement(
                    str(slot["mode"]),
                    canvas_width=canvas_w,
                    canvas_height=canvas_h,
                    asset_width=asset_w,
                    asset_height=asset_h,
                    media_type=mtype,
                    source_kind=str(slot.get("source_kind") or "local"),
                    slot_start_ms=start_ms,
                    slot_end_ms=end_ms,
                    fade_ms=int(slot.get("fade_ms") or 180),
                )
                transition = placement.pop("transition")
                placement.pop("mute_audio", None)
                slot["mode"] = placement["mode"]
                slot["placement"] = placement
                slot["transition"] = transition
                slot["fade_ms"] = int(transition.get("in_ms", 180))
                slot["selected"] = {
                    **(dict(slot.get("selected") or {}) if isinstance(slot.get("selected"), Mapping) else {}),
                    "candidate_id": selected_cand.get("candidate_id"),
                    "provider": selected_cand.get("provider"),
                    "media_type": mtype,
                    "local_path": selected_cand.get("local_path"),
                    "sha256": selected_cand.get("sha256"),
                    "remote_id": selected_cand.get("remote_id"),
                    "remote_url": selected_cand.get("remote_url"),
                    "download_url": selected_cand.get("download_url"),
                    "download_location": selected_cand.get("download_location"),
                    "width": asset_w,
                    "height": asset_h,
                    "source_duration_ms": int(selected_cand.get("duration_ms") or dur_ms),
                    "motion": selected_cand.get("motion") or placement.get("ken_burns") or {"type": "none"},
                    "attribution": selected_cand.get("license"),
                }

        locked_slots.append(slot)

    now = _utc_now_iso()
    plan["schema_version"] = SCHEMA_BROLL_PLAN
    plan["slots"] = locked_slots
    plan["status"] = "locked"
    plan["locked_at"] = now
    plan["updated_at"] = now
    if contact_sheet_rel_path:
        plan["contact_sheet_rel_path"] = contact_sheet_rel_path
    review = dict(plan.get("review") or {}) if isinstance(plan.get("review"), Mapping) else {}
    review["human_review"] = "approved"
    review["locked_at"] = now
    if contact_sheet_rel_path:
        review["contact_sheet_path"] = contact_sheet_rel_path
    plan["review"] = review
    plan["plan_hash"] = canonical_sha256(locked_slots, strip_volatile=True)

    errors = validate_contract(plan, SCHEMA_BROLL_PLAN)
    if errors:
        raise ContactSheetValidationError("broll_plan.json 契约校验失败: " + "; ".join(errors))
    return plan


# ============ 零外链缩略图打包（内联 Base64 或受限白名单 Token） ============


def _make_placeholder_svg_data_uri(label: str, sublabel: str = "", accent: str = "#e5a84b") -> str:
    safe_l = html.escape(label[:26])
    safe_s = html.escape(sublabel[:34])
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="900" height="200" viewBox="0 0 900 200">'
        '<rect width="900" height="200" fill="#151412"/>'
        f'<rect x="14" y="14" width="272" height="172" rx="10" fill="#1c1a18" stroke="{accent}" stroke-opacity="0.45"/>'
        f'<rect x="314" y="14" width="272" height="172" rx="10" fill="#1c1a18" stroke="{accent}" stroke-opacity="0.75"/>'
        f'<rect x="614" y="14" width="272" height="172" rx="10" fill="#1c1a18" stroke="{accent}" stroke-opacity="0.45"/>'
        f'<text x="150" y="96" text-anchor="middle" fill="#f2ece3" font-family="sans-serif" font-size="16" font-weight="600">{safe_l}</text>'
        f'<text x="450" y="96" text-anchor="middle" fill="{accent}" font-family="sans-serif" font-size="18" font-weight="700">{safe_l}</text>'
        f'<text x="750" y="96" text-anchor="middle" fill="#f2ece3" font-family="sans-serif" font-size="16" font-weight="600">{safe_l}</text>'
        f'<text x="450" y="128" text-anchor="middle" fill="#c4bbb0" font-family="monospace" font-size="12">{safe_s}</text>'
        "</svg>"
    )
    b64 = base64.b64encode(svg.encode("utf-8")).decode("ascii")
    return f"data:image/svg+xml;base64,{b64}"


def _resolve_local_file(raw_path: str | None, search_roots: tuple[Path, ...]) -> Path | None:
    if not raw_path or _EXTERNAL_URL_RE.match(raw_path):
        return None
    p = Path(raw_path).expanduser()
    if p.is_absolute() and p.is_file():
        return p.resolve()
    for root in search_roots:
        cand = (root / raw_path).resolve()
        if cand.is_file():
            return cand
    return None


def _encode_image_data_uri(path: Path) -> str:
    mime, _ = mimetypes.guess_type(str(path))
    if not mime or not mime.startswith("image/"):
        mime = "image/jpeg"
    raw = path.read_bytes()
    b64 = base64.b64encode(raw).decode("ascii")
    return f"data:{mime};base64,{b64}"


def _prepare_embedded_plan(
    plan: Mapping[str, Any],
    *,
    serve_mode: bool,
    base_dir: Path | None,
    library_thumbs_dir: Path | None,
    thumb_registry: dict[str, Path] | None = None,
    preview_registry: dict[str, Path] | None = None,
    media_source_path: Path | None = None,
) -> dict[str, Any]:
    """剥离任何外链缩略图 URL，离线模式内联 Base64，联机模式注册白名单本地路由 token。"""

    roots_list: list[Path] = []
    if base_dir is not None:
        roots_list.append(base_dir)
    if library_thumbs_dir is not None:
        roots_list.append(library_thumbs_dir)
    roots = tuple(roots_list)

    embedded = copy.deepcopy(dict(plan))

    def _register_token(registry: dict[str, Path], file_path: Path, prefix: str) -> str:
        digest = hashlib.sha256(str(file_path).encode("utf-8")).hexdigest()[:16]
        token = f"{prefix}_{digest}"
        registry[token] = file_path
        return token

    media_audition_url: str | None = None
    if serve_mode and media_source_path is not None and media_source_path.is_file() and preview_registry is not None:
        tok = _register_token(preview_registry, media_source_path.resolve(), "src")
        media_audition_url = f"/media/preview/{tok}"

    for slot in embedded.get("slots") or []:
        if not isinstance(slot, dict):
            continue
        source_kind = str(slot.get("source_kind") or "local")
        for cand in slot.get("candidates") or []:
            if not isinstance(cand, dict):
                continue
            provider = str(cand.get("provider") or source_kind)
            raw_thumb = cand.get("preview_thumb_rel_path") or cand.get("thumb_path")
            resolved_thumb = _resolve_local_file(str(raw_thumb) if raw_thumb else None, roots)

            if resolved_thumb is not None:
                if serve_mode and thumb_registry is not None:
                    tok = _register_token(thumb_registry, resolved_thumb, "th")
                    cand["thumb_src"] = f"/media/thumb/{tok}"
                else:
                    cand["thumb_src"] = _encode_image_data_uri(resolved_thumb)
            else:
                # 严禁回退至任何 http(s):// 外链图；使用内联矢量占位卡片
                label = {
                    "graphic_overlay": "图解卡片",
                    "proof_capture": "Playwright 实证",
                }.get(provider, provider.upper())
                sub = str((cand.get("vlm_scores") or {}).get("brief_reason_zh") or cand.get("media_type") or "")
                cand["thumb_src"] = _make_placeholder_svg_data_uri(label, sub)

            # 绝不在渲染视图暴露外链缩略图字段
            if isinstance(cand.get("preview_thumb_rel_path"), str) and _EXTERNAL_URL_RE.match(
                cand["preview_thumb_rel_path"]
            ):
                cand["preview_thumb_rel_path"] = None

            # 联机模式注册本地视频静音预览
            raw_clip = cand.get("preview_clip_rel_path") or cand.get("local_path")
            resolved_clip = _resolve_local_file(str(raw_clip) if raw_clip else None, roots)
            if serve_mode and preview_registry is not None and resolved_clip is not None and cand.get("media_type") == "video":
                ctok = _register_token(preview_registry, resolved_clip, "pv")
                cand["preview_video_url"] = f"/media/preview/{ctok}"
            else:
                cand["preview_video_url"] = None

    return {
        "plan": embedded,
        "capabilities": {
            "serve_mode": bool(serve_mode),
            "media_audition_url": media_audition_url,
            "confirm_url": "/confirm" if serve_mode else None,
            "research_url": "/api/research" if serve_mode else None,
            "upload_local_url": "/api/upload-local" if serve_mode else None,
        },
    }


# ============ 单文件 HTML 渲染器（Broadcast Editorial × Tactile Studio） ============


_PAGE_CSS = """
* { box-sizing: border-box; }
html, body {
  margin: 0;
  padding: 0;
  background: var(--surface-1);
  color: var(--ink-1);
  font-family: var(--font-sans);
  font-size: var(--text-base);
  line-height: var(--leading-ui);
  -webkit-font-smoothing: antialiased;
}
button, input, select { font: inherit; color: inherit; }

/* Sticky Global Dashboard */
.cs-header {
  position: sticky;
  top: 0;
  z-index: var(--z-sticky);
  background: var(--surface-glass);
  backdrop-filter: blur(14px);
  -webkit-backdrop-filter: blur(14px);
  border-bottom: 1px solid var(--border-default);
}
.cs-header-inner {
  max-width: 1280px;
  margin: 0 auto;
  padding: 10px var(--sp-5);
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
}
.cs-brand {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
}
.cs-title {
  margin: 0;
  font-family: var(--font-display);
  font-size: var(--text-lg);
  font-weight: 600;
  letter-spacing: 0.01em;
}
.cs-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--sp-2);
  color: var(--ink-2);
  font-size: var(--text-sm);
}
.cs-cov-bar {
  width: 96px;
  height: 6px;
  border-radius: var(--r-pill);
  background: var(--surface-4);
  overflow: hidden;
  display: inline-block;
  vertical-align: middle;
}
.cs-cov-fill {
  height: 100%;
  background: var(--accent);
  transition: width var(--dur-med) var(--ease-out);
}
.cs-cov-fill.over { background: var(--warn); }
.cs-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--sp-2);
}

/* Storyboard Stream */
.cs-main {
  max-width: 1280px;
  margin: var(--sp-5) auto 112px;
  padding: 0 var(--sp-5);
  display: flex;
  flex-direction: column;
  gap: var(--sp-4);
}
.slot-card {
  background: var(--surface-2);
  border: 1px solid var(--border-default);
  border-radius: var(--r-md);
  box-shadow: var(--shadow-sm), var(--inner-sheen);
  overflow: hidden;
  transition: border-color var(--dur-fast) var(--ease-out), opacity var(--dur-fast) var(--ease-out);
}
.slot-card.is-skipped {
  opacity: 0.65;
  background: var(--surface-1);
}
.slot-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-2);
  padding: 10px var(--sp-4);
  background: var(--surface-3);
  border-bottom: 1px solid var(--border-subtle);
}
.slot-head-left {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--sp-2);
}
.slot-id {
  font-weight: 700;
  color: var(--accent);
  font-size: var(--text-sm);
}
.slot-body {
  display: grid;
  grid-template-columns: minmax(300px, 34%) minmax(0, 66%);
  gap: 0;
}
@media (max-width: 980px) {
  .slot-body { grid-template-columns: 1fr; }
}
.slot-left {
  padding: var(--sp-4);
  border-right: 1px solid var(--border-subtle);
  display: flex;
  flex-direction: column;
  gap: var(--sp-3);
}
@media (max-width: 980px) {
  .slot-left { border-right: 0; border-bottom: 1px solid var(--border-subtle); }
}
.spoken-box {
  background: var(--surface-1);
  border: 1px solid var(--border-subtle);
  border-radius: var(--r-sm);
  padding: var(--sp-3);
  font-size: var(--text-editorial);
  line-height: 1.65;
  color: var(--ink-1);
}
.trigger-hl {
  background: var(--accent);
  color: var(--ink-on-accent);
  padding: 1px 6px;
  border-radius: var(--r-xs);
  font-weight: 600;
}
.lock-note {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-2);
  margin-top: var(--sp-2);
  font-size: var(--text-xs);
  color: var(--ink-3);
}
.slider-row {
  display: flex;
  flex-direction: column;
  gap: 4px;
  font-size: var(--text-xs);
  color: var(--ink-2);
}
.slider-row-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
}
.slider-row input[type="range"] {
  width: 100%;
  accent-color: var(--accent);
  cursor: pointer;
}
.mode-pills {
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  gap: 6px;
}
.mode-pill {
  height: 28px;
  border-radius: var(--r-sm);
  border: 1px solid var(--border-default);
  background: var(--surface-3);
  color: var(--ink-2);
  font-size: var(--text-xs);
  font-weight: 500;
  cursor: pointer;
  transition: all var(--dur-fast) var(--ease-out);
}
.mode-pill.is-active {
  background: var(--accent-soft-strong);
  border-color: var(--accent-border);
  color: var(--accent);
  font-weight: 600;
}
.safe-preview-wrap {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  padding: var(--sp-2) var(--sp-3);
  background: var(--surface-1);
  border: 1px solid var(--border-subtle);
  border-radius: var(--r-sm);
}
.safe-svg {
  flex: none;
  border-radius: var(--r-xs);
  border: 1px solid var(--border-default);
  background: var(--surface-0);
}
.safe-legend {
  display: flex;
  flex-direction: column;
  gap: 3px;
  font-size: var(--text-xs);
  color: var(--ink-2);
}
.legend-dot {
  display: inline-block;
  width: 8px;
  height: 8px;
  border-radius: 2px;
  margin-right: 5px;
  vertical-align: middle;
}

/* Right Candidates Grid */
.slot-right {
  padding: var(--sp-4);
  display: flex;
  flex-direction: column;
  gap: var(--sp-3);
}
.gate-alert {
  padding: var(--sp-3);
  border-radius: var(--r-sm);
  border: 1px solid var(--danger-border);
  background: var(--danger-soft);
  color: var(--ink-1);
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
}
.gate-alert-title {
  display: flex;
  align-items: center;
  gap: 6px;
  color: var(--danger);
  font-weight: 600;
  font-size: var(--text-sm);
}
.cand-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: var(--sp-3);
}
@media (max-width: 720px) {
  .cand-grid { grid-template-columns: 1fr; }
}
.cand-card {
  position: relative;
  display: flex;
  flex-direction: column;
  border: 1.5px solid var(--border-default);
  border-radius: var(--r-sm);
  background: var(--surface-1);
  overflow: hidden;
  cursor: pointer;
  transition: border-color var(--dur-fast) var(--ease-out), transform var(--dur-fast) var(--ease-snap);
}
.cand-card:hover { border-color: var(--border-strong); }
.cand-card.is-selected {
  border-color: var(--accent);
  box-shadow: 0 0 0 1px var(--accent-border), var(--shadow-sm);
}
.cand-thumb-wrap {
  position: relative;
  width: 100%;
  aspect-ratio: 16 / 10;
  background-color: var(--surface-0);
  background-size: 300% 100%;
  background-position: 50% 0%;
  background-repeat: no-repeat;
  overflow: hidden;
}
.cand-frame-tag {
  position: absolute;
  top: 6px;
  left: 6px;
  padding: 1px 6px;
  border-radius: var(--r-xs);
  background: rgba(14, 13, 12, 0.78);
  color: #f2ece3;
  font-size: 10px;
}
.cand-selected-tag {
  position: absolute;
  top: 6px;
  right: 6px;
  padding: 2px 7px;
  border-radius: var(--r-pill);
  background: var(--accent);
  color: var(--ink-on-accent);
  font-size: 10px;
  font-weight: 700;
  display: inline-flex;
  align-items: center;
  gap: 3px;
}
.cand-frame-dots {
  position: absolute;
  bottom: 6px;
  left: 50%;
  transform: translateX(-50%);
  display: flex;
  gap: 4px;
}
.cand-frame-dot {
  width: 14px;
  height: 3px;
  border-radius: var(--r-pill);
  background: rgba(242, 236, 227, 0.32);
}
.cand-frame-dot.is-on { background: var(--accent); }
.cand-play-btn {
  position: absolute;
  right: 6px;
  bottom: 6px;
  width: 24px;
  height: 24px;
  border-radius: var(--r-pill);
  border: 1px solid rgba(242, 236, 227, 0.35);
  background: rgba(14, 13, 12, 0.78);
  color: #f2ece3;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
}
.cand-video {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  object-fit: cover;
  background: #000;
}
.cand-info {
  padding: var(--sp-2) var(--sp-3);
  display: flex;
  flex-direction: column;
  gap: 6px;
  flex: 1;
}
.cand-meta-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 4px;
  font-size: var(--text-xs);
}
.vlm-bars {
  display: grid;
  grid-template-columns: repeat(4, 1fr);
  gap: 4px;
}
.vlm-bar-item {
  display: flex;
  flex-direction: column;
  gap: 2px;
  font-size: 10px;
  color: var(--ink-3);
}
.vlm-track {
  height: 3px;
  border-radius: var(--r-pill);
  background: var(--surface-4);
  overflow: hidden;
}
.vlm-fill {
  height: 100%;
  background: var(--ok);
}
.cand-reason {
  font-size: var(--text-xs);
  color: var(--ink-2);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.slot-tools {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--sp-2);
  padding-top: var(--sp-2);
  border-top: 1px solid var(--border-subtle);
}
.inline-drawer {
  display: none;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--sp-2);
  padding: var(--sp-2) var(--sp-3);
  border-radius: var(--r-sm);
  background: var(--surface-3);
  border: 1px solid var(--border-default);
}
.inline-drawer.is-open { display: flex; }
.inline-input {
  flex: 1;
  min-width: 180px;
  height: 28px;
  padding: 0 10px;
  border-radius: var(--r-sm);
  border: 1px solid var(--border-default);
  background: var(--surface-1);
  color: var(--ink-1);
  font-size: var(--text-xs);
}

/* Floating Bottom Dock */
.cs-dock-wrap {
  position: fixed;
  left: 0;
  right: 0;
  bottom: 14px;
  z-index: var(--z-dock);
  pointer-events: none;
  padding: 0 var(--sp-4);
}
.cs-dock {
  pointer-events: auto;
  max-width: 1120px;
  margin: 0 auto;
  padding: 10px var(--sp-4);
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
}
.cs-toast {
  position: fixed;
  right: 20px;
  bottom: 84px;
  z-index: var(--z-toast);
  padding: 10px 14px;
  border-radius: var(--r-sm);
  background: var(--surface-3);
  border: 1px solid var(--border-strong);
  color: var(--ink-1);
  box-shadow: var(--shadow-md);
  font-size: var(--text-sm);
  opacity: 0;
  transform: translateY(8px);
  pointer-events: none;
  transition: opacity var(--dur-med) var(--ease-out), transform var(--dur-med) var(--ease-out);
}
.cs-toast.is-show { opacity: 1; transform: translateY(0); }
.cmd-bar {
  display: none;
  margin-top: 6px;
  padding: 6px 10px;
  border-radius: var(--r-sm);
  background: var(--surface-0);
  border: 1px solid var(--border-default);
  font-size: var(--text-xs);
  color: var(--accent);
}
.cmd-bar.is-show { display: block; }
"""


_PAGE_JS = r"""
(() => {
  const payload = JSON.parse(document.getElementById("broll-contact-sheet-data").textContent);
  const state = {
    plan: payload.plan,
    caps: payload.capabilities,
    theme: localStorage.getItem("talkcut.theme") || "dark",
    locked: payload.plan.status === "locked",
  };

  document.documentElement.setAttribute("data-theme", state.theme);

  const $ = (sel, root = document) => root.querySelector(sel);
  const esc = (s) => String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");

  function fmtTc(ms) {
    const v = Math.max(0, Math.round(Number(ms) || 0));
    const m = Math.floor(v / 60000);
    const s = Math.floor((v % 60000) / 1000);
    const cs = Math.floor((v % 1000) / 10);
    return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}.${String(cs).padStart(2, "0")}`;
  }

  function iconSvg(name, size = 14) {
    return `<svg class="icon" width="${size}" height="${size}" aria-hidden="true"><use href="#icon-${esc(name)}"/></svg>`;
  }

  let toastTimer = null;
  function showToast(msg) {
    const el = $("#csToast");
    el.textContent = msg;
    el.classList.add("is-show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.remove("is-show"), 2800);
  }

  function providerBadge(provider, mountId) {
    const map = {
      local_personal: ["badge-ok", "本地私房库"],
      local_team: ["badge-info", mountId ? `团队库 · ${mountId}` : "团队共享库"],
      pexels: ["badge-accent", "Pexels"],
      pixabay: ["badge-info", "Pixabay"],
      coverr: ["badge-accent", "Coverr"],
      unsplash: ["badge-retake", "Unsplash · KenBurns"],
      proof_capture: ["badge-accent", "Playwright 实证"],
      playwright: ["badge-accent", "Playwright 实证"],
      graphic_overlay: ["badge-retake", "图解卡片"],
    };
    const [cls, label] = map[provider] || ["", provider || "素材"];
    return `<span class="badge ${cls}">${esc(label)}</span>`;
  }

  function calcCropLoss(sw, sh, tw, th) {
    if (!sw || !sh || !tw || !th) return 0;
    const ar = sw / sh;
    const tar = tw / th;
    return Math.max(0, Math.min(1, 1 - Math.min(ar / tar, tar / ar)));
  }

  function renderSafeZoneSvg(slot) {
    const canvas = state.plan.canvas || { width: 1080, height: 1920 };
    const isPortrait = canvas.height > canvas.width;
    const svgW = isPortrait ? 54 : 112;
    const svgH = isPortrait ? 96 : 63;
    const placement = slot.placement || {};
    const face = placement.face_safe_box_norm || [0.22, 0.19, 0.56, 0.30];
    let rect = placement.rect_norm || { x: 0, y: 0, w: 1, h: 1 };
    if (slot.mode === "cover") {
      rect = { x: 0, y: 0, w: 1, h: 1 };
    } else if (slot.mode === "split") {
      rect = isPortrait ? { x: 0, y: 0.083, w: 1, h: 0.438 } : { x: 0, y: 0, w: 0.58, h: 1 };
    } else if (slot.mode === "overlay" && placement.overlay_box) {
      const ob = placement.overlay_box;
      rect = { x: ob.x_ratio, y: ob.y_ratio, w: ob.width_ratio, h: ob.height_ratio };
    }

    const r = (x, y, w, h) => `x="${(x * svgW).toFixed(1)}" y="${(y * svgH).toFixed(1)}" width="${(w * svgW).toFixed(1)}" height="${(h * svgH).toFixed(1)}"`;
    const uiRects = isPortrait
      ? `<rect ${r(0, 0, 1, 0.083)} fill="rgba(140,132,122,0.28)"/>
         <rect ${r(0, 0.865, 1, 0.135)} fill="rgba(140,132,122,0.28)"/>
         <rect ${r(0.87, 0.50, 0.13, 0.365)} fill="rgba(140,132,122,0.24)"/>
         <rect ${r(0.04, 0.77, 0.92, 0.09)} fill="none" stroke="rgba(242,236,227,0.35)" stroke-dasharray="2 2"/>`
      : `<rect ${r(0, 0, 1, 0.06)} fill="rgba(140,132,122,0.28)"/>
         <rect ${r(0, 0.85, 1, 0.15)} fill="rgba(140,132,122,0.28)"/>`;

    return `
      <svg class="safe-svg" width="${svgW}" height="${svgH}" viewBox="0 0 ${svgW} ${svgH}" aria-label="安全区预览">
        ${uiRects}
        <rect ${r(face[0], face[1], face[2], face[3])} fill="rgba(63,182,139,0.18)" stroke="#3fb68b" stroke-width="1.2" stroke-dasharray="3 2"/>
        <rect ${r(rect.x, rect.y, rect.w, rect.h)} fill="rgba(229,168,75,0.24)" stroke="#e5a84b" stroke-width="1.5"/>
      </svg>
    `;
  }

  function highlightTrigger(sentence, triggerWord) {
    if (!triggerWord) return esc(sentence);
    const idx = sentence.toLowerCase().indexOf(triggerWord.toLowerCase());
    if (idx < 0) return esc(sentence);
    const before = sentence.slice(0, idx);
    const mid = sentence.slice(idx, idx + triggerWord.length);
    const after = sentence.slice(idx + triggerWord.length);
    return `${esc(before)}<span class="trigger-hl">${esc(mid)}</span>${esc(after)}`;
  }

  function estimateDownloadMb(slots) {
    let total = 0;
    for (const s of slots) {
      if (!s.enabled) continue;
      if (s.source_kind === "stock") {
        const cand = (s.candidates || []).find((c) => c.candidate_id === s.selected_candidate_id) || (s.candidates || [])[0];
        if (cand && cand.media_type === "image") total += 1.2;
        else total += 12.0;
      }
    }
    return Math.round(total * 10) / 10;
  }

  function computeStats() {
    const slots = state.plan.slots || [];
    const enabled = slots.filter((s) => s.enabled);
    const totalDur = Math.max(1, (state.plan.canvas || {}).duration_ms || 1);
    const coveredMs = enabled.reduce((acc, s) => acc + Math.max(0, (s.end_ms || 0) - (s.start_ms || 0)), 0);
    const covPct = Math.round((coveredMs / totalDur) * 1000) / 10;
    const counts = { local: 0, stock: 0, proof: 0, graphic: 0 };
    for (const s of enabled) {
      if (counts[s.source_kind] !== undefined) counts[s.source_kind] += 1;
    }
    return {
      total: slots.length,
      enabledCount: enabled.length,
      covPct,
      capPct: Math.round(((state.plan.constraints || {}).coverage_cap || 0.4) * 100),
      counts,
      estMb: estimateDownloadMb(slots),
    };
  }

  // 音频试听器（--serve 模式 Range 206 精准区间停播）
  const auditionAudio = $("#auditionAudio");
  let auditionStopMs = null;
  function auditionRange(startMs, endMs) {
    if (!state.caps.media_audition_url) {
      showToast("离线模式暂不支持原句音频试听，请使用 pe broll review --serve --open");
      return;
    }
    if (auditionAudio.getAttribute("src") !== state.caps.media_audition_url) {
      auditionAudio.src = state.caps.media_audition_url;
    }
    auditionStopMs = endMs;
    auditionAudio.currentTime = Math.max(0, startMs / 1000);
    auditionAudio.play().catch(() => {});
  }
  if (auditionAudio) {
    auditionAudio.addEventListener("timeupdate", () => {
      if (auditionStopMs !== null && auditionAudio.currentTime * 1000 >= auditionStopMs) {
        auditionAudio.pause();
        auditionStopMs = null;
      }
    });
  }

  function renderDashboard() {
    const st = computeStats();
    const canvas = state.plan.canvas || { width: 1080, height: 1920, duration_ms: 0 };
    const orientLabel = canvas.height > canvas.width ? "9:16 竖屏" : "16:9 横屏";
    $("#dashMeta").innerHTML = `
      <span class="badge">${orientLabel} · <span class="tc">${fmtTc(canvas.duration_ms)}</span></span>
      <span class="badge badge-accent"><span class="num">${st.enabledCount}/${st.total}</span> 槽启用</span>
      <span>覆盖率 <strong class="num">${st.covPct}%</strong> / ${st.capPct}%
        <span class="cs-cov-bar"><span class="cs-cov-fill ${st.covPct > st.capPct ? "over" : ""}" style="width:${Math.min(100, (st.covPct / st.capPct) * 100)}%"></span></span>
      </span>
      <span class="badge badge-ok">本地 ${st.counts.local}</span>
      <span class="badge badge-info">在线 ${st.counts.stock}</span>
      <span class="badge badge-accent">实证 ${st.counts.proof}</span>
      <span class="badge badge-retake">图解 ${st.counts.graphic}</span>
      <span class="badge">预计下载 <span class="num">~${st.estMb} MB</span></span>
    `;
    $("#dockSummary").innerHTML = `
      已选 <strong class="num">${st.enabledCount}/${st.total}</strong> 槽 ·
      覆盖率 <strong class="num">${st.covPct}%</strong> ·
      预计高清下载 <strong class="num">${st.estMb} MB</strong>（本地/实证/图解免下载）
    `;
  }

  function renderVlmBars(vlm) {
    if (!vlm) return "";
    const dims = [
      ["相关", Number(vlm.relevance || 0)],
      ["干净", Number(vlm.cleanliness ?? (vlm.watermark_free ? 5 : 1))],
      ["避脸", Number(vlm.face_safety ?? (vlm.no_competing_face ? 5 : 1))],
      ["色调", Number(vlm.tone_harmony ?? vlm.color_harmony ?? 4)],
    ];
    return `<div class="vlm-bars">${dims
      .map(
        ([lbl, val]) => `
        <div class="vlm-bar-item">
          <span>${lbl} <span class="num">${val.toFixed(1)}</span></span>
          <div class="vlm-track"><div class="vlm-fill" style="width:${Math.min(100, Math.max(0, (val / 5) * 100))}%"></div></div>
        </div>`
      )
      .join("")}</div>`;
  }

  function renderSlotCard(slot, idx, prevEnabledEndMs) {
    const anchor = slot.anchor || {};
    const trigStart = Number(anchor.trigger_word_start_ms ?? slot.start_ms ?? 0);
    const durMs = Math.max(2000, Math.min(6000, (slot.end_ms || 0) - (slot.start_ms || 0)));
    const minGap = Number((state.plan.constraints || {}).min_interval_ms || 6000);
    const gapMs = prevEnabledEndMs !== null ? slot.start_ms - prevEnabledEndMs : null;
    const gapBadge =
      gapMs === null
        ? `<span class="badge badge-ok">首槽</span>`
        : gapMs >= minGap
        ? `<span class="badge badge-ok">间隔 <span class="num">${(gapMs / 1000).toFixed(1)}s</span></span>`
        : `<span class="badge badge-warn">间隔 <span class="num">${(gapMs / 1000).toFixed(1)}s</span> 偏密</span>`;

    if (!slot.enabled) {
      return `
        <article class="slot-card is-skipped" data-slot-id="${esc(slot.slot_id)}">
          <div class="slot-head">
            <div class="slot-head-left">
              <span class="slot-id tc">#${String(idx + 1).padStart(2, "0")} · ${esc(slot.slot_id)}</span>
              <span class="badge">已跳过</span>
              <span class="tc" style="color:var(--ink-3)">${fmtTc(slot.start_ms)} · 触发词「${esc(anchor.trigger_word || "")}」</span>
            </div>
            <button type="button" class="btn btn-sm" data-act="toggle-slot">${iconSvg("undo", 12)} 恢复本槽</button>
          </div>
        </article>`;
    }

    const canvas = state.plan.canvas || { width: 1080, height: 1920 };
    const selCand = (slot.candidates || []).find((c) => c.candidate_id === slot.selected_candidate_id) || (slot.candidates || [])[0];
    const cropLoss = selCand ? calcCropLoss(selCand.width, selCand.height, canvas.width, canvas.height) : 0;
    const cropWarnHtml =
      slot.mode === "cover" && cropLoss > 0.35
        ? `<div class="badge badge-warn">${iconSvg("alert-triangle", 12)} 裁切损失 <span class="num">${Math.round(cropLoss * 100)}%</span>，建议切 Overlay / Split 或模糊垫底</div>`
        : "";

    const offsetMax = 1500;
    const offsetVal = Math.max(0, Math.min(offsetMax, slot.start_ms - trigStart));
    const srtHint = state.plan.timing_precision === "srt_estimated" ? `<span class="badge">SRT 插值 +120ms 防抢拍</span>` : "";

    const gateHtml =
      slot.status === "blocked_by_gate"
        ? `
        <div class="gate-alert" data-blocked-gate="true">
          <div class="gate-alert-title">${iconSvg("shield-alert", 15)} 该目标网页存在人机验证或登录墙（已按合规红线中止抓取）</div>
          <div style="font-size:var(--text-xs);color:var(--ink-2)">原因：${esc(slot.blocked_reason || "HTTP 403/429 或 CAPTCHA/Turnstile 拦截")}</div>
          <div style="display:flex;gap:8px;flex-wrap:wrap">
            <button type="button" class="btn btn-sm" data-act="open-upload">${iconSvg("upload", 12)} 指定我手动截好的图</button>
            <button type="button" class="btn btn-sm" data-act="to-graphic">${iconSvg("layers", 12)} 改用图解卡</button>
          </div>
        </div>`
        : "";

    const candsHtml = (slot.candidates || [])
      .map((cand) => {
        const isSel = cand.candidate_id === slot.selected_candidate_id;
        const vlm = cand.vlm_scores || {};
        const candCrop = calcCropLoss(cand.width, cand.height, canvas.width, canvas.height);
        const unverifiedBadge =
          cand.vlm_verified === false
            ? `<span class="badge badge-warn">未经 VLM 复审 · 请人工目检</span>`
            : "";
        const kbBadge =
          cand.media_type === "image" && (cand.provider === "unsplash" || (cand.motion && cand.motion.type === "kenBurns"))
            ? `<span class="badge badge-retake">KenBurns 1.0→1.12×</span>`
            : "";
        const playBtn = cand.preview_video_url
          ? `<button type="button" class="cand-play-btn" data-act="play-cand" data-url="${esc(cand.preview_video_url)}" title="静音预览视频">${iconSvg("play", 11)}</button>`
          : "";
        return `
          <div class="cand-card ${isSel ? "is-selected" : ""}" data-cand-id="${esc(cand.candidate_id)}">
            <div class="cand-thumb-wrap" data-sprite="1" style="background-image:url('${esc(cand.thumb_src || "")}')">
              <span class="cand-frame-tag tc" data-frame-label>50%</span>
              ${isSel ? `<span class="cand-selected-tag">${iconSvg("check", 10)} 已选</span>` : ""}
              <div class="cand-frame-dots">
                <span class="cand-frame-dot" data-dot="0"></span>
                <span class="cand-frame-dot is-on" data-dot="1"></span>
                <span class="cand-frame-dot" data-dot="2"></span>
              </div>
              ${playBtn}
            </div>
            <div class="cand-info">
              <div class="cand-meta-row">
                ${providerBadge(cand.provider, cand.mount_id)}
                <span class="tc" style="color:var(--ink-3)">${esc(cand.width || 0)}×${esc(cand.height || 0)}${cand.duration_ms ? ` · ${(cand.duration_ms / 1000).toFixed(1)}s` : ""}</span>
              </div>
              <div class="cand-meta-row">
                ${candCrop > 0.35 && slot.mode === "cover" ? `<span class="badge badge-warn">裁切 ${Math.round(candCrop * 100)}%</span>` : ""}
                ${kbBadge}
                ${unverifiedBadge}
              </div>
              ${renderVlmBars(vlm)}
              <div class="cand-reason" title="${esc(vlm.brief_reason_zh || "")}">${esc(vlm.brief_reason_zh || "候选素材")}</div>
            </div>
          </div>`;
      })
      .join("");

    const defaultQuery = ((slot.search_query || {}).en_visual_queries || [])[0] || (slot.search_query || {}).zh_concept || "";
    const iouVal = Number((slot.placement || {}).face_iou || 0);

    return `
      <article class="slot-card" data-slot-id="${esc(slot.slot_id)}">
        <div class="slot-head">
          <div class="slot-head-left">
            <span class="slot-id tc">#${String(idx + 1).padStart(2, "0")} · ${esc(slot.slot_id)}</span>
            <span class="tc">${fmtTc(slot.start_ms)} → ${fmtTc(slot.end_ms)} · ${(durMs / 1000).toFixed(2)}s</span>
            ${gapBadge}
            ${srtHint}
          </div>
          <button type="button" class="btn btn-sm btn-ghost" data-act="toggle-slot">${iconSvg("x", 12)} 跳过本槽</button>
        </div>
        <div class="slot-body">
          <div class="slot-left">
            <div class="spoken-box">
              <div>${highlightTrigger(anchor.sentence_text || "", anchor.trigger_word || "")}</div>
              <div class="lock-note">
                <span class="tc">${iconSvg("lock", 12)} 触发词锁死 >= ${fmtTc(trigStart)}</span>
                ${state.caps.media_audition_url ? `<button type="button" class="btn btn-sm" data-act="audition">${iconSvg("volume", 12)} 听本句</button>` : ""}
              </div>
            </div>

            <div class="slider-row">
              <div class="slider-row-head">
                <span>入点偏移（绝不抢拍）</span>
                <span class="tc">+${(offsetVal / 1000).toFixed(2)}s (${fmtTc(slot.start_ms)})</span>
              </div>
              <input type="range" min="0" max="${offsetMax}" step="50" value="${offsetVal}" data-slider="offset" aria-label="入点偏移"/>
            </div>

            <div class="slider-row">
              <div class="slider-row-head">
                <span>展示时长（2.0s–6.0s 硬限）</span>
                <span class="tc">${(durMs / 1000).toFixed(2)}s</span>
              </div>
              <input type="range" min="2000" max="6000" step="100" value="${durMs}" data-slider="duration" aria-label="展示时长"/>
            </div>

            <div>
              <div style="font-size:var(--text-xs);color:var(--ink-2);margin-bottom:6px">铺放模式</div>
              <div class="mode-pills">
                ${["cover", "overlay", "split"]
                  .map(
                    (m) => `<button type="button" class="mode-pill ${slot.mode === m ? "is-active" : ""}" data-act="set-mode" data-mode="${m}">${
                      m === "cover" ? "Cover 全屏" : m === "overlay" ? "Overlay 悬浮" : "Split 分屏"
                    }</button>`
                  )
                  .join("")}
              </div>
            </div>
            ${cropWarnHtml}

            <div class="safe-preview-wrap">
              ${renderSafeZoneSvg(slot)}
              <div class="safe-legend">
                <div><span class="legend-dot" style="background:rgba(140,132,122,0.55)"></span>平台 UI 禁区</div>
                <div><span class="legend-dot" style="background:#3fb68b"></span>人脸安全盒</div>
                <div><span class="legend-dot" style="background:#e5a84b"></span>空镜落点 (<span class="tc">IoU=${iouVal.toFixed(2)}</span>)</div>
              </div>
            </div>
          </div>

          <div class="slot-right">
            ${gateHtml}
            <div class="cand-grid">${candsHtml || `<div style="color:var(--ink-3);font-size:var(--text-sm)">暂无候选素材，请改词重搜、指定本地文件或转为图解卡。</div>`}</div>
            <div class="slot-tools">
              <button type="button" class="btn btn-sm" data-act="open-research">${iconSvg("search", 12)} 换词重搜</button>
              <button type="button" class="btn btn-sm" data-act="to-graphic">${iconSvg("layers", 12)} 转为图解卡</button>
              <button type="button" class="btn btn-sm" data-act="open-upload">${iconSvg("folder", 12)} 指定本地文件</button>
            </div>
            <div class="inline-drawer" data-drawer="research">
              <input type="text" class="inline-input" data-input="research-q" value="${esc(defaultQuery)}" placeholder="输入具体英文视觉动作词或中文场景..."/>
              <button type="button" class="btn btn-sm btn-primary" data-act="run-research">检索 Top-3</button>
            </div>
            <div class="inline-drawer" data-drawer="upload">
              <input type="text" class="inline-input" data-input="local-path" placeholder="输入本机绝对路径（如 /path/to/clip.mp4 或截图 .png）"/>
              <button type="button" class="btn btn-sm btn-primary" data-act="run-upload">挂载本地素材</button>
            </div>
          </div>
        </div>
      </article>`;
  }

  function renderAll() {
    renderDashboard();
    const list = $("#slotStream");
    let prevEnd = null;
    list.innerHTML = (state.plan.slots || [])
      .map((slot, idx) => {
        const htmlStr = renderSlotCard(slot, idx, prevEnd);
        if (slot.enabled) prevEnd = slot.end_ms;
        return htmlStr;
      })
      .join("");
    bindSpriteHover();
  }

  // 纯 CSS/JS 15%/50%/85% 3 帧精灵悬停轮播 + 横向刮擦
  const spriteTimers = new WeakMap();
  function setSpriteFrame(el, frameIdx) {
    const pos = frameIdx === 0 ? "0% 0%" : frameIdx === 1 ? "50% 0%" : "100% 0%";
    const lbl = frameIdx === 0 ? "15%" : frameIdx === 1 ? "50%" : "85%";
    el.style.backgroundPosition = pos;
    const tag = el.querySelector("[data-frame-label]");
    if (tag) tag.textContent = lbl;
    el.querySelectorAll("[data-dot]").forEach((d, i) => d.classList.toggle("is-on", i === frameIdx));
  }

  function bindSpriteHover() {
    document.querySelectorAll("[data-sprite]").forEach((el) => {
      el.addEventListener("mouseenter", () => {
        let f = 0;
        setSpriteFrame(el, f);
        const id = setInterval(() => {
          f = (f + 1) % 3;
          setSpriteFrame(el, f);
        }, 650);
        spriteTimers.set(el, id);
      });
      el.addEventListener("mousemove", (ev) => {
        const rect = el.getBoundingClientRect();
        const ratio = Math.max(0, Math.min(0.999, (ev.clientX - rect.left) / Math.max(1, rect.width)));
        setSpriteFrame(el, Math.floor(ratio * 3));
      });
      el.addEventListener("mouseleave", () => {
        const id = spriteTimers.get(el);
        if (id) clearInterval(id);
        setSpriteFrame(el, 1);
      });
    });
  }

  function findSlot(slotId) {
    return (state.plan.slots || []).find((s) => s.slot_id === slotId);
  }

  // 事件委托
  $("#slotStream").addEventListener("click", async (ev) => {
    const cardEl = ev.target.closest("[data-slot-id]");
    if (!cardEl) return;
    const slot = findSlot(cardEl.dataset.slotId);
    if (!slot) return;

    const btn = ev.target.closest("[data-act]");
    if (btn) {
      const act = btn.dataset.act;
      if (act === "toggle-slot") {
        slot.enabled = !slot.enabled;
        renderAll();
        return;
      }
      if (act === "set-mode") {
        slot.mode = btn.dataset.mode;
        renderAll();
        return;
      }
      if (act === "audition") {
        auditionRange(slot.start_ms, slot.end_ms);
        return;
      }
      if (act === "open-research") {
        cardEl.querySelector('[data-drawer="research"]')?.classList.toggle("is-open");
        return;
      }
      if (act === "open-upload") {
        cardEl.querySelector('[data-drawer="upload"]')?.classList.toggle("is-open");
        return;
      }
      if (act === "to-graphic") {
        slot.source_kind = "graphic";
        slot.mode = "overlay";
        slot.status = "ready";
        slot.blocked_reason = null;
        const gid = `cand_graphic_manual_${slot.slot_id}`;
        slot.candidates = [{
          candidate_id: gid,
          provider: "graphic_overlay",
          media_type: "overlay_ref",
          width: (state.plan.canvas || {}).width || 1080,
          height: 420,
          duration_ms: slot.end_ms - slot.start_ms,
          thumb_src: "",
          vlm_verified: true,
          vlm_scores: { relevance: 4.8, cleanliness: 5.0, face_safety: 5.0, tone_harmony: 5.0, brief_reason_zh: "已人工切换为图解卡片" },
        }];
        slot.selected_candidate_id = gid;
        renderAll();
        showToast(`槽位 ${slot.slot_id} 已转为图解卡片`);
        return;
      }
      if (act === "run-research") {
        const q = cardEl.querySelector('[data-input="research-q"]')?.value?.trim() || "";
        if (!q) return;
        if (!state.caps.serve_mode || !state.caps.research_url) {
          slot.research_note = q;
          showToast("离线模式已记录重搜词，导出 JSON 后可回传重搜");
          return;
        }
        btn.disabled = true;
        try {
          const resp = await fetch(state.caps.research_url, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ slot_id: slot.slot_id, query: q }),
          });
          const data = await resp.json();
          if (data.ok && Array.isArray(data.candidates) && data.candidates.length) {
            slot.candidates = data.candidates;
            slot.selected_candidate_id = data.candidates[0].candidate_id;
            renderAll();
            showToast(`已刷新 ${slot.slot_id} 的 ${data.candidates.length} 条候选`);
          } else {
            showToast(data.error || "未找到新候选");
          }
        } catch (err) {
          showToast("重搜失败：" + err.message);
        } finally {
          btn.disabled = false;
        }
        return;
      }
      if (act === "run-upload") {
        const localPath = cardEl.querySelector('[data-input="local-path"]')?.value?.trim() || "";
        if (!localPath) return;
        if (!state.caps.serve_mode || !state.caps.upload_local_url) {
          showToast("离线模式请先通过 --serve 启动本地服务后再挂载本机文件");
          return;
        }
        btn.disabled = true;
        try {
          const resp = await fetch(state.caps.upload_local_url, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ slot_id: slot.slot_id, local_path: localPath }),
          });
          const data = await resp.json();
          if (data.ok && data.candidate) {
            slot.candidates = [data.candidate, ...(slot.candidates || [])].slice(0, 3);
            slot.selected_candidate_id = data.candidate.candidate_id;
            slot.source_kind = "local";
            slot.status = "ready";
            slot.blocked_reason = null;
            renderAll();
            showToast("已挂载本地素材：" + localPath);
          } else {
            showToast(data.error || "挂载本地素材失败");
          }
        } catch (err) {
          showToast("挂载失败：" + err.message);
        } finally {
          btn.disabled = false;
        }
        return;
      }
      if (act === "play-cand") {
        ev.stopPropagation();
        const wrap = btn.closest(".cand-thumb-wrap");
        const existing = wrap.querySelector("video.cand-video");
        if (existing) {
          existing.remove();
        } else {
          const v = document.createElement("video");
          v.className = "cand-video";
          v.src = btn.dataset.url;
          v.autoplay = true;
          v.muted = true;
          v.loop = true;
          v.playsInline = true;
          wrap.appendChild(v);
        }
        return;
      }
    }

    const candEl = ev.target.closest("[data-cand-id]");
    if (candEl) {
      slot.selected_candidate_id = candEl.dataset.candId;
      renderAll();
    }
  });

  $("#slotStream").addEventListener("input", (ev) => {
    const slider = ev.target.closest("[data-slider]");
    if (!slider) return;
    const cardEl = slider.closest("[data-slot-id]");
    const slot = findSlot(cardEl.dataset.slotId);
    if (!slot) return;
    const trigStart = Number((slot.anchor || {}).trigger_word_start_ms ?? slot.start_ms ?? 0);
    if (slider.dataset.slider === "offset") {
      const dur = Math.max(2000, Math.min(6000, slot.end_ms - slot.start_ms));
      slot.start_ms = Math.max(trigStart, trigStart + Number(slider.value));
      slot.end_ms = slot.start_ms + dur;
      slot.duration_ms = dur;
    } else if (slider.dataset.slider === "duration") {
      const dur = Math.max(2000, Math.min(6000, Number(slider.value)));
      slot.end_ms = slot.start_ms + dur;
      slot.duration_ms = dur;
    }
    renderAll();
  });

  // 全局快捷操作
  $("#btnTheme").addEventListener("click", () => {
    state.theme = state.theme === "dark" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", state.theme);
    localStorage.setItem("talkcut.theme", state.theme);
  });

  $("#btnTop1").addEventListener("click", () => {
    for (const s of state.plan.slots || []) {
      if ((s.candidates || []).length) {
        s.selected_candidate_id = s.candidates[0].candidate_id;
      }
    }
    renderAll();
    showToast("已全部采用 Top-1 候选");
  });

  $("#btnOfflineOnly").addEventListener("click", () => {
    for (const s of state.plan.slots || []) {
      if (s.source_kind === "stock") s.enabled = false;
    }
    renderAll();
    showToast("已跳过所有需外网下载的 Stock 槽位（0 MB 下载）");
  });

  async function confirmLock() {
    for (const s of state.plan.slots || []) {
      if (!s.enabled) continue;
      const trigStart = Number((s.anchor || {}).trigger_word_start_ms ?? 0);
      const dur = (s.end_ms || 0) - (s.start_ms || 0);
      if (s.start_ms < trigStart) {
        showToast(`槽位 ${s.slot_id} 违反防抢拍护栏，请修正入点`);
        return;
      }
      if (dur < 2000 || dur > 6000) {
        showToast(`槽位 ${s.slot_id} 时长须在 2.0s–6.0s 之间`);
        return;
      }
      s.mute_audio = true;
    }

    const lockedPayload = {
      ...state.plan,
      status: "locked",
      review: { ...(state.plan.review || {}), human_review: "approved", locked_at: new Date().toISOString() },
    };

    if (state.caps.serve_mode && state.caps.confirm_url) {
      const resp = await fetch(state.caps.confirm_url, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(lockedPayload),
      });
      const res = await resp.json();
      if (resp.ok && res.ok) {
        state.locked = true;
        showToast("方案已锁定，终端正在下载高清原片并飞轮沉淀本地库");
        document.querySelectorAll("[data-lock-btn]").forEach((b) => {
          b.disabled = true;
          b.textContent = "已锁定方案";
        });
      } else {
        showToast("锁定失败：" + (res.error || resp.status));
      }
      return;
    }

    // 纯离线单文件模式：下载锁定版 broll_plan.json
    const blob = new Blob([JSON.stringify(lockedPayload, null, 2) + "\n"], { type: "application/json" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = "broll_plan.json";
    a.click();
    URL.revokeObjectURL(a.href);
    const cmdBar = $("#offlineCmdBar");
    cmdBar.textContent = `pe broll lock ${state.plan.project_id} --from broll_plan.json`;
    cmdBar.classList.add("is-show");
    showToast("已导出锁定版 broll_plan.json，请运行下方命令回写锁定");
  }

  document.querySelectorAll("[data-lock-btn]").forEach((btn) => btn.addEventListener("click", confirmLock));
  renderAll();
})();
"""


def render_contact_sheet_html(
    plan: Mapping[str, Any],
    *,
    serve_mode: bool = False,
    base_dir: str | Path | None = None,
    library_thumbs_dir: str | Path | None = None,
    thumb_registry: dict[str, Path] | None = None,
    preview_registry: dict[str, Path] | None = None,
    media_source_path: str | Path | None = None,
    title: str | None = None,
) -> str:
    """渲染 Gate B 离线单文件 / 本地联机 Contact Sheet HTML（零外部 CDN、零盗链外图）。"""

    resolved_base = Path(base_dir).expanduser().resolve() if base_dir else None
    resolved_thumbs = Path(library_thumbs_dir).expanduser().resolve() if library_thumbs_dir else None
    resolved_media = Path(media_source_path).expanduser().resolve() if media_source_path else None

    embedded = _prepare_embedded_plan(
        plan,
        serve_mode=serve_mode,
        base_dir=resolved_base,
        library_thumbs_dir=resolved_thumbs,
        thumb_registry=thumb_registry,
        preview_registry=preview_registry,
        media_source_path=resolved_media,
    )
    embedded_json = json.dumps(embedded, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")

    page_title = title or f"空镜选片 Contact Sheet · {plan.get('project_id', 'project')}"
    used_icons = [
        "film",
        "lock",
        "volume",
        "play",
        "check",
        "check-circle",
        "x",
        "undo",
        "sun",
        "search",
        "layers",
        "folder",
        "upload",
        "shield-alert",
        "alert-triangle",
    ]
    # 校验全部图标均来自单一真相源 SVG_ICONS
    sprite = load_svg_sprite([name for name in used_icons if name in SVG_ICONS])
    tokens_style = inline_tokens_style_tag()

    return (
        "<!doctype html>\n"
        '<html lang="zh-CN" data-theme="dark">\n'
        "<head>\n"
        '  <meta charset="utf-8">\n'
        '  <meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"  <title>{html.escape(page_title)}</title>\n"
        f"  {tokens_style}\n"
        f"  <style>\n{_PAGE_CSS}\n  </style>\n"
        "</head>\n"
        "<body>\n"
        f"  {sprite}\n"
        '  <audio id="auditionAudio" preload="none"></audio>\n'
        '  <header class="cs-header">\n'
        '    <div class="cs-header-inner">\n'
        '      <div class="cs-brand">\n'
        '        <svg class="icon" width="18" height="18" aria-hidden="true"><use href="#icon-film"/></svg>\n'
        f'        <h1 class="cs-title">{html.escape(page_title)}</h1>\n'
        '        <div class="cs-meta" id="dashMeta"></div>\n'
        "      </div>\n"
        '      <div class="cs-actions">\n'
        '        <button type="button" class="btn btn-sm" id="btnTop1">全部采用 Top-1</button>\n'
        '        <button type="button" class="btn btn-sm" id="btnOfflineOnly">仅保离线源</button>\n'
        '        <button type="button" class="btn btn-sm btn-icon" id="btnTheme" title="切换暗/亮主题" aria-label="切换主题">\n'
        '          <svg class="icon" width="14" height="14" aria-hidden="true"><use href="#icon-sun"/></svg>\n'
        "        </button>\n"
        '        <button type="button" class="btn btn-sm btn-primary" data-lock-btn>\n'
        '          <svg class="icon" width="14" height="14" aria-hidden="true"><use href="#icon-check-circle"/></svg>\n'
        "          确认锁定方案\n"
        "        </button>\n"
        "      </div>\n"
        "    </div>\n"
        "  </header>\n"
        '  <main class="cs-main" id="slotStream"></main>\n'
        '  <div class="cs-dock-wrap">\n'
        '    <div class="cs-dock floating-dock">\n'
        "      <div>\n"
        '        <div id="dockSummary" style="font-size:var(--text-sm);color:var(--ink-2)"></div>\n'
        '        <div id="offlineCmdBar" class="cmd-bar tc"></div>\n'
        "      </div>\n"
        '      <button type="button" class="btn btn-primary" data-lock-btn>\n'
        '        <svg class="icon" width="15" height="15" aria-hidden="true"><use href="#icon-lock"/></svg>\n'
        "        确认锁定并导出 broll_plan.json\n"
        "      </button>\n"
        "    </div>\n"
        "  </div>\n"
        '  <div class="cs-toast" id="csToast" role="status" aria-live="polite"></div>\n'
        f'  <script id="broll-contact-sheet-data" type="application/json">{embedded_json}</script>\n'
        f"  <script>\n{_PAGE_JS}\n  </script>\n"
        "</body>\n"
        "</html>\n"
    )


# ============ 本地交互式确认 HTTP 服务器（--serve） ============


class BrollContactSheetServer:
    """Gate B 本地临时交互确认服务器（纯 stdlib ThreadingHTTPServer，白名单防穿越 + 10MB 限流 + Range 206）。"""

    def __init__(
        self,
        plan: Mapping[str, Any],
        plan_output_path: str | Path,
        *,
        base_dir: str | Path | None = None,
        library_thumbs_dir: str | Path | None = None,
        media_source_path: str | Path | None = None,
        research_handler: Callable[[str, str, list[str] | None], list[dict[str, Any]]] | None = None,
        upload_dir: str | Path | None = None,
    ) -> None:
        self._plan = copy.deepcopy(dict(plan))
        self._plan_output_path = Path(plan_output_path).expanduser().resolve()
        self._base_dir = Path(base_dir).expanduser().resolve() if base_dir else self._plan_output_path.parent
        self._library_thumbs_dir = Path(library_thumbs_dir).expanduser().resolve() if library_thumbs_dir else None
        self._media_source_path = Path(media_source_path).expanduser().resolve() if media_source_path else None
        self._research_handler = research_handler
        self._upload_dir = Path(upload_dir).expanduser().resolve() if upload_dir else (self._base_dir / "broll_assets" / "uploads")

        self._thumb_registry: dict[str, Path] = {}
        self._preview_registry: dict[str, Path] = {}
        self._lock = threading.Lock()
        self.confirmed = threading.Event()
        self.locked_plan: dict[str, Any] | None = None

        page_html = render_contact_sheet_html(
            self._plan,
            serve_mode=True,
            base_dir=self._base_dir,
            library_thumbs_dir=self._library_thumbs_dir,
            thumb_registry=self._thumb_registry,
            preview_registry=self._preview_registry,
            media_source_path=self._media_source_path,
        )
        self._page_bytes = page_html.encode("utf-8")

        owner = self

        class RequestHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                owner._handle_get(self)

            def do_POST(self) -> None:  # noqa: N802
                owner._handle_post(self)

            def log_message(self, _format: str, *_args: object) -> None:
                return

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RequestHandler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="pe-broll-contact-sheet",
            daemon=True,
        )

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/"

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    def wait_for_confirmation(self, timeout_sec: float = 1800.0) -> bool:
        return self.confirmed.wait(timeout=timeout_sec)

    def _register_file(self, registry: dict[str, Path], path: Path, prefix: str) -> str:
        digest = hashlib.sha256(str(path).encode("utf-8")).hexdigest()[:16]
        token = f"{prefix}_{digest}"
        with self._lock:
            registry[token] = path
        return token

    @staticmethod
    def _send_json(req: http.server.BaseHTTPRequestHandler, status: int, payload: Mapping[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req.send_response(status)
        req.send_header("Content-Type", "application/json; charset=utf-8")
        req.send_header("Content-Length", str(len(body)))
        req.end_headers()
        req.wfile.write(body)
        req.wfile.flush()

    def _read_json_body(self, req: http.server.BaseHTTPRequestHandler) -> tuple[dict[str, Any] | None, int | None, str | None]:
        raw_len = req.headers.get("Content-Length")
        try:
            length = int(raw_len) if raw_len is not None else -1
        except ValueError:
            length = -1
        if length < 0:
            return None, 411, "缺少有效 Content-Length"
        if length > MAX_HTTP_BODY_BYTES:
            return None, 413, "请求体超过 10MB 限制"
        raw = req.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None, 400, "请求体不是合法 JSON"
        if not isinstance(parsed, dict):
            return None, 400, "JSON 根节点必须为对象"
        return parsed, None, None

    def _handle_get(self, req: http.server.BaseHTTPRequestHandler) -> None:
        raw_path = urlparse(req.path).path
        decoded = unquote(raw_path)

        if decoded == "/":
            req.send_response(200)
            req.send_header("Content-Type", "text/html; charset=utf-8")
            req.send_header("Content-Length", str(len(self._page_bytes)))
            req.end_headers()
            req.wfile.write(self._page_bytes)
            return

        # 严格拦截路径穿越攻击（.., \, 嵌套斜杠）
        if ".." in decoded or "\\" in decoded or "%2e" in raw_path.lower():
            self._send_json(req, 403, {"ok": False, "error": "禁止路径穿越访问"})
            return

        if decoded.startswith("/media/thumb/"):
            token = decoded[len("/media/thumb/") :]
            if not _TOKEN_RE.match(token):
                self._send_json(req, 403, {"ok": False, "error": "非法缩略图 token"})
                return
            with self._lock:
                file_path = self._thumb_registry.get(token)
            if file_path is None or not file_path.is_file():
                self._send_json(req, 404, {"ok": False, "error": "缩略图不存在"})
                return
            self._serve_file_with_range(req, file_path)
            return

        if decoded.startswith("/media/preview/"):
            token = decoded[len("/media/preview/") :]
            if not _TOKEN_RE.match(token):
                self._send_json(req, 403, {"ok": False, "error": "非法预览 token"})
                return
            with self._lock:
                file_path = self._preview_registry.get(token)
            if file_path is None or not file_path.is_file():
                self._send_json(req, 404, {"ok": False, "error": "预览媒体不存在"})
                return
            self._serve_file_with_range(req, file_path)
            return

        self._send_json(req, 404, {"ok": False, "error": "Not Found"})

    @staticmethod
    def _serve_file_with_range(req: http.server.BaseHTTPRequestHandler, file_path: Path) -> None:
        total = file_path.stat().st_size
        ctype, _ = mimetypes.guess_type(str(file_path))
        content_type = ctype or "application/octet-stream"
        range_hdr = req.headers.get("Range")

        if range_hdr and range_hdr.startswith("bytes="):
            spec = range_hdr[len("bytes=") :].split(",", 1)[0].strip()
            parts = spec.split("-", 1)
            try:
                start = int(parts[0]) if parts[0] else 0
                end = int(parts[1]) if len(parts) > 1 and parts[1] else total - 1
            except ValueError:
                req.send_error(416)
                return
            if start < 0 or end >= total or start > end:
                req.send_error(416)
                return
            chunk_len = end - start + 1
            req.send_response(206)
            req.send_header("Content-Type", content_type)
            req.send_header("Accept-Ranges", "bytes")
            req.send_header("Content-Range", f"bytes {start}-{end}/{total}")
            req.send_header("Content-Length", str(chunk_len))
            req.end_headers()
            with open(file_path, "rb") as fh:
                fh.seek(start)
                req.wfile.write(fh.read(chunk_len))
            return

        req.send_response(200)
        req.send_header("Content-Type", content_type)
        req.send_header("Accept-Ranges", "bytes")
        req.send_header("Content-Length", str(total))
        req.end_headers()
        with open(file_path, "rb") as fh:
            while chunk := fh.read(65536):
                req.wfile.write(chunk)

    def _handle_post(self, req: http.server.BaseHTTPRequestHandler) -> None:
        path = urlparse(req.path).path
        body, err_status, err_msg = self._read_json_body(req)
        if err_status is not None or body is None:
            self._send_json(req, err_status or 400, {"ok": False, "error": err_msg or "Bad Request"})
            return

        if path == "/api/research":
            slot_id = str(body.get("slot_id") or "").strip()
            query = str(body.get("query") or "").strip()
            providers = body.get("providers") if isinstance(body.get("providers"), list) else None
            if not slot_id or not query:
                self._send_json(req, 400, {"ok": False, "error": "缺少 slot_id 或 query"})
                return
            if self._research_handler is None:
                self._send_json(req, 200, {"ok": True, "candidates": []})
                return
            try:
                raw_cands = self._research_handler(slot_id, query, providers)
            except Exception as exc:
                self._send_json(req, 500, {"ok": False, "error": str(exc)})
                return
            prepared: list[dict[str, Any]] = []
            for cand in raw_cands[:3]:
                item = copy.deepcopy(dict(cand))
                raw_t = item.get("preview_thumb_rel_path") or item.get("thumb_path")
                roots = tuple(p for p in (self._base_dir, self._library_thumbs_dir) if p is not None)
                resolved_t = _resolve_local_file(str(raw_t) if raw_t else None, roots)
                if resolved_t is not None:
                    tok = self._register_file(self._thumb_registry, resolved_t, "th")
                    item["thumb_src"] = f"/media/thumb/{tok}"
                else:
                    item["thumb_src"] = _make_placeholder_svg_data_uri(str(item.get("provider") or "STOCK"), query)
                prepared.append(item)
            self._send_json(req, 200, {"ok": True, "slot_id": slot_id, "candidates": prepared})
            return

        if path == "/api/upload-local":
            slot_id = str(body.get("slot_id") or "").strip()
            raw_local = str(body.get("local_path") or "").strip()
            if not slot_id or not raw_local:
                self._send_json(req, 400, {"ok": False, "error": "缺少 slot_id 或 local_path"})
                return
            src = Path(raw_local).expanduser().resolve()
            if not src.is_file():
                self._send_json(req, 404, {"ok": False, "error": f"本地文件不存在: {src}"})
                return
            if src.suffix.lower() not in ALLOWED_MEDIA_EXTENSIONS:
                self._send_json(req, 400, {"ok": False, "error": f"不支持的媒体后缀: {src.suffix}"})
                return
            sha = file_sha256(src)
            is_img = src.suffix.lower() in IMAGE_EXTENSIONS
            try:
                meta = probe_media_file(src)
                w, h, dur = meta.width, meta.height, meta.duration_ms
            except Exception:
                w, h, dur = 1080, 1920, 0

            thumb_src = _make_placeholder_svg_data_uri("本地上传", src.name)
            preview_video_url = None
            if is_img:
                tok = self._register_file(self._thumb_registry, src, "th")
                thumb_src = f"/media/thumb/{tok}"
            else:
                ptok = self._register_file(self._preview_registry, src, "pv")
                preview_video_url = f"/media/preview/{ptok}"

            candidate = {
                "candidate_id": f"cand_upload_{sha[:10]}",
                "provider": "local_personal",
                "media_type": "image" if is_img else "video",
                "local_path": str(src),
                "sha256": sha,
                "width": w,
                "height": h,
                "duration_ms": dur,
                "thumb_src": thumb_src,
                "preview_video_url": preview_video_url,
                "vlm_verified": True,
                "vlm_scores": {
                    "relevance": 5.0,
                    "cleanliness": 5.0,
                    "face_safety": 5.0,
                    "tone_harmony": 4.8,
                    "brief_reason_zh": f"用户手动指定本地文件：{src.name}",
                },
                "license": {"name": "User Local Asset", "attribution_required": False, "author": None, "source_url": None},
            }
            self._send_json(req, 200, {"ok": True, "candidate": candidate})
            return

        if path == "/confirm":
            with self._lock:
                if self.confirmed.is_set() and self.locked_plan is not None:
                    self._send_json(req, 200, {"ok": True, "status": "locked", "plan_hash": self.locked_plan["plan_hash"]})
                    return
                try:
                    locked = lock_broll_plan(self._plan, overrides=body)
                except ContactSheetValidationError as exc:
                    self._send_json(req, 400, {"ok": False, "error": str(exc)})
                    return
                try:
                    atomic_write_json(self._plan_output_path, locked)
                except OSError as exc:
                    self._send_json(req, 500, {"ok": False, "error": str(exc)})
                    return
                self.locked_plan = locked
                self.confirmed.set()
                self._send_json(
                    req,
                    200,
                    {
                        "ok": True,
                        "status": "locked",
                        "plan_path": str(self._plan_output_path),
                        "plan_hash": locked["plan_hash"],
                    },
                )
                threading.Thread(
                    target=self._server.shutdown,
                    name="pe-broll-contact-sheet-shutdown",
                    daemon=True,
                ).start()
            return

        self._send_json(req, 404, {"ok": False, "error": "Not Found"})


__all__ = [
    "BrollContactSheetServer",
    "ContactSheetValidationError",
    "MAX_HTTP_BODY_BYTES",
    "lock_broll_plan",
    "render_contact_sheet_html",
]
