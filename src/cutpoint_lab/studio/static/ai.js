/* AI 出剪辑方案面板（右栏「AI 方案」Tab + 提示词定制）。 */
"use strict";

import { $, el, state, pb, api, tryApi, postJson, putJson, setStatus, escapeHtml, prefs, activateInspectorTab, toast } from "./shared.js";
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

const DEFAULT_PRESETS = [
  {
    key: "default_3_5m",
    label: "默认精选（3-5m·金句）",
    short_label: "默认精选 · 3-5m",
    badge: "★推荐默认",
    desc: "挑金句置顶，按 3–5 分钟精选高密干货",
    mode: "ai_plan",
    duration_min_s: 180,
    duration_max_s: 300,
    split_topics: false,
    intents: ["cut_fillers", "hook_first", "keep_insights", "keep_stories", "cut_smalltalk", "keep_data"],
    default: true,
  },
  {
    key: "viral_1m",
    label: "1 分钟爆款切片",
    short_label: "1m 爆款切片",
    badge: "短平快",
    desc: "强钩子高密度，50–90 秒竖屏爆款节奏",
    mode: "ai_plan",
    duration_min_s: 50,
    duration_max_s: 90,
    split_topics: false,
    intents: ["cut_fillers", "hook_first", "keep_insights", "cut_smalltalk", "keep_data"],
    default: false,
  },
  {
    key: "full_clean",
    label: "完整去口癖（保原序）",
    short_label: "完整去口癖",
    badge: "秒出",
    desc: "保全部原句与原序，自动清理口癖与冗余停顿",
    mode: "instant_clean",
    duration_min_s: null,
    duration_max_s: null,
    split_topics: false,
    intents: ["cut_fillers"],
    default: false,
  },
  {
    key: "raw_polish",
    label: "原片直包装（零删剪）",
    short_label: "原片直包装",
    badge: "秒出",
    desc: "零删剪保留原片，直通空镜与视觉包装",
    mode: "instant_raw",
    duration_min_s: null,
    duration_max_s: null,
    split_topics: false,
    intents: [],
    default: false,
  },
  {
    key: "retake_best",
    label: "重读择优（NG/提词版）",
    short_label: "重读择优",
    badge: "NG 去重",
    desc: "专注去除重读口误与废话，保留完整干货案例",
    mode: "ai_plan",
    duration_min_s: 180,
    duration_max_s: 600,
    split_topics: false,
    intents: ["cut_fillers", "keep_insights", "keep_stories", "keep_data"],
    default: false,
  },
];

const presetState = {
  projectId: null,
  loading: false,
  presets: DEFAULT_PRESETS,
  intents: INTENTS,
  selectedKey: "default_3_5m",
};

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

function activePreset() {
  const list = presetState.presets.length ? presetState.presets : DEFAULT_PRESETS;
  return list.find((p) => p.key === presetState.selectedKey)
    || list.find((p) => p.default)
    || list[0];
}

function isInstantPreset(preset) {
  return preset?.mode === "instant_clean" || preset?.mode === "instant_raw";
}

function formatMinutesInput(seconds, fallback) {
  if (seconds === null || seconds === undefined || !Number.isFinite(Number(seconds)) || Number(seconds) <= 0) {
    return fallback;
  }
  const mins = Number(seconds) / 60;
  return Number(mins.toFixed(1));
}

async function ensurePresetsLoaded() {
  const pid = state.projectId;
  if (!pid || presetState.projectId === pid || presetState.loading) return;
  presetState.loading = true;
  try {
    const payload = await tryApi(`/api/projects/${encodeURIComponent(pid)}/intents`);
    if (state.projectId !== pid) return;
    presetState.projectId = pid;
    if (payload && Array.isArray(payload.presets) && payload.presets.length) {
      presetState.presets = payload.presets;
      if (!presetState.presets.some((p) => p.key === presetState.selectedKey)) {
        const def = presetState.presets.find((p) => p.default) || presetState.presets[0];
        presetState.selectedKey = def.key;
      }
    } else {
      presetState.presets = DEFAULT_PRESETS;
    }
    if (payload && Array.isArray(payload.intents) && payload.intents.length) {
      presetState.intents = payload.intents.map((item) => ({
        key: item.key,
        label: item.label || item.key,
        def: item.def !== false,
      }));
    }
    if (!el.aiPanel?.hidden && !promptEdit.open && !state.planAiRunning && state.project?.plan_ai?.status !== "running") {
      renderForm(state.project?.plan_ai || {});
    }
  } finally {
    presetState.loading = false;
  }
}

export function renderAiPanel() {
  if (promptEdit.open) { renderPromptEditor(); return; }
  const planAi = state.project?.plan_ai || {};
  if (state.planAiRunning || planAi.status === "running") { renderProgress(planAi); return; }
  renderForm(planAi);
  ensurePresetsLoaded();
}

function savedIntents() {
  try { return JSON.parse(localStorage.getItem("pes.planIntents") || "null"); } catch { return null; }
}

function isLongVideo() {
  const durationMs = state.sourceDurationMs || state.project?.duration_ms || 0;
  return durationMs >= 10 * 60 * 1000 || state.rows.length >= 140;
}

function presetBadgeClass(preset) {
  if (preset.default) return "preset-badge is-default";
  if (isInstantPreset(preset)) return "preset-badge is-instant";
  return "preset-badge";
}

function updateRunButtonLabel(preset, long) {
  const btn = $("planRunBtn");
  if (!btn) return;
  if (isInstantPreset(preset)) {
    btn.innerHTML = `${icon("sparkles", 14)}<span>立即生成「${escapeHtml(preset.short_label || preset.label)}」（秒出）</span>`;
  } else {
    btn.innerHTML = `${icon("sparkles", 14)}<span>开始生成方案${long ? "（长片约 2–8 分钟）" : "（约 1–2 分钟）"}</span>`;
  }
}

function applyPresetToForm(preset, long) {
  if (!preset || !el.aiBody) return;
  presetState.selectedKey = preset.key;
  el.aiBody.querySelectorAll(".preset-card[data-preset]").forEach((card) => {
    card.classList.toggle("is-selected", card.dataset.preset === preset.key);
  });
  if (Array.isArray(preset.intents)) {
    const intentSet = new Set(preset.intents);
    el.aiBody.querySelectorAll(".intent-chip input").forEach((input) => {
      input.checked = intentSet.has(input.value);
    });
  }
  const durMinInput = $("planDurMin");
  const durMaxInput = $("planDurMax");
  const durCard = $("planDurCard");
  if (isInstantPreset(preset)) {
    if (durCard) durCard.classList.add("is-muted");
  } else {
    if (durCard) durCard.classList.remove("is-muted");
    if (durMinInput && preset.duration_min_s != null) {
      durMinInput.value = String(formatMinutesInput(preset.duration_min_s, prefs.planDurMin));
    }
    if (durMaxInput && preset.duration_max_s != null) {
      durMaxInput.value = String(formatMinutesInput(preset.duration_max_s, prefs.planDurMax));
    }
  }
  const splitInput = $("planSplit");
  if (splitInput && typeof preset.split_topics === "boolean") {
    splitInput.checked = preset.split_topics;
  }
  updateRunButtonLabel(preset, long);
}

function renderForm(planAi) {
  if (!el.aiBody) return;
  const presets = presetState.presets.length ? presetState.presets : DEFAULT_PRESETS;
  const current = activePreset();
  const intentsList = presetState.intents.length ? presetState.intents : INTENTS;
  const picked = Array.isArray(current?.intents)
    ? current.intents
    : (savedIntents() || intentsList.filter((i) => i.def).map((i) => i.key));
  const chips = intentsList.map((intent) => `
    <label class="intent-chip"><input type="checkbox" value="${escapeHtml(intent.key)}" ${picked.includes(intent.key) ? "checked" : ""}>${escapeHtml(intent.label)}</label>`).join("");
  const long = isLongVideo();
  const durMinVal = formatMinutesInput(current?.duration_min_s, prefs.planDurMin);
  const durMaxVal = formatMinutesInput(current?.duration_max_s, prefs.planDurMax);
  const splitChecked = typeof current?.split_topics === "boolean" ? current.split_topics : long;
  const presetCards = presets.map((preset) => {
    const selected = preset.key === current?.key;
    const badgeText = preset.badge || (preset.default ? "★推荐默认" : (isInstantPreset(preset) ? "秒出" : ""));
    return `
      <button class="preset-card${selected ? " is-selected" : ""}" type="button" data-preset="${escapeHtml(preset.key)}" title="${escapeHtml(preset.desc || preset.label)}">
        <div class="preset-card-head">
          <span class="preset-card-title">${escapeHtml(preset.label)}</span>
          ${badgeText ? `<span class="${presetBadgeClass(preset)}">${escapeHtml(badgeText)}</span>` : ""}
        </div>
        ${preset.desc ? `<div class="preset-card-desc">${escapeHtml(preset.desc)}</div>` : ""}
      </button>`;
  }).join("");
  const lastDone = planAi.status === "done" && (planAi.cuts || []).length
    ? `<div class="ai-card"><h4>上次生成方案</h4><div class="meta">${(planAi.cuts || []).map(escapeHtml).join(" · ")}（可在顶栏方案条切换）</div></div>` : "";
  const lastError = planAi.status === "error"
    ? `<div class="ai-warning">上次运行失败：${escapeHtml(planAi.error || "未知错误")}</div>` : "";
  el.aiBody.innerHTML = `
    <div class="ai-card">
      <h4>快捷方案预设</h4>
      <div class="preset-grid">${presetCards}</div>
    </div>
    <div class="ai-card">
      <h4>剪辑目标（多选）</h4>
      <div class="intent-chips">${chips}</div>
      <textarea class="intent-extra" id="planIntentExtra" placeholder="补充要求（可选）：如「只保留讲 AI 工程落地的部分」"></textarea>
    </div>
    <div class="ai-card${isInstantPreset(current) ? " is-muted" : ""}" id="planDurCard">
      <h4>成片目标时长</h4>
      <div class="budget-form">
        <input type="number" id="planDurMin" class="settings-input tc" style="width:60px;margin-top:0" min="0.5" step="0.5" value="${durMinVal}">
        <span>–</span>
        <input type="number" id="planDurMax" class="settings-input tc" style="width:60px;margin-top:0" min="0.5" step="0.5" value="${durMaxVal}">
        <span>分钟</span>
      </div>
      <label class="trim-auto" style="margin-top:8px"><input type="checkbox" id="planSplit" ${splitChecked ? "checked" : ""}><span>长视频先分大主题，各出独立方案${long ? `（本片 ${state.rows.length} 句）` : ""}</span></label>
    </div>
    ${lastError}${lastDone}
    <button class="btn btn-primary" id="planRunBtn" type="button" style="width:100%"></button>
    <div class="settings-note" id="planHint"></div>
    <div class="alt-divider">或导入外部剪辑稿</div>
    <div class="alt-path">
      <div class="alt-path-text">已在外部模型排好成片文字？直接对齐回视频时间轴</div>
      <button class="btn" id="planImportBtn" type="button" style="width:100%">${icon("file-text", 14)}<span>粘贴剪辑稿对回视频</span></button>
    </div>`;
  updateRunButtonLabel(current, long);
  el.aiBody.querySelectorAll(".preset-card[data-preset]").forEach((card) => {
    card.addEventListener("click", () => {
      const target = presets.find((p) => p.key === card.dataset.preset);
      if (target) applyPresetToForm(target, long);
    });
  });
  $("planRunBtn")?.addEventListener("click", runPlan);
  $("planImportBtn")?.addEventListener("click", () => openScriptDialog());
}

async function runPlan() {
  const preset = activePreset();
  const intent = [...el.aiBody.querySelectorAll(".intent-chip input:checked")].map((node) => node.value);
  const intentExtra = $("planIntentExtra").value.trim();
  const durMin = Number($("planDurMin").value) || 3;
  const durMax = Math.max(Number($("planDurMax").value) || 5, durMin);
  const split = $("planSplit").checked;
  localStorage.setItem("pes.planIntents", JSON.stringify(intent));
  prefs.planDurMin = durMin;
  prefs.planDurMax = durMax;
  const hint = $("planHint");
  const runBtn = $("planRunBtn");
  if (runBtn) runBtn.disabled = true;
  if (hint) hint.textContent = isInstantPreset(preset) ? "正在秒速生成方案…" : "";
  try {
    const result = await postJson(`/api/projects/${encodeURIComponent(state.projectId)}/plans/generate`, {
      preset_key: preset?.key || undefined,
      intent,
      intent_extra: intentExtra || undefined,
      duration_min_s: Math.round(durMin * 60),
      duration_max_s: Math.round(durMax * 60),
      split_topics: split,
    });
    if (result && result.instant) {
      const cutName = typeof result.cut === "string"
        ? result.cut
        : (result.cut?.name || (Array.isArray(result.cuts) ? result.cuts[0] : null));
      const cutsList = Array.isArray(result.cuts) && result.cuts.length
        ? result.cuts
        : (cutName ? [cutName] : []);
      await finishPlan({ status: "done", cuts: cutsList });
      return;
    }
    state.planAiRunning = true;
    state.planAiStartMs = Date.now();
    renderProgress({ status: "running", detail: "正在启动…" });
    pollPlan();
  } catch (error) {
    if (runBtn) runBtn.disabled = false;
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
