/* 100 步命令快照撤销 / 重做栈（Cmd/Ctrl+Z、Cmd/Ctrl+Shift+Z / Ctrl+Y）。
   每次编辑仅对受影响的 row.id 与 order 做轻量结构化快照，大项目内存极低。 */
"use strict";

import { el, state, toast } from "./shared.js";

export const UNDO_LIMIT = 100;

const undoStack = [];
const redoStack = [];

function cloneRowFields(row) {
  return {
    id: row.id,
    checked: Boolean(row.checked),
    text: row.text,
    tokenTexts: Array.isArray(row.tokens) ? row.tokens.map((t) => String(t?.text ?? "")) : undefined,
    trim: row.trim ? { ...row.trim } : undefined,
    nudge: row.nudge ? { ...row.nudge } : undefined,
    cuts: Array.isArray(row.cuts) ? row.cuts.map((c) => ({ ...c })) : undefined,
    role: row.role,
    locked: Boolean(row.locked),
  };
}

function restoreRowFields(snapshot) {
  const row = state.rows.find((item) => item.id === snapshot.id);
  if (!row) return;
  row.checked = snapshot.checked;
  row.text = snapshot.text;
  if (Array.isArray(snapshot.tokenTexts) && Array.isArray(row.tokens)) {
    for (let i = 0; i < row.tokens.length && i < snapshot.tokenTexts.length; i += 1) {
      row.tokens[i].text = snapshot.tokenTexts[i];
    }
  }
  if (snapshot.trim) row.trim = { ...snapshot.trim };
  else delete row.trim;
  if (snapshot.nudge) row.nudge = { ...snapshot.nudge };
  else delete row.nudge;
  if (snapshot.cuts && snapshot.cuts.length) row.cuts = snapshot.cuts.map((c) => ({ ...c }));
  else delete row.cuts;
  if (snapshot.role) row.role = snapshot.role;
  else delete row.role;
  if (snapshot.locked) row.locked = true;
  else delete row.locked;
}

export function captureSnapshot(rowIds) {
  const idSet = new Set(rowIds || []);
  const rows = [];
  for (const row of state.rows) {
    if (idSet.has(row.id)) rows.push(cloneRowFields(row));
  }
  return {
    rows,
    order: [...state.order],
  };
}

export function pushHistory(label, before, after) {
  if (!before || !after) return;
  undoStack.push({ label, before, after });
  if (undoStack.length > UNDO_LIMIT) undoStack.shift();
  redoStack.length = 0;
  syncButtons();
}

export function recordEdit(label, rowIds, mutator) {
  const ids = Array.isArray(rowIds) ? rowIds : [rowIds];
  const before = captureSnapshot(ids);
  const result = mutator();
  if (result === false) return false;
  const after = captureSnapshot(ids);
  pushHistory(label, before, after);
  return result;
}

export function undo() {
  if (!undoStack.length) {
    toast("没有可撤销的操作", "info");
    return false;
  }
  const entry = undoStack.pop();
  for (const snap of entry.before.rows) restoreRowFields(snap);
  state.order = [...entry.before.order];
  redoStack.push(entry);
  syncButtons();
  toast(`已撤销：${entry.label}`, "info");
  document.dispatchEvent(new CustomEvent("history-applied", { detail: { direction: "undo", entry } }));
  return true;
}

export function redo() {
  if (!redoStack.length) {
    toast("没有可重做的操作", "info");
    return false;
  }
  const entry = redoStack.pop();
  for (const snap of entry.after.rows) restoreRowFields(snap);
  state.order = [...entry.after.order];
  undoStack.push(entry);
  syncButtons();
  toast(`已重做：${entry.label}`, "info");
  document.dispatchEvent(new CustomEvent("history-applied", { detail: { direction: "redo", entry } }));
  return true;
}

export function clearHistory() {
  undoStack.length = 0;
  redoStack.length = 0;
  syncButtons();
}

export function historyCounts() {
  return { undo: undoStack.length, redo: redoStack.length };
}

export function syncButtons() {
  if (el.undoBtn) {
    el.undoBtn.disabled = undoStack.length === 0;
    const top = undoStack[undoStack.length - 1];
    el.undoBtn.title = top ? `撤销：${top.label}（⌘Z）` : "撤销（⌘Z）";
  }
  if (el.redoBtn) {
    el.redoBtn.disabled = redoStack.length === 0;
    const top = redoStack[redoStack.length - 1];
    el.redoBtn.title = top ? `重做：${top.label}（⇧⌘Z）` : "重做（⇧⌘Z）";
  }
}
