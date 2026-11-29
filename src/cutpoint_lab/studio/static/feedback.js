import { api, el, postJson } from "./shared.js";

const SECTION_KEYS = ["product", "system", "toolchain", "service", "configuration", "recent_errors"];
let frozenSnapshot = null;
let submitting = false;

function deepFreeze(value) {
  if (!value || typeof value !== "object" || Object.isFrozen(value)) return value;
  Object.freeze(value);
  Object.values(value).forEach(deepFreeze);
  return value;
}

function selectedSections() {
  return Array.from(
    el.feedbackDialog.querySelectorAll('.diagnostic-options input[type="checkbox"]:checked')
  ).map((input) => input.value);
}

function previewValue() {
  if (!frozenSnapshot) return { status: "正在生成诊断包…" };
  const selected = selectedSections();
  if (!selected.length) return {};
  const selectedSet = new Set(selected);
  const preview = {
    schema: frozenSnapshot.schema,
    generated_at: frozenSnapshot.generated_at,
  };
  SECTION_KEYS.forEach((key) => {
    if (selectedSet.has(key) && Object.prototype.hasOwnProperty.call(frozenSnapshot, key)) {
      preview[key] = frozenSnapshot[key];
    }
  });
  preview.privacy = frozenSnapshot.privacy;
  return preview;
}

function renderPreview() {
  el.diagnosticPreview.textContent = JSON.stringify(previewValue(), null, 2);
}

async function openFeedback(event) {
  event?.preventDefault();
  el.feedbackForm.reset();
  el.feedbackStatus.textContent = "";
  el.feedbackSubmitBtn.disabled = true;
  frozenSnapshot = null;
  renderPreview();
  el.feedbackDialog.showModal();
  try {
    const payload = await api("/api/diagnostics");
    frozenSnapshot = deepFreeze(JSON.parse(JSON.stringify(payload)));
    renderPreview();
    el.feedbackSubmitBtn.disabled = false;
  } catch (error) {
    el.feedbackStatus.textContent = `诊断包生成失败：${error.message}`;
  }
}

function closeFeedback() {
  if (submitting) return;
  el.feedbackDialog.close();
}

function safeTicketUrl(value) {
  if (typeof value !== "string") return null;
  try {
    const url = new URL(value);
    return ["http:", "https:"].includes(url.protocol) && url.host ? value : null;
  } catch {
    return null;
  }
}

el.feedbackLink.addEventListener("click", openFeedback);
el.feedbackCloseBtn.addEventListener("click", closeFeedback);
el.feedbackCancelBtn.addEventListener("click", closeFeedback);
el.feedbackDialog
  .querySelectorAll('.diagnostic-options input[type="checkbox"]')
  .forEach((input) => input.addEventListener("change", renderPreview));

el.feedbackForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!frozenSnapshot) {
    el.feedbackStatus.textContent = "诊断包尚未生成，请稍后重试。";
    return;
  }
  if (!el.feedbackTitle.value.trim()) {
    el.feedbackStatus.textContent = "请填写反馈标题。";
    el.feedbackTitle.focus();
    return;
  }
  submitting = true;
  el.feedbackSubmitBtn.disabled = true;
  el.feedbackStatus.textContent = "正在提交…";
  try {
    const result = await postJson("/api/feedback/submit", {
      type: el.feedbackType.value,
      title: el.feedbackTitle.value.trim(),
      body: el.feedbackBody.value.trim(),
      contact: el.feedbackContact.value.trim(),
      diagnostic_snapshot: frozenSnapshot,
      diagnostic_sections: selectedSections(),
    });
    el.feedbackStatus.replaceChildren();
    el.feedbackStatus.append(document.createTextNode(`已提交，工单 ${result.ticketId || ""}。`));
    const ticketUrl = safeTicketUrl(result.ticketUrl);
    if (ticketUrl) {
      const link = document.createElement("a");
      link.href = ticketUrl;
      link.target = "_blank";
      link.rel = "noopener";
      link.textContent = "打开工单跟进页";
      el.feedbackStatus.append(" ", link);
    }
    el.feedbackForm.reset();
    renderPreview();
  } catch (error) {
    el.feedbackStatus.textContent = `提交失败：${error.message}`;
  } finally {
    submitting = false;
    el.feedbackSubmitBtn.disabled = !frozenSnapshot;
  }
});
