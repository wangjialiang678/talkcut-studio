/* 剪辑计划：payload 组装（含语速/死气压实扩展字段）、保存、自动保存与接缝表同步。 */
"use strict";

import { state, postJson, setStatus, withCut } from "./shared.js";
import { setRanges } from "./player.js";

export function planBody() {
  return {
    rows: state.rows.map((row) => {
      const item = { id: row.id, checked: row.checked, text: row.text };
      if (row.trim) item.trim = row.trim;
      if (row.nudge && (row.nudge.start_ms || row.nudge.end_ms)) item.nudge = row.nudge;
      if (row.cuts && row.cuts.length) item.cuts = row.cuts;
      if (row.role) item.role = row.role;
      if (row.locked) item.locked = true;
      return item;
    }),
    order: state.order.length ? state.order : undefined,
    pacing: { speed: state.pacingSpeed || 1.0 },
    gap_compact: { ...state.gapCompact },
  };
}

export function hasSelection() {
  if (state.order.length) return true;
  return state.rows.some((row) => row.checked);
}

export function applyPlanPayload(plan) {
  const ranges = (plan && Array.isArray(plan.ranges)) ? plan.ranges : [];
  state.planCuts = (plan && Array.isArray(plan.cuts)) ? plan.cuts : [];
  setRanges(ranges);
  document.dispatchEvent(new CustomEvent("plan-synced", { detail: { plan } }));
}

export async function syncPlan() {
  if (!state.projectId || !hasSelection()) {
    state.planCuts = [];
    setRanges([]);
    document.dispatchEvent(new CustomEvent("plan-synced", { detail: { plan: null } }));
    return null;
  }
  const payload = await postJson(withCut(`/api/projects/${state.projectId}/plan`), planBody());
  applyPlanPayload(payload.plan || {});
  return payload;
}

let autosaveTimer = null;
export function scheduleAutosave() {
  if (autosaveTimer) clearTimeout(autosaveTimer);
  autosaveTimer = setTimeout(async () => {
    autosaveTimer = null;
    if (!state.projectId) return;
    try {
      await syncPlan();
    } catch (error) {
      setStatus(`自动保存失败：${error.message}`, "warn");
    }
  }, 600);
}

export async function flushPlanNow() {
  if (autosaveTimer) { clearTimeout(autosaveTimer); autosaveTimer = null; }
  return syncPlan();
}
