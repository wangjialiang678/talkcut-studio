"""剪映专业版 6.0+ 完整草稿包导出器（纯 stdlib，零加密特效 ID，精确微秒时间戳）。

严格对齐 `docs/design/04-polish-orchestrator-camera-qa-nle.md` §4.4：
- 全量时间字段使用**整数微秒（`us = ms * 1000`）**；
- 精确画布尺寸、帧率与 `camera_plan` 裁剪变换映射（`scale.x / y` + 归一化中心偏移 `transform.x / y ∈ [-1, 1]`）；
- **剪映 6.0+ 兼容性硬防护**：严禁写入任何云端付费/加密特效 ID（`video_effects: []`、`text_templates: []`），
  复杂动效走 V3 本地透明 ProRes 4444 / WebM 叠层，常规字幕走原生 `TextSegment`（系统可加载 PingFang SC 字体）；
- 自动生成 `draft_content.json`、`draft_meta_info.json` 与 `draft_materials_manifest.json`，
  支持 `--jianying-drafts-dir` 直接落入本机剪映草稿目录。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import time
from typing import Any
import uuid

from canonical_timeline import CanonicalTimeline, MediaClipItem, partition_non_overlapping_lanes


def _ms_to_us(ms: int) -> int:
    """毫秒转精确整数微秒。"""

    return max(0, int(ms) * 1000)


def _db_to_linear_volume(db: float) -> float:
    return max(0.0, min(2.0, round(10.0 ** (float(db) / 20.0), 4)))


def _new_id() -> str:
    return str(uuid.uuid4()).upper()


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


def _build_video_material(clip: MediaClipItem, mat_id: str, width: int, height: int) -> dict[str, Any]:
    return {
        "id": mat_id,
        "type": "video",
        "path": clip.media_path,
        "material_name": Path(clip.media_path).name if clip.media_path else clip.name,
        "duration": _ms_to_us(clip.available_duration_ms),
        "width": int(width),
        "height": int(height),
        "has_audio": not clip.muted,
        "category_name": "local",
    }


def _build_audio_material(clip: MediaClipItem, mat_id: str) -> dict[str, Any]:
    return {
        "id": mat_id,
        "type": "extract_music",
        "path": clip.media_path,
        "name": Path(clip.media_path).name if clip.media_path else clip.name,
        "duration": _ms_to_us(clip.available_duration_ms),
        "category_name": "local",
    }


def _build_text_material(
    mat_id: str,
    text: str,
    *,
    font_family: str,
    font_size: int,
) -> dict[str, Any]:
    # 剪映 6.0+ 富文本 JSON 规范（纯本地系统字体，零加密云端花字/模板 ID）
    rich_content = {
        "text": text,
        "styles": [
            {
                "fill": {"alpha": 1.0, "content": {"render_type": "solid", "solid": {"alpha": 1.0, "color": [1.0, 1.0, 1.0]}}},
                "font": {"id": "", "path": font_family},
                "range": [0, len(text)],
                "size": round(float(font_size) / 4.0, 2),
                "strokes": [
                    {
                        "content": {"solid": {"alpha": 1.0, "color": [0.0, 0.0, 0.0]}},
                        "width": 0.08,
                    }
                ],
            }
        ],
    }
    return {
        "id": mat_id,
        "type": "subtitle",
        "content": json.dumps(rich_content, ensure_ascii=False),
        "font_path": font_family,
        "font_size": round(float(font_size) / 4.0, 2),
        "alignment": 1,
        "global_alpha": 1.0,
        "text_color": "#FFFFFF",
        "border_color": "#000000",
        "border_width": 0.08,
    }


def _build_segment(
    *,
    material_id: str,
    target_start_us: int,
    target_duration_us: int,
    source_start_us: int,
    source_duration_us: int,
    speed: float = 1.0,
    speed_id: str | None = None,
    volume: float = 1.0,
    visible: bool = True,
    scale_x: float = 1.0,
    scale_y: float = 1.0,
    transform_x: float = 0.0,
    transform_y: float = 0.0,
    extra_refs: list[str] | None = None,
) -> dict[str, Any]:
    refs = list(extra_refs or [])
    if speed_id:
        refs.append(speed_id)
    return {
        "id": _new_id(),
        "material_id": material_id,
        "extra_material_refs": refs,
        "visible": bool(visible),
        "enable_adjust": True,
        "enable_color_curves": True,
        "enable_lut": False,
        "volume": round(float(volume), 4),
        "speed": round(float(speed), 6),
        "source_timerange": {
            "start": int(source_start_us),
            "duration": max(1, int(source_duration_us)),
        },
        "target_timerange": {
            "start": int(target_start_us),
            "duration": max(1, int(target_duration_us)),
        },
        "clip": {
            "alpha": 1.0,
            "flip": {"horizontal": False, "vertical": False},
            "rotation": 0.0,
            "scale": {"x": round(float(scale_x), 4), "y": round(float(scale_y), 4)},
            "transform": {
                "x": max(-1.0, min(1.0, round(float(transform_x), 4))),
                "y": max(-1.0, min(1.0, round(float(transform_y), 4))),
            },
        },
        "common_keyframes": [],
    }


def build_jianying_draft_payloads(
    timeline: CanonicalTimeline,
    *,
    draft_dir: Path,
    draft_name: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, str]]]:
    """构造剪映 6.0+ 兼容的 `(draft_content, draft_meta_info, media_manifest)`（支持单机位与多机位明文堆叠轨）。"""

    draft_id = _new_id()
    resolved_name = draft_name or timeline.name
    duration_us = _ms_to_us(timeline.duration_ms)
    fps_int = max(1, int(round(timeline.fps)))
    ratio_str = "9:16" if timeline.target_height > timeline.target_width else "16:9"
    is_multicam = bool(timeline.metadata.get("multicam"))
    emit_discrete_audio = (
        bool(timeline.extra_audio_tracks)
        or is_multicam
        or any(c.muted for c in timeline.v1_aroll)
    )

    materials_videos: list[dict[str, Any]] = []
    materials_audios: list[dict[str, Any]] = []
    materials_texts: list[dict[str, Any]] = []
    materials_speeds: list[dict[str, Any]] = []
    media_manifest: list[dict[str, str]] = []
    seen_media: set[str] = set()

    def _record_media(path: str, role: str) -> None:
        if path and path not in seen_media:
            seen_media.add(path)
            media_manifest.append({"path": path, "role": role})

    def _make_speed_material(speed: float) -> str:
        sid = _new_id()
        materials_speeds.append({"id": sid, "mode": 0, "speed": round(float(speed), 6), "type": "speed"})
        return sid

    tracks: list[dict[str, Any]] = []

    # 1. V1: A-Roll（保留原片 source_timerange 余量 + camera_plan scale/transform）
    v1_segments: list[dict[str, Any]] = []
    for clip in timeline.v1_aroll:
        mat_id = _new_id()
        materials_videos.append(_build_video_material(clip, mat_id, timeline.source_width, timeline.source_height))
        _record_media(clip.media_path, "v1_aroll")
        sid = _make_speed_material(clip.speed)
        tr = clip.transform
        scale = tr.scale if tr else 1.0
        tx = tr.offset_x_norm if tr else 0.0
        ty = tr.offset_y_norm if tr else 0.0
        v1_segments.append(
            _build_segment(
                material_id=mat_id,
                target_start_us=_ms_to_us(clip.timeline_start_ms),
                target_duration_us=_ms_to_us(clip.timeline_duration_ms),
                source_start_us=_ms_to_us(clip.source_start_ms),
                source_duration_us=_ms_to_us(clip.source_duration_ms),
                speed=clip.speed,
                speed_id=sid,
                volume=0.0 if (clip.muted or not clip.enabled) else 1.0,
                visible=bool(clip.enabled),
                scale_x=scale,
                scale_y=scale,
                transform_x=tx,
                transform_y=ty,
            )
        )
    tracks.append({"id": _new_id(), "type": "video", "name": "V1 A-Roll", "attribute": 0, "segments": v1_segments})

    # 1b. 多机位堆叠扩展视频轨（如 V2 Cam A (host) / V3 Cam B (guest)，零加密特效 ID，全静音）
    for track_name, clips in timeline.extra_video_tracks:
        extra_v_segments: list[dict[str, Any]] = []
        for clip in clips:
            mat_id = _new_id()
            materials_videos.append(_build_video_material(clip, mat_id, timeline.source_width, timeline.source_height))
            _record_media(clip.media_path, f"video_{track_name}")
            sid = _make_speed_material(clip.speed)
            tr = clip.transform
            scale = tr.scale if tr else 1.0
            tx = tr.offset_x_norm if tr else 0.0
            ty = tr.offset_y_norm if tr else 0.0
            extra_v_segments.append(
                _build_segment(
                    material_id=mat_id,
                    target_start_us=_ms_to_us(clip.timeline_start_ms),
                    target_duration_us=_ms_to_us(clip.timeline_duration_ms),
                    source_start_us=_ms_to_us(clip.source_start_ms),
                    source_duration_us=_ms_to_us(clip.source_duration_ms),
                    speed=clip.speed,
                    speed_id=sid,
                    volume=0.0 if (clip.muted or not clip.enabled) else 1.0,
                    visible=bool(clip.enabled),
                    scale_x=scale,
                    scale_y=scale,
                    transform_x=tx,
                    transform_y=ty,
                )
            )
        tracks.append({"id": _new_id(), "type": "video", "name": track_name, "attribute": 0, "segments": extra_v_segments})

    # 2. V2: B-Roll（强制静音 volume=0.0）
    if timeline.v2_broll:
        v2_segments: list[dict[str, Any]] = []
        for clip in timeline.v2_broll:
            mat_id = _new_id()
            materials_videos.append(_build_video_material(clip, mat_id, timeline.target_width, timeline.target_height))
            _record_media(clip.media_path, "v2_broll")
            sid = _make_speed_material(1.0)
            v2_segments.append(
                _build_segment(
                    material_id=mat_id,
                    target_start_us=_ms_to_us(clip.timeline_start_ms),
                    target_duration_us=_ms_to_us(clip.timeline_duration_ms),
                    source_start_us=_ms_to_us(clip.source_start_ms),
                    source_duration_us=_ms_to_us(clip.source_duration_ms),
                    speed=1.0,
                    speed_id=sid,
                    volume=0.0,
                    visible=bool(clip.enabled),
                )
            )
        tracks.append({"id": _new_id(), "type": "video", "name": "V2 B-Roll", "attribute": 0, "segments": v2_segments})

    # 3. V3: Motion & Graphic（本地透明 ProRes 4444 / WebM，零云端加密特效依赖）
    if timeline.v3_overlay:
        v3_segments: list[dict[str, Any]] = []
        for clip in timeline.v3_overlay:
            mat_id = _new_id()
            materials_videos.append(_build_video_material(clip, mat_id, timeline.target_width, timeline.target_height))
            _record_media(clip.media_path, "v3_overlay")
            sid = _make_speed_material(1.0)
            v3_segments.append(
                _build_segment(
                    material_id=mat_id,
                    target_start_us=_ms_to_us(clip.timeline_start_ms),
                    target_duration_us=_ms_to_us(clip.timeline_duration_ms),
                    source_start_us=_ms_to_us(clip.source_start_ms),
                    source_duration_us=_ms_to_us(clip.source_duration_ms),
                    speed=1.0,
                    speed_id=sid,
                    volume=0.0,
                    visible=bool(clip.enabled),
                )
            )
        tracks.append({"id": _new_id(), "type": "video", "name": "V3 Motion & Graphic", "attribute": 0, "segments": v3_segments})

    # 4. T1: 原生可编辑文本字幕轨
    if timeline.t1_subtitles:
        t1_segments: list[dict[str, Any]] = []
        for sub in timeline.t1_subtitles:
            mat_id = _new_id()
            materials_texts.append(
                _build_text_material(
                    mat_id,
                    sub.text,
                    font_family=sub.font_family,
                    font_size=sub.font_size,
                )
            )
            dur_us = _ms_to_us(max(1, sub.end_ms - sub.start_ms))
            t1_segments.append(
                _build_segment(
                    material_id=mat_id,
                    target_start_us=_ms_to_us(sub.start_ms),
                    target_duration_us=dur_us,
                    source_start_us=0,
                    source_duration_us=dur_us,
                    volume=0.0,
                    transform_x=0.0,
                    transform_y=sub.y_norm,
                )
            )
        tracks.append({"id": _new_id(), "type": "text", "name": "T1 Subtitles", "attribute": 0, "segments": t1_segments})

    # 4b. A1 Voice 及多机位扩展音频轨（严格落实静音/禁用状态，杜绝 ISO + Program Mix 双重叠加）
    if emit_discrete_audio and timeline.a1_voice:
        a1_segments: list[dict[str, Any]] = []
        for clip in timeline.a1_voice:
            mat_id = _new_id()
            materials_audios.append(_build_audio_material(clip, mat_id))
            _record_media(clip.media_path, "a1_voice")
            sid = _make_speed_material(clip.speed)
            a1_segments.append(
                _build_segment(
                    material_id=mat_id,
                    target_start_us=_ms_to_us(clip.timeline_start_ms),
                    target_duration_us=_ms_to_us(clip.timeline_duration_ms),
                    source_start_us=_ms_to_us(clip.source_start_ms),
                    source_duration_us=_ms_to_us(clip.source_duration_ms),
                    speed=clip.speed,
                    speed_id=sid,
                    volume=0.0 if (clip.muted or not clip.enabled) else _db_to_linear_volume(clip.gain_db),
                    visible=bool(clip.enabled),
                )
            )
        a1_muted_track = bool(timeline.a1_voice) and all(c.muted or not c.enabled for c in timeline.a1_voice)
        tracks.append(
            {
                "id": _new_id(),
                "type": "audio",
                "name": "A1 Voice",
                "attribute": 1 if a1_muted_track else 0,
                "segments": a1_segments,
            }
        )

    for track_name, clips in timeline.extra_audio_tracks:
        extra_a_segments: list[dict[str, Any]] = []
        for clip in clips:
            mat_id = _new_id()
            materials_audios.append(_build_audio_material(clip, mat_id))
            _record_media(clip.media_path, f"audio_{track_name}")
            sid = _make_speed_material(clip.speed)
            extra_a_segments.append(
                _build_segment(
                    material_id=mat_id,
                    target_start_us=_ms_to_us(clip.timeline_start_ms),
                    target_duration_us=_ms_to_us(clip.timeline_duration_ms),
                    source_start_us=_ms_to_us(clip.source_start_ms),
                    source_duration_us=_ms_to_us(clip.source_duration_ms),
                    speed=clip.speed,
                    speed_id=sid,
                    volume=0.0 if (clip.muted or not clip.enabled) else _db_to_linear_volume(clip.gain_db),
                    visible=bool(clip.enabled),
                )
            )
        track_muted = bool(clips) and all(c.muted or not c.enabled for c in clips)
        tracks.append(
            {
                "id": _new_id(),
                "type": "audio",
                "name": track_name,
                "attribute": 1 if track_muted else 0,
                "segments": extra_a_segments,
            }
        )

    # 5. A2: SFX 音效轨
    if timeline.a2_sfx:
        a2_segments: list[dict[str, Any]] = []
        for clip in timeline.a2_sfx:
            mat_id = _new_id()
            materials_audios.append(_build_audio_material(clip, mat_id))
            _record_media(clip.media_path, "a2_sfx")
            sid = _make_speed_material(1.0)
            a2_segments.append(
                _build_segment(
                    material_id=mat_id,
                    target_start_us=_ms_to_us(clip.timeline_start_ms),
                    target_duration_us=_ms_to_us(clip.timeline_duration_ms),
                    source_start_us=_ms_to_us(clip.source_start_ms),
                    source_duration_us=_ms_to_us(clip.source_duration_ms),
                    speed_id=sid,
                    volume=_db_to_linear_volume(clip.gain_db),
                )
            )
        tracks.append({"id": _new_id(), "type": "audio", "name": "A2 SFX", "attribute": 0, "segments": a2_segments})

    # 6. A3: BGM 音乐轨（重叠曲段自动分配至并行轨，静态衰减 + 对话区关键帧列表保留）
    if timeline.a3_bgm:
        for lane_idx, lane_clips in enumerate(partition_non_overlapping_lanes(timeline.a3_bgm, fps=timeline.fps)):
            if not lane_clips:
                continue
            a3_segments: list[dict[str, Any]] = []
            for clip in lane_clips:
                mat_id = _new_id()
                materials_audios.append(_build_audio_material(clip, mat_id))
                _record_media(clip.media_path, "a3_bgm")
                sid = _make_speed_material(1.0)
                seg = _build_segment(
                    material_id=mat_id,
                    target_start_us=_ms_to_us(clip.timeline_start_ms),
                    target_duration_us=_ms_to_us(clip.timeline_duration_ms),
                    source_start_us=_ms_to_us(clip.source_start_ms),
                    source_duration_us=_ms_to_us(clip.source_duration_ms),
                    speed_id=sid,
                    volume=_db_to_linear_volume(clip.gain_db),
                )
                a3_segments.append(seg)
            track_label = "A3 BGM" if lane_idx == 0 else f"A3 BGM {lane_idx + 1}"
            tracks.append({"id": _new_id(), "type": "audio", "name": track_label, "attribute": 0, "segments": a3_segments})

    # 剪映 6.0+ 兼容护栏：video_effects / text_templates / material_animations 全部保持为空数组
    draft_content: dict[str, Any] = {
        "id": draft_id,
        "name": resolved_name,
        "version": 360000,
        "new_version": "110.0.0",
        "fps": fps_int,
        "duration": duration_us,
        "canvas_config": {
            "width": int(timeline.target_width),
            "height": int(timeline.target_height),
            "ratio": ratio_str,
        },
        "platform": {"os": "mac", "app_id": 3704, "app_version": "6.0.0"},
        "materials": {
            "videos": materials_videos,
            "audios": materials_audios,
            "texts": materials_texts,
            "speeds": materials_speeds,
            "video_effects": [],
            "text_templates": [],
            "material_animations": [],
            "transitions": [],
            "canvases": [],
            "sound_channel_mappings": [],
        },
        "tracks": tracks,
        "extra_info": {
            "talkcut_markers": [
                {
                    "name": m.name,
                    "start_us": _ms_to_us(m.start_ms),
                    "duration_us": _ms_to_us(m.duration_ms),
                    "color": m.color,
                    "kind": m.kind,
                    "note": m.note,
                }
                for m in timeline.markers
            ]
        },
    }

    now_us = int(time.time() * 1_000_000)
    draft_meta_info: dict[str, Any] = {
        "draft_id": draft_id,
        "draft_name": resolved_name,
        "draft_fold_path": str(draft_dir.resolve()),
        "draft_root_path": str(draft_dir.parent.resolve()),
        "draft_removable_storage_device": "",
        "tm_draft_create": now_us,
        "tm_draft_modified": now_us,
        "tm_duration": duration_us,
        "draft_timeline_materials_size_": len(media_manifest),
        "draft_materials": [
            {
                "type": 0,
                "value": [
                    {
                        "id": _new_id(),
                        "file_Path": item["path"],
                        "extra_info": item["role"],
                        "metetype": "video" if item["role"].startswith("v") else "music",
                    }
                    for item in media_manifest
                ],
            }
        ],
    }

    return draft_content, draft_meta_info, media_manifest


def export_jianying_draft(
    timeline: CanonicalTimeline,
    out_dir: Path,
    *,
    draft_name: str | None = None,
) -> dict[str, Any]:
    """导出兼容剪映 6.0+ 的完整草稿目录（`draft_content.json` + `draft_meta_info.json`）。"""

    out_dir.mkdir(parents=True, exist_ok=True)
    content, meta_info, media_manifest = build_jianying_draft_payloads(
        timeline,
        draft_dir=out_dir,
        draft_name=draft_name,
    )

    content_path = out_dir / "draft_content.json"
    meta_path = out_dir / "draft_meta_info.json"
    manifest_path = out_dir / "draft_materials_manifest.json"

    _atomic_write_json(content_path, content)
    _atomic_write_json(meta_path, meta_info)
    _atomic_write_json(manifest_path, {"materials": media_manifest})

    degradations: list[str] = []
    if timeline.a3_bgm:
        degradations.append("剪映侧链压低转为静态音量基准（可在剪映音轨内继续手调包络关键帧）")

    return {
        "format": "jianying_draft",
        "path": str(out_dir),
        "draft_content_path": str(content_path),
        "draft_meta_info_path": str(meta_path),
        "draft_id": content["id"],
        "duration_us": content["duration"],
        "track_count": len(content["tracks"]),
        "marker_count": len(timeline.markers),
        "degradations": degradations,
    }


__all__ = [
    "build_jianying_draft_payloads",
    "export_jianying_draft",
]
