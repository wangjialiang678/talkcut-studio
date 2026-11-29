"""`plugins/nle_export/` 隔离插件入口：统一导出 `.otio` / `.fcpxml` / `.edl` / 剪映 6.0+ 草稿包与审计报告。"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from typing import Any

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

from canonical_timeline import build_canonical_timeline, localize_timeline_media  # noqa: E402
from jianying_exporter import export_jianying_draft  # noqa: E402
from otio_exporter import export_edl, export_fcpxml, export_otio  # noqa: E402


EXIT_OK = 0
EXIT_BAD_ARGS = 2
EXIT_RUNTIME_ERROR = 20

ALL_FORMATS = ("otio", "fcpxml", "edl", "jianying")


def _emit_progress(pct: int, stage: str, msg: str) -> None:
    print(json.dumps({"event": "progress", "pct": pct, "stage": stage, "msg": msg}, ensure_ascii=False), flush=True)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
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
            handle.write(text)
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


def _sha256_path(path: Path) -> str:
    h = hashlib.sha256()
    if path.is_file():
        with open(path, "rb") as f:
            while chunk := f.read(1024 * 1024):
                h.update(chunk)
        return h.hexdigest()
    if path.is_dir():
        for child in sorted(path.rglob("*")):
            if child.is_file():
                h.update(child.relative_to(path).as_posix().encode("utf-8"))
                h.update(child.read_bytes())
        return h.hexdigest()
    return ""


def _expand_formats(raw_formats: list[str] | str) -> list[str]:
    if isinstance(raw_formats, str):
        items = [raw_formats]
    else:
        items = list(raw_formats)
    out: list[str] = []
    for item in items:
        key = item.strip().lower()
        if key == "all":
            for fmt in ALL_FORMATS:
                if fmt not in out:
                    out.append(fmt)
        elif key in {"otio", "fcpxml", "edl", "jianying", "jianying_draft"}:
            norm = "jianying" if key == "jianying_draft" else key
            if norm not in out:
                out.append(norm)
        else:
            raise ValueError(f"不支持的 NLE 导出格式: {item!r}（支持 otio|fcpxml|edl|jianying|all）")
    return out or ["fcpxml", "otio", "jianying"]


def run_nle_export(params: dict[str, Any]) -> dict[str, Any]:
    """执行完整多格式 NLE 工程导出并写出 `nle_export_report.json`。"""

    handoff = params.get("handoff")
    if not isinstance(handoff, dict):
        raise ValueError("缺少必填参数 handoff 对象")

    out_dir = Path(str(params.get("out_dir") or ".")).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    formats = _expand_formats(params.get("formats") or ["fcpxml", "otio", "jianying"])

    _emit_progress(15, "canonical", "构建统一 7 轨 CanonicalTimeline（保留原片 Source Handles）")
    timeline = build_canonical_timeline(
        handoff,
        camera_plan=params.get("camera_plan"),
        broll_plan=params.get("broll_plan"),
        overlay_spec=params.get("overlay_spec"),
        sfx_plan=params.get("sfx_plan"),
        bgm_path=params.get("bgm_path"),
        project_dir=params.get("project_dir"),
        backdrop_path=params.get("backdrop_path"),
    )

    copied_media: list[str] = []
    if bool(params.get("copy_media", False)):
        _emit_progress(30, "copy_media", "正在打包媒体素材至 media/ 目录")
        copied_media = localize_timeline_media(timeline, out_dir)

    exports: list[dict[str, Any]] = []
    degradations: dict[str, list[str]] = {}
    step_pct = max(1, 60 // max(1, len(formats)))
    cur_pct = 35

    for fmt in formats:
        if fmt == "otio":
            info = export_otio(timeline, out_dir / "project.otio")
            rel = "project.otio"
        elif fmt == "fcpxml":
            info = export_fcpxml(timeline, out_dir / "project.fcpxml")
            rel = "project.fcpxml"
        elif fmt == "edl":
            info = export_edl(timeline, out_dir / "project.edl")
            rel = "project.edl"
        else:
            jy_base = params.get("jianying_drafts_dir")
            if jy_base:
                ts = datetime.now(timezone.utc).astimezone().strftime("%Y%m%d_%H%M%S")
                jy_dir = Path(str(jy_base)).expanduser().resolve() / f"{timeline.name}_{ts}"
                rel = str(jy_dir)
            else:
                jy_dir = out_dir / "jianying_draft"
                rel = "jianying_draft"
            info = export_jianying_draft(timeline, jy_dir, draft_name=timeline.name)

        exported_path = Path(info["path"])
        exports.append(
            {
                "format": info["format"],
                "path": str(exported_path),
                "rel_path": rel,
                "sha256": _sha256_path(exported_path),
                "track_counts": timeline.track_counts(),
                "marker_count": len(timeline.markers),
            }
        )
        if info.get("degradations"):
            degradations[info["format"]] = list(info["degradations"])
        cur_pct = min(95, cur_pct + step_pct)
        _emit_progress(cur_pct, f"export_{fmt}", f"已完成 {fmt} 导出")

    report = {
        "schema_version": "talkcut.nle_export_report/v1",
        "generated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "timeline": timeline.to_summary_dict(),
        "copy_media": bool(params.get("copy_media", False)),
        "copied_media_files": copied_media,
        "exports": exports,
        "degradations": degradations,
        "import_guides": {
            "fcpxml": "Final Cut Pro: 文件 → 导入 → XML...；DaVinci Resolve: 文件 → 导入 → 时间线...",
            "otio": "支持 OpenTimelineIO 的 Resolve / Premiere / 定制管线直接读取 project.otio",
            "edl": "传统粗剪流程：文件 → 导入 → 预切列表 (CMX 3600 EDL)",
            "jianying_draft": "将 jianying_draft 目录放入剪映草稿目录或传 --jianying-drafts-dir，重启剪映即可见项目",
        },
    }
    report_path = out_dir / "nle_export_report.json"
    _atomic_write_json(report_path, report)
    _emit_progress(100, "done", f"NLE 工程导出完成（{len(exports)} 种格式）")
    return {"exports": exports, "report_path": str(report_path), "report": report}


def main(argv: list[str] | None = None) -> int:
    t0 = time.monotonic()
    parser = argparse.ArgumentParser(description="TalkCut NLE export worker")
    parser.add_argument("--action", default="export")
    parser.add_argument("--in", dest="in_path", required=True)
    parser.add_argument("--out", dest="out_path", required=True)
    args = parser.parse_args(argv)

    out_path = Path(args.out_path)
    try:
        req = json.loads(Path(args.in_path).read_text(encoding="utf-8"))
        params = req.get("params") if isinstance(req.get("params"), dict) else req
    except (OSError, ValueError) as exc:
        dur = int((time.monotonic() - t0) * 1000)
        _atomic_write_json(
            out_path,
            {
                "schema_version": "talkcut.plugin_res/v1",
                "ok": False,
                "plugin": "nle_export",
                "plugin_version": "1.0.0",
                "action": args.action,
                "exit_code": EXIT_BAD_ARGS,
                "duration_ms": dur,
                "data": None,
                "warnings": [],
                "error": {"code": "BAD_ARGS", "message": f"无法解析 --in JSON: {exc}", "retryable": False},
            },
        )
        return EXIT_BAD_ARGS

    try:
        data = run_nle_export(params)
        dur = int((time.monotonic() - t0) * 1000)
        _atomic_write_json(
            out_path,
            {
                "schema_version": "talkcut.plugin_res/v1",
                "ok": True,
                "plugin": "nle_export",
                "plugin_version": "1.0.0",
                "action": args.action,
                "exit_code": EXIT_OK,
                "duration_ms": dur,
                "data": data,
                "warnings": [],
                "error": None,
            },
        )
        return EXIT_OK
    except ValueError as exc:
        dur = int((time.monotonic() - t0) * 1000)
        _atomic_write_json(
            out_path,
            {
                "schema_version": "talkcut.plugin_res/v1",
                "ok": False,
                "plugin": "nle_export",
                "plugin_version": "1.0.0",
                "action": args.action,
                "exit_code": EXIT_BAD_ARGS,
                "duration_ms": dur,
                "data": None,
                "warnings": [],
                "error": {"code": "BAD_ARGS", "message": str(exc), "retryable": False},
            },
        )
        return EXIT_BAD_ARGS
    except Exception as exc:
        dur = int((time.monotonic() - t0) * 1000)
        _atomic_write_json(
            out_path,
            {
                "schema_version": "talkcut.plugin_res/v1",
                "ok": False,
                "plugin": "nle_export",
                "plugin_version": "1.0.0",
                "action": args.action,
                "exit_code": EXIT_RUNTIME_ERROR,
                "duration_ms": dur,
                "data": None,
                "warnings": [],
                "error": {"code": "NLE_EXPORT_ERROR", "message": str(exc), "retryable": False},
            },
        )
        return EXIT_RUNTIME_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
