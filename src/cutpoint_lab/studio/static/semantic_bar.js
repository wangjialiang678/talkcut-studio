/* 语义反审警告浮条、抽屉处置（零改字硬护栏）+ 多遍重读择优触发面板。 */
"use strict";

import { el, state, escapeHtml, markActive, postJson, tryApi, withCut, toast, activateInspectorTab } from "./shared.js";
import { icon } from "./icons.js";
import { renderRows, orderActive } from "./rows.js";
import { scheduleAutosave, flushPlanNow, applyPlanPayload } from "./plan.js";
import { auditionRange, segmentBaseId } from "./player.js";
import { captureSnapshot, pushHistory } from "./history.js";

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

let locateCursor = 0;

function openItems() {
  return (state.semanticReview?.items || []).filter((item) => !item.status || item.status === "open");
}

async function reloadEditorState() {
  const editorMod = await import("./editor.js");
  await editorMod.showEditor();
}

function applyServerRowsAndOrder(payload) {
  if (!payload || typeof payload !== "object") return false;
  let updated = false;
  if (Array.isArray(payload.rows) && payload.rows.length) {
    const byId = new Map(payload.rows.map((r) => [r.id, r]));
    for (const row of state.rows) {
      const next = byId.get(row.id);
      if (!next) continue;
      row.checked = Boolean(next.checked);
      if (typeof next.text === "string" && next.text.length) row.text = next.text;
      if (next.trim) row.trim = next.trim;
      else delete row.trim;
      if (Array.isArray(next.cuts) && next.cuts.length) row.cuts = next.cuts;
      else delete row.cuts;
      if (next.nudge && (next.nudge.start_ms || next.nudge.end_ms)) row.nudge = next.nudge;
      else delete row.nudge;
      if (next.role) row.role = next.role;
      else delete row.role;
      if (next.locked) row.locked = true;
      else delete row.locked;
    }
    updated = true;
  }
  if (Array.isArray(payload.order)) {
    state.order = [...payload.order];
    updated = true;
  }
  if (payload.report && typeof payload.report === "object") {
    state.semanticReview = payload.report;
  }
  if (payload.plan && Array.isArray(payload.plan.ranges)) {
    applyPlanPayload(payload.plan);
  }
  return updated;
}

function applyTokenRangeFallback(row, item) {
  if (!row || !Array.isArray(row.cuts) || !row.cuts.length) return;
  const ranges = [];
  if (item.token_range && typeof item.token_range === "object") ranges.push(item.token_range);
  if (Array.isArray(item.restore_token_cuts)) {
    for (const entry of item.restore_token_cuts) {
      if (entry && typeof entry === "object") ranges.push(entry);
    }
  }
  if (!ranges.length) return;

  const removeIndexes = new Set();
  const tokenSpans = [];
  for (const tr of ranges) {
    if (tr.segment_id && segmentBaseId(tr.segment_id) !== row.id) continue;
    if (typeof tr.cut_index === "number" && Number.isInteger(tr.cut_index) && tr.cut_index >= 0) {
      removeIndexes.add(tr.cut_index);
    } else if (typeof tr.start === "number" && typeof tr.end === "number") {
      tokenSpans.push({ start: tr.start, end: tr.end });
    } else if (typeof tr.start_token === "number" && typeof tr.end_token === "number") {
      tokenSpans.push({ start: tr.start_token, end: tr.end_token });
    }
  }
  if (!removeIndexes.size && !tokenSpans.length) return;

  row.cuts = row.cuts.filter((c, idx) => {
    if (removeIndexes.has(idx)) return false;
    for (const span of tokenSpans) {
      if (!(c.end_token < span.start || c.start_token > span.end)) return false;
    }
    return true;
  });
  if (!row.cuts.length) delete row.cuts;
}

export async function loadSemanticReview() {
  if (!state.projectId) return;
  const targetProject = state.projectId;
  const targetCut = state.cutName;
  const payload = await tryApi(withCut(`/api/projects/${encodeURIComponent(targetProject)}/semantic-review`));
  if (state.projectId !== targetProject || state.cutName !== targetCut) return;
  if (payload) state.semanticReview = payload;
  renderSemanticBar();
  renderSemanticDrawer();
}

export async function loadRetakeReport() {
  if (!state.projectId) return;
  const targetProject = state.projectId;
  const targetCut = state.cutName;
  const payload = await tryApi(withCut(`/api/projects/${encodeURIComponent(targetProject)}/retake-report`));
  if (state.projectId !== targetProject || state.cutName !== targetCut) return;
  if (payload && Array.isArray(payload.clusters)) {
    state.retakeClusters = payload.clusters;
  }
  renderRetakeDrawer();
}

export function renderSemanticBar() {
  if (!el.semanticBar) return;
  const report = state.semanticReview;
  if (report?.status === "error") {
    el.semanticBar.hidden = false;
    el.semanticBar.innerHTML = `
      <span class="semantic-bar-icon">${icon("shield-alert", 16)}</span>
      <span class="semantic-bar-text">
        <strong>语义反审失败：</strong>${escapeHtml(report.error || "执行异常，请重试")}
      </span>
      <span class="semantic-bar-actions">
        <button class="btn btn-sm btn-primary" type="button" data-act="retry">重试反审</button>
        <button class="btn btn-sm btn-ghost" type="button" data-act="detail">查看详情</button>
      </span>`;
    el.semanticBar.querySelector('[data-act="retry"]')?.addEventListener("click", runSemanticReview);
    el.semanticBar.querySelector('[data-act="detail"]')?.addEventListener("click", () => {
      activateInspectorTab("review");
      renderSemanticDrawer();
    });
    return;
  }
  const items = openItems();
  if (!items.length) {
    el.semanticBar.hidden = true;
    el.semanticBar.innerHTML = "";
    return;
  }
  const counts = new Map();
  for (const item of items) {
    const label = item.risk_label || RISK_LABELS[item.risk_type] || "语义风险";
    counts.set(label, (counts.get(label) || 0) + 1);
  }
  const breakdown = [...counts.entries()].map(([k, v]) => `${v} 处${k}`).join(" · ");
  el.semanticBar.hidden = false;
  el.semanticBar.innerHTML = `
    <span class="semantic-bar-icon">${icon("shield-alert", 16)}</span>
    <span class="semantic-bar-text">
      <strong>语义反审提示：</strong>发现 ${items.length} 处可能影响原意的删除（${escapeHtml(breakdown)}）
    </span>
    <span class="semantic-bar-actions">
      <button class="btn btn-sm" type="button" data-act="locate">逐条定位</button>
      <button class="btn btn-sm btn-ok" type="button" data-act="restore-all">一键全部捞回</button>
      <button class="btn btn-sm btn-ghost" type="button" data-act="detail">查看详情</button>
    </span>`;
  el.semanticBar.querySelector('[data-act="locate"]')?.addEventListener("click", () => {
    const item = items[locateCursor % items.length];
    locateCursor += 1;
    const segId = item?.segment_ids?.[0];
    if (segId) {
      state.filterStatus = "all";
      renderRows();
      requestAnimationFrame(() => markActive(segmentBaseId(segId), true));
    }
  });
  el.semanticBar.querySelector('[data-act="restore-all"]')?.addEventListener("click", restoreAllSemanticItems);
  el.semanticBar.querySelector('[data-act="detail"]')?.addEventListener("click", () => {
    activateInspectorTab("review");
    renderSemanticDrawer();
  });
}

export function renderSemanticDrawer() {
  const host = el.semanticDrawerSection;
  if (!host) return;
  const report = state.semanticReview;
  const items = report?.items || [];
  const open = openItems();
  const running = report?.status === "running";
  const isError = report?.status === "error";

  const cards = items.map((item) => {
    const label = item.risk_label || RISK_LABELS[item.risk_type] || "语义风险";
    const status = item.status || "open";
    const segId = segmentBaseId(item.segment_ids?.[0] || "");
    const row = state.rows.find((r) => r.id === segId);
    const preview = row ? row.text : (item.segment_ids || []).join(", ");
    const statusBadge = status === "restored"
      ? '<span class="badge badge-ok">已捞回</span>'
      : status === "dismissed"
        ? '<span class="badge">已忽略</span>'
        : `<span class="badge badge-warn">${escapeHtml(label)}</span>`;
    return `
      <div class="q-item" data-sr-id="${escapeHtml(item.id)}">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:6px;margin-bottom:4px">
          <a class="q-jump" data-act="jump">${segId ? `#${escapeHtml(segId.replace("sentence_", ""))}` : "定位"}</a>
          ${statusBadge}
        </div>
        <div class="q-text">${escapeHtml(preview)}</div>
        <div class="meta">${escapeHtml(item.reason || "")}</div>
        <div class="q-actions">
          ${row ? `<button class="btn btn-sm" type="button" data-act="listen">${icon("play", 11)}试听上下文</button>` : ""}
          ${status === "open" ? `
            <button class="btn btn-sm btn-ok" type="button" data-act="restore">${icon("check", 11)}接受捞回</button>
            <button class="btn btn-sm btn-ghost" type="button" data-act="dismiss">忽略</button>` : ""}
        </div>
      </div>`;
  }).join("");

  const headerBadge = isError
    ? '<span class="badge badge-danger">反审失败</span>'
    : running
      ? '<span class="badge badge-info">分析中…</span>'
      : open.length
        ? `<span class="badge badge-warn">待处置 ${open.length}</span>`
        : '<span class="badge badge-ok">无告警</span>';

  const errorBanner = isError
    ? `<div class="ai-warning" style="margin-top:8px">语义反审执行失败：${escapeHtml(report?.error || "未知错误")}，请点击「重试语义反审」重新检测。</div>`
    : "";

  const bodyContent = isError
    ? errorBanner
    : (cards
      ? `<div style="margin-top:8px">${cards}</div>`
      : `<div class="ai-hint">${running ? "正在执行独立语义反审，请稍候…" : report ? "当前方案未发现影响原意的删除风险。" : "尚未运行语义反审，点击上方按钮触发检查。"}</div>`);

  host.innerHTML = `
    <div class="ai-card">
      <h4>
        <span>${icon("shield-alert", 14)} 独立语义反审</span>
        ${headerBadge}
      </h4>
      <div class="meta">核查主语漂移、否定反转、前提遗漏等 8 类断章取义风险；严格遵守零改字护栏，仅允许最小捞回原句。</div>
      <div class="prompt-actions">
        <button class="btn btn-sm btn-primary" type="button" id="semanticRunBtn" ${running ? "disabled" : ""}>
          ${icon("sparkles", 12)}<span>${running ? "反审分析中…" : isError ? "重试语义反审" : "运行语义反审"}</span>
        </button>
        ${!isError && open.length ? `<button class="btn btn-sm btn-ok" type="button" id="semanticRestoreAllBtn">全部捞回 (${open.length})</button>` : ""}
      </div>
      ${bodyContent}
    </div>`;

  host.querySelector("#semanticRunBtn")?.addEventListener("click", runSemanticReview);
  host.querySelector("#semanticRestoreAllBtn")?.addEventListener("click", restoreAllSemanticItems);
  host.querySelectorAll(".q-item[data-sr-id]").forEach((node) => {
    const id = node.dataset.srId;
    const item = items.find((x) => x.id === id);
    if (!item) return;
    const segId = segmentBaseId(item.segment_ids?.[0] || "");
    const row = state.rows.find((r) => r.id === segId);
    node.querySelector('[data-act="jump"]')?.addEventListener("click", () => {
      if (!row) return;
      state.filterStatus = "all";
      renderRows();
      requestAnimationFrame(() => markActive(row.id, true));
    });
    node.querySelector('[data-act="listen"]')?.addEventListener("click", () => {
      if (!row) return;
      auditionRange(Math.max(0, row.start_ms - 1200), row.end_ms + 1200, "试听语义反审上下文");
    });
    node.querySelector('[data-act="restore"]')?.addEventListener("click", () => handleSemanticAction(id, "restore"));
    node.querySelector('[data-act="dismiss"]')?.addEventListener("click", () => handleSemanticAction(id, "dismiss"));
  });
}

async function runSemanticReview() {
  if (!state.projectId) return;
  const targetProject = state.projectId;
  const targetCut = state.cutName;
  state.semanticReview = { ...(state.semanticReview || {}), status: "running", error: null };
  renderSemanticDrawer();
  try {
    // 触发反审前先将 600ms 防抖内的最新编辑落盘，确保后端读到最新 EDL
    await flushPlanNow();
    if (state.projectId !== targetProject || state.cutName !== targetCut) return;
    const res = await postJson(withCut(`/api/projects/${encodeURIComponent(targetProject)}/semantic-review`), {});
    if (state.projectId !== targetProject || state.cutName !== targetCut) return;
    if (res && res.status === "error") {
      state.semanticReview = res;
      renderSemanticBar();
      renderSemanticDrawer();
      toast(`语义反审失败：${res.error || "未知错误"}`, "warn");
      return;
    }
    if (res && Array.isArray(res.items) && res.status !== "running") {
      state.semanticReview = res;
    } else {
      await pollSemanticReview(0, targetProject, targetCut);
      return;
    }
    renderSemanticBar();
    renderSemanticDrawer();
    renderRows();
    document.dispatchEvent(new CustomEvent("semantic-updated"));
    toast(`语义反审完成：发现 ${openItems().length} 处提醒`, openItems().length ? "warn" : "ok");
  } catch (err) {
    if (state.projectId !== targetProject || state.cutName !== targetCut) return;
    state.semanticReview = {
      status: "error",
      error: err.message || "请求失败",
      items: state.semanticReview?.items || [],
    };
    renderSemanticBar();
    renderSemanticDrawer();
    toast(/404|not found/i.test(err.message) ? "当前后端尚未启用语义反审端点" : `语义反审失败：${err.message}`, "warn");
  }
}

async function pollSemanticReview(attempt = 0, targetProject = state.projectId, targetCut = state.cutName) {
  if (attempt > 30) return;
  await new Promise((r) => setTimeout(r, 2000));
  if (state.projectId !== targetProject || state.cutName !== targetCut) return;
  const payload = await tryApi(withCut(`/api/projects/${encodeURIComponent(targetProject)}/semantic-review`));
  if (!payload || state.projectId !== targetProject || state.cutName !== targetCut) return;
  state.semanticReview = payload;
  if (payload.status === "running") {
    renderSemanticDrawer();
    pollSemanticReview(attempt + 1, targetProject, targetCut);
    return;
  }
  renderSemanticBar();
  renderSemanticDrawer();
  renderRows();
  document.dispatchEvent(new CustomEvent("semantic-updated"));
  if (payload.status === "error") {
    toast(`语义反审失败：${payload.error || "未知错误"}`, "warn");
  }
}

async function handleSemanticAction(itemId, action) {
  const item = (state.semanticReview?.items || []).find((x) => x.id === itemId);
  if (!item || !state.projectId) return;
  const targetProject = state.projectId;
  const targetCut = state.cutName;
  const segIds = (item.segment_ids || []).map(segmentBaseId);
  const before = action === "restore" ? captureSnapshot(segIds) : null;

  if (action === "restore") {
    try { await flushPlanNow(); } catch { /* 忽略前置保存异常，继续由后端裁决 */ }
  }
  if (state.projectId !== targetProject || state.cutName !== targetCut) return;

  const res = await tryApi(
    withCut(`/api/projects/${encodeURIComponent(targetProject)}/semantic-review/items/${encodeURIComponent(itemId)}`),
    { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ action }) }
  );
  if (state.projectId !== targetProject || state.cutName !== targetCut) return;

  if (res && res.ok !== false) {
    const serverApplied = applyServerRowsAndOrder(res);
    if (action === "restore" && !serverApplied) {
      for (const row of state.rows) {
        if (!segIds.includes(row.id)) continue;
        row.checked = true;
        applyTokenRangeFallback(row, item);
        if (orderActive() && !state.order.includes(row.id)) {
          state.order = [...state.order, row.id];
        }
      }
    }
    if (!res.report) {
      item.status = action === "restore" ? "restored" : "dismissed";
    }
    if (action === "restore" && before) {
      pushHistory(`语义反审捞回（${item.risk_label || item.risk_type || "风险句"}）`, before, captureSnapshot(segIds));
      toast("已按原句捞回，未改动任何文字", "ok");
    } else {
      toast("已忽略该条反审提醒", "info");
    }
    renderSemanticBar();
    renderSemanticDrawer();
    renderRows();
    document.dispatchEvent(new CustomEvent("semantic-updated"));
    return;
  }

  // 旧后端 404 降级：精准移除对应裁切并触发 autosave
  if (action === "restore") {
    for (const row of state.rows) {
      if (!segIds.includes(row.id)) continue;
      row.checked = true;
      applyTokenRangeFallback(row, item);
      if (orderActive() && !state.order.includes(row.id)) {
        state.order = [...state.order, row.id];
      }
    }
    pushHistory(`语义反审捞回（${item.risk_label || item.risk_type || "风险句"}）`, before, captureSnapshot(segIds));
    item.status = "restored";
    scheduleAutosave();
    toast("已按原句捞回，未改动任何文字", "ok");
  } else {
    item.status = "dismissed";
    toast("已忽略该条反审提醒", "info");
  }
  renderSemanticBar();
  renderSemanticDrawer();
  renderRows();
  document.dispatchEvent(new CustomEvent("semantic-updated"));
}

async function restoreAllSemanticItems() {
  const items = openItems();
  if (!items.length || !state.projectId) return;
  const targetProject = state.projectId;
  const targetCut = state.cutName;
  // 限额护栏：≤12 句且 ≤30s
  const uniqueIds = [...new Set(items.flatMap((i) => (i.segment_ids || []).map(segmentBaseId)))];
  let totalMs = 0;
  for (const id of uniqueIds) {
    const row = state.rows.find((r) => r.id === id);
    if (row) totalMs += Math.max(0, row.end_ms - row.start_ms);
  }
  if (uniqueIds.length > 12 || totalMs > 30000) {
    toast(`批量捞回超限（${uniqueIds.length} 句 / ${(totalMs / 1000).toFixed(1)}s，护栏上限 12 句且 30s），请逐条确认。`, "warn", 3800);
    activateInspectorTab("review");
    return;
  }

  try { await flushPlanNow(); } catch { /* 忽略前置保存异常 */ }
  if (state.projectId !== targetProject || state.cutName !== targetCut) return;

  const before = captureSnapshot(uniqueIds);
  let serverSynced = false;
  let fallbackUsed = false;

  // 严格顺序 await POST，避免并发写同一 semantic_review.json / EDL
  for (const item of items) {
    if (state.projectId !== targetProject || state.cutName !== targetCut) return;
    const res = await tryApi(
      withCut(`/api/projects/${encodeURIComponent(targetProject)}/semantic-review/items/${encodeURIComponent(item.id)}`),
      { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ action: "restore" }) }
    );
    if (state.projectId !== targetProject || state.cutName !== targetCut) return;
    if (res && res.ok !== false) {
      serverSynced = true;
      const serverApplied = applyServerRowsAndOrder(res);
      if (!serverApplied) {
        for (const id of (item.segment_ids || []).map(segmentBaseId)) {
          const row = state.rows.find((r) => r.id === id);
          if (row) {
            row.checked = true;
            applyTokenRangeFallback(row, item);
            if (orderActive() && !state.order.includes(row.id)) state.order = [...state.order, row.id];
          }
        }
      }
      if (!res.report) item.status = "restored";
    } else {
      fallbackUsed = true;
      item.status = "restored";
      for (const id of (item.segment_ids || []).map(segmentBaseId)) {
        const row = state.rows.find((r) => r.id === id);
        if (row) {
          row.checked = true;
          applyTokenRangeFallback(row, item);
          if (orderActive() && !state.order.includes(row.id)) state.order = [...state.order, row.id];
        }
      }
    }
  }

  pushHistory(`语义反审批量捞回（${uniqueIds.length} 句）`, before, captureSnapshot(uniqueIds));
  renderSemanticBar();
  renderSemanticDrawer();
  renderRows();
  if (fallbackUsed && !serverSynced) {
    scheduleAutosave();
  }
  document.dispatchEvent(new CustomEvent("semantic-updated"));
  toast(`已捞回全部 ${uniqueIds.length} 句原话`, "ok");
}

// ---------- 多遍重读择优（右栏 AI Tab 下方 + 工具条入口） ----------

export function renderRetakeDrawer() {
  const host = el.retakeDrawerSection;
  if (!host) return;
  const count = (state.retakeClusters || []).length;
  host.innerHTML = `
    <div class="ai-card" style="margin-top:10px">
      <h4>
        <span>${icon("refresh", 14)} 多遍重读择优</span>
        ${count ? `<span class="badge badge-retake">${count} 簇已折叠</span>` : ""}
      </h4>
      <div class="meta">自动识别起句重来与整句重念，默认保留最后一遍完整表达，其余废遍折叠为折角芯片随时展开比对。</div>
      <textarea class="intent-extra" id="retakeScriptInput" placeholder="可选：粘贴提词器原稿（留空则走无脚本重复检测）"></textarea>
      <div class="prompt-actions">
        <button class="btn btn-sm btn-primary" type="button" id="retakeRunBtn">${icon("refresh", 12)}运行重读择优</button>
        ${count ? `<button class="btn btn-sm" type="button" id="retakeToggleAllBtn">${state.retakeFoldEnabled ? "全部展开对比" : "恢复默认折叠"}</button>` : ""}
      </div>
      <div class="settings-note" id="retakeStatusNote"></div>
    </div>`;

  host.querySelector("#retakeRunBtn")?.addEventListener("click", runRetakeAlign);
  host.querySelector("#retakeToggleAllBtn")?.addEventListener("click", () => {
    state.retakeFoldEnabled = !state.retakeFoldEnabled;
    renderRows();
    renderRetakeDrawer();
  });
}

async function runRetakeAlign() {
  if (!state.projectId) return;
  const targetProject = state.projectId;
  const targetCut = state.cutName;
  const script = (document.getElementById("retakeScriptInput")?.value || "").trim() || null;
  const note = document.getElementById("retakeStatusNote");
  if (note) note.textContent = "正在分析多遍重读…";
  try {
    await flushPlanNow();
    if (state.projectId !== targetProject || state.cutName !== targetCut) return;
    const res = await postJson(withCut(`/api/projects/${encodeURIComponent(targetProject)}/retake-align`), {
      script,
      min_score: 0.6,
      later_bonus: 0.06,
    });
    if (state.projectId !== targetProject || state.cutName !== targetCut) return;
    state.retakeClusters = res.clusters || [];
    state.retakeFoldEnabled = true;

    // 优先消费后端返回的词级 rows / order；否则干净重载编辑器状态（绝不对共享 segment_id 执行整句 checked = false）
    const appliedFromResponse = applyServerRowsAndOrder(res);
    if (appliedFromResponse) {
      renderRows();
      renderRetakeDrawer();
    } else {
      await reloadEditorState();
    }
    const updatedNote = document.getElementById("retakeStatusNote");
    if (updatedNote) updatedNote.textContent = `完成：检出 ${state.retakeClusters.length} 处重读簇，已默认保留末遍。`;
    toast(`检出 ${state.retakeClusters.length} 处重读簇`, "ok");
  } catch (err) {
    if (note) note.textContent = /404|not found/i.test(err.message)
      ? "当前后端尚未启用重读择优接口，请升级后端后重试。"
      : `分析失败：${err.message}`;
  }
}

el.retakeAlignBtn?.addEventListener("click", () => {
  activateInspectorTab("ai");
  renderRetakeDrawer();
  document.getElementById("retakeScriptInput")?.focus();
});

document.addEventListener("semantic-action", (event) => {
  const { id, action } = event.detail || {};
  if (id && action) handleSemanticAction(id, action);
});
