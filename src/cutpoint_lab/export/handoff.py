"""talkcut.handoff/v1 契约生成器、SHA-256 指纹汇总与四态 QC 原子更新。"""

from __future__ import annotations

import copy
import os
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from ..contracts import (
    SCHEMA_HANDOFF,
    atomic_write_json,
    canonical_sha256,
    file_sha256,
    read_json,
    validate_contract,
)
from ..models import Transcript
from ..prep.probe import MediaProbeReport, probe_media
from ..version import get_version_info
from .audio_master import AudioMasterResult
from .pacing import project_output_timeline, validate_speed

HANDOFF_SCHEMA_VERSION = SCHEMA_HANDOFF

_MACHINE_QC_STATUS_MAP: dict[str, str] = {
    "pass": "pass",
    "passed": "pass",
    "pass_fast": "pass",
    "warn": "warn",
    "fail": "fail",
    "failed": "fail",
    "pending": "pending",
}

_SEMANTIC_STATUS_MAP: dict[str, str] = {
    "pass": "pass",
    "passed": "pass",
    "warn": "warn",
    "repair": "warn",
    "flagged": "flagged",
    "manual": "flagged",
    "fail": "fail",
    "skipped": "skipped",
    "not_run": "pending",
    "pending": "pending",
}


def _now_iso_tz() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _infer_aspect_ratio(width: int, height: int) -> str:
    if width <= 0 or height <= 0:
        return "custom"
    ratio = width / float(height)
    for name, target in (("16x9", 16 / 9), ("9x16", 9 / 16), ("4x3", 4 / 3), ("1x1", 1.0)):
        if abs(ratio - target) <= 0.04:
            return name
    return "custom"


def _infer_scene_type(speakers: list[dict[str, Any]]) -> str:
    n = len(speakers)
    if n >= 3:
        return "interview_multi"
    if n == 2:
        return "interview_2p"
    return "solo_talking_head"


def _rel_posix(target: Path, base_dir: Path | None) -> str:
    if base_dir is not None:
        try:
            return Path(os.path.relpath(target.resolve(), base_dir.resolve())).as_posix()
        except ValueError:
            pass
    return target.name


def _safe_file_sha256(path: Path | None) -> str | None:
    if path is not None and path.is_file():
        return file_sha256(path)
    return None


def _normalize_machine_qc(qa_result: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(qa_result, dict):
        return {
            "status": "pending",
            "checked_at": None,
            "decode_ok": None,
            "corrupt_frames": 0,
            "loudness_ok": None,
            "seam_asr_checked": 0,
            "seam_suspect_cuts": [],
        }
    raw_status = str(qa_result.get("status") or "pending").strip().lower()
    status = _MACHINE_QC_STATUS_MAP.get(raw_status, "pending")
    decode_block = qa_result.get("decode") if isinstance(qa_result.get("decode"), dict) else {}
    tech_block = qa_result.get("technical") if isinstance(qa_result.get("technical"), dict) else {}
    seam_block = qa_result.get("seam_asr") if isinstance(qa_result.get("seam_asr"), dict) else {}

    suspect_cuts = sorted(
        {
            int(d["cut_index"])
            for d in (seam_block.get("defects") or [])
            if isinstance(d, dict) and d.get("cut_index") is not None
        }
    )
    return {
        "status": status,
        "checked_at": qa_result.get("checked_at") or _now_iso_tz(),
        "decode_ok": qa_result.get("decode_ok", decode_block.get("decode_ok")),
        "corrupt_frames": int(qa_result.get("corrupt_frames", decode_block.get("corrupt_frames", 0)) or 0),
        "loudness_ok": qa_result.get("loudness_ok", tech_block.get("loudness_ok")),
        "seam_asr_checked": int(qa_result.get("seam_asr_checked", seam_block.get("windows_checked", 0)) or 0),
        "seam_suspect_cuts": qa_result.get("seam_suspect_cuts", suspect_cuts),
    }


def _normalize_semantic_qc(semantic_result: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(semantic_result, dict):
        return {
            "status": "pending",
            "checked_at": None,
            "model": None,
            "issues_found": 0,
            "auto_restored_ids": [],
            "pending_suggestions": [],
        }
    raw_status = str(
        semantic_result.get("status") or semantic_result.get("verdict") or "pending"
    ).strip().lower()
    status = _SEMANTIC_STATUS_MAP.get(raw_status, "pending")
    issues = semantic_result.get("issues") if isinstance(semantic_result.get("issues"), list) else []
    return {
        "status": status,
        "checked_at": semantic_result.get("checked_at") or _now_iso_tz(),
        "model": semantic_result.get("model"),
        "issues_found": int(semantic_result.get("issues_found", len(issues))),
        "auto_restored_ids": list(semantic_result.get("auto_restored_ids") or []),
        "pending_suggestions": list(semantic_result.get("pending_suggestions") or issues),
    }


def build_handoff_v1(
    project: Any,
    *,
    cut: str,
    edited_transcript: Transcript,
    clip_plan: dict[str, Any],
    output_video: str | Path,
    output_srt: str | Path | None = None,
    speed: float = 1.0,
    audio_master: AudioMasterResult | None = None,
    qa_fast_result: dict[str, Any] | None = None,
    semantic_review_result: dict[str, Any] | None = None,
    source_probe: MediaProbeReport | None = None,
    edited_probe: MediaProbeReport | None = None,
    content_map: dict[str, Any] | None = None,
    quote_candidates: dict[str, Any] | None = None,
    brand_id: str | None = None,
    source_time_map: list[dict[str, int]] | None = None,
    max_inter_gap_ms: int | None = None,
    max_intra_gap_ms: int | None = None,
    command: str = "pe export",
) -> dict[str, Any]:
    """构建并通过 contracts.validate_contract(..., SCHEMA_HANDOFF) 强校验 talkcut.handoff/v1。"""

    spd = validate_speed(speed)
    out_video_path = Path(output_video)
    out_srt_path = Path(output_srt) if output_srt is not None else None

    state: dict[str, Any] = project.read_state() if hasattr(project, "read_state") else {}
    project_id = str(getattr(project, "id", None) or state.get("id") or out_video_path.stem)
    cut_dir: Path | None = project.cut_dir(cut) if hasattr(project, "cut_dir") else out_video_path.parent

    if content_map is None and hasattr(project, "read_content_map"):
        content_map = project.read_content_map() or None
    if quote_candidates is None and hasattr(project, "read_quote_candidates"):
        quote_candidates = project.read_quote_candidates() or None

    src_meta = state.get("source") if isinstance(state.get("source"), dict) else {}
    video_src_str = str(src_meta.get("path") or edited_transcript.source_video or out_video_path)
    original_src_str = str(src_meta.get("original_path") or video_src_str)
    audio_src_str = str(src_meta.get("audio_path") or original_src_str)

    if source_probe is None and Path(video_src_str).is_file():
        source_probe = probe_media(video_src_str)
    if edited_probe is None and out_video_path.is_file():
        edited_probe = probe_media(out_video_path)

    fade_ms = int(round(audio_master.fade_ms)) if audio_master is not None else 6
    timeline = project_output_timeline(
        edited_transcript,
        clip_plan,
        speed=spd,
        content_map=content_map,
        quote_candidates=quote_candidates,
        splice_fade_ms=fade_ms,
    )

    src_w = source_probe.width if source_probe and source_probe.width > 0 else (edited_probe.width if edited_probe and edited_probe.width > 0 else 1920)
    src_h = source_probe.height if source_probe and source_probe.height > 0 else (edited_probe.height if edited_probe and edited_probe.height > 0 else 1080)
    src_fps = source_probe.fps if source_probe and source_probe.fps > 0 else (edited_probe.fps if edited_probe and edited_probe.fps > 0 else 30.0)
    src_dur = source_probe.duration_ms if source_probe and source_probe.duration_ms > 0 else int(edited_transcript.duration_ms or timeline["unpaced_duration_ms"])

    ed_w = edited_probe.width if edited_probe and edited_probe.width > 0 else src_w
    ed_h = edited_probe.height if edited_probe and edited_probe.height > 0 else src_h
    ed_fps = edited_probe.fps if edited_probe and edited_probe.fps > 0 else src_fps
    ed_dur = edited_probe.duration_ms if edited_probe and edited_probe.duration_ms > 0 else timeline["duration_ms"]

    src_sha = _safe_file_sha256(Path(original_src_str)) or _safe_file_sha256(Path(video_src_str)) or canonical_sha256({"path": original_src_str})
    ed_sha = _safe_file_sha256(out_video_path) or canonical_sha256({"path": str(out_video_path)})

    prep_applied = list(src_meta.get("prep_applied") or [])
    is_hdr_input = bool(
        src_meta.get("is_hdr_input")
        or (source_probe is not None and source_probe.hdr_kind != "sdr")
        or any("hdr" in str(p).lower() for p in prep_applied)
    )
    hdr_converted = any("hdr" in str(p).lower() for p in prep_applied)

    asr_state = state.get("asr") if isinstance(state.get("asr"), dict) else {}
    asr_block: dict[str, Any] | None = (
        {
            "mode": str(asr_state.get("mode") or "cloud"),
            "engine": str(asr_state.get("engine") or "dashscope-qwen3-asr"),
            "model": str(asr_state.get("model") or "qwen-audio-3.1-asr-flash-filetrans"),
            "cache_namespace": str(asr_state.get("cache_namespace") or "default"),
            "cache_key": str(asr_state.get("cache_key") or src_sha),
            "language": str(asr_state.get("language") or "zh"),
            "diarize": bool(asr_state.get("diarize", True)),
        }
        if asr_state
        else None
    )

    if audio_master is not None:
        audio_block: dict[str, Any] = {
            "mode": "broadcast",
            "sample_rate": 48000,
            "channels": 2,
            "measured_lufs": round(audio_master.measured_lufs_i, 2),
            "target_lufs": -16.0,
            "measured_true_peak_dbtp": round(audio_master.measured_true_peak_dbtp, 2),
            "target_true_peak_dbtp": -3.0,
            "applied_gain_db": round(audio_master.applied_gain_db, 3),
            "limiter_engaged": audio_master.limiter_engaged,
            "splice_fade_ms": int(round(audio_master.fade_ms)),
            "max_inter_gap_ms": max_inter_gap_ms,
            "max_intra_gap_ms": max_intra_gap_ms,
        }
    elif edited_probe is not None and not edited_probe.has_audio:
        audio_block = {
            "mode": "none",
            "sample_rate": 0,
            "channels": 0,
            "measured_lufs": None,
            "target_lufs": None,
            "measured_true_peak_dbtp": None,
            "target_true_peak_dbtp": None,
            "applied_gain_db": 0.0,
            "limiter_engaged": False,
            "splice_fade_ms": 0,
            "max_inter_gap_ms": max_inter_gap_ms,
            "max_intra_gap_ms": max_intra_gap_ms,
        }
    else:
        audio_block = {
            "mode": "off",
            "sample_rate": (edited_probe.audio_sample_rate if edited_probe and edited_probe.audio_sample_rate else 48000),
            "channels": (edited_probe.audio_channels if edited_probe and edited_probe.audio_channels else 2),
            "measured_lufs": None,
            "target_lufs": -16.0,
            "measured_true_peak_dbtp": None,
            "target_true_peak_dbtp": -3.0,
            "applied_gain_db": 0.0,
            "limiter_engaged": False,
            "splice_fade_ms": 0,
            "max_inter_gap_ms": max_inter_gap_ms,
            "max_intra_gap_ms": max_intra_gap_ms,
        }

    transcript_sha = (
        _safe_file_sha256(getattr(project, "transcript_path", None))
        or canonical_sha256({"segments": timeline["segments"]})
    )
    edl_path = project.cut_edl_path(cut) if hasattr(project, "cut_edl_path") else None
    edl_sha = _safe_file_sha256(edl_path) or canonical_sha256(clip_plan, strip_volatile=True)
    prep_cfg_sha = canonical_sha256({"prep_applied": prep_applied, "source_time_map": source_time_map})
    export_cfg_sha = canonical_sha256(
        {"speed": spd, "audio": audio_block, "strategy": clip_plan.get("strategy")}
    )

    now = _now_iso_tz()
    ver_info = get_version_info()
    title = str(state.get("name") or (content_map.get("title") if isinstance(content_map, dict) else "") or project_id)

    payload: dict[str, Any] = {
        "schema_version": SCHEMA_HANDOFF,
        "created_at": now,
        "updated_at": now,
        "producer": {
            "tool": "cutpoint_lab",
            "version": str(ver_info.get("version") or "0.0.0"),
            "command": command,
        },
        "mode": "from_talkcut",
        "project_id": project_id,
        "cut_name": cut,
        "brand_id": brand_id,
        "source": {
            "path": video_src_str,
            "original_path": original_src_str,
            "audio_path": audio_src_str,
            "sha256": src_sha,
            "duration_ms": int(src_dur),
            "width": int(src_w),
            "height": int(src_h),
            "fps": round(float(src_fps), 6),
            "fps_num": int(source_probe.fps_num if source_probe and source_probe.fps_num > 0 else round(src_fps * 1000)),
            "fps_den": int(source_probe.fps_den if source_probe and source_probe.fps_den > 0 else 1000),
            "aspect_ratio": _infer_aspect_ratio(int(src_w), int(src_h)),
            "color_space": (source_probe.color_space if source_probe else "bt709"),
            "is_hdr_input": is_hdr_input,
            "hdr_converted": hdr_converted,
            "prep_applied": prep_applied,
            "source_time_map": source_time_map,
            "audio_sample_rate": (source_probe.audio_sample_rate if source_probe else None),
            "audio_channels": (source_probe.audio_channels if source_probe else None),
        },
        "edited": {
            "video_rel_path": _rel_posix(out_video_path, cut_dir),
            "srt_rel_path": _rel_posix(out_srt_path, cut_dir) if out_srt_path is not None else None,
            "sha256": ed_sha,
            "duration_ms": int(ed_dur),
            "width": int(ed_w),
            "height": int(ed_h),
            "fps": round(float(ed_fps), 6),
            "pixel_format": (edited_probe.pix_fmt if edited_probe and edited_probe.pix_fmt else "yuv420p"),
            "color_primaries": (edited_probe.color_primaries if edited_probe and edited_probe.color_primaries != "unknown" else "bt709"),
            "color_trc": (edited_probe.color_transfer if edited_probe and edited_probe.color_transfer != "unknown" else "bt709"),
            "color_space": (edited_probe.color_space if edited_probe and edited_probe.color_space != "unknown" else "bt709"),
        },
        "asr": asr_block,
        "audio": audio_block,
        "pacing": {
            "speed": round(spd, 6),
            "pitch_preserved": True,
            "pre_speed_duration_ms": int(timeline["unpaced_duration_ms"]),
            "final_duration_ms": int(ed_dur),
        },
        "theme": {
            "title": title,
            "subtitle": "",
            "summary": str(content_map.get("summary") or "") if isinstance(content_map, dict) else "",
            "tags": [],
            "audience": None,
            "scene_type": _infer_scene_type(timeline["speakers"]),
        },
        "speakers": timeline["speakers"],
        "chapters": timeline["chapters"],
        "quotes": timeline["quotes"],
        "segments": timeline["segments"],
        "source_spans": timeline["source_spans"],
        "cuts_ms": timeline["cuts_ms"],
        "cuts": timeline["cuts"],
        "qc": {
            "machine_qc": _normalize_machine_qc(qa_fast_result),
            "semantic_review": _normalize_semantic_qc(semantic_review_result),
            "copy_confirmation": {
                "status": "pending",
                "confirmed_at": None,
                "copy_sheet_sha256": None,
            },
            "human_review": {
                "status": "pending",
                "reviewed_at": None,
                "reviewer": None,
                "review_mode": None,
                "notes": "",
            },
        },
        "fingerprints": {
            "source_sha256": src_sha,
            "prep_config_sha256": prep_cfg_sha,
            "transcript_sha256": transcript_sha,
            "edl_sha256": edl_sha,
            "export_config_sha256": export_cfg_sha,
            "edited_video_sha256": ed_sha,
            "handoff_content_sha256": "",
        },
    }

    payload["fingerprints"]["handoff_content_sha256"] = canonical_sha256(
        {k: v for k, v in payload.items() if k != "fingerprints"},
        strip_volatile=True,
    )

    errors = validate_contract(payload, SCHEMA_HANDOFF)
    if errors:
        raise ValueError("生成的 talkcut.handoff/v1 未通过契约校验：" + "; ".join(errors))
    return payload


def relocate_handoff_v1(
    handoff: Mapping[str, Any],
    *,
    target_dir: str | Path,
    video_path: str | Path,
    srt_path: str | Path | None = None,
) -> dict[str, Any]:
    """按目标输出目录重写 handoff 内媒体相对路径与校验指纹（用于 `export --out` 等场景）。"""

    payload = copy.deepcopy(dict(handoff))
    base_dir = Path(target_dir).expanduser().resolve()
    vpath = Path(video_path).expanduser().resolve()
    spath = Path(srt_path).expanduser().resolve() if srt_path is not None else None

    edited = dict(payload.get("edited") or {})
    edited["video_rel_path"] = _rel_posix(vpath, base_dir)
    edited["srt_rel_path"] = _rel_posix(spath, base_dir) if spath is not None else None
    ed_sha = _safe_file_sha256(vpath) or str(edited.get("sha256") or "")
    edited["sha256"] = ed_sha
    payload["edited"] = edited

    fingerprints = dict(payload.get("fingerprints") or {})
    fingerprints["edited_video_sha256"] = ed_sha
    fingerprints["handoff_content_sha256"] = canonical_sha256(
        {k: v for k, v in payload.items() if k != "fingerprints"},
        strip_volatile=True,
    )
    payload["fingerprints"] = fingerprints
    payload["updated_at"] = _now_iso_tz()

    errors = validate_contract(payload, SCHEMA_HANDOFF)
    if errors:
        raise ValueError("重定向路径后 talkcut.handoff/v1 契约校验失败：" + "; ".join(errors))
    return payload


def write_handoff_v1(
    handoff: dict[str, Any],
    versioned_path: str | Path,
    latest_pointer_path: str | Path | None = None,
) -> None:
    """校验并原子写出版本化 handoff-<stamp>.json 及最新指针 cuts/<cut>/handoff.json。"""

    errors = validate_contract(handoff, SCHEMA_HANDOFF)
    if errors:
        raise ValueError("写入前 talkcut.handoff/v1 契约校验失败：" + "; ".join(errors))
    atomic_write_json(versioned_path, handoff)
    if latest_pointer_path is not None:
        atomic_write_json(latest_pointer_path, handoff)


def update_handoff_qc(
    handoff_path: str | Path,
    *,
    machine_qc: dict[str, Any] | None = None,
    semantic_review: dict[str, Any] | None = None,
    copy_confirmation: dict[str, Any] | None = None,
    human_review: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """由 pe qa / pe semantic-review 等原子更新四态 qc 字段，不碰上游视频与时间轴数据。"""

    path = Path(handoff_path)
    data = read_json(path)
    if not isinstance(data, dict):
        raise ValueError("handoff.json 必须为 JSON 对象")

    qc = dict(data.get("qc") or {})
    if machine_qc is not None:
        merged = dict(qc.get("machine_qc") or {})
        merged.update(_normalize_machine_qc(machine_qc))
        if "report_path" in machine_qc:
            merged["report_path"] = machine_qc["report_path"]
        qc["machine_qc"] = merged

    if semantic_review is not None:
        merged = dict(qc.get("semantic_review") or {})
        merged.update(_normalize_semantic_qc(semantic_review))
        if "report_path" in semantic_review:
            merged["report_path"] = semantic_review["report_path"]
        qc["semantic_review"] = merged

    if copy_confirmation is not None:
        merged = dict(qc.get("copy_confirmation") or {})
        merged.update(copy_confirmation)
        qc["copy_confirmation"] = merged

    if human_review is not None:
        merged = dict(qc.get("human_review") or {})
        merged.update(human_review)
        qc["human_review"] = merged

    data["qc"] = qc
    data["updated_at"] = _now_iso_tz()

    errors = validate_contract(data, SCHEMA_HANDOFF)
    if errors:
        raise ValueError("更新 QC 后 talkcut.handoff/v1 契约校验失败：" + "; ".join(errors))

    atomic_write_json(path, data)
    return data


__all__ = [
    "HANDOFF_SCHEMA_VERSION",
    "build_handoff_v1",
    "relocate_handoff_v1",
    "update_handoff_qc",
    "write_handoff_v1",
]
