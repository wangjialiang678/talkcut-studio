"""茶歇/黑屏/静帧超长死区双证粗砍与原时间戳无损映射（prep_timeline_map.json）。"""

from __future__ import annotations

import re
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from ..contracts import atomic_write_json
from ..features import AudioFrame, extract_audio, load_rms_frames
from ..video_exporter import export_video_plan
from .ops import remux_media
from .probe import probe_media, resolve_media_tool

_BLACK_DUR_RE = re.compile(r"black_duration:([0-9]+(?:\.[0-9]+)?)")
_BLACK_START_RE = re.compile(r"black_start:([0-9]+(?:\.[0-9]+)?)")
_BLACK_END_RE = re.compile(r"black_end:([0-9]+(?:\.[0-9]+)?)")
_FREEZE_DUR_RE = re.compile(r"freeze_duration:\s*([0-9]+(?:\.[0-9]+)?)")
_FREEZE_START_RE = re.compile(r"freeze_start:\s*([0-9]+(?:\.[0-9]+)?)")
_FREEZE_END_RE = re.compile(r"freeze_end:\s*([0-9]+(?:\.[0-9]+)?)")


@dataclass(frozen=True)
class DeadzoneInterval:
    """识别出的单段死区候选区间。"""

    start_ms: int
    end_ms: int
    kind: Literal["black_silent", "frozen_silent", "long_silence"]
    mean_rms_db: float
    visual_evidence: str
    decision: Literal["drop_candidate", "review"]

    @property
    def duration_ms(self) -> int:
        return max(0, self.end_ms - self.start_ms)

    def to_dict(self) -> dict[str, Any]:
        return {
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "duration_ms": self.duration_ms,
            "kind": self.kind,
            "mean_rms_db": round(self.mean_rms_db, 2),
            "visual_evidence": self.visual_evidence,
            "decision": self.decision,
        }


@dataclass(frozen=True)
class TimeMapSegment:
    """粗砍后时间轴 ↔ 原始母片时间轴的双向映射段。"""

    trimmed_start_ms: int
    trimmed_end_ms: int
    original_start_ms: int
    original_end_ms: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "trimmed_start_ms": self.trimmed_start_ms,
            "trimmed_end_ms": self.trimmed_end_ms,
            "original_start_ms": self.original_start_ms,
            "original_end_ms": self.original_end_ms,
        }

    def to_source_time_map_entry(self) -> dict[str, int]:
        """转换为 handoff.json source.source_time_map 标准格式。"""

        return {
            "prepped_start_ms": self.trimmed_start_ms,
            "prepped_end_ms": self.trimmed_end_ms,
            "raw_start_ms": self.original_start_ms,
            "raw_end_ms": self.original_end_ms,
        }


@dataclass(frozen=True)
class DeadzoneReport:
    """死区检测与保留区间汇总报告。"""

    source_path: str
    duration_ms: int
    deadzones: list[DeadzoneInterval]
    kept_ranges_ms: list[tuple[int, int]]
    time_map: list[TimeMapSegment]
    total_dropped_ms: int
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_path": self.source_path,
            "duration_ms": self.duration_ms,
            "deadzones": [dz.to_dict() for dz in self.deadzones],
            "kept_ranges_ms": [[s, e] for s, e in self.kept_ranges_ms],
            "time_map": [seg.to_dict() for seg in self.time_map],
            "source_time_map": [seg.to_source_time_map_entry() for seg in self.time_map],
            "total_dropped_ms": self.total_dropped_ms,
            "warnings": list(self.warnings),
        }


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return -120.0
    ordered = sorted(values)
    idx = (len(ordered) - 1) * (max(0.0, min(100.0, pct)) / 100.0)
    lo = int(idx)
    hi = min(len(ordered) - 1, lo + 1)
    frac = idx - lo
    return ordered[lo] * (1.0 - frac) + ordered[hi] * frac


def _parse_visual_probe_stderr(stderr_text: str, window_s: float) -> tuple[float, float]:
    """解析 FFmpeg blackdetect 与 freezedetect 日志，返回 (black_ratio, freeze_ratio)。"""

    if window_s <= 0:
        return 0.0, 0.0

    # 优先汇总显式 *_duration；若段延续至窗尾未打印 duration，则按 window_s - start 兜底
    black_total = sum(float(m.group(1)) for m in _BLACK_DUR_RE.finditer(stderr_text))
    black_starts = [float(m.group(1)) for m in _BLACK_START_RE.finditer(stderr_text)]
    black_ends = [float(m.group(1)) for m in _BLACK_END_RE.finditer(stderr_text)]
    if len(black_starts) > len(black_ends):
        black_total += max(0.0, window_s - black_starts[-1])

    freeze_total = sum(float(m.group(1)) for m in _FREEZE_DUR_RE.finditer(stderr_text))
    freeze_starts = [float(m.group(1)) for m in _FREEZE_START_RE.finditer(stderr_text)]
    freeze_ends = [float(m.group(1)) for m in _FREEZE_END_RE.finditer(stderr_text)]
    if len(freeze_starts) > len(freeze_ends):
        freeze_total += max(0.0, window_s - freeze_starts[-1])

    black_ratio = max(0.0, min(1.0, black_total / window_s))
    freeze_ratio = max(0.0, min(1.0, freeze_total / window_s))
    return black_ratio, freeze_ratio


def _probe_visual_window(
    source: Path,
    start_ms: int,
    end_ms: int,
    *,
    timeout_seconds: int = 120,
) -> tuple[float, float]:
    """仅对静音候选窗做 0.5fps 稀疏视觉抽帧双证（blackdetect + freezedetect）。"""

    ffmpeg = resolve_media_tool("ffmpeg")
    win_s = max(0.1, (end_ms - start_ms) / 1000.0)
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-v",
        "info",
        "-nostats",
        "-ss",
        f"{start_ms / 1000.0:.3f}",
        "-t",
        f"{win_s:.3f}",
        "-i",
        str(source),
        "-vf",
        "fps=0.5,scale=320:-2,blackdetect=d=3:pix_th=0.10,freezedetect=n=-50dB:d=5",
        "-an",
        "-f",
        "null",
        "-",
    ]
    res = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout_seconds,
    )
    return _parse_visual_probe_stderr(res.stderr or "", win_s)


def _find_silent_windows(
    frames: list[AudioFrame],
    *,
    silence_db: float,
    min_deadzone_ms: int,
) -> list[tuple[int, int, float]]:
    windows: list[tuple[int, int, float]] = []
    run_start: int | None = None
    run_end: int = 0
    rms_values: list[float] = []

    for frame in frames:
        if frame.rms_db < silence_db:
            if run_start is None:
                run_start = frame.start_ms
                rms_values = [frame.rms_db]
            else:
                rms_values.append(frame.rms_db)
            run_end = frame.end_ms
        else:
            if run_start is not None and (run_end - run_start) >= min_deadzone_ms:
                windows.append((run_start, run_end, sum(rms_values) / len(rms_values)))
            run_start = None
            rms_values = []

    if run_start is not None and (run_end - run_start) >= min_deadzone_ms:
        windows.append((run_start, run_end, sum(rms_values) / len(rms_values)))
    return windows


def _compute_kept_and_time_map(
    duration_ms: int,
    drop_spans: list[tuple[int, int]],
) -> tuple[list[tuple[int, int]], list[TimeMapSegment], int]:
    """按待砍区间求补集并构建无损时间映射表。"""

    if duration_ms <= 0:
        return [], [], 0

    # 合并重叠/相邻待砍区间
    merged_drops: list[tuple[int, int]] = []
    for ds, de in sorted(drop_spans):
        ds = max(0, min(duration_ms, ds))
        de = max(0, min(duration_ms, de))
        if de <= ds:
            continue
        if not merged_drops or ds > merged_drops[-1][1]:
            merged_drops.append((ds, de))
        else:
            merged_drops[-1] = (merged_drops[-1][0], max(merged_drops[-1][1], de))

    kept: list[tuple[int, int]] = []
    cursor = 0
    for ds, de in merged_drops:
        if ds > cursor:
            kept.append((cursor, ds))
        cursor = max(cursor, de)
    if cursor < duration_ms:
        kept.append((cursor, duration_ms))

    time_map: list[TimeMapSegment] = []
    out_cursor = 0
    for ks, ke in kept:
        span = ke - ks
        time_map.append(
            TimeMapSegment(
                trimmed_start_ms=out_cursor,
                trimmed_end_ms=out_cursor + span,
                original_start_ms=ks,
                original_end_ms=ke,
            )
        )
        out_cursor += span

    total_dropped = max(0, duration_ms - out_cursor)
    return kept, time_map, total_dropped


def detect_deadzones(
    source: str | Path,
    *,
    wav_path: str | Path | None = None,
    min_deadzone_s: float = 15.0,
    silence_db: float = -42.0,
    keep_pad_ms: int = 1000,
    require_visual_confirm: bool = True,
    timeout_seconds: int = 600,
) -> DeadzoneReport:
    """音频静音扫测 + 稀疏视觉双证识别茶歇/黑屏/静帧超长死区。"""

    if min_deadzone_s <= 0:
        raise ValueError("min_deadzone_s 必须大于 0")
    if keep_pad_ms < 0:
        raise ValueError("keep_pad_ms 不能为负数")

    src_path = Path(source)
    warnings: list[str] = []

    has_video = True
    duration_ms = 0
    if src_path.exists():
        try:
            probe = probe_media(src_path, timeout_seconds=min(60, timeout_seconds))
            has_video = probe.has_video
            duration_ms = probe.duration_ms
        except RuntimeError:
            # 当单测直接传假路径 + 外部合成 wav_path 时优雅降级
            if wav_path is None:
                raise
            has_video = require_visual_confirm
    elif wav_path is None:
        raise FileNotFoundError(f"媒体文件不存在：{src_path}")

    with tempfile.TemporaryDirectory(prefix="talkcut-deadzone-") as tmp_dir:
        if wav_path is not None:
            resolved_wav = Path(wav_path)
        else:
            resolved_wav = Path(tmp_dir) / "deadzone_16k.wav"
            extract_audio(src_path, resolved_wav, timeout_seconds=timeout_seconds)
        frames = load_rms_frames(resolved_wav, frame_ms=250)

    if duration_ms <= 0 and frames:
        duration_ms = frames[-1].end_ms

    if not frames or duration_ms <= 0:
        return DeadzoneReport(
            source_path=str(src_path),
            duration_ms=duration_ms,
            deadzones=[],
            kept_ranges_ms=[(0, duration_ms)] if duration_ms > 0 else [],
            time_map=[TimeMapSegment(0, duration_ms, 0, duration_ms)] if duration_ms > 0 else [],
            total_dropped_ms=0,
            warnings=warnings,
        )

    # 底噪自适应兜底：嘈杂会场 p10 > -38 dB 时微幅上浮静音阈值
    effective_silence_db = float(silence_db)
    p10_db = _percentile([f.rms_db for f in frames], 10.0)
    if p10_db > -38.0:
        adapted = min(-32.0, p10_db + 4.0)
        if adapted > effective_silence_db:
            warnings.append(
                f"检测到较高环境底噪（p10={p10_db:.1f} dB），静音判定阈值已自适应调整为 {adapted:.1f} dB"
            )
            effective_silence_db = adapted

    min_deadzone_ms = int(round(min_deadzone_s * 1000.0))
    silent_candidates = _find_silent_windows(
        frames,
        silence_db=effective_silence_db,
        min_deadzone_ms=min_deadzone_ms,
    )

    deadzones: list[DeadzoneInterval] = []
    for ws, we, mean_db in silent_candidates:
        if require_visual_confirm and has_video:
            black_ratio, freeze_ratio = _probe_visual_window(
                src_path,
                ws,
                we,
                timeout_seconds=min(timeout_seconds, 180),
            )
            if black_ratio >= 0.85:
                deadzones.append(
                    DeadzoneInterval(
                        start_ms=ws,
                        end_ms=we,
                        kind="black_silent",
                        mean_rms_db=mean_db,
                        visual_evidence=f"blackdetect({black_ratio * 100:.0f}%)",
                        decision="drop_candidate",
                    )
                )
            elif freeze_ratio >= 0.85:
                deadzones.append(
                    DeadzoneInterval(
                        start_ms=ws,
                        end_ms=we,
                        kind="frozen_silent",
                        mean_rms_db=mean_db,
                        visual_evidence=f"freezedetect({freeze_ratio * 100:.0f}%)",
                        decision="drop_candidate",
                    )
                )
            else:
                deadzones.append(
                    DeadzoneInterval(
                        start_ms=ws,
                        end_ms=we,
                        kind="long_silence",
                        mean_rms_db=mean_db,
                        visual_evidence=f"active_visual(black={black_ratio * 100:.0f}%,freeze={freeze_ratio * 100:.0f}%)",
                        decision="review",
                    )
                )
        else:
            deadzones.append(
                DeadzoneInterval(
                    start_ms=ws,
                    end_ms=we,
                    kind="long_silence",
                    mean_rms_db=mean_db,
                    visual_evidence="audio_only",
                    decision="drop_candidate",
                )
            )

    # 双向保留呼吸余量并计算待砍区间
    drop_spans: list[tuple[int, int]] = []
    for dz in deadzones:
        if dz.decision != "drop_candidate":
            continue
        ds = dz.start_ms + keep_pad_ms
        de = dz.end_ms - keep_pad_ms
        if de > ds:
            drop_spans.append((ds, de))

    kept, time_map, total_dropped = _compute_kept_and_time_map(duration_ms, drop_spans)

    # 安全护栏：若全片超过 95% 被判为死区（如无声录屏），拒绝清空全片，全部降级 review
    if duration_ms > 0 and (total_dropped / duration_ms) > 0.95:
        warnings.append(
            f"死区占比超过 95%（{total_dropped / duration_ms * 100:.1f}%），为防止清空无声录屏已全部降级为 review 保留"
        )
        deadzones = [
            DeadzoneInterval(
                start_ms=dz.start_ms,
                end_ms=dz.end_ms,
                kind=dz.kind,
                mean_rms_db=dz.mean_rms_db,
                visual_evidence=dz.visual_evidence,
                decision="review",
            )
            for dz in deadzones
        ]
        kept, time_map, total_dropped = _compute_kept_and_time_map(duration_ms, [])

    return DeadzoneReport(
        source_path=str(src_path),
        duration_ms=duration_ms,
        deadzones=deadzones,
        kept_ranges_ms=kept,
        time_map=time_map,
        total_dropped_ms=total_dropped,
        warnings=warnings,
    )


def map_trimmed_to_original_ms(
    trimmed_ms: int,
    time_map: list[TimeMapSegment],
) -> int:
    """将粗砍后视频时间轴的毫秒坐标无损还原为原始母片毫秒坐标。"""

    if not time_map:
        return max(0, int(trimmed_ms))

    target = max(0, int(trimmed_ms))
    if target <= time_map[0].trimmed_start_ms:
        return time_map[0].original_start_ms

    for seg in time_map:
        if seg.trimmed_start_ms <= target <= seg.trimmed_end_ms:
            return seg.original_start_ms + (target - seg.trimmed_start_ms)

    last = time_map[-1]
    return last.original_end_ms + max(0, target - last.trimmed_end_ms)


def map_original_to_trimmed_ms(
    original_ms: int,
    time_map: list[TimeMapSegment],
) -> int | None:
    """将原始母片时间映射到粗砍后时间；若落入被砍死区返回 None。"""

    if not time_map:
        return max(0, int(original_ms))
    target = int(original_ms)
    for seg in time_map:
        if seg.original_start_ms <= target <= seg.original_end_ms:
            return seg.trimmed_start_ms + (target - seg.original_start_ms)
    return None


def strip_deadzones(
    source: str | Path,
    report: DeadzoneReport,
    output: str | Path,
    *,
    map_output: str | Path | None = None,
    mode: Literal["smartcut", "reencode"] = "reencode",
    timeout_seconds: int = 3600,
) -> dict[str, Any]:
    """按 DeadzoneReport 粗砍茶歇死区并落盘 prep_timeline_map.json。"""

    src_path = Path(source)
    out_path = Path(output)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    resolved_map_path = (
        Path(map_output)
        if map_output is not None
        else out_path.parent / "prep_timeline_map.json"
    )
    map_payload = {
        "schema_version": "talkcut.prep_timeline_map/v1",
        "source_path": str(src_path),
        "output_path": str(out_path),
        "duration_ms": report.duration_ms,
        "total_dropped_ms": report.total_dropped_ms,
        "time_map": [seg.to_dict() for seg in report.time_map],
        "source_time_map": [seg.to_source_time_map_entry() for seg in report.time_map],
        "deadzones": [dz.to_dict() for dz in report.deadzones],
        "warnings": list(report.warnings),
    }
    atomic_write_json(resolved_map_path, map_payload)

    if report.total_dropped_ms <= 0 or not report.kept_ranges_ms:
        remux_media(src_path, out_path, timeout_seconds=timeout_seconds)
        return {
            "source_path": str(src_path),
            "output_path": str(out_path),
            "map_path": str(resolved_map_path),
            "dropped_ms": 0,
            "skipped": True,
            "mode": "remux",
        }

    clip_plan = {
        "strategy": "prep_deadzone_strip",
        "source_video": str(src_path),
        "ranges": [
            {
                "start_ms": start_ms,
                "end_ms": end_ms,
                "original_start_ms": start_ms,
                "original_end_ms": end_ms,
                "source_segment_ids": [f"prep_span_{idx:04d}"],
                "adjustment_reason": "deadzone_strip",
                "confidence": 1.0,
            }
            for idx, (start_ms, end_ms) in enumerate(report.kept_ranges_ms, start=1)
        ],
    }
    manifest = export_video_plan(
        src_path,
        clip_plan,
        out_path,
        mode=mode,
        timeout_seconds=timeout_seconds,
    )
    return {
        "source_path": str(src_path),
        "output_path": str(out_path),
        "map_path": str(resolved_map_path),
        "dropped_ms": report.total_dropped_ms,
        "kept_range_count": len(report.kept_ranges_ms),
        "skipped": False,
        "mode": mode,
        "export_manifest": manifest,
    }


__all__ = [
    "DeadzoneInterval",
    "DeadzoneReport",
    "TimeMapSegment",
    "detect_deadzones",
    "map_original_to_trimmed_ms",
    "map_trimmed_to_original_ms",
    "strip_deadzones",
]
