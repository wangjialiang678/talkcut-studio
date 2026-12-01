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

from auto_spec import auto_plan_overlay_spec  # noqa: E402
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


def _extract_effective_plan_backend(effective_plan: Mapping[str, Any] | None) -> str:
    if not isinstance(effective_plan, Mapping):
        return ""
    defaults = effective_plan.get("defaults") if isinstance(effective_plan.get("defaults"), Mapping) else {}
    for src in (effective_plan, defaults):
        ov = src.get("overlay") if isinstance(src.get("overlay"), Mapping) else {}
        cand = str(ov.get("backend") or "").strip().lower()
        if cand in {"hyperframes", "rk", "auto"}:
            return cand
    return ""


def spec_requires_museum_craft_html(
    spec: Mapping[str, Any] | None,
    effective_plan: Mapping[str, Any] | None = None,
) -> bool:
    """检测卡片是否包含旗舰精装 HTML/CSS 动效（S4 毛玻璃名牌 / S3 双金框盖章 / 格 1 双色衬线钩子）。

    命中时必须优先走 HyperFrames Chrome CDP 渲染真透明 ProRes 4444，绝不降级成 rk 纯黑体字。
    """

    if _extract_effective_plan_backend(effective_plan) == "hyperframes":
        return True
    if not isinstance(spec, Mapping):
        return False

    backend_blk = spec.get("backend") if isinstance(spec.get("backend"), Mapping) else {}
    if str(backend_blk.get("preferred") or "").strip().lower() == "hyperframes":
        return True

    is_auto_plan = str(spec.get("source") or "").strip().lower() == "auto_plan"
    for ev in spec.get("events") or []:
        if not isinstance(ev, Mapping):
            continue
        if ev.get("renderer_track", "overlay_alpha") != "overlay_alpha":
            continue
        kind = str(ev.get("kind") or "")
        payload = ev.get("payload") if isinstance(ev.get("payload"), Mapping) else {}
        if kind == "frostedTitleCard" or (kind == "chapterCard" and bool(payload.get("frosted_backdrop"))):
            return True
        if kind == "lowerThird" and (
            bool(payload.get("frosted_backdrop"))
            or payload.get("craft_style") == "s4_glass"
            or bool(payload.get("role_badge") or payload.get("badge"))
            or bool(payload.get("title_lines"))
        ):
            return True
        if kind == "slam" and (
            bool(payload.get("double_gold_frame"))
            or payload.get("craft_style") == "s3_gold_stamp"
            or payload.get("emphasis_preset") == "gold-seal-slam"
            or is_auto_plan
        ):
            return True
        if kind == "popIn" and (
            payload.get("role") == "opening_hook"
            or payload.get("craft_style") in {"editorial_hook", "liuqin_hook_burst"}
            or payload.get("emphasis_preset") == "liuqin-hook-burst"
        ):
            return True
    return False


def _resolve_preferred_backend(
    cli_backend: str | None,
    params: Mapping[str, Any],
    *,
    raw_spec: Mapping[str, Any] | None = None,
    effective_plan: Mapping[str, Any] | None = None,
) -> str:
    """按显式优先级提取非 auto 后端声明：CLI > params.backend > spec.backend.preferred > effective_plan.overlay.backend > auto。"""

    candidates = [
        cli_backend,
        params.get("backend"),
        (raw_spec.get("backend") or {}).get("preferred")
        if isinstance(raw_spec, Mapping) and isinstance(raw_spec.get("backend"), Mapping)
        else None,
        _extract_effective_plan_backend(effective_plan),
    ]
    for raw in candidates:
        cand = str(raw or "").strip().lower()
        if cand in {"hyperframes", "rk"}:
            return cand
    return "auto"


def resolve_backend(
    preferred: str,
    *,
    rk_adapter: RkAdapter | None = None,
    hf_adapter: HyperFramesAdapter | None = None,
    spec: Mapping[str, Any] | None = None,
    effective_plan: Mapping[str, Any] | None = None,
) -> tuple[RkAdapter | HyperFramesAdapter, str, list[str]]:
    """双后端路由器（auto | rk | hyperframes）：
    - rk: 强制要求本机 remotion-kit，不可用直接抛 RkUnavailableError（退出码 10）；
    - hyperframes: 强制使用 Apache-2.0 自研 HyperFrames（CLI 或 Chrome CDP）；
    - auto:
      - 若 effective_plan.overlay.backend == "hyperframes" 或检测到 S4 毛玻璃名牌 / S3 双金框盖章 / 格 1 双色衬线钩子：
        优先直走 HyperFramesAdapter（Chrome CDP 100% 还原 HTML/CSS/圆角/双金框/斜角/柔影/衬线字体），
        无 Chrome 时才降级 Pillow/rk；
      - 其余普通卡片保持 rk 优先、不可用自动回退 hyperframes。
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

    if spec_requires_museum_craft_html(spec, effective_plan):
        has_browser = (
            hf.has_browser_renderer()
            if hasattr(hf, "has_browser_renderer")
            else bool(getattr(hf, "_hf_cmd", None) or getattr(hf, "_chrome_bin", None))
        )
        if has_browser:
            return hf, "hyperframes", warnings
        hf_ok, hf_reason = hf.is_available()
        if hf_ok:
            warnings.append(
                f"INFO: 本机未检测到 Chrome，旗舰精装卡片将使用 HyperFrames ({hf_reason}) 降级渲染"
            )
            return hf, "hyperframes", warnings
        rk_ok, rk_reason = rk.is_available()
        if rk_ok:
            warnings.append(
                f"INFO: HyperFrames 不可用 ({hf_reason})，旗舰精装卡片降级回退 rk 后端"
            )
            return rk, "rk", warnings
        return hf, "hyperframes", warnings

    # 普通卡片 auto: rk 优先 -> 自动回退 hyperframes
    rk_ok, rk_reason = rk.is_available()
    if rk_ok:
        return rk, "rk", warnings

    warnings.append(f"INFO: rk 不可用 ({rk_reason})，已自动回退至 Apache-2.0 HyperFrames 后端")
    return hf, "hyperframes", warnings


def _load_json_param(params: Mapping[str, Any], key: str, path_key: str | None = None) -> dict[str, Any] | None:
    val = params.get(key)
    if isinstance(val, Mapping):
        return dict(val)
    if isinstance(val, (str, Path)) and str(val).strip():
        p = Path(val).expanduser()
        if p.is_file():
            loaded = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(loaded, Mapping):
                return dict(loaded)
    if path_key:
        raw_p = params.get(path_key)
        if isinstance(raw_p, (str, Path)) and str(raw_p).strip():
            p = Path(raw_p).expanduser()
            if p.is_file():
                loaded = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(loaded, Mapping):
                    return dict(loaded)
    return None


def _load_overlay_spec(params: Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(params.get("overlay_spec"), Mapping):
        return dict(params["overlay_spec"])
    spec_path = params.get("overlay_spec_path")
    if isinstance(spec_path, str) and spec_path.strip():
        return json.loads(Path(spec_path).read_text(encoding="utf-8"))
    if params.get("schema_version") and isinstance(params.get("events"), list):
        return dict(params)
    raise ValueError("缺少 overlay_spec 或 overlay_spec_path 参数")


def _auto_plan_from_params(params: Mapping[str, Any], cli_backend: str | None = None) -> dict[str, Any]:
    handoff = _load_json_param(params, "handoff", "handoff_path")
    if handoff is None:
        raise ValueError("auto_plan 需要提供 handoff 或 handoff_path 参数")
    effective_plan = _load_json_param(params, "effective_plan", "effective_plan_path")
    copy_sheet = _load_json_param(params, "copy_sheet", "copy_sheet_path")
    brand_profile = _load_json_param(params, "brand_profile", "brand_profile_path")
    broll_plan = _load_json_param(params, "broll_plan", "broll_plan_path")
    multicam_plan = _load_json_param(params, "multicam_plan", "multicam_plan_path")
    shots_raw = params.get("shots")
    shots = list(shots_raw) if isinstance(shots_raw, list) else None
    canvas_override = params.get("canvas") if isinstance(params.get("canvas"), Mapping) else None
    raw_body_start = params.get("body_start_ms")
    body_start_ms = int(raw_body_start) if isinstance(raw_body_start, int) and not isinstance(raw_body_start, bool) else None
    preferred = _resolve_preferred_backend(cli_backend, params, effective_plan=effective_plan)
    codec = str(params.get("codec") or "prores_4444")
    raw_prev = params.get("preview_window")
    preview_window = (
        float(raw_prev)
        if isinstance(raw_prev, (int, float)) and not isinstance(raw_prev, bool)
        else None
    )
    return auto_plan_overlay_spec(
        handoff,
        effective_plan=effective_plan,
        aspect=str(params.get("aspect")) if params.get("aspect") is not None else None,
        copy_sheet=copy_sheet,
        brand_profile=brand_profile,
        broll_plan=broll_plan,
        multicam_plan=multicam_plan,
        shots=shots,
        body_start_ms=body_start_ms,
        backend_preferred=preferred,
        codec=codec,
        canvas_override=canvas_override,
        style_id=str(params.get("style_id")) if params.get("style_id") is not None else None,
        preview_window=preview_window,
        copy_hash=str(params.get("copy_hash")) if params.get("copy_hash") is not None else None,
        plan_fingerprint=str(params.get("plan_fingerprint")) if params.get("plan_fingerprint") is not None else None,
    )


def _handle_action(
    action: str,
    params: dict[str, Any],
    workdir: Path,
    cli_backend: str | None = None,
) -> tuple[dict[str, Any], list[str]]:
    warnings: list[str] = []

    norm_action = str(action or "compile").strip().lower().replace("-", "_")

    if norm_action == "probe":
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

    if norm_action == "auto_plan":
        _emit_progress(15, "auto_plan", "根据 handoff 与模板配置自动编排 Track B 动效与真毛玻璃坐标")
        eff_plan = _load_json_param(params, "effective_plan", "effective_plan_path")
        raw_planned = _auto_plan_from_params(params, cli_backend=cli_backend)
        preferred_backend = _resolve_preferred_backend(
            cli_backend, params, raw_spec=raw_planned, effective_plan=eff_plan
        )
        _, resolved_name, route_warns = resolve_backend(
            preferred_backend, spec=raw_planned, effective_plan=eff_plan
        )
        warnings.extend(route_warns)
        compiled = compile_overlay_spec(
            raw_planned,
            merge_gap_ms=params.get("merge_window_gap_ms"),
            pad_ms=params.get("pad_ms"),
            backend_name=resolved_name,
            plugin_version=PLUGIN_VERSION,
        )
        compiled["spec"]["backend"]["resolved"] = resolved_name
        spec_out_raw = params.get("out_spec_path") or params.get("overlay_spec_out")
        written_spec_path = None
        if isinstance(spec_out_raw, str) and spec_out_raw.strip():
            target_p = Path(spec_out_raw).expanduser()
            _atomic_write_json(target_p, compiled["spec"])
            written_spec_path = str(target_p)
        _emit_progress(
            100,
            "done",
            f"自动编排完成：{compiled['stats']['alpha_event_count']} 个动效事件，{len(compiled['frosted_regions'])} 处毛玻璃区",
        )
        return (
            {
                "overlay_spec": compiled["spec"],
                "frosted_regions": compiled["frosted_regions"],
                "render_windows": compiled["render_windows"],
                "suppress_ranges": compiled["suppress_ranges"],
                "stats": compiled["stats"],
                "spec_path": written_spec_path,
            },
            warnings,
        )

    eff_plan_param = _load_json_param(params, "effective_plan", "effective_plan_path")
    if norm_action == "render" and not (
        isinstance(params.get("overlay_spec"), Mapping)
        or (isinstance(params.get("overlay_spec_path"), str) and str(params.get("overlay_spec_path")).strip())
        or (params.get("schema_version") and isinstance(params.get("events"), list))
    ):
        raw_spec = _auto_plan_from_params(params, cli_backend=cli_backend)
    else:
        raw_spec = _load_overlay_spec(params)
    preferred_backend = _resolve_preferred_backend(
        cli_backend, params, raw_spec=raw_spec, effective_plan=eff_plan_param
    )

    if norm_action == "compile":
        _emit_progress(15, "compile", "校验并编译 overlay_spec/v1 与稀疏渲染窗")
        _, resolved_name, route_warns = resolve_backend(
            preferred_backend, spec=raw_spec, effective_plan=eff_plan_param
        )
        warnings.extend(route_warns)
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

    if norm_action == "ffmpeg_fx":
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

    if norm_action == "export_preview":
        _emit_progress(25, "preview", "导出 HyperFrames 离线交互自检 HTML 预览页")
        compiled = compile_overlay_spec(raw_spec, backend_name="hyperframes", plugin_version=PLUGIN_VERSION)
        out_html = Path(params.get("output_html") or (workdir / "overlay_preview.html"))
        written = export_preview_html(compiled["spec"], out_html)
        _emit_progress(100, "done", "预览页导出完成")
        return {
            "preview_html_path": str(written),
            "event_count": compiled["stats"]["alpha_event_count"],
            "frosted_regions": compiled["frosted_regions"],
        }, warnings

    if norm_action == "qc":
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
        return {
            "qc": qc_res,
            "suppress_ranges": compiled["suppress_ranges"],
            "frosted_regions": compiled["frosted_regions"],
        }, warnings

    if norm_action == "render_still":
        backend, resolved_name, route_warns = resolve_backend(
            str(preferred_backend), spec=raw_spec, effective_plan=eff_plan_param
        )
        warnings.extend(route_warns)
        compiled = compile_overlay_spec(raw_spec, backend_name=resolved_name, plugin_version=PLUGIN_VERSION)
        windows = compiled["render_windows"]
        if not windows:
            return {"stills": [], "backend_used": resolved_name, "frosted_regions": compiled["frosted_regions"]}, warnings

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
        return {
            "backend_used": resolved_name,
            "stills": out_stills,
            "qc": qc_res,
            "frosted_regions": compiled["frosted_regions"],
        }, warnings

    if norm_action in ("render_windows", "render"):
        backend, resolved_name, route_warns = resolve_backend(
            str(preferred_backend), spec=raw_spec, effective_plan=eff_plan_param
        )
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
        allow_fallback = bool(params.get("allow_fallback", True))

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
                allow_fallback=allow_fallback,
            )

        clip_by_wid = {str(c["window_id"]): c for c in clips}
        enriched_windows: list[dict[str, Any]] = []
        for win in compiled["render_windows"]:
            c = clip_by_wid.get(str(win["window_id"]))
            if c is not None:
                if c.get("fallback_reason"):
                    warnings.append(f"INFO: {win['window_id']} 降级渲染 ({c.get('backend')}): {c['fallback_reason']}")
                enriched_windows.append(
                    {
                        **win,
                        "path": c["path"],
                        "pix_fmt": c.get("pix_fmt"),
                        "codec": c.get("codec", codec),
                        "backend_used": c.get("backend", resolved_name),
                        "cached": bool(c.get("cached", False)),
                    }
                )
            else:
                enriched_windows.append(dict(win))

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
                "render_windows": enriched_windows,
                "frosted_regions": compiled["frosted_regions"],
                "overlay_spec": compiled["spec"],
                "suppress_ranges": compiled["suppress_ranges"],
                "composite_filters": compiled["composite_filters"],
                "ffmpeg_fx": ffmpeg_bundle,
                "qc": qc_res,
            },
            warnings,
        )

    raise ValueError(
        f"未知 action: {action!r}（支持: probe, auto_plan, compile, ffmpeg_fx, qc, render_still, render_windows, render, export_preview）"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TalkCut Track B (overlay_bridge) 双后端动效引擎子进程入口")
    parser.add_argument("--action", default=None, help="执行动作: probe|auto_plan|auto-plan|compile|ffmpeg_fx|qc|render_still|render_windows|render|export_preview")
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
