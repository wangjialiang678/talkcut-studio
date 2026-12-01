/* 云端 / 本地双模 ASR 切换、本机引擎探测与独立缓存命名空间重转写（零 PyTorch）。 */
"use strict";

import { el, state, escapeHtml, postJson, putJson, tryApi, toast, activateInspectorTab } from "./shared.js";
import { icon } from "./icons.js";

const LOCAL_MODELS = [
  { id: "0.6b-8bit", label: "Qwen3-ASR 0.6B · 8-bit（推荐 · ~1.4GB）" },
  { id: "0.6b-4bit", label: "Qwen3-ASR 0.6B · 4-bit（轻量快速）" },
  { id: "1.7b-4bit", label: "Qwen3-ASR 1.7B · 4-bit（高精识别）" },
  { id: "1.7b-8bit", label: "Qwen3-ASR 1.7B · 8-bit（最高精度）" },
];

const DEFAULT_ASR = {
  config: {
    mode: "cloud",
    local_engine: "auto",
    local_model: "0.6b-8bit",
    diarize: true,
    cloud_model: "qwen-audio-3.1-asr-flash-filetrans",
  },
  capabilities: {
    platform: "darwin",
    arch: "arm64",
    mlx_supported: true,
    sherpa_supported: true,
    uv_installed: true,
    cached_models: [],
    hf_mirror_enabled: true,
    cloud_key_ready: false,
  },
  backendReady: false,
};

export async function loadAsrSettings() {
  const payload = await tryApi("/api/settings/asr");
  if (payload && payload.config) {
    state.asrSettings = {
      config: { ...DEFAULT_ASR.config, ...payload.config },
      capabilities: { ...DEFAULT_ASR.capabilities, ...(payload.capabilities || {}) },
      backendReady: true,
    };
  } else {
    // 兼容旧后端：退回读取 /api/settings 探测 DashScope Key 状态
    const legacy = await tryApi("/api/settings");
    const keyReady = Boolean(legacy?.dashscope_key?.masked && legacy?.dashscope_key?.source !== "missing");
    state.asrSettings = {
      config: { ...DEFAULT_ASR.config },
      capabilities: { ...DEFAULT_ASR.capabilities, cloud_key_ready: keyReady },
      backendReady: false,
    };
  }
  updateTopbarAsrBadge();
  renderAsrPanel();
}

export function updateTopbarAsrBadge() {
  const btn = el.asrStatusBtn;
  if (!btn) return;
  const projectAsr = state.project?.asr || {};
  const cfg = state.asrSettings?.config || DEFAULT_ASR.config;
  const caps = state.asrSettings?.capabilities || DEFAULT_ASR.capabilities;
  const effectiveMode = projectAsr.mode || cfg.mode || "cloud";

  let text = "Cloud · Qwen-ASR 3.1";
  let dotCls = "dot-ok";
  if (effectiveMode === "local") {
    const eng = projectAsr.engine || cfg.local_engine || "auto";
    const engLabel = eng === "sherpa-paraformer" ? "Sherpa" : "MLX";
    text = `Local · ${engLabel} ${projectAsr.model || cfg.local_model || "0.6b"}`;
    dotCls = "dot-accent";
  } else if (effectiveMode === "auto") {
    text = caps.cloud_key_ready ? "Auto · Cloud" : "Auto · Local";
    dotCls = caps.cloud_key_ready ? "dot-ok" : "dot-accent";
  } else if (!caps.cloud_key_ready) {
    text = "Cloud · 未配 Key";
    dotCls = "dot-warn";
  }
  btn.innerHTML = `<span class="status-dot ${dotCls}"></span><span class="telemetry-label">${escapeHtml(text)}</span>`;
}

export function renderAsrPanel() {
  const host = el.asrPanelSection;
  if (!host) return;
  const asr = state.asrSettings || DEFAULT_ASR;
  const cfg = asr.config;
  const caps = asr.capabilities;
  const mlxOk = caps.mlx_supported !== false;
  const cachedSet = new Set(caps.cached_models || []);
  const needLocalGuide = !caps.cloud_key_ready && cfg.mode === "cloud";

  const modelOptions = LOCAL_MODELS.map((m) => {
    const cached = cachedSet.has(m.id) ? " [已缓存]" : "";
    return `<option value="${m.id}" ${cfg.local_model === m.id ? "selected" : ""}>${escapeHtml(m.label + cached)}</option>`;
  }).join("");

  host.innerHTML = `
    <div class="ai-card">
      <h4>
        <span>${icon(cfg.mode === "local" ? "cpu" : "cloud", 14)} 双模语音转写引擎</span>
        <span class="badge ${cfg.mode === "local" ? "badge-accent" : caps.cloud_key_ready ? "badge-ok" : "badge-warn"}">
          ${cfg.mode === "local" ? "本地离线" : cfg.mode === "auto" ? "自动回落" : caps.cloud_key_ready ? "云端就绪" : "待配 Key"}
        </span>
      </h4>

      <div class="seg-control" id="asrModeSeg">
        <button type="button" data-mode="cloud" class="${cfg.mode === "cloud" ? "active" : ""}">云端默认</button>
        <button type="button" data-mode="local" class="${cfg.mode === "local" ? "active" : ""}">本地离线</button>
        <button type="button" data-mode="auto" class="${cfg.mode === "auto" ? "active" : ""}">自动回落</button>
      </div>

      ${needLocalGuide ? `
        <div class="ai-warning" style="margin-top:8px">
          未检测到 DashScope API Key。可在下方填写 Key，或直接切换至<b>本地离线模式</b>（零 PyTorch · 断网可用）。
          <div style="margin-top:6px">
            <button class="btn btn-sm btn-primary" type="button" id="asrQuickLocalBtn">一键切至本地离线</button>
          </div>
        </div>` : ""}

      ${cfg.mode !== "local" ? `
        <div class="meta" style="margin-top:6px">
          云端主力模型：<b class="tc">${escapeHtml(cfg.cloud_model || "qwen-audio-3.1-asr-flash-filetrans")}</b><br>
          Key 状态：${caps.cloud_key_ready ? "已配置且可用" : "未配置（请在下方配置或切本地模式）"}
        </div>` : ""}

      ${cfg.mode !== "cloud" ? `
        <div class="form-row">
          <span>本地引擎</span>
          <select id="asrLocalEngineSel" class="field-select" style="width:62%;margin-top:0">
            <option value="auto" ${cfg.local_engine === "auto" ? "selected" : ""}>自动（Apple Silicon 优先 MLX）</option>
            <option value="mlx-qwen3" ${cfg.local_engine === "mlx-qwen3" ? "selected" : ""} ${mlxOk ? "" : "disabled"}>mlx-qwen3${mlxOk ? "" : "（需 arm64）"}</option>
            <option value="sherpa-paraformer" ${cfg.local_engine === "sherpa-paraformer" ? "selected" : ""}>sherpa-paraformer（全平台）</option>
          </select>
        </div>
        <div class="form-row">
          <span>模型档位</span>
          <select id="asrLocalModelSel" class="field-select" style="width:62%;margin-top:0">${modelOptions}</select>
        </div>
        <label class="trim-auto" style="margin-top:6px">
          <input type="checkbox" id="asrDiarizeCheck" ${cfg.diarize !== false ? "checked" : ""}>
          <span>开启本地说话人分离（CAM++ ONNX）</span>
        </label>
        <div class="meta" style="margin-top:6px">
          架构 <span class="tc">${escapeHtml(caps.platform || "")}/${escapeHtml(caps.arch || "")}</span> · 镜像加速已启用 · 零 PyTorch 隔离运行
        </div>` : ""}

      <div class="prompt-actions">
        <button class="btn btn-sm btn-primary" type="button" id="asrSavePolicyBtn">保存为默认策略</button>
        ${state.projectId ? `<button class="btn btn-sm" type="button" id="asrRetranscribeBtn">${icon("refresh", 12)}用当前模式重转写本片</button>` : ""}
      </div>
      <div class="settings-note" id="asrPanelNote"></div>
    </div>`;

  host.querySelectorAll("#asrModeSeg button").forEach((btn) => {
    btn.addEventListener("click", () => {
      cfg.mode = btn.dataset.mode;
      updateTopbarAsrBadge();
      renderAsrPanel();
    });
  });
  host.querySelector("#asrQuickLocalBtn")?.addEventListener("click", () => {
    cfg.mode = "local";
    updateTopbarAsrBadge();
    renderAsrPanel();
    toast("已切换为本地离线 ASR 预览，点击「保存为默认策略」持久化", "info");
  });
  host.querySelector("#asrLocalEngineSel")?.addEventListener("change", (ev) => {
    cfg.local_engine = ev.target.value;
    updateTopbarAsrBadge();
  });
  host.querySelector("#asrLocalModelSel")?.addEventListener("change", (ev) => {
    cfg.local_model = ev.target.value;
    updateTopbarAsrBadge();
  });
  host.querySelector("#asrDiarizeCheck")?.addEventListener("change", (ev) => {
    cfg.diarize = ev.target.checked;
  });

  host.querySelector("#asrSavePolicyBtn")?.addEventListener("click", async () => {
    const note = host.querySelector("#asrPanelNote");
    if (note) note.textContent = "正在保存 ASR 策略…";
    try {
      const res = await putJson("/api/settings/asr", {
        mode: cfg.mode,
        local_engine: cfg.local_engine,
        local_model: cfg.local_model,
        diarize: cfg.diarize !== false,
      });
      if (res?.config) state.asrSettings.config = { ...cfg, ...res.config };
      updateTopbarAsrBadge();
      if (note) note.textContent = "已保存默认 ASR 策略。";
      toast("ASR 策略已保存", "ok");
    } catch (err) {
      if (note) note.textContent = /404|not found/i.test(err.message)
        ? "当前后端尚未提供 /api/settings/asr，策略仅在当前界面生效。"
        : `保存失败：${err.message}`;
    }
  });

  host.querySelector("#asrRetranscribeBtn")?.addEventListener("click", async () => {
    if (!state.projectId) return;
    if (!confirm(`确认用「${cfg.mode === "local" ? `本地 ${cfg.local_engine}/${cfg.local_model}` : "云端 Qwen3"}」重新转写本片？缓存将写入独立命名空间。`)) return;
    const targetProject = state.projectId;
    const targetCut = state.cutName || "default";
    const note = host.querySelector("#asrPanelNote");
    if (note) note.textContent = "正在启动重转写…";
    try {
      await postJson(`/api/projects/${encodeURIComponent(targetProject)}/retranscribe`, {
        asr_mode: cfg.mode,
        local_engine: cfg.local_engine,
        local_model: cfg.local_model,
        diarize: cfg.diarize !== false,
      });
      toast("重转写任务已启动，正在切换至流水线进度", "ok");
      const projectsMod = await import("./projects.js");
      await projectsMod.selectProject(targetProject, targetCut);
    } catch (err) {
      if (note) note.textContent = `重转写启动失败：${err.message}`;
    }
  });
}

el.asrStatusBtn?.addEventListener("click", () => {
  activateInspectorTab("settings");
  loadAsrSettings();
});
