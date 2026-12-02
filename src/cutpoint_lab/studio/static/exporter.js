/* 广电声学母带导出（语速 / 死气压实 / -16 LUFS 响度 / 自动 QA 回检）+ 品牌选择 + 一键移交 video-polish 包装。 */
"use strict";

import { el, state, api, postJson, tryApi, setStatus, fmtClock, escapeHtml, withCut, toast, activateInspectorTab } from "./shared.js";
import { icon } from "./icons.js";
import { planBody } from "./plan.js";
import { renderChecklist } from "./budget.js";
import { setPlaybackSpeed } from "./player.js";
import { rebuildSeams, focusSeam, getSeams } from "./trim.js";

const FALLBACK_BRANDS = [
  {
    id: "superbrain-org",
    name: "超脑机构（默认）",
    palette: { accent: "#E5A84B", bg: "#0E0D0C" },
    interview_default_tier: "light-director",
  },
];

let denoiseSelection = null;

function exportDenoiseMode() {
  if (denoiseSelection && denoiseSelection.projectId === state.projectId && denoiseSelection.cutId === state.cutName) {
    return denoiseSelection.mode;
  }
  return "off";
}

const polishForm = {
  aspect: "9:16",
  brand_id: "superbrain-org",
  framing: "auto",
  with_broll: false,
  open_board: true,
  export_nle: false,
};

const gate2Ui = {
  tweaksOpen: false,
  subPolishOpen: false,
  savingStyle: false,
  previewLoading: false,
  confirmingBgm: false,
  previewStartSec: 0,
  conflictState: null, // 遇 409 Conflict 时暂存 { message, latest_state }
};

const FALLBACK_STYLE_PACKS = [
  {
    pack_id: "signature-interview-v1",
    name: "访谈旗舰 · 朝白章节 × 中欧导播 × 毛玻璃盖章",
    display_name: "访谈旗舰 · 朝白章节 × 中欧导播 × 毛玻璃盖章",
    description: "主推旗舰访谈模板：冷开场金句前置 + 正片朝白金色章节进度条 + 毛玻璃开场卡/盖章冲击动效与分幕宏推配乐",
    source: "builtin",
    preview_meta: {
      badge: "主推旗舰",
      tagline: "朝白金色章节条 + 刘擎×Joan 导播与人物抬头 + 模板1&3大字字幕 + 毛玻璃开场卡与盖章冲击",
      accent_hex: "#24CDFB",
      chapter_hex: "#F5C451",
      summary_chips: ["朝白金色章节条", "毛玻璃开场卡 & 人物抬头", "大字描边字幕 · 禁弹跳", "分幕宏推 & 盖章拟音"],
    },
    defaults: {
      visual: { scrim_enabled: false, progress_bar_enabled: true, subtitle_backdrop: "none", title_appear_section: "body" },
      overlay: {
        auto_overlay_enabled: true,
        auto_overlay_rules: {
          opening_frosted_title: { enabled: true },
          lower_third: { enabled: true },
          body_keypoint_slam: { enabled: true },
        },
      },
      typography: { keyword_highlight_color: "#F5C451", secondary_accent_color: "#24CDFB" },
      camera: { jump_cut_zoom: false, zoom_scale: 1.0 },
    },
  },
  {
    pack_id: "dense-knowledge-v2",
    name: "高密知识口播风",
    display_name: "高密知识口播风",
    description: "顶黑压暗 + 章节进度条，适合高密度干货口播",
    source: "builtin",
    preview_meta: {
      badge: "高密知识",
      tagline: "章节进度条 + 1.12x 跳切微推 + 单曲侧链压低与全片轻音效",
      accent_hex: "#F5C451",
      chapter_hex: "#F5C451",
      summary_chips: ["章节进度条", "1.12x 跳切微推", "单曲侧链压低", "全片轻音效"],
    },
    defaults: {
      visual: { scrim_enabled: true, progress_bar_enabled: true, subtitle_backdrop: "none", title_appear_section: "opening" },
      camera: { jump_cut_zoom: true, zoom_scale: 1.12 },
    },
  },
  {
    pack_id: "ceibs-cinema-restraint",
    name: "电影感克制访谈风",
    display_name: "电影感克制访谈风",
    description: "无顶黑与进度条，分段宏推乐与干声窗，正文硬切",
    source: "builtin",
    preview_meta: {
      badge: "克制访谈",
      tagline: "无顶黑无进度条 + 锁画幅零推近 + 分幕宏推乐与干声窗",
      accent_hex: "#24CDFB",
      chapter_hex: "#F9F9F8",
      summary_chips: ["零顶黑压暗", "锁画幅零推近", "分幕宏推 & 干声窗", "正片零弹窗音效"],
    },
    defaults: {
      visual: { scrim_enabled: false, progress_bar_enabled: false, subtitle_backdrop: "none", title_appear_section: "body" },
      camera: { jump_cut_zoom: false, zoom_scale: 1.0 },
    },
  },
  {
    pack_id: "supplier-talking-head-v1",
    name: "校准版单人口播风",
    display_name: "校准版单人口播风",
    description: "柔光字幕底板 + 1.08× 克制微推 + 分段静态铺底",
    source: "builtin",
    preview_meta: {
      badge: "单人口播",
      tagline: "柔光字幕底板 + 1.08x 克制微推 + 分段静态铺底",
      accent_hex: "#38BDF8",
      chapter_hex: "#F5C451",
      summary_chips: ["柔光字幕底板", "1.08x 克制微推", "分段静态铺底", "干声呼吸窗"],
    },
    defaults: {
      visual: { scrim_enabled: false, progress_bar_enabled: false, subtitle_backdrop: "soft_plate", title_appear_section: "opening" },
      camera: { jump_cut_zoom: true, zoom_scale: 1.08 },
    },
  },
];

const SUB_POLISH_REASON_LABELS = {
  stutter_fixed: "去口吃/叹词",
  backchannel_hidden: "隐去闪屏捧哏",
  merged_broken: "跨条劈句合并",
  split_long: "长句词级重切",
  correction_applied: "术语/同音纠偏",
  polished: "格式精校",
};

function sanitizeHexColor(raw, fallback) {
  const text = typeof raw === "string" ? raw.trim() : "";
  return /^#[0-9a-fA-F]{3,8}$/.test(text) ? text : fallback;
}

function renderStylePackThumb(pack) {
  const defaults = pack?.defaults && typeof pack.defaults === "object" ? pack.defaults : {};
  const visual = defaults.visual && typeof defaults.visual === "object" ? defaults.visual : {};
  const overlay = defaults.overlay && typeof defaults.overlay === "object" ? defaults.overlay : {};
  const rules = overlay.auto_overlay_rules && typeof overlay.auto_overlay_rules === "object" ? overlay.auto_overlay_rules : {};
  const typography = defaults.typography && typeof defaults.typography === "object" ? defaults.typography : {};
  const camera = defaults.camera && typeof defaults.camera === "object" ? defaults.camera : {};
  const meta = pack?.preview_meta && typeof pack.preview_meta === "object" ? pack.preview_meta : {};

  const accentHex = sanitizeHexColor(
    meta.accent_hex || typography.secondary_accent_color || typography.keyword_highlight_color,
    "#E5A84B",
  );
  const chapterHex = sanitizeHexColor(
    meta.chapter_hex || typography.keyword_highlight_color,
    "#F5C451",
  );

  const hasProgress = Boolean(visual.progress_bar_enabled);
  const hasScrim = Boolean(visual.scrim_enabled);
  const hasFrosted = Boolean(overlay.auto_overlay_enabled || rules.opening_frosted_title?.enabled);
  const hasLowerThird = Boolean(rules.lower_third?.enabled);
  const hasSlam = Boolean(rules.body_keypoint_slam?.enabled);
  const hasSoftPlate = visual.subtitle_backdrop === "soft_plate";
  const hasZoom = Boolean(camera.jump_cut_zoom && Number(camera.zoom_scale || 1) > 1.01);
  const zoomLabel = hasZoom ? `${Number(camera.zoom_scale).toFixed(2)}x` : "";
  const isFlagship = pack?.pack_id === "signature-interview-v1" || String(meta.badge || "").includes("主推");

  const cornerBadge = meta.badge
    ? `<span class="spt-corner-badge ${isFlagship ? "is-flagship" : ""}">${escapeHtml(meta.badge)}</span>`
    : "";

  const progressHtml = hasProgress ? `
    <div class="spt-chapter-bar" aria-hidden="true">
      <span class="spt-ch-seg is-done"></span>
      <span class="spt-ch-seg is-active"></span>
      <span class="spt-ch-seg"></span>
    </div>` : "";

  const middleStageHtml = hasFrosted ? `
    <div class="spt-frosted-card" aria-hidden="true">
      <span class="spt-frosted-bar"></span>
      <div class="spt-frosted-lines">
        <span class="spt-frosted-title">开场毛玻璃主卡</span>
        <span class="spt-frosted-sub">深度访谈 · 主题聚焦</span>
      </div>
    </div>` : `
    <div class="spt-minimal-head" aria-hidden="true">
      ${visual.title_appear_section !== "never" ? '<span class="spt-title-line"></span>' : ""}
      ${hasZoom ? `<span class="spt-zoom-pill tc">${escapeHtml(zoomLabel)}</span>` : '<span class="spt-lock-pill">锁画幅</span>'}
    </div>`;

  const lowerThirdHtml = hasLowerThird ? `
    <div class="spt-lower-third" aria-hidden="true">
      <span class="spt-lt-accent"></span>
      <span class="spt-lt-name">嘉宾抬头 · Nameplate</span>
    </div>` : "";

  const slamHtml = hasSlam ? `<span class="spt-slam-badge" aria-hidden="true">盖章重点</span>` : "";

  return `
    <div class="style-pack-thumb ${hasScrim ? "has-scrim" : ""} ${hasFrosted ? "has-frosted" : ""}" style="--thumb-accent:${accentHex};--thumb-chapter:${chapterHex}">
      ${hasScrim ? '<div class="spt-scrim" aria-hidden="true"></div>' : ""}
      ${progressHtml}
      <div class="spt-top-row">
        ${cornerBadge}
        ${slamHtml}
      </div>
      <div class="spt-stage">
        ${middleStageHtml}
        ${lowerThirdHtml}
      </div>
      <div class="spt-subtitle-strip ${hasSoftPlate ? "is-soft-plate" : ""}" aria-hidden="true">
        <span>核心观点</span><span class="spt-sub-kw">高光词</span><span>清晰可读</span>
      </div>
    </div>`;
}

function renderSubtitlePolishDiffSection(diffData) {
  const exists = Boolean(diffData?.exists);
  const stats = diffData?.stats && typeof diffData.stats === "object" ? diffData.stats : {};
  const diffs = Array.isArray(diffData?.diffs) ? diffData.diffs : [];
  const totalIn = Number(stats.total_in || 0);
  const totalOut = Number(stats.total_out || 0);
  const stutterFixed = Number(stats.stutter_fixed || 0);
  const backchannelHidden = Number(stats.backchannel_hidden || 0);
  const mergedBroken = Number(stats.merged_broken || 0);
  const splits = Number(stats.splits || 0);
  const corrections = Number(stats.corrections || 0);

  let summaryBadge = "待生成";
  if (exists) {
    summaryBadge = diffs.length ? `${diffs.length} 处修订` : "无改动";
  }

  let bodyHtml = "";
  if (!exists) {
    bodyHtml = `<div class="ai-hint">运行 video-polish 初始化或导出文案编订后，此处将展示展示字幕层的去口吃与删闪屏逐句对比。</div>`;
  } else {
    const statChips = [
      `字幕 ${totalIn} → ${totalOut} 条`,
      `去口吃 ${stutterFixed}`,
      `隐闪屏 ${backchannelHidden}`,
      mergedBroken ? `合碎句 ${mergedBroken}` : "",
      splits ? `拆长句 ${splits}` : "",
      corrections ? `纠偏 ${corrections}` : "",
    ].filter(Boolean).map((txt) => `<span class="subpolish-stat-chip tc">${escapeHtml(txt)}</span>`).join("");

    if (!diffs.length) {
      bodyHtml = `
        <div class="subpolish-stats">${statChips}</div>
        <div class="ai-hint">全部 ${totalIn} 句展示字幕已检查，与原口播字幕一致。</div>`;
    } else {
      const visibleDiffs = diffs.slice(0, 40);
      const rowsHtml = visibleDiffs.map((entry) => {
        const startMs = Number(entry?.start_ms || 0);
        const endMs = Number(entry?.end_ms || 0);
        const timeRange = `${fmtClock(startMs)}–${fmtClock(endMs)}`;
        const rawReasons = Array.isArray(entry?.reasons) && entry.reasons.length
          ? entry.reasons
          : (entry?.action ? [entry.action] : []);
        const labels = [...new Set(rawReasons.map((r) => SUB_POLISH_REASON_LABELS[String(r)] || String(r)).filter(Boolean))];
        const badgeText = labels.join(" + ") || "精校";
        const beforeText = String(entry?.before || "");
        const afterText = String(entry?.after || "");
        const isHidden = Boolean(entry?.hidden) || rawReasons.includes("backchannel_hidden") || (!afterText && Boolean(beforeText));
        return `
          <div class="subpolish-diff-row">
            <div class="subpolish-diff-meta">
              <span class="tc">${escapeHtml(timeRange)}</span>
              <span class="subpolish-reason-tag ${isHidden ? "is-hidden" : ""}">${escapeHtml(badgeText)}</span>
            </div>
            <div class="subpolish-line subpolish-before">
              <span class="subpolish-dir">原</span>
              <span class="subpolish-del">${escapeHtml(beforeText)}</span>
            </div>
            <div class="subpolish-line subpolish-after ${isHidden ? "is-hidden-note" : ""}">
              <span class="subpolish-dir">显</span>
              <span class="${isHidden ? "" : "subpolish-ins"}">${isHidden ? "[已隐去闪屏捧哏，原声保留]" : escapeHtml(afterText)}</span>
            </div>
          </div>`;
      }).join("");
      const moreNote = diffs.length > visibleDiffs.length
        ? `<div class="ai-hint">仅展示前 ${visibleDiffs.length} 条，完整 ${diffs.length} 条请查看「画面文字编订.md」。</div>`
        : "";
      bodyHtml = `
        <div class="subpolish-stats">${statChips}</div>
        <div class="subpolish-diff-list">${rowsHtml}</div>
        ${moreNote}`;
    }
  }

  return `
    <details class="gate2-tweaks-details gate2-subpolish-details" id="gate2SubPolishDetails" ${gate2Ui.subPolishOpen ? "open" : ""}>
      <summary>
        <span>字幕精校对比（去口吃 / 删闪屏）</span>
        <span class="subpolish-summary-badge tc">${escapeHtml(summaryBadge)}</span>
      </summary>
      <div class="gate2-subpolish-body">
        <div class="gate2-bgm-tip">仅作用于展示字幕（subtitle_polished.srt），绝不改动原片音频与 handoff.json 原话。</div>
        ${bodyHtml}
      </div>
    </details>`;
}

const FALLBACK_TWEAK_GROUPS = [
  {
    group: "camera",
    label: "镜头",
    field: "motion",
    options: [
      { value: "static", label: "固定稳定" },
      { value: "subtle", label: "克制微推 (1.08×)" },
      { value: "dynamic", label: "动感跳切 (1.12×)" },
    ],
  },
  {
    group: "text",
    label: "文字",
    field: "density",
    options: [
      { value: "minimal", label: "极简干净" },
      { value: "clean", label: "正文轻标" },
      { value: "structured", label: "结构强化" },
    ],
  },
  {
    group: "audio",
    label: "声音",
    field: "style",
    options: [
      { value: "dry", label: "纯人声干声" },
      { value: "restraint", label: "电影克制" },
      { value: "punchy", label: "饱满节奏" },
    ],
  },
  {
    group: "broll",
    label: "空镜",
    field: "density",
    options: [
      { value: "none", label: "不插空镜" },
      { value: "sparse", label: "稀疏点缀" },
      { value: "balanced", label: "均衡铺放" },
      { value: "dense", label: "高密视觉" },
    ],
  },
  {
    group: "pacing",
    label: "节奏",
    field: "pause_retention",
    options: [
      { value: "tight", label: "紧凑利落" },
      { value: "balanced", label: "自然平衡" },
      { value: "reflective", label: "留白呼吸" },
    ],
  },
];

let activeExportSession = null; // { projectId, cutId, jobId }
let activePolishSession = null; // { projectId, cutId }

function cutScopedUrl(path, cutId) {
  const sep = path.includes("?") ? "&" : "?";
  return `${path}${sep}cut=${encodeURIComponent(cutId || state.cutName || "default")}`;
}

function getExportJobForCut(project, cutId = state.cutName) {
  if (!project || typeof project !== "object") return null;
  if (project.exports_by_cut && typeof project.exports_by_cut === "object" && project.exports_by_cut[cutId]) {
    return project.exports_by_cut[cutId];
  }
  const job = project.export;
  if (!job || typeof job !== "object") return null;
  if (job.cut && job.cut !== cutId) return null;
  return job;
}

function extractQaMetrics(qa) {
  if (!qa || typeof qa !== "object") {
    return { lufs: null, truePeak: null, decodeStatus: "pending" };
  }
  const tech = qa.technical && typeof qa.technical === "object" ? qa.technical : {};
  const loud = tech.loudness && typeof tech.loudness === "object" ? tech.loudness : {};
  const lufs = qa.measured_lufs ?? tech.measured_lufs ?? loud.integrated_lufs ?? null;
  const truePeak = qa.measured_true_peak_dbtp ?? tech.measured_true_peak_dbtp ?? loud.true_peak_dbtp ?? null;
  const decodeOk = qa.decode_ok !== undefined ? qa.decode_ok : qa.decode?.decode_ok;
  let decodeStatus = "unchecked";
  if (decodeOk === true) decodeStatus = "ok";
  else if (decodeOk === false) decodeStatus = "error";
  return { lufs, truePeak, decodeStatus };
}

export function stopExportAndPolishPolling() {
  if (state.exportTimer) {
    clearTimeout(state.exportTimer);
    state.exportTimer = null;
  }
  if (state.polishTimer) {
    clearTimeout(state.polishTimer);
    state.polishTimer = null;
  }
  activeExportSession = null;
  activePolishSession = null;
  if (el.exportBtn) el.exportBtn.disabled = false;
  if (el.exportResult) {
    const boundCut = el.exportResult.dataset.cutId || "";
    const boundProject = el.exportResult.dataset.projectId || "";
    if (!boundCut || boundCut !== state.cutName || boundProject !== state.projectId) {
      el.exportResult.hidden = true;
      el.exportResult.innerHTML = "";
    }
  }
}

export async function loadExportAndPolishContext() {
  const targetProject = state.projectId;
  const targetCut = state.cutName;
  const [brandsRes, qaRes, polishRes, stylePacksRes, styleStateRes, subPolishRes] = await Promise.all([
    tryApi("/api/brands"),
    targetProject ? tryApi(cutScopedUrl(`/api/projects/${encodeURIComponent(targetProject)}/qa`, targetCut)) : null,
    targetProject ? tryApi(cutScopedUrl(`/api/projects/${encodeURIComponent(targetProject)}/polish/status`, targetCut)) : null,
    tryApi("/api/style-packs"),
    targetProject ? tryApi(cutScopedUrl(`/api/projects/${encodeURIComponent(targetProject)}/polish/style-state`, targetCut)) : null,
    targetProject ? tryApi(cutScopedUrl(`/api/subtitle-polish-diff?project=${encodeURIComponent(targetProject)}`, targetCut)) : null,
  ]);
  if (state.projectId !== targetProject || state.cutName !== targetCut) return;
  if (brandsRes?.brands?.length) {
    state.brands = brandsRes.brands;
    if (!state.brands.some((b) => b.id === polishForm.brand_id)) {
      polishForm.brand_id = state.brands[0].id;
      state.exportOpts.brand_id = state.brands[0].id;
    }
  } else if (!state.brands.length) {
    state.brands = FALLBACK_BRANDS;
  }
  state.qaSummary = qaRes || null;
  state.polishStatus = polishRes || null;
  if (stylePacksRes?.style_packs?.length) {
    state.stylePacksCatalog = stylePacksRes;
  }
  state.polishStyleState = styleStateRes || null;
  state.subtitlePolishDiff = subPolishRes || null;
  if (
    state.bgmPreview
    && (state.bgmPreview._projectId !== targetProject || state.bgmPreview._cutId !== targetCut)
  ) {
    state.bgmPreview = null;
  }
  gate2Ui.conflictState = null;
  updateQaStatusLight();
  renderExportPanel();
}

export function updateQaStatusLight() {
  const btn = el.qaStatusBtn;
  if (!btn) return;
  const currentJob = getExportJobForCut(state.project, state.cutName);
  const qa = state.qaSummary || currentJob?.qa || null;
  btn.classList.remove("is-ok", "is-warn", "is-danger");
  if (!qa || qa.status === "pending") {
    btn.innerHTML = `<span class="status-dot dot-idle"></span><span class="telemetry-label">待导出</span>`;
    return;
  }
  const suspects = (qa.seam_suspect_cuts || []).length;
  const { lufs: lufsVal } = extractQaMetrics(qa);
  const lufs = lufsVal != null ? `${Number(lufsVal).toFixed(1)} LUFS` : "";
  if (qa.status === "fail" || suspects > 0) {
    btn.classList.add("is-danger");
    btn.innerHTML = `<span class="status-dot dot-danger"></span><span class="telemetry-label">QA 告警 · ${suspects ? `${suspects} 处疑吃字` : "请复核"}</span>`;
  } else if (qa.status === "warn") {
    btn.classList.add("is-warn");
    btn.innerHTML = `<span class="status-dot dot-warn"></span><span class="telemetry-label">QA 注意 ${escapeHtml(lufs)}</span>`;
  } else {
    btn.classList.add("is-ok");
    btn.innerHTML = `<span class="status-dot dot-ok"></span><span class="telemetry-label">QA 通过 ${escapeHtml(lufs)}</span>`;
  }
}

export function renderExportPanel() {
  const host = el.exportPanelBody;
  if (!host) return;
  const speed = state.pacingSpeed || 1.0;
  const gap = state.gapCompact;
  const opts = state.exportOpts;
  const denoiseMode = exportDenoiseMode();
  const currentJob = getExportJobForCut(state.project, state.cutName);
  const qa = state.qaSummary || currentJob?.qa || null;
  const brands = state.brands.length ? state.brands : FALLBACK_BRANDS;
  const selectedBrand = brands.find((b) => b.id === polishForm.brand_id) || brands[0];
  const multiSpeakerPortrait = state.speakers.length >= 2 && polishForm.aspect === "9:16";
  const exportRunning = Boolean(
    (activeExportSession && activeExportSession.projectId === state.projectId && activeExportSession.cutId === state.cutName)
    || currentJob?.status === "running"
  );

  const brandOptions = brands.map((b) =>
    `<option value="${escapeHtml(b.id)}" ${b.id === polishForm.brand_id ? "selected" : ""}>${escapeHtml(b.name || b.id)}</option>`
  ).join("");
  const palette = selectedBrand?.palette || {};
  const swatches = [palette.accent, palette.bg, palette.ink].filter(Boolean)
    .map((c) => `<span class="brand-swatch" style="background:${escapeHtml(c)}"></span>`).join("");

  const suspects = qa?.seam_suspect_cuts || [];
  const qaMetrics = extractQaMetrics(qa);
  const decodeLabel = qaMetrics.decodeStatus === "ok"
    ? `通过（坏帧 ${qa?.corrupt_frames ?? 0}）`
    : qaMetrics.decodeStatus === "error"
      ? `异常（坏帧 ${qa?.corrupt_frames ?? 0}）`
      : "未检";
  const qaCardHtml = qa ? `
    <div class="qa-metric-grid">
      <div class="qa-metric">
        <div class="qa-metric-label">集成响度</div>
        <div class="qa-metric-val tc">${qaMetrics.lufs != null ? `${Number(qaMetrics.lufs).toFixed(1)} LUFS` : "—"}</div>
      </div>
      <div class="qa-metric">
        <div class="qa-metric-label">真峰值</div>
        <div class="qa-metric-val tc">${qaMetrics.truePeak != null ? `${Number(qaMetrics.truePeak).toFixed(1)} dBTP` : "—"}</div>
      </div>
      <div class="qa-metric">
        <div class="qa-metric-label">解码完整性</div>
        <div class="qa-metric-val">${decodeLabel}</div>
      </div>
      <div class="qa-metric">
        <div class="qa-metric-label">接缝吃字抽检</div>
        <div class="qa-metric-val tc">${qa.seam_asr_checked ?? 0} 处 · 疑点 ${suspects.length}</div>
      </div>
    </div>
    ${suspects.map((s, idx) => `
      <div class="qa-suspect-item">
        <div><b>接缝 #${(s.cut_index ?? idx) + 1}</b> · 预期「${escapeHtml(s.expected || "?")}」→ 实听「${escapeHtml(s.heard || "")}」</div>
        <div class="prompt-actions">
          <button class="btn btn-sm" type="button" data-qa-jump="${s.cut_index ?? idx}">定位至微调台</button>
        </div>
      </div>`).join("")}` : '<div class="ai-hint">导出完成后自动回检解码完整性、-16 LUFS 响度与接缝吃字风险。</div>';

  const polishState = state.polishStatus;
  let polishStatusHtml = "";
  if (polishState && (polishState.status || polishState.message || polishState.error)) {
    const boardLink = polishState.review_board_url
      ? `<a href="${escapeHtml(polishState.review_board_url)}" target="_blank" rel="noopener">打开 Gate 3 离线验收看板</a>`
      : "";
    const msgLine = polishState.message
      ? `<br>说明：${escapeHtml(polishState.message)}`
      : "";
    const errLine = polishState.error
      ? `<div class="ai-warning" style="margin-top:6px">错误：${escapeHtml(polishState.error)}</div>`
      : "";
    polishStatusHtml = `
      <div class="settings-note" style="margin-top:8px">
        状态：<b>${escapeHtml(polishState.status || "unknown")}</b>${polishState.stage ? ` · 阶段 ${escapeHtml(polishState.stage)}` : ""}
        ${msgLine}
        ${polishState.copy_sheet_path ? `<br>文案编订：${escapeHtml(polishState.copy_sheet_path)}` : ""}
        ${boardLink ? `<br>${boardLink}` : ""}
        ${errLine}
      </div>`;
  }

  const qaMode = opts.qa_mode === "fast" ? "fast" : "full";

  // Gate 2：风格包、5 组人话微调与 BGM 5 秒混听状态
  const catalog = state.stylePacksCatalog || {};
  const stylePacks = catalog.style_packs?.length ? catalog.style_packs : FALLBACK_STYLE_PACKS;
  const sceneFormats = catalog.scene_formats || [];
  const tweakGroups = catalog.tweak_groups?.length ? catalog.tweak_groups : FALLBACK_TWEAK_GROUPS;
  const styleState = state.polishStyleState || {
    scene: "solo-talking-head",
    pack_id: stylePacks[0]?.pack_id || "dense-knowledge-v2",
    tweaks: {},
    bgm_config: {
      bgm_mode: "single",
      gain_mode: "static",
      bgm_volume_db: -18,
      bgm_path: "",
      no_bgm: false,
    },
    copy_confirmed: Boolean(polishState?.copy_confirmed),
    bgm_confirmed: Boolean(polishState?.bgm_confirmed),
    state_sha256: null,
  };
  const bgmCfg = styleState.bgm_config || {};
  const noBgm = Boolean(bgmCfg.no_bgm);
  const bgmGainMode = bgmCfg.gain_mode || "static";
  const bgmVolumeDb = Number.isFinite(Number(bgmCfg.bgm_volume_db)) ? Number(bgmCfg.bgm_volume_db) : -18;
  const bgmPathVal = bgmCfg.bgm_path || "";
  const copyLocked = Boolean(styleState.copy_confirmed);
  const bgmLocked = Boolean(styleState.bgm_confirmed);

  const sceneOptionsHtml = sceneFormats.length
    ? sceneFormats.map((s) =>
      `<option value="${escapeHtml(s.scene_id)}" ${s.scene_id === styleState.scene ? "selected" : ""}>${escapeHtml(s.display_name)}</option>`
    ).join("")
    : `<option value="solo-talking-head" selected>单人口播</option>`;

  const stylePackCardsHtml = stylePacks.map((pack) => {
    const selected = pack.pack_id === styleState.pack_id;
    const tag = pack.source === "user" ? "热插拔" : (selected ? "当前" : "内置");
    const meta = pack?.preview_meta && typeof pack.preview_meta === "object" ? pack.preview_meta : {};
    const titleText = pack.display_name || pack.name || pack.pack_id;
    const taglineText = meta.tagline || pack.description || "";
    const chips = Array.isArray(meta.summary_chips) ? meta.summary_chips.slice(0, 5) : [];
    const chipsHtml = chips.length
      ? `<div class="style-pack-chips">${chips.map((c) => `<span class="style-pack-chip">${escapeHtml(c)}</span>`).join("")}</div>`
      : "";
    return `
      <button type="button" class="style-pack-card ${selected ? "is-selected" : ""}" data-style-pack="${escapeHtml(pack.pack_id)}">
        ${renderStylePackThumb(pack)}
        <div class="style-pack-body">
          <div class="style-pack-card-top">
            <span class="style-pack-name">${escapeHtml(titleText)}</span>
            <span class="style-pack-tag">${escapeHtml(tag)}</span>
          </div>
          <div class="style-pack-desc">${escapeHtml(taglineText)}</div>
          ${chipsHtml}
        </div>
      </button>`;
  }).join("");

  const subPolishDiffHtml = renderSubtitlePolishDiffSection(state.subtitlePolishDiff);

  const tweaksRowsHtml = tweakGroups.map((grp) => {
    const curVal = styleState.tweaks?.[grp.group]?.[grp.field] || "";
    const optsHtml = [
      `<option value="" ${!curVal ? "selected" : ""}>跟随风格包默认</option>`,
      ...(grp.options || []).map((o) =>
        `<option value="${escapeHtml(o.value)}" ${curVal === o.value ? "selected" : ""}>${escapeHtml(o.label)}</option>`
      ),
    ].join("");
    return `
      <div class="form-row">
        <span>${escapeHtml(grp.label)}</span>
        <select class="field-select gate2-tweak-sel" data-tweak-group="${escapeHtml(grp.group)}" data-tweak-field="${escapeHtml(grp.field)}" style="width:62%;margin-top:0">
          ${optsHtml}
        </select>
      </div>`;
  }).join("");

  const conflictHtml = gate2Ui.conflictState ? `
    <div class="gate2-conflict-banner" id="gate2ConflictBanner">
      <span>${escapeHtml(gate2Ui.conflictState.message || "配置已在其他地方更新，请刷新后重试。")}</span>
      <button type="button" class="btn btn-sm" id="gate2ConflictRefreshBtn">刷新最新状态</button>
    </div>` : "";

  const previewInfo = state.bgmPreview;
  const previewPlayerHtml = previewInfo?.audio_url ? `
    <audio class="gate2-bgm-audio" id="gate2BgmAudio" controls preload="auto" src="${escapeHtml(previewInfo.audio_url)}"></audio>
    <div class="settings-note" style="margin-top:4px">
      试听区间 ${((previewInfo.start_ms || 0) / 1000).toFixed(1)}s 起 · ${((previewInfo.duration_ms || 5000) / 1000).toFixed(1)}s
      ${previewInfo.measured_lufs != null ? ` · 响度 ${Number(previewInfo.measured_lufs).toFixed(1)} LUFS` : ""}
      ${previewInfo.measured_tp_dbtp != null ? ` · 真峰值 ${Number(previewInfo.measured_tp_dbtp).toFixed(1)} dBTP` : ""}
    </div>` : "";

  host.innerHTML = `
    <div class="ai-card">
      <h4>
        <span>${icon("download", 14)} 广电声学母带导出</span>
        <span class="badge badge-accent tc">${escapeHtml(state.cutName)}</span>
      </h4>
      <div class="form-row">
        <span>成片语速</span>
        <input type="range" id="expSpeedSlider" min="1" max="1.5" step="0.05" value="${speed}">
        <span class="tc" id="expSpeedVal" style="width:42px;text-align:right">${speed.toFixed(2)}×</span>
      </div>
      <label class="trim-auto" style="margin:6px 0">
        <input type="checkbox" id="expGapEnable" ${gap.enabled ? "checked" : ""}>
        <span>开启死气压实（自动压缩过长静音停顿）</span>
      </label>
      <div class="form-row">
        <span>句间上限</span>
        <input type="range" id="expInterGap" min="100" max="800" step="20" value="${gap.max_inter_gap_ms}">
        <span class="tc" id="expInterGapVal" style="width:52px;text-align:right">${gap.max_inter_gap_ms}ms</span>
      </div>
      <div class="form-row">
        <span>句内上限</span>
        <input type="range" id="expIntraGap" min="100" max="500" step="20" value="${gap.max_intra_gap_ms}">
        <span class="tc" id="expIntraGapVal" style="width:52px;text-align:right">${gap.max_intra_gap_ms}ms</span>
      </div>
      <label class="trim-auto" style="margin-top:6px">
        <input type="checkbox" id="expBroadcastMaster" ${opts.pcm_crossfade ? "checked" : ""}>
        <span>48kHz PCM 拼轨 + 6ms 切点微淡 + -16 LUFS / -3 dBTP</span>
      </label>
      <div class="form-row" style="margin-top:4px">
        <label for="expDenoiseMode">AI 人声降噪</label>
        <select id="expDenoiseMode" class="field-select" style="width:58%;margin-top:0">
          <option value="off" ${denoiseMode === "off" ? "selected" : ""}>关闭（默认）</option>
          <option value="auto" ${denoiseMode === "auto" ? "selected" : ""}>自动检测嘈杂环境</option>
          <option value="deepfilter" ${denoiseMode === "deepfilter" ? "selected" : ""}>DeepFilterNet3 强降噪</option>
          <option value="ffmpeg" ${denoiseMode === "ffmpeg" ? "selected" : ""}>轻量 FFmpeg</option>
        </select>
      </div>
      <label class="trim-auto" style="margin-top:5px">
        <input type="checkbox" id="expRunQa" ${opts.run_qa ? "checked" : ""}>
        <span>导出后自动运行解码与接缝防吃字回检</span>
      </label>
      ${opts.run_qa ? `
      <div class="form-row" style="margin-top:4px">
        <span>回检深度</span>
        <select id="expQaModeSel" class="field-select" style="width:58%;margin-top:0">
          <option value="full" ${qaMode === "full" ? "selected" : ""}>完整深检（含接缝 ±1.5s 防吃字）</option>
          <option value="fast" ${qaMode === "fast" ? "selected" : ""}>快速回检（仅解码与响度）</option>
        </select>
      </div>` : ""}
      <div id="exportDrawerChecklist" style="margin-top:8px"></div>
      <div class="prompt-actions" style="margin-top:10px">
        <button class="btn btn-primary" type="button" id="expStartBtn" style="width:100%" ${exportRunning ? "disabled" : ""}>
          ${icon("download", 14)}<span>${exportRunning ? "后台导出中…" : `开始导出「${escapeHtml(state.cutName)}」`}</span>
        </button>
      </div>
    </div>

    <div class="ai-card">
      <h4>
        <span>${icon("check-circle", 14)} 声学与接缝回检（QA）</span>
      </h4>
      ${qaCardHtml}
      <div class="prompt-actions">
        <button class="btn btn-sm" type="button" id="qaRunFastBtn">快速回检</button>
        <button class="btn btn-sm" type="button" id="qaRunFullBtn">接缝 ±1.5s 吃字深检</button>
      </div>
    </div>

    <div class="ai-card">
      <h4>
        <span>${icon("send-polish", 14)} 一键送入 video-polish 包装</span>
      </h4>
      <div class="meta">直接承接导出产物与 handoff.json，完成花字动效、双人导播切镜、B-roll 空镜、封面与 Gate 3 离线验收看板。</div>
      <div class="form-row">
        <span>目标画幅</span>
        <div class="seg-control" id="polishAspectSeg" style="width:62%;margin:0">
          <button type="button" data-aspect="9:16" class="${polishForm.aspect === "9:16" ? "active" : ""}">9:16 竖屏</button>
          <button type="button" data-aspect="16:9" class="${polishForm.aspect === "16:9" ? "active" : ""}">16:9 横屏</button>
        </div>
      </div>
      <div class="form-row">
        <span>品牌配置${swatches ? `<span class="brand-swatches">${swatches}</span>` : ""}</span>
        <select id="polishBrandSel" class="field-select" style="width:58%;margin-top:0">${brandOptions}</select>
      </div>
      <div class="form-row">
        <span>构图导播</span>
        <select id="polishFramingSel" class="field-select" style="width:58%;margin-top:0">
          <option value="auto" ${polishForm.framing === "auto" ? "selected" : ""}>自动推荐${multiSpeakerPortrait ? "（双人 Light 导播）" : ""}</option>
          <option value="center" ${polishForm.framing === "center" ? "selected" : ""}>Center 居中裁切（保 PPT）</option>
          <option value="light-director" ${polishForm.framing === "light-director" ? "selected" : ""}>Light 导播（双人极速特写）</option>
          <option value="heavy-director" ${polishForm.framing === "heavy-director" ? "selected" : ""}>Heavy 导播（唇音精准切镜）</option>
        </select>
      </div>
      <label class="trim-auto" style="margin-top:6px"><input type="checkbox" id="polishWithBroll" ${polishForm.with_broll ? "checked" : ""}><span>同时进入 video-broll 空镜规划</span></label>
      <label class="trim-auto" style="margin-top:4px"><input type="checkbox" id="polishOpenBoard" ${polishForm.open_board ? "checked" : ""}><span>渲染完成后打开 Gate 3 验收看板</span></label>
      <label class="trim-auto" style="margin-top:4px"><input type="checkbox" id="polishExportNle" ${polishForm.export_nle ? "checked" : ""}><span>同步导出剪映 / FCPXML 工程</span></label>

      ${conflictHtml}

      <!-- Gate 2 · 块 1：可视化模板墙风格包选择器 -->
      <div class="gate2-section" id="gate2StylePackSection">
        <div class="gate2-section-head">
          <span>Gate 2 · 视觉模板墙</span>
          <span class="tc">${gate2Ui.savingStyle ? "保存中…" : escapeHtml(styleState.pack_id || "")}</span>
        </div>
        <div class="form-row">
          <span>场景形态</span>
          <select id="gate2SceneSel" class="field-select" style="width:58%;margin-top:0">${sceneOptionsHtml}</select>
        </div>
        <div class="style-pack-grid" id="gate2StylePackGrid">
          ${stylePackCardsHtml}
        </div>
      </div>

      <!-- Gate 2 · 块 1b：可折叠展示字幕精校对比（去口吃/删闪屏） -->
      ${subPolishDiffHtml}

      <!-- Gate 2 · 块 2：可折叠专业微调（仅 5 组人话开关，默认收起） -->
      <details class="gate2-tweaks-details" id="gate2TweaksDetails" ${gate2Ui.tweaksOpen ? "open" : ""}>
        <summary>专业微调（5 组开关）</summary>
        <div class="gate2-tweaks-list">
          ${tweaksRowsHtml}
        </div>
      </details>

      <!-- Gate 2 · 块 3：同页独立 BGM 选曲与带人声 5 秒混听确认区 -->
      <div class="gate2-section" id="gate2BgmSection">
        <div class="gate2-section-head">
          <span>BGM 选曲与带人声 5 秒混听</span>
        </div>
        <div class="gate2-lock-badges">
          <span class="gate2-badge ${copyLocked ? "is-locked" : "is-pending"}" id="gate2CopyBadge">
            文案：${copyLocked ? "已锁定" : "待确认"}
          </span>
          <span class="gate2-badge ${bgmLocked ? "is-locked" : "is-pending"}" id="gate2BgmBadge">
            音乐：${bgmLocked ? (noBgm ? "已锁定（无音乐）" : "已锁定") : "待锁定"}
          </span>
        </div>
        <div class="gate2-bgm-tip">换歌不影响已锁文案，改歌免重编视频。</div>
        <label class="trim-auto" style="margin:4px 0 6px">
          <input type="checkbox" id="gate2NoBgmChk" ${noBgm ? "checked" : ""}>
          <span>本片不用背景音乐</span>
        </label>
        <div id="gate2BgmControls" ${noBgm ? 'style="opacity:0.55"' : ""}>
          <input type="text" id="gate2BgmPathInput" class="settings-input" style="margin-top:0" placeholder="输入本地 BGM 音频路径（.mp3 / .wav / .m4a）" value="${escapeHtml(bgmPathVal)}" ${noBgm ? "disabled" : ""}>
          <div class="form-row" style="margin-top:6px">
            <span>混音模式</span>
            <select id="gate2GainModeSel" class="field-select" style="width:60%;margin-top:0" ${noBgm ? "disabled" : ""}>
              <option value="static" ${bgmGainMode === "static" ? "selected" : ""}>static · 静态铺底</option>
              <option value="sidechain" ${bgmGainMode === "sidechain" ? "selected" : ""}>sidechain · 侧链压低</option>
              <option value="macro_swell" ${bgmGainMode === "macro_swell" ? "selected" : ""}>macro_swell · 宏观涌动</option>
            </select>
          </div>
          <div class="form-row" style="margin-top:4px">
            <span>BGM 音量</span>
            <input type="range" id="gate2BgmVolSlider" min="-36" max="-6" step="1" value="${bgmVolumeDb}" ${noBgm ? "disabled" : ""}>
            <span class="tc" id="gate2BgmVolVal" style="width:48px;text-align:right">${bgmVolumeDb.toFixed(0)} dB</span>
          </div>
          <div class="form-row" style="margin-top:4px">
            <span>试听起点</span>
            <input type="number" id="gate2PreviewStartSec" class="settings-input" style="width:60%;margin-top:0" min="0" step="1" value="${gate2Ui.previewStartSec}">
          </div>
        </div>
        <div class="prompt-actions" style="margin-top:8px">
          <button class="btn btn-sm" type="button" id="gate2BgmPreviewBtn" ${gate2Ui.previewLoading ? "disabled" : ""}>
            ${gate2Ui.previewLoading ? "生成 5 秒混音中…" : "试听 5 秒人声混音"}
          </button>
          <button class="btn btn-sm btn-primary" type="button" id="gate2BgmConfirmBtn" ${gate2Ui.confirmingBgm ? "disabled" : ""}>
            ${gate2Ui.confirmingBgm ? "锁定中…" : "锁定本片音乐"}
          </button>
        </div>
        ${previewPlayerHtml}
      </div>

      <div class="prompt-actions" style="margin-top:10px">
        <button class="btn btn-primary" type="button" id="polishStartBtn" style="width:100%">
          ${icon("send-polish", 14)}<span>启动 video-polish 包装</span>
        </button>
      </div>
      <div class="settings-note" id="polishNote"></div>
      ${polishStatusHtml}
    </div>`;

  const chk = host.querySelector("#exportDrawerChecklist");
  if (chk && state.projectId) renderChecklist(chk);

  // 绑定导出控件
  host.querySelector("#expSpeedSlider")?.addEventListener("input", (ev) => {
    const val = Number(ev.target.value);
    const label = host.querySelector("#expSpeedVal");
    if (label) label.textContent = `${val.toFixed(2)}×`;
    setPlaybackSpeed(val);
  });
  host.querySelector("#expGapEnable")?.addEventListener("change", (ev) => { gap.enabled = ev.target.checked; });
  host.querySelector("#expInterGap")?.addEventListener("input", (ev) => {
    gap.max_inter_gap_ms = Number(ev.target.value);
    const label = host.querySelector("#expInterGapVal");
    if (label) label.textContent = `${gap.max_inter_gap_ms}ms`;
  });
  host.querySelector("#expIntraGap")?.addEventListener("input", (ev) => {
    gap.max_intra_gap_ms = Number(ev.target.value);
    const label = host.querySelector("#expIntraGapVal");
    if (label) label.textContent = `${gap.max_intra_gap_ms}ms`;
  });
  host.querySelector("#expBroadcastMaster")?.addEventListener("change", (ev) => { opts.pcm_crossfade = ev.target.checked; });
  host.querySelector("#expDenoiseMode")?.addEventListener("change", (ev) => {
    denoiseSelection = { projectId: state.projectId, cutId: state.cutName, mode: ev.target.value };
  });
  host.querySelector("#expRunQa")?.addEventListener("change", (ev) => {
    opts.run_qa = ev.target.checked;
    if (opts.run_qa && !opts.qa_mode) opts.qa_mode = "full";
    renderExportPanel();
  });
  host.querySelector("#expQaModeSel")?.addEventListener("change", (ev) => {
    opts.qa_mode = ev.target.value === "fast" ? "fast" : "full";
  });
  host.querySelector("#expStartBtn")?.addEventListener("click", triggerExport);

  // QA 回检按钮与疑点跳转
  host.querySelector("#qaRunFastBtn")?.addEventListener("click", () => runQa("fast"));
  host.querySelector("#qaRunFullBtn")?.addEventListener("click", () => runQa("full"));
  host.querySelectorAll("[data-qa-jump]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const cutIndex = Number(btn.dataset.qaJump);
      const idx = getSeams().findIndex((s) => s.cutIndex === cutIndex);
      focusSeam(idx >= 0 ? idx : 0, { audition: true, prerollMs: 1500, scrollFlow: true });
    });
  });

  // Polish 交接控件
  host.querySelectorAll("#polishAspectSeg button").forEach((btn) => {
    btn.addEventListener("click", () => {
      polishForm.aspect = btn.dataset.aspect;
      renderExportPanel();
    });
  });
  host.querySelector("#polishBrandSel")?.addEventListener("change", (ev) => {
    polishForm.brand_id = ev.target.value;
    opts.brand_id = ev.target.value;
    renderExportPanel();
  });
  host.querySelector("#polishFramingSel")?.addEventListener("change", (ev) => { polishForm.framing = ev.target.value; });
  host.querySelector("#polishWithBroll")?.addEventListener("change", (ev) => { polishForm.with_broll = ev.target.checked; });
  host.querySelector("#polishOpenBoard")?.addEventListener("change", (ev) => { polishForm.open_board = ev.target.checked; });
  host.querySelector("#polishExportNle")?.addEventListener("change", (ev) => { polishForm.export_nle = ev.target.checked; });
  host.querySelector("#polishStartBtn")?.addEventListener("click", startPolishHandoff);

  // Gate 2：风格包、5 组微调、BGM 5 秒混听与独立锁定事件绑定
  host.querySelector("#gate2ConflictRefreshBtn")?.addEventListener("click", async () => {
    if (gate2Ui.conflictState?.latest_state) {
      state.polishStyleState = gate2Ui.conflictState.latest_state;
      gate2Ui.conflictState = null;
      renderExportPanel();
      toast("已同步最新风格与音乐状态", "ok");
    } else {
      await loadExportAndPolishContext();
    }
  });

  host.querySelector("#gate2SceneSel")?.addEventListener("change", (ev) => {
    savePolishStyleState({ scene: ev.target.value });
  });

  host.querySelectorAll("[data-style-pack]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const packId = btn.dataset.stylePack;
      if (packId && packId !== state.polishStyleState?.pack_id) {
        savePolishStyleState({ pack_id: packId });
      }
    });
  });

  host.querySelector("#gate2TweaksDetails")?.addEventListener("toggle", (ev) => {
    gate2Ui.tweaksOpen = Boolean(ev.target.open);
  });

  host.querySelector("#gate2SubPolishDetails")?.addEventListener("toggle", (ev) => {
    gate2Ui.subPolishOpen = Boolean(ev.target.open);
  });

  host.querySelectorAll(".gate2-tweak-sel").forEach((sel) => {
    sel.addEventListener("change", () => {
      const group = sel.dataset.tweakGroup;
      const field = sel.dataset.tweakField;
      const nextTweaks = JSON.parse(JSON.stringify(state.polishStyleState?.tweaks || {}));
      if (!sel.value) {
        if (nextTweaks[group]) {
          delete nextTweaks[group][field];
          if (!Object.keys(nextTweaks[group]).length) delete nextTweaks[group];
        }
      } else {
        nextTweaks[group] = { ...(nextTweaks[group] || {}), [field]: sel.value };
      }
      savePolishStyleState({ tweaks: nextTweaks });
    });
  });

  host.querySelector("#gate2NoBgmChk")?.addEventListener("change", (ev) => {
    const checked = Boolean(ev.target.checked);
    savePolishStyleState({
      bgm_config: {
        no_bgm: checked,
        bgm_mode: checked ? "none" : "single",
      },
    });
  });

  host.querySelector("#gate2BgmPathInput")?.addEventListener("change", (ev) => {
    savePolishStyleState({
      bgm_config: {
        bgm_path: ev.target.value.trim() || null,
        no_bgm: false,
      },
    });
  });

  host.querySelector("#gate2GainModeSel")?.addEventListener("change", (ev) => {
    savePolishStyleState({
      bgm_config: {
        gain_mode: ev.target.value,
      },
    });
  });

  host.querySelector("#gate2BgmVolSlider")?.addEventListener("input", (ev) => {
    const val = Number(ev.target.value);
    const label = host.querySelector("#gate2BgmVolVal");
    if (label) label.textContent = `${val.toFixed(0)} dB`;
  });

  host.querySelector("#gate2BgmVolSlider")?.addEventListener("change", (ev) => {
    savePolishStyleState({
      bgm_config: {
        bgm_volume_db: Number(ev.target.value),
      },
    });
  });

  host.querySelector("#gate2PreviewStartSec")?.addEventListener("change", (ev) => {
    gate2Ui.previewStartSec = Math.max(0, Number(ev.target.value) || 0);
  });

  host.querySelector("#gate2BgmPreviewBtn")?.addEventListener("click", triggerBgmPreview5s);
  host.querySelector("#gate2BgmConfirmBtn")?.addEventListener("click", confirmPolishBgm);
}

async function savePolishStyleState(patch) {
  if (!state.projectId) return;
  const targetProjectId = state.projectId;
  const targetCutId = state.cutName || "default";
  gate2Ui.savingStyle = true;
  renderExportPanel();
  try {
    const body = { ...patch };
    if (state.polishStyleState?.state_sha256) {
      body.base_sha256 = state.polishStyleState.state_sha256;
    }
    const res = await postJson(
      cutScopedUrl(`/api/projects/${encodeURIComponent(targetProjectId)}/polish/style-state`, targetCutId),
      body,
    );
    if (state.projectId !== targetProjectId || state.cutName !== targetCutId) return;
    state.polishStyleState = res;
    if (patch.bgm_config || patch.pack_id || patch.tweaks?.audio) {
      state.bgmPreview = null;
    }
    gate2Ui.conflictState = null;
    toast("风格与音乐配置已保存", "ok");
  } catch (err) {
    if (state.projectId !== targetProjectId || state.cutName !== targetCutId) return;
    if (err.status === 409 || err.status === 428) {
      gate2Ui.conflictState = {
        message: err.message || "配置存在并发修改冲突，请刷新最新状态后再试",
        latest_state: err.payload?.latest_state || null,
      };
      toast(`配置版本冲突（${err.status}），请刷新最新状态`, "warn");
    } else {
      toast(`保存失败：${err.message}`, "error");
    }
  } finally {
    gate2Ui.savingStyle = false;
    renderExportPanel();
  }
}

async function triggerBgmPreview5s() {
  if (!state.projectId) return;
  const targetProjectId = state.projectId;
  const targetCutId = state.cutName || "default";
  const pathInput = document.getElementById("gate2BgmPathInput");
  const gainSel = document.getElementById("gate2GainModeSel");
  const volSlider = document.getElementById("gate2BgmVolSlider");
  const startInput = document.getElementById("gate2PreviewStartSec");
  const noBgmChk = document.getElementById("gate2NoBgmChk");
  const startSec = Math.max(0, Number(startInput?.value ?? gate2Ui.previewStartSec) || 0);
  gate2Ui.previewStartSec = startSec;

  gate2Ui.previewLoading = true;
  renderExportPanel();
  let renderedAfterPlay = false;
  try {
    const res = await postJson(
      cutScopedUrl(`/api/projects/${encodeURIComponent(targetProjectId)}/polish/bgm-preview-5s`, targetCutId),
      {
        bgm_path: noBgmChk?.checked ? null : (pathInput?.value?.trim() || state.polishStyleState?.bgm_config?.bgm_path || null),
        no_bgm: Boolean(noBgmChk?.checked),
        start_ms: Math.round(startSec * 1000),
        duration_ms: 5000,
        gain_mode: gainSel?.value || state.polishStyleState?.bgm_config?.gain_mode || "static",
        bgm_volume_db: Number(volSlider?.value ?? state.polishStyleState?.bgm_config?.bgm_volume_db ?? -18),
      },
    );
    if (state.projectId !== targetProjectId || state.cutName !== targetCutId) return;
    state.bgmPreview = { ...res, _projectId: targetProjectId, _cutId: targetCutId };
    gate2Ui.previewLoading = false;
    renderExportPanel();
    renderedAfterPlay = true;
    const audioEl = document.getElementById("gate2BgmAudio");
    if (audioEl && typeof audioEl.play === "function") {
      audioEl.play().catch(() => {});
    }
    toast("5 秒带人声混听已就绪", "ok");
  } catch (err) {
    if (state.projectId !== targetProjectId || state.cutName !== targetCutId) return;
    toast(`5 秒试听失败：${err.message}`, "error");
  } finally {
    gate2Ui.previewLoading = false;
    if (!renderedAfterPlay) {
      renderExportPanel();
    }
  }
}

async function confirmPolishBgm() {
  if (!state.projectId) return;
  const targetProjectId = state.projectId;
  const targetCutId = state.cutName || "default";
  const pathInput = document.getElementById("gate2BgmPathInput");
  const gainSel = document.getElementById("gate2GainModeSel");
  const volSlider = document.getElementById("gate2BgmVolSlider");
  const noBgmChk = document.getElementById("gate2NoBgmChk");
  const noBgm = Boolean(noBgmChk?.checked);

  gate2Ui.confirmingBgm = true;
  renderExportPanel();
  try {
    const body = {
      no_bgm: noBgm,
      bgm_mode: noBgm ? "none" : (state.polishStyleState?.bgm_config?.bgm_mode === "segmented" ? "segmented" : "single"),
      gain_mode: gainSel?.value || state.polishStyleState?.bgm_config?.gain_mode || "static",
      bgm_volume_db: Number(volSlider?.value ?? state.polishStyleState?.bgm_config?.bgm_volume_db ?? -18),
      bgm_path: noBgm ? null : (pathInput?.value?.trim() || state.polishStyleState?.bgm_config?.bgm_path || null),
    };
    if (state.polishStyleState?.state_sha256) {
      body.base_sha256 = state.polishStyleState.state_sha256;
    }
    const res = await postJson(
      cutScopedUrl(`/api/projects/${encodeURIComponent(targetProjectId)}/polish/bgm-confirm`, targetCutId),
      body,
    );
    if (state.projectId !== targetProjectId || state.cutName !== targetCutId) return;
    state.polishStyleState = res;
    gate2Ui.conflictState = null;
    if (state.polishStatus) {
      state.polishStatus.bgm_confirmed = Boolean(res.bgm_confirmed);
      state.polishStatus.bgm_confirm_sha256 = res.bgm_confirm_sha256 || null;
    }
    toast(noBgm ? "已锁定本片不用背景音乐（已锁文案未受影响）" : "已锁定本片背景音乐（已锁文案未受影响）", "ok");
  } catch (err) {
    if (state.projectId !== targetProjectId || state.cutName !== targetCutId) return;
    if (err.status === 409 || err.status === 428) {
      gate2Ui.conflictState = {
        message: err.message || "音乐配置存在并发修改冲突，请刷新最新状态后再锁定",
        latest_state: err.payload?.latest_state || null,
      };
      toast(`配置版本冲突（${err.status}），请刷新最新状态`, "warn");
    } else {
      toast(`锁定音乐失败：${err.message}`, "error");
    }
  } finally {
    gate2Ui.confirmingBgm = false;
    renderExportPanel();
  }
}

async function triggerExport() {
  if (!state.projectId) return;
  const targetProjectId = state.projectId;
  const targetCutId = state.cutName || "default";
  stopExportAndPolishPolling();
  if (el.exportBtn) el.exportBtn.disabled = true;
  if (el.exportResult) {
    el.exportResult.hidden = true;
    el.exportResult.innerHTML = "";
  }
  const qaMode = state.exportOpts.run_qa
    ? (state.exportOpts.qa_mode === "fast" ? "fast" : "full")
    : "none";
  const body = {
    ...planBody(),
    speed: state.pacingSpeed || 1.0,
    max_inter_gap_ms: state.gapCompact.enabled ? state.gapCompact.max_inter_gap_ms : null,
    max_intra_gap_ms: state.gapCompact.enabled ? state.gapCompact.max_intra_gap_ms : null,
    normalize_lufs: state.exportOpts.pcm_crossfade ? state.exportOpts.normalize_lufs : null,
    denoise: exportDenoiseMode(),
    run_qa: Boolean(state.exportOpts.run_qa),
    qa_mode: qaMode,
    brand_id: state.exportOpts.brand_id,
  };
  try {
    const res = await postJson(cutScopedUrl(`/api/projects/${encodeURIComponent(targetProjectId)}/export`, targetCutId), body);
    if (state.projectId !== targetProjectId || state.cutName !== targetCutId) return;
    const jobId = res?.job_id || res?.export?.job_id || null;
    activeExportSession = { projectId: targetProjectId, cutId: targetCutId, jobId };
    setStatus(`方案「${targetCutId}」导出已开始（后台运行）…`);
    toast("导出任务已提交至后台", "info");
    renderExportPanel();
    pollExport(targetProjectId, targetCutId, jobId);
  } catch (error) {
    if (state.projectId === targetProjectId && state.cutName === targetCutId) {
      setStatus(error.message, "error");
      if (el.exportBtn) el.exportBtn.disabled = false;
      renderExportPanel();
    }
  }
}

async function pollExport(targetProjectId, targetCutId, targetJobId = null) {
  if (
    !activeExportSession
    || activeExportSession.projectId !== targetProjectId
    || activeExportSession.cutId !== targetCutId
    || (targetJobId && activeExportSession.jobId && activeExportSession.jobId !== targetJobId)
    || state.projectId !== targetProjectId
    || state.cutName !== targetCutId
  ) {
    return;
  }
  try {
    const project = await api(`/api/projects/${encodeURIComponent(targetProjectId)}`);
    if (
      !activeExportSession
      || activeExportSession.projectId !== targetProjectId
      || activeExportSession.cutId !== targetCutId
      || state.projectId !== targetProjectId
      || state.cutName !== targetCutId
    ) {
      return;
    }
    state.project = project;
    const job = getExportJobForCut(project, targetCutId) || {};
    if (targetJobId && job.job_id && job.job_id !== targetJobId) {
      // 忽略其他 jobId 的状态回包，防止跨 Cut 串单
      return;
    }
    if (job.status === "running") {
      state.exportTimer = setTimeout(() => pollExport(targetProjectId, targetCutId, targetJobId), 2500);
      return;
    }
    activeExportSession = null;
    if (el.exportBtn) el.exportBtn.disabled = false;
    if (job.status === "done") {
      setStatus("导出完成。");
      toast("成片与字幕导出完成", "ok");
      const denoise = job.denoise;
      const denoiseStatus = denoise?.status === "ok" ? `已降噪 · ${denoise.mode}` :
        denoise?.skipped_reason === "clean_audio" ? "检测通过，保留原音轨" :
        denoise?.error ? "降噪失败，已保留原音轨" : "";
      if (job.qa) state.qaSummary = job.qa;
      updateQaStatusLight();
      if (el.exportResult) {
        el.exportResult.hidden = false;
        el.exportResult.dataset.projectId = targetProjectId;
        el.exportResult.dataset.cutId = targetCutId;
        el.exportResult.innerHTML = `
          <div>${icon("check-circle", 13)} 成片时长 <b class="tc">${fmtClock(job.duration_ms || 0)}</b> · ${job.range_count || 0} 个片段</div>
          ${denoiseStatus ? `<div class="meta" style="margin-top:3px">${escapeHtml(denoiseStatus)}</div>` : ""}
          <div style="margin-top:4px">
            <a href="${cutScopedUrl(`/media/${encodeURIComponent(targetProjectId)}/exports/${encodeURIComponent(job.video_name)}`, targetCutId)}">下载视频 MP4</a> ·
            <a href="${cutScopedUrl(`/media/${encodeURIComponent(targetProjectId)}/exports/${encodeURIComponent(job.srt_name)}`, targetCutId)}">下载字幕 SRT</a>
          </div>
          <div class="meta tc" style="margin-top:3px">${escapeHtml(job.video || "")}</div>`;
      }
      await loadExportAndPolishContext();
      rebuildSeams();
    } else if (job.status === "error") {
      setStatus(`导出失败：${job.error}`, "error");
      renderExportPanel();
    } else {
      renderExportPanel();
    }
  } catch (error) {
    if (state.projectId !== targetProjectId || state.cutName !== targetCutId) return;
    activeExportSession = null;
    if (el.exportBtn) el.exportBtn.disabled = false;
    setStatus(error.message, "error");
  }
}

async function runQa(mode) {
  if (!state.projectId) return;
  const targetProjectId = state.projectId;
  const targetCutId = state.cutName || "default";
  toast(mode === "full" ? "正在执行接缝 ±1.5s 防吃字回检…" : "正在执行快速解码与响度回检…", "info");
  try {
    const res = await postJson(cutScopedUrl(`/api/projects/${encodeURIComponent(targetProjectId)}/qa/run`, targetCutId), {
      mode,
      seam_window_ms: 1500,
    });
    if (state.projectId !== targetProjectId || state.cutName !== targetCutId) return;
    state.qaSummary = res;
    updateQaStatusLight();
    rebuildSeams();
    renderExportPanel();
    toast("回检完成", res.status === "pass" ? "ok" : "warn");
  } catch (err) {
    if (state.projectId !== targetProjectId || state.cutName !== targetCutId) return;
    toast(/404|not found/i.test(err.message) ? "当前后端尚未启用 QA 回检端点" : `回检失败：${err.message}`, "warn");
  }
}

async function startPolishHandoff() {
  if (!state.projectId) return;
  const targetProjectId = state.projectId;
  const targetCutId = state.cutName || "default";
  const note = document.getElementById("polishNote");
  if (note) note.textContent = "正在移交 video-polish 包装管线…";
  try {
    const res = await postJson(cutScopedUrl(`/api/projects/${encodeURIComponent(targetProjectId)}/polish/handoff`, targetCutId), {
      aspect: polishForm.aspect,
      brand_id: polishForm.brand_id,
      framing: polishForm.framing,
      with_broll: polishForm.with_broll,
      export_nle: polishForm.export_nle ? ["jianying", "fcpxml"] : [],
      stop_at: polishForm.open_board ? "render_board" : "copy_gate",
    });
    if (state.projectId !== targetProjectId || state.cutName !== targetCutId) return;
    state.polishStatus = res;
    if (res.status !== "running") {
      const diffRes = await tryApi(cutScopedUrl(`/api/subtitle-polish-diff?project=${encodeURIComponent(targetProjectId)}`, targetCutId));
      if (state.projectId === targetProjectId && state.cutName === targetCutId && diffRes) {
        state.subtitlePolishDiff = diffRes;
      }
    }
    renderExportPanel();
    toast("已移交 video-polish 包装管线", "ok");
    if (res.status === "running") {
      activePolishSession = { projectId: targetProjectId, cutId: targetCutId };
      pollPolishStatus(targetProjectId, targetCutId);
    }
  } catch (err) {
    if (state.projectId !== targetProjectId || state.cutName !== targetCutId) return;
    if (note) note.textContent = /404|not found/i.test(err.message)
      ? "当前后端尚未启用 video-polish 接口，可使用 CLI `pe polish` 执行包装。"
      : `移交失败：${err.message}`;
  }
}

function pollPolishStatus(targetProjectId, targetCutId) {
  if (state.polishTimer) clearTimeout(state.polishTimer);
  state.polishTimer = setTimeout(async () => {
    if (
      !activePolishSession
      || activePolishSession.projectId !== targetProjectId
      || activePolishSession.cutId !== targetCutId
      || state.projectId !== targetProjectId
      || state.cutName !== targetCutId
    ) {
      return;
    }
    const res = await tryApi(cutScopedUrl(`/api/projects/${encodeURIComponent(targetProjectId)}/polish/status`, targetCutId));
    if (
      !res
      || state.projectId !== targetProjectId
      || state.cutName !== targetCutId
    ) {
      return;
    }
    state.polishStatus = res;
    if (res.status !== "running") {
      const diffRes = await tryApi(cutScopedUrl(`/api/subtitle-polish-diff?project=${encodeURIComponent(targetProjectId)}`, targetCutId));
      if (state.projectId === targetProjectId && state.cutName === targetCutId && diffRes) {
        state.subtitlePolishDiff = diffRes;
      }
    }
    renderExportPanel();
    if (res.status === "running") pollPolishStatus(targetProjectId, targetCutId);
    else activePolishSession = null;
  }, 3000);
}

// 顶栏导出按钮与 QA 状态灯交互
el.exportBtn?.addEventListener("click", () => {
  activateInspectorTab("export");
  loadExportAndPolishContext();
});

el.qaStatusBtn?.addEventListener("click", () => {
  const suspects = state.qaSummary?.seam_suspect_cuts || [];
  activateInspectorTab("export");
  if (suspects.length) {
    const first = suspects[0];
    const idx = getSeams().findIndex((s) => s.cutIndex === first.cut_index);
    focusSeam(idx >= 0 ? idx : 0, { audition: true, prerollMs: 1500, scrollFlow: true });
  } else {
    loadExportAndPolishContext();
  }
});

document.addEventListener("pacing-speed-changed", () => {
  if (state.activeInspectorTab === "export") renderExportPanel();
});
