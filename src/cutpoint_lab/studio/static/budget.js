/* 时长预算条 + 导出前检查清单（零 Emoji 线性图标版）。 */
"use strict";

import { el, state, api, postJson, putJson, escapeHtml, setStatus, withCut, fmtClock, prefs, toast } from "./shared.js";
import { icon } from "./icons.js";
import { renderRows } from "./rows.js";
import { scheduleAutosave } from "./plan.js";
import { captureSnapshot, pushHistory } from "./history.js";

const STRATEGY_LABELS = {
  strict: "严格时长（必须达标）",
  complete: "完整表达（只删冗余/支撑）",
  keep_quotes: "保金句（金句主张全保）",
};

let backendReady = true;

export async function refreshBudget() {
  if (!state.projectId || !backendReady) return;
  try {
    state.budget = await api(withCut(`/api/projects/${encodeURIComponent(state.projectId)}/budget`));
  } catch (error) {
    if (/not found|404|请求失败/i.test(error.message)) backendReady = false;
    state.budget = null;
  }
  renderBudgetChip();
}

export function resetBudget() {
  state.budget = null;
  backendReady = true;
  renderBudgetChip();
}

export function fmtMinutes(seconds) {
  const minutes = seconds / 60;
  return Number.isInteger(minutes) ? String(minutes) : minutes.toFixed(1);
}

function renderBudgetChip() {
  const chip = el.budgetChip;
  if (!chip) return;
  const budget = state.budget;
  if (!budget || budget.target_s == null) {
    chip.hidden = !state.projectId || !backendReady;
    chip.className = "budget-chip idle";
    chip.innerHTML = `${icon("clock", 12)}<span>设目标时长</span>`;
    return;
  }
  const estMs = Math.round((budget.estimated_ms || 0) / (state.pacingSpeed || 1));
  const tol = budget.tolerance_s || 0;
  const minS = Math.max(0, budget.target_s - tol);
  const maxS = budget.target_s + tol;
  const over = estMs > maxS * 1000;
  chip.hidden = false;
  chip.className = `budget-chip ${over ? "over" : "ok"}`;
  chip.innerHTML = `${icon("clock", 12)}<span class="tc">目标 ${fmtMinutes(minS)}–${fmtMinutes(maxS)}m · ${fmtClock(estMs)}${over ? `（超 ${fmtClock(estMs - maxS * 1000)}）` : ""}</span>`;
}

function openBudgetPopover() {
  document.querySelector(".budget-popover")?.remove();
  const budget = state.budget;
  const pop = document.createElement("div");
  pop.className = "q-popover budget-popover";
  const hasTarget = budget?.target_s != null;
  const tolS = budget?.tolerance_s || 0;
  const minMinutes = hasTarget ? fmtMinutes(Math.max(0, budget.target_s - tolS)) : String(prefs.planDurMin);
  const maxMinutes = hasTarget ? fmtMinutes(budget.target_s + tolS) : String(prefs.planDurMax);
  pop.innerHTML = `
    <div class="q-pop-text"><b>成片目标时长</b></div>
    <div class="budget-form">
      <input type="number" id="budgetMinInput" class="settings-input tc" style="width:62px;margin-top:0" min="0" step="0.5" value="${escapeHtml(minMinutes)}">
      <span>–</span>
      <input type="number" id="budgetMaxInput" class="settings-input tc" style="width:62px;margin-top:0" min="0" step="0.5" value="${escapeHtml(maxMinutes)}">
      <span>分钟</span>
      <button class="btn btn-sm btn-primary" id="budgetSaveBtn" type="button">保存</button>
      ${hasTarget ? '<button class="btn btn-sm" id="budgetClearBtn" type="button">清除</button>' : ""}
    </div>
    ${budget?.target_s != null ? `
    <div class="meta" style="margin-top:8px">超预算时生成可删建议（锁定金句永不动）：</div>
    <div class="q-actions">
      ${Object.entries(STRATEGY_LABELS).map(([key, label]) =>
        `<button class="btn btn-sm" type="button" data-strategy="${key}">${label}</button>`).join("")}
    </div>` : ""}
    <div class="settings-note" id="budgetFitResult"></div>
    <div class="q-actions"><button class="btn btn-sm btn-ghost" type="button" data-act="close">关闭</button></div>`;
  document.body.appendChild(pop);
  const rect = el.budgetChip.getBoundingClientRect();
  pop.style.left = `${Math.min(rect.left + window.scrollX, window.innerWidth - 360)}px`;
  pop.style.top = `${rect.bottom + window.scrollY + 6}px`;
  const close = () => { pop.remove(); document.removeEventListener("pointerdown", outside, true); };
  const outside = (event) => { if (!pop.contains(event.target)) close(); };
  document.addEventListener("pointerdown", outside, true);
  pop.querySelector('[data-act="close"]')?.addEventListener("click", close);

  pop.querySelector("#budgetSaveBtn")?.addEventListener("click", async () => {
    const minVal = Number(pop.querySelector("#budgetMinInput").value) || 0;
    const maxVal = Math.max(Number(pop.querySelector("#budgetMaxInput").value) || 0, minVal);
    if (!maxVal) { pop.querySelector("#budgetFitResult").textContent = "请填写目标时长（分钟）。"; return; }
    try {
      await putJson(withCut(`/api/projects/${encodeURIComponent(state.projectId)}/brief`), {
        target_duration_s: Math.round(((minVal + maxVal) / 2) * 60),
        tolerance_s: Math.round(((maxVal - minVal) / 2) * 60),
      });
      await refreshBudget();
      close();
      toast(`目标时长已设为 ${fmtMinutes(minVal * 60)}–${fmtMinutes(maxVal * 60)} 分钟`, "ok");
    } catch (error) {
      pop.querySelector("#budgetFitResult").textContent = `保存失败：${error.message}`;
    }
  });
  pop.querySelector("#budgetClearBtn")?.addEventListener("click", async () => {
    try {
      await putJson(withCut(`/api/projects/${encodeURIComponent(state.projectId)}/brief`), {
        target_duration_s: null, tolerance_s: null,
      });
      await refreshBudget();
      close();
      toast("已清除目标时长", "info");
    } catch (error) {
      pop.querySelector("#budgetFitResult").textContent = `清除失败：${error.message}`;
    }
  });
  pop.querySelectorAll("[data-strategy]").forEach((button) => {
    button.addEventListener("click", async () => {
      const box = pop.querySelector("#budgetFitResult");
      box.textContent = "计算中…";
      try {
        const result = await postJson(withCut(`/api/projects/${encodeURIComponent(state.projectId)}/budget/fit`),
          { strategy: button.dataset.strategy });
        renderFitResult(pop, result);
      } catch (error) {
        box.textContent = `计算失败：${error.message}`;
      }
    });
  });
}

function renderFitResult(pop, result) {
  const box = pop.querySelector("#budgetFitResult");
  const suggestions = result.suggestions || [];
  if (!suggestions.length) {
    box.textContent = result.infeasible
      ? `即使删光可删句仍超 ${fmtClock(Math.max(0, result.projected_ms - state.budget.target_s * 1000))}，可放宽目标或调整锁定句。`
      : "当前已在目标时长区间内，无需删减。";
    return;
  }
  const naturalIndex = new Map(state.rows.map((row, i) => [row.id, i + 1]));
  box.innerHTML = `
    <div class="meta">建议删除 ${suggestions.length} 句（共 −${fmtClock(suggestions.reduce((s, x) => s + (x.ms || 0), 0))} → 预计 ${fmtClock(result.projected_ms || 0)}）${result.infeasible ? "，仍略超预算" : ""}：</div>
    ${suggestions.map((s) => `<div class="fit-item tc">#${naturalIndex.get(s.id) || "?"} ${escapeHtml(roleLabel(s.role))} -${Math.round((s.ms || 0) / 1000)}s ${escapeHtml(s.reason || "")}</div>`).join("")}
    <button class="btn btn-sm btn-primary" id="budgetApplyBtn" type="button" style="margin-top:6px">应用建议（可撤销）</button>`;
  box.querySelector("#budgetApplyBtn")?.addEventListener("click", () => {
    const ids = suggestions.map((s) => s.id);
    const idSet = new Set(ids);
    const before = captureSnapshot(ids);
    for (const row of state.rows) if (idSet.has(row.id)) row.checked = false;
    if (state.order.length) state.order = state.order.filter((id) => !idSet.has(id));
    pushHistory(`时长预算压缩（${suggestions.length} 句）`, before, captureSnapshot(ids));
    renderRows();
    scheduleAutosave();
    refreshBudgetSoon();
    toast(`已按时长建议取消勾选 ${suggestions.length} 句`, "ok");
    pop.remove();
  });
}

export function roleLabel(role) {
  return { quote: "金句", claim: "主张", background: "背景", support: "支撑", filler: "冗余" }[role] || role || "";
}

export async function renderChecklist(container) {
  if (!backendReady || !container) { if (container) container.innerHTML = ""; return; }
  try {
    const response = await fetch(withCut(`/api/projects/${encodeURIComponent(state.projectId)}/export-checklist`));
    if (!response.ok) { container.innerHTML = ""; return; }
    const checklist = await response.json();
    const items = checklist.items || [];
    if (!items.length) { container.innerHTML = ""; return; }
    container.innerHTML = `<div class="checklist">${items.map((item) => {
      const ico = item.ok === true ? icon("check-circle", 12) : item.ok === false ? icon("alert-triangle", 12) : "—";
      return `<span class="check-item ${item.ok === true ? "ok" : item.ok === false ? "bad" : "skip"}" title="${escapeHtml(item.detail || "")}">${ico} ${escapeHtml(checkLabel(item.key))}</span>`;
    }).join("")}</div>`;
  } catch {
    container.innerHTML = "";
  }
}

function checkLabel(key) {
  return {
    topics_confirmed: "主题已确认",
    duration: "时长达标",
    quotes_locked: "金句在位",
    background_covered: "背景已露出",
  }[key] || key;
}

let refreshTimer = null;
function refreshBudgetSoon() {
  if (refreshTimer) clearTimeout(refreshTimer);
  refreshTimer = setTimeout(refreshBudget, 1200);
}

el.budgetChip?.addEventListener("click", () => {
  if (!state.projectId) return;
  openBudgetPopover();
});

document.addEventListener("plan-synced", refreshBudgetSoon);
document.addEventListener("pacing-speed-changed", renderBudgetChip);
