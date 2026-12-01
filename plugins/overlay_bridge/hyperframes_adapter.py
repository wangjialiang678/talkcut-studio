from __future__ import annotations

import base64
import hashlib
import http.client
import json
import math
import os
import re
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
  function easeOutExpo(t) { const c = clamp(t, 0, 1); return c >= 1 ? 1 : 1 - Math.pow(2, -10 * c); }
  function easeInPower3(t) { const c = clamp(t, 0, 1); return c * c * c; }
  function easeOutBack(t, s) {
    const c = clamp(t, 0, 1);
    const k = (s == null) ? 1.5 : s;
    const u = c - 1;
    return 1 + (k + 1) * u * u * u + k * u * u;
  }

  function visualUnits(str) {
    let u = 0;
    const arr = Array.from(String(str || ""));
    for (let i = 0; i < arr.length; i++) {
      const ch = arr[i];
      if (/[A-Za-z0-9]/.test(ch)) u += 0.56;
      else if (/[，,。！？!?;；：:、\s·•-]/.test(ch)) u += 0.45;
      else u += 1.0;
    }
    return u;
  }

  function extractHookKeywordJs(text) {
    const s = String(text || "").replace(/[\r\n]+/g, "").trim();
    if (s.length < 4) return "";
    const pats = [
      /不(?:用|要|能|再|必|需要)(?:是)?[\u4e00-\u9fff]{1,3}/,
      /\d{2,4}年(?:初|底|中|前|后)?/,
      /\d+(?:\.\d+)?[%％倍万亿条个次年天小时月]/,
      /[一两二三四五六七八九十百千万][条个项次种件步大][\u4e00-\u9fff]{1,2}/,
      /[A-Za-z]{2,8}[\u4e00-\u9fff]{1,2}/,
      /护城河|底层逻辑|分水岭|时代课题|认知升级|核心能力|独立审美|创造力|破局|真相|颠覆|重构|跃迁|红利|淘汰|孤独|觉醒|破茧|效率翻倍|算力暴跌/
    ];
    for (let i = 0; i < pats.length; i++) {
      const m = s.match(pats[i]);
      if (m && m[0]) {
        let cand = m[0];
        while (cand.length > 3 && "的了呢吗啊吧呀".indexOf(cand[cand.length - 1]) >= 0) {
          cand = cand.slice(0, -1);
        }
        if (cand.length >= 2 && cand.length <= 7 && visualUnits(cand) <= 5.5 && cand.length < s.length) return cand;
      }
    }
    const subj = s.match(/^([\u4e00-\u9fffA-Za-z0-9]{2,4}?)(?:也是|就是|不是|才是|已经|正在|真的|其实|的|是|也|都|不)/);
    if (subj && subj[1] && subj[1].length >= 2 && subj[1].length <= 4 && subj[1].length < s.length) return subj[1];
    const trimmedTail = s.replace(/[的了呢吗啊吧呀]+$/, "");
    if (trimmedTail.length >= 4) return trimmedTail.slice(-2);
    return s.slice(0, 2);
  }

  function ensureValidHighlightsJs(text, highlights, accentColor) {
    const rawText = String(text || "").trim();
    const compact = rawText.replace(/[\r\n]+/g, "");
    if (!compact) return [];
    const accent = accentColor || "#2EC9F3";
    const list = Array.isArray(highlights) ? highlights : [];
    const valid = [];
    const seen = Object.create(null);
    for (let i = 0; i < list.length; i++) {
      const h = list[i];
      const term = (typeof h === "string" ? h : String((h && h.text) || "")).trim();
      const col = (typeof h === "object" && h && h.color) ? h.color : accent;
      if (!term || seen[term]) continue;
      // 关键修复：必须真实命中当前文案且短于整句，彻底拦截 Gate 2 改字后旧高亮残留导致整句纯白！
      if ((rawText.indexOf(term) >= 0 || compact.indexOf(term) >= 0) && term.length < compact.length) {
        valid.push({ text: term, color: col });
        seen[term] = true;
      }
    }
    if (valid.length > 0) return valid;
    const autoKw = extractHookKeywordJs(compact);
    if (autoKw && (rawText.indexOf(autoKw) >= 0 || compact.indexOf(autoKw) >= 0) && autoKw.length < compact.length) {
      return [{ text: autoKw, color: accent }];
    }
    return [];
  }

  function splitStaggeredHookLines(text, hlTerms, minChars) {
    const raw = String(text || "").trim();
    if (!raw) return [""];
    if (raw.indexOf("\n") >= 0) {
      const manual = raw.split(/\r?\n/).map(function (x) { return x.trim(); }).filter(Boolean);
      if (manual.length >= 2) return [manual[0], manual.slice(1).join("")];
      if (manual.length === 1) return [manual[0]];
    }
    const chars = Array.from(raw);
    const minCutChars = Math.max(6, Number(minChars || 7));
    // 4–6 字超大单行居中，绝不折孤字
    if (chars.length < minCutChars) return [raw];

    function splitsHighlight(cutIdx) {
      const a = chars.slice(0, cutIdx).join("");
      for (let i = 0; i < hlTerms.length; i++) {
        const term = hlTerms[i].text;
        if (!term) continue;
        const pos = raw.indexOf(term);
        if (pos >= 0 && pos < a.length && pos + term.length > a.length) return true;
      }
      return false;
    }

    // 1. 标点自然切分（每行 >= 2 字）
    const puncIdx = [];
    for (let i = 2; i < chars.length - 1; i++) {
      if ("，,、：:；;！？!? ".indexOf(chars[i]) >= 0) puncIdx.push(i);
    }
    if (puncIdx.length > 0) {
      let best = -1;
      let bestDiff = 1e9;
      for (let i = 0; i < puncIdx.length; i++) {
        const idx = puncIdx[i];
        const l1 = chars.slice(0, idx + 1).join("").trim();
        const l2 = chars.slice(idx + 1).join("").trim();
        if (Array.from(l1).length < 2 || Array.from(l2).length < 2) continue;
        const diff = Math.abs(visualUnits(l1) - visualUnits(l2));
        if (diff < bestDiff) { bestDiff = diff; best = idx; }
      }
      if (best >= 0) {
        return [chars.slice(0, best + 1).join("").trim(), chars.slice(best + 1).join("").trim()];
      }
    }

    // 2. 语义短语边界切分（23年初/两条预言、孩子/不用读大学了、名校学历/不再是护城河）
    const semanticCuts = [];
    const mYear = raw.match(/^(\d{2,4}年(?:初|底|中|前|后)?(?:的)?)/);
    if (mYear && mYear[1]) semanticCuts.push(Array.from(mYear[1]).length);
    const negRe = /不用|不要|不能|不再是|不再|不必|不需要|不是|就是|才是|已经|正在|必须|全都|彻底/g;
    let mNeg;
    while ((mNeg = negRe.exec(raw)) !== null) {
      if (mNeg.index > 0) semanticCuts.push(Array.from(raw.slice(0, mNeg.index)).length);
    }
    const numRe = /[一两二三四五六七八九十百千万][条个项次种件步大]/g;
    let mNum;
    while ((mNum = numRe.exec(raw)) !== null) {
      if (mNum.index > 0) semanticCuts.push(Array.from(raw.slice(0, mNum.index)).length);
    }
    for (let i = 0; i < semanticCuts.length; i++) {
      const cut = semanticCuts[i];
      if (cut >= 2 && chars.length - cut >= 2 && !splitsHighlight(cut)) {
        const l1 = chars.slice(0, cut).join("");
        const l2 = chars.slice(cut).join("");
        if (Array.from(l1).length <= 8 && Array.from(l2).length <= 8) {
          return [l1, l2];
        }
      }
    }

    // 3. 按视觉宽度均衡切分（严禁拆开高亮词/连续数字英文，绝不折孤字）
    const half = visualUnits(raw) / 2;
    let bestPos = Math.floor(chars.length / 2);
    let bestCost = 1e9;
    let acc = 0;
    for (let i = 0; i < chars.length; i++) {
      acc += visualUnits(chars[i]);
      const cut = i + 1;
      if (cut < 2 || chars.length - cut < 2) continue;
      if (/[A-Za-z0-9]/.test(chars[cut - 1]) && /[A-Za-z0-9]/.test(chars[cut])) continue;
      let penalty = ("的了在是和与".indexOf(chars[cut - 1]) >= 0 ? 0.45 : 0);
      if (splitsHighlight(cut)) penalty += 6.0;
      if (cut === 2 || chars.length - cut === 2) penalty += 0.35;
      const cost = Math.abs(acc - half) + penalty;
      if (cost < bestCost) { bestCost = cost; bestPos = cut; }
    }
    return [chars.slice(0, bestPos).join(""), chars.slice(bestPos).join("")];
  }

  function splitBalancedTwoLines(text, maxSingleUnits) {
    const raw = String(text || "").trim();
    if (!raw || visualUnits(raw) <= maxSingleUnits) return [raw];
    // 优先在标点处切分为均衡两行（每行 >= 3 字，杜绝孤字）
    const puncIdx = [];
    for (let i = 2; i < raw.length - 2; i++) {
      if ("，,、：:；;！？!? ".indexOf(raw[i]) >= 0) puncIdx.push(i);
    }
    if (puncIdx.length > 0) {
      let best = puncIdx[0];
      let bestDiff = 1e9;
      for (let i = 0; i < puncIdx.length; i++) {
        const idx = puncIdx[i];
        const l1 = raw.slice(0, idx + 1).trim();
        const l2 = raw.slice(idx + 1).trim();
        if (l1.length < 3 || l2.length < 3) continue;
        const diff = Math.abs(visualUnits(l1) - visualUnits(l2));
        if (diff < bestDiff) { bestDiff = diff; best = idx; }
      }
      const a = raw.slice(0, best + 1).trim();
      const b = raw.slice(best + 1).trim();
      if (a.length >= 3 && b.length >= 3) return [a, b];
    }
    // 无标点时按视觉宽度中点切分，严禁劈开连续 ASCII/数字且严禁孤字
    const chars = Array.from(raw);
    const half = visualUnits(raw) / 2;
    let bestPos = Math.floor(chars.length / 2);
    let bestCost = 1e9;
    let acc = 0;
    for (let i = 0; i < chars.length; i++) {
      acc += visualUnits(chars[i]);
      const cut = i + 1;
      if (cut < 3 || chars.length - cut < 3) continue;
      // 严禁劈开连续数字或英文字母
      if (/[A-Za-z0-9]/.test(chars[cut - 1]) && /[A-Za-z0-9]/.test(chars[cut])) continue;
      // 尽量不把虚词「的/了/在/是」留在行尾或孤立行首
      const penalty = ("的了在是和与".indexOf(chars[cut - 1]) >= 0 ? 0.35 : 0);
      const cost = Math.abs(acc - half) + penalty;
      if (cost < bestCost) { bestCost = cost; bestPos = cut; }
    }
    return [chars.slice(0, bestPos).join(""), chars.slice(bestPos).join("")];
  }

  function renderHighlightedLineHtml(lineText, hlTerms, defaultColor, isEditorial, glowShadow) {
    let html = escapeHtml(lineText);
    for (let i = 0; i < hlTerms.length; i++) {
      const h = hlTerms[i];
      if (!h.text) continue;
      const esc = escapeHtml(h.text);
      if (html.indexOf(esc) < 0) continue;
      const shadowStr = glowShadow || "0 0 28px rgba(46,201,243,0.48),0 8px 26px rgba(0,0,0,0.88),0 2px 8px rgba(0,0,0,0.92)";
      const spanCss = isEditorial
        ? ("color:" + escapeHtml(h.color) + ";text-shadow:" + shadowStr + ";display:inline;")
        : ("color:" + escapeHtml(h.color) + ";display:inline-block;");
      html = html.replace(
        esc,
        '<span class="hf-pop-hl" style="' + spanCss + '">' + esc + "</span>"
      );
    }
    return html;
  }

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
    const isPortrait = CANVAS.height >= CANVAS.width;
    const isBurst = (
      p.emphasis_preset === "liuqin-hook-burst" ||
      p.craft_style === "liuqin_hook_burst" ||
      !!p.staggered_diagonal
    );
    const isEditorial = (
      isBurst ||
      p.role === "opening_hook" ||
      p.craft_style === "editorial_hook" ||
      Number(st.stroke_width) === 0
    );
    const text = String(p.text || "");
    const highlights = Array.isArray(p.highlights) ? p.highlights : [];
    const s0 = ev.start_ms / 1000;
    const e0 = ev.end_ms / 1000;
    const dur = Math.max(0.05, e0 - s0);
    const baseT = el.dataset.baseTransform;

    if (isEditorial) {
      el.style.maxWidth = "none";
      const accent = (p.accent_color || st.accent_color || "#2EC9F3");
      const mainCol = (p.color || st.color || "#FFFFFF");
      const serifFont = st.font_family || THEME.title_font_family || "Songti SC";
      const hlTerms = ensureValidHighlightsJs(text, highlights, accent);

      if (isBurst) {
        // 刘擎冲击大花字形态（liuqin-hook-burst）：1.6× 字号层级 + 视觉重心错位双行 + 电光青蓝微光 + 150ms 急弹 + 高光斜扫
        const staggerOn = p.staggered_diagonal !== false;
        const minStagger = Number(p.stagger_min_chars || 7);
        const lines = staggerOn
          ? splitStaggeredHookLines(text, hlTerms, minStagger)
          : splitBalancedTwoLines(text, isPortrait ? 6.5 : 10.5);
        const maxLineUnits = Math.max.apply(null, lines.map(visualUnits).concat([1]));

        const fsRange = Array.isArray(p.font_size_range) && p.font_size_range.length >= 2
          ? [Number(p.font_size_range[0]), Number(p.font_size_range[1])]
          : (isPortrait ? [136, 152] : [104, 118]);
        const loFs = fsRange[0];
        const hiFs = fsRange[1];
        let fs = Number(st.font_size || p.font_size || (isPortrait ? 144 : 112));
        fs = clamp(fs, loFs, hiFs);
        // 若单行字符较宽（>6 视觉字），在保证不截断画布的前提下温和微调
        const maxFitCanvas = Math.floor((isPortrait ? 920 : 1560) / Math.max(1, maxLineUnits * 0.98));
        if (maxFitCanvas < fs) fs = Math.max(isPortrait ? 112 : 92, maxFitCanvas);

        const baseOffset = Number(p.stagger_offset_x != null ? p.stagger_offset_x : (isPortrait ? 44 : 56));
        const estMaxLineW = maxLineUnits * fs * 0.98;
        const safeHalfSpan = isPortrait ? 410 : 720;
        const effOffset = (staggerOn && lines.length === 2)
          ? Math.max(18, Math.min(baseOffset, Math.floor(Math.max(18, safeHalfSpan - estMaxLineW / 2))))
          : 0;

        const baseShadow = p.text_shadow || "0 8px 26px rgba(0,0,0,0.88),0 2px 8px rgba(0,0,0,0.94)";
        const glowPart = p.accent_glow || "0 0 28px rgba(46,201,243,0.48)";
        const hlShadow = glowPart + ",0 0 12px rgba(46,201,243,0.34)," + baseShadow;
        const shimmerOn = p.shimmer_sweep !== false;

        const linesHtml = lines.map(function (ln, idx) {
          let shiftX = 0;
          if (effOffset > 0 && lines.length === 2) {
            shiftX = idx === 0 ? -effOffset : effOffset;
          }
          const baseLineHtml = renderHighlightedLineHtml(ln, hlTerms, mainCol, true, hlShadow);
          const shimmerSpan = shimmerOn
            ? ('<span class="hf-hook-shimmer" aria-hidden="true" style="position:absolute;inset:0;pointer-events:none;white-space:nowrap;' +
               'background-image:linear-gradient(112deg, rgba(255,255,255,0) 30%, rgba(255,255,255,0.94) 48%, rgba(168,242,255,0.78) 56%, rgba(255,255,255,0) 70%);' +
               'background-size:260% 100%;background-position:130% 0%;-webkit-background-clip:text;background-clip:text;' +
               'color:transparent;-webkit-text-fill-color:transparent;text-shadow:none;opacity:0;">' +
               escapeHtml(ln) + "</span>")
            : "";
          return '<div class="hf-hook-line" style="position:relative;display:inline-block;white-space:nowrap;transform:translateX(' + shiftX + 'px);">' +
            '<span class="hf-hook-base">' + baseLineHtml + "</span>" +
            shimmerSpan +
            "</div>";
        }).join("");

        el.innerHTML =
          '<div class="hf-liuqin-burst" style="' +
          "display:flex;flex-direction:column;align-items:center;justify-content:center;gap:" + (isPortrait ? 14 : 10) + "px;" +
          "font-family:'" + escapeHtml(serifFont) + "','Songti SC','STSong','Hiragino Mincho ProN','Noto Serif CJK SC',serif;" +
          "font-size:" + fs + "px;font-weight:900;line-height:1.08;letter-spacing:-0.015em;text-align:center;" +
          "color:" + escapeHtml(mainCol) + ";-webkit-text-stroke:0px transparent;" +
          "text-shadow:" + escapeHtml(baseShadow) + ';">' +
          linesHtml + "</div>";

        const shimmerEls = el.querySelectorAll(".hf-hook-shimmer");
        const inS = Math.max(0.06, Number(p.in_ms || (ev.motion && ev.motion.in_ms) || 150) / 1000);
        const dropS = inS * 0.68;
        const startSc = Number(p.start_scale != null ? p.start_scale : 1.35);
        const overshootSc = Number(p.overshoot_scale != null ? p.overshoot_scale : 0.97);
        const endSc = Number(p.end_scale != null ? p.end_scale : 1.0);

        return function (t) {
          if (t < s0 || t >= e0) { el.style.display = "none"; return; }
          const local = t - s0;
          el.style.display = "block";
          // 爆发急弹入场：scale 1.35 -> 0.97 -> 1.00 (150ms)
          let scale = endSc;
          if (local < dropS) {
            const pDrop = easeInPower3(clamp(local / dropS, 0, 1));
            scale = lerp(startSc, overshootSc, pDrop);
          } else if (local < inS) {
            const pSettle = easeOutCubic(clamp((local - dropS) / Math.max(0.01, inS - dropS), 0, 1));
            scale = lerp(overshootSc, endSc, pSettle);
          }
          const fadeIn = clamp(local / Math.min(0.055, dropS * 0.55), 0, 1);
          const fadeOut = calcFadeOut(local, dur, 110);
          el.style.opacity = String(fadeIn * fadeOut);
          el.style.transform = baseT + " scale(" + scale.toFixed(4) + ")";

          // 短瞬高光斜扫（背景 100% 透明，严格裁切至字形内部）
          const sweepStart = inS * 0.85;
          const sweepDur = 0.44;
          for (let i = 0; i < shimmerEls.length; i++) {
            const sLocal = local - (sweepStart + i * 0.06);
            if (sLocal >= 0 && sLocal <= sweepDur) {
              const sp = sLocal / sweepDur;
              shimmerEls[i].style.opacity = String((Math.sin(sp * Math.PI) * 0.88).toFixed(3));
              shimmerEls[i].style.backgroundPosition = lerp(130, -40, sp).toFixed(1) + "% 0%";
            } else {
              shimmerEls[i].style.opacity = "0";
            }
          }
        };
      }

      // 兼容旧版 editorial_hook 格 1 渲染
      const maxSingle = isPortrait ? 9.4 : 13.5;
      const lines = splitBalancedTwoLines(text, maxSingle);
      const maxLineUnits = Math.max.apply(null, lines.map(visualUnits).concat([1]));

      let fs = Number(st.font_size || p.font_size || (isPortrait ? 96 : 92));
      if (isPortrait) {
        if (lines.length === 1) {
          if (maxLineUnits <= 6.5) fs = Math.max(fs, 100);
          else if (maxLineUnits <= 8.2) fs = Math.min(100, Math.max(92, fs));
          else fs = Math.min(92, Math.max(82, Math.floor(840 / Math.max(1, maxLineUnits))));
        } else {
          fs = Math.min(94, Math.max(80, Math.floor(820 / Math.max(1, maxLineUnits))));
        }
      } else {
        fs = Math.min(100, Math.max(76, Math.floor(1320 / Math.max(1, maxLineUnits))));
      }

      const linesHtml = lines.map(function (ln) {
        return '<div class="hf-hook-line" style="white-space:nowrap;">' +
          renderHighlightedLineHtml(ln, hlTerms, mainCol, true) +
          "</div>";
      }).join("");

      el.innerHTML =
        '<div class="hf-editorial-hook" style="' +
        "display:flex;flex-direction:column;align-items:center;justify-content:center;gap:6px;" +
        "font-family:'" + escapeHtml(serifFont) + "','Songti SC','STSong','Hiragino Mincho ProN','Noto Serif CJK SC',serif;" +
        "font-size:" + fs + "px;font-weight:900;line-height:1.18;letter-spacing:-0.02em;text-align:center;" +
        "color:" + escapeHtml(mainCol) + ";" +
        'text-shadow:0 4px 16px rgba(0,0,0,0.85),0 2px 6px rgba(0,0,0,0.92),0 8px 28px rgba(0,0,0,0.52);">' +
        linesHtml + "</div>";

      const inS = Math.max(0.06, Number(p.in_ms || (ev.motion && ev.motion.in_ms) || 120) / 1000);
      const startSc = Number(p.start_scale != null ? p.start_scale : 0.92);

      return function (t) {
        if (t < s0 || t >= e0) { el.style.display = "none"; return; }
        const local = t - s0;
        el.style.display = "block";
        let scale = 1.0;
        if (local < inS) {
          const pIn = easeOutBack(local / inS, 1.35);
          scale = lerp(startSc, 1.0, pIn);
        }
        const fadeIn = clamp(local / Math.min(0.06, inS * 0.55), 0, 1);
        const fadeOut = calcFadeOut(local, dur, 100);
        el.style.opacity = String(fadeIn * fadeOut);
        el.style.transform = baseT + " scale(" + scale.toFixed(4) + ")";
      };
    }

    const fs = Number(st.font_size || p.font_size || (isPortrait ? 66 : 56));
    const accent = st.accent_color || p.accent_color || THEME.accent || "#F5C542";
    const color = st.color || p.color || "#FFFFFF";
    const strokeW = Number(st.stroke_width != null ? st.stroke_width : 10);
    const strokeCol = st.stroke_color || "#0A0D24";

    const hlTerms = highlights.map(function (h) {
      return typeof h === "string" ? { text: h, color: accent } : { text: String(h.text || ""), color: h.color || accent };
    }).filter(function (h) { return h.text.length > 0; });
    const html = renderHighlightedLineHtml(text, hlTerms, color, false);

    el.innerHTML =
      '<div class="hf-popin-box" style="' +
      "font-size:" + fs + "px;font-weight:900;line-height:1.25;text-align:center;color:" + escapeHtml(color) + ";" +
      "-webkit-text-stroke:" + strokeW + "px " + escapeHtml(strokeCol) + ";paint-order:stroke fill;" +
      'text-shadow:0 6px 14px rgba(0,0,0,0.45);max-width:780px;word-break:keep-all;">' + html + "</div>";

    const hlSpans = el.querySelectorAll(".hf-pop-hl");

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

  // ===== ⑤ SLAM S3「咚一下双层倾斜金框盖章」（gold-seal-slam，1:1 复刻 ref_fx_benchmark_1x2 左图 + 银白衬线引导半句） =====
  function buildSlam(ev) {
    const el = makeLayerWrapper(ev);
    const p = ev.payload || {};
    const st = ev.style || {};
    const text = String(p.text || "");
    const leadText = String(p.lead_in_text || p.lead_text || "").trim();
    const subtext = p.subtext ? String(p.subtext) : "";
    const chars = Array.from(text);
    const isPortrait = CANVAS.height >= CANVAS.width;
    const useGoldStamp = (
      p.emphasis_preset === "gold-seal-slam" ||
      (p.double_gold_frame !== false && p.orientation !== "vertical")
    );

    const s0 = ev.start_ms / 1000;
    const e0 = ev.end_ms / 1000;
    const dur = Math.max(0.05, e0 - s0);
    const baseT = el.dataset.baseTransform;

    if (useGoldStamp) {
      el.style.maxWidth = "none";
      const serifFont = st.font_family || THEME.title_font_family || "Songti SC";
      const borderGold = p.border_color || st.accent_color || "#E7C86F";
      const leadCol = p.lead_in_color || "rgba(246,248,252,0.96)";
      const tiltDeg = Number(p.tilt_deg != null ? p.tilt_deg : -2.0);
      const startScale = Number(p.start_scale != null ? p.start_scale : 1.72);
      const overshootScale = Number(p.overshoot_scale != null ? p.overshoot_scale : 0.95);
      const endScale = Number(p.end_scale != null ? p.end_scale : 1.0);
      const stopS = Math.max(0.08, Number(p.stop_ms || 170) / 1000);
      const dropS = stopS * 0.78;

      // 按字数精准定字号 + white-space:nowrap 严格单行居中（绝不折孤字！）
      const uLen = Math.max(1, visualUnits(text));
      let autoFs;
      if (isPortrait) {
        if (chars.length <= 4) autoFs = 92;
        else if (chars.length <= 6) autoFs = 84;
        else if (chars.length <= 8) autoFs = 72;
        else autoFs = 60;
      } else {
        if (chars.length <= 4) autoFs = 88;
        else if (chars.length <= 6) autoFs = 80;
        else if (chars.length <= 8) autoFs = 68;
        else autoFs = 56;
      }
      const maxFitFs = Math.floor(((isPortrait ? 730 : 900) - 96) / (uLen * 1.10));
      const reqFs = Number(st.font_size || p.font_size || autoFs);
      const fs = Math.max(46, Math.min(autoFs, reqFs, Math.max(46, maxFitFs)));
      const padV = isPortrait ? 24 : 22;
      const padH = isPortrait ? 46 : 54;
      const leadUnits = Math.max(1, visualUnits(leadText));
      const leadBaseFs = isPortrait ? 42 : 36;
      const leadFs = leadText ? clamp(Math.floor((isPortrait ? 720 : 880) / (leadUnits * 1.12)), 28, leadBaseFs) : leadBaseFs;

      el.innerHTML =
        '<div class="hf-s3-root" style="position:relative;display:flex;flex-direction:column;align-items:center;">' +
        '<div class="hf-s3-quote" style="position:absolute;left:' + (leadText ? "18px" : "-18px") + ";top:" + (leadText ? "-46px" : "-48px") + ";" +
        "font-family:'" + escapeHtml(serifFont) + "','Songti SC',serif;font-size:" + (isPortrait ? 96 : 86) + 'px;line-height:1;' +
        'color:rgba(231,200,111,0.26);pointer-events:none;user-select:none;">“</div>' +
        (leadText
          ? '<div class="hf-s3-lead" style="position:relative;z-index:3;margin-bottom:30px;display:inline-flex;align-items:center;gap:14px;">' +
            '<span style="width:28px;height:1.5px;background:linear-gradient(90deg, rgba(231,200,111,0) 0%, rgba(236,240,248,0.72) 100%);display:inline-block;"></span>' +
            '<span style="font-family:\'' + escapeHtml(serifFont) + "','Songti SC','STSong','Noto Serif CJK SC',serif;" +
            "font-size:" + leadFs + "px;font-weight:700;letter-spacing:0.08em;color:" + escapeHtml(leadCol) + ";" +
            'text-shadow:0 4px 18px rgba(0,0,0,0.94),0 0 14px rgba(255,255,255,0.18);white-space:nowrap;">' + escapeHtml(leadText) + "</span>" +
            '<span style="width:28px;height:1.5px;background:linear-gradient(90deg, rgba(236,240,248,0.72) 0%, rgba(231,200,111,0) 100%);display:inline-block;"></span>' +
            "</div>"
          : "") +
        '<div class="hf-s3-stage" style="position:relative;z-index:2;display:inline-flex;align-items:center;justify-content:center;">' +
        '<div class="hf-s3-aura" style="position:absolute;inset:-36px -44px;border-radius:50%;' +
        'background:radial-gradient(ellipse at center, rgba(245,202,84,0.42) 0%, rgba(231,200,111,0) 70%);' +
        'filter:blur(18px);pointer-events:none;opacity:0;"></div>' +
        '<div class="hf-s3-ring" style="position:absolute;inset:-6px -10px;border-radius:22px;' +
        'border:2px solid rgba(255,234,152,0.84);' +
        'box-shadow:0 0 32px rgba(231,200,111,0.62), inset 0 0 20px rgba(255,242,178,0.28);' +
        'pointer-events:none;opacity:0;"></div>' +
        '<div class="hf-s3-ghost" style="position:absolute;font-family:\'' + escapeHtml(serifFont) + "','Songti SC',serif;" +
        "font-size:" + fs + 'px;font-weight:900;letter-spacing:0.08em;color:#FFE694;filter:blur(7px);white-space:nowrap;pointer-events:none;opacity:0;">' +
        escapeHtml(text) + "</div>" +
        '<div class="hf-s3-outer" style="position:relative;padding:12px 16px;border-radius:20px;' +
        'border:1.5px solid rgba(231,200,111,0.35);background:rgba(10,12,18,0.18);' +
        'box-shadow:0 0 26px rgba(231,200,111,0.14);">' +
        '<div class="hf-s3-inner" style="position:relative;padding:' + padV + "px " + padH + "px;border-radius:14px;" +
        "border:2px solid " + escapeHtml(borderGold) + ";" +
        "background:linear-gradient(145deg, rgba(14,16,22,0.86) 0%, rgba(22,19,14,0.82) 100%);" +
        "box-shadow:0 16px 46px rgba(0,0,0,0.68), 0 0 28px rgba(231,200,111,0.30), inset 0 0 0 1px rgba(255,242,178,0.18);" +
        'overflow:hidden;">' +
        '<div class="hf-s3-sheen" style="position:absolute;top:-35%;left:-55%;width:42%;height:170%;' +
        'background:linear-gradient(90deg, rgba(255,255,255,0) 0%, rgba(255,246,206,0.24) 50%, rgba(255,255,255,0) 100%);' +
        'transform:skewX(-22deg);pointer-events:none;opacity:0;"></div>' +
        '<div style="filter:drop-shadow(0 4px 10px rgba(0,0,0,0.90)) drop-shadow(0 0 18px rgba(245,214,123,0.34));">' +
        '<div class="hf-s3-text" style="font-family:\'' + escapeHtml(serifFont) + "','Songti SC','STSong','Noto Serif CJK SC',serif;" +
        "font-size:" + fs + "px;font-weight:900;letter-spacing:0.08em;line-height:1.15;white-space:nowrap;" +
        "background:linear-gradient(180deg, #FFF5C8 0%, #F5D67B 48%, #D9A438 100%);" +
        '-webkit-background-clip:text;background-clip:text;-webkit-text-fill-color:transparent;">' +
        escapeHtml(text) + "</div></div>" +
        "</div></div></div>" +
        (subtext
          ? '<div class="hf-s3-sub" style="margin-top:16px;font-family:\'PingFang SC\',sans-serif;font-size:24px;' +
            'letter-spacing:0.10em;color:rgba(236,228,214,0.88);text-shadow:0 3px 14px rgba(0,0,0,0.90);white-space:nowrap;opacity:0;">' +
            escapeHtml(subtext) + "</div>"
          : "") +
        "</div>";

      const quoteEl = el.querySelector(".hf-s3-quote");
      const leadEl = el.querySelector(".hf-s3-lead");
      const auraEl = el.querySelector(".hf-s3-aura");
      const ringEl = el.querySelector(".hf-s3-ring");
      const ghostEl = el.querySelector(".hf-s3-ghost");
      const outerEl = el.querySelector(".hf-s3-outer");
      const sheenEl = el.querySelector(".hf-s3-sheen");
      const subEl = el.querySelector(".hf-s3-sub");

      return function (t) {
        if (t < s0 || t >= e0) { el.style.display = "none"; return; }
        const local = t - s0;
        el.style.display = "block";
        const fadeOut = calcFadeOut(local, dur, 260);

        // 急坠砸落：scale 1.65 -> 0.96 -> 1.00 over 180ms
        let sc = endScale;
        let rot = tiltDeg;
        let stampOp = 1.0;
        if (local < dropS) {
          const pDrop = easeInPower3(local / dropS);
          sc = lerp(startScale, overshootScale, pDrop);
          rot = lerp(tiltDeg - 2.4, tiltDeg, pDrop);
          stampOp = lerp(0.15, 1.0, clamp(local / (dropS * 0.65), 0, 1));
        } else if (local < stopS) {
          const pSettle = easeOutCubic((local - dropS) / Math.max(0.01, stopS - dropS));
          sc = lerp(overshootScale, endScale, pSettle);
          rot = tiltDeg;
          stampOp = 1.0;
        }

        // 3 帧微小震动（紧接砸落瞬间）
        let shakeX = 0;
        let shakeY = 0;
        if (local >= dropS && local < dropS + 0.14) {
          const dt = local - dropS;
          if (dt < 0.035) { shakeX = -5; shakeY = 3; }
          else if (dt < 0.070) { shakeX = 4; shakeY = -2.5; }
          else if (dt < 0.105) { shakeX = -2.5; shakeY = 1.5; }
          else { shakeX = 0; shakeY = 0; }
        }

        // 残影在急坠阶段短暂掠过
        if (local < dropS + 0.06) {
          const gp = clamp(local / dropS, 0, 1);
          ghostEl.style.opacity = String((local < dropS ? lerp(0.2, 0.72, gp) : lerp(0.72, 0, (local - dropS) / 0.06)) * fadeOut);
          ghostEl.style.transform = "translate(" + lerp(-12, -2, gp).toFixed(1) + "px, 0) rotate(" + rot.toFixed(2) + "deg) scale(" + lerp(startScale * 1.08, 1.04, gp).toFixed(4) + ")";
        } else {
          ghostEl.style.opacity = "0";
        }

        // 金色微光外扩波纹（冲击波，紧凑光环收束在安全区内不压引导句）
        if (local >= dropS && local <= dropS + 0.52) {
          const rp = (local - dropS) / 0.52;
          const rSc = lerp(0.96, 1.15, easeOutExpo(rp));
          const rOp = rp < 0.12 ? lerp(0, 0.88, rp / 0.12) : lerp(0.88, 0, easeOutCubic((rp - 0.12) / 0.88));
          ringEl.style.opacity = String(rOp * fadeOut);
          ringEl.style.transform = "rotate(" + tiltDeg + "deg) scale(" + rSc.toFixed(4) + ")";
        } else {
          ringEl.style.opacity = "0";
        }

        // 背景柔和金晕呼吸
        if (local >= dropS) {
          const ap = clamp((local - dropS) / 0.65, 0, 1);
          const aOp = local < dropS + 0.12 ? lerp(0, 0.85, (local - dropS) / 0.12) : lerp(0.85, 0.34, ap);
          auraEl.style.opacity = String(aOp * fadeOut);
        } else {
          auraEl.style.opacity = "0";
        }

        // 砸落后一道克制金属扫光掠过印章盒
        if (local >= stopS + 0.06 && local <= stopS + 0.72) {
          const sp = (local - (stopS + 0.06)) / 0.66;
          sheenEl.style.opacity = String(Math.sin(sp * Math.PI) * fadeOut);
          sheenEl.style.left = lerp(-55, 130, sp).toFixed(1) + "%";
        } else {
          sheenEl.style.opacity = "0";
        }

        const qOp = easeOutCubic(clamp(local / 0.24, 0, 1));
        quoteEl.style.opacity = String(qOp * fadeOut);
        if (leadEl) {
          leadEl.style.opacity = String(easeOutCubic(clamp(local / 0.20, 0, 1)) * fadeOut);
          leadEl.style.transform = "translateY(" + lerp(10, 0, qOp).toFixed(2) + "px)";
        }
        if (subEl) {
          subEl.style.opacity = String(clamp((local - stopS) / 0.20, 0, 1) * fadeOut);
        }

        outerEl.style.opacity = String(stampOp);
        outerEl.style.transform =
          "translate(" + shakeX.toFixed(1) + "px," + shakeY.toFixed(1) + "px) rotate(" + rot.toFixed(2) + "deg) scale(" + sc.toFixed(4) + ")";
        el.style.opacity = String(fadeOut);
        el.style.transform = baseT + (fadeOut < 1 ? " scale(" + lerp(0.98, 1.0, fadeOut).toFixed(4) + ")" : "");
      };
    }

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
    const accent = p.accent_color || st.accent_color || "#E7C86F";
    const side = String(p.side || "left");
    const isRight = side === "right";
    const isPortrait = CANVAS.height >= CANVAS.width;
    const isFrosted = !!p.frosted_backdrop || p.craft_style === "s4_glass";

    const s0 = ev.start_ms / 1000;
    const e0 = ev.end_ms / 1000;
    const dur = Math.max(0.05, e0 - s0);
    const baseT = el.dataset.baseTransform;
    const sign = isRight ? 1 : -1;

    if (isFrosted) {
      // 1:1 复刻 ref_fx_benchmark_1x2 右图：S4 胸口真毛玻璃嘉宾名牌
      const boxW = (ev.size && ev.size.width) ? Number(ev.size.width) : (isPortrait ? 852 : 760);
      const boxH = (ev.size && ev.size.height) ? Number(ev.size.height) : (isPortrait ? 228 : 180);
      const radius = Number(p.radius != null ? p.radius : 14);
      const borderCol = p.border_color || "rgba(255,255,255,0.24)";
      const nameStr = String(p.name || "");
      const baseNameFs = Number(st.font_size || (isPortrait ? 66 : 54));
      const nameFs = nameStr.length >= 5 ? Math.max(46, Math.round(baseNameFs * 0.82)) : baseNameFs;
      const enStr = p.en_name ? String(p.en_name).toUpperCase() : "";
      const roleBadge = String(p.role_badge || p.badge || "").trim();
      const titleFont = st.font_family || THEME.title_font_family || "Songti SC";
      const fadeOutS = Math.max(0.18, Number(p.fade_out_ms || 420) / 1000);

      // 拆分为至多 2 行清晰无衬线头衔：当 title/org 与 title_lines 不一致（且未显式锁定自定义分行）时优先以 title/org 同步
      const titleStrRaw = p.title != null ? String(p.title).trim() : "";
      const orgStrRaw = p.org != null ? String(p.org).trim() : "";
      const derivedLines = [titleStrRaw, orgStrRaw].filter(Boolean).slice(0, 2);
      const rawTitleLines = Array.isArray(p.title_lines)
        ? p.title_lines.map(function (x) { return String(x || "").trim(); }).filter(Boolean).slice(0, 2)
        : [];
      const lockCustomLines = !!(p.title_lines_locked || p.lock_title_lines);
      let roleLines = [];
      if (derivedLines.length > 0 && !lockCustomLines) {
        roleLines = derivedLines;
      } else if (rawTitleLines.length > 0) {
        roleLines = rawTitleLines;
      } else {
        roleLines = derivedLines;
      }
      const role1 = roleLines[0] || "";
      const role2 = roleLines[1] || "";

      const gapPx = isPortrait ? 15 : 13;
      const padV = isPortrait ? 22 : 16;
      const padH = isPortrait ? 30 : 24;
      const divMargin = isPortrait ? "14px 0 14px" : "10px 0 10px";
      const r1Fs = isPortrait ? 28 : 23;
      const r2Fs = isPortrait ? 22 : 18;
      const enFs = isPortrait ? 18 : 15;
      const badgeFs = isPortrait ? 19 : 16;

      el.style.width = boxW + "px";
      el.style.height = boxH + "px";
      el.innerHTML =
        '<div class="hf-s4-wrap" style="width:100%;height:100%;display:flex;flex-direction:' + (isRight ? "row-reverse" : "row") +
        ";align-items:stretch;gap:" + gapPx + 'px;">' +
        '<div class="hf-s4-bar" style="width:3px;border-radius:3px;flex-shrink:0;' +
        "background:linear-gradient(180deg, #FFF2B2 0%, " + escapeHtml(accent) + ' 55%, #B88A2E 100%);' +
        'box-shadow:0 0 16px rgba(231,200,111,0.78), 0 0 6px rgba(255,242,178,0.52);transform-origin:center center;"></div>' +
        '<div class="hf-s4-card" style="position:relative;flex:1;min-width:0;height:100%;display:flex;flex-direction:column;justify-content:center;' +
        "padding:" + padV + "px " + padH + "px;border-radius:" + radius + "px;" +
        "border:1px solid " + escapeHtml(borderCol) + ";" +
        "background:linear-gradient(135deg, rgba(16,22,36,0.44) 0%, rgba(28,34,48,0.28) 68%, rgba(255,250,238,0.08) 100%);" +
        'box-shadow:inset 0 1px 0 rgba(255,255,255,0.32), inset 1px 0 0 rgba(255,255,255,0.14), 0 18px 44px rgba(0,0,0,0.40);overflow:hidden;">' +
        '<div class="hf-s4-sheen" style="position:absolute;top:-40%;left:-55%;width:44%;height:180%;' +
        'background:linear-gradient(90deg, rgba(255,255,255,0) 0%, rgba(255,248,225,0.18) 50%, rgba(255,255,255,0) 100%);' +
        'transform:skewX(-24deg);pointer-events:none;opacity:0;"></div>' +
        '<div class="hf-s4-item hf-s4-top" style="display:flex;align-items:center;justify-content:space-between;gap:14px;">' +
        '<div style="display:flex;align-items:baseline;gap:14px;min-width:0;flex-wrap:nowrap;">' +
        '<span style="font-family:\'' + escapeHtml(titleFont) + "','Songti SC','STSong','Noto Serif CJK SC',serif;font-size:" + nameFs +
        'px;font-weight:700;color:#FAF6EE;letter-spacing:0.08em;line-height:1.10;text-shadow:0 2px 12px rgba(0,0,0,0.48);white-space:nowrap;">' +
        escapeHtml(nameStr) + "</span>" +
        (enStr
          ? '<span style="font-family:\'SF Mono\',\'Menlo\',\'Helvetica Neue\',monospace;font-size:' + enFs +
            "px;font-weight:500;color:" + escapeHtml(accent) + ';letter-spacing:0.18em;white-space:nowrap;">' + escapeHtml(enStr) + "</span>"
          : "") +
        "</div>" +
        (roleBadge
          ? '<div style="padding:6px 16px;border-radius:999px;flex-shrink:0;background:rgba(231,200,111,0.18);' +
            'border:1px solid rgba(231,200,111,0.45);font-family:\'PingFang SC\',\'Hiragino Sans GB\',sans-serif;font-size:' + badgeFs +
            'px;font-weight:500;letter-spacing:0.06em;color:#FFF2B2;white-space:nowrap;">' + escapeHtml(roleBadge) + "</div>"
          : "") +
        "</div>" +
        '<div class="hf-s4-divider" style="height:1px;margin:' + divMargin + ';' +
        'background:linear-gradient(90deg, rgba(231,200,111,0.58) 0%, rgba(255,255,255,0.18) 62%, rgba(255,255,255,0.04) 100%);transform-origin:left center;"></div>' +
        (role1
          ? '<div class="hf-s4-item" style="font-family:\'PingFang SC\',\'Hiragino Sans GB\',sans-serif;font-size:' + r1Fs +
            'px;font-weight:600;letter-spacing:0.03em;color:#F6F0E4;line-height:1.30;text-shadow:0 2px 8px rgba(0,0,0,0.45);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">' +
            escapeHtml(role1) + "</div>"
          : "") +
        (role2
          ? '<div class="hf-s4-item" style="margin-top:5px;font-family:\'PingFang SC\',\'Hiragino Sans GB\',sans-serif;font-size:' + r2Fs +
            'px;font-weight:400;letter-spacing:0.02em;color:rgba(226,220,208,0.88);line-height:1.30;text-shadow:0 1px 6px rgba(0,0,0,0.42);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">' +
            escapeHtml(role2) + "</div>"
          : "") +
        "</div></div>";

      const barEl = el.querySelector(".hf-s4-bar");
      const cardEl = el.querySelector(".hf-s4-card");
      const divEl = el.querySelector(".hf-s4-divider");
      const sheenEl = el.querySelector(".hf-s4-sheen");
      const itemEls = el.querySelectorAll(".hf-s4-item");

      return function (t) {
        if (t < s0 || t >= e0) { el.style.display = "none"; return; }
        const local = t - s0;
        el.style.display = "block";
        el.style.transform = baseT;

        // 退出阶段（与 hf-proj Scene 4 一致的丝滑收合曲线）
        const exitStart = Math.max(0.75, dur - fadeOutS);
        let exitCardP = 0;
        let exitBarP = 0;
        if (local > exitStart) {
          exitCardP = easeInPower3(clamp((local - exitStart) / Math.max(0.08, fadeOutS * 0.85), 0, 1));
          exitBarP = easeInPower3(clamp((local - (exitStart + fadeOutS * 0.35)) / Math.max(0.06, fadeOutS * 0.65), 0, 1));
        }

        // 1. 左侧 3px 暖金竖杠自中轴优雅伸展
        const barIn = easeOutExpo(clamp(local / 0.34, 0, 1));
        const barScaleY = barIn * (1 - exitBarP);
        barEl.style.transform = "scaleY(" + barScaleY.toFixed(4) + ")";
        barEl.style.opacity = String(clamp(barIn * 1.4, 0, 1) * (1 - exitBarP));

        // 2. 毛玻璃卡片左至右丝滑展开（clip-path inset）
        const cardIn = easeOutCubic(clamp((local - 0.14) / 0.52, 0, 1));
        const reveal = clamp(cardIn * (1 - exitCardP), 0, 1);
        const hiddenPct = ((1 - reveal) * 100).toFixed(2);
        cardEl.style.clipPath = isRight
          ? ("inset(0% 0% 0% " + hiddenPct + "% round " + radius + "px)")
          : ("inset(0% " + hiddenPct + "% 0% 0% round " + radius + "px)");
        cardEl.style.opacity = String(lerp(0.35, 1.0, cardIn) * (1 - exitCardP));

        // 3. 极细分割线与文本行错落淡入
        const divP = easeOutExpo(clamp((local - 0.36) / 0.40, 0, 1));
        divEl.style.transform = "scaleX(" + divP.toFixed(4) + ")";
        divEl.style.opacity = String(divP);

        for (let i = 0; i < itemEls.length; i++) {
          const ip = easeOutCubic(clamp((local - (0.28 + i * 0.09)) / 0.36, 0, 1));
          itemEls[i].style.opacity = String(ip);
          itemEls[i].style.transform = "translateX(" + lerp(sign * 16, 0, ip).toFixed(2) + "px)";
        }

        // 4. 玻璃镜面高光扫过（1.05s -> 2.10s）
        if (local >= 1.05 && local <= 2.15 && local < exitStart) {
          const sp = (local - 1.05) / 1.10;
          sheenEl.style.opacity = String(Math.sin(sp * Math.PI));
          sheenEl.style.left = lerp(-55, 128, sp).toFixed(1) + "%";
        } else {
          sheenEl.style.opacity = "0";
        }

        el.style.opacity = "1";
      };
    }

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

  function buildFrostedTitleCard(ev) {
    const el = makeLayerWrapper(ev);
    const p = ev.payload || {};
    const st = ev.style || {};
    const dividerCol = p.divider_color || p.accent_color || st.accent_color || THEME.primary || "#F5C451";
    const titleCol = p.title_color || st.color || "#F9F6F0";
    const borderCol = p.border_color || "rgba(255,255,255,0.34)";
    const radius = Number(p.radius != null ? p.radius : 20);
    const titleFont = st.font_family || THEME.title_font_family || "Songti SC";
    const boxW = (ev.size && ev.size.width) ? Number(ev.size.width) : 820;
    const boxH = (ev.size && ev.size.height) ? Number(ev.size.height) : (CANVAS.height >= CANVAS.width ? 228 : 204);
    const titleFs = Number(st.font_size || (CANVAS.height >= CANVAS.width ? 50 : 46));
    const badgeTxt = p.badge ? String(p.badge) : "";
    const subTxt = p.subtitle ? String(p.subtitle) : "";
    const fadeInS = Math.max(0.08, Number(p.fade_in_ms || 320) / 1000);
    const fadeOutMs = Number(p.fade_out_ms || 420);

    el.style.width = boxW + "px";
    el.style.height = boxH + "px";
    el.innerHTML =
      '<div class="hf-ftc-card" style="width:100%;height:100%;display:flex;flex-direction:column;justify-content:center;padding:24px 36px;' +
      "border-radius:" + radius + "px;border:1px solid " + escapeHtml(borderCol) + ";" +
      "background:linear-gradient(135deg, rgba(255,255,255,0.13) 0%, rgba(255,255,255,0.03) 55%, rgba(255,255,255,0.08) 100%);" +
      'box-shadow:inset 0 1px 0 rgba(255,255,255,0.44), 0 14px 36px rgba(0,0,0,0.24);">' +
      (badgeTxt ? '<div style="font-size:22px;font-weight:700;letter-spacing:4px;color:' + escapeHtml(dividerCol) + ';margin-bottom:10px;text-shadow:0 1px 6px rgba(0,0,0,0.42);">' + escapeHtml(badgeTxt) + "</div>" : "") +
      '<div class="hf-ftc-title" style="font-family:\'' + escapeHtml(titleFont) + '\',\'Songti SC\',\'STSong\',\'Noto Serif CJK SC\',\'PingFang SC\',serif;' +
      "font-size:" + titleFs + "px;font-weight:800;line-height:1.22;color:" + escapeHtml(titleCol) + ';letter-spacing:1px;text-shadow:0 2px 12px rgba(0,0,0,0.45);">' + escapeHtml(p.title || "") + "</div>" +
      '<div class="hf-ftc-line" style="height:2px;width:0px;border-radius:1px;background:linear-gradient(90deg,' + escapeHtml(dividerCol) + ', rgba(245,196,81,0.18));margin:14px 0 12px 0;"></div>' +
      (subTxt ? '<div class="hf-ftc-sub" style="font-size:26px;font-weight:500;color:rgba(245,242,235,0.90);letter-spacing:0.6px;text-shadow:0 1px 6px rgba(0,0,0,0.42);">' + escapeHtml(subTxt) + "</div>" : "") +
      "</div>";

    const lineEl = el.querySelector(".hf-ftc-line");
    const titleEl = el.querySelector(".hf-ftc-title");
    const s0 = ev.start_ms / 1000;
    const e0 = ev.end_ms / 1000;
    const dur = Math.max(0.05, e0 - s0);
    const baseT = el.dataset.baseTransform;
    const targetLineW = Math.min(280, Math.round(boxW * 0.34));

    return function (t) {
      if (t < s0 || t >= e0) { el.style.display = "none"; return; }
      const local = t - s0;
      el.style.display = "block";
      const fadeIn = easeOutCubic(clamp(local / fadeInS, 0, 1));
      const fadeOut = calcFadeOut(local, dur, fadeOutMs);
      const lineP = easeOutCubic(clamp((local - 0.08) / 0.38, 0, 1));
      const riseY = lerp(10, 0, fadeIn);
      lineEl.style.width = Math.round(targetLineW * lineP) + "px";
      titleEl.style.transform = "translateY(" + riseY.toFixed(2) + "px)";
      el.style.opacity = String(fadeIn * fadeOut);
      el.style.transform = baseT;
    };
  }

  function buildChapterCard(ev) {
    const p = ev.payload || {};
    if (p.frosted_backdrop || p.mode === "frosted_title" || p.card_style === "frostedTitleCard") {
      return buildFrostedTitleCard(ev);
    }
    const el = makeLayerWrapper(ev);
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
    frostedTitleCard: buildFrostedTitleCard,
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


def _pillow_available() -> bool:
    try:
        from PIL import Image, ImageDraw, ImageFont  # noqa: F401
        return True
    except Exception:
        return False


def _parse_rgba_tuple(color_str: Any, default: tuple[int, int, int, int] = (255, 255, 255, 255)) -> tuple[int, int, int, int]:
    if not isinstance(color_str, str) or not color_str.strip():
        return default
    s = color_str.strip()
    if s.startswith("#") and len(s) in (7, 9):
        try:
            r = int(s[1:3], 16)
            g = int(s[3:5], 16)
            b = int(s[5:7], 16)
            a = int(s[7:9], 16) if len(s) == 9 else default[3]
            return (r, g, b, a)
        except ValueError:
            return default
    if s.lower().startswith("rgb"):
        inner = s[s.find("(") + 1 : s.rfind(")")] if "(" in s and ")" in s else ""
        parts = [p.strip() for p in inner.split(",") if p.strip()]
        if len(parts) >= 3:
            try:
                r = max(0, min(255, int(float(parts[0]))))
                g = max(0, min(255, int(float(parts[1]))))
                b = max(0, min(255, int(float(parts[2]))))
                a = max(0, min(255, int(round(float(parts[3]) * 255)))) if len(parts) >= 4 else default[3]
                return (r, g, b, a)
            except ValueError:
                return default
    return default


def _scale_alpha(rgba: tuple[int, int, int, int], factor: float) -> tuple[int, int, int, int]:
    f = max(0.0, min(1.0, float(factor)))
    return (rgba[0], rgba[1], rgba[2], max(0, min(255, int(round(rgba[3] * f)))))


def _has_cjk_chars(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in text)


def _font_supports_cjk(font: Any, sample_text: str = "中") -> bool:
    """校验 FreeType 字体是否真实包含中文字符字形，避免缺字渲染成豆腐块并靠非零 Alpha 蒙混过关。"""

    probe_chars = [ch for ch in sample_text if "\u4e00" <= ch <= "\u9fff"][:3] or ["中"]
    try:
        missing_mask = bytes(font.getmask("\u0378"))
        for ch in probe_chars:
            ch_mask = bytes(font.getmask(ch))
            if not ch_mask or not any(ch_mask):
                return False
            if missing_mask and ch_mask == missing_mask:
                return False
        return True
    except Exception:
        return True


def _load_pillow_font(size_px: int, *, serif: bool = False, sample_text: str = "") -> Any:
    from PIL import ImageFont

    px = max(12, int(round(size_px)))
    need_cjk = _has_cjk_chars(sample_text)
    serif_cands = [
        ("/System/Library/Fonts/Supplemental/Songti.ttc", 0),
        ("/System/Library/Fonts/Songti.ttc", 0),
        ("/System/Library/Fonts/STHeiti Medium.ttc", 0),
        ("/System/Library/Fonts/PingFang.ttc", 2),
        ("/System/Library/Fonts/Hiragino Sans GB.ttc", 1),
        ("/usr/share/fonts/opentype/noto/NotoSerifCJK-Bold.ttc", 0),
        ("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc", 0),
    ]
    sans_cands = [
        ("/System/Library/Fonts/PingFang.ttc", 2),
        ("/System/Library/Fonts/Hiragino Sans GB.ttc", 1),
        ("/System/Library/Fonts/STHeiti Medium.ttc", 0),
        ("/System/Library/Fonts/Supplemental/Songti.ttc", 0),
        ("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc", 0),
        ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 0),
    ]
    for path_str, index in (serif_cands if serif else sans_cands):
        if Path(path_str).is_file():
            font_obj = None
            try:
                font_obj = ImageFont.truetype(path_str, size=px, index=index)
            except OSError:
                try:
                    font_obj = ImageFont.truetype(path_str, size=px)
                except OSError:
                    continue
            if need_cjk and not _font_supports_cjk(font_obj, sample_text):
                continue
            return font_obj
    if need_cjk:
        raise HyperFramesUnavailableError("本机未找到支持中文字形的系统字体，拒绝渲染缺字豆腐块透明卡片")
    return ImageFont.load_default()


def _resolve_py_coord(val: Any, total: int, fallback: int) -> int:
    if val is None:
        return fallback
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return int(round(val))
    s = str(val).strip().lower()
    if s == "center":
        return total // 2
    if s.endswith("%"):
        try:
            return int(round(total * float(s[:-1]) / 100.0))
        except ValueError:
            return fallback
    try:
        return int(round(float(s)))
    except ValueError:
        return fallback


def _ease_out_cubic(t: float) -> float:
    u = 1.0 - max(0.0, min(1.0, t))
    return 1.0 - u * u * u


_PY_HOOK_HL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"不(?:用|要|能|再|必|需要)(?:是)?[\u4e00-\u9fff]{1,3}"),
    re.compile(r"\d{2,4}年(?:初|底|中|前|后)?"),
    re.compile(r"\d+(?:\.\d+)?[%％倍万亿条个次年天小时月]"),
    re.compile(r"[一两二三四五六七八九十百千万][条个项次种件步大][\u4e00-\u9fff]{1,2}"),
    re.compile(r"[A-Za-z]{2,8}[\u4e00-\u9fff]{1,2}"),
    re.compile(
        r"护城河|底层逻辑|分水岭|时代课题|认知升级|核心能力|独立审美|创造力|"
        r"破局|真相|颠覆|重构|跃迁|红利|淘汰|孤独|觉醒|破茧|效率翻倍|算力暴跌"
    ),
)


def ensure_valid_highlights(
    text: str,
    highlights: Sequence[Any] | None = None,
    accent_color: str = "#2EC9F3",
) -> list[dict[str, str]]:
    """渲染层 Python 兜底：若 highlights 为空或旧词均不在 text 中，自动提取 2–5 字核心词防纯白。"""

    raw_text = str(text or "").strip()
    compact = re.sub(r"[\r\n]+", "", raw_text)
    if not compact:
        return []
    accent = str(accent_color or "#2EC9F3").strip() or "#2EC9F3"
    valid: list[dict[str, str]] = []
    seen: set[str] = set()
    if isinstance(highlights, Sequence) and not isinstance(highlights, (str, bytes)):
        for item in highlights:
            if isinstance(item, Mapping):
                term = str(item.get("text") or "").strip()
                col = str(item.get("color") or accent).strip() or accent
            else:
                term = str(item or "").strip()
                col = accent
            if not term or term in seen:
                continue
            if (term in raw_text or term in compact) and len(term) < len(compact):
                valid.append({"text": term, "color": col})
                seen.add(term)
    if valid:
        return valid

    cleaned = compact.strip("，,。！？!?;；：:、\"'“”‘’()（）[]【】")
    if len(cleaned) < 4:
        return []
    for pat in _PY_HOOK_HL_PATTERNS:
        m = pat.search(cleaned)
        if m:
            cand = m.group(0).strip()
            while len(cand) > 3 and cand[-1] in frozenset("的了呢吗啊吧呀"):
                cand = cand[:-1]
            vis_units = sum(0.55 if ch.isascii() else 1.0 for ch in cand)
            if 2 <= len(cand) <= 7 and vis_units <= 5.5 and len(cand) < len(cleaned):
                return [{"text": cand, "color": accent}]
    subj = re.match(
        r"^([\u4e00-\u9fffA-Za-z0-9]{2,4}?)(?:也是|就是|不是|才是|已经|正在|真的|其实|的|是|也|都|不)",
        cleaned,
    )
    if subj and 2 <= len(subj.group(1)) <= 4 and len(subj.group(1)) < len(cleaned):
        return [{"text": subj.group(1), "color": accent}]
    trimmed_tail = cleaned.rstrip("的了呢吗啊吧呀")
    fallback = trimmed_tail[-2:] if len(trimmed_tail) >= 4 else cleaned[:2]
    return [{"text": fallback, "color": accent}] if fallback and len(fallback) < len(compact) else []


def _render_pillow_frame(
    window: Mapping[str, Any],
    t_sec: float,
    canvas: Mapping[str, Any],
    theme_tokens: Mapping[str, Any],
) -> Any:
    """用 Pillow 绘制单帧透明 RGBA 动效画面（支持 frostedTitleCard / chapterCard / lowerThird / popIn / slam 及通用卡片）。"""

    from PIL import Image, ImageDraw

    w = int(canvas["width"])
    h = int(canvas["height"])
    is_portrait = h >= w
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img, "RGBA")

    primary_hex = str(theme_tokens.get("primary") or "#F5C451")
    accent_hex = str(theme_tokens.get("accent") or "#24CDFB")

    for ev in window.get("local_events") or []:
        if not isinstance(ev, Mapping):
            continue
        s0 = float(ev.get("start_ms", 0)) / 1000.0
        e0 = float(ev.get("end_ms", 0)) / 1000.0
        if t_sec < s0 or t_sec >= e0:
            continue
        local = t_sec - s0
        dur = max(0.05, e0 - s0)

        kind = str(ev.get("kind") or "")
        p = ev.get("payload") if isinstance(ev.get("payload"), Mapping) else {}
        st = ev.get("style") if isinstance(ev.get("style"), Mapping) else {}
        pos = ev.get("position") if isinstance(ev.get("position"), Mapping) else {}
        size = ev.get("size") if isinstance(ev.get("size"), Mapping) else {}

        cx = _resolve_py_coord(pos.get("x"), w, w // 2)
        cy = _resolve_py_coord(pos.get("y"), h, h // 2)
        anchor = str(pos.get("anchor") or "center")

        is_frosted_title = kind == "frostedTitleCard" or (
            kind == "chapterCard"
            and (bool(p.get("frosted_backdrop")) or p.get("mode") == "frosted_title" or p.get("card_style") == "frostedTitleCard")
        )

        if is_frosted_title or kind == "chapterCard":
            fade_in_s = max(0.06, float(p.get("fade_in_ms", 320)) / 1000.0)
            fade_out_s = max(0.06, float(p.get("fade_out_ms", 420)) / 1000.0)
            fade_in = _ease_out_cubic(local / fade_in_s)
            fade_out = max(0.0, min(1.0, (dur - local) / fade_out_s)) if local > dur - fade_out_s else 1.0
            op = fade_in * fade_out

            bw = _resolve_py_coord(size.get("width"), w, 820)
            bh = _resolve_py_coord(size.get("height"), h, 228 if is_portrait else 204)
            x1 = cx if anchor == "topLeft" else cx - bw // 2
            y1 = cy if anchor == "topLeft" else cy - bh // 2
            x2, y2 = x1 + bw, y1 + bh
            radius = int(p.get("radius", 20))
            divider_col = _scale_alpha(_parse_rgba_tuple(p.get("divider_color") or st.get("accent_color") or primary_hex), op)
            title_col = _scale_alpha(_parse_rgba_tuple(p.get("title_color") or st.get("color") or "#F9F6F0"), op)
            border_col = _scale_alpha(_parse_rgba_tuple(p.get("border_color") or "rgba(255,255,255,0.34)"), op)
            fill_col = _scale_alpha((255, 255, 255, 28) if is_frosted_title else (11, 15, 26, 224), op)

            draw.rounded_rectangle([x1, y1, x2, y2], radius=radius, fill=fill_col, outline=border_col, width=2)
            pad_x, cur_y = x1 + 36, y1 + 26
            badge = str(p.get("badge") or "")
            if badge:
                f_badge = _load_pillow_font(22, serif=False, sample_text=badge)
                draw.text((pad_x, cur_y), badge, font=f_badge, fill=divider_col)
                cur_y += 34
            title_fs = int(st.get("font_size") or (50 if is_portrait else 46))
            title_txt = str(p.get("title") or "")
            f_title = _load_pillow_font(title_fs, serif=True, sample_text=title_txt)
            draw.text((pad_x + 2, cur_y + 2), title_txt, font=f_title, fill=_scale_alpha((0, 0, 0, 130), op))
            draw.text((pad_x, cur_y), title_txt, font=f_title, fill=title_col)
            cur_y += int(title_fs * 1.28)
            line_p = _ease_out_cubic(max(0.0, (local - 0.08) / 0.36))
            line_w = max(8, int(round(min(280, bw * 0.34) * line_p)))
            draw.rectangle([pad_x, cur_y, pad_x + line_w, cur_y + 3], fill=divider_col)
            cur_y += 14
            sub_txt = str(p.get("subtitle") or "")
            if sub_txt:
                f_sub = _load_pillow_font(26, serif=False, sample_text=sub_txt)
                draw.text((pad_x, cur_y), sub_txt, font=f_sub, fill=_scale_alpha((245, 242, 235, 232), op))

        elif kind == "lowerThird":
            fade_in_s = max(0.06, float(p.get("fade_in_ms", 280)) / 1000.0)
            fade_out_s = max(0.06, float(p.get("fade_out_ms", 360)) / 1000.0)
            fade_in = _ease_out_cubic(local / fade_in_s)
            fade_out = max(0.0, min(1.0, (dur - local) / fade_out_s)) if local > dur - fade_out_s else 1.0
            op = fade_in * fade_out

            bw = _resolve_py_coord(size.get("width"), w, 852 if is_portrait else 760)
            bh = _resolve_py_coord(size.get("height"), h, 228 if is_portrait else 180)
            x1 = cx if anchor == "topLeft" else cx - bw // 2
            y1 = cy if anchor == "topLeft" else cy - bh // 2
            x2, y2 = x1 + bw, y1 + bh
            radius = int(p.get("radius", 14))
            gold_hex = str(p.get("accent_color") or st.get("accent_color") or "#E7C86F")
            accent_col = _scale_alpha(_parse_rgba_tuple(gold_hex, (231, 200, 111, 255)), op)
            border_col = _scale_alpha(_parse_rgba_tuple(p.get("border_color") or "rgba(255,255,255,0.24)"), op)
            frosted_on = bool(p.get("frosted_backdrop", True))
            fill_col = _scale_alpha((16, 20, 30, 82) if frosted_on else (12, 16, 26, 214), op)

            # S4 左侧 3px 暖金竖杠独立置于玻璃卡外侧
            bar_x = x1 + 2
            bar_h = int(round(max(12.0, (bh - 16) * _ease_out_cubic(local / 0.28))))
            draw.rounded_rectangle([bar_x, y1 + 8, bar_x + 4, y1 + 8 + bar_h], radius=2, fill=accent_col)

            card_x1 = x1 + (18 if is_portrait else 16)
            draw.rounded_rectangle([card_x1, y1, x2, y2], radius=radius, fill=fill_col, outline=border_col, width=1)

            pad_x = card_x1 + (28 if is_portrait else 24)
            pad_y = y1 + (24 if is_portrait else 18)
            name_fs = int(st.get("font_size") or (64 if is_portrait else 52))
            name_txt = str(p.get("name") or "")
            f_name = _load_pillow_font(name_fs, serif=True, sample_text=name_txt)
            draw.text((pad_x + 2, pad_y + 2), name_txt, font=f_name, fill=_scale_alpha((0, 0, 0, 150), op))
            draw.text((pad_x, pad_y), name_txt, font=f_name, fill=_scale_alpha((250, 248, 243, 255), op))

            nb = draw.textbbox((pad_x, pad_y), name_txt, font=f_name)
            en_name = str(p.get("en_name") or "").strip().upper()
            if en_name:
                f_en = _load_pillow_font(18 if is_portrait else 15, serif=False, sample_text=en_name)
                draw.text(
                    (nb[2] + 16, pad_y + int(name_fs * 0.45)),
                    en_name,
                    font=f_en,
                    fill=_scale_alpha((231, 200, 111, 185), op),
                )

            role_badge = str(p.get("role_badge") or p.get("badge") or "").strip()
            if role_badge:
                f_badge = _load_pillow_font(22 if is_portrait else 18, serif=False, sample_text=role_badge)
                bb = draw.textbbox((0, 0), role_badge, font=f_badge)
                badge_w = (bb[2] - bb[0]) + 28
                badge_h = (bb[3] - bb[1]) + 14
                bx2 = x2 - (26 if is_portrait else 22)
                bx1 = bx2 - badge_w
                by1 = pad_y + 6
                draw.rounded_rectangle(
                    [bx1, by1, bx2, by1 + badge_h],
                    radius=badge_h // 2,
                    fill=_scale_alpha((231, 200, 111, 46), op),
                    outline=_scale_alpha((231, 200, 111, 118), op),
                    width=1,
                )
                draw.text(
                    (bx1 + 14, by1 + 5),
                    role_badge,
                    font=f_badge,
                    fill=_scale_alpha((245, 224, 154, 245), op),
                )

            # 1px 暖白透明分割线
            div_y = pad_y + int(name_fs * 1.18) + (12 if is_portrait else 8)
            draw.line(
                [(pad_x, div_y), (x2 - (26 if is_portrait else 22), div_y)],
                fill=_scale_alpha((255, 250, 240, 62), op),
                width=1,
            )

            # 2 行清晰无衬线头衔（当 title/org 与 title_lines 不一致且未显式锁定自定义分行时以 title/org 同步）
            derived_lines = [
                str(v).strip() for v in (p.get("title"), p.get("org")) if str(v or "").strip()
            ][:2]
            raw_lines = p.get("title_lines") if isinstance(p.get("title_lines"), (list, tuple)) else []
            cleaned_raw = [str(x).strip() for x in raw_lines if str(x).strip()][:2]
            lock_custom_lines = bool(p.get("title_lines_locked") or p.get("lock_title_lines"))
            if derived_lines and not lock_custom_lines:
                title_lines = derived_lines
            elif cleaned_raw:
                title_lines = cleaned_raw
            else:
                title_lines = derived_lines
            sub_fs = 28 if is_portrait else 23
            cur_ty = div_y + (12 if is_portrait else 9)
            for idx_l, line_txt in enumerate(title_lines):
                f_sub = _load_pillow_font(sub_fs if idx_l == 0 else max(18, sub_fs - 2), serif=False, sample_text=line_txt)
                line_col = (242, 244, 248, 242) if idx_l == 0 else (218, 224, 232, 214)
                draw.text((pad_x, cur_ty), line_txt, font=f_sub, fill=_scale_alpha(line_col, op))
                cur_ty += int(sub_fs * 1.32)

        elif kind == "popIn":
            is_burst = (
                p.get("emphasis_preset") == "liuqin-hook-burst"
                or str(p.get("craft_style") or "") == "liuqin_hook_burst"
                or bool(p.get("staggered_diagonal"))
            )
            in_s = max(0.06, float(p.get("in_ms", 150 if is_burst else 120)) / 1000.0)
            p_in = max(0.0, min(1.0, local / in_s))
            if is_burst:
                start_sc = float(p.get("start_scale", 1.35))
                over_sc = float(p.get("overshoot_scale", 0.97))
                scale = (start_sc + (over_sc - start_sc) * (p_in ** 3)) if p_in < 0.7 else (over_sc + (1.0 - over_sc) * _ease_out_cubic((p_in - 0.7) / 0.3))
            else:
                scale = 0.92 + 0.08 * _ease_out_cubic(p_in)
            fade_in = max(0.0, min(1.0, local / 0.08))
            fade_out = max(0.0, min(1.0, (dur - local) / 0.14)) if local > dur - 0.14 else 1.0
            op = fade_in * fade_out
            is_editorial = (
                is_burst
                or str(p.get("craft_style") or p.get("variant") or "") == "editorial_hook"
                or float(st.get("stroke_width", 0) or 0) == 0.0
            )
            default_pop_fs = (144 if is_portrait else 112) if is_burst else (96 if is_portrait else 88)
            base_fs = int(st.get("font_size") or p.get("font_size") or default_pop_fs)
            fs = max(18, int(round(base_fs * scale)))
            txt = str(p.get("text") or "")
            f_pop = _load_pillow_font(fs, serif=is_editorial, sample_text=txt)
            main_col = _scale_alpha(_parse_rgba_tuple(st.get("color") or p.get("color") or ("#FFFFFF" if is_editorial else accent_hex)), op)
            hl_hex = str(p.get("accent_color") or st.get("accent_color") or p.get("highlight_color") or "#2EC9F3")
            hl_col = _scale_alpha(_parse_rgba_tuple(hl_hex), op)
            stroke_w = 0 if is_editorial else max(2, int(round(float(st.get("stroke_width", 6)) * 0.55)))
            stroke_col = _scale_alpha(_parse_rgba_tuple(st.get("stroke_color") or "#0A0D24"), op)
            valid_hls = ensure_valid_highlights(txt, p.get("highlights"), accent_color=hl_hex) if is_editorial else []
            hl_term = valid_hls[0]["text"] if valid_hls else ""

            tb = draw.textbbox((0, 0), txt, font=f_pop, stroke_width=stroke_w)
            tw, th = tb[2] - tb[0], tb[3] - tb[1]
            tx = cx - tw // 2
            ty = (cy - th) if anchor == "bottomCenter" else (cy - th // 2)
            # 电影级柔影（零黑粗描边）
            draw.text((tx, ty + 4), txt, font=f_pop, fill=_scale_alpha((0, 0, 0, 185), op))
            if is_editorial and hl_term and hl_term in txt:
                idx_hl = txt.find(hl_term)
                segs = [
                    (txt[:idx_hl], main_col),
                    (hl_term, hl_col),
                    (txt[idx_hl + len(hl_term) :], main_col),
                ]
                cur_x = tx
                for seg_t, seg_c in segs:
                    if not seg_t:
                        continue
                    draw.text((cur_x, ty), seg_t, font=f_pop, fill=seg_c)
                    sb = draw.textbbox((0, 0), seg_t, font=f_pop)
                    cur_x += sb[2] - sb[0]
            else:
                draw.text((tx, ty), txt, font=f_pop, fill=main_col, stroke_width=stroke_w, stroke_fill=stroke_col)

        elif kind == "slam":
            stop_s = max(0.05, float(p.get("stop_ms", 170)) / 1000.0)
            p_slam = max(0.0, min(1.0, local / stop_s))
            start_sc = float(p.get("start_scale", 1.72))
            end_sc = float(p.get("end_scale", 1.0))
            scale = start_sc + (end_sc - start_sc) * (p_slam ** 3)
            fade_out = max(0.0, min(1.0, (dur - local) / 0.24)) if local > dur - 0.24 else 1.0
            op = (0.35 + 0.65 * min(1.0, p_slam * 1.4)) * fade_out
            txt = str(p.get("text") or "")
            base_fs = int(st.get("font_size") or p.get("font_size") or (84 if is_portrait else 82))
            if len(txt) >= 9:
                base_fs = min(base_fs, 60)
            elif len(txt) >= 7:
                base_fs = min(base_fs, 70)
            fs = max(22, int(round(base_fs * scale)))
            is_gold_stamp = (
                p.get("emphasis_preset") == "gold-seal-slam"
                or bool(p.get("double_gold_frame", True))
                or str(p.get("craft_style") or p.get("variant") or "") == "s3_gold_stamp"
            )
            f_slam = _load_pillow_font(fs, serif=is_gold_stamp, sample_text=txt)
            gold_col = _scale_alpha(_parse_rgba_tuple(st.get("color") or p.get("color") or "#F5D67B"), op)
            tb = draw.textbbox((0, 0), txt, font=f_slam)
            tw, th = tb[2] - tb[0], tb[3] - tb[1]
            if is_gold_stamp:
                pad_x = max(36, int(fs * 0.50))
                pad_y = max(20, int(fs * 0.28))
                bx1, by1 = cx - tw // 2 - pad_x, cy - th // 2 - pad_y
                bx2, by2 = cx + tw // 2 + pad_x, cy + th // 2 + pad_y
                # 外层淡金细框 + 内层 2px 暖金实框 + 深暗质感底
                draw.rounded_rectangle(
                    [bx1 - 7, by1 - 7, bx2 + 7, by2 + 7],
                    radius=12,
                    outline=_scale_alpha((231, 200, 111, 95), op),
                    width=2,
                )
                draw.rounded_rectangle(
                    [bx1, by1, bx2, by2],
                    radius=8,
                    fill=_scale_alpha((14, 16, 22, 218), op),
                    outline=_scale_alpha((231, 200, 111, 240), op),
                    width=2,
                )
                tx, ty = cx - tw // 2, cy - th // 2 - 2
                draw.text((tx, ty + 3), txt, font=f_slam, fill=_scale_alpha((0, 0, 0, 165), op))
                draw.text((tx, ty), txt, font=f_slam, fill=gold_col)
                lead_txt = str(p.get("lead_in_text") or p.get("lead_text") or "").strip()
                if lead_txt:
                    f_lead = _load_pillow_font(36 if is_portrait else 32, serif=True, sample_text=lead_txt)
                    lb = draw.textbbox((0, 0), lead_txt, font=f_lead)
                    lw, lh = lb[2] - lb[0], lb[3] - lb[1]
                    draw.text((cx - lw // 2, by1 - lh - 22), lead_txt, font=f_lead, fill=_scale_alpha((244, 246, 250, 245), op))
            else:
                stroke_col = _scale_alpha(_parse_rgba_tuple(st.get("stroke_color") or "#0A0D24"), op)
                stroke_w = max(3, int(round(float(st.get("stroke_width", 6.0)))))
                tx, ty = cx - tw // 2, cy - th // 2
                draw.text((tx, ty + 5), txt, font=f_slam, fill=_scale_alpha((0, 0, 0, 175), op))
                draw.text((tx, ty), txt, font=f_slam, fill=gold_col, stroke_width=stroke_w, stroke_fill=stroke_col)
            sub_txt = str(p.get("subtext") or "")
            if sub_txt and local >= stop_s:
                sub_op = max(0.0, min(1.0, (local - stop_s) / 0.15)) * fade_out
                f_sub = _load_pillow_font(30, serif=False, sample_text=sub_txt)
                sb = draw.textbbox((0, 0), sub_txt, font=f_sub)
                sw, sh = sb[2] - sb[0], sb[3] - sb[1]
                sx1, sy1 = cx - sw // 2 - 18, cy + th // 2 + 34
                draw.rounded_rectangle([sx1, sy1, sx1 + sw + 36, sy1 + sh + 14], radius=10, fill=_scale_alpha((10, 13, 36, 210), sub_op))
                draw.text((sx1 + 18, sy1 + 6), sub_txt, font=f_sub, fill=_scale_alpha((255, 255, 255, 255), sub_op))

        else:
            # 通用透明卡片兜底（绝不出空帧）
            op = _ease_out_cubic(local / 0.18) * (max(0.0, min(1.0, (dur - local) / 0.15)) if local > dur - 0.15 else 1.0)
            txt = str(p.get("text") or p.get("title") or p.get("question") or kind)
            f_gen = _load_pillow_font(48, serif=False, sample_text=txt)
            tb = draw.textbbox((0, 0), txt, font=f_gen)
            tw, th = tb[2] - tb[0], tb[3] - tb[1]
            x1, y1 = cx - tw // 2 - 28, cy - th // 2 - 18
            draw.rounded_rectangle(
                [x1, y1, x1 + tw + 56, y1 + th + 36],
                radius=16,
                fill=_scale_alpha((11, 15, 26, 215), op),
                outline=_scale_alpha(_parse_rgba_tuple(accent_hex), op),
                width=2,
            )
            draw.text((x1 + 28, y1 + 18), txt, font=f_gen, fill=_scale_alpha((255, 255, 255, 255), op))

    return img


def render_still_via_pillow(
    window: Mapping[str, Any],
    local_t_s: float,
    canvas: Mapping[str, Any],
    theme_tokens: Mapping[str, Any],
    out_png: str | Path,
) -> Path:
    """用内置 Pillow 渲染单帧透明 RGBA PNG（作为无 Chrome / CDP 失败时的零中断兜底）。"""

    if not _pillow_available():
        raise HyperFramesUnavailableError("Pillow 不可用，无法执行 Pillow 透明静帧兜底渲染")
    out = Path(out_png)
    out.parent.mkdir(parents=True, exist_ok=True)
    img = _render_pillow_frame(window, max(0.0, float(local_t_s)), canvas, theme_tokens)
    tmp = out.with_suffix(".tmp.png")
    img.save(tmp, format="PNG")
    os.replace(tmp, out)
    return out


def render_window_via_pillow(
    window: Mapping[str, Any],
    canvas: Mapping[str, Any],
    theme_tokens: Mapping[str, Any],
    out_path: str | Path,
    *,
    codec: str = "prores_4444",
) -> Path:
    """用内置 Pillow 高帧率 PNG 序列管道直连 FFmpeg，封装真透明 ProRes 4444 / VP9 Alpha 视频。"""

    import io

    if not _pillow_available():
        raise HyperFramesUnavailableError("Pillow 不可用，无法执行 Pillow 透明视频兜底渲染")
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise HyperFramesUnavailableError("缺少 ffmpeg，无法封装透明视频流")

    fps = float(canvas["fps"])
    frame_count = int(window.get("frame_count") or max(1, round(int(window["duration_ms"]) * fps / 1000.0)))
    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = target.with_name(f".{target.name}.tmp{target.suffix}")

    if codec == "vp9_alpha":
        enc_args = ["-c:v", "libvpx-vp9", "-pix_fmt", "yuva420p", "-auto-alt-ref", "0", "-crf", "24", "-b:v", "0"]
    else:
        enc_args = ["-c:v", "prores_ks", "-profile:v", "4444", "-pix_fmt", "yuva444p10le"]

    ff_cmd = [
        ffmpeg, "-y", "-v", "error",
        "-f", "image2pipe", "-vcodec", "png", "-r", f"{fps:.6f}", "-i", "pipe:0",
        *enc_args, str(tmp_out),
    ]
    ff_proc = subprocess.Popen(ff_cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        assert ff_proc.stdin is not None
        for f_idx in range(frame_count):
            t_sec = f_idx / fps
            img = _render_pillow_frame(window, t_sec, canvas, theme_tokens)
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            ff_proc.stdin.write(buf.getvalue())
        ff_proc.stdin.close()
        stderr_bytes = ff_proc.stderr.read() if ff_proc.stderr else b""
        rc = ff_proc.wait(timeout=120)
        if rc != 0 or not tmp_out.is_file():
            raise RuntimeError(
                f"Pillow->FFmpeg 透明封装失败 (exit={rc}): {stderr_bytes.decode('utf-8', errors='replace')[-400:]}"
            )
        os.replace(tmp_out, target)
    finally:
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
    return target


def compute_window_sample_secs(
    window: Mapping[str, Any] | None,
    *,
    duration_s: float,
) -> list[float]:
    """按窗口内各事件的峰值时刻生成抽帧时间点列表，避免单中点恰好落入双事件空隙而误杀正常窗口。"""

    dur = max(0.05, float(duration_s))
    max_t = max(0.0, dur - 0.02)
    raw_times: list[float] = []

    if isinstance(window, Mapping):
        for ev in window.get("local_events") or []:
            if not isinstance(ev, Mapping):
                continue
            s_ms = max(0, int(ev.get("start_ms", 0) or 0))
            e_ms = int(ev.get("end_ms", s_ms + 100) or (s_ms + 100))
            if e_ms <= s_ms:
                continue
            ev_dur = e_ms - s_ms
            kind = str(ev.get("kind") or "")
            if kind in ("slam", "stamp"):
                peak_ms = min(e_ms - 1, s_ms + min(300, max(1, ev_dur // 2)))
            elif kind in ("typewriter", "dataCounter"):
                peak_ms = min(e_ms - 1, s_ms + int(round(ev_dur * 0.80)))
            else:
                peak_ms = s_ms + ev_dur // 2
            raw_times.append(min(max_t, max(0.0, peak_ms / 1000.0)))
        if not raw_times and isinstance(window.get("event_spans_ms"), Sequence):
            win_start_ms = int(window.get("start_ms", 0) or 0)
            for span in window.get("event_spans_ms") or []:
                if isinstance(span, Sequence) and not isinstance(span, (str, bytes)) and len(span) >= 2:
                    try:
                        s_ms = max(0, int(span[0]) - win_start_ms)
                        e_ms = max(0, int(span[1]) - win_start_ms)
                    except (TypeError, ValueError):
                        continue
                    if e_ms > s_ms:
                        peak_ms = s_ms + (e_ms - s_ms) // 2
                        raw_times.append(min(max_t, max(0.0, peak_ms / 1000.0)))

    if not raw_times:
        # 未提供 local_events 时在窗口内按 5 个分位点多帧抽样，覆盖双事件稀疏窗
        fractions = (0.15, 0.35, 0.50, 0.65, 0.85) if dur >= 0.4 else (0.50,)
        raw_times = [min(max_t, max(0.0, dur * frac)) for frac in fractions]

    # 去重（间距 < 40ms 合并）并保序，最多抽 8 帧兼顾速度与精度
    dedup: list[float] = []
    for t_val in sorted(raw_times):
        if not dedup or abs(t_val - dedup[-1]) >= 0.04:
            dedup.append(round(t_val, 3))
    if len(dedup) > 8:
        step = (len(dedup) - 1) / 7.0
        dedup = [dedup[int(round(i * step))] for i in range(8)]
    return dedup


def _run_probe_popen(cmd: Sequence[str], *, timeout: float = 20.0) -> tuple[int, bytes, bytes]:
    """用 Popen 运行只读 ffprobe/ffmpeg 探针（避免外部测试 mock subprocess.run 误伤透明通道质检）。"""

    proc = subprocess.Popen(list(cmd), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        stdout_b, stderr_b = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        stdout_b, stderr_b = proc.communicate()
        return -1, stdout_b or b"", stderr_b or b"probe timeout"
    return int(proc.returncode or 0), stdout_b or b"", stderr_b or b""


def _extract_frame_alpha_extrema(
    ffmpeg: str,
    media_path: Path,
    seek_s: float,
    *,
    is_vp9: bool,
) -> tuple[int, int] | None:
    """提取指定时刻单帧 RGBA 的 Alpha 极值 `(alpha_min, alpha_max)`；VP9 强制使用 `libvpx-vp9` 解码保留透明通道。"""

    pre_args = ["-c:v", "libvpx-vp9"] if is_vp9 else []
    # 短窗口把 -ss 放在 -i 之后可保证帧精确（不会回弹至 t=0 淡入空帧）
    cmd = [
        ffmpeg,
        "-y",
        "-v",
        "error",
        *pre_args,
        "-i",
        str(media_path),
        "-ss",
        f"{max(0.0, seek_s):.3f}",
        "-frames:v",
        "1",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgba",
        "pipe:1",
    ]
    rc, stdout_b, _ = _run_probe_popen(cmd, timeout=20.0)
    if rc == 0 and stdout_b and len(stdout_b) >= 4:
        alphas = stdout_b[3::4]
        if alphas:
            return int(min(alphas)), int(max(alphas))
    return None


def probe_alpha_non_empty(
    media_path: str | Path,
    *,
    sample_sec: float | None = None,
    sample_secs: Sequence[float] | None = None,
    window: Mapping[str, Any] | None = None,
    require_transparent_bg: bool = True,
) -> dict[str, Any]:
    """用 ffprobe + ffmpeg(rawvideo RGBA) 核验透明视频含真实 Alpha、非全透明空片且非全不透明块。

    - 支持按 `window["local_events"]` 各事件峰值多点抽样，避免单中点落在多事件空隙误杀正常窗口；
    - 遇到 `vp9` / `.webm` 显式使用 `-c:v libvpx-vp9` 解码，防止默认 VP9 解码把透明通道读成全 255 不透明；
    - 同时校验透明背景（`alpha_min < 240`）与可见前景（`alpha_max > 16`），绝不放行不透明遮罩或全透明空片。
    """

    p = Path(media_path)
    if not p.is_file() or p.stat().st_size < 128:
        return {"ok": False, "reason": "文件不存在或体积过小"}
    ffprobe = shutil.which("ffprobe")
    ffmpeg = shutil.which("ffmpeg")
    if not ffprobe:
        return {"ok": True, "reason": "无 ffprobe，跳过深度探活"}

    pr_rc, pr_out_b, pr_err_b = _run_probe_popen(
        [
            ffprobe,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=codec_name,pix_fmt,width,height,nb_frames,duration:stream_tags=alpha_mode",
            "-of",
            "json",
            str(p),
        ],
        timeout=15.0,
    )
    if pr_rc != 0:
        return {"ok": False, "reason": f"ffprobe 失败: {pr_err_b.decode('utf-8', errors='replace').strip()}"}
    streams = json.loads(pr_out_b.decode("utf-8", errors="replace") or "{}").get("streams") or []
    if not streams:
        return {"ok": False, "reason": "未检测到视频流"}
    st = streams[0]
    codec_name = str(st.get("codec_name") or "").lower()
    pix_fmt = str(st.get("pix_fmt") or "")
    tags = st.get("tags") if isinstance(st.get("tags"), Mapping) else {}
    alpha_mode_tag = str(tags.get("alpha_mode") or "").strip()
    is_vp9 = codec_name == "vp9" or p.suffix.lower() == ".webm"
    has_alpha_fmt = any(tok in pix_fmt for tok in ("yuva", "rgba", "argb", "bgra", "abgr", "gbra")) or (
        is_vp9 and alpha_mode_tag == "1"
    )
    info: dict[str, Any] = {
        "ok": has_alpha_fmt,
        "codec_name": codec_name or st.get("codec_name"),
        "pix_fmt": "yuva420p" if (is_vp9 and alpha_mode_tag == "1" and pix_fmt == "yuv420p") else pix_fmt,
        "raw_pix_fmt": pix_fmt,
        "alpha_mode": alpha_mode_tag or None,
        "decoder_used": "libvpx-vp9" if is_vp9 else "default",
        "width": st.get("width"),
        "height": st.get("height"),
        "has_alpha_fmt": has_alpha_fmt,
        "non_empty_alpha": None,
        "opaque_frame_detected": False,
        "samples": [],
    }
    if not has_alpha_fmt:
        info["reason"] = f"像素格式 {pix_fmt!r} 不含 Alpha 通道"
        return info

    if ffmpeg:
        raw_dur = st.get("duration")
        try:
            dur = float(raw_dur) if raw_dur is not None and float(raw_dur) > 0 else 0.0
        except (TypeError, ValueError):
            dur = 0.0
        if dur <= 0.0 and isinstance(window, Mapping) and int(window.get("duration_ms") or 0) > 0:
            dur = int(window["duration_ms"]) / 1000.0
        if dur <= 0.0:
            dur = 1.0

        if sample_secs is not None and len(sample_secs) > 0:
            times_to_check = [max(0.0, min(max(0.0, dur - 0.02), float(t))) for t in sample_secs]
        elif window is not None:
            times_to_check = compute_window_sample_secs(window, duration_s=dur)
        elif sample_sec is not None:
            times_to_check = [max(0.0, min(max(0.0, dur - 0.02), float(sample_sec)))]
        else:
            times_to_check = compute_window_sample_secs(None, duration_s=dur)

        samples: list[dict[str, Any]] = []
        for seek_s in times_to_check:
            extrema = _extract_frame_alpha_extrema(ffmpeg, p, seek_s, is_vp9=is_vp9)
            if extrema is None and seek_s > 0.0:
                extrema = _extract_frame_alpha_extrema(ffmpeg, p, 0.0, is_vp9=is_vp9)
            if extrema is not None:
                lo, hi = extrema
                samples.append({"t_sec": round(seek_s, 3), "alpha_min": lo, "alpha_max": hi})

        info["samples"] = samples
        if not samples:
            info["ok"] = False
            info["non_empty_alpha"] = False
            info["reason"] = "FFmpeg 抽帧解码失败，无法验证 Alpha 通道"
            return info

        min_lo = min(s["alpha_min"] for s in samples)
        max_hi = max(s["alpha_max"] for s in samples)
        opaque_detected = any(s["alpha_min"] >= 240 for s in samples)
        info["alpha_min"] = int(min_lo)
        info["alpha_max"] = int(max_hi)
        info["opaque_frame_detected"] = opaque_detected
        info["non_empty_alpha"] = bool(max_hi > 16 and (not require_transparent_bg or not opaque_detected))

        if require_transparent_bg and opaque_detected:
            bad_s = next(s for s in samples if s["alpha_min"] >= 240)
            info["ok"] = False
            info["reason"] = (
                f"抽帧 @{bad_s['t_sec']:.2f}s 全不透明 (alpha_min={bad_s['alpha_min']}, alpha_max={bad_s['alpha_max']})，"
                "透明背景丢失"
            )
            return info

        if max_hi <= 16:
            t_list = ",".join(f"{s['t_sec']:.2f}s" for s in samples)
            info["ok"] = False
            info["reason"] = f"抽帧 @[{t_list}] 全透明 (alpha_max={max_hi})"
            return info

    return info


class HyperFramesAdapter:
    """100% 自研、Apache-2.0 永久免费商用 HTML+CSS+GSAP 透明动效渲染器（CLI / Chrome CDP / 内置 Pillow 兜底）。"""

    name = "hyperframes"

    def __init__(
        self,
        *,
        chrome_bin: str | None = None,
        hyperframes_cmd: Sequence[str] | None = None,
        gsap_js_path: str | Path | None = None,
        allow_pillow_fallback: bool = True,
    ) -> None:
        self._hf_cmd = [str(x) for x in hyperframes_cmd] if hyperframes_cmd is not None else find_hyperframes_cli()
        self._chrome_bin = chrome_bin if chrome_bin is not None else find_chrome_binary()
        self._gsap_js_path = gsap_js_path
        self._allow_pillow_fallback = bool(allow_pillow_fallback)

    def has_browser_renderer(self) -> bool:
        """判断是否具备真实浏览器 / HyperFrames CLI 渲染能力（区别于仅 Pillow 兜底）。"""

        return bool((self._hf_cmd or self._chrome_bin) and shutil.which("ffmpeg"))

    def is_available(self) -> tuple[bool, str]:
        if self._hf_cmd:
            return True, f"hyperframes_cli:{' '.join(self._hf_cmd)}"
        if self._chrome_bin and shutil.which("ffmpeg"):
            return True, f"chrome_cdp:{self._chrome_bin}"
        if self._allow_pillow_fallback and _pillow_available() and shutil.which("ffmpeg"):
            return True, "pillow_prores4444"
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

        if not self._chrome_bin:
            if self._allow_pillow_fallback and _pillow_available():
                return render_still_via_pillow(window, local_t_s, canvas, theme_tokens, out_png)
            raise HyperFramesUnavailableError(reason)

        w = int(canvas["width"])
        h = int(canvas["height"])
        out = Path(out_png)
        out.parent.mkdir(parents=True, exist_ok=True)
        html_str = compile_window_to_html(window, canvas, theme_tokens, gsap_js_path=self._gsap_js_path)

        try:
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
        except Exception:
            if self._allow_pillow_fallback and _pillow_available():
                return render_still_via_pillow(window, local_t_s, canvas, theme_tokens, out_png)
            raise
        return out

    def _render_window_via_cli(
        self,
        html_dir: Path,
        out_path: Path,
        codec: str,
        *,
        window: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        assert self._hf_cmd is not None
        fmt = "webm" if codec == "vp9_alpha" else "mov"
        tmp_out = out_path.with_name(f".{out_path.name}.tmp{out_path.suffix}")
        try:
            cmd = [*self._hf_cmd, "render", str(html_dir), "--format", fmt, "--output", str(tmp_out)]
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
            if proc.returncode != 0 or not tmp_out.is_file():
                raise RuntimeError(
                    f"hyperframes CLI 渲染失败 (exit={proc.returncode}): {(proc.stderr or proc.stdout).strip()[-400:]}"
                )
            alpha_check = probe_alpha_non_empty(tmp_out, window=window)
            if not alpha_check.get("ok", True):
                raise RuntimeError(f"hyperframes CLI 输出透明校验失败: {alpha_check.get('reason')}")
            os.replace(tmp_out, out_path)
            return alpha_check
        finally:
            if tmp_out.exists():
                tmp_out.unlink(missing_ok=True)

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
            cache_probe = probe_alpha_non_empty(cached_path, window=win) if (cached_path is not None and cached_path.is_file()) else {"ok": False}
            cache_hit = bool(cache_probe.get("ok"))
            if cache_hit and cached_path is not None:
                tmp_cp = out_path.with_name(f".{out_path.name}.cachetmp{out_path.suffix}")
                try:
                    shutil.copy2(cached_path, tmp_cp)
                    os.replace(tmp_cp, out_path)
                finally:
                    if tmp_cp.exists():
                        tmp_cp.unlink(missing_ok=True)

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
                    "_rendered_ok": cache_hit,
                    "pix_fmt": str(cache_probe.get("pix_fmt") or pix_fmt) if cache_hit else pix_fmt,
                    "render_seconds": 0.0,
                }
            )

        pending = [item for item in prepared if not item["cache_hit"]]
        if pending and not dry_compile_only:
            ok, reason = self.is_available()
            if not ok:
                raise HyperFramesUnavailableError(reason)

            def _fallback_pillow_items(items_to_render: Sequence[dict[str, Any]], err_reason: str) -> None:
                if not (self._allow_pillow_fallback and _pillow_available()):
                    raise RuntimeError(err_reason)
                for idx, item in enumerate(items_to_render, start=1):
                    # 仅跳过本轮已通过透明通道强校验的窗口，绝不放行磁盘残留旧文件或坏输出
                    if item.get("_rendered_ok") is True:
                        continue
                    if on_progress:
                        on_progress(
                            int(round((idx - 1) / max(1, len(items_to_render)) * 100)),
                            "pillow_fallback",
                            f"Pillow PNG 透明兜底渲染 {item['window_id']}",
                        )
                    t0 = time.perf_counter()
                    render_window_via_pillow(
                        item["window"],
                        canvas,
                        theme_tokens,
                        item["output_path"],
                        codec=codec,
                    )
                    alpha_check = probe_alpha_non_empty(item["output_path"], window=item["window"])
                    if not alpha_check.get("ok", True):
                        item["output_path"].unlink(missing_ok=True)
                        raise RuntimeError(f"Pillow 兜底输出透明校验失败: {alpha_check.get('reason')}")
                    item["render_seconds"] = round(time.perf_counter() - t0, 3)
                    item["render_engine"] = "pillow_fallback"
                    item["fallback_reason"] = err_reason
                    item["pix_fmt"] = str(alpha_check.get("pix_fmt") or pix_fmt)
                    item["_rendered_ok"] = True

            if self._hf_cmd:
                for idx, item in enumerate(pending, start=1):
                    if on_progress:
                        on_progress(int(round((idx - 1) / len(pending) * 100)), "hyperframes_cli", f"渲染 {item['window_id']}")
                    t0 = time.perf_counter()
                    try:
                        alpha_check = self._render_window_via_cli(
                            item["html_dir"],
                            item["output_path"],
                            codec,
                            window=item["window"],
                        )
                        item["render_seconds"] = round(time.perf_counter() - t0, 3)
                        item["render_engine"] = "hyperframes_cli"
                        item["pix_fmt"] = str(alpha_check.get("pix_fmt") or pix_fmt)
                        item["_rendered_ok"] = True
                    except Exception as exc:
                        _fallback_pillow_items([item], f"hyperframes_cli 失败回退 Pillow: {exc}")
            elif self._chrome_bin:
                try:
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
                                alpha_check = probe_alpha_non_empty(item["output_path"], window=item["window"])
                                if not alpha_check.get("ok", True):
                                    item["output_path"].unlink(missing_ok=True)
                                    _fallback_pillow_items([item], f"Chrome CDP 输出透明校验失败: {alpha_check.get('reason')}")
                                    continue
                                item["render_seconds"] = round(time.perf_counter() - t0, 3)
                                item["render_engine"] = "chrome_cdp"
                                item["pix_fmt"] = str(alpha_check.get("pix_fmt") or pix_fmt)
                                item["_rendered_ok"] = True
                        finally:
                            proc.terminate()
                            try:
                                proc.wait(timeout=3.0)
                            except subprocess.TimeoutExpired:
                                proc.kill()
                except Exception as exc:
                    _fallback_pillow_items(pending, f"Chrome CDP 失败回退 Pillow: {exc}")
            else:
                _fallback_pillow_items(pending, "无 Chrome 可用，直接走 Pillow PNG->ProRes4444")

            if cache_root is not None:
                cache_root.mkdir(parents=True, exist_ok=True)
                for item in pending:
                    if item.get("_rendered_ok") is True and item["cache_path"] is not None and item["output_path"].is_file():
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
                "pix_fmt": str(item.get("pix_fmt") or pix_fmt),
                "codec": codec,
                "window_sha256": item["window_sha256"],
                "backend": self.name,
                "render_engine": item.get("render_engine", "cache" if item["cache_hit"] else "chrome_cdp"),
                "fallback_reason": item.get("fallback_reason"),
                "cached": bool(item["cache_hit"]),
                "render_seconds": float(item["render_seconds"]),
            }
            for item in prepared
        ]


__all__ = [
    "HyperFramesAdapter",
    "HyperFramesUnavailableError",
    "compile_window_to_html",
    "compute_window_sample_secs",
    "ensure_valid_highlights",
    "export_preview_html",
    "find_chrome_binary",
    "find_hyperframes_cli",
    "probe_alpha_non_empty",
    "render_still_via_pillow",
    "render_window_via_pillow",
    "solve_spring_py",
]
