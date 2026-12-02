from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import sys
from typing import Any


# 确保同目录模块可直接导入（被 plugin_runner.py 以脚本方式启动时）
_PLUGIN_DIR = Path(__file__).resolve().parent
if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))

from proof_capture import capture_batch, capture_term_card, capture_url_scroll, capture_url_shot  # noqa: E402
from stock_providers import StockSearchCoordinator, StockStateStore  # noqa: E402
from vlm_tagger import DualModeVlmClient, review_and_filter_candidates  # noqa: E402


def _emit_progress(pct: int, stage: str, msg: str) -> None:
    print(
        json.dumps({"event": "progress", "pct": int(pct), "stage": stage, "msg": msg}, ensure_ascii=False),
        flush=True,
    )


def _write_out(out_path: str | None, payload: dict[str, Any]) -> None:
    if not out_path:
        return
    target = Path(out_path).expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, target)


def _handle_stock_search(req: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    _emit_progress(10, "stock_init", "初始化多源免版权检索引擎")
    lib_dir = Path(str(req.get("library_dir") or (Path.home() / ".talkcut" / "broll-library"))).expanduser()
    state_store = StockStateStore(lib_dir / "library.db")
    coordinator = StockSearchCoordinator(
        thumb_cache_dir=lib_dir / "cache" / "stock_thumbs",
        state_store=state_store,
    )
    providers = coordinator.configured_providers()
    if not providers:
        _emit_progress(100, "done", "未配置任何在线 Stock API Key，返回空列表供离线降级")
        return 0, {"ok": True, "providers": [], "candidates": [], "warnings": ["未配置在线图库 API Key，已跳过在线检索"]}

    queries = list(req.get("queries") or [])
    orientation = str(req.get("orientation") or "portrait")
    min_dur_s = float(req.get("min_duration_ms") or 2000) / 1000.0
    limit = int(req.get("limit") or 6)
    _emit_progress(45, "stock_query", f"并发检索 {providers}")
    candidates = coordinator.search_multi(
        queries,
        orientation=orientation,
        min_duration_s=min_dur_s,
        limit=limit,
        cinematic=bool(req.get("cinematic", False)),
        include_images=bool(req.get("include_images", False)),
    )
    _emit_progress(100, "done", f"在线检索完成，返回 {len(candidates)} 条候选")
    return 0, {"ok": True, "providers": providers, "candidates": candidates}


def _handle_vlm_tag(req: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    image_path = str(req.get("image_path") or "").strip()
    segment_images = req.get("segment_image_paths")
    if segment_images is not None and (
        image_path or not isinstance(segment_images, list) or not segment_images
        or not all(isinstance(path, str) and path.strip() for path in segment_images)
    ):
        return 2, {"ok": False, "error": {
            "code": "BAD_ARGS", "message": "segment_image_paths 必须是非空路径列表，且独立于 image_path",
        }}
    if not image_path and segment_images is None:
        return 2, {"ok": False, "error": {"code": "BAD_ARGS", "message": "缺少 image_path"}}
    mode = str(req.get("mode") or "cloud")
    model = req.get("model")
    orientation = str(req.get("orientation") or "portrait")
    _emit_progress(25, "vlm_tag", f"启动 VLM ({mode}) 打标")
    if segment_images is not None:
        try:
            client = DualModeVlmClient(mode=mode, model=model)
            segments = [client.tag_segment_strip(path) for path in segment_images]
        except (RuntimeError, ValueError, OSError) as exc:
            code = 11 if "DASHSCOPE_API_KEY" in str(exc) else 20
            return code, {"ok": False, "error": {"code": "VLM_ERROR", "message": "VLM 分段打标失败"}}
        _emit_progress(100, "done", f"VLM 分段打标完成，共 {len(segments)} 段")
        return 0, {"ok": True, "mode": mode, "segments": segments}

    client = DualModeVlmClient(mode=mode, model=model)
    try:
        tags = client.tag_strip_image(image_path, orientation=orientation)
    except RuntimeError as exc:
        code = 11 if "DASHSCOPE_API_KEY" in str(exc) else 20
        return code, {"ok": False, "error": {"code": "VLM_ERROR", "message": str(exc)}}
    _emit_progress(100, "done", "VLM 打标完成")
    return 0, {"ok": True, "mode": mode, "tags": tags}


def _handle_vlm_score(req: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    candidates = list(req.get("candidates") or [])
    ctx = req.get("context") if isinstance(req.get("context"), dict) else {}
    mode = str(req.get("mode") or "cloud")
    _emit_progress(25, "vlm_score", f"并发复审 {len(candidates)} 条候选缩略图")
    client = DualModeVlmClient(mode=mode, model=req.get("model"))
    kept, rejected = review_and_filter_candidates(
        candidates,
        spoken_text=str(ctx.get("spoken_text") or ""),
        trigger_word=str(ctx.get("trigger_word") or ""),
        allow_frontal_face=bool(ctx.get("allow_frontal_face", False)),
        color_tone=str(ctx.get("color_tone") or "neutral"),
        vlm_client=client,
    )
    _emit_progress(100, "done", f"复审完成：保留 {len(kept)} 条，淘汰 {len(rejected)} 条")
    return 0, {"ok": True, "candidates": kept, "rejected": rejected}


def _handle_proof_capture(req: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    mode = str(req.get("mode") or "url-shot")
    out_path = str(req.get("out_path") or "").strip()
    if not out_path:
        return 2, {"ok": False, "error": {"code": "BAD_ARGS", "message": "缺少 out_path"}}

    _emit_progress(20, "proof_capture", f"开始 Playwright {mode} 取证")
    if mode == "url-scroll":
        res = capture_url_scroll(
            str(req.get("url") or ""),
            out_path,
            width=int(req.get("width") or 1080),
            height=int(req.get("height") or 960),
            duration_s=float(req.get("duration_s") or 4.0),
            brand_profile=req.get("brand_profile"),
            color_scheme=str(req.get("color_scheme") or "auto"),
        )
    elif mode == "term-card":
        res = capture_term_card(
            str(req.get("source_file") or ""),
            out_path,
            title=req.get("title"),
            highlight_error=req.get("highlight_error"),
            highlight_warn=req.get("highlight_warn"),
            highlight_focus=req.get("highlight_focus"),
            brand_profile=req.get("brand_profile"),
        )
    else:
        res = capture_url_shot(
            str(req.get("url") or ""),
            out_path,
            width=int(req.get("width") or 1080),
            height=int(req.get("height") or 960),
            selector=req.get("selector"),
            highlight_text=req.get("highlight_text"),
            highlight_selectors=req.get("highlight_selectors") or (),
            bake_highlight=bool(req.get("bake_highlight", False)),
            frame_browser=bool(req.get("frame_browser", False)),
            brand_profile=req.get("brand_profile"),
            color_scheme=str(req.get("color_scheme") or "auto"),
        )

    _emit_progress(100, "done", f"取证状态: {res.status}")
    payload = res.to_dict()
    if not res.ok:
        payload["error"] = {
            "code": res.status.upper(),
            "message": res.blocked_reason or res.error or f"proof capture failed ({res.status})",
        }
    return int(res.exit_code), payload


def _handle_proof_batch(req: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    jobs = list(req.get("jobs") or [])
    _emit_progress(20, "proof_batch", f"批量取证 {len(jobs)} 项")
    res = capture_batch(jobs, brand_profile=req.get("brand_profile"))
    _emit_progress(100, "done", f"批量取证完成，失败 {len(res['failed'])} 项")
    return (0 if res["ok"] else 20), res


def _handle_doctor(_req: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    _emit_progress(50, "doctor", "检查运行环境与密钥可用性")
    playwright_ready = False
    try:
        import playwright  # type: ignore[import-not-found]  # noqa: F401

        playwright_ready = True
    except ImportError:
        playwright_ready = False

    payload = {
        "ok": True,
        "ffmpeg": bool(shutil.which("ffmpeg")),
        "ffprobe": bool(shutil.which("ffprobe")),
        "playwright_installed": playwright_ready,
        "keys_configured": {
            key: bool(os.environ.get(key))
            for key in ("DASHSCOPE_API_KEY", "PEXELS_API_KEY", "PIXABAY_API_KEY", "COVERR_API_KEY", "UNSPLASH_ACCESS_KEY")
        },
    }
    _emit_progress(100, "done", "诊断完成")
    return 0, payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TalkCut B-roll Engine Layer 2 Worker")
    parser.add_argument(
        "--action",
        required=True,
        choices=["stock-search", "vlm-tag", "vlm-score", "proof-capture", "proof-batch", "doctor"],
    )
    parser.add_argument("--in", dest="in_path", default=None)
    parser.add_argument("--out", dest="out_path", default=None)
    args = parser.parse_args(argv)

    req: dict[str, Any] = {}
    if args.in_path:
        req = json.loads(Path(args.in_path).expanduser().read_text(encoding="utf-8"))

    dispatch = {
        "stock-search": _handle_stock_search,
        "vlm-tag": _handle_vlm_tag,
        "vlm-score": _handle_vlm_score,
        "proof-capture": _handle_proof_capture,
        "proof-batch": _handle_proof_batch,
        "doctor": _handle_doctor,
    }
    exit_code, payload = dispatch[args.action](req)
    _write_out(args.out_path, payload)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
