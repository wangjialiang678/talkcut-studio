from __future__ import annotations

import html
import json
from typing import Any

from ..cover_brief import (
    detect_source_orientation,
    normalize_source_orientation,
    normalize_target_aspect,
)
from ..models import Transcript, TranscriptSegment
from ..studio.theme_assets import inline_tokens_style_tag, load_svg_sprite

_REVIEW_ICON_NAMES: tuple[str, ...] = (
    "scissors",
    "sun",
    "moon",
    "volume",
    "play",
    "pause",
    "check",
    "check-circle",
    "shield-alert",
    "alert-triangle",
    "refresh",
    "undo",
    "redo",
    "download",
    "external-link",
    "grip-vertical",
    "chevron-down",
    "chevron-right",
    "x",
    "sliders",
)


def render_review_html(
    transcript: Transcript,
    selection_rows: list[dict],
    decisions: dict[str, dict] | None = None,
    *,
    title: str = "剪辑确认",
    confirm_url: str | None = None,
    order: list[str] | None = None,
    semantic_items: list[dict[str, Any]] | None = None,
    retake_clusters: list[dict[str, Any]] | None = None,
    media_url: str | None = None,
    open_studio_url: str | None = None,
    pacing_speed: float = 1.0,
    cover_brief: dict[str, Any] | None = None,
    source_orientation: str | None = None,
) -> str:
    """把字幕、选择状态、语义反审与重读簇渲染为 Broadcast Editorial 风格的单文件交互确认页。"""

    updates = {
        str(row.get("id")): row
        for row in selection_rows
        if isinstance(row, dict) and row.get("id") is not None
    }
    decision_map = decisions if isinstance(decisions, dict) else {}
    rows = [
        _review_row(segment, updates.get(segment.id, {}), decision_map.get(segment.id))
        for segment in transcript.segments
    ]
    if order:
        ordered_ids = {str(raw_segment_id) for raw_segment_id in order}
        # order 是权威的「保留清单」：不在 order 里的句子一律未勾选。
        for row in rows:
            row["checked"] = row["id"] in ordered_ids
        rows_by_id = {row["id"]: row for row in rows}
        ordered_rows = []
        seen_ids = set()
        for raw_segment_id in order:
            segment_id = str(raw_segment_id)
            if segment_id in seen_ids or segment_id not in rows_by_id:
                continue
            ordered_rows.append(rows_by_id[segment_id])
            seen_ids.add(segment_id)
        remaining_rows = [row for row in rows if row["id"] not in seen_ids]
        rows = (
            ordered_rows
            + [row for row in remaining_rows if row["checked"]]
            + [row for row in remaining_rows if not row["checked"]]
        )

    source_duration_ms = int(transcript.duration_ms or 0)
    if source_duration_ms <= 0 and rows:
        source_duration_ms = max(int(row["end_ms"]) for row in rows)

    try:
        safe_speed = max(0.5, min(2.0, float(pacing_speed)))
    except (TypeError, ValueError):
        safe_speed = 1.0

    cover_brief_payload: dict[str, Any] | None = None
    if isinstance(cover_brief, dict):
        cover_brief_payload = dict(cover_brief)
        explicit_orient = normalize_source_orientation(source_orientation)
        brief_orient = normalize_source_orientation(cover_brief_payload.get("source_orientation"))
        if explicit_orient is not None:
            resolved_orient = explicit_orient
        elif brief_orient is not None and (
            cover_brief_payload.get("source_orientation_detected") is True
            or "source_orientation_detected" not in cover_brief_payload
        ):
            resolved_orient = brief_orient
        else:
            probed_orient = detect_source_orientation(transcript.source_video)
            resolved_orient = probed_orient or brief_orient or "portrait"
        cover_brief_payload["source_orientation"] = resolved_orient
        cover_brief_payload["needs_aspect_confirmation"] = resolved_orient == "landscape"
        cover_brief_payload["target_aspect"] = normalize_target_aspect(
            cover_brief_payload.get("target_aspect"),
            source_orientation=resolved_orient,
        )

    embedded = json.dumps(
        {
            "rows": rows,
            "source": "review_html",
            "confirm_url": confirm_url,
            "media_url": media_url,
            "open_studio_url": open_studio_url,
            "pacing_speed": round(safe_speed, 2),
            "source_duration_ms": source_duration_ms,
            "semantic_items": list(semantic_items) if isinstance(semantic_items, list) else [],
            "retake_clusters": list(retake_clusters) if isinstance(retake_clusters, list) else [],
            "cover_brief": cover_brief_payload,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    ).replace("</", "<\\/")

    tokens_style = inline_tokens_style_tag()
    svg_sprite = load_svg_sprite(_REVIEW_ICON_NAMES)
    escaped_title = html.escape(str(title))

    return (
        """<!doctype html>
<html lang="zh-CN" data-theme="dark">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>"""
        + escaped_title
        + """</title>
  """
        + tokens_style
        + """
  <style>
    [hidden] { display: none !important; }
    button, input { font: inherit; }

    body {
      min-height: 100vh;
      background: var(--surface-1);
      color: var(--ink-1);
      padding-bottom: 112px;
    }

    /* ---------- 顶部吸顶精简统计条 ---------- */
    .toolbar {
      position: sticky;
      top: 0;
      z-index: var(--z-sticky);
      border-bottom: 1px solid var(--border-subtle);
      background: var(--surface-glass);
      backdrop-filter: blur(14px);
      -webkit-backdrop-filter: blur(14px);
      box-shadow: var(--shadow-sm);
    }

    .toolbar-inner {
      width: min(1020px, calc(100% - 28px));
      min-height: 58px;
      margin: 0 auto;
      padding: 8px 0;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 14px;
      flex-wrap: wrap;
    }

    .title-group {
      display: flex;
      align-items: center;
      gap: 12px;
      min-width: 0;
      flex: 1;
    }

    .brand-mark {
      width: 30px;
      height: 30px;
      flex: none;
      border-radius: var(--r-sm);
      display: inline-flex;
      align-items: center;
      justify-content: center;
      color: var(--accent);
      background: var(--accent-soft);
      border: 1px solid var(--accent-border);
    }

    .title-text { min-width: 0; }

    .title-group h1 {
      margin: 0;
      font-family: var(--font-display);
      font-size: var(--text-lg);
      font-weight: 600;
      line-height: 1.25;
      color: var(--ink-1);
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }

    .stats-line {
      margin-top: 2px;
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
      font-size: var(--text-xs);
      color: var(--ink-3);
    }

    .stats-duration {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      color: var(--ink-2);
    }

    .stats-duration strong { color: var(--ink-1); font-weight: 600; }

    .toolbar-right {
      display: flex;
      align-items: center;
      gap: 8px;
      flex: none;
    }

    .semantic-pill {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      height: 28px;
      padding: 0 10px;
      border-radius: var(--r-pill);
      border: 1px solid var(--warn-border);
      background: var(--warn-soft);
      color: var(--warn);
      font-size: var(--text-xs);
      font-weight: 500;
      cursor: pointer;
      transition: all var(--dur-fast) var(--ease-out);
    }
    .semantic-pill:hover { filter: brightness(1.08); }
    .semantic-pill.is-clear {
      border-color: var(--ok-border);
      background: var(--ok-soft);
      color: var(--ok);
    }

    .pulse-dot {
      width: 7px;
      height: 7px;
      border-radius: var(--r-pill);
      background: currentColor;
      animation: pulseGlow 1.8s ease-in-out infinite;
    }
    @keyframes pulseGlow {
      0%, 100% { opacity: 1; transform: scale(1); }
      50% { opacity: 0.4; transform: scale(0.85); }
    }

    /* ---------- 筛选条与主红线校样流 ---------- */
    main {
      width: min(860px, calc(100% - 28px));
      margin: 18px auto 0;
    }

    .filter-strip {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      flex-wrap: wrap;
      margin-bottom: 12px;
    }

    .filter-pills {
      display: flex;
      align-items: center;
      gap: 5px;
      flex-wrap: wrap;
    }

    .filter-pill {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      height: 28px;
      padding: 0 11px;
      border-radius: var(--r-pill);
      border: 1px solid var(--border-subtle);
      background: var(--surface-2);
      color: var(--ink-2);
      font-size: var(--text-xs);
      cursor: pointer;
      transition: all var(--dur-fast) var(--ease-out);
    }
    .filter-pill:hover { color: var(--ink-1); border-color: var(--border-strong); background: var(--surface-3); }
    .filter-pill.is-active {
      color: var(--accent);
      background: var(--accent-soft);
      border-color: var(--accent-border);
      font-weight: 600;
    }
    .filter-pill.is-warn-pill { color: var(--warn); border-color: var(--warn-border); }

    .hint {
      margin: 0 0 14px;
      padding: 8px 12px;
      border-radius: var(--r-sm);
      background: var(--surface-2);
      border: 1px solid var(--border-subtle);
      color: var(--ink-3);
      font-size: var(--text-xs);
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      flex-wrap: wrap;
    }

    .rows {
      display: flex;
      flex-direction: column;
      gap: 4px;
    }

    .sentence-row {
      position: relative;
      display: grid;
      grid-template-columns: 20px 20px minmax(124px, auto) minmax(0, 1fr) auto;
      gap: 12px;
      align-items: start;
      padding: 13px 16px;
      border-radius: var(--r-md);
      border: 1px solid var(--border-subtle);
      background: var(--surface-2);
      transition:
        background-color var(--dur-fast) var(--ease-out),
        border-color var(--dur-fast) var(--ease-out),
        opacity var(--dur-fast) var(--ease-out),
        box-shadow var(--dur-med) var(--ease-out);
    }

    .sentence-row:hover { border-color: var(--border-default); }
    .sentence-row.checked { background: var(--surface-2); }
    .sentence-row:not(.checked) {
      padding-top: 9px;
      padding-bottom: 9px;
      background: var(--surface-1);
      border-color: transparent;
      opacity: 0.72;
      cursor: pointer;
    }
    .sentence-row:not(.checked):hover {
      opacity: 0.96;
      background: var(--surface-2);
      border-color: var(--border-default);
    }
    .sentence-row.dragging {
      opacity: 0.45;
      border: 1px dashed var(--accent);
    }
    .sentence-row.has-semantic {
      border-left: 3px solid var(--warn);
      background: var(--warn-soft);
      opacity: 1;
    }
    .sentence-row.flash-restore {
      box-shadow: 0 0 0 2px var(--ok), var(--shadow-sm);
    }
    .sentence-row.flash-locate {
      box-shadow: 0 0 0 2px var(--warn), var(--shadow-md);
    }

    .drag-handle {
      width: 20px;
      height: 24px;
      padding: 0;
      border: 0;
      color: var(--ink-4);
      background: transparent;
      cursor: grab;
      display: inline-flex;
      align-items: center;
      justify-content: center;
    }
    .drag-handle:hover { color: var(--ink-1); }
    .drag-handle:active { cursor: grabbing; }

    .sentence-row input[type="checkbox"] {
      width: 15px;
      height: 15px;
      margin: 5px 0 0;
      accent-color: var(--accent);
      cursor: pointer;
    }

    .meta-col {
      display: flex;
      align-items: center;
      gap: 8px;
      padding-top: 2px;
      white-space: nowrap;
      flex-wrap: nowrap;
      min-width: max-content;
    }

    .audition-btn {
      width: 24px;
      height: 24px;
      flex: none;
      border-radius: var(--r-pill);
      border: 1px solid var(--border-default);
      background: var(--surface-3);
      color: var(--ink-2);
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      padding: 0;
      transition: all var(--dur-fast) var(--ease-out);
    }
    .audition-btn:hover { color: var(--accent); border-color: var(--accent-border); background: var(--accent-soft); }
    .audition-btn.is-playing {
      color: var(--ink-on-accent);
      background: var(--accent);
      border-color: var(--accent);
    }

    .eq-bars {
      display: inline-flex;
      align-items: flex-end;
      gap: 1.5px;
      height: 10px;
    }
    .eq-bars i {
      width: 2px;
      background: currentColor;
      border-radius: 1px;
      animation: eqBounce 0.6s ease-in-out infinite alternate;
    }
    .eq-bars i:nth-child(1) { height: 5px; animation-delay: 0s; }
    .eq-bars i:nth-child(2) { height: 10px; animation-delay: 0.15s; }
    .eq-bars i:nth-child(3) { height: 7px; animation-delay: 0.3s; }
    @keyframes eqBounce {
      from { transform: scaleY(0.35); }
      to { transform: scaleY(1); }
    }

    .timestamp {
      color: var(--ink-3);
      font-family: var(--font-mono);
      font-size: 11.5px;
      font-variant-numeric: tabular-nums;
      white-space: nowrap;
    }

    .content {
      min-width: 0;
      font-size: var(--text-editorial);
      line-height: 1.85;
      color: var(--ink-1);
    }

    .sentence-row:not(.checked) .content {
      font-size: var(--text-base);
      line-height: 1.6;
      color: var(--ink-4);
      text-decoration: line-through;
      text-decoration-color: var(--danger);
      text-decoration-thickness: 1.5px;
    }

    .tokens {
      display: block;
    }

    .token {
      display: inline;
      padding: 1px 1px;
      border: 0;
      border-radius: var(--r-xs);
      color: inherit;
      background: transparent;
      cursor: pointer;
      vertical-align: baseline;
      transition: background-color var(--dur-fast) var(--ease-out);
    }

    .token:hover {
      background: var(--accent-soft);
    }

    .token.deleted {
      color: var(--ink-4);
      background: var(--danger-soft);
      text-decoration: line-through;
      text-decoration-color: var(--danger);
      text-decoration-thickness: 1.5px;
      opacity: 0.78;
    }
    .token.deleted:hover {
      background: var(--ok-soft);
      opacity: 1;
    }

    .plain-text { padding: 2px 0; }

    /* 删除理由胶囊与悬停气泡 + 一键捞回 */
    .row-side {
      display: flex;
      align-items: center;
      gap: 6px;
      flex: none;
      padding-top: 2px;
    }

    .reason-wrap {
      position: relative;
      display: inline-flex;
      align-items: center;
    }

    .reason-tag {
      max-width: 140px;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
      padding: 2px 8px;
      border-radius: var(--r-pill);
      border: 1px solid var(--border-subtle);
      background: var(--surface-3);
      color: var(--ink-3);
      font-size: var(--text-xs);
      cursor: default;
    }

    .reason-tooltip {
      position: absolute;
      right: 0;
      bottom: calc(100% + 8px);
      width: 260px;
      padding: 9px 11px;
      border-radius: var(--r-sm);
      background: var(--surface-2);
      border: 1px solid var(--border-strong);
      box-shadow: var(--shadow-lg);
      color: var(--ink-1);
      font-size: var(--text-xs);
      line-height: 1.55;
      z-index: var(--z-popover);
      opacity: 0;
      pointer-events: none;
      transform: translateY(4px);
      transition: opacity var(--dur-fast) var(--ease-out), transform var(--dur-fast) var(--ease-out);
    }
    .reason-wrap:hover .reason-tooltip,
    .show-all-reasons .reason-inline {
      opacity: 1;
      transform: translateY(0);
    }

    .reason-inline {
      display: none;
      margin-top: 5px;
      font-size: var(--text-xs);
      color: var(--ink-3);
      line-height: 1.5;
      text-decoration: none;
    }
    .show-all-reasons .reason-inline { display: block; }

    /* 语义反审嵌入式卡片 */
    .semantic-card {
      grid-column: 3 / -1;
      margin-top: 8px;
      padding: 9px 11px;
      border-radius: var(--r-sm);
      background: var(--surface-2);
      border: 1px solid var(--warn-border);
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      flex-wrap: wrap;
      font-size: var(--text-xs);
    }
    .semantic-card-copy { flex: 1; min-width: 200px; color: var(--ink-2); line-height: 1.5; }
    .semantic-card-actions { display: flex; gap: 6px; flex: none; }

    /* 重读簇折叠条 */
    .retake-wrap { margin: 4px 0 2px; }
    .retake-pill {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 4px 12px;
      border-radius: var(--r-pill);
      border: 1px solid var(--retake-border);
      background: var(--retake-soft);
      color: var(--retake);
      font-size: var(--text-xs);
      cursor: pointer;
    }
    .retake-pill:hover { color: var(--ink-1); border-color: var(--accent-border); }
    .retake-drawer {
      margin-top: 6px;
      padding: 10px 12px;
      border-radius: var(--r-md);
      background: var(--surface-2);
      border: 1px solid var(--retake-border);
      display: flex;
      flex-direction: column;
      gap: 6px;
    }
    .retake-item {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      padding: 7px 9px;
      border-radius: var(--r-sm);
      background: var(--surface-1);
      border: 1px solid var(--border-subtle);
      font-size: var(--text-sm);
    }
    .retake-item.is-selected { border-color: var(--ok-border); background: var(--ok-soft); }

    /* ---------- 底部悬浮吸底操作岛 ---------- */
    .dock-shell {
      position: fixed;
      left: 0;
      right: 0;
      bottom: 16px;
      z-index: var(--z-dock);
      display: flex;
      justify-content: center;
      padding: 0 14px;
      pointer-events: none;
    }

    .action-dock {
      pointer-events: auto;
      width: min(860px, 100%);
      padding: 10px 14px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      flex-wrap: wrap;
    }

    .dock-left {
      display: flex;
      align-items: center;
      gap: 8px;
      font-size: var(--text-xs);
      color: var(--ink-2);
    }

    .dock-actions {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
    }

    .confirmation-status {
      color: var(--ok);
      font-size: var(--text-xs);
      font-weight: 500;
    }

    /* 轻量弹窗 & Toast */
    .inline-modal {
      position: fixed;
      inset: 0;
      z-index: var(--z-modal);
      background: var(--backdrop-scrim);
      backdrop-filter: blur(4px);
      display: flex;
      align-items: center;
      justify-content: center;
      padding: 20px;
    }
    .inline-modal-card {
      width: min(460px, 100%);
      padding: 18px 20px;
      border-radius: var(--r-lg);
      background: var(--surface-2);
      border: 1px solid var(--border-default);
      box-shadow: var(--shadow-lg);
    }
    .inline-modal-card h3 { margin: 0 0 8px; font-family: var(--font-display); font-size: var(--text-lg); }
    .inline-modal-card p { margin: 0 0 12px; font-size: var(--text-sm); color: var(--ink-2); line-height: 1.65; }
    .cmd-box {
      padding: 9px 11px;
      border-radius: var(--r-sm);
      background: var(--surface-1);
      border: 1px solid var(--border-default);
      font-family: var(--font-mono);
      font-size: var(--text-xs);
      color: var(--accent);
      margin-bottom: 12px;
      overflow-x: auto;
    }

    .toast-host {
      position: fixed;
      bottom: 84px;
      left: 50%;
      transform: translateX(-50%);
      z-index: var(--z-toast);
      display: flex;
      flex-direction: column;
      align-items: center;
      gap: 6px;
      pointer-events: none;
    }
    .toast {
      padding: 7px 14px;
      border-radius: var(--r-pill);
      background: var(--surface-glass);
      border: 1px solid var(--border-strong);
      color: var(--ink-1);
      font-size: var(--text-xs);
      box-shadow: var(--shadow-md);
      backdrop-filter: blur(12px);
    }
    .toast-warn { border-color: var(--warn-border); color: var(--warn); }
    .toast-ok { border-color: var(--ok-border); color: var(--ok); }

    /* Gate 1 封面方案确认面板（主标题 · 场景标题 · 风格模板样图） */
    .cover-panel {
      margin: 0 0 16px;
      border-radius: var(--r-lg);
      background: var(--surface-2);
      border: 1px solid var(--border-default);
      overflow: hidden;
    }
    .cover-panel > summary {
      list-style: none;
      cursor: pointer;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      padding: 12px 16px;
      font-weight: 600;
      font-size: var(--text-sm);
      color: var(--ink-1);
      user-select: none;
    }
    .cover-panel > summary::-webkit-details-marker { display: none; }
    .cover-panel-summary-meta {
      font-weight: 400;
      font-size: var(--text-xs);
      color: var(--ink-3);
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .cover-panel-body {
      padding: 0 16px 16px;
      border-top: 1px solid var(--border-subtle);
      display: grid;
      grid-template-columns: minmax(250px, 340px) minmax(0, 1fr);
      gap: 18px;
      padding-top: 14px;
    }
    .cover-tpl-grid {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 10px;
    }
    .cover-tpl-card {
      border-radius: var(--r-md);
      border: 1.5px solid var(--border-default);
      background: var(--surface-1);
      padding: 8px;
      cursor: pointer;
      display: flex;
      flex-direction: column;
      gap: 6px;
      text-align: left;
      color: var(--ink-2);
      transition: border-color 0.15s ease, transform 0.12s ease;
    }
    .cover-tpl-card:hover { border-color: var(--border-strong); }
    .cover-tpl-card.is-selected {
      border-color: #4ce0ff;
      box-shadow: 0 0 0 2px rgba(76, 224, 255, 0.22);
      color: var(--ink-1);
    }
    .cover-tpl-card img {
      width: 100%;
      aspect-ratio: 3 / 4;
      object-fit: cover;
      border-radius: 7px;
      background: #070f1d;
      display: block;
    }
    .cover-tpl-name { font-size: 12px; font-weight: 600; line-height: 1.3; }
    .cover-tpl-desc { font-size: 11px; color: var(--ink-3); line-height: 1.35; }
    .cover-fields { display: flex; flex-direction: column; gap: 12px; }
    .cover-field-group { display: flex; flex-direction: column; gap: 6px; }
    .cover-field-label {
      font-size: var(--text-xs);
      font-weight: 600;
      color: var(--ink-2);
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
    }
    .cover-chips { display: flex; flex-wrap: wrap; gap: 6px; }
    .cover-aspect-options { display: flex; flex-wrap: wrap; gap: 8px; }
    .cover-chip {
      padding: 4px 9px;
      border-radius: var(--r-pill);
      border: 1px solid var(--border-default);
      background: var(--surface-1);
      color: var(--ink-2);
      font-size: 11.5px;
      cursor: pointer;
      max-width: 100%;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .cover-chip:hover { border-color: var(--border-strong); color: var(--ink-1); }
    .cover-chip.is-active {
      border-color: #4ce0ff;
      background: rgba(76, 224, 255, 0.14);
      color: var(--ink-1);
    }
    .cover-row-inputs { display: grid; grid-template-columns: 1fr 1.25fr; gap: 8px; }
    .cover-input, .cover-textarea {
      width: 100%;
      box-sizing: border-box;
      border-radius: var(--r-sm);
      border: 1px solid var(--border-default);
      background: var(--surface-1);
      color: var(--ink-1);
      padding: 7px 10px;
      font-size: var(--text-sm);
      font-family: inherit;
    }
    .cover-textarea { resize: vertical; min-height: 54px; line-height: 1.45; }
    .cover-toggle-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      flex-wrap: wrap;
      font-size: var(--text-xs);
      color: var(--ink-2);
    }
    .cover-toggle-row label { display: inline-flex; align-items: center; gap: 6px; cursor: pointer; }

    @media (max-width: 760px) {
      .cover-panel-body { grid-template-columns: 1fr; }
      .cover-row-inputs { grid-template-columns: 1fr; }
      .sentence-row {
        grid-template-columns: 18px 18px minmax(108px, auto) minmax(0, 1fr);
        gap: 8px;
        padding: 11px 12px;
      }
      .row-side { grid-column: 4; justify-content: flex-end; }
      .semantic-card { grid-column: 1 / -1; }
      .action-dock { padding: 9px 10px; }
    }
  </style>
</head>
<body>
  """
        + svg_sprite
        + """
  <header class="toolbar">
    <div class="toolbar-inner">
      <div class="title-group">
        <span class="brand-mark" aria-hidden="true">
          <svg class="icon" width="16" height="16"><use href="#icon-scissors"></use></svg>
        </span>
        <div class="title-text">
          <h1>"""
        + escaped_title
        + """</h1>
          <div class="stats-line">
            <span class="stats-duration tc" id="duration-evolution"></span>
            <span class="badge badge-accent tc" id="compression-badge" hidden></span>
            <span class="badge badge-info tc" id="speed-badge" hidden></span>
            <span id="stats" aria-live="polite"></span>
          </div>
        </div>
      </div>
      <div class="toolbar-right">
        <button class="semantic-pill" id="semantic-pill" type="button" hidden></button>
        <button class="btn btn-icon btn-ghost" id="theme-toggle" type="button" title="切换明暗主题" aria-label="切换明暗主题">
          <svg class="icon" width="15" height="15" id="theme-toggle-icon"><use href="#icon-sun"></use></svg>
        </button>
      </div>
    </div>
  </header>

  <main>
    <details class="cover-panel" id="cover-panel" open hidden>
      <summary>
        <span>封面方案确认 · 主标题 / 场景标题 / 风格模板</span>
        <span class="cover-panel-summary-meta" id="cover-summary-meta"></span>
      </summary>
      <div class="cover-panel-body">
        <div class="cover-field-group">
          <div class="cover-field-label"><span>风格模板（点击样图切换）</span></div>
          <div class="cover-tpl-grid" id="cover-tpl-grid"></div>
        </div>
        <div class="cover-fields">
          <div class="cover-field-group">
            <div class="cover-field-label">
              <span>主标题（蓝白双行粗体）</span>
              <span style="font-weight:400;color:var(--ink-3)">第 1 行亮冰蓝钩子 · 第 2 行纯白结论</span>
            </div>
            <div class="cover-chips" id="cover-title-chips"></div>
            <div class="cover-row-inputs">
              <input class="cover-input" id="cover-line1" type="text" placeholder="第 1 行冰蓝钩子（如：AI 这么强）">
              <input class="cover-input" id="cover-line2" type="text" placeholder="第 2 行纯白答案（如：到底该解决什么问题）">
            </div>
          </div>
          <div class="cover-field-group" id="cover-aspect-group" hidden>
            <div class="cover-field-label">
              <span>输出画幅确认（检测到横屏原片）</span>
              <span style="font-weight:400;color:var(--ink-3)">决定正片输出方向与智能封面画幅</span>
            </div>
            <div class="cover-aspect-options" id="cover-aspect-options" role="radiogroup" aria-label="输出画幅确认">
              <button class="cover-chip cover-aspect-btn" type="button" data-aspect="16:9">保持横屏 16:9（仅出横版封面）</button>
              <button class="cover-chip cover-aspect-btn" type="button" data-aspect="9:16">导播改竖屏 9:16（仅出竖版封面）</button>
            </div>
          </div>
          <div class="cover-field-group">
            <div class="cover-field-label">
              <span>场景标题（左上角背景 / 活动信息，回车换行）</span>
            </div>
            <div class="cover-chips" id="cover-scene-chips"></div>
            <textarea class="cover-textarea" id="cover-scene-title" rows="2" placeholder="如：AI 实战公开课&#10;第四课 主题分享"></textarea>
          </div>
          <div class="cover-toggle-row">
            <label>
              <input type="checkbox" id="cover-first-frame" checked>
              <span id="cover-first-frame-label">将定版封面压入视频第 1 帧（9:16 无黑边，居中 3:4 视频号安全窗）</span>
            </label>
            <span style="color:var(--ink-3)">已同步生成同目录 <code>cover_brief.md</code></span>
          </div>
        </div>
      </div>
    </details>
    <div class="filter-strip">
      <div class="filter-pills" id="filter-pills" role="tablist" aria-label="筛选句子"></div>
      <button class="btn btn-sm btn-ghost" id="toggle-reasons-btn" type="button">展开全部理由</button>
    </div>
    <p class="hint" id="hint-bar">
      <span>单击保留句词块删/留单个词 · 点击已删句一键捞回 · 拖动左侧手柄调序 · <kbd>⌘Z</kbd> 撤销</span>
      <span id="media-hint"></span>
    </p>
    <section class="rows" id="rows" aria-label="字幕剪辑确认"></section>
  </main>

  <div class="dock-shell">
    <footer class="action-dock floating-dock">
      <div class="dock-left">
        <span id="edit-counter" class="tc">尚未手工微调</span>
        <button class="btn btn-sm btn-ghost" id="undo-button" type="button" disabled title="撤销（⌘Z）">
          <svg class="icon" width="13" height="13"><use href="#icon-undo"></use></svg><span>撤销</span>
        </button>
        <button class="btn btn-sm btn-ghost" id="redo-button" type="button" disabled title="重做（⇧⌘Z）">
          <svg class="icon" width="13" height="13"><use href="#icon-redo"></use></svg><span>重做</span>
        </button>
        <span class="confirmation-status" id="confirmation-status" hidden></span>
      </div>
      <div class="dock-actions" id="actions">
        <button class="btn btn-sm" id="open-studio-button" type="button" title="带着当前红线微调切入完整 Paper Edit Studio 精修波形与接缝">
          <svg class="icon" width="13" height="13"><use href="#icon-sliders"></use></svg><span>切去完整 Studio 精修</span>
        </button>
        <button class="btn btn-primary" id="export-button" type="button">导出 selection.json</button>
      </div>
    </footer>
  </div>

  <audio id="audition-audio" preload="none" hidden></audio>
  <div class="toast-host" id="toast-host" aria-live="polite"></div>
  <div class="inline-modal" id="inline-modal" hidden></div>

  <template id="token-template"><button type="button" class="token tok"></button></template>
  <script id="review-data" type="application/json">"""
        + embedded
        + """</script>
  <script>
    (() => {
      "use strict";

      const THEME_KEY = "talkcut.theme";
      const RISK_LABELS = {
        subject: "主语漂移",
        negation: "否定反转",
        negation_flip: "否定反转",
        condition: "前提遗漏",
        scope: "范围失真",
        contrast: "转折缺失",
        causation: "因果断层",
        attribution: "归属错位",
        reference: "指代悬空",
      };

      const payload = JSON.parse(document.getElementById("review-data").textContent);
      const rows = (payload.rows || []).map((row) => ({
        ...row,
        removed: new Set(
          (row.cuts || []).flatMap((cut) => {
            const indexes = [];
            for (let index = cut.start_token; index <= cut.end_token; index += 1) {
              indexes.push(index);
            }
            return indexes;
          }),
        ),
      }));
      const semanticItems = (payload.semantic_items || []).map((item, idx) => ({
        id: String(item.id || `sr_${idx + 1}`),
        risk_type: item.risk_type || "semantic",
        risk_label: item.risk_label || RISK_LABELS[item.risk_type] || "语义风险",
        severity: item.severity || "high",
        segment_ids: Array.isArray(item.segment_ids) ? item.segment_ids.map(String) : [],
        reason: String(item.reason || ""),
        status: item.status || "open",
      }));
      const retakeClusters = (payload.retake_clusters || []).map((cluster, idx) => {
        const takes = Array.isArray(cluster.takes)
          ? cluster.takes
          : [
              ...((cluster.dropped_segment_ids || []).map((id) => ({ segment_ids: [String(id)], selected: false, score: cluster.similarity ?? 0.85 }))),
              ...(cluster.kept_segment_id ? [{ segment_ids: [String(cluster.kept_segment_id)], selected: true, score: 1.0 }] : []),
            ];
        return {
          cluster_id: String(cluster.cluster_id || `rt_${idx + 1}`),
          kept_segment_id: cluster.kept_segment_id ? String(cluster.kept_segment_id) : (takes.find((t) => t.selected)?.segment_ids?.[0] || null),
          similarity: Number(cluster.similarity ?? takes[0]?.score ?? 0.88),
          takes,
        };
      });

      const confirmUrl = payload.confirm_url || null;
      const mediaUrl = payload.media_url || null;
      const openStudioUrl = payload.open_studio_url || null;
      const pacingSpeed = Number(payload.pacing_speed) > 0 ? Number(payload.pacing_speed) : 1.0;
      const sourceDurationMs = Number(payload.source_duration_ms) || rows.reduce((m, r) => Math.max(m, r.end_ms || 0), 0);

      const rowsElement = document.getElementById("rows");
      const statsElement = document.getElementById("stats");
      const durationEvolution = document.getElementById("duration-evolution");
      const compressionBadge = document.getElementById("compression-badge");
      const speedBadge = document.getElementById("speed-badge");
      const semanticPill = document.getElementById("semantic-pill");
      const filterPills = document.getElementById("filter-pills");
      const toggleReasonsBtn = document.getElementById("toggle-reasons-btn");
      const mediaHint = document.getElementById("media-hint");
      const tokenTemplate = document.getElementById("token-template");
      const exportButton = document.getElementById("export-button");
      const openStudioButton = document.getElementById("open-studio-button");
      const actionsElement = document.getElementById("actions");
      const confirmationStatus = document.getElementById("confirmation-status");
      const editCounter = document.getElementById("edit-counter");
      const undoButton = document.getElementById("undo-button");
      const redoButton = document.getElementById("redo-button");
      const themeToggle = document.getElementById("theme-toggle");
      const themeToggleIcon = document.getElementById("theme-toggle-icon");
      const auditionAudio = document.getElementById("audition-audio");
      const toastHost = document.getElementById("toast-host");
      const inlineModal = document.getElementById("inline-modal");

      const rowById = new Map(rows.map((row) => [row.id, row]));
      let rowOrderIds = rows.map((row) => row.id);
      let activeFilter = "all";
      let showAllReasons = false;
      let draggedElement = null;
      let editCount = 0;
      let semanticLocateCursor = 0;
      const expandedRetakes = new Set();

      // 50 步撤销 / 重做栈
      const UNDO_LIMIT = 50;
      const undoStack = [];
      const redoStack = [];

      // 单句 Range 音频试听状态
      let playingRowId = null;
      let auditionEndMs = 0;
      let auditionRaf = null;

      function applyTheme(theme, persist) {
        const next = theme === "light" ? "light" : "dark";
        document.documentElement.dataset.theme = next;
        if (persist) {
          try { localStorage.setItem(THEME_KEY, next); } catch { /* ignore */ }
        }
        if (themeToggleIcon) {
          themeToggleIcon.innerHTML = `<use href="#icon-${next === "dark" ? "sun" : "moon"}"></use>`;
        }
      }

      let initThemeVal = "dark";
      try {
        const saved = localStorage.getItem(THEME_KEY);
        if (saved === "light" || saved === "dark") initThemeVal = saved;
      } catch { /* ignore */ }
      applyTheme(initThemeVal, false);
      themeToggle?.addEventListener("click", () => {
        applyTheme(document.documentElement.dataset.theme === "dark" ? "light" : "dark", true);
      });

      function showToast(message, kind = "info") {
        const item = document.createElement("div");
        item.className = `toast toast-${kind}`;
        item.textContent = message;
        toastHost.appendChild(item);
        setTimeout(() => item.remove(), 2600);
      }

      function svgUse(name, size = 14) {
        return `<svg class="icon" width="${size}" height="${size}" aria-hidden="true"><use href="#icon-${name}"></use></svg>`;
      }

      function captureState() {
        return {
          orderIds: [...rowOrderIds],
          rows: rows.map((r) => ({ id: r.id, checked: Boolean(r.checked), removed: [...r.removed] })),
          semantics: semanticItems.map((s) => ({ id: s.id, status: s.status })),
        };
      }

      function restoreState(snap) {
        rowOrderIds = [...snap.orderIds];
        const map = new Map(snap.rows.map((s) => [s.id, s]));
        for (const row of rows) {
          const item = map.get(row.id);
          if (!item) continue;
          row.checked = item.checked;
          row.removed = new Set(item.removed);
        }
        const smap = new Map(snap.semantics.map((s) => [s.id, s.status]));
        for (const s of semanticItems) {
          if (smap.has(s.id)) s.status = smap.get(s.id);
        }
        renderAll();
      }

      function pushUndo(label, before) {
        undoStack.push({ label, before, after: captureState() });
        if (undoStack.length > UNDO_LIMIT) undoStack.shift();
        redoStack.length = 0;
        editCount += 1;
        syncUndoUi();
      }

      function performUndo() {
        if (!undoStack.length) return;
        const entry = undoStack.pop();
        redoStack.push(entry);
        editCount = Math.max(0, editCount - 1);
        restoreState(entry.before);
        syncUndoUi();
        showToast(`已撤销：${entry.label}`);
      }

      function performRedo() {
        if (!redoStack.length) return;
        const entry = redoStack.pop();
        undoStack.push(entry);
        editCount += 1;
        restoreState(entry.after);
        syncUndoUi();
        showToast(`已重做：${entry.label}`);
      }

      function syncUndoUi() {
        undoButton.disabled = undoStack.length === 0;
        redoButton.disabled = redoStack.length === 0;
        editCounter.textContent = editCount > 0 ? `已手工微调 ${editCount} 处` : "尚未手工微调";
      }

      undoButton?.addEventListener("click", performUndo);
      redoButton?.addEventListener("click", performRedo);
      document.addEventListener("keydown", (event) => {
        if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "z") {
          event.preventDefault();
          if (event.shiftKey) performRedo();
          else performUndo();
        }
      });

      function visibleRows() {
        const domNodes = [...rowsElement.querySelectorAll(".sentence-row")];
        if (activeFilter === "all" && domNodes.length === rows.length) {
          return domNodes.map((element) => rowById.get(element.dataset.rowId)).filter(Boolean);
        }
        return rowOrderIds.map((id) => rowById.get(id)).filter(Boolean);
      }

      function formatTimestamp(valueMs) {
        const totalSeconds = Math.max(0, Math.floor(Number(valueMs) / 1000));
        const minutes = Math.floor(totalSeconds / 60);
        const seconds = totalSeconds % 60;
        return `${String(minutes).padStart(2, "0")}:${String(seconds).padStart(2, "0")}`;
      }

      function formatDuration(valueMs) {
        const totalSeconds = Math.max(0, Math.round(valueMs / 1000));
        const minutes = Math.floor(totalSeconds / 60);
        const seconds = totalSeconds % 60;
        return minutes ? `${minutes}分${String(seconds).padStart(2, "0")}秒` : `${seconds}秒`;
      }

      function removedRanges(row) {
        const indexes = [...row.removed]
          .filter((index) => Number.isInteger(index) && index >= 0 && index < row.tokens.length)
          .sort((left, right) => left - right);
        const ranges = [];
        indexes.forEach((index) => {
          const last = ranges[ranges.length - 1];
          if (!last || index > last.end_token + 1) {
            ranges.push({ start_token: index, end_token: index });
          } else {
            last.end_token = index;
          }
        });
        return ranges;
      }

      function keptDuration(row) {
        if (!row.checked) return 0;
        if (!row.tokens.length) return Math.max(0, row.end_ms - row.start_ms);
        return row.tokens.reduce((total, token, index) => (
          row.removed.has(index) ? total : total + Math.max(0, token.end_ms - token.start_ms)
        ), 0);
      }

      function openSemanticItems() {
        return semanticItems.filter((item) => item.status === "open");
      }

      function updateStats() {
        const kept = rows.filter((row) => row.checked).length;
        const duration = rows.reduce((total, row) => total + keptDuration(row), 0);
        statsElement.textContent = `保留 ${kept} / ${rows.length} 句 · 预计成片 ${formatDuration(duration)}`;
        if (durationEvolution) {
          durationEvolution.innerHTML = `原片 ${formatTimestamp(sourceDurationMs)} → <strong>${formatTimestamp(duration)}</strong>`;
        }
        if (compressionBadge) {
          if (sourceDurationMs > 0) {
            const pct = Math.max(0, Math.min(100, ((1 - duration / sourceDurationMs) * 100))).toFixed(1);
            compressionBadge.textContent = `-${pct}%`;
            compressionBadge.hidden = false;
          } else {
            compressionBadge.hidden = true;
          }
        }
        if (speedBadge) {
          if (pacingSpeed > 1.01) {
            speedBadge.textContent = `${pacingSpeed}× 加速后 ${formatTimestamp(duration / pacingSpeed)}`;
            speedBadge.hidden = false;
          } else {
            speedBadge.hidden = true;
          }
        }
        if (semanticPill) {
          if (!semanticItems.length) {
            semanticPill.hidden = true;
          } else {
            const openCount = openSemanticItems().length;
            semanticPill.hidden = false;
            semanticPill.classList.toggle("is-clear", openCount === 0);
            semanticPill.innerHTML = openCount > 0
              ? `<span class="pulse-dot"></span><span>${openCount} 处反审建议</span>`
              : `${svgUse("check-circle", 13)}<span>反审已清零</span>`;
          }
        }
        renderFilters();
      }

      function alertNeedsToken() {
        showToast("保留句至少需要保留一个词；若要整句删除请取消勾选。", "warn");
      }

      // 与 _join_token_text 一致：相邻 ASCII 字母词块间补一个不可点击空格。
      function needsAsciiSpace(previousText, currentText) {
        return /[A-Za-z]$/.test(previousText) && /^[A-Za-z]/.test(currentText);
      }

      // ---------- 单句 Range 音频试听 ----------

      function stopAudition() {
        if (auditionRaf) { cancelAnimationFrame(auditionRaf); auditionRaf = null; }
        auditionAudio.pause();
        playingRowId = null;
        rowsElement.querySelectorAll(".audition-btn.is-playing").forEach((btn) => {
          btn.classList.remove("is-playing");
          btn.innerHTML = svgUse("volume", 13);
        });
      }

      function tickAudition() {
        auditionRaf = null;
        if (auditionAudio.paused || !playingRowId) { stopAudition(); return; }
        if (auditionAudio.currentTime * 1000 >= auditionEndMs - 20) {
          stopAudition();
          return;
        }
        auditionRaf = requestAnimationFrame(tickAudition);
      }

      function toggleAuditionRow(row, btn) {
        if (!mediaUrl) return;
        if (playingRowId === row.id) {
          stopAudition();
          return;
        }
        stopAudition();
        playingRowId = row.id;
        auditionEndMs = row.end_ms;
        btn.classList.add("is-playing");
        btn.innerHTML = '<span class="eq-bars" aria-hidden="true"><i></i><i></i><i></i></span>';
        if (!auditionAudio.getAttribute("src")) {
          auditionAudio.src = mediaUrl;
        }
        const startSec = Math.max(0, (row.start_ms || 0) / 1000);
        const startPlay = () => {
          auditionAudio.currentTime = startSec;
          auditionAudio.play().then(() => {
            auditionRaf = requestAnimationFrame(tickAudition);
          }).catch(() => {
            stopAudition();
            showToast("音频试听启动失败，请重试", "warn");
          });
        };
        if (auditionAudio.readyState >= 1) startPlay();
        else auditionAudio.addEventListener("loadedmetadata", startPlay, { once: true });
      }

      // ---------- 筛选条 ----------

      function renderFilters() {
        const kept = rows.filter((r) => r.checked).length;
        const dropped = rows.length - kept;
        const openSr = openSemanticItems().length;
        const pills = [
          { key: "all", label: `全部 ${rows.length}` },
          { key: "kept", label: `仅保留 ${kept}` },
          { key: "dropped", label: `仅已删 ${dropped}` },
        ];
        if (semanticItems.length) pills.push({ key: "semantic", label: `反审建议 ${openSr}`, warn: openSr > 0 });
        if (retakeClusters.length) pills.push({ key: "retakes", label: `重读簇 ${retakeClusters.length}` });
        filterPills.innerHTML = pills.map((p) => `
          <button class="filter-pill ${activeFilter === p.key ? "is-active" : ""} ${p.warn ? "is-warn-pill" : ""}" type="button" data-filter="${p.key}">
            ${p.label}
          </button>`).join("");
        filterPills.querySelectorAll(".filter-pill").forEach((btn) => {
          btn.addEventListener("click", () => {
            activeFilter = btn.dataset.filter;
            renderAll();
          });
        });
      }

      toggleReasonsBtn?.addEventListener("click", () => {
        showAllReasons = !showAllReasons;
        document.body.classList.toggle("show-all-reasons", showAllReasons);
        toggleReasonsBtn.textContent = showAllReasons ? "收起全部理由" : "展开全部理由";
      });

      semanticPill?.addEventListener("click", () => {
        const open = openSemanticItems();
        if (!open.length) return;
        const item = open[semanticLocateCursor % open.length];
        semanticLocateCursor += 1;
        const segId = item.segment_ids[0];
        if (activeFilter !== "all" && activeFilter !== "semantic") {
          activeFilter = "all";
          renderAll();
        }
        const node = rowsElement.querySelector(`.sentence-row[data-row-id="${CSS.escape(segId)}"]`);
        if (node) {
          node.scrollIntoView({ block: "center", behavior: "smooth" });
          node.classList.add("flash-locate");
          setTimeout(() => node.classList.remove("flash-locate"), 900);
        }
      });

      // ---------- 重读簇索引 ----------

      function retakeInfo() {
        const hiddenDiscarded = new Set();
        const byKept = new Map();
        const allClusterIds = new Set();
        for (const c of retakeClusters) {
          for (const t of c.takes) for (const id of t.segment_ids || []) allClusterIds.add(id);
          if (c.kept_segment_id && c.takes.length > 1) {
            byKept.set(c.kept_segment_id, c);
            if (!expandedRetakes.has(c.cluster_id)) {
              for (const t of c.takes) {
                if (t.selected) continue;
                for (const id of t.segment_ids || []) {
                  if (id !== c.kept_segment_id) hiddenDiscarded.add(id);
                }
              }
            }
          }
        }
        return { hiddenDiscarded, byKept, allClusterIds };
      }

      function renderRetakeCluster(cluster) {
        const wrap = document.createElement("div");
        wrap.className = "retake-wrap";
        const expanded = expandedRetakes.has(cluster.cluster_id);
        const discardedCount = Math.max(1, cluster.takes.length - 1);
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "retake-pill";
        btn.innerHTML = `${svgUse("refresh", 12)}<span>重读 ×${discardedCount} 已淘汰 · 保留末遍（相似度 ${cluster.similarity.toFixed(2)}）</span>${svgUse(expanded ? "chevron-down" : "chevron-right", 12)}`;
        btn.addEventListener("click", () => {
          if (expandedRetakes.has(cluster.cluster_id)) expandedRetakes.delete(cluster.cluster_id);
          else expandedRetakes.add(cluster.cluster_id);
          renderAll();
        });
        wrap.appendChild(btn);

        if (expanded) {
          const drawer = document.createElement("div");
          drawer.className = "retake-drawer";
          cluster.takes.forEach((take, idx) => {
            const firstId = (take.segment_ids || [])[0];
            const r = rowById.get(firstId);
            const item = document.createElement("div");
            item.className = `retake-item${take.selected ? " is-selected" : ""}`;
            const label = document.createElement("div");
            label.innerHTML = `<div>${escapeText(take.heard_text || r?.text || firstId || "")}</div><div class="tc" style="font-size:11px;color:var(--ink-3);margin-top:2px">Take ${idx + 1}/${cluster.takes.length}${take.selected ? " · 当前选用" : ""}</div>`;
            const acts = document.createElement("div");
            acts.style.display = "flex";
            acts.style.gap = "5px";
            if (!take.selected) {
              const chooseBtn = document.createElement("button");
              chooseBtn.type = "button";
              chooseBtn.className = "btn btn-sm btn-primary";
              chooseBtn.textContent = "改选此遍";
              chooseBtn.addEventListener("click", () => {
                const before = captureState();
                const allIds = cluster.takes.flatMap((t) => t.segment_ids || []);
                const chosenSet = new Set(take.segment_ids || []);
                cluster.takes.forEach((t, ti) => { t.selected = ti === idx; });
                cluster.kept_segment_id = firstId || cluster.kept_segment_id;
                for (const id of allIds) {
                  const targetRow = rowById.get(id);
                  if (targetRow) targetRow.checked = chosenSet.has(id);
                }
                pushUndo(`改选 Take ${idx + 1}`, before);
                renderAll();
              });
              acts.appendChild(chooseBtn);
            } else {
              const tag = document.createElement("span");
              tag.className = "badge badge-ok";
              tag.textContent = "已选用";
              acts.appendChild(tag);
            }
            item.append(label, acts);
            drawer.appendChild(item);
          });
          wrap.appendChild(drawer);
        }
        return wrap;
      }

      function escapeText(value) {
        const d = document.createElement("div");
        d.textContent = String(value ?? "");
        return d.innerHTML;
      }

      function openSemanticForRow(rowId) {
        return semanticItems.filter((item) => item.status === "open" && item.segment_ids.includes(rowId));
      }

      function renderRow(row) {
        const srList = openSemanticForRow(row.id);
        const element = document.createElement("article");
        element.className = `sentence-row${row.checked ? " checked" : ""}${srList.length ? " has-semantic" : ""}`;
        element.dataset.rowId = row.id;

        const dragHandle = document.createElement("button");
        dragHandle.className = "drag-handle";
        dragHandle.type = "button";
        dragHandle.draggable = true;
        dragHandle.innerHTML = svgUse("grip-vertical", 14);
        dragHandle.title = "拖动调整顺序";
        dragHandle.setAttribute("aria-label", `拖动句子 ${row.id} 调整顺序`);
        dragHandle.addEventListener("dragstart", (event) => {
          draggedElement = element;
          element.classList.add("dragging");
          event.dataTransfer.effectAllowed = "move";
          event.dataTransfer.setData("text/plain", row.id);
        });
        dragHandle.addEventListener("dragend", () => {
          element.classList.remove("dragging");
          draggedElement = null;
          const nextOrder = [...rowsElement.querySelectorAll(".sentence-row")].map((n) => n.dataset.rowId);
          if (activeFilter === "all" && nextOrder.length === rowOrderIds.length) {
            rowOrderIds = nextOrder;
          }
        });

        const checkbox = document.createElement("input");
        checkbox.type = "checkbox";
        checkbox.checked = row.checked;
        checkbox.setAttribute("aria-label", `保留句子 ${row.id}`);
        checkbox.addEventListener("change", () => {
          if (checkbox.checked && row.tokens.length && row.removed.size >= row.tokens.length) {
            checkbox.checked = false;
            alertNeedsToken();
            return;
          }
          const before = captureState();
          row.checked = checkbox.checked;
          pushUndo(row.checked ? "捞回句子" : "删除句子", before);
          renderAll();
        });

        const metaCol = document.createElement("div");
        metaCol.className = "meta-col";
        if (mediaUrl) {
          const playBtn = document.createElement("button");
          playBtn.type = "button";
          playBtn.className = "audition-btn";
          playBtn.title = "秒播本句原音";
          playBtn.setAttribute("aria-label", `试听句子 ${row.id}`);
          playBtn.innerHTML = svgUse("volume", 13);
          playBtn.addEventListener("click", (ev) => {
            ev.stopPropagation();
            toggleAuditionRow(row, playBtn);
          });
          metaCol.appendChild(playBtn);
        }
        const timestamp = document.createElement("time");
        timestamp.className = "timestamp";
        timestamp.textContent = `${formatTimestamp(row.start_ms)}–${formatTimestamp(row.end_ms)}`;
        metaCol.appendChild(timestamp);

        const content = document.createElement("div");
        content.className = "content";
        if (row.tokens.length) {
          const tokens = document.createElement("div");
          tokens.className = "tokens";
          row.tokens.forEach((token, index) => {
            if (index > 0 && needsAsciiSpace(row.tokens[index - 1].text, token.text)) {
              tokens.appendChild(document.createTextNode(" "));
            }
            const tokenButton = tokenTemplate.content.firstElementChild.cloneNode(true);
            tokenButton.textContent = token.text;
            tokenButton.classList.toggle("deleted", row.removed.has(index));
            tokenButton.title = row.checked ? "点击删除或恢复该词" : "点击此行可捞回整句";
            tokenButton.addEventListener("click", (ev) => {
              if (!row.checked) return;
              ev.stopPropagation();
              const before = captureState();
              if (row.removed.has(index)) {
                row.removed.delete(index);
                pushUndo(`恢复词「${token.text}」`, before);
              } else {
                const keptCount = row.tokens.length - row.removed.size;
                if (row.checked && keptCount <= 1) {
                  alertNeedsToken();
                  return;
                }
                row.removed.add(index);
                pushUndo(`删词「${token.text}」`, before);
              }
              tokenButton.classList.toggle("deleted", row.removed.has(index));
              updateStats();
            });
            tokens.appendChild(tokenButton);
          });
          content.appendChild(tokens);
        } else {
          const plainText = document.createElement("div");
          plainText.className = "plain-text";
          plainText.textContent = row.text;
          content.appendChild(plainText);
        }

        if (row.reason || (row.labels && row.labels.length)) {
          const inlineReason = document.createElement("div");
          inlineReason.className = "reason-inline";
          const labelPart = (row.labels || []).length ? `[${row.labels.join(" · ")}] ` : "";
          inlineReason.textContent = `${labelPart}${row.reason || ""}`;
          content.appendChild(inlineReason);
        }

        const side = document.createElement("div");
        side.className = "row-side";
        if (row.reason || (row.labels && row.labels.length)) {
          const wrap = document.createElement("div");
          wrap.className = "reason-wrap";
          const shortLabel = (row.labels && row.labels[0]) || (row.reason || "").slice(0, 12);
          wrap.innerHTML = `<span class="reason-tag">${escapeText(shortLabel)}</span><div class="reason-tooltip">${escapeText(row.reason || "")}${row.labels && row.labels.length ? `<div style="margin-top:4px;color:var(--ink-3)">${escapeText(row.labels.join(" · "))}</div>` : ""}</div>`;
          side.appendChild(wrap);
        }
        if (!row.checked) {
          const restoreBtn = document.createElement("button");
          restoreBtn.type = "button";
          restoreBtn.className = "btn btn-sm btn-ok";
          restoreBtn.innerHTML = `${svgUse("undo", 12)}<span>捞回</span>`;
          restoreBtn.addEventListener("click", (ev) => {
            ev.stopPropagation();
            const before = captureState();
            row.checked = true;
            pushUndo("捞回句子", before);
            renderAll(row.id);
          });
          side.appendChild(restoreBtn);
        }

        element.append(dragHandle, checkbox, metaCol, content, side);

        // 点击整条删除句空白处即可一键捞回
        element.addEventListener("click", (ev) => {
          if (row.checked) return;
          if (ev.target.closest("button, input, .semantic-card")) return;
          const before = captureState();
          row.checked = true;
          pushUndo("捞回句子", before);
          renderAll(row.id);
        });

        // 语义反审行内处置卡
        for (const sr of srList) {
          const card = document.createElement("div");
          card.className = "semantic-card";
          card.innerHTML = `
            <div class="semantic-card-copy">
              <span class="badge badge-warn" style="margin-right:6px">${svgUse("shield-alert", 11)}反审 · ${escapeText(sr.risk_label)}</span>
              <span>${escapeText(sr.reason || "删除此句可能导致语义断层")}</span>
            </div>
            <div class="semantic-card-actions">
              <button class="btn btn-sm btn-ok" type="button" data-sr="restore">${svgUse("check", 12)}一键捞回此句</button>
              <button class="btn btn-sm btn-ghost" type="button" data-sr="dismiss">保持删除</button>
            </div>`;
          card.querySelector('[data-sr="restore"]')?.addEventListener("click", (ev) => {
            ev.stopPropagation();
            const before = captureState();
            sr.status = "restored";
            for (const sid of sr.segment_ids) {
              const target = rowById.get(sid);
              if (target) target.checked = true;
            }
            pushUndo(`反审捞回（${sr.risk_label}）`, before);
            renderAll(row.id);
          });
          card.querySelector('[data-sr="dismiss"]')?.addEventListener("click", (ev) => {
            ev.stopPropagation();
            const before = captureState();
            sr.status = "dismissed";
            pushUndo("忽略反审提醒", before);
            renderAll();
          });
          element.appendChild(card);
        }

        return element;
      }

      function renderAll(flashRowId = null) {
        rowsElement.innerHTML = "";
        const rt = retakeInfo();
        const ordered = rowOrderIds.map((id) => rowById.get(id)).filter(Boolean);
        for (const row of ordered) {
          if (activeFilter === "kept" && !row.checked) continue;
          if (activeFilter === "dropped" && row.checked) continue;
          if (activeFilter === "semantic" && !openSemanticForRow(row.id).length) continue;
          if (activeFilter === "retakes" && !rt.allClusterIds.has(row.id)) continue;
          if (activeFilter === "all" && rt.hiddenDiscarded.has(row.id)) continue;
          const cluster = rt.byKept.get(row.id);
          if (cluster) rowsElement.appendChild(renderRetakeCluster(cluster));
          const node = renderRow(row);
          if (flashRowId && row.id === flashRowId) {
            node.classList.add("flash-restore");
            setTimeout(() => node.classList.remove("flash-restore"), 650);
          }
          rowsElement.appendChild(node);
        }
        updateStats();
        syncUndoUi();
      }

      rowsElement.addEventListener("dragover", (event) => {
        if (!draggedElement) return;
        event.preventDefault();
        const target = event.target.closest(".sentence-row");
        if (!target || target === draggedElement) return;
        const bounds = target.getBoundingClientRect();
        const insertBefore = event.clientY < bounds.top + bounds.height / 2;
        rowsElement.insertBefore(
          draggedElement,
          insertBefore ? target : target.nextSibling,
        );
      });
      rowsElement.addEventListener("drop", (event) => event.preventDefault());

      if (mediaHint) {
        mediaHint.textContent = mediaUrl ? "单句音频试听已就绪" : "使用 pe review --serve --open 可开启单句音频试听";
      }

      const coverBrief = payload.cover_brief && typeof payload.cover_brief === "object" ? payload.cover_brief : null;
      const coverState = coverBrief
        ? {
            template: String(coverBrief.template || "scene-dual-blue"),
            line1: String(coverBrief.main_title_line1 || coverBrief.headline || ""),
            line2: String(coverBrief.main_title_line2 || coverBrief.subhead || ""),
            scene_title: String(coverBrief.scene_title || ""),
            embed_first_frame: coverBrief.embed_first_frame !== false,
            source_orientation: coverBrief.source_orientation === "landscape" ? "landscape" : "portrait",
            target_aspect:
              coverBrief.source_orientation === "landscape"
                ? (coverBrief.target_aspect === "9:16" ? "9:16" : "16:9")
                : "9:16",
          }
        : null;

      function initCoverPanel() {
        const panel = document.getElementById("cover-panel");
        if (!panel || !coverBrief || !coverState) return;
        panel.hidden = false;
        const tplGrid = document.getElementById("cover-tpl-grid");
        const titleChips = document.getElementById("cover-title-chips");
        const sceneChips = document.getElementById("cover-scene-chips");
        const aspectGroup = document.getElementById("cover-aspect-group");
        const aspectOptions = document.getElementById("cover-aspect-options");
        const inputL1 = document.getElementById("cover-line1");
        const inputL2 = document.getElementById("cover-line2");
        const inputScene = document.getElementById("cover-scene-title");
        const chkFirst = document.getElementById("cover-first-frame");
        const chkFirstLabel = document.getElementById("cover-first-frame-label");
        const summaryMeta = document.getElementById("cover-summary-meta");
        const sampleUris = coverBrief.sample_data_uris || {};

        function refreshSummary() {
          if (!summaryMeta) return;
          const tObj = (coverBrief.templates || []).find((t) => t.id === coverState.template);
          const tName = tObj ? (tObj.short_name || tObj.name || tObj.id) : coverState.template;
          const mainText = [coverState.line1, coverState.line2].filter(Boolean).join(" / ") || "未填写主标题";
          const aspectTag = coverState.source_orientation === "landscape" ? ` ｜ 输出 ${coverState.target_aspect}` : "";
          summaryMeta.textContent = `${tName}${aspectTag} ｜ ${mainText}`;
        }

        function refreshFirstFrameLabel() {
          if (!chkFirstLabel) return;
          if (coverState.target_aspect === "16:9") {
            chkFirstLabel.textContent = "将定版封面压入视频第 1 帧（16:9 横版母版）";
          } else {
            chkFirstLabel.textContent = "将定版封面压入视频第 1 帧（9:16 无黑边，居中 3:4 视频号安全窗）";
          }
        }

        function syncChipHighlights() {
          titleChips?.querySelectorAll(".cover-chip").forEach((btn) => {
            btn.classList.toggle(
              "is-active",
              btn.dataset.l1 === coverState.line1 && btn.dataset.l2 === coverState.line2,
            );
          });
          sceneChips?.querySelectorAll(".cover-chip").forEach((btn) => {
            btn.classList.toggle("is-active", btn.dataset.scene === coverState.scene_title);
          });
          tplGrid?.querySelectorAll(".cover-tpl-card").forEach((card) => {
            card.classList.toggle("is-selected", card.dataset.tpl === coverState.template);
          });
          aspectOptions?.querySelectorAll(".cover-aspect-btn").forEach((btn) => {
            const selected = btn.dataset.aspect === coverState.target_aspect;
            btn.classList.toggle("is-active", selected);
            btn.setAttribute("aria-pressed", selected ? "true" : "false");
          });
          refreshFirstFrameLabel();
          refreshSummary();
        }

        if (aspectGroup) {
          if (coverState.source_orientation === "landscape") {
            aspectGroup.hidden = false;
            aspectOptions?.querySelectorAll(".cover-aspect-btn").forEach((btn) => {
              btn.addEventListener("click", () => {
                coverState.target_aspect = btn.dataset.aspect === "9:16" ? "9:16" : "16:9";
                syncChipHighlights();
              });
            });
          } else {
            aspectGroup.hidden = true;
            coverState.target_aspect = "9:16";
          }
        }

        if (tplGrid) {
          tplGrid.innerHTML = "";
          (coverBrief.templates || []).forEach((tpl) => {
            const btn = document.createElement("button");
            btn.type = "button";
            btn.className = "cover-tpl-card";
            btn.dataset.tpl = tpl.id;
            const imgSrc = sampleUris[tpl.id] || "";
            if (imgSrc) {
              const imgEl = document.createElement("img");
              imgEl.src = imgSrc;
              imgEl.alt = String(tpl.short_name || tpl.name || tpl.id);
              btn.appendChild(imgEl);
            }
            const nameEl = document.createElement("div");
            nameEl.className = "cover-tpl-name";
            nameEl.textContent = String(tpl.short_name || tpl.name || tpl.id);
            const descEl = document.createElement("div");
            descEl.className = "cover-tpl-desc";
            descEl.textContent = String(tpl.recommended_for || tpl.tagline || "");
            btn.append(nameEl, descEl);
            btn.addEventListener("click", () => {
              coverState.template = tpl.id;
              syncChipHighlights();
            });
            tplGrid.appendChild(btn);
          });
        }

        if (titleChips) {
          titleChips.innerHTML = "";
          (coverBrief.main_title_options || []).forEach((opt) => {
            const btn = document.createElement("button");
            btn.type = "button";
            btn.className = "cover-chip";
            btn.dataset.l1 = String(opt.line1 || "");
            btn.dataset.l2 = String(opt.line2 || "");
            btn.title = String(opt.rationale || "");
            btn.textContent = [opt.line1, opt.line2].filter(Boolean).join(" / ");
            btn.addEventListener("click", () => {
              coverState.line1 = btn.dataset.l1;
              coverState.line2 = btn.dataset.l2;
              if (inputL1) inputL1.value = coverState.line1;
              if (inputL2) inputL2.value = coverState.line2;
              syncChipHighlights();
            });
            titleChips.appendChild(btn);
          });
        }

        if (sceneChips) {
          sceneChips.innerHTML = "";
          (coverBrief.scene_title_options || []).forEach((opt) => {
            const btn = document.createElement("button");
            btn.type = "button";
            btn.className = "cover-chip";
            btn.dataset.scene = String(opt.text || "");
            btn.title = String(opt.rationale || "");
            btn.textContent = String(opt.text || "").split("\\n").join(" / ");
            btn.addEventListener("click", () => {
              coverState.scene_title = btn.dataset.scene;
              if (inputScene) inputScene.value = coverState.scene_title;
              syncChipHighlights();
            });
            sceneChips.appendChild(btn);
          });
        }

        if (inputL1) {
          inputL1.value = coverState.line1;
          inputL1.addEventListener("input", () => {
            coverState.line1 = inputL1.value.trim();
            syncChipHighlights();
          });
        }
        if (inputL2) {
          inputL2.value = coverState.line2;
          inputL2.addEventListener("input", () => {
            coverState.line2 = inputL2.value.trim();
            syncChipHighlights();
          });
        }
        if (inputScene) {
          inputScene.value = coverState.scene_title;
          inputScene.addEventListener("input", () => {
            coverState.scene_title = inputScene.value.trim();
            syncChipHighlights();
          });
        }
        if (chkFirst) {
          chkFirst.checked = Boolean(coverState.embed_first_frame);
          chkFirst.addEventListener("change", () => {
            coverState.embed_first_frame = Boolean(chkFirst.checked);
          });
        }
        syncChipHighlights();
      }

      initCoverPanel();
      renderAll();

      function selectionPayload() {
        const exportRows = visibleRows().map((row) => {
          const output = {
            id: row.id,
            checked: Boolean(row.checked),
            text: row.text,
            cuts: removedRanges(row),
          };
          if (Object.prototype.hasOwnProperty.call(row, "nudge")) {
            output.nudge = row.nudge;
          }
          return output;
        });
        const base = {
          rows: exportRows,
          order: visibleRows().filter((row) => row.checked).map((row) => row.id),
          source: "review_html",
        };
        if (semanticItems.length) {
          base.semantic_resolutions = semanticItems
            .filter((s) => s.status !== "open")
            .map((s) => ({ id: s.id, action: s.status === "restored" ? "restore" : "dismiss" }));
        }
        if (coverState) {
          base.cover_selection = {
            template: coverState.template,
            headline: coverState.line1,
            subhead: coverState.line2,
            main_title_line1: coverState.line1,
            main_title_line2: coverState.line2,
            scene_title: coverState.scene_title,
            embed_first_frame: Boolean(coverState.embed_first_frame),
            source_orientation: coverState.source_orientation,
            target_aspect: coverState.target_aspect,
          };
        }
        return base;
      }

      function downloadSelection() {
        const json = JSON.stringify(selectionPayload(), null, 2);
        const url = URL.createObjectURL(new Blob([json], { type: "application/json;charset=utf-8" }));
        const link = document.createElement("a");
        link.href = url;
        link.download = "selection.json";
        document.body.appendChild(link);
        link.click();
        link.remove();
        setTimeout(() => URL.revokeObjectURL(url), 0);
        showToast("已下载 selection.json", "ok");
      }

      function showModal(htmlContent) {
        inlineModal.innerHTML = `<div class="inline-modal-card">${htmlContent}</div>`;
        inlineModal.hidden = false;
      }

      function closeModal() {
        inlineModal.hidden = true;
        inlineModal.innerHTML = "";
      }

      inlineModal?.addEventListener("click", (ev) => {
        if (ev.target === inlineModal) closeModal();
      });

      // 一键切去完整 Paper Edit Studio 精修
      openStudioButton?.addEventListener("click", async () => {
        if (openStudioUrl) {
          openStudioButton.disabled = true;
          try {
            const resp = await fetch(openStudioUrl, {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify(selectionPayload()),
            });
            const data = await resp.json().catch(() => ({}));
            if (!resp.ok || data.ok === false) throw new Error(`HTTP ${resp.status}`);
            if (data.studio_url) {
              window.location.href = data.studio_url;
              return;
            }
            confirmationStatus.textContent = "已保存调整并通知终端启动 Paper Edit Studio";
            confirmationStatus.hidden = false;
            showToast("正在切换到完整 Studio 工作台…", "ok");
          } catch {
            openStudioButton.disabled = false;
            showToast("切换 Studio 失败，可先下载 selection.json", "warn");
          }
          return;
        }
        const cmd = "pe studio --open";
        showModal(`
          <h3>打开完整 Paper Edit Studio</h3>
          <p>当前为离线静态确认页。请先下载最新的 <code>selection.json</code>，然后在终端运行下方命令启动完整波形与接缝工作台：</p>
          <div class="cmd-box">${cmd}</div>
          <div style="display:flex;justify-content:flex-end;gap:8px">
            <button class="btn btn-sm" type="button" data-m="copy">复制命令</button>
            <button class="btn btn-sm btn-primary" type="button" data-m="close">知道了</button>
          </div>`);
        inlineModal.querySelector('[data-m="copy"]')?.addEventListener("click", () => {
          navigator.clipboard?.writeText(cmd).then(() => showToast("命令已复制", "ok"));
        });
        inlineModal.querySelector('[data-m="close"]')?.addEventListener("click", closeModal);
      });

      async function submitConfirm() {
        exportButton.disabled = true;
        try {
          const response = await fetch(confirmUrl, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(selectionPayload()),
          });
          if (response.status !== 200) {
            throw new Error(`HTTP ${response.status}`);
          }
          exportButton.textContent = "✓ 已确认";
          confirmationStatus.textContent = "已确认，剪辑继续进行中，可关闭本页回到终端";
          confirmationStatus.hidden = false;
          showToast("已锁版并通知终端继续导出", "ok");
        } catch (error) {
          exportButton.disabled = false;
          showToast("确认失败，请重试或下载 selection.json 手动回传。", "warn");
        }
      }

      if (confirmUrl) {
        exportButton.textContent = "✓ 确认完成，继续剪辑";
        const downloadButton = document.createElement("button");
        downloadButton.className = "btn btn-sm";
        downloadButton.type = "button";
        downloadButton.innerHTML = `${svgUse("download", 13)}<span>下载 JSON</span>`;
        downloadButton.addEventListener("click", downloadSelection);
        actionsElement.insertBefore(downloadButton, exportButton);

        exportButton.addEventListener("click", () => {
          const unresolved = openSemanticItems();
          if (unresolved.length) {
            showModal(`
              <h3>尚有 ${unresolved.length} 条语义反审建议未处理</h3>
              <p>这些被删除句子可能影响上下文原意。建议先查看或一键捞回；若你已核对无误，也可直接确认锁版导出。</p>
              <div style="display:flex;justify-content:flex-end;gap:8px">
                <button class="btn btn-sm" type="button" data-m="review">先去查看</button>
                <button class="btn btn-sm btn-primary" type="button" data-m="proceed">仍要直接锁版</button>
              </div>`);
            inlineModal.querySelector('[data-m="review"]')?.addEventListener("click", () => {
              closeModal();
              semanticPill?.click();
            });
            inlineModal.querySelector('[data-m="proceed"]')?.addEventListener("click", () => {
              closeModal();
              submitConfirm();
            });
            return;
          }
          submitConfirm();
        });
      } else {
        exportButton.addEventListener("click", downloadSelection);
      }
    })();
  </script>
</body>
</html>
"""
    )


def _review_row(
    segment: TranscriptSegment,
    update: dict[str, Any],
    decision: dict[str, Any] | None,
) -> dict[str, Any]:
    tokens = segment.valid_tokens
    checked = bool(update.get("checked", True))
    text = str(update.get("text", segment.text))
    decision = decision if isinstance(decision, dict) else {}
    labels = decision.get("labels")
    row: dict[str, Any] = {
        "id": segment.id,
        "checked": checked,
        "text": text,
        "start_ms": segment.start_ms,
        "end_ms": segment.end_ms,
        "tokens": [
            {
                "text": token.text,
                "start_ms": token.start_ms,
                "end_ms": token.end_ms,
            }
            for token in tokens
        ],
        "cuts": _normalized_cuts(len(tokens), update.get("trim"), update.get("cuts")),
        "reason": str(decision.get("reason") or ""),
        "labels": [str(label) for label in labels] if isinstance(labels, list) else [],
    }
    if segment.speaker_id:
        row["speaker_id"] = segment.speaker_id
    if "nudge" in update:
        row["nudge"] = update["nudge"]
    return row


def _normalized_cuts(token_count: int, trim: Any, cuts: Any) -> list[dict[str, int]]:
    if token_count <= 0:
        return []
    trim_start, trim_end = _trim_bounds(token_count, trim)
    removed = set(range(0, trim_start))
    removed.update(range(trim_end + 1, token_count))
    if isinstance(cuts, list):
        for item in cuts:
            if not isinstance(item, dict):
                continue
            try:
                start = int(item.get("start_token"))
                end = int(item.get("end_token"))
            except (TypeError, ValueError):
                continue
            if start > end:
                start, end = end, start
            start = min(trim_end, max(trim_start, start))
            end = min(trim_end, max(trim_start, end))
            removed.update(range(start, end + 1))
    return _ranges(sorted(removed))


def _trim_bounds(token_count: int, trim: Any) -> tuple[int, int]:
    if not isinstance(trim, dict):
        return 0, token_count - 1
    try:
        start = int(trim.get("start_token", 0))
        end = int(trim.get("end_token", token_count - 1))
    except (TypeError, ValueError):
        return 0, token_count - 1
    start = max(0, start)
    end = min(token_count - 1, end)
    if start > end:
        return 0, token_count - 1
    return start, end


def _ranges(indexes: list[int]) -> list[dict[str, int]]:
    ranges: list[dict[str, int]] = []
    for index in indexes:
        if not ranges or index > ranges[-1]["end_token"] + 1:
            ranges.append({"start_token": index, "end_token": index})
        else:
            ranges[-1]["end_token"] = index
    return ranges
