/* 共享基础：DOM 注册表、全局状态、HTTP 封装、Toast 通知、通用工具。
   所有模块从这里取 el / state / pb，避免循环依赖扩散。 */
"use strict";

export const $ = (id) => document.getElementById(id);

export const el = {
  // 导入与项目抽屉
  importZone: $("importZone"), fileInput: $("fileInput"),
  pickFileBtn: $("pickFileBtn"), pathInput: $("pathInput"), importPathBtn: $("importPathBtn"),
  uploadProgress: $("uploadProgress"), uploadBar: $("uploadBar"), uploadPct: $("uploadPct"),
  projectList: $("projectList"),
  // 反馈
  feedbackLink: $("feedbackLink"),
  feedbackDialog: $("feedbackDialog"), feedbackForm: $("feedbackForm"),
  feedbackCloseBtn: $("feedbackCloseBtn"), feedbackCancelBtn: $("feedbackCancelBtn"),
  feedbackType: $("feedbackType"), feedbackTitle: $("feedbackTitle"),
  feedbackBody: $("feedbackBody"), feedbackContact: $("feedbackContact"),
  feedbackSubmitBtn: $("feedbackSubmitBtn"), feedbackStatus: $("feedbackStatus"),
  diagnosticPreview: $("diagnosticPreview"),
  // 左侧工具窄栏与抽屉
  rail: $("rail"), railProjectsBtn: $("railProjectsBtn"), railImportBtn: $("railImportBtn"),
  railProjectCount: $("railProjectCount"), railTopicsBtn: $("railTopicsBtn"),
  projectDrawer: $("projectDrawer"), drawerMask: $("drawerMask"), drawerCloseBtn: $("drawerCloseBtn"),
  // 顶栏与全局状态灯
  appbar: $("appbar"), appbarName: $("appbarName"), appbarMeta: $("appbarMeta"),
  appbarProjectTrigger: $("appbarProjectTrigger"),
  navToggleBtn: $("navToggleBtn"),
  asrStatusBtn: $("asrStatusBtn"), topbarSpeedBtn: $("topbarSpeedBtn"),
  qaStatusBtn: $("qaStatusBtn"),
  undoBtn: $("undoBtn"), redoBtn: $("redoBtn"),
  themeToggleBtn: $("themeToggleBtn"), helpBtn: $("helpBtn"),
  // 主视图
  emptyView: $("emptyView"), emptyImportBtn: $("emptyImportBtn"), emptyProjectsBtn: $("emptyProjectsBtn"),
  pipelineView: $("pipelineView"), pipelineTitle: $("pipelineTitle"),
  stageList: $("stageList"), pipelineError: $("pipelineError"), pipelineErrorText: $("pipelineErrorText"),
  retryBtn: $("retryBtn"),
  topicsView: $("topicsView"), topicsBody: $("topicsBody"), topicsBtn: $("topicsBtn"),
  // 编辑器三栏
  editorView: $("editorView"),
  leftNav: $("leftNav"), navProjectCard: $("navProjectCard"),
  navOutline: $("navOutline"), navSpeakers: $("navSpeakers"), navFilters: $("navFilters"),
  navDropHint: $("navDropHint"),
  // 中栏纸面精剪流
  semanticBar: $("semanticBar"),
  planEmpty: $("planEmpty"), rows: $("rows"),
  cutBar: $("cutBar"),
  quotesBtn: $("quotesBtn"), cutFillersBtn: $("cutFillersBtn"), undoCutFillersBtn: $("undoCutFillersBtn"),
  retakeAlignBtn: $("retakeAlignBtn"), retakeFoldToggle: $("retakeFoldToggle"),
  qualityBtn: $("qualityBtn"), qualityCount: $("qualityCount"),
  budgetChip: $("budgetChip"), origOrderBtn: $("origOrderBtn"),
  flowSearchInput: $("flowSearchInput"), flowSearchMeta: $("flowSearchMeta"),
  flowSearchPrev: $("flowSearchPrev"), flowSearchNext: $("flowSearchNext"),
  foldDroppedBtn: $("foldDroppedBtn"),
  orderedBanner: $("orderedBanner"), exitOrderedBtn: $("exitOrderedBtn"), replaceBar: $("replaceBar"),
  // 右栏播放器、常驻接缝微调器、四联抽屉
  rightPane: $("rightPane"), rightResizer: $("rightResizer"),
  videoFrame: $("videoFrame"), video: $("video"),
  playBtn: $("playBtn"), progressBar: $("progressBar"), progressFill: $("progressFill"),
  progressSeams: $("progressSeams"),
  timeLabel: $("timeLabel"), modeToggle: $("modeToggle"), speedControl: $("speedControl"),
  statDuration: $("statDuration"), statKept: $("statKept"),
  statCompression: $("statCompression"), statSpeedDuration: $("statSpeedDuration"),
  statusBox: $("statusBox"), exportResult: $("exportResult"),
  // 常驻接缝微调器
  seamInspector: $("seamInspector"), seamTitleMeta: $("seamTitleMeta"),
  seamPrevBtn: $("seamPrevBtn"), seamNextBtn: $("seamNextBtn"),
  seamQaBanner: $("seamQaBanner"), seamCanvas: $("seamCanvas"),
  seamWordsCaption: $("seamWordsCaption"),
  seamEdgeToggle: $("seamEdgeToggle"), seamNudgeReadout: $("seamNudgeReadout"),
  seamListenBtn: $("seamListenBtn"), seamAutoAudition: $("seamAutoAudition"),
  seamResetBtn: $("seamResetBtn"),
  // 四联抽屉与兼容节点
  inspectorTabs: $("inspectorTabs"),
  aiPanelBtn: $("aiPanelBtn"), exportBtn: $("exportBtn"),
  aiPanel: $("aiPanel"), aiCloseBtn: $("aiCloseBtn"),
  aiBody: $("aiBody"), aiPromptBtn: $("aiPromptBtn"), retakeDrawerSection: $("retakeDrawerSection"),
  qualityPanel: $("qualityPanel"), qualityCloseBtn: $("qualityCloseBtn"),
  semanticDrawerSection: $("semanticDrawerSection"), qualityBody: $("qualityBody"),
  exportPanel: $("exportPanel"), exportPanelBody: $("exportPanelBody"),
  settingsBtn: $("settingsBtn"), settingsPanel: $("settingsPanel"), settingsCloseBtn: $("settingsCloseBtn"),
  asrPanelSection: $("asrPanelSection"), settingsBody: $("settingsBody"),
  // 浮层与 Toast
  toastHost: $("toastHost"),
  shortcutsModal: $("shortcutsModal"),
};

export const STAGE_LABELS = [
  ["imported", "已导入"],
  ["probing", "读取媒体信息"],
  ["extracting_audio", "提取音频"],
  ["transcribing", "语音识别（生成字幕）"],
  ["ai_suggesting", "AI 保留建议"],
  ["ready", "就绪"],
];
export const MODE_NAMES = { koubo_tighten: "口播精剪", topic_slicing: "主题切片", highlight_remix: "金句混剪" };

export const state = {
  projectId: null, project: null,
  rows: [], silences: [], sourceDurationMs: 0,
  aiOverview: { modes: {} }, aiMode: "koubo_tighten", aiData: {},
  orderedGroups: null,
  order: [],            // EDL 成片顺序（空=按原序+勾选）；预览/导出/SRT 唯一权威
  viewOriginal: false,  // true=列表按原始顺序显示（仅查看，不影响成片）
  cutName: "default",  // 当前成片方案
  cuts: [],             // 方案列表 [{name,label,...}]
  pollTimer: null, aiPollTimers: {}, exportTimer: null, polishTimer: null,
  quality: { report: null, aiRunning: false, autoReviewed: false },
  contentMap: null, contentMapAiRunning: false,
  quotes: null, quotesAiRunning: false,
  budget: null,
  planEmptyDismissed: false,
  planAiRunning: false, planAiStartMs: 0,
  // v2 专业剪辑台扩展状态
  speakers: [],             // [{speaker_id, label, role, speaking_ms, segment_count, ratio}]
  speakerMap: new Map(),    // speaker_id -> {label, colorIdx, ...}
  retakeClusters: [],       // 重读簇列表
  retakeFoldEnabled: true,  // 默认折叠淘汰废遍
  expandedClusters: new Set(),
  semanticReview: null,     // {status, items: [...]}
  qaSummary: null,          // 最近一次导出 QA 摘要
  brands: [],               // 可用品牌配置
  polishStatus: null,       // video-polish 包装进度
  stylePacksCatalog: null,  // GET /api/style-packs 风格包目录
  polishStyleState: null,   // 当前 Cut 的 Gate 2 风格包与 BGM 状态
  subtitlePolishDiff: null, // GET /api/subtitle-polish-diff 展示字幕精校对比
  bgmPreview: null,         // 最近一次 5 秒人声混听结果
  asrSettings: null,        // {config, capabilities}
  pacingSpeed: 1.0,         // 1.0–1.5x 语速预览与导出
  gapCompact: { enabled: true, max_inter_gap_ms: 280, max_intra_gap_ms: 180 },
  exportOpts: { normalize_lufs: -16.0, pcm_crossfade: true, run_qa: true, qa_mode: "full", brand_id: "superbrain-org" },
  // 筛选、搜索、折叠与选区
  filterStatus: "all",      // all | kept | dropped | retakes | semantic | quality | quotes
  filterSpeaker: null,      // speaker_id | null
  searchQuery: "",
  searchMatches: [],
  searchCursor: -1,
  collapsedRows: new Set(),
  foldAllDropped: false,
  focusedRowId: null,
  selectionAnchor: null,    // {rowId, ti}
  selectedTokens: [],       // [{rowId, ti}]
  // 接缝表
  planCuts: [],             // 后端 plan.cuts[] 或由 ranges 推导的接缝表
  activeSeamIndex: 0,
  activeInspectorTab: "ai",
  leftNavCollapsed: false,
};

export function withCut(path) {
  const sep = path.includes("?") ? "&" : "?";
  return `${path}${sep}cut=${encodeURIComponent(state.cutName)}`;
}

export function normalizeSpeakerId(raw) {
  if (raw === null || raw === undefined) return "spk_0";
  const text = String(raw).trim();
  if (!text) return "spk_0";
  if (/^\d+$/.test(text)) return `spk_${text}`;
  const m = text.match(/^(?:speaker|spk)[\s_-]*(\d+)$/i);
  if (m) return `spk_${m[1]}`;
  return text;
}

/* 播放引擎：成片=按 plan.ranges 顺序跳播，原片=线性播放。
   audition 是叠加在成片模式上的一次性试听（单句/选区/接缝），播完自动暂停。 */
export const pb = {
  mode: "edited",
  ranges: [],
  editedTotal: 0,
  prefix: [],
  rangeIndex: 0,
  audition: null,
  raf: null,
  shuttleDir: 0,       // -2, -1, 0, 1, 1.5, 2
  reverseTimer: null,
};

export async function api(path, options = {}) {
  const response = await fetch(path, options);
  let payload = {};
  try { payload = await response.json(); } catch { /* 非 JSON 响应 */ }
  if (!response.ok || payload.ok === false) {
    const err = new Error(payload.error || `请求失败（${response.status}）`);
    err.status = response.status;
    err.payload = payload;
    throw err;
  }
  return payload;
}

/* 优雅降级请求：针对 v2 新增后端端点，404/未就绪返回 null 不抛错。 */
export async function tryApi(path, options = {}) {
  try {
    const response = await fetch(path, options);
    if (response.status === 404 || response.status === 405 || response.status === 501) return null;
    let payload = {};
    try { payload = await response.json(); } catch { return null; }
    if (!response.ok || payload.ok === false) return null;
    return payload;
  } catch {
    return null;
  }
}

export function postJson(path, body) {
  return api(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });
}

export function putJson(path, body) {
  return api(path, { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });
}

export function fmtClock(ms) {
  const total = Math.max(0, Math.round((Number(ms) || 0) / 1000));
  return `${String(Math.floor(total / 60)).padStart(2, "0")}:${String(total % 60).padStart(2, "0")}`;
}

export function fmtTimecode(ms) {
  const safe = Math.max(0, Number(ms) || 0);
  const mins = Math.floor(safe / 60000);
  const secs = Math.floor((safe % 60000) / 1000);
  const tenths = Math.floor((safe % 1000) / 100);
  return `${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}.${tenths}`;
}

export function setStatus(message, kind = "") {
  if (!el.statusBox) return;
  el.statusBox.textContent = message;
  el.statusBox.className = `status ${kind}`.trim();
}

export function toast(message, kind = "info", durationMs = 2800) {
  const host = el.toastHost;
  if (!host) { setStatus(message, kind === "error" ? "error" : kind === "warn" ? "warn" : ""); return; }
  const item = document.createElement("div");
  item.className = `toast toast-${kind}`;
  item.textContent = message;
  host.appendChild(item);
  requestAnimationFrame(() => item.classList.add("is-in"));
  setTimeout(() => {
    item.classList.remove("is-in");
    setTimeout(() => item.remove(), 220);
  }, durationMs);
}

export function escapeHtml(text) {
  return String(text ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

export function autoGrow(textarea) {
  textarea.style.height = "auto";
  textarea.style.height = `${textarea.scrollHeight}px`;
}

export function markActive(id, scroll = false) {
  state.focusedRowId = id;
  if (!el.rows) return;
  const node = el.rows.querySelector(`.subtitle-row[data-id="${CSS.escape(id)}"]`);
  if (!node) return;
  if (!node.classList.contains("active")) {
    el.rows.querySelectorAll(".subtitle-row.active").forEach((item) => item.classList.remove("active"));
    node.classList.add("active");
  }
  if (scroll) node.scrollIntoView({ block: "nearest", behavior: "smooth" });
}

/* 切换右栏四联专业抽屉 Tab（同步兼容 aiPanel / qualityPanel / exportPanel / settingsPanel 显隐）。 */
export function activateInspectorTab(tabId) {
  const valid = ["ai", "review", "export", "settings"].includes(tabId) ? tabId : "ai";
  state.activeInspectorTab = valid;
  if (el.inspectorTabs) {
    el.inspectorTabs.querySelectorAll(".inspector-tab").forEach((btn) => {
      const active = btn.dataset.tab === valid;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
    });
  }
  if (el.aiPanel) el.aiPanel.hidden = valid !== "ai";
  if (el.qualityPanel) el.qualityPanel.hidden = valid !== "review";
  if (el.exportPanel) el.exportPanel.hidden = valid !== "export";
  if (el.settingsPanel) el.settingsPanel.hidden = valid !== "settings";
  document.dispatchEvent(new CustomEvent("inspector-tab-changed", { detail: { tab: valid } }));
}

export const prefs = {
  get autoAudition() { return localStorage.getItem("pes.autoAudition") !== "off"; },
  set autoAudition(value) { localStorage.setItem("pes.autoAudition", value ? "on" : "off"); },
  get planDurMin() { return Number(localStorage.getItem("pes.planDurMin")) || 3; },
  set planDurMin(value) { localStorage.setItem("pes.planDurMin", String(value)); },
  get planDurMax() { return Number(localStorage.getItem("pes.planDurMax")) || 5; },
  set planDurMax(value) { localStorage.setItem("pes.planDurMax", String(value)); },
  get rightPaneWidth() { return Number(localStorage.getItem("pes.rightPaneWidth")) || 432; },
  set rightPaneWidth(value) { localStorage.setItem("pes.rightPaneWidth", String(value)); },
};
