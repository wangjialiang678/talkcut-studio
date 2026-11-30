/* 启动入口：主题初始化、四联抽屉装配、专业快捷键注册、窄轨/项目库交互、深度链接 (?project=&cut=)。 */
"use strict";

import { el, state, activateInspectorTab } from "./shared.js";
import { initTheme } from "./theme.js";
import { initShortcuts } from "./shortcuts.js";
import { refreshProjects, selectProject, showView, openDrawer, closeDrawer } from "./projects.js";
import { applyAllSuggestedCuts, undoFillerBatch, renderRows } from "./rows.js";
import { runAiFillerSweep } from "./fillersweep.js";
import { loadAsrSettings } from "./asr_panel.js";
import { loadSettings } from "./settings.js";
import { renderSemanticDrawer } from "./semantic_bar.js";
import { renderQualityPanel } from "./quality.js";
import { loadExportAndPolishContext } from "./exporter.js";
import "./editor.js";
import "./nav.js";
import "./ai.js";
import "./cuts.js";
import "./budget.js";
import "./feedback.js";
import { openTopicsView } from "./topics.js";
import { openQuotesDialog } from "./quotes.js";
import "./version.js";

// 1. 初始化双主题（默认 Dark Studio，localStorage["talkcut.theme"] 持久化）
initTheme();

// 2. 初始化专业快捷键体系（Space / JKL / [] / X / M / ,. / Cmd+Z / ?）
initShortcuts();

// 3. 工具栏与窄轨事件
el.origOrderBtn?.addEventListener("click", () => {
  state.viewOriginal = !state.viewOriginal;
  renderRows();
});
el.topicsBtn?.addEventListener("click", openTopicsView);
el.railTopicsBtn?.addEventListener("click", openTopicsView);
el.quotesBtn?.addEventListener("click", () => openQuotesDialog(null));

el.railProjectsBtn?.addEventListener("click", () => {
  if (el.projectDrawer.hidden) openDrawer();
  else closeDrawer();
});
el.appbarProjectTrigger?.addEventListener("click", () => {
  if (el.projectDrawer.hidden) openDrawer();
  else closeDrawer();
});
el.railImportBtn?.addEventListener("click", () => { openDrawer(); el.fileInput?.click(); });
el.emptyImportBtn?.addEventListener("click", () => { openDrawer(); el.fileInput?.click(); });
el.emptyProjectsBtn?.addEventListener("click", openDrawer);
el.drawerCloseBtn?.addEventListener("click", closeDrawer);
el.drawerMask?.addEventListener("click", closeDrawer);

el.cutFillersBtn?.addEventListener("click", () => {
  if (!state.rows.length) return;
  applyAllSuggestedCuts();
  runAiFillerSweep();
});
el.undoCutFillersBtn?.addEventListener("click", undoFillerBatch);

// 4. 右栏四联抽屉切换
el.inspectorTabs?.addEventListener("click", (event) => {
  const btn = event.target.closest(".inspector-tab");
  if (!btn) return;
  const tab = btn.dataset.tab;
  activateInspectorTab(tab);
  if (tab === "review") { renderSemanticDrawer(); renderQualityPanel(); }
  else if (tab === "export") { loadExportAndPolishContext(); }
  else if (tab === "settings") { loadAsrSettings(); loadSettings(); }
});
activateInspectorTab("ai");

// 5. 加载反馈配置与 ASR 顶栏状态
async function loadConfig() {
  try {
    const res = await fetch("/api/config");
    const config = await res.json();
    if (config.feedback_url && /^https?:\/\//i.test(config.feedback_url)) {
      el.feedbackLink.href = config.feedback_url;
      el.feedbackLink.hidden = false;
    }
  } catch (err) {
    console.warn("加载配置失败，反馈入口保持隐藏", err);
  }
}

loadConfig();
loadAsrSettings();
setInterval(refreshProjects, 8000);

const params = new URLSearchParams(window.location.search);
const initialProjectId = params.get("project")?.trim();
const rawCutParam = params.get("cut")?.trim() || "";
const initialCut = rawCutParam || "default";
if (initialProjectId) {
  selectProject(initialProjectId, initialCut, Boolean(rawCutParam));
} else {
  refreshProjects();
  showView("empty");
}
