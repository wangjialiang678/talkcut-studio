/* 成片方案（Cut）切换条：顶栏多方案切换、右键改名/复制/删除、粘贴剪辑稿对回视频。 */
"use strict";

import { $, el, state, pb, api, postJson, escapeHtml, setStatus, activateInspectorTab, toast } from "./shared.js";
import { icon } from "./icons.js";
import { showEditor } from "./editor.js";
import { clearHistory } from "./history.js";
import { flushPlanNow } from "./plan.js";

export async function loadCuts() {
  if (!state.projectId) return;
  try {
    const payload = await api(`/api/projects/${encodeURIComponent(state.projectId)}/cuts`);
    state.cuts = payload.cuts || [];
  } catch {
    state.cuts = [{ name: "default", label: "默认方案" }];
  }
  if (!state.cuts.some((cut) => cut.name === state.cutName)) state.cutName = "default";
  renderCutBar();
}

function cutLabel(cut) {
  if (cut.name === "default") return cut.label && cut.label !== "default" ? cut.label : "默认方案";
  return cut.label || cut.name;
}

function cutDisplayLabel(cut, labelCounts) {
  const base = cutLabel(cut);
  if ((labelCounts.get(base) || 0) > 1 && cut.name && cut.name !== base) {
    return `${base} (${cut.name})`;
  }
  return base;
}

function cutTooltip(cut) {
  const label = cutLabel(cut);
  const idPart = cut.name && cut.name !== label ? ` [${cut.name}]` : "";
  const exportPart = cut.has_export ? " · 已导出" : "";
  return `${label}${idPart}${exportPart}（右键：更名 / 复制 / 删除）`;
}

export function renderCutBar() {
  if (!el.cutBar) return;
  if (!state.projectId) { el.cutBar.innerHTML = ""; return; }
  const labelCounts = new Map();
  for (const cut of state.cuts) {
    const lbl = cutLabel(cut);
    labelCounts.set(lbl, (labelCounts.get(lbl) || 0) + 1);
  }
  const pills = state.cuts.map((cut) => {
    const display = cutDisplayLabel(cut, labelCounts);
    const tip = cutTooltip(cut);
    return `
    <button class="cut-pill ${cut.name === state.cutName ? "active" : ""}" type="button" data-cut="${escapeHtml(cut.name)}" title="${escapeHtml(tip)}">
      <span class="cut-pill-label">${escapeHtml(display)}</span>
      ${cut.has_export ? icon("check-circle", 11) : ""}
    </button>`;
  }).join("");
  el.cutBar.innerHTML = `${pills}
    <button class="cut-pill cut-new" id="cutNewMenuBtn" type="button" title="创建新方案">${icon("plus", 11)}<span>新方案</span></button>`;

  el.cutBar.querySelectorAll(".cut-pill[data-cut]").forEach((pill) => {
    pill.addEventListener("click", async () => {
      if (pill.dataset.cut === state.cutName) return;
      try { await flushPlanNow(); } catch { /* 切换前尽力刷盘，失败不阻断切方案 */ }
      clearHistory();
      state.cutName = pill.dataset.cut;
      state.order = [];
      state.viewOriginal = false;
      await showEditor();
      const label = cutLabel(state.cuts.find((c) => c.name === pill.dataset.cut) || { name: pill.dataset.cut });
      if (pb.ranges.length) {
        pb.audition = null;
        pb.rangeIndex = 0;
        el.video.currentTime = pb.ranges[0].start_ms / 1000;
        el.video.play();
        toast(`已切换至方案「${label}」`, "info");
      } else {
        setStatus(`已切换至方案「${label}」（暂无保留句）。`);
      }
    });
    pill.addEventListener("contextmenu", (event) => {
      event.preventDefault();
      openCutContextMenu(pill.dataset.cut, event.clientX, event.clientY);
    });
  });
  $("cutNewMenuBtn")?.addEventListener("click", openNewPlanMenu);
}

function openNewPlanMenu() {
  document.querySelector(".newplan-pop")?.remove();
  const menu = document.createElement("div");
  menu.className = "q-popover newplan-pop newplan-menu";
  menu.innerHTML = `
    <button class="btn btn-sm" type="button" data-act="ai">${icon("sparkles", 13)}<span>AI 智能剪辑（分主题 · 挑金句 · 筛句子）</span></button>
    <button class="btn btn-sm" type="button" data-act="script">${icon("file-text", 13)}<span>粘贴我的剪辑稿（对回视频）</span></button>
    <button class="btn btn-sm" type="button" data-act="copy">${icon("copy", 13)}<span>复制当前方案</span></button>`;
  document.body.appendChild(menu);
  const rect = $("cutNewMenuBtn").getBoundingClientRect();
  menu.style.left = `${Math.min(rect.left + window.scrollX, window.innerWidth - 320)}px`;
  menu.style.top = `${rect.bottom + window.scrollY + 6}px`;
  const close = () => { menu.remove(); document.removeEventListener("pointerdown", outside, true); };
  const outside = (event) => { if (!menu.contains(event.target)) close(); };
  document.addEventListener("pointerdown", outside, true);
  menu.querySelector('[data-act="ai"]')?.addEventListener("click", () => {
    close();
    activateInspectorTab("ai");
  });
  menu.querySelector('[data-act="script"]')?.addEventListener("click", () => { close(); openScriptDialog(); });
  menu.querySelector('[data-act="copy"]')?.addEventListener("click", async () => {
    close();
    const name = prompt("新方案名（小写字母数字-）：", `${state.cutName}-v2`.slice(0, 32));
    if (!name) return;
    try {
      await postJson(`/api/projects/${encodeURIComponent(state.projectId)}/cuts`,
        { name: name.trim(), label: name.trim(), from: `copy:${state.cutName}` });
      clearHistory();
      state.cutName = name.trim();
      state.order = [];
      await loadCuts();
      await showEditor();
      toast(`已复制出方案「${name.trim()}」`, "ok");
    } catch (error) {
      setStatus(`复制方案失败：${error.message}`, "error");
    }
  });
}

function openCutContextMenu(cutName, x, y) {
  document.querySelector(".cut-menu")?.remove();
  const menu = document.createElement("div");
  menu.className = "q-popover cut-menu";
  const cut = state.cuts.find((c) => c.name === cutName) || { name: cutName };
  const isDefault = cutName === "default";
  menu.innerHTML = `
    <div class="q-pop-text">方案「<b>${escapeHtml(cutLabel(cut))}</b>」</div>
    <div class="q-actions" style="flex-direction:column;align-items:stretch">
      <button class="btn btn-sm" type="button" data-act="rename" ${isDefault ? 'disabled title="默认方案不改名"' : ""}>${icon("edit", 12)}<span>更名</span></button>
      <button class="btn btn-sm" type="button" data-act="copy">${icon("copy", 12)}<span>复制一份</span></button>
      <button class="btn btn-sm btn-danger" type="button" data-act="delete" ${isDefault ? 'disabled title="默认方案不可删除"' : ""}>${icon("trash", 12)}<span>删除方案</span></button>
    </div>`;
  document.body.appendChild(menu);
  menu.style.left = `${Math.min(x + window.scrollX, window.innerWidth - 240)}px`;
  menu.style.top = `${y + window.scrollY + 4}px`;
  const close = () => { menu.remove(); document.removeEventListener("pointerdown", outside, true); };
  const outside = (event) => { if (!menu.contains(event.target)) close(); };
  document.addEventListener("pointerdown", outside, true);

  menu.querySelector('[data-act="rename"]')?.addEventListener("click", async () => {
    if (isDefault) return;
    close();
    const label = prompt("方案显示名：", cut.label || cutName);
    if (label === null || !label.trim()) return;
    try {
      await postJson(`/api/projects/${encodeURIComponent(state.projectId)}/plan?cut=${encodeURIComponent(cutName)}`, { rows: [], label: label.trim() });
      await loadCuts();
      toast(`方案已更名为「${label.trim()}」`, "ok");
    } catch (error) {
      setStatus(`更名失败：${error.message}`, "error");
    }
  });
  menu.querySelector('[data-act="copy"]')?.addEventListener("click", async () => {
    close();
    const name = prompt("新方案名（小写字母数字-）：", `${cutName}-v2`.slice(0, 32));
    if (!name) return;
    try {
      await postJson(`/api/projects/${encodeURIComponent(state.projectId)}/cuts`,
        { name: name.trim(), label: name.trim(), from: `copy:${cutName}` });
      clearHistory();
      state.cutName = name.trim();
      state.order = [];
      await loadCuts();
      await showEditor();
      toast(`已复制出方案「${name.trim()}」`, "ok");
    } catch (error) {
      setStatus(`复制方案失败：${error.message}`, "error");
    }
  });
  menu.querySelector('[data-act="delete"]')?.addEventListener("click", async () => {
    if (isDefault) return;
    close();
    if (!confirm(`删除方案「${cutLabel(cut)}」？其勾选、微调与导出产物都会删除。`)) return;
    try {
      await api(`/api/projects/${encodeURIComponent(state.projectId)}/cuts/${encodeURIComponent(cutName)}`, { method: "DELETE" });
      if (state.cutName === cutName) {
        clearHistory();
        state.cutName = "default";
        state.order = [];
        await showEditor();
      }
      await loadCuts();
      toast(`方案「${cutLabel(cut)}」已删除`, "info");
    } catch (error) {
      setStatus(`删除失败：${error.message}`, "error");
    }
  });
}

export function openScriptDialog() {
  document.querySelector(".script-dialog")?.remove();
  const dlg = document.createElement("div");
  dlg.className = "script-dialog";
  dlg.innerHTML = `
    <div class="script-dialog-box">
      <h4>套用已有剪辑稿</h4>
      <div class="meta">粘入已经排好序的成片文字，系统按原话对齐回视频：错字与标点自动容错，找不到原话的段落会列进对齐报告。</div>
      <input type="text" class="settings-input" id="scriptCutName" placeholder="新方案名（如 script-v1）">
      <textarea class="prompt-editor" id="scriptText" placeholder="每个空行分段；段落顺序即成片输出顺序"></textarea>
      <label class="trim-auto" style="margin-top:8px"><input type="checkbox" id="scriptAi" checked><span>拿不准的段落交 AI 裁决（推荐）</span></label>
      <div class="prompt-actions">
        <button class="btn btn-primary" id="scriptGoBtn" type="button">生成方案</button>
        <button class="btn" id="scriptCloseBtn" type="button">取消</button>
      </div>
      <div class="settings-note" id="scriptResult"></div>
    </div>`;
  document.body.appendChild(dlg);
  dlg.querySelector("#scriptCloseBtn")?.addEventListener("click", () => dlg.remove());
  dlg.querySelector("#scriptGoBtn")?.addEventListener("click", async () => {
    const name = dlg.querySelector("#scriptCutName").value.trim();
    const script = dlg.querySelector("#scriptText").value.trim();
    const box = dlg.querySelector("#scriptResult");
    if (!name || !script) { box.textContent = "请填写方案名并粘贴文稿。"; return; }
    box.textContent = "对齐中（含 AI 裁决时约需十几秒）…";
    try {
      const result = await postJson(`/api/projects/${encodeURIComponent(state.projectId)}/cuts/from-script`, {
        name, label: name, script, ai: dlg.querySelector("#scriptAi").checked,
      });
      const report = result.report || {};
      const stats = report.stats || {};
      const unmatched = (report.paragraphs || []).filter((p) => p.status === "unmatched");
      clearHistory();
      state.cutName = (result.cut && result.cut.name) || (typeof result.cut === "string" ? result.cut : name);
      state.order = [];
      await loadCuts();
      await showEditor();
      dlg.remove();
      const warn = unmatched.length ? `；${unmatched.length} 段未匹配` : "";
      toast(`文稿方案「${state.cutName}」已生成（匹配 ${stats.auto ?? "?"} 段${warn}）`, unmatched.length ? "warn" : "ok");
    } catch (error) {
      box.textContent = `对齐失败：${error.message}`;
    }
  });
}
