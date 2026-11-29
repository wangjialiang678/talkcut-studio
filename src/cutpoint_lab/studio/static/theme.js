/* 双主题切换器（Dark Studio 深暖炭黑 ↔ Light Editorial 暖象牙纸感），持久化于 localStorage["talkcut.theme"]。 */
"use strict";

import { icon } from "./icons.js";

const STORAGE_KEY = "talkcut.theme";

export function currentTheme() {
  return document.documentElement.dataset.theme === "light" ? "light" : "dark";
}

export function applyTheme(theme, persist = true) {
  const resolved = theme === "light" ? "light" : "dark";
  document.documentElement.dataset.theme = resolved;
  if (persist) {
    try { localStorage.setItem(STORAGE_KEY, resolved); } catch { /* 隐私模式忽略 */ }
  }
  syncThemeButton(resolved);
  document.dispatchEvent(new CustomEvent("theme-changed", { detail: { theme: resolved } }));
  return resolved;
}

export function toggleTheme() {
  return applyTheme(currentTheme() === "dark" ? "light" : "dark", true);
}

function syncThemeButton(theme) {
  const btn = document.getElementById("themeToggleBtn");
  if (!btn) return;
  const isDark = theme === "dark";
  btn.innerHTML = icon(isDark ? "sun" : "moon", 15);
  btn.title = isDark ? "切换至 Light Editorial 暖纸浅色主题" : "切换至 Dark Studio 深暖剪辑台主题";
  btn.setAttribute("aria-label", btn.title);
}

export function initTheme() {
  let stored = null;
  try { stored = localStorage.getItem(STORAGE_KEY); } catch { /* 忽略 */ }
  const initial = stored === "light" || stored === "dark" ? stored : "dark";
  applyTheme(initial, false);
  const btn = document.getElementById("themeToggleBtn");
  if (btn && !btn.dataset.themeBound) {
    btn.dataset.themeBound = "1";
    btn.addEventListener("click", () => toggleTheme());
  }
}
