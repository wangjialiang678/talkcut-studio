/* 看点与主题确认视图（零 Emoji 线性图标版）。 */
"use strict";

import { el, state, api, tryApi, postJson, putJson, escapeHtml, fmtClock, setStatus, toast } from "./shared.js";
import { icon } from "./icons.js";
import { showView } from "./projects.js";
import { showEditor } from "./editor.js";
import { openQuotesDialog } from "./quotes.js";

let aiPollTimer = null;

export async function openTopicsView() {
  if (!state.projectId) return;
  showView("topics");
  await loadContentMap();
  renderTopicsView();
}

async function loadContentMap(force = false) {
  if (!state.projectId) {
    state.contentMap = null;
    return;
  }
  const hasMapHint = Boolean(
    force
    || state.contentMap
    || state.project?.has_content_map
    || state.project?.content_map_ready
    || state.project?.content_map_ai?.status === "done"
  );
  if (!hasMapHint) {
    state.contentMap = null;
    return;
  }
  state.contentMap = await tryApi(`/api/projects/${encodeURIComponent(state.projectId)}/content-map`);
}

function topicCutName(topic) {
  return `topic-${String(topic.id).toLowerCase().replace(/[^a-z0-9-]+/g, "-").slice(0, 26)}`;
}

function topicDurationLabel(topic) {
  const bits = [];
  if (topic.duration_ms) bits.push(`原始 ${fmtClock(topic.duration_ms)}`);
  if (topic.suggested_duration_s) bits.push(`建议成片 ${topic.suggested_duration_s}s`);
  return bits.join(" ｜ ");
}

function quoteCountFor(topicId) {
  return (state.quotes?.candidates || []).filter((c) => c.topic_id === topicId && c.status !== "rejected").length;
}

export function renderTopicsView() {
  const project = state.project || {};
  const map = state.contentMap;
  const head = `
    <div class="topics-head">
      <div>
        <h2>${escapeHtml(project.name || state.projectId || "")}</h2>
        <div class="meta tc">${fmtClock(state.sourceDurationMs || project.duration_ms || 0)} · ${state.rows.length} 句已转写</div>
      </div>
      <button class="btn" id="topicsSkipBtn" type="button">返回纸面剪辑台 →</button>
    </div>`;

  if (!map) {
    el.topicsBody.innerHTML = `${head}
      <div class="ai-card">
        <h4>先梳理这段视频的核心看点</h4>
        <div class="meta">AI 通读整片字幕，将可独立成片的看点与背景过渡段拆分开，给出每个看点的句段范围与建议成片时长。</div>
        <div class="prompt-actions" style="margin-top:8px">
          <button class="btn btn-primary" id="topicsAnalyzeBtn" type="button" ${state.contentMapAiRunning ? "disabled" : ""}>
            ${icon("layers", 14)}<span>${state.contentMapAiRunning ? "AI 梳理中…" : "AI 梳理看点"}</span>
          </button>
        </div>
        <div class="settings-note" id="topicsHint">${state.contentMapAiRunning ? "梳理进行中（后台运行，完成自动刷新）…" : "短片约十几秒；长视频会分段分析并汇总。"}</div>
      </div>`;
    bindCommon();
    return;
  }

  const topics = map.topics || [];
  const confirmed = topics.filter((t) => t.status === "confirmed");
  const cards = topics.map((topic) => {
    const isConfirmed = topic.status === "confirmed";
    const qn = quoteCountFor(topic.id);
    return `
    <div class="topic-card ${isConfirmed ? "confirmed" : ""}" data-topic="${escapeHtml(topic.id)}">
      <div class="topic-main">
        <div class="topic-name">${escapeHtml(topic.name || topic.id)}</div>
        <div class="meta">${escapeHtml(topic.summary || "")}</div>
        <div class="meta tc">${(topic.segment_ids || []).length} 句 ｜ ${topicDurationLabel(topic)}${qn ? ` ｜ 金句候选 ×${qn}` : ""}</div>
      </div>
      <div class="topic-actions">
        <button class="btn btn-primary btn-sm" type="button" data-act="enter">进入剪辑 →</button>
        <button class="btn btn-sm" type="button" data-act="rename">改名</button>
        <button class="btn btn-sm" type="button" data-act="merge">并入其他看点…</button>
        <button class="btn btn-sm ${isConfirmed ? "" : "btn-ok"}" type="button" data-act="toggle-status">${isConfirmed ? "取消锁定" : "确认锁定"}</button>
      </div>
      <div class="topic-status">${isConfirmed ? `${icon("check-circle", 13)} 已锁定` : "待处理"}</div>
    </div>`;
  }).join("");

  const backgrounds = (map.backgrounds || []).map((bg) =>
    `<span class="pill">${escapeHtml(bg.text || "")}${bg.segment_ids?.length ? `（${bg.segment_ids.length} 句）` : ""}</span>`
  ).join(" ");

  el.topicsBody.innerHTML = `${head}
    <div class="topics-tip">已梳理出 ${topics.length} 个看点${map.backgrounds?.length ? "与背景过渡段" : ""}，每个看点对应一个独立剪辑方案。</div>
    ${cards || '<div class="ai-hint">尚未梳理出看点，可点击下方重新梳理。</div>'}
    ${map.backgrounds?.length ? `<div class="topic-bg"><b>背景/过渡段（不单独成片）：</b>${backgrounds}</div>` : ""}
    <div class="prompt-actions" style="margin-top:12px">
      <button class="btn btn-sm" id="topicsAnalyzeBtn" type="button" ${state.contentMapAiRunning ? "disabled" : ""}>${icon("refresh", 13)}<span>${state.contentMapAiRunning ? "AI 梳理中…" : "重新梳理看点"}</span></button>
      <button class="btn btn-primary btn-sm" id="topicsExportAllBtn" type="button" ${confirmed.length ? "" : "disabled"}>${icon("download", 13)}<span>批量导出已锁定看点（${confirmed.length}/${topics.length}）</span></button>
    </div>
    <div class="settings-note" id="topicsHint"></div>`;
  bindCommon();
  bindTopicCards();
}

function bindCommon() {
  document.getElementById("topicsSkipBtn")?.addEventListener("click", async () => {
    await showEditor();
  });
  document.getElementById("topicsAnalyzeBtn")?.addEventListener("click", runAnalyze);
}

let analyzeStartMs = 0;

async function runAnalyze() {
  try {
    await postJson(`/api/projects/${encodeURIComponent(state.projectId)}/content-map/analyze`);
    state.contentMapAiRunning = true;
    analyzeStartMs = Date.now();
    renderTopicsView();
    tickProgress();
    pollAnalyze();
  } catch (error) {
    setStatus(`看点梳理启动失败：${error.message}`, "error");
    const hint = document.getElementById("topicsHint");
    if (hint) hint.textContent = `启动失败：${error.message}`;
  }
}

function tickProgress() {
  if (!state.contentMapAiRunning) return;
  const elapsed = Math.round((Date.now() - analyzeStartMs) / 1000);
  const hint = document.getElementById("topicsHint");
  if (hint) hint.textContent = `AI 正在通读字幕并划分看点 · 已用 ${elapsed}s`;
  setTimeout(tickProgress, 1000);
}

function pollAnalyze() {
  if (aiPollTimer) clearTimeout(aiPollTimer);
  aiPollTimer = setTimeout(async () => {
    try {
      const project = await api(`/api/projects/${encodeURIComponent(state.projectId)}`);
      state.project = project;
      const status = (project.content_map_ai || {}).status;
      if (status === "running") { pollAnalyze(); return; }
      state.contentMapAiRunning = false;
      if (status === "error") {
        setStatus(`看点梳理失败：${(project.content_map_ai || {}).error || "未知错误"}`, "error");
      } else {
        await loadContentMap(true);
        toast("看点已梳理完成", "ok");
      }
      if (!el.topicsView.hidden) renderTopicsView();
    } catch {
      pollAnalyze();
    }
  }, 3000);
}

async function saveMap() {
  await putJson(`/api/projects/${encodeURIComponent(state.projectId)}/content-map`, state.contentMap);
}

function bindTopicCards() {
  el.topicsBody.querySelectorAll(".topic-card").forEach((card) => {
    const topicId = card.dataset.topic;
    const topic = (state.contentMap?.topics || []).find((t) => t.id === topicId);
    if (!topic) return;

    card.querySelector('[data-act="enter"]')?.addEventListener("click", async () => {
      const name = topicCutName(topic);
      try {
        await postJson(
          `/api/projects/${encodeURIComponent(state.projectId)}/content-map/topics/${encodeURIComponent(topicId)}/create-cut`,
          { name, label: topic.name || name }
        );
      } catch (error) {
        if (!/已存在|exists|409/.test(error.message)) {
          setStatus(`创建看点方案失败：${error.message}`, "error");
          return;
        }
      }
      state.cutName = name;
      state.order = [];
      state.viewOriginal = false;
      await showEditor();
      openQuotesDialog(topicId);
    });

    card.querySelector('[data-act="rename"]')?.addEventListener("click", async () => {
      const name = prompt("看点名称：", topic.name || "");
      if (name === null || !name.trim() || name.trim() === topic.name) return;
      topic.name = name.trim();
      try { await saveMap(); renderTopicsView(); }
      catch (error) { setStatus(`保存失败：${error.message}`, "error"); }
    });

    card.querySelector('[data-act="merge"]')?.addEventListener("click", async () => {
      const others = (state.contentMap.topics || []).filter((t) => t.id !== topicId);
      if (!others.length) { toast("没有其他看点可并入", "info"); return; }
      const choice = prompt(
        `把「${topic.name}」的句子并入哪个看点？输入编号：\n` +
        others.map((t, i) => `${i + 1}. ${t.name || t.id}`).join("\n")
      );
      const index = Number(choice) - 1;
      if (!(index >= 0 && index < others.length)) return;
      const target = others[index];
      target.segment_ids = [...new Set([...(target.segment_ids || []), ...(topic.segment_ids || [])])];
      state.contentMap.topics = state.contentMap.topics.filter((t) => t.id !== topicId);
      try {
        await saveMap();
        renderTopicsView();
        toast(`已并入「${target.name}」`, "ok");
      } catch (error) {
        setStatus(`合并失败：${error.message}`, "error");
        await loadContentMap();
        renderTopicsView();
      }
    });

    card.querySelector('[data-act="toggle-status"]')?.addEventListener("click", async () => {
      topic.status = topic.status === "confirmed" ? "pending" : "confirmed";
      try { await saveMap(); renderTopicsView(); }
      catch (error) { setStatus(`保存失败：${error.message}`, "error"); }
    });
  });

  document.getElementById("topicsExportAllBtn")?.addEventListener("click", exportAllConfirmed);
}

async function exportAllConfirmed() {
  const confirmed = (state.contentMap?.topics || []).filter((t) => t.status === "confirmed");
  if (!confirmed.length) return;
  const hint = document.getElementById("topicsHint");
  const say = (msg) => { if (hint) hint.textContent = msg; };
  for (let i = 0; i < confirmed.length; i += 1) {
    const topic = confirmed[i];
    const cut = topicCutName(topic);
    say(`导出中 ${i + 1}/${confirmed.length}：「${topic.name}」…`);
    try {
      await postJson(`/api/projects/${encodeURIComponent(state.projectId)}/export?cut=${encodeURIComponent(cut)}`, {});
      let done = false;
      while (!done) {
        await new Promise((resolve) => setTimeout(resolve, 3000));
        const project = await api(`/api/projects/${encodeURIComponent(state.projectId)}`);
        const job = project.export || {};
        if (job.status === "done") done = true;
        else if (job.status === "error") throw new Error(job.error || "导出失败");
      }
    } catch (error) {
      say(`「${topic.name}」导出失败：${error.message}（其余看点已暂停）`);
      return;
    }
  }
  say(`已完成 ${confirmed.length} 个看点方案导出。`);
  toast(`已批量导出 ${confirmed.length} 个看点方案`, "ok");
}
