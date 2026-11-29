"""OpenTimelineIO (`.otio`)、FCPXML v1.10 (`.fcpxml`) 与 CMX 3600 (`.edl`) 导出器。

核心工程亮点：
- **纯 Python stdlib 零第三方包也能 100% 跑通 `.otio`、标准 FCPXML v1.10 与 CMX 3600 `.edl`**；
  若环境中安装了 `opentimelineio`，则自动附带 OTIO 库往返验证！
- 精确有理数时间换算（支持 24/25/30/50/60 及 NTSC `30000/1001`、`60000/1001`）与**累计帧边界误差补偿**，
  保证相邻片段 `k.end == (k+1).start` 零 1 帧缝隙；
- 标准 RFC 8089 `file:///...` 中文路径 URL 编码；
- 保留原片时间码余量（`source_range` + `available_range`）。
"""

from __future__ import annotations

from fractions import Fraction
import math
from pathlib import Path
from typing import Any
from urllib.parse import quote
import xml.etree.ElementTree as ET

from canonical_timeline import CanonicalTimeline, MediaClipItem, SubtitleItem, TimelineMarker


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
        avail_f = max(src_start_f + dur_f, ms_to_frames(clip.available_duration_ms, fps))

        effects: list[dict[str, Any]] = []
        if abs(clip.speed - 1.0) > 0.001:
            effects.append(
                {
                    "OTIO_SCHEMA": "LinearTimeWarp.1",
                    "name": f"Speed {clip.speed:.2f}x",
                    "effect_name": "LinearTimeWarp",
                    "time_scalar": round(clip.speed, 4),
                    "metadata": {},
                }
            )

        clip_meta: dict[str, Any] = {
            "clip_id": clip.clip_id,
            "muted": clip.muted,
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
                "source_range": _otio_range(src_start_f, dur_f, fps),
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
        cursor_f = t_end_f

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
    """生成 100% 符合 OpenTimelineIO 规范的 7 轨时间轴 JSON 字典。"""

    fps = timeline.fps
    tracks = [
        _otio_track_from_clips("V1 A-Roll (Dialogue)", "Video", timeline.v1_aroll, fps, markers=timeline.markers),
        _otio_track_from_clips("V2 B-Roll", "Video", timeline.v2_broll, fps),
        _otio_track_from_clips("V3 Motion & Graphic", "Video", timeline.v3_overlay, fps),
        _otio_subtitle_track(timeline.t1_subtitles, fps),
        _otio_track_from_clips("A1 Voice", "Audio", timeline.a1_voice, fps),
        _otio_track_from_clips("A2 SFX", "Audio", timeline.a2_sfx, fps),
        _otio_track_from_clips("A3 BGM", "Audio", timeline.a3_bgm, fps),
    ]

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
    serialized = json.dumps(otio_obj, ensure_ascii=False, indent=2) + "\n"
    out_path.write_text(serialized, encoding="utf-8")

    otio_lib_verified = False
    try:
        import opentimelineio as otio  # type: ignore[import-not-found]

        loaded = otio.adapters.read_from_file(str(out_path))
        otio_lib_verified = loaded is not None and len(loaded.tracks) == 7
    except Exception:
        otio_lib_verified = False

    return {
        "format": "otio",
        "path": str(out_path),
        "track_count": 7,
        "marker_count": len(timeline.markers),
        "otio_lib_verified": otio_lib_verified,
        "degradations": [],
    }


# ============ 2. 标准 FCPXML v1.10 (.fcpxml) 导出器 ============


def build_fcpxml_string(timeline: CanonicalTimeline) -> str:
    """纯 stdlib 生成 Final Cut Pro 10.6+ / DaVinci Resolve 18+ 原生兼容的 FCPXML v1.10 XML。

    严格轨道 lane 约定：
    - spine (V1+A1): `asset-clip` + `adjust-transform` + `marker`（保留原片 `start` / `duration` 余量）
    - V2 B-Roll: `lane="1"`（静音）
    - V3 Overlay: `lane="2"`
    - T1 Subtitles: `lane="3"` 原生 `<title>` 文本节点
    - A2 SFX: `lane="-1"` + `<adjust-volume>`
    - A3 BGM: `lane="-2"` + `<adjust-volume>`
    """

    fps = timeline.fps
    fps_num, fps_den = resolve_rational_fps(fps)
    frame_dur = f"{fps_den}/{fps_num}s"

    root = ET.Element("fcpxml", {"version": "1.10"})
    resources = ET.SubElement(root, "resources")

    ET.SubElement(
        resources,
        "format",
        {
            "id": "r1",
            "name": f"FFVideoFormat{timeline.target_width}x{timeline.target_height}p{fps_num // max(1, fps_den)}",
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
        _register_asset(c, has_video=True, has_audio=True)
    for c in timeline.v2_broll:
        _register_asset(c, has_video=True, has_audio=False)
    for c in timeline.v3_overlay:
        _register_asset(c, has_video=True, has_audio=False)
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

    # 主轨 V1 (A-Roll) + 挂载全部辅轨/标记点到首段或对应锚点片段
    v1_spans = _compensated_frame_spans(timeline.v1_aroll, fps)
    v1_elements: list[tuple[int, int, int, ET.Element]] = []
    cursor_f = 0

    for clip, (t_start_f, t_end_f) in zip(timeline.v1_aroll, v1_spans):
        if t_start_f > cursor_f:
            ET.SubElement(
                spine,
                "gap",
                {
                    "name": "Gap",
                    "offset": frames_to_fcpxml_time(cursor_f, fps_num, fps_den),
                    "duration": frames_to_fcpxml_time(t_start_f - cursor_f, fps_num, fps_den),
                },
            )
            cursor_f = t_start_f

        rid = _register_asset(clip, has_video=True, has_audio=True)
        src_start_f = ms_to_frames(clip.source_start_ms, fps)
        dur_f = max(1, t_end_f - t_start_f)
        clip_el = ET.SubElement(
            spine,
            "asset-clip",
            {
                "name": clip.name,
                "ref": rid,
                "offset": frames_to_fcpxml_time(t_start_f, fps_num, fps_den),
                "start": frames_to_fcpxml_time(src_start_f, fps_num, fps_den),
                "duration": frames_to_fcpxml_time(dur_f, fps_num, fps_den),
                "tcFormat": "NDF",
            },
        )
        if clip.transform is not None and (clip.transform.scale != 1.0 or clip.transform.offset_x_norm != 0.0):
            ET.SubElement(
                clip_el,
                "adjust-transform",
                {
                    "position": f"{clip.transform.offset_x_norm * 50.0:.2f} {clip.transform.offset_y_norm * 50.0:.2f}",
                    "scale": f"{clip.transform.scale:.4f} {clip.transform.scale:.4f}",
                },
            )
        if abs(clip.speed - 1.0) > 0.001:
            tmap = ET.SubElement(clip_el, "timeMap")
            ET.SubElement(tmap, "timept", {"time": "0s", "value": "0s", "interp": "linear"})
            src_dur_f = max(1, ms_to_frames(clip.source_duration_ms, fps))
            ET.SubElement(
                tmap,
                "timept",
                {
                    "time": frames_to_fcpxml_time(dur_f, fps_num, fps_den),
                    "value": frames_to_fcpxml_time(src_dur_f, fps_num, fps_den),
                    "interp": "linear",
                },
            )
        v1_elements.append((t_start_f, t_end_f, src_start_f, clip_el))
        cursor_f = t_end_f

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

    # 挂载 V2 B-Roll (lane="1", 强制静音)
    for clip in timeline.v2_broll:
        s_f = ms_to_frames(clip.timeline_start_ms, fps)
        d_f = max(1, ms_to_frames(clip.timeline_duration_ms, fps))
        host_s, host_src_s, host_el = _find_host(s_f)
        rel_off = host_src_s + (s_f - host_s)
        rid = _register_asset(clip, has_video=True, has_audio=False)
        br_el = ET.SubElement(
            host_el,
            "asset-clip",
            {
                "name": clip.name,
                "lane": "1",
                "ref": rid,
                "offset": frames_to_fcpxml_time(max(0, rel_off), fps_num, fps_den),
                "start": frames_to_fcpxml_time(ms_to_frames(clip.source_start_ms, fps), fps_num, fps_den),
                "duration": frames_to_fcpxml_time(d_f, fps_num, fps_den),
            },
        )
        ET.SubElement(br_el, "adjust-volume", {"amount": "-96dB"})

    # 挂载 V3 Motion & Graphic (lane="2")
    for clip in timeline.v3_overlay:
        s_f = ms_to_frames(clip.timeline_start_ms, fps)
        d_f = max(1, ms_to_frames(clip.timeline_duration_ms, fps))
        host_s, host_src_s, host_el = _find_host(s_f)
        rel_off = host_src_s + (s_f - host_s)
        rid = _register_asset(clip, has_video=True, has_audio=False)
        ET.SubElement(
            host_el,
            "asset-clip",
            {
                "name": clip.name,
                "lane": "2",
                "ref": rid,
                "offset": frames_to_fcpxml_time(max(0, rel_off), fps_num, fps_den),
                "start": frames_to_fcpxml_time(ms_to_frames(clip.source_start_ms, fps), fps_num, fps_den),
                "duration": frames_to_fcpxml_time(d_f, fps_num, fps_den),
            },
        )

    # 挂载 T1 原生可编辑字幕 (lane="3")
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
                "lane": "3",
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

    # 挂载 A2 SFX (lane="-1") 与 A3 BGM (lane="-2")
    for lane_str, clips in (("-1", timeline.a2_sfx), ("-2", timeline.a3_bgm)):
        for clip in clips:
            s_f = ms_to_frames(clip.timeline_start_ms, fps)
            d_f = max(1, ms_to_frames(clip.timeline_duration_ms, fps))
            host_s, host_src_s, host_el = _find_host(s_f)
            rel_off = host_src_s + (s_f - host_s)
            rid = _register_asset(clip, has_video=False, has_audio=True)
            a_el = ET.SubElement(
                host_el,
                "asset-clip",
                {
                    "name": clip.name,
                    "lane": lane_str,
                    "ref": rid,
                    "offset": frames_to_fcpxml_time(max(0, rel_off), fps_num, fps_den),
                    "start": frames_to_fcpxml_time(ms_to_frames(clip.source_start_ms, fps), fps_num, fps_den),
                    "duration": frames_to_fcpxml_time(d_f, fps_num, fps_den),
                },
            )
            ET.SubElement(a_el, "adjust-volume", {"amount": f"{clip.gain_db:.1f}dB"})

    # 挂载 Markers（章节/金句/导播预警）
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
        if m.note:
            attrs["note"] = m.note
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
        "track_count": 7,
        "marker_count": len(timeline.markers),
        "degradations": [],
    }


# ============ 3. CMX 3600 (.edl) 导出器 ============


def _frames_to_smpte(frames: int, fps: float) -> str:
    fps_int = max(1, int(round(fps)))
    total_s, ff = divmod(max(0, frames), fps_int)
    hh, rem = divmod(total_s, 3600)
    mm, ss = divmod(rem, 60)
    return f"{hh:02d}:{mm:02d}:{ss:02d}:{ff:02d}"


def build_cmx3600_edl_string(timeline: CanonicalTimeline) -> str:
    """生成标准 CMX 3600 EDL（V1 + A1 + Markers，并显式说明降级项）。"""

    fps = timeline.fps
    lines = [
        f"TITLE: {timeline.name}",
        "FCM: NON-DROP FRAME",
        "",
    ]

    v1_spans = _compensated_frame_spans(timeline.v1_aroll, fps)
    for idx, (clip, (rec_s, rec_e)) in enumerate(zip(timeline.v1_aroll, v1_spans), start=1):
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
        if abs(clip.speed - 1.0) > 0.001:
            lines.append(f"M2   {reel}       {fps * clip.speed:06.2f}                {_frames_to_smpte(src_s, fps)}")
        lines.append("")

    for m in timeline.markers:
        tc = _frames_to_smpte(ms_to_frames(m.start_ms, fps), fps)
        lines.append(f"* MARKER [{m.color}] {tc} {m.name}" + (f" - {m.note}" if m.note else ""))

    return "\n".join(lines).rstrip() + "\n"


def export_edl(timeline: CanonicalTimeline, out_path: Path) -> dict[str, Any]:
    """写出标准 CMX 3600 `.edl` 并明确记录降级清单。"""

    out_path.parent.mkdir(parents=True, exist_ok=True)
    edl_text = build_cmx3600_edl_string(timeline)
    out_path.write_text(edl_text, encoding="utf-8")

    degradations = ["CMX 3600 EDL 仅保留 V1/A1 主轨切点与 Markers"]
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
        "degradations": degradations,
    }


__all__ = [
    "build_cmx3600_edl_string",
    "build_fcpxml_string",
    "build_otio_dict",
    "export_edl",
    "export_fcpxml",
    "export_otio",
    "frames_to_fcpxml_time",
    "ms_to_frames",
    "path_to_file_url",
    "resolve_rational_fps",
]
