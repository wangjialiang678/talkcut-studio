/* 专业剪辑师快捷键引擎与 ? 速查浮层：
   Space 播停 · J/K/L 倒放/停/加速穿梭 · [/] 上/下一接缝并自动 -1.2s 预卷试听
   X 切换选区/本句删留 · M 成片/原片 · ,/. 接缝 ±20ms (Shift ±100ms) · P 试听接缝 ±1.5s
   S 锁定金句 · E 就地改字 · Cmd/Ctrl+Z & Shift+Z 100 步撤销重做 · Cmd/Ctrl+F 或 / 检索 · ? 帮助 */
"use strict";

import { el, pb } from "./shared.js";
import { icon } from "./icons.js";
import { togglePlay, setMode, shuttleBackward, shuttleStop, shuttleForward } from "./player.js";
import { jumpSeam, auditionSeam, nudgeCurrentSeam } from "./trim.js";
import { toggleSelectionOrFocusedRow, openInlineEditorForFocused, toggleFocusedQuote, clearWordSelection } from "./rows.js";
import { undo, redo } from "./history.js";

function isTypingTarget(target) {
  if (!target) return false;
  const tag = target.tagName;
  return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || target.isContentEditable;
}

export function openShortcutsModal() {
  const modal = el.shortcutsModal;
  if (!modal) return;
  modal.hidden = false;
  modal.innerHTML = `
    <div class="shortcuts-card">
      <div class="shortcuts-head">
        <h3>剪辑台快捷键与工作流指南</h3>
        <button class="btn btn-icon btn-ghost" type="button" id="shortcutsCloseBtn" aria-label="关闭">${icon("x", 15)}</button>
      </div>
      <div class="shortcuts-grid">
        <div class="shortcuts-group">
          <h4>播放与穿梭</h4>
          <div class="shortcut-row"><span>播放 / 暂停</span><span class="shortcut-keys"><kbd>Space</kbd></span></div>
          <div class="shortcut-row"><span>倒放 / 暂停 / 加速穿梭</span><span class="shortcut-keys"><kbd>J</kbd><kbd>K</kbd><kbd>L</kbd></span></div>
          <div class="shortcut-row"><span>切换「成片 / 原片」监听</span><span class="shortcut-keys"><kbd>M</kbd></span></div>
        </div>
        <div class="shortcuts-group">
          <h4>接缝波形精修</h4>
          <div class="shortcut-row"><span>跳至上 / 下一接缝（-1.2s 预卷）</span><span class="shortcut-keys"><kbd>[</kbd><kbd>]</kbd></span></div>
          <div class="shortcut-row"><span>当前接缝微移 ±20ms</span><span class="shortcut-keys"><kbd>,</kbd><kbd>.</kbd></span></div>
          <div class="shortcut-row"><span>当前接缝大步移 ±100ms</span><span class="shortcut-keys"><kbd>⇧</kbd><kbd>,</kbd><kbd>.</kbd></span></div>
          <div class="shortcut-row"><span>试听当前聚焦接缝 ±1.5s</span><span class="shortcut-keys"><kbd>P</kbd></span></div>
        </div>
        <div class="shortcuts-group">
          <h4>纸面词句精剪</h4>
          <div class="shortcut-row"><span>删除 / 恢复选区或当前句</span><span class="shortcut-keys"><kbd>X</kbd></span></div>
          <div class="shortcut-row"><span>单手快剪 / 恢复单个词</span><span class="shortcut-keys"><kbd>⌥</kbd> + 单击词</span></div>
          <div class="shortcut-row"><span>跨词 / 跨句范围选区</span><span class="shortcut-keys">拖拽 或 <kbd>⇧</kbd> + 单击</span></div>
          <div class="shortcut-row"><span>锁定 / 取消金句</span><span class="shortcut-keys"><kbd>S</kbd></span></div>
          <div class="shortcut-row"><span>就地改写文字</span><span class="shortcut-keys"><kbd>E</kbd> 或双击词</span></div>
        </div>
        <div class="shortcuts-group">
          <h4>撤销、检索与视图</h4>
          <div class="shortcut-row"><span>撤销（100 步）</span><span class="shortcut-keys"><kbd>⌘</kbd><kbd>Z</kbd></span></div>
          <div class="shortcut-row"><span>重做</span><span class="shortcut-keys"><kbd>⇧</kbd><kbd>⌘</kbd><kbd>Z</kbd></span></div>
          <div class="shortcut-row"><span>全文检索文稿</span><span class="shortcut-keys"><kbd>⌘</kbd><kbd>F</kbd> 或 <kbd>/</kbd></span></div>
          <div class="shortcut-row"><span>打开 / 关闭快捷键表</span><span class="shortcut-keys"><kbd>?</kbd></span></div>
        </div>
      </div>
      <div class="shortcuts-workflow">
        <b>推荐三步节奏：</b>
        ① 右栏「AI 方案」生成多方案并自动折叠多遍重读 →
        ② 中栏像编辑文档一样划选删词、点 <b>[</b> / <b>]</b> 过一遍关键接缝并处理「语义反审」提示 →
        ③ 右栏「导出/封装」启用 48kHz 广电声学与自动回检，满意后一键移交 <b>video-polish</b> 包装。
      </div>
    </div>`;
  modal.querySelector("#shortcutsCloseBtn")?.addEventListener("click", closeShortcutsModal);
}

export function closeShortcutsModal() {
  if (el.shortcutsModal) el.shortcutsModal.hidden = true;
}

export function toggleShortcutsModal() {
  if (!el.shortcutsModal) return;
  if (el.shortcutsModal.hidden) openShortcutsModal();
  else closeShortcutsModal();
}

export function initShortcuts() {
  el.helpBtn?.addEventListener("click", toggleShortcutsModal);
  el.shortcutsModal?.addEventListener("click", (event) => {
    if (event.target === el.shortcutsModal) closeShortcutsModal();
  });
  el.undoBtn?.addEventListener("click", undo);
  el.redoBtn?.addEventListener("click", redo);

  document.addEventListener("keydown", (event) => {
    // 快捷键弹窗开启时按 Esc 或 ? 立即关闭
    if (el.shortcutsModal && !el.shortcutsModal.hidden) {
      if (event.key === "Escape" || event.key === "?") {
        event.preventDefault();
        closeShortcutsModal();
      }
      return;
    }

    const typing = isTypingTarget(event.target);
    const mod = event.metaKey || event.ctrlKey;

    // 全局 ? 快捷键速查（非输入态）
    if (!typing && (event.key === "?" || (event.shiftKey && event.code === "Slash"))) {
      event.preventDefault();
      toggleShortcutsModal();
      return;
    }

    // 编辑器不可见时放行
    if (el.editorView?.hidden) return;

    // Escape：退出选区 / 失焦输入框
    if (event.key === "Escape") {
      if (typing) { event.target.blur(); return; }
      clearWordSelection();
      document.querySelector(".q-popover")?.remove();
      document.querySelector(".inline-edit-popover")?.remove();
      return;
    }

    // Cmd/Ctrl+F 搜索聚焦（即使在编辑器内任何处都接管）
    if (mod && event.key.toLowerCase() === "f") {
      event.preventDefault();
      el.flowSearchInput?.focus();
      el.flowSearchInput?.select();
      return;
    }

    // 输入框内放行常规输入与原生撤销
    if (typing) return;

    // 100 步撤销 / 重做
    if (mod && event.key.toLowerCase() === "z") {
      event.preventDefault();
      if (event.shiftKey) redo();
      else undo();
      return;
    }
    if (mod && event.key.toLowerCase() === "y") {
      event.preventDefault();
      redo();
      return;
    }

    if (mod || event.altKey) return;

    switch (event.code) {
      case "Space":
        event.preventDefault();
        togglePlay();
        break;
      case "KeyJ":
        event.preventDefault();
        shuttleBackward();
        break;
      case "KeyK":
        event.preventDefault();
        shuttleStop();
        break;
      case "KeyL":
        event.preventDefault();
        shuttleForward();
        break;
      case "BracketLeft":
        event.preventDefault();
        jumpSeam(-1);
        break;
      case "BracketRight":
        event.preventDefault();
        jumpSeam(1);
        break;
      case "KeyP":
        event.preventDefault();
        auditionSeam();
        break;
      case "KeyX":
        event.preventDefault();
        toggleSelectionOrFocusedRow();
        break;
      case "KeyM":
        event.preventDefault();
        setMode(pb.mode === "edited" ? "source" : "edited");
        break;
      case "Comma":
        event.preventDefault();
        nudgeCurrentSeam(event.shiftKey ? -100 : -20);
        break;
      case "Period":
        event.preventDefault();
        nudgeCurrentSeam(event.shiftKey ? 100 : 20);
        break;
      case "KeyS":
        event.preventDefault();
        toggleFocusedQuote();
        break;
      case "KeyE":
        event.preventDefault();
        openInlineEditorForFocused();
        break;
      case "Slash":
        event.preventDefault();
        el.flowSearchInput?.focus();
        break;
      default:
        break;
    }
  });
}
