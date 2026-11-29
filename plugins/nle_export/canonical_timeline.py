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
import os
from pathlib import Path
import shutil
from typing import Any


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
    """时间轴标记点（BLUE=章节 / YELLOW=金句 / RED=导播复核）。"""

    name: str
    start_ms: int
    duration_ms: int
    color: str  # "BLUE" | "YELLOW" | "RED"
    kind: str  # "chapter" | "quote" | "camera_review"
    note: str = ""


@dataclass
class CanonicalTimeline:
    """跨 NLE 导出器的统一 7 轨时间轴模型。"""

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
    markers: list[TimelineMarker] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def track_counts(self) -> dict[str, int]:
        return {
            "video": len(self.v1_aroll),
            "broll": len(self.v2_broll),
            "overlay": len(self.v3_overlay),
            "subtitle": len(self.t1_subtitles),
            "voice": len(self.a1_voice),
            "sfx": len(self.a2_sfx),
            "bgm": len(self.a3_bgm),
        }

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
            out_s = max(0, int(sp.get("out_start_ms", 0)))
            out_e = max(out_s + 1, int(sp.get("out_end_ms", out_s + 1)))
            src_s = max(0, int(sp.get("source_start_ms", out_s)))
            src_e = max(src_s + 1, int(sp.get("source_end_ms", src_s + (out_e - out_s))))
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
    if isinstance(sfx_plan, Mapping) and sfx_plan.get("enabled") is True:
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

    # ===== A3 (BGM) =====
    resolved_bgm = _resolve_media_path(bgm_path, proj_root) if bgm_path else ""
    bgm_cfg = sfx_plan.get("bgm") if isinstance(sfx_plan, Mapping) and isinstance(sfx_plan.get("bgm"), Mapping) else {}
    if not resolved_bgm and bgm_cfg.get("enabled") and bgm_cfg.get("track_path"):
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


def localize_timeline_media(
    timeline: CanonicalTimeline,
    out_dir: Path,
) -> list[str]:
    """当用户启用 `--copy-media` 时，将全部引用媒体拷贝/硬链进 `<out_dir>/media/` 并重写路径。"""

    media_dir = out_dir / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    copied_map: dict[str, str] = {}
    copied_files: list[str] = []

    all_tracks = (
        timeline.v1_aroll,
        timeline.v2_broll,
        timeline.v3_overlay,
        timeline.a1_voice,
        timeline.a2_sfx,
        timeline.a3_bgm,
    )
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
    "compute_crop_transform",
    "localize_timeline_media",
]
