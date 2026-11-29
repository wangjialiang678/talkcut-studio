from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

# 允许以脚本方式直接运行（uv run --project plugins/overlay_bridge python worker.py）
_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

from ffmpeg_fx import compile_ffmpeg_fx_bundle  # noqa: E402
from hyperframes_adapter import (  # noqa: E402
    HyperFramesAdapter,
    HyperFramesUnavailableError,
    export_preview_html,
)
from rk_adapter import RkAdapter, RkUnavailableError, compile_batch_manifest  # noqa: E402
from spec_compiler import OverlaySpecError, compile_overlay_spec  # noqa: E402
from visual_qc import compute_peak_time_ms, run_visual_qc  # noqa: E402


PLUGIN_NAME = "overlay_bridge"
PLUGIN_VERSION = "1.0.0"

EXIT_OK = 0
EXIT_BAD_ARGS = 2
EXIT_MISSING_DEP = 10
EXIT_GATE_BLOCKED = 13
EXIT_RUNTIME_ERROR = 20


class QcGateBlockedError(RuntimeError):
    """Visual QC 检测到阻断性 FAIL 项时拒绝盲渲透明视频，返回退出码 13。"""

    exit_code = EXIT_GATE_BLOCKED
    code = "VISUAL_QC_BLOCKED"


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
            tmp_path.unlink(missing_ok=True)


def _unwrap_request(raw: dict[str, Any], cli_action: str | None) -> tuple[str, dict[str, Any]]:
    if raw.get("schema_version") == "talkcut.plugin_req/v1":
        action = cli_action or str(raw.get("action") or "compile")
        params = raw.get("params")
        if not isinstance(params, dict):
            raise ValueError("plugin_req/v1 的 params 必须为对象 (dict)")
        return action, params
    action = cli_action or str(raw.get("action") or "compile")
    params = raw.get("params") if isinstance(raw.get("params"), dict) else raw
    return action, params


def resolve_backend(
    preferred: str,
    *,
    rk_adapter: RkAdapter | None = None,
    hf_adapter: HyperFramesAdapter | None = None,
) -> tuple[RkAdapter | HyperFramesAdapter, str, list[str]]:
    """双后端路由器（auto | rk | hyperframes）：
    - rk: 强制要求本机 remotion-kit，不可用直接抛 RkUnavailableError（退出码 10）；
    - hyperframes: 强制使用 Apache-2.0 自研 HyperFrames（CLI 或 Chrome CDP）；
    - auto: 优先 rk；本机无 rk 时自动回退 hyperframes 并写入 warning。
    """

    pref = str(preferred or "auto").strip().lower()
    if pref not in {"auto", "rk", "hyperframes"}:
        raise ValueError(f"非法后端选项 {preferred!r}，允许 auto | rk | hyperframes")

    rk = rk_adapter if rk_adapter is not None else RkAdapter()
    hf = hf_adapter if hf_adapter is not None else HyperFramesAdapter()
    warnings: list[str] = []

    if pref == "rk":
        ok, reason = rk.is_available()
        if not ok:
            raise RkUnavailableError(reason)
        return rk, "rk", warnings

    if pref == "hyperframes":
        return hf, "hyperframes", warnings

    # auto: rk 优先 -> 自动回退 hyperframes
    rk_ok, rk_reason = rk.is_available()
    if rk_ok:
        return rk, "rk", warnings

    warnings.append(f"INFO: rk 不可用 ({rk_reason})，已自动回退至 Apache-2.0 HyperFrames 后端")
    return hf, "hyperframes", warnings


def _load_overlay_spec(params: Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(params.get("overlay_spec"), Mapping):
        return dict(params["overlay_spec"])
    spec_path = params.get("overlay_spec_path")
    if isinstance(spec_path, str) and spec_path.strip():
        return json.loads(Path(spec_path).read_text(encoding="utf-8"))
    if params.get("schema_version") and isinstance(params.get("events"), list):
        return dict(params)
    raise ValueError("缺少 overlay_spec 或 overlay_spec_path 参数")


def _handle_action(
    action: str,
    params: dict[str, Any],
    workdir: Path,
    cli_backend: str | None = None,
) -> tuple[dict[str, Any], list[str]]:
    warnings: list[str] = []

    if action == "probe":
        rk = RkAdapter()
        hf = HyperFramesAdapter()
        rk_ok, rk_detail = rk.is_available()
        hf_ok, hf_detail = hf.is_available()
        auto_resolved = "rk" if rk_ok else ("hyperframes" if hf_ok else None)
        return (
            {
                "backends": {
                    "rk": {"available": rk_ok, "detail": rk_detail},
                    "hyperframes": {"available": hf_ok, "detail": hf_detail},
                },
                "auto_resolved": auto_resolved,
            },
            warnings,
        )

    raw_spec = _load_overlay_spec(params)
    preferred_backend = cli_backend or params.get("backend") or raw_spec.get("backend", {}).get("preferred", "auto")

    if action == "compile":
        _emit_progress(15, "compile", "校验并编译 overlay_spec/v1 与稀疏渲染窗")
        resolved_name = str(preferred_backend)
        if resolved_name == "auto":
            rk_ok, _ = RkAdapter().is_available()
            resolved_name = "rk" if rk_ok else "hyperframes"
        compiled = compile_overlay_spec(
            raw_spec,
            merge_gap_ms=params.get("merge_window_gap_ms"),
            pad_ms=params.get("pad_ms"),
            backend_name=resolved_name,
            plugin_version=PLUGIN_VERSION,
        )
        compiled["spec"]["backend"]["resolved"] = resolved_name

        _emit_progress(65, "ffmpeg_fx", "编译 FFmpeg 原生镜头与转场滤镜")
        ffmpeg_bundle = compile_ffmpeg_fx_bundle(
            compiled["ffmpeg_events"],
            compiled["spec"]["canvas"],
            cuts=params.get("cuts") or (),
            chapters=params.get("chapters") or (),
            camera_plan=params.get("camera_plan"),
            face_box=params.get("face_box"),
            workdir=workdir,
        )

        rk_batch_info = None
        if params.get("emit_rk_specs"):
            rk_batch_info = compile_batch_manifest(
                compiled["render_windows"],
                compiled["spec"]["canvas"],
                compiled["spec"]["theme_tokens"],
                workdir / "overlays",
                codec=compiled["spec"]["backend"]["codec"],
            )

        preview_path = None
        if params.get("export_preview_html"):
            preview_target = Path(params.get("preview_html_path") or (workdir / "overlay_preview.html"))
            preview_path = str(export_preview_html(compiled["spec"], preview_target))

        _emit_progress(100, "done", "overlay_spec 编译完成")
        return (
            {
                **compiled,
                "ffmpeg_fx": ffmpeg_bundle,
                "rk_batch": rk_batch_info,
                "preview_html_path": preview_path,
            },
            warnings,
        )

    if action == "ffmpeg_fx":
        _emit_progress(20, "ffmpeg_fx", "生成 FFmpeg 原生跳切/KenBurns/转场表达式")
        compiled = compile_overlay_spec(raw_spec, plugin_version=PLUGIN_VERSION)
        bundle = compile_ffmpeg_fx_bundle(
            compiled["ffmpeg_events"],
            compiled["spec"]["canvas"],
            cuts=params.get("cuts") or (),
            chapters=params.get("chapters") or (),
            camera_plan=params.get("camera_plan"),
            face_box=params.get("face_box"),
            workdir=workdir,
        )
        _emit_progress(100, "done", "FFmpeg 动效表达式生成完成")
        return {"ffmpeg_fx": bundle}, warnings

    if action == "export_preview":
        _emit_progress(25, "preview", "导出 HyperFrames 离线交互自检 HTML 预览页")
        compiled = compile_overlay_spec(raw_spec, backend_name="hyperframes", plugin_version=PLUGIN_VERSION)
        out_html = Path(params.get("output_html") or (workdir / "overlay_preview.html"))
        written = export_preview_html(compiled["spec"], out_html)
        _emit_progress(100, "done", "预览页导出完成")
        return {
            "preview_html_path": str(written),
            "event_count": compiled["stats"]["alpha_event_count"],
        }, warnings

    if action == "qc":
        _emit_progress(20, "visual_qc", "执行渲染前静帧目检与安全区/撞脸/时间冲突机检")
        compiled = compile_overlay_spec(raw_spec, plugin_version=PLUGIN_VERSION)
        qc_res = run_visual_qc(
            compiled["spec"],
            still_paths=params.get("still_paths"),
            bg_frame_paths=params.get("bg_frame_paths"),
            face_boxes=params.get("face_boxes"),
            safe_zone_preset=params.get("safe_zone_preset"),
            contact_sheet_path=params.get("contact_sheet_path"),
            qc_json_path=params.get("qc_json_path") or (workdir / "qc" / "overlay_qc.json"),
        )
        _emit_progress(100, "done", f"Visual QC 完成: status={qc_res['status']}")
        return {"qc": qc_res, "suppress_ranges": compiled["suppress_ranges"]}, warnings

    if action == "render_still":
        backend, resolved_name, route_warns = resolve_backend(str(preferred_backend))
        warnings.extend(route_warns)
        compiled = compile_overlay_spec(raw_spec, backend_name=resolved_name, plugin_version=PLUGIN_VERSION)
        windows = compiled["render_windows"]
        if not windows:
            return {"stills": [], "backend_used": resolved_name}, warnings

        stills_dir = Path(params.get("stills_dir") or (workdir / "qc" / "overlay_frames"))
        stills_dir.mkdir(parents=True, exist_ok=True)
        out_stills: dict[str, str] = {}
        total_evs = sum(len(w["local_events"]) for w in windows)
        done = 0
        for win in windows:
            for lev in win["local_events"]:
                eid = str(lev["event_id"])
                local_peak_ms = compute_peak_time_ms(lev)
                out_png = stills_dir / f"{eid}.png"
                _emit_progress(int(round(done / max(1, total_evs) * 90)), "render_still", f"抽检静帧 {eid}")
                backend.render_still(
                    win,
                    local_peak_ms / 1000.0,
                    compiled["spec"]["canvas"],
                    compiled["spec"]["theme_tokens"],
                    out_png,
                )
                out_stills[eid] = str(out_png)
                done += 1

        qc_res = run_visual_qc(
            compiled["spec"],
            still_paths=out_stills,
            bg_frame_paths=params.get("bg_frame_paths"),
            face_boxes=params.get("face_boxes"),
            safe_zone_preset=params.get("safe_zone_preset"),
            contact_sheet_path=params.get("contact_sheet_path") or (workdir / "qc" / "overlay_contact.jpg"),
            qc_json_path=params.get("qc_json_path") or (workdir / "qc" / "overlay_qc.json"),
        )
        _emit_progress(100, "done", "静帧抽取与 Visual QC 完成")
        return {"backend_used": resolved_name, "stills": out_stills, "qc": qc_res}, warnings

    if action == "render_windows":
        backend, resolved_name, route_warns = resolve_backend(str(preferred_backend))
        warnings.extend(route_warns)
        _emit_progress(10, "compile", f"使用后端 {resolved_name} 编译稀疏渲染窗")
        compiled = compile_overlay_spec(
            raw_spec,
            merge_gap_ms=params.get("merge_window_gap_ms"),
            pad_ms=params.get("pad_ms"),
            backend_name=resolved_name,
            plugin_version=PLUGIN_VERSION,
        )

        # 渲染前前置 Visual QC 机检闸门（可通过 skip_qc=True 显式跳过）
        qc_res = None
        if not bool(params.get("skip_qc", False)):
            qc_res = run_visual_qc(
                compiled["spec"],
                still_paths=params.get("still_paths"),
                face_boxes=params.get("face_boxes"),
                safe_zone_preset=params.get("safe_zone_preset"),
                qc_json_path=workdir / "qc" / "overlay_qc.json",
            )
            if qc_res["status"] == "fail" and not bool(params.get("force", False)):
                raise QcGateBlockedError(
                    f"Visual QC 拦截：{qc_res['summary']['failed']} 个动效事件未通过静帧/边界机检，请查看 qc/overlay_qc.json"
                )

        out_dir = Path(params.get("out_dir") or (workdir / "work" / "overlays"))
        cache_dir = params.get("cache_dir")
        codec = str(compiled["spec"]["backend"].get("codec") or "prores_4444")
        concurrency = int(params.get("concurrency", 4))
        dry_compile_only = bool(params.get("dry_compile_only", False))

        if isinstance(backend, HyperFramesAdapter):
            clips = backend.render_windows(
                compiled["render_windows"],
                compiled["spec"]["canvas"],
                compiled["spec"]["theme_tokens"],
                out_dir,
                codec=codec,
                cache_dir=cache_dir,
                concurrency=concurrency,
                on_progress=_emit_progress,
                dry_compile_only=dry_compile_only,
            )
        else:
            clips = backend.render_windows(
                compiled["render_windows"],
                compiled["spec"]["canvas"],
                compiled["spec"]["theme_tokens"],
                out_dir,
                codec=codec,
                cache_dir=cache_dir,
                concurrency=concurrency,
                on_progress=_emit_progress,
            )

        ffmpeg_bundle = compile_ffmpeg_fx_bundle(
            compiled["ffmpeg_events"],
            compiled["spec"]["canvas"],
            cuts=params.get("cuts") or (),
            chapters=params.get("chapters") or (),
            camera_plan=params.get("camera_plan"),
            face_box=params.get("face_box"),
            workdir=workdir,
        )
        _emit_progress(100, "done", f"稀疏透明窗渲染完成 ({len(clips)} 窗, backend={resolved_name})")
        return (
            {
                "backend_used": resolved_name,
                "clips": clips,
                "render_windows": compiled["render_windows"],
                "suppress_ranges": compiled["suppress_ranges"],
                "composite_filters": compiled["composite_filters"],
                "ffmpeg_fx": ffmpeg_bundle,
                "qc": qc_res,
            },
            warnings,
        )

    raise ValueError(
        f"未知 action: {action!r}（支持: probe, compile, ffmpeg_fx, qc, render_still, render_windows, export_preview）"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TalkCut Track B (overlay_bridge) 双后端动效引擎子进程入口")
    parser.add_argument("--action", default=None, help="执行动作: probe|compile|ffmpeg_fx|qc|render_still|render_windows|export_preview")
    parser.add_argument("--backend", default=None, choices=("auto", "rk", "hyperframes"), help="动效渲染后端覆盖")
    parser.add_argument("--in", dest="in_path", default=None, help="输入任务 JSON 文件路径")
    parser.add_argument("--out", dest="out_path", default=None, help="输出结果 JSON 文件路径")
    parser.add_argument("--workdir", default=None, help="工作目录路径")
    parser.add_argument("--log-level", default="info", help="日志级别")
    args = parser.parse_args(argv)

    t0 = time.monotonic()
    action = args.action or "compile"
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
        data, warnings = _handle_action(action, params, workdir, cli_backend=args.backend)
    except (RkUnavailableError, HyperFramesUnavailableError) as exc:
        ok = False
        exit_code = EXIT_MISSING_DEP
        error = {
            "code": getattr(exc, "code", "BACKEND_UNAVAILABLE"),
            "message": str(exc),
            "retryable": False,
            "hint": "可切换 --backend auto 或 --backend hyperframes（Apache-2.0 永久免费方案）",
        }
    except QcGateBlockedError as exc:
        ok = False
        exit_code = EXIT_GATE_BLOCKED
        error = {
            "code": exc.code,
            "message": str(exc),
            "retryable": False,
        }
    except (OverlaySpecError, ValueError, KeyError, json.JSONDecodeError) as exc:
        ok = False
        exit_code = EXIT_BAD_ARGS
        error = {
            "code": "INVALID_OVERLAY_SPEC" if isinstance(exc, OverlaySpecError) else "BAD_ARGS",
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
        print(f"[overlay_bridge] runtime error: {exc}", file=sys.stderr, flush=True)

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
