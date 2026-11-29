from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

# 允许以脚本方式直接运行（uv run --project plugins/visual_ass python worker.py）
_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

from ass_builder import (  # noqa: E402
    ChapterLabelOverflowError,
    build_ass,
    parse_srt_segments,
    prepare_fontsdir_symlink,
)
from palette import resolve_palette  # noqa: E402
from plate import TitleOverflowError, find_system_font, render_plate  # noqa: E402


PLUGIN_NAME = "visual_ass"
PLUGIN_VERSION = "1.0.0"

EXIT_OK = 0
EXIT_BAD_ARGS = 2
EXIT_MISSING_DEP = 10
EXIT_RUNTIME_ERROR = 20


def _emit_progress(pct: int, stage: str, msg: str) -> None:
    event = {
        "event": "progress",
        "pct": max(0, min(100, int(pct))),
        "stage": stage,
        "msg": msg,
    }
    print(json.dumps(event, ensure_ascii=False), flush=True)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _check_pillow() -> tuple[bool, str | None]:
    try:
        import PIL  # noqa: F401

        return True, getattr(PIL, "__version__", "unknown")
    except ImportError:
        return False, None


def _unwrap_request(raw: dict[str, Any], cli_action: str | None) -> tuple[str, dict[str, Any]]:
    if raw.get("schema_version") == "talkcut.plugin_req/v1":
        action = cli_action or str(raw.get("action") or "render_track_a")
        params = raw.get("params")
        if not isinstance(params, dict):
            raise ValueError("plugin_req/v1 的 params 必须为对象 (dict)")
        return action, params
    action = cli_action or str(raw.get("action") or "render_track_a")
    params = raw.get("params") if isinstance(raw.get("params"), dict) else raw
    return action, params


def _extract_segments(params: dict[str, Any]) -> list[dict[str, Any]]:
    if isinstance(params.get("segments"), list):
        return list(params["segments"])
    handoff = params.get("handoff")
    if isinstance(handoff, dict) and isinstance(handoff.get("segments"), list):
        return list(handoff["segments"])
    srt_path = params.get("srt_path")
    if isinstance(srt_path, str) and srt_path.strip():
        return parse_srt_segments(Path(srt_path).read_text(encoding="utf-8"))
    srt_text = params.get("srt_text")
    if isinstance(srt_text, str) and srt_text.strip():
        return parse_srt_segments(srt_text)
    return []


def _extract_chapters(params: dict[str, Any]) -> list[dict[str, Any]]:
    if isinstance(params.get("chapters"), list):
        return list(params["chapters"])
    handoff = params.get("handoff")
    if isinstance(handoff, dict) and isinstance(handoff.get("chapters"), list):
        return list(handoff["chapters"])
    return []


def _handle_action(action: str, params: dict[str, Any], workdir: Path) -> tuple[dict[str, Any], list[str]]:
    warnings: list[str] = []

    if action == "probe":
        pil_ok, pil_ver = _check_pillow()
        font_path = find_system_font(params.get("font_path"))
        return (
            {
                "pillow_available": pil_ok,
                "pillow_version": pil_ver,
                "ffmpeg_available": shutil.which("ffmpeg") is not None,
                "ffprobe_available": shutil.which("ffprobe") is not None,
                "system_font": str(font_path) if font_path else None,
            },
            warnings,
        )

    if action == "palette":
        _emit_progress(20, "palette", "正在解析配色与自动取色")
        res = resolve_palette(
            brand_profile=params.get("brand_profile"),
            cli_accent=params.get("accent"),
            brand_override=params.get("brand_override"),
            image=params.get("image_path"),
            video_path=params.get("video_path"),
            theme_fallback=str(params.get("theme_fallback") or "dark_gold"),
            min_contrast=float(params.get("min_contrast", 4.5)),
        )
        _emit_progress(100, "palette", "配色解析完成")
        return {"palette": res}, warnings

    if action == "plate":
        pil_ok, _ = _check_pillow()
        if not pil_ok:
            raise ImportError("Pillow 未安装，无法生成 Track A 底图 PNG")
        _emit_progress(15, "plate", "开始生成 Pillow 静态底图")
        out_png = Path(params.get("output_png") or (workdir / "overlay.png"))
        pal = params.get("palette") or resolve_palette(
            brand_profile=params.get("brand_profile"),
            cli_accent=params.get("accent"),
            brand_override=params.get("brand_override"),
            image=params.get("image_path"),
            video_path=params.get("video_path"),
        )
        plate_res = render_plate(
            out_png,
            layout_mode=str(params.get("layout_mode") or "wide_in_vertical"),
            safe_zone_preset=params.get("safe_zone_preset"),
            palette=pal,
            brand_profile=params.get("brand_profile"),
            title=params.get("title"),
            subtitle=params.get("subtitle"),
            descriptor=params.get("descriptor"),
            footer=params.get("footer"),
            chapter_count=int(params.get("chapter_count", len(_extract_chapters(params)))),
            font_path=params.get("font_path"),
            force_show_titles=bool(params.get("force_show_titles", False)),
        )
        _emit_progress(100, "plate", "底图生成完成")
        return {"palette": pal, "plate": plate_res}, warnings

    if action == "ass":
        _emit_progress(15, "ass", "开始构建动态 ASS 字幕与章节条")
        out_ass = Path(params.get("output_ass") or (workdir / "captions.ass"))
        pal = params.get("palette") or resolve_palette(
            brand_profile=params.get("brand_profile"),
            cli_accent=params.get("accent"),
            brand_override=params.get("brand_override"),
        )
        segments = _extract_segments(params)
        chapters = _extract_chapters(params)
        handoff = params.get("handoff") if isinstance(params.get("handoff"), dict) else {}
        duration_ms = params.get("duration_ms") or handoff.get("edited", {}).get("duration_ms")
        ass_res = build_ass(
            out_ass,
            segments=segments,
            chapters=chapters,
            duration_ms=duration_ms,
            tail_hold_ms=int(params.get("tail_hold_ms", 0)),
            layout_mode=str(params.get("layout_mode") or "wide_in_vertical"),
            safe_zone_preset=params.get("safe_zone_preset"),
            palette=pal,
            brand_profile=params.get("brand_profile"),
            highlights=params.get("highlights") or (),
            highlight_terms=params.get("highlight_terms") or (),
            suppress_ranges=params.get("suppress_ranges") or (),
            font_path=params.get("font_path"),
            font_family=params.get("font_family"),
        )
        warnings.extend(ass_res.get("warnings", []))
        fonts_meta = prepare_fontsdir_symlink(params.get("font_path"), out_ass.parent)
        _emit_progress(100, "ass", "ASS 构建完成")
        return {"palette": pal, "ass": ass_res, "fonts": fonts_meta}, warnings

    if action == "render_track_a":
        pil_ok, _ = _check_pillow()
        if not pil_ok:
            raise ImportError("Pillow 未安装，无法执行 Track A 渲染")

        _emit_progress(10, "palette", "正在解析品牌与画面配色")
        pal = params.get("palette") or resolve_palette(
            brand_profile=params.get("brand_profile"),
            cli_accent=params.get("accent"),
            brand_override=params.get("brand_override"),
            image=params.get("image_path"),
            video_path=params.get("video_path"),
            theme_fallback=str(params.get("theme_fallback") or "dark_gold"),
        )

        segments = _extract_segments(params)
        chapters = _extract_chapters(params)
        handoff = params.get("handoff") if isinstance(params.get("handoff"), dict) else {}
        theme = handoff.get("theme") if isinstance(handoff.get("theme"), dict) else {}
        duration_ms = params.get("duration_ms") or handoff.get("edited", {}).get("duration_ms")

        layout_mode = str(params.get("layout_mode") or "wide_in_vertical")
        safe_zone_preset = params.get("safe_zone_preset")

        _emit_progress(40, "plate", "正在生成 Pillow 静态底图 overlay.png")
        out_png = Path(params.get("output_png") or (workdir / "overlay.png"))
        plate_res = render_plate(
            out_png,
            layout_mode=layout_mode,
            safe_zone_preset=safe_zone_preset,
            palette=pal,
            brand_profile=params.get("brand_profile"),
            title=params.get("title") if params.get("title") is not None else theme.get("title"),
            subtitle=params.get("subtitle") if params.get("subtitle") is not None else theme.get("subtitle"),
            descriptor=params.get("descriptor"),
            footer=params.get("footer"),
            chapter_count=len(chapters),
            font_path=params.get("font_path"),
            force_show_titles=bool(params.get("force_show_titles", False)),
        )

        _emit_progress(75, "ass", "正在生成动态 ASS 章节进度条与双行字幕")
        out_ass = Path(params.get("output_ass") or (workdir / "captions.ass"))
        ass_res = build_ass(
            out_ass,
            segments=segments,
            chapters=chapters,
            duration_ms=duration_ms,
            tail_hold_ms=int(params.get("tail_hold_ms", 0)),
            layout_mode=layout_mode,
            safe_zone_preset=safe_zone_preset,
            palette=pal,
            brand_profile=params.get("brand_profile"),
            highlights=params.get("highlights") or (),
            highlight_terms=params.get("highlight_terms") or (),
            suppress_ranges=params.get("suppress_ranges") or (),
            font_path=params.get("font_path"),
            font_family=params.get("font_family"),
        )
        warnings.extend(ass_res.get("warnings", []))
        fonts_meta = prepare_fontsdir_symlink(params.get("font_path"), out_ass.parent)

        _emit_progress(100, "done", "Track A 视觉轻包装产出完成")
        return (
            {
                "palette": pal,
                "plate": plate_res,
                "ass": ass_res,
                "fonts": fonts_meta,
            },
            warnings,
        )

    raise ValueError(f"未知 action: {action!r}（支持: probe, palette, plate, ass, render_track_a）")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TalkCut Track A (visual_ass) 插件子进程入口")
    parser.add_argument("--action", default=None, help="执行动作: probe|palette|plate|ass|render_track_a")
    parser.add_argument("--in", dest="in_path", default=None, help="输入任务 JSON 文件路径")
    parser.add_argument("--out", dest="out_path", default=None, help="输出结果 JSON 文件路径")
    parser.add_argument("--workdir", default=None, help="工作目录路径")
    parser.add_argument("--log-level", default="info", help="日志级别")
    args = parser.parse_args(argv)

    t0 = time.monotonic()
    action = args.action or "render_track_a"
    workdir = Path(args.workdir).expanduser().resolve() if args.workdir else Path.cwd()

    exit_code = EXIT_OK
    ok = True
    data: dict[str, Any] | None = None
    warnings: list[str] = []
    error: dict[str, Any] | None = None

    try:
        raw_req: dict[str, Any] = {}
        if args.in_path:
            raw_req = json.loads(Path(args.in_path).read_text(encoding="utf-8"))
            if not isinstance(raw_req, dict):
                raise ValueError("--in JSON 根节点必须为对象 (dict)")
            if not args.workdir and isinstance(raw_req.get("workdir"), str):
                workdir = Path(raw_req["workdir"]).expanduser().resolve()

        action, params = _unwrap_request(raw_req, args.action)
        data, warnings = _handle_action(action, params, workdir)
    except ImportError as exc:
        ok = False
        exit_code = EXIT_MISSING_DEP
        error = {
            "code": "MISSING_DEPENDENCY",
            "message": str(exc),
            "retryable": False,
            "hint": "请通过 uv run --project plugins/visual_ass 运行以自动加载 Pillow 隔离环境",
        }
    except (TitleOverflowError, ChapterLabelOverflowError) as exc:
        ok = False
        exit_code = EXIT_BAD_ARGS
        error = {
            "code": getattr(exc, "code", "LAYOUT_OVERFLOW"),
            "message": str(exc),
            "retryable": False,
        }
    except (ValueError, KeyError, json.JSONDecodeError) as exc:
        ok = False
        exit_code = EXIT_BAD_ARGS
        error = {
            "code": "BAD_ARGS",
            "message": str(exc),
            "retryable": False,
        }
    except Exception as exc:
        ok = False
        exit_code = EXIT_RUNTIME_ERROR
        error = {
            "code": "RUNTIME_ERROR",
            "message": str(exc),
            "retryable": False,
        }
        print(f"[visual_ass] runtime error: {exc}", file=sys.stderr, flush=True)

    duration_ms = int((time.monotonic() - t0) * 1000)
    envelope: dict[str, Any] = {
        "schema_version": "talkcut.plugin_res/v1",
        "ok": ok,
        "plugin": PLUGIN_NAME,
        "plugin_version": PLUGIN_VERSION,
        "action": action,
        "exit_code": exit_code,
        "duration_ms": duration_ms,
        "data": data,
        "warnings": warnings,
        "metrics": {},
        "error": error,
    }

    if args.out_path:
        _atomic_write_json(Path(args.out_path), envelope)
    else:
        print(json.dumps(envelope, ensure_ascii=False), flush=True)

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
