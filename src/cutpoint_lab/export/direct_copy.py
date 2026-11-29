from __future__ import annotations

from bisect import bisect_left
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from dataclasses import replace
from fractions import Fraction
import json
import logging
import os
from pathlib import Path
import shutil
import statistics
import subprocess
import tempfile
from typing import Any, Iterable, Sequence


logger = logging.getLogger(__name__)

_SNAP_STRATEGIES = {"nearest", "before", "after"}
_IDR_NAL_TYPES = {19, 20}
_CRA_NAL_TYPE = 21
_RASL_NAL_TYPES = {8, 9}


class DirectCopyShiftError(RuntimeError):
    """关键帧吸附位移超过 direct-copy 的安全容差。"""


@dataclass(frozen=True)
class VideoPacket:
    pts: int
    dts: int
    duration: int
    flags: str
    nal_types: tuple[int, ...] = ()
    pos: int | None = None
    size: int | None = None


@dataclass(frozen=True)
class PlannedRange:
    source_range_index: int
    requested_range: dict[str, Any]
    start_packet_index: int
    end_packet_index: int
    start_pts: int
    snapped_end_pts: int
    effective_end_pts: int
    entry_rasl_indices: tuple[int, ...]
    entry_roll_ticks: int
    end_rel_dts: int | None
    expected_video_packets: int
    short_range_expanded: bool
    snap_strategy: str
    time_base: tuple[int, int]

    @property
    def duration_ticks(self) -> int:
        return self.effective_end_pts - self.start_pts

    @property
    def duration_seconds(self) -> float:
        numerator, denominator = self.time_base
        return self.duration_ticks * numerator / denominator


@dataclass(frozen=True)
class SourceMedia:
    video_packets: tuple[VideoPacket, ...]
    video_time_base: tuple[int, int]
    video_duration_ticks: int
    frame_rate: tuple[int, int]
    audio_time_base: tuple[int, int] | None
    nal_length_size: int
    max_gop_ticks: int

    @property
    def frame_seconds(self) -> float:
        numerator, denominator = self.frame_rate
        return denominator / numerator


@dataclass(frozen=True)
class MediaSummary:
    format_duration_seconds: float
    video_duration_seconds: float
    video_packets: int
    audio_duration_seconds: float | None


def snap_timestamp(value: int, key_pts: Sequence[int], strategy: str = "nearest") -> int:
    if strategy not in _SNAP_STRATEGIES:
        raise ValueError(f"Unsupported snap strategy: {strategy}")
    if not key_pts:
        raise ValueError("Cannot snap without keyframes")

    position = bisect_left(key_pts, value)
    before = key_pts[max(0, position - 1)]
    after = key_pts[min(len(key_pts) - 1, position)]
    if position < len(key_pts) and key_pts[position] == value:
        before = after = key_pts[position]

    if strategy == "before":
        return before
    if strategy == "after":
        return after
    return min((before, after), key=lambda item: (abs(item - value), item))


def classify_entry_rasl(packets: Sequence[VideoPacket], entry_index: int) -> tuple[int, ...]:
    try:
        entry = packets[entry_index]
    except IndexError as error:
        raise ValueError("Entry packet index is out of bounds") from error

    entry_vcl = _vcl_types(entry)
    if not entry_vcl or not set(entry_vcl).issubset(_IDR_NAL_TYPES | {_CRA_NAL_TYPE}):
        raise ValueError(f"Entry packet is not an IDR/CRA access point: NAL types={entry.nal_types}")
    if set(entry_vcl).issubset(_IDR_NAL_TYPES):
        return ()

    rasl_indices: list[int] = []
    for index in range(entry_index + 1, len(packets)):
        packet = packets[index]
        if packet.pts >= entry.pts:
            break
        vcl_types = _vcl_types(packet)
        if not vcl_types or not set(vcl_types).issubset(_RASL_NAL_TYPES):
            raise ValueError(
                "Lower-PTS packet after entry CRA is not RASL: "
                f"packet={index} NAL types={packet.nal_types}"
            )
        rasl_indices.append(index)
    return tuple(rasl_indices)


def plan_direct_copy_ranges(
    ranges: Iterable[dict[str, Any]],
    video_packets: Sequence[VideoPacket],
    *,
    time_base: tuple[int, int],
    duration_ticks: int,
    snap_strategy: str = "nearest",
) -> list[PlannedRange]:
    if snap_strategy not in _SNAP_STRATEGIES:
        raise ValueError(f"Unsupported snap strategy: {snap_strategy}")
    if not video_packets:
        raise ValueError("Source video has no packets")
    numerator, denominator = time_base
    if numerator <= 0 or denominator <= 0:
        raise ValueError("Video time base must be positive")

    key_indices = [index for index, packet in enumerate(video_packets) if "K" in packet.flags]
    if not key_indices:
        raise ValueError("Source video has no keyframes")
    key_pts = [video_packets[index].pts for index in key_indices]
    end_boundaries = sorted({*key_pts, duration_ticks})
    key_index_by_pts = dict(zip(key_pts, key_indices))
    gop_ticks = statistics.median(
        right - left for left, right in zip(key_pts, key_pts[1:])
    ) if len(key_pts) > 1 else duration_ticks

    result: list[PlannedRange] = []
    for source_index, requested in enumerate(ranges):
        requested_start = _ms_to_ticks(requested.get("start_ms", 0), time_base)
        requested_end = min(
            duration_ticks,
            _ms_to_ticks(requested.get("end_ms", 0), time_base),
        )
        requested_start = min(duration_ticks, requested_start)
        if requested_start < 0 or requested_end < 0:
            raise ValueError("Clip plan ranges cannot contain negative timestamps")
        if requested_end <= requested_start:
            continue

        snapped_start = snap_timestamp(requested_start, key_pts, snap_strategy)
        snapped_end = snap_timestamp(requested_end, end_boundaries, snap_strategy)
        short_range = requested_end - requested_start < gop_ticks
        if short_range or snapped_end <= snapped_start:
            # 短段策略独立于普通切点的吸附方向：始终选择总位移最小的单个 GOP。
            snapped_start, snapped_end = _nearest_gop(
                requested_start,
                requested_end,
                key_pts,
                duration_ticks,
            )
            short_range = True

        start_packet_index = key_index_by_pts[snapped_start]
        if snapped_end == duration_ticks:
            end_packet_index = len(video_packets)
            end_rel_dts = None
        else:
            end_packet_index = key_index_by_pts[snapped_end]
            end_rel_dts = video_packets[end_packet_index].dts - snapped_start

        entry_rasl = classify_entry_rasl(video_packets, start_packet_index)
        entry_rasl_set = set(entry_rasl)
        kept_packets = [
            packet
            for index, packet in enumerate(
                video_packets[start_packet_index:end_packet_index],
                start=start_packet_index,
            )
            if index not in entry_rasl_set
        ]
        if not kept_packets:
            raise ValueError(f"Range {source_index + 1} contains no copyable video packets")
        effective_end = max(packet.pts + packet.duration for packet in kept_packets)
        if effective_end <= snapped_start:
            raise ValueError(f"Range {source_index + 1} has a non-positive effective duration")

        result.append(
            PlannedRange(
                source_range_index=source_index,
                requested_range=dict(requested),
                start_packet_index=start_packet_index,
                end_packet_index=end_packet_index,
                start_pts=snapped_start,
                snapped_end_pts=snapped_end,
                effective_end_pts=effective_end,
                entry_rasl_indices=entry_rasl,
                entry_roll_ticks=sum(video_packets[index].duration for index in entry_rasl),
                end_rel_dts=end_rel_dts,
                expected_video_packets=len(kept_packets),
                short_range_expanded=short_range,
                snap_strategy=snap_strategy,
                time_base=time_base,
            )
        )
    return result


def assert_duration_within_frame(
    *,
    expected_seconds: float,
    actual_seconds: float,
    frame_seconds: float,
    label: str,
) -> None:
    delta = abs(actual_seconds - expected_seconds)
    if delta >= frame_seconds:
        raise RuntimeError(
            f"{label} duration mismatch: expected={expected_seconds:.6f}s "
            f"actual={actual_seconds:.6f}s delta={delta:.6f}s "
            f"frame={frame_seconds:.6f}s"
        )


def parse_hevc_nal_types(packet_data: bytes, length_size: int) -> tuple[int, ...]:
    if length_size not in {1, 2, 3, 4}:
        raise ValueError(f"Invalid HEVC NAL length size: {length_size}")
    offset = 0
    nal_types: list[int] = []
    while offset < len(packet_data):
        if offset + length_size > len(packet_data):
            raise ValueError("Invalid length-prefixed HEVC packet")
        nal_size = int.from_bytes(packet_data[offset : offset + length_size], "big")
        offset += length_size
        if nal_size <= 0 or offset + nal_size > len(packet_data):
            raise ValueError("Invalid length-prefixed HEVC packet")
        nal = packet_data[offset : offset + nal_size]
        if len(nal) < 2:
            raise ValueError("Invalid length-prefixed HEVC NAL unit")
        nal_types.append((nal[0] >> 1) & 0x3F)
        offset += nal_size
    return tuple(nal_types)


def build_direct_copy_segment_cmd(
    ffmpeg: str,
    source: str | Path,
    segment: PlannedRange,
    output: str | Path,
    media: SourceMedia,
) -> list[str]:
    video_time_base = media.video_time_base
    start_seconds = _ticks_to_seconds(segment.start_pts, video_time_base)
    snapped_duration = _ticks_to_seconds(
        segment.snapped_end_pts - segment.start_pts,
        video_time_base,
    )
    read_margin = max(
        _ticks_to_seconds(media.max_gop_ticks, video_time_base),
        media.frame_seconds * 6,
        0.25,
    )
    read_seconds = snapped_duration + read_margin
    video_drop_terms = ["lt(pts\\,0)"]
    if segment.end_rel_dts is not None:
        video_drop_terms.append(f"gte(dts\\,{segment.end_rel_dts})")
    video_bsf = f"noise=drop='{'+'.join(video_drop_terms)}'"
    if segment.entry_roll_ticks:
        video_bsf += (
            ",setts=pts=PTS:"
            f"dts='if(eq(N\\,0)\\,DTS+{segment.entry_roll_ticks}\\,DTS)'"
        )

    command = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        "-ss",
        f"{start_seconds:.9f}",
        "-i",
        str(source),
        "-map",
        "0:v:0",
    ]
    if media.audio_time_base is not None:
        command.extend(["-map", "0:a:0"])
    command.extend(
        [
            "-t",
            f"{read_seconds:.9f}",
            "-c",
            "copy",
            "-copytb",
            "1",
            "-copypriorss:v",
            "0",
            "-bsf:v",
            video_bsf,
        ]
    )
    if media.audio_time_base is not None:
        audio_end = _seconds_to_ticks(segment.duration_seconds, media.audio_time_base)
        audio_bsf = (
            "noise=drop="
            f"'lte(pts+duration\\,0)+gte(pts\\,{audio_end})',"
            "setts=pts=PTS:dts=DTS:"
            f"duration='if(gt(PTS+DURATION\\,{audio_end})\\,{audio_end}-PTS\\,DURATION)'"
        )
        command.extend(
            [
                "-copypriorss:a",
                "1",
                "-bsf:a",
                audio_bsf,
            ]
        )
    video_timescale = video_time_base[1] // video_time_base[0]
    command.extend(
        [
            "-avoid_negative_ts",
            "disabled",
            "-use_editlist",
            "1",
            "-video_track_timescale",
            str(video_timescale),
            "-movflags",
            "+faststart",
            str(output),
        ]
    )
    return command


def export_direct_copy_plan(
    source_video: str | Path,
    clip_plan: dict[str, Any] | str | Path,
    output_video: str | Path,
    *,
    work_dir: str | Path | None = None,
    timeout_seconds: int = 1800,
    max_workers: int | None = None,
    snap_strategy: str | None = None,
    max_snap_shift_seconds: float | None = None,
) -> dict[str, Any]:
    source = Path(source_video)
    output = Path(output_video)
    plan = _load_plan(clip_plan)
    container = _plan_container(plan)
    requested_ranges = container.get("ranges", [])
    if not isinstance(requested_ranges, list):
        raise ValueError("Clip plan ranges must be a list")
    _validate_plan_source(plan, source)

    ffmpeg = _required_tool("ffmpeg")
    ffprobe = _required_tool("ffprobe")
    strategy = snap_strategy or os.environ.get("PE_DIRECT_COPY_SNAP", "nearest")
    logger.info(
        "direct copy export started: source=%s ranges=%s strategy=%s",
        source,
        len(requested_ranges),
        strategy,
    )
    media = probe_direct_copy_source(source, ffprobe=ffprobe, timeout_seconds=timeout_seconds)
    planned = plan_direct_copy_ranges(
        requested_ranges,
        media.video_packets,
        time_base=media.video_time_base,
        duration_ticks=media.video_duration_ticks,
        snap_strategy=strategy,
    )
    if not planned:
        raise ValueError("Clip plan contains no valid ranges")
    tolerance_seconds = _resolve_max_snap_shift_seconds(max_snap_shift_seconds)
    _guard_snap_shift(
        planned,
        duration_ticks=media.video_duration_ticks,
        tolerance_seconds=tolerance_seconds,
    )

    output.parent.mkdir(parents=True, exist_ok=True)
    if work_dir is None:
        with tempfile.TemporaryDirectory() as temporary:
            manifest = _export_direct_copy_with_work_dir(
                ffmpeg=ffmpeg,
                ffprobe=ffprobe,
                source=source,
                output=output,
                clip_plan=clip_plan,
                plan=plan,
                planned=planned,
                media=media,
                work=Path(temporary),
                timeout_seconds=timeout_seconds,
                max_workers=max_workers,
            )
    else:
        work = Path(work_dir)
        work.mkdir(parents=True, exist_ok=True)
        manifest = _export_direct_copy_with_work_dir(
            ffmpeg=ffmpeg,
            ffprobe=ffprobe,
            source=source,
            output=output,
            clip_plan=clip_plan,
            plan=plan,
            planned=planned,
            media=media,
            work=work,
            timeout_seconds=timeout_seconds,
            max_workers=max_workers,
        )
    logger.info(
        "direct copy export completed: output=%s ranges=%s duration_ms=%s rasl_dropped=%s",
        output,
        manifest["range_count"],
        manifest["duration_ms"],
        manifest["rasl_dropped"],
    )
    return manifest


def _resolve_max_snap_shift_seconds(configured: float | None) -> float:
    raw: float | str = (
        configured
        if configured is not None
        else os.environ.get("PE_DIRECT_COPY_MAX_SHIFT_SECONDS", "0.5")
    )
    try:
        tolerance = float(raw)
    except (TypeError, ValueError) as error:
        raise ValueError("Direct-copy max shift must be a number of seconds") from error
    if tolerance < 0:
        raise ValueError("Direct-copy max shift must be non-negative")
    return tolerance


def _guard_snap_shift(
    planned_ranges: Sequence[PlannedRange],
    *,
    duration_ticks: int,
    tolerance_seconds: float,
) -> None:
    largest: tuple[float, int, str] | None = None
    for item in planned_ranges:
        requested_start = min(
            duration_ticks,
            _ms_to_ticks(item.requested_range.get("start_ms", 0), item.time_base),
        )
        requested_end = min(
            duration_ticks,
            _ms_to_ticks(item.requested_range.get("end_ms", 0), item.time_base),
        )
        numerator, denominator = item.time_base
        shifts = (
            (
                abs(item.start_pts - requested_start) * numerator / denominator,
                "start",
            ),
            (
                abs(item.snapped_end_pts - requested_end) * numerator / denominator,
                "end",
            ),
        )
        for shift_seconds, boundary in shifts:
            candidate = (shift_seconds, item.source_range_index + 1, boundary)
            if largest is None or candidate[0] > largest[0]:
                largest = candidate

    if largest is None or largest[0] <= tolerance_seconds:
        return
    shift_seconds, range_index, boundary = largest
    raise DirectCopyShiftError(
        "Direct-copy snap shift exceeds tolerance: "
        f"range={range_index} boundary={boundary} "
        f"shift={shift_seconds:.6f}s tolerance={tolerance_seconds:.6f}s"
    )


def probe_direct_copy_source(
    source: str | Path,
    *,
    ffprobe: str = "ffprobe",
    timeout_seconds: int = 120,
) -> SourceMedia:
    source_path = Path(source)
    stream_result = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-show_streams",
            "-show_data",
            "-show_entries",
            (
                "stream=index,codec_type,codec_name,time_base,duration_ts,"
                "start_pts,avg_frame_rate,extradata"
            ),
            "-of",
            "json",
            str(source_path),
        ],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout_seconds,
    )
    stream_payload = json.loads(stream_result.stdout)
    streams = stream_payload.get("streams", [])
    video_stream = next(
        (stream for stream in streams if stream.get("codec_type") == "video"),
        None,
    )
    if video_stream is None:
        raise ValueError("Source contains no video stream")
    if video_stream.get("codec_name") != "hevc":
        raise ValueError("Direct copy currently requires an HEVC source")

    video_index = int(video_stream["index"])
    video_time_base = _parse_fraction(video_stream["time_base"])
    video_start_pts = int(video_stream.get("start_pts") or 0)
    video_duration_ticks = int(video_stream["duration_ts"])
    frame_rate = _parse_fraction(video_stream.get("avg_frame_rate", "0/0"))
    if frame_rate[0] <= 0 or frame_rate[1] <= 0:
        raise ValueError("Source video has no usable frame rate")
    extradata = _parse_ffprobe_hex(video_stream.get("extradata", ""))
    if len(extradata) < 23:
        raise ValueError("Source HEVC stream has no usable hvcC extradata")
    nal_length_size = (extradata[21] & 0x03) + 1

    packet_result = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-show_packets",
            "-show_entries",
            "packet=stream_index,pts,dts,duration,size,pos,flags",
            "-of",
            "json",
            str(source_path),
        ],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout_seconds,
    )
    packet_payload = json.loads(packet_result.stdout)
    packets = [
        VideoPacket(
            # clip plan 使用从媒体起点开始的毫秒；先把容器的绝对时间戳归一化。
            pts=int(packet["pts"]) - video_start_pts,
            dts=int(packet["dts"]) - video_start_pts,
            duration=int(packet.get("duration", 0)),
            flags=str(packet.get("flags", "")),
            pos=int(packet["pos"]),
            size=int(packet["size"]),
        )
        for packet in packet_payload.get("packets", [])
        if int(packet.get("stream_index", -1)) == video_index
    ]
    if not packets:
        raise ValueError("Source video has no packets")
    packets = _annotate_access_point_nal_types(source_path, packets, nal_length_size)
    key_pts = [packet.pts for packet in packets if "K" in packet.flags]
    if len(key_pts) < 2:
        raise ValueError("Source video needs at least two keyframes for direct copy")

    audio_stream = next(
        (stream for stream in streams if stream.get("codec_type") == "audio"),
        None,
    )
    audio_time_base = (
        _parse_fraction(audio_stream["time_base"])
        if audio_stream is not None
        else None
    )
    return SourceMedia(
        video_packets=tuple(packets),
        video_time_base=video_time_base,
        video_duration_ticks=video_duration_ticks,
        frame_rate=frame_rate,
        audio_time_base=audio_time_base,
        nal_length_size=nal_length_size,
        max_gop_ticks=max(right - left for left, right in zip(key_pts, key_pts[1:])),
    )


def write_actual_ranges(
    clip_plan: dict[str, Any] | str | Path,
    planned_ranges: Sequence[PlannedRange],
) -> list[dict[str, Any]]:
    if isinstance(clip_plan, dict):
        plan = clip_plan
        plan_path = None
    else:
        plan_path = Path(clip_plan)
        plan = json.loads(plan_path.read_text(encoding="utf-8"))

    actual_ranges = [_actual_range(item) for item in planned_ranges]
    container = _plan_container(plan)
    container["actual_ranges"] = actual_ranges
    if plan_path is not None:
        _write_json_atomically(plan_path, plan)
    return actual_ranges


def _export_direct_copy_with_work_dir(
    *,
    ffmpeg: str,
    ffprobe: str,
    source: Path,
    output: Path,
    clip_plan: dict[str, Any] | str | Path,
    plan: dict[str, Any],
    planned: Sequence[PlannedRange],
    media: SourceMedia,
    work: Path,
    timeout_seconds: int,
    max_workers: int | None,
) -> dict[str, Any]:
    segment_paths = [
        work / f"segment_{index:03d}.mp4"
        for index in range(1, len(planned) + 1)
    ]
    workers = _resolve_workers(len(planned), max_workers)
    errors: list[tuple[int, Exception]] = []
    logger.info("direct copy segment export: workers=%s segments=%s", workers, len(planned))
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {
            executor.submit(
                _export_and_probe_segment,
                ffmpeg,
                ffprobe,
                source,
                item,
                segment_path,
                media,
                timeout_seconds,
            ): index
            for index, (item, segment_path) in enumerate(zip(planned, segment_paths))
        }
        for future in as_completed(futures):
            index = futures[future]
            try:
                future.result()
            except Exception as error:
                errors.append((index + 1, error))
                for pending in futures:
                    pending.cancel()
                break
    if errors:
        details = "; ".join(f"segment {index}: {error}" for index, error in errors)
        logger.error("direct copy segment export failed: %s", details)
        raise RuntimeError(f"Direct copy segment export failed: {details}") from errors[0][1]

    concat_list = work / "concat.txt"
    concat_lines: list[str] = ["ffconcat version 1.0"]
    for path, item in zip(segment_paths, planned):
        concat_lines.extend(
            [
                f"file '{_concat_escape(path)}'",
                f"duration {item.duration_seconds:.9f}",
            ]
        )
    concat_list.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")
    expected_duration = sum(item.duration_seconds for item in planned)
    temporary_output = _temporary_output_path(output)
    concat_command = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(concat_list),
        "-map",
        "0:v:0",
    ]
    if media.audio_time_base is not None:
        concat_command.extend(["-map", "0:a:0"])
    video_timescale = media.video_time_base[1] // media.video_time_base[0]
    concat_command.extend(
        [
            "-t",
            f"{expected_duration:.9f}",
            "-c",
            "copy",
            "-copytb",
            "1",
            "-avoid_negative_ts",
            "disabled",
            "-use_editlist",
            "1",
            "-video_track_timescale",
            str(video_timescale),
            "-movflags",
            "+faststart",
            str(temporary_output),
        ]
    )
    try:
        _run_checked(concat_command, timeout_seconds)
        output_summary = _probe_media_summary(temporary_output, ffprobe, timeout_seconds)
        if (
            media.audio_time_base is not None
            and output_summary.audio_duration_seconds is None
        ):
            raise RuntimeError("Final export contains no audio stream")
        expected_packets = sum(item.expected_video_packets for item in planned)
        if output_summary.video_packets != expected_packets:
            raise RuntimeError(
                "Final video packet count mismatch: "
                f"expected={expected_packets} actual={output_summary.video_packets}"
            )
        assert_duration_within_frame(
            expected_seconds=expected_duration,
            actual_seconds=output_summary.video_duration_seconds,
            frame_seconds=media.frame_seconds,
            label="final video",
        )
        assert_duration_within_frame(
            expected_seconds=expected_duration,
            actual_seconds=output_summary.format_duration_seconds,
            frame_seconds=media.frame_seconds,
            label="final media",
        )
        os.replace(temporary_output, output)
        actual_ranges = write_actual_ranges(clip_plan, planned)
    except Exception:
        temporary_output.unlink(missing_ok=True)
        raise
    return {
        "source_video": str(source),
        "output_video": str(output),
        "strategy": _plan_container(plan).get("strategy"),
        "range_count": len(planned),
        "duration_ms": round(output_summary.format_duration_seconds * 1000),
        "actual_duration_ms": round(output_summary.video_duration_seconds * 1000, 6),
        "ranges": [dict(item.requested_range) for item in planned],
        "actual_ranges": actual_ranges,
        "segments": [str(path) for path in segment_paths],
        "concat_list": str(concat_list),
        "encoder": "copy",
        "export_mode": "direct_copy",
        "snap_strategy": planned[0].snap_strategy,
        "workers": workers,
        "rasl_dropped": sum(len(item.entry_rasl_indices) for item in planned),
        "expected_video_packets": expected_packets,
        "video_packets": output_summary.video_packets,
        "frame_rate": media.frame_rate[0] / media.frame_rate[1],
    }


def _export_and_probe_segment(
    ffmpeg: str,
    ffprobe: str,
    source: Path,
    planned: PlannedRange,
    output: Path,
    media: SourceMedia,
    timeout_seconds: int,
) -> MediaSummary:
    logger.debug(
        "direct copy segment started: index=%s start_pts=%s end_pts=%s",
        planned.source_range_index + 1,
        planned.start_pts,
        planned.effective_end_pts,
    )
    command = build_direct_copy_segment_cmd(ffmpeg, source, planned, output, media)
    _run_checked(command, timeout_seconds)
    summary = _probe_media_summary(output, ffprobe, timeout_seconds)
    if media.audio_time_base is not None and summary.audio_duration_seconds is None:
        raise RuntimeError(
            f"Segment {planned.source_range_index + 1} contains no audio stream"
        )
    if summary.video_packets != planned.expected_video_packets:
        raise RuntimeError(
            "video packet count mismatch: "
            f"expected={planned.expected_video_packets} actual={summary.video_packets}"
        )
    assert_duration_within_frame(
        expected_seconds=planned.duration_seconds,
        actual_seconds=summary.video_duration_seconds,
        frame_seconds=media.frame_seconds,
        label=f"segment {planned.source_range_index + 1}",
    )
    logger.debug(
        "direct copy segment completed: index=%s packets=%s duration=%.6f",
        planned.source_range_index + 1,
        summary.video_packets,
        summary.video_duration_seconds,
    )
    return summary


def _probe_media_summary(
    media_path: Path,
    ffprobe: str,
    timeout_seconds: int,
) -> MediaSummary:
    result = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-count_packets",
            "-show_entries",
            (
                "format=duration:"
                "stream=codec_type,time_base,duration_ts,duration,nb_read_packets"
            ),
            "-of",
            "json",
            str(media_path),
        ],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout_seconds,
    )
    payload = json.loads(result.stdout)
    streams = payload.get("streams", [])
    video = next(
        (stream for stream in streams if stream.get("codec_type") == "video"),
        None,
    )
    if video is None:
        raise RuntimeError(f"Export contains no video stream: {media_path}")
    audio = next(
        (stream for stream in streams if stream.get("codec_type") == "audio"),
        None,
    )
    return MediaSummary(
        format_duration_seconds=float(payload["format"]["duration"]),
        video_duration_seconds=float(video["duration"]),
        video_packets=int(video.get("nb_read_packets", 0)),
        audio_duration_seconds=float(audio["duration"]) if audio is not None else None,
    )


def _annotate_access_point_nal_types(
    source: Path,
    packets: Sequence[VideoPacket],
    length_size: int,
) -> list[VideoPacket]:
    inspect_indices: set[int] = set()
    for index, packet in enumerate(packets):
        if "K" not in packet.flags:
            continue
        inspect_indices.add(index)
        follower = index + 1
        while follower < len(packets) and packets[follower].pts < packet.pts:
            inspect_indices.add(follower)
            follower += 1

    annotated = list(packets)
    with source.open("rb") as handle:
        for index in sorted(inspect_indices):
            packet = packets[index]
            if packet.pos is None or packet.size is None:
                raise ValueError("ffprobe packet is missing pos/size")
            handle.seek(packet.pos)
            data = handle.read(packet.size)
            if len(data) != packet.size:
                raise ValueError(f"Could not read source video packet {index}")
            annotated[index] = replace(
                packet,
                nal_types=parse_hevc_nal_types(data, length_size),
            )
    return annotated


def _parse_ffprobe_hex(value: str) -> bytes:
    chunks: list[str] = []
    for line in value.splitlines():
        if ":" not in line:
            continue
        hex_part = line.split(":", 1)[1].split("  ", 1)[0]
        chunks.append(hex_part.replace(" ", ""))
    try:
        return bytes.fromhex("".join(chunks))
    except ValueError as error:
        raise ValueError("Invalid ffprobe extradata hex") from error


def _parse_fraction(value: str) -> tuple[int, int]:
    fraction = Fraction(value)
    return fraction.numerator, fraction.denominator


def _run_checked(command: Sequence[str], timeout_seconds: int) -> None:
    try:
        subprocess.run(
            list(command),
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout_seconds,
        )
    except subprocess.CalledProcessError as error:
        stderr = error.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(stderr or f"Command failed with exit code {error.returncode}") from error


def _resolve_workers(range_count: int, max_workers: int | None) -> int:
    if max_workers is not None:
        return max(1, min(range_count, int(max_workers)))
    return max(1, min(range_count, os.cpu_count() or 4, 8))


def _required_tool(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise RuntimeError(f"{name} not found")
    return path


def _load_plan(clip_plan: dict[str, Any] | str | Path) -> dict[str, Any]:
    if isinstance(clip_plan, dict):
        return clip_plan
    return json.loads(Path(clip_plan).read_text(encoding="utf-8"))


def _validate_plan_source(plan: dict[str, Any], source: Path) -> None:
    container = _plan_container(plan)
    expected = container.get("source_video")
    if expected is None:
        return
    expected_path = Path(expected).expanduser()
    if expected_path.exists() and source.exists():
        matches = expected_path.resolve() == source.resolve()
    else:
        matches = str(expected_path) == str(source.expanduser())
    if not matches:
        raise ValueError("clip plan source_video does not match source_video")


def _ticks_to_seconds(value: int, time_base: tuple[int, int]) -> float:
    numerator, denominator = time_base
    return value * numerator / denominator


def _seconds_to_ticks(value: float, time_base: tuple[int, int]) -> int:
    numerator, denominator = time_base
    return round(value * denominator / numerator)


def _concat_escape(path: Path) -> str:
    return str(path.resolve()).replace("'", "'\\''")


def _temporary_output_path(output: Path) -> Path:
    with tempfile.NamedTemporaryFile(
        dir=output.parent,
        prefix=f".{output.stem}.",
        suffix=output.suffix or ".mp4",
        delete=False,
    ) as handle:
        temporary = Path(handle.name)
    # 只借用 tempfile 生成唯一文件名；让 ffmpeg 按进程 umask 创建正式权限。
    temporary.unlink()
    return temporary


def _actual_range(item: PlannedRange) -> dict[str, Any]:
    actual = dict(item.requested_range)
    actual.update(
        {
            "start_ms": _ticks_to_ms(item.start_pts, item.time_base),
            "end_ms": _ticks_to_ms(item.effective_end_pts, item.time_base),
            "requested_start_ms": item.requested_range.get("start_ms"),
            "requested_end_ms": item.requested_range.get("end_ms"),
            "snapped_start_ms": _ticks_to_ms(item.start_pts, item.time_base),
            "snapped_end_ms": _ticks_to_ms(item.snapped_end_pts, item.time_base),
            "duration_ms": _ticks_to_ms(item.duration_ticks, item.time_base),
            "source_range_index": item.source_range_index,
            "snap_strategy": item.snap_strategy,
            "short_range_expanded": item.short_range_expanded,
            "entry_rasl_frames": len(item.entry_rasl_indices),
        }
    )
    return actual


def _nearest_gop(
    requested_start: int,
    requested_end: int,
    key_pts: Sequence[int],
    duration_ticks: int,
) -> tuple[int, int]:
    boundaries = [*key_pts]
    if duration_ticks > boundaries[-1]:
        boundaries.append(duration_ticks)
    candidates = list(zip(boundaries, boundaries[1:]))
    if not candidates:
        raise ValueError("Source video has no complete or partial GOP")
    return min(
        candidates,
        key=lambda item: (
            abs(item[0] - requested_start) + abs(item[1] - requested_end),
            abs((item[0] + item[1]) - (requested_start + requested_end)),
            item[0],
        ),
    )


def _vcl_types(packet: VideoPacket) -> tuple[int, ...]:
    return tuple(nal_type for nal_type in packet.nal_types if nal_type <= 31)


def _ms_to_ticks(value_ms: Any, time_base: tuple[int, int]) -> int:
    numerator, denominator = time_base
    return round(float(value_ms) * denominator / (1000 * numerator))


def _ticks_to_ms(value: int, time_base: tuple[int, int]) -> float:
    numerator, denominator = time_base
    return round(value * numerator * 1000 / denominator, 6)


def _plan_container(plan: dict[str, Any]) -> dict[str, Any]:
    nested = plan.get("clip_plan")
    return nested if isinstance(nested, dict) else plan


def _write_json_atomically(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w",
        encoding="utf-8",
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
        delete=False,
    ) as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
        temporary = Path(handle.name)
    try:
        os.replace(temporary, path)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


__all__ = [
    "DirectCopyShiftError",
    "MediaSummary",
    "PlannedRange",
    "SourceMedia",
    "VideoPacket",
    "assert_duration_within_frame",
    "build_direct_copy_segment_cmd",
    "classify_entry_rasl",
    "export_direct_copy_plan",
    "parse_hevc_nal_types",
    "plan_direct_copy_ranges",
    "probe_direct_copy_source",
    "snap_timestamp",
    "write_actual_ranges",
]
