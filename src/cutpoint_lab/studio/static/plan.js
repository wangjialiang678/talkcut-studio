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

const CUT_META_KEYS = [
  "mode",
  "cutability_reason",
  "valley_contrast_db",
  "snapped_start_ms",
  "snapped_end_ms",
];

function reconcileServerRowCuts(serverRows) {
  if (!Array.isArray(serverRows) || !serverRows.length) return [];
  const serverById = new Map();
  for (const item of serverRows) {
    if (item && item.id != null) serverById.set(item.id, item);
  }
  const updatedRowIds = [];
  for (const row of state.rows) {
    if (!Array.isArray(row.cuts) || !row.cuts.length) continue;
    const srv = serverById.get(row.id);
    if (!srv || !Array.isArray(srv.cuts) || !srv.cuts.length) continue;
    const srvMap = new Map();
    for (const sc of srv.cuts) {
      const s = Number(sc?.start_token);
      const e = Number(sc?.end_token);
      if (Number.isInteger(s) && Number.isInteger(e)) srvMap.set(`${s}:${e}`, sc);
    }
    let changed = false;
    for (const localCut of row.cuts) {
      const s = Number(localCut?.start_token);
      const e = Number(localCut?.end_token);
      const match = srvMap.get(`${s}:${e}`);
      if (!match) continue;
      for (const key of CUT_META_KEYS) {
        if (match[key] !== undefined && localCut[key] !== match[key]) {
          localCut[key] = match[key];
          changed = true;
        }
      }
    }
    if (changed) updatedRowIds.push(row.id);
  }
  return updatedRowIds;
}

export async function syncPlan() {
  if (!state.projectId || !hasSelection()) {
    state.planCuts = [];
    setRanges([]);
    document.dispatchEvent(new CustomEvent("plan-synced", { detail: { plan: null } }));
    return null;
  }
  const payload = await postJson(withCut(`/api/projects/${state.projectId}/plan`), planBody());
  const updatedRowIds = reconcileServerRowCuts(payload.rows);
  applyPlanPayload(payload.plan || {});
  if (updatedRowIds.length) {
    document.dispatchEvent(new CustomEvent("row-cuts-metadata-synced", { detail: { rowIds: updatedRowIds } }));
  }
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
