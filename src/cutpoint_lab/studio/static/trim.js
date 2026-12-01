/* 词级删留规范化 + 右栏常驻双段拼接接缝微调器（2× DPR Canvas 波形 + ±20ms 主步进 + ±1.5s 预卷试听 + QA 吃字联动）。 */
"use strict";

import { el, state, pb, api, setStatus, escapeHtml, fmtTimecode, prefs, toast } from "./shared.js";
import { auditionParts, segmentBaseId } from "./player.js";
import { scheduleAutosave, flushPlanNow } from "./plan.js";
import { captureSnapshot, pushHistory } from "./history.js";

const NUDGE_LIMIT_MS = 1000;
const SEAM_WINDOW_MS = 1500;
const PREROLL_MS = 1200;
const MIN_AUDIO_CUT_MS = 140;

const seamUi = {
  seams: [],
  activeIndex: 0,
  edge: "out",          // "out"（前段出点）| "in"（后段入点）
  leftWave: null,       // { start_ms, end_ms, step_ms, values }
  rightWave: null,      // { start_ms, end_ms, step_ms, values }
  loadingKey: "",
  waveReqSeq: 0,
  drag: null,
  auditionTimer: null,
  playheadMs: null,
};

// ---------- 删除集合：trim + cuts 的统一视图（与后端契约 100% 一致） ----------

export function trimBounds(row) {
  const count = (row.tokens || []).length;
  const trim = row.trim || {};
  const start = Math.min(Math.max(0, trim.start_token ?? 0), Math.max(0, count - 1));
  const end = Math.min(Math.max(start, trim.end_token ?? count - 1), Math.max(0, count - 1));
  return { start, end };
}

export function struckSet(row) {
  const struck = new Set();
  const { start, end } = trimBounds(row);
  (row.tokens || []).forEach((_, index) => {
    if (index < start || index > end) struck.add(index);
  });
  for (const cut of row.cuts || []) {
    for (let i = cut.start_token; i <= cut.end_token; i += 1) struck.add(i);
  }
  return struck;
}

export function joinTokens(tokens) {
  let out = "";
  for (const token of tokens) {
    if (out && /[A-Za-z]$/.test(out) && /^[A-Za-z]/.test(token.text)) out += " ";
    out += token.text;
  }
  return out;
}

const CUT_META_KEYS = [
  "mode",
  "cutability_reason",
  "valley_contrast_db",
  "snapped_start_ms",
  "snapped_end_ms",
];

function copyCutMeta(target, source, keys = CUT_META_KEYS) {
  if (!source) return target;
  for (const key of keys) {
    if (source[key] !== undefined) target[key] = source[key];
  }
  return target;
}

function isUserLockedCut(span) {
  if (!span) return false;
  return span.mode === "force_audio_cut"
    || span.cutability_reason === "user_forced"
    || span.cutability_reason === "user_subtitle_only";
}

export function applyStruck(row, struck, { recordUndo = true, label = "词级编辑", suggestedMeta = null } = {}) {
  const count = (row.tokens || []).length;
  const keptIndexes = [];
  for (let i = 0; i < count; i += 1) if (!struck.has(i)) keptIndexes.push(i);
  if (!keptIndexes.length) {
    toast("保留句至少需要保留 1 个词；若要删整句请取消勾选。", "warn");
    return false;
  }
  const before = recordUndo ? captureSnapshot([row.id]) : null;
  const prevExact = new Map();
  const prevByToken = new Map();
  for (const oldCut of row.cuts || []) {
    const s = Number(oldCut?.start_token);
    const e = Number(oldCut?.end_token);
    if (!Number.isInteger(s) || !Number.isInteger(e) || s > e) continue;
    prevExact.set(`${s}:${e}`, oldCut);
    for (let i = s; i <= e; i += 1) {
      prevByToken.set(i, oldCut);
    }
  }
  const first = keptIndexes[0];
  const last = keptIndexes[keptIndexes.length - 1];
  if (first === 0 && last === count - 1) delete row.trim;
  else row.trim = { start_token: first, end_token: last };
  const cuts = [];
  const pushRun = (runStart, runEnd) => {
    const nextCut = { start_token: runStart, end_token: runEnd };
    const key = `${runStart}:${runEnd}`;
    if (prevExact.has(key)) {
      copyCutMeta(nextCut, prevExact.get(key));
    } else if (suggestedMeta && suggestedMeta.has(key)) {
      copyCutMeta(nextCut, suggestedMeta.get(key));
    } else {
      let lockedSource = null;
      let sharedSource = null;
      let allFromSamePrev = true;
      for (let t = runStart; t <= runEnd; t += 1) {
        const prev = prevByToken.get(t) || null;
        if (prev && !lockedSource && isUserLockedCut(prev)) lockedSource = prev;
        if (t === runStart) sharedSource = prev;
        else if (prev !== sharedSource) allFromSamePrev = false;
      }
      if (lockedSource) {
        copyCutMeta(nextCut, lockedSource, ["mode", "cutability_reason"]);
      } else if (allFromSamePrev && sharedSource) {
        copyCutMeta(nextCut, sharedSource, ["mode", "cutability_reason"]);
      }
    }
    cuts.push(nextCut);
  };
  let runStart = null;
  for (let i = first; i <= last; i += 1) {
    if (struck.has(i)) {
      if (runStart === null) runStart = i;
    } else if (runStart !== null) {
      pushRun(runStart, i - 1);
      runStart = null;
    }
  }
  if (cuts.length) row.cuts = cuts;
  else delete row.cuts;
  row.text = joinTokens(keptIndexes.map((i) => row.tokens[i]));
  if (recordUndo && before) {
    pushHistory(label, before, captureSnapshot([row.id]));
  }
  scheduleAutosave();
  document.dispatchEvent(new CustomEvent("row-struck-changed", { detail: { id: row.id } }));
  return true;
}

export function rowCutMs(row, edge) {
  const { start, end } = trimBounds(row);
  const nudge = row.nudge || {};
  if (!row.tokens || !row.tokens.length) {
    return edge === "start" ? row.start_ms + (nudge.start_ms || 0) : row.end_ms + (nudge.end_ms || 0);
  }
  if (edge === "start") return row.tokens[start].start_ms + (nudge.start_ms || 0);
  return row.tokens[end].end_ms + (nudge.end_ms || 0);
}

function suggestedSpanDurationMs(row, span) {
  if (typeof span?.duration_ms === "number" && Number.isFinite(span.duration_ms)) {
    return span.duration_ms;
  }
  if (typeof span?.start_ms === "number" && typeof span?.end_ms === "number") {
    return Math.max(0, span.end_ms - span.start_ms);
  }
  const tokens = row?.tokens || [];
  const start = Number(span?.start_token);
  const end = Number(span?.end_token);
  if (!Number.isInteger(start) || !Number.isInteger(end) || start < 0 || end < start || end >= tokens.length) {
    return null;
  }
  let minStart = null;
  let maxEnd = null;
  for (let i = start; i <= end; i += 1) {
    const t = tokens[i];
    if (typeof t?.start_ms === "number" && typeof t?.end_ms === "number" && t.end_ms >= t.start_ms) {
      if (minStart === null || t.start_ms < minStart) minStart = t.start_ms;
      if (maxEnd === null || t.end_ms > maxEnd) maxEnd = t.end_ms;
    }
  }
  if (minStart === null || maxEnd === null) return null;
  return maxEnd - minStart;
}

export function isSafeAudioCutSuggestion(row, span, minAudioCutMs = MIN_AUDIO_CUT_MS) {
  if (!span) return false;
  if (span.is_subtoken === true) return false;
  if (span.cut_mode === "text_only") return false;
  if (span.safe_audio_cut === false) return false;
  const threshold = Math.max(1, Number(span.min_audio_cut_ms ?? minAudioCutMs) || MIN_AUDIO_CUT_MS);
  const durationMs = suggestedSpanDurationMs(row, span);
  if (durationMs === null) return false;
  return durationMs >= threshold;
}

export function applySuggestedCuts(row, { minAudioCutMs = MIN_AUDIO_CUT_MS } = {}) {
  const suggestions = row.suggested_cuts || [];
  if (!suggestions.length) return 0;
  const struck = struckSet(row);
  const suggestedMeta = new Map();
  let applied = 0;
  for (const span of suggestions) {
    if (!isSafeAudioCutSuggestion(row, span, minAudioCutMs)) continue;
    let fresh = false;
    for (let i = span.start_token; i <= span.end_token; i += 1) {
      if (!struck.has(i)) { struck.add(i); fresh = true; }
    }
    if (fresh) {
      applied += 1;
      suggestedMeta.set(`${span.start_token}:${span.end_token}`, span);
    }
  }
  if (applied && !applyStruck(row, struck, { recordUndo: false, suggestedMeta })) return 0;
  return applied;
}

// ---------- 接缝表构建（优先消费后端 plan.cuts[]，否则从 pb.ranges 自动推导） ----------

function findQaSuspectForSeam(seam) {
  const suspects = state.qaSummary?.seam_suspect_cuts || [];
  if (!suspects.length) return null;
  return suspects.find((s) =>
    s.cut_index === seam.cutIndex
    || (s.prev_segment_id && s.prev_segment_id === seam.prevRowId && s.next_segment_id === seam.nextRowId)
  ) || null;
}

export function rebuildSeams() {
  const seams = [];
  const backendCuts = state.planCuts || [];
  if (backendCuts.length) {
    backendCuts.forEach((cut, idx) => {
      const prevRowId = cut.prev_segment_id ? segmentBaseId(cut.prev_segment_id) : null;
      const nextRowId = cut.next_segment_id ? segmentBaseId(cut.next_segment_id) : null;
      const seam = {
        cutIndex: cut.cut_index ?? idx,
        timelineMs: cut.timeline_ms ?? 0,
        sourceOutMs: cut.source_out_ms,
        sourceInMs: cut.source_in_ms,
        gapRemovedMs: cut.gap_removed_ms ?? Math.max(0, (cut.source_in_ms || 0) - (cut.source_out_ms || 0)),
        prevRowId,
        nextRowId,
        kind: cut.kind || "delete",
        seamFadeMs: cut.seam_fade_ms ?? 6,
      };
      seam.qaSuspect = findQaSuspectForSeam(seam);
      seams.push(seam);
    });
  } else if (pb.ranges.length > 1) {
    for (let i = 0; i + 1 < pb.ranges.length; i += 1) {
      const prev = pb.ranges[i];
      const next = pb.ranges[i + 1];
      const prevIds = prev.source_segment_ids || [];
      const nextIds = next.source_segment_ids || [];
      const prevRowId = prevIds.length ? segmentBaseId(prevIds[prevIds.length - 1]) : null;
      const nextRowId = nextIds.length ? segmentBaseId(nextIds[0]) : null;
      const seam = {
        cutIndex: i,
        timelineMs: pb.prefix[i + 1] || 0,
        sourceOutMs: prev.end_ms,
        sourceInMs: next.start_ms,
        gapRemovedMs: Math.max(0, next.start_ms - prev.end_ms),
        prevRowId,
        nextRowId,
        kind: "delete",
        seamFadeMs: 6,
        prevRange: prev,
        nextRange: next,
      };
      seam.qaSuspect = findQaSuspectForSeam(seam);
      seams.push(seam);
    }
  }
  seamUi.seams = seams;
  if (seamUi.activeIndex >= seams.length) seamUi.activeIndex = Math.max(0, seams.length - 1);
  state.activeSeamIndex = seamUi.activeIndex;
  renderSeamInspector();
  if (seams.length) loadSeamWaveforms(seams[seamUi.activeIndex]);
  return seams;
}

export function getSeams() {
  return seamUi.seams;
}

export function currentSeam() {
  return seamUi.seams[seamUi.activeIndex] || null;
}

export function focusSeam(index, { audition = false, prerollMs = SEAM_WINDOW_MS, scrollFlow = false } = {}) {
  if (!seamUi.seams.length) {
    toast("当前方案没有可微调的剪辑接缝。", "info");
    return null;
  }
  const clamped = ((index % seamUi.seams.length) + seamUi.seams.length) % seamUi.seams.length;
  seamUi.activeIndex = clamped;
  state.activeSeamIndex = clamped;
  const seam = seamUi.seams[clamped];
  renderSeamInspector();
  loadSeamWaveforms(seam);
  highlightFlowSeam(seam, scrollFlow);
  if (audition) {
    auditionSeam(seam, prerollMs);
  }
  return seam;
}

export function jumpSeam(delta) {
  if (!seamUi.seams.length) {
    toast("暂无剪辑接缝（删掉部分句子或气口后将出现接缝）。", "info");
    return;
  }
  const next = seamUi.activeIndex + delta;
  focusSeam(next, { audition: true, prerollMs: PREROLL_MS, scrollFlow: true });
}

/* 兼容旧 rows.js 的 toggleTrimPanel(row) 调用：把右侧常驻微调台聚焦到该句相关的接缝。 */
export function toggleTrimPanel(row) {
  if (!row) return;
  const idx = seamUi.seams.findIndex((s) => s.prevRowId === row.id || s.nextRowId === row.id);
  if (idx >= 0) {
    seamUi.edge = seamUi.seams[idx].prevRowId === row.id ? "out" : "in";
    focusSeam(idx, { audition: false, scrollFlow: false });
    toast(`已聚焦「#${row.index}」所在接缝（${seamUi.edge === "out" ? "前段 OUT" : "后段 IN"}）`, "info", 1800);
    return;
  }
  toast("该句前后在成片中连续，暂无切点接缝。", "info");
}

function highlightFlowSeam(seam, scrollFlow) {
  if (!el.rows || !seam) return;
  el.rows.querySelectorAll(".seam-divider.is-focused").forEach((n) => n.classList.remove("is-focused"));
  const target = el.rows.querySelector(`.seam-divider[data-seam-index="${seam.cutIndex}"]`);
  if (target) {
    target.classList.add("is-focused");
    if (scrollFlow) target.scrollIntoView({ block: "center", behavior: "smooth" });
  } else if (scrollFlow && seam.nextRowId) {
    const rowNode = el.rows.querySelector(`.subtitle-row[data-id="${CSS.escape(seam.nextRowId)}"]`);
    rowNode?.scrollIntoView({ block: "center", behavior: "smooth" });
  }
}

export async function auditionSeam(seam = currentSeam(), windowMs = SEAM_WINDOW_MS) {
  if (!seam) return;
  const parts = [];
  if (seam.sourceOutMs != null) {
    parts.push({ startMs: Math.max(0, seam.sourceOutMs - windowMs), endMs: seam.sourceOutMs });
  }
  if (seam.sourceInMs != null) {
    parts.push({ startMs: seam.sourceInMs, endMs: seam.sourceInMs + windowMs });
  }
  if (!parts.length) return;
  const sec = (windowMs / 1000).toFixed(1);
  auditionParts(
    parts,
    `接缝 #${seamUi.activeIndex + 1} 预卷试听（±${sec}s · ${fmtTimecode(seam.timelineMs)}）`,
    { kind: "seam", cutIndex: seam.cutIndex, windowMs }
  );
}

/* 对当前接缝的 OUT / IN 切点施加 ±20ms / ±100ms 微移，记录撤销栈并刷新波形。 */
export async function nudgeCurrentSeam(deltaMs, explicitEdge = null) {
  const seam = currentSeam();
  if (!seam) {
    toast("尚无选中的剪辑接缝", "info");
    return;
  }
  const edge = explicitEdge || seamUi.edge;
  const rowId = edge === "out" ? seam.prevRowId : seam.nextRowId;
  const row = state.rows.find((item) => item.id === rowId);
  if (!row) {
    toast("无法定位接缝对应句子。", "warn");
    return;
  }
  const key = edge === "out" ? "end_ms" : "start_ms";
  const before = captureSnapshot([row.id]);
  const nudge = { start_ms: 0, end_ms: 0, ...(row.nudge || {}) };
  nudge[key] = Math.max(-NUDGE_LIMIT_MS, Math.min(NUDGE_LIMIT_MS, (nudge[key] || 0) + deltaMs));
  if (!nudge.start_ms && !nudge.end_ms) delete row.nudge;
  else row.nudge = nudge;
  pushHistory(
    `接缝微调 ${edge.toUpperCase()} ${deltaMs > 0 ? "+" : ""}${deltaMs}ms`,
    before,
    captureSnapshot([row.id])
  );
  // 本地即刻移动预览坐标，随后同步真实 plan
  if (edge === "out") seam.sourceOutMs += deltaMs;
  else seam.sourceInMs += deltaMs;
  renderSeamInspector();
  drawSeamCanvas();
  try {
    await flushPlanNow();
  } catch (err) {
    setStatus(`保存微调失败：${err.message}`, "warn");
  }
  if (prefs.autoAudition) {
    if (seamUi.auditionTimer) clearTimeout(seamUi.auditionTimer);
    seamUi.auditionTimer = setTimeout(() => {
      seamUi.auditionTimer = null;
      auditionSeam(currentSeam(), SEAM_WINDOW_MS);
    }, 250);
  }
}

async function resetCurrentSeamNudge() {
  const seam = currentSeam();
  if (!seam) return;
  const ids = [seam.prevRowId, seam.nextRowId].filter(Boolean);
  const before = captureSnapshot(ids);
  let changed = false;
  const prevRow = state.rows.find((r) => r.id === seam.prevRowId);
  const nextRow = state.rows.find((r) => r.id === seam.nextRowId);
  if (prevRow?.nudge?.end_ms) {
    prevRow.nudge.end_ms = 0;
    if (!prevRow.nudge.start_ms) delete prevRow.nudge;
    changed = true;
  }
  if (nextRow?.nudge?.start_ms) {
    nextRow.nudge.start_ms = 0;
    if (!nextRow.nudge.end_ms) delete nextRow.nudge;
    changed = true;
  }
  if (!changed) { toast("当前接缝偏移已为 0ms", "info"); return; }
  pushHistory("归零接缝偏移", before, captureSnapshot(ids));
  await flushPlanNow();
  toast("已归零该接缝偏移", "ok");
}

function seamCaptionHtml(seam) {
  const prevRow = state.rows.find((r) => r.id === seam.prevRowId);
  const nextRow = state.rows.find((r) => r.id === seam.nextRowId);
  const tailText = prevRow ? String(prevRow.text || "").slice(-10) : "…";
  const headText = nextRow ? String(nextRow.text || "").slice(0, 10) : "…";
  return `<span>…${escapeHtml(tailText)}</span><span class="cut-bar-sep">｜</span><span>${escapeHtml(headText)}…</span>`;
}

function renderSeamInspector() {
  if (!el.seamInspector) return;
  const seam = currentSeam();
  if (!seam) {
    if (el.seamTitleMeta) el.seamTitleMeta.textContent = "尚无切点";
    if (el.seamWordsCaption) el.seamWordsCaption.innerHTML = '删掉冗余句或气口后，点击接缝或按 <kbd>[</kbd> / <kbd>]</kbd> 精修';
    if (el.seamNudgeReadout) el.seamNudgeReadout.textContent = "0ms";
    if (el.seamQaBanner) el.seamQaBanner.hidden = true;
    seamUi.leftWave = null;
    seamUi.rightWave = null;
    drawSeamCanvas();
    return;
  }
  if (el.seamTitleMeta) {
    el.seamTitleMeta.textContent = `${seamUi.activeIndex + 1}/${seamUi.seams.length} · ${fmtTimecode(seam.timelineMs)}`;
  }
  if (el.seamWordsCaption) {
    el.seamWordsCaption.innerHTML = seamCaptionHtml(seam);
  }
  const prevRow = state.rows.find((r) => r.id === seam.prevRowId);
  const nextRow = state.rows.find((r) => r.id === seam.nextRowId);
  const outMs = prevRow?.nudge?.end_ms || 0;
  const inMs = nextRow?.nudge?.start_ms || 0;
  if (el.seamNudgeReadout) {
    const f = (v) => (v > 0 ? `+${v}` : String(v));
    el.seamNudgeReadout.textContent = `OUT ${f(outMs)}ms · IN ${f(inMs)}ms`;
  }
  el.seamEdgeToggle?.querySelectorAll(".mode-btn").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.edge === seamUi.edge);
  });
  if (el.seamAutoAudition) {
    el.seamAutoAudition.checked = prefs.autoAudition;
  }
  if (el.seamQaBanner) {
    const q = seam.qaSuspect;
    if (q) {
      el.seamQaBanner.hidden = false;
      const sug = q.suggest_nudge;
      const sugBtn = sug
        ? `<button class="btn btn-sm btn-primary" id="seamApplyQaNudge">应用 ${escapeHtml((sug.edge || "out").toUpperCase())} ${sug.delta_ms > 0 ? "+" : ""}${sug.delta_ms}ms</button>`
        : "";
      el.seamQaBanner.innerHTML = `
        <span>回检疑吃字：预期「${escapeHtml(q.expected || "?")}」→ 实听「${escapeHtml(q.heard || "")}」</span>
        ${sugBtn}`;
      el.seamQaBanner.querySelector("#seamApplyQaNudge")?.addEventListener("click", () => {
        const targetEdge = sug.edge === "in" ? "in" : "out";
        seamUi.edge = targetEdge;
        nudgeCurrentSeam(Number(sug.delta_ms) || 40, targetEdge);
      });
    } else {
      el.seamQaBanner.hidden = true;
      el.seamQaBanner.innerHTML = "";
    }
  }
  drawSeamCanvas();
}

// ---------- Retina 2× DPR 双段拼接波形 Canvas ----------

async function loadSeamWaveforms(seam) {
  if (!seam || !state.projectId) return;
  const outMs = seam.sourceOutMs ?? 0;
  const inMs = seam.sourceInMs ?? 0;
  const key = `${state.projectId}:${Math.round(outMs)}:${Math.round(inMs)}`;
  if (seamUi.loadingKey === key) return;
  seamUi.loadingKey = key;
  const reqSeq = ++seamUi.waveReqSeq;
  const leftStart = Math.max(0, Math.round(outMs - SEAM_WINDOW_MS));
  const leftEnd = Math.round(outMs + 300);
  const rightStart = Math.max(0, Math.round(inMs - 300));
  const rightEnd = Math.round(inMs + SEAM_WINDOW_MS);
  try {
    const [leftWave, rightWave] = await Promise.all([
      api(`/api/projects/${encodeURIComponent(state.projectId)}/rms?start_ms=${leftStart}&end_ms=${leftEnd}`),
      api(`/api/projects/${encodeURIComponent(state.projectId)}/rms?start_ms=${rightStart}&end_ms=${rightEnd}`),
    ]);
    if (seamUi.waveReqSeq !== reqSeq || seamUi.loadingKey !== key) return;
    seamUi.leftWave = leftWave;
    seamUi.rightWave = rightWave;
    drawSeamCanvas();
  } catch {
    if (seamUi.waveReqSeq !== reqSeq) return;
    if (seamUi.loadingKey === key) seamUi.loadingKey = "";
    seamUi.leftWave = null;
    seamUi.rightWave = null;
    drawSeamCanvas();
  }
}

function cssVar(name, fallback) {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim() || fallback;
}

export function drawSeamCanvas() {
  const canvas = el.seamCanvas;
  if (!canvas) return;
  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  const cssW = canvas.clientWidth || canvas.parentElement?.clientWidth || 380;
  const cssH = 68;
  canvas.width = Math.round(cssW * dpr);
  canvas.height = Math.round(cssH * dpr);
  const ctx = canvas.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, cssW, cssH);

  const midX = cssW / 2;
  const midY = cssH / 2;
  const barColor = cssVar("--wave-bar", "#544e47");
  const activeBarColor = cssVar("--wave-bar-active", "#b89867");
  const keptFill = cssVar("--wave-kept-fill", "rgba(229, 168, 75, 0.13)");
  const seamColor = cssVar("--wave-seam", "#e5a84b");
  const fadeColor = cssVar("--wave-fade-ramp", "rgba(63, 182, 139, 0.45)");
  const playheadColor = cssVar("--wave-playhead", "#f2ece3");
  const inkMuted = cssVar("--ink-3", "#8c847a");

  // 中线基轴
  ctx.strokeStyle = cssVar("--border-subtle", "rgba(245, 238, 228, 0.08)");
  ctx.lineWidth = 1;
  ctx.beginPath();
  ctx.moveTo(0, midY);
  ctx.lineTo(cssW, midY);
  ctx.stroke();

  const seam = currentSeam();
  if (!seam) {
    ctx.fillStyle = inkMuted;
    ctx.font = "11px ui-monospace, Menlo, monospace";
    ctx.textAlign = "center";
    ctx.fillText("NO ACTIVE CUT SEAM", midX, midY + 4);
    return;
  }

  // 高亮正在编辑的一侧
  ctx.fillStyle = keptFill;
  if (seamUi.edge === "out") ctx.fillRect(0, 0, midX, cssH);
  else ctx.fillRect(midX, 0, midX, cssH);

  // 左半段：prev_clip 末尾 1500ms -> 切点
  drawHalfWave(ctx, seamUi.leftWave, seam.sourceOutMs - SEAM_WINDOW_MS, seam.sourceOutMs, 0, midX, cssH, seamUi.edge === "out" ? activeBarColor : barColor);
  // 右半段：切点 -> next_clip 开头 1500ms
  drawHalfWave(ctx, seamUi.rightWave, seam.sourceInMs, seam.sourceInMs + SEAM_WINDOW_MS, midX, midX, cssH, seamUi.edge === "in" ? activeBarColor : barColor);

  // 6ms 翠玉绿样本级微淡斜坡指示
  const rampW = 14;
  ctx.fillStyle = fadeColor;
  ctx.beginPath();
  ctx.moveTo(midX - rampW, 0);
  ctx.lineTo(midX, 16);
  ctx.lineTo(midX, 0);
  ctx.closePath();
  ctx.fill();
  ctx.beginPath();
  ctx.moveTo(midX, 0);
  ctx.lineTo(midX, 16);
  ctx.lineTo(midX + rampW, 0);
  ctx.closePath();
  ctx.fill();

  // 中央 2px 琥珀金 CUT 接缝线
  ctx.strokeStyle = seamColor;
  ctx.lineWidth = 2;
  ctx.beginPath();
  ctx.moveTo(midX, 0);
  ctx.lineTo(midX, cssH);
  ctx.stroke();

  // 角标标注
  ctx.fillStyle = inkMuted;
  ctx.font = "10px ui-monospace, Menlo, monospace";
  ctx.textAlign = "left";
  ctx.fillText("-1.5s  OUT", 6, 12);
  ctx.textAlign = "right";
  ctx.fillText("IN  +1.5s", cssW - 6, 12);

  // 试听实时播放头
  if (seamUi.playheadMs != null) {
    let px = null;
    if (seamUi.playheadMs >= seam.sourceOutMs - SEAM_WINDOW_MS && seamUi.playheadMs <= seam.sourceOutMs + 20) {
      px = ((seamUi.playheadMs - (seam.sourceOutMs - SEAM_WINDOW_MS)) / SEAM_WINDOW_MS) * midX;
    } else if (seamUi.playheadMs >= seam.sourceInMs - 20 && seamUi.playheadMs <= seam.sourceInMs + SEAM_WINDOW_MS) {
      px = midX + ((seamUi.playheadMs - seam.sourceInMs) / SEAM_WINDOW_MS) * midX;
    }
    if (px != null) {
      ctx.strokeStyle = playheadColor;
      ctx.lineWidth = 1.5;
      ctx.beginPath();
      ctx.moveTo(px, 0);
      ctx.lineTo(px, cssH);
      ctx.stroke();
    }
  }
}

function drawHalfWave(ctx, wave, startMs, endMs, x0, width, height, color) {
  if (!wave || !Array.isArray(wave.values) || !wave.values.length) return;
  const waveStart = Number(wave.start_ms) || 0;
  const stepMs = Number(wave.step_ms) > 0
    ? Number(wave.step_ms)
    : Math.max(1, ((Number(wave.end_ms) || waveStart) - waveStart) / wave.values.length);
  const bars = Math.max(24, Math.floor(width / 3));
  const barW = width / bars;
  const midY = height / 2;
  ctx.fillStyle = color;
  for (let i = 0; i < bars; i += 1) {
    const sampleMs = startMs + ((i + 0.5) / bars) * (endMs - startMs);
    const idx = Math.floor((sampleMs - waveStart) / stepMs);
    if (idx < 0 || idx >= wave.values.length) continue;
    const amp = Math.max(0.05, Math.min(1, Number(wave.values[idx]) || 0));
    const h = Math.max(2, amp * (height - 16));
    ctx.fillRect(x0 + i * barW, midY - h / 2, Math.max(1.5, barW - 1), h);
  }
}

// ---------- 事件绑定 ----------

el.seamPrevBtn?.addEventListener("click", () => jumpSeam(-1));
el.seamNextBtn?.addEventListener("click", () => jumpSeam(1));
el.seamListenBtn?.addEventListener("click", () => auditionSeam(currentSeam(), SEAM_WINDOW_MS));
el.seamResetBtn?.addEventListener("click", resetCurrentSeamNudge);
el.seamAutoAudition?.addEventListener("change", (event) => {
  prefs.autoAudition = event.target.checked;
  toast(prefs.autoAudition ? "已开启微调后自动试听" : "已关闭微调后自动试听", "info", 1600);
});
el.seamEdgeToggle?.addEventListener("click", (event) => {
  const btn = event.target.closest(".mode-btn");
  if (!btn) return;
  seamUi.edge = btn.dataset.edge === "in" ? "in" : "out";
  renderSeamInspector();
});
el.seamInspector?.querySelectorAll("[data-seam-nudge]").forEach((btn) => {
  btn.addEventListener("click", () => nudgeCurrentSeam(Number(btn.dataset.seamNudge)));
});

// 波形水平拖拽微调（10ms 吸附）
el.seamCanvas?.addEventListener("pointerdown", (event) => {
  const seam = currentSeam();
  if (!seam) return;
  const rect = el.seamCanvas.getBoundingClientRect();
  const x = event.clientX - rect.left;
  seamUi.edge = x < rect.width / 2 ? "out" : "in";
  renderSeamInspector();
  const startX = event.clientX;
  const msPerPx = SEAM_WINDOW_MS / Math.max(1, rect.width / 2);
  let lastApplied = 0;
  const move = (e) => {
    const rawDelta = Math.round(((e.clientX - startX) * msPerPx) / 10) * 10;
    const step = rawDelta - lastApplied;
    if (Math.abs(step) >= 10) {
      lastApplied = rawDelta;
      if (seamUi.edge === "out") seam.sourceOutMs += step;
      else seam.sourceInMs += step;
      drawSeamCanvas();
    }
  };
  const up = () => {
    window.removeEventListener("pointermove", move);
    window.removeEventListener("pointerup", up);
    if (lastApplied !== 0) {
      // 回退视觉预移，再通过统一 nudgeCurrentSeam 写入撤销栈与后端
      if (seamUi.edge === "out") seam.sourceOutMs -= lastApplied;
      else seam.sourceInMs -= lastApplied;
      nudgeCurrentSeam(lastApplied, seamUi.edge);
    }
  };
  window.addEventListener("pointermove", move);
  window.addEventListener("pointerup", up);
});

document.addEventListener("plan-synced", () => rebuildSeams());
document.addEventListener("theme-changed", () => drawSeamCanvas());
document.addEventListener("playback-tick", (event) => {
  const detail = event.detail || {};
  if (detail.audition?.meta?.kind === "seam") {
    seamUi.playheadMs = detail.nowMs;
    drawSeamCanvas();
  } else if (seamUi.playheadMs !== null) {
    seamUi.playheadMs = null;
    drawSeamCanvas();
  }
});
