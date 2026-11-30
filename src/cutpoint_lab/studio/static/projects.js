/* 项目列表、导入（文件/路径）、流水线进度视图（零 Emoji 版）。 */
"use strict";

import { el, state, api, postJson, escapeHtml, fmtClock, STAGE_LABELS, toast } from "./shared.js";
import { icon } from "./icons.js";
import { resetPlayback } from "./player.js";
import { showEditor } from "./editor.js";
import { clearFillerBatch } from "./rows.js";
import { resetBudget } from "./budget.js";
import { clearHistory } from "./history.js";

export function openDrawer() {
  if (el.projectDrawer) el.projectDrawer.hidden = false;
  if (el.drawerMask) el.drawerMask.hidden = false;
}

export function closeDrawer() {
  if (el.projectDrawer) el.projectDrawer.hidden = true;
  if (el.drawerMask) el.drawerMask.hidden = true;
}

export function updateAppbar() {
  const project = state.project;
  if (el.appbarName) el.appbarName.textContent = project?.name || project?.id || "Paper Edit Studio";
  if (el.appbarMeta) {
    el.appbarMeta.textContent = project
      ? `${fmtClock(project.duration_ms || state.sourceDurationMs || 0)} · ${state.rows.length || "…"} 句`
      : "";
  }
}

export async function refreshProjects() {
  try {
    const { projects } = await api("/api/projects");
    if (el.railProjectCount) {
      el.railProjectCount.textContent = String(projects.length);
      el.railProjectCount.hidden = !projects.length;
    }
    if (!el.projectList) return;
    el.projectList.innerHTML = "";
    for (const project of projects) {
      const item = document.createElement("div");
      item.className = `project-item ${project.id === state.projectId ? "active" : ""}`;
      const meta = project.error
        ? `<div class="p-meta err">失败：${escapeHtml(String(project.error).slice(0, 60))}</div>`
        : `<div class="p-meta">${escapeHtml(project.stage_message || project.stage || "")}</div>`;
      item.innerHTML = `<div class="p-name">${escapeHtml(project.name || project.id)}</div>${meta}`;
      item.addEventListener("click", () => selectProject(project.id));
      el.projectList.appendChild(item);
    }
  } catch (error) {
    console.error(error);
  }
}

export function uploadFile(file) {
  if (el.uploadProgress) el.uploadProgress.hidden = false;
  const xhr = new XMLHttpRequest();
  xhr.open("POST", `/api/projects/upload?filename=${encodeURIComponent(file.name)}`);
  xhr.upload.onprogress = (event) => {
    if (event.lengthComputable) {
      const pct = Math.round((event.loaded / event.total) * 100);
      if (el.uploadBar) el.uploadBar.style.width = `${pct}%`;
      if (el.uploadPct) el.uploadPct.textContent = `${pct}%`;
    }
  };
  xhr.onload = () => {
    if (el.uploadProgress) el.uploadProgress.hidden = true;
    if (el.uploadBar) el.uploadBar.style.width = "0";
    try {
      const payload = JSON.parse(xhr.responseText);
      if (xhr.status >= 400 || payload.ok === false) throw new Error(payload.error || "上传失败");
      refreshProjects();
      selectProject(payload.id);
    } catch (error) {
      toast(error.message, "error");
    }
  };
  xhr.onerror = () => {
    if (el.uploadProgress) el.uploadProgress.hidden = true;
    toast("上传失败，请检查本地服务连接", "error");
  };
  xhr.send(file);
}

el.pickFileBtn?.addEventListener("click", () => el.fileInput?.click());
el.fileInput?.addEventListener("change", () => {
  if (el.fileInput.files[0]) uploadFile(el.fileInput.files[0]);
  el.fileInput.value = "";
});
el.importZone?.addEventListener("dragover", (event) => { event.preventDefault(); el.importZone.classList.add("dragover"); });
el.importZone?.addEventListener("dragleave", () => el.importZone.classList.remove("dragover"));
el.importZone?.addEventListener("drop", (event) => {
  event.preventDefault();
  el.importZone.classList.remove("dragover");
  const file = event.dataTransfer.files && event.dataTransfer.files[0];
  if (file) uploadFile(file);
});
el.importPathBtn?.addEventListener("click", async () => {
  const path = el.pathInput.value.trim();
  if (!path) return;
  try {
    const payload = await postJson("/api/projects/import-path", { path });
    el.pathInput.value = "";
    refreshProjects();
    selectProject(payload.id);
  } catch (error) {
    toast(error.message, "error");
  }
});

let pendingExplicitCut = false;

export async function selectProject(projectId, initialCut = "default", explicitCut = false) {
  state.projectId = projectId;
  state.orderedGroups = null;
  state.order = [];
  state.viewOriginal = false;
  state.cutName = initialCut || "default";
  pendingExplicitCut = Boolean(explicitCut) || (Boolean(initialCut) && initialCut !== "default");
  state.contentMap = null;
  state.contentMapAiRunning = false;
  state.quotes = null;
  state.quotesAiRunning = false;
  state.budget = null;
  state.quality.autoReviewed = false;
  state.filterStatus = "all";
  state.filterSpeaker = null;
  state.searchQuery = "";
  state.collapsedRows.clear();
  state.expandedClusters.clear();
  state.retakeClusters = [];
  state.semanticReview = null;
  state.qaSummary = null;
  state.polishStatus = null;
  state.polishStyleState = null;
  state.subtitlePolishDiff = null;
  state.bgmPreview = null;
  clearHistory();
  resetBudget();
  resetPlayback();
  clearFillerBatch();
  clearTimers();
  if (el.exportResult) el.exportResult.hidden = true;
  closeDrawer();
  await refreshProjects();
  await pollProjectOnce();
}

export function clearTimers() {
  if (state.pollTimer) { clearTimeout(state.pollTimer); state.pollTimer = null; }
  if (state.exportTimer) { clearTimeout(state.exportTimer); state.exportTimer = null; }
  if (state.polishTimer) { clearTimeout(state.polishTimer); state.polishTimer = null; }
  for (const key of Object.keys(state.aiPollTimers)) { clearTimeout(state.aiPollTimers[key]); delete state.aiPollTimers[key]; }
}

async function pollProjectOnce() {
  if (!state.projectId) return;
  try {
    const project = await api(`/api/projects/${encodeURIComponent(state.projectId)}`);
    state.project = project;
    // 多机位无 state.json 项目未显式指定 ?cut= 时自动采用后端推导的 default_cut（如 multicam）
    if (!pendingExplicitCut && project.default_cut && state.cutName === "default" && project.default_cut !== "default") {
      state.cutName = project.default_cut;
    }
    updateAppbar();
    if (project.stage === "ready" && project.transcript_ready) {
      showEditor();
      return;
    }
    showPipeline(project);
    if (project.stage !== "error") {
      state.pollTimer = setTimeout(pollProjectOnce, 2000);
    }
  } catch (error) {
    showPipeline({ stage: "error", error: error.message, name: state.projectId });
  }
}

export function showView(name) {
  if (el.emptyView) el.emptyView.hidden = name !== "empty";
  if (el.pipelineView) el.pipelineView.hidden = name !== "pipeline";
  if (el.editorView) el.editorView.hidden = name !== "editor";
  if (el.topicsView) el.topicsView.hidden = name !== "topics";
}

function showPipeline(project) {
  showView("pipeline");
  if (el.pipelineTitle) el.pipelineTitle.textContent = `${project.name || ""} · ${project.stage_message || "处理中…"}`;
  if (!el.stageList) return;
  el.stageList.innerHTML = "";
  const stageIndex = STAGE_LABELS.findIndex(([key]) => key === project.stage);
  STAGE_LABELS.forEach(([, label], index) => {
    const li = document.createElement("li");
    if (project.stage === "error") {
      li.textContent = label;
      if (index < stageIndex) li.className = "done";
    } else if (index < stageIndex || project.stage === "ready") {
      li.className = "done";
      li.innerHTML = `${icon("check-circle", 14)}<span>${escapeHtml(label)}</span>`;
    } else if (index === stageIndex) {
      li.className = "current";
      li.textContent = label;
    } else {
      li.textContent = label;
    }
    el.stageList.appendChild(li);
  });
  const failed = project.stage === "error";
  if (el.pipelineError) el.pipelineError.hidden = !failed;
  if (failed && el.pipelineErrorText) el.pipelineErrorText.textContent = project.error || "未知错误";
}

el.retryBtn?.addEventListener("click", async () => {
  try {
    await postJson(`/api/projects/${encodeURIComponent(state.projectId)}/retry`);
    pollProjectOnce();
  } catch (error) {
    toast(error.message, "error");
  }
});
