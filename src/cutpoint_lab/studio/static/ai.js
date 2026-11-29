/* AI 出剪辑方案面板（右栏「AI 方案」Tab + 提示词定制）。 */
"use strict";

import { $, el, state, pb, api, postJson, putJson, setStatus, escapeHtml, prefs, activateInspectorTab, toast } from "./shared.js";
import { icon } from "./icons.js";
import { renderRows, refreshStats } from "./rows.js";
import { scheduleAutosave } from "./plan.js";
import { showEditor } from "./editor.js";
import { loadCuts, openScriptDialog } from "./cuts.js";

const INTENTS = [
  { key: "cut_fillers", label: "删口癖 / 废话 / 重复", def: true },
  { key: "hook_first", label: "开头放钩子金句", def: true },
  { key: "keep_insights", label: "保留干货观点", def: true },
  { key: "keep_stories", label: "保留案例 / 故事", def: true },
  { key: "cut_smalltalk", label: "删寒暄 / 闲聊", def: true },
  { key: "keep_data", label: "保留数据 / 结论", def: true },
];

const PROMPT_STAGES = [
  ["koubo_tighten", "筛句子（口播精简）"],
  ["content_map", "分主题（看点梳理）"],
  ["quote_candidates", "挑金句"],
];

let planPollTimer = null;

el.exitOrderedBtn?.addEventListener("click", () => {
  state.order = [];
  state.viewOriginal = false;
  renderRows();
  refreshStats();
  scheduleAutosave();
  toast("已恢复按原文顺序成片", "info");
});

el.aiPanelBtn?.addEventListener("click", () => {
  activateInspectorTab("ai");
  renderAiPanel();
});
el.aiCloseBtn?.addEventListener("click", () => { el.aiPanel.hidden = true; });

export function renderAiPanel() {
  if (promptEdit.open) { renderPromptEditor(); return; }
  const planAi = state.project?.plan_ai || {};
  if (state.planAiRunning || planAi.status === "running") { renderProgress(planAi); return; }
  renderForm(planAi);
}

function savedIntents() {
  try { return JSON.parse(localStorage.getItem("pes.planIntents") || "null"); } catch { return null; }
}

function isLongVideo() {
  const durationMs = state.sourceDurationMs || state.project?.duration_ms || 0;
  return durationMs >= 10 * 60 * 1000 || state.rows.length >= 140;
}

function renderForm(planAi) {
  if (!el.aiBody) return;
  const picked = savedIntents() || INTENTS.filter((i) => i.def).map((i) => i.key);
  const chips = INTENTS.map((intent) => `
    <label class="intent-chip"><input type="checkbox" value="${intent.key}" ${picked.includes(intent.key) ? "checked" : ""}>${escapeHtml(intent.label)}</label>`).join("");
  const long = isLongVideo();
  const lastDone = planAi.status === "done" && (planAi.cuts || []).length
    ? `<div class="ai-card"><h4>上次生成方案</h4><div class="meta">${(planAi.cuts || []).map(escapeHtml).join(" · ")}（可在顶栏方案条切换）</div></div>` : "";
  const lastError = planAi.status === "error"
    ? `<div class="ai-warning">上次运行失败：${escapeHtml(planAi.error || "未知错误")}</div>` : "";
  el.aiBody.innerHTML = `
    <div class="ai-hint" style="margin-bottom:8px">AI 通读字幕，一次完成：${long ? "分大主题 → " : ""}挑金句置顶 → 按目标时长筛句子，产出可切换的独立方案。</div>
    <div class="ai-card">
      <h4>剪辑目标（多选）</h4>
      <div class="intent-chips">${chips}</div>
      <textarea class="intent-extra" id="planIntentExtra" placeholder="补充要求（可选）：如「只保留讲 AI 工程落地的部分」"></textarea>
    </div>
    <div class="ai-card">
      <h4>成片目标时长</h4>
      <div class="budget-form">
        <input type="number" id="planDurMin" class="settings-input tc" style="width:60px;margin-top:0" min="0.5" step="0.5" value="${prefs.planDurMin}">
        <span>–</span>
        <input type="number" id="planDurMax" class="settings-input tc" style="width:60px;margin-top:0" min="0.5" step="0.5" value="${prefs.planDurMax}">
        <span>分钟</span>
      </div>
      <label class="trim-auto" style="margin-top:8px"><input type="checkbox" id="planSplit" ${long ? "checked" : ""}><span>长视频先分大主题，各出独立方案${long ? `（本片 ${state.rows.length} 句）` : ""}</span></label>
    </div>
    ${lastError}${lastDone}
    <button class="btn btn-primary" id="planRunBtn" type="button" style="width:100%">
      ${icon("sparkles", 14)}<span>开始生成方案${long ? "（长片约 2–8 分钟）" : "（约 1–2 分钟）"}</span>
    </button>
    <div class="settings-note" id="planHint"></div>
    <div class="alt-divider">或导入外部剪辑稿</div>
    <div class="alt-path">
      <div class="alt-path-text">已在外部模型排好成片文字？直接对齐回视频时间轴</div>
      <button class="btn" id="planImportBtn" type="button" style="width:100%">${icon("file-text", 14)}<span>粘贴剪辑稿对回视频</span></button>
    </div>`;
  $("planRunBtn")?.addEventListener("click", runPlan);
  $("planImportBtn")?.addEventListener("click", () => openScriptDialog());
}

async function runPlan() {
  const intent = [...el.aiBody.querySelectorAll(".intent-chip input:checked")].map((node) => node.value);
  const intentExtra = $("planIntentExtra").value.trim();
  const durMin = Number($("planDurMin").value) || 3;
  const durMax = Math.max(Number($("planDurMax").value) || 5, durMin);
  const split = $("planSplit").checked;
  localStorage.setItem("pes.planIntents", JSON.stringify(intent));
  prefs.planDurMin = durMin;
  prefs.planDurMax = durMax;
  const hint = $("planHint");
  try {
    await postJson(`/api/projects/${encodeURIComponent(state.projectId)}/plans/generate`, {
      intent, intent_extra: intentExtra || undefined,
      duration_min_s: Math.round(durMin * 60), duration_max_s: Math.round(durMax * 60),
      split_topics: split,
    });
    state.planAiRunning = true;
    state.planAiStartMs = Date.now();
    renderProgress({ status: "running", detail: "正在启动…" });
    pollPlan();
  } catch (error) {
    if (hint) hint.textContent = /not found|404/i.test(error.message)
      ? "出方案后端尚未就绪，请检查服务版本后重试。"
      : `启动失败：${error.message}`;
  }
}

function renderProgress(planAi) {
  const elapsed = state.planAiStartMs ? Math.round((Date.now() - state.planAiStartMs) / 1000) : 0;
  const stageLabel = { topics: "步骤 1 · 分大主题", quotes: "步骤 2 · 挑金句", select: "步骤 3 · 筛句子" }[planAi.stage] || "准备中";
  const topicsNote = planAi.topics_total ? ` · 主题 ${planAi.topics_done ?? 0}/${planAi.topics_total}` : "";
  el.aiBody.innerHTML = `
    <div class="ai-card">
      <h4>${icon("sparkles", 14)} 出方案中 · <span class="tc">${elapsed}s</span></h4>
      <div class="meta">${escapeHtml(stageLabel)}${topicsNote}</div>
      <div class="meta">${escapeHtml(planAi.detail || "AI 正在通读字幕…")}</div>
    </div>
    <div class="ai-hint">后台运行中，你可以继续编辑当前方案；完成后顶栏方案条将自动出现新方案。</div>`;
}

function pollPlan() {
  if (planPollTimer) clearTimeout(planPollTimer);
  planPollTimer = setTimeout(async () => {
    try {
      const project = await api(`/api/projects/${encodeURIComponent(state.projectId)}`);
      state.project = project;
      const planAi = project.plan_ai || {};
      if (planAi.status === "running") {
        if (!el.aiPanel.hidden && !promptEdit.open) renderProgress(planAi);
        pollPlan();
        return;
      }
      state.planAiRunning = false;
      if (planAi.status === "done") {
        await finishPlan(planAi);
      } else if (planAi.status === "error") {
        setStatus(`AI 出方案失败：${planAi.error || "未知错误"}`, "error");
        if (!el.aiPanel.hidden) renderAiPanel();
      }
    } catch {
      pollPlan();
    }
  }, 3000);
}

async function finishPlan(planAi) {
  const cuts = planAi.cuts || [];
  await loadCuts();
  if (cuts.length) {
    state.cutName = cuts[0];
    state.order = [];
    state.viewOriginal = false;
    await showEditor();
    if (pb.ranges.length) {
      pb.audition = null;
      pb.rangeIndex = 0;
      el.video.currentTime = pb.ranges[0].start_ms / 1000;
      el.video.play();
    }
    toast(cuts.length > 1 ? `AI 已生成 ${cuts.length} 个方案，当前已切至「${cuts[0]}」` : `方案「${cuts[0]}」已生成`, "ok");
  } else {
    setStatus("AI 出方案完成，但没有生成新方案。", "warn");
  }
  if (!el.aiPanel.hidden) renderAiPanel();
}

export function resumeAiPolling() {
  const planAi = state.project?.plan_ai;
  if (planAi?.status === "running") {
    state.planAiRunning = true;
    if (!state.planAiStartMs) state.planAiStartMs = Date.now();
    pollPlan();
  }
  const koubo = (state.aiOverview.modes || {}).koubo_tighten;
  if (koubo && koubo.status === "running") pollKoubo();
}

function pollKoubo() {
  setTimeout(async () => {
    try {
      const payload = await api(`/api/projects/${state.projectId}/ai/koubo_tighten`);
      if (payload.status === "running") { pollKoubo(); return; }
      state.aiOverview.modes.koubo_tighten = { status: payload.status, error: payload.error };
      if (payload.status === "done") await showEditor();
    } catch { /* 静默 */ }
  }, 3000);
}

// ---------- 提示词查看与编辑 ----------
const promptEdit = { open: false, mode: "koubo_tighten", data: null, saving: false };

el.aiPromptBtn?.addEventListener("click", () => {
  activateInspectorTab("ai");
  if (promptEdit.open) { promptEdit.open = false; renderAiPanel(); return; }
  openPromptEditor();
});

async function openPromptEditor() {
  promptEdit.open = true;
  el.aiBody.innerHTML = '<div class="ai-hint">加载提示词…</div>';
  try {
    promptEdit.data = await api(`/api/prompts/${promptEdit.mode}`);
    renderPromptEditor();
  } catch (error) {
    el.aiBody.innerHTML = `<div class="ai-warning">加载提示词失败：${escapeHtml(error.message)}</div>`;
  }
}

function renderPromptEditor() {
  const data = promptEdit.data;
  if (!data || data.mode !== promptEdit.mode) { openPromptEditor(); return; }
  const sourceBadge = data.source === "override"
    ? '<span class="badge badge-accent">已自定义</span>'
    : '<span class="badge">出厂默认</span>';
  const warnings = (data.warnings || []).length
    ? `<div class="ai-warning">${icon("alert-triangle", 13)} ${data.warnings.map(escapeHtml).join("；")}</div>` : "";
  const stageOptions = PROMPT_STAGES.map(([key, label]) =>
    `<option value="${key}" ${key === promptEdit.mode ? "selected" : ""}>${label}</option>`).join("");
  el.aiBody.innerHTML = `
    <div class="ai-card">
      <h4><span>剪辑理念</span> ${sourceBadge}</h4>
      <select id="promptStageSel" class="field-select">${stageOptions}</select>
      <div class="meta" style="margin-top:6px">用自然语言描述这个阶段的取舍标准即可；输出协议与硬约束由系统自动附加。</div>
    </div>
    ${warnings}
    <textarea class="prompt-editor" id="promptEditorText" spellcheck="false"></textarea>
    <div class="prompt-actions">
      <button class="btn btn-sm btn-primary" id="promptSaveBtn" type="button">保存</button>
      ${data.source === "override" ? '<button class="btn btn-sm" id="promptResetBtn" type="button">恢复默认</button>' : ""}
      <button class="btn btn-sm btn-ghost" id="promptCloseBtn" type="button">返回</button>
    </div>
    <details class="prompt-extra">
      <summary>高级选项：查看发送给 AI 的完整提示词（只读）</summary>
      <pre>${escapeHtml((data.assembled_template || data.content || "") + "\n" + (data.hard_constraints || ""))}</pre>
    </details>`;
  $("promptStageSel")?.addEventListener("change", (event) => {
    promptEdit.mode = event.target.value;
    openPromptEditor();
  });
  const textarea = $("promptEditorText");
  textarea.value = data.content || "";
  $("promptSaveBtn")?.addEventListener("click", async () => {
    if (promptEdit.saving) return;
    promptEdit.saving = true;
    try {
      const result = await putJson(`/api/prompts/${promptEdit.mode}`, { content: textarea.value });
      promptEdit.data = await api(`/api/prompts/${promptEdit.mode}`);
      const extra = (result.warnings || []).length ? `（提醒：${result.warnings.join("；")}）` : "";
      toast(`提示词已保存${extra}`, "ok");
      renderPromptEditor();
    } catch (error) {
      setStatus(`提示词保存失败：${error.message}`, "error");
    } finally {
      promptEdit.saving = false;
    }
  });
  $("promptResetBtn")?.addEventListener("click", async () => {
    if (!confirm("恢复出厂默认提示词？当前自定义内容将被移除。")) return;
    try {
      await api(`/api/prompts/${promptEdit.mode}`, { method: "DELETE" });
      promptEdit.data = await api(`/api/prompts/${promptEdit.mode}`);
      toast("已恢复默认提示词", "info");
      renderPromptEditor();
    } catch (error) {
      setStatus(`恢复默认失败：${error.message}`, "error");
    }
  });
  $("promptCloseBtn")?.addEventListener("click", () => { promptEdit.open = false; renderAiPanel(); });
}
