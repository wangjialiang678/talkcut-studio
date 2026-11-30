"""OpenTimelineIO (`.otio`)、FCPXML v1.10 (`.fcpxml`)、FCP7 XML `xmeml v5` (`.xml`) 与 CMX 3600 (`.edl`) 导出器。

核心工程亮点：
- **纯 Python stdlib 零第三方包也能 100% 跑通 `.otio`、标准 FCPXML v1.10、Premiere 兼容 FCP7 XML (`xmeml v5`) 与 CMX 3600 `.edl`**；
  若环境中安装了 `opentimelineio`，则自动附带 OTIO 库往返验证！
- 精确有理数时间换算（支持 24/25/30/50/60 及 NTSC `30000/1001`、`60000/1001`）与**累计帧边界误差补偿**，
  保证相邻片段 `k.end == (k+1).start` 零 1 帧缝隙；
- 高精度时钟漂移变速（阈值 `1e-6`、`time_scalar` 7 位小数，保留 6 小时录制 `46 ppm = 1.000046` 等微变速）；
- 标准 RFC 8089 `file:///...` 中文路径 URL 编码；
- 保留原片时间码余量（`source_range` + `available_range`）与多机位堆叠音视频轨。
"""

from __future__ import annotations

from fractions import Fraction
import math
from pathlib import Path
from typing import Any
from urllib.parse import quote
import xml.etree.ElementTree as ET

from canonical_timeline import (
    CanonicalTimeline,
    MediaClipItem,
    SubtitleItem,
    TimelineMarker,
    partition_non_overlapping_lanes,
)

_SPEED_EPSILON = 1e-6

_FCPXML_FPS_SUFFIX: dict[tuple[int, int], str] = {
    (24000, 1001): "2398",
    (24, 1): "24",
    (25, 1): "25",
    (30000, 1001): "2997",
    (30, 1): "30",
    (50, 1): "50",
    (60000, 1001): "5994",
    (60, 1): "60",
}

_FCPXML_RES_PREFIX: dict[tuple[int, int], str] = {
    (1280, 720): "FFVideoFormat720p",
    (1920, 1080): "FFVideoFormat1080p",
    (3840, 2160): "FFVideoFormat3840x2160p",
}

_XMEML_MARKER_RGB: dict[str, tuple[int, int, int]] = {
    "BLUE": (66, 133, 244),
    "YELLOW": (244, 180, 0),
    "RED": (219, 68, 55),
    "PURPLE": (156, 39, 176),
}


def resolve_fcpxml_format_name(width: int, height: int, fps_num: int, fps_den: int) -> str:
    """按 Apple Final Cut Pro 官方 FCPXML 规范映射标准分辨率与帧率格式预设名。"""

    frac = Fraction(max(1, int(fps_num)), max(1, int(fps_den)))
    res_prefix = _FCPXML_RES_PREFIX.get((int(width), int(height)))
    fps_suffix = _FCPXML_FPS_SUFFIX.get((frac.numerator, frac.denominator))
    if res_prefix and fps_suffix:
        return f"{res_prefix}{fps_suffix}"
    return "FFVideoFormatRateUndefined"


def resolve_rational_fps(fps: float) -> tuple[int, int]:
    """将浮点帧率规范化为精确有理数 `(num, den)`（兼容 NTSC 23.976 / 29.97 / 59.94）。"""

    f = float(fps or 30.0)
    ntsc_candidates = (
        (24000, 1001),
        (30000, 1001),
        (60000, 1001),
    )
    for num, den in ntsc_candidates:
        if abs(f - (num / den)) < 0.015:
            return (num, den)
    rounded = max(1, int(round(f)))
    return (rounded, 1)


def ms_to_frames(ms: int, fps: float) -> int:
    """毫秒转整数帧数。"""

    return max(0, int(round((ms / 1000.0) * float(fps))))


def frames_to_fcpxml_time(frames: int, fps_num: int, fps_den: int) -> str:
    """将帧数格式化为 FCPXML 标准有理数时间串（如 `1500/30s` 或 `100100/30000s`）。"""

    if frames == 0:
        return "0s"
    frac = Fraction(frames * fps_den, fps_num)
    if frac.denominator == 1:
        return f"{frac.numerator}s"
    return f"{frac.numerator}/{frac.denominator}s"


def path_to_file_url(media_path: str) -> str:
    """将本地路径（含中文/空格）规范化为 RFC 8089 `file:///...` URL。"""

    if not media_path:
        return "file:///missing"
    if media_path.startswith("file://"):
        return media_path
    p = Path(media_path).expanduser()
    posix = p.as_posix()
    if not posix.startswith("/"):
        posix = "/" + posix
    return "file://" + quote(posix, safe="/:@-._~!$&'()*+,;=")


def _compensated_frame_spans(clips: list[MediaClipItem], fps: float) -> list[tuple[int, int]]:
    """对连续片段执行累计帧边界误差补偿，保证紧邻片段零 1 帧缝隙。"""

    result: list[tuple[int, int]] = []
    prev_end_ms: int | None = None
    prev_end_f = 0

    for clip in clips:
        s_f = ms_to_frames(clip.timeline_start_ms, fps)
        e_f = ms_to_frames(clip.timeline_end_ms, fps)
        if prev_end_ms is not None and abs(clip.timeline_start_ms - prev_end_ms) <= 2:
            # 紧邻无缝衔接：强制与上一段终点帧完全一致
            s_f = prev_end_f
        if e_f <= s_f:
            e_f = s_f + 1
        result.append((s_f, e_f))
        prev_end_ms = clip.timeline_end_ms
        prev_end_f = e_f
    return result


# ============ 1. OpenTimelineIO (.otio) JSON 导出器 ============


def _otio_rt(frames: int, fps: float) -> dict[str, Any]:
    return {"OTIO_SCHEMA": "RationalTime.1", "rate": float(fps), "value": float(frames)}


def _otio_range(start_frames: int, dur_frames: int, fps: float) -> dict[str, Any]:
    return {
        "OTIO_SCHEMA": "TimeRange.1",
        "start_time": _otio_rt(start_frames, fps),
        "duration": _otio_rt(max(1, dur_frames), fps),
    }


def _otio_marker(m: TimelineMarker, fps: float) -> dict[str, Any]:
    s_f = ms_to_frames(m.start_ms, fps)
    d_f = ms_to_frames(m.duration_ms, fps)
    return {
        "OTIO_SCHEMA": "Marker.1",
        "name": m.name,
        "color": m.color,
        "marked_range": {
            "OTIO_SCHEMA": "TimeRange.1",
            "start_time": _otio_rt(s_f, fps),
            "duration": _otio_rt(d_f, fps),
        },
        "metadata": {"talkcut": {"kind": m.kind, "note": m.note}},
    }


def _otio_track_from_clips(
    name: str,
    kind: str,
    clips: list[MediaClipItem],
    fps: float,
    *,
    markers: list[TimelineMarker] = (),
) -> dict[str, Any]:
    is_audio = str(kind).strip().lower() == "audio"
    children: list[dict[str, Any]] = []
    spans = _compensated_frame_spans(clips, fps)
    cursor_f = 0

    for clip, (t_start_f, t_end_f) in zip(clips, spans):
        if t_start_f > cursor_f:
            children.append(
                {
                    "OTIO_SCHEMA": "Gap.1",
                    "name": "",
                    "source_range": _otio_range(0, t_start_f - cursor_f, fps),
                    "effects": [],
                    "markers": [],
                    "metadata": {},
                }
            )
            cursor_f = t_start_f

        dur_f = max(1, t_end_f - t_start_f)
        src_start_f = ms_to_frames(clip.source_start_ms, fps)
        declared_avail_f = ms_to_frames(clip.available_duration_ms, fps)
        if declared_avail_f > src_start_f and clip.source_end_ms <= clip.available_duration_ms:
            avail_f = declared_avail_f
            src_dur_f = min(dur_f, max(1, avail_f - src_start_f))
        else:
            avail_f = max(src_start_f + dur_f, declared_avail_f)
            src_dur_f = dur_f

        effects: list[dict[str, Any]] = []
        if abs(clip.speed - 1.0) > _SPEED_EPSILON:
            speed_label = f"Speed {clip.speed:.6f}x" if abs(clip.speed - 1.0) < 0.001 else f"Speed {clip.speed:.2f}x"
            effects.append(
                {
                    "OTIO_SCHEMA": "LinearTimeWarp.1",
                    "name": speed_label,
                    "effect_name": "LinearTimeWarp",
                    "time_scalar": round(clip.speed, 7),
                    "metadata": {},
                }
            )

        clip_enabled = bool(clip.enabled and (not clip.muted if is_audio else True))
        clip_meta: dict[str, Any] = {
            "clip_id": clip.clip_id,
            "muted": clip.muted,
            "enabled": clip.enabled,
            "gain_db": clip.gain_db,
            "fade_in_ms": clip.fade_in_ms,
            "fade_out_ms": clip.fade_out_ms,
            "placement_mode": clip.placement_mode,
            **clip.metadata,
        }
        if clip.transform is not None:
            clip_meta["transform"] = {
                "mode": clip.transform.mode,
                "crop_rect": list(clip.transform.crop_rect),
                "scale": clip.transform.scale,
                "offset_x_norm": clip.transform.offset_x_norm,
                "offset_y_norm": clip.transform.offset_y_norm,
            }

        children.append(
            {
                "OTIO_SCHEMA": "Clip.1",
                "name": clip.name,
                "enabled": clip_enabled,
                "source_range": _otio_range(src_start_f, src_dur_f, fps),
                "media_reference": {
                    "OTIO_SCHEMA": "ExternalReference.1",
                    "name": Path(clip.media_path).name if clip.media_path else clip.name,
                    "target_url": path_to_file_url(clip.media_path),
                    "available_range": _otio_range(0, avail_f, fps),
                    "metadata": {},
                },
                "effects": effects,
                "markers": [],
                "metadata": {"talkcut": clip_meta},
            }
        )
        cursor_f = max(cursor_f, t_end_f)

    return {
        "OTIO_SCHEMA": "Track.1",
        "name": name,
        "kind": kind,
        "children": children,
        "effects": [],
        "markers": [_otio_marker(m, fps) for m in markers],
        "metadata": {},
    }


def _otio_subtitle_track(subs: list[SubtitleItem], fps: float) -> dict[str, Any]:
    children: list[dict[str, Any]] = []
    cursor_f = 0
    for sub in subs:
        s_f = ms_to_frames(sub.start_ms, fps)
        e_f = max(s_f + 1, ms_to_frames(sub.end_ms, fps))
        if s_f > cursor_f:
            children.append(
                {
                    "OTIO_SCHEMA": "Gap.1",
                    "name": "",
                    "source_range": _otio_range(0, s_f - cursor_f, fps),
                    "effects": [],
                    "markers": [],
                    "metadata": {},
                }
            )
            cursor_f = s_f
        dur_f = max(1, e_f - s_f)
        children.append(
            {
                "OTIO_SCHEMA": "Clip.1",
                "name": sub.text[:36],
                "enabled": True,
                "source_range": _otio_range(0, dur_f, fps),
                "media_reference": {
                    "OTIO_SCHEMA": "GeneratorReference.1",
                    "name": sub.sub_id,
                    "generator_kind": "TalkCutSubtitle",
                    "parameters": {
                        "text": sub.text,
                        "font_family": sub.font_family,
                        "font_size": sub.font_size,
                        "y_norm": sub.y_norm,
                        "highlight_keywords": sub.highlight_keywords,
                        "speaker_id": sub.speaker_id,
                    },
                    "available_range": _otio_range(0, dur_f, fps),
                    "metadata": {},
                },
                "effects": [],
                "markers": [],
                "metadata": {"talkcut": {"sub_id": sub.sub_id, "highlight_keywords": sub.highlight_keywords}},
            }
        )
        cursor_f = e_f

    return {
        "OTIO_SCHEMA": "Track.1",
        "name": "T1 Subtitles",
        "kind": "Video",
        "children": children,
        "effects": [],
        "markers": [],
        "metadata": {"talkcut": {"track_role": "subtitles"}},
    }


def build_otio_dict(timeline: CanonicalTimeline) -> dict[str, Any]:
    """生成 100% 符合 OpenTimelineIO 规范的多轨时间轴 JSON 字典（无扩展轨时严格保持 7 轨）。"""

    fps = timeline.fps
    tracks: list[dict[str, Any]] = [
        _otio_track_from_clips("V1 A-Roll (Dialogue)", "Video", timeline.v1_aroll, fps, markers=timeline.markers),
    ]
    for track_name, extra_clips in timeline.extra_video_tracks:
        tracks.append(_otio_track_from_clips(track_name, "Video", extra_clips, fps))
    tracks.extend(
        [
            _otio_track_from_clips("V2 B-Roll", "Video", timeline.v2_broll, fps),
            _otio_track_from_clips("V3 Motion & Graphic", "Video", timeline.v3_overlay, fps),
            _otio_subtitle_track(timeline.t1_subtitles, fps),
            _otio_track_from_clips("A1 Voice", "Audio", timeline.a1_voice, fps),
        ]
    )
    for track_name, extra_clips in timeline.extra_audio_tracks:
        tracks.append(_otio_track_from_clips(track_name, "Audio", extra_clips, fps))
    tracks.append(_otio_track_from_clips("A2 SFX", "Audio", timeline.a2_sfx, fps))
    bgm_lanes = partition_non_overlapping_lanes(timeline.a3_bgm, fps=fps)
    for lane_idx, lane_clips in enumerate(bgm_lanes):
        track_label = "A3 BGM" if lane_idx == 0 else f"A3 BGM {lane_idx + 1}"
        tracks.append(_otio_track_from_clips(track_label, "Audio", lane_clips, fps))

    return {
        "OTIO_SCHEMA": "Timeline.1",
        "name": timeline.name,
        "global_start_time": _otio_rt(0, fps),
        "tracks": {
            "OTIO_SCHEMA": "Stack.1",
            "name": "tracks",
            "children": tracks,
            "effects": [],
            "markers": [_otio_marker(m, fps) for m in timeline.markers],
            "metadata": {},
        },
        "metadata": {
            **timeline.metadata,
            "talkcut_canvas": {
                "width": timeline.target_width,
                "height": timeline.target_height,
                "fps": fps,
                "duration_ms": timeline.duration_ms,
            },
        },
    }


def export_otio(timeline: CanonicalTimeline, out_path: Path) -> dict[str, Any]:
    """写出标准 `.otio` 文件；若环境中安装了 `opentimelineio` 则顺带执行读回校验。"""

    import json

    out_path.parent.mkdir(parents=True, exist_ok=True)
    otio_obj = build_otio_dict(timeline)
    expected_track_count = len(otio_obj["tracks"]["children"])
    serialized = json.dumps(otio_obj, ensure_ascii=False, indent=2) + "\n"
    out_path.write_text(serialized, encoding="utf-8")

    otio_lib_verified = False
    try:
        import opentimelineio as otio  # type: ignore[import-not-found]

        loaded = otio.adapters.read_from_file(str(out_path))
        otio_lib_verified = loaded is not None and len(loaded.tracks) == expected_track_count
    except Exception:
        otio_lib_verified = False

    return {
        "format": "otio",
        "path": str(out_path),
        "track_count": expected_track_count,
        "marker_count": len(timeline.markers),
        "otio_lib_verified": otio_lib_verified,
        "degradations": [],
    }


# ============ 2. 标准 FCPXML v1.10 (.fcpxml) 导出器 ============


def _append_fcpxml_timemap(
    clip_el: ET.Element,
    clip: MediaClipItem,
    dur_f: int,
    fps: float,
    fps_num: int,
    fps_den: int,
) -> None:
    """为变速片段（含微漂移 > 1e-6）写入合法的 FCPXML `<timeMap>`。"""

    if abs(clip.speed - 1.0) <= _SPEED_EPSILON:
        return
    tmap = ET.SubElement(clip_el, "timeMap")
    ET.SubElement(tmap, "timept", {"time": "0s", "value": "0s", "interp": "linear"})
    src_dur_f = max(1, ms_to_frames(clip.source_duration_ms, fps))
    if src_dur_f != dur_f:
        val_str = frames_to_fcpxml_time(src_dur_f, fps_num, fps_den)
    else:
        # 微漂移（如 46 ppm）在短段内整帧重合时，用高精度有理数表达精确变速比
        scaled_frac = Fraction(dur_f * fps_den, fps_num) * Fraction(int(round(clip.speed * 1_000_000)), 1_000_000)
        val_str = f"{scaled_frac.numerator}s" if scaled_frac.denominator == 1 else f"{scaled_frac.numerator}/{scaled_frac.denominator}s"
    ET.SubElement(
        tmap,
        "timept",
        {
            "time": frames_to_fcpxml_time(dur_f, fps_num, fps_den),
            "value": val_str,
            "interp": "linear",
        },
    )


def build_fcpxml_string(timeline: CanonicalTimeline) -> str:
    """纯 stdlib 生成 Final Cut Pro 10.6+ / DaVinci Resolve 18+ 原生兼容的 FCPXML v1.10 XML。

    严格轨道 lane 约定：
    - 单机位：spine=V1+A1，V2 B-Roll=`lane="1"`，V3 Overlay=`lane="2"`，T1 Subtitles=`lane="3"`，A2 SFX=`lane="-1"`，A3 BGM=`lane="-2"`；
    - 多机位：spine=V1（静音），扩展视频机位依次挂载 `lane="1"`, `lane="2"`, ...，独立分轨音频依次挂载 `lane="-1"`, `lane="-2"`, `lane="-3"`, ...（禁用/静音参考轨带 `enabled="0"` + `-96dB`）。
    """

    fps = timeline.fps
    fps_num, fps_den = resolve_rational_fps(fps)
    frame_dur = f"{fps_den}/{fps_num}s"
    is_multicam = bool(timeline.metadata.get("multicam"))
    emit_discrete_audio = (
        bool(timeline.extra_audio_tracks)
        or is_multicam
        or any(c.muted for c in timeline.v1_aroll)
    )

    root = ET.Element("fcpxml", {"version": "1.10"})
    resources = ET.SubElement(root, "resources")

    ET.SubElement(
        resources,
        "format",
        {
            "id": "r1",
            "name": resolve_fcpxml_format_name(timeline.target_width, timeline.target_height, fps_num, fps_den),
            "frameDuration": frame_dur,
            "width": str(timeline.target_width),
            "height": str(timeline.target_height),
            "colorSpace": "1-1-1 (Rec. 709)",
        },
    )
    # 供 T1 原生可编辑字幕使用的基础标题效果引用
    ET.SubElement(
        resources,
        "effect",
        {
            "id": "r_title",
            "name": "Basic Title",
            "uid": ".../Titles.localized/Bumper:Opener.localized/Basic Title.localized/Basic Title.moti",
        },
    )

    # 注册去重后的全部媒体资源 <asset>
    asset_ids: dict[str, str] = {}
    next_r = 2

    def _register_asset(clip: MediaClipItem, *, has_video: bool, has_audio: bool) -> str:
        nonlocal next_r
        key = f"{clip.media_path}|{int(has_video)}|{int(has_audio)}"
        if key in asset_ids:
            return asset_ids[key]
        rid = f"r{next_r}"
        next_r += 1
        avail_f = max(1, ms_to_frames(clip.available_duration_ms, fps))
        asset_el = ET.SubElement(
            resources,
            "asset",
            {
                "id": rid,
                "name": Path(clip.media_path).name if clip.media_path else clip.name,
                "start": "0s",
                "duration": frames_to_fcpxml_time(avail_f, fps_num, fps_den),
                "hasVideo": "1" if has_video else "0",
                "hasAudio": "1" if has_audio else "0",
                "format": "r1",
            },
        )
        ET.SubElement(asset_el, "media-rep", {"kind": "original-media", "src": path_to_file_url(clip.media_path)})
        asset_ids[key] = rid
        return rid

    for c in timeline.v1_aroll:
        _register_asset(c, has_video=True, has_audio=not c.muted)
    for _track_name, clips in timeline.extra_video_tracks:
        for c in clips:
            _register_asset(c, has_video=True, has_audio=not c.muted)
    for c in timeline.v2_broll:
        _register_asset(c, has_video=True, has_audio=False)
    for c in timeline.v3_overlay:
        _register_asset(c, has_video=True, has_audio=False)
    if emit_discrete_audio:
        for c in timeline.a1_voice:
            _register_asset(c, has_video=False, has_audio=True)
    for _track_name, clips in timeline.extra_audio_tracks:
        for c in clips:
            _register_asset(c, has_video=False, has_audio=True)
    for c in timeline.a2_sfx:
        _register_asset(c, has_video=False, has_audio=True)
    for c in timeline.a3_bgm:
        _register_asset(c, has_video=False, has_audio=True)

    library = ET.SubElement(root, "library")
    event = ET.SubElement(library, "event", {"name": timeline.project_id})
    project = ET.SubElement(event, "project", {"name": timeline.name})
    total_f = max(1, ms_to_frames(timeline.duration_ms, fps))
    sequence = ET.SubElement(
        project,
        "sequence",
        {
            "format": "r1",
            "duration": frames_to_fcpxml_time(total_f, fps_num, fps_den),
            "tcStart": "0s",
            "tcFormat": "NDF",
            "audioLayout": "stereo",
            "audioRate": "48k",
        },
    )
    spine = ET.SubElement(sequence, "spine")

    # 主轨 V1 (A-Roll) + 挂载全部辅轨/标记点到对应锚点片段或 Gap
    v1_spans = _compensated_frame_spans(timeline.v1_aroll, fps)
    v1_elements: list[tuple[int, int, int, ET.Element]] = []
    cursor_f = 0

    for clip, (t_start_f, t_end_f) in zip(timeline.v1_aroll, v1_spans):
        if t_start_f > cursor_f:
            gap_el = ET.SubElement(
                spine,
                "gap",
                {
                    "name": "Gap",
                    "offset": frames_to_fcpxml_time(cursor_f, fps_num, fps_den),
                    "start": "0s",
                    "duration": frames_to_fcpxml_time(t_start_f - cursor_f, fps_num, fps_den),
                },
            )
            v1_elements.append((cursor_f, t_start_f, 0, gap_el))
            cursor_f = t_start_f

        rid = _register_asset(clip, has_video=True, has_audio=not clip.muted)
        src_start_f = ms_to_frames(clip.source_start_ms, fps)
        dur_f = max(1, t_end_f - t_start_f)
        clip_attrs = {
            "name": clip.name,
            "ref": rid,
            "offset": frames_to_fcpxml_time(t_start_f, fps_num, fps_den),
            "start": frames_to_fcpxml_time(src_start_f, fps_num, fps_den),
            "duration": frames_to_fcpxml_time(dur_f, fps_num, fps_den),
            "tcFormat": "NDF",
        }
        if not clip.enabled:
            clip_attrs["enabled"] = "0"
        clip_el = ET.SubElement(spine, "asset-clip", clip_attrs)
        # FCPXML 1.10 DTD 顺序：%timing-params; (<timeMap>) -> %intrinsic-params-video; (<adjust-transform>) -> %intrinsic-params-audio; (<adjust-volume>) -> %anchor_item; -> %marker_item;
        _append_fcpxml_timemap(clip_el, clip, dur_f, fps, fps_num, fps_den)
        if clip.transform is not None and (
            clip.transform.scale != 1.0 or clip.transform.offset_x_norm != 0.0 or clip.transform.offset_y_norm != 0.0
        ):
            ET.SubElement(
                clip_el,
                "adjust-transform",
                {
                    "position": f"{clip.transform.offset_x_norm * 50.0:.2f} {clip.transform.offset_y_norm * 50.0:.2f}",
                    "scale": f"{clip.transform.scale:.4f} {clip.transform.scale:.4f}",
                },
            )
        if clip.muted:
            ET.SubElement(clip_el, "adjust-volume", {"amount": "-96dB"})
        v1_elements.append((t_start_f, t_end_f, src_start_f, clip_el))
        cursor_f = t_end_f

    if cursor_f < total_f and (is_multicam or timeline.extra_video_tracks or timeline.extra_audio_tracks):
        tail_gap = ET.SubElement(
            spine,
            "gap",
            {
                "name": "Gap",
                "offset": frames_to_fcpxml_time(cursor_f, fps_num, fps_den),
                "start": "0s",
                "duration": frames_to_fcpxml_time(total_f - cursor_f, fps_num, fps_den),
            },
        )
        v1_elements.append((cursor_f, total_f, 0, tail_gap))

    # 寻找承接辅轨 lane 与 marker 的宿主主轨片段（若无 V1 则兜底放 gap）
    if not v1_elements:
        gap_el = ET.SubElement(
            spine,
            "gap",
            {"name": "BaseGap", "offset": "0s", "start": "0s", "duration": frames_to_fcpxml_time(total_f, fps_num, fps_den)},
        )
        v1_elements.append((0, total_f, 0, gap_el))

    def _find_host(at_frame: int) -> tuple[int, int, ET.Element]:
        for s_f, e_f, src_s_f, el in v1_elements:
            if s_f <= at_frame < e_f:
                return s_f, src_s_f, el
        s_f, _e_f, src_s_f, el = v1_elements[0]
        return s_f, src_s_f, el

    # 挂载多机位扩展视频轨（lane="1", "2", ...）
    next_v_lane = 1
    for _track_name, clips in timeline.extra_video_tracks:
        lane_str = str(next_v_lane)
        next_v_lane += 1
        spans = _compensated_frame_spans(clips, fps)
        for clip, (s_f, e_f) in zip(clips, spans):
            d_f = max(1, e_f - s_f)
            host_s, host_src_s, host_el = _find_host(s_f)
            rel_off = host_src_s + (s_f - host_s)
            rid = _register_asset(clip, has_video=True, has_audio=not clip.muted)
            v_attrs = {
                "name": clip.name,
                "lane": lane_str,
                "ref": rid,
                "offset": frames_to_fcpxml_time(max(0, rel_off), fps_num, fps_den),
                "start": frames_to_fcpxml_time(ms_to_frames(clip.source_start_ms, fps), fps_num, fps_den),
                "duration": frames_to_fcpxml_time(d_f, fps_num, fps_den),
            }
            if not clip.enabled:
                v_attrs["enabled"] = "0"
            v_el = ET.SubElement(host_el, "asset-clip", v_attrs)
            _append_fcpxml_timemap(v_el, clip, d_f, fps, fps_num, fps_den)
            if clip.transform is not None and (
                clip.transform.scale != 1.0 or clip.transform.offset_x_norm != 0.0 or clip.transform.offset_y_norm != 0.0
            ):
                ET.SubElement(
                    v_el,
                    "adjust-transform",
                    {
                        "position": f"{clip.transform.offset_x_norm * 50.0:.2f} {clip.transform.offset_y_norm * 50.0:.2f}",
                        "scale": f"{clip.transform.scale:.4f} {clip.transform.scale:.4f}",
                    },
                )
            if clip.muted:
                ET.SubElement(v_el, "adjust-volume", {"amount": "-96dB"})

    # 挂载 V2 B-Roll (无扩展视频轨时 lane="1", 强制静音)
    broll_lane = str(next_v_lane)
    overlay_lane = str(next_v_lane + 1)
    subtitle_lane = str(next_v_lane + 2)

    for clip in timeline.v2_broll:
        s_f = ms_to_frames(clip.timeline_start_ms, fps)
        d_f = max(1, ms_to_frames(clip.timeline_duration_ms, fps))
        host_s, host_src_s, host_el = _find_host(s_f)
        rel_off = host_src_s + (s_f - host_s)
        rid = _register_asset(clip, has_video=True, has_audio=False)
        br_attrs = {
            "name": clip.name,
            "lane": broll_lane,
            "ref": rid,
            "offset": frames_to_fcpxml_time(max(0, rel_off), fps_num, fps_den),
            "start": frames_to_fcpxml_time(ms_to_frames(clip.source_start_ms, fps), fps_num, fps_den),
            "duration": frames_to_fcpxml_time(d_f, fps_num, fps_den),
        }
        if not clip.enabled:
            br_attrs["enabled"] = "0"
        br_el = ET.SubElement(host_el, "asset-clip", br_attrs)
        _append_fcpxml_timemap(br_el, clip, d_f, fps, fps_num, fps_den)
        ET.SubElement(br_el, "adjust-volume", {"amount": "-96dB"})

    # 挂载 V3 Motion & Graphic (无扩展视频轨时 lane="2")
    for clip in timeline.v3_overlay:
        s_f = ms_to_frames(clip.timeline_start_ms, fps)
        d_f = max(1, ms_to_frames(clip.timeline_duration_ms, fps))
        host_s, host_src_s, host_el = _find_host(s_f)
        rel_off = host_src_s + (s_f - host_s)
        rid = _register_asset(clip, has_video=True, has_audio=False)
        ov_attrs = {
            "name": clip.name,
            "lane": overlay_lane,
            "ref": rid,
            "offset": frames_to_fcpxml_time(max(0, rel_off), fps_num, fps_den),
            "start": frames_to_fcpxml_time(ms_to_frames(clip.source_start_ms, fps), fps_num, fps_den),
            "duration": frames_to_fcpxml_time(d_f, fps_num, fps_den),
        }
        if not clip.enabled:
            ov_attrs["enabled"] = "0"
        ET.SubElement(host_el, "asset-clip", ov_attrs)

    # 挂载 T1 原生可编辑字幕 (无扩展视频轨时 lane="3")
    for idx, sub in enumerate(timeline.t1_subtitles, start=1):
        s_f = ms_to_frames(sub.start_ms, fps)
        d_f = max(1, ms_to_frames(sub.end_ms - sub.start_ms, fps))
        host_s, host_src_s, host_el = _find_host(s_f)
        rel_off = host_src_s + (s_f - host_s)
        title_el = ET.SubElement(
            host_el,
            "title",
            {
                "name": f"Sub {idx:03d}",
                "lane": subtitle_lane,
                "ref": "r_title",
                "offset": frames_to_fcpxml_time(max(0, rel_off), fps_num, fps_den),
                "duration": frames_to_fcpxml_time(d_f, fps_num, fps_den),
                "start": "0s",
            },
        )
        style_id = f"ts_{idx}"
        text_el = ET.SubElement(title_el, "text")
        ts_ref = ET.SubElement(text_el, "text-style", {"ref": style_id})
        ts_ref.text = sub.text
        ts_def = ET.SubElement(title_el, "text-style-def", {"id": style_id})
        ET.SubElement(
            ts_def,
            "text-style",
            {
                "font": sub.font_family,
                "fontSize": str(sub.font_size),
                "fontColor": "1 1 1 1",
                "alignment": "center",
            },
        )

    # 挂载独立音频轨（多机位 A1/A2/A3 Ref 依次 lane="-1", "-2", "-3"；单机位保持 A2 SFX="-1", A3 BGM="-2"）
    next_a_lane = -1
    audio_lane_groups: list[list[MediaClipItem]] = []
    if emit_discrete_audio and timeline.a1_voice:
        audio_lane_groups.append(timeline.a1_voice)
    for _track_name, clips in timeline.extra_audio_tracks:
        audio_lane_groups.append(clips)
    if timeline.a2_sfx:
        audio_lane_groups.append(timeline.a2_sfx)
    if timeline.a3_bgm:
        for lane_clips in partition_non_overlapping_lanes(timeline.a3_bgm, fps=fps):
            if lane_clips:
                audio_lane_groups.append(lane_clips)

    for clips in audio_lane_groups:
        lane_str = str(next_a_lane)
        next_a_lane -= 1
        spans = _compensated_frame_spans(clips, fps)
        for clip, (s_f, e_f) in zip(clips, spans):
            d_f = max(1, e_f - s_f)
            host_s, host_src_s, host_el = _find_host(s_f)
            rel_off = host_src_s + (s_f - host_s)
            rid = _register_asset(clip, has_video=False, has_audio=True)
            a_attrs = {
                "name": clip.name,
                "lane": lane_str,
                "ref": rid,
                "offset": frames_to_fcpxml_time(max(0, rel_off), fps_num, fps_den),
                "start": frames_to_fcpxml_time(ms_to_frames(clip.source_start_ms, fps), fps_num, fps_den),
                "duration": frames_to_fcpxml_time(d_f, fps_num, fps_den),
            }
            if not clip.enabled:
                a_attrs["enabled"] = "0"
            a_el = ET.SubElement(host_el, "asset-clip", a_attrs)
            _append_fcpxml_timemap(a_el, clip, d_f, fps, fps_num, fps_den)
            vol_str = "-96dB" if (clip.muted or not clip.enabled) else f"{clip.gain_db:.1f}dB"
            ET.SubElement(a_el, "adjust-volume", {"amount": vol_str})

    # 挂载 Markers（章节/金句/导播预警/PURPLE 敏感红区）
    for m in timeline.markers:
        s_f = ms_to_frames(m.start_ms, fps)
        d_f = max(1, ms_to_frames(m.duration_ms, fps)) if m.duration_ms > 0 else 1
        host_s, host_src_s, host_el = _find_host(s_f)
        rel_start = max(0, host_src_s + (s_f - host_s))
        attrs = {
            "start": frames_to_fcpxml_time(rel_start, fps_num, fps_den),
            "duration": frames_to_fcpxml_time(d_f, fps_num, fps_den),
            "value": m.name,
        }
        note_parts: list[str] = []
        if m.color == "PURPLE" or m.kind == "redaction":
            note_parts.append(f"[{m.color}:{m.kind}]")
        elif is_multicam:
            note_parts.append(f"[{m.color}]")
        if m.note:
            note_parts.append(m.note)
        if note_parts:
            attrs["note"] = " ".join(note_parts)
        ET.SubElement(host_el, "marker", attrs)

    ET.indent(root, space="  ")
    xml_body = ET.tostring(root, encoding="unicode", xml_declaration=False)
    full_xml = '<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE fcpxml>\n' + xml_body + "\n"
    # 导出前强校验 XML 良构
    ET.fromstring(full_xml)
    return full_xml


def export_fcpxml(timeline: CanonicalTimeline, out_path: Path) -> dict[str, Any]:
    """写出标准 FCPXML v1.10 文件并校验良构性。"""

    out_path.parent.mkdir(parents=True, exist_ok=True)
    xml_text = build_fcpxml_string(timeline)
    out_path.write_text(xml_text, encoding="utf-8")
    return {
        "format": "fcpxml",
        "path": str(out_path),
        "version": "1.10",
        "track_count": 7 + len(timeline.extra_video_tracks) + len(timeline.extra_audio_tracks),
        "marker_count": len(timeline.markers),
        "degradations": [],
    }


# ============ 3. Final Cut Pro 7 XML (xmeml v5) 导出器（Premiere Pro 24/25/26 & Resolve 兼容） ============


def _append_xmeml_rate(parent: ET.Element, timebase: int, is_ntsc: bool) -> ET.Element:
    rate_el = ET.SubElement(parent, "rate")
    ET.SubElement(rate_el, "timebase").text = str(timebase)
    ET.SubElement(rate_el, "ntsc").text = "TRUE" if is_ntsc else "FALSE"
    return rate_el


def build_xmeml_string(timeline: CanonicalTimeline) -> str:
    """纯 stdlib 生成 Adobe Premiere Pro 24/25/26 & DaVinci Resolve 兼容的 FCP7 XML (`<xmeml version="5">`)。"""

    fps = timeline.fps
    fps_num, fps_den = resolve_rational_fps(fps)
    is_ntsc = fps_den == 1001
    timebase = max(1, int(round(fps_num / float(max(1, fps_den)))))
    total_f = max(1, ms_to_frames(timeline.duration_ms, fps))

    root = ET.Element("xmeml", {"version": "5"})
    seq = ET.SubElement(root, "sequence", {"id": "sequence-1"})
    ET.SubElement(seq, "name").text = timeline.name
    ET.SubElement(seq, "duration").text = str(total_f)
    _append_xmeml_rate(seq, timebase, is_ntsc)

    tc_el = ET.SubElement(seq, "timecode")
    _append_xmeml_rate(tc_el, timebase, is_ntsc)
    ET.SubElement(tc_el, "string").text = "00:00:00:00"
    ET.SubElement(tc_el, "frame").text = "0"
    ET.SubElement(tc_el, "displayformat").text = "NDF"

    media_el = ET.SubElement(seq, "media")
    clipitem_counter = 0
    file_counter = 0

    def _emit_clipitem(
        track_el: ET.Element,
        clip: MediaClipItem,
        t_start_f: int,
        t_end_f: int,
        *,
        is_audio: bool,
    ) -> None:
        nonlocal clipitem_counter, file_counter
        clipitem_counter += 1
        file_counter += 1
        dur_f = max(1, t_end_f - t_start_f)
        src_start_f = ms_to_frames(clip.source_start_ms, fps)
        src_end_f = max(src_start_f + 1, src_start_f + dur_f)
        avail_f = max(src_end_f, ms_to_frames(clip.available_duration_ms, fps))

        item_active = bool(clip.enabled and (not clip.muted if is_audio else True))
        ci = ET.SubElement(track_el, "clipitem", {"id": f"clipitem-{clipitem_counter}"})
        ET.SubElement(ci, "name").text = clip.name
        ET.SubElement(ci, "enabled").text = "TRUE" if item_active else "FALSE"
        ET.SubElement(ci, "duration").text = str(avail_f)
        _append_xmeml_rate(ci, timebase, is_ntsc)
        ET.SubElement(ci, "start").text = str(t_start_f)
        ET.SubElement(ci, "end").text = str(t_end_f)
        ET.SubElement(ci, "in").text = str(src_start_f)
        ET.SubElement(ci, "out").text = str(src_end_f)

        file_el = ET.SubElement(ci, "file", {"id": f"file-{file_counter}"})
        ET.SubElement(file_el, "name").text = Path(clip.media_path).name if clip.media_path else clip.name
        ET.SubElement(file_el, "pathurl").text = path_to_file_url(clip.media_path)
        _append_xmeml_rate(file_el, timebase, is_ntsc)
        ET.SubElement(file_el, "duration").text = str(avail_f)
        fmedia = ET.SubElement(file_el, "media")
        if is_audio:
            fa = ET.SubElement(fmedia, "audio")
            fs = ET.SubElement(fa, "samplecharacteristics")
            ET.SubElement(fs, "depth").text = "16"
            ET.SubElement(fs, "samplerate").text = "48000"
            ET.SubElement(fa, "channelcount").text = "1"
            st = ET.SubElement(ci, "sourcetrack")
            ET.SubElement(st, "mediatype").text = "audio"
            ET.SubElement(st, "trackindex").text = "1"
            if (not item_active) or clip.gain_db != 0.0:
                flt = ET.SubElement(ci, "filter")
                eff = ET.SubElement(flt, "effect")
                ET.SubElement(eff, "name").text = "Audio Levels"
                ET.SubElement(eff, "effectid").text = "audiolevels"
                ET.SubElement(eff, "effectcategory").text = "audiolevels"
                ET.SubElement(eff, "effecttype").text = "audiolevels"
                ET.SubElement(eff, "mediatype").text = "audio"
                param = ET.SubElement(eff, "parameter")
                ET.SubElement(param, "name").text = "Level"
                level_val = 0.0 if not item_active else round(10.0 ** (float(clip.gain_db) / 20.0), 4)
                ET.SubElement(param, "value").text = str(level_val)
        else:
            fv = ET.SubElement(fmedia, "video")
            fs = ET.SubElement(fv, "samplecharacteristics")
            _append_xmeml_rate(fs, timebase, is_ntsc)
            ET.SubElement(fs, "width").text = str(timeline.source_width)
            ET.SubElement(fs, "height").text = str(timeline.source_height)

        if abs(clip.speed - 1.0) > _SPEED_EPSILON:
            flt = ET.SubElement(ci, "filter")
            eff = ET.SubElement(flt, "effect")
            ET.SubElement(eff, "name").text = "Time Remap"
            ET.SubElement(eff, "effectid").text = "timeremap"
            ET.SubElement(eff, "effectcategory").text = "motion"
            ET.SubElement(eff, "effecttype").text = "motion"
            ET.SubElement(eff, "mediatype").text = "audio" if is_audio else "video"
            param = ET.SubElement(eff, "parameter")
            ET.SubElement(param, "name").text = "speed"
            ET.SubElement(param, "value").text = str(round(clip.speed * 100.0, 5))

        if clip.metadata:
            comments = ET.SubElement(ci, "comments")
            cam_id = clip.metadata.get("camera_id")
            shot_id = clip.metadata.get("shot_id")
            reason = clip.metadata.get("reason_text")
            if cam_id:
                ET.SubElement(comments, "mastercomment1").text = str(cam_id)
            if shot_id:
                ET.SubElement(comments, "mastercomment2").text = str(shot_id)
            if reason:
                ET.SubElement(comments, "mastercomment3").text = str(reason)

    # Video 轨道集合
    video_el = ET.SubElement(media_el, "video")
    vfmt = ET.SubElement(video_el, "format")
    vsc = ET.SubElement(vfmt, "samplecharacteristics")
    _append_xmeml_rate(vsc, timebase, is_ntsc)
    ET.SubElement(vsc, "width").text = str(timeline.target_width)
    ET.SubElement(vsc, "height").text = str(timeline.target_height)
    ET.SubElement(vsc, "anamorphic").text = "FALSE"
    ET.SubElement(vsc, "pixelaspectratio").text = "square"
    ET.SubElement(vsc, "fielddominance").text = "none"

    video_tracks: list[tuple[str, list[MediaClipItem]]] = [("V1 A-Roll", timeline.v1_aroll)]
    video_tracks.extend(timeline.extra_video_tracks)
    if timeline.v2_broll:
        video_tracks.append(("V2 B-Roll", timeline.v2_broll))
    if timeline.v3_overlay:
        video_tracks.append(("V3 Motion & Graphic", timeline.v3_overlay))

    for track_name, clips in video_tracks:
        track_el = ET.SubElement(video_el, "track", {"name": track_name})
        spans = _compensated_frame_spans(clips, fps)
        for clip, (s_f, e_f) in zip(clips, spans):
            _emit_clipitem(track_el, clip, s_f, e_f, is_audio=False)
        track_enabled = True if not clips else any(c.enabled for c in clips)
        ET.SubElement(track_el, "enabled").text = "TRUE" if track_enabled else "FALSE"
        ET.SubElement(track_el, "locked").text = "FALSE"

    # Audio 轨道集合（严格区分启用的独立 ISO 分轨与静音禁用的参考混音轨）
    audio_el = ET.SubElement(media_el, "audio")
    ET.SubElement(audio_el, "numOutputChannels").text = "2"
    afmt = ET.SubElement(audio_el, "format")
    asc = ET.SubElement(afmt, "samplecharacteristics")
    ET.SubElement(asc, "depth").text = "16"
    ET.SubElement(asc, "samplerate").text = "48000"

    audio_tracks: list[tuple[str, list[MediaClipItem]]] = [("A1 Voice", timeline.a1_voice)]
    audio_tracks.extend(timeline.extra_audio_tracks)
    if timeline.a2_sfx:
        audio_tracks.append(("A2 SFX", timeline.a2_sfx))
    if timeline.a3_bgm:
        for lane_idx, lane_clips in enumerate(partition_non_overlapping_lanes(timeline.a3_bgm, fps=fps)):
            if lane_clips:
                track_label = "A3 BGM" if lane_idx == 0 else f"A3 BGM {lane_idx + 1}"
                audio_tracks.append((track_label, lane_clips))

    for track_name, clips in audio_tracks:
        track_el = ET.SubElement(audio_el, "track", {"name": track_name})
        spans = _compensated_frame_spans(clips, fps)
        for clip, (s_f, e_f) in zip(clips, spans):
            _emit_clipitem(track_el, clip, s_f, e_f, is_audio=True)
        track_enabled = True if not clips else any((c.enabled and not c.muted) for c in clips)
        ET.SubElement(track_el, "enabled").text = "TRUE" if track_enabled else "FALSE"
        ET.SubElement(track_el, "locked").text = "FALSE"

    # 序列级 4 色 Markers
    for m in timeline.markers:
        s_f = ms_to_frames(m.start_ms, fps)
        d_f = ms_to_frames(m.duration_ms, fps) if m.duration_ms > 0 else 0
        out_f = (s_f + d_f) if d_f > 0 else -1
        mk_el = ET.SubElement(seq, "marker")
        comment_text = f"[{m.color}:{m.kind}] {m.note}".strip() if (m.color == "PURPLE" or m.kind == "redaction") else m.note
        ET.SubElement(mk_el, "comment").text = comment_text
        ET.SubElement(mk_el, "name").text = m.name
        ET.SubElement(mk_el, "in").text = str(s_f)
        ET.SubElement(mk_el, "out").text = str(out_f)
        r, g, b = _XMEML_MARKER_RGB.get(m.color.upper(), (66, 133, 244))
        color_el = ET.SubElement(mk_el, "color")
        ET.SubElement(color_el, "alpha").text = "0"
        ET.SubElement(color_el, "red").text = str(r)
        ET.SubElement(color_el, "green").text = str(g)
        ET.SubElement(color_el, "blue").text = str(b)

    ET.indent(root, space="  ")
    xml_body = ET.tostring(root, encoding="unicode", xml_declaration=False)
    full_xml = '<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE xmeml>\n' + xml_body + "\n"
    ET.fromstring(full_xml)
    return full_xml


def export_xmeml(timeline: CanonicalTimeline, out_path: Path) -> dict[str, Any]:
    """写出 FCP7 XML (`xmeml v5`) 工程文件并校验 XML 良构性。"""

    out_path.parent.mkdir(parents=True, exist_ok=True)
    xml_text = build_xmeml_string(timeline)
    out_path.write_text(xml_text, encoding="utf-8")

    video_track_count = 1 + len(timeline.extra_video_tracks) + int(bool(timeline.v2_broll)) + int(bool(timeline.v3_overlay))
    audio_track_count = 1 + len(timeline.extra_audio_tracks) + int(bool(timeline.a2_sfx)) + int(bool(timeline.a3_bgm))
    degradations: list[str] = []
    if timeline.t1_subtitles:
        degradations.append(f"xmeml v5 不承载原生文本字幕轨，已省略 {len(timeline.t1_subtitles)} 条 T1 字幕（请同时导入 SRT）")

    return {
        "format": "xmeml",
        "path": str(out_path),
        "version": "5",
        "track_count": video_track_count + audio_track_count,
        "marker_count": len(timeline.markers),
        "degradations": degradations,
    }


# ============ 4. CMX 3600 (.edl) 导出器 ============


def _frames_to_smpte(frames: int, fps: float) -> str:
    fps_int = max(1, int(round(fps)))
    total_s, ff = divmod(max(0, frames), fps_int)
    hh, rem = divmod(total_s, 3600)
    mm, ss = divmod(rem, 60)
    return f"{hh:02d}:{mm:02d}:{ss:02d}:{ff:02d}"


def _flatten_active_video_clips_for_edl(timeline: CanonicalTimeline) -> tuple[list[MediaClipItem], bool]:
    """为单视频轨 CMX 3600 EDL 展平多机位堆叠轨中的启用激活切点（若发生重叠则高轨道优先）。"""

    multicam_meta = timeline.metadata.get("multicam")
    seq_role = str(multicam_meta.get("sequence_role") or "").strip().lower() if isinstance(multicam_meta, dict) else ""
    if not timeline.extra_video_tracks or seq_role == "sync_map":
        return list(timeline.v1_aroll), False

    track_lists: list[list[MediaClipItem]] = [timeline.v1_aroll] + [clips for _name, clips in timeline.extra_video_tracks]
    candidates: list[tuple[int, MediaClipItem]] = []
    boundaries_set: set[int] = set()
    for prio, track_clips in enumerate(track_lists):
        for clip in track_clips:
            if not clip.enabled or clip.timeline_end_ms <= clip.timeline_start_ms:
                continue
            candidates.append((prio, clip))
            boundaries_set.add(clip.timeline_start_ms)
            boundaries_set.add(clip.timeline_end_ms)

    if not candidates:
        return [], True

    boundaries = sorted(boundaries_set)
    # 逐基本区间取最高轨道（prio 最大）的激活片段，再合并相邻同源段，保证无黑场空洞
    slices: list[tuple[int, int, MediaClipItem]] = []
    for b_s, b_e in zip(boundaries, boundaries[1:]):
        if b_e <= b_s:
            continue
        winner_prio = -1
        winner_clip: MediaClipItem | None = None
        for prio, clip in candidates:
            if clip.timeline_start_ms <= b_s and clip.timeline_end_ms >= b_e and prio >= winner_prio:
                winner_prio = prio
                winner_clip = clip
        if winner_clip is None:
            continue
        if slices and slices[-1][2] is winner_clip and slices[-1][1] == b_s:
            slices[-1] = (slices[-1][0], b_e, winner_clip)
        else:
            slices.append((b_s, b_e, winner_clip))

    flattened: list[MediaClipItem] = []
    for seg_s, seg_e, clip in slices:
        if seg_s == clip.timeline_start_ms and seg_e == clip.timeline_end_ms:
            flattened.append(clip)
            continue
        delta_src_ms = int(round((seg_s - clip.timeline_start_ms) * clip.speed))
        dur_src_ms = max(1, int(round((seg_e - seg_s) * clip.speed)))
        src_s = max(0, clip.source_start_ms + delta_src_ms)
        src_e = src_s + dur_src_ms
        if clip.source_end_ms > src_s:
            src_e = min(clip.source_end_ms, src_e)
        flattened.append(
            MediaClipItem(
                clip_id=clip.clip_id,
                name=clip.name,
                media_path=clip.media_path,
                timeline_start_ms=seg_s,
                timeline_end_ms=seg_e,
                source_start_ms=src_s,
                source_end_ms=max(src_s + 1, src_e),
                available_duration_ms=clip.available_duration_ms,
                speed=clip.speed,
                muted=clip.muted,
                enabled=True,
                gain_db=clip.gain_db,
                fade_in_ms=clip.fade_in_ms,
                fade_out_ms=clip.fade_out_ms,
                placement_mode=clip.placement_mode,
                transform=clip.transform,
                metadata=dict(clip.metadata),
            )
        )
    return flattened, True


def build_cmx3600_edl_string(timeline: CanonicalTimeline) -> str:
    """生成标准 CMX 3600 EDL（单视频轨；多机位堆叠布局自动展平所有启用激活切点，无黑场空洞）。"""

    fps = timeline.fps
    lines = [
        f"TITLE: {timeline.name}",
        "FCM: NON-DROP FRAME",
        "",
    ]

    edl_clips, _flattened = _flatten_active_video_clips_for_edl(timeline)
    v1_spans = _compensated_frame_spans(edl_clips, fps)
    for idx, (clip, (rec_s, rec_e)) in enumerate(zip(edl_clips, v1_spans), start=1):
        src_s = ms_to_frames(clip.source_start_ms, fps)
        src_e = src_s + max(1, rec_e - rec_s)
        reel = f"AX{idx:03d}"[:8].ljust(8)
        lines.append(
            f"{idx:03d}  {reel} AA/V  C        "
            f"{_frames_to_smpte(src_s, fps)} {_frames_to_smpte(src_e, fps)} "
            f"{_frames_to_smpte(rec_s, fps)} {_frames_to_smpte(rec_e, fps)}"
        )
        clip_name = Path(clip.media_path).name if clip.media_path else clip.name
        lines.append(f"* FROM CLIP NAME: {clip_name}")
        if abs(clip.speed - 1.0) > _SPEED_EPSILON:
            lines.append(f"M2   {reel}       {fps * clip.speed:06.2f}                {_frames_to_smpte(src_s, fps)}")
        lines.append("")

    for m in timeline.markers:
        tc = _frames_to_smpte(ms_to_frames(m.start_ms, fps), fps)
        lines.append(f"* MARKER [{m.color}] {tc} {m.name}" + (f" - {m.note}" if m.note else ""))

    return "\n".join(lines).rstrip() + "\n"


def export_edl(timeline: CanonicalTimeline, out_path: Path) -> dict[str, Any]:
    """写出标准 CMX 3600 `.edl` 并明确记录展平/降级清单。"""

    out_path.parent.mkdir(parents=True, exist_ok=True)
    _edl_clips, was_flattened = _flatten_active_video_clips_for_edl(timeline)
    edl_text = build_cmx3600_edl_string(timeline)
    out_path.write_text(edl_text, encoding="utf-8")

    degradations: list[str] = []
    if was_flattened:
        degradations.append(
            f"CMX 3600 EDL 为单视频轨格式，已将多机位堆叠轨（共 {1 + len(timeline.extra_video_tracks)} 轨）的启用激活切点展平至单轨输出（无黑场空洞）"
        )
    else:
        degradations.append("CMX 3600 EDL 仅保留 V1/A1 主轨切点与 Markers")
        if timeline.extra_video_tracks:
            degradations.append(f"已省略 {len(timeline.extra_video_tracks)} 条多机位堆叠扩展视频轨")
    if timeline.extra_audio_tracks:
        degradations.append(f"已省略 {len(timeline.extra_audio_tracks)} 条独立扩展音频轨")
    if timeline.v2_broll:
        degradations.append(f"已省略 {len(timeline.v2_broll)} 条 V2 B-Roll 空镜叠层")
    if timeline.v3_overlay:
        degradations.append(f"已省略 {len(timeline.v3_overlay)} 条 V3 透明动效轨")
    if timeline.t1_subtitles:
        degradations.append(f"已省略 {len(timeline.t1_subtitles)} 条 T1 可编辑字幕轨")
    if timeline.a2_sfx or timeline.a3_bgm:
        degradations.append("已省略 A2 SFX 与 A3 BGM 辅音轨")

    return {
        "format": "edl",
        "path": str(out_path),
        "standard": "CMX 3600",
        "track_count": 2,
        "marker_count": len(timeline.markers),
        "flattened_stacked": was_flattened,
        "degradations": degradations,
    }


__all__ = [
    "build_cmx3600_edl_string",
    "build_fcpxml_string",
    "build_otio_dict",
    "build_xmeml_string",
    "export_edl",
    "export_fcpxml",
    "export_otio",
    "export_xmeml",
    "frames_to_fcpxml_time",
    "ms_to_frames",
    "path_to_file_url",
    "resolve_fcpxml_format_name",
    "resolve_rational_fps",
]
