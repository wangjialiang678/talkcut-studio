"""多机位 Gate 1 创作者审片台离线 HTML 生成器（单文件零 CDN，复用 studio-tokens.css）。

面向创作者的「对话文字稿优先 + 伴随实拍镜头截图 + 人话机位选择」审片体验：
- 顶部吸顶条 + 紧凑同步视频播放器：动态统计保留时长/总时长、机位分布概览、一键导出确认方案；
- 核心主区左文右图逐段对照：
  - 左侧（~65%）：每句对白支持保留/删除切换、说话人彩色徽章、点击时间码直跳播放；
  - 右侧（~35%）：FFmpeg 自动抽取的实拍帧缩略图 + 大白话机位标签 + 仅展示本片真实机位的切换药丸；
- 底部折叠进阶抽屉：保留完整机位切镜时间轴、脱敏预警区与逐镜锁定控制；
- 纯前端导出 `talkcut.multicam_overrides/v1`（`overrides.json`），同时包含 `overrides`（多机位导播回流）
  与 `kept_segment_ids` / `deleted_segment_ids` / `keep_spans_ms`（文字精剪回流）。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import html
import json
import os
import re
import subprocess
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..contracts import canonical_sha256
from ..prep.probe import resolve_media_tool
from ..studio.theme_assets import inline_tokens_style_tag, svg_icon

_JUMPCUT_TYPES: frozenset[str] = frozenset({"jumpcut_wide", "jumpcut_reaction"})

_SRT_TIME_RE = re.compile(
    r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})"
)


def _atomic_write_text(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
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
    return path


def _fmt_tc(ms: int) -> str:
    val = max(0, int(ms))
    total_s, rem_ms = divmod(val, 1000)
    mins, secs = divmod(total_s, 60)
    hrs, mins = divmod(mins, 60)
    if hrs > 0:
        return f"{hrs:02d}:{mins:02d}:{secs:02d}.{rem_ms:03d}"
    return f"{mins:02d}:{secs:02d}.{rem_ms:03d}"


def _fmt_tc_short(ms: int) -> str:
    val = max(0, int(ms))
    total_s = round(val / 1000.0)
    mins, secs = divmod(total_s, 60)
    hrs, mins = divmod(mins, 60)
    if hrs > 0:
        return f"{hrs:02d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def _human_camera_label(cam_id: str) -> str:
    """将机位技术 ID 映射为创作者易懂的大白话名称。"""
    low = cam_id.strip().lower()
    if "guest" in low:
        return "嘉宾特写"
    if "host" in low or "interviewer" in low:
        return "主持人特写"
    if "wide" in low or "master" in low or "full" in low or "two" in low:
        return "双人全景"
    if "closeup" in low or low.endswith("_cu"):
        return "人物特写"
    if low == "cam_a":
        return "A 机位"
    if low == "cam_b":
        return "B 机位"
    if low == "cam_c":
        return "C 机位"
    if low.startswith("cam_") and len(low) > 4:
        suffix = cam_id[4:].replace("_", " ").upper()
        return f"机位 {suffix}"
    return cam_id


def _human_cut_reason(cut_type: str, fallback: str = "") -> str:
    """将底层切镜类型转为创作者能懂的白话说明。"""
    ct = cut_type.strip().lower()
    if ct == "speaker":
        return "默认：谁说话切谁"
    if ct in _JUMPCUT_TYPES:
        return "这里做了同人跳切过渡"
    if ct == "opening_wide":
        return "开场全景交代环境"
    if ct == "closing_wide":
        return "结尾全景自然收束"
    if ct == "breather":
        return "长镜头插切透气"
    if ct == "manual_override":
        return "人工指定机位"
    if ct == "reaction":
        return "听者反应镜头"
    return fallback or "默认：谁说话切谁"


def _human_package_mode(mode: str) -> str:
    low = mode.strip().lower()
    if low == "sanitized":
        return "含脱敏处理"
    if low == "trusted-edit":
        return "标准成片"
    return mode or "标准成片"


def _shot_overlaps_redaction(
    shot: Mapping[str, Any],
    redaction_zones: list[Mapping[str, Any]],
) -> list[str]:
    if not redaction_zones:
        return []
    matched: list[str] = []
    pieces = shot.get("pieces") or []
    for rz in redaction_zones:
        if not isinstance(rz, Mapping):
            continue
        if str(rz.get("status") or "").lower() == "dismissed":
            continue
        rs = int(rz.get("session_start_ms", 0))
        re_ = int(rz.get("session_end_ms", 0))
        zid = str(rz.get("zone_id") or "zone")
        for piece in pieces:
            if not isinstance(piece, Mapping):
                continue
            ps = int(piece.get("session_start_ms", 0))
            pe = int(piece.get("session_end_ms", 0))
            if min(pe, re_) > max(ps, rs):
                matched.append(zid)
                break
    return matched


def _collect_cameras(multicam_plan: Mapping[str, Any]) -> list[str]:
    cams: list[str] = []
    seen: set[str] = set()
    for raw_cam in multicam_plan.get("available_cameras") or []:
        cid = str(raw_cam)
        if cid and cid not in seen:
            seen.add(cid)
            cams.append(cid)
    for shot in multicam_plan.get("shots") or []:
        if isinstance(shot, Mapping):
            cid = str(shot.get("camera_id") or "")
            if cid and cid not in seen:
                seen.add(cid)
                cams.append(cid)
    return cams or ["cam_a", "cam_b", "cam_c"]


def _parse_srt_ms(h: str, m: str, s: str, ms: str) -> int:
    ms_padded = ms.ljust(3, "0")[:3]
    return ((int(h) * 3600 + int(m) * 60 + int(s)) * 1000) + int(ms_padded)


def _load_srt_segments(srt_path: Path) -> list[dict[str, Any]]:
    """解析标准 SRT 字幕文件为对白分段列表。"""
    try:
        raw = srt_path.read_text(encoding="utf-8-sig")
    except OSError:
        return []
    blocks = re.split(r"\r?\n\s*\r?\n", raw.strip())
    segments: list[dict[str, Any]] = []
    for idx, block in enumerate(blocks):
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if len(lines) < 2:
            continue
        tc_line_idx = -1
        match = None
        for li, ln in enumerate(lines[:2]):
            m = _SRT_TIME_RE.search(ln)
            if m:
                tc_line_idx = li
                match = m
                break
        if match is None or tc_line_idx < 0:
            continue
        start_ms = _parse_srt_ms(match.group(1), match.group(2), match.group(3), match.group(4))
        end_ms = _parse_srt_ms(match.group(5), match.group(6), match.group(7), match.group(8))
        text = " ".join(lines[tc_line_idx + 1 :]).strip()
        if not text:
            continue
        segments.append(
            {
                "id": f"seg_{idx:04d}",
                "start_ms": start_ms,
                "end_ms": max(start_ms, end_ms),
                "text": text,
                "speaker_id": None,
            }
        )
    return segments


def _load_handoff_payload(handoff_path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(handoff_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _resolve_companion_paths(
    *,
    out_path: str | Path | None,
    handoff_path: str | Path | None,
    srt_path: str | Path | None,
    video_path: str | Path | None,
) -> tuple[Path | None, Path | None, Path | None]:
    """按显式参数优先、输出同目录自动探测兜底的原则解析伴随文件。"""
    base_dir = Path(out_path).expanduser().resolve().parent if out_path is not None else None

    resolved_handoff: Path | None = None
    if handoff_path is not None:
        cand = Path(handoff_path).expanduser().resolve()
        if cand.is_file():
            resolved_handoff = cand
    elif base_dir is not None:
        cand = base_dir / "handoff.json"
        if cand.is_file():
            resolved_handoff = cand

    handoff_data = _load_handoff_payload(resolved_handoff) if resolved_handoff else None
    handoff_dir = resolved_handoff.parent if resolved_handoff else base_dir
    edited_meta = handoff_data.get("edited") if isinstance(handoff_data, dict) else None
    if not isinstance(edited_meta, Mapping):
        edited_meta = {}

    resolved_srt: Path | None = None
    if srt_path is not None:
        cand = Path(srt_path).expanduser().resolve()
        if cand.is_file():
            resolved_srt = cand
    else:
        rel_srt = str(edited_meta.get("srt_rel_path") or "").strip()
        if rel_srt and handoff_dir is not None:
            cand = (handoff_dir / rel_srt).resolve()
            if cand.is_file():
                resolved_srt = cand
        if resolved_srt is None and base_dir is not None:
            cand = base_dir / "edited.srt"
            if cand.is_file():
                resolved_srt = cand

    resolved_video: Path | None = None
    if video_path is not None:
        cand = Path(video_path).expanduser().resolve()
        if cand.is_file():
            resolved_video = cand
    else:
        rel_vid = str(edited_meta.get("video_rel_path") or "").strip()
        if rel_vid and handoff_dir is not None:
            cand = (handoff_dir / rel_vid).resolve()
            if cand.is_file():
                resolved_video = cand
        if resolved_video is None and base_dir is not None:
            cand = base_dir / "edited.mp4"
            if cand.is_file():
                resolved_video = cand

    return resolved_handoff, resolved_srt, resolved_video


def _resolve_speaker_label(
    speaker_id: Any,
    speakers_by_id: Mapping[str, str],
    speaker_camera_map: Mapping[str, Any],
    primary_cam_id: str,
) -> tuple[str, int]:
    """返回 (说话人人话标签, 配色索引 0..5)。"""
    sid_str = "" if speaker_id is None else str(speaker_id).strip()
    mapped_cam = str(speaker_camera_map.get(sid_str) or primary_cam_id or "")

    # 配色索引：优先按说话人 ID，其次按机位特征保持一致
    color_idx = 0
    if sid_str.isdigit():
        color_idx = int(sid_str) % 6
    elif "host" in mapped_cam.lower() or mapped_cam.lower() == "cam_b":
        color_idx = 1
    elif "wide" in mapped_cam.lower() or mapped_cam.lower() == "cam_c":
        color_idx = 2
    elif sid_str:
        color_idx = sum(ord(ch) for ch in sid_str) % 6

    if sid_str and sid_str in speakers_by_id:
        return speakers_by_id[sid_str], color_idx

    low_cam = mapped_cam.lower()
    if "guest" in low_cam:
        return "嘉宾", color_idx
    if "host" in low_cam or "interviewer" in low_cam:
        return "主持人", color_idx
    if "wide" in low_cam or "master" in low_cam:
        return "双人同框", color_idx
    if sid_str.isdigit():
        return f"说话人 {int(sid_str) + 1}", color_idx
    if sid_str:
        return sid_str, color_idx
    return _human_camera_label(primary_cam_id), color_idx


def _align_dialogue_rows(
    raw_segments: list[dict[str, Any]],
    shot_meta_rows: list[dict[str, Any]],
    speakers_by_id: Mapping[str, str],
    speaker_camera_map: Mapping[str, Any],
    cameras: list[str],
) -> tuple[list[dict[str, Any]], bool]:
    """将对白字幕分段与多机位镜头区间按时间自动对齐。

    返回 (aligned_rows, has_transcript)。
    若无字幕/对白数据，自动降级为按镜头时段构造卡片，确保向后兼容不报错。
    """
    default_cam = cameras[0] if cameras else "cam_a"

    if not raw_segments:
        fallback_rows: list[dict[str, Any]] = []
        for row in shot_meta_rows:
            idx = row["idx"]
            cid = row["cid"]
            o_start = row["o_start"]
            o_end = row["o_end"]
            human_reason = _human_cut_reason(row["cut_type"], str(row["shot"].get("reason_text") or ""))
            spk_label, spk_idx = _resolve_speaker_label(None, speakers_by_id, speaker_camera_map, cid)
            fallback_rows.append(
                {
                    "id": str(row["shot"].get("shot_id") or f"shot_{idx:03d}"),
                    "index": idx,
                    "start_ms": o_start,
                    "end_ms": o_end,
                    "text": f"{human_reason}（{_fmt_tc_short(o_start)} – {_fmt_tc_short(o_end)}）",
                    "speaker_id": None,
                    "speaker_label": spk_label,
                    "speaker_idx": spk_idx,
                    "primary_shot_idx": idx,
                    "shot_indices": [idx],
                    "camera_id": cid,
                    "has_jumpcut": row["is_jumpcut"],
                    "has_redaction": bool(row["rz_hits"]),
                    "redaction_ids": list(row["rz_hits"]),
                    "locked_by_human": row["is_locked"],
                    "cut_reason_human": human_reason,
                    "kept": True,
                    "thumb_rel": None,
                }
            )
        return fallback_rows, False

    aligned: list[dict[str, Any]] = []
    for idx, seg in enumerate(raw_segments):
        s_start = max(0, int(seg.get("start_ms") or 0))
        s_end = max(s_start, int(seg.get("end_ms") or s_start))
        s_mid = (s_start + s_end) // 2

        best_shot_idx = 0
        best_overlap = -1
        overlapping_indices: list[int] = []
        dominant_indices: list[int] = []
        has_jumpcut = False
        rz_ids: list[str] = []

        for srow in shot_meta_rows:
            o_start = srow["o_start"]
            o_end = srow["o_end"]
            ov = max(0, min(s_end, o_end) - max(s_start, o_start))
            if ov > 0:
                overlapping_indices.append(srow["idx"])
                shot_mid = (o_start + o_end) // 2
                if s_start <= shot_mid <= s_end:
                    dominant_indices.append(srow["idx"])
                if srow["is_jumpcut"]:
                    has_jumpcut = True
                for zid in srow["rz_hits"]:
                    if zid not in rz_ids:
                        rz_ids.append(zid)
            if ov > best_overlap:
                best_overlap = ov
                best_shot_idx = srow["idx"]

        # 若没有正重叠，找时间中点最近的镜头
        if best_overlap <= 0 and shot_meta_rows:
            best_shot_idx = min(
                range(len(shot_meta_rows)),
                key=lambda i: abs(((shot_meta_rows[i]["o_start"] + shot_meta_rows[i]["o_end"]) // 2) - s_mid),
            )
            overlapping_indices = [best_shot_idx]

        target_shot_indices = dominant_indices if dominant_indices else [best_shot_idx]
        if best_shot_idx not in target_shot_indices and shot_meta_rows:
            target_shot_indices = [best_shot_idx] + target_shot_indices

        primary_row = shot_meta_rows[best_shot_idx] if shot_meta_rows else None
        primary_cam = primary_row["cid"] if primary_row else default_cam
        primary_locked = primary_row["is_locked"] if primary_row else False
        cut_reason = (
            _human_cut_reason(primary_row["cut_type"], str(primary_row["shot"].get("reason_text") or ""))
            if primary_row
            else "默认：谁说话切谁"
        )

        spk_label, spk_idx = _resolve_speaker_label(
            seg.get("speaker_id"),
            speakers_by_id,
            speaker_camera_map,
            primary_cam,
        )
        aligned.append(
            {
                "id": str(seg.get("id") or f"seg_{idx:04d}"),
                "index": idx,
                "start_ms": s_start,
                "end_ms": s_end,
                "text": str(seg.get("text") or "").strip(),
                "speaker_id": seg.get("speaker_id"),
                "speaker_label": spk_label,
                "speaker_idx": spk_idx,
                "primary_shot_idx": best_shot_idx if shot_meta_rows else -1,
                "shot_indices": target_shot_indices if shot_meta_rows else [],
                "camera_id": primary_cam,
                "has_jumpcut": has_jumpcut,
                "has_redaction": bool(rz_ids),
                "redaction_ids": rz_ids,
                "locked_by_human": primary_locked,
                "cut_reason_human": cut_reason,
                "kept": True,
                "thumb_rel": None,
            }
        )
    return aligned, True


def _extract_segment_thumbnails(
    video_path: Path,
    out_dir: Path,
    dialogue_rows: list[dict[str, Any]],
    *,
    thumb_width: int = 320,
) -> None:
    """使用系统 FFmpeg 快速抽取每段对白中点的轻量 JPEG 缩略图（纯 stdlib，遵守 Layer 1 零重依赖红线）。"""
    if not dialogue_rows or not video_path.is_file():
        return
    try:
        ffmpeg_bin = resolve_media_tool("ffmpeg")
    except Exception:
        return

    thumbs_dir = out_dir / "review_thumbs"
    try:
        thumbs_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return

    def _grab_one(item: tuple[int, dict[str, Any]]) -> tuple[int, str | None]:
        idx, row = item
        mid_ms = max(0, (int(row["start_ms"]) + int(row["end_ms"])) // 2)
        sec_str = f"{mid_ms / 1000.0:.3f}"
        fname = f"seg_{idx + 1:03d}.jpg"
        dst = thumbs_dir / fname
        cmd = [
            ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-ss",
            sec_str,
            "-i",
            str(video_path),
            "-frames:v",
            "1",
            "-vf",
            f"scale={int(thumb_width)}:-2",
            "-q:v",
            "5",
            str(dst),
        ]
        try:
            proc = subprocess.run(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=12,
                check=False,
            )
            if proc.returncode == 0 and dst.is_file() and dst.stat().st_size > 0:
                return idx, f"review_thumbs/{fname}"
        except (OSError, subprocess.SubprocessError):
            pass
        return idx, None

    workers = min(4, max(1, len(dialogue_rows)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for idx, rel_path in pool.map(_grab_one, enumerate(dialogue_rows)):
            if rel_path:
                dialogue_rows[idx]["thumb_rel"] = rel_path


def _relative_media_src(media_path: Path | None, out_path: str | Path | None) -> str | None:
    if media_path is None or not media_path.is_file():
        return None
    if out_path is not None:
        try:
            rel = os.path.relpath(media_path, Path(out_path).expanduser().resolve().parent)
            return rel.replace(os.sep, "/")
        except ValueError:
            pass
    return media_path.name


def render_multicam_review_html(
    multicam_plan: Mapping[str, Any],
    *,
    out_path: str | Path | None = None,
    title: str | None = None,
    handoff_path: str | Path | None = None,
    srt_path: str | Path | None = None,
    video_path: str | Path | None = None,
    extract_thumbs: bool = False,
    with_thumbnails: bool | None = None,
) -> str:
    """渲染单文件零 CDN 多机位创作者审片页；指定 `out_path` 时原子写盘。

    默认采用秒开紧凑纯文字 Paper Edit 优先模式（默认不批量抽帧、不展开缩略图）：
    - 单行紧凑展示：勾选留删 + 说话人徽标 + 时间码直跳 + 机位胶囊一键微调 + 清晰对白全文；
    - 按需截帧预览：仅当显式传入 `with_thumbnails=True` / `extract_thumbs=True` 或磁盘已有截帧时，
      才在行内展示「查看该镜截帧」折叠按钮（默认收起，点击展开）；
    - 底部折叠进阶抽屉：保留完整机位时间轴与逐镜锁定；
    - 导出 `overrides.json` 同时支持文字精剪回流与多机位导播回流。
    """

    project_id = str(multicam_plan.get("project_id") or "multicam")
    cut_name = str(multicam_plan.get("cut_name") or "main")
    page_title = title or f"多机位审片台 · {project_id}"
    duration_ms = max(1, int(multicam_plan.get("output_duration_ms") or 1))
    target_size = multicam_plan.get("target_size") or [1920, 1080]
    fps_num = int(multicam_plan.get("fps_num") or 25)
    fps_den = int(multicam_plan.get("fps_den") or 1)
    fps_display = f"{fps_num / max(1, fps_den):.3f}".rstrip("0").rstrip(".")
    package_mode = str(multicam_plan.get("package_mode") or "trusted-edit")

    shots = [dict(s) for s in (multicam_plan.get("shots") or []) if isinstance(s, Mapping)]
    redaction_zones = [
        dict(z) for z in (multicam_plan.get("redaction_zones") or []) if isinstance(z, Mapping)
    ]
    cameras = _collect_cameras(multicam_plan)
    cam_color_idx = {cid: idx % 6 for idx, cid in enumerate(cameras)}
    cam_labels = {cid: _human_camera_label(cid) for cid in cameras}
    speaker_camera_map = (
        dict(multicam_plan.get("speaker_camera_map") or {})
        if isinstance(multicam_plan.get("speaker_camera_map"), Mapping)
        else {}
    )

    # 自动探测伴随的 handoff.json / edited.srt / edited.mp4
    resolved_handoff, resolved_srt, resolved_video = _resolve_companion_paths(
        out_path=out_path,
        handoff_path=handoff_path,
        srt_path=srt_path,
        video_path=video_path,
    )
    handoff_data = _load_handoff_payload(resolved_handoff) if resolved_handoff else None

    speakers_by_id: dict[str, str] = {}
    raw_segments: list[dict[str, Any]] = []
    if isinstance(handoff_data, dict):
        for spk in handoff_data.get("speakers") or []:
            if isinstance(spk, Mapping):
                sid = str(spk.get("id") or "").strip()
                sname = str(spk.get("name") or spk.get("label") or "").strip()
                if sid and sname:
                    speakers_by_id[sid] = sname
        for seg in handoff_data.get("segments") or []:
            if isinstance(seg, Mapping) and str(seg.get("text") or "").strip():
                raw_segments.append(dict(seg))
    if not raw_segments and resolved_srt is not None:
        raw_segments = _load_srt_segments(resolved_srt)

    # 预计算镜头元数据与分布
    cam_durations: dict[str, int] = {cid: 0 for cid in cameras}
    jumpcut_count = 0
    locked_count = 0
    redaction_shot_count = 0
    shot_meta_rows: list[dict[str, Any]] = []

    for idx, shot in enumerate(shots):
        cid = str(shot.get("camera_id") or cameras[0])
        o_start = int(shot.get("output_start_ms") or 0)
        o_end = int(shot.get("output_end_ms") or o_start)
        dur = max(0, o_end - o_start)
        cam_durations[cid] = cam_durations.get(cid, 0) + dur
        cut_type = str(shot.get("cut_type") or "speaker")
        is_jumpcut = cut_type in _JUMPCUT_TYPES
        is_locked = bool(shot.get("locked_by_human", False))
        rz_hits = _shot_overlaps_redaction(shot, redaction_zones)
        if is_jumpcut:
            jumpcut_count += 1
        if is_locked:
            locked_count += 1
        if rz_hits:
            redaction_shot_count += 1
        shot_meta_rows.append(
            {
                "idx": idx,
                "shot": shot,
                "cid": cid,
                "o_start": o_start,
                "o_end": o_end,
                "dur": dur,
                "cut_type": cut_type,
                "is_jumpcut": is_jumpcut,
                "is_locked": is_locked,
                "rz_hits": rz_hits,
            }
        )

    dialogue_rows, has_transcript = _align_dialogue_rows(
        raw_segments,
        shot_meta_rows,
        speakers_by_id,
        speaker_camera_map,
        cameras,
    )

    # 默认不批量提取缩略图（秒开紧凑模式）；仅当显式开启 with_thumbnails / extract_thumbs 时抽帧，
    # 否则若磁盘上已存在历史 review_thumbs/seg_XXX.jpg 则按需挂载折叠预览位。
    should_extract_thumbs = bool(with_thumbnails) if with_thumbnails is not None else bool(extract_thumbs)
    if should_extract_thumbs and resolved_video is not None and out_path is not None:
        _extract_segment_thumbnails(
            resolved_video,
            Path(out_path).expanduser().resolve().parent,
            dialogue_rows,
        )
    elif out_path is not None:
        existing_thumbs_dir = Path(out_path).expanduser().resolve().parent / "review_thumbs"
        if existing_thumbs_dir.is_dir():
            for idx, row in enumerate(dialogue_rows):
                fname = f"seg_{idx + 1:03d}.jpg"
                cand_thumb = existing_thumbs_dir / fname
                try:
                    if cand_thumb.is_file() and cand_thumb.stat().st_size > 0:
                        row["thumb_rel"] = f"review_thumbs/{fname}"
                except OSError:
                    pass

    has_any_thumbs = any(bool(r.get("thumb_rel")) for r in dialogue_rows)

    video_rel_src = _relative_media_src(resolved_video, out_path)
    pending_redactions = [z for z in redaction_zones if str(z.get("status") or "").lower() == "pending"]

    # 顶部机位占比分布条
    dist_segments_html: list[str] = []
    dist_legend_html: list[str] = []
    for cid in cameras:
        ms = cam_durations.get(cid, 0)
        pct = (ms / float(duration_ms)) * 100.0
        cidx = cam_color_idx[cid]
        label = cam_labels[cid]
        dist_segments_html.append(
            f'<div class="dist-seg" data-cam="{html.escape(cid, quote=True)}" '
            f'data-speaker-idx="{cidx}" style="width:{pct:.2f}%" '
            f'title="{html.escape(label, quote=True)} ({html.escape(cid, quote=True)}): '
            f'{_fmt_tc_short(ms)} ({pct:.1f}%)"></div>'
        )
        dist_legend_html.append(
            f'<span class="legend-item" data-speaker-idx="{cidx}">'
            f'<i class="legend-dot"></i>'
            f'<strong>{html.escape(label)}</strong> '
            f'<span class="tc">{pct:.0f}%</span>'
            f"</span>"
        )

    # 主区：紧凑纯文字 Paper Edit 优先行（默认无缩略图占位，按需折叠查看截帧）
    dialogue_rows_html: list[str] = []
    hint_row_count = 0
    for row in dialogue_rows:
        ridx = row["index"]
        seg_id = row["id"]
        s_start = row["start_ms"]
        s_end = row["end_ms"]
        cid = row["camera_id"]
        cidx = cam_color_idx.get(cid, 0)
        spk_label = row["speaker_label"]
        spk_idx = row["speaker_idx"]
        human_cam = cam_labels.get(cid, _human_camera_label(cid))
        has_hint = bool(row["has_jumpcut"] or row["has_redaction"])
        if has_hint:
            hint_row_count += 1

        thumb_rel = row.get("thumb_rel")
        thumb_toggle_btn_html = ""
        thumb_drawer_html = ""
        if thumb_rel:
            thumb_toggle_btn_html = (
                f'<button type="button" class="thumb-toggle-btn" data-action="toggle-thumb" '
                f'data-row-idx="{ridx}" aria-expanded="false" '
                f'aria-controls="row-thumb-drawer-{ridx}" title="展开或收起该镜截帧">'
                f'{svg_icon("eye", size=12)} <span class="thumb-toggle-text">查看该镜截帧</span></button>'
            )
            thumb_drawer_html = (
                f'  <div class="row-thumb-drawer is-collapsed" id="row-thumb-drawer-{ridx}" hidden>'
                f'    <div class="frame-box">'
                f'      <button type="button" class="frame-trigger" data-action="seek-row" '
                f'data-row-idx="{ridx}" title="点击跳转到 {_fmt_tc_short(s_start)} 播放">'
                f'        <img class="frame-img" src="{html.escape(thumb_rel, quote=True)}" '
                f'alt="{html.escape(human_cam, quote=True)} {_fmt_tc_short(s_start)}" loading="lazy">'
                f'        <span class="frame-play-overlay" aria-hidden="true">{svg_icon("play", size=18)}</span>'
                f'        <span class="frame-tc-chip tc">{_fmt_tc_short(s_start)}</span>'
                f"      </button>"
                f'      <button type="button" class="frame-zoom-btn" data-action="zoom-thumb" '
                f'data-row-idx="{ridx}" title="放大查看实拍画面" aria-label="放大查看实拍画面">'
                f'{svg_icon("eye", size=13)}</button>'
                f"    </div>"
                f"  </div>"
            )

        # 仅展示本片真实存在的机位药丸按钮（行内紧凑一键微调）
        cam_pills_html = "".join(
            f'<button type="button" class="cam-pill{" is-selected" if cam_opt == cid else ""}" '
            f'data-action="set-row-cam" data-row-idx="{ridx}" '
            f'data-cam="{html.escape(cam_opt, quote=True)}" '
            f'data-speaker-idx="{cam_color_idx.get(cam_opt, 0)}" '
            f'title="切换为 {html.escape(cam_labels.get(cam_opt, cam_opt), quote=True)} ({html.escape(cam_opt, quote=True)})">'
            f'{html.escape(cam_labels.get(cam_opt, cam_opt))}</button>'
            for cam_opt in cameras
        )

        hint_badges: list[str] = []
        if row["has_jumpcut"]:
            hint_badges.append(
                '<span class="hint-pill hint-jumpcut" title="这里做了同人跳切过渡，避免画面生硬跳动">跳切过渡</span>'
            )
        if row["has_redaction"]:
            hint_badges.append(
                '<span class="hint-pill hint-redaction" title="此段包含需确认的隐私或脱敏内容">需确认隐私</span>'
            )

        dialogue_rows_html.append(
            f'<article class="dialogue-row" id="dialogue-row-{ridx}" '
            f'data-row-idx="{ridx}" data-seg-id="{html.escape(seg_id, quote=True)}" '
            f'data-start-ms="{s_start}" data-end-ms="{s_end}" '
            f'data-cam="{html.escape(cid, quote=True)}" '
            f'data-kept="1" data-hint="{"1" if has_hint else "0"}" '
            f'data-has-thumb="{"1" if thumb_rel else "0"}">'
            f'  <div class="row-meta">'
            f'    <label class="keep-toggle" title="勾选保留，取消则删除该句">'
            f'      <input type="checkbox" class="keep-checkbox" data-action="toggle-keep" '
            f'data-row-idx="{ridx}" checked>'
            f'      <span class="keep-pill">保留</span>'
            f"    </label>"
            f'    <span class="spk-badge" data-speaker-idx="{spk_idx}">'
            f'      <i class="spk-dot"></i>{html.escape(spk_label)}'
            f"    </span>"
            f'    <button type="button" class="tc-jump-btn tc" data-action="seek-row" '
            f'data-row-idx="{ridx}" title="点击从此处开始播放">'
            f'{svg_icon("play", size=11)} {_fmt_tc_short(s_start)} – {_fmt_tc_short(s_end)}</button>'
            f'    <span class="cam-current-label" data-speaker-idx="{cidx}">'
            f'<i class="spk-dot"></i>'
            f'<strong class="cam-human-name">{html.escape(human_cam)}</strong>'
            f'<span class="cam-raw-id tc"> · {html.escape(cid)}</span>'
            f"</span>"
            f'    <div class="cam-pill-group" role="group" aria-label="选择画面机位">{cam_pills_html}</div>'
            f'    <span class="hint-group">{"".join(hint_badges)}</span>'
            f"    {thumb_toggle_btn_html}"
            f'    <span class="row-num tc">#{ridx + 1:02d}</span>'
            f"  </div>"
            f'  <p class="dialogue-text" data-action="seek-row" data-row-idx="{ridx}" '
            f'title="点击跳转播放此句">{html.escape(row["text"])}</p>'
            f"{thumb_drawer_html}"
            f"</article>"
        )

    # 底部折叠进阶区：保留完整 29 镜底层切镜时间轴与逐镜锁定（兼顾专业核查与既有单测兼容）
    timeline_blocks_html: list[str] = []
    shot_cards_html: list[str] = []
    for row in shot_meta_rows:
        idx = row["idx"]
        shot = row["shot"]
        cid = row["cid"]
        cidx = cam_color_idx.get(cid, 0)
        o_start = row["o_start"]
        o_end = row["o_end"]
        dur = row["dur"]
        width_pct = max(0.8, (dur / float(duration_ms)) * 100.0)
        shot_id = str(shot.get("shot_id") or f"shot_{idx:03d}")
        cut_type = row["cut_type"]
        sync_mode = str(shot.get("sync_mode") or "locked")
        reason_text = _human_cut_reason(cut_type, str(shot.get("reason_text") or shot.get("reason") or ""))
        rz_hits = row["rz_hits"]
        is_jumpcut = row["is_jumpcut"]
        is_locked = row["is_locked"]

        tl_classes = ["tl-seg"]
        if is_jumpcut:
            tl_classes.append("is-jumpcut")
        if rz_hits:
            tl_classes.append("has-redaction")
        if is_locked:
            tl_classes.append("is-locked")

        timeline_blocks_html.append(
            f'<button type="button" class="{" ".join(tl_classes)}" '
            f'data-shot-idx="{idx}" data-speaker-idx="{cidx}" style="width:{width_pct:.3f}%" '
            f'title="{html.escape(shot_id, quote=True)} · {html.escape(cam_labels.get(cid, cid), quote=True)} '
            f'({_fmt_tc(o_start)}–{_fmt_tc(o_end)})">'
            f'<span class="tl-label">{html.escape(cam_labels.get(cid, cid))}</span>'
            f"</button>"
        )

        cam_buttons_html = "".join(
            f'<button type="button" class="btn btn-sm cam-btn{" is-selected" if cam_opt == cid else ""}" '
            f'data-action="set-cam" data-shot-idx="{idx}" data-cam="{html.escape(cam_opt, quote=True)}" '
            f'data-speaker-idx="{cam_color_idx.get(cam_opt, 0)}">'
            f'{html.escape(cam_labels.get(cam_opt, cam_opt))} ({html.escape(cam_opt)})</button>'
            for cam_opt in cameras
        )
        badges_html: list[str] = [
            f'<span class="badge cam-badge" data-speaker-idx="{cidx}">'
            f'{html.escape(cam_labels.get(cid, cid))} · {html.escape(cid)}</span>',
            f'<span class="badge{" badge-accent" if is_jumpcut else ""}">{html.escape(cut_type)}</span>',
            f'<span class="badge">{html.escape(sync_mode)}</span>',
        ]
        if rz_hits:
            badges_html.append(
                f'<span class="badge badge-danger">脱敏预警: {html.escape(", ".join(rz_hits))}</span>'
            )
        if is_locked:
            badges_html.append('<span class="badge badge-ok">已锁定</span>')

        shot_cards_html.append(
            f'<article class="shot-card{" is-locked" if is_locked else ""}{" has-redaction" if rz_hits else ""}" '
            f'id="shot-card-{idx}" data-shot-idx="{idx}" data-cam="{html.escape(cid, quote=True)}" '
            f'data-jumpcut="{"1" if is_jumpcut else "0"}" '
            f'data-redaction="{"1" if rz_hits else "0"}" '
            f'data-locked="{"1" if is_locked else "0"}" '
            f'data-speaker-idx="{cidx}">'
            f'  <div class="shot-head">'
            f'    <div class="shot-id-group">'
            f'      <span class="shot-num tc">#{idx + 1:02d}</span>'
            f'      <strong class="shot-id tc">{html.escape(shot_id)}</strong>'
            f'      <span class="shot-tc tc">{_fmt_tc(o_start)} – {_fmt_tc(o_end)}</span>'
            f'      <span class="shot-ms tc">({dur / 1000.0:.2f}s)</span>'
            f"    </div>"
            f'    <div class="shot-badges">{"".join(badges_html)}</div>'
            f"  </div>"
            f'  <p class="shot-reason">{html.escape(reason_text)}</p>'
            f'  <div class="shot-controls">'
            f'    <div class="cam-btn-group" role="group" aria-label="切换机位">{cam_buttons_html}</div>'
            f'    <button type="button" class="btn btn-sm lock-btn{" btn-ok" if is_locked else ""}" '
            f'data-action="toggle-lock" data-shot-idx="{idx}">'
            f'{svg_icon("lock", size=13)} '
            f'<span class="lock-text">{"已锁定" if is_locked else "锁定镜头"}</span>'
            f"</button>"
            f"  </div>"
            f"</article>"
        )

    redaction_panel_html = ""
    if redaction_zones:
        rz_items: list[str] = []
        for rz in redaction_zones:
            zid = str(rz.get("zone_id") or "zone")
            st = str(rz.get("status") or "pending")
            act = str(rz.get("action") or "review")
            rs = int(rz.get("session_start_ms") or 0)
            re_ = int(rz.get("session_end_ms") or 0)
            reason = str(rz.get("reason") or "")
            badge_cls = "badge-danger" if st == "pending" else ("badge-warn" if st == "confirmed" else "badge")
            rz_items.append(
                f'<div class="rz-row">'
                f'  <span class="badge {badge_cls}">{html.escape(st)}</span>'
                f'  <strong class="tc">{html.escape(zid)}</strong>'
                f'  <span class="tc">{_fmt_tc(rs)} – {_fmt_tc(re_)}</span>'
                f'  <span class="badge">{html.escape(act)}</span>'
                f'  <span class="rz-reason">{html.escape(reason)}</span>'
                f"</div>"
            )
        redaction_panel_html = (
            '<section class="panel redaction-panel" aria-label="脱敏预警区">'
            f'  <div class="panel-title">{svg_icon("shield-alert", size=16)} '
            f"<span>隐私与脱敏提醒（共 {len(redaction_zones)} 处，待确认 {len(pending_redactions)} 处）</span></div>"
            f'  <div class="rz-list">{"".join(rz_items)}</div>'
            "</section>"
        )

    video_dock_html = ""
    if video_rel_src:
        video_dock_html = (
            '<section class="video-dock" id="mc-video-dock" aria-label="同步预览播放器">'
            '  <div class="video-stage">'
            f'    <video id="mc-video-player" class="mc-video" src="{html.escape(video_rel_src, quote=True)}" '
            'controls preload="metadata" playsinline></video>'
            "  </div>"
            '  <div class="video-now-playing">'
            '    <div class="now-playing-kicker">正在播放</div>'
            '    <div class="now-playing-meta">'
            '      <span id="np-speaker" class="spk-badge" data-speaker-idx="0">'
            '<i class="spk-dot"></i>点击下方任意对白或画面即可跳转播放</span>'
            '      <span id="np-camera" class="badge tc"></span>'
            '      <span id="np-tc" class="tc" style="color:var(--ink-3);font-size:var(--text-xs)"></span>'
            "    </div>"
            '    <p id="np-text" class="now-playing-text">点按左侧对白或右侧实拍截图，播放器会自动跳到该句起点并高亮同步。</p>'
            "  </div>"
            "</section>"
        )

    no_transcript_notice = ""
    if not has_transcript:
        no_transcript_notice = (
            '<div class="soft-notice">'
            f'{svg_icon("alert-triangle", size=14)} '
            "<span>当前目录未检测到字幕文件（handoff.json / edited.srt），已按镜头时段展示；"
            "放入字幕后重新生成即可开启对白文字稿对照审片。</span>"
            "</div>"
        )

    base_plan_sha256 = str(
        multicam_plan.get("plan_sha256")
        or canonical_sha256(
            {k: v for k, v in multicam_plan.items() if k != "plan_sha256"},
            strip_volatile=True,
        )
    )
    overrides_meta = {
        "schema_version": "talkcut.multicam_overrides/v1",
        "project_id": project_id,
        "cut_name": cut_name,
        "base_plan_sha256": base_plan_sha256,
        "base_edit_sha256": str(multicam_plan.get("edit_sha256") or ""),
        "base_plan_revision": int(multicam_plan.get("plan_revision") or multicam_plan.get("revision") or 1),
    }

    segments_client_payload = [
        {
            "id": r["id"],
            "index": r["index"],
            "start_ms": r["start_ms"],
            "end_ms": r["end_ms"],
            "text": r["text"],
            "speaker_label": r["speaker_label"],
            "speaker_idx": r["speaker_idx"],
            "primary_shot_idx": r["primary_shot_idx"],
            "shot_indices": r["shot_indices"],
            "camera_id": r["camera_id"],
            "kept": True,
            "has_jumpcut": r["has_jumpcut"],
            "has_redaction": r["has_redaction"],
            "thumb_rel": r["thumb_rel"],
        }
        for r in dialogue_rows
    ]

    safe_plan_json = json.dumps(dict(multicam_plan), ensure_ascii=False).replace("</", "<\\/")
    safe_cameras_json = json.dumps(cameras, ensure_ascii=False).replace("</", "<\\/")
    safe_cam_labels_json = json.dumps(cam_labels, ensure_ascii=False).replace("</", "<\\/")
    safe_meta_json = json.dumps(overrides_meta, ensure_ascii=False).replace("</", "<\\/")
    safe_segments_json = json.dumps(segments_client_payload, ensure_ascii=False).replace("</", "<\\/")

    kept_total_ms = sum(max(0, int(r["end_ms"]) - int(r["start_ms"])) for r in dialogue_rows) if has_transcript else duration_ms
    if kept_total_ms <= 0:
        kept_total_ms = duration_ms

    page_css = """
<style data-source="multicam-review">
body {
  background: var(--surface-1);
  color: var(--ink-1);
}
.mc-sticky-top {
  position: sticky;
  top: 0;
  z-index: var(--z-sticky);
  background: var(--surface-glass);
  backdrop-filter: blur(12px);
  -webkit-backdrop-filter: blur(12px);
  border-bottom: 1px solid var(--border-default);
}
.mc-sticky-inner {
  max-width: 1240px;
  margin: 0 auto;
  padding: var(--sp-3) var(--sp-5);
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
}
.mc-brand-col {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 180px;
}
.mc-title {
  margin: 0;
  font-size: var(--text-lg);
  line-height: var(--leading-tight);
  letter-spacing: -0.01em;
}
.mc-sub {
  font-size: var(--text-xs);
  color: var(--ink-3);
  display: flex;
  align-items: center;
  gap: var(--sp-2);
}
.mc-stats-col {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--sp-4);
  flex: 1;
  justify-content: center;
}
.duration-readout {
  display: inline-flex;
  align-items: baseline;
  gap: 6px;
  padding: 5px 12px;
  border-radius: var(--r-pill);
  background: var(--surface-2);
  border: 1px solid var(--border-default);
  font-size: var(--text-sm);
}
.duration-readout strong {
  color: var(--ok);
  font-size: var(--text-base);
}
.duration-readout .dur-sep {
  color: var(--ink-3);
}
.deleted-pill {
  font-size: var(--text-xs);
  color: var(--ink-3);
  padding: 3px 9px;
  border-radius: var(--r-pill);
  background: var(--surface-3);
}
.deleted-pill.has-deleted {
  color: var(--danger);
  background: var(--danger-soft);
}
.mini-dist-wrap {
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 190px;
  max-width: 280px;
}
.dist-bar {
  display: flex;
  height: 8px;
  border-radius: var(--r-pill);
  overflow: hidden;
  background: var(--surface-0);
  border: 1px solid var(--border-subtle);
}
.dist-seg {
  height: 100%;
  background: var(--spk-color, var(--accent));
  transition: width var(--dur-med) var(--ease-out);
}
.dist-legend {
  display: flex;
  flex-wrap: wrap;
  gap: var(--sp-3);
  font-size: var(--text-xs);
  color: var(--ink-2);
}
.legend-item {
  display: inline-flex;
  align-items: center;
  gap: 5px;
}
.legend-dot,
.spk-dot {
  display: inline-block;
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--spk-color, var(--accent));
  flex-shrink: 0;
}
.mc-actions {
  display: flex;
  flex-wrap: wrap;
  gap: var(--sp-2);
  align-items: center;
}
.mc-shell {
  max-width: 1240px;
  margin: 0 auto;
  padding: var(--sp-5) var(--sp-5) var(--sp-10);
}
.video-dock {
  display: grid;
  grid-template-columns: minmax(280px, 380px) 1fr;
  gap: var(--sp-5);
  align-items: center;
  background: var(--surface-2);
  border: 1px solid var(--border-default);
  border-radius: var(--r-md);
  padding: var(--sp-3) var(--sp-4);
  margin-bottom: var(--sp-5);
  box-shadow: var(--shadow-sm);
}
.video-dock.is-collapsed {
  display: none;
}
.video-stage {
  background: #0d0c0b;
  border-radius: var(--r-sm);
  overflow: hidden;
  aspect-ratio: 16 / 9;
  display: flex;
  align-items: center;
  justify-content: center;
}
.mc-video {
  width: 100%;
  height: 100%;
  display: block;
  object-fit: contain;
}
.video-now-playing {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  min-width: 0;
}
.now-playing-kicker {
  font-size: var(--text-xs);
  text-transform: uppercase;
  letter-spacing: 0.06em;
  color: var(--ink-3);
  font-weight: 600;
}
.now-playing-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--sp-2);
}
.now-playing-text {
  margin: 0;
  font-size: var(--text-editorial);
  line-height: 1.65;
  color: var(--ink-1);
}
.soft-notice {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  padding: var(--sp-3) var(--sp-4);
  margin-bottom: var(--sp-4);
  border-radius: var(--r-md);
  background: var(--warn-soft);
  border: 1px solid var(--warn-border);
  color: var(--ink-1);
  font-size: var(--text-sm);
}
.script-toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
  margin-bottom: var(--sp-3);
}
.filter-group {
  display: flex;
  flex-wrap: wrap;
  gap: var(--sp-2);
  align-items: center;
}
.row-filter-btn.is-active,
.filter-btn.is-active {
  background: var(--accent-soft-strong);
  border-color: var(--accent-border);
  color: var(--accent);
  font-weight: 600;
}
.dialogue-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.dialogue-row {
  display: flex;
  flex-direction: column;
  gap: 6px;
  background: var(--surface-2);
  border: 1px solid var(--border-default);
  border-radius: var(--r-md);
  padding: 10px 14px;
  box-shadow: var(--inner-sheen);
  transition: border-color var(--dur-fast), background-color var(--dur-fast), opacity var(--dur-fast);
}
.dialogue-row:hover {
  border-color: var(--border-strong);
}
.dialogue-row.is-playing {
  border-color: var(--accent);
  box-shadow: 0 0 0 2px var(--accent-soft-strong);
}
.dialogue-row.is-deleted {
  background: var(--surface-3);
  opacity: 0.62;
}
.dialogue-row.is-deleted .dialogue-text {
  text-decoration: line-through;
  color: var(--ink-4);
}
.dialogue-row.is-hidden {
  display: none;
}
.row-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px 8px;
}
.row-thumb-drawer {
  margin-top: 4px;
  padding-top: 8px;
  border-top: 1px dashed var(--border-subtle);
  max-width: 320px;
}
.row-thumb-drawer.is-collapsed {
  display: none;
}
.thumb-toggle-btn {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  border: 1px solid var(--border-default);
  background: var(--surface-1);
  color: var(--ink-2);
  font-size: 11px;
  padding: 2px 8px;
  border-radius: var(--r-pill);
  cursor: pointer;
  transition: color var(--dur-fast), border-color var(--dur-fast), background var(--dur-fast);
}
.thumb-toggle-btn:hover,
.thumb-toggle-btn[aria-expanded="true"] {
  color: var(--accent);
  border-color: var(--accent-border);
  background: var(--accent-soft);
}
.keep-toggle {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  cursor: pointer;
  user-select: none;
}
.keep-checkbox {
  width: 16px;
  height: 16px;
  accent-color: var(--ok);
  cursor: pointer;
}
.keep-pill {
  font-size: var(--text-xs);
  font-weight: 600;
  padding: 2px 8px;
  border-radius: var(--r-pill);
  background: var(--ok-soft);
  color: var(--ok);
  border: 1px solid var(--ok-border);
}
.dialogue-row.is-deleted .keep-pill {
  background: var(--danger-soft);
  color: var(--danger);
  border-color: var(--danger-border);
}
.spk-badge {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: var(--text-xs);
  font-weight: 600;
  padding: 2px 10px;
  border-radius: var(--r-pill);
  background: var(--surface-3);
  color: var(--ink-1);
  border: 1px solid var(--border-default);
}
.tc-jump-btn {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  border: 1px solid var(--border-subtle);
  background: transparent;
  color: var(--ink-3);
  font-size: var(--text-xs);
  padding: 2px 8px;
  border-radius: var(--r-pill);
  cursor: pointer;
  transition: color var(--dur-fast), border-color var(--dur-fast), background var(--dur-fast);
}
.tc-jump-btn:hover {
  color: var(--accent);
  border-color: var(--accent-border);
  background: var(--accent-soft);
}
.row-num {
  margin-left: auto;
  font-size: var(--text-xs);
  color: var(--ink-3);
}
.dialogue-text {
  margin: 0;
  font-size: var(--text-base, 15px);
  line-height: 1.55;
  color: var(--ink-1);
  cursor: pointer;
  word-break: break-word;
}
.row-visual {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  padding-left: var(--sp-4);
  border-left: 1px solid var(--border-subtle);
}
.frame-box {
  position: relative;
  border-radius: var(--r-sm);
  overflow: hidden;
  background: var(--surface-0);
  border: 1px solid var(--border-default);
  aspect-ratio: 16 / 9;
}
.frame-trigger {
  position: relative;
  display: block;
  width: 100%;
  height: 100%;
  padding: 0;
  border: 0;
  background: transparent;
  cursor: pointer;
}
.frame-img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
  transition: transform var(--dur-med) var(--ease-out);
}
.frame-trigger:hover .frame-img {
  transform: scale(1.02);
}
.frame-play-overlay {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  background: rgba(20, 18, 16, 0.28);
  color: #fffdf8;
  opacity: 0;
  transition: opacity var(--dur-fast);
}
.frame-trigger:hover .frame-play-overlay {
  opacity: 1;
}
.frame-tc-chip {
  position: absolute;
  left: 8px;
  bottom: 8px;
  padding: 2px 6px;
  border-radius: var(--r-xs);
  background: rgba(18, 16, 14, 0.72);
  color: #f6f3ec;
  font-size: 11px;
}
.frame-zoom-btn {
  position: absolute;
  right: 8px;
  bottom: 8px;
  width: 26px;
  height: 26px;
  border-radius: 50%;
  border: 0;
  background: rgba(18, 16, 14, 0.72);
  color: #f6f3ec;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
}
.frame-zoom-btn:hover {
  background: var(--accent);
  color: var(--ink-on-accent);
}
.frame-placeholder {
  width: 100%;
  height: 100%;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 4px;
  color: var(--ink-3);
  background: linear-gradient(135deg, var(--surface-3), var(--surface-0));
}
.frame-ph-label {
  font-size: var(--text-sm);
  font-weight: 600;
  color: var(--ink-2);
}
.frame-ph-tc {
  font-size: var(--text-xs);
  color: var(--ink-3);
}
.cam-caption-line {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-2);
  font-size: var(--text-xs);
}
.cam-current-label {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  color: var(--ink-1);
}
.cam-raw-id {
  color: var(--ink-3);
}
.hint-group {
  display: inline-flex;
  gap: 4px;
}
.hint-pill {
  font-size: 11px;
  padding: 1px 7px;
  border-radius: var(--r-pill);
  font-weight: 500;
}
.hint-jumpcut {
  background: var(--accent-soft);
  color: var(--accent);
  border: 1px solid var(--accent-border);
}
.hint-redaction {
  background: var(--danger-soft);
  color: var(--danger);
  border: 1px solid var(--danger-border);
}
.cam-pill-group {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.cam-pill {
  border: 1px solid var(--border-default);
  background: var(--surface-1);
  color: var(--ink-2);
  font-size: var(--text-xs);
  padding: 4px 10px;
  border-radius: var(--r-pill);
  cursor: pointer;
  transition: all var(--dur-fast);
}
.cam-pill:hover {
  border-color: var(--border-strong);
  color: var(--ink-1);
}
.cam-pill.is-selected {
  background: var(--spk-color, var(--accent));
  border-color: var(--spk-color, var(--accent));
  color: var(--ink-on-accent);
  font-weight: 600;
}

/* 底部折叠进阶区 */
.advanced-drawer {
  margin-top: var(--sp-8);
  background: var(--surface-2);
  border: 1px solid var(--border-default);
  border-radius: var(--r-md);
  padding: var(--sp-3) var(--sp-4);
}
.advanced-summary {
  cursor: pointer;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-2);
  font-size: var(--text-sm);
  font-weight: 600;
  color: var(--ink-2);
  list-style: none;
}
.advanced-summary::-webkit-details-marker {
  display: none;
}
.advanced-body {
  margin-top: var(--sp-4);
  padding-top: var(--sp-4);
  border-top: 1px solid var(--border-subtle);
}
.adv-meta-row {
  display: flex;
  flex-wrap: wrap;
  gap: var(--sp-2);
  margin-bottom: var(--sp-4);
}
.panel {
  background: var(--surface-1);
  border: 1px solid var(--border-default);
  border-radius: var(--r-md);
  padding: var(--sp-3) var(--sp-4);
  margin-bottom: var(--sp-4);
}
.panel-title {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  font-size: var(--text-sm);
  font-weight: 600;
  color: var(--ink-2);
  margin-bottom: var(--sp-3);
}
.timeline-strip {
  display: flex;
  align-items: stretch;
  gap: 2px;
  min-height: 40px;
  padding: 4px;
  background: var(--surface-0);
  border: 1px solid var(--border-default);
  border-radius: var(--r-sm);
  overflow-x: auto;
}
.tl-seg {
  position: relative;
  min-width: 10px;
  border: 0;
  border-radius: var(--r-xs);
  background: var(--spk-color, var(--accent));
  color: var(--ink-on-accent);
  font-size: 10px;
  font-weight: 600;
  padding: 2px 4px;
  cursor: pointer;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  opacity: 0.9;
}
.tl-seg:hover, .tl-seg.is-selected {
  opacity: 1;
  outline: 2px solid var(--ink-1);
  z-index: 2;
}
.tl-seg.has-redaction {
  box-shadow: inset 0 0 0 2px var(--danger);
}
.tl-seg.is-locked::after {
  content: "";
  position: absolute;
  top: 3px;
  right: 3px;
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--ink-1);
}
.redaction-panel {
  border-color: var(--danger-border);
  background: var(--danger-soft);
}
.rz-list {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
}
.rz-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--sp-2);
  font-size: var(--text-sm);
}
.filter-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
  margin: var(--sp-3) 0;
}
.shots-list {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
}
.shot-card {
  background: var(--surface-2);
  border: 1px solid var(--border-default);
  border-left: 4px solid var(--spk-color, var(--accent));
  border-radius: var(--r-md);
  padding: var(--sp-3) var(--sp-4);
}
.shot-card.is-hidden {
  display: none;
}
.shot-card.is-highlight {
  outline: 2px solid var(--accent);
}
.shot-card.has-redaction {
  border-color: var(--danger-border);
  border-left-color: var(--danger);
}
.shot-head, .shot-id-group, .shot-badges, .shot-controls, .cam-btn-group {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--sp-2);
}
.shot-head, .shot-controls {
  justify-content: space-between;
}
.shot-reason {
  margin: var(--sp-2) 0;
  color: var(--ink-2);
  font-size: var(--text-sm);
}
.cam-btn.is-selected {
  background: var(--spk-color, var(--accent));
  border-color: var(--spk-color, var(--accent));
  color: var(--ink-on-accent);
  font-weight: 600;
}
.lightbox-modal {
  position: fixed;
  inset: 0;
  z-index: var(--z-lightbox);
  background: var(--backdrop-scrim);
  display: none;
  align-items: center;
  justify-content: center;
  padding: var(--sp-6);
}
.lightbox-modal.is-open {
  display: flex;
}
.lightbox-card {
  background: var(--surface-2);
  border: 1px solid var(--border-strong);
  border-radius: var(--r-lg);
  padding: var(--sp-4);
  max-width: 780px;
  width: 100%;
  box-shadow: var(--shadow-lg);
}
.lightbox-card img {
  width: 100%;
  border-radius: var(--r-sm);
  display: block;
}
.lightbox-caption {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-top: var(--sp-3);
  font-size: var(--text-sm);
  color: var(--ink-2);
}
.status-toast {
  position: fixed;
  right: var(--sp-5);
  bottom: var(--sp-5);
  z-index: var(--z-toast);
  padding: var(--sp-2) var(--sp-4);
  border-radius: var(--r-pill);
  background: var(--surface-2);
  border: 1px solid var(--accent-border);
  color: var(--ink-1);
  font-size: var(--text-sm);
  box-shadow: var(--shadow-md);
  opacity: 0;
  pointer-events: none;
  transition: opacity var(--dur-med);
}
.status-toast.is-visible {
  opacity: 1;
}
@media (max-width: 860px) {
  .video-dock,
  .dialogue-row {
    grid-template-columns: 1fr;
  }
  .row-visual {
    padding-left: 0;
    padding-top: var(--sp-3);
    border-left: 0;
    border-top: 1px solid var(--border-subtle);
  }
}
</style>
"""

    page_js = """
<script>
(function () {
  var planEl = document.getElementById("multicam-plan-data");
  var camsEl = document.getElementById("multicam-cameras-data");
  var metaEl = document.getElementById("multicam-meta-data");
  var segsEl = document.getElementById("multicam-segments-data");
  var labelsEl = document.getElementById("multicam-cam-labels-data");
  if (!planEl || !camsEl) return;

  var plan = JSON.parse(planEl.textContent || "{}");
  var cameras = JSON.parse(camsEl.textContent || "[]");
  var meta = metaEl ? JSON.parse(metaEl.textContent || "{}") : {};
  var segments = segsEl ? JSON.parse(segsEl.textContent || "[]") : [];
  var camLabels = labelsEl ? JSON.parse(labelsEl.textContent || "{}") : {};

  var initialShots = (plan.shots || []).map(function (s) {
    return {
      camera_id: String(s.camera_id || ""),
      locked_by_human: !!s.locked_by_human
    };
  });
  var activeShotFilter = "all";
  var activeRowFilter = "all";
  var activePlayingIdx = -1;
  var toastTimer = null;

  function camLabel(cid) {
    return camLabels[cid] || cid;
  }

  function camIndex(cid) {
    var idx = cameras.indexOf(cid);
    return idx >= 0 ? idx % 6 : 0;
  }

  function fmtTcShort(ms) {
    var totalS = Math.max(0, Math.round((ms || 0) / 1000));
    var secs = totalS % 60;
    var mins = Math.floor(totalS / 60) % 60;
    var hrs = Math.floor(totalS / 3600);
    function pad(n) { return String(n).padStart(2, "0"); }
    return hrs > 0 ? pad(hrs) + ":" + pad(mins) + ":" + pad(secs) : pad(mins) + ":" + pad(secs);
  }

  function mergeSpans(spans) {
    if (!spans.length) return [];
    var sorted = spans.slice().sort(function (a, b) { return a[0] - b[0]; });
    var merged = [sorted[0].slice()];
    for (var i = 1; i < sorted.length; i++) {
      var cur = sorted[i];
      var prev = merged[merged.length - 1];
      if (cur[0] <= prev[1] + 50) {
        if (cur[1] > prev[1]) prev[1] = cur[1];
      } else {
        merged.push(cur.slice());
      }
    }
    return merged;
  }

  function buildOverridesPayload() {
    var overrides = [];
    (plan.shots || []).forEach(function (s, idx) {
      var orig = initialShots[idx] || { camera_id: "", locked_by_human: false };
      var changed = (String(s.camera_id || "") !== orig.camera_id) || (!!s.locked_by_human !== orig.locked_by_human);
      if (changed || !!s.locked_by_human) {
        overrides.push({
          shot_id: String(s.shot_id || ("shot_" + idx)),
          output_start_ms: Number(s.output_start_ms || 0),
          output_end_ms: Number(s.output_end_ms || 0),
          camera_id: String(s.camera_id || ""),
          locked_by_human: !!s.locked_by_human
        });
      }
    });

    var keptIds = [];
    var deletedIds = [];
    var keptSpans = [];
    segments.forEach(function (seg) {
      if (seg.kept !== false) {
        keptIds.push(String(seg.id));
        if (Number(seg.end_ms || 0) > Number(seg.start_ms || 0)) {
          keptSpans.push([Number(seg.start_ms || 0), Number(seg.end_ms || 0)]);
        }
      } else {
        deletedIds.push(String(seg.id));
      }
    });

    return {
      schema_version: "talkcut.multicam_overrides/v1",
      project_id: String(meta.project_id || plan.project_id || ""),
      cut_name: String(meta.cut_name || plan.cut_name || ""),
      base_plan_sha256: String(meta.base_plan_sha256 || ""),
      base_edit_sha256: String(meta.base_edit_sha256 || plan.edit_sha256 || ""),
      base_plan_revision: Number(meta.base_plan_revision || plan.plan_revision || plan.revision || 1),
      overrides: overrides,
      kept_segment_ids: keptIds,
      deleted_segment_ids: deletedIds,
      keep_spans_ms: mergeSpans(keptSpans)
    };
  }
  window.__talkcutBuildOverridesPayload = buildOverridesPayload;

  function showToast(msg) {
    var toast = document.getElementById("mc-toast");
    if (!toast) return;
    toast.textContent = msg;
    toast.classList.add("is-visible");
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(function () {
      toast.classList.remove("is-visible");
    }, 2400);
  }

  function recomputeStats() {
    var durTotal = Math.max(1, Number(plan.output_duration_ms || 1));
    var sums = {};
    cameras.forEach(function (c) { sums[c] = 0; });
    (plan.shots || []).forEach(function (s) {
      var d = Math.max(0, Number(s.output_end_ms || 0) - Number(s.output_start_ms || 0));
      sums[s.camera_id] = (sums[s.camera_id] || 0) + d;
    });

    var keptMs = 0;
    var deletedCount = 0;
    if (segments.length) {
      segments.forEach(function (seg) {
        if (seg.kept !== false) {
          keptMs += Math.max(0, Number(seg.end_ms || 0) - Number(seg.start_ms || 0));
        } else {
          deletedCount += 1;
        }
      });
    } else {
      keptMs = durTotal;
    }

    var keptEl = document.getElementById("kpi-kept-duration");
    if (keptEl) keptEl.textContent = fmtTcShort(keptMs);
    var delEl = document.getElementById("kpi-deleted-count");
    if (delEl) {
      delEl.textContent = deletedCount > 0 ? ("已删 " + deletedCount + " 句") : "全部保留";
      delEl.classList.toggle("has-deleted", deletedCount > 0);
    }

    var distBar = document.getElementById("mc-dist-bar");
    var distLegend = document.getElementById("mc-dist-legend");
    if (distBar && distLegend) {
      distBar.innerHTML = "";
      distLegend.innerHTML = "";
      cameras.forEach(function (c) {
        var ms = sums[c] || 0;
        var pct = (ms / durTotal) * 100;
        var seg = document.createElement("div");
        seg.className = "dist-seg";
        seg.setAttribute("data-cam", c);
        seg.setAttribute("data-speaker-idx", String(camIndex(c)));
        seg.style.width = pct.toFixed(2) + "%";
        seg.title = camLabel(c) + " (" + c + "): " + fmtTcShort(ms) + " (" + pct.toFixed(1) + "%)";
        distBar.appendChild(seg);

        var leg = document.createElement("span");
        leg.className = "legend-item";
        leg.setAttribute("data-speaker-idx", String(camIndex(c)));
        leg.innerHTML = '<i class="legend-dot"></i><strong>' + camLabel(c) + '</strong> <span class="tc">' + pct.toFixed(0) + "%</span>";
        distLegend.appendChild(leg);
      });
    }
  }

  function applyRowFilter(mode) {
    activeRowFilter = mode;
    document.querySelectorAll(".row-filter-btn").forEach(function (btn) {
      btn.classList.toggle("is-active", btn.getAttribute("data-row-filter") === mode);
    });
    var visible = 0;
    document.querySelectorAll(".dialogue-row").forEach(function (rowEl) {
      var isKept = rowEl.getAttribute("data-kept") !== "0";
      var hasHint = rowEl.getAttribute("data-hint") === "1";
      var show = true;
      if (mode === "kept") show = isKept;
      else if (mode === "deleted") show = !isKept;
      else if (mode === "hint") show = hasHint;
      rowEl.classList.toggle("is-hidden", !show);
      if (show) visible += 1;
    });
    var cntEl = document.getElementById("visible-row-count");
    if (cntEl) cntEl.textContent = "显示 " + visible + " / " + segments.length + " 段";
  }

  function applyShotFilter(mode) {
    activeShotFilter = mode;
    document.querySelectorAll(".filter-btn").forEach(function (btn) {
      btn.classList.toggle("is-active", btn.getAttribute("data-filter") === mode);
    });
    var visible = 0;
    document.querySelectorAll(".shot-card").forEach(function (card) {
      var show = true;
      if (mode === "jumpcut") show = card.getAttribute("data-jumpcut") === "1";
      else if (mode === "redaction") show = card.getAttribute("data-redaction") === "1";
      else if (mode === "locked") show = card.getAttribute("data-locked") === "1";
      card.classList.toggle("is-hidden", !show);
      if (show) visible += 1;
    });
    var countEl = document.getElementById("visible-shot-count");
    if (countEl) countEl.textContent = "显示 " + visible + " / " + (plan.shots || []).length + " 个镜头";
  }

  function syncRowCameraUI(rowIdx, cid) {
    var rowEl = document.getElementById("dialogue-row-" + rowIdx);
    if (!rowEl) return;
    var cidx = String(camIndex(cid));
    rowEl.setAttribute("data-cam", cid);
    var cap = rowEl.querySelector(".cam-current-label");
    if (cap) {
      cap.setAttribute("data-speaker-idx", cidx);
      var hname = cap.querySelector(".cam-human-name");
      if (hname) hname.textContent = camLabel(cid);
      var rawId = cap.querySelector(".cam-raw-id");
      if (rawId) rawId.textContent = " · " + cid;
    }
    rowEl.querySelectorAll(".cam-pill").forEach(function (btn) {
      btn.classList.toggle("is-selected", btn.getAttribute("data-cam") === cid);
    });
  }

  function updateShotUI(idx) {
    var shot = (plan.shots || [])[idx];
    if (!shot) return;
    var cid = shot.camera_id;
    var cidx = String(camIndex(cid));
    var card = document.getElementById("shot-card-" + idx);
    if (card) {
      card.setAttribute("data-cam", cid);
      card.setAttribute("data-locked", shot.locked_by_human ? "1" : "0");
      card.setAttribute("data-speaker-idx", cidx);
      card.classList.toggle("is-locked", !!shot.locked_by_human);
      var camBadge = card.querySelector(".cam-badge");
      if (camBadge) {
        camBadge.textContent = camLabel(cid) + " · " + cid;
        camBadge.setAttribute("data-speaker-idx", cidx);
      }
      card.querySelectorAll(".cam-btn").forEach(function (btn) {
        btn.classList.toggle("is-selected", btn.getAttribute("data-cam") === cid);
      });
      var lockBtn = card.querySelector(".lock-btn");
      if (lockBtn) {
        lockBtn.classList.toggle("btn-ok", !!shot.locked_by_human);
        var txt = lockBtn.querySelector(".lock-text");
        if (txt) txt.textContent = shot.locked_by_human ? "已锁定" : "锁定镜头";
      }
    }
    var tlSeg = document.querySelector('.tl-seg[data-shot-idx="' + idx + '"]');
    if (tlSeg) {
      tlSeg.setAttribute("data-speaker-idx", cidx);
      tlSeg.classList.toggle("is-locked", !!shot.locked_by_human);
      var lbl = tlSeg.querySelector(".tl-label");
      if (lbl) lbl.textContent = camLabel(cid);
    }
    segments.forEach(function (seg) {
      if (seg.primary_shot_idx === idx) {
        seg.camera_id = cid;
        syncRowCameraUI(seg.index, cid);
      }
    });
    recomputeStats();
    applyShotFilter(activeShotFilter);
  }

  function setRowKept(rowIdx, kept) {
    var seg = segments[rowIdx];
    if (!seg) return;
    seg.kept = !!kept;
    var rowEl = document.getElementById("dialogue-row-" + rowIdx);
    if (rowEl) {
      rowEl.setAttribute("data-kept", seg.kept ? "1" : "0");
      rowEl.classList.toggle("is-deleted", !seg.kept);
      var pill = rowEl.querySelector(".keep-pill");
      if (pill) pill.textContent = seg.kept ? "保留" : "已删";
      var cb = rowEl.querySelector(".keep-checkbox");
      if (cb) cb.checked = seg.kept;
    }
    recomputeStats();
    applyRowFilter(activeRowFilter);
  }

  function highlightPlayingRow(rowIdx, shouldScroll) {
    if (activePlayingIdx === rowIdx) return;
    if (activePlayingIdx >= 0) {
      var prevEl = document.getElementById("dialogue-row-" + activePlayingIdx);
      if (prevEl) prevEl.classList.remove("is-playing");
    }
    activePlayingIdx = rowIdx;
    var seg = segments[rowIdx];
    if (!seg) return;
    var curEl = document.getElementById("dialogue-row-" + rowIdx);
    if (curEl) {
      curEl.classList.add("is-playing");
      if (shouldScroll && curEl.scrollIntoView) {
        curEl.scrollIntoView({ behavior: "smooth", block: "nearest" });
      }
    }
    var npSpk = document.getElementById("np-speaker");
    var npCam = document.getElementById("np-camera");
    var npTc = document.getElementById("np-tc");
    var npText = document.getElementById("np-text");
    if (npSpk) {
      npSpk.setAttribute("data-speaker-idx", String(seg.speaker_idx || 0));
      npSpk.innerHTML = '<i class="spk-dot"></i>' + (seg.speaker_label || "");
    }
    if (npCam) npCam.textContent = camLabel(seg.camera_id) + " · " + seg.camera_id;
    if (npTc) npTc.textContent = fmtTcShort(seg.start_ms) + " – " + fmtTcShort(seg.end_ms);
    if (npText) npText.textContent = seg.text || "";
  }

  function seekToRow(rowIdx) {
    var seg = segments[rowIdx];
    if (!seg) return;
    highlightPlayingRow(rowIdx, false);
    var video = document.getElementById("mc-video-player");
    if (video) {
      var dock = document.getElementById("mc-video-dock");
      if (dock) dock.classList.remove("is-collapsed");
      video.currentTime = Math.max(0, Number(seg.start_ms || 0) / 1000.0);
      var playPromise = video.play ? video.play() : null;
      if (playPromise && playPromise.catch) playPromise.catch(function () {});
    } else {
      showToast("已定位至 #" + (rowIdx + 1) + "（" + fmtTcShort(seg.start_ms) + "）");
    }
  }

  var videoEl = document.getElementById("mc-video-player");
  if (videoEl && videoEl.addEventListener) {
    videoEl.addEventListener("timeupdate", function () {
      var curMs = Math.round((videoEl.currentTime || 0) * 1000);
      for (var i = 0; i < segments.length; i++) {
        if (curMs >= segments[i].start_ms && curMs <= segments[i].end_ms) {
          highlightPlayingRow(i, false);
          break;
        }
      }
    });
  }

  document.addEventListener("change", function (ev) {
    var target = ev.target;
    if (!target || target.getAttribute("data-action") !== "toggle-keep") return;
    var ridx = Number(target.getAttribute("data-row-idx"));
    setRowKept(ridx, !!target.checked);
  });

  document.addEventListener("click", function (ev) {
    var target = ev.target && ev.target.closest ? ev.target.closest("button, [data-action]") : ev.target;
    if (!target) return;

    var action = target.getAttribute("data-action");
    if (action === "toggle-keep") return;

    if (action === "seek-row") {
      seekToRow(Number(target.getAttribute("data-row-idx")));
      return;
    }

    if (action === "toggle-thumb") {
      var tidx = Number(target.getAttribute("data-row-idx"));
      var drawer = document.getElementById("row-thumb-drawer-" + tidx);
      if (drawer) {
        var willOpen = drawer.classList.contains("is-collapsed");
        drawer.classList.toggle("is-collapsed", !willOpen);
        drawer.hidden = !willOpen;
        target.setAttribute("aria-expanded", willOpen ? "true" : "false");
        var lbl = target.querySelector(".thumb-toggle-text");
        if (lbl) lbl.textContent = willOpen ? "收起截帧" : "查看该镜截帧";
      }
      return;
    }

    if (action === "zoom-thumb") {
      var zidx = Number(target.getAttribute("data-row-idx"));
      var zseg = segments[zidx];
      var modal = document.getElementById("mc-lightbox");
      var img = document.getElementById("mc-lightbox-img");
      var cap = document.getElementById("mc-lightbox-caption");
      if (zseg && zseg.thumb_rel && modal && img) {
        img.src = zseg.thumb_rel;
        if (cap) cap.textContent = "#" + (zidx + 1) + " · " + fmtTcShort(zseg.start_ms) + " · " + camLabel(zseg.camera_id);
        modal.classList.add("is-open");
      }
      return;
    }

    if (action === "close-lightbox") {
      var lb = document.getElementById("mc-lightbox");
      if (lb) lb.classList.remove("is-open");
      return;
    }

    if (action === "set-row-cam") {
      var ridx = Number(target.getAttribute("data-row-idx"));
      var newRowCam = target.getAttribute("data-cam");
      var seg = segments[ridx];
      if (seg && newRowCam) {
        seg.camera_id = newRowCam;
        var indices = (seg.shot_indices && seg.shot_indices.length) ? seg.shot_indices : (seg.primary_shot_idx >= 0 ? [seg.primary_shot_idx] : []);
        indices.forEach(function (sidx) {
          var s = (plan.shots || [])[sidx];
          if (s) {
            s.camera_id = newRowCam;
            s.cut_type = "manual_override";
            s.locked_by_human = true;
            updateShotUI(sidx);
          }
        });
        syncRowCameraUI(ridx, newRowCam);
        showToast("已将第 " + (ridx + 1) + " 段切换为「" + camLabel(newRowCam) + "」");
      }
      return;
    }

    if (target.classList && target.classList.contains("row-filter-btn")) {
      applyRowFilter(target.getAttribute("data-row-filter") || "all");
      return;
    }

    if (target.id === "btn-keep-all") {
      segments.forEach(function (seg) { setRowKept(seg.index, true); });
      showToast("已恢复全部对白为保留状态");
      return;
    }

    if (target.id === "btn-toggle-video") {
      var dock = document.getElementById("mc-video-dock");
      if (dock) dock.classList.toggle("is-collapsed");
      return;
    }

    if (target.classList && target.classList.contains("filter-btn")) {
      applyShotFilter(target.getAttribute("data-filter") || "all");
      return;
    }

    if (target.classList && target.classList.contains("tl-seg")) {
      var sidx = Number(target.getAttribute("data-shot-idx"));
      var card = document.getElementById("shot-card-" + sidx);
      if (card) {
        if (card.classList.contains("is-hidden")) applyShotFilter("all");
        document.querySelectorAll(".shot-card.is-highlight").forEach(function (el) {
          el.classList.remove("is-highlight");
        });
        card.classList.add("is-highlight");
        card.scrollIntoView({ behavior: "smooth", block: "center" });
      }
      return;
    }

    if (action === "set-cam") {
      var idx = Number(target.getAttribute("data-shot-idx"));
      var newCam = target.getAttribute("data-cam");
      var shot = (plan.shots || [])[idx];
      if (shot && newCam) {
        shot.camera_id = newCam;
        shot.cut_type = "manual_override";
        shot.locked_by_human = true;
        updateShotUI(idx);
        showToast("已将镜头 #" + (idx + 1) + " 切换为「" + camLabel(newCam) + "」并锁定");
      }
      return;
    }

    if (action === "toggle-lock") {
      var lidx = Number(target.getAttribute("data-shot-idx"));
      var lshot = (plan.shots || [])[lidx];
      if (lshot) {
        lshot.locked_by_human = !lshot.locked_by_human;
        updateShotUI(lidx);
        showToast("镜头 #" + (lidx + 1) + (lshot.locked_by_human ? " 已锁定" : " 已解锁"));
      }
      return;
    }

    if (target.id === "btn-toggle-theme") {
      var root = document.documentElement;
      var next = root.getAttribute("data-theme") === "light" ? "dark" : "light";
      root.setAttribute("data-theme", next);
      return;
    }

    if (target.id === "btn-export-plan") {
      var patchPayload = buildOverridesPayload();
      var blob = new Blob([JSON.stringify(patchPayload, null, 2) + "\\n"], { type: "application/json;charset=utf-8" });
      var url = URL.createObjectURL(blob);
      var a = document.createElement("a");
      a.href = url;
      a.download = "overrides.json";
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
      showToast("已导出确认方案 overrides.json（可运行 pe multicam override --from-file overrides.json 应用）");
    }
  });
})();
</script>
"""

    video_toggle_btn = (
        f'<button type="button" id="btn-toggle-video" class="btn btn-sm">'
        f'{svg_icon("film", size=14)} 预览视频</button>'
        if video_rel_src
        else ""
    )

    document_html = (
        "<!DOCTYPE html>\n"
        '<html lang="zh-CN" data-theme="light">\n'
        "<head>\n"
        '  <meta charset="utf-8">\n'
        '  <meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"  <title>{html.escape(page_title)}</title>\n"
        f"  {inline_tokens_style_tag()}\n"
        f"  {page_css}\n"
        "</head>\n"
        "<body>\n"
        '  <header class="mc-sticky-top">\n'
        '    <div class="mc-sticky-inner">\n'
        '      <div class="mc-brand-col">\n'
        f'        <h1 class="mc-title font-display">{html.escape(page_title)}</h1>\n'
        '        <div class="mc-sub">\n'
        f'          <span>版本：{html.escape(cut_name)}</span>\n'
        f'          <span>·</span>\n'
        f'          <span>共 {len(dialogue_rows)} 段对白</span>\n'
        f'          <span>·</span>\n'
        f'          <span>{len(cameras)} 个机位</span>\n'
        "        </div>\n"
        "      </div>\n"
        '      <div class="mc-stats-col">\n'
        '        <div class="duration-readout" title="勾选保留的对白预计成片时长">\n'
        '          <span>预计保留</span>\n'
        f'          <strong class="tc" id="kpi-kept-duration">{_fmt_tc_short(kept_total_ms)}</strong>\n'
        f'          <span class="dur-sep">/</span>\n'
        f'          <span class="tc">{_fmt_tc_short(duration_ms)}</span>\n'
        "        </div>\n"
        '        <span class="deleted-pill" id="kpi-deleted-count">全部保留</span>\n'
        '        <div class="mini-dist-wrap" aria-label="机位占比概览">\n'
        f'          <div class="dist-bar" id="mc-dist-bar">{"".join(dist_segments_html)}</div>\n'
        f'          <div class="dist-legend" id="mc-dist-legend">{"".join(dist_legend_html)}</div>\n'
        "        </div>\n"
        "      </div>\n"
        '      <div class="mc-actions">\n'
        f"        {video_toggle_btn}\n"
        f'        <button type="button" id="btn-toggle-theme" class="btn btn-sm" title="切换暖白/暗房配色">'
        f'{svg_icon("sun", size=14)} 明暗</button>\n'
        f'        <button type="button" id="btn-export-plan" class="btn btn-primary btn-sm" '
        f'title="导出确认方案后可运行 pe multicam override --from-file overrides.json 应用">'
        f'{svg_icon("download", size=14)} 导出确认方案 (overrides.json)</button>\n'
        "      </div>\n"
        "    </div>\n"
        "  </header>\n"
        '  <main class="mc-shell">\n'
        f"    {video_dock_html}\n"
        f"    {no_transcript_notice}\n"
        f"    {redaction_panel_html}\n"
        '    <section aria-label="对话脚本与镜头对照">\n'
        '      <div class="script-toolbar">\n'
        '        <div class="filter-group" role="tablist" aria-label="对白筛选">\n'
        f'          <button type="button" class="btn btn-sm row-filter-btn is-active" data-row-filter="all">全部 ({len(dialogue_rows)})</button>\n'
        '          <button type="button" class="btn btn-sm row-filter-btn" data-row-filter="kept">已保留</button>\n'
        '          <button type="button" class="btn btn-sm row-filter-btn" data-row-filter="deleted">已删除</button>\n'
        f'          <button type="button" class="btn btn-sm row-filter-btn" data-row-filter="hint">含机位提示 ({hint_row_count})</button>\n'
        '          <button type="button" id="btn-keep-all" class="btn btn-sm">全选保留</button>\n'
        "        </div>\n"
        f'        <span class="tc" id="visible-row-count" style="font-size:var(--text-xs);color:var(--ink-3)">'
        f"显示 {len(dialogue_rows)} / {len(dialogue_rows)} 段</span>\n"
        "      </div>\n"
        f'      <div class="dialogue-list" id="mc-dialogue-list" data-compact-mode="1" '
        f'data-has-thumbs="{"1" if has_any_thumbs else "0"}">{"".join(dialogue_rows_html)}</div>\n'
        "    </section>\n"
        '    <details class="advanced-drawer" id="mc-advanced-drawer">\n'
        '      <summary class="advanced-summary">\n'
        f'        <span>{svg_icon("layers", size=15)} 查看完整机位时间轴（进阶 · 共 {len(shots)} 个切镜）</span>\n'
        f'        <span class="tc" style="font-size:var(--text-xs);color:var(--ink-3)">点击展开底层镜头列表</span>\n'
        "      </summary>\n"
        '      <div class="advanced-body">\n'
        '        <div class="adv-meta-row">\n'
        f'          <span class="badge">工程：<strong class="tc">{html.escape(project_id)}</strong></span>\n'
        f'          <span class="badge tc">{int(target_size[0])}×{int(target_size[1])} · {fps_display}fps</span>\n'
        f'          <span class="badge">{html.escape(_human_package_mode(package_mode))}</span>\n'
        f'          <span class="badge tc">总时长 {_fmt_tc(duration_ms)}</span>\n'
        f'          <span class="badge tc">跳切过渡 {jumpcut_count} 处</span>\n'
        f'          <span class="badge tc">已锁定 {locked_count} 镜</span>\n'
        "        </div>\n"
        '        <section class="panel" aria-label="交互式机位时间轴">\n'
        f'          <div class="panel-title">{svg_icon("film", size=15)} 机位切镜时间轴（点击定位镜头卡片）</div>\n'
        f'          <div class="timeline-strip" id="mc-timeline-strip">{"".join(timeline_blocks_html)}</div>\n'
        "        </section>\n"
        '        <div class="filter-bar">\n'
        '          <div class="filter-group" role="tablist" aria-label="镜头筛选">\n'
        '            <button type="button" class="btn btn-sm filter-btn is-active" data-filter="all">全部镜头</button>\n'
        '            <button type="button" class="btn btn-sm filter-btn" data-filter="jumpcut">跳切过渡</button>\n'
        '            <button type="button" class="btn btn-sm filter-btn" data-filter="redaction">隐私预警</button>\n'
        '            <button type="button" class="btn btn-sm filter-btn" data-filter="locked">已锁定</button>\n'
        "          </div>\n"
        f'          <span class="tc" id="visible-shot-count" style="font-size:var(--text-xs);color:var(--ink-3)">'
        f"显示 {len(shots)} / {len(shots)} 个镜头</span>\n"
        "        </div>\n"
        f'        <div class="shots-list" id="mc-shots-list">{"".join(shot_cards_html)}</div>\n'
        "      </div>\n"
        "    </details>\n"
        "  </main>\n"
        '  <div id="mc-lightbox" class="lightbox-modal" data-action="close-lightbox" role="dialog" aria-modal="true" aria-label="实拍帧放大预览">\n'
        '    <div class="lightbox-card">\n'
        '      <img id="mc-lightbox-img" src="" alt="实拍画面放大预览">\n'
        '      <div class="lightbox-caption">\n'
        '        <span id="mc-lightbox-caption" class="tc"></span>\n'
        '        <button type="button" class="btn btn-sm" data-action="close-lightbox">关闭</button>\n'
        "      </div>\n"
        "    </div>\n"
        "  </div>\n"
        '  <div id="mc-toast" class="status-toast" role="status" aria-live="polite"></div>\n'
        f'  <script id="multicam-plan-data" type="application/json">{safe_plan_json}</script>\n'
        f'  <script id="multicam-cameras-data" type="application/json">{safe_cameras_json}</script>\n'
        f'  <script id="multicam-cam-labels-data" type="application/json">{safe_cam_labels_json}</script>\n'
        f'  <script id="multicam-meta-data" type="application/json">{safe_meta_json}</script>\n'
        f'  <script id="multicam-segments-data" type="application/json">{safe_segments_json}</script>\n'
        f"  {page_js}\n"
        "</body>\n"
        "</html>\n"
    )

    if out_path is not None:
        _atomic_write_text(Path(out_path), document_html)
    return document_html


generate_multicam_review_html = render_multicam_review_html

__all__ = ["render_multicam_review_html", "generate_multicam_review_html"]
