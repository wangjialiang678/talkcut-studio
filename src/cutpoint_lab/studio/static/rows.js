/* 连续词级纸面精剪流：
   - 永远渲染为连续 .tok 词块流（彻底告别 <textarea> 跳变）
   - 单击词跳播、Alt+单击单点删/留、鼠标拖拽跨词划选 & Shift+Click 跨词选区弹出悬浮微菜单
   - 双击词或按 E 弹出就地内联改字浮框（含「改一处，提示改全部 + 词典 + 热词」闭环）
   - 多遍重读折叠对比、行内语义反审捞回卡、接缝分隔线聚焦微调台、悬停微操作与按句折叠
   - 接入 100 步撤销/重做栈（history.js）与左侧筛选/全文搜索 */
"use strict";

import { el, state, pb, fmtClock, fmtTimecode, escapeHtml, markActive, setStatus, api, putJson, toast, normalizeSpeakerId } from "./shared.js";
import { icon } from "./icons.js";
import { rangeIndexForRow, auditionRange, segmentBaseId } from "./player.js";
import { scheduleAutosave } from "./plan.js";
import { toggleTrimPanel, applySuggestedCuts, struckSet, applyStruck, getSeams, focusSeam } from "./trim.js";
import { openIssuesBySegment, acceptIssue, ignoreIssue } from "./quality.js";
import { captureSnapshot, pushHistory } from "./history.js";

let issuesCache = {};
let renderGeneration = 0;

// 指针划选状态
let dragSel = null; // { anchor: {rowId, ti}, current: {rowId, ti}, startX, startY, moved }

const RISK_LABELS = {
  subject: "主语漂移",
  negation: "否定反转",
  negation_flip: "否定反转",
  condition: "前提遗漏",
  scope: "范围失真",
  contrast: "转折缺失",
  causation: "因果断层",
  attribution: "归属错位",
  reference: "指代悬空",
};

const ROLE_LABELS = { claim: "主张", background: "背景", support: "支撑", filler: "冗余" };

export function orderActive() {
  return state.order.length > 0;
}

function outputPositions() {
  const pos = {};
  state.order.forEach((id, index) => { if (!(id in pos)) pos[id] = index + 1; });
  return pos;
}

function openSemanticBySegment() {
  const map = new Map();
  const items = state.semanticReview?.items || [];
  for (const item of items) {
    if (item.status && item.status !== "open") continue;
    for (const segId of item.segment_ids || []) {
      const base = segmentBaseId(segId);
      if (!map.has(base)) map.set(base, []);
      map.get(base).push(item);
    }
  }
  return map;
}

/* 构建重读折叠索引：droppedIdsSet（被淘汰且应折叠的句 ID）与 clusterByKeptId（胜出句上方的折叠簇）。 */
function buildRetakeIndex() {
  const droppedHidden = new Set();
  const clusterByKeptId = new Map();
  const allClusterRowIds = new Set();
  const clusters = state.retakeClusters || [];
  clusters.forEach((cluster, idx) => {
    const cid = cluster.cluster_id || `rt_${idx + 1}`;
    const keptId = cluster.kept_segment_id;
    let takes = Array.isArray(cluster.takes) ? cluster.takes : null;
    if (!takes) {
      // 兼容 RetakeCluster { kept_segment_id, dropped_segment_ids, similarity, kind, reason }
      const dropped = Array.isArray(cluster.dropped_segment_ids) ? cluster.dropped_segment_ids : [];
      takes = [
        ...dropped.map((id) => ({ segment_ids: [id], selected: false, score: cluster.similarity ?? 0.85 })),
        ...(keptId ? [{ segment_ids: [keptId], selected: true, score: 1.0 }] : []),
      ];
    }
    const normalized = {
      cluster_id: cid,
      script_line: cluster.script_line || null,
      similarity: cluster.similarity ?? takes[0]?.score ?? 0.88,
      kept_segment_id: keptId || takes.find((t) => t.selected)?.segment_ids?.[0] || null,
      takes,
    };
    const allIds = takes.flatMap((t) => t.segment_ids || []);
    for (const id of allIds) allClusterRowIds.add(id);
    const expanded = state.expandedClusters.has(cid);
    if (normalized.kept_segment_id && takes.length > 1) {
      clusterByKeptId.set(normalized.kept_segment_id, normalized);
      if (state.retakeFoldEnabled && !expanded) {
        for (const t of takes) {
          if (t.selected) continue;
          for (const id of t.segment_ids || []) {
            if (id !== normalized.kept_segment_id) droppedHidden.add(id);
          }
        }
      }
    }
  });
  return { droppedHidden, clusterByKeptId, allClusterRowIds };
}

function rowMatchesFilters(row, semanticMap, retakeInfo) {
  if (state.filterSpeaker) {
    const rowSpk = normalizeSpeakerId(row.speaker_id ?? row.speaker);
    const targetSpk = normalizeSpeakerId(state.filterSpeaker);
    if (rowSpk !== targetSpk) return false;
  }
  switch (state.filterStatus) {
    case "kept": return Boolean(row.checked);
    case "dropped": return !row.checked;
    case "quotes": return row.role === "quote" || Boolean(row.locked);
    case "retakes": return retakeInfo.allClusterRowIds.has(row.id);
    case "semantic": return semanticMap.has(row.id);
    case "quality": return Boolean((issuesCache[row.id] || []).length);
    default: return true;
  }
}

function needsAsciiSpace(previousText, currentText) {
  return /[A-Za-z]$/.test(previousText) && /^[A-Za-z]/.test(currentText);
}

export function renderRows() {
  clearWordSelection();
  issuesCache = openIssuesBySegment();
  const semanticMap = openSemanticBySegment();
  const retakeInfo = buildRetakeIndex();
  el.rows.innerHTML = "";
  const generation = ++renderGeneration;
  if (renderPlanEmptyState()) {
    document.dispatchEvent(new CustomEvent("rows-rendered"));
    return;
  }
  el.rows.hidden = false;

  const orderedView = orderActive() && !state.viewOriginal;
  if (el.origOrderBtn) {
    el.origOrderBtn.hidden = !orderActive();
    el.origOrderBtn.textContent = state.viewOriginal ? "回到输出序" : "回看原序";
  }
  if (el.orderedBanner) el.orderedBanner.hidden = !orderActive();
  if (el.retakeFoldToggle) {
    el.retakeFoldToggle.hidden = !(state.retakeClusters && state.retakeClusters.length);
    el.retakeFoldToggle.classList.toggle("is-active", state.retakeFoldEnabled);
    el.retakeFoldToggle.textContent = state.retakeFoldEnabled ? "重读折叠: 开" : "重读折叠: 关";
  }
  if (el.foldDroppedBtn) {
    el.foldDroppedBtn.classList.toggle("is-active", state.foldAllDropped);
    el.foldDroppedBtn.textContent = state.foldAllDropped ? "展开已删" : "折叠已删";
  }

  // 构建接缝查找表（prevRowId -> seam）
  const seamsByPrev = new Map();
  for (const seam of getSeams()) {
    if (seam.prevRowId && !seamsByPrev.has(seam.prevRowId)) seamsByPrev.set(seam.prevRowId, seam);
  }

  const renderQueue = [];
  const pushRowItem = (row, meta = {}) => {
    if (retakeInfo.droppedHidden.has(row.id) && state.filterStatus !== "dropped" && state.filterStatus !== "retakes") {
      return;
    }
    if (!rowMatchesFilters(row, semanticMap, retakeInfo)) return;
    const cluster = retakeInfo.clusterByKeptId.get(row.id);
    if (cluster) renderQueue.push({ kind: "retake", cluster });
    renderQueue.push({ kind: "row", row, meta: { ...meta, semanticItems: semanticMap.get(row.id) || [] } });
    const seam = seamsByPrev.get(row.id);
    if (seam && row.checked) renderQueue.push({ kind: "seam", seam });
  };

  if (orderedView) {
    const seen = new Set();
    const naturalIndex = new Map(state.rows.map((row, i) => [row.id, i + 1]));
    const rowById = new Map(state.rows.map((row) => [row.id, row]));
    const duplicateCounts = new Map();
    for (const id of state.order) duplicateCounts.set(id, (duplicateCounts.get(id) || 0) + 1);
    let outPos = 0;
    for (const id of state.order) {
      outPos += 1;
      if (seen.has(id)) continue;
      seen.add(id);
      const row = rowById.get(id);
      if (!row) continue;
      pushRowItem(row, { outPos, naturalPos: naturalIndex.get(id), dupCount: duplicateCounts.get(id) || 1 });
    }
    const rest = state.rows.filter((row) => !seen.has(row.id));
    const visibleRest = rest.filter((row) => rowMatchesFilters(row, semanticMap, retakeInfo));
    if (visibleRest.length) {
      const divider = document.createElement("div");
      divider.className = "silence-row order-divider";
      divider.innerHTML = `<span class="pill">未进成片 ${visibleRest.length} 句</span><span>勾选即追加到成片末尾</span>`;
      renderQueue.push({ kind: "node", node: divider });
      for (const row of visibleRest) pushRowItem(row, { unordered: true });
    }
  } else {
    const silenceAfter = new Map();
    let headSilence = null;
    for (const gap of state.silences) {
      if (gap.after_segment_id) silenceAfter.set(gap.after_segment_id, gap);
      else headSilence = gap;
    }
    if (headSilence && state.filterStatus === "all" && !state.filterSpeaker) {
      renderQueue.push({ kind: "silence", gap: headSilence });
    }
    const positions = orderActive() ? outputPositions() : {};
    for (const row of state.rows) {
      pushRowItem(row, orderActive() ? { outPosHint: positions[row.id] } : {});
      const gap = silenceAfter.get(row.id);
      if (gap && !seamsByPrev.has(row.id) && state.filterStatus === "all" && !state.filterSpeaker) {
        renderQueue.push({ kind: "silence", gap });
      }
    }
  }

  if (!renderQueue.length) {
    const empty = document.createElement("div");
    empty.className = "plan-empty";
    empty.innerHTML = `<h3>当前筛选条件下没有字幕</h3><p>切换左侧状态视图或清除说话人筛选即可查看全部文稿。</p><button class="btn btn-sm" id="resetFiltersBtn">显示全部字幕</button>`;
    empty.querySelector("#resetFiltersBtn")?.addEventListener("click", () => {
      state.filterStatus = "all";
      state.filterSpeaker = null;
      renderRows();
    });
    el.rows.appendChild(empty);
  } else {
    renderRowsInChunks(renderQueue, generation);
  }
  refreshStats();
  updateSearchMatches();
  document.dispatchEvent(new CustomEvent("rows-rendered"));
}

function renderRowsInChunks(queue, generation) {
  let index = 0;
  const appendChunk = () => {
    if (generation !== renderGeneration) return;
    const fragment = document.createDocumentFragment();
    const started = performance.now();
    let count = 0;
    do {
      const item = queue[index++];
      if (item.kind === "row") fragment.appendChild(rowNode(item.row, item.meta));
      else if (item.kind === "silence") fragment.appendChild(silenceNode(item.gap));
      else if (item.kind === "seam") fragment.appendChild(seamDividerNode(item.seam));
      else if (item.kind === "retake") fragment.appendChild(retakeClusterNode(item.cluster));
      else fragment.appendChild(item.node);
      count += 1;
    } while (index < queue.length && (count < 28 || performance.now() - started < 12));
    el.rows.appendChild(fragment);
    if (index < queue.length) requestAnimationFrame(appendChunk);
    else if (state.searchQuery) applySearchHighlights();
  };
  if (queue.length) appendChunk();
}

function renderPlanEmptyState() {
  const pristine = state.cuts.length <= 1
    && !state.rows.some((row) => row.ai_keep === true || row.ai_keep === false)
    && !orderActive()
    && !state.planEmptyDismissed;
  el.planEmpty.hidden = !pristine;
  el.rows.hidden = pristine;
  if (!pristine) return false;
  el.planEmpty.innerHTML = `
    <h3>这条视频还没有剪辑方案</h3>
    <p>让 AI 通读字幕自动出方案（分主题 → 挑金句放开头 → 按目标时长筛句子），<br>或直接粘贴你排好的成片剪辑稿对回视频。</p>
    <div class="cta">
      <button class="cta-main" id="emptyAiBtn" type="button">${icon("sparkles", 15)}<span>AI 智能剪辑</span></button>
      <button class="cta-alt" id="emptyScriptBtn" type="button">${icon("file-text", 15)}<span>粘贴我的剪辑稿</span></button>
    </div>
    <span class="cta-skip" id="emptySkipBtn">跳过引导，直接进入纸面精剪流 →</span>`;
  el.planEmpty.querySelector("#emptyAiBtn")?.addEventListener("click", () => {
    el.aiPanelBtn?.click();
  });
  el.planEmpty.querySelector("#emptyScriptBtn")?.addEventListener("click", async () => {
    const cutsModule = await import("./cuts.js");
    cutsModule.openScriptDialog();
  });
  el.planEmpty.querySelector("#emptySkipBtn")?.addEventListener("click", () => {
    state.planEmptyDismissed = true;
    renderRows();
  });
  refreshStats();
  return true;
}

function silenceNode(gap) {
  const div = document.createElement("div");
  div.className = "silence-row";
  div.innerHTML = `<span class="pill tc">静默 ${(gap.gap_ms / 1000).toFixed(2)}s</span><span>导出时自动压实</span>`;
  return div;
}

function seamDividerNode(seam) {
  const div = document.createElement("div");
  const isSuspect = Boolean(seam.qaSuspect);
  div.className = `seam-divider${seam.cutIndex === state.activeSeamIndex ? " is-focused" : ""}${isSuspect ? " is-suspect" : ""}`;
  div.dataset.seamIndex = String(seam.cutIndex);
  const gapLabel = seam.gapRemovedMs > 0 ? `剪除 ${(seam.gapRemovedMs / 1000).toFixed(1)}s` : "拼接切点";
  const suspectLabel = isSuspect ? ` · 疑吃字「${escapeHtml(seam.qaSuspect.expected || "")}」` : "";
  div.innerHTML = `<span class="seam-divider-pill tc">${icon("scissors", 11)}<span>${gapLabel}${suspectLabel} · 点击聚焦接缝</span></span>`;
  div.addEventListener("click", () => {
    const idx = getSeams().findIndex((s) => s.cutIndex === seam.cutIndex);
    if (idx >= 0) focusSeam(idx, { audition: true, prerollMs: 1200, scrollFlow: false });
  });
  return div;
}

/* 多遍重读折叠对比组件 */
function retakeClusterNode(cluster) {
  const wrap = document.createElement("div");
  wrap.className = "retake-cluster-wrap";
  const cid = cluster.cluster_id;
  const expanded = state.expandedClusters.has(cid);
  const discardedCount = Math.max(1, cluster.takes.length - 1);
  const sim = Number(cluster.similarity || 0.88).toFixed(2);
  const pill = document.createElement("button");
  pill.type = "button";
  pill.className = "retake-fold-pill";
  pill.innerHTML = `${icon("refresh", 12)}<span>重读 ×${discardedCount} 已折叠 · 保留末遍 · 相似度 ${sim}</span>${icon(expanded ? "chevron-down" : "chevron-right", 12)}`;
  pill.addEventListener("click", () => {
    if (state.expandedClusters.has(cid)) state.expandedClusters.delete(cid);
    else state.expandedClusters.add(cid);
    renderRows();
  });
  wrap.appendChild(pill);

  if (expanded) {
    const box = document.createElement("div");
    box.className = "retake-compare-box";
    if (cluster.script_line) {
      const sc = document.createElement("div");
      sc.className = "retake-script-line";
      sc.textContent = `提词原稿：${cluster.script_line}`;
      box.appendChild(sc);
    }
    cluster.takes.forEach((take, idx) => {
      const ids = take.segment_ids || [];
      const row = state.rows.find((r) => r.id === ids[0]);
      const isSelected = Boolean(take.selected);
      const item = document.createElement("div");
      item.className = `retake-take-item${isSelected ? " is-selected" : ""}`;
      const startMs = take.start_ms ?? row?.start_ms ?? 0;
      const endMs = take.end_ms ?? row?.end_ms ?? 0;
      const dur = ((Math.max(0, endMs - startMs)) / 1000).toFixed(1);
      const score = take.score != null ? ` · 匹配 ${Number(take.score).toFixed(2)}` : "";
      const text = take.heard_text || row?.text || ids.join(", ");
      item.innerHTML = `
        <div class="retake-take-text">
          <div>${escapeHtml(text)}</div>
          <div class="retake-take-meta tc">Take ${idx + 1}/${cluster.takes.length}${isSelected ? " · 当前选用" : ""} · ${fmtTimecode(startMs)} · ${dur}s${score}</div>
        </div>
        <div class="retake-take-actions">
          <button class="btn btn-sm" type="button" data-act="listen">${icon("play", 11)}试听</button>
          ${isSelected ? '<span class="badge badge-ok">已选用</span>' : '<button class="btn btn-sm btn-primary" type="button" data-act="choose">改选此遍</button>'}
        </div>`;
      item.querySelector('[data-act="listen"]')?.addEventListener("click", () => {
        if (endMs > startMs) auditionRange(startMs, endMs, `试听 Take ${idx + 1}`);
      });
      item.querySelector('[data-act="choose"]')?.addEventListener("click", () => {
        switchRetakeTake(cluster, idx);
      });
      box.appendChild(item);
    });
    wrap.appendChild(box);
  }
  return wrap;
}

function switchRetakeTake(cluster, targetIdx) {
  const allIds = cluster.takes.flatMap((t) => t.segment_ids || []);
  const before = captureSnapshot(allIds);
  const chosenIds = new Set(cluster.takes[targetIdx]?.segment_ids || []);
  cluster.takes.forEach((t, idx) => { t.selected = idx === targetIdx; });
  cluster.kept_segment_id = cluster.takes[targetIdx]?.segment_ids?.[0] || cluster.kept_segment_id;
  for (const row of state.rows) {
    if (!allIds.includes(row.id)) continue;
    row.checked = chosenIds.has(row.id);
  }
  if (orderActive()) {
    const firstOldIdx = state.order.findIndex((id) => allIds.includes(id));
    const cleaned = state.order.filter((id) => !allIds.includes(id));
    const insertAt = firstOldIdx >= 0 ? firstOldIdx : cleaned.length;
    cleaned.splice(insertAt, 0, ...chosenIds);
    state.order = cleaned;
  }
  pushHistory(`重读改选 Take ${targetIdx + 1}`, before, captureSnapshot(allIds));
  renderRows();
  scheduleAutosave();
  toast(`已改选 Take ${targetIdx + 1}`, "ok");
}

function tokenIssues(row) {
  return (issuesCache[row.id] || []).filter((issue) =>
    issue.span && issue.span.token_start != null
    && issue.suggestion
    && !/^[\x00-\x7F]+$/.test(issue.span.text || ""));
}

/* 词级连续文本流渲染（永不切换成 <textarea> 造成跳变！） */
function renderRowText(row, slot, collapsed) {
  slot.innerHTML = "";
  if (collapsed) {
    const summary = document.createElement("div");
    summary.className = "row-collapsed-summary";
    const dur = ((Math.max(0, row.end_ms - row.start_ms)) / 1000).toFixed(1);
    const snippet = String(row.text || "").slice(0, 32) + (String(row.text || "").length > 32 ? "…" : "");
    summary.innerHTML = `
      ${icon("chevron-right", 13)}
      <span class="collapsed-snippet">${escapeHtml(snippet)}</span>
      <span class="badge tc">${dur}s</span>`;
    summary.addEventListener("click", (event) => {
      event.stopPropagation();
      state.collapsedRows.delete(row.id);
      if (state.foldAllDropped && !row.checked) state.collapsedRows.add(`!${row.id}`);
      renderRows();
    });
    slot.appendChild(summary);
    return;
  }

  if (row.has_word_timestamps && Array.isArray(row.tokens) && row.tokens.length) {
    const view = document.createElement("div");
    view.className = "row-text render";
    const struck = struckSet(row);
    const suggested = new Set();
    for (const span of row.suggested_cuts || []) {
      for (let i = span.start_token; i <= span.end_token; i += 1) suggested.add(i);
    }
    const issueByToken = new Map();
    for (const issue of tokenIssues(row)) {
      for (let i = issue.span.token_start; i <= (issue.span.token_end ?? issue.span.token_start); i += 1) {
        if (!issueByToken.has(i)) issueByToken.set(i, issue);
      }
    }
    row.tokens.forEach((token, index) => {
      if (index > 0 && needsAsciiSpace(row.tokens[index - 1].text, token.text)) {
        view.appendChild(document.createTextNode(" "));
      }
      const tok = document.createElement("span");
      const issue = issueByToken.get(index);
      const classes = ["tok"];
      if (struck.has(index)) classes.push("cut", "is-cut");
      else if (suggested.has(index)) classes.push("suggest", "is-filler-hint");
      else if (issue) classes.push(issue.kind === "ref_mismatch" ? "ref" : "suspect", "is-quality-issue");
      tok.className = classes.join(" ");
      tok.dataset.seg = row.id;
      tok.dataset.ti = String(index);
      tok.textContent = token.text;
      if (issue && !struck.has(index)) tok.title = `校对建议：${issue.reason || issue.kind}（点击查看）`;
      else tok.title = "单击跳播 · 拖拽/Shift 划选 · Alt+单击快剪 · 双击改字";

      tok.addEventListener("pointerdown", (event) => {
        if (event.button !== 0) return;
        if (event.shiftKey || event.altKey) return;
        dragSel = {
          anchor: { rowId: row.id, ti: index },
          current: { rowId: row.id, ti: index },
          startX: event.clientX,
          startY: event.clientY,
          moved: false,
        };
      });

      tok.addEventListener("click", (event) => {
        event.stopPropagation();
        if (dragSel && dragSel.moved) return;
        markActive(row.id);
        // Shift + Click：跨词/跨句选区
        if (event.shiftKey && state.selectionAnchor) {
          selectTokenRange(state.selectionAnchor, { rowId: row.id, ti: index });
          showSelectionPill();
          return;
        }
        // Alt/Option + Click：单手快剪/恢复单个词
        if (event.altKey) {
          clearWordSelection();
          const next = struckSet(row);
          if (next.has(index)) next.delete(index);
          else next.add(index);
          applyStruck(row, next, { label: next.has(index) ? `删词「${token.text}」` : `恢复词「${token.text}」` });
          return;
        }
        clearWordSelection();
        state.selectionAnchor = { rowId: row.id, ti: index };
        // 质检波浪词优先弹改词气泡
        if (issue && !struck.has(index)) {
          showIssuePopover(tok, issue);
          return;
        }
        // 单击词立即跳播该词 start_ms
        seekToToken(row, token);
      });

      tok.addEventListener("dblclick", (event) => {
        event.stopPropagation();
        clearWordSelection();
        openInlineTextEditor(row, tok);
      });

      view.appendChild(tok);
    });
    slot.appendChild(view);
    return;
  }

  const plain = document.createElement("div");
  plain.className = "row-plain-text";
  plain.textContent = row.text;
  plain.title = "单击跳播 · 双击改字";
  plain.addEventListener("click", (event) => {
    event.stopPropagation();
    markActive(row.id);
    seekToRow(row);
  });
  plain.addEventListener("dblclick", (event) => {
    event.stopPropagation();
    openInlineTextEditor(row, plain);
  });
  slot.appendChild(plain);
}

function seekToToken(row, token) {
  const startMs = token?.start_ms ?? row.start_ms;
  if (pb.mode === "edited" && !row.checked) {
    auditionRange(startMs, row.end_ms, `试听已删除句（从「${token.text}」起）`);
    return;
  }
  pb.audition = null;
  if (pb.mode === "edited") {
    const idx = rangeIndexForRow(row);
    if (idx >= 0) pb.rangeIndex = idx;
  }
  el.video.currentTime = startMs / 1000;
  el.video.play();
}

function seekToRow(row) {
  if (pb.mode === "edited") {
    if (row.checked) {
      pb.audition = null;
      const index = rangeIndexForRow(row);
      if (index >= 0) {
        pb.rangeIndex = index;
        const target = pb.ranges[index];
        const firstId = (target.source_segment_ids || [])[0];
        const fromMs = segmentBaseId(firstId) === row.id
          ? target.start_ms
          : Math.max(target.start_ms, Math.min(row.start_ms, target.end_ms));
        el.video.currentTime = fromMs / 1000;
      } else {
        el.video.currentTime = row.start_ms / 1000;
        scheduleAutosave();
      }
      el.video.play();
    } else {
      auditionRange(row.start_ms, row.end_ms, "试听已删除句：播完自动停，按空格回到成片。");
    }
  } else {
    el.video.currentTime = row.start_ms / 1000;
    el.video.play();
  }
}

// ---------- 跨词 / 跨句拖拽划选 & 悬浮微菜单 ----------

function allVisibleTokenNodes() {
  return [...el.rows.querySelectorAll(".tok[data-seg][data-ti]")];
}

function selectTokenRange(a, b) {
  const nodes = allVisibleTokenNodes();
  const idxA = nodes.findIndex((n) => n.dataset.seg === a.rowId && Number(n.dataset.ti) === a.ti);
  const idxB = nodes.findIndex((n) => n.dataset.seg === b.rowId && Number(n.dataset.ti) === b.ti);
  if (idxA < 0 || idxB < 0) return;
  const lo = Math.min(idxA, idxB);
  const hi = Math.max(idxA, idxB);
  nodes.forEach((n) => n.classList.remove("is-selected"));
  const selected = [];
  for (let i = lo; i <= hi; i += 1) {
    nodes[i].classList.add("is-selected");
    selected.push({ rowId: nodes[i].dataset.seg, ti: Number(nodes[i].dataset.ti), node: nodes[i] });
  }
  state.selectedTokens = selected;
}

export function clearWordSelection() {
  document.querySelector(".selection-pill")?.remove();
  if (el.rows) el.rows.querySelectorAll(".tok.is-selected").forEach((n) => n.classList.remove("is-selected"));
  state.selectedTokens = [];
}

function showSelectionPill() {
  document.querySelector(".selection-pill")?.remove();
  if (!state.selectedTokens.length) return;
  const firstNode = state.selectedTokens[0].node;
  const lastNode = state.selectedTokens[state.selectedTokens.length - 1].node;
  const rect = firstNode.getBoundingClientRect();

  // 计算选区时长与当前是否全部已删
  let totalMs = 0;
  let allCut = true;
  const touchedRowIds = new Set();
  for (const item of state.selectedTokens) {
    touchedRowIds.add(item.rowId);
    const row = state.rows.find((r) => r.id === item.rowId);
    const tok = row?.tokens?.[item.ti];
    if (tok) totalMs += Math.max(0, tok.end_ms - tok.start_ms);
    if (row && !struckSet(row).has(item.ti)) allCut = false;
  }
  const sec = (totalMs / 1000).toFixed(1);
  const singleRow = touchedRowIds.size === 1;

  const pill = document.createElement("div");
  pill.className = "selection-pill";
  pill.innerHTML = `
    <span class="selection-pill-meta tc">${state.selectedTokens.length} 词 · ${sec}s</span>
    <button class="btn btn-sm ${allCut ? "btn-ok" : "btn-danger"}" type="button" data-act="toggle-cut">
      ${icon(allCut ? "rotate-ccw" : "scissors", 12)}<span>${allCut ? "恢复选中" : "删除选中"}</span><kbd>X</kbd>
    </button>
    <button class="btn btn-sm" type="button" data-act="audition">${icon("play", 12)}<span>试听</span></button>
    <button class="btn btn-sm" type="button" data-act="quote">${icon("star", 12)}<span>设金句</span></button>
    ${singleRow ? `<button class="btn btn-sm" type="button" data-act="edit">${icon("edit", 12)}<span>改字</span></button>` : ""}
    <button class="btn btn-icon btn-ghost btn-sm" type="button" data-act="close" aria-label="清除选区">${icon("x", 12)}</button>`;
  document.body.appendChild(pill);

  const pillRect = pill.getBoundingClientRect();
  const top = Math.max(54, rect.top - pillRect.height - 10);
  const left = Math.min(window.innerWidth - pillRect.width - 14, Math.max(14, rect.left));
  pill.style.top = `${top}px`;
  pill.style.left = `${left}px`;

  pill.querySelector('[data-act="toggle-cut"]')?.addEventListener("click", () => applyCutToWordSelection());
  pill.querySelector('[data-act="audition"]')?.addEventListener("click", () => auditionWordSelection());
  pill.querySelector('[data-act="quote"]')?.addEventListener("click", () => {
    const row = state.rows.find((r) => r.id === [...touchedRowIds][0]);
    if (row) toggleQuoteOnRow(row);
    clearWordSelection();
  });
  pill.querySelector('[data-act="edit"]')?.addEventListener("click", () => {
    const row = state.rows.find((r) => r.id === [...touchedRowIds][0]);
    clearWordSelection();
    if (row) openInlineTextEditor(row, lastNode);
  });
  pill.querySelector('[data-act="close"]')?.addEventListener("click", clearWordSelection);
}

function applyCutToWordSelection() {
  if (!state.selectedTokens.length) return false;
  const byRow = new Map();
  for (const item of state.selectedTokens) {
    if (!byRow.has(item.rowId)) byRow.set(item.rowId, []);
    byRow.get(item.rowId).push(item.ti);
  }
  let allCut = true;
  for (const [rowId, indexes] of byRow) {
    const row = state.rows.find((r) => r.id === rowId);
    if (!row) continue;
    const s = struckSet(row);
    if (indexes.some((ti) => !s.has(ti))) { allCut = false; break; }
  }
  const rowIds = [...byRow.keys()];
  const before = captureSnapshot(rowIds);
  let touched = 0;
  for (const [rowId, indexes] of byRow) {
    const row = state.rows.find((r) => r.id === rowId);
    if (!row || !row.tokens?.length) continue;
    const next = struckSet(row);
    if (allCut) {
      indexes.forEach((ti) => next.delete(ti));
      row.checked = true;
      applyStruck(row, next, { recordUndo: false });
      touched += indexes.length;
    } else {
      indexes.forEach((ti) => next.add(ti));
      if (next.size >= row.tokens.length) {
        // 选中了整句所有词 → 直接取消该句勾选（比报错阻断更顺手！）
        row.checked = false;
        if (orderActive()) state.order = state.order.filter((id) => id !== row.id);
        touched += indexes.length;
      } else {
        applyStruck(row, next, { recordUndo: false });
        touched += indexes.length;
      }
    }
  }
  pushHistory(allCut ? `恢复选中（${touched} 词）` : `删选区（${touched} 词）`, before, captureSnapshot(rowIds));
  clearWordSelection();
  renderRows();
  scheduleAutosave();
  return true;
}

function auditionWordSelection() {
  if (!state.selectedTokens.length) return;
  let minStart = Infinity;
  let maxEnd = 0;
  for (const item of state.selectedTokens) {
    const row = state.rows.find((r) => r.id === item.rowId);
    const tok = row?.tokens?.[item.ti];
    if (!tok) continue;
    if (tok.start_ms < minStart) minStart = tok.start_ms;
    if (tok.end_ms > maxEnd) maxEnd = tok.end_ms;
  }
  if (maxEnd > minStart) {
    auditionRange(minStart, maxEnd, `试听选中词段（${((maxEnd - minStart) / 1000).toFixed(1)}s）`);
  }
}

/* 快捷键 X：若有词选区则批量删/留选区；否则切换当前聚焦句的删/留。 */
export function toggleSelectionOrFocusedRow() {
  if (state.selectedTokens.length) {
    applyCutToWordSelection();
    return;
  }
  const row = state.rows.find((r) => r.id === state.focusedRowId);
  if (!row) { toast("请先点击一个词或句子再按 X", "info"); return; }
  toggleRowChecked(row, !row.checked);
}

/* 快捷键 E：对当前聚焦句弹出就地改字浮框。 */
export function openInlineEditorForFocused() {
  const row = state.rows.find((r) => r.id === state.focusedRowId);
  if (!row) { toast("请先选中一句再按 E 改字", "info"); return; }
  const anchor = el.rows.querySelector(`.subtitle-row[data-id="${CSS.escape(row.id)}"]`);
  openInlineTextEditor(row, anchor);
}

/* 快捷键 S：切换当前聚焦句为金句锁定。 */
export function toggleFocusedQuote() {
  const row = state.rows.find((r) => r.id === state.focusedRowId);
  if (!row) { toast("请先选中一句再按 S 设金句", "info"); return; }
  toggleQuoteOnRow(row);
}

// 全局 pointermove / pointerup 支撑拖拽跨词划选
window.addEventListener("pointermove", (event) => {
  if (!dragSel) return;
  const dist = Math.hypot(event.clientX - dragSel.startX, event.clientY - dragSel.startY);
  const target = document.elementFromPoint(event.clientX, event.clientY)?.closest?.(".tok[data-seg][data-ti]");
  if (!target) return;
  const next = { rowId: target.dataset.seg, ti: Number(target.dataset.ti) };
  if (dist > 5 || next.rowId !== dragSel.anchor.rowId || next.ti !== dragSel.anchor.ti) {
    dragSel.moved = true;
    dragSel.current = next;
    selectTokenRange(dragSel.anchor, dragSel.current);
  }
});

window.addEventListener("pointerup", () => {
  if (!dragSel) return;
  const wasMoved = dragSel.moved;
  if (wasMoved && state.selectedTokens.length) {
    state.selectionAnchor = dragSel.anchor;
    showSelectionPill();
  }
  setTimeout(() => { dragSel = null; }, 0);
});

// ---------- 就地内联改字浮框 + 改一处提示改全部 ----------

function openInlineTextEditor(row, anchorEl) {
  document.querySelector(".inline-edit-popover")?.remove();
  const pop = document.createElement("div");
  pop.className = "inline-edit-popover";
  pop.innerHTML = `
    <label>修改第 #${row.index} 句字幕（不破坏词级时间戳流）</label>
    <textarea id="inlineEditTextarea" spellcheck="false"></textarea>
    <div class="inline-edit-actions">
      <span class="inline-edit-hint"><kbd>⌘Enter</kbd> 保存 · <kbd>Esc</kbd> 取消</span>
      <div style="display:flex;gap:6px">
        <button class="btn btn-sm" type="button" data-act="cancel">取消</button>
        <button class="btn btn-sm btn-primary" type="button" data-act="save">保存改字</button>
      </div>
    </div>`;
  document.body.appendChild(pop);
  const ta = pop.querySelector("#inlineEditTextarea");
  ta.value = row.text;

  const rect = anchorEl?.getBoundingClientRect?.() || { left: 260, bottom: 200 };
  const popRect = pop.getBoundingClientRect();
  pop.style.left = `${Math.min(window.innerWidth - popRect.width - 16, Math.max(16, rect.left))}px`;
  pop.style.top = `${Math.min(window.innerHeight - popRect.height - 16, Math.max(54, rect.bottom + 8))}px`;
  ta.focus();
  ta.select();

  const close = () => { pop.remove(); document.removeEventListener("pointerdown", outside, true); };
  const outside = (ev) => { if (!pop.contains(ev.target)) close(); };
  document.addEventListener("pointerdown", outside, true);

  const commit = () => {
    const beforeText = row.text;
    const afterText = ta.value;
    close();
    if (afterText === beforeText) return;
    const before = captureSnapshot([row.id]);
    row.text = afterText;
    pushHistory(`改字 #${row.index}`, before, captureSnapshot([row.id]));
    renderRows();
    scheduleAutosave();
    offerReplaceEverywhere(row, beforeText, afterText);
  };

  pop.querySelector('[data-act="cancel"]')?.addEventListener("click", close);
  pop.querySelector('[data-act="save"]')?.addEventListener("click", commit);
  ta.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape") { ev.preventDefault(); close(); }
    else if ((ev.metaKey || ev.ctrlKey) && ev.key === "Enter") { ev.preventDefault(); commit(); }
  });
}

const WORD_CHAR = /[\p{Script=Han}A-Za-z0-9]/u;

function extractReplacementCandidates(before, after) {
  if (!before || !after || before === after) return [];
  let prefix = 0;
  while (prefix < before.length && prefix < after.length && before[prefix] === after[prefix]) prefix += 1;
  let suffix = 0;
  while (
    suffix < before.length - prefix && suffix < after.length - prefix
    && before[before.length - 1 - suffix] === after[after.length - 1 - suffix]
  ) suffix += 1;
  const oldCore = before.slice(prefix, before.length - suffix);
  const newCore = after.slice(prefix, after.length - suffix);
  if (!oldCore.trim() || !newCore.trim()) return [];
  const left = prefix > 0 && WORD_CHAR.test(before[prefix - 1]) ? before[prefix - 1] : "";
  const right = suffix > 0 && WORD_CHAR.test(before[before.length - suffix]) ? before[before.length - suffix] : "";
  const candidates = [];
  const push = (o, n) => {
    if (!o.trim() || !n.trim() || o === n) return;
    if (o.length > 20 || n.length > 20) return;
    if (/\n/.test(o) || /\n/.test(n)) return;
    candidates.push({ oldWord: o, newWord: n });
  };
  push(left + oldCore + right, left + newCore + right);
  push(left + oldCore, left + newCore);
  push(oldCore + right, newCore + right);
  push(oldCore, newCore);
  return candidates;
}

function offerReplaceEverywhere(editedRow, before, after) {
  let pair = null;
  let others = [];
  let count = 0;
  for (const candidate of extractReplacementCandidates(before, after)) {
    const hits = state.rows.filter((row) => row.id !== editedRow.id && row.text.includes(candidate.oldWord));
    if (!hits.length) continue;
    pair = candidate;
    others = hits;
    count = hits.reduce((sum, row) => sum + row.text.split(candidate.oldWord).length - 1, 0);
    break;
  }
  if (!pair || !count) return;
  const bar = el.replaceBar;
  bar.hidden = false;
  bar.innerHTML = `
    <span>「<b>${escapeHtml(pair.oldWord)}</b>」在其他句还出现 ${count} 处，全部改为「<b>${escapeHtml(pair.newWord)}</b>」？</span>
    <button class="btn btn-sm btn-primary" data-act="all" type="button">全部替换</button>
    <button class="btn btn-sm" data-act="dict" type="button">替换并加入纠错词典</button>
    <button class="btn btn-sm btn-ghost" data-act="dismiss" type="button">忽略</button>`;
  const close = () => { bar.hidden = true; bar.innerHTML = ""; };
  const replaceAll = () => {
    const ids = others.map((r) => r.id);
    const snap = captureSnapshot(ids);
    for (const row of others) row.text = row.text.split(pair.oldWord).join(pair.newWord);
    pushHistory(`批量替换「${pair.oldWord}」→「${pair.newWord}」`, snap, captureSnapshot(ids));
    renderRows();
    scheduleAutosave();
    toast(`已替换其余 ${count} 处「${pair.oldWord}」`, "ok");
  };
  bar.querySelector('[data-act="all"]')?.addEventListener("click", () => { replaceAll(); close(); });
  bar.querySelector('[data-act="dismiss"]')?.addEventListener("click", close);
  bar.querySelector('[data-act="dict"]')?.addEventListener("click", async () => {
    replaceAll();
    try {
      const dict = await api("/api/settings/corrections");
      const pairs = dict.pairs || [];
      const hit = pairs.find((item) => item.right === pair.newWord);
      if (hit) { if (!hit.wrong.includes(pair.oldWord)) hit.wrong.push(pair.oldWord); }
      else pairs.push({ wrong: [pair.oldWord], right: pair.newWord, is_term: true });
      await putJson("/api/settings/corrections", { pairs });
      bar.innerHTML = `
        <span>已加入纠错词典（${escapeHtml(pair.oldWord)} → ${escapeHtml(pair.newWord)}）。是否同步加入 ASR 热词表？</span>
        <button class="btn btn-sm btn-primary" data-act="hotword" type="button">加入热词表</button>
        <button class="btn btn-sm btn-ghost" data-act="dismiss2" type="button">不用了</button>`;
      bar.querySelector('[data-act="dismiss2"]')?.addEventListener("click", close);
      bar.querySelector('[data-act="hotword"]')?.addEventListener("click", async () => {
        try {
          const vocab = await api("/api/settings/vocabulary");
          const items = vocab.items || [];
          if (!items.some((item) => item.text === pair.newWord)) items.push({ text: pair.newWord, weight: 4 });
          const body = vocab.exists === false ? { items, create: true } : { items };
          await putJson("/api/settings/vocabulary", body);
          toast(`「${pair.newWord}」已加入热词表`, "ok");
        } catch (error) {
          setStatus(`加入热词表失败：${error.message}`, "warn");
        }
        close();
      });
    } catch (error) {
      setStatus(`加入纠错词典失败：${error.message}`, "warn");
      close();
    }
  });
}

// ---------- 金句锁定 / 整句勾选 / 上下调序 ----------

export function promoteQuote(row) {
  if (!orderActive()) {
    state.order = state.rows.filter((item) => item.checked).map((item) => item.id);
  }
  if (state.order[0] !== row.id) state.order = [row.id, ...state.order];
}

function unpromoteQuote(row) {
  if (!orderActive()) return;
  if (state.order[0] === row.id && state.order.indexOf(row.id, 1) !== -1) {
    state.order = state.order.slice(1);
  }
}

function toggleQuoteOnRow(row) {
  const before = captureSnapshot([row.id]);
  if (row.role === "quote") {
    delete row.role;
    delete row.locked;
    unpromoteQuote(row);
    pushHistory(`取消金句 #${row.index}`, before, captureSnapshot([row.id]));
    toast(`已取消金句锁定 #${row.index}`, "info");
  } else {
    row.role = "quote";
    row.locked = true;
    row.checked = true;
    promoteQuote(row);
    pushHistory(`锁定金句 #${row.index}`, before, captureSnapshot([row.id]));
    toast(`已锁定为金句并置顶片头 #${row.index}`, "ok");
  }
  renderRows();
  scheduleAutosave();
}

function toggleRowChecked(row, checked) {
  const before = captureSnapshot([row.id]);
  row.checked = Boolean(checked);
  if (orderActive()) {
    if (row.checked && !state.order.includes(row.id)) state.order = [...state.order, row.id];
    else if (!row.checked) state.order = state.order.filter((id) => id !== row.id);
  }
  pushHistory(row.checked ? `恢复第 #${row.index} 句` : `删除第 #${row.index} 句`, before, captureSnapshot([row.id]));
  renderRows();
  scheduleAutosave();
}

function moveRowOrder(row, delta) {
  if (!row.checked) { toast("仅支持对保留句调序", "info"); return; }
  const before = captureSnapshot([row.id]);
  if (!orderActive()) {
    state.order = state.rows.filter((item) => item.checked).map((item) => item.id);
  }
  const idx = state.order.indexOf(row.id);
  const target = idx + delta;
  if (idx < 0 || target < 0 || target >= state.order.length) return;
  const copy = [...state.order];
  const [moved] = copy.splice(idx, 1);
  copy.splice(target, 0, moved);
  state.order = copy;
  state.viewOriginal = false;
  pushHistory(`调序 #${row.index} ${delta < 0 ? "上移" : "下移"}`, before, captureSnapshot([row.id]));
  renderRows();
  scheduleAutosave();
}

// ---------- 单个文稿段落节点 ----------

function rowNode(row, meta = {}) {
  const div = document.createElement("article");
  const isQuote = row.role === "quote";
  const semanticItems = meta.semanticItems || [];
  const hasSemantic = semanticItems.length > 0;
  const normSpeakerId = normalizeSpeakerId(row.speaker_id ?? row.speaker);
  const speakerInfo = state.speakerMap.get(normSpeakerId) || (row.speaker_id ? state.speakerMap.get(row.speaker_id) : null) || null;
  const multiSpeaker = state.speakers.length > 1;
  const isCollapsed = state.collapsedRows.has(row.id)
    || (state.foldAllDropped && !row.checked && !state.collapsedRows.has(`!${row.id}`));

  const classes = ["subtitle-row"];
  if (!row.checked) classes.push("dropped");
  if (row.id === state.focusedRowId) classes.push("active");
  if (isQuote) classes.push("seg-quote-locked");
  if (hasSemantic) classes.push("has-semantic-flag");
  div.className = classes.join(" ");
  div.dataset.id = row.id;
  if (speakerInfo) div.dataset.speakerIdx = String(speakerInfo.colorIdx % 6);

  const posBits = [];
  if (meta.outPos) {
    posBits.push(`<span class="pos-out">#${meta.outPos}</span>`);
    if (meta.naturalPos && meta.naturalPos !== meta.outPos) posBits.push(`<span class="pos-orig" title="原序位置">原${meta.naturalPos}</span>`);
    if (meta.dupCount > 1) posBits.push(`<span class="pos-orig" title="片头金句重复引用">×${meta.dupCount}</span>`);
  } else if (meta.outPosHint) {
    posBits.push(`<span class="pos-out">→${meta.outPosHint}</span>`);
  }

  const draggable = row.checked && !meta.unordered;
  const speakerHtml = multiSpeaker && speakerInfo
    ? `<span class="row-speaker-tag"><span class="row-speaker-rail"></span>${escapeHtml(speakerInfo.label)}</span>`
    : "";

  const metaBadges = [];
  if (isQuote) metaBadges.push(`<span class="badge badge-accent">${icon("star-solid", 10)}金句·锁定</span>`);
  else if (row.role && ROLE_LABELS[row.role]) metaBadges.push(`<span class="badge">${ROLE_LABELS[row.role]}</span>`);
  if (row.trim || row.nudge || (row.cuts || []).length) metaBadges.push(`<span class="badge badge-info">${icon("scissors", 10)}已微调</span>`);

  const semanticHtml = semanticItems.map((item) => {
    const label = item.risk_label || RISK_LABELS[item.risk_type] || "语义风险";
    return `
      <div class="row-semantic-callout" data-sr-id="${escapeHtml(item.id)}">
        <span class="badge badge-warn">${icon("shield-alert", 11)}反审 · ${escapeHtml(label)}</span>
        <span class="row-semantic-reason">${escapeHtml(item.reason || "删除此句可能导致上下文断章取义")}</span>
        <span class="row-semantic-actions">
          <button class="btn btn-sm btn-ok" type="button" data-sr-act="restore">${icon("check", 11)}接受捞回</button>
          <button class="btn btn-sm btn-ghost" type="button" data-sr-act="dismiss">忽略</button>
        </span>
      </div>`;
  }).join("");

  div.innerHTML = `
    <div class="row-gutter">
      <div class="row-gutter-top">
        <span class="drag-handle ${draggable ? "" : "drag-off"}" title="拖动调整成片顺序">${icon("grip-vertical", 13)}</span>
        <input class="row-check-input" type="checkbox" ${row.checked ? "checked" : ""} aria-label="保留第 ${row.index} 句">
      </div>
      <div class="row-time">${fmtTimecode(row.start_ms)}</div>
      ${posBits.length ? `<div class="row-pos-meta">${posBits.join("")}</div>` : ""}
      ${speakerHtml}
    </div>
    <div class="row-body">
      <div class="row-hover-actions" role="toolbar" aria-label="句子微操作">
        <button class="micro-btn" type="button" data-act="play" title="试听本句">${icon("play", 13)}</button>
        <button class="micro-btn ${isQuote ? "is-active" : ""}" type="button" data-act="quote" title="${isQuote ? "取消金句锁定" : "锁定为金句（S）"}">${icon(isQuote ? "star-solid" : "star", 13)}</button>
        ${row.has_word_timestamps ? `<button class="micro-btn" type="button" data-act="seam" title="在右侧接缝微调台聚焦本句切点">${icon("waveform", 13)}</button>` : ""}
        <button class="micro-btn" type="button" data-act="edit" title="就地改字（E）">${icon("edit", 13)}</button>
        ${row.checked ? `<button class="micro-btn" type="button" data-act="up" title="上移一位">${icon("arrow-up", 13)}</button>` : ""}
        ${row.checked ? `<button class="micro-btn" type="button" data-act="down" title="下移一位">${icon("arrow-down", 13)}</button>` : ""}
        <button class="micro-btn" type="button" data-act="collapse" title="${isCollapsed ? "展开本句" : "折叠本句"}">${icon(isCollapsed ? "chevron-right" : "chevron-down", 13)}</button>
      </div>
      <div class="row-meta-line">${metaBadges.join("")}</div>
      <div class="row-text-slot"></div>
      ${semanticHtml}
    </div>`;

  renderRowText(row, div.querySelector(".row-text-slot"), isCollapsed);

  const handle = div.querySelector(".drag-handle:not(.drag-off)");
  if (handle) bindRowDrag(handle, div, row);

  div.querySelector(".row-check-input")?.addEventListener("change", (ev) => {
    toggleRowChecked(row, ev.target.checked);
  });

  // 悬停微操作绑定
  div.querySelector('[data-act="play"]')?.addEventListener("click", (ev) => {
    ev.stopPropagation();
    markActive(row.id);
    auditionRange(row.start_ms, row.end_ms, `试听第 #${row.index} 句`);
  });
  div.querySelector('[data-act="quote"]')?.addEventListener("click", (ev) => {
    ev.stopPropagation();
    toggleQuoteOnRow(row);
  });
  div.querySelector('[data-act="seam"]')?.addEventListener("click", (ev) => {
    ev.stopPropagation();
    toggleTrimPanel(row, div);
  });
  div.querySelector('[data-act="edit"]')?.addEventListener("click", (ev) => {
    ev.stopPropagation();
    openInlineTextEditor(row, div);
  });
  div.querySelector('[data-act="up"]')?.addEventListener("click", (ev) => {
    ev.stopPropagation();
    moveRowOrder(row, -1);
  });
  div.querySelector('[data-act="down"]')?.addEventListener("click", (ev) => {
    ev.stopPropagation();
    moveRowOrder(row, 1);
  });
  div.querySelector('[data-act="collapse"]')?.addEventListener("click", (ev) => {
    ev.stopPropagation();
    if (isCollapsed) {
      state.collapsedRows.delete(row.id);
      if (state.foldAllDropped && !row.checked) state.collapsedRows.add(`!${row.id}`);
    } else {
      state.collapsedRows.delete(`!${row.id}`);
      state.collapsedRows.add(row.id);
    }
    renderRows();
  });

  // 语义反审行内处置
  div.querySelectorAll(".row-semantic-callout").forEach((box) => {
    const srId = box.dataset.srId;
    box.querySelector('[data-sr-act="restore"]')?.addEventListener("click", (ev) => {
      ev.stopPropagation();
      document.dispatchEvent(new CustomEvent("semantic-action", { detail: { id: srId, action: "restore" } }));
    });
    box.querySelector('[data-sr-act="dismiss"]')?.addEventListener("click", (ev) => {
      ev.stopPropagation();
      document.dispatchEvent(new CustomEvent("semantic-action", { detail: { id: srId, action: "dismiss" } }));
    });
  });

  div.addEventListener("click", (event) => {
    if (event.target.closest("button, input, .row-semantic-callout")) return;
    markActive(row.id);
    seekToRow(row);
  });

  return div;
}

// ---------- 拖拽调序 ----------

function bindRowDrag(handle, div, row) {
  handle.addEventListener("pointerdown", (event) => {
    event.preventDefault();
    event.stopPropagation();
    const before = captureSnapshot([row.id]);
    if (!orderActive()) {
      state.order = state.rows.filter((item) => item.checked).map((item) => item.id);
    }
    const hadDuplicates = new Set(state.order).size !== state.order.length;
    div.classList.add("dragging");
    const move = (e) => {
      const siblings = [...el.rows.querySelectorAll(".subtitle-row")].filter((n) => n !== div);
      let target = null;
      for (const node of siblings) {
        const rect = node.getBoundingClientRect();
        if (e.clientY < rect.top + rect.height / 2) { target = node; break; }
      }
      if (target) el.rows.insertBefore(div, target);
      else el.rows.appendChild(div);
    };
    const up = () => {
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", up);
      div.classList.remove("dragging");
      const checkedSet = new Set(state.rows.filter((item) => item.checked).map((item) => item.id));
      state.order = [...el.rows.querySelectorAll(".subtitle-row")]
        .map((node) => node.dataset.id)
        .filter((id) => checkedSet.has(id));
      pushHistory(`拖拽调序 #${row.index}`, before, captureSnapshot([row.id]));
      if (hadDuplicates) toast("拖拽调序后，重复引用（×N）已合并为单次出现", "warn");
      state.viewOriginal = false;
      renderRows();
      scheduleAutosave();
    };
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", up);
  });
}

// ---------- 质检波浪词处置气泡 ----------

function showIssuePopover(anchor, issue) {
  document.querySelector(".q-popover")?.remove();
  const pop = document.createElement("div");
  pop.className = "q-popover";
  pop.innerHTML = `
    <div class="q-pop-text">「${escapeHtml(issue.span?.text || "")}」${issue.suggestion ? ` → 「<b>${escapeHtml(issue.suggestion)}</b>」` : ""}</div>
    <div class="meta">${escapeHtml(issue.reason || "")}</div>
    <div class="q-actions">
      ${issue.suggestion ? '<button class="btn btn-sm btn-primary" data-act="accept" type="button">采纳</button>' : ""}
      <button class="btn btn-sm" data-act="ignore" type="button">忽略</button>
    </div>`;
  document.body.appendChild(pop);
  const rect = anchor.getBoundingClientRect();
  pop.style.left = `${Math.min(rect.left + window.scrollX, window.innerWidth - 300)}px`;
  pop.style.top = `${rect.bottom + window.scrollY + 6}px`;
  const close = () => { pop.remove(); document.removeEventListener("pointerdown", outside, true); };
  const outside = (event) => { if (!pop.contains(event.target)) close(); };
  document.addEventListener("pointerdown", outside, true);
  pop.querySelector('[data-act="ignore"]')?.addEventListener("click", () => { ignoreIssue(issue); close(); });
  pop.querySelector('[data-act="accept"]')?.addEventListener("click", () => { acceptIssue(issue); close(); });
}

// ---------- 全文检索与逐处跳转 ----------

function updateSearchMatches() {
  const q = (state.searchQuery || "").trim().toLowerCase();
  if (!q) {
    state.searchMatches = [];
    state.searchCursor = -1;
    if (el.flowSearchMeta) el.flowSearchMeta.textContent = "";
    if (el.flowSearchPrev) el.flowSearchPrev.hidden = true;
    if (el.flowSearchNext) el.flowSearchNext.hidden = true;
    applySearchHighlights();
    return;
  }
  state.searchMatches = state.rows
    .filter((row) => String(row.text || "").toLowerCase().includes(q))
    .map((row) => row.id);
  state.searchCursor = state.searchMatches.length ? 0 : -1;
  syncSearchMeta();
  applySearchHighlights();
}

function syncSearchMeta() {
  const total = state.searchMatches.length;
  if (el.flowSearchMeta) {
    el.flowSearchMeta.textContent = state.searchQuery
      ? (total ? `${state.searchCursor + 1}/${total}` : "0")
      : "";
  }
  if (el.flowSearchPrev) el.flowSearchPrev.hidden = total === 0;
  if (el.flowSearchNext) el.flowSearchNext.hidden = total === 0;
}

function applySearchHighlights() {
  if (!el.rows) return;
  el.rows.querySelectorAll(".subtitle-row.is-search-hit").forEach((n) => n.classList.remove("is-search-hit"));
  const q = (state.searchQuery || "").trim().toLowerCase();
  if (!q) return;
  const hitSet = new Set(state.searchMatches);
  el.rows.querySelectorAll(".subtitle-row").forEach((node) => {
    if (hitSet.has(node.dataset.id)) node.classList.add("is-search-hit");
  });
}

export function jumpSearchMatch(delta) {
  if (!state.searchMatches.length) return;
  const total = state.searchMatches.length;
  state.searchCursor = ((state.searchCursor + delta) % total + total) % total;
  syncSearchMeta();
  const id = state.searchMatches[state.searchCursor];
  markActive(id, true);
}

el.flowSearchInput?.addEventListener("input", (event) => {
  state.searchQuery = event.target.value;
  updateSearchMatches();
  if (state.searchMatches.length) markActive(state.searchMatches[0], true);
});
el.flowSearchInput?.addEventListener("keydown", (event) => {
  if (event.key === "Enter") {
    event.preventDefault();
    jumpSearchMatch(event.shiftKey ? -1 : 1);
  } else if (event.key === "Escape") {
    event.target.blur();
  }
});
el.flowSearchPrev?.addEventListener("click", () => jumpSearchMatch(-1));
el.flowSearchNext?.addEventListener("click", () => jumpSearchMatch(1));
el.retakeFoldToggle?.addEventListener("click", () => {
  state.retakeFoldEnabled = !state.retakeFoldEnabled;
  renderRows();
});
el.foldDroppedBtn?.addEventListener("click", () => {
  state.foldAllDropped = !state.foldAllDropped;
  state.collapsedRows.clear();
  renderRows();
});

// ---------- 实时统计（含语速同步重算与精简率） ----------

export function refreshStats() {
  let keptMs = 0;
  let keptCount = 0;
  if (orderActive()) {
    const durations = new Map(state.rows.map((row) => [row.id, Math.max(0, row.end_ms - row.start_ms)]));
    for (const id of state.order) { keptCount += 1; keptMs += durations.get(id) || 0; }
  } else {
    for (const row of state.rows) {
      if (row.checked) { keptCount += 1; keptMs += Math.max(0, row.end_ms - row.start_ms); }
    }
  }
  const speed = state.pacingSpeed || 1.0;
  const effectiveMs = Math.round(keptMs / speed);
  if (el.statDuration) el.statDuration.textContent = fmtClock(effectiveMs);
  if (el.statKept) el.statKept.textContent = `${keptCount}/${state.rows.length}`;
  const srcMs = state.sourceDurationMs || state.project?.duration_ms || 0;
  if (el.statCompression) {
    if (srcMs > 0) {
      const pct = Math.max(0, Math.min(100, Math.round((1 - effectiveMs / srcMs) * 100)));
      el.statCompression.textContent = `-${pct}%`;
    } else {
      el.statCompression.textContent = "—";
    }
  }
  const speedWrap = document.getElementById("statSpeedWrap");
  if (speedWrap && el.statSpeedDuration) {
    const sped = speed > 1.01;
    speedWrap.hidden = !sped;
    if (sped) el.statSpeedDuration.textContent = `${speed}× · ${fmtClock(effectiveMs)}`;
  }
}

// ---------- 一键剪气口 + 整批撤销 ----------

let lastFillerBatch = null;

export function applyAllSuggestedCuts(options = {}) {
  const extend = Boolean(options.extend) && lastFillerBatch !== null;
  const snapshots = extend ? lastFillerBatch.snapshots : new Map();
  let rowsTouched = 0;
  let spans = 0;
  const touchedIds = [];
  const beforeAll = captureSnapshot(state.rows.filter((r) => r.checked && (r.suggested_cuts || []).length).map((r) => r.id));
  for (const row of state.rows) {
    if (!row.checked || !(row.suggested_cuts || []).length) continue;
    const before = {
      trim: row.trim ? { ...row.trim } : undefined,
      cuts: (row.cuts || []).map((c) => ({ ...c })),
      text: row.text,
    };
    const applied = applySuggestedCuts(row);
    if (applied) {
      rowsTouched += 1;
      spans += applied;
      touchedIds.push(row.id);
      if (!snapshots.has(row.id)) snapshots.set(row.id, before);
    }
  }
  if (rowsTouched) {
    lastFillerBatch = { snapshots };
    pushHistory(`一键剪气口（${spans} 处）`, beforeAll, captureSnapshot(touchedIds));
    renderRows();
    if (el.undoCutFillersBtn) el.undoCutFillersBtn.hidden = false;
    const prefix = options.statusPrefix || "一键剪气口";
    toast(`${prefix}：${rowsTouched} 句共剪除 ${spans} 处`, "ok");
  } else if (!options.quietWhenEmpty) {
    toast("没有可应用的气口建议", "info");
  }
  return spans;
}

export function undoFillerBatch() {
  if (!lastFillerBatch) return;
  let restored = 0;
  for (const [id, before] of lastFillerBatch.snapshots) {
    const row = state.rows.find((item) => item.id === id);
    if (!row) continue;
    if (before.trim) row.trim = before.trim; else delete row.trim;
    if (before.cuts.length) row.cuts = before.cuts; else delete row.cuts;
    row.text = before.text;
    restored += 1;
  }
  lastFillerBatch = null;
  if (el.undoCutFillersBtn) el.undoCutFillersBtn.hidden = true;
  renderRows();
  scheduleAutosave();
  toast(`已撤销剪气口（还原 ${restored} 句）`, "info");
}

export function clearFillerBatch() {
  lastFillerBatch = null;
  if (el.undoCutFillersBtn) el.undoCutFillersBtn.hidden = true;
}

// ---------- 事件同步 ----------

document.addEventListener("quality-report-updated", () => { if (state.rows.length) renderRows(); });
document.addEventListener("pacing-speed-changed", () => refreshStats());
document.addEventListener("history-applied", () => { renderRows(); scheduleAutosave(); });
document.addEventListener("row-struck-changed", (event) => {
  issuesCache = openIssuesBySegment();
  const row = state.rows.find((item) => item.id === event.detail.id);
  const node = el.rows?.querySelector(`.subtitle-row[data-id="${CSS.escape(event.detail.id)}"]`);
  if (!row || !node) return;
  renderRowText(row, node.querySelector(".row-text-slot"), false);
  refreshStats();
});
