/* 播放引擎：成片/原片双模式 + 1.0–1.5× 语速预览（保音高）+ J/K/L 穿梭 + 多段接缝试听。 */
"use strict";

import { el, pb, state, setStatus, fmtClock, fmtTimecode, markActive, toast } from "./shared.js";
import { icon } from "./icons.js";

const SPEED_OPTIONS = [1, 1.1, 1.15, 1.25, 1.5];

export function stopReverseShuttle() {
  if (pb.reverseTimer) {
    clearInterval(pb.reverseTimer);
    pb.reverseTimer = null;
  }
  if (pb.shuttleDir < 0) pb.shuttleDir = 0;
}

export function resetPlayback() {
  stopReverseShuttle();
  pb.audition = null;
  pb.ranges = [];
  pb.prefix = [];
  pb.editedTotal = 0;
  pb.rangeIndex = 0;
  pb.shuttleDir = 0;
  if (pb.raf) { cancelAnimationFrame(pb.raf); pb.raf = null; }
  renderProgressSeams();
}

export function setRanges(ranges) {
  pb.ranges = ranges || [];
  pb.prefix = [];
  let total = 0;
  for (const item of pb.ranges) {
    pb.prefix.push(total);
    total += Math.max(0, item.end_ms - item.start_ms);
  }
  pb.editedTotal = total;
  if (pb.rangeIndex >= pb.ranges.length) pb.rangeIndex = 0;
  renderProgressSeams();
  updateTransport();
}

function renderProgressSeams() {
  if (!el.progressSeams) return;
  el.progressSeams.innerHTML = "";
  if (!pb.editedTotal || pb.ranges.length <= 1) return;
  const frag = document.createDocumentFragment();
  for (let i = 1; i < pb.ranges.length; i += 1) {
    const pct = (pb.prefix[i] / pb.editedTotal) * 100;
    if (pct <= 0 || pct >= 100) continue;
    const tick = document.createElement("span");
    tick.className = "progress-seam-tick";
    tick.style.left = `${pct.toFixed(2)}%`;
    frag.appendChild(tick);
  }
  el.progressSeams.appendChild(frag);
}

export function rangeIndexForRaw(rawMs) {
  for (let i = 0; i < pb.ranges.length; i += 1) {
    if (rawMs >= pb.ranges[i].start_ms - 40 && rawMs <= pb.ranges[i].end_ms + 40) return i;
  }
  let best = -1;
  let bestGap = Infinity;
  for (let i = 0; i < pb.ranges.length; i += 1) {
    const gap = pb.ranges[i].start_ms - rawMs;
    if (gap >= 0 && gap < bestGap) { bestGap = gap; best = i; }
  }
  return best >= 0 ? best : 0;
}

export function segmentBaseId(rawId) {
  return String(rawId).split("#")[0];
}

export function rangeIndexForRow(row) {
  return pb.ranges.findIndex((item) => (item.source_segment_ids || []).some((id) => segmentBaseId(id) === row.id));
}

export function editedElapsed() {
  if (!pb.ranges.length) return 0;
  const current = pb.ranges[pb.rangeIndex];
  const rawMs = el.video.currentTime * 1000;
  const inRange = Math.min(Math.max(rawMs - current.start_ms, 0), current.end_ms - current.start_ms);
  return pb.prefix[pb.rangeIndex] + inRange;
}

export function seekEdited(editedMs) {
  if (!pb.ranges.length) return;
  editedMs = Math.min(Math.max(0, editedMs), Math.max(0, pb.editedTotal - 1));
  let index = pb.ranges.length - 1;
  for (let i = 0; i < pb.ranges.length; i += 1) {
    const length = pb.ranges[i].end_ms - pb.ranges[i].start_ms;
    if (editedMs < pb.prefix[i] + length) { index = i; break; }
  }
  pb.rangeIndex = index;
  el.video.currentTime = (pb.ranges[index].start_ms + (editedMs - pb.prefix[index])) / 1000;
}

/* 设置 1.0–1.5× 语速预览（浏览器原生保音高）并实时重算成片时长。 */
export function setPlaybackSpeed(speed, { announce = false } = {}) {
  const numeric = Math.min(2.0, Math.max(0.5, Number(speed) || 1.0));
  state.pacingSpeed = numeric <= 1.5 ? Number(numeric.toFixed(2)) : state.pacingSpeed;
  applyVideoRate(numeric);
  syncSpeedUi(state.pacingSpeed);
  updateTransport();
  document.dispatchEvent(new CustomEvent("pacing-speed-changed", { detail: { speed: state.pacingSpeed } }));
  if (announce) {
    const adjMs = Math.round(pb.editedTotal / state.pacingSpeed);
    toast(`语速预览 ${state.pacingSpeed}× · 预计成片 ${fmtClock(adjMs)}`, "info", 1800);
  }
}

function applyVideoRate(rate) {
  if (!el.video) return;
  el.video.playbackRate = rate;
  if ("preservesPitch" in el.video) el.video.preservesPitch = true;
  if ("webkitPreservesPitch" in el.video) el.video.webkitPreservesPitch = true;
  if ("mozPreservesPitch" in el.video) el.video.mozPreservesPitch = true;
}

function syncSpeedUi(speed) {
  const formatted = `${speed}×`;
  if (el.topbarSpeedBtn) {
    el.topbarSpeedBtn.textContent = formatted;
    el.topbarSpeedBtn.classList.toggle("is-accent", speed > 1.01);
  }
  if (el.speedControl) {
    el.speedControl.querySelectorAll(".speed-btn").forEach((btn) => {
      const val = Number(btn.dataset.speed);
      btn.classList.toggle("active", Math.abs(val - speed) < 0.01);
    });
  }
}

/* J / K / L 经典 NLE 穿梭控制 */
export function shuttleForward() {
  stopReverseShuttle();
  const next = pb.shuttleDir === 1 ? 1.5 : pb.shuttleDir === 1.5 ? 2.0 : 1.0;
  pb.shuttleDir = next;
  pb.audition = null;
  applyVideoRate(next === 1.0 ? state.pacingSpeed : next);
  if (el.video.paused) el.video.play();
  setStatus(`正放穿梭 ${next.toFixed(1)}×（按 K 暂停，J 倒放）。`);
}

export function shuttleStop() {
  stopReverseShuttle();
  pb.shuttleDir = 0;
  pb.audition = null;
  if (!el.video.paused) el.video.pause();
  applyVideoRate(state.pacingSpeed);
  updateTransport();
}

export function shuttleBackward() {
  if (!el.video.paused) el.video.pause();
  pb.audition = null;
  const nextDir = pb.shuttleDir === -1 ? -2 : -1;
  stopReverseShuttle();
  pb.shuttleDir = nextDir;
  const stepSec = Math.abs(nextDir) * 0.06;
  pb.reverseTimer = setInterval(() => {
    const nextTime = Math.max(0, el.video.currentTime - stepSec);
    el.video.currentTime = nextTime;
    syncActiveRow();
    updateTransport();
    if (nextTime <= 0.01) {
      shuttleStop();
      setStatus("已倒放至片头。");
    }
  }, 60);
  setStatus(`倒放穿梭 ${nextDir}×（按 K 暂停，L 正放）。`);
}

function tick() {
  pb.raf = null;
  if (el.video.paused) { updateTransport(); return; }
  const nowMs = el.video.currentTime * 1000;
  if (pb.audition) {
    const part = pb.audition.parts[pb.audition.index];
    if (nowMs >= part.endMs - 25) {
      if (pb.audition.index + 1 < pb.audition.parts.length) {
        pb.audition.index += 1;
        el.video.currentTime = pb.audition.parts[pb.audition.index].startMs / 1000;
      } else {
        el.video.pause();
        pb.audition = null;
        setStatus("试听结束。按空格继续播放成片。");
        updateTransport();
        document.dispatchEvent(new CustomEvent("playback-tick", { detail: { nowMs, audition: null } }));
        return;
      }
    }
  } else if (pb.mode === "edited" && pb.ranges.length) {
    const current = pb.ranges[pb.rangeIndex];
    if (nowMs < current.start_ms - 250 || nowMs > current.end_ms + 250) {
      pb.rangeIndex = rangeIndexForRaw(nowMs);
      const target = pb.ranges[pb.rangeIndex];
      if (nowMs < target.start_ms - 40 || nowMs > target.end_ms + 40) {
        el.video.currentTime = target.start_ms / 1000;
      }
    } else if (nowMs >= current.end_ms - 45) {
      if (pb.rangeIndex + 1 >= pb.ranges.length) {
        el.video.pause();
        setStatus("成片播放完毕。");
        updateTransport();
        return;
      }
      pb.rangeIndex += 1;
      el.video.currentTime = pb.ranges[pb.rangeIndex].start_ms / 1000;
    }
  }
  syncActiveRow();
  updateTransport();
  document.dispatchEvent(new CustomEvent("playback-tick", { detail: { nowMs, audition: pb.audition } }));
  pb.raf = requestAnimationFrame(tick);
}

let lastPlayingTokEl = null;

export function syncActiveRow() {
  const nowMs = el.video.currentTime * 1000;
  const row = state.rows.find((item) => nowMs >= item.start_ms && nowMs <= item.end_ms);
  if (row) {
    markActive(row.id, !el.video.paused);
    if (row.tokens && row.tokens.length && el.rows) {
      const ti = row.tokens.findIndex((tok) => nowMs >= tok.start_ms - 30 && nowMs <= tok.end_ms + 30);
      if (ti >= 0) {
        const tokNode = el.rows.querySelector(
          `.tok[data-seg="${CSS.escape(row.id)}"][data-ti="${ti}"]`
        );
        if (tokNode !== lastPlayingTokEl) {
          if (lastPlayingTokEl) lastPlayingTokEl.classList.remove("is-playing");
          if (tokNode) tokNode.classList.add("is-playing");
          lastPlayingTokEl = tokNode || null;
        }
      }
    }
  }
}

export function updateTransport() {
  const playing = !el.video.paused && !el.video.ended;
  if (el.playBtn) {
    el.playBtn.innerHTML = icon(playing ? "pause" : "play", 14);
  }
  let elapsed;
  let total;
  if (pb.mode === "edited" && !pb.audition) {
    elapsed = editedElapsed();
    total = pb.editedTotal;
  } else {
    elapsed = el.video.currentTime * 1000;
    total = state.sourceDurationMs || (el.video.duration || 0) * 1000;
  }
  const speed = state.pacingSpeed || 1;
  const displayElapsed = pb.mode === "edited" && !pb.audition ? elapsed / speed : elapsed;
  const displayTotal = pb.mode === "edited" && !pb.audition ? total / speed : total;
  if (el.timeLabel) {
    el.timeLabel.textContent = `${fmtTimecode(displayElapsed)} / ${fmtTimecode(displayTotal)}`;
  }
  if (el.progressFill) {
    el.progressFill.style.width = total ? `${Math.min(100, (elapsed / total) * 100)}%` : "0";
  }
}

export function togglePlay() {
  stopReverseShuttle();
  if (!el.video.paused) {
    el.video.pause();
    pb.shuttleDir = 0;
    return;
  }
  pb.audition = null;
  pb.shuttleDir = 1;
  applyVideoRate(state.pacingSpeed);
  if (pb.mode === "edited") {
    if (!pb.ranges.length) { setStatus("没有保留片段可播放，请先勾选句子。", "warn"); return; }
    if (editedElapsed() >= pb.editedTotal - 60) {
      seekEdited(0);
    } else {
      const nowMs = el.video.currentTime * 1000;
      pb.rangeIndex = rangeIndexForRaw(nowMs);
      const target = pb.ranges[pb.rangeIndex];
      if (nowMs < target.start_ms - 40 || nowMs > target.end_ms + 40) {
        el.video.currentTime = target.start_ms / 1000;
      }
    }
  }
  el.video.play();
}

export function setMode(mode) {
  if (pb.mode === mode) return;
  stopReverseShuttle();
  pb.mode = mode;
  pb.audition = null;
  el.modeToggle?.querySelectorAll(".mode-btn").forEach((button) => {
    button.classList.toggle("active", button.dataset.mode === mode);
  });
  if (mode === "edited" && pb.ranges.length) {
    pb.rangeIndex = rangeIndexForRaw(el.video.currentTime * 1000);
    const target = pb.ranges[pb.rangeIndex];
    const nowMs = el.video.currentTime * 1000;
    if (nowMs < target.start_ms - 40 || nowMs > target.end_ms + 40) {
      el.video.currentTime = target.start_ms / 1000;
    }
  }
  updateTransport();
  setStatus(mode === "edited" ? "成片模式：只播放保留内容。" : "原片模式：完整播放原始素材。");
}

export function auditionParts(parts, message, meta = null) {
  stopReverseShuttle();
  const valid = (parts || []).filter((part) => part.endMs > part.startMs);
  if (!valid.length) return;
  applyVideoRate(state.pacingSpeed);
  pb.audition = { parts: valid, index: 0, meta };
  el.video.currentTime = valid[0].startMs / 1000;
  el.video.play();
  if (message) setStatus(message);
}

export function auditionRange(startMs, endMs, message) {
  auditionParts([{ startMs, endMs }], message);
}

function progressSeek(event) {
  const rect = el.progressBar.getBoundingClientRect();
  const ratio = Math.min(1, Math.max(0, (event.clientX - rect.left) / rect.width));
  stopReverseShuttle();
  pb.audition = null;
  if (pb.mode === "edited") {
    seekEdited(ratio * pb.editedTotal);
  } else {
    el.video.currentTime = (ratio * (state.sourceDurationMs || 0)) / 1000;
  }
  updateTransport();
}

el.playBtn?.addEventListener("click", togglePlay);
el.video?.addEventListener("click", togglePlay);
el.video?.addEventListener("play", () => { if (!pb.raf) pb.raf = requestAnimationFrame(tick); updateTransport(); });
el.video?.addEventListener("pause", () => { if (pb.raf) { cancelAnimationFrame(pb.raf); pb.raf = null; } updateTransport(); });
el.video?.addEventListener("timeupdate", () => { if (el.video.paused) { syncActiveRow(); updateTransport(); } });
el.progressBar?.addEventListener("pointerdown", (event) => {
  progressSeek(event);
  const move = (e) => progressSeek(e);
  const up = () => { window.removeEventListener("pointermove", move); window.removeEventListener("pointerup", up); };
  window.addEventListener("pointermove", move);
  window.addEventListener("pointerup", up);
});
el.modeToggle?.addEventListener("click", (event) => {
  const button = event.target.closest(".mode-btn");
  if (button) setMode(button.dataset.mode);
});
el.speedControl?.addEventListener("click", (event) => {
  const button = event.target.closest(".speed-btn");
  if (button) setPlaybackSpeed(Number(button.dataset.speed), { announce: true });
});
el.topbarSpeedBtn?.addEventListener("click", () => {
  const idx = SPEED_OPTIONS.findIndex((v) => Math.abs(v - state.pacingSpeed) < 0.01);
  const next = SPEED_OPTIONS[(idx + 1) % SPEED_OPTIONS.length];
  setPlaybackSpeed(next, { announce: true });
});
