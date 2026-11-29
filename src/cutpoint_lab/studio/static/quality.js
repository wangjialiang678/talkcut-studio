/* 字幕校对面板（右栏「反审/校对」Tab 下半区，零 Emoji 线性图标版）。 */
"use strict";

import { $, el, state, api, postJson, escapeHtml, setStatus, markActive, withCut, activateInspectorTab, toast } from "./shared.js";
import { icon } from "./icons.js";
import { scheduleAutosave } from "./plan.js";
import { showEditor } from "./editor.js";
import { captureSnapshot, pushHistory } from "./history.js";

const KIND_LABELS = {
  low_confidence: "低置信片段",
  ai_suspect: "AI 存疑",
  term_candidate: "疑似专名",
  ref_mismatch: "与参考字幕不一致",
};

let aiPollTimer = null;

el.qualityBtn?.addEventListener("click", () => {
  activateInspectorTab("review");
  renderQualityPanel();
  if (state.projectId && !state.quality.autoReviewed && !state.quality.aiRunning) {
    state.quality.autoReviewed = true;
    runAnalyze(true);
  }
});
el.qualityCloseBtn?.addEventListener("click", () => { el.qualityPanel.hidden = true; });

export async function loadQualityReport() {
  if (!state.projectId) return;
  try {
    state.quality.report = await api(withCut(`/api/projects/${encodeURIComponent(state.projectId)}/quality/report`));
  } catch {
    state.quality.report = null;
  }
  const open = (state.quality.report?.issues || [])
    .filter((issue) => issue.status === "open" && !isNoiseIssue(issue)).length;
  if (el.qualityCount) {
    el.qualityCount.textContent = open ? String(open) : "";
    el.qualityCount.hidden = !open;
  }
  if (!el.qualityPanel?.hidden) renderQualityPanel();
}

export function isNoiseIssue(issue) {
  return issue.kind === "low_confidence"
    && !issue.suggestion
    && /^[\x00-\x7F\s]+$/.test(issue.span?.text || "");
}

export function openIssuesBySegment() {
  const map = {};
  for (const issue of state.quality.report?.issues || []) {
    if (issue.status !== "open" || isNoiseIssue(issue)) continue;
    (map[issue.segment_id] = map[issue.segment_id] || []).push(issue);
  }
  return map;
}

async function setIssueStatus(issue, status) {
  try {
    await postJson(withCut(`/api/projects/${encodeURIComponent(state.projectId)}/quality/issues/${encodeURIComponent(issue.id)}`), { status });
    issue.status = status;
  } catch (error) {
    setStatus(`更新校对项失败：${error.message}`, "warn");
  }
}

export async function acceptIssue(issue) {
  const row = state.rows.find((item) => item.id === issue.segment_id);
  if (!row || !issue.suggestion) return;
  if (!row.text.includes(issue.span.text)) {
    toast(`该句文字已改动，找不到「${issue.span.text}」`, "warn");
    await setIssueStatus(issue, "ignored");
    renderQualityPanel();
    return;
  }
  const before = captureSnapshot([row.id]);
  row.text = row.text.replace(issue.span.text, issue.suggestion);
  pushHistory(`字幕校对「${issue.span.text}」→「${issue.suggestion}」`, before, captureSnapshot([row.id]));
  scheduleAutosave();
  document.dispatchEvent(new CustomEvent("row-struck-changed", { detail: { id: row.id } }));
  await setIssueStatus(issue, "resolved");
  toast(`已采纳：「${issue.span.text}」→「${issue.suggestion}」`, "ok");
  renderQualityPanel();
}

export async function ignoreIssue(issue) {
  await setIssueStatus(issue, "ignored");
  renderQualityPanel();
  document.dispatchEvent(new CustomEvent("row-struck-changed", { detail: { id: issue.segment_id } }));
}

function jumpToIssue(issue) {
  const row = state.rows.find((item) => item.id === issue.segment_id);
  if (!row) return;
  markActive(row.id, true);
  el.video.currentTime = row.start_ms / 1000;
}

async function runAnalyze(withAi) {
  const box = $("qualityResult");
  if (box) box.textContent = withAi ? "AI 复核已启动（后台运行）…" : "分析中…";
  try {
    state.quality.report = await postJson(withCut(`/api/projects/${encodeURIComponent(state.projectId)}/quality/analyze`), { ai: withAi });
    if (withAi) { state.quality.aiRunning = true; pollAiReview(); }
    renderQualityPanel();
    document.dispatchEvent(new CustomEvent("quality-report-updated"));
  } catch (error) {
    if (box) box.textContent = `分析失败：${error.message}`;
  }
}

function pollAiReview() {
  if (aiPollTimer) clearTimeout(aiPollTimer);
  aiPollTimer = setTimeout(async () => {
    try {
      const project = await api(`/api/projects/${encodeURIComponent(state.projectId)}`);
      const status = (project.quality_ai || {}).status;
      if (status === "running") { pollAiReview(); return; }
      state.quality.aiRunning = false;
      if (status === "done") {
        await showEditor();
        await loadQualityReport();
        renderQualityPanel();
        toast("AI 字幕复核完成", "ok");
      } else if (status === "error") {
        renderQualityPanel();
        setStatus(`AI 复核失败：${(project.quality_ai || {}).error || "未知错误"}`, "error");
      }
    } catch {
      pollAiReview();
    }
  }, 3000);
}

async function uploadReference(file) {
  const box = $("qualityResult");
  box.textContent = "上传参考字幕…";
  try {
    const response = await fetch(
      `/api/projects/${encodeURIComponent(state.projectId)}/reference?filename=${encodeURIComponent(file.name)}`,
      { method: "POST", body: file }
    );
    const payload = await response.json();
    if (!response.ok || payload.ok === false) throw new Error(payload.error || "上传失败");
    box.textContent = "参考字幕已登记，点击「重新分析」生成对照。";
  } catch (error) {
    box.textContent = `上传失败：${error.message}`;
  }
}

export function renderQualityPanel() {
  if (!el.qualityBody) return;
  if (!state.projectId) {
    el.qualityBody.innerHTML = '<div class="ai-hint">打开项目后可查看字幕校对报告。</div>';
    return;
  }
  const report = state.quality.report;
  const issues = (report?.issues || []).filter((issue) => issue.status === "open" && !isNoiseIssue(issue));
  const groups = {};
  for (const issue of issues) (groups[issue.kind] = groups[issue.kind] || []).push(issue);
  const meta = report?.meta || {};
  const undoAi = meta.ai_changeset_id
    ? '<button class="btn btn-sm" id="qualityUndoAiBtn" type="button">撤销 AI 自动纠正</button>' : "";
  const groupHtml = Object.entries(groups).map(([kind, list]) => `
    <div class="ai-card">
      <h4><span>${escapeHtml(KIND_LABELS[kind] || kind)}</span><span class="badge num">${list.length}</span></h4>
      ${list.map((issue) => `
        <div class="q-item" data-issue="${escapeHtml(issue.id)}">
          <a class="q-jump" data-act="jump">#${escapeHtml(String(issue.segment_id).replace("sentence_", ""))}</a>
          <span class="q-text">「${escapeHtml(issue.span?.text || "")}」${issue.suggestion ? ` → 「<b>${escapeHtml(issue.suggestion)}</b>」` : ""}</span>
          <div class="meta">${escapeHtml(issue.reason || "")}${issue.confidence != null ? `（置信 ${Number(issue.confidence).toFixed(2)}）` : ""}</div>
          <div class="q-actions">
            ${issue.suggestion ? '<button class="btn btn-sm btn-primary" type="button" data-act="accept">采纳</button>' : ""}
            <button class="btn btn-sm btn-ghost" type="button" data-act="ignore">忽略</button>
          </div>
        </div>`).join("")}
    </div>`).join("");

  el.qualityBody.innerHTML = `
    <div class="ai-card">
      <h4>
        <span>${icon("search", 14)} 字幕错字校对</span>
        <span class="badge ${issues.length ? "badge-warn" : "badge-ok"} num">${issues.length ? `待处理 ${issues.length}` : "已清空"}</span>
      </h4>
      <div class="prompt-actions">
        <button class="btn btn-sm" id="qualityAnalyzeBtn" type="button">重新分析</button>
        <button class="btn btn-sm btn-primary" id="qualityAiBtn" type="button" ${state.quality.aiRunning ? "disabled" : ""}>${state.quality.aiRunning ? "AI 复核中…" : "AI 复核"}</button>
        <button class="btn btn-sm" id="qualityRefBtn" type="button">参考字幕</button>
        <input type="file" id="qualityRefFile" accept=".srt,.vtt" hidden>
        ${undoAi}
      </div>
      <div class="settings-note" id="qualityResult">${report ? `生成于 ${escapeHtml(report.generated_at || "-")} · 待处理 ${issues.length} 项` : "点击「重新分析」执行免费扫描，或用「AI 复核」上下文纠错。"}</div>
    </div>
    ${groupHtml || (report ? '<div class="ai-hint">没有待处理的字幕错字问题。</div>' : "")}`;

  $("qualityAnalyzeBtn")?.addEventListener("click", () => runAnalyze(false));
  $("qualityAiBtn")?.addEventListener("click", () => runAnalyze(true));
  $("qualityRefBtn")?.addEventListener("click", () => $("qualityRefFile")?.click());
  $("qualityRefFile")?.addEventListener("change", (event) => {
    if (event.target.files[0]) uploadReference(event.target.files[0]);
    event.target.value = "";
  });
  $("qualityUndoAiBtn")?.addEventListener("click", async () => {
    try {
      await postJson(withCut(`/api/projects/${encodeURIComponent(state.projectId)}/quality/undo/${encodeURIComponent(meta.ai_changeset_id)}`), {});
      await showEditor();
      await loadQualityReport();
      toast("已撤销 AI 自动纠正", "info");
    } catch (error) {
      setStatus(`撤销失败：${error.message}`, "error");
    }
  });
  el.qualityBody.querySelectorAll(".q-item").forEach((node) => {
    const issue = issues.find((item) => item.id === node.dataset.issue);
    if (!issue) return;
    node.querySelector('[data-act="jump"]')?.addEventListener("click", () => jumpToIssue(issue));
    node.querySelector('[data-act="accept"]')?.addEventListener("click", () => acceptIssue(issue));
    node.querySelector('[data-act="ignore"]')?.addEventListener("click", () => ignoreIssue(issue));
  });
}
