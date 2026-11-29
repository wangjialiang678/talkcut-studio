/* 左栏自适应导航（项目卡片 + 拖放区、状态筛选、说话人筛选/改名、看点大纲）+ 右栏宽拖拽分隔条。 */
"use strict";

import { el, state, escapeHtml, fmtClock, markActive, prefs, putJson, toast, tryApi, normalizeSpeakerId } from "./shared.js";
import { icon } from "./icons.js";
import { renderRows } from "./rows.js";
import { openDrawer, uploadFile } from "./projects.js";
import { openTopicsView } from "./topics.js";
import { openIssuesBySegment } from "./quality.js";

/* 从 editor payload / speakers API 或 rows 自动归纳说话人统计。 */
export function syncSpeakers(apiSpeakers = null) {
  let list = Array.isArray(apiSpeakers) && apiSpeakers.length
    ? apiSpeakers.map((spk) => ({
      ...spk,
      speaker_id: normalizeSpeakerId(spk.speaker_id ?? spk.id),
    }))
    : null;
  if (!list) {
    const counts = new Map();
    let totalMs = 0;
    for (const row of state.rows) {
      const sid = normalizeSpeakerId(row.speaker_id ?? row.speaker);
      const dur = Math.max(0, (row.end_ms || 0) - (row.start_ms || 0));
      totalMs += dur;
      const cur = counts.get(sid) || { speaker_id: sid, label: sid === "spk_0" ? "主讲人" : sid, role: "speaker", speaking_ms: 0, segment_count: 0 };
      cur.speaking_ms += dur;
      cur.segment_count += 1;
      counts.set(sid, cur);
    }
    list = [...counts.values()].map((item) => ({
      ...item,
      ratio: totalMs > 0 ? item.speaking_ms / totalMs : 0,
    }));
  }
  state.speakers = list;
  state.speakerMap = new Map();
  list.forEach((spk, idx) => {
    const normId = normalizeSpeakerId(spk.speaker_id);
    const entry = {
      ...spk,
      speaker_id: normId,
      label: spk.label || normId,
      colorIdx: idx % 6,
    };
    state.speakerMap.set(normId, entry);
    if (spk.speaker_id && spk.speaker_id !== normId) {
      state.speakerMap.set(spk.speaker_id, entry);
    }
  });
}

export async function loadSpeakers() {
  if (!state.projectId) return;
  const payload = await tryApi(`/api/projects/${encodeURIComponent(state.projectId)}/speakers`);
  syncSpeakers(payload?.speakers || null);
  renderLeftNav();
}

export function renderLeftNav() {
  renderProjectCard();
  renderStatusFilters();
  renderSpeakersList();
  renderOutlineList();
}

function renderProjectCard() {
  if (!el.navProjectCard) return;
  const project = state.project;
  if (!project) {
    el.navProjectCard.innerHTML = `<div class="nav-project-sub">未打开项目</div>`;
    return;
  }
  const dur = fmtClock(state.sourceDurationMs || project.duration_ms || 0);
  el.navProjectCard.innerHTML = `
    <div class="nav-project-name" title="${escapeHtml(project.name || project.id)}">${escapeHtml(project.name || project.id)}</div>
    <div class="nav-project-sub tc">${dur} · ${state.rows.length} 句 · 方案 ${escapeHtml(state.cutName)}</div>`;
}

function renderStatusFilters() {
  if (!el.navFilters) return;
  const total = state.rows.length;
  const kept = state.rows.filter((r) => r.checked).length;
  const dropped = total - kept;
  const quotes = state.rows.filter((r) => r.role === "quote" || r.locked).length;
  const retakeRows = new Set();
  for (const c of state.retakeClusters || []) {
    if (c.kept_segment_id) retakeRows.add(c.kept_segment_id);
    for (const id of c.dropped_segment_ids || []) retakeRows.add(id);
    for (const t of c.takes || []) for (const id of t.segment_ids || []) retakeRows.add(id);
  }
  const semanticOpen = (state.semanticReview?.items || []).filter((i) => !i.status || i.status === "open").length;
  const qualityCount = Object.values(openIssuesBySegment()).reduce((sum, list) => sum + list.length, 0);

  const items = [
    { key: "all", label: "全部文稿", count: total, ico: "file-text" },
    { key: "kept", label: "仅保留", count: kept, ico: "check-circle" },
    { key: "dropped", label: "仅已删", count: dropped, ico: "scissors" },
    { key: "quotes", label: "金句锁定", count: quotes, ico: "star" },
    { key: "retakes", label: "重读簇", count: state.retakeClusters?.length || 0, ico: "refresh" },
    { key: "semantic", label: "反审告警", count: semanticOpen, ico: "shield-alert", alert: semanticOpen > 0 },
    { key: "quality", label: "错字存疑", count: qualityCount, ico: "search", alert: qualityCount > 0 },
  ];

  el.navFilters.innerHTML = items.map((it) => `
    <button class="nav-filter-btn ${state.filterStatus === it.key ? "is-active" : ""} ${it.alert ? "has-alert" : ""}" type="button" data-filter="${it.key}">
      ${icon(it.ico, 13)}
      <span>${it.label}</span>
      <span class="nav-filter-count num">${it.count}</span>
    </button>`).join("");

  el.navFilters.querySelectorAll(".nav-filter-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.filterStatus = btn.dataset.filter;
      renderRows();
      renderStatusFilters();
    });
  });
}

function renderSpeakersList() {
  const section = document.getElementById("navSpeakersSection");
  if (!el.navSpeakers) return;
  if (!state.speakers.length) {
    if (section) section.hidden = true;
    return;
  }
  if (section) section.hidden = false;
  el.navSpeakers.innerHTML = state.speakers.map((spk, idx) => {
    const pct = Math.round((spk.ratio || 0) * 100);
    const active = state.filterSpeaker === spk.speaker_id;
    return `
      <div class="speaker-chip ${active ? "is-active" : ""}" data-spk="${escapeHtml(spk.speaker_id)}" data-speaker-idx="${idx % 6}">
        <span class="speaker-dot"></span>
        <div class="speaker-info">
          <div class="speaker-name-row">
            <span class="speaker-label">${escapeHtml(spk.label || spk.speaker_id)}</span>
            <span class="speaker-pct num">${pct}%</span>
          </div>
          <div class="speaker-bar"><span style="width:${Math.max(4, pct)}%"></span></div>
        </div>
        <button class="speaker-rename-btn" type="button" data-rename="${escapeHtml(spk.speaker_id)}" title="重命名说话人">${icon("edit", 12)}</button>
      </div>`;
  }).join("");

  el.navSpeakers.querySelectorAll(".speaker-chip").forEach((chip) => {
    const spkId = chip.dataset.spk;
    chip.addEventListener("click", (ev) => {
      if (ev.target.closest(".speaker-rename-btn")) return;
      state.filterSpeaker = state.filterSpeaker === spkId ? null : spkId;
      renderRows();
      renderSpeakersList();
    });
    chip.querySelector(".speaker-rename-btn")?.addEventListener("click", async (ev) => {
      ev.stopPropagation();
      const target = state.speakers.find((s) => s.speaker_id === spkId);
      if (!target) return;
      const next = prompt(`为说话人「${target.label || spkId}」设置显示名：`, target.label || spkId);
      if (next === null || !next.trim()) return;
      target.label = next.trim();
      syncSpeakers(state.speakers);
      renderLeftNav();
      renderRows();
      try {
        await putJson(`/api/projects/${encodeURIComponent(state.projectId)}/speakers`, {
          speakers: state.speakers.map((s) => ({ speaker_id: s.speaker_id, label: s.label, role: s.role || "speaker" })),
        });
        toast(`已将说话人改名为「${target.label}」`, "ok");
      } catch {
        toast(`已在当前会话显示为「${target.label}」`, "info");
      }
    });
  });
}

function renderOutlineList() {
  if (!el.navOutline) return;
  const topics = state.contentMap?.topics || [];
  if (!topics.length) {
    el.navOutline.innerHTML = `<div class="outline-empty">尚未梳理看点大纲。<br>点击「管理」或运行 AI 方案后自动生成章节快速跳转。</div>`;
    return;
  }
  el.navOutline.innerHTML = topics.map((topic, idx) => `
    <button class="outline-item" type="button" data-topic-idx="${idx}" title="${escapeHtml(topic.summary || topic.name || "")}">
      <span class="outline-num tc">${String(idx + 1).padStart(2, "0")}</span>
      <span class="outline-name">${escapeHtml(topic.name || topic.id)}</span>
    </button>`).join("");

  el.navOutline.querySelectorAll(".outline-item").forEach((btn) => {
    btn.addEventListener("click", () => {
      const topic = topics[Number(btn.dataset.topicIdx)];
      const firstId = topic?.segment_ids?.[0];
      if (!firstId) return;
      state.filterStatus = "all";
      state.filterSpeaker = null;
      renderRows();
      requestAnimationFrame(() => markActive(firstId, true));
    });
  });
}

// ---------- 左侧栏折叠 & 右栏宽度拖拽 ----------

function bindNavInteractions() {
  el.navToggleBtn?.addEventListener("click", () => {
    if (!el.leftNav) return;
    if (window.innerWidth < 1440) {
      el.leftNav.classList.toggle("is-force-open");
      el.leftNav.classList.remove("is-collapsed");
    } else {
      state.leftNavCollapsed = !state.leftNavCollapsed;
      el.leftNav.classList.toggle("is-collapsed", state.leftNavCollapsed);
    }
  });

  document.getElementById("navSwitchProjectBtn")?.addEventListener("click", openDrawer);
  document.getElementById("navOpenTopicsBtn")?.addEventListener("click", openTopicsView);

  if (el.navDropHint) {
    el.navDropHint.addEventListener("click", () => el.fileInput?.click());
    el.navDropHint.addEventListener("dragover", (e) => { e.preventDefault(); el.navDropHint.classList.add("dragover"); });
    el.navDropHint.addEventListener("dragleave", () => el.navDropHint.classList.remove("dragover"));
    el.navDropHint.addEventListener("drop", (e) => {
      e.preventDefault();
      el.navDropHint.classList.remove("dragover");
      const file = e.dataTransfer?.files?.[0];
      if (file) uploadFile(file);
    });
  }

  // 右栏宽度可拖拽（356–560px，持久化）
  if (el.rightPane && el.rightResizer) {
    const savedW = prefs.rightPaneWidth;
    if (savedW >= 356 && savedW <= 560) el.rightPane.style.width = `${savedW}px`;
    el.rightResizer.addEventListener("pointerdown", (event) => {
      event.preventDefault();
      el.rightResizer.classList.add("is-dragging");
      const startX = event.clientX;
      const startW = el.rightPane.getBoundingClientRect().width;
      const move = (e) => {
        const nextW = Math.min(560, Math.max(356, Math.round(startW - (e.clientX - startX))));
        el.rightPane.style.width = `${nextW}px`;
      };
      const up = () => {
        el.rightResizer.classList.remove("is-dragging");
        window.removeEventListener("pointermove", move);
        window.removeEventListener("pointerup", up);
        prefs.rightPaneWidth = Math.round(el.rightPane.getBoundingClientRect().width);
        document.dispatchEvent(new CustomEvent("theme-changed")); // 触发波形重绘适配新宽度
      };
      window.addEventListener("pointermove", move);
      window.addEventListener("pointerup", up);
    });
  }
}

bindNavInteractions();
document.addEventListener("rows-rendered", () => renderLeftNav());
document.addEventListener("semantic-updated", () => renderLeftNav());
