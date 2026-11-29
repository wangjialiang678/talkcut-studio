from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
import html
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from typing import Any
from urllib.parse import urlparse


# ============ 自动净化 Cookie / 弹窗遮挡样式表 ============

CLEANUP_CSS = """
#onetrust-banner-sdk,
.onetrust-pc-dark-filter,
[id*="cookie" i],
[class*="cookie-banner" i],
[aria-label*="cookie" i],
[class*="consent-modal" i],
.intercom-lightweight-app,
#hubspot-messages-iframe-container,
.fc-consent-root {
  display: none !important;
  visibility: hidden !important;
  opacity: 0 !important;
  pointer-events: none !important;
}
html, body {
  overflow: auto !important;
}
"""

# ============ 合规红线：403/429 与 CAPTCHA / Turnstile / 登录墙特征检测 ============

_GATE_HTML_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("cf_turnstile", re.compile(r"cf-turnstile|challenges\.cloudflare\.com/turnstile", re.IGNORECASE)),
    ("recaptcha", re.compile(r"g-recaptcha|www\.google\.com/recaptcha", re.IGNORECASE)),
    ("hcaptcha", re.compile(r"h-captcha|hcaptcha\.com", re.IGNORECASE)),
    ("human_verify", re.compile(r"verify\s+you\s+are\s+human|are\s+you\s+a\s+robot|complete\s+the\s+security\s+check", re.IGNORECASE)),
    ("cloudflare_challenge", re.compile(r"just\s+a\s+moment\.\.\.|attention\s+required!\s*\|\s*cloudflare|cdn-cgi/challenge-platform", re.IGNORECASE)),
    ("captcha_generic", re.compile(r'id=["\']captcha["\']|class=["\'][^"\']*captcha[^"\']*["\']', re.IGNORECASE)),
)


@dataclass
class CaptureResult:
    ok: bool
    mode: str
    status: str  # "ready" | "blocked_by_gate" | "playwright_unavailable" | "error"
    out_path: str | None = None
    meta_path: str | None = None
    width: int = 0
    height: int = 0
    duration_ms: int = 0
    boxes: list[list[float]] = field(default_factory=list)
    focus: list[float] | None = None
    blocked_reason: str | None = None
    error: str | None = None
    exit_code: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def detect_access_gate(
    *,
    http_status: int | None = None,
    page_title: str = "",
    page_html: str = "",
) -> tuple[bool, str | None]:
    """硬合规门禁检测：遇 403/429 或 CAPTCHA/Turnstile 立即中止并标 blocked_by_gate，绝不绕过！"""

    if http_status in {403, 429}:
        return True, f"HTTP {http_status} 访问受限/限流（已按合规红线中止抓取）"

    combined = f"{page_title}\n{page_html[:120000]}"
    for rule_name, pattern in _GATE_HTML_PATTERNS:
        if pattern.search(combined):
            return True, f"检测到人机验证/反爬门禁 ({rule_name})，已按合规红线中止抓取"
    return False, None


def extract_brand_capture_theme(brand_profile: Mapping[str, Any] | None) -> dict[str, Any]:
    """从 brand_profile 提取暗亮主题、强调色与卡片圆角参数。"""

    profile = brand_profile if isinstance(brand_profile, Mapping) else {}
    palette = profile.get("palette") if isinstance(profile.get("palette"), Mapping) else {}
    theme = profile.get("theme") if isinstance(profile.get("theme"), Mapping) else {}
    layout = profile.get("layout") if isinstance(profile.get("layout"), Mapping) else {}

    bg_dark = str(palette.get("bg_dark") or "#0E0D0C")
    accent = str(palette.get("accent") or palette.get("primary") or "#E5A84B")
    explicit_mode = str(theme.get("mode") or "").strip().lower()
    if explicit_mode in {"dark", "light"}:
        color_scheme = explicit_mode
    else:
        color_scheme = "dark" if bg_dark.startswith(("#0", "#1", "#2")) else "light"

    return {
        "color_scheme": color_scheme,
        "accent": accent,
        "bg_dark": bg_dark,
        "text_primary": str(palette.get("text_primary") or "#F2ECE3"),
        "card_radius_px": int(layout.get("card_radius_px", 22)),
        "card_shadow": str(layout.get("card_shadow") or "0 16px 42px rgba(0, 0, 0, 0.45)"),
    }


def _ease_in_out_cubic(t: float) -> float:
    x = max(0.0, min(1.0, t))
    return 4.0 * x * x * x if x < 0.5 else 1.0 - ((-2.0 * x + 2.0) ** 3) / 2.0


def _launch_chromium(pw: Any) -> Any:
    """优先复用系统 Chrome（免下载 300MB 独立 Chromium），失败回退 Playwright 内置 Chromium。"""

    try:
        return pw.chromium.launch(channel="chrome", headless=True)
    except Exception:
        return pw.chromium.launch(headless=True)


def _apply_cleanup_and_brand_frame(
    page: Any,
    *,
    hide_selectors: Sequence[str] = (),
    brand_theme: Mapping[str, Any],
    frame_browser: bool = False,
    url_label: str = "",
) -> None:
    extra_css = ""
    if hide_selectors:
        joined = ", ".join(hide_selectors)
        extra_css = f"\n{joined} {{ display: none !important; visibility: hidden !important; }}\n"
    page.add_style_tag(content=CLEANUP_CSS + extra_css)

    if frame_browser:
        parsed = urlparse(url_label)
        domain = (parsed.netloc + parsed.path[:32]) if parsed.netloc else url_label[:42]
        accent = str(brand_theme.get("accent") or "#E5A84B")
        dark = brand_theme.get("color_scheme") == "dark"
        bar_bg = "#1c1a18" if dark else "#f2ece3"
        bar_fg = "#f2ece3" if dark else "#1c1917"
        page.evaluate(
            """([domain, barBg, barFg, accent]) => {
                const bar = document.createElement('div');
                bar.setAttribute('data-talkcut-frame', '1');
                bar.style.cssText = `position:fixed;top:0;left:0;right:0;height:36px;z-index:2147483640;
                  display:flex;align-items:center;gap:8px;padding:0 14px;background:${barBg};color:${barFg};
                  border-bottom:1px solid ${accent}44;font-family:ui-monospace,Menlo,monospace;font-size:12px;`;
                bar.innerHTML = `<span style="width:9px;height:9px;border-radius:50%;background:#e05a4f;display:inline-block"></span>
                  <span style="width:9px;height:9px;border-radius:50%;background:#e5a84b;display:inline-block"></span>
                  <span style="width:9px;height:9px;border-radius:50%;background:#3fb68b;display:inline-block"></span>
                  <span style="margin-left:10px;padding:2px 10px;border-radius:999px;background:${accent}22;color:${accent}">${domain}</span>`;
                document.body.style.paddingTop = '36px';
                document.body.appendChild(bar);
            }""",
            [domain, bar_bg, bar_fg, accent],
        )


def _locate_highlight_boxes(
    page: Any,
    *,
    viewport_w: int,
    viewport_h: int,
    highlight_selectors: Sequence[str] = (),
    highlight_text: str | None = None,
    bake_highlight: bool = False,
    spotlight: bool = False,
    accent_color: str = "#E5A84B",
) -> tuple[list[list[float]], list[float] | None]:
    """计算 DOM 重点区域归一化包围盒 boxes: [[x, y, w, h], ...] 与推荐推近中心 focus。"""

    raw_rects: list[dict[str, float]] = page.evaluate(
        """([selectors, textQuery]) => {
            const rects = [];
            for (const sel of selectors || []) {
                try {
                    const el = document.querySelector(sel);
                    if (el) {
                        const r = el.getBoundingClientRect();
                        if (r.width > 1 && r.height > 1) {
                            rects.push({ x: r.left, y: r.top, w: r.width, h: r.height });
                        }
                    }
                } catch (_) {}
            }
            if (textQuery && textQuery.trim()) {
                const needle = textQuery.trim().toLowerCase();
                const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
                let node;
                while ((node = walker.nextNode())) {
                    const val = (node.nodeValue || '').toLowerCase();
                    const idx = val.indexOf(needle);
                    if (idx >= 0) {
                        const range = document.createRange();
                        range.setStart(node, idx);
                        range.setEnd(node, idx + needle.length);
                        const r = range.getBoundingClientRect();
                        if (r.width > 1 && r.height > 1) {
                            rects.push({ x: r.left, y: r.top, w: r.width, h: r.height });
                            break;
                        }
                    }
                }
            }
            return rects;
        }""",
        [list(highlight_selectors), highlight_text],
    )

    if bake_highlight and raw_rects:
        page.evaluate(
            """([rects, accent, spotlight]) => {
                if (spotlight) {
                    const veil = document.createElement('div');
                    veil.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,0.45);z-index:2147483641;pointer-events:none;';
                    document.body.appendChild(veil);
                }
                for (const r of rects) {
                    const box = document.createElement('div');
                    box.style.cssText = `position:fixed;left:${r.x - 4}px;top:${r.y - 4}px;width:${r.w + 8}px;height:${r.h + 8}px;
                      border:3px solid ${accent};border-radius:8px;box-shadow:0 0 0 2px rgba(0,0,0,0.35);
                      z-index:2147483642;pointer-events:none;`;
                    document.body.appendChild(box);
                }
            }""",
            [raw_rects, accent_color, bool(spotlight)],
        )

    vw = max(1.0, float(viewport_w))
    vh = max(1.0, float(viewport_h))
    boxes: list[list[float]] = []
    for r in raw_rects:
        nx = max(0.0, min(1.0, r["x"] / vw))
        ny = max(0.0, min(1.0, r["y"] / vh))
        nw = max(0.0, min(1.0 - nx, r["w"] / vw))
        nh = max(0.0, min(1.0 - ny, r["h"] / vh))
        boxes.append([round(nx, 4), round(ny, 4), round(nw, 4), round(nh, 4)])

    focus = boxes[0] if boxes else None
    return boxes, focus


# ============ 1. url-shot：2× 高 DPI 静态网页取证 ============


def capture_url_shot(
    url: str,
    out_path: str | Path,
    *,
    width: int = 1080,
    height: int = 960,
    scale: int = 2,
    selector: str | None = None,
    full_page: bool = False,
    wait_selector: str | None = None,
    wait_ms: int = 400,
    highlight_selectors: Sequence[str] = (),
    highlight_text: str | None = None,
    bake_highlight: bool = False,
    spotlight: bool = False,
    hide_selectors: Sequence[str] = (),
    frame_browser: bool = False,
    brand_profile: Mapping[str, Any] | None = None,
    color_scheme: str = "auto",
) -> CaptureResult:
    """2× 高 DPI 静态网页取证 + DOM 归一化高亮框回传 + 硬合规反爬检测。"""

    try:
        from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]
    except ImportError:
        return CaptureResult(
            ok=False,
            mode="url-shot",
            status="playwright_unavailable",
            blocked_reason="Playwright 未安装，请运行 `uv run --project plugins/broll_engine --extra browser playwright install chromium`",
            exit_code=10,
        )

    out_file = Path(out_path).expanduser().resolve()
    out_file.parent.mkdir(parents=True, exist_ok=True)
    theme = extract_brand_capture_theme(brand_profile)
    eff_scheme = theme["color_scheme"] if color_scheme == "auto" else color_scheme

    with sync_playwright() as pw:
        try:
            browser = _launch_chromium(pw)
        except Exception as exc:
            return CaptureResult(
                ok=False,
                mode="url-shot",
                status="playwright_unavailable",
                blocked_reason=f"无法启动 Chromium（可运行 uv run --project plugins/broll_engine playwright install chromium）: {exc}",
                exit_code=10,
            )
        try:
            context = browser.new_context(
                viewport={"width": int(width), "height": int(height)},
                device_scale_factor=max(1, int(scale)),
                color_scheme=eff_scheme,
            )
            page = context.new_page()
            resp = page.goto(url, wait_until="domcontentloaded", timeout=30_000)
            http_status = int(resp.status) if resp is not None else None
            blocked, reason = detect_access_gate(
                http_status=http_status,
                page_title=page.title(),
                page_html=page.content(),
            )
            if blocked:
                return CaptureResult(
                    ok=False,
                    mode="url-shot",
                    status="blocked_by_gate",
                    blocked_reason=reason,
                    exit_code=13,
                )

            if wait_selector:
                page.wait_for_selector(wait_selector, timeout=10_000)
            if wait_ms > 0:
                page.wait_for_timeout(int(wait_ms))

            _apply_cleanup_and_brand_frame(
                page,
                hide_selectors=hide_selectors,
                brand_theme=theme,
                frame_browser=frame_browser,
                url_label=url,
            )

            boxes, focus = _locate_highlight_boxes(
                page,
                viewport_w=width,
                viewport_h=height,
                highlight_selectors=highlight_selectors,
                highlight_text=highlight_text,
                bake_highlight=bake_highlight,
                spotlight=spotlight,
                accent_color=theme["accent"],
            )

            if selector:
                page.locator(selector).first.screenshot(path=str(out_file))
            else:
                page.screenshot(path=str(out_file), full_page=bool(full_page))

            meta_file = out_file.with_suffix(out_file.suffix + ".meta.json")
            meta_payload = {
                "mode": "url-shot",
                "url": url,
                "width": int(width) * max(1, int(scale)),
                "height": int(height) * max(1, int(scale)),
                "scale": max(1, int(scale)),
                "color_scheme": eff_scheme,
                "boxes": boxes,
                "focus": focus,
            }
            meta_file.write_text(json.dumps(meta_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

            return CaptureResult(
                ok=True,
                mode="url-shot",
                status="ready",
                out_path=str(out_file),
                meta_path=str(meta_file),
                width=meta_payload["width"],
                height=meta_payload["height"],
                boxes=boxes,
                focus=focus,
                exit_code=0,
            )
        finally:
            browser.close()


# ============ 2. url-scroll：平滑滚动 30fps bt709 静音 MP4 ============


def capture_url_scroll(
    url: str,
    out_path: str | Path,
    *,
    width: int = 1080,
    height: int = 960,
    duration_s: float = 4.0,
    fps: int = 30,
    hide_selectors: Sequence[str] = (),
    frame_browser: bool = False,
    brand_profile: Mapping[str, Any] | None = None,
    color_scheme: str = "auto",
) -> CaptureResult:
    """步进 easeInOutCubic 平滑滚动录屏（首尾各停顿 0.5s），FFmpeg 封装恒定 30fps bt709 静音 MP4。"""

    try:
        from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]
    except ImportError:
        return CaptureResult(
            ok=False,
            mode="url-scroll",
            status="playwright_unavailable",
            blocked_reason="Playwright 未安装，请运行 `uv run --project plugins/broll_engine --extra browser playwright install chromium`",
            exit_code=10,
        )

    out_file = Path(out_path).expanduser().resolve()
    out_file.parent.mkdir(parents=True, exist_ok=True)
    theme = extract_brand_capture_theme(brand_profile)
    eff_scheme = theme["color_scheme"] if color_scheme == "auto" else color_scheme
    dur = max(2.0, min(12.0, float(duration_s)))
    target_fps = max(15, min(60, int(fps)))
    total_frames = int(round(dur * target_fps))
    pause_frames = min(total_frames // 4, int(round(0.5 * target_fps)))

    with tempfile.TemporaryDirectory(prefix="talkcut-scroll-") as tmp_dir:
        frames_dir = Path(tmp_dir)
        with sync_playwright() as pw:
            try:
                browser = _launch_chromium(pw)
            except Exception as exc:
                return CaptureResult(
                    ok=False,
                    mode="url-scroll",
                    status="playwright_unavailable",
                    blocked_reason=f"无法启动 Chromium: {exc}",
                    exit_code=10,
                )
            try:
                context = browser.new_context(
                    viewport={"width": int(width), "height": int(height)},
                    device_scale_factor=1,
                    color_scheme=eff_scheme,
                )
                page = context.new_page()
                resp = page.goto(url, wait_until="domcontentloaded", timeout=30_000)
                http_status = int(resp.status) if resp is not None else None
                blocked, reason = detect_access_gate(
                    http_status=http_status,
                    page_title=page.title(),
                    page_html=page.content(),
                )
                if blocked:
                    return CaptureResult(
                        ok=False,
                        mode="url-scroll",
                        status="blocked_by_gate",
                        blocked_reason=reason,
                        exit_code=13,
                    )

                _apply_cleanup_and_brand_frame(
                    page,
                    hide_selectors=hide_selectors,
                    brand_theme=theme,
                    frame_browser=frame_browser,
                    url_label=url,
                )
                max_scroll = int(
                    page.evaluate("() => Math.max(0, document.documentElement.scrollHeight - window.innerHeight)")
                )
                scroll_target = min(max_scroll, int(height * 1.6))

                move_frames = max(1, total_frames - 2 * pause_frames)
                for idx in range(total_frames):
                    if idx < pause_frames:
                        ratio = 0.0
                    elif idx >= total_frames - pause_frames:
                        ratio = 1.0
                    else:
                        progress = (idx - pause_frames) / move_frames
                        ratio = _ease_in_out_cubic(progress)
                    y = int(round(scroll_target * ratio))
                    page.evaluate(f"window.scrollTo(0, {y})")
                    page.screenshot(path=str(frames_dir / f"frame_{idx:05d}.png"))
            finally:
                browser.close()

        # 精确封装恒定 30fps, yuv420p, bt709, -an 静音标准 MP4
        ffmpeg_bin = shutil.which("ffmpeg") or "ffmpeg"
        subprocess.run(
            [
                ffmpeg_bin,
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-framerate",
                str(target_fps),
                "-i",
                str(frames_dir / "frame_%05d.png"),
                "-vf",
                "scale=trunc(iw/2)*2:trunc(ih/2)*2",
                "-c:v",
                "libx264",
                "-r",
                str(target_fps),
                "-pix_fmt",
                "yuv420p",
                "-colorspace",
                "bt709",
                "-color_primaries",
                "bt709",
                "-color_trc",
                "bt709",
                "-an",
                "-movflags",
                "+faststart",
                str(out_file),
            ],
            check=True,
            capture_output=True,
            timeout=120,
        )

    return CaptureResult(
        ok=True,
        mode="url-scroll",
        status="ready",
        out_path=str(out_file),
        width=int(width) - (int(width) % 2),
        height=int(height) - (int(height) % 2),
        duration_ms=int(round(dur * 1000)),
        exit_code=0,
    )


# ============ 3. term-card：真实命令输出/代码文件渲染（严禁伪造输出） ============


def render_terminal_card_html(
    source_file: str | Path,
    *,
    title: str | None = None,
    highlight_error: str | None = None,
    highlight_warn: str | None = None,
    highlight_focus: str | None = None,
    brand_profile: Mapping[str, Any] | None = None,
    max_lines: int = 42,
) -> str:
    """将真实存在的命令输出/代码文件渲染为带品牌主题与行高亮的 macOS 风格终端卡片 HTML。"""

    src = Path(source_file).expanduser().resolve()
    if not src.is_file():
        raise FileNotFoundError(f"真实性铁律：term-card 仅接受真实存在的文件，未找到 {src}")

    theme = extract_brand_capture_theme(brand_profile)
    is_dark = theme["color_scheme"] == "dark"
    bg = theme["bg_dark"] if is_dark else "#f6f3ec"
    surface = "#1c1a18" if is_dark else "#fcfbf7"
    ink = "#f2ece3" if is_dark else "#1c1917"
    muted = "#8c847a" if is_dark else "#787066"
    accent = theme["accent"]
    radius = theme["card_radius_px"]

    raw_lines = src.read_text(encoding="utf-8", errors="replace").splitlines()[:max_lines]
    err_re = re.compile(highlight_error, re.IGNORECASE) if highlight_error else None
    warn_re = re.compile(highlight_warn, re.IGNORECASE) if highlight_warn else None
    focus_re = re.compile(highlight_focus, re.IGNORECASE) if highlight_focus else None

    line_html_parts: list[str] = []
    for idx, line in enumerate(raw_lines, start=1):
        cls = "term-line"
        if err_re and err_re.search(line):
            cls += " is-error"
        elif warn_re and warn_re.search(line):
            cls += " is-warn"
        elif focus_re and focus_re.search(line):
            cls += " is-focus"
        line_html_parts.append(
            f'<div class="{cls}"><span class="ln">{idx:02d}</span><span class="code">{html.escape(line) or " "}</span></div>'
        )

    card_title = title or src.name
    return (
        "<!doctype html>\n<html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        "<style>"
        f"body{{margin:0;padding:28px;background:{bg};font-family:'JetBrains Mono','SF Mono',Menlo,monospace;}}"
        f".card{{background:{surface};color:{ink};border-radius:{radius}px;border:1px solid {accent}44;"
        f"box-shadow:{theme['card_shadow']};overflow:hidden;}}"
        f".bar{{display:flex;align-items:center;gap:8px;padding:12px 16px;border-bottom:1px solid {accent}24;}}"
        ".dot{width:11px;height:11px;border-radius:50%;display:inline-block;}"
        f".ttl{{margin-left:8px;font-size:13px;color:{muted};font-weight:600;}}"
        ".body{padding:14px 0;font-size:13.5px;line-height:1.65;}"
        ".term-line{display:flex;gap:14px;padding:1px 18px;white-space:pre-wrap;word-break:break-all;}"
        f".ln{{color:{muted};user-select:none;min-width:24px;text-align:right;}}"
        ".is-error{background:rgba(224,90,79,0.20);border-left:3px solid #e05a4f;}"
        ".is-warn{background:rgba(232,146,56,0.18);border-left:3px solid #e89238;}"
        f".is-focus{{background:{accent}24;border-left:3px solid {accent};}}"
        "</style></head><body>"
        '<div class="card"><div class="bar">'
        '<span class="dot" style="background:#e05a4f"></span>'
        '<span class="dot" style="background:#e5a84b"></span>'
        '<span class="dot" style="background:#3fb68b"></span>'
        f'<span class="ttl">{html.escape(card_title)}</span></div>'
        f'<div class="body">{"".join(line_html_parts)}</div></div></body></html>'
    )


def capture_term_card(
    source_file: str | Path,
    out_path: str | Path,
    *,
    title: str | None = None,
    width: int = 1080,
    height: int = 720,
    scale: int = 2,
    highlight_error: str | None = None,
    highlight_warn: str | None = None,
    highlight_focus: str | None = None,
    brand_profile: Mapping[str, Any] | None = None,
) -> CaptureResult:
    """用真实输出文件渲染 macOS 终端卡片（Playwright 2× PNG）。"""

    try:
        card_html = render_terminal_card_html(
            source_file,
            title=title,
            highlight_error=highlight_error,
            highlight_warn=highlight_warn,
            highlight_focus=highlight_focus,
            brand_profile=brand_profile,
        )
    except FileNotFoundError as exc:
        return CaptureResult(ok=False, mode="term-card", status="error", error=str(exc), exit_code=2)

    try:
        from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]
    except ImportError:
        return CaptureResult(
            ok=False,
            mode="term-card",
            status="playwright_unavailable",
            blocked_reason="Playwright 未安装，无法渲染 term-card PNG",
            exit_code=10,
        )

    out_file = Path(out_path).expanduser().resolve()
    out_file.parent.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as pw:
        try:
            browser = _launch_chromium(pw)
        except Exception as exc:
            return CaptureResult(
                ok=False,
                mode="term-card",
                status="playwright_unavailable",
                blocked_reason=f"无法启动 Chromium: {exc}",
                exit_code=10,
            )
        try:
            context = browser.new_context(
                viewport={"width": int(width), "height": int(height)},
                device_scale_factor=max(1, int(scale)),
            )
            page = context.new_page()
            page.set_content(card_html, wait_until="load")
            page.locator(".card").screenshot(path=str(out_file))
        finally:
            browser.close()

    return CaptureResult(
        ok=True,
        mode="term-card",
        status="ready",
        out_path=str(out_file),
        width=int(width) * max(1, int(scale)),
        height=int(height) * max(1, int(scale)),
        exit_code=0,
    )


def capture_batch(
    jobs: Sequence[Mapping[str, Any]],
    *,
    brand_profile: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """批量抓取 proof 槽位，单槽异常完全隔离。"""

    results: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    for job in jobs:
        mode = str(job.get("mode") or "url-shot")
        slot_id = str(job.get("slot_id") or "")
        out_path = str(job.get("out_path") or "")
        try:
            if mode == "url-scroll":
                res = capture_url_scroll(
                    str(job.get("url") or ""),
                    out_path,
                    width=int(job.get("width") or 1080),
                    height=int(job.get("height") or 960),
                    duration_s=float(job.get("duration_s") or 4.0),
                    brand_profile=brand_profile,
                    color_scheme=str(job.get("color_scheme") or "auto"),
                )
            elif mode == "term-card":
                res = capture_term_card(
                    str(job.get("source_file") or ""),
                    out_path,
                    title=job.get("title"),
                    highlight_error=job.get("highlight_error"),
                    highlight_warn=job.get("highlight_warn"),
                    highlight_focus=job.get("highlight_focus"),
                    brand_profile=brand_profile,
                )
            else:
                res = capture_url_shot(
                    str(job.get("url") or ""),
                    out_path,
                    width=int(job.get("width") or 1080),
                    height=int(job.get("height") or 960),
                    selector=job.get("selector"),
                    highlight_text=job.get("highlight_text"),
                    highlight_selectors=job.get("highlight_selectors") or (),
                    bake_highlight=bool(job.get("bake_highlight", False)),
                    frame_browser=bool(job.get("frame_browser", False)),
                    brand_profile=brand_profile,
                    color_scheme=str(job.get("color_scheme") or "auto"),
                )
        except Exception as exc:
            res = CaptureResult(ok=False, mode=mode, status="error", error=str(exc), exit_code=20)
        entry = {"slot_id": slot_id, **res.to_dict()}
        results.append(entry)
        if not res.ok:
            failed.append(entry)
    return {"ok": len(failed) == 0, "results": results, "failed": failed}


__all__ = [
    "CLEANUP_CSS",
    "CaptureResult",
    "capture_batch",
    "capture_term_card",
    "capture_url_scroll",
    "capture_url_shot",
    "detect_access_gate",
    "extract_brand_capture_theme",
    "render_terminal_card_html",
]
