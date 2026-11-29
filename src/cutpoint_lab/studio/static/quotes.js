/* 金句候选弹窗（零 Emoji 线性图标版）。 */
"use strict";

import { state, api, postJson, escapeHtml, fmtClock, setStatus, toast } from "./shared.js";
import { icon } from "./icons.js";
import { showEditor } from "./editor.js";
import { refreshBudget, fmtMinutes } from "./budget.js";
import { promoteQuote, renderRows } from "./rows.js";
import { flushPlanNow } from "./plan.js";

const TYPE_LABELS = { claim: "主张", hook: "钩子", background: "背景", question: "提问", action: "行动" };

let aiPollTimer = null;
let currentTopicId = null;

export async function loadQuotes() {
  try {
    state.quotes = await api(`/api/projects/${encodeURIComponent(state.projectId)}/quotes`);
  } catch {
    state.quotes = null;
  }
}

export function openQuotesDialog(topicId = null) {
  currentTopicId = topicId;
  document.querySelector(".quotes-dialog")?.remove();
  const dlg = document.createElement("div");
  dlg.className = "script-dialog quotes-dialog";
  dlg.innerHTML = `<div class="script-dialog-box"><div id="quotesDialogBody">加载中…</div></div>`;
  document.body.appendChild(dlg);
  renderQuotesDialog();
  Promise.all([ensureContentMap(), loadQuotes()]).then(renderQuotesDialog);
}

async function ensureContentMap() {
  if (state.contentMap) return;
  try {
    state.contentMap = await api(`/api/projects/${encodeURIComponent(state.projectId)}/content-map`);
  } catch { state.contentMap = null; }
}

function closeDialog() {
  if (aiPollTimer) { clearTimeout(aiPollTimer); aiPollTimer = null; }
  document.querySelector(".quotes-dialog")?.remove();
}

function rowFor(segmentId) {
  return state.rows.find((row) => row.id === segmentId);
}

function candidatesForCurrent() {
  const all = state.quotes?.candidates || [];
  return currentTopicId ? all.filter((c) => c.topic_id === currentTopicId) : all;
}

function topicName() {
  if (!currentTopicId) return "整片";
  const topic = (state.contentMap?.topics || []).find((t) => t.id === currentTopicId);
  return topic?.name || currentTopicId;
}

function renderQuotesDialog() {
  const body = document.getElementById("quotesDialogBody");
  if (!body) return;
  const topics = state.contentMap?.topics || [];
  const canAnalyze = topics.some((t) => t.status === "confirmed");
  const candidates = candidatesForCurrent().filter((c) => c.status !== "rejected");
  const accepted = candidatesForCurrent().filter((c) => c.status === "accepted");
  const acceptedMs = accepted.reduce((sum, c) => {
    const row = rowFor(c.segment_id);
    return sum + (row ? Math.max(0, row.end_ms - row.start_ms) : 0);
  }, 0);
  const budget = state.budget;
  const targetLabel = budget?.target_s != null
    ? `${fmtMinutes(Math.max(0, budget.target_s - (budget.tolerance_s || 0)))}–${fmtMinutes(budget.target_s + (budget.tolerance_s || 0))} 分钟`
    : null;

  const cards = candidates.map((c) => {
    const row = rowFor(c.segment_id);
    const dur = row ? `${((row.end_ms - row.start_ms) / 1000).toFixed(0)}s` : "";
    const at = row ? fmtClock(row.start_ms) : "";
    const isAccepted = c.status === "accepted";
    return `
    <div class="quote-card ${isAccepted ? "accepted" : ""}" data-qid="${escapeHtml(c.id)}">
      <div class="quote-text">
        <span class="badge badge-accent">${escapeHtml(TYPE_LABELS[c.type] || c.type || "候选")}</span>
        「${escapeHtml(row?.text || c.text || c.segment_id)}」
        <span class="meta tc">｜${at}｜${dur}</span>
      </div>
      <div class="meta">理由：${escapeHtml(c.reason || "—")}${c.context ? `｜上下文：${escapeHtml(c.context)}` : ""}</div>
      <div class="q-actions">
        ${isAccepted
          ? `<span class="badge badge-ok">${icon("check-circle", 11)}已采纳</span>`
          : `<button class="btn btn-sm btn-primary" type="button" data-act="top">${icon("arrow-up", 11)}置顶开头</button>
             <button class="btn btn-sm" type="button" data-act="keep">保留原位</button>
             <button class="btn btn-sm btn-ghost" type="button" data-act="drop">弃用</button>`}
      </div>
    </div>`;
  }).join("");

  body.innerHTML = `
    <div class="quotes-head">
      <h4>${escapeHtml(topicName())} · 金句候选</h4>
      <div class="quotes-head-actions">
        <button class="btn btn-sm" id="quotesSkipBtn" type="button">${currentTopicId ? "跳过 →" : "关闭"}</button>
        <button class="btn btn-icon btn-ghost btn-sm" id="quotesCloseBtn" type="button" aria-label="关闭">${icon("x", 13)}</button>
      </div>
    </div>
    ${state.quotesAiRunning
      ? '<div class="ai-hint">AI 正在筛选金句（后台运行，完成自动刷新）…</div>'
      : cards || (canAnalyze ? `
        <div class="ai-card">
          <div class="meta">还没有金句候选。AI 会在${currentTopicId ? "本看点" : "全片"}里挑选 3–5 个能单句立住的主张/钩子。</div>
          <div class="prompt-actions" style="margin-top:8px"><button class="btn btn-primary btn-sm" id="quotesAnalyzeBtn" type="button">${icon("star", 13)}<span>AI 找金句</span></button></div>
        </div>` : `
        <div class="ai-card">
          <div class="meta">AI 挑金句基于已确认的「看点」运行；也可在纸面流中直接悬停任意句点击星标（或按 <kbd>S</kbd>）手动锁定金句。</div>
          <div class="prompt-actions" style="margin-top:8px"><button class="btn btn-primary btn-sm" id="quotesGotoTopicsBtn" type="button">先做看点梳理 →</button></div>
        </div>`)}
    <div class="quotes-manual">纸面流任意句子按 <kbd>S</kbd> 或悬停点星标即可手动锁定金句（重跑 AI 不会改动）。</div>
    <div class="quotes-budget tc">${accepted.length ? `已采纳金句 ${accepted.length} 句 · 合计 ${fmtClock(acceptedMs)}` : "尚未采纳金句"}${targetLabel ? ` / 目标 ${targetLabel}` : ""}</div>
    <div class="prompt-actions">
      <button class="btn btn-primary btn-sm" id="quotesDoneBtn" type="button">${currentTopicId ? "完成，进入精剪 →" : "完成"}</button>
    </div>
    <div class="settings-note" id="quotesHint"></div>`;

  body.querySelector("#quotesSkipBtn")?.addEventListener("click", closeDialog);
  body.querySelector("#quotesCloseBtn")?.addEventListener("click", closeDialog);
  body.querySelector("#quotesDoneBtn")?.addEventListener("click", closeDialog);
  body.querySelector("#quotesAnalyzeBtn")?.addEventListener("click", runAnalyze);
  body.querySelector("#quotesGotoTopicsBtn")?.addEventListener("click", () => {
    closeDialog();
    import("./topics.js").then((m) => m.openTopicsView());
  });
  body.querySelectorAll(".quote-card").forEach((card) => {
    const qid = card.dataset.qid;
    card.querySelector('[data-act="top"]')?.addEventListener("click", () => acceptQuote(qid, true));
    card.querySelector('[data-act="keep"]')?.addEventListener("click", () => acceptQuote(qid, false));
    card.querySelector('[data-act="drop"]')?.addEventListener("click", () => rejectQuote(qid));
  });
}

async function runAnalyze() {
  const hint = document.getElementById("quotesHint");
  try {
    await postJson(`/api/projects/${encodeURIComponent(state.projectId)}/quotes/analyze`,
      currentTopicId ? { topic_id: currentTopicId } : {});
    state.quotesAiRunning = true;
    renderQuotesDialog();
    pollAnalyze();
  } catch (error) {
    if (hint) hint.textContent = `启动失败：${error.message}`;
  }
}

function pollAnalyze() {
  if (aiPollTimer) clearTimeout(aiPollTimer);
  aiPollTimer = setTimeout(async () => {
    try {
      const project = await api(`/api/projects/${encodeURIComponent(state.projectId)}`);
      const status = (project.quotes_ai || {}).status;
      if (status === "running") { pollAnalyze(); return; }
      state.quotesAiRunning = false;
      if (status === "error") {
        setStatus(`金句分析失败：${(project.quotes_ai || {}).error || "未知错误"}`, "error");
      } else {
        await loadQuotes();
      }
      renderQuotesDialog();
    } catch {
      pollAnalyze();
    }
  }, 3000);
}

async function acceptQuote(qid, promote) {
  try {
    await postJson(`/api/projects/${encodeURIComponent(state.projectId)}/quotes/${encodeURIComponent(qid)}/accept`,
      { cut: state.cutName, promote: false });
    await loadQuotes();
    await showEditor();
    if (promote) {
      const candidate = (state.quotes?.candidates || []).find((c) => c.id === qid);
      const row = candidate && state.rows.find((item) => item.id === candidate.segment_id);
      if (row) {
        promoteQuote(row);
        renderRows();
        await flushPlanNow();
      }
    }
    refreshBudget();
    renderQuotesDialog();
    toast(promote ? "金句已锁定并置顶至片头" : "金句已锁定在原位", "ok");
  } catch (error) {
    const hint = document.getElementById("quotesHint");
    if (hint) hint.textContent = `操作失败：${error.message}`;
  }
}

async function rejectQuote(qid) {
  try {
    await postJson(`/api/projects/${encodeURIComponent(state.projectId)}/quotes/${encodeURIComponent(qid)}/reject`, {});
    await loadQuotes();
    renderQuotesDialog();
  } catch (error) {
    const hint = document.getElementById("quotesHint");
    if (hint) hint.textContent = `操作失败：${error.message}`;
  }
}
