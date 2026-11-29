/* 编辑器视图装载：一次拉取全量状态（含 v2 可选 speakers / retake_clusters / semantic_review / qa_summary / brands），零瀑布加载。 */
"use strict";

import { el, state, pb, api, setStatus, withCut } from "./shared.js";
import { showView, updateAppbar } from "./projects.js";
import { renderRows } from "./rows.js";
import { renderAiPanel, resumeAiPolling } from "./ai.js";
import { syncPlan, applyPlanPayload } from "./plan.js";
import { updateTransport } from "./player.js";
import { loadQualityReport } from "./quality.js";
import { loadCuts } from "./cuts.js";
import { refreshBudget } from "./budget.js";
import { syncSpeakers, loadSpeakers, renderLeftNav } from "./nav.js";
import { renderSemanticBar, renderSemanticDrawer, renderRetakeDrawer, loadSemanticReview, loadRetakeReport } from "./semantic_bar.js";
import { loadExportAndPolishContext, updateQaStatusLight, renderExportPanel, stopExportAndPolishPolling } from "./exporter.js";
import { updateTopbarAsrBadge } from "./asr_panel.js";

export async function showEditor() {
  stopExportAndPolishPolling();
  try {
    const payload = await api(withCut(`/api/projects/${encodeURIComponent(state.projectId)}/editor`));
    state.rows = payload.rows || [];
    state.silences = payload.silence_gaps || [];
    state.order = payload.order || [];
    state.aiOverview = payload.ai || { modes: {} };
    state.sourceDurationMs = payload.duration_ms || payload.project?.duration_ms || 0;
    if (payload.project) state.project = { ...(state.project || {}), ...payload.project };

    // 消费 v2 editor 新增可选顶层字段（旧后端无此字段时优雅降级）
    state.retakeClusters = Array.isArray(payload.retake_clusters) ? payload.retake_clusters : [];
    state.semanticReview = payload.semantic_review || null;
    state.qaSummary = payload.qa_summary || payload.project?.export?.qa || null;
    if (Array.isArray(payload.brands) && payload.brands.length) state.brands = payload.brands;

    syncSpeakers(Array.isArray(payload.speakers) ? payload.speakers : null);

    await loadCuts();
    showView("editor");
    const mediaUrl = `/media/${state.projectId}/source`;
    if (!el.video.src.endsWith(encodeURI(mediaUrl))) el.video.src = mediaUrl;

    await loadQualityReport();
    pb.mode = "edited";
    pb.audition = null;
    el.modeToggle?.querySelectorAll(".mode-btn").forEach((button) => {
      button.classList.toggle("active", button.dataset.mode === "edited");
    });

    if (payload.plan && Array.isArray(payload.plan.ranges)) {
      applyPlanPayload(payload.plan);
    } else {
      try {
        await syncPlan();
      } catch { /* 无选中句或字幕缺词级时间戳时留空 */ }
    }

    renderRows();
    renderLeftNav();
    renderAiPanel();
    renderRetakeDrawer();
    renderSemanticBar();
    renderSemanticDrawer();
    updateQaStatusLight();
    updateTopbarAsrBadge();
    renderExportPanel();
    updateTransport();
    updateAppbar();
    refreshBudget();

    // 后台补全可选元数据：仅在项目状态已存在内容地图时才请求 /content-map，避免新项目控制台 404 噪音
    if (payload.content_map) {
      state.contentMap = payload.content_map;
      renderLeftNav();
    } else if (
      payload.project?.has_content_map
      || payload.project?.content_map_ready
      || payload.project?.content_map_ai?.status === "done"
    ) {
      api(`/api/projects/${encodeURIComponent(state.projectId)}/content-map`)
        .then((map) => { state.contentMap = map; renderLeftNav(); })
        .catch(() => { /* 未梳理，保持 null */ });
    } else {
      state.contentMap = null;
    }
    if (!payload.speakers) loadSpeakers();
    if (!payload.semantic_review) loadSemanticReview();
    if (!payload.retake_clusters) loadRetakeReport();
    loadExportAndPolishContext();

    const warning = payload.project?.ai_warning;
    setStatus(
      warning || `已加载 ${state.rows.length} 句 · 空格播停 · [ / ] 跳接缝预卷 · 拖拽划词精剪 · ? 快捷键`,
      warning ? "warn" : ""
    );
    resumeAiPolling();
  } catch (error) {
    setStatus(error.message, "error");
    showView("editor");
  }
}
