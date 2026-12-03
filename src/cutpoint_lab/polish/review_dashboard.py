"""Gate 3 零服务离线单文件 HTML 批次验收看板（Broadcast Editorial × Tactile Studio）。

核心约束：
- 纯 Python stdlib，直接复用 `cutpoint_lab.studio.theme_assets.inline_tokens_style_tag()` 与 `SVG_ICONS`
- 零外部 CDN / 零外链图片 / 零构建链，双击 `file://.../index.html` 断网即开
- 支持 Dark/Light 双主题切换（`localStorage["talkcut.theme"]`）
- 主题分组列表 + 三画幅（3:4 / 4:3 / 16:9）封面墙画廊双模
- 视频播放器（540p 预览/原画瞬切 + 1×..2× 倍速 + Space/JKL）、可点击章节进度条、
  导播切镜轨（标红 `review_ranges`）与 B-roll 事件轨
- 关键词高亮同步滚动字幕 + 即时搜索
- 实拍抽样帧全屏灯箱 + 纯 SVG 9:16 平台安全区参考线叠加开关
- 四态硬隔离验收徽章（`machine_qc` / `semantic_review` / `copy_confirmation` 只读；
  `human_review` 永不预勾，仅人类勾选）
- `localStorage` 持久化 + 导出/回写 `talkcut.review_decisions/v1`（幂等更新 `polish_manifest.json`）
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import ExitStack
from datetime import datetime, timezone
import html
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any

from ..contracts import (
    SCHEMA_POLISH_MANIFEST,
    SCHEMA_REVIEW_DECISIONS,
    atomic_write_json,
    canonical_sha256,
    file_sha256,
    read_json,
    validate_contract,
)
from ..cut_resolver import cut_write_lock
from ..studio.theme_assets import SVG_ICONS, inline_tokens_style_tag, load_svg_sprite


_DASHBOARD_ICON_NAMES: tuple[str, ...] = (
    "sun",
    "moon",
    "download",
    "play",
    "pause",
    "check-circle",
    "check",
    "x",
    "shield-alert",
    "alert-triangle",
    "layers",
    "film",
    "eye",
    "search",
    "lock",
    "sliders",
    "chevron-down",
    "chevron-right",
    "sparkles",
)

_SLUG_RE = re.compile(r"[^a-zA-Z0-9_\-\u4e00-\u9fff]+")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _slugify(value: str, fallback: str = "item") -> str:
    cleaned = _SLUG_RE.sub("_", (value or "").strip()).strip("_")
    return (cleaned[:48] or fallback).lower()


def _safe_json_for_script(obj: Any) -> str:
    """将 JSON 安全内联进 `<script type="application/json">`，转义 `</` 防脚本提前闭合。"""

    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")


def _normalize_clip_entry(raw: Mapping[str, Any], index: int) -> dict[str, Any]:
    """将单条切片输入规范化为看板统一结构，强制执行四态硬隔离与 human_review 永不预勾。"""

    clip_id = str(raw.get("clip_id") or raw.get("cut_name") or f"clip_{index:02d}")
    project_id = str(raw.get("project_id") or "project")
    cut_name = str(raw.get("cut_name") or "default")
    theme = str(raw.get("theme") or "默认主题")
    title = str(raw.get("title") or clip_id)
    duration_ms = max(0, int(raw.get("duration_ms", 0) or 0))
    framing_tier = str(raw.get("framing_tier") or "center")
    aspect_ratio = str(raw.get("aspect_ratio") or "9x16")

    qc_in = raw.get("qc") if isinstance(raw.get("qc"), Mapping) else {}
    mqc = dict(qc_in.get("machine_qc") or {}) if isinstance(qc_in.get("machine_qc"), Mapping) else {}
    sqc = dict(qc_in.get("semantic_review") or {}) if isinstance(qc_in.get("semantic_review"), Mapping) else {}
    cqc = dict(qc_in.get("copy_confirmation") or {}) if isinstance(qc_in.get("copy_confirmation"), Mapping) else {}

    # 铁律：human_review 绝不由脚本预勾为 approved；仅当已有显式人类导入记录且成片 SHA 一致时才保留，否则强制 pending 且 4 项全 False
    clip_final_sha = str(raw.get("final_video_sha256") or "").strip().lower()
    raw_hqc = qc_in.get("human_review") if isinstance(qc_in.get("human_review"), Mapping) else {}
    raw_hqc_sha = str(raw_hqc.get("final_video_sha256") or raw_hqc.get("video_sha256") or "").strip().lower()
    sha_compatible = (not raw_hqc_sha) or (not clip_final_sha) or (raw_hqc_sha == clip_final_sha)
    imported_by_human = (
        bool(raw_hqc.get("decision_json_rel_path"))
        and bool(raw_hqc.get("reviewed_at"))
        and sha_compatible
    )
    if imported_by_human and raw_hqc.get("status") in {"pending", "approved", "changes_requested"}:
        h_status = str(raw_hqc["status"])
        raw_cl = raw_hqc.get("checklist") if isinstance(raw_hqc.get("checklist"), Mapping) else {}
        h_checklist = {
            "visual_clean": bool(raw_cl.get("visual_clean", False)),
            "audio_clean": bool(raw_cl.get("audio_clean", False)),
            "camera_natural": bool(raw_cl.get("camera_natural", False)),
            "copy_accurate": bool(raw_cl.get("copy_accurate", False)),
        }
        h_notes = str(raw_hqc.get("notes") or "")
        h_reviewed_at = raw_hqc.get("reviewed_at")
    else:
        h_status = "pending"
        h_checklist = {
            "visual_clean": False,
            "audio_clean": False,
            "camera_natural": False,
            "copy_accurate": False,
        }
        h_notes = ""
        h_reviewed_at = None

    mqc.setdefault("status", "pending")
    sqc.setdefault("status", "skipped")
    cqc.setdefault("status", "pending")

    hqc = {
        "status": h_status,
        "checklist": h_checklist,
        "notes": h_notes,
        "reviewed_at": h_reviewed_at,
    }

    # 规范化章节 / 字幕 / 导播 / B-roll / 封面 / 实拍帧
    chapters = [dict(c) for c in (raw.get("chapters") or []) if isinstance(c, Mapping)]
    segments = [dict(s) for s in (raw.get("segments") or []) if isinstance(s, Mapping)]
    highlight_keywords = [str(k).strip() for k in (raw.get("highlight_keywords") or []) if str(k).strip()]
    for q in raw.get("quotes") or []:
        if isinstance(q, Mapping):
            for kw in q.get("highlight_keywords") or q.get("keywords") or []:
                ks = str(kw).strip()
                if ks and ks not in highlight_keywords:
                    highlight_keywords.append(ks)

    camera_plan = dict(raw["camera_plan"]) if isinstance(raw.get("camera_plan"), Mapping) else None
    broll_plan = dict(raw["broll_plan"]) if isinstance(raw.get("broll_plan"), Mapping) else None

    covers_in = raw.get("covers") if isinstance(raw.get("covers"), Mapping) else {}
    covers = {
        "3x4": covers_in.get("3x4"),
        "4x3": covers_in.get("4x3"),
        "16x9": covers_in.get("16x9"),
    }
    frames = [dict(f) for f in (raw.get("frames") or []) if isinstance(f, Mapping)]

    return {
        "index": index,
        "clip_id": clip_id,
        "project_id": project_id,
        "cut_name": cut_name,
        "theme": theme,
        "title": title,
        "source_window": str(raw.get("source_window") or ""),
        "duration_ms": duration_ms,
        "framing_tier": framing_tier,
        "aspect_ratio": aspect_ratio,
        "video_rel_path": raw.get("video_rel_path") or "",
        "preview_rel_path": raw.get("preview_rel_path") or raw.get("video_rel_path") or "",
        "srt_rel_path": raw.get("srt_rel_path") or "",
        "final_video_sha256": str(raw.get("final_video_sha256") or ""),
        "covers": covers,
        "frames": frames,
        "chapters": chapters,
        "segments": segments,
        "highlight_keywords": highlight_keywords,
        "camera_plan": camera_plan,
        "broll_plan": broll_plan,
        "qc": {
            "machine_qc": mqc,
            "semantic_review": sqc,
            "copy_confirmation": cqc,
            "human_review": hqc,
        },
    }


def _dashboard_css() -> str:
    """Broadcast Editorial × Tactile Studio 离线看板专用布局与组件样式（全变量驱动，零 CDN）。"""

    return """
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
button, input, textarea, select {
  font: inherit;
  color: inherit;
}
button {
  cursor: pointer;
  border: 1px solid var(--border-default);
  background: var(--surface-3);
  color: var(--ink-1);
  border-radius: var(--r-sm);
  padding: 5px 10px;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  transition: background var(--dur-fast) var(--ease-out), border-color var(--dur-fast) var(--ease-out);
}
button:hover { background: var(--surface-4); border-color: var(--border-strong); }
button.is-primary {
  background: var(--accent);
  color: var(--ink-on-accent);
  border-color: var(--accent);
  font-weight: 600;
}
button.is-primary:hover { background: var(--accent-hover); border-color: var(--accent-hover); }
button.is-active {
  background: var(--accent-soft);
  color: var(--accent);
  border-color: var(--accent-border);
}
.ic { width: 15px; height: 15px; flex-shrink: 0; display: inline-block; }

/* 顶栏与统计带 */
.topbar {
  position: sticky;
  top: 0;
  z-index: var(--z-sticky);
  background: var(--surface-glass);
  backdrop-filter: blur(12px);
  border-bottom: 1px solid var(--border-default);
  padding: 10px 20px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  flex-wrap: wrap;
}
.brand-block { display: flex; align-items: baseline; gap: 12px; }
.brand-title {
  font-family: var(--font-display);
  font-size: var(--text-xl);
  font-weight: 700;
  letter-spacing: -0.01em;
  margin: 0;
}
.brand-sub { color: var(--ink-3); font-size: var(--text-sm); }
.top-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }

.stats-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(160px, 1fr));
  gap: 10px;
  padding: 12px 20px 8px;
  background: var(--surface-1);
}
.stat-card {
  background: var(--surface-2);
  border: 1px solid var(--border-subtle);
  border-radius: var(--r-md);
  padding: 10px 14px;
  box-shadow: var(--inner-sheen);
}
.stat-label { font-size: var(--text-xs); color: var(--ink-3); text-transform: uppercase; letter-spacing: 0.05em; }
.stat-value { font-size: var(--text-2xl); font-weight: 700; margin-top: 2px; line-height: 1.2; }
.stat-bar {
  margin-top: 6px;
  height: 4px;
  background: var(--surface-3);
  border-radius: var(--r-pill);
  overflow: hidden;
}
.stat-bar-fill { height: 100%; background: var(--accent); transition: width var(--dur-med) var(--ease-out); }

/* 筛选条 */
.filterbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 8px 20px 12px;
  border-bottom: 1px solid var(--border-subtle);
  flex-wrap: wrap;
}
.filter-pills, .view-switch { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.pill {
  border-radius: var(--r-pill);
  font-size: var(--text-sm);
  padding: 4px 11px;
  background: var(--surface-2);
}

/* 主两栏布局 */
.workspace {
  display: grid;
  grid-template-columns: 332px minmax(0, 1fr);
  min-height: calc(100vh - 186px);
}
.left-rail {
  border-right: 1px solid var(--border-default);
  background: var(--surface-2);
  overflow-y: auto;
  max-height: calc(100vh - 160px);
  padding: 12px;
}
.theme-group { margin-bottom: 14px; }
.theme-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: var(--text-sm);
  font-weight: 600;
  color: var(--ink-2);
  padding: 6px 8px;
  cursor: pointer;
  border-radius: var(--r-sm);
}
.theme-header:hover { background: var(--surface-3); }
.clip-item {
  border: 1px solid var(--border-subtle);
  border-left: 3px solid transparent;
  background: var(--surface-1);
  border-radius: var(--r-sm);
  padding: 9px 10px;
  margin-top: 6px;
  cursor: pointer;
  transition: border-color var(--dur-fast) var(--ease-out), background var(--dur-fast) var(--ease-out);
}
.clip-item:hover { background: var(--surface-3); }
.clip-item.is-selected {
  border-left-color: var(--accent);
  border-color: var(--accent-border);
  background: var(--surface-3);
}
.clip-item-title { font-size: var(--text-base); font-weight: 600; color: var(--ink-1); }
.clip-item-meta {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-top: 5px;
  font-size: var(--text-xs);
  color: var(--ink-3);
}
.tier-tag {
  background: var(--surface-4);
  color: var(--ink-2);
  padding: 1px 6px;
  border-radius: var(--r-xs);
  font-family: var(--font-mono);
}
.four-dots { display: inline-flex; align-items: center; gap: 4px; }
.dot { width: 7px; height: 7px; border-radius: 50%; display: inline-block; }
.dot-ok { background: var(--ok); }
.dot-warn { background: var(--warn); }
.dot-fail { background: var(--danger); }
.dot-pending { background: var(--ink-4); }

/* 右侧深度验收台 */
.stage {
  padding: 16px 22px 40px;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 16px;
}

/* 四态硬隔离验收条 */
.qc-strip {
  background: var(--surface-2);
  border: 1px solid var(--border-default);
  border-radius: var(--r-md);
  padding: 12px 14px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.qc-readonly-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.state-badge {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 4px 10px;
  border-radius: var(--r-sm);
  font-size: var(--text-xs);
  font-weight: 600;
  border: 1px solid var(--border-default);
  background: var(--surface-3);
}
.state-ok { color: var(--ok); background: var(--ok-soft); border-color: var(--ok-border); }
.state-warn { color: var(--warn); background: var(--warn-soft); border-color: var(--warn-border); }
.state-fail { color: var(--danger); background: var(--danger-soft); border-color: var(--danger-border); }
.state-pending { color: var(--ink-3); background: var(--surface-3); border-color: var(--border-default); }
.qc-detail-drawer {
  display: none;
  background: var(--surface-1);
  border: 1px solid var(--border-subtle);
  border-radius: var(--r-sm);
  padding: 10px 12px;
  font-size: var(--text-sm);
  color: var(--ink-2);
}
.qc-detail-drawer.is-open { display: block; }

/* 人类验收独立加框区 */
.human-box {
  border: 1.5px dashed var(--border-strong);
  border-radius: var(--r-md);
  padding: 10px 12px;
  background: var(--surface-1);
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.human-box.status-approved { border-style: solid; border-color: var(--ok-border); background: var(--ok-soft); }
.human-box.status-changes_requested { border-style: solid; border-color: var(--danger-border); background: var(--danger-soft); }
.human-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}
.seg-group { display: inline-flex; gap: 4px; }
.seg-btn { font-size: var(--text-sm); padding: 4px 10px; }
.seg-btn.is-approved { background: var(--ok); color: var(--ink-on-accent); border-color: var(--ok); }
.seg-btn.is-changes { background: var(--danger); color: #fff; border-color: var(--danger); }
.seg-btn.is-pending { background: var(--surface-4); border-color: var(--border-strong); }
.checklist-row { display: flex; gap: 14px; flex-wrap: wrap; font-size: var(--text-sm); }
.checklist-row label { display: inline-flex; align-items: center; gap: 6px; cursor: pointer; }
.checklist-hint { font-size: var(--text-xs); color: var(--accent); display: none; align-items: center; gap: 8px; }
.checklist-hint.is-visible { display: inline-flex; }

/* 播放器 + 字幕双栏 */
.media-grid {
  display: grid;
  grid-template-columns: minmax(320px, 440px) minmax(280px, 1fr);
  gap: 16px;
  align-items: start;
}
.player-card, .subtitle-card, .section-card {
  background: var(--surface-2);
  border: 1px solid var(--border-default);
  border-radius: var(--r-md);
  padding: 12px;
}
.player-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 8px;
  flex-wrap: wrap;
}
.video-stage {
  background: var(--surface-0);
  border-radius: var(--r-sm);
  overflow: hidden;
  display: flex;
  align-items: center;
  justify-content: center;
  max-height: 440px;
}
.video-stage video {
  width: 100%;
  max-height: 440px;
  display: block;
  background: #000;
}
.player-controls {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-top: 8px;
  flex-wrap: wrap;
  font-size: var(--text-sm);
}

/* 章节条 / 导播切镜轨 / B-roll 轨 */
.tracks-stack { margin-top: 10px; display: flex; flex-direction: column; gap: 7px; }
.track-row { display: flex; flex-direction: column; gap: 3px; }
.track-label { font-size: var(--text-xs); color: var(--ink-3); display: flex; justify-content: space-between; }
.chapter-bar {
  display: flex;
  gap: 3px;
  width: 100%;
  height: 26px;
}
.chapter-seg {
  position: relative;
  background: var(--surface-3);
  border: 1px solid var(--border-subtle);
  border-radius: var(--r-xs);
  overflow: hidden;
  cursor: pointer;
  min-width: 18px;
  display: flex;
  align-items: center;
  padding: 0 6px;
  font-size: var(--text-xs);
  color: var(--ink-2);
  white-space: nowrap;
  text-overflow: ellipsis;
}
.chapter-seg .fill {
  position: absolute;
  left: 0; top: 0; bottom: 0;
  background: var(--accent-soft-strong);
  pointer-events: none;
}
.chapter-seg.is-active { border-color: var(--accent-border); color: var(--ink-1); }
.chapter-seg span { position: relative; z-index: 1; overflow: hidden; text-overflow: ellipsis; }

.timeline-track {
  position: relative;
  height: 18px;
  background: var(--surface-1);
  border: 1px solid var(--border-subtle);
  border-radius: var(--r-xs);
  overflow: hidden;
}
.track-block {
  position: absolute;
  top: 0; bottom: 0;
  cursor: pointer;
  font-size: 10px;
  display: flex;
  align-items: center;
  padding: 0 4px;
  overflow: hidden;
  white-space: nowrap;
  color: var(--ink-1);
  border-right: 1px solid var(--surface-0);
}
.cam-wide { background: var(--surface-4); color: var(--ink-2); }
.cam-spk-0 { background: rgba(229, 168, 75, 0.36); }
.cam-spk-1 { background: rgba(92, 168, 200, 0.36); }
.cam-spk-2 { background: rgba(123, 182, 125, 0.36); }
.cam-warn {
  background: repeating-linear-gradient(
    -45deg,
    rgba(224, 90, 79, 0.55),
    rgba(224, 90, 79, 0.55) 4px,
    rgba(224, 90, 79, 0.20) 4px,
    rgba(224, 90, 79, 0.20) 8px
  );
  border: 1px solid var(--danger);
  z-index: 3;
}
.broll-cover { background: var(--info-soft); border: 1px solid var(--info-border); }
.broll-overlay { background: var(--accent-soft); border: 1px dashed var(--accent-border); }
.broll-split { background: var(--ok-soft); border: 1px solid var(--ok-border); }
.track-note { font-size: var(--text-xs); color: var(--warn); min-height: 16px; }

/* 同步字幕流 */
.subtitle-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 8px;
}
.search-box {
  background: var(--surface-1);
  border: 1px solid var(--border-default);
  border-radius: var(--r-sm);
  padding: 4px 8px;
  font-size: var(--text-sm);
  width: 180px;
}
.subtitle-list {
  max-height: 460px;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.sub-row {
  display: grid;
  grid-template-columns: 58px 1fr;
  gap: 8px;
  padding: 6px 8px;
  border-radius: var(--r-xs);
  cursor: pointer;
  border-left: 2px solid transparent;
  font-size: var(--text-editorial);
  line-height: 1.65;
}
.sub-row:hover { background: var(--surface-3); }
.sub-row.is-active { background: var(--accent-soft); border-left-color: var(--accent); }
.sub-tc { font-size: var(--text-xs); color: var(--ink-3); padding-top: 4px; }
mark.kw {
  background: var(--accent-soft-strong);
  color: var(--accent);
  padding: 0 3px;
  border-radius: 3px;
  font-weight: 600;
}

/* 封面与实拍帧条带 */
.frames-strip {
  display: flex;
  gap: 10px;
  overflow-x: auto;
  padding-bottom: 4px;
}
.frame-card {
  flex: 0 0 154px;
  background: var(--surface-1);
  border: 1px solid var(--border-default);
  border-radius: var(--r-sm);
  overflow: hidden;
  cursor: pointer;
}
.frame-card.is-warn { border-color: var(--danger-border); }
.frame-card img {
  width: 100%;
  height: 104px;
  object-fit: cover;
  display: block;
  background: var(--surface-0);
}
.frame-cap {
  padding: 5px 7px;
  font-size: var(--text-xs);
  color: var(--ink-2);
  display: flex;
  justify-content: space-between;
  gap: 4px;
}

/* 批注区 */
.notes-row { display: flex; gap: 8px; align-items: flex-start; }
.notes-row textarea {
  flex: 1;
  min-height: 64px;
  background: var(--surface-1);
  border: 1px solid var(--border-default);
  border-radius: var(--r-sm);
  padding: 8px 10px;
  resize: vertical;
}

/* 封面墙画廊模式 */
.gallery-view { display: none; padding: 18px 22px 40px; }
.gallery-view.is-active { display: block; }
.workspace.is-hidden { display: none; }
.gallery-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 14px;
  gap: 10px;
  flex-wrap: wrap;
}
.gallery-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(240px, 1fr));
  gap: 16px;
}
.gallery-card {
  background: var(--surface-2);
  border: 1px solid var(--border-default);
  border-radius: var(--r-md);
  overflow: hidden;
  cursor: pointer;
}
.gallery-card:hover { border-color: var(--accent-border); }
.gallery-img-wrap {
  background: var(--surface-0);
  display: flex;
  align-items: center;
  justify-content: center;
  aspect-ratio: 3 / 4;
  overflow: hidden;
}
.gallery-img-wrap.aspect-4x3 { aspect-ratio: 4 / 3; }
.gallery-img-wrap.aspect-16x9 { aspect-ratio: 16 / 9; }
.gallery-img-wrap img { width: 100%; height: 100%; object-fit: cover; }
.gallery-meta { padding: 10px 12px; }

/* 灯箱 + 9:16 平台安全区参考线 */
.lightbox {
  position: fixed;
  inset: 0;
  z-index: var(--z-lightbox);
  background: var(--backdrop-scrim);
  display: none;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  padding: 20px;
}
.lightbox.is-open { display: flex; }
.lightbox-bar {
  width: min(980px, 94vw);
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 10px;
  gap: 10px;
}
.lightbox-stage {
  position: relative;
  max-width: 92vw;
  max-height: 82vh;
  display: inline-flex;
  align-items: center;
  justify-content: center;
}
.lightbox-stage img {
  max-width: 92vw;
  max-height: 82vh;
  border-radius: var(--r-sm);
  display: block;
}
.safezone-svg {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  pointer-events: none;
  display: none;
}
.safezone-svg.is-visible { display: block; }

.toast {
  position: fixed;
  bottom: 20px;
  right: 20px;
  z-index: var(--z-toast);
  background: var(--surface-3);
  border: 1px solid var(--accent-border);
  border-radius: var(--r-md);
  padding: 10px 14px;
  box-shadow: var(--shadow-md);
  display: none;
  max-width: 520px;
  font-size: var(--text-sm);
}
.toast.is-open { display: block; }

@media (max-width: 1100px) {
  .workspace { grid-template-columns: 1fr; }
  .left-rail { max-height: 280px; border-right: none; border-bottom: 1px solid var(--border-default); }
  .media-grid { grid-template-columns: 1fr; }
  .stats-grid { grid-template-columns: repeat(2, 1fr); }
}
""".strip()


def _dashboard_js() -> str:
    """零依赖 Vanilla ES2022 交互脚本：四态分离、localStorage、导出 review_decisions/v1、安全区灯箱。"""

    return r"""
(() => {
  const manifestEl = document.getElementById("batch-manifest");
  const manifest = JSON.parse(manifestEl.textContent || "{}");
  const clips = Array.isArray(manifest.clips) ? manifest.clips : [];
  const storageKey = "talkcut.gate3." + (manifest.manifest_sha256 || "default");
  const themeKey = "talkcut.theme";

  let savedState = {};
  try {
    savedState = JSON.parse(localStorage.getItem(storageKey) || "{}") || {};
  } catch (_) {
    savedState = {};
  }

  // 初始化每个切片的人类审查态（永不自动置为 approved）
  const humanState = {};
  for (const clip of clips) {
    const base = (clip.qc && clip.qc.human_review) || {};
    const persisted = savedState[clip.clip_id] || {};
    const baseCl = base.checklist || {};
    const persCl = persisted.checklist || {};
    humanState[clip.clip_id] = {
      human_review: persisted.human_review || base.status || "pending",
      checklist: {
        visual_clean: Boolean(persCl.visual_clean !== undefined ? persCl.visual_clean : baseCl.visual_clean),
        audio_clean: Boolean(persCl.audio_clean !== undefined ? persCl.audio_clean : baseCl.audio_clean),
        camera_natural: Boolean(persCl.camera_natural !== undefined ? persCl.camera_natural : baseCl.camera_natural),
        copy_accurate: Boolean(persCl.copy_accurate !== undefined ? persCl.copy_accurate : baseCl.copy_accurate),
      },
      notes: persisted.notes !== undefined ? String(persisted.notes) : String(base.notes || ""),
      reviewed_at: persisted.reviewed_at || base.reviewed_at || null,
    };
  }

  let activeClipId = clips.length ? clips[0].clip_id : null;
  let activeFilter = "all";
  let activeView = "list";
  let galleryAspect = "3x4";
  let qualityMode = "preview";
  let manualScrollUntil = 0;
  let lightboxItems = [];
  let lightboxIdx = 0;
  let jklSpeed = 1.0;

  function persist() {
    try {
      localStorage.setItem(storageKey, JSON.stringify(humanState));
    } catch (_) {}
  }

  function applyTheme(theme) {
    const t = theme === "light" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", t);
    try { localStorage.setItem(themeKey, t); } catch (_) {}
    const btn = document.getElementById("btn-theme");
    if (btn) {
      btn.innerHTML = t === "dark"
        ? '<svg class="ic"><use href="#icon-sun"/></svg><span>浅色校样</span>'
        : '<svg class="ic"><use href="#icon-moon"/></svg><span>暗房模式</span>';
    }
  }
  applyTheme((() => { try { return localStorage.getItem(themeKey) || "dark"; } catch (_) { return "dark"; } })());

  function fmtMs(ms) {
    const s = Math.max(0, Math.floor((ms || 0) / 1000));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const sec = s % 60;
    const pad = (n) => String(n).padStart(2, "0");
    return h > 0 ? `${pad(h)}:${pad(m)}:${pad(sec)}` : `${pad(m)}:${pad(sec)}`;
  }

  function esc(str) {
    return String(str || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function showToast(htmlMsg) {
    const el = document.getElementById("toast");
    el.innerHTML = htmlMsg;
    el.classList.add("is-open");
    clearTimeout(el._t);
    el._t = setTimeout(() => el.classList.remove("is-open"), 5200);
  }

  function dotClass(status) {
    if (status === "pass" || status === "passed" || status === "confirmed" || status === "approved") return "dot-ok";
    if (status === "warn" || status === "flagged") return "dot-warn";
    if (status === "fail" || status === "failed" || status === "stale" || status === "changes_requested") return "dot-fail";
    return "dot-pending";
  }

  function badgeClass(status) {
    if (status === "pass" || status === "passed" || status === "confirmed" || status === "approved") return "state-ok";
    if (status === "warn" || status === "flagged") return "state-warn";
    if (status === "fail" || status === "failed" || status === "stale" || status === "changes_requested") return "state-fail";
    return "state-pending";
  }

  function hasCameraWarnings(clip) {
    return Boolean(clip.camera_plan && Array.isArray(clip.camera_plan.review_ranges) && clip.camera_plan.review_ranges.length > 0);
  }

  function matchFilter(clip) {
    const hs = humanState[clip.clip_id];
    const mq = (clip.qc && clip.qc.machine_qc && clip.qc.machine_qc.status) || "pending";
    if (activeFilter === "qc_fail") return mq !== "pass" && mq !== "passed";
    if (activeFilter === "cam_warn") return hasCameraWarnings(clip);
    if (activeFilter === "pending") return hs.human_review === "pending";
    if (activeFilter === "changes") return hs.human_review === "changes_requested";
    return true;
  }

  function renderStats() {
    const themes = new Set(clips.map((c) => c.theme || "默认主题"));
    const qcPass = clips.filter((c) => {
      const s = c.qc && c.qc.machine_qc && c.qc.machine_qc.status;
      return s === "pass" || s === "passed";
    }).length;
    const approved = clips.filter((c) => humanState[c.clip_id].human_review === "approved").length;
    const pending = clips.filter((c) => humanState[c.clip_id].human_review === "pending").length;
    const pct = clips.length ? Math.round((qcPass / clips.length) * 100) : 0;
    const humanPct = clips.length ? Math.round((approved / clips.length) * 100) : 0;

    document.getElementById("stat-total").textContent = String(clips.length);
    document.getElementById("stat-themes").textContent = String(themes.size);
    document.getElementById("stat-qc").textContent = `${qcPass}/${clips.length} (${pct}%)`;
    document.getElementById("stat-pending").textContent = String(pending);
    document.getElementById("human-bar-fill").style.width = `${humanPct}%`;
    document.getElementById("header-progress").textContent = `人工验收 ${approved}/${clips.length}`;
  }

  function renderLeftRail() {
    const rail = document.getElementById("left-rail");
    const visible = clips.filter(matchFilter);
    const groups = new Map();
    for (const c of visible) {
      const t = c.theme || "默认主题";
      if (!groups.has(t)) groups.set(t, []);
      groups.get(t).push(c);
    }
    if (!visible.length) {
      rail.innerHTML = '<div style="padding:18px;color:var(--ink-3);font-size:var(--text-sm);">当前筛选条件下无切片</div>';
      return;
    }

    let htmlStr = "";
    for (const [theme, list] of groups.entries()) {
      htmlStr += `<div class="theme-group"><div class="theme-header"><span>${esc(theme)}</span><span class="num">${list.length}</span></div>`;
      for (const clip of list) {
        const hs = humanState[clip.clip_id];
        const mq = (clip.qc && clip.qc.machine_qc && clip.qc.machine_qc.status) || "pending";
        const sq = (clip.qc && clip.qc.semantic_review && clip.qc.semantic_review.status) || "skipped";
        const cq = (clip.qc && clip.qc.copy_confirmation && clip.qc.copy_confirmation.status) || "pending";
        const selected = clip.clip_id === activeClipId ? "is-selected" : "";
        htmlStr += `
          <div class="clip-item ${selected}" data-clip-id="${esc(clip.clip_id)}">
            <div class="clip-item-title">#${String(clip.index).padStart(2, "0")} ${esc(clip.title)}</div>
            <div class="clip-item-meta">
              <span><span class="tc">${fmtMs(clip.duration_ms)}</span> · <span class="tier-tag">${esc(clip.framing_tier)}</span></span>
              <span class="four-dots" title="Machine:${esc(mq)} / Semantic:${esc(sq)} / Copy:${esc(cq)} / Human:${esc(hs.human_review)}">
                <i class="dot ${dotClass(mq)}"></i>
                <i class="dot ${dotClass(sq)}"></i>
                <i class="dot ${dotClass(cq)}"></i>
                <i class="dot ${dotClass(hs.human_review)}"></i>
              </span>
            </div>
          </div>`;
      }
      htmlStr += "</div>";
    }
    rail.innerHTML = htmlStr;
    rail.querySelectorAll(".clip-item").forEach((el) => {
      el.addEventListener("click", () => {
        activeClipId = el.getAttribute("data-clip-id");
        renderLeftRail();
        renderStage();
      });
    });
  }

  function renderGallery() {
    const grid = document.getElementById("gallery-grid");
    const visible = clips.filter(matchFilter);
    grid.innerHTML = visible.map((clip) => {
      const hs = humanState[clip.clip_id];
      const coverSrc = (clip.covers && (clip.covers[galleryAspect] || clip.covers["3x4"] || clip.covers["16x9"])) || "";
      const imgHtml = coverSrc
        ? `<img src="${esc(coverSrc)}" alt="${esc(clip.title)}" loading="lazy"/>`
        : `<div style="color:var(--ink-3);font-size:var(--text-sm);">暂无 ${esc(galleryAspect)} 封面</div>`;
      return `
        <div class="gallery-card" data-clip-id="${esc(clip.clip_id)}">
          <div class="gallery-img-wrap aspect-${esc(galleryAspect)}">${imgHtml}</div>
          <div class="gallery-meta">
            <div style="font-weight:600;">#${String(clip.index).padStart(2, "0")} ${esc(clip.title)}</div>
            <div style="display:flex;justify-content:space-between;align-items:center;margin-top:6px;font-size:var(--text-xs);color:var(--ink-3);">
              <span>${esc(clip.theme)}</span>
              <span class="state-badge ${badgeClass(hs.human_review)}">${esc(hs.human_review)}</span>
            </div>
          </div>
        </div>`;
    }).join("");
    grid.querySelectorAll(".gallery-card").forEach((card) => {
      card.addEventListener("click", () => {
        activeClipId = card.getAttribute("data-clip-id");
        setView("list");
      });
    });
  }

  function highlightText(text, keywords) {
    let out = esc(text);
    const sorted = [...(keywords || [])].filter(Boolean).sort((a, b) => b.length - a.length);
    for (const kw of sorted) {
      const ekw = esc(kw).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      out = out.replace(new RegExp(ekw, "gi"), (m) => `<mark class="kw">${m}</mark>`);
    }
    return out;
  }

  function renderStage() {
    const stage = document.getElementById("stage");
    const clip = clips.find((c) => c.clip_id === activeClipId);
    if (!clip) {
      stage.innerHTML = '<div class="section-card">未选择切片</div>';
      return;
    }

    const hs = humanState[clip.clip_id];
    const mq = (clip.qc && clip.qc.machine_qc) || { status: "pending" };
    const sq = (clip.qc && clip.qc.semantic_review) || { status: "skipped" };
    const cq = (clip.qc && clip.qc.copy_confirmation) || { status: "pending" };
    const dur = Math.max(1, clip.duration_ms || 1);
    const videoSrc = qualityMode === "original" && clip.video_rel_path
      ? clip.video_rel_path
      : (clip.preview_rel_path || clip.video_rel_path || "");

    const chaptersHtml = (clip.chapters || []).map((ch, idx) => {
      const s = Number(ch.start_ms || 0);
      const e = Number(ch.end_ms || s + 1000);
      const flex = Math.max(5, Math.round(((e - s) / dur) * 1000));
      const label = ch.short_title || ch.label || ch.title || `章节 ${idx + 1}`;
      return `<div class="chapter-seg" style="flex:${flex}" data-start-ms="${s}" data-end-ms="${e}" title="${esc(label)} (${fmtMs(s)}-${fmtMs(e)})"><div class="fill" style="width:0%"></div><span>${String(idx + 1).padStart(2, "0")} ${esc(label)}</span></div>`;
    }).join("");

    let camTrackHtml = "";
    if (clip.camera_plan && Array.isArray(clip.camera_plan.shots)) {
      const spkIdx = new Map();
      const blocks = clip.camera_plan.shots.map((sh) => {
        const left = (sh.start_ms / dur) * 100;
        const width = Math.max(0.5, ((sh.end_ms - sh.start_ms) / dur) * 100);
        let cls = "cam-wide";
        if (sh.mode === "focus") {
          const sid = sh.speaker_id || "spk_0";
          if (!spkIdx.has(sid)) spkIdx.set(sid, spkIdx.size % 3);
          cls = `cam-spk-${spkIdx.get(sid)}`;
        }
        return `<div class="track-block ${cls}" style="left:${left.toFixed(3)}%;width:${width.toFixed(3)}%" data-seek-ms="${sh.start_ms}" data-note="${esc(sh.mode + ' · ' + (sh.shot_reason || ''))}" title="${esc(sh.mode)} ${fmtMs(sh.start_ms)}-${fmtMs(sh.end_ms)}">${esc(sh.mode === "focus" ? (sh.speaker_id || "FOCUS") : "WIDE")}</div>`;
      }).join("");
      const warns = (clip.camera_plan.review_ranges || []).map((rr) => {
        const left = (rr.start_ms / dur) * 100;
        const width = Math.max(0.8, ((rr.end_ms - rr.start_ms) / dur) * 100);
        return `<div class="track-block cam-warn" style="left:${left.toFixed(3)}%;width:${width.toFixed(3)}%" data-seek-ms="${rr.start_ms}" data-note="导播预警: ${esc(rr.reason || 'review')} (${fmtMs(rr.start_ms)}-${fmtMs(rr.end_ms)}) 已保守退全景" title="导播预警: ${esc(rr.reason)}">!</div>`;
      }).join("");
      camTrackHtml = `
        <div class="track-row">
          <div class="track-label"><span>导播切镜轨 (${esc(clip.camera_plan.tier || clip.framing_tier)})</span><span class="tc">${clip.camera_plan.shots.length} 镜头</span></div>
          <div class="timeline-track">${blocks}${warns}</div>
        </div>`;
    }

    let brollTrackHtml = "";
    if (clip.broll_plan && Array.isArray(clip.broll_plan.slots) && clip.broll_plan.slots.length) {
      const bBlocks = clip.broll_plan.slots.filter((s) => s.enabled !== false).map((sl) => {
        const left = (sl.start_ms / dur) * 100;
        const width = Math.max(0.8, ((sl.end_ms - sl.start_ms) / dur) * 100);
        const mode = sl.mode || "cover";
        const seekMs = Math.max(0, Number(sl.start_ms || 0) - 500);
        return `<div class="track-block broll-${esc(mode)}" style="left:${left.toFixed(3)}%;width:${width.toFixed(3)}%" data-seek-ms="${seekMs}" data-note="B-roll ${esc(sl.slot_id)} · ${esc(mode)} (${esc(sl.source_kind || 'asset')})" title="${esc(sl.slot_id)} ${esc(mode)}">${esc(mode)}</div>`;
      }).join("");
      brollTrackHtml = `
        <div class="track-row">
          <div class="track-label"><span>B-roll 空镜轨</span><span class="tc">${clip.broll_plan.slots.length} 槽位</span></div>
          <div class="timeline-track">${bBlocks}</div>
        </div>`;
    }

    // 汇总灯箱帧：三画幅封面 + 抽样帧 + 导播预警帧
    lightboxItems = [];
    for (const aspect of ["3x4", "4x3", "16x9"]) {
      if (clip.covers && clip.covers[aspect]) {
        lightboxItems.push({ src: clip.covers[aspect], label: `封面 ${aspect}`, warn: false });
      }
    }
    for (const fr of clip.frames || []) {
      if (fr.rel_path) {
        lightboxItems.push({
          src: fr.rel_path,
          label: fr.label || fr.kind || "抽样帧",
          warn: Boolean(fr.is_warning),
        });
      }
    }

    const framesHtml = lightboxItems.length
      ? lightboxItems.map((it, idx) => `
          <div class="frame-card ${it.warn ? "is-warn" : ""}" data-lb-idx="${idx}">
            <img src="${esc(it.src)}" alt="${esc(it.label)}" loading="lazy"/>
            <div class="frame-cap"><span>${esc(it.label)}</span>${it.warn ? '<span style="color:var(--danger)">预警</span>' : ""}</div>
          </div>`).join("")
      : '<div style="color:var(--ink-3);font-size:var(--text-sm);">暂无封面或实拍抽样帧</div>';

    const allChecked = hs.checklist.visual_clean && hs.checklist.audio_clean && hs.checklist.camera_natural && hs.checklist.copy_accurate;

    stage.innerHTML = `
      <div class="qc-strip">
        <div class="qc-readonly-row">
          <button type="button" class="state-badge ${badgeClass(mq.status)}" id="btn-mqc-detail">
            <svg class="ic"><use href="#icon-check-circle"/></svg>
            <span>Machine QC: ${esc(mq.status)}</span>
          </button>
          <button type="button" class="state-badge ${badgeClass(sq.status)}" id="btn-sqc-detail">
            <svg class="ic"><use href="#icon-shield-alert"/></svg>
            <span>Semantic Review: ${esc(sq.status)}</span>
          </button>
          <button type="button" class="state-badge ${badgeClass(cq.status)}" id="btn-cqc-detail">
            <svg class="ic"><use href="#icon-lock"/></svg>
            <span>Copy Gate 2: ${esc(cq.status)}</span>
          </button>
          <span class="tc" style="margin-left:auto;font-size:var(--text-xs);color:var(--ink-3);">SHA: ${esc((clip.final_video_sha256 || "n/a").slice(0, 12))}</span>
        </div>
        <div class="qc-detail-drawer" id="qc-detail-drawer"></div>

        <div class="human-box status-${esc(hs.human_review)}" id="human-box">
          <div class="human-top">
            <div style="display:flex;align-items:center;gap:8px;">
              <strong>HUMAN REVIEW（仅人类可改）</strong>
              <span class="state-badge ${badgeClass(hs.human_review)}">${esc(hs.human_review)}</span>
            </div>
            <div class="seg-group">
              <button type="button" class="seg-btn ${hs.human_review === "pending" ? "is-pending" : ""}" data-hr="pending">待审</button>
              <button type="button" class="seg-btn ${hs.human_review === "approved" ? "is-approved" : ""}" data-hr="approved">通过</button>
              <button type="button" class="seg-btn ${hs.human_review === "changes_requested" ? "is-changes" : ""}" data-hr="changes_requested">需返工</button>
            </div>
          </div>
          <div class="checklist-row">
            <label><input type="checkbox" data-cl="visual_clean" ${hs.checklist.visual_clean ? "checked" : ""}/>视觉无遮挡</label>
            <label><input type="checkbox" data-cl="audio_clean" ${hs.checklist.audio_clean ? "checked" : ""}/>听感无吃字</label>
            <label><input type="checkbox" data-cl="camera_natural" ${hs.checklist.camera_natural ? "checked" : ""}/>切镜自然</label>
            <label><input type="checkbox" data-cl="copy_accurate" ${hs.checklist.copy_accurate ? "checked" : ""}/>文案无错字</label>
            <span class="checklist-hint ${allChecked && hs.human_review !== "approved" ? "is-visible" : ""}" id="checklist-hint">
              <span>4 项均已确认</span>
              <button type="button" class="is-primary" id="btn-confirm-approve" style="padding:2px 8px;font-size:var(--text-xs);">设为通过</button>
            </span>
          </div>
        </div>
      </div>

      <div class="media-grid">
        <div class="player-card">
          <div class="player-head">
            <strong style="font-size:var(--text-base);">${esc(clip.title)}</strong>
            <div style="display:flex;gap:4px;">
              <button type="button" class="${qualityMode === "preview" ? "is-active" : ""}" data-q="preview">预览 540p</button>
              <button type="button" class="${qualityMode === "original" ? "is-active" : ""}" data-q="original">原画</button>
            </div>
          </div>
          <div class="video-stage">
            <video id="clip-video" controls preload="metadata" src="${esc(videoSrc)}"></video>
          </div>
          <div class="player-controls">
            <span class="tc" id="video-tc">00:00 / ${fmtMs(clip.duration_ms)}</span>
            <div style="display:flex;gap:4px;">
              <button type="button" data-rate="1">1×</button>
              <button type="button" data-rate="1.25">1.25×</button>
              <button type="button" data-rate="1.5">1.5×</button>
              <button type="button" data-rate="2">2×</button>
            </div>
          </div>
          <div class="tracks-stack">
            ${chaptersHtml ? `<div class="track-row"><div class="track-label"><span>章节进度条（点击跳转）</span></div><div class="chapter-bar" id="chapter-bar">${chaptersHtml}</div></div>` : ""}
            ${camTrackHtml}
            ${brollTrackHtml}
            <div class="track-note" id="track-note"></div>
          </div>
        </div>

        <div class="subtitle-card">
          <div class="subtitle-head">
            <strong>关键词高亮同步字幕</strong>
            <input type="search" class="search-box" id="sub-search" placeholder="搜索台词或关键词..."/>
          </div>
          <div class="subtitle-list" id="subtitle-list"></div>
        </div>
      </div>

      <div class="section-card">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">
          <strong>封面与实拍抽样帧目检（点击全屏灯箱 + 9:16 平台安全区参考线）</strong>
          <span class="tc" style="font-size:var(--text-xs);color:var(--ink-3);">${lightboxItems.length} 项</span>
        </div>
        <div class="frames-strip">${framesHtml}</div>
      </div>

      <div class="section-card">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">
          <strong>人类审查批注</strong>
          <button type="button" id="btn-insert-tc"><svg class="ic"><use href="#icon-film"/></svg><span>插入当前时间码</span></button>
        </div>
        <div class="notes-row">
          <textarea id="human-notes" placeholder="记录返工位置、文案修改或切镜意见...">${esc(hs.notes)}</textarea>
        </div>
      </div>
    `;

    // 绑定三项只读详情气泡
    const drawer = document.getElementById("qc-detail-drawer");
    function toggleDrawer(title, payload) {
      if (drawer.dataset.kind === title && drawer.classList.contains("is-open")) {
        drawer.classList.remove("is-open");
        return;
      }
      drawer.dataset.kind = title;
      drawer.innerHTML = `<strong>${esc(title)}（只读真相源）</strong><pre style="margin:6px 0 0;white-space:pre-wrap;font-family:var(--font-mono);font-size:var(--text-xs);">${esc(JSON.stringify(payload, null, 2))}</pre>`;
      drawer.classList.add("is-open");
    }
    document.getElementById("btn-mqc-detail").addEventListener("click", () => toggleDrawer("Machine QC", mq));
    document.getElementById("btn-sqc-detail").addEventListener("click", () => toggleDrawer("Semantic Review", sq));
    document.getElementById("btn-cqc-detail").addEventListener("click", () => toggleDrawer("Copy Gate 2", cq));

    // 绑定人类三态按钮与 4 项勾选
    function setHumanStatus(nextStatus) {
      hs.human_review = nextStatus;
      hs.reviewed_at = new Date().toISOString();
      persist();
      renderStats();
      renderLeftRail();
      renderStage();
    }
    stage.querySelectorAll("[data-hr]").forEach((btn) => {
      btn.addEventListener("click", () => setHumanStatus(btn.getAttribute("data-hr")));
    });
    const quickApprove = document.getElementById("btn-confirm-approve");
    if (quickApprove) quickApprove.addEventListener("click", () => setHumanStatus("approved"));

    stage.querySelectorAll("[data-cl]").forEach((cb) => {
      cb.addEventListener("change", () => {
        const key = cb.getAttribute("data-cl");
        hs.checklist[key] = Boolean(cb.checked);
        hs.reviewed_at = new Date().toISOString();
        persist();
        const hint = document.getElementById("checklist-hint");
        const done4 = hs.checklist.visual_clean && hs.checklist.audio_clean && hs.checklist.camera_natural && hs.checklist.copy_accurate;
        if (hint) hint.classList.toggle("is-visible", done4 && hs.human_review !== "approved");
      });
    });

    const video = document.getElementById("clip-video");
    video.playbackRate = jklSpeed;

    // 预览/原画切换无缝保持时间点
    stage.querySelectorAll("[data-q]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const nextQ = btn.getAttribute("data-q");
        if (nextQ === qualityMode) return;
        const curTime = video.currentTime || 0;
        const wasPlaying = !video.paused;
        qualityMode = nextQ;
        const nextSrc = qualityMode === "original" && clip.video_rel_path
          ? clip.video_rel_path
          : (clip.preview_rel_path || clip.video_rel_path || "");
        stage.querySelectorAll("[data-q]").forEach((b) => b.classList.toggle("is-active", b.getAttribute("data-q") === qualityMode));
        if (nextSrc && video.getAttribute("src") !== nextSrc) {
          video.src = nextSrc;
          video.addEventListener("loadedmetadata", () => {
            video.currentTime = curTime;
            if (wasPlaying) video.play().catch(() => {});
          }, { once: true });
        }
      });
    });

    stage.querySelectorAll("[data-rate]").forEach((btn) => {
      btn.addEventListener("click", () => {
        jklSpeed = parseFloat(btn.getAttribute("data-rate") || "1");
        video.playbackRate = jklSpeed;
      });
    });

    // 章节/切镜/B-roll 点击跳转
    stage.querySelectorAll(".chapter-seg").forEach((seg) => {
      seg.addEventListener("click", () => {
        const sMs = Number(seg.getAttribute("data-start-ms") || 0);
        video.currentTime = sMs / 1000;
        video.play().catch(() => {});
      });
    });
    const noteEl = document.getElementById("track-note");
    stage.querySelectorAll(".track-block").forEach((blk) => {
      blk.addEventListener("click", () => {
        const sMs = Number(blk.getAttribute("data-seek-ms") || 0);
        if (noteEl) noteEl.textContent = blk.getAttribute("data-note") || "";
        video.currentTime = sMs / 1000;
        video.play().catch(() => {});
      });
    });

    // 字幕渲染、搜索与同步高亮
    const subList = document.getElementById("subtitle-list");
    const subSearch = document.getElementById("sub-search");
    function renderSubs(query) {
      const q = (query || "").trim().toLowerCase();
      const rows = (clip.segments || []).filter((seg) => !q || String(seg.text || "").toLowerCase().includes(q));
      if (!rows.length) {
        subList.innerHTML = '<div style="color:var(--ink-3);font-size:var(--text-sm);padding:8px;">暂无匹配字幕</div>';
        return;
      }
      subList.innerHTML = rows.map((seg) => `
        <div class="sub-row" data-start-ms="${Number(seg.start_ms || 0)}" data-end-ms="${Number(seg.end_ms || 0)}">
          <div class="sub-tc tc">${fmtMs(seg.start_ms)}</div>
          <div>${highlightText(seg.text, clip.highlight_keywords)}</div>
        </div>`).join("");
      subList.querySelectorAll(".sub-row").forEach((row) => {
        row.addEventListener("click", () => {
          video.currentTime = Number(row.getAttribute("data-start-ms") || 0) / 1000;
          video.play().catch(() => {});
        });
      });
    }
    renderSubs("");
    subSearch.addEventListener("input", () => renderSubs(subSearch.value));
    subList.addEventListener("wheel", () => { manualScrollUntil = Date.now() + 4000; }, { passive: true });

    video.addEventListener("timeupdate", () => {
      const curMs = Math.round((video.currentTime || 0) * 1000);
      const tc = document.getElementById("video-tc");
      if (tc) tc.textContent = `${fmtMs(curMs)} / ${fmtMs(clip.duration_ms)}`;

      // 更新章节推进填充
      stage.querySelectorAll(".chapter-seg").forEach((seg) => {
        const s = Number(seg.getAttribute("data-start-ms") || 0);
        const e = Number(seg.getAttribute("data-end-ms") || s + 1);
        const active = curMs >= s && curMs < e;
        seg.classList.toggle("is-active", active);
        const fill = seg.querySelector(".fill");
        if (fill) {
          const ratio = curMs <= s ? 0 : (curMs >= e ? 1 : (curMs - s) / Math.max(1, e - s));
          fill.style.width = `${(ratio * 100).toFixed(1)}%`;
        }
      });

      // 更新同步字幕高亮
      let activeRow = null;
      subList.querySelectorAll(".sub-row").forEach((row) => {
        const s = Number(row.getAttribute("data-start-ms") || 0);
        const e = Number(row.getAttribute("data-end-ms") || s + 1);
        const on = curMs >= s && curMs < e;
        row.classList.toggle("is-active", on);
        if (on) activeRow = row;
      });
      if (activeRow && Date.now() > manualScrollUntil) {
        activeRow.scrollIntoView({ block: "nearest", behavior: "smooth" });
      }
    });

    // 批注实时持久化 + 插入当前时间码
    const notesArea = document.getElementById("human-notes");
    notesArea.addEventListener("input", () => {
      hs.notes = notesArea.value;
      hs.reviewed_at = new Date().toISOString();
      persist();
    });
    document.getElementById("btn-insert-tc").addEventListener("click", () => {
      const stamp = `[${fmtMs(Math.round((video.currentTime || 0) * 1000))}] `;
      notesArea.value = notesArea.value ? `${notesArea.value}\n${stamp}` : stamp;
      hs.notes = notesArea.value;
      persist();
      notesArea.focus();
    });

    // 灯箱触发
    stage.querySelectorAll(".frame-card").forEach((card) => {
      card.addEventListener("click", () => openLightbox(Number(card.getAttribute("data-lb-idx") || 0)));
    });
  }

  // 全屏灯箱与 9:16 安全区参考线
  const lightbox = document.getElementById("lightbox");
  const lbImg = document.getElementById("lb-img");
  const lbTitle = document.getElementById("lb-title");
  const lbSafeSvg = document.getElementById("safezone-svg");
  let safeZoneOn = false;

  function openLightbox(idx) {
    if (!lightboxItems.length) return;
    lightboxIdx = (idx + lightboxItems.length) % lightboxItems.length;
    const item = lightboxItems[lightboxIdx];
    lbImg.src = item.src;
    lbTitle.textContent = `${item.label} (${lightboxIdx + 1}/${lightboxItems.length})`;
    lightbox.classList.add("is-open");
  }
  function closeLightbox() { lightbox.classList.remove("is-open"); }

  document.getElementById("lb-prev").addEventListener("click", () => openLightbox(lightboxIdx - 1));
  document.getElementById("lb-next").addEventListener("click", () => openLightbox(lightboxIdx + 1));
  document.getElementById("lb-close").addEventListener("click", closeLightbox);
  document.getElementById("lb-safezone").addEventListener("click", (e) => {
    safeZoneOn = !safeZoneOn;
    lbSafeSvg.classList.toggle("is-visible", safeZoneOn);
    e.currentTarget.classList.toggle("is-active", safeZoneOn);
  });

  // 导出 talkcut.review_decisions/v1
  function buildDecisionsPayload() {
    const decisions = clips.map((clip) => {
      const hs = humanState[clip.clip_id];
      return {
        clip_id: clip.clip_id,
        project_id: clip.project_id,
        cut_name: clip.cut_name,
        final_video_sha256: clip.final_video_sha256 || "",
        human_review: hs.human_review,
        checklist: { ...hs.checklist },
        notes: hs.notes || "",
        reviewed_at: hs.reviewed_at || new Date().toISOString(),
      };
    });
    return {
      schema_version: "talkcut.review_decisions/v1",
      manifest_sha256: manifest.manifest_sha256 || "unknown",
      exported_at: new Date().toISOString(),
      reviewer: manifest.default_reviewer || "reviewer",
      summary: {
        total: decisions.length,
        approved: decisions.filter((d) => d.human_review === "approved").length,
        changes_requested: decisions.filter((d) => d.human_review === "changes_requested").length,
        pending: decisions.filter((d) => d.human_review === "pending").length,
      },
      decisions,
    };
  }

  document.getElementById("btn-download-video")?.addEventListener("click", () => {
    const clip = clips.find((c) => c.clip_id === activeClipId) || clips[0];
    const src = clip && (clip.video_rel_path || clip.preview_rel_path);
    if (!src) {
      showToast("当前切片暂无可下载的成片文件。");
      return;
    }
    const a = document.createElement("a");
    a.href = src;
    a.download = `${(clip.cut_name || clip.clip_id || "final")}.mp4`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    showToast(`正在下载成片 <code>${esc(a.download)}</code>`);
  });

  document.getElementById("btn-download-cover")?.addEventListener("click", () => {
    const clip = clips.find((c) => c.clip_id === activeClipId) || clips[0];
    const src = clip && clip.covers && (clip.covers["3x4"] || clip.covers["16x9"] || clip.covers["4x3"]);
    if (!src) {
      showToast("当前切片暂无可下载的封面图。");
      return;
    }
    const a = document.createElement("a");
    a.href = src;
    a.download = `${(clip.cut_name || clip.clip_id || "cover")}_cover_3x4.png`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    showToast(`正在下载封面 <code>${esc(a.download)}</code>`);
  });

  document.getElementById("btn-export").addEventListener("click", () => {
    const payload = buildDecisionsPayload();
    const blob = new Blob([JSON.stringify(payload, null, 2) + "\n"], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "review_decisions.json";
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    showToast(
      `已导出 <code>review_decisions.json</code>（通过 ${payload.summary.approved} / 返工 ${payload.summary.changes_requested} / 待审 ${payload.summary.pending}）。<br/>回写命令：<code>pe polish review &lt;project_dir&gt; --import review_decisions.json</code>`
    );
  });

  // 视图与筛选控制
  function setView(mode) {
    activeView = mode;
    document.getElementById("workspace").classList.toggle("is-hidden", mode !== "list");
    document.getElementById("gallery-view").classList.toggle("is-active", mode === "gallery");
    document.querySelectorAll("[data-view]").forEach((b) => b.classList.toggle("is-active", b.getAttribute("data-view") === mode));
    if (mode === "gallery") renderGallery();
    else { renderLeftRail(); renderStage(); }
  }
  document.querySelectorAll("[data-view]").forEach((btn) => {
    btn.addEventListener("click", () => setView(btn.getAttribute("data-view")));
  });
  document.querySelectorAll("[data-filter]").forEach((btn) => {
    btn.addEventListener("click", () => {
      activeFilter = btn.getAttribute("data-filter");
      document.querySelectorAll("[data-filter]").forEach((b) => b.classList.toggle("is-active", b.getAttribute("data-filter") === activeFilter));
      if (activeView === "gallery") renderGallery();
      else renderLeftRail();
    });
  });
  document.querySelectorAll("[data-aspect]").forEach((btn) => {
    btn.addEventListener("click", () => {
      galleryAspect = btn.getAttribute("data-aspect");
      document.querySelectorAll("[data-aspect]").forEach((b) => b.classList.toggle("is-active", b.getAttribute("data-aspect") === galleryAspect));
      renderGallery();
    });
  });
  document.getElementById("btn-theme").addEventListener("click", () => {
    const cur = document.documentElement.getAttribute("data-theme") || "dark";
    applyTheme(cur === "dark" ? "light" : "dark");
  });

  // 键盘快捷键：Space 播停 / JKL 穿梭 / 灯箱左右切换与 Esc 关闭
  document.addEventListener("keydown", (ev) => {
    const tag = (ev.target && ev.target.tagName || "").toLowerCase();
    if (lightbox.classList.contains("is-open")) {
      if (ev.key === "Escape") closeLightbox();
      else if (ev.key === "ArrowLeft") openLightbox(lightboxIdx - 1);
      else if (ev.key === "ArrowRight") openLightbox(lightboxIdx + 1);
      return;
    }
    if (tag === "input" || tag === "textarea" || tag === "select") return;
    const video = document.getElementById("clip-video");
    if (!video) return;
    if (ev.code === "Space") {
      ev.preventDefault();
      if (video.paused) video.play().catch(() => {});
      else video.pause();
    } else if (ev.key.toLowerCase() === "k") {
      video.pause();
    } else if (ev.key.toLowerCase() === "l") {
      jklSpeed = jklSpeed >= 2.0 ? 1.0 : (jklSpeed >= 1.5 ? 2.0 : 1.5);
      video.playbackRate = jklSpeed;
      video.play().catch(() => {});
    } else if (ev.key.toLowerCase() === "j") {
      video.currentTime = Math.max(0, (video.currentTime || 0) - 2.0);
    }
  });

  renderStats();
  renderLeftRail();
  renderStage();
})();
""".strip()


def render_dashboard_html(manifest: Mapping[str, Any]) -> str:
    """将批次清单渲染为完全离线自包含单文件 HTML（零外部 CDN、复用 `studio-tokens.css` 与 `SVG_ICONS`）。"""

    # 校验所需图标均在主题资产内
    icon_names = [name for name in _DASHBOARD_ICON_NAMES if name in SVG_ICONS]
    tokens_tag = inline_tokens_style_tag()
    svg_sprite = load_svg_sprite(icon_names)

    batch_title = html.escape(str(manifest.get("batch_title") or "成片批次验收看板"))
    manifest_json = _safe_json_for_script(manifest)

    return f"""<!DOCTYPE html>
<html lang="zh-CN" data-theme="dark">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>{batch_title} · TalkCut Gate 3</title>
{tokens_tag}
<style data-source="review-dashboard">
{_dashboard_css()}
</style>
</head>
<body>
{svg_sprite}
<header class="topbar">
  <div class="brand-block">
    <h1 class="brand-title">{batch_title}</h1>
    <span class="brand-sub tc" id="header-progress">人工验收 0/0</span>
  </div>
  <div class="top-actions">
    <button type="button" id="btn-download-video"><svg class="ic"><use href="#icon-download"/></svg><span>下载成片 MP4</span></button>
    <button type="button" id="btn-download-cover"><svg class="ic"><use href="#icon-download"/></svg><span>下载封面 PNG</span></button>
    <button type="button" id="btn-theme"><svg class="ic"><use href="#icon-sun"/></svg><span>浅色校样</span></button>
    <button type="button" class="is-primary" id="btn-export"><svg class="ic"><use href="#icon-download"/></svg><span>导出 review_decisions.json</span></button>
  </div>
</header>

<section class="stats-grid" aria-label="批次验收指标">
  <div class="stat-card">
    <div class="stat-label">总切片数</div>
    <div class="stat-value num" id="stat-total">0</div>
  </div>
  <div class="stat-card">
    <div class="stat-label">主题分组数</div>
    <div class="stat-value num" id="stat-themes">0</div>
  </div>
  <div class="stat-card">
    <div class="stat-label">Machine QC 通过率</div>
    <div class="stat-value num" id="stat-qc">0/0</div>
  </div>
  <div class="stat-card">
    <div class="stat-label">待人工验收数</div>
    <div class="stat-value num" id="stat-pending">0</div>
    <div class="stat-bar"><div class="stat-bar-fill" id="human-bar-fill" style="width:0%"></div></div>
  </div>
</section>

<nav class="filterbar" aria-label="筛选与视图切换">
  <div class="filter-pills">
    <button type="button" class="pill is-active" data-filter="all">全部</button>
    <button type="button" class="pill" data-filter="qc_fail">仅看未通过 QC</button>
    <button type="button" class="pill" data-filter="cam_warn">仅看含导播预警</button>
    <button type="button" class="pill" data-filter="pending">仅看待人工审</button>
    <button type="button" class="pill" data-filter="changes">仅看需返工</button>
  </div>
  <div class="view-switch">
    <button type="button" class="is-active" data-view="list"><svg class="ic"><use href="#icon-layers"/></svg><span>列表验收</span></button>
    <button type="button" data-view="gallery"><svg class="ic"><use href="#icon-eye"/></svg><span>封面墙画廊</span></button>
  </div>
</nav>

<main class="workspace" id="workspace">
  <aside class="left-rail" id="left-rail" aria-label="切片主题列表"></aside>
  <section class="stage" id="stage" aria-label="切片深度验收台"></section>
</main>

<section class="gallery-view" id="gallery-view" aria-label="三画幅封面画廊">
  <div class="gallery-toolbar">
    <strong>三画幅封面横向对比画廊（点击封面切回深度验收台）</strong>
    <div style="display:flex;gap:6px;">
      <button type="button" class="is-active" data-aspect="3x4">3:4 竖版封面</button>
      <button type="button" data-aspect="4x3">4:3 B站封面</button>
      <button type="button" data-aspect="16x9">16:9 横版封面</button>
    </div>
  </div>
  <div class="gallery-grid" id="gallery-grid"></div>
</section>

<div class="lightbox" id="lightbox" role="dialog" aria-modal="true" aria-label="实拍帧目检灯箱">
  <div class="lightbox-bar">
    <strong id="lb-title">帧目检</strong>
    <div style="display:flex;gap:8px;flex-wrap:wrap;">
      <button type="button" id="lb-safezone"><svg class="ic"><use href="#icon-sliders"/></svg><span>叠加 9:16 平台安全区参考线</span></button>
      <button type="button" id="lb-prev">← 上一帧</button>
      <button type="button" id="lb-next">下一帧 →</button>
      <button type="button" id="lb-close"><svg class="ic"><use href="#icon-x"/></svg><span>关闭 (Esc)</span></button>
    </div>
  </div>
  <div class="lightbox-stage">
    <img id="lb-img" alt="实拍帧放大目检"/>
    <svg class="safezone-svg" id="safezone-svg" viewBox="0 0 1080 1920" preserveAspectRatio="none" aria-hidden="true">
      <rect x="0" y="0" width="1080" height="168" fill="rgba(224,90,79,0.28)" stroke="#e05a4f" stroke-width="3" stroke-dasharray="14 8"/>
      <text x="24" y="96" fill="#fff" font-size="34" font-family="monospace">TOP UNSAFE (0..168px)</text>
      <rect x="0" y="1630" width="1080" height="290" fill="rgba(224,90,79,0.28)" stroke="#e05a4f" stroke-width="3" stroke-dasharray="14 8"/>
      <text x="24" y="1770" fill="#fff" font-size="34" font-family="monospace">BOTTOM APP UI UNSAFE (1630..1920px)</text>
      <rect x="920" y="760" width="160" height="870" fill="rgba(232,146,56,0.28)" stroke="#e89238" stroke-width="3" stroke-dasharray="12 8"/>
      <rect x="64" y="168" width="856" height="1462" fill="none" stroke="#3fb68b" stroke-width="4"/>
    </svg>
  </div>
</div>

<div class="toast" id="toast" role="status" aria-live="polite"></div>

<script id="batch-manifest" type="application/json">{manifest_json}</script>
<script>
{_dashboard_js()}
</script>
</body>
</html>
"""


def _link_or_copy(src: Path, dst: Path, link_mode: str = "hardlink") -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    if link_mode == "hardlink":
        try:
            os.link(src, dst)
            return
        except OSError:
            pass
    shutil.copy2(src, dst)


def _extract_frame_jpg(
    video_path: Path,
    at_ms: int,
    out_jpg: Path,
    *,
    ffmpeg_bin: str = "ffmpeg",
) -> bool:
    out_jpg.parent.mkdir(parents=True, exist_ok=True)
    t_sec = max(0.0, at_ms / 1000.0)
    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-v",
        "error",
        "-y",
        "-ss",
        f"{t_sec:.3f}",
        "-i",
        str(video_path),
        "-frames:v",
        "1",
        "-q:v",
        "4",
        str(out_jpg),
    ]
    try:
        res = subprocess.run(cmd, check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        return res.returncode == 0 and out_jpg.is_file()
    except (OSError, subprocess.SubprocessError):
        return False


def _generate_preview_540p(
    video_path: Path,
    out_mp4: Path,
    *,
    ffmpeg_bin: str = "ffmpeg",
) -> bool:
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-v",
        "error",
        "-y",
        "-i",
        str(video_path),
        "-vf",
        "scale='min(540,iw)':-2",
        "-c:v",
        "libx264",
        "-crf",
        "28",
        "-preset",
        "veryfast",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "96k",
        "-movflags",
        "+faststart",
        str(out_mp4),
    ]
    try:
        res = subprocess.run(cmd, check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=180)
        return res.returncode == 0 and out_mp4.is_file()
    except (OSError, subprocess.SubprocessError):
        return False


def build_review_dashboard(
    clips_input: Sequence[Mapping[str, Any]],
    out_dir: str | Path,
    *,
    batch_title: str = "成片批次验收看板",
    link_mode: str = "hardlink",
    generate_previews: bool = False,
    extract_frames: bool = False,
    ffmpeg_bin: str = "ffmpeg",
) -> dict[str, Any]:
    """构建离线单文件看板目录：落盘相对路径资产、`manifest.json` 与 `index.html`。"""

    root = Path(out_dir)
    root.mkdir(parents=True, exist_ok=True)

    normalized_clips: list[dict[str, Any]] = []
    for idx, raw in enumerate(clips_input, start=1):
        entry = _normalize_clip_entry(raw, idx)
        theme_slug = f"{idx:02d}_{_slugify(entry['theme'], 'theme')}"
        clip_slug = _slugify(entry["clip_id"], f"clip_{idx:02d}")
        clip_dir = root / "clips" / theme_slug / clip_slug
        clip_dir.mkdir(parents=True, exist_ok=True)

        # 拷贝/硬链视频资产并转换为相对路径
        src_video = raw.get("video_path")
        if src_video and Path(src_video).is_file():
            src_vpath = Path(src_video)
            dst_vpath = clip_dir / "polished.mp4"
            _link_or_copy(src_vpath, dst_vpath, link_mode=link_mode)
            entry["video_rel_path"] = dst_vpath.relative_to(root).as_posix()
            if not entry["final_video_sha256"]:
                entry["final_video_sha256"] = file_sha256(dst_vpath)

            if generate_previews:
                prev_path = clip_dir / "preview.mp4"
                if _generate_preview_540p(dst_vpath, prev_path, ffmpeg_bin=ffmpeg_bin):
                    entry["preview_rel_path"] = prev_path.relative_to(root).as_posix()
                else:
                    entry["preview_rel_path"] = entry["video_rel_path"]
            else:
                entry["preview_rel_path"] = entry["video_rel_path"]

            if extract_frames and entry["duration_ms"] > 0:
                frames_dir = clip_dir / "frames"
                dur = entry["duration_ms"]
                sample_points = [
                    ("opening.jpg", "开场帧", min(500, max(0, dur // 10)), False),
                    ("middle.jpg", "中段帧", dur // 2, False),
                    ("tail.jpg", "尾帧", max(0, dur - 500), False),
                ]
                cam = entry.get("camera_plan")
                if isinstance(cam, Mapping):
                    for r_idx, rr in enumerate(cam.get("review_ranges") or [], start=1):
                        if isinstance(rr, Mapping):
                            mid_ms = (int(rr.get("start_ms", 0)) + int(rr.get("end_ms", 0))) // 2
                            sample_points.append((f"review_{r_idx:02d}.jpg", f"导播预警#{r_idx}", mid_ms, True))

                extracted: list[dict[str, Any]] = list(entry["frames"])
                for fname, flabel, at_ms, is_warn in sample_points:
                    out_jpg = frames_dir / fname
                    if _extract_frame_jpg(dst_vpath, at_ms, out_jpg, ffmpeg_bin=ffmpeg_bin):
                        extracted.append(
                            {
                                "label": flabel,
                                "at_ms": at_ms,
                                "rel_path": out_jpg.relative_to(root).as_posix(),
                                "is_warning": is_warn,
                            }
                        )
                entry["frames"] = extracted

        # 同步 SRT 与封面文件
        src_srt = raw.get("srt_path")
        if src_srt and Path(src_srt).is_file():
            dst_srt = clip_dir / "captions.srt"
            _link_or_copy(Path(src_srt), dst_srt, link_mode="copy")
            entry["srt_rel_path"] = dst_srt.relative_to(root).as_posix()

        raw_cover_paths = raw.get("cover_paths") if isinstance(raw.get("cover_paths"), Mapping) else {}
        for aspect in ("3x4", "4x3", "16x9"):
            cpath = raw_cover_paths.get(aspect)
            if cpath and Path(cpath).is_file():
                dst_cover = clip_dir / f"cover-{aspect}.png"
                _link_or_copy(Path(cpath), dst_cover, link_mode=link_mode)
                entry["covers"][aspect] = dst_cover.relative_to(root).as_posix()

        # 落盘单切片 qc.json 便于外部审计
        atomic_write_json(clip_dir / "qc.json", entry["qc"])
        normalized_clips.append(entry)

    manifest_body = {
        "schema_version": "talkcut.review_batch/v1",
        "batch_title": batch_title,
        "generated_at": _utc_now_iso(),
        "clip_count": len(normalized_clips),
        "clips": normalized_clips,
    }
    manifest_sha = canonical_sha256(manifest_body, strip_volatile=True)
    manifest = {**manifest_body, "manifest_sha256": manifest_sha}

    manifest_path = atomic_write_json(root / "manifest.json", manifest)
    html_text = render_dashboard_html(manifest)
    index_path = root / "index.html"
    index_path.write_text(html_text, encoding="utf-8")

    return {
        "ok": True,
        "out_dir": str(root),
        "index_html": str(index_path),
        "manifest_json": str(manifest_path),
        "manifest_sha256": manifest_sha,
        "index_sha256": file_sha256(index_path),
        "clip_count": len(normalized_clips),
    }


def _extract_decision_video_sha(decision: Mapping[str, Any]) -> str:
    """提取审查记录绑定的成片视频 SHA（兼容 `final_video_sha256` 与 `video_sha256`）。"""

    raw_final = str(decision.get("final_video_sha256") or "").strip().lower()
    raw_video = str(decision.get("video_sha256") or "").strip().lower()
    if raw_final and raw_video and raw_final != raw_video:
        raise ValueError(
            f"审查记录 {decision.get('clip_id')!r} 同时声明了不一致的 final_video_sha256 ({raw_final[:12]}) 与 video_sha256 ({raw_video[:12]})"
        )
    return raw_final or raw_video


def _resolve_manifest_lock_dir(manifest_path: Path) -> Path:
    """将 `polish_manifest.json` 映射回与 `PolishOrchestrator` 同源的 Cut 锁目录。"""

    resolved = manifest_path.resolve(strict=False)
    parent = resolved.parent
    return parent.parent if parent.name == "polish" else parent


def _verify_manifest_disk_final_video_sha(
    mpath: Path,
    final_video_blk: Mapping[str, Any],
    manifest_video_sha: str,
) -> str:
    """真实计算磁盘成片文件字节 SHA-256 并核验其与清单声明一致，杜绝「清单/回执指向 A、磁盘已变成 B」误放行。"""

    rel_raw = str(final_video_blk.get("rel_path") or "").strip()
    if not rel_raw:
        raise ValueError(
            f"polish_manifest.json 缺少成片路径 (outputs.final_video.rel_path 为空)，"
            f"无法核验磁盘真实成片 SHA-256，拒绝回写 {mpath}"
        )
    cand = Path(rel_raw).expanduser()
    if not cand.is_absolute():
        cand = (mpath.parent / cand).resolve(strict=False)
    else:
        cand = cand.resolve(strict=False)
    if not cand.is_file():
        raise ValueError(
            f"磁盘成片文件不存在 ({cand})，无法核验真实成片 SHA-256，拒绝回写 {mpath}"
        )
    disk_sha = file_sha256(cand).strip().lower()
    if disk_sha != manifest_video_sha:
        raise ValueError(
            f"磁盘真实成片文件 SHA-256 与清单不一致，拒绝回写 {mpath}: "
            f"磁盘 {cand.name}={disk_sha[:12]}，清单声明={manifest_video_sha[:12]}"
        )
    return disk_sha


def import_review_decisions(
    decisions_path: str | Path,
    manifest_paths: str | Path | Sequence[str | Path],
    *,
    lock_timeout_s: float = 15.0,
) -> dict[str, Any]:
    """校验 `talkcut.review_decisions/v1` 并强绑定成片 SHA 后幂等回写至 `polish_manifest.json` 的 `qc.human_review`。

    铁律：
    - 全程接入 `cut_write_lock` 与渲染/锁字互斥，防止并发覆盖；
    - 只更新 `qc.human_review`，严禁篡改 `machine_qc` / `semantic_review` / `copy_confirmation`；
    - 强制校验审查记录的 `final_video_sha256` / `video_sha256`、清单声明 SHA 与磁盘真实成片文件字节 SHA 三方一致；
    - 严禁忽略 SHA 的宽松 ID 匹配与「单决定兜底」，旧成片 A 的审批回执绝不可回写至新成片 B。
    """

    dpath = Path(decisions_path)
    if not dpath.is_file():
        raise FileNotFoundError(f"未找到审查记录文件: {dpath}")

    payload = read_json(dpath)
    errors = validate_contract(payload, SCHEMA_REVIEW_DECISIONS)
    if errors:
        raise ValueError(f"review_decisions.json 未通过 talkcut.review_decisions/v1 校验: {'; '.join(errors)}")

    if isinstance(manifest_paths, (str, Path)):
        targets = [Path(manifest_paths)]
    else:
        targets = [Path(p) for p in manifest_paths]

    decisions_by_key: dict[tuple[str, str], list[dict[str, Any]]] = {}
    id_less_decisions: list[dict[str, Any]] = []
    for dec in payload.get("decisions", []):
        if not isinstance(dec, Mapping):
            continue
        dec_dict = dict(dec)
        # 预校验单条记录内双 SHA 别名不自相矛盾
        _extract_decision_video_sha(dec_dict)
        pid = str(dec_dict.get("project_id") or "").strip()
        cname = str(dec_dict.get("cut_name") or "").strip()
        if pid and cname:
            decisions_by_key.setdefault((pid, cname), []).append(dec_dict)
        elif not pid and not cname:
            id_less_decisions.append(dec_dict)

    reviewer = str(payload.get("reviewer") or "reviewer")
    lock_dirs = sorted(
        {_resolve_manifest_lock_dir(p) for p in targets if p.is_file()},
        key=lambda p: str(p),
    )

    with ExitStack() as lock_stack:
        for ldir in lock_dirs:
            lock_stack.enter_context(cut_write_lock(ldir, timeout_s=lock_timeout_s))

        pending_writes: list[tuple[Path, dict[str, Any], dict[str, Any], str]] = []
        skipped: list[str] = []

        for mpath in targets:
            if not mpath.is_file():
                skipped.append(str(mpath))
                continue
            manifest = read_json(mpath)
            if not isinstance(manifest, dict):
                skipped.append(str(mpath))
                continue

            pid = str(manifest.get("project_id") or "").strip()
            cname = str(manifest.get("cut_name") or "").strip()
            outputs_blk = manifest.get("outputs") if isinstance(manifest.get("outputs"), Mapping) else {}
            final_video_blk = (
                outputs_blk.get("final_video")
                if isinstance(outputs_blk.get("final_video"), Mapping)
                else {}
            )
            manifest_video_sha = str(final_video_blk.get("sha256") or "").strip().lower()
            is_dry_run_manifest = bool(final_video_blk.get("dry_run")) and not manifest_video_sha

            key_candidates = decisions_by_key.get((pid, cname), [])
            matched: dict[str, Any] | None = None

            if key_candidates:
                if is_dry_run_manifest:
                    for cand in key_candidates:
                        cand_sha = _extract_decision_video_sha(cand)
                        if cand_sha:
                            raise ValueError(
                                f"成片 SHA 不一致，拒绝回写 {mpath}: 审批回执绑定 {cand_sha[:12]}，当前清单为 dry_run 且无成片 SHA"
                            )
                    matched = key_candidates[0]
                else:
                    if not manifest_video_sha:
                        raise ValueError(
                            f"polish_manifest.json 缺少最新成片 SHA-256（outputs.final_video.sha256 为空），拒绝回写 {mpath}"
                        )
                    exact_sha_matches = [
                        cand for cand in key_candidates if _extract_decision_video_sha(cand) == manifest_video_sha
                    ]
                    if len(exact_sha_matches) > 1:
                        raise ValueError(
                            f"审查记录中存在多条冲突决定均指向 ({pid}, {cname}, sha={manifest_video_sha[:12]})，拒绝模糊回写 {mpath}"
                        )
                    if len(exact_sha_matches) == 1:
                        matched = exact_sha_matches[0]
                    else:
                        first_sha = _extract_decision_video_sha(key_candidates[0])
                        if not first_sha:
                            raise ValueError(
                                f"审批回执缺少成片视频 SHA（final_video_sha256 / video_sha256），"
                                f"拒绝回写至当前成片 {manifest_video_sha[:12]} ({mpath})"
                            )
                        raise ValueError(
                            f"成片 SHA 不一致，拒绝将旧成片审批回执回写至新成片 ({mpath}): "
                            f"审批回执={first_sha[:12]}，当前成片={manifest_video_sha[:12]}"
                        )
            else:
                # 仅当决策未声明 project_id/cut_name 时，允许在 clip_id 与成片 SHA 同时精确命中时绑定
                allowed_clip_ids = {x for x in (cname, pid, f"{pid}/{cname}" if pid and cname else "") if x}
                if manifest_video_sha and allowed_clip_ids:
                    strict_clip_matches = [
                        cand
                        for cand in id_less_decisions
                        if str(cand.get("clip_id") or "").strip() in allowed_clip_ids
                        and _extract_decision_video_sha(cand) == manifest_video_sha
                    ]
                    if len(strict_clip_matches) == 1:
                        matched = strict_clip_matches[0]
                    elif len(strict_clip_matches) > 1:
                        raise ValueError(
                            f"审查记录中存在多条同 SHA 决定指向 {mpath} ({manifest_video_sha[:12]})，拒绝模糊回写"
                        )
                    else:
                        # 若存在同 clip_id 但成片 SHA 缺失或不一致的旧回执，显式报错拒绝而非静默跳过
                        same_clip_stale = [
                            cand
                            for cand in id_less_decisions
                            if str(cand.get("clip_id") or "").strip() in allowed_clip_ids
                        ]
                        if same_clip_stale:
                            stale_sha = _extract_decision_video_sha(same_clip_stale[0])
                            if not stale_sha:
                                raise ValueError(
                                    f"审批回执缺少成片视频 SHA（final_video_sha256 / video_sha256），"
                                    f"拒绝回写至当前成片 {manifest_video_sha[:12]} ({mpath})"
                                )
                            raise ValueError(
                                f"成片 SHA 不一致，拒绝将旧成片审批回执回写至新成片 ({mpath}): "
                                f"审批回执={stale_sha[:12]}，当前成片={manifest_video_sha[:12]}"
                            )

            if matched is None:
                skipped.append(str(mpath))
                continue

            if not is_dry_run_manifest:
                _verify_manifest_disk_final_video_sha(mpath, final_video_blk, manifest_video_sha)

            qc = manifest.setdefault("qc", {})
            h_block = dict(qc.get("human_review") or {}) if isinstance(qc.get("human_review"), Mapping) else {}
            h_block["status"] = str(matched["human_review"])
            h_block["reviewed_at"] = matched.get("reviewed_at") or _utc_now_iso()
            h_block["reviewer"] = reviewer
            h_block["decision_json_rel_path"] = dpath.name
            h_block["notes"] = str(matched.get("notes") or "")
            if manifest_video_sha:
                h_block["final_video_sha256"] = manifest_video_sha
            if isinstance(matched.get("checklist"), Mapping):
                h_block["checklist"] = {str(k): bool(v) for k, v in matched["checklist"].items()}
            qc["human_review"] = h_block
            manifest["updated_at"] = _utc_now_iso()

            m_errors = validate_contract(manifest, SCHEMA_POLISH_MANIFEST)
            if m_errors:
                raise ValueError(f"回写后的 {mpath} 未通过 polish_manifest 契约校验: {'; '.join(m_errors)}")

            pending_writes.append((mpath, manifest, matched, manifest_video_sha))

        if not pending_writes:
            raise ValueError(
                "未找到与目标 polish_manifest.json 标识及成片 SHA-256 精确匹配的审批回执，拒绝回写"
                "（已强制校验成片 SHA 并移除宽松 ID / 单决定兜底逻辑）"
            )

        updated: list[dict[str, Any]] = []
        for mpath, manifest, matched, manifest_video_sha in pending_writes:
            atomic_write_json(mpath, manifest)
            updated.append(
                {
                    "manifest_path": str(mpath),
                    "clip_id": matched.get("clip_id"),
                    "final_video_sha256": manifest_video_sha or None,
                    "human_review": manifest["qc"]["human_review"]["status"],
                }
            )

    return {
        "ok": True,
        "decisions_path": str(dpath),
        "manifest_sha256": payload.get("manifest_sha256"),
        "updated_count": len(updated),
        "updated": updated,
        "skipped": skipped,
    }


__all__ = [
    "build_review_dashboard",
    "import_review_decisions",
    "render_dashboard_html",
]
