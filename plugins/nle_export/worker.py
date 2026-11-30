"""`plugins/nle_export/` 隔离插件入口：统一导出 `.otio` / `.fcpxml` / `xmeml v5` / `.edl` / 剪映 6.0+ 草稿包与兼容性审计报告。"""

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

from canonical_timeline import (  # noqa: E402
    CanonicalTimeline,
    build_canonical_timeline,
    build_multicam_canonical_timeline,
    localize_timeline_media,
)
from jianying_exporter import export_jianying_draft  # noqa: E402
from otio_exporter import export_edl, export_fcpxml, export_otio, export_xmeml  # noqa: E402


EXIT_OK = 0
EXIT_BAD_ARGS = 2
EXIT_RUNTIME_ERROR = 20

ALL_FORMATS = ("otio", "fcpxml", "edl", "jianying")
MULTICAM_ALL_FORMATS = ("otio", "fcpxml", "xmeml", "edl", "jianying")
COMPAT_CAPABILITIES = (
    "sync_timing",
    "drift_handling",
    "stacked_tracks",
    "discrete_audio",
    "audio_mute_state",
    "markers",
    "redaction_mode",
)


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


def _expand_formats(raw_formats: list[str] | str, *, is_multicam: bool = False) -> list[str]:
    if isinstance(raw_formats, str):
        items = [raw_formats]
    else:
        items = list(raw_formats)
    out: list[str] = []
    default_all = MULTICAM_ALL_FORMATS if is_multicam else ALL_FORMATS
    for item in items:
        key = item.strip().lower()
        if key == "all":
            for fmt in default_all:
                if fmt not in out:
                    out.append(fmt)
        elif key in {"otio", "fcpxml", "xmeml", "premiere_xml", "fcp7_xml", "edl", "jianying", "jianying_draft"}:
            if key == "jianying_draft":
                norm = "jianying"
            elif key in {"premiere_xml", "fcp7_xml"}:
                norm = "xmeml"
            else:
                norm = key
            if norm not in out:
                out.append(norm)
        else:
            raise ValueError(
                f"不支持的 NLE 导出格式: {item!r}（支持 otio|fcpxml|xmeml|premiere_xml|fcp7_xml|edl|jianying|all）"
            )
    if out:
        return out
    return ["otio", "fcpxml", "xmeml", "jianying"] if is_multicam else ["fcpxml", "otio", "jianying"]


def build_compatibility_report(
    *,
    exported_formats: list[str],
    is_multicam: bool,
    layout: str,
    package_mode: str,
    drift_mode: str,
    include_sync_map: bool,
) -> dict[str, Any]:
    """生成逐格式、逐能力分级的 `compatibility_report.json`（preserved / approximated / baked / unsupported）。"""

    stacked_state = "preserved" if (is_multicam and layout == "stacked") else ("baked" if is_multicam else "preserved")
    redaction_state = "preserved" if package_mode == "trusted-edit" else "baked"

    per_format_spec: dict[str, dict[str, Any]] = {
        "otio": {
            "target_nles": ["DaVinci Resolve 18.5-21.x", "Adobe Premiere Pro 26.0+"],
            "capabilities": {
                "sync_timing": {"status": "preserved", "note": "有理数帧边界与原片 Source Handles 完整保留"},
                "drift_handling": {
                    "status": "preserved",
                    "note": "7 位小数 LinearTimeWarp（native-retime）或高精度分段重锚窗口（portable-reanchor）",
                },
                "stacked_tracks": {
                    "status": stacked_state,
                    "note": "堆叠多视频轨独立输出，可单键启禁换机位" if stacked_state == "preserved" else "已按 flat 布局烘焙至 V1 单轨",
                },
                "discrete_audio": {"status": "preserved", "note": "A1/A2 独立 ISO 音轨完整保留"},
                "audio_mute_state": {"status": "preserved", "note": "Clip.1 原生 enabled 字段与 metadata.talkcut 双重记录启禁/静音状态"},
                "markers": {"status": "preserved", "note": "原生 4 色 Marker（BLUE/YELLOW/RED/PURPLE）完整保留"},
                "redaction_mode": {
                    "status": redaction_state,
                    "note": "trusted-edit 保留可回溯非破坏红区标记" if redaction_state == "preserved" else "sanitized 模式已校验无未脱敏原片红区并禁止导出 SYNC_MAP",
                },
            },
        },
        "fcpxml": {
            "target_nles": ["Final Cut Pro 10.6-11", "DaVinci Resolve 18+"],
            "capabilities": {
                "sync_timing": {"status": "preserved", "note": "FCPXML v1.10 有理数时间轴与原片 Handles 完整保留"},
                "drift_handling": {
                    "status": "preserved" if drift_mode == "portable-reanchor" else "approximated",
                    "note": "portable-reanchor 精确窗口重锚" if drift_mode == "portable-reanchor" else "FCPXML <timeMap> 线性有理数变速近似",
                },
                "stacked_tracks": {
                    "status": stacked_state,
                    "note": "Primary Storyline + Connected Lanes (lane=1,2...) 堆叠" if stacked_state == "preserved" else "已按 flat 布局烘焙至主故事线",
                },
                "discrete_audio": {"status": "preserved", "note": "独立音频 Connected Lanes (lane=-1,-2...)"},
                "audio_mute_state": {"status": "preserved", "note": "使用 enabled=\"0\" 与 -96dB adjust-volume 双重防护"},
                "markers": {"status": "approximated", "note": "保留时间与注释，4 色分类编码于 marker note 标签中"},
                "redaction_mode": {
                    "status": redaction_state,
                    "note": "trusted-edit 保留可回溯红区标记" if redaction_state == "preserved" else "sanitized 模式已阻断 pending 红区并烘焙策略",
                },
            },
        },
        "xmeml": {
            "target_nles": ["Adobe Premiere Pro 24/25/26", "DaVinci Resolve 18+"],
            "capabilities": {
                "sync_timing": {"status": "preserved", "note": "FCP7 XML xmeml v5 整帧时间基与源入出点完整保留"},
                "drift_handling": {
                    "status": "preserved" if drift_mode == "portable-reanchor" else "approximated",
                    "note": "portable-reanchor 精确分段重锚" if drift_mode == "portable-reanchor" else "通过 timeremap 百分比滤镜近似表达微变速",
                },
                "stacked_tracks": {
                    "status": stacked_state,
                    "note": "独立多 <video><track> 堆叠轨" if stacked_state == "preserved" else "已按 flat 布局烘焙至 V1 单轨",
                },
                "discrete_audio": {"status": "preserved", "note": "独立多 <audio><track> 分轨 WAV"},
                "audio_mute_state": {"status": "preserved", "note": "使用 <enabled>FALSE</enabled> 与 Audio Levels=0.0 双重静音"},
                "markers": {"status": "preserved", "note": "序列级 <marker> 含 RGB <color> 与 <comment>"},
                "redaction_mode": {
                    "status": redaction_state,
                    "note": "trusted-edit 保留可回溯红区标记" if redaction_state == "preserved" else "sanitized 模式已阻断 pending 红区并烘焙策略",
                },
            },
        },
        "jianying_draft": {
            "target_nles": ["剪映专业版 6.0-10.8+（新建明文草稿）"],
            "capabilities": {
                "sync_timing": {"status": "preserved", "note": "全量整数微秒 timerange 与原片余量"},
                "drift_handling": {
                    "status": "preserved" if drift_mode == "portable-reanchor" else "approximated",
                    "note": "portable-reanchor 精确微秒窗口" if drift_mode == "portable-reanchor" else "speed 材质保留 6 位小数近似",
                },
                "stacked_tracks": {
                    "status": stacked_state,
                    "note": "明文多视频轨 V1/V2/V3 堆叠（零加密特效 ID）" if stacked_state == "preserved" else "已按 flat 布局烘焙至 V1 单轨",
                },
                "discrete_audio": {"status": "preserved", "note": "独立多音轨 WAV 分别挂载"},
                "audio_mute_state": {"status": "preserved", "note": "静音片段 volume=0.0、禁用片段 visible=false、禁用轨 attribute=1"},
                "markers": {"status": "approximated", "note": "写入 extra_info.talkcut_markers，剪映不直接渲染原生彩色图钉"},
                "redaction_mode": {
                    "status": redaction_state,
                    "note": "trusted-edit 保留可回溯红区标记" if redaction_state == "preserved" else "sanitized 模式已阻断 pending 红区并烘焙策略",
                },
            },
        },
        "edl": {
            "target_nles": ["传统 CMX 3600 粗剪管线"],
            "capabilities": {
                "sync_timing": {
                    "status": "approximated",
                    "note": (
                        "SMPTE 整帧时间码；stacked 模式下 project.edl 已将多机位堆叠轨激活切点展平至连续单轨（无黑场空洞）"
                        if (is_multicam and layout == "stacked")
                        else "SMPTE 整帧时间码，仅覆盖 V1/A1 主轨"
                    ),
                },
                "drift_handling": {"status": "approximated", "note": "M2 变速事件仅 2 位小数精度"},
                "stacked_tracks": (
                    {
                        "status": "baked",
                        "note": "CMX 3600 协议仅支持单视频轨，project.edl 已从多机位堆叠轨自动展平全部启用激活切点（flattened active program cuts，零黑场空洞）",
                    }
                    if (is_multicam and layout == "stacked")
                    else {"status": "unsupported", "note": "CMX 3600 协议不支持多视频堆叠轨"}
                ),
                "discrete_audio": {"status": "unsupported", "note": "无法表达多路独立 ISO 音轨与参考混音隔离"},
                "audio_mute_state": {"status": "unsupported", "note": "CMX 3600 不支持轨道/片段静音与禁用状态"},
                "markers": {"status": "approximated", "note": "以 * MARKER [COLOR] 文本注释行输出"},
                "redaction_mode": {
                    "status": "unsupported" if package_mode == "trusted-edit" else "baked",
                    "note": "EDL 无红区元数据承载能力" if package_mode == "trusted-edit" else "sanitized 策略已在导出前阻断未确认红区",
                },
            },
        },
    }

    formats_section: dict[str, Any] = {}
    for fmt in exported_formats:
        norm_fmt = "jianying_draft" if fmt == "jianying" else fmt
        if norm_fmt in per_format_spec:
            formats_section[norm_fmt] = per_format_spec[norm_fmt]

    return {
        "schema_version": "talkcut.nle_compatibility_report/v1",
        "generated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "mode": "multicam" if is_multicam else "singlecam",
        "layout": layout,
        "package_mode": package_mode,
        "drift_mode": drift_mode,
        "include_sync_map": bool(include_sync_map),
        "verification_scope": "structural_only",
        "capabilities": list(COMPAT_CAPABILITIES),
        "formats": formats_section,
    }


def _export_single_timeline(
    timeline: CanonicalTimeline,
    *,
    formats: list[str],
    out_dir: Path,
    prefix: str,
    jianying_drafts_dir: str | None,
) -> tuple[list[dict[str, Any]], dict[str, list[str]]]:
    exports: list[dict[str, Any]] = []
    degradations: dict[str, list[str]] = {}
    is_sync_map = prefix != "project"

    for fmt in formats:
        if fmt == "otio":
            fname = f"{prefix}.otio"
            info = export_otio(timeline, out_dir / fname)
            rel = fname
        elif fmt == "fcpxml":
            fname = f"{prefix}.fcpxml"
            info = export_fcpxml(timeline, out_dir / fname)
            rel = fname
        elif fmt == "xmeml":
            fname = f"{prefix}.xml"
            info = export_xmeml(timeline, out_dir / fname)
            rel = fname
        elif fmt == "edl":
            fname = f"{prefix}.edl"
            info = export_edl(timeline, out_dir / fname)
            rel = fname
        else:
            if jianying_drafts_dir:
                ts = datetime.now(timezone.utc).astimezone().strftime("%Y%m%d_%H%M%S")
                jy_dir = Path(str(jianying_drafts_dir)).expanduser().resolve() / f"{timeline.name}_{ts}"
                rel = str(jy_dir)
            else:
                dir_name = "sync_map_jianying_draft" if is_sync_map else "jianying_draft"
                jy_dir = out_dir / dir_name
                rel = dir_name
            info = export_jianying_draft(timeline, jy_dir, draft_name=timeline.name)

        exported_path = Path(info["path"])
        exports.append(
            {
                "format": info["format"],
                "sequence_role": "sync_map" if is_sync_map else "program",
                "path": str(exported_path),
                "rel_path": rel,
                "sha256": _sha256_path(exported_path),
                "track_counts": timeline.track_counts(),
                "marker_count": len(timeline.markers),
            }
        )
        if info.get("degradations"):
            degradations[info["format"]] = list(info["degradations"])
    return exports, degradations


def run_nle_export(params: dict[str, Any]) -> dict[str, Any]:
    """执行完整多格式 NLE 工程导出并写出 `nle_export_report.json` 与 `compatibility_report.json`。"""

    is_multicam = isinstance(params.get("multicam_plan"), dict)
    out_dir = Path(str(params.get("out_dir") or ".")).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    formats = _expand_formats(
        params.get("formats") or (["otio", "fcpxml", "xmeml", "jianying"] if is_multicam else ["fcpxml", "otio", "jianying"]),
        is_multicam=is_multicam,
    )

    sync_map_timeline: CanonicalTimeline | None = None
    layout = "flat"
    package_mode = "trusted-edit"
    drift_mode = "portable-reanchor"
    include_sync_map = False

    if is_multicam:
        multicam_plan = params["multicam_plan"]
        multicam_sync = params.get("multicam_sync")
        if not isinstance(multicam_sync, dict):
            raise ValueError("多机位导出缺少必填参数 multicam_sync 对象")
        layout = str(params.get("layout") or params.get("nle_layout") or "stacked")
        package_mode = str(params.get("package_mode") or multicam_plan.get("package_mode") or "trusted-edit")
        include_sync_map = bool(params.get("include_sync_map", False))
        drift_mode = str(params.get("drift_mode") or "portable-reanchor")
        sanitized_media_verified = bool(params.get("sanitized_media_verified", False))

        _emit_progress(15, "canonical", f"构建多机位 CanonicalTimeline（layout={layout}, mode={package_mode}）")
        timeline, sync_map_timeline = build_multicam_canonical_timeline(
            multicam_sync,
            multicam_plan,
            handoff=params.get("handoff") if isinstance(params.get("handoff"), dict) else None,
            layout=layout,
            package_mode=package_mode,
            include_sync_map=include_sync_map,
            drift_mode=drift_mode,
            project_dir=params.get("project_dir"),
            sanitized_media_verified=sanitized_media_verified,
        )
    else:
        handoff = params.get("handoff")
        if not isinstance(handoff, dict):
            raise ValueError("缺少必填参数 handoff 对象")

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
        if is_multicam and package_mode.strip().lower() == "sanitized":
            zones = [
                rz for rz in (params["multicam_plan"].get("redaction_zones") or []) if isinstance(rz, dict)
            ]
            active_zones = [rz for rz in zones if str(rz.get("status") or "").strip().lower() != "dismissed"]
            if active_zones and not bool(params.get("sanitized_media_verified", False)):
                raise ValueError(
                    "sanitized 模式禁止导出引用未脱敏原片的非破坏 NLE 工程；"
                    "请使用 trusted-edit 交付内部后期，或先使用 pe multicam render --package-mode sanitized 生成脱敏媒体"
                )
        _emit_progress(30, "copy_media", "正在打包媒体素材至 media/ 目录")
        copied_media = localize_timeline_media(timeline, out_dir)
        if sync_map_timeline is not None:
            for item in localize_timeline_media(sync_map_timeline, out_dir):
                if item not in copied_media:
                    copied_media.append(item)

    jy_base = params.get("jianying_drafts_dir")
    _emit_progress(45, "export_program", f"正在导出 PROGRAM 工程（{len(formats)} 种格式）")
    exports, degradations = _export_single_timeline(
        timeline,
        formats=formats,
        out_dir=out_dir,
        prefix="project",
        jianying_drafts_dir=str(jy_base) if jy_base else None,
    )

    sync_map_exports: list[dict[str, Any]] = []
    if sync_map_timeline is not None:
        _emit_progress(75, "export_sync_map", "正在导出 SYNC_MAP 原始同步时间轴")
        sync_map_exports, _sync_deg = _export_single_timeline(
            sync_map_timeline,
            formats=formats,
            out_dir=out_dir,
            prefix="sync_map",
            jianying_drafts_dir=str(jy_base) if jy_base else None,
        )

    compat_report = build_compatibility_report(
        exported_formats=[item["format"] for item in exports],
        is_multicam=is_multicam,
        layout=layout,
        package_mode=package_mode,
        drift_mode=drift_mode,
        include_sync_map=sync_map_timeline is not None,
    )
    compat_report_path = out_dir / "compatibility_report.json"
    _atomic_write_json(compat_report_path, compat_report)

    report = {
        "schema_version": "talkcut.nle_export_report/v1",
        "generated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "mode": "multicam" if is_multicam else "singlecam",
        "timeline": timeline.to_summary_dict(),
        "sync_map_timeline": sync_map_timeline.to_summary_dict() if sync_map_timeline is not None else None,
        "copy_media": bool(params.get("copy_media", False)),
        "copied_media_files": copied_media,
        "exports": exports,
        "sync_map_exports": sync_map_exports,
        "compatibility_report_path": str(compat_report_path),
        "degradations": degradations,
        "import_guides": {
            "fcpxml": "Final Cut Pro: 文件 → 导入 → XML...；DaVinci Resolve: 文件 → 导入 → 时间线...",
            "otio": "支持 OpenTimelineIO 的 DaVinci Resolve 18.5-21.x / Premiere Pro 26.0+ 直接读取 project.otio",
            "xmeml": "Adobe Premiere Pro 24/25/26 / DaVinci Resolve: 文件 → 导入 → 选择 project.xml (FCP7 XML xmeml v5)",
            "edl": "传统粗剪流程：文件 → 导入 → 预切列表 (CMX 3600 EDL)",
            "jianying_draft": "将 jianying_draft 目录放入剪映草稿目录或传 --jianying-drafts-dir，重启剪映即可见项目",
        },
    }
    report_path = out_dir / "nle_export_report.json"
    _atomic_write_json(report_path, report)
    _emit_progress(100, "done", f"NLE 工程导出完成（{len(exports)} 种格式）")
    return {
        "exports": exports,
        "sync_map_exports": sync_map_exports,
        "report_path": str(report_path),
        "report": report,
        "compatibility_report_path": str(compat_report_path),
        "compatibility_report": compat_report,
    }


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
