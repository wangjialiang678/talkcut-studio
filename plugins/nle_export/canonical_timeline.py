"""统一 7 轨可编辑时间轴中间表示（CanonicalTimeline），保留原片时间码余量（Source Handles）。

轨道映射（严格对齐 `docs/design/04-polish-orchestrator-camera-qa-nle.md` §4.2）：
- V1: `A-Roll (Dialogue)` — 优先引用原始母片 + `source_spans[]` 时间码余量 + 变速 + `camera_plan` 变换
- V2: `B-Roll` — 仅合入 `status=="locked"` 且 `assets_ready==True` 的空镜（强制静音）
- V3: `Motion & Graphic` — Track B 透明 ProRes 4444 / WebM 窗口（+ 可选静态底图）
- T1: `Subtitles` — 原生可编辑文本字幕片段（保留字号、高亮关键词与安全区位置）
- A1: `Voice` — 对应 V1 对话人声轨
- A2: `SFX` — 音效事件轨（毫秒入点 + 单事件增益）
- A3: `BGM` — 背景音乐轨（基础衰减 + 对话区压低关键帧）
- Markers — 蓝色章节起点、金色金句锚点、红色导播待复核区间
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from fractions import Fraction
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any


def _probe_audio_duration_ms(media_path: str) -> int | None:
    """用 ffprobe 探测真实音频素材时长（毫秒）；占位假文件或不可探测时安全返回 None。"""

    if not media_path:
        return None
    p = Path(media_path)
    if not p.is_file():
        return None
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return None
    try:
        proc = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(p),
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        if proc.returncode != 0:
            return None
        raw = (proc.stdout or "").strip()
        if not raw:
            return None
        dur_ms = int(round(float(raw) * 1000.0))
        return dur_ms if dur_ms > 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def partition_non_overlapping_lanes(clips: Sequence[MediaClipItem], *, fps: float | None = None) -> list[list[MediaClipItem]]:
    """将可能存在时间轴重叠的片段按贪心区间着色分配到并行非重叠轨道，严格保真起止时刻。"""

    if not clips:
        return [[]]
    ordered = sorted(clips, key=lambda c: (c.timeline_start_ms, c.timeline_end_ms, c.clip_id))
    lanes: list[list[MediaClipItem]] = []
    lane_ends_ms: list[int] = []
    lane_ends_f: list[int] = []

    def _to_f(ms: int) -> int:
        return max(0, int(round((ms / 1000.0) * float(fps)))) if fps and fps > 0 else ms

    for clip in ordered:
        c_start_f = _to_f(clip.timeline_start_ms)
        placed = False
        for i in range(len(lanes)):
            if lane_ends_ms[i] <= clip.timeline_start_ms and lane_ends_f[i] <= c_start_f:
                lanes[i].append(clip)
                lane_ends_ms[i] = clip.timeline_end_ms
                lane_ends_f[i] = max(c_start_f + 1, _to_f(clip.timeline_end_ms))
                placed = True
                break
        if not placed:
            lanes.append([clip])
            lane_ends_ms.append(clip.timeline_end_ms)
            lane_ends_f.append(max(c_start_f + 1, _to_f(clip.timeline_end_ms)))
    return lanes


@dataclass(frozen=True)
class TransformSpec:
    """统一的画面裁剪与归一化居中变换参数（同时服务于 FCPXML 与剪映 6.0+）。"""

    mode: str = "wide"
    crop_rect: tuple[int, int, int, int] = (0, 0, 1920, 1080)
    scale: float = 1.0
    offset_x_norm: float = 0.0  # 画布中心归一化偏移 [-1.0, 1.0]
    offset_y_norm: float = 0.0  # 画布中心归一化偏移 [-1.0, 1.0]


@dataclass
class MediaClipItem:
    """视频/音频通用片段项（支持原片 Source Handles）。"""

    clip_id: str
    name: str
    media_path: str
    timeline_start_ms: int
    timeline_end_ms: int
    source_start_ms: int
    source_end_ms: int
    available_duration_ms: int
    speed: float = 1.0
    muted: bool = False
    enabled: bool = True
    gain_db: float = 0.0
    fade_in_ms: int = 0
    fade_out_ms: int = 0
    placement_mode: str = "full"
    transform: TransformSpec | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def timeline_duration_ms(self) -> int:
        return max(1, self.timeline_end_ms - self.timeline_start_ms)

    @property
    def source_duration_ms(self) -> int:
        return max(1, self.source_end_ms - self.source_start_ms)


@dataclass
class SubtitleItem:
    """T1 原生可编辑文本字幕片段。"""

    sub_id: str
    text: str
    start_ms: int
    end_ms: int
    speaker_id: str | None = None
    highlight_keywords: list[str] = field(default_factory=list)
    font_family: str = "PingFang SC"
    font_size: int = 54
    y_norm: float = -0.62  # 剪映中心坐标系安全区 y（负数偏下）


@dataclass
class TimelineMarker:
    """时间轴标记点（BLUE=章节 / YELLOW=金句 / RED=导播复核 / PURPLE=敏感打码红区）。"""

    name: str
    start_ms: int
    duration_ms: int
    color: str  # "BLUE" | "YELLOW" | "RED" | "PURPLE"
    kind: str  # "chapter" | "quote" | "camera_review" | "redaction"
    note: str = ""


@dataclass
class CanonicalTimeline:
    """跨 NLE 导出器的统一多轨时间轴模型（单机位默认 7 轨，多机位支持扩展音视频轨）。"""

    name: str
    project_id: str
    cut_name: str
    fps: float
    source_width: int
    source_height: int
    target_width: int
    target_height: int
    duration_ms: int
    v1_aroll: list[MediaClipItem] = field(default_factory=list)
    v2_broll: list[MediaClipItem] = field(default_factory=list)
    v3_overlay: list[MediaClipItem] = field(default_factory=list)
    t1_subtitles: list[SubtitleItem] = field(default_factory=list)
    a1_voice: list[MediaClipItem] = field(default_factory=list)
    a2_sfx: list[MediaClipItem] = field(default_factory=list)
    a3_bgm: list[MediaClipItem] = field(default_factory=list)
    extra_video_tracks: list[tuple[str, list[MediaClipItem]]] = field(default_factory=list)
    extra_audio_tracks: list[tuple[str, list[MediaClipItem]]] = field(default_factory=list)
    markers: list[TimelineMarker] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def track_counts(self) -> dict[str, int]:
        counts = {
            "video": len(self.v1_aroll),
            "broll": len(self.v2_broll),
            "overlay": len(self.v3_overlay),
            "subtitle": len(self.t1_subtitles),
            "voice": len(self.a1_voice),
            "sfx": len(self.a2_sfx),
            "bgm": len(self.a3_bgm),
        }
        if self.extra_video_tracks:
            counts["extra_video"] = sum(len(clips) for _, clips in self.extra_video_tracks)
            counts["extra_video_tracks"] = len(self.extra_video_tracks)
        if self.extra_audio_tracks:
            counts["extra_audio"] = sum(len(clips) for _, clips in self.extra_audio_tracks)
            counts["extra_audio_tracks"] = len(self.extra_audio_tracks)
        return counts

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "project_id": self.project_id,
            "cut_name": self.cut_name,
            "fps": self.fps,
            "target_size": [self.target_width, self.target_height],
            "duration_ms": self.duration_ms,
            "track_counts": self.track_counts(),
            "marker_count": len(self.markers),
        }


def compute_crop_transform(
    crop_rect: Sequence[int],
    source_size: tuple[int, int],
    target_size: tuple[int, int],
    mode: str = "wide",
) -> TransformSpec:
    """将 `camera_plan` 的 `crop_rect=[x,y,cw,ch]` 换算为统一缩放倍率与画布中心归一化偏移 `[-1, 1]`。"""

    src_w, src_h = max(1, int(source_size[0])), max(1, int(source_size[1]))
    tgt_w, tgt_h = max(1, int(target_size[0])), max(1, int(target_size[1]))
    cx, cy, cw, ch = (int(crop_rect[0]), int(crop_rect[1]), max(1, int(crop_rect[2])), max(1, int(crop_rect[3])))

    if mode != "focus":
        return TransformSpec(mode="wide", crop_rect=(cx, cy, cw, ch), scale=1.0, offset_x_norm=0.0, offset_y_norm=0.0)

    # 基准适配比例（源视频完整放入目标画布的初始 fit scale）
    base_fit_scale = min(tgt_w / float(src_w), tgt_h / float(src_h))
    desired_scale = max(tgt_w / float(cw), tgt_h / float(ch))
    rel_scale = max(1.0, min(6.0, desired_scale / max(1e-6, base_fit_scale)))

    # 裁切框中心相对于源画面中心的归一化偏移（向右裁切需要画面向左移，故取反并钳位在 [-1, 1]）
    crop_center_x = cx + cw / 2.0
    crop_center_y = cy + ch / 2.0
    dx_src = (src_w / 2.0 - crop_center_x) / float(src_w)
    dy_src = (crop_center_y - src_h / 2.0) / float(src_h)
    off_x = max(-1.0, min(1.0, round(dx_src * rel_scale * 2.0, 4)))
    off_y = max(-1.0, min(1.0, round(dy_src * rel_scale * 2.0, 4)))

    return TransformSpec(
        mode="focus",
        crop_rect=(cx, cy, cw, ch),
        scale=round(rel_scale, 4),
        offset_x_norm=off_x,
        offset_y_norm=off_y,
    )


def _resolve_media_path(raw: str | None, project_dir: Path | None) -> str:
    if not raw:
        return ""
    p = Path(str(raw)).expanduser()
    if not p.is_absolute() and project_dir is not None:
        cand = (project_dir / p).resolve()
        if cand.exists():
            return str(cand)
        return str((project_dir / p))
    return str(p)


def _match_camera_shot(
    mid_ms: int,
    camera_plan: Mapping[str, Any] | None,
    source_size: tuple[int, int],
    target_size: tuple[int, int],
) -> TransformSpec:
    if not isinstance(camera_plan, Mapping):
        return TransformSpec(mode="wide", crop_rect=(0, 0, source_size[0], source_size[1]))
    for shot in camera_plan.get("shots") or []:
        if not isinstance(shot, Mapping):
            continue
        s = int(shot.get("start_ms", 0))
        e = int(shot.get("end_ms", 0))
        if s <= mid_ms < e or (mid_ms == e and e > s):
            rect = shot.get("crop_rect") or [0, 0, source_size[0], source_size[1]]
            return compute_crop_transform(rect, source_size, target_size, mode=str(shot.get("mode") or "wide"))
    return TransformSpec(mode="wide", crop_rect=(0, 0, source_size[0], source_size[1]))


def build_canonical_timeline(
    handoff: Mapping[str, Any],
    *,
    camera_plan: Mapping[str, Any] | None = None,
    broll_plan: Mapping[str, Any] | None = None,
    overlay_spec: Mapping[str, Any] | None = None,
    sfx_plan: Mapping[str, Any] | None = None,
    bgm_path: str | None = None,
    project_dir: str | Path | None = None,
    backdrop_path: str | None = None,
) -> CanonicalTimeline:
    """从标准契约对象组装统一 7 轨 `CanonicalTimeline`，完整保留原片 Source Handles。"""

    proj_root = Path(project_dir).expanduser().resolve() if project_dir else None
    project_id = str(handoff.get("project_id") or "project")
    cut_name = str(handoff.get("cut_name") or "default")

    source_info = handoff.get("source") if isinstance(handoff.get("source"), Mapping) else {}
    edited_info = handoff.get("edited") if isinstance(handoff.get("edited"), Mapping) else {}

    src_w = int(source_info.get("width") or edited_info.get("width") or 1920)
    src_h = int(source_info.get("height") or edited_info.get("height") or 1080)
    fps = float(edited_info.get("fps") or source_info.get("fps") or 30.0)
    out_duration_ms = max(1, int(edited_info.get("duration_ms") or source_info.get("duration_ms") or 1000))
    raw_available_ms = max(out_duration_ms, int(source_info.get("duration_ms") or out_duration_ms))

    if isinstance(camera_plan, Mapping) and isinstance(camera_plan.get("target_size"), list) and len(camera_plan["target_size"]) == 2:
        tgt_w, tgt_h = int(camera_plan["target_size"][0]), int(camera_plan["target_size"][1])
    else:
        tgt_w, tgt_h = int(edited_info.get("width") or src_w), int(edited_info.get("height") or src_h)

    raw_video_path = _resolve_media_path(
        source_info.get("original_path") or source_info.get("path") or edited_info.get("video_path") or edited_info.get("video_rel_path"),
        proj_root,
    )
    edited_video_path = _resolve_media_path(
        edited_info.get("video_path") or edited_info.get("video_rel_path") or raw_video_path,
        proj_root,
    )
    audio_source_path = _resolve_media_path(source_info.get("audio_path") or raw_video_path, proj_root)

    timeline = CanonicalTimeline(
        name=f"{project_id}_{cut_name}",
        project_id=project_id,
        cut_name=cut_name,
        fps=fps,
        source_width=src_w,
        source_height=src_h,
        target_width=tgt_w,
        target_height=tgt_h,
        duration_ms=out_duration_ms,
        metadata={
            "talkcut": {
                "project_id": project_id,
                "cut_name": cut_name,
                "has_camera_plan": camera_plan is not None,
                "camera_tier": (camera_plan or {}).get("tier") if isinstance(camera_plan, Mapping) else "center",
                "qc": handoff.get("qc") or {},
            }
        },
    )

    # ===== V1 (A-Roll) + A1 (Voice)：按 source_spans[] 保留原片时间码余量 =====
    source_spans = [s for s in (handoff.get("source_spans") or []) if isinstance(s, Mapping)]
    if source_spans:
        for idx, sp in enumerate(source_spans):
            out_s = max(0, int(sp.get("out_start_ms", sp.get("output_start_ms", 0))))
            out_e = max(out_s + 1, int(sp.get("out_end_ms", sp.get("output_end_ms", out_s + 1))))
            src_s = max(0, int(sp.get("source_start_ms", sp.get("session_start_ms", sp.get("start_ms", out_s)))))
            src_e = max(src_s + 1, int(sp.get("source_end_ms", sp.get("session_end_ms", sp.get("end_ms", src_s + (out_e - out_s))))))
            speed = float(sp.get("speed") or 1.0)
            avail_ms = max(raw_available_ms, src_e)
            mid_ms = (out_s + out_e) // 2
            transform = _match_camera_shot(mid_ms, camera_plan, (src_w, src_h), (tgt_w, tgt_h))

            v_clip = MediaClipItem(
                clip_id=f"aroll_{idx + 1:04d}",
                name=f"A-Roll {idx + 1:02d}",
                media_path=raw_video_path,
                timeline_start_ms=out_s,
                timeline_end_ms=out_e,
                source_start_ms=src_s,
                source_end_ms=src_e,
                available_duration_ms=avail_ms,
                speed=speed,
                muted=False,
                transform=transform,
                metadata={
                    "span_index": sp.get("span_index", idx),
                    "source_handles_preserved": True,
                    "handle_head_ms": src_s,
                    "handle_tail_ms": max(0, avail_ms - src_e),
                },
            )
            timeline.v1_aroll.append(v_clip)

            a_clip = MediaClipItem(
                clip_id=f"voice_{idx + 1:04d}",
                name=f"Voice {idx + 1:02d}",
                media_path=audio_source_path,
                timeline_start_ms=out_s,
                timeline_end_ms=out_e,
                source_start_ms=src_s,
                source_end_ms=src_e,
                available_duration_ms=avail_ms,
                speed=speed,
                gain_db=float((handoff.get("audio") or {}).get("applied_gain_db") or 0.0),
            )
            timeline.a1_voice.append(a_clip)
        timeline.duration_ms = max(out_duration_ms, timeline.v1_aroll[-1].timeline_end_ms)
    else:
        # 外部独立 MP4 优雅降级：单段引用
        transform = _match_camera_shot(out_duration_ms // 2, camera_plan, (src_w, src_h), (tgt_w, tgt_h))
        timeline.v1_aroll.append(
            MediaClipItem(
                clip_id="aroll_0001",
                name="A-Roll Main",
                media_path=edited_video_path,
                timeline_start_ms=0,
                timeline_end_ms=out_duration_ms,
                source_start_ms=0,
                source_end_ms=out_duration_ms,
                available_duration_ms=out_duration_ms,
                speed=1.0,
                transform=transform,
                metadata={"source_handles_preserved": False},
            )
        )
        timeline.a1_voice.append(
            MediaClipItem(
                clip_id="voice_0001",
                name="Voice Main",
                media_path=edited_video_path,
                timeline_start_ms=0,
                timeline_end_ms=out_duration_ms,
                source_start_ms=0,
                source_end_ms=out_duration_ms,
                available_duration_ms=out_duration_ms,
                speed=1.0,
            )
        )

    # ===== V2 (B-Roll)：仅合入 status == "locked" 且 assets_ready == True =====
    if (
        isinstance(broll_plan, Mapping)
        and broll_plan.get("status") == "locked"
        and broll_plan.get("assets_ready") is True
    ):
        for idx, slot in enumerate(broll_plan.get("slots") or [], start=1):
            if not isinstance(slot, Mapping) or slot.get("enabled") is not True:
                continue
            local_p = _resolve_media_path(slot.get("local_path"), proj_root)
            if not local_p:
                continue
            s_ms = max(0, int(slot.get("start_ms", 0)))
            e_ms = max(s_ms + 1, int(slot.get("end_ms", s_ms + 2000)))
            dur_ms = e_ms - s_ms
            sel = slot.get("selected") if isinstance(slot.get("selected"), Mapping) else {}
            trim_s = max(0, int(sel.get("trim_start_ms", 0) or 0))
            trim_e = max(trim_s + dur_ms, int(sel.get("trim_end_ms") or (trim_s + dur_ms)))
            fade_ms = int(slot.get("fade_ms") or 200)
            timeline.v2_broll.append(
                MediaClipItem(
                    clip_id=str(slot.get("slot_id") or f"br_{idx:02d}"),
                    name=f"B-Roll {slot.get('slot_id') or idx}",
                    media_path=local_p,
                    timeline_start_ms=s_ms,
                    timeline_end_ms=e_ms,
                    source_start_ms=trim_s,
                    source_end_ms=trim_s + dur_ms,
                    available_duration_ms=max(trim_e, trim_s + dur_ms),
                    muted=True,
                    fade_in_ms=fade_ms,
                    fade_out_ms=fade_ms,
                    placement_mode=str(slot.get("mode") or "cover"),
                    metadata={"source_kind": slot.get("source_kind"), "placement": slot.get("placement")},
                )
            )

    # ===== V3 (Motion & Graphic)：Track A 底图 + Track B 透明 MOV 窗口 =====
    if backdrop_path:
        timeline.v3_overlay.append(
            MediaClipItem(
                clip_id="ov_backdrop",
                name="Track A Backdrop",
                media_path=_resolve_media_path(backdrop_path, proj_root),
                timeline_start_ms=0,
                timeline_end_ms=timeline.duration_ms,
                source_start_ms=0,
                source_end_ms=timeline.duration_ms,
                available_duration_ms=timeline.duration_ms,
                muted=True,
                placement_mode="alpha_overlay",
            )
        )
    if isinstance(overlay_spec, Mapping):
        for idx, win in enumerate(overlay_spec.get("render_windows") or [], start=1):
            if not isinstance(win, Mapping):
                continue
            wpath = _resolve_media_path(win.get("path") or win.get("output_rel_path"), proj_root)
            if not wpath:
                continue
            s_ms = max(0, int(win.get("start_ms", 0)))
            e_ms = max(s_ms + 1, int(win.get("end_ms", s_ms + 1000)))
            dur_ms = e_ms - s_ms
            timeline.v3_overlay.append(
                MediaClipItem(
                    clip_id=str(win.get("window_id") or f"win_{idx:02d}"),
                    name=f"Overlay {win.get('window_id') or idx}",
                    media_path=wpath,
                    timeline_start_ms=s_ms,
                    timeline_end_ms=e_ms,
                    source_start_ms=0,
                    source_end_ms=dur_ms,
                    available_duration_ms=dur_ms,
                    muted=True,
                    placement_mode="alpha_overlay",
                    metadata={"event_ids": list(win.get("event_ids") or []), "alpha": True},
                )
            )

    # ===== T1 (Subtitles)：原生可编辑字幕片段 =====
    quote_kw: list[str] = []
    for q in handoff.get("quotes") or []:
        if isinstance(q, Mapping):
            for kw in q.get("highlight_keywords") or q.get("keywords") or []:
                s = str(kw).strip()
                if s and s not in quote_kw:
                    quote_kw.append(s)

    for idx, seg in enumerate(handoff.get("segments") or [], start=1):
        if not isinstance(seg, Mapping):
            continue
        text = str(seg.get("text") or "").strip()
        if not text:
            continue
        s_ms = max(0, int(seg.get("start_ms", 0)))
        e_ms = max(s_ms + 1, int(seg.get("end_ms", s_ms + 1000)))
        matched_kw = [kw for kw in quote_kw if kw in text]
        timeline.t1_subtitles.append(
            SubtitleItem(
                sub_id=str(seg.get("id") or f"sub_{idx:04d}"),
                text=text,
                start_ms=s_ms,
                end_ms=e_ms,
                speaker_id=str(seg["speaker_id"]) if seg.get("speaker_id") else None,
                highlight_keywords=matched_kw,
                font_family="PingFang SC",
                font_size=54 if tgt_h > tgt_w else 46,
                y_norm=-0.58 if tgt_h > tgt_w else -0.78,
            )
        )

    # ===== A2 (SFX) =====
    sfx_is_v2 = isinstance(sfx_plan, Mapping) and (
        str(sfx_plan.get("schema_version") or sfx_plan.get("schema") or "").strip().endswith("/v2")
        or isinstance(sfx_plan.get("bgm_segments"), list)
    )
    sfx_enabled = (
        (sfx_plan.get("enabled") is not False)
        if sfx_is_v2
        else (isinstance(sfx_plan, Mapping) and sfx_plan.get("enabled") is True)
    )
    if isinstance(sfx_plan, Mapping) and sfx_enabled:
        for idx, ev in enumerate(sfx_plan.get("events") or [], start=1):
            if not isinstance(ev, Mapping) or ev.get("enabled") is False:
                continue
            asset = ev.get("asset") if isinstance(ev.get("asset"), Mapping) else {}
            lpath = _resolve_media_path(asset.get("local_path") or ev.get("local_path"), proj_root)
            if not lpath:
                continue
            env = ev.get("envelope") if isinstance(ev.get("envelope"), Mapping) else {}
            play_at = max(0, int(ev.get("play_at_ms", 0)))
            trim_s = max(0, int(env.get("trim_start_ms", 0) or 0))
            raw_dur = max(100, int(env.get("raw_duration_ms", 450) or 450))
            trim_e = max(trim_s + 50, int(env.get("trim_end_ms") or raw_dur))
            dur = trim_e - trim_s
            timeline.a2_sfx.append(
                MediaClipItem(
                    clip_id=str(ev.get("sfx_id") or f"sfx_{idx:02d}"),
                    name=f"SFX {ev.get('category') or idx}",
                    media_path=lpath,
                    timeline_start_ms=play_at,
                    timeline_end_ms=play_at + dur,
                    source_start_ms=trim_s,
                    source_end_ms=trim_e,
                    available_duration_ms=max(raw_dur, trim_e),
                    gain_db=float(env.get("gain_db", -12.0)),
                    fade_in_ms=int(env.get("fade_in_ms", 0) or 0),
                    fade_out_ms=int(env.get("fade_out_ms", 30) or 30),
                )
            )

    # ===== A3 (BGM)：只要存在 v2 bgm_segments（含空列表 []），均以该列表为唯一权威，严禁回退挂载旧曲 =====
    raw_bgm_segments = (
        sfx_plan.get("bgm_segments")
        if isinstance(sfx_plan, Mapping) and isinstance(sfx_plan.get("bgm_segments"), list)
        else None
    )
    if raw_bgm_segments is not None:
        gain_mode = str(sfx_plan.get("gain_mode") or "static") if isinstance(sfx_plan, Mapping) else "static"
        probed_dur_cache: dict[str, int | None] = {}
        for idx, seg in enumerate(raw_bgm_segments, start=1):
            if not isinstance(seg, Mapping):
                continue
            seg_path = _resolve_media_path(seg.get("track_path"), proj_root)
            if not seg_path:
                continue
            s_ms = max(0, int(seg.get("start_ms", 0)))
            raw_end = seg.get("end_ms")
            e_ms = timeline.duration_ms if raw_end is None else max(s_ms + 1, int(raw_end))
            dur_ms = max(1, e_ms - s_ms)
            offset_ms = max(0, int(seg.get("offset_ms", 0) or 0))
            loop_enabled = bool(seg.get("loop", True))
            seg_fade_in = max(0, int(seg.get("fade_in_ms", 800) or 0))
            seg_fade_out = max(0, int(seg.get("fade_out_ms", 1600) or 0))

            if seg.get("volume_db") is not None:
                seg_gain_db = float(seg["volume_db"])
            elif seg.get("gain_db") is not None:
                seg_gain_db = float(seg["gain_db"])
            elif seg.get("base_volume_db") is not None:
                seg_gain_db = float(seg["base_volume_db"])
            else:
                seg_gain_db = -20.0

            seg_id = str(seg.get("segment_id") or f"bgm_{idx:02d}")
            seg_name = str(seg.get("name") or f"BGM {idx:02d}")

            # 实测音频素材真实时长（或读取显式声明），杜绝声明越界 source_range；短曲循环平铺为可编辑循环片段
            explicit_dur = seg.get("track_duration_ms") or seg.get("source_duration_ms")
            if isinstance(explicit_dur, int) and not isinstance(explicit_dur, bool) and explicit_dur > 0:
                actual_media_ms: int | None = explicit_dur
            else:
                if seg_path not in probed_dur_cache:
                    probed_dur_cache[seg_path] = _probe_audio_duration_ms(seg_path)
                actual_media_ms = probed_dur_cache[seg_path]

            if actual_media_ms is not None and actual_media_ms > 0:
                eff_offset = offset_ms if offset_ms < actual_media_ms else 0
                avail_after_offset = max(1, actual_media_ms - eff_offset)
                if not loop_enabled:
                    clipped_dur = min(dur_ms, avail_after_offset)
                    timeline.a3_bgm.append(
                        MediaClipItem(
                            clip_id=seg_id,
                            name=seg_name,
                            media_path=seg_path,
                            timeline_start_ms=s_ms,
                            timeline_end_ms=s_ms + clipped_dur,
                            source_start_ms=eff_offset,
                            source_end_ms=eff_offset + clipped_dur,
                            available_duration_ms=actual_media_ms,
                            gain_db=seg_gain_db,
                            fade_in_ms=seg_fade_in,
                            fade_out_ms=seg_fade_out,
                            metadata={
                                "segment_id": seg_id,
                                "gain_mode": gain_mode,
                                "loop": False,
                            },
                        )
                    )
                elif dur_ms > avail_after_offset:
                    cursor_ms = s_ms
                    remaining_ms = dur_ms
                    tile_idx = 0
                    while remaining_ms > 0:
                        tile_dur = min(remaining_ms, avail_after_offset)
                        is_first = tile_idx == 0
                        is_last = remaining_ms <= tile_dur
                        timeline.a3_bgm.append(
                            MediaClipItem(
                                clip_id=f"{seg_id}_loop{tile_idx + 1:02d}",
                                name=f"{seg_name} ({tile_idx + 1})",
                                media_path=seg_path,
                                timeline_start_ms=cursor_ms,
                                timeline_end_ms=cursor_ms + tile_dur,
                                source_start_ms=eff_offset,
                                source_end_ms=eff_offset + tile_dur,
                                available_duration_ms=actual_media_ms,
                                gain_db=seg_gain_db,
                                fade_in_ms=seg_fade_in if is_first else 0,
                                fade_out_ms=seg_fade_out if is_last else 0,
                                metadata={
                                    "segment_id": seg_id,
                                    "gain_mode": gain_mode,
                                    "loop": True,
                                    "loop_index": tile_idx,
                                },
                            )
                        )
                        cursor_ms += tile_dur
                        remaining_ms -= tile_dur
                        tile_idx += 1
                else:
                    timeline.a3_bgm.append(
                        MediaClipItem(
                            clip_id=seg_id,
                            name=seg_name,
                            media_path=seg_path,
                            timeline_start_ms=s_ms,
                            timeline_end_ms=e_ms,
                            source_start_ms=eff_offset,
                            source_end_ms=eff_offset + dur_ms,
                            available_duration_ms=actual_media_ms,
                            gain_db=seg_gain_db,
                            fade_in_ms=seg_fade_in,
                            fade_out_ms=seg_fade_out,
                            metadata={
                                "segment_id": seg_id,
                                "gain_mode": gain_mode,
                                "loop": True,
                            },
                        )
                    )
            else:
                timeline.a3_bgm.append(
                    MediaClipItem(
                        clip_id=seg_id,
                        name=seg_name,
                        media_path=seg_path,
                        timeline_start_ms=s_ms,
                        timeline_end_ms=e_ms,
                        source_start_ms=offset_ms,
                        source_end_ms=offset_ms + dur_ms,
                        available_duration_ms=max(offset_ms + dur_ms, dur_ms),
                        gain_db=seg_gain_db,
                        fade_in_ms=seg_fade_in,
                        fade_out_ms=seg_fade_out,
                        metadata={
                            "segment_id": seg_id,
                            "gain_mode": gain_mode,
                            "loop": loop_enabled,
                        },
                    )
                )
        timeline.a3_bgm.sort(key=lambda c: (c.timeline_start_ms, c.timeline_end_ms))
    else:
        resolved_bgm = _resolve_media_path(bgm_path, proj_root) if bgm_path else ""
        bgm_cfg = (
            sfx_plan.get("bgm")
            if isinstance(sfx_plan, Mapping) and isinstance(sfx_plan.get("bgm"), Mapping)
            else {}
        )
        if not resolved_bgm and not sfx_is_v2 and bgm_cfg.get("enabled") and bgm_cfg.get("track_path"):
            resolved_bgm = _resolve_media_path(str(bgm_cfg["track_path"]), proj_root)
        if resolved_bgm:
            timeline.a3_bgm.append(
                MediaClipItem(
                    clip_id="bgm_01",
                    name="BGM Track",
                    media_path=resolved_bgm,
                    timeline_start_ms=0,
                    timeline_end_ms=timeline.duration_ms,
                    source_start_ms=0,
                    source_end_ms=timeline.duration_ms,
                    available_duration_ms=timeline.duration_ms,
                    gain_db=float(bgm_cfg.get("base_volume_db", -20.0)),
                    fade_in_ms=int(bgm_cfg.get("fade_in_ms", 1200) or 1200),
                    fade_out_ms=int(bgm_cfg.get("fade_out_ms", 2000) or 2000),
                    metadata={
                        "ducking_keyframes": [
                            {"start_ms": c.timeline_start_ms, "end_ms": c.timeline_end_ms, "gain_db": -26.0}
                            for c in timeline.a1_voice
                        ]
                    },
                )
            )

    # ===== Markers（蓝=章节 / 金=金句 / 红=导播预警） =====
    for idx, ch in enumerate(handoff.get("chapters") or [], start=1):
        if isinstance(ch, Mapping):
            timeline.markers.append(
                TimelineMarker(
                    name=str(ch.get("short_title") or ch.get("title") or f"章节 {idx}"),
                    start_ms=max(0, int(ch.get("start_ms", 0))),
                    duration_ms=0,
                    color="BLUE",
                    kind="chapter",
                    note=str(ch.get("summary") or ""),
                )
            )
    for idx, q in enumerate(handoff.get("quotes") or [], start=1):
        if isinstance(q, Mapping):
            s = max(0, int(q.get("start_ms", 0)))
            e = max(s, int(q.get("end_ms", s)))
            timeline.markers.append(
                TimelineMarker(
                    name=f"金句 #{idx}",
                    start_ms=s,
                    duration_ms=e - s,
                    color="YELLOW",
                    kind="quote",
                    note=str(q.get("text") or ""),
                )
            )
    if isinstance(camera_plan, Mapping):
        for rr in camera_plan.get("review_ranges") or []:
            if isinstance(rr, Mapping):
                s = max(0, int(rr.get("start_ms", 0)))
                e = max(s, int(rr.get("end_ms", s)))
                timeline.markers.append(
                    TimelineMarker(
                        name=f"导播复核: {rr.get('reason') or 'review'}",
                        start_ms=s,
                        duration_ms=e - s,
                        color="RED",
                        kind="camera_review",
                        note=f"fallback={rr.get('fallback_mode', 'wide')}",
                    )
                )

    timeline.markers.sort(key=lambda m: m.start_ms)
    return timeline


def _format_camera_label(camera_id: str, angle: Mapping[str, Any] | None) -> str:
    """将机位 ID 或元数据格式化为可读轨道标签（如 `cam_a` -> `Cam A`）。"""

    if isinstance(angle, Mapping):
        disp = str(angle.get("display_name") or angle.get("name") or angle.get("label") or "").strip()
        if disp:
            return disp
    parts = [p for p in str(camera_id).replace("-", "_").split("_") if p]
    if not parts:
        return str(camera_id)
    return " ".join(p.upper() if len(p) == 1 else p.capitalize() for p in parts)


def _estimate_clip_drift_ppm(
    piece: Mapping[str, Any] | None,
    sync_clip: Mapping[str, Any] | None,
    angle: Mapping[str, Any] | None,
) -> float:
    """提取或从同步锚点估算片段晶振漂移率（ppm）。"""

    for src in (piece, sync_clip, angle):
        if isinstance(src, Mapping) and src.get("drift_ppm") is not None:
            try:
                return float(src["drift_ppm"])
            except (TypeError, ValueError):
                pass
    anchors = (sync_clip or {}).get("anchors") if isinstance(sync_clip, Mapping) else None
    if isinstance(anchors, Sequence):
        pts: dict[int, int] = {}
        for item in anchors:
            if not isinstance(item, Mapping):
                continue
            if item.get("reliable") or item.get("manual"):
                pts[int(item.get("session_ms", 0))] = int(item.get("offset_us", 0))
        ordered = sorted(pts.items(), key=lambda kv: kv[0])
        if len(ordered) >= 2:
            slopes: list[float] = []
            for i in range(len(ordered)):
                t0, o0 = ordered[i]
                for j in range(i + 1, len(ordered)):
                    t1, o1 = ordered[j]
                    dt_ms = t1 - t0
                    if dt_ms >= 30_000:
                        slopes.append((o1 - o0) * 1000.0 / float(dt_ms))
            if not slopes:
                t0, o0 = ordered[0]
                t1, o1 = ordered[-1]
                dt_ms = max(1, t1 - t0)
                return round((o1 - o0) * 1000.0 / float(dt_ms), 3)
            slopes.sort()
            mid = len(slopes) // 2
            med = slopes[mid] if len(slopes) % 2 == 1 else 0.5 * (slopes[mid - 1] + slopes[mid])
            return round(med, 3)
    return 0.0


def _interpolate_clip_offset_us(
    sync_clip: Mapping[str, Any],
    session_ms: int,
    *,
    drift_ppm: float = 0.0,
) -> int:
    """在 `session_ms` 处精确求值物理片段的微秒偏移 `offset_us`（`source = session - offset`）。

    - 有 >=2 个可靠/手动锚点时：做分段线性插值，端外外推锚定在端点且斜率钳位在 ±500ppm 内；
    - 有 1 个可靠/手动锚点时：从该锚点按 `drift_ppm` 线性外推；
    - 无锚点时：从 `(session_start_ms, offset_us)` 按 `drift_ppm` 线性外推。
    """

    t = int(session_ms)
    anchors = sync_clip.get("anchors")
    pts_map: dict[int, int] = {}
    if isinstance(anchors, Sequence):
        for item in anchors:
            if not isinstance(item, Mapping):
                continue
            if item.get("reliable") or item.get("manual"):
                pts_map[int(item.get("session_ms", 0))] = int(item.get("offset_us", 0))
    pts = sorted(pts_map.items(), key=lambda kv: kv[0])

    if len(pts) >= 2:
        if t <= pts[0][0]:
            t0, o0 = pts[0]
            t1, o1 = pts[1]
            dt = t1 - t0
            if dt <= 0:
                return o0
            do_us = o1 - o0
            max_do = int(round(0.5 * dt))
            if abs(do_us) > max_do:
                do_us = max_do if do_us > 0 else -max_do
            return int(round(Fraction(o0) + Fraction(do_us * (t - t0), dt)))
        if t >= pts[-1][0]:
            t0, o0 = pts[-2]
            t1, o1 = pts[-1]
            dt = t1 - t0
            if dt <= 0:
                return o1
            do_us = o1 - o0
            max_do = int(round(0.5 * dt))
            if abs(do_us) > max_do:
                do_us = max_do if do_us > 0 else -max_do
            return int(round(Fraction(o1) + Fraction(do_us * (t - t1), dt)))
        for i in range(len(pts) - 1):
            t0, o0 = pts[i]
            t1, o1 = pts[i + 1]
            if t0 <= t <= t1:
                dt = t1 - t0
                if dt <= 0:
                    return o0
                return int(round(Fraction(o0) + Fraction((o1 - o0) * (t - t0), dt)))

    if len(pts) == 1:
        base_t, base_o = pts[0]
    else:
        base_t = int(sync_clip.get("session_start_ms", 0) or 0)
        base_o = int(sync_clip.get("offset_us", 0) or 0)

    return int(round(base_o + float(drift_ppm) * (t - base_t) / 1000.0))


def _resolve_program_mix_path(
    multicam_plan: Mapping[str, Any],
    multicam_sync: Mapping[str, Any],
    handoff: Mapping[str, Any] | None,
    proj_root: Path | None,
) -> str:
    """按优先级查找可选的参考混音轨路径（供 A3 静音挂载）。"""

    candidates: list[Any] = [
        multicam_plan.get("program_mix_path"),
        (multicam_plan.get("audio") or {}).get("program_mix_path")
        if isinstance(multicam_plan.get("audio"), Mapping)
        else None,
        (handoff or {}).get("program_mix_path") if isinstance(handoff, Mapping) else None,
        ((handoff or {}).get("audio") or {}).get("program_mix_path")
        if isinstance(handoff, Mapping) and isinstance(handoff.get("audio"), Mapping)
        else None,
        (multicam_sync.get("audio_routing") or {}).get("program_mix_path")
        if isinstance(multicam_sync.get("audio_routing"), Mapping)
        else None,
    ]
    for raw in candidates:
        if isinstance(raw, str) and raw.strip():
            return _resolve_media_path(raw.strip(), proj_root)
    return ""


def _build_multicam_audio_spans(
    multicam_plan: Mapping[str, Any],
    handoff: Mapping[str, Any] | None,
    out_duration_ms: int,
) -> list[dict[str, Any]]:
    """提取用于音轨裁切的 `source_spans`（兼容输出/会话双坐标；缺失时从 `shots[].pieces[]` 推导后再退回全片单段）。"""

    raw_spans = multicam_plan.get("source_spans")
    if not raw_spans and isinstance(handoff, Mapping):
        raw_spans = handoff.get("source_spans")

    default_speed = float(multicam_plan.get("speed") or multicam_plan.get("pacing_speed") or 1.0)
    if default_speed <= 0:
        default_speed = 1.0

    spans: list[dict[str, Any]] = []
    out_cursor = 0
    if isinstance(raw_spans, Sequence):
        for idx, sp in enumerate(raw_spans):
            if not isinstance(sp, Mapping):
                continue
            speed = float(sp.get("speed") or default_speed or 1.0)
            if speed <= 0:
                speed = 1.0

            o_s_raw = sp.get("out_start_ms")
            if o_s_raw is None:
                o_s_raw = sp.get("output_start_ms")
            o_e_raw = sp.get("out_end_ms")
            if o_e_raw is None:
                o_e_raw = sp.get("output_end_ms")

            s_s_raw = sp.get("session_start_ms")
            if s_s_raw is None:
                s_s_raw = sp.get("source_start_ms")
            if s_s_raw is None:
                s_s_raw = sp.get("start_ms")
            s_e_raw = sp.get("session_end_ms")
            if s_e_raw is None:
                s_e_raw = sp.get("source_end_ms")
            if s_e_raw is None:
                s_e_raw = sp.get("end_ms")

            if o_s_raw is not None and o_e_raw is not None:
                out_s = max(0, int(round(float(o_s_raw))))
                out_e = max(out_s + 1, int(round(float(o_e_raw))))
                out_cursor = out_e
                sess_s = max(0, int(round(float(s_s_raw)))) if s_s_raw is not None else out_s
                sess_e = (
                    max(sess_s + 1, int(round(float(s_e_raw))))
                    if s_e_raw is not None
                    else (sess_s + max(1, int(round((out_e - out_s) * speed))))
                )
            elif s_s_raw is not None and s_e_raw is not None:
                sess_s = max(0, int(round(float(s_s_raw))))
                sess_e = max(sess_s + 1, int(round(float(s_e_raw))))
                out_s = out_cursor
                out_e = out_s + max(1, int(round((sess_e - sess_s) / speed)))
                out_cursor = out_e
            else:
                continue

            spans.append(
                {
                    "span_index": sp.get("span_index", idx),
                    "out_start_ms": out_s,
                    "out_end_ms": out_e,
                    "session_start_ms": sess_s,
                    "session_end_ms": sess_e,
                    "speed": speed,
                }
            )

    if not spans:
        # 兜底：若 plan 未携带 source_spans，直接从 shots[].pieces[] 合并推导同轴音轨切窗
        for sh in multicam_plan.get("shots") or []:
            if not isinstance(sh, Mapping):
                continue
            for pc in sh.get("pieces") or []:
                if not isinstance(pc, Mapping):
                    continue
                po_s = pc.get("output_start_ms")
                po_e = pc.get("output_end_ms")
                ss_s = pc.get("session_start_ms")
                ss_e = pc.get("session_end_ms")
                if po_s is None or po_e is None or ss_s is None or ss_e is None:
                    continue
                out_s = max(0, int(po_s))
                out_e = max(0, int(po_e))
                sess_s = max(0, int(ss_s))
                sess_e = max(0, int(ss_e))
                if out_e <= out_s or sess_e <= sess_s:
                    continue
                spd = float(pc.get("speed") or default_speed or 1.0)
                if (
                    spans
                    and abs(float(spans[-1]["speed"]) - spd) <= 1e-5
                    and int(spans[-1]["out_end_ms"]) == out_s
                    and abs(int(spans[-1]["session_end_ms"]) - sess_s) <= 2
                ):
                    spans[-1]["out_end_ms"] = out_e
                    spans[-1]["session_end_ms"] = sess_e
                else:
                    spans.append(
                        {
                            "span_index": len(spans),
                            "out_start_ms": out_s,
                            "out_end_ms": out_e,
                            "session_start_ms": sess_s,
                            "session_end_ms": sess_e,
                            "speed": spd,
                        }
                    )

    if not spans:
        spans.append(
            {
                "span_index": 0,
                "out_start_ms": 0,
                "out_end_ms": max(1, int(out_duration_ms)),
                "session_start_ms": 0,
                "session_end_ms": max(1, int(out_duration_ms)),
                "speed": 1.0,
            }
        )
    return spans


def _is_camera_scratch_track(track: Mapping[str, Any]) -> bool:
    if bool(track.get("is_camera_scratch", False)):
        return True
    kind = str(track.get("source_kind") or track.get("kind") or "").strip().lower()
    return kind in {"camera_scratch", "scratch", "camera_mic"}


def build_multicam_canonical_timeline(
    multicam_sync: Mapping[str, Any],
    multicam_plan: Mapping[str, Any],
    *,
    handoff: Mapping[str, Any] | None = None,
    layout: str = "stacked",
    package_mode: str = "trusted-edit",
    include_sync_map: bool = False,
    drift_mode: str = "portable-reanchor",
    project_dir: str | Path | None = None,
    sanitized_media_verified: bool = False,
) -> tuple[CanonicalTimeline, CanonicalTimeline | None]:
    """从 `multicam_sync/v1` + `multicam_plan/v1` 组装多机位 `PROGRAM`（及可选 `SYNC_MAP`）时间轴。

    铁律保证：
    1. 诚实脱敏硬门禁：`package_mode == "sanitized"` 时阻断 `pending` 与 `confirmed+review` 红区，
       只要存在任意未驳回的敏感红区且引用未脱敏原片（`not sanitized_media_verified`）即硬拦截，
       并禁止导出原始 `SYNC_MAP` 与敏感 `excerpt` 标记注释；
    2. 视频轨全静音（`muted=True`），彻底规避 DaVinci Resolve 多轨内嵌音频映射缺陷；
    3. 音频零双重叠加：`A1`/`A2` 启用独立 ISO 分轨，参考混音 `A3 Program Mix Ref` 强制 `muted=True, enabled=False`；
    4. 完整保留原片 Source Handles 与 4 色 Marker（蓝/黄/红/紫）。
    """

    layout_norm = str(layout or "stacked").strip().lower()
    if layout_norm not in {"stacked", "flat"}:
        raise ValueError(f"不支持的多机位轨道布局 layout={layout!r}（仅支持 stacked | flat）")

    pkg_norm = str(package_mode or "trusted-edit").strip().lower()
    if pkg_norm not in {"trusted-edit", "sanitized"}:
        raise ValueError(f"不支持的打包信任边界 package_mode={package_mode!r}（仅支持 trusted-edit | sanitized）")

    drift_norm = str(drift_mode or "portable-reanchor").strip().lower()
    if drift_norm not in {"portable-reanchor", "native-retime"}:
        raise ValueError(f"不支持的漂移补偿模式 drift_mode={drift_mode!r}（仅支持 portable-reanchor | native-retime）")

    # 1. 诚实脱敏硬门禁：非破坏 NLE 引用原始 4K 机位/ISO WAV，存在有效红区时严禁伪称 sanitized
    redaction_zones = [rz for rz in (multicam_plan.get("redaction_zones") or []) if isinstance(rz, Mapping)]
    if pkg_norm == "sanitized":
        for rz in redaction_zones:
            rz_status = str(rz.get("status") or "").strip().lower()
            rz_action = str(rz.get("action") or "").strip().lower()
            if rz_status == "pending":
                raise ValueError("sanitized 模式禁止导出未确认的 pending 敏感红区")
            if rz_status == "confirmed" and rz_action == "review":
                raise ValueError("sanitized 模式禁止导出未指定可执行动作 (mute|bleep|mask|omit) 的 confirmed 敏感红区")
        active_redactions = [
            rz for rz in redaction_zones if str(rz.get("status") or "").strip().lower() != "dismissed"
        ]
        if active_redactions:
            raise ValueError(
                "sanitized 模式禁止导出引用未脱敏原片的非破坏 NLE 工程；"
                "请使用 trusted-edit 交付内部后期，或先使用 pe multicam render --package-mode sanitized 生成脱敏媒体"
            )
        if include_sync_map:
            raise ValueError("sanitized 模式禁止导出引用原始全量素材的 SYNC_MAP 序列")

    proj_root = Path(project_dir).expanduser().resolve() if project_dir else None
    master_clock = multicam_sync.get("master_clock") if isinstance(multicam_sync.get("master_clock"), Mapping) else {}
    topology = str(multicam_sync.get("topology") or "iso_mics")

    project_id = str(
        multicam_plan.get("project_id")
        or multicam_sync.get("project_id")
        or (handoff.get("project_id") if isinstance(handoff, Mapping) else None)
        or "multicam"
    )
    cut_name = str(
        multicam_plan.get("cut_name")
        or (handoff.get("cut_name") if isinstance(handoff, Mapping) else None)
        or "default"
    )
    fps_num = max(1, int(multicam_plan.get("fps_num") or master_clock.get("fps_num") or 30))
    fps_den = max(1, int(multicam_plan.get("fps_den") or master_clock.get("fps_den") or 1))
    fps = float(fps_num) / float(fps_den)

    target_size = multicam_plan.get("target_size")
    if isinstance(target_size, Sequence) and len(target_size) == 2:
        tgt_w, tgt_h = max(1, int(target_size[0])), max(1, int(target_size[1]))
    else:
        tgt_w, tgt_h = 1920, 1080

    # 解析所有机位与物理分卷索引
    angles_list = [a for a in (multicam_sync.get("angles") or []) if isinstance(a, Mapping)]
    angle_by_id: dict[str, Mapping[str, Any]] = {}
    sync_clip_by_id: dict[str, Mapping[str, Any]] = {}
    sync_clip_by_pair: dict[tuple[str, str], Mapping[str, Any]] = {}
    src_w, src_h = tgt_w, tgt_h
    found_src_size = False

    for angle in angles_list:
        cam_id = str(angle.get("camera_id") or "")
        if not cam_id:
            continue
        angle_by_id[cam_id] = angle
        for clip in angle.get("clips") or []:
            if not isinstance(clip, Mapping):
                continue
            cid = str(clip.get("clip_id") or "")
            if cid:
                sync_clip_by_id[cid] = clip
                sync_clip_by_pair[(cam_id, cid)] = clip
            if not found_src_size and clip.get("width") and clip.get("height"):
                src_w, src_h = max(1, int(clip["width"])), max(1, int(clip["height"]))
                found_src_size = True

    out_duration_ms = max(
        1,
        int(
            multicam_plan.get("output_duration_ms")
            or multicam_plan.get("duration_ms")
            or master_clock.get("session_duration_ms")
            or 1000
        ),
    )

    # 选定主底轨机位（优先 role == "wide"，否则首个机位）
    primary_cam_id = ""
    for angle in angles_list:
        if str(angle.get("role") or "").strip().lower() == "wide":
            primary_cam_id = str(angle.get("camera_id") or "")
            break
    if not primary_cam_id and angles_list:
        primary_cam_id = str(angles_list[0].get("camera_id") or "")

    shots = [s for s in (multicam_plan.get("shots") or []) if isinstance(s, Mapping)]
    if not primary_cam_id and shots:
        primary_cam_id = str(shots[0].get("camera_id") or "cam_1")

    # 按机位聚合视频片段
    per_cam_clips: dict[str, list[MediaClipItem]] = {str(a.get("camera_id")): [] for a in angles_list if a.get("camera_id")}
    flat_clips: list[MediaClipItem] = []
    max_drift_residual_ms = 0.0
    max_video_end_ms = out_duration_ms
    piece_seq = 0

    for shot in shots:
        shot_id = str(shot.get("shot_id") or "")
        cam_id = str(shot.get("camera_id") or primary_cam_id)
        angle = angle_by_id.get(cam_id)
        cam_label = _format_camera_label(cam_id, angle)
        cut_type = str(shot.get("cut_type") or "speaker")
        sync_mode = str(shot.get("sync_mode") or "locked")
        reason_text = str(shot.get("reason_text") or "")
        locked_by_human = bool(shot.get("locked_by_human", False))

        pieces = [p for p in (shot.get("pieces") or []) if isinstance(p, Mapping)]
        for pidx, piece in enumerate(pieces):
            piece_seq += 1
            src_clip_id = str(piece.get("clip_id") or "")
            raw_media_path = piece.get("media_path")
            out_s = max(0, int(piece.get("output_start_ms", shot.get("output_start_ms", 0))))
            out_e = max(out_s + 1, int(piece.get("output_end_ms", shot.get("output_end_ms", out_s + 1))))

            # 全机位无画面缺口（__gap_black__ / __black__）：保留空档 Gap，避免产出断链媒体
            if (
                src_clip_id == "__gap_black__"
                or str(raw_media_path or "").strip() == "__black__"
                or bool(piece.get("is_gap_black", False))
            ):
                if out_e > max_video_end_ms:
                    max_video_end_ms = out_e
                continue

            sync_clip = sync_clip_by_pair.get((cam_id, src_clip_id)) or sync_clip_by_id.get(src_clip_id)

            src_s = max(0, int(piece.get("source_start_ms", 0)))
            src_e = max(src_s + 1, int(piece.get("source_end_ms", src_s + (out_e - out_s))))
            raw_avail = (
                piece.get("available_duration_ms")
                or piece.get("source_duration_ms")
                or (sync_clip.get("source_duration_ms") if isinstance(sync_clip, Mapping) else None)
                or src_e
            )
            media_path = _resolve_media_path(
                raw_media_path or (sync_clip.get("path") if isinstance(sync_clip, Mapping) else None),
                proj_root,
            )

            piece_speed = float(piece.get("speed") or 1.0)
            drift_ppm = _estimate_clip_drift_ppm(piece, sync_clip, angle)
            piece_dur_ms = max(1, out_e - out_s)
            drift_comp_us = int(piece.get("drift_compensated_us", shot.get("drift_compensated_us", 0)) or 0)
            if drift_norm == "native-retime":
                # 系统定义 source = session - offset；基于片段自身首尾局部锚点计算精确源时间斜率，避免全局/局部不一致
                eff_speed = round(piece_speed * (1.0 - drift_ppm * 1e-6), 7)
                residual_ms = 0.0
                if sync_clip is not None and piece.get("session_start_ms") is not None:
                    ps_s = int(piece["session_start_ms"])
                    ps_e = int(piece.get("session_end_ms", ps_s + int(round(piece_dur_ms * piece_speed))))
                    start_off_us = _interpolate_clip_offset_us(sync_clip, ps_s, drift_ppm=drift_ppm)
                    end_off_us = _interpolate_clip_offset_us(sync_clip, ps_e, drift_ppm=drift_ppm)
                    local_sess_us = max(1, (ps_e - ps_s) * 1000)
                    local_src_us = max(1, (ps_e * 1000 - end_off_us) - (ps_s * 1000 - start_off_us))
                    local_ratio = local_src_us / float(local_sess_us)
                    eff_speed = round(piece_speed * local_ratio, 7)
                    raw_src_s = int(round((ps_s * 1000 - start_off_us) / 1000.0))
                    raw_src_e = int(round((ps_e * 1000 - end_off_us) / 1000.0))
                    src_s = max(0, raw_src_s)
                    src_e = max(src_s + 1, raw_src_e)
                    sync_dur = sync_clip.get("source_duration_ms")
                    if sync_dur is not None and int(sync_dur) > 0:
                        max_dur = int(sync_dur)
                        if src_s >= max_dur:
                            src_s = max(0, max_dur - 1)
                        src_e = min(max_dur, max(src_s + 1, src_e))
                    drift_comp_us = int(start_off_us - int(sync_clip.get("offset_us") or 0))
            else:
                eff_speed = piece_speed
                residual_ms = abs(drift_ppm) * 1e-6 * piece_dur_ms / 2.0
                if residual_ms > max_drift_residual_ms:
                    max_drift_residual_ms = residual_ms

            avail_ms = max(src_e, int(raw_avail))
            clip_item = MediaClipItem(
                clip_id=f"{shot_id}_p{pidx + 1:02d}" if shot_id else f"mc_v_{piece_seq:04d}",
                name=f"{cam_label} · {shot_id or f'Shot {piece_seq:02d}'}",
                media_path=media_path,
                timeline_start_ms=out_s,
                timeline_end_ms=out_e,
                source_start_ms=src_s,
                source_end_ms=src_e,
                available_duration_ms=avail_ms,
                speed=eff_speed,
                muted=True,  # 硬铁律：全部视频片段静音，绕过 Resolve 多轨内嵌音频 Bug
                enabled=True,
                metadata={
                    "camera_id": cam_id,
                    "source_clip_id": src_clip_id,
                    "shot_id": shot_id,
                    "cut_type": cut_type,
                    "sync_mode": sync_mode,
                    "reason_text": reason_text,
                    "drift_compensated_us": drift_comp_us,
                    "drift_ppm": drift_ppm,
                    "drift_residual_upper_bound_ms": round(residual_ms, 4),
                    "locked_by_human": locked_by_human,
                    "source_handles_preserved": True,
                    "handle_head_ms": src_s,
                    "handle_tail_ms": max(0, avail_ms - src_e),
                },
            )
            flat_clips.append(clip_item)
            per_cam_clips.setdefault(cam_id, []).append(clip_item)
            if out_e > max_video_end_ms:
                max_video_end_ms = out_e

    timeline = CanonicalTimeline(
        name=f"{project_id}_{cut_name}",
        project_id=project_id,
        cut_name=cut_name,
        fps=fps,
        source_width=src_w,
        source_height=src_h,
        target_width=tgt_w,
        target_height=tgt_h,
        duration_ms=max_video_end_ms,
        metadata={
            "talkcut": {
                "project_id": project_id,
                "cut_name": cut_name,
                "mode": "multicam",
            },
            "multicam": {
                "sequence_role": "program",
                "layout": layout_norm,
                "package_mode": pkg_norm,
                "drift_mode": drift_norm,
                "topology": topology,
                "primary_camera_id": primary_cam_id,
                "fps_num": fps_num,
                "fps_den": fps_den,
                "max_drift_residual_ms": round(max_drift_residual_ms, 4),
                "sync_manifest_sha256": str(multicam_plan.get("sync_manifest_sha256") or ""),
                "edit_sha256": str(multicam_plan.get("edit_sha256") or ""),
                "plan_revision": int(multicam_plan.get("plan_revision", multicam_plan.get("revision", 1)) or 1),
                "plan_version": int(
                    multicam_plan.get(
                        "plan_version",
                        multicam_plan.get("plan_revision", multicam_plan.get("revision", 1)),
                    )
                    or 1
                ),
                "plan_sha256": str(multicam_plan.get("plan_sha256") or ""),
                "plan_fingerprint": str(
                    multicam_plan.get("plan_fingerprint") or multicam_plan.get("plan_sha256") or ""
                ),
                "filler_trim_applied": bool(
                    isinstance(multicam_plan.get("x_filler_trim"), Mapping)
                    and multicam_plan["x_filler_trim"].get("applied")
                ),
            },
        },
    )

    # 2. 按 layout 分配视频轨
    if layout_norm == "flat":
        flat_clips.sort(key=lambda c: (c.timeline_start_ms, c.timeline_end_ms))
        timeline.v1_aroll = flat_clips
        timeline.extra_video_tracks = []
    else:
        v1_clips = sorted(per_cam_clips.get(primary_cam_id, []), key=lambda c: (c.timeline_start_ms, c.timeline_end_ms))
        timeline.v1_aroll = v1_clips
        ordered_extra_cams: list[str] = []
        for angle in angles_list:
            cid = str(angle.get("camera_id") or "")
            if cid and cid != primary_cam_id and cid not in ordered_extra_cams:
                ordered_extra_cams.append(cid)
        for cid in per_cam_clips:
            if cid != primary_cam_id and cid not in ordered_extra_cams:
                ordered_extra_cams.append(cid)

        for track_idx, cam_id in enumerate(ordered_extra_cams, start=2):
            angle = angle_by_id.get(cam_id)
            cam_label = _format_camera_label(cam_id, angle)
            role = str((angle or {}).get("role") or "aux")
            track_name = f"V{track_idx} {cam_label} ({role})"
            clips_sorted = sorted(
                per_cam_clips.get(cam_id, []),
                key=lambda c: (c.timeline_start_ms, c.timeline_end_ms),
            )
            timeline.extra_video_tracks.append((track_name, clips_sorted))

    # 3. 音频防双重叠加铁律（A1 + extra ISO 启用；可选 A3 Program Mix Ref 强制静音禁用）
    audio_routing = multicam_sync.get("audio_routing") if isinstance(multicam_sync.get("audio_routing"), Mapping) else {}
    raw_prog_tracks = [t for t in (audio_routing.get("program_tracks") or []) if isinstance(t, Mapping)]
    prog_tracks: list[Mapping[str, Any]] = []
    for tr in raw_prog_tracks:
        if _is_camera_scratch_track(tr) and topology != "camera_only":
            continue
        prog_tracks.append(tr)

    audio_spans = _build_multicam_audio_spans(multicam_plan, handoff, timeline.duration_ms)
    session_dur_fallback = int(master_clock.get("session_duration_ms") or timeline.duration_ms)

    for tidx, tr in enumerate(prog_tracks):
        track_id = str(tr.get("track_id") or f"track_{tidx + 1}")
        role_label = str(tr.get("role") or tr.get("speaker_id") or track_id)
        tr_path = _resolve_media_path(tr.get("path"), proj_root)
        tr_offset_us = int(tr.get("offset_us") or 0)
        tr_gain_db = float(tr.get("gain_db") or 0.0)
        raw_tr_dur = tr.get("source_duration_ms")
        if raw_tr_dur is None:
            raw_tr_dur = tr.get("duration_ms")
        known_tr_dur_ms: int | None = int(raw_tr_dur) if raw_tr_dur is not None and int(raw_tr_dur) > 0 else None

        track_sess_s = int(round(tr_offset_us / 1000.0))
        track_sess_e: int | None = (track_sess_s + known_tr_dur_ms) if known_tr_dur_ms is not None else None

        clips_for_track: list[MediaClipItem] = []
        for sidx, sp in enumerate(audio_spans, start=1):
            span_out_s = int(sp["out_start_ms"])
            span_out_e = int(sp["out_end_ms"])
            span_sess_s = int(sp["session_start_ms"])
            span_sess_e = int(sp["session_end_ms"])
            sp_speed = float(sp["speed"] or 1.0)

            # 先求 session 区间交集 [span_sess_s, span_sess_e) ∩ [track_sess_s, track_sess_e)，
            # 保留晚开机 ISO 音轨前导静音缺口，严禁把负源入点强行钳位到 0 导致声音提前！
            inter_sess_s = max(span_sess_s, track_sess_s)
            inter_sess_e = min(span_sess_e, track_sess_e) if track_sess_e is not None else span_sess_e
            if inter_sess_e <= inter_sess_s:
                continue

            span_sess_dur = max(1, span_sess_e - span_sess_s)
            span_out_dur = max(1, span_out_e - span_out_s)
            if inter_sess_s == span_sess_s:
                clip_out_s = span_out_s
            else:
                clip_out_s = span_out_s + int(round((inter_sess_s - span_sess_s) * span_out_dur / float(span_sess_dur)))
            if inter_sess_e == span_sess_e:
                clip_out_e = span_out_e
            else:
                clip_out_e = span_out_s + int(round((inter_sess_e - span_sess_s) * span_out_dur / float(span_sess_dur)))
            if clip_out_e <= clip_out_s:
                continue

            raw_src_s = int(round((inter_sess_s * 1000 - tr_offset_us) / 1000.0))
            raw_src_e = int(round((inter_sess_e * 1000 - tr_offset_us) / 1000.0))
            src_s = max(0, raw_src_s)
            if known_tr_dur_ms is not None:
                src_e = min(known_tr_dur_ms, raw_src_e)
                if src_e <= src_s:
                    continue
                avail_ms = known_tr_dur_ms
            else:
                src_e = max(src_s + 1, raw_src_e)
                avail_ms = max(session_dur_fallback, src_e)

            clips_for_track.append(
                MediaClipItem(
                    clip_id=f"audio_{track_id}_{sidx:04d}",
                    name=f"Voice {role_label} {sidx:02d}",
                    media_path=tr_path,
                    timeline_start_ms=clip_out_s,
                    timeline_end_ms=clip_out_e,
                    source_start_ms=src_s,
                    source_end_ms=src_e,
                    available_duration_ms=avail_ms,
                    speed=sp_speed,
                    muted=False,
                    enabled=True,
                    gain_db=tr_gain_db,
                    metadata={
                        "track_id": track_id,
                        "role": role_label,
                        "offset_us": tr_offset_us,
                        "source_handles_preserved": True,
                    },
                )
            )
        if tidx == 0:
            timeline.a1_voice = clips_for_track
        else:
            timeline.extra_audio_tracks.append((f"A{tidx + 1} Voice ({role_label})", clips_for_track))

    # 若存在预渲染参考混音轨，挂载至额外参考音轨并强制 muted=True, enabled=False（严禁与 ISO 同时发声！）
    program_mix_path = _resolve_program_mix_path(multicam_plan, multicam_sync, handoff, proj_root)
    if program_mix_path:
        mix_track_num = 2 + len(timeline.extra_audio_tracks)
        mix_track_name = f"A{mix_track_num} Program Mix Ref"
        timeline.extra_audio_tracks.append(
            (
                mix_track_name,
                [
                    MediaClipItem(
                        clip_id="audio_program_mix_ref_0001",
                        name="Program Mix Ref (Muted)",
                        media_path=program_mix_path,
                        timeline_start_ms=0,
                        timeline_end_ms=timeline.duration_ms,
                        source_start_ms=0,
                        source_end_ms=timeline.duration_ms,
                        available_duration_ms=timeline.duration_ms,
                        speed=1.0,
                        muted=True,
                        enabled=False,
                        gain_db=-96.0,
                        metadata={
                            "track_role": "program_mix_ref",
                            "anti_double_playback": True,
                        },
                    )
                ],
            )
        )

    # 4. 可选字幕透传（若传入 handoff 且含 segments）
    if isinstance(handoff, Mapping) and handoff.get("segments"):
        for idx, seg in enumerate(handoff.get("segments") or [], start=1):
            if not isinstance(seg, Mapping):
                continue
            text = str(seg.get("text") or "").strip()
            if not text:
                continue
            s_ms = max(0, int(seg.get("start_ms", 0)))
            e_ms = max(s_ms + 1, int(seg.get("end_ms", s_ms + 1000)))
            timeline.t1_subtitles.append(
                SubtitleItem(
                    sub_id=str(seg.get("id") or f"sub_{idx:04d}"),
                    text=text,
                    start_ms=s_ms,
                    end_ms=e_ms,
                    speaker_id=str(seg["speaker_id"]) if seg.get("speaker_id") else None,
                    font_family="PingFang SC",
                    font_size=54 if tgt_h > tgt_w else 46,
                    y_norm=-0.58 if tgt_h > tgt_w else -0.78,
                )
            )

    # 5. 4 色 Markers 投影（BLUE 章节 / YELLOW 金句 / RED 复核 / PURPLE 敏感红区）
    color_to_kind = {
        "BLUE": "chapter",
        "YELLOW": "quote",
        "RED": "camera_review",
        "PURPLE": "redaction",
    }
    for mk in multicam_plan.get("markers") or []:
        if not isinstance(mk, Mapping):
            continue
        color = str(mk.get("color") or "BLUE").strip().upper()
        if color not in color_to_kind:
            color = "BLUE"
        start_ms = max(0, int(mk.get("output_start_ms", mk.get("at_ms", mk.get("start_ms", 0)))))
        dur_ms = max(0, int(mk.get("duration_ms", 0)))
        name = str(mk.get("name") or mk.get("label") or f"Marker ({color})")
        kind = str(mk.get("kind") or color_to_kind[color])
        if pkg_norm == "sanitized":
            # sanitized 模式禁止泄漏敏感 excerpt 注释
            note = "" if (color == "PURPLE" or kind == "redaction") else str(mk.get("note") or "")
        else:
            note = str(mk.get("note") or mk.get("excerpt") or "")
        timeline.markers.append(
            TimelineMarker(
                name=name,
                start_ms=start_ms,
                duration_ms=dur_ms,
                color=color,
                kind=kind,
                note=note,
            )
        )
    timeline.markers.sort(key=lambda m: m.start_ms)

    # 6. 可选 SYNC_MAP 序列（session 坐标完整映射各机位物理分卷与换电池缺口）
    sync_map_timeline: CanonicalTimeline | None = None
    if include_sync_map:
        session_dur = max(1, int(master_clock.get("session_duration_ms") or timeline.duration_ms))
        max_sync_end = session_dur
        sync_v1: list[MediaClipItem] = []
        sync_extra_video: list[tuple[str, list[MediaClipItem]]] = []

        ordered_angles: list[Mapping[str, Any]] = []
        primary_angle = angle_by_id.get(primary_cam_id)
        if primary_angle is not None:
            ordered_angles.append(primary_angle)
        for angle in angles_list:
            if str(angle.get("camera_id") or "") != primary_cam_id:
                ordered_angles.append(angle)

        for aidx, angle in enumerate(ordered_angles):
            cam_id = str(angle.get("camera_id") or f"cam_{aidx + 1}")
            cam_label = _format_camera_label(cam_id, angle)
            role = str(angle.get("role") or "aux")
            angle_items: list[MediaClipItem] = []

            raw_clips = [c for c in (angle.get("clips") or []) if isinstance(c, Mapping)]
            raw_clips.sort(key=lambda c: int(c.get("session_start_ms", 0)))
            for cidx, c in enumerate(raw_clips, start=1):
                raw_s_start = int(c.get("session_start_ms", 0))
                raw_s_end = int(c.get("session_end_ms", raw_s_start + int(c.get("source_duration_ms", 1000))))
                t_s = max(0, raw_s_start)
                t_e = max(t_s + 1, raw_s_end)
                c_drift_ppm = _estimate_clip_drift_ppm(None, c, angle)
                c_speed = round(1.0 - c_drift_ppm * 1e-6, 7) if drift_norm == "native-retime" else 1.0
                if drift_norm == "native-retime":
                    start_off_us = _interpolate_clip_offset_us(c, t_s, drift_ppm=c_drift_ppm)
                    end_off_us = _interpolate_clip_offset_us(c, t_e, drift_ppm=c_drift_ppm)
                    src_s = max(0, int(round((t_s * 1000 - start_off_us) / 1000.0)))
                    src_e = max(src_s + 1, int(round((t_e * 1000 - end_off_us) / 1000.0)))
                    raw_c_dur = c.get("source_duration_ms")
                    if raw_c_dur is not None and int(raw_c_dur) > 0:
                        max_c_dur = int(raw_c_dur)
                        if src_s >= max_c_dur:
                            src_s = max(0, max_c_dur - 1)
                        src_e = min(max_c_dur, max(src_s + 1, src_e))
                        avail_ms = max_c_dur
                    else:
                        avail_ms = src_e
                else:
                    # 若该机位早于 session=0 开机，源入点自动向后偏移对齐 session=0
                    src_s = max(0, -raw_s_start) if raw_s_start < 0 else 0
                    src_e = src_s + (t_e - t_s)
                    avail_ms = max(src_e, int(c.get("source_duration_ms") or src_e))
                angle_items.append(
                    MediaClipItem(
                        clip_id=f"sync_{cam_id}_{cidx:02d}",
                        name=f"{cam_label} · {c.get('clip_id') or f'Clip {cidx:02d}'}",
                        media_path=_resolve_media_path(c.get("path"), proj_root),
                        timeline_start_ms=t_s,
                        timeline_end_ms=t_e,
                        source_start_ms=src_s,
                        source_end_ms=src_e,
                        available_duration_ms=avail_ms,
                        speed=c_speed,
                        muted=True,
                        enabled=True,
                        metadata={
                            "camera_id": cam_id,
                            "source_clip_id": str(c.get("clip_id") or ""),
                            "offset_us": int(c.get("offset_us") or 0),
                            "reliable": bool(c.get("reliable", True)),
                            "drift_ppm": c_drift_ppm,
                            "sequence_role": "sync_map",
                        },
                    )
                )
                if t_e > max_sync_end:
                    max_sync_end = t_e

            if aidx == 0:
                sync_v1 = angle_items
            else:
                sync_extra_video.append((f"V{aidx + 1} {cam_label} ({role})", angle_items))

        sync_a1: list[MediaClipItem] = []
        sync_extra_audio: list[tuple[str, list[MediaClipItem]]] = []
        for tidx, tr in enumerate(prog_tracks):
            track_id = str(tr.get("track_id") or f"track_{tidx + 1}")
            role_label = str(tr.get("role") or tr.get("speaker_id") or track_id)
            tr_path = _resolve_media_path(tr.get("path"), proj_root)
            tr_offset_us = int(tr.get("offset_us") or 0)
            raw_tr_dur = tr.get("source_duration_ms")
            if raw_tr_dur is None:
                raw_tr_dur = tr.get("duration_ms")
            known_tr_dur_ms = int(raw_tr_dur) if raw_tr_dur is not None and int(raw_tr_dur) > 0 else None

            track_sess_s = int(round(tr_offset_us / 1000.0))
            track_sess_e = (track_sess_s + known_tr_dur_ms) if known_tr_dur_ms is not None else None
            t_s = max(0, track_sess_s)
            t_e = min(max_sync_end, track_sess_e) if track_sess_e is not None else max_sync_end
            sync_track_items: list[MediaClipItem] = []
            if t_e > t_s:
                src_s = max(0, int(round((t_s * 1000 - tr_offset_us) / 1000.0)))
                raw_src_e = int(round((t_e * 1000 - tr_offset_us) / 1000.0))
                if known_tr_dur_ms is not None:
                    src_e = min(known_tr_dur_ms, raw_src_e)
                    avail_ms = known_tr_dur_ms
                else:
                    src_e = max(src_s + 1, raw_src_e)
                    avail_ms = max(max_sync_end, src_e)
                if src_e > src_s:
                    sync_track_items.append(
                        MediaClipItem(
                            clip_id=f"sync_audio_{track_id}_0001",
                            name=f"Sync Voice {role_label}",
                            media_path=tr_path,
                            timeline_start_ms=t_s,
                            timeline_end_ms=t_e,
                            source_start_ms=src_s,
                            source_end_ms=src_e,
                            available_duration_ms=avail_ms,
                            speed=1.0,
                            muted=False,
                            enabled=True,
                            gain_db=float(tr.get("gain_db") or 0.0),
                            metadata={"track_id": track_id, "role": role_label, "offset_us": tr_offset_us},
                        )
                    )
            if tidx == 0:
                sync_a1 = sync_track_items
            else:
                sync_extra_audio.append((f"A{tidx + 1} Voice ({role_label})", sync_track_items))

        sync_markers: list[TimelineMarker] = []
        for rz in redaction_zones:
            rs = max(0, int(rz.get("session_start_ms", 0)))
            re_ = max(rs, int(rz.get("session_end_ms", rs)))
            sync_markers.append(
                TimelineMarker(
                    name=f"[敏感红区] {rz.get('zone_id') or 'redaction'}",
                    start_ms=rs,
                    duration_ms=re_ - rs,
                    color="PURPLE",
                    kind="redaction",
                    note=f"status={rz.get('status', '')} action={rz.get('action', '')}",
                )
            )
        sync_markers.sort(key=lambda m: m.start_ms)

        sync_map_timeline = CanonicalTimeline(
            name=f"{timeline.name}_SYNC_MAP",
            project_id=project_id,
            cut_name=cut_name,
            fps=fps,
            source_width=src_w,
            source_height=src_h,
            target_width=tgt_w,
            target_height=tgt_h,
            duration_ms=max_sync_end,
            v1_aroll=sync_v1,
            a1_voice=sync_a1,
            extra_video_tracks=sync_extra_video,
            extra_audio_tracks=sync_extra_audio,
            markers=sync_markers,
            metadata={
                "talkcut": {
                    "project_id": project_id,
                    "cut_name": cut_name,
                    "mode": "multicam",
                },
                "multicam": {
                    "sequence_role": "sync_map",
                    "layout": "stacked",
                    "package_mode": pkg_norm,
                    "drift_mode": drift_norm,
                    "topology": topology,
                    "primary_camera_id": primary_cam_id,
                    "fps_num": fps_num,
                    "fps_den": fps_den,
                },
            },
        )

    return timeline, sync_map_timeline


def localize_timeline_media(
    timeline: CanonicalTimeline,
    out_dir: Path,
) -> list[str]:
    """当用户启用 `--copy-media` 时，将全部引用媒体拷贝/硬链进 `<out_dir>/media/` 并重写路径。"""

    media_dir = out_dir / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    copied_map: dict[str, str] = {}
    copied_files: list[str] = []

    all_tracks: list[list[MediaClipItem]] = [
        timeline.v1_aroll,
        timeline.v2_broll,
        timeline.v3_overlay,
        timeline.a1_voice,
        timeline.a2_sfx,
        timeline.a3_bgm,
        *(clips for _, clips in timeline.extra_video_tracks),
        *(clips for _, clips in timeline.extra_audio_tracks),
    ]
    for track in all_tracks:
        for clip in track:
            if not clip.media_path:
                continue
            src = Path(clip.media_path)
            if not src.is_file():
                continue
            key = str(src.resolve())
            if key not in copied_map:
                dst = media_dir / src.name
                counter = 1
                while dst.exists():
                    dst = media_dir / f"{src.stem}_{counter}{src.suffix}"
                    counter += 1
                try:
                    os.link(src, dst)
                except OSError:
                    shutil.copy2(src, dst)
                copied_map[key] = str(dst.resolve())
                copied_files.append(dst.name)
            clip.media_path = copied_map[key]
    return copied_files


__all__ = [
    "CanonicalTimeline",
    "MediaClipItem",
    "SubtitleItem",
    "TimelineMarker",
    "TransformSpec",
    "build_canonical_timeline",
    "build_multicam_canonical_timeline",
    "compute_crop_transform",
    "localize_timeline_media",
]
