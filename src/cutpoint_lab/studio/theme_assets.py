from __future__ import annotations

from collections.abc import Iterable
from functools import lru_cache
import html
from pathlib import Path


STUDIO_TOKENS_CSS_PATH = Path(__file__).resolve().parent / "static" / "studio-tokens.css"

# 统一 1.5px 线性内联 SVG 图标集（viewBox="0 0 16 16", stroke="currentColor"）
# 覆盖 06-ui-ux-overhaul.md §1.4 全部常用图标，彻底取代彩色 Emoji
SVG_ICONS: dict[str, str] = {
    "scissors": (
        '<circle cx="4.5" cy="4.5" r="2"/>'
        '<circle cx="4.5" cy="11.5" r="2"/>'
        '<path d="M13.5 3.5L6.2 10.2M6.2 5.8l7.3 6.7"/>'
    ),
    "play": '<polygon points="4.5,2.8 13,8 4.5,13.2"/>',
    "pause": '<rect x="3.8" y="3" width="3" height="10" rx="0.8"/><rect x="9.2" y="3" width="3" height="10" rx="0.8"/>',
    "skip-prev-seam": '<path d="M4 3.5v9"/><polygon points="12.5,3.5 6.5,8 12.5,12.5"/>',
    "skip-next-seam": '<path d="M12 3.5v9"/><polygon points="3.5,3.5 9.5,8 3.5,12.5"/>',
    "volume": (
        '<polygon points="2.5,6 5.8,6 9.5,3 9.5,13 5.8,10 2.5,10"/>'
        '<path d="M11.8 5.5a3.5 3.5 0 0 1 0 5M13.6 3.8a6 6 0 0 1 0 8.4"/>'
    ),
    "waveform": '<path d="M2 8v0M4.5 5.5v5M7 3v10M9.5 4.5v7M12 6v4M14 7.5v1"/>',
    "sparkles": (
        '<path d="M8 2l1.2 3.3L12.5 6.5 9.2 7.7 8 11 6.8 7.7 3.5 6.5l3.3-1.2L8 2z"/>'
        '<path d="M12.8 10.8l.6 1.5 1.5.6-1.5.6-.6 1.5-.6-1.5-1.5-.6 1.5-.6.6-1.5z"/>'
    ),
    "shield-alert": (
        '<path d="M8 2L3 4.2v3.6c0 3.1 2.1 5.6 5 6.4 2.9-.8 5-3.3 5-6.4V4.2L8 2z"/>'
        '<path d="M8 5.5v3.2M8 11v.2"/>'
    ),
    "check-circle": '<circle cx="8" cy="8" r="6"/><path d="M5.4 8.2l1.8 1.8 3.5-3.8"/>',
    "layers": '<polygon points="8,2.2 14,5.5 8,8.8 2,5.5"/><path d="M2 8.5l6 3.3 6-3.3M2 11.2l6 3.3 6-3.3"/>',
    "users": (
        '<circle cx="6" cy="5.5" r="2.2"/>'
        '<path d="M2.2 13a3.8 3.8 0 0 1 7.6 0"/>'
        '<circle cx="11.2" cy="6" r="1.7"/>'
        '<path d="M10.5 10.2a3 3 0 0 1 3.5 2.8"/>'
    ),
    "sliders": (
        '<path d="M2.5 4.5h11M2.5 8h11M2.5 11.5h11"/>'
        '<circle cx="5.5" cy="4.5" r="1.3" fill="var(--surface-2, #1c1a18)"/>'
        '<circle cx="10.5" cy="8" r="1.3" fill="var(--surface-2, #1c1a18)"/>'
        '<circle cx="6.5" cy="11.5" r="1.3" fill="var(--surface-2, #1c1a18)"/>'
    ),
    "sun": (
        '<circle cx="8" cy="8" r="2.8"/>'
        '<path d="M8 1.8v1.6M8 12.6v1.6M1.8 8h1.6M12.6 8h1.6'
        'M3.6 3.6l1.1 1.1M11.3 11.3l1.1 1.1M12.4 3.6l-1.1 1.1M4.7 11.3l-1.1 1.1"/>'
    ),
    "moon": '<path d="M12.8 9.6A5.2 5.2 0 1 1 6.4 3.2a4.2 4.2 0 0 0 6.4 6.4z"/>',
    "undo": '<path d="M5.2 4.2L2.5 6.8l2.7 2.6"/><path d="M2.8 6.8h6.4a3.6 3.6 0 1 1 0 7.2H7"/>',
    "redo": '<path d="M10.8 4.2l2.7 2.6-2.7 2.6"/><path d="M13.2 6.8H6.8a3.6 3.6 0 1 0 0 7.2H9"/>',
    "download": '<path d="M8 2.5v7.5M5 7.5l3 3 3-3M2.8 13.2h10.4"/>',
    "send-polish": '<path d="M13.5 2.5L7.2 8.8"/><polygon points="13.5,2.5 9.6,13.5 7.2,8.8 2.5,6.4"/>',
    "keyboard": (
        '<rect x="1.8" y="3.8" width="12.4" height="8.4" rx="1.6"/>'
        '<path d="M4.2 6.5h.6M6.8 6.5h.6M9.4 6.5h.6M11.8 6.5h.6M4.8 9.5h6.4"/>'
    ),
    "external-link": '<path d="M9.5 2.5h4v4M13.5 2.5L7.8 8.2M12 9v4a1 1 0 0 1-1 1H3.5a1 1 0 0 1-1-1V5.5a1 1 0 0 1 1-1H7"/>',
    "refresh": '<path d="M13.2 7.2A5.3 5.3 0 1 0 12 11.6"/><path d="M13.5 3.5v3.8H9.7"/>',
    "folder": '<path d="M2 4.5a1.2 1.2 0 0 1 1.2-1.2h3.1l1.4 1.5h5.1A1.2 1.2 0 0 1 14 6v6.2a1.2 1.2 0 0 1-1.2 1.2H3.2A1.2 1.2 0 0 1 2 12.2V4.5z"/>',
    "search": '<circle cx="7.2" cy="7.2" r="4.4"/><path d="M10.5 10.5l3 3"/>',
    "star": '<polygon points="8,2.2 9.8,5.9 13.8,6.5 10.9,9.3 11.6,13.3 8,11.4 4.4,13.3 5.1,9.3 2.2,6.5 6.2,5.9"/>',
    "lock": '<rect x="3.5" y="7.2" width="9" height="6.3" rx="1.3"/><path d="M5.5 7.2V5.2a2.5 2.5 0 0 1 5 0v2"/>',
    "check": '<path d="M3.2 8.4l3.1 3.1 6.5-6.8"/>',
    "x": '<path d="M4 4l8 8M12 4l-8 8"/>',
    "chevron-down": '<path d="M4 6l4 4 4-4"/>',
    "chevron-right": '<path d="M6 4l4 4-4 4"/>',
    "alert-triangle": '<path d="M8 2.4L1.8 13h12.4L8 2.4zM8 6.4v3M8 11.2v.2"/>',
    "film": '<rect x="2" y="3" width="12" height="10" rx="1.4"/><path d="M5 3v10M11 3v10M2 6h3M11 6h3M2 10h3M11 10h3"/>',
    "eye": '<path d="M1.8 8s2.4-4 6.2-4 6.2 4 6.2 4-2.4 4-6.2 4-6.2-4-6.2-4z"/><circle cx="8" cy="8" r="1.8"/>',
    "grip-vertical": (
        '<circle cx="6" cy="4.2" r="0.8" fill="currentColor"/>'
        '<circle cx="10" cy="4.2" r="0.8" fill="currentColor"/>'
        '<circle cx="6" cy="8" r="0.8" fill="currentColor"/>'
        '<circle cx="10" cy="8" r="0.8" fill="currentColor"/>'
        '<circle cx="6" cy="11.8" r="0.8" fill="currentColor"/>'
        '<circle cx="10" cy="11.8" r="0.8" fill="currentColor"/>'
    ),
    "upload": '<path d="M8 10.5V3M5 5.8L8 2.8l3 3M2.8 13.2h10.4"/>',
}


@lru_cache(maxsize=1)
def load_studio_tokens_css() -> str:
    """读取统一视觉设计 Token 文件（单一真相源，供四大界面静态伺服或内联注入）。"""

    return STUDIO_TOKENS_CSS_PATH.read_text(encoding="utf-8")


def inline_tokens_style_tag() -> str:
    """返回可直接嵌入单文件离线 HTML <head> 的 <style> 标签。"""

    css = load_studio_tokens_css().replace("</style>", "<\\/style>")
    return f'<style data-source="studio-tokens">\n{css}\n</style>'


def svg_icon(
    name: str,
    *,
    size: int = 16,
    css_class: str = "",
    aria_label: str | None = None,
) -> str:
    """渲染指定名称的 1.5px 线性内联 SVG 图标字符串。"""

    if name not in SVG_ICONS:
        raise KeyError(f"未知 SVG 图标名称: {name!r}，可选: {', '.join(sorted(SVG_ICONS))}")

    classes = f"icon icon-{name}" + (f" {css_class.strip()}" if css_class.strip() else "")
    class_attr = html.escape(classes, quote=True)
    if aria_label:
        a11y = f'role="img" aria-label="{html.escape(aria_label, quote=True)}"'
    else:
        a11y = 'aria-hidden="true"'

    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{int(size)}" height="{int(size)}" '
        f'viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" '
        f'stroke-linecap="round" stroke-linejoin="round" class="{class_attr}" {a11y}>'
        f"{SVG_ICONS[name]}</svg>"
    )


def load_svg_sprite(names: Iterable[str] | None = None) -> str:
    """生成隐藏的 SVG <symbol> Sprite，供离线单文件 HTML 通过 <use href="#icon-..."> 复用。"""

    selected = list(SVG_ICONS.keys()) if names is None else list(names)
    symbols: list[str] = []
    for name in selected:
        if name not in SVG_ICONS:
            raise KeyError(f"未知 SVG 图标名称: {name!r}")
        symbols.append(
            f'<symbol id="icon-{html.escape(name, quote=True)}" viewBox="0 0 16 16" '
            f'fill="none" stroke="currentColor" stroke-width="1.5" '
            f'stroke-linecap="round" stroke-linejoin="round">{SVG_ICONS[name]}</symbol>'
        )
    inner = "\n".join(symbols)
    return f'<svg xmlns="http://www.w3.org/2000/svg" hidden aria-hidden="true">\n<defs>\n{inner}\n</defs>\n</svg>'


__all__ = [
    "STUDIO_TOKENS_CSS_PATH",
    "SVG_ICONS",
    "inline_tokens_style_tag",
    "load_studio_tokens_css",
    "load_svg_sprite",
    "svg_icon",
]
