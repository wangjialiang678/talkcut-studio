from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any


class RkUnavailableError(RuntimeError):
    """本机未安装或无法执行 remotion-kit (rk) 时抛出，映射至插件退出码 10。"""

    exit_code = 10
    code = "RK_UNAVAILABLE"


def find_rk_binary() -> tuple[list[str] | None, str]:
    """按确定性顺序探测本机 rk 可执行命令，严禁硬编码个人家目录绝对路径。"""

    env_bin = os.environ.get("REMOTION_KIT_BIN", "").strip()
    if env_bin:
        p = Path(env_bin).expanduser()
        if p.is_file():
            if p.suffix == ".mjs":
                node = shutil.which("node")
                if node:
                    return [node, str(p)], f"REMOTION_KIT_BIN:{p}"
                return None, "找到 REMOTION_KIT_BIN(.mjs) 但缺少 node"
            return [str(p)], f"REMOTION_KIT_BIN:{p}"

    rk_which = shutil.which("rk")
    if rk_which:
        return [rk_which], f"PATH:{rk_which}"

    env_root = os.environ.get("REMOTION_KIT_ROOT", "").strip()
    if env_root:
        cand = Path(env_root).expanduser() / "bin" / "rk.mjs"
        if cand.is_file():
            node = shutil.which("node")
            if node:
                return [node, str(cand)], f"REMOTION_KIT_ROOT:{cand}"
            return None, "找到 REMOTION_KIT_ROOT 但缺少 node"

    # 相对仓库同级目录探测 ../remotion-kit/bin/rk.mjs（对齐 03-polish §0）
    repo_root = Path(__file__).resolve().parents[2]
    sibling = repo_root.parent / "remotion-kit" / "bin" / "rk.mjs"
    if sibling.is_file():
        node = shutil.which("node")
        if node:
            return [node, str(sibling)], f"sibling:{sibling}"
        return None, "找到 ../remotion-kit/bin/rk.mjs 但缺少 node"

    return None, "未在 PATH / REMOTION_KIT_ROOT / 同级目录找到 remotion-kit (rk)"


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    tmp: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False
        ) as handle:
            tmp = Path(handle.name)
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        tmp = None
    finally:
        if tmp is not None and tmp.exists():
            tmp.unlink(missing_ok=True)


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


def compile_event_to_rk_layer(
    event: Mapping[str, Any],
    canvas: Mapping[str, Any],
    theme_tokens: Mapping[str, Any],
) -> dict[str, Any]:
    """将统一 14+1 DSL 单个透明事件编译为 remotion-kit layer 定义（支持全部 12 类 Alpha 特效）。"""

    kind = str(event["kind"])
    start_s = round(int(event["start_ms"]) / 1000.0, 4)
    end_s = round(int(event["end_ms"]) / 1000.0, 4)
    dur_s = max(0.05, round(end_s - start_s, 4))
    payload = event.get("payload") if isinstance(event.get("payload"), Mapping) else {}
    style = event.get("style") if isinstance(event.get("style"), Mapping) else {}
    pos = event.get("position") if isinstance(event.get("position"), Mapping) else {}
    motion = event.get("motion") if isinstance(event.get("motion"), Mapping) else {}

    accent = str(style.get("accent_color") or theme_tokens.get("accent") or "#F5C542")
    color = str(style.get("color") or theme_tokens.get("text_primary") or "#FFFFFF")
    base_pos = {"x": pos.get("x", "center"), "y": pos.get("y", "center")}

    common: dict[str, Any] = {
        "id": str(event.get("event_id", "")),
        "start": start_s,
        "duration": dur_s,
        "position": base_pos,
        "zIndex": int(event.get("z_index", 20)),
    }

    if kind == "popIn":
        return {
            **common,
            "type": "subtitle",
            "preset": "popIn",
            "cues": [
                {
                    "start": 0.0,
                    "end": dur_s,
                    "text": str(payload.get("text", "")),
                    "highlights": payload.get("highlights", []),
                }
            ],
            "style": {
                "size": int(style.get("font_size") or payload.get("font_size") or 66),
                "color": color,
                "accent": accent,
                "strokeWidth": style.get("stroke_width", 10),
                "strokeColor": style.get("stroke_color", "#0A0D24"),
            },
        }

    if kind == "wordKaraoke":
        toks = [
            {
                "text": str(t.get("text", "")),
                "start": round(int(t.get("start_ms", 0)) / 1000.0, 4),
                "end": round(int(t.get("end_ms", 0)) / 1000.0, 4),
                "highlight": bool(t.get("highlight", False)),
            }
            for t in (payload.get("tokens") or [])
            if isinstance(t, Mapping)
        ]
        return {
            **common,
            "type": "wordKaraoke",
            "tokens": toks,
            "karaokeStyle": str(payload.get("style") or "glow"),
            "activeColor": str(payload.get("active_color") or accent),
            "inactiveColor": str(payload.get("inactive_color") or "rgba(255,255,255,0.58)"),
            "activeScale": float(payload.get("active_scale", 1.13)),
            "maxCharsPerLine": int(payload.get("max_chars_per_line", 13)),
            "style": {"size": int(style.get("font_size", 62)), "color": color},
        }

    if kind == "typewriter":
        return {
            **common,
            "type": "typewriter",
            "text": str(payload.get("text", "")),
            "secondLine": payload.get("second_line"),
            "cps": float(payload.get("cps", 14.0)),
            "cursorStyle": str(payload.get("cursor_style", "bar")),
            "cursorColor": str(payload.get("cursor_color") or accent),
            "syncTokens": payload.get("sync_tokens") or [],
            "style": {"size": int(style.get("font_size", 56)), "color": color},
        }

    if kind == "highlightPill":
        return {
            **common,
            "type": "highlightPill",
            "text": str(payload.get("text", "")),
            "targetPhrase": str(payload.get("target_phrase", "")),
            "pillColor": str(payload.get("pill_color") or accent),
            "pillTextColor": str(payload.get("pill_text_color") or "#0A0D24"),
            "wipeMs": int(payload.get("wipe_ms", 220)),
            "radius": int(payload.get("radius", 14)),
            "style": {"size": int(style.get("font_size", 58)), "color": color},
        }

    if kind == "slam":
        return {
            **common,
            "type": "impact",
            "text": str(payload.get("text", "")),
            "subtext": payload.get("subtext"),
            "entrance": str(payload.get("entrance") or ("sweep" if payload.get("gold_sheen") else "slam")),
            "orientation": str(payload.get("orientation") or "horizontal"),
            "startScale": float(payload.get("start_scale", 1.35)),
            "endScale": float(payload.get("end_scale", 1.0)),
            "stopMs": int(payload.get("stop_ms", 125)),
            "motionBlurPx": float(payload.get("motion_blur_px", 3.0)),
            "goldSheen": bool(payload.get("gold_sheen", True)),
            "style": {
                "size": int(style.get("font_size") or payload.get("font_size") or 118),
                "color": str(style.get("color") or payload.get("color") or "#F8BC14"),
                "strokePx": float(style.get("stroke_width") or payload.get("stroke_px") or 4.5),
                "strokeColor": str(style.get("stroke_color") or "#0A0D24"),
            },
        }

    if kind == "stamp":
        return {
            **common,
            "type": "stamp",
            "text": str(payload.get("text", "")),
            "color": str(payload.get("color") or style.get("color") or accent),
            "tiltDeg": float(payload.get("tilt_deg", -5.0)),
            "borderPx": int(payload.get("border_px", 8)),
            "borderStyle": str(payload.get("border_style", "solid")),
            "bgAlpha": float(payload.get("bg_alpha", 0.72)),
            "style": {"size": int(style.get("font_size", 108))},
        }

    if kind == "equation":
        return {
            **common,
            "type": "equation",
            "steps": list(payload.get("steps") or []),
            "accentColor": str(payload.get("accent_color") or accent),
            "chipBg": str(payload.get("chip_bg") or "rgba(10,13,36,0.86)"),
            "style": {"size": int(style.get("font_size", 40))},
        }

    if kind == "qaCard":
        return {
            **common,
            "type": "qaCard",
            "question": str(payload.get("question", "")),
            "en": payload.get("en"),
            "badge": str(payload.get("badge") or "核心问题"),
            "askerName": payload.get("asker_name"),
            "accentColor": str(payload.get("accent_color") or accent),
            "barGlow": bool(payload.get("bar_glow", True)),
            "style": {"size": int(style.get("font_size", 48))},
        }

    if kind == "lowerThird":
        subtitle_parts = [str(x) for x in (payload.get("title"), payload.get("org")) if x]
        return {
            **common,
            "type": "lowerThird",
            "title": str(payload.get("name", "")),
            "enName": payload.get("en_name"),
            "subtitle": " · ".join(subtitle_parts),
            "side": str(payload.get("side", "left")),
            "accent": str(payload.get("accent_color") or accent),
            "frostedBackdrop": bool(payload.get("frosted_backdrop", False)),
            "in": "slideLeft" if str(payload.get("side", "left")) == "left" else "slideRight",
        }

    if kind == "frostedTitleCard":
        return {
            **common,
            "type": "frostedTitleCard",
            "title": str(payload.get("title", "")),
            "subtitle": payload.get("subtitle"),
            "badge": payload.get("badge"),
            "frostedBackdrop": bool(payload.get("frosted_backdrop", True)),
            "borderColor": str(payload.get("border_color") or "rgba(255,255,255,0.34)"),
            "dividerColor": str(payload.get("divider_color") or accent),
            "accent": str(payload.get("divider_color") or payload.get("accent_color") or accent),
        }

    if kind == "chapterCard":
        return {
            **common,
            "type": "chapter",
            "index": int(payload.get("index", 1)),
            "numberLabel": str(payload.get("number_label") or f"{int(payload.get('index', 1)):02d}"),
            "title": str(payload.get("title", "")),
            "subtitle": payload.get("subtitle"),
            "badge": payload.get("badge"),
            "mode": str(payload.get("mode", "overlay")),
            "frostedBackdrop": bool(payload.get("frosted_backdrop", False)),
            "accent": str(payload.get("accent_color") or accent),
        }

    if kind == "dataCounter":
        mode = str(payload.get("mode", "counter"))
        if mode == "delta":
            return {
                **common,
                "type": "dataDelta",
                "fromText": str(payload.get("from_text", "")),
                "toText": str(payload.get("to_text", "")),
                "label": str(payload.get("label", "")),
                "fontSize": int(payload.get("font_size", 132)),
                "accent": accent,
            }
        return {
            **common,
            "type": "counter",
            "from": float(payload.get("from", 0.0)),
            "to": float(payload.get("to", 100.0)),
            "decimals": int(payload.get("decimals", 0)),
            "prefix": str(payload.get("prefix", "")),
            "suffix": str(payload.get("suffix", "")),
            "label": str(payload.get("label", "")),
            "rampDuration": round(int(payload.get("ramp_ms", 850)) / 1000.0, 3),
            "accent": accent,
        }

    if kind == "graphicCard":
        return {
            **common,
            "type": "graphicCard",
            "template": str(payload.get("template", "metric_callout")),
            "title": str(payload.get("title", "")),
            "items": list(payload.get("items") or []),
            "footnote": payload.get("footnote"),
            "accent": accent,
        }

    # 未知扩展层兜底（保留完整参数避免静默丢数据）
    return {
        **common,
        "type": kind,
        "payload": dict(payload),
        "motion": dict(motion),
    }


def _map_rk_anchor(anchor: str | None) -> str:
    a = str(anchor or "center").strip()
    if a == "bottomCenter":
        return "bottom"
    if a in {"center", "top", "bottom", "left", "right", "topLeft", "topRight", "bottomLeft", "bottomRight", "auto"}:
        return a
    return "center"


def _resolve_int_coord(val: Any, total: int, default_val: int) -> int:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return int(round(val))
    s = str(val or "").strip().lower()
    if s == "center":
        return total // 2
    if s.endswith("%"):
        try:
            return int(round(total * float(s[:-1]) / 100.0))
        except ValueError:
            return default_val
    try:
        return int(round(float(s)))
    except ValueError:
        return default_val


def compile_event_to_rk_cli_layers(
    event: Mapping[str, Any],
    canvas: Mapping[str, Any],
    theme_tokens: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], bool]:
    """将统一 DSL 事件编译为 100% 符合本机 `remotion-kit` Zod schema 的可执行原生图层列表。

    返回 `(layers, supported)`：若 `supported=False`，调用方应平滑降级至 HyperFrames / Pillow 渲染器。
    """

    kind = str(event["kind"])
    cw = int(canvas["width"])
    ch = int(canvas["height"])
    is_portrait = ch >= cw
    start_s = round(max(0.0, int(event["start_ms"]) / 1000.0), 4)
    end_s = round(max(start_s + 0.05, int(event["end_ms"]) / 1000.0), 4)
    dur_s = max(0.05, round(end_s - start_s, 4))

    payload = event.get("payload") if isinstance(event.get("payload"), Mapping) else {}
    style = event.get("style") if isinstance(event.get("style"), Mapping) else {}
    pos = event.get("position") if isinstance(event.get("position"), Mapping) else {}
    size = event.get("size") if isinstance(event.get("size"), Mapping) else {}
    z_base = int(event.get("z_index", 20))

    primary = str(theme_tokens.get("primary") or "#F5C451")
    accent = str(style.get("accent_color") or payload.get("accent_color") or theme_tokens.get("accent") or primary)
    title_font = str(style.get("font_family") or theme_tokens.get("title_font_family") or "Songti SC")
    font_chain = theme_tokens.get("font_family")
    body_font = str(font_chain[0]) if isinstance(font_chain, list) and font_chain else "PingFang SC"

    is_frosted_title = kind == "frostedTitleCard" or (
        kind == "chapterCard"
        and (bool(payload.get("frosted_backdrop")) or payload.get("mode") == "frosted_title" or payload.get("card_style") == "frostedTitleCard")
    )

    if is_frosted_title:
        bw = _resolve_int_coord(size.get("width"), cw, 820)
        bh = _resolve_int_coord(size.get("height"), ch, 228 if is_portrait else 204)
        px = _resolve_int_coord(pos.get("x"), cw, 72 if is_portrait else 112)
        py = _resolve_int_coord(pos.get("y"), ch, 216 if is_portrait else 108)
        anchor = str(pos.get("anchor") or "topLeft")
        x1 = px if anchor == "topLeft" else (px - bw // 2)
        y1 = py if anchor == "topLeft" else (py - bh // 2)

        in_s = round(max(0.08, float(payload.get("fade_in_ms", 320)) / 1000.0), 3)
        out_s = round(max(0.08, float(payload.get("fade_out_ms", 420)) / 1000.0), 3)
        divider_col = str(payload.get("divider_color") or primary)
        title_col = str(payload.get("title_color") or style.get("color") or "#F9F6F0")
        border_col = str(payload.get("border_color") or "rgba(255,255,255,0.34)")
        title_fs = int(style.get("font_size") or (50 if is_portrait else 46))
        badge_txt = str(payload.get("badge") or "").strip()
        title_txt = str(payload.get("title") or "").strip()
        sub_txt = str(payload.get("subtitle") or "").strip()

        layers: list[dict[str, Any]] = [
            {
                "type": "shape",
                "shape": "rect",
                "start": start_s,
                "duration": dur_s,
                "in": "fade",
                "out": "fade",
                "inDuration": in_s,
                "outDuration": out_s,
                "spring": False,
                "position": {"x": x1, "y": y1},
                "anchor": "topLeft",
                "width": bw,
                "height": bh,
                "color": border_col,
                "fill": "rgba(255,255,255,0.08)",
                "strokeWidth": 1.5,
                "zIndex": z_base,
            }
        ]
        cur_y = y1 + 24
        pad_x = x1 + 36
        if badge_txt:
            layers.append(
                {
                    "type": "text",
                    "text": badge_txt,
                    "start": start_s,
                    "duration": dur_s,
                    "in": "fade",
                    "out": "fade",
                    "inDuration": in_s,
                    "outDuration": out_s,
                    "spring": False,
                    "position": {"x": pad_x, "y": cur_y},
                    "anchor": "topLeft",
                    "zIndex": z_base + 1,
                    "style": {
                        "font": body_font,
                        "size": 22,
                        "color": divider_col,
                        "weight": 700,
                        "letterSpacing": 4,
                        "align": "left",
                        "shadow": "0 1px 6px rgba(0,0,0,0.45)",
                    },
                }
            )
            cur_y += 34

        layers.append(
            {
                "type": "text",
                "text": title_txt or "深度对话",
                "start": start_s,
                "duration": dur_s,
                "in": "slideUp",
                "out": "fade",
                "inDuration": in_s,
                "outDuration": out_s,
                "spring": True,
                "position": {"x": pad_x, "y": cur_y},
                "anchor": "topLeft",
                "zIndex": z_base + 2,
                "style": {
                    "font": title_font,
                    "size": title_fs,
                    "color": title_col,
                    "weight": 800,
                    "lineHeight": 1.2,
                    "align": "left",
                    "maxWidth": bw - 72,
                    "shadow": "0 2px 12px rgba(0,0,0,0.48)",
                },
            }
        )
        cur_y += int(title_fs * 1.32)

        layers.append(
            {
                "type": "shape",
                "shape": "line",
                "draw": True,
                "start": start_s,
                "duration": dur_s,
                "in": "fade",
                "out": "fade",
                "inDuration": in_s,
                "outDuration": out_s,
                "spring": False,
                "position": {"x": pad_x, "y": cur_y},
                "anchor": "topLeft",
                "width": min(280, int(bw * 0.34)),
                "height": 4,
                "color": divider_col,
                "strokeWidth": 2.5,
                "zIndex": z_base + 2,
            }
        )
        cur_y += 14

        if sub_txt:
            layers.append(
                {
                    "type": "text",
                    "text": sub_txt,
                    "start": start_s,
                    "duration": dur_s,
                    "in": "fade",
                    "out": "fade",
                    "inDuration": in_s,
                    "outDuration": out_s,
                    "spring": False,
                    "position": {"x": pad_x, "y": cur_y},
                    "anchor": "topLeft",
                    "zIndex": z_base + 2,
                    "style": {
                        "font": body_font,
                        "size": 26,
                        "color": "rgba(245,242,235,0.92)",
                        "weight": 500,
                        "align": "left",
                        "maxWidth": bw - 72,
                        "shadow": "0 1px 6px rgba(0,0,0,0.45)",
                    },
                }
            )
        return layers, True

    if kind == "lowerThird":
        subtitle_parts = [str(x) for x in (payload.get("title"), payload.get("org")) if x]
        subtitle_str = " · ".join(subtitle_parts)
        if payload.get("frosted_backdrop"):
            bw = _resolve_int_coord(size.get("width"), cw, 660 if is_portrait else 620)
            bh = _resolve_int_coord(size.get("height"), ch, 152 if is_portrait else 144)
            px = _resolve_int_coord(pos.get("x"), cw, 68 if is_portrait else 112)
            py = _resolve_int_coord(pos.get("y"), ch, int(ch * 0.56) if is_portrait else int(ch * 0.68))
            anchor = str(pos.get("anchor") or "topLeft")
            x1 = px if anchor == "topLeft" else (px - bw // 2)
            y1 = py if anchor == "topLeft" else (py - bh // 2)
            in_s = round(max(0.08, float(payload.get("fade_in_ms", 280)) / 1000.0), 3)
            out_s = round(max(0.08, float(payload.get("fade_out_ms", 360)) / 1000.0), 3)
            name_fs = int(style.get("font_size") or (46 if is_portrait else 44))
            border_col = str(payload.get("border_color") or "rgba(255,255,255,0.30)")
            lt_accent = str(payload.get("accent_color") or primary)

            name_display = str(payload.get("name") or "")
            if payload.get("en_name"):
                name_display = f"{name_display}  {payload['en_name']}"
            layers = [
                {
                    "type": "shape",
                    "shape": "rect",
                    "start": start_s,
                    "duration": dur_s,
                    "in": "fade",
                    "out": "fade",
                    "inDuration": in_s,
                    "outDuration": out_s,
                    "spring": False,
                    "position": {"x": x1, "y": y1},
                    "anchor": "topLeft",
                    "width": bw,
                    "height": bh,
                    "color": border_col,
                    "fill": "rgba(255,255,255,0.08)",
                    "strokeWidth": 1.5,
                    "zIndex": z_base,
                },
                {
                    "type": "shape",
                    "shape": "rect",
                    "start": start_s,
                    "duration": dur_s,
                    "in": "slideLeft",
                    "out": "fade",
                    "inDuration": in_s,
                    "outDuration": out_s,
                    "spring": True,
                    "position": {"x": x1 + 22, "y": y1 + 18},
                    "anchor": "topLeft",
                    "width": 5,
                    "height": max(24, bh - 36),
                    "color": lt_accent,
                    "fill": lt_accent,
                    "strokeWidth": 1,
                    "zIndex": z_base + 1,
                },
                {
                    "type": "text",
                    "text": name_display,
                    "start": start_s,
                    "duration": dur_s,
                    "in": "slideLeft",
                    "out": "fade",
                    "inDuration": in_s,
                    "outDuration": out_s,
                    "spring": True,
                    "position": {"x": x1 + 44, "y": y1 + 22},
                    "anchor": "topLeft",
                    "zIndex": z_base + 2,
                    "style": {
                        "font": title_font,
                        "size": name_fs,
                        "color": "#F9F6F0",
                        "weight": 800,
                        "align": "left",
                        "maxWidth": bw - 68,
                        "shadow": "0 2px 10px rgba(0,0,0,0.48)",
                    },
                },
            ]
            if subtitle_str:
                layers.append(
                    {
                        "type": "text",
                        "text": subtitle_str,
                        "start": start_s,
                        "duration": dur_s,
                        "in": "fade",
                        "out": "fade",
                        "inDuration": in_s,
                        "outDuration": out_s,
                        "spring": False,
                        "position": {"x": x1 + 44, "y": y1 + 22 + int(name_fs * 1.26)},
                        "anchor": "topLeft",
                        "zIndex": z_base + 2,
                        "style": {
                            "font": body_font,
                            "size": max(20, int(round(name_fs * 0.56))),
                            "color": "rgba(245,242,235,0.92)",
                            "weight": 600,
                            "align": "left",
                            "maxWidth": bw - 68,
                            "shadow": "0 1px 6px rgba(0,0,0,0.45)",
                        },
                    }
                )
            return layers, True

        return [
            {
                "type": "lowerThird",
                "title": str(payload.get("name", "")),
                "subtitle": subtitle_str or None,
                "side": "right" if str(payload.get("side", "left")) == "right" else "left",
                "accent": str(payload.get("accent_color") or primary),
                "start": start_s,
                "duration": dur_s,
                "in": "slideLeft" if str(payload.get("side", "left")) == "left" else "slideRight",
                "out": "fade",
                "zIndex": z_base,
            }
        ], True

    if kind == "popIn":
        txt = str(payload.get("text", ""))
        pop_col = str(style.get("color") or payload.get("color") or accent)
        fs = int(style.get("font_size") or payload.get("font_size") or (70 if is_portrait else 62))
        sw = max(0.0, float(style.get("stroke_width", 8)) * 0.4)
        sc = str(style.get("stroke_color") or "#0A0D24")
        emphasis = []
        for h in payload.get("highlights") or []:
            ht = h.get("text") if isinstance(h, Mapping) else str(h)
            if ht:
                emphasis.append({"match": str(ht), "color": str(h.get("color") if isinstance(h, Mapping) and h.get("color") else accent), "weight": 900})
        layer: dict[str, Any] = {
            "type": "text",
            "text": txt,
            "start": start_s,
            "duration": dur_s,
            "in": "popIn",
            "out": "fade",
            "inDuration": 0.22,
            "outDuration": 0.14,
            "spring": True,
            "position": {"x": pos.get("x", "center"), "y": pos.get("y", 1240 if is_portrait else 760)},
            "anchor": _map_rk_anchor(pos.get("anchor") or "center"),
            "zIndex": z_base,
            "style": {
                "font": body_font,
                "size": fs,
                "color": pop_col,
                "weight": 900,
                "align": "center",
                "stroke": {"width": round(sw, 2), "color": sc},
                "shadow": "0 6px 18px rgba(0,0,0,0.52)",
                "maxWidth": int(size.get("width") or (800 if is_portrait else 960)),
            },
        }
        if emphasis:
            layer["emphasis"] = emphasis
        return [layer], True

    if kind == "slam":
        txt = str(payload.get("text", ""))
        subtext = str(payload.get("subtext") or "").strip()
        base_fs = int(style.get("font_size") or payload.get("font_size") or (108 if is_portrait else 96))
        fs = max(58, int(820 / max(1, len(txt)))) if len(txt) > 5 else base_fs
        slam_col = str(style.get("color") or payload.get("color") or primary)
        sc = str(style.get("stroke_color") or "#0A0D24")
        sw = max(2.0, float(style.get("stroke_width", 5.5)))
        px_val = pos.get("x", "center")
        py_val = pos.get("y", 1140 if is_portrait else 700)
        layers = [
            {
                "type": "text",
                "text": txt,
                "start": start_s,
                "duration": dur_s,
                "in": "scaleIn",
                "out": "fade",
                "inDuration": round(max(0.08, float(payload.get("stop_ms", 125)) / 1000.0), 3),
                "outDuration": 0.14,
                "spring": True,
                "position": {"x": px_val, "y": py_val},
                "anchor": "center",
                "zIndex": z_base,
                "style": {
                    "font": body_font,
                    "size": fs,
                    "color": slam_col,
                    "weight": 900,
                    "align": "center",
                    "stroke": {"width": round(sw, 2), "color": sc},
                    "shadow": "0 8px 22px rgba(0,0,0,0.62)",
                    "maxWidth": int(size.get("width") or (820 if is_portrait else 920)),
                },
            }
        ]
        if subtext:
            py_num = _resolve_int_coord(py_val, ch, ch // 2)
            layers.append(
                {
                    "type": "text",
                    "text": subtext,
                    "start": round(start_s + 0.12, 4),
                    "duration": max(0.1, round(dur_s - 0.12, 4)),
                    "in": "fade",
                    "out": "fade",
                    "inDuration": 0.15,
                    "outDuration": 0.14,
                    "spring": False,
                    "position": {"x": px_val, "y": py_num + int(fs * 0.78)},
                    "anchor": "center",
                    "zIndex": z_base + 1,
                    "style": {
                        "font": body_font,
                        "size": 30,
                        "color": "#FFFFFF",
                        "weight": 700,
                        "align": "center",
                        "background": {"color": "rgba(10,13,36,0.82)", "padding": "6px 20px", "radius": 10},
                    },
                }
            )
        return layers, True

    if kind == "typewriter":
        return [
            {
                "type": "typewriter",
                "text": str(payload.get("text", "")),
                "cps": float(payload.get("cps", 14.0)),
                "cursor": str(payload.get("cursor_style", "bar")) != "none",
                "start": start_s,
                "duration": dur_s,
                "position": {"x": pos.get("x", "center"), "y": pos.get("y", ch // 2)},
                "anchor": _map_rk_anchor(pos.get("anchor") or "center"),
                "zIndex": z_base,
                "style": {"font": body_font, "size": int(style.get("font_size", 56)), "color": str(style.get("color") or "#FFFFFF")},
            }
        ], True

    # 其余复杂特效（wordKaraoke / equation / qaCard / graphicCard / stamp / highlightPill / dataCounter delta）走 HyperFrames 渲染更精准
    return [], False


def compile_window_to_rk_cli_spec(
    window: Mapping[str, Any],
    canvas: Mapping[str, Any],
    theme_tokens: Mapping[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    """构造 100% 通过 `rk validate` 与 `rk overlay` 的可执行 remotion-kit spec，并报告不支持事件类型列表。"""

    fps = float(canvas["fps"])
    dur_s = max(1.0 / fps, round(int(window["duration_ms"]) / 1000.0, 4))
    title_font = str(theme_tokens.get("title_font_family") or "Songti SC")
    font_chain = theme_tokens.get("font_family")
    body_font = str(font_chain[0]) if isinstance(font_chain, list) and font_chain else "PingFang SC"

    cli_layers: list[dict[str, Any]] = []
    unsupported: list[str] = []
    for ev in window.get("local_events", []):
        ev_layers, ok = compile_event_to_rk_cli_layers(ev, canvas, theme_tokens)
        if not ok:
            unsupported.append(str(ev.get("kind", "unknown")))
        else:
            cli_layers.extend(ev_layers)

    cli_spec = {
        "canvas": {
            "width": int(canvas["width"]),
            "height": int(canvas["height"]),
            "fps": int(round(fps)),
            "duration": dur_s,
        },
        "background": {"type": "transparent"},
        "theme": {
            "preset": "dark",
            "accent": str(theme_tokens.get("accent") or theme_tokens.get("primary") or "#F5C451"),
            "font": {"title": title_font, "body": body_font},
        },
        "layers": cli_layers,
    }
    return cli_spec, unsupported


def compile_window_to_rk_spec(
    window: Mapping[str, Any],
    canvas: Mapping[str, Any],
    theme_tokens: Mapping[str, Any],
) -> dict[str, Any]:
    """将单个稀疏渲染窗编译为 remotion-kit 标准透明背景 spec JSON。"""

    fps = float(canvas["fps"])
    dur_s = max(1.0 / fps, round(int(window["duration_ms"]) / 1000.0, 4))
    layers = [
        compile_event_to_rk_layer(ev, canvas, theme_tokens)
        for ev in window.get("local_events", [])
    ]
    font_chain = theme_tokens.get("font_family")
    font_str = ", ".join(str(f) for f in font_chain) if isinstance(font_chain, list) else str(font_chain or "PingFang SC, sans-serif")

    return {
        "canvas": {
            "width": int(canvas["width"]),
            "height": int(canvas["height"]),
            "fps": int(round(fps)),
            "duration": dur_s,
        },
        "background": {"type": "transparent"},
        "theme": {
            "preset": "dark",
            "primary": str(theme_tokens.get("primary") or "#D4AF37"),
            "accent": str(theme_tokens.get("accent") or "#F5C542"),
            "text": str(theme_tokens.get("text_primary") or "#FFFFFF"),
            "font": font_str,
        },
        "layers": layers,
    }


def compile_batch_manifest(
    render_windows: Sequence[Mapping[str, Any]],
    canvas: Mapping[str, Any],
    theme_tokens: Mapping[str, Any],
    out_dir: str | Path,
    *,
    codec: str = "prores_4444",
    cache_dir: str | Path | None = None,
) -> dict[str, Any]:
    """将全部稀疏渲染窗编译为 `rk overlay-batch` 批渲任务清单（含窗口级 SHA-256 缓存命中检查）。"""

    out_root = Path(out_dir)
    specs_dir = out_root / "rk_specs"
    specs_dir.mkdir(parents=True, exist_ok=True)
    ext = "webm" if codec == "vp9_alpha" else "mov"
    cache_root = Path(cache_dir) if cache_dir is not None else None

    tasks: list[dict[str, Any]] = []
    for win in render_windows:
        win_id = str(win["window_id"])
        win_sha = str(win["window_sha256"])
        rk_spec = compile_window_to_rk_spec(win, canvas, theme_tokens)
        spec_path = specs_dir / f"{win_id}.rk.json"
        _atomic_write_json(spec_path, rk_spec)

        out_path = out_root / f"{win_id}.{ext}"
        cached_path = (cache_root / f"{win_sha}.{ext}") if cache_root is not None else None
        cache_hit = False
        if cached_path is not None and cached_path.is_file():
            try:
                from .hyperframes_adapter import probe_alpha_non_empty
            except ImportError:
                from hyperframes_adapter import probe_alpha_non_empty  # type: ignore[no-redef]
            cache_hit = bool(probe_alpha_non_empty(cached_path, window=win).get("ok"))

        tasks.append(
            {
                "window_id": win_id,
                "start_ms": int(win["start_ms"]),
                "end_ms": int(win["end_ms"]),
                "duration_ms": int(win["duration_ms"]),
                "window_sha256": win_sha,
                "spec_path": str(spec_path),
                "output_path": str(out_path),
                "cache_path": str(cached_path) if cached_path else None,
                "cache_hit": cache_hit,
                "layer_count": len(rk_spec["layers"]),
                "rk_spec": rk_spec,
            }
        )

    manifest = {
        "schema_version": "talkcut.rk_batch/v1",
        "codec": codec,
        "pixel_format": "yuva420p" if codec == "vp9_alpha" else "yuva444p10le",
        "window_count": len(tasks),
        "cache_hits": sum(1 for t in tasks if t["cache_hit"]),
        "tasks": [
            {k: v for k, v in t.items() if k != "rk_spec"}
            for t in tasks
        ],
    }
    manifest_path = out_root / "rk_batch_manifest.json"
    _atomic_write_json(manifest_path, manifest)
    return {
        "manifest_path": str(manifest_path),
        "manifest": manifest,
        "tasks": tasks,
    }


class RkAdapter:
    """本机 remotion-kit (rk) 双后端适配器（≤3 人主力默认，缺 rk 清晰报退出码 10）。"""

    name = "rk"

    def __init__(self, rk_cmd: Sequence[str] | None = None) -> None:
        if rk_cmd is not None:
            self._cmd: list[str] | None = [str(c) for c in rk_cmd]
            self._detail = "explicit_cmd"
        else:
            self._cmd, self._detail = find_rk_binary()

    def is_available(self) -> tuple[bool, str]:
        if not self._cmd:
            return False, self._detail
        return True, self._detail

    def _require_cmd(self) -> list[str]:
        ok, reason = self.is_available()
        if not ok or not self._cmd:
            raise RkUnavailableError(
                f"本机未找到 remotion-kit (rk): {reason}。请安装 remotion-kit 或切换 --backend hyperframes / auto"
            )
        return list(self._cmd)

    def supports_batch_subcommand(self) -> bool:
        if not self._cmd:
            return False
        proc = subprocess.run([*self._cmd, "--help"], capture_output=True, text=True, check=False)
        return proc.returncode == 0 and "overlay-batch" in (proc.stdout + proc.stderr)

    def _get_fallback_adapter(self) -> Any:
        try:
            from .hyperframes_adapter import HyperFramesAdapter
        except ImportError:
            from hyperframes_adapter import HyperFramesAdapter  # type: ignore[no-redef]
        return HyperFramesAdapter(allow_pillow_fallback=True)

    def render_still(
        self,
        window: Mapping[str, Any],
        local_t_s: float,
        canvas: Mapping[str, Any],
        theme_tokens: Mapping[str, Any],
        out_png: str | Path,
        *,
        allow_fallback: bool = True,
        timeout_s: float = 90.0,
    ) -> Path:
        cmd_base = self._require_cmd()
        out = Path(out_png)
        out.parent.mkdir(parents=True, exist_ok=True)
        cli_spec, unsupported = compile_window_to_rk_cli_spec(window, canvas, theme_tokens)

        if not unsupported and cli_spec["layers"]:
            try:
                with tempfile.TemporaryDirectory(prefix="rk-still-") as tmp_dir:
                    spec_path = Path(tmp_dir) / f"{window['window_id']}.rk.json"
                    _atomic_write_json(spec_path, cli_spec)
                    cmd = [*cmd_base, "still", str(spec_path), "--time", f"{max(0.0, local_t_s):.4f}", "-o", str(out), "--quiet"]
                    proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=timeout_s)
                    if proc.returncode == 0 and out.is_file() and out.stat().st_size > 128:
                        return out
                    err_msg = f"rk still 渲染失败 (exit={proc.returncode}): {(proc.stderr or proc.stdout).strip()[-400:]}"
            except subprocess.TimeoutExpired:
                err_msg = f"rk still 渲染超时 ({timeout_s}s)"
        else:
            err_msg = f"rk CLI 不支持图层类型 {unsupported}"

        if allow_fallback:
            return self._get_fallback_adapter().render_still(window, local_t_s, canvas, theme_tokens, out)
        raise RuntimeError(err_msg)

    def render_windows(
        self,
        render_windows: Sequence[Mapping[str, Any]],
        canvas: Mapping[str, Any],
        theme_tokens: Mapping[str, Any],
        out_dir: str | Path,
        *,
        codec: str = "prores_4444",
        cache_dir: str | Path | None = None,
        concurrency: int = 4,
        on_progress: Callable[[int, str, str], None] | None = None,
        allow_fallback: bool = True,
        timeout_s: float = 120.0,
    ) -> list[dict[str, Any]]:
        cmd_base = self._require_cmd()
        compiled = compile_batch_manifest(
            render_windows,
            canvas,
            theme_tokens,
            out_dir,
            codec=codec,
            cache_dir=cache_dir,
        )
        tasks = compiled["tasks"]
        win_by_id = {str(w["window_id"]): w for w in render_windows}
        pix_fmt = "yuva420p" if codec == "vp9_alpha" else "yuva444p10le"

        pending = [t for t in tasks if not t["cache_hit"]]
        results: list[dict[str, Any]] = []

        # 命中缓存的窗口直接秒级复用
        for t in tasks:
            if t["cache_hit"] and t["cache_path"]:
                shutil.copy2(t["cache_path"], t["output_path"])
                t["_backend_used"] = self.name

        if pending:
            cli_specs_dir = Path(out_dir) / "rk_cli_specs"
            cli_specs_dir.mkdir(parents=True, exist_ok=True)
            hf_fallback: Any | None = None

            def _render_fallback_single(task: dict[str, Any], reason: str) -> None:
                nonlocal hf_fallback
                if not allow_fallback:
                    raise RuntimeError(reason)
                if hf_fallback is None:
                    hf_fallback = self._get_fallback_adapter()
                win = win_by_id[task["window_id"]]
                fb_clips = hf_fallback.render_windows(
                    [win],
                    canvas,
                    theme_tokens,
                    out_dir,
                    codec=codec,
                    cache_dir=None,
                    on_progress=on_progress,
                )
                fb = fb_clips[0]
                task["_render_sec"] = float(fb.get("render_seconds", 0.0))
                fb_engine = str(fb.get("render_engine") or "chrome_cdp")
                task["_backend_used"] = "pillow_fallback" if fb_engine == "pillow_fallback" else "hyperframes_fallback"
                task["_fallback_reason"] = reason
                if fb.get("pix_fmt"):
                    task["_pix_fmt"] = str(fb["pix_fmt"])

            for idx, t in enumerate(pending, start=1):
                if on_progress:
                    pct = int(round((idx - 1) / max(1, len(pending)) * 100))
                    on_progress(pct, "rk_overlay", f"rk 渲染透明窗口 {t['window_id']} ({idx}/{len(pending)})")

                win = win_by_id[t["window_id"]]
                cli_spec, unsupported = compile_window_to_rk_cli_spec(win, canvas, theme_tokens)
                out_p = Path(t["output_path"])

                if unsupported or not cli_spec["layers"] or codec == "vp9_alpha":
                    reason = (
                        f"rk CLI 不支持编码器 {codec}"
                        if codec == "vp9_alpha"
                        else f"rk CLI 不支持事件类型 {unsupported}，自动平滑降级"
                    )
                    _render_fallback_single(t, reason)
                    continue

                cli_spec_path = cli_specs_dir / f"{t['window_id']}.rk.cli.json"
                _atomic_write_json(cli_spec_path, cli_spec)
                t0 = time.perf_counter()
                tmp_out_p = out_p.with_name(f".{out_p.name}.rktmp{out_p.suffix}")
                cmd = [
                    *cmd_base,
                    "overlay",
                    str(cli_spec_path),
                    "-o",
                    str(tmp_out_p),
                    "--concurrency",
                    str(max(1, int(concurrency))),
                    "--quiet",
                ]
                try:
                    proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=timeout_s)
                    if proc.returncode != 0 or not _probe_valid_media(tmp_out_p):
                        tmp_out_p.unlink(missing_ok=True)
                        err = f"rk overlay 渲染 {t['window_id']} 失败 (exit={proc.returncode}): {(proc.stderr or proc.stdout).strip()[-300:]}"
                        _render_fallback_single(t, err)
                        continue
                    # 按窗口内各事件峰值抽样校验非全透明空片且具备透明底，绝不误杀多事件窗或放行不透明片
                    try:
                        from .hyperframes_adapter import probe_alpha_non_empty
                    except ImportError:
                        from hyperframes_adapter import probe_alpha_non_empty  # type: ignore[no-redef]
                    alpha_check = probe_alpha_non_empty(tmp_out_p, window=win)
                    if not alpha_check.get("ok", True):
                        tmp_out_p.unlink(missing_ok=True)
                        _render_fallback_single(t, f"rk 输出透明校验失败: {alpha_check.get('reason')}")
                        continue
                    os.replace(tmp_out_p, out_p)
                    t["_render_sec"] = round(time.perf_counter() - t0, 3)
                    t["_backend_used"] = self.name
                    if alpha_check.get("pix_fmt"):
                        t["_pix_fmt"] = str(alpha_check["pix_fmt"])
                except subprocess.TimeoutExpired:
                    tmp_out_p.unlink(missing_ok=True)
                    _render_fallback_single(t, f"rk overlay 渲染 {t['window_id']} 超时 ({timeout_s}s)")
                except Exception as exc:
                    tmp_out_p.unlink(missing_ok=True)
                    _render_fallback_single(t, f"rk overlay 异常: {exc}")

            # 将新渲染结果写回缓存目录
            if cache_dir is not None:
                croot = Path(cache_dir)
                croot.mkdir(parents=True, exist_ok=True)
                for t in pending:
                    if t["cache_path"] and Path(t["output_path"]).is_file():
                        tmp_cache = Path(t["cache_path"]).with_suffix(".tmp")
                        shutil.copy2(t["output_path"], tmp_cache)
                        os.replace(tmp_cache, t["cache_path"])

        for t in tasks:
            results.append(
                {
                    "window_id": t["window_id"],
                    "start_ms": t["start_ms"],
                    "end_ms": t["end_ms"],
                    "path": t["output_path"],
                    "pix_fmt": str(t.get("_pix_fmt") or pix_fmt),
                    "window_sha256": t["window_sha256"],
                    "backend": str(t.get("_backend_used") or self.name),
                    "fallback_reason": t.get("_fallback_reason"),
                    "cached": bool(t["cache_hit"]),
                    "render_seconds": 0.0 if t["cache_hit"] else float(t.get("_render_sec", 0.0)),
                }
            )
        return results


__all__ = [
    "RkAdapter",
    "RkUnavailableError",
    "compile_batch_manifest",
    "compile_event_to_rk_cli_layers",
    "compile_event_to_rk_layer",
    "compile_window_to_rk_cli_spec",
    "compile_window_to_rk_spec",
    "find_rk_binary",
]
