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

const polishForm = {
  aspect: "9:16",
  brand_id: "superbrain-org",
  framing: "auto",
  with_broll: false,
  open_board: true,
  export_nle: false,
};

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
  const [brandsRes, qaRes, polishRes] = await Promise.all([
    tryApi("/api/brands"),
    targetProject ? tryApi(cutScopedUrl(`/api/projects/${encodeURIComponent(targetProject)}/qa`, targetCut)) : null,
    targetProject ? tryApi(cutScopedUrl(`/api/projects/${encodeURIComponent(targetProject)}/polish/status`, targetCut)) : null,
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
      if (job.qa) state.qaSummary = job.qa;
      updateQaStatusLight();
      if (el.exportResult) {
        el.exportResult.hidden = false;
        el.exportResult.dataset.projectId = targetProjectId;
        el.exportResult.dataset.cutId = targetCutId;
        el.exportResult.innerHTML = `
          <div>${icon("check-circle", 13)} 成片时长 <b class="tc">${fmtClock(job.duration_ms || 0)}</b> · ${job.range_count || 0} 个片段</div>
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
