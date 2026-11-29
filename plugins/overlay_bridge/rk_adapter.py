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
            "in": "slideLeft" if str(payload.get("side", "left")) == "left" else "slideRight",
        }

    if kind == "chapterCard":
        return {
            **common,
            "type": "chapter",
            "index": int(payload.get("index", 1)),
            "numberLabel": str(payload.get("number_label") or f"{int(payload.get('index', 1)):02d}"),
            "title": str(payload.get("title", "")),
            "subtitle": payload.get("subtitle"),
            "mode": str(payload.get("mode", "overlay")),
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
        cache_hit = bool(cached_path is not None and _probe_valid_media(cached_path))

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

    def render_still(
        self,
        window: Mapping[str, Any],
        local_t_s: float,
        canvas: Mapping[str, Any],
        theme_tokens: Mapping[str, Any],
        out_png: str | Path,
    ) -> Path:
        cmd_base = self._require_cmd()
        out = Path(out_png)
        out.parent.mkdir(parents=True, exist_ok=True)
        rk_spec = compile_window_to_rk_spec(window, canvas, theme_tokens)

        with tempfile.TemporaryDirectory(prefix="rk-still-") as tmp_dir:
            spec_path = Path(tmp_dir) / f"{window['window_id']}.rk.json"
            _atomic_write_json(spec_path, rk_spec)
            cmd = [*cmd_base, "still", str(spec_path), "--time", f"{max(0.0, local_t_s):.4f}", "-o", str(out)]
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
            if proc.returncode != 0 or not out.is_file():
                raise RuntimeError(
                    f"rk still 渲染失败 (exit={proc.returncode}): {(proc.stderr or proc.stdout).strip()[-400:]}"
                )
        return out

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
        pix_fmt = "yuva420p" if codec == "vp9_alpha" else "yuva444p10le"

        pending = [t for t in tasks if not t["cache_hit"]]
        results: list[dict[str, Any]] = []

        # 命中缓存的窗口直接秒级复用
        for t in tasks:
            if t["cache_hit"] and t["cache_path"]:
                shutil.copy2(t["cache_path"], t["output_path"])

        if pending:
            if self.supports_batch_subcommand():
                t0 = time.perf_counter()
                cmd = [*cmd_base, "overlay-batch", compiled["manifest_path"], "--concurrency", str(max(1, int(concurrency)))]
                proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
                if proc.returncode != 0:
                    raise RuntimeError(
                        f"rk overlay-batch 执行失败 (exit={proc.returncode}): {(proc.stderr or proc.stdout).strip()[-400:]}"
                    )
                batch_sec = round(time.perf_counter() - t0, 3)
                for t in pending:
                    t["_render_sec"] = round(batch_sec / max(1, len(pending)), 3)
            else:
                for idx, t in enumerate(pending, start=1):
                    if on_progress:
                        pct = int(round((idx - 1) / max(1, len(pending)) * 100))
                        on_progress(pct, "rk_overlay", f"rk 渲染透明窗口 {t['window_id']} ({idx}/{len(pending)})")
                    t0 = time.perf_counter()
                    cmd = [*cmd_base, "overlay", t["spec_path"], "-o", t["output_path"], "--concurrency", str(max(1, int(concurrency)))]
                    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
                    if proc.returncode != 0 or not Path(t["output_path"]).is_file():
                        raise RuntimeError(
                            f"rk overlay 渲染 {t['window_id']} 失败 (exit={proc.returncode}): {(proc.stderr or proc.stdout).strip()[-400:]}"
                        )
                    t["_render_sec"] = round(time.perf_counter() - t0, 3)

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
                    "pix_fmt": pix_fmt,
                    "window_sha256": t["window_sha256"],
                    "backend": self.name,
                    "cached": bool(t["cache_hit"]),
                    "render_seconds": 0.0 if t["cache_hit"] else float(t.get("_render_sec", 0.0)),
                }
            )
        return results


__all__ = [
    "RkAdapter",
    "RkUnavailableError",
    "compile_batch_manifest",
    "compile_event_to_rk_layer",
    "compile_window_to_rk_spec",
    "find_rk_binary",
]
