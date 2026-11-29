/* 系统设置面板（右栏「ASR/设置」Tab 下半区）：DashScope API Key、LLM、全局纠错词典、云端热词表。 */
"use strict";

import { $, el, state, api, putJson, postJson, escapeHtml, withCut, activateInspectorTab, toast } from "./shared.js";
import { icon } from "./icons.js";
import { showEditor } from "./editor.js";
import { loadAsrSettings } from "./asr_panel.js";

const ui = { settings: null, vocab: null, loadingVocab: false, corrections: null, lastChangesetId: null };

const SOURCE_LABELS = {
  process_env: "进程环境变量（优先于 .env）",
  dotenv: "仓库根 .env 文件",
  api_vault: "~/.claude/api-vault.env（本机密钥保险库）",
  missing: "未配置",
};

el.settingsBtn?.addEventListener("click", () => {
  activateInspectorTab("settings");
  loadAsrSettings();
  loadSettings();
});
el.settingsCloseBtn?.addEventListener("click", () => { el.settingsPanel.hidden = true; });

export async function loadSettings() {
  if (!el.settingsBody) return;
  el.settingsBody.innerHTML = '<div class="ai-hint">加载设置…</div>';
  try {
    ui.settings = await api("/api/settings");
    renderSettings();
    if (ui.settings.vocabulary_id) loadVocabulary();
  } catch (error) {
    el.settingsBody.innerHTML = `<div class="ai-warning">加载设置失败：${escapeHtml(error.message)}</div>`;
  }
}

function renderSettings() {
  const data = ui.settings || {};
  const key = data.dashscope_key || {};
  const llm = data.llm || {};
  el.settingsBody.innerHTML = `
    <div class="ai-card">
      <h4><span>${icon("lock", 14)} DashScope API Key</span></h4>
      <div class="meta">云端转写与 AI 选段共用。当前：<b class="tc">${escapeHtml(key.masked || "未配置")}</b><br>
      来源：${escapeHtml(SOURCE_LABELS[key.source] || key.source || "未知")}</div>
      <input type="password" class="settings-input" id="apiKeyInput" placeholder="粘贴新的 API Key（sk-…）">
      <div class="prompt-actions">
        <button class="btn btn-sm btn-primary" id="apiKeySaveBtn" type="button">保存到 .env</button>
        <button class="btn btn-sm" id="apiKeyTestBtn" type="button">连通测试</button>
      </div>
      <div class="settings-note" id="apiKeyResult"></div>
    </div>
    <div class="ai-card">
      <h4>AI 选段模型</h4>
      <div class="meta">模型：<span class="tc">${escapeHtml(llm.model || "-")}</span><br>
      接口：<span class="tc">${escapeHtml(llm.base_url || "-")}</span><br>
      Key 来源：${escapeHtml(llm.key_name || "-")} · ${escapeHtml(SOURCE_LABELS[llm.key_source] || llm.key_source || "-")}</div>
    </div>
    <div class="ai-card">
      <h4>全局纠错词典</h4>
      <div class="meta">跨项目生效的「错词 → 正词」映射（逗号分隔多个错词）。</div>
      <div id="correctionsArea"><div class="ai-hint">加载词典…</div></div>
    </div>
    <div class="ai-card">
      <h4>云端 ASR 热词表</h4>
      <div class="meta">当前 ID：<b class="tc" id="vocabIdLabel">${escapeHtml(data.vocabulary_id || "未配置")}</b></div>
      <div id="vocabArea">${data.vocabulary_id ? '<div class="ai-hint">加载词表…</div>' : '<button class="btn btn-sm" id="vocabCreateBtn" type="button">创建热词表</button>'}</div>
    </div>`;
  $("apiKeySaveBtn")?.addEventListener("click", saveApiKey);
  $("apiKeyTestBtn")?.addEventListener("click", testApiKey);
  $("vocabCreateBtn")?.addEventListener("click", () => { ui.vocab = { vocabulary_id: null, items: [] }; renderVocab(true); });
  loadCorrections();
}

async function loadCorrections() {
  try {
    ui.corrections = await api("/api/settings/corrections");
    renderCorrections();
  } catch (error) {
    const area = $("correctionsArea");
    if (area) area.innerHTML = `<div class="ai-warning">加载词典失败：${escapeHtml(error.message)}</div>`;
  }
}

function renderCorrections() {
  const area = $("correctionsArea");
  if (!area || !ui.corrections) return;
  const pairs = ui.corrections.pairs || [];
  const rows = pairs.map((pair, index) => `
    <div class="vocab-row" data-i="${index}">
      <input type="text" class="settings-input c-wrong" value="${escapeHtml(pair.wrong.join(", "))}" placeholder="错词（逗号分隔）">
      <span class="corr-arrow">→</span>
      <input type="text" class="settings-input c-right" value="${escapeHtml(pair.right)}" placeholder="正词">
      <label class="corr-term" title="专有名词"><input type="checkbox" class="c-term" ${pair.is_term ? "checked" : ""}>术语</label>
      <button class="btn btn-icon btn-ghost btn-sm c-del" type="button" title="删除">${icon("x", 12)}</button>
    </div>`).join("");
  const projectActions = state.projectId ? `
      <button class="btn btn-sm" id="corrPreviewBtn" type="button">预览命中</button>
      <button class="btn btn-sm btn-primary" id="corrApplyBtn" type="button">应用到当前项目</button>
      ${ui.lastChangesetId ? '<button class="btn btn-sm" id="corrUndoBtn" type="button">撤销上次应用</button>' : ""}` : `
      <span class="settings-note">打开项目后可预览或应用词典。</span>`;
  area.innerHTML = `
    <div class="vocab-list">${rows || '<div class="ai-hint">词典为空。</div>'}</div>
    <div class="prompt-actions">
      <button class="btn btn-sm" id="corrAddBtn" type="button">${icon("plus", 12)}添加纠错</button>
      <button class="btn btn-sm btn-primary" id="corrSaveBtn" type="button">保存词典</button>
    </div>
    <div class="prompt-actions">${projectActions}</div>
    <div class="settings-note" id="corrResult"></div>`;
  const readBack = () => {
    ui.corrections.pairs = [...area.querySelectorAll(".vocab-row")].map((node) => ({
      wrong: node.querySelector(".c-wrong").value.split(/[,，]/).map((s) => s.trim()).filter(Boolean),
      right: node.querySelector(".c-right").value.trim(),
      is_term: node.querySelector(".c-term").checked,
    })).filter((pair) => pair.wrong.length && pair.right);
  };
  area.querySelectorAll(".c-del").forEach((button) => {
    button.addEventListener("click", () => {
      readBack();
      ui.corrections.pairs.splice(Number(button.parentElement.dataset.i), 1);
      renderCorrections();
    });
  });
  $("corrAddBtn")?.addEventListener("click", () => {
    readBack();
    ui.corrections.pairs.push({ wrong: [], right: "", is_term: true });
    renderCorrections();
    const inputs = area.querySelectorAll(".c-wrong");
    if (inputs.length) inputs[inputs.length - 1].focus();
  });
  $("corrSaveBtn")?.addEventListener("click", async () => {
    readBack();
    const box = $("corrResult");
    box.textContent = "保存中…";
    try {
      ui.corrections = await putJson("/api/settings/corrections", { pairs: ui.corrections.pairs });
      box.textContent = `词典已保存（${(ui.corrections.pairs || []).length} 组）。`;
    } catch (error) {
      box.textContent = `保存失败：${error.message}`;
    }
  });
  $("corrPreviewBtn")?.addEventListener("click", async () => {
    const box = $("corrResult");
    box.textContent = "统计中…";
    try {
      const preview = await api(withCut(`/api/projects/${encodeURIComponent(state.projectId)}/quality/corrections-preview`));
      if (!preview.total) { box.textContent = "当前项目没有词典命中。"; return; }
      const lines = (preview.items || []).map((item) =>
        `「${escapeHtml(item.wrong)}」→「${escapeHtml(item.right)}」 ×${item.count}`).join("<br>");
      box.innerHTML = `命中 ${preview.total} 处：<br>${lines}`;
    } catch (error) {
      box.textContent = `预览失败：${error.message}`;
    }
  });
  $("corrApplyBtn")?.addEventListener("click", async () => {
    const box = $("corrResult");
    box.textContent = "应用中…";
    try {
      const result = await postJson(withCut(`/api/projects/${encodeURIComponent(state.projectId)}/quality/apply-corrections`), {});
      ui.lastChangesetId = result.changeset_id;
      await showEditor();
      renderCorrections();
      $("corrResult").textContent = `已替换 ${result.applied} 处（changeset ${result.changeset_id}）。`;
    } catch (error) {
      box.textContent = `应用失败：${error.message}`;
    }
  });
  $("corrUndoBtn")?.addEventListener("click", async () => {
    const box = $("corrResult");
    box.textContent = "撤销中…";
    try {
      const result = await postJson(withCut(`/api/projects/${encodeURIComponent(state.projectId)}/quality/undo/${encodeURIComponent(ui.lastChangesetId)}`), {});
      ui.lastChangesetId = null;
      await showEditor();
      renderCorrections();
      $("corrResult").textContent = `已撤销（还原 ${result.reverted} 处）。`;
    } catch (error) {
      box.textContent = `撤销失败：${error.message}`;
    }
  });
}

async function saveApiKey() {
  const input = $("apiKeyInput");
  const resultBox = $("apiKeyResult");
  const value = input.value.trim();
  if (!value) { resultBox.textContent = "请输入 API Key。"; return; }
  resultBox.textContent = "保存中…";
  try {
    const result = await putJson("/api/settings/apikey", { key: value });
    input.value = "";
    ui.settings = await api("/api/settings");
    renderSettings();
    loadAsrSettings();
    const msg = result.warning ? `已保存（注意：${result.warning}）` : "已保存到 .env，立即生效。";
    $("apiKeyResult").textContent = msg;
    toast("API Key 已更新", "ok");
  } catch (error) {
    resultBox.textContent = `保存失败：${error.message}`;
  }
}

async function testApiKey() {
  const input = $("apiKeyInput");
  const resultBox = $("apiKeyResult");
  resultBox.textContent = "测试中…";
  try {
    const body = input.value.trim() ? { key: input.value.trim() } : {};
    const result = await postJson("/api/settings/apikey/test", body);
    const vocabNote = result.vocab_access === true ? "；热词表权限正常"
      : result.vocab_access === false ? "；无热词表权限" : "";
    resultBox.textContent = result.ok ? `验证通过：${result.detail || "Key 有效"}${vocabNote}` : `验证失败：${result.detail || "Key 无效"}`;
  } catch (error) {
    resultBox.textContent = `测试失败：${error.message}`;
  }
}

async function loadVocabulary() {
  if (ui.loadingVocab) return;
  ui.loadingVocab = true;
  try {
    ui.vocab = await api("/api/settings/vocabulary");
    renderVocab(false);
  } catch (error) {
    const area = $("vocabArea");
    if (area) area.innerHTML = `<div class="ai-warning">拉取词表失败：${escapeHtml(error.message)}</div>`;
  } finally {
    ui.loadingVocab = false;
  }
}

function renderVocab(isNew) {
  const area = $("vocabArea");
  if (!area || !ui.vocab) return;
  const items = ui.vocab.items || [];
  const rows = items.map((item, index) => `
    <div class="vocab-row" data-i="${index}">
      <input type="text" class="settings-input v-text" value="${escapeHtml(item.text || "")}" placeholder="热词（人名/术语）">
      <input type="number" class="settings-input v-weight tc" value="${Number(item.weight) || 4}" min="1" max="5" title="权重 1-5">
      <button class="btn btn-icon btn-ghost btn-sm v-del" type="button" title="删除">${icon("x", 12)}</button>
    </div>`).join("");
  area.innerHTML = `
    <div class="vocab-list">${rows || '<div class="ai-hint">词表为空。</div>'}</div>
    <div class="prompt-actions">
      <button class="btn btn-sm" id="vocabAddBtn" type="button">${icon("plus", 12)}添加热词</button>
      <button class="btn btn-sm btn-primary" id="vocabSaveBtn" type="button">${isNew ? "创建词表" : "保存词表"}</button>
      <button class="btn btn-sm" id="vocabReloadBtn" type="button" ${isNew ? "hidden" : ""}>刷新</button>
    </div>
    <div class="settings-note">共 ${items.length} 词（上限 500）。中文单词 ≤15 字，权重 1–5。</div>`;
  area.querySelectorAll(".v-text").forEach((input, index) => {
    input.addEventListener("input", () => { ui.vocab.items[index].text = input.value; });
  });
  area.querySelectorAll(".v-weight").forEach((input, index) => {
    input.addEventListener("input", () => { ui.vocab.items[index].weight = Number(input.value) || 4; });
  });
  area.querySelectorAll(".v-del").forEach((button) => {
    button.addEventListener("click", () => {
      ui.vocab.items.splice(Number(button.parentElement.dataset.i), 1);
      renderVocab(isNew);
    });
  });
  $("vocabAddBtn")?.addEventListener("click", () => {
    ui.vocab.items.push({ text: "", weight: 4, lang: "zh" });
    renderVocab(isNew);
    const inputs = area.querySelectorAll(".v-text");
    if (inputs.length) inputs[inputs.length - 1].focus();
  });
  $("vocabSaveBtn")?.addEventListener("click", async () => {
    const cleaned = ui.vocab.items.filter((item) => (item.text || "").trim());
    try {
      const result = await putJson("/api/settings/vocabulary", { items: cleaned, create: isNew || undefined });
      ui.vocab.items = cleaned;
      if (result.vocabulary_id) {
        const label = $("vocabIdLabel");
        if (label) label.textContent = result.vocabulary_id;
      }
      toast(isNew ? "热词表已创建" : "热词表已保存", "ok");
      if (isNew) { ui.settings.vocabulary_id = result.vocabulary_id; renderVocab(false); }
    } catch (error) {
      toast(`保存热词表失败：${error.message}`, "error");
    }
  });
  $("vocabReloadBtn")?.addEventListener("click", loadVocabulary);
}
