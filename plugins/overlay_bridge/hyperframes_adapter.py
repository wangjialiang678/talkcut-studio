from __future__ import annotations

import base64
import hashlib
import http.client
import json
import math
import os
import shutil
import socket
import struct
import subprocess
import tempfile
import time
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any


class HyperFramesUnavailableError(RuntimeError):
    """本机既无 hyperframes CLI 也无可用 Chrome/Chromium + FFmpeg 时抛出（映射至退出码 10）。"""

    exit_code = 10
    code = "HYPERFRAMES_UNAVAILABLE"


def solve_spring_py(
    t_sec: float,
    *,
    damping: float = 14.0,
    stiffness: float = 220.0,
    mass: float = 0.9,
) -> float:
    """二阶阻尼弹簧微分方程解析解（与 Remotion spring() 一致，误差 < 0.002）。"""

    if t_sec <= 0.0:
        return 0.0
    m = max(0.05, float(mass))
    k = max(1.0, float(stiffness))
    c = max(0.1, float(damping))

    omega0 = math.sqrt(k / m)
    zeta = c / (2.0 * math.sqrt(k * m))

    if zeta < 1.0:
        omega_d = omega0 * math.sqrt(1.0 - zeta * zeta)
        envelope = math.exp(-zeta * omega0 * t_sec)
        val = 1.0 - envelope * (
            math.cos(omega_d * t_sec) + (zeta * omega0 / omega_d) * math.sin(omega_d * t_sec)
        )
    elif abs(zeta - 1.0) < 1e-6:
        envelope = math.exp(-omega0 * t_sec)
        val = 1.0 - envelope * (1.0 + omega0 * t_sec)
    else:
        s_term = math.sqrt(zeta * zeta - 1.0)
        r1 = -omega0 * (zeta - s_term)
        r2 = -omega0 * (zeta + s_term)
        c1 = r2 / (r2 - r1)
        c2 = -r1 / (r2 - r1)
        val = 1.0 - (c1 * math.exp(r1 * t_sec) + c2 * math.exp(r2 * t_sec))

    if abs(1.0 - val) < 1e-4 and t_sec > 0.35:
        return 1.0
    return val


def find_hyperframes_cli() -> list[str] | None:
    """探测本机是否已安装官方 hyperframes CLI。"""

    env_bin = os.environ.get("HYPERFRAMES_BIN", "").strip()
    if env_bin and Path(env_bin).expanduser().is_file():
        return [str(Path(env_bin).expanduser())]
    hf_bin = shutil.which("hyperframes")
    if hf_bin:
        return [hf_bin]
    return None


def find_chrome_binary() -> str | None:
    """跨平台探测本机 Chrome / Chromium / chrome-headless-shell（绝不硬编码个人绝对路径）。"""

    env_chrome = os.environ.get("TALKCUT_CHROME_BIN") or os.environ.get("CHROME_BIN") or ""
    if env_chrome.strip() and Path(env_chrome.strip()).expanduser().is_file():
        return str(Path(env_chrome.strip()).expanduser())

    candidates = [
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
    ]
    for cand in candidates:
        if Path(cand).is_file():
            return cand

    for name in ("google-chrome", "chromium", "chromium-browser", "chrome-headless-shell"):
        found = shutil.which(name)
        if found:
            return found

    # 探测 ~/.cache/puppeteer 下的 chrome-headless-shell
    pup_root = Path.home() / ".cache" / "puppeteer" / "chrome-headless-shell"
    if pup_root.is_dir():
        for exe in sorted(pup_root.rglob("chrome-headless-shell"), reverse=True):
            if exe.is_file() and os.access(exe, os.X_OK):
                return str(exe)
    return None


def _load_optional_local_gsap(gsap_js_path: str | Path | None = None) -> str:
    """按需内联本地 GSAP（若存在 vendor/gsap.min.js），严禁引入任何外网 CDN。"""

    candidates: list[Path] = []
    if gsap_js_path is not None:
        candidates.append(Path(gsap_js_path))
    candidates.append(Path(__file__).resolve().parent / "assets" / "vendor" / "gsap.min.js")
    for p in candidates:
        if p.is_file():
            try:
                return p.read_text(encoding="utf-8")
            except OSError:
                pass
    return ""


# 100% 自研离线确定性 GSAP 兼容时间轴 + Remotion 同构二阶弹簧求解器 + 全部 12 类透明动效渲染器
_HYPERFRAMES_RUNTIME_JS = r"""
(function () {
  "use strict";

  const CFG = window.__HF_CONFIG__;
  const STAGE = document.getElementById("stage");
  const CANVAS = CFG.canvas;
  const THEME = CFG.theme_tokens || {};
  const EVENTS = CFG.events || [];
  const FPS = Number(CANVAS.fps || 30);
  const DURATION_S = Math.max(0.05, Number(CFG.duration_ms || 1000) / 1000.0);

  // 若未内联外部 GSAP，提供轻量零依赖 GSAP-compatible timeline 接口（Apache-2.0 自研）
  if (typeof window.gsap === "undefined") {
    window.gsap = {
      version: "talkcut-hf-gsap-compat-1.0",
      timeline: function (opts) {
        const callbacks = [];
        let curTime = 0;
        return {
          paused: !!(opts && opts.paused),
          add: function (fn) { callbacks.push(fn); return this; },
          time: function (tSec) {
            if (typeof tSec === "number") {
              curTime = tSec;
              for (let i = 0; i < callbacks.length; i++) callbacks[i](curTime);
            }
            return curTime;
          }
        };
      }
    };
  }

  function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }
  function lerp(a, b, t) { return a + (b - a) * t; }
  function easeOutCubic(t) { const u = 1 - clamp(t, 0, 1); return 1 - u * u * u; }
  function easeOutQuint(t) { const u = 1 - clamp(t, 0, 1); return 1 - Math.pow(u, 5); }

  // 解析二阶阻尼弹簧（与 Remotion spring() 一致，误差 < 0.002）
  function solveSpring(tSec, cfg) {
    if (tSec <= 0) return 0;
    const m = Math.max(0.05, Number((cfg && cfg.mass) || 0.9));
    const k = Math.max(1.0, Number((cfg && cfg.stiffness) || 220));
    const c = Math.max(0.1, Number((cfg && cfg.damping) || 14));
    const w0 = Math.sqrt(k / m);
    const zeta = c / (2 * Math.sqrt(k * m));
    let val;
    if (zeta < 1.0) {
      const wd = w0 * Math.sqrt(1 - zeta * zeta);
      const env = Math.exp(-zeta * w0 * tSec);
      val = 1 - env * (Math.cos(wd * tSec) + (zeta * w0 / wd) * Math.sin(wd * tSec));
    } else if (Math.abs(zeta - 1.0) < 1e-6) {
      val = 1 - Math.exp(-w0 * tSec) * (1 + w0 * tSec);
    } else {
      const s = Math.sqrt(zeta * zeta - 1);
      const r1 = -w0 * (zeta - s);
      const r2 = -w0 * (zeta + s);
      const c1 = r2 / (r2 - r1);
      const c2 = -r1 / (r2 - r1);
      val = 1 - (c1 * Math.exp(r1 * tSec) + c2 * Math.exp(r2 * tSec));
    }
    return (Math.abs(1 - val) < 1e-4 && tSec > 0.35) ? 1.0 : val;
  }

  function resolveCoord(val, total, fallback) {
    if (val === null || val === undefined) return fallback;
    if (typeof val === "number") return val;
    const s = String(val).trim().toLowerCase();
    if (s === "center") return total / 2;
    if (s.endsWith("%")) return (parseFloat(s) / 100) * total;
    const n = parseFloat(s);
    return isNaN(n) ? fallback : n;
  }

  function escapeHtml(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function formatNumber(val, decimals) {
    const d = Math.max(0, Number(decimals || 0));
    return Number(val).toLocaleString("en-US", {
      minimumFractionDigits: d,
      maximumFractionDigits: d
    });
  }

  function anchorTransform(anchor) {
    if (anchor === "topLeft") return "translate(0, 0)";
    if (anchor === "bottomCenter") return "translate(-50%, -100%)";
    return "translate(-50%, -50%)";
  }

  function calcFadeOut(localS, durS, outMs) {
    const outS = Math.max(0.04, Number(outMs || 120) / 1000);
    if (localS >= durS - outS) {
      return clamp((durS - localS) / outS, 0, 1);
    }
    return 1.0;
  }

  // ===== 构造全部 12 类 Alpha 特效 DOM 控制器 =====
  const controllers = [];

  function makeLayerWrapper(ev) {
    const el = document.createElement("div");
    el.className = "hf-layer hf-kind-" + ev.kind;
    el.dataset.eventId = ev.event_id;
    el.dataset.kind = ev.kind;
    const pos = ev.position || {};
    const anchor = pos.anchor || "center";
    const x = resolveCoord(pos.x, CANVAS.width, CANVAS.width / 2);
    const y = resolveCoord(pos.y, CANVAS.height, CANVAS.height / 2);
    el.style.position = "absolute";
    el.style.left = x + "px";
    el.style.top = y + "px";
    el.style.zIndex = String(ev.z_index || 20);
    el.style.transformOrigin = "center center";
    el.style.display = "none";
    el.dataset.baseTransform = anchorTransform(anchor);
    if (ev.size && ev.size.width) {
      el.style.maxWidth = (typeof ev.size.width === "number" ? ev.size.width + "px" : String(ev.size.width));
    }
    STAGE.appendChild(el);
    return el;
  }

  function buildPopIn(ev) {
    const el = makeLayerWrapper(ev);
    const p = ev.payload || {};
    const st = ev.style || {};
    const fs = Number(st.font_size || p.font_size || (CANVAS.height >= CANVAS.width ? 66 : 56));
    const accent = st.accent_color || p.accent_color || THEME.accent || "#F5C542";
    const color = st.color || p.color || "#FFFFFF";
    const strokeW = Number(st.stroke_width != null ? st.stroke_width : 10);
    const strokeCol = st.stroke_color || "#0A0D24";
    const text = String(p.text || "");
    const highlights = Array.isArray(p.highlights) ? p.highlights : [];

    // 切分文本为普通/高亮 span 以便高亮词独立弹跳
    let html = escapeHtml(text);
    const hlTerms = highlights.map(function (h) {
      return typeof h === "string" ? { text: h, color: accent } : { text: String(h.text || ""), color: h.color || accent };
    }).filter(function (h) { return h.text.length > 0; });

    hlTerms.forEach(function (h) {
      const esc = escapeHtml(h.text);
      html = html.replace(
        esc,
        '<span class="hf-pop-hl" style="color:' + escapeHtml(h.color) + ';display:inline-block;">' + esc + "</span>"
      );
    });

    el.innerHTML =
      '<div class="hf-popin-box" style="' +
      "font-size:" + fs + "px;font-weight:900;line-height:1.25;text-align:center;color:" + escapeHtml(color) + ";" +
      "-webkit-text-stroke:" + strokeW + "px " + escapeHtml(strokeCol) + ";paint-order:stroke fill;" +
      'text-shadow:0 6px 14px rgba(0,0,0,0.45);max-width:780px;word-break:keep-all;">' + html + "</div>";

    const hlSpans = el.querySelectorAll(".hf-pop-hl");
    const s0 = ev.start_ms / 1000;
    const e0 = ev.end_ms / 1000;
    const dur = Math.max(0.05, e0 - s0);
    const baseT = el.dataset.baseTransform;

    return function (t) {
      if (t < s0 || t >= e0) { el.style.display = "none"; return; }
      const local = t - s0;
      el.style.display = "block";
      const sp = solveSpring(local, { damping: 12, stiffness: 240, mass: 0.8 });
      const scale = lerp(0.86, 1.0, sp);
      const fadeIn = clamp(local / 0.067, 0, 1);
      const fadeOut = calcFadeOut(local, dur, 80);
      el.style.opacity = String(fadeIn * fadeOut);
      el.style.transform = baseT + " scale(" + scale.toFixed(4) + ")";
      // 关键词内联弹出 1.0 -> 1.12 -> 1.06
      let hlScale = 1.06;
      if (local < 0.167) hlScale = lerp(1.0, 1.12, easeOutCubic(local / 0.167));
      else if (local < 0.300) hlScale = lerp(1.12, 1.06, easeOutCubic((local - 0.167) / 0.133));
      for (let i = 0; i < hlSpans.length; i++) {
        hlSpans[i].style.transform = "scale(" + hlScale.toFixed(4) + ")";
      }
    };
  }

  function buildWordKaraoke(ev) {
    const el = makeLayerWrapper(ev);
    const p = ev.payload || {};
    const st = ev.style || {};
    const fs = Number(st.font_size || (CANVAS.height >= CANVAS.width ? 62 : 52));
    const mode = String(p.style || "glow");
    const activeCol = p.active_color || st.accent_color || THEME.accent || "#F5C542";
    const inactiveCol = p.inactive_color || "rgba(255,255,255,0.58)";
    const activeScale = Number(p.active_scale || 1.13);
    const tokens = Array.isArray(p.tokens) ? p.tokens : [];

    const container = document.createElement("div");
    container.style.cssText =
      "position:relative;display:inline-flex;flex-wrap:wrap;justify-content:center;align-items:center;" +
      "gap:6px 4px;max-width:780px;font-size:" + fs + "px;font-weight:900;line-height:1.28;" +
      "-webkit-text-stroke:9px #0A0D24;paint-order:stroke fill;text-shadow:0 5px 14px rgba(0,0,0,0.45);";

    let pillEl = null;
    if (mode === "pill") {
      pillEl = document.createElement("div");
      pillEl.style.cssText =
        "position:absolute;border-radius:12px;background:" + escapeHtml(activeCol) + ";" +
        "box-shadow:0 4px 16px rgba(0,0,0,0.35);z-index:0;opacity:0;pointer-events:none;";
      container.appendChild(pillEl);
    }

    const tokEls = tokens.map(function (tok) {
      const sp = document.createElement("span");
      sp.textContent = String(tok.text || "");
      sp.style.cssText = "position:relative;z-index:1;display:inline-block;padding:2px 4px;transform-origin:center center;";
      container.appendChild(sp);
      return sp;
    });
    el.appendChild(container);

    const s0 = ev.start_ms / 1000;
    const e0 = ev.end_ms / 1000;
    const dur = Math.max(0.05, e0 - s0);
    const baseT = el.dataset.baseTransform;

    return function (t) {
      if (t < s0 || t >= e0) { el.style.display = "none"; return; }
      const local = t - s0;
      const localMs = t * 1000;
      el.style.display = "block";
      const op = clamp(local / 0.08, 0, 1) * calcFadeOut(local, dur, 100);
      el.style.opacity = String(op);
      el.style.transform = baseT;

      let activeIdx = -1;
      for (let i = 0; i < tokens.length; i++) {
        const ts = Number(tokens[i].start_ms != null ? tokens[i].start_ms : (ev.start_ms + i * 250));
        const te = Number(tokens[i].end_ms != null ? tokens[i].end_ms : (ts + 250));
        const sp = tokEls[i];
        if (localMs >= ts && localMs < te) {
          activeIdx = i;
          const spr = solveSpring((localMs - ts) / 1000, { damping: 14, stiffness: 280, mass: 0.7 });
          const sc = lerp(1.0, activeScale, spr);
          const lift = mode === "bounce" ? (-8 * spr) : 0;
          sp.style.color = mode === "pill" ? "#0A0D24" : activeCol;
          sp.style.webkitTextStroke = mode === "pill" ? "0px transparent" : "9px #0A0D24";
          sp.style.transform = "translateY(" + lift.toFixed(2) + "px) scale(" + sc.toFixed(4) + ")";
          sp.style.filter = mode === "glow" ? ("drop-shadow(0 0 14px " + activeCol + ")") : "none";
        } else if (localMs >= te) {
          sp.style.color = "#FFFFFF";
          sp.style.webkitTextStroke = "9px #0A0D24";
          sp.style.transform = "scale(1)";
          sp.style.filter = "none";
        } else {
          sp.style.color = inactiveCol;
          sp.style.webkitTextStroke = "9px #0A0D24";
          sp.style.transform = "scale(1)";
          sp.style.filter = "none";
        }
      }

      if (pillEl) {
        if (activeIdx >= 0 && tokEls[activeIdx]) {
          const target = tokEls[activeIdx];
          pillEl.style.opacity = "1";
          pillEl.style.left = (target.offsetLeft - 6) + "px";
          pillEl.style.top = (target.offsetTop - 2) + "px";
          pillEl.style.width = (target.offsetWidth + 12) + "px";
          pillEl.style.height = (target.offsetHeight + 4) + "px";
        } else {
          pillEl.style.opacity = "0";
        }
      }
    };
  }

  function buildTypewriter(ev) {
    const el = makeLayerWrapper(ev);
    const p = ev.payload || {};
    const st = ev.style || {};
    const fs = Number(st.font_size || (CANVAS.height >= CANVAS.width ? 56 : 48));
    const cps = Math.max(1, Number(p.cps || 14));
    const cursorStyle = String(p.cursor_style || "bar");
    const cursorColor = p.cursor_color || st.accent_color || THEME.accent || "#F5C542";
    const fullChars = Array.from(String(p.text || ""));
    const secondLine = p.second_line ? String(p.second_line) : "";

    // 预占位锁定整行宽度防打字左右晃动
    el.innerHTML =
      '<div style="position:relative;display:inline-block;text-align:left;font-size:' + fs + "px;font-weight:800;line-height:1.3;" +
      '-webkit-text-stroke:6px #0A0D24;paint-order:stroke fill;filter:drop-shadow(0 4px 10px rgba(0,0,0,0.45));">' +
      '<div style="visibility:hidden;white-space:pre;">' + escapeHtml(p.text || "") + "</div>" +
      '<div class="hf-tw-live" style="position:absolute;left:0;top:0;white-space:pre;color:' + escapeHtml(st.color || "#FFFFFF") + ';">' +
      '<span class="hf-tw-txt"></span><span class="hf-tw-cur" style="display:inline-block;vertical-align:text-bottom;margin-left:3px;background:' +
      escapeHtml(cursorColor) + ";height:" + Math.round(fs * 0.92) + "px;width:" + (cursorStyle === "block" ? Math.round(fs * 0.34) : 4) + 'px;"></span></div>' +
      (secondLine ? '<div class="hf-tw-sub" style="margin-top:8px;font-size:' + Math.round(fs * 0.72) + 'px;color:#D6DCE5;opacity:0;">' + escapeHtml(secondLine) + "</div>" : "") +
      "</div>";

    const txtNode = el.querySelector(".hf-tw-txt");
    const curNode = el.querySelector(".hf-tw-cur");
    const subNode = el.querySelector(".hf-tw-sub");
    const s0 = ev.start_ms / 1000;
    const e0 = ev.end_ms / 1000;
    const dur = Math.max(0.05, e0 - s0);
    const finishS = fullChars.length / cps;
    const baseT = el.dataset.baseTransform;

    return function (t) {
      if (t < s0 || t >= e0) { el.style.display = "none"; return; }
      const local = t - s0;
      el.style.display = "block";
      el.style.transform = baseT;
      el.style.opacity = String(calcFadeOut(local, dur, 120));

      const count = clamp(Math.floor(local * cps), 0, fullChars.length);
      txtNode.textContent = fullChars.slice(0, count).join("");

      if (cursorStyle === "none") {
        curNode.style.display = "none";
      } else if (local <= finishS) {
        curNode.style.display = "inline-block";
        curNode.style.opacity = "1";
      } else if (local <= finishS + 0.25) {
        curNode.style.display = "inline-block";
        curNode.style.opacity = (Math.floor((local - finishS) * 4) % 2 === 0) ? "1" : "0";
      } else {
        curNode.style.display = "none";
      }

      if (subNode) {
        subNode.style.opacity = String(clamp((local - finishS) / 0.20, 0, 1));
      }
    };
  }

  function buildHighlightPill(ev) {
    const el = makeLayerWrapper(ev);
    const p = ev.payload || {};
    const st = ev.style || {};
    const fs = Number(st.font_size || 58);
    const text = String(p.text || "");
    const phrase = String(p.target_phrase || "");
    const pillCol = p.pill_color || st.accent_color || THEME.accent || "#FFC23D";
    const pillTxtCol = p.pill_text_color || "#0A0D24";
    const wipeS = Math.max(0.06, Number(p.wipe_ms || 220) / 1000);
    const radius = Number(p.radius != null ? p.radius : 14);

    let innerHtml = escapeHtml(text);
    if (phrase && text.indexOf(phrase) >= 0) {
      const idx = text.indexOf(phrase);
      const before = escapeHtml(text.slice(0, idx));
      const mid = escapeHtml(phrase);
      const after = escapeHtml(text.slice(idx + phrase.length));
      innerHtml =
        before +
        '<span class="hf-pill-wrap" style="position:relative;display:inline-block;padding:4px 16px;margin:0 4px;">' +
        '<span class="hf-pill-bg" style="position:absolute;inset:0;background:' + escapeHtml(pillCol) + ";border-radius:" + radius + 'px;box-shadow:0 4px 14px rgba(0,0,0,0.35);z-index:0;"></span>' +
        '<span class="hf-pill-fg" style="position:relative;z-index:1;">' + mid + "</span>" +
        "</span>" + after;
    }

    el.innerHTML =
      '<div style="font-size:' + fs + "px;font-weight:900;line-height:1.3;text-align:center;color:" + escapeHtml(st.color || "#FFFFFF") + ";" +
      '-webkit-text-stroke:8px #0A0D24;paint-order:stroke fill;max-width:800px;">' + innerHtml + "</div>";

    const pillBg = el.querySelector(".hf-pill-bg");
    const pillFg = el.querySelector(".hf-pill-fg");
    const s0 = ev.start_ms / 1000;
    const e0 = ev.end_ms / 1000;
    const dur = Math.max(0.05, e0 - s0);
    const baseT = el.dataset.baseTransform;

    return function (t) {
      if (t < s0 || t >= e0) { el.style.display = "none"; return; }
      const local = t - s0;
      el.style.display = "block";
      el.style.transform = baseT;
      el.style.opacity = String(clamp(local / 0.08, 0, 1) * calcFadeOut(local, dur, 120));

      if (pillBg && pillFg) {
        const wipeP = easeOutCubic(clamp((local - 0.08) / wipeS, 0, 1));
        const rightClip = ((1 - wipeP) * 100).toFixed(2);
        pillBg.style.clipPath = "inset(0 " + rightClip + "% 0 0 round " + radius + "px)";
        if (wipeP >= 0.45) {
          pillFg.style.color = pillTxtCol;
          pillFg.style.webkitTextStroke = "0px transparent";
        } else {
          pillFg.style.color = st.color || "#FFFFFF";
          pillFg.style.webkitTextStroke = "8px #0A0D24";
        }
      }
    };
  }

  // ===== ⑤ SLAM 冲击大字（1.35->1.0 / 0.125s 线性急停 + blur(3px) 残影 + 0.55s SVG 金色扫光） =====
  function buildSlam(ev) {
    const el = makeLayerWrapper(ev);
    const p = ev.payload || {};
    const st = ev.style || {};
    const text = String(p.text || "");
    const subtext = p.subtext ? String(p.subtext) : "";
    const chars = Array.from(text);
    const baseFs = Number(st.font_size || p.font_size || 118);
    const fs = chars.length > 5 ? Math.max(58, Math.floor(820 / chars.length)) : baseFs;
    const color = st.color || p.color || "#F8BC14";
    const strokePx = Number(st.stroke_width != null ? st.stroke_width : (p.stroke_px || 4.5));
    const strokeCol = st.stroke_color || "#0A0D24";
    const entrance = String(p.entrance || (p.gold_sheen ? "sweep" : "slam"));
    const orientation = String(p.orientation || "horizontal");
    const startScale = Number(p.start_scale != null ? p.start_scale : 1.35);
    const endScale = Number(p.end_scale != null ? p.end_scale : 1.0);
    const stopS = Math.max(0.04, Number(p.stop_ms || 125) / 1000);
    const blurPx = Number(p.motion_blur_px != null ? p.motion_blur_px : 3.0);
    const hasSheen = (entrance === "sweep") || !!p.gold_sheen;

    const svgW = orientation === "vertical" ? Math.round(fs * 2.2) : Math.max(360, Math.min(960, Math.round(chars.length * fs * 1.18 + 80)));
    const svgH = orientation === "vertical" ? Math.round(chars.length * fs * 1.18 + 80) : Math.round(fs * 1.75);
    const gradId = "hf-sheen-" + String(ev.event_id).replace(/[^A-Za-z0-9_-]/g, "_");
    const writingAttr = orientation === "vertical" ? ' writing-mode="tb" glyph-orientation-vertical="0"' : "";

    el.innerHTML =
      '<div class="hf-slam-wrap" style="display:flex;flex-direction:column;align-items:center;">' +
      '<svg width="' + svgW + '" height="' + svgH + '" viewBox="0 0 ' + svgW + " " + svgH + '" style="overflow:visible;filter:drop-shadow(0 3px 4px rgba(0,0,0,0.55));">' +
      "<defs>" +
      '<linearGradient id="' + gradId + '" x1="0%" y1="0%" x2="100%" y2="0%">' +
      '<stop class="s0" offset="-30%" stop-color="#fff6c8" stop-opacity="0"/>' +
      '<stop class="s1" offset="-12%" stop-color="#fff6c8" stop-opacity="0.92"/>' +
      '<stop class="s2" offset="6%" stop-color="#fff6c8" stop-opacity="0"/>' +
      "</linearGradient>" +
      "</defs>" +
      '<g class="hf-slam-ghost" style="filter:blur(' + blurPx + 'px);" opacity="0" transform="translate(' + (-0.06 * fs).toFixed(1) + ', 0)">' +
      '<text x="50%" y="54%" dominant-baseline="middle" text-anchor="middle"' + writingAttr +
      ' font-size="' + fs + '" font-weight="900" fill="' + escapeHtml(color) + '" stroke="' + escapeHtml(strokeCol) + '"' +
      ' stroke-width="' + (strokePx * 2) + '" stroke-linejoin="round" paint-order="stroke">' + escapeHtml(text) + "</text>" +
      "</g>" +
      '<g class="hf-slam-main">' +
      '<text x="50%" y="54%" dominant-baseline="middle" text-anchor="middle"' + writingAttr +
      ' font-size="' + fs + '" font-weight="900" fill="' + escapeHtml(color) + '" stroke="' + escapeHtml(strokeCol) + '"' +
      ' stroke-width="' + (strokePx * 2) + '" stroke-linejoin="round" paint-order="stroke">' + escapeHtml(text) + "</text>" +
      '<text class="hf-slam-sheen" x="50%" y="54%" dominant-baseline="middle" text-anchor="middle"' + writingAttr +
      ' font-size="' + fs + '" font-weight="900" fill="url(#' + gradId + ')" stroke="none" opacity="0">' + escapeHtml(text) + "</text>" +
      "</g></svg>" +
      (subtext ? '<div class="hf-slam-sub" style="margin-top:8px;padding:6px 20px;border-radius:10px;background:rgba(10,13,36,0.82);color:#FFFFFF;font-size:32px;font-weight:700;opacity:0;">' + escapeHtml(subtext) + "</div>" : "") +
      "</div>";

    const ghostG = el.querySelector(".hf-slam-ghost");
    const sheenTxt = el.querySelector(".hf-slam-sheen");
    const stop0 = el.querySelector(".s0");
    const stop1 = el.querySelector(".s1");
    const stop2 = el.querySelector(".s2");
    const subEl = el.querySelector(".hf-slam-sub");

    const s0 = ev.start_ms / 1000;
    const e0 = ev.end_ms / 1000;
    const dur = Math.max(0.05, e0 - s0);
    const baseT = el.dataset.baseTransform;

    return function (t) {
      if (t < s0 || t >= e0) { el.style.display = "none"; return; }
      const local = t - s0;
      el.style.display = "block";
      const fadeOut = calcFadeOut(local, dur, 100);

      let tx = 0;
      let sc = endScale;
      let op = 1.0;

      if (entrance === "side") {
        const pSide = easeOutCubic(clamp(local / 0.083, 0, 1));
        tx = lerp(0.9 * fs, 0, pSide);
        op = lerp(0.5, 1.0, pSide);
        ghostG.setAttribute("opacity", "0");
      } else {
        // 0.125s 线性急停无回弹
        const pSlam = clamp(local / stopS, 0, 1);
        sc = lerp(startScale, endScale, pSlam);
        op = lerp(0.35, 1.0, pSlam);
        ghostG.setAttribute("opacity", local < (stopS * 0.5) ? "0.6" : "0");
      }

      if (hasSheen && local >= stopS && local <= stopS + 0.55) {
        const pSweep = (local - stopS) / 0.55;
        const center = lerp(-0.30, 1.30, pSweep);
        stop0.setAttribute("offset", ((center - 0.18) * 100).toFixed(1) + "%");
        stop1.setAttribute("offset", (center * 100).toFixed(1) + "%");
        stop2.setAttribute("offset", ((center + 0.18) * 100).toFixed(1) + "%");
        sheenTxt.setAttribute("opacity", "1");
      } else {
        sheenTxt.setAttribute("opacity", "0");
      }

      if (subEl) {
        subEl.style.opacity = String(clamp((local - stopS) / 0.15, 0, 1));
      }

      el.style.opacity = String(op * fadeOut);
      el.style.transform = baseT + " translateX(" + tx.toFixed(2) + "px) scale(" + sc.toFixed(4) + ")";
    };
  }

  function buildStamp(ev) {
    const el = makeLayerWrapper(ev);
    const p = ev.payload || {};
    const st = ev.style || {};
    const text = String(p.text || "");
    const color = p.color || st.color || THEME.accent || "#FFC23D";
    const tilt = Number(p.tilt_deg != null ? p.tilt_deg : -5);
    const borderPx = Number(p.border_px != null ? p.border_px : 8);
    const borderStyle = String(p.border_style || "solid");
    const bgAlpha = Number(p.bg_alpha != null ? p.bg_alpha : 0.72);
    const fs = Number(st.font_size || 108);

    el.innerHTML =
      '<div style="padding:8px 34px;border:' + borderPx + "px " + escapeHtml(borderStyle) + " " + escapeHtml(color) + ";" +
      "border-radius:22px;background:rgba(10,13,36," + bgAlpha + ");color:" + escapeHtml(color) + ";" +
      "font-size:" + fs + "px;font-weight:900;white-space:nowrap;max-width:780px;" +
      'text-shadow:6px 7px 0 #0A0D24;box-shadow:0 10px 28px rgba(0,0,0,0.45);">' + escapeHtml(text) + "</div>";

    const s0 = ev.start_ms / 1000;
    const e0 = ev.end_ms / 1000;
    const dur = Math.max(0.05, e0 - s0);
    const baseT = el.dataset.baseTransform;

    return function (t) {
      if (t < s0 || t >= e0) { el.style.display = "none"; return; }
      const local = t - s0;
      el.style.display = "block";
      const sp = solveSpring(local, { damping: 11, stiffness: 260, mass: 0.85 });
      const sc = lerp(1.50, 1.0, sp);
      const op = Math.min(1, sp * 1.4) * calcFadeOut(local, dur, 250);
      el.style.opacity = String(clamp(op, 0, 1));
      el.style.transform = baseT + " rotate(" + tilt + "deg) scale(" + sc.toFixed(4) + ")";
    };
  }

  function buildEquation(ev) {
    const el = makeLayerWrapper(ev);
    const p = ev.payload || {};
    const st = ev.style || {};
    const accent = p.accent_color || st.accent_color || THEME.accent || "#F5C542";
    const chipBg = p.chip_bg || "rgba(10,13,36,0.86)";
    const fs = Number(st.font_size || 40);
    const steps = Array.isArray(p.steps) ? p.steps : [];

    const row = document.createElement("div");
    row.style.cssText = "display:flex;flex-wrap:wrap;justify-content:center;align-items:center;gap:14px;max-width:880px;";
    const stepEls = steps.map(function (step) {
      const wrap = document.createElement("div");
      wrap.style.cssText = "display:inline-flex;align-items:center;gap:12px;opacity:0;transform:scale(0.6);";
      let inner = "";
      if (step.op) {
        inner += '<span style="font-size:' + (fs + 6) + "px;font-weight:900;color:" + escapeHtml(accent) + ';text-shadow:0 3px 8px rgba(0,0,0,0.5);">' + escapeHtml(step.op) + "</span>";
      }
      const isHl = !!(step.hl || step.op === "=");
      const bg = isHl ? accent : chipBg;
      const fg = isHl ? "#0A0D24" : "#FFFFFF";
      const glow = isHl ? ("0 0 26px " + accent) : "0 6px 18px rgba(0,0,0,0.35)";
      inner +=
        '<span style="padding:10px 22px;border-radius:18px;border:3px solid ' + escapeHtml(accent) + ";" +
        "background:" + escapeHtml(bg) + ";color:" + fg + ";font-size:" + fs + "px;font-weight:800;" +
        'box-shadow:' + glow + ';">' + escapeHtml(step.text || "") + "</span>";
      wrap.innerHTML = inner;
      row.appendChild(wrap);
      return wrap;
    });
    el.appendChild(row);

    const s0 = ev.start_ms / 1000;
    const e0 = ev.end_ms / 1000;
    const dur = Math.max(0.05, e0 - s0);
    const baseT = el.dataset.baseTransform;

    return function (t) {
      if (t < s0 || t >= e0) { el.style.display = "none"; return; }
      const local = t - s0;
      el.style.display = "block";
      el.style.transform = baseT;
      el.style.opacity = String(calcFadeOut(local, dur, 250));

      for (let i = 0; i < steps.length; i++) {
        const atS = Number(steps[i].at_ms || 0) / 1000;
        if (local < atS) {
          stepEls[i].style.opacity = "0";
          stepEls[i].style.transform = "scale(0.6)";
        } else {
          const sp = solveSpring(local - atS, { damping: 13, stiffness: 220, mass: 0.85 });
          stepEls[i].style.opacity = String(clamp(sp, 0, 1));
          stepEls[i].style.transform = "scale(" + lerp(0.6, 1.0, sp).toFixed(4) + ")";
        }
      }
    };
  }

  function buildQaCard(ev) {
    const el = makeLayerWrapper(ev);
    const p = ev.payload || {};
    const st = ev.style || {};
    const accent = p.accent_color || st.accent_color || THEME.accent || "#F5C542";
    const fs = Number(st.font_size || (CANVAS.height >= CANVAS.width ? 48 : 42));
    const badge = String(p.badge || "核心问题");
    const asker = p.asker_name ? (" · " + String(p.asker_name)) : "";

    el.innerHTML =
      '<div style="display:flex;align-items:stretch;gap:18px;max-width:820px;min-width:460px;' +
      "background:rgba(10,13,36,0.88);border:2.5px solid " + escapeHtml(accent) + ';border-radius:24px;padding:20px 30px 20px 22px;box-shadow:0 12px 32px rgba(0,0,0,0.45);">' +
      '<div class="hf-qa-bar" style="width:8px;border-radius:6px;background:' + escapeHtml(accent) + ";transform-origin:top center;" +
      (p.bar_glow !== false ? ("box-shadow:0 0 18px " + escapeHtml(accent) + ";") : "") + '"></div>' +
      '<div style="flex:1;">' +
      '<div style="font-size:24px;font-weight:800;letter-spacing:2px;color:' + escapeHtml(accent) + ';margin-bottom:8px;">' + escapeHtml(badge + asker) + "</div>" +
      '<div style="font-size:' + fs + 'px;font-weight:900;line-height:1.3;color:#FFFFFF;">' + escapeHtml(p.question || "") + "</div>" +
      (p.en ? '<div style="margin-top:8px;font-size:24px;color:#CBD5E1;font-weight:500;">' + escapeHtml(p.en) + "</div>" : "") +
      "</div></div>";

    const barEl = el.querySelector(".hf-qa-bar");
    const s0 = ev.start_ms / 1000;
    const e0 = ev.end_ms / 1000;
    const dur = Math.max(0.05, e0 - s0);
    const baseT = el.dataset.baseTransform;

    return function (t) {
      if (t < s0 || t >= e0) { el.style.display = "none"; return; }
      const local = t - s0;
      el.style.display = "block";
      const pCard = easeOutCubic(clamp(local / 0.133, 0, 1));
      const pBar = easeOutCubic(clamp(local / 0.180, 0, 1));
      el.style.opacity = String(pCard * calcFadeOut(local, dur, 167));
      el.style.transform = baseT + " scale(" + lerp(0.92, 1.0, pCard).toFixed(4) + ")";
      barEl.style.transform = "scaleY(" + pBar.toFixed(4) + ")";
    };
  }

  function buildLowerThird(ev) {
    const el = makeLayerWrapper(ev);
    const p = ev.payload || {};
    const st = ev.style || {};
    const accent = p.accent_color || st.accent_color || THEME.accent || "#D4AF37";
    const side = String(p.side || "left");
    const isRight = side === "right";
    const titleStr = [p.title, p.org].filter(Boolean).join(" · ");

    el.innerHTML =
      '<div style="display:flex;flex-direction:' + (isRight ? "row-reverse" : "row") + ';align-items:stretch;gap:16px;">' +
      '<div class="hf-lt-bar" style="width:10px;border-radius:5px;background:' + escapeHtml(accent) + ';transform-origin:top center;box-shadow:0 0 14px rgba(0,0,0,0.4);"></div>' +
      '<div class="hf-lt-body" style="text-align:' + (isRight ? "right" : "left") + ';">' +
      '<div style="display:flex;align-items:baseline;gap:14px;justify-content:' + (isRight ? "flex-end" : "flex-start") + ';">' +
      '<span style="font-size:84px;font-weight:900;color:#FFFFFF;-webkit-text-stroke:7px #0A0D24;paint-order:stroke fill;line-height:1.1;">' + escapeHtml(p.name || "") + "</span>" +
      (p.en_name ? '<span style="font-size:44px;font-weight:800;color:' + escapeHtml(accent) + ';">' + escapeHtml(p.en_name) + "</span>" : "") +
      "</div>" +
      (titleStr ? '<div style="display:inline-block;margin-top:8px;padding:9px 20px;border-radius:12px;background:rgba(10,13,36,0.84);color:#FFFFFF;font-size:32px;font-weight:700;">' + escapeHtml(titleStr) + "</div>" : "") +
      "</div></div>";

    const barEl = el.querySelector(".hf-lt-bar");
    const bodyEl = el.querySelector(".hf-lt-body");
    const s0 = ev.start_ms / 1000;
    const e0 = ev.end_ms / 1000;
    const dur = Math.max(0.05, e0 - s0);
    const baseT = el.dataset.baseTransform;
    const sign = isRight ? 1 : -1;

    return function (t) {
      if (t < s0 || t >= e0) { el.style.display = "none"; return; }
      const local = t - s0;
      el.style.display = "block";
      const barP = easeOutCubic(clamp(local / 0.14, 0, 1));
      const textLead = Math.max(0, local - 2 / FPS);
      const sp = solveSpring(textLead, { damping: 15, stiffness: 160, mass: 0.9 });
      let tx = lerp(sign * 80, 0, sp);
      const outS = 0.267;
      let fadeOut = 1.0;
      if (local > dur - outS) {
        const outP = clamp((local - (dur - outS)) / outS, 0, 1);
        fadeOut = 1 - outP;
        tx += sign * 20 * outP;
      }
      barEl.style.transform = "scaleY(" + barP.toFixed(4) + ")";
      bodyEl.style.opacity = String(clamp(sp, 0, 1));
      el.style.opacity = String(fadeOut);
      el.style.transform = baseT + " translateX(" + tx.toFixed(2) + "px)";
    };
  }

  function buildChapterCard(ev) {
    const el = makeLayerWrapper(ev);
    const p = ev.payload || {};
    const st = ev.style || {};
    const accent = p.accent_color || st.accent_color || THEME.accent || "#D4AF37";
    const mode = String(p.mode || "overlay");
    const idx = Number(p.index || 1);
    const numLabel = String(p.number_label || (idx < 10 ? "0" + idx : String(idx)));

    if (mode === "fullscreen") {
      el.style.left = "0px";
      el.style.top = "0px";
      el.style.width = CANVAS.width + "px";
      el.style.height = CANVAS.height + "px";
      el.dataset.baseTransform = "translate(0,0)";
    }

    const bgCss = mode === "fullscreen"
      ? "width:100%;height:100%;display:flex;flex-direction:column;justify-content:center;align-items:center;background:radial-gradient(circle at 50% 45%, rgba(212,175,55,0.22), rgba(11,15,26,0.94) 68%);"
      : "padding:38px 54px;border-radius:28px;background:rgba(11,15,26,0.88);border:2px solid " + escapeHtml(accent) + ";display:flex;flex-direction:column;align-items:center;max-width:880px;box-shadow:0 16px 42px rgba(0,0,0,0.5);";

    el.innerHTML =
      '<div class="hf-ch-box" style="' + bgCss + '">' +
      '<div style="font-size:36px;font-weight:800;letter-spacing:10px;color:' + escapeHtml(accent) + ';margin-bottom:14px;">第' + idx + "章 · CHAPTER " + escapeHtml(numLabel) + "</div>" +
      '<div class="hf-ch-title" style="font-size:92px;font-weight:900;color:#FFFFFF;text-align:center;line-height:1.18;max-width:860px;">' + escapeHtml(p.title || "") + "</div>" +
      '<div class="hf-ch-line" style="height:6px;width:0px;border-radius:3px;background:' + escapeHtml(accent) + ';margin:24px 0;"></div>' +
      (p.subtitle ? '<div style="font-size:32px;color:#CBD5E1;text-align:center;max-width:800px;">' + escapeHtml(p.subtitle) + "</div>" : "") +
      "</div>";

    const titleEl = el.querySelector(".hf-ch-title");
    const lineEl = el.querySelector(".hf-ch-line");
    const s0 = ev.start_ms / 1000;
    const e0 = ev.end_ms / 1000;
    const dur = Math.max(0.05, e0 - s0);
    const baseT = el.dataset.baseTransform;

    return function (t) {
      if (t < s0 || t >= e0) { el.style.display = "none"; return; }
      const local = t - s0;
      el.style.display = "block";
      const sp = solveSpring(local, { damping: 16, stiffness: 200, mass: 0.9 });
      const lineP = easeOutCubic(clamp((local - 0.08) / 0.30, 0, 1));
      titleEl.style.transform = "scale(" + lerp(0.88, 1.0, sp).toFixed(4) + ")";
      lineEl.style.width = Math.round(220 * lineP) + "px";
      el.style.opacity = String(clamp(sp, 0, 1) * calcFadeOut(local, dur, 167));
      el.style.transform = baseT;
    };
  }

  function buildDataCounter(ev) {
    const el = makeLayerWrapper(ev);
    const p = ev.payload || {};
    const st = ev.style || {};
    const accent = st.accent_color || THEME.accent || "#F5C542";
    const mode = String(p.mode || "counter");
    const s0 = ev.start_ms / 1000;
    const e0 = ev.end_ms / 1000;
    const dur = Math.max(0.05, e0 - s0);
    const baseT = el.dataset.baseTransform;

    if (mode === "delta") {
      const fromText = String(p.from_text || "");
      const toText = String(p.to_text || "");
      const totalChars = Array.from(fromText + toText).length;
      const baseFs = Number(p.font_size || 132);
      const fitFs = totalChars > 6 ? Math.max(54, Math.floor(660 / totalChars)) : baseFs;

      el.innerHTML =
        '<div style="display:flex;flex-direction:column;align-items:center;max-width:860px;">' +
        '<div style="display:flex;align-items:center;gap:22px;">' +
        '<span class="hf-dd-from" style="font-size:' + fitFs + 'px;font-weight:900;color:#E2E8F0;-webkit-text-stroke:8px #0A0D24;paint-order:stroke fill;white-space:nowrap;">' + escapeHtml(fromText) + "</span>" +
        '<div class="hf-dd-arrow" style="width:0px;height:14px;background:' + escapeHtml(accent) + ';border-radius:7px;position:relative;overflow:visible;"></div>' +
        '<span class="hf-dd-to" style="font-size:' + fitFs + "px;font-weight:900;color:" + escapeHtml(accent) + ';-webkit-text-stroke:8px #0A0D24;paint-order:stroke fill;white-space:nowrap;opacity:0;">' + escapeHtml(toText) + "</span>" +
        "</div>" +
        (p.label ? '<div class="hf-dd-lbl" style="margin-top:16px;padding:10px 26px;border-radius:14px;background:rgba(10,13,36,0.86);color:#FFFFFF;font-size:36px;font-weight:700;opacity:0;">' + escapeHtml(p.label) + "</div>" : "") +
        "</div>";

      const arrowEl = el.querySelector(".hf-dd-arrow");
      const toEl = el.querySelector(".hf-dd-to");
      const lblEl = el.querySelector(".hf-dd-lbl");

      return function (t) {
        if (t < s0 || t >= e0) { el.style.display = "none"; return; }
        const local = t - s0;
        el.style.display = "block";
        const spFrom = solveSpring(local, { damping: 12, stiffness: 200, mass: 0.85 });
        const arrowP = easeOutCubic(clamp((local - 0.267) / 0.22, 0, 1));
        const spTo = solveSpring(Math.max(0, local - 0.32), { damping: 12, stiffness: 220, mass: 0.8 });
        arrowEl.style.width = Math.round(160 * arrowP) + "px";
        toEl.style.opacity = String(clamp(spTo, 0, 1));
        toEl.style.transform = "scale(" + lerp(0.7, 1.0, spTo).toFixed(4) + ")";
        if (lblEl) lblEl.style.opacity = String(clamp((local - 0.35) / 0.20, 0, 1));
        el.style.opacity = String(clamp(spFrom, 0, 1) * calcFadeOut(local, dur, 250));
        el.style.transform = baseT;
      };
    }

    const fromVal = Number(p.from != null ? p.from : 0);
    const toVal = Number(p.to != null ? p.to : 100);
    const decimals = Number(p.decimals || 0);
    const prefix = String(p.prefix || "");
    const suffix = String(p.suffix || "");
    const rampS = Math.max(0.15, Number(p.ramp_ms || 850) / 1000);

    el.innerHTML =
      '<div style="display:flex;flex-direction:column;align-items:center;">' +
      '<div style="display:flex;align-items:baseline;gap:6px;">' +
      (prefix ? '<span style="font-size:88px;font-weight:900;color:#FFFFFF;-webkit-text-stroke:7px #0A0D24;paint-order:stroke fill;">' + escapeHtml(prefix) + "</span>" : "") +
      '<span class="hf-dc-num" style="font-size:172px;font-weight:900;color:' + escapeHtml(accent) + ';font-variant-numeric:tabular-nums;-webkit-text-stroke:10px #0A0D24;paint-order:stroke fill;text-shadow:0 8px 18px rgba(0,0,0,0.5);">' + escapeHtml(formatNumber(fromVal, decimals)) + "</span>" +
      (suffix ? '<span style="font-size:88px;font-weight:900;color:#FFFFFF;-webkit-text-stroke:7px #0A0D24;paint-order:stroke fill;">' + escapeHtml(suffix) + "</span>" : "") +
      "</div>" +
      (p.label ? '<div class="hf-dc-lbl" style="margin-top:12px;padding:10px 26px;border-radius:14px;background:rgba(10,13,36,0.86);color:#FFFFFF;font-size:36px;font-weight:700;opacity:0;">' + escapeHtml(p.label) + "</div>" : "") +
      "</div>";

    const numEl = el.querySelector(".hf-dc-num");
    const lblEl = el.querySelector(".hf-dc-lbl");

    return function (t) {
      if (t < s0 || t >= e0) { el.style.display = "none"; return; }
      const local = t - s0;
      el.style.display = "block";
      const sp = solveSpring(local, { damping: 12, stiffness: 200, mass: 0.85 });
      const val = lerp(fromVal, toVal, easeOutCubic(clamp(local / rampS, 0, 1)));
      numEl.textContent = formatNumber(val, decimals);
      if (lblEl) lblEl.style.opacity = String(clamp((local - 0.20) / 0.22, 0, 1));
      el.style.opacity = String(clamp(sp, 0, 1) * calcFadeOut(local, dur, 250));
      el.style.transform = baseT + " scale(" + lerp(0.7, 1.0, sp).toFixed(4) + ")";
    };
  }

  // ===== ⑫ GRAPHIC CARD（5 大自研图解模板：compare_2col / flow_steps / metric_callout / quote_card / architecture） =====
  function buildGraphicCard(ev) {
    const el = makeLayerWrapper(ev);
    const p = ev.payload || {};
    const st = ev.style || {};
    const accent = st.accent_color || THEME.accent || "#D4AF37";
    const tpl = String(p.template || "metric_callout");
    const items = Array.isArray(p.items) ? p.items : [];
    const title = String(p.title || "");
    const footnote = p.footnote ? String(p.footnote) : "";

    let bodyHtml = "";
    if (tpl === "compare_2col") {
      bodyHtml = '<div style="display:grid;grid-template-columns:1fr 1fr;gap:18px;">' +
        items.slice(0, 2).map(function (it, idx) {
          const border = idx === 1 ? accent : "rgba(255,255,255,0.22)";
          return '<div class="hf-gc-item" style="padding:20px;border-radius:16px;background:rgba(255,255,255,0.06);border:2px solid ' + border + ';">' +
            '<div style="font-size:30px;font-weight:800;color:' + (idx === 1 ? escapeHtml(accent) : "#E2E8F0") + ';margin-bottom:10px;">' + escapeHtml(it.label || it.title || ("方案 " + (idx + 1))) + "</div>" +
            '<div style="font-size:26px;color:#FFFFFF;line-height:1.45;">' + escapeHtml(it.value || it.detail || it.text || "") + "</div></div>";
        }).join("") + "</div>";
    } else if (tpl === "flow_steps") {
      bodyHtml = '<div style="display:flex;flex-direction:column;gap:14px;">' +
        items.map(function (it, idx) {
          return '<div class="hf-gc-item" style="display:flex;align-items:center;gap:16px;padding:14px 20px;border-radius:14px;background:rgba(255,255,255,0.06);border-left:5px solid ' + escapeHtml(accent) + ';">' +
            '<span style="font-size:28px;font-weight:900;color:' + escapeHtml(accent) + ';min-width:44px;">0' + (idx + 1) + "</span>" +
            '<div><div style="font-size:28px;font-weight:800;color:#FFFFFF;">' + escapeHtml(it.title || it.label || "") + "</div>" +
            (it.detail ? '<div style="font-size:22px;color:#CBD5E1;margin-top:4px;">' + escapeHtml(it.detail) + "</div>" : "") + "</div></div>";
        }).join("") + "</div>";
    } else if (tpl === "quote_card") {
      const q = items[0] || {};
      bodyHtml =
        '<div class="hf-gc-item" style="padding:22px 26px;border-left:6px solid ' + escapeHtml(accent) + ';background:rgba(255,255,255,0.05);border-radius:0 16px 16px 0;">' +
        '<div style="font-size:36px;font-weight:800;color:#FFFFFF;line-height:1.4;">“' + escapeHtml(q.text || q.quote || title) + '”</div>' +
        (q.author ? '<div style="margin-top:12px;font-size:24px;color:' + escapeHtml(accent) + ';">— ' + escapeHtml(q.author) + "</div>" : "") + "</div>";
    } else if (tpl === "architecture") {
      bodyHtml = '<div style="display:flex;flex-direction:column;gap:12px;">' +
        items.map(function (it, idx) {
          return '<div class="hf-gc-item" style="padding:16px 22px;border-radius:14px;background:rgba(212,175,55,0.10);border:2px solid ' + escapeHtml(accent) + ';display:flex;justify-content:space-between;align-items:center;">' +
            '<span style="font-size:28px;font-weight:800;color:#FFFFFF;">' + escapeHtml(it.layer || it.title || ("Layer " + (idx + 1))) + "</span>" +
            '<span style="font-size:22px;color:#CBD5E1;">' + escapeHtml(it.desc || it.detail || "") + "</span></div>";
        }).join("") + "</div>";
    } else {
      // metric_callout
      bodyHtml = '<div style="display:grid;grid-template-columns:repeat(' + Math.max(1, Math.min(3, items.length || 1)) + ',1fr);gap:16px;">' +
        items.map(function (it) {
          return '<div class="hf-gc-item" style="padding:20px;border-radius:16px;background:rgba(255,255,255,0.06);text-align:center;">' +
            '<div style="font-size:58px;font-weight:900;color:' + escapeHtml(accent) + ';font-variant-numeric:tabular-nums;">' + escapeHtml(it.value || "") + "</div>" +
            '<div style="margin-top:8px;font-size:24px;color:#E2E8F0;font-weight:700;">' + escapeHtml(it.label || it.title || "") + "</div></div>";
        }).join("") + "</div>";
    }

    el.innerHTML =
      '<div data-graphic-template="' + escapeHtml(tpl) + '" style="width:840px;padding:30px 34px;border-radius:24px;' +
      "background:rgba(11,15,26,0.90);border:2px solid " + escapeHtml(accent) + ';box-shadow:0 16px 42px rgba(0,0,0,0.5);">' +
      (title ? '<div style="font-size:38px;font-weight:900;color:#FFFFFF;margin-bottom:18px;">' + escapeHtml(title) + "</div>" : "") +
      bodyHtml +
      (footnote ? '<div style="margin-top:14px;font-size:20px;color:#94A3B8;">' + escapeHtml(footnote) + "</div>" : "") +
      "</div>";

    const itemEls = el.querySelectorAll(".hf-gc-item");
    const s0 = ev.start_ms / 1000;
    const e0 = ev.end_ms / 1000;
    const dur = Math.max(0.05, e0 - s0);
    const baseT = el.dataset.baseTransform;

    return function (t) {
      if (t < s0 || t >= e0) { el.style.display = "none"; return; }
      const local = t - s0;
      el.style.display = "block";
      const sp = solveSpring(local, { damping: 15, stiffness: 200, mass: 0.9 });
      el.style.opacity = String(clamp(sp, 0, 1) * calcFadeOut(local, dur, 200));
      el.style.transform = baseT + " scale(" + lerp(0.92, 1.0, sp).toFixed(4) + ")";
      for (let i = 0; i < itemEls.length; i++) {
        const pItem = easeOutCubic(clamp((local - i * 0.08) / 0.22, 0, 1));
        itemEls[i].style.opacity = String(pItem);
        itemEls[i].style.transform = "translateY(" + lerp(16, 0, pItem).toFixed(2) + "px)";
      }
    };
  }

  const BUILDERS = {
    popIn: buildPopIn,
    wordKaraoke: buildWordKaraoke,
    typewriter: buildTypewriter,
    highlightPill: buildHighlightPill,
    slam: buildSlam,
    stamp: buildStamp,
    equation: buildEquation,
    qaCard: buildQaCard,
    lowerThird: buildLowerThird,
    chapterCard: buildChapterCard,
    dataCounter: buildDataCounter,
    graphicCard: buildGraphicCard
  };

  const masterTimeline = window.gsap.timeline({ paused: true });
  EVENTS.forEach(function (ev) {
    const fn = BUILDERS[ev.kind];
    if (fn) {
      const updater = fn(ev);
      controllers.push(updater);
      masterTimeline.add(updater);
    }
  });

  window.__HF_STATE__ = { time_s: 0, fps: FPS, duration_s: DURATION_S, event_count: controllers.length };
  window.__HF_SEEK__ = function (tSec) {
    const clamped = clamp(Number(tSec || 0), 0, DURATION_S);
    masterTimeline.time(clamped, false);
    window.__HF_STATE__.time_s = clamped;
    return clamped;
  };

  window.__HF_SEEK__(0);
})();
"""


def compile_window_to_html(
    window: Mapping[str, Any],
    canvas: Mapping[str, Any],
    theme_tokens: Mapping[str, Any],
    *,
    gsap_js_path: str | Path | None = None,
) -> str:
    """将单个稀疏渲染窗编译为 100% 离线自包含、透明底的 HyperFrames HTML+CSS+GSAP 确定性文档。"""

    w = int(canvas["width"])
    h = int(canvas["height"])
    fps = float(canvas["fps"])
    dur_ms = int(window["duration_ms"])
    win_id = str(window["window_id"])
    font_chain = theme_tokens.get("font_family")
    if isinstance(font_chain, list):
        font_css = ", ".join(f'"{f}"' if " " in str(f) else str(f) for f in font_chain)
    else:
        font_css = '"PingFang SC", "Hiragino Sans GB", "Noto Sans SC", sans-serif'

    payload_json = json.dumps(
        {
            "window_id": win_id,
            "duration_ms": dur_ms,
            "canvas": {"width": w, "height": h, "fps": fps},
            "theme_tokens": dict(theme_tokens),
            "events": list(window.get("local_events") or []),
        },
        ensure_ascii=False,
    ).replace("</", "<\\/")

    local_gsap = _load_optional_local_gsap(gsap_js_path)
    gsap_tag = f"<script>{local_gsap}</script>" if local_gsap else ""

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width={w}, height={h}, initial-scale=1.0" />
<title>TalkCut HyperFrames · {win_id}</title>
<style>
  *, *::before, *::after {{ box-sizing: border-box; }}
  html, body, #stage {{
    margin: 0;
    padding: 0;
    width: {w}px;
    height: {h}px;
    background: transparent !important;
    overflow: hidden;
    font-family: {font_css};
    -webkit-font-smoothing: antialiased;
  }}
  #stage {{ position: relative; }}
</style>
</head>
<body>
<div id="stage"
     data-composition-id="talkcut-{win_id}"
     data-width="{w}"
     data-height="{h}"
     data-fps="{fps:g}"
     data-duration-ms="{dur_ms}"></div>
<script>window.__HF_CONFIG__ = {payload_json};</script>
{gsap_tag}
<script>{_HYPERFRAMES_RUNTIME_JS}</script>
</body>
</html>
"""


def export_preview_html(
    spec_or_window: Mapping[str, Any],
    output_html: str | Path,
    *,
    canvas: Mapping[str, Any] | None = None,
    theme_tokens: Mapping[str, Any] | None = None,
) -> Path:
    """导出离线交互式自检 HTML 预览页（带透明棋盘格、安全区虚线框、时间轴拖动条与事件跳转，零外链 CDN）。"""

    if "local_events" in spec_or_window:
        events = list(spec_or_window["local_events"])
        dur_ms = int(spec_or_window["duration_ms"])
        eff_canvas = dict(canvas or {"width": 1080, "height": 1920, "fps": 30.0})
        eff_theme = dict(theme_tokens or {})
        title = f"Window {spec_or_window.get('window_id', 'win')}"
    else:
        eff_canvas = dict(canvas or spec_or_window.get("canvas") or {"width": 1080, "height": 1920, "fps": 30.0})
        eff_theme = dict(theme_tokens or spec_or_window.get("theme_tokens") or {})
        events = [
            ev
            for ev in (spec_or_window.get("events") or [])
            if ev.get("renderer_track", "overlay_alpha") == "overlay_alpha"
        ]
        dur_ms = max(
            int(eff_canvas.get("duration_ms", 0) or 0),
            max((int(e.get("end_ms", 0)) for e in events), default=3000),
        )
        title = f"{spec_or_window.get('project_id', 'preview')} / {spec_or_window.get('cut_name', 'default')}"

    w = int(eff_canvas["width"])
    h = int(eff_canvas["height"])
    fps = float(eff_canvas.get("fps", 30.0))
    safe = eff_theme.get("safe_zone") or (
        {"top_px": 168, "bottom_px": 290, "left_px": 64, "right_px": 160}
        if h >= w
        else {"top_px": 32, "bottom_px": 92, "left_px": 96, "right_px": 96}
    )

    payload_json = json.dumps(
        {
            "window_id": "preview",
            "duration_ms": dur_ms,
            "canvas": {"width": w, "height": h, "fps": fps},
            "theme_tokens": eff_theme,
            "events": events,
        },
        ensure_ascii=False,
    ).replace("</", "<\\/")

    font_chain = eff_theme.get("font_family")
    font_css = (
        ", ".join(f'"{f}"' if " " in str(f) else str(f) for f in font_chain)
        if isinstance(font_chain, list)
        else '"PingFang SC", "Hiragino Sans GB", "Noto Sans SC", sans-serif'
    )

    scale_preview = round(min(720.0 / max(1, h), 960.0 / max(1, w), 1.0), 4)
    vis_w = int(round(w * scale_preview))
    vis_h = int(round(h * scale_preview))

    html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<title>TalkCut HyperFrames 自检预览 · {title}</title>
<style>
  *, *::before, *::after {{ box-sizing: border-box; }}
  body {{
    margin: 0; padding: 20px; background: #0e0d0c; color: #f2ece3;
    font-family: {font_css}; display: flex; gap: 20px; min-height: 100vh;
  }}
  .viewport-shell {{
    width: {vis_w}px; height: {vis_h}px; position: relative; overflow: hidden;
    border-radius: 14px; border: 1px solid rgba(255,255,255,0.14);
    background-image: linear-gradient(45deg, #1b1d24 25%, transparent 25%),
      linear-gradient(-45deg, #1b1d24 25%, transparent 25%),
      linear-gradient(45deg, transparent 75%, #1b1d24 75%),
      linear-gradient(-45deg, transparent 75%, #1b1d24 75%);
    background-size: 24px 24px; background-position: 0 0, 0 12px, 12px -12px, -12px 0;
    background-color: #13151b; flex-shrink: 0;
  }}
  #stage {{
    position: absolute; left: 0; top: 0; width: {w}px; height: {h}px;
    transform: scale({scale_preview}); transform-origin: top left;
    background: transparent !important; overflow: hidden;
  }}
  #safe-overlay {{
    position: absolute; left: {int(safe.get("left_px", 64))}px; top: {int(safe.get("top_px", 168))}px;
    width: {w - int(safe.get("left_px", 64)) - int(safe.get("right_px", 160))}px;
    height: {h - int(safe.get("top_px", 168)) - int(safe.get("bottom_px", 290))}px;
    border: 3px dashed rgba(239, 68, 68, 0.85); pointer-events: none; z-index: 9999;
  }}
  .panel {{
    flex: 1; background: #161513; border: 1px solid rgba(255,255,255,0.10);
    border-radius: 14px; padding: 18px; display: flex; flex-direction: column; gap: 14px;
  }}
  .controls {{ display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }}
  button {{
    background: #272521; color: #f2ece3; border: 1px solid rgba(255,255,255,0.16);
    border-radius: 8px; padding: 8px 14px; cursor: pointer; font-weight: 600;
  }}
  button.primary {{ background: #e5a84b; color: #0e0d0c; border-color: #e5a84b; }}
  input[type="range"] {{ width: 100%; accent-color: #e5a84b; }}
  .ev-list {{ display: flex; flex-direction: column; gap: 8px; overflow-y: auto; max-height: 520px; }}
  .ev-btn {{ text-align: left; display: flex; justify-content: space-between; font-variant-numeric: tabular-nums; }}
</style>
</head>
<body>
  <div class="viewport-shell">
    <div id="stage" data-composition-id="talkcut-preview" data-width="{w}" data-height="{h}" data-fps="{fps:g}" data-duration-ms="{dur_ms}">
      <div id="safe-overlay"></div>
    </div>
  </div>
  <div class="panel">
    <h2 style="margin:0;font-size:18px;">HyperFrames Apache-2.0 动效自检预览 · {title}</h2>
    <div style="font-size:13px;color:#b8afa3;font-variant-numeric:tabular-nums;">
      画布 {w}×{h} @ {fps:g}fps · 时长 {(dur_ms / 1000):.2f}s · 动效数 {len(events)} · <span id="time-readout">0.000s</span>
    </div>
    <input id="scrubber" type="range" min="0" max="{dur_ms}" step="10" value="0" />
    <div class="controls">
      <button id="btn-play" class="primary">播放 / 暂停</button>
      <button id="btn-safe">切换安全区红框</button>
    </div>
    <div class="ev-list" id="ev-list"></div>
  </div>
<script>window.__HF_CONFIG__ = {payload_json};</script>
<script>{_HYPERFRAMES_RUNTIME_JS}</script>
<script>
(function () {{
  const scrubber = document.getElementById("scrubber");
  const readout = document.getElementById("time-readout");
  const btnPlay = document.getElementById("btn-play");
  const btnSafe = document.getElementById("btn-safe");
  const safeBox = document.getElementById("safe-overlay");
  const evList = document.getElementById("ev-list");
  let playing = false, rafId = 0, lastTs = 0, curMs = 0;
  const maxMs = Number(window.__HF_CONFIG__.duration_ms || 1000);

  function seekMs(ms) {{
    curMs = Math.max(0, Math.min(maxMs, Number(ms || 0)));
    scrubber.value = String(Math.round(curMs));
    readout.textContent = (curMs / 1000).toFixed(3) + "s";
    window.__HF_SEEK__(curMs / 1000);
  }}
  scrubber.addEventListener("input", function () {{ playing = false; seekMs(scrubber.value); }});
  btnSafe.addEventListener("click", function () {{ safeBox.style.display = safeBox.style.display === "none" ? "block" : "none"; }});
  btnPlay.addEventListener("click", function () {{
    playing = !playing;
    if (playing) {{
      lastTs = performance.now();
      const tick = function (now) {{
        if (!playing) return;
        curMs += (now - lastTs);
        lastTs = now;
        if (curMs >= maxMs) curMs = 0;
        seekMs(curMs);
        rafId = requestAnimationFrame(tick);
      }};
      rafId = requestAnimationFrame(tick);
    }} else if (rafId) cancelAnimationFrame(rafId);
  }});
  (window.__HF_CONFIG__.events || []).forEach(function (ev) {{
    const btn = document.createElement("button");
    btn.className = "ev-btn";
    const mid = Math.round((ev.start_ms + ev.end_ms) / 2);
    btn.innerHTML = "<span>[" + ev.kind + "] " + ev.event_id + "</span><span>" + (ev.start_ms/1000).toFixed(2) + "s–" + (ev.end_ms/1000).toFixed(2) + "s</span>";
    btn.addEventListener("click", function () {{ playing = false; seekMs(mid); }});
    evList.appendChild(btn);
  }});
  if (window.__HF_CONFIG__.events && window.__HF_CONFIG__.events.length > 0) {{
    const first = window.__HF_CONFIG__.events[0];
    seekMs(Math.round((first.start_ms + first.end_ms) / 2));
  }}
}})();
</script>
</body>
</html>
"""
    out = Path(output_html)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp.html")
    tmp.write_text(html, encoding="utf-8")
    os.replace(tmp, out)
    return out


# ============ 纯 Python stdlib RFC 6455 WebSocket + Chrome DevTools Protocol (CDP) 客户端 ============


class _SimpleCDPClient:
    """零第三方依赖的精简 RFC 6455 WebSocket + Chrome CDP 客户端（用于确定性透明逐帧抓屏）。"""

    def __init__(self, ws_url: str, timeout: float = 30.0) -> None:
        parsed = urllib.parse.urlparse(ws_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query

        self._sock = socket.create_connection((host, port), timeout=timeout)
        self._sock.settimeout(timeout)
        self._msg_id = 0
        self._buf = bytearray()

        # RFC 6455 握手
        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self._sock.sendall(req.encode("ascii"))
        header = b""
        while b"\r\n\r\n" not in header:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise RuntimeError("CDP WebSocket 握手意外断开")
            header += chunk
        head_part, rest = header.split(b"\r\n\r\n", 1)
        if b"101" not in head_part.splitlines()[0]:
            raise RuntimeError(f"CDP WebSocket 握手失败: {head_part.decode('latin1', errors='replace')}")
        self._buf.extend(rest)

    def _recv_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise RuntimeError("CDP WebSocket 读取提前结束")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _send_text(self, text: str) -> None:
        payload = text.encode("utf-8")
        mask_key = os.urandom(4)
        header = bytearray([0x81])  # FIN=1, opcode=1 (text)
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack(">H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack(">Q", length))
        header.extend(mask_key)
        masked = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def _recv_frame(self) -> tuple[int, bytes]:
        b1, b2 = self._recv_exact(2)
        opcode = b1 & 0x0F
        masked = bool(b2 & 0x80)
        length = b2 & 0x7F
        if length == 126:
            length = struct.unpack(">H", self._recv_exact(2))[0]
        elif length == 127:
            length = struct.unpack(">Q", self._recv_exact(8))[0]
        mask_key = self._recv_exact(4) if masked else b""
        data = self._recv_exact(length)
        if masked:
            data = bytes(b ^ mask_key[i & 3] for i, b in enumerate(data))
        return opcode, data

    def call(self, method: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        self._msg_id += 1
        req_id = self._msg_id
        self._send_text(json.dumps({"id": req_id, "method": method, "params": dict(params or {})}))
        while True:
            opcode, data = self._recv_frame()
            if opcode == 0x8:
                raise RuntimeError("CDP 连接已被 Chrome 关闭")
            if opcode == 0x9:  # Ping -> Pong
                self._sock.sendall(b"\x8a\x80\x00\x00\x00\x00")
                continue
            if opcode != 0x1:
                continue
            msg = json.loads(data.decode("utf-8"))
            if msg.get("id") == req_id:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} 报错: {msg['error']}")
                return msg.get("result") or {}

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _cdp_http_json(port: int, path: str, method: str = "GET") -> Any:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request(method, path)
        resp = conn.getresponse()
        body = resp.read().decode("utf-8", errors="replace")
        if resp.status >= 400:
            raise RuntimeError(f"CDP HTTP {path} -> {resp.status}: {body[:200]}")
        return json.loads(body)
    finally:
        conn.close()


def _probe_valid_media(path: Path) -> bool:
    if not path.is_file() or path.stat().st_size < 128:
        return False
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return True
    proc = subprocess.run(
        [ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_name", "-of", "csv=p=0", str(path)],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode == 0 and bool(proc.stdout.strip())


class HyperFramesAdapter:
    """100% 自研、Apache-2.0 永久免费商用 HTML+CSS+GSAP 透明动效渲染器（支持 hyperframes CLI 或 Headless Chrome CDP）。"""

    name = "hyperframes"

    def __init__(
        self,
        *,
        chrome_bin: str | None = None,
        hyperframes_cmd: Sequence[str] | None = None,
        gsap_js_path: str | Path | None = None,
    ) -> None:
        self._hf_cmd = [str(x) for x in hyperframes_cmd] if hyperframes_cmd is not None else find_hyperframes_cli()
        self._chrome_bin = chrome_bin if chrome_bin is not None else find_chrome_binary()
        self._gsap_js_path = gsap_js_path

    def is_available(self) -> tuple[bool, str]:
        if self._hf_cmd:
            return True, f"hyperframes_cli:{' '.join(self._hf_cmd)}"
        if self._chrome_bin and shutil.which("ffmpeg"):
            return True, f"chrome_cdp:{self._chrome_bin}"
        if not self._chrome_bin:
            return False, "未找到 hyperframes CLI 或本机 Chrome/Chromium（请安装 Chrome 或设置 TALKCUT_CHROME_BIN）"
        return False, "找到 Chrome 但缺少 ffmpeg，无法封装透明 ProRes 4444 / VP9 alpha"

    def _start_headless_chrome(self, user_data_dir: Path) -> tuple[subprocess.Popen[bytes], int]:
        if not self._chrome_bin:
            raise HyperFramesUnavailableError("未找到本机 Chrome / Chromium 可执行文件")
        port = _find_free_port()
        cmd = [
            self._chrome_bin,
            "--headless=new",
            f"--remote-debugging-port={port}",
            f"--user-data-dir={user_data_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-networking",
            "--disable-extensions",
            "--disable-sync",
            "--mute-audio",
            "--hide-scrollbars",
            "--allow-file-access-from-files",
            "about:blank",
        ]
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        # 等待 CDP 端口就绪
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"Headless Chrome 启动即退出 (exit={proc.returncode})")
            try:
                _cdp_http_json(port, "/json/version")
                return proc, port
            except Exception:
                time.sleep(0.15)
        proc.terminate()
        raise RuntimeError("等待 Headless Chrome CDP 调试端口超时")

    def _open_page_cdp(self, port: int, html_path: Path, width: int, height: int) -> tuple[_SimpleCDPClient, str]:
        target = _cdp_http_json(port, "/json/new?about:blank", method="PUT")
        ws_url = target["webSocketDebuggerUrl"]
        target_id = target["id"]
        cdp = _SimpleCDPClient(ws_url)
        cdp.call("Page.enable")
        cdp.call("Runtime.enable")
        cdp.call(
            "Emulation.setDeviceMetricsOverride",
            {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": False},
        )
        # 透明通道铁律：强制透明底 Alpha=0！
        cdp.call("Emulation.setDefaultBackgroundColorOverride", {"color": {"r": 0, "g": 0, "b": 0, "a": 0}})
        file_url = html_path.resolve().as_uri()
        cdp.call("Page.navigate", {"url": file_url})

        # 等待 DOM 与 window.__HF_SEEK__ 初始化完成
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            res = cdp.call("Runtime.evaluate", {"expression": "typeof window.__HF_SEEK__ === 'function'", "returnByValue": True})
            if res.get("result", {}).get("value") is True:
                return cdp, target_id
            time.sleep(0.05)
        cdp.close()
        raise RuntimeError(f"页面加载超时，未发现 window.__HF_SEEK__: {html_path}")

    def render_still(
        self,
        window: Mapping[str, Any],
        local_t_s: float,
        canvas: Mapping[str, Any],
        theme_tokens: Mapping[str, Any],
        out_png: str | Path,
    ) -> Path:
        ok, reason = self.is_available()
        if not ok:
            raise HyperFramesUnavailableError(reason)

        w = int(canvas["width"])
        h = int(canvas["height"])
        out = Path(out_png)
        out.parent.mkdir(parents=True, exist_ok=True)
        html_str = compile_window_to_html(window, canvas, theme_tokens, gsap_js_path=self._gsap_js_path)

        with tempfile.TemporaryDirectory(prefix="hf-still-") as tmp_dir:
            tmp_root = Path(tmp_dir)
            html_path = tmp_root / "index.html"
            html_path.write_text(html_str, encoding="utf-8")

            proc, port = self._start_headless_chrome(tmp_root / "chrome_profile")
            try:
                cdp, _ = self._open_page_cdp(port, html_path, w, h)
                try:
                    cdp.call("Runtime.evaluate", {"expression": f"window.__HF_SEEK__({max(0.0, float(local_t_s)):.6f})"})
                    shot = cdp.call("Page.captureScreenshot", {"format": "png", "omitBackground": True})
                    png_bytes = base64.b64decode(shot["data"])
                    tmp_png = out.with_suffix(".tmp.png")
                    tmp_png.write_bytes(png_bytes)
                    os.replace(tmp_png, out)
                finally:
                    cdp.close()
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
        return out

    def _render_window_via_cli(
        self,
        html_dir: Path,
        out_path: Path,
        codec: str,
    ) -> None:
        assert self._hf_cmd is not None
        fmt = "webm" if codec == "vp9_alpha" else "mov"
        cmd = [*self._hf_cmd, "render", str(html_dir), "--format", fmt, "--output", str(out_path)]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0 or not out_path.is_file():
            raise RuntimeError(
                f"hyperframes CLI 渲染失败 (exit={proc.returncode}): {(proc.stderr or proc.stdout).strip()[-400:]}"
            )

    def _render_window_via_cdp(
        self,
        port: int,
        html_path: Path,
        out_path: Path,
        *,
        width: int,
        height: int,
        fps: float,
        frame_count: int,
        codec: str,
    ) -> None:
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise HyperFramesUnavailableError("缺少 ffmpeg，无法编码透明视频流")

        tmp_out = out_path.with_name(f".{out_path.name}.tmp{out_path.suffix}")
        if codec == "vp9_alpha":
            enc_args = [
                "-c:v",
                "libvpx-vp9",
                "-pix_fmt",
                "yuva420p",
                "-auto-alt-ref",
                "0",
                "-crf",
                "24",
                "-b:v",
                "0",
            ]
        else:
            enc_args = [
                "-c:v",
                "prores_ks",
                "-profile:v",
                "4444",
                "-pix_fmt",
                "yuva444p10le",
            ]

        ff_cmd = [
            ffmpeg,
            "-y",
            "-v",
            "error",
            "-f",
            "image2pipe",
            "-vcodec",
            "png",
            "-r",
            f"{fps:.6f}",
            "-i",
            "pipe:0",
            *enc_args,
            str(tmp_out),
        ]

        cdp, target_id = self._open_page_cdp(port, html_path, width, height)
        ff_proc = subprocess.Popen(ff_cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            assert ff_proc.stdin is not None
            for f_idx in range(frame_count):
                t_sec = f_idx / fps
                cdp.call("Runtime.evaluate", {"expression": f"window.__HF_SEEK__({t_sec:.6f})"})
                shot = cdp.call("Page.captureScreenshot", {"format": "png", "omitBackground": True})
                ff_proc.stdin.write(base64.b64decode(shot["data"]))
            ff_proc.stdin.close()
            stderr_bytes = ff_proc.stderr.read() if ff_proc.stderr else b""
            rc = ff_proc.wait(timeout=120)
            if rc != 0 or not tmp_out.is_file():
                raise RuntimeError(
                    f"FFmpeg 封装透明通道失败 (exit={rc}): {stderr_bytes.decode('utf-8', errors='replace')[-400:]}"
                )
            os.replace(tmp_out, out_path)
        finally:
            cdp.close()
            try:
                _cdp_http_json(port, f"/json/close/{target_id}")
            except Exception:
                pass
            for pipe in (ff_proc.stdin, ff_proc.stderr):
                if pipe is not None and not pipe.closed:
                    try:
                        pipe.close()
                    except OSError:
                        pass
            if ff_proc.poll() is None:
                ff_proc.kill()
                try:
                    ff_proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    pass
            if tmp_out.exists():
                tmp_out.unlink(missing_ok=True)

    def render_windows(
        self,
        render_windows: Sequence[Mapping[str, Any]],
        canvas: Mapping[str, Any],
        theme_tokens: Mapping[str, Any],
        out_dir: str | Path,
        *,
        codec: str = "prores_4444",
        cache_dir: str | Path | None = None,
        concurrency: int = 1,
        on_progress: Callable[[int, str, str], None] | None = None,
        dry_compile_only: bool = False,
    ) -> list[dict[str, Any]]:
        """渲染全部稀疏透明窗口（支持 SHA-256 缓存复用 + HTML 产物落盘 + CLI/Chrome CDP 自动路径）。"""

        out_root = Path(out_dir)
        out_root.mkdir(parents=True, exist_ok=True)
        html_root = out_root / "hf_html"
        html_root.mkdir(parents=True, exist_ok=True)
        cache_root = Path(cache_dir) if cache_dir is not None else None
        ext = "webm" if codec == "vp9_alpha" else "mov"
        pix_fmt = "yuva420p" if codec == "vp9_alpha" else "yuva444p10le"

        w = int(canvas["width"])
        h = int(canvas["height"])
        fps = float(canvas["fps"])

        prepared: list[dict[str, Any]] = []
        for win in render_windows:
            win_id = str(win["window_id"])
            win_sha = str(win["window_sha256"])
            win_html_dir = html_root / f"hf_{win_id}"
            win_html_dir.mkdir(parents=True, exist_ok=True)
            html_path = win_html_dir / "index.html"
            html_str = compile_window_to_html(win, canvas, theme_tokens, gsap_js_path=self._gsap_js_path)
            html_path.write_text(html_str, encoding="utf-8")

            out_path = out_root / f"{win_id}.{ext}"
            cached_path = (cache_root / f"{win_sha}.{ext}") if cache_root is not None else None
            cache_hit = bool(cached_path is not None and _probe_valid_media(cached_path))
            if cache_hit and cached_path is not None:
                shutil.copy2(cached_path, out_path)

            prepared.append(
                {
                    "window": win,
                    "window_id": win_id,
                    "window_sha256": win_sha,
                    "html_dir": win_html_dir,
                    "html_path": html_path,
                    "output_path": out_path,
                    "cache_path": cached_path,
                    "cache_hit": cache_hit,
                    "render_seconds": 0.0,
                }
            )

        pending = [item for item in prepared if not item["cache_hit"]]
        if pending and not dry_compile_only:
            ok, reason = self.is_available()
            if not ok:
                raise HyperFramesUnavailableError(reason)

            if self._hf_cmd:
                for idx, item in enumerate(pending, start=1):
                    if on_progress:
                        on_progress(int(round((idx - 1) / len(pending) * 100)), "hyperframes_cli", f"渲染 {item['window_id']}")
                    t0 = time.perf_counter()
                    self._render_window_via_cli(item["html_dir"], item["output_path"], codec)
                    item["render_seconds"] = round(time.perf_counter() - t0, 3)
            else:
                with tempfile.TemporaryDirectory(prefix="hf-chrome-") as chrome_tmp:
                    proc, port = self._start_headless_chrome(Path(chrome_tmp))
                    try:
                        for idx, item in enumerate(pending, start=1):
                            if on_progress:
                                on_progress(int(round((idx - 1) / len(pending) * 100)), "hyperframes_cdp", f"Chrome CDP 渲染 {item['window_id']}")
                            t0 = time.perf_counter()
                            fc = int(item["window"].get("frame_count") or max(1, round(int(item["window"]["duration_ms"]) * fps / 1000.0)))
                            self._render_window_via_cdp(
                                port,
                                item["html_path"],
                                item["output_path"],
                                width=w,
                                height=h,
                                fps=fps,
                                frame_count=fc,
                                codec=codec,
                            )
                            item["render_seconds"] = round(time.perf_counter() - t0, 3)
                    finally:
                        proc.terminate()
                        try:
                            proc.wait(timeout=3.0)
                        except subprocess.TimeoutExpired:
                            proc.kill()

            if cache_root is not None:
                cache_root.mkdir(parents=True, exist_ok=True)
                for item in pending:
                    if item["cache_path"] is not None and item["output_path"].is_file():
                        tmp_c = item["cache_path"].with_suffix(".tmp")
                        shutil.copy2(item["output_path"], tmp_c)
                        os.replace(tmp_c, item["cache_path"])

        return [
            {
                "window_id": item["window_id"],
                "start_ms": int(item["window"]["start_ms"]),
                "end_ms": int(item["window"]["end_ms"]),
                "path": str(item["output_path"]),
                "html_path": str(item["html_path"]),
                "pix_fmt": pix_fmt,
                "window_sha256": item["window_sha256"],
                "backend": self.name,
                "cached": bool(item["cache_hit"]),
                "render_seconds": float(item["render_seconds"]),
            }
            for item in prepared
        ]


__all__ = [
    "HyperFramesAdapter",
    "HyperFramesUnavailableError",
    "compile_window_to_html",
    "export_preview_html",
    "find_chrome_binary",
    "find_hyperframes_cli",
    "solve_spring_py",
]
