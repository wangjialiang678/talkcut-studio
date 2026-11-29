from __future__ import annotations

from bisect import bisect_left
from contextlib import redirect_stdout
from dataclasses import dataclass
from fractions import Fraction
import io
import json
import logging
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
from typing import Any, Iterable, Literal, Sequence


SmartRangeMode = Literal["copy", "hybrid", "transcode"]


@dataclass(frozen=True)
class SmartRangePlan:
    mode: SmartRangeMode
    start_ms: int
    end_ms: int
    head_end_ms: int | None
    body_start_ms: int | None


@dataclass(frozen=True)
class BackendMetrics:
    reencoded_duration_ms: int
    copied_duration_ms: int
    expected_frame_count: int | None = None
    duration_tolerance_ms: int = 50
    expected_audio_track_count: int | None = None


@dataclass(frozen=True)
class SmartCutResult:
    duration_ms: int
    range_count: int
    codec: str
    codec_tag: str
    frame_count: int
    reencoded_duration_ms: int
    copied_duration_ms: int


class SmartCutError(RuntimeError):
    """Smart-cut 不可用或输出未通过最小完整性检查。"""


_BACKEND_SETUP_LOCK = threading.Lock()
logger = logging.getLogger(__name__)


def plan_smart_range(
    start_ms: int,
    end_ms: int,
    keyframes_ms: Sequence[int],
) -> SmartRangePlan:
    """规划单个 range 的头段边界；关键帧等于 end 时不创建空 body。"""
    if end_ms <= start_ms:
        raise ValueError("end_ms must be greater than start_ms")

    keys = {int(value) for value in keyframes_ms}
    if start_ms in keys:
        return SmartRangePlan(
            mode="copy",
            start_ms=start_ms,
            end_ms=end_ms,
            head_end_ms=None,
            body_start_ms=start_ms,
        )

    boundary = next(
        (value for value in sorted(keys) if start_ms < value < end_ms),
        None,
    )
    if boundary is None:
        return SmartRangePlan(
            mode="transcode",
            start_ms=start_ms,
            end_ms=end_ms,
            head_end_ms=None,
            body_start_ms=None,
        )
    return SmartRangePlan(
        mode="hybrid",
        start_ms=start_ms,
        end_ms=end_ms,
        head_end_ms=boundary,
        body_start_ms=boundary,
    )


def entry_rasl_indexes(nal_types: Sequence[int | None]) -> tuple[int, ...]:
    """返回入口 CRA 后连续 RASL 的位置，不触碰后续 GOP 的 RASL。"""
    first_vcl_index = next(
        (
            index
            for index, nal_type in enumerate(nal_types)
            if nal_type is not None and 0 <= nal_type <= 31
        ),
        None,
    )
    if first_vcl_index is None or nal_types[first_vcl_index] != 21:
        return ()

    indexes: list[int] = []
    for index in range(first_vcl_index + 1, len(nal_types)):
        if nal_types[index] not in (8, 9):
            break
        indexes.append(index)
    return tuple(indexes)


def summarize_cut_segments(segments: Iterable[Any]) -> BackendMetrics:
    reencoded = Fraction(0)
    copied = Fraction(0)
    for segment in segments:
        duration = Fraction(segment.end_time) - Fraction(segment.start_time)
        if duration <= 0:
            continue
        if segment.require_recode:
            reencoded += duration
        else:
            copied += duration
    return BackendMetrics(
        reencoded_duration_ms=round(float(reencoded) * 1000),
        copied_duration_ms=round(float(copied) * 1000),
    )


def make_fast_video_cutter(base_cutter: type[Any]) -> type[Any]:
    """为 smartcut 1.7 的短边界 GOP 编码启用低启动成本 preset。"""

    class FastVideoCutter(base_cutter):
        _cutpoint_lab_fast = True

        def init_encoder(self) -> None:
            super().init_encoder()
            self.encoding_options["preset"] = "ultrafast"

    FastVideoCutter.__name__ = "FastVideoCutter"
    return FastVideoCutter


def export_smart_cut(
    source_video: str | Path,
    ranges: Sequence[dict[str, int]],
    output_video: str | Path,
    *,
    timeout_seconds: int | None = None,
) -> SmartCutResult:
    source = Path(source_video)
    output = Path(output_video)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        prefix=f".{output.stem}.smartcut-",
        suffix=output.suffix or ".mp4",
        dir=output.parent,
        delete=False,
    ) as temporary_file:
        temporary = Path(temporary_file.name)

    try:
        metrics = _execute_backend_with_timeout(
            source,
            ranges,
            temporary,
            timeout_seconds=timeout_seconds,
        )
        if not temporary.is_file() or temporary.stat().st_size <= 0:
            raise SmartCutError("smart-cut did not create a non-empty output")
        probe = _probe_output(temporary)
        if probe["codec"] != "hevc":
            raise SmartCutError(
                f"smart-cut output codec must be hevc, got {probe['codec']!r}"
            )
        expected_duration_ms = sum(
            int(item["end_ms"]) - int(item["start_ms"]) for item in ranges
        )
        if (
            abs(int(probe["duration_ms"]) - expected_duration_ms)
            > metrics.duration_tolerance_ms
        ):
            raise SmartCutError(
                "smart-cut output duration mismatch: "
                f"expected {expected_duration_ms}ms, got {probe['duration_ms']}ms"
            )
        if (
            metrics.expected_frame_count is not None
            and int(probe["frame_count"]) != metrics.expected_frame_count
        ):
            raise SmartCutError(
                "smart-cut output frame count mismatch: "
                f"expected {metrics.expected_frame_count}, "
                f"got {probe['frame_count']}"
            )
        if (
            metrics.expected_audio_track_count is not None
            and int(probe.get("audio_track_count", 0))
            != metrics.expected_audio_track_count
        ):
            raise SmartCutError(
                "smart-cut output audio track count mismatch: "
                f"expected {metrics.expected_audio_track_count}, "
                f"got {probe.get('audio_track_count', 0)}"
            )
        temporary.replace(output)
    except SmartCutError:
        raise
    except Exception as error:
        raise SmartCutError(f"smart-cut failed: {error}") from error
    finally:
        temporary.unlink(missing_ok=True)

    return SmartCutResult(
        duration_ms=int(probe["duration_ms"]),
        range_count=len(ranges),
        codec=str(probe["codec"]),
        codec_tag=str(probe["codec_tag"]),
        frame_count=int(probe["frame_count"]),
        reencoded_duration_ms=metrics.reencoded_duration_ms,
        copied_duration_ms=metrics.copied_duration_ms,
    )


def _validate_backend_ranges(ranges: Sequence[dict[str, int]]) -> None:
    if not ranges:
        raise SmartCutError("smart-cut requires at least one range")
    previous_start: int | None = None
    for item in ranges:
        start_ms = int(item["start_ms"])
        end_ms = int(item["end_ms"])
        if end_ms <= start_ms:
            raise SmartCutError("smart-cut ranges must have positive duration")
        if previous_start is not None and start_ms <= previous_start:
            raise SmartCutError(
                "smart-cut ranges must have strictly increasing start times"
            )
        previous_start = start_ms


def _execute_backend_with_timeout(
    source: Path,
    ranges: Sequence[dict[str, int]],
    output: Path,
    *,
    timeout_seconds: int | None,
) -> BackendMetrics:
    if timeout_seconds is None:
        return _execute_backend(source, ranges, output)
    if timeout_seconds <= 0:
        raise SmartCutError("smart-cut timeout must be positive")

    worker_code = (
        "from cutpoint_lab.export.smart_cut import _worker_main; "
        "_worker_main()"
    )
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                worker_code,
                str(source),
                str(output),
                json.dumps(list(ranges), ensure_ascii=False),
            ],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout_seconds,
            env=_worker_environment(),
        )
    except subprocess.TimeoutExpired as error:
        raise SmartCutError(
            f"smart-cut timed out after {timeout_seconds}s"
        ) from error
    if result.returncode != 0:
        detail = result.stderr.strip() or f"worker exited {result.returncode}"
        raise SmartCutError(f"smart-cut worker failed: {detail[-1000:]}")
    try:
        payload = json.loads(result.stdout)
        return BackendMetrics(
            reencoded_duration_ms=int(payload["reencoded_duration_ms"]),
            copied_duration_ms=int(payload["copied_duration_ms"]),
            expected_frame_count=int(payload["expected_frame_count"]),
            duration_tolerance_ms=int(payload["duration_tolerance_ms"]),
            expected_audio_track_count=int(payload["expected_audio_track_count"]),
        )
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
        raise SmartCutError(
            f"invalid smart-cut worker output: {result.stdout[-1000:]!r}"
        ) from error


def _worker_environment() -> dict[str, str]:
    environment = os.environ.copy()
    python_paths = [value for value in sys.path if value]
    inherited = environment.get("PYTHONPATH")
    if inherited:
        python_paths.append(inherited)
    environment["PYTHONPATH"] = os.pathsep.join(dict.fromkeys(python_paths))
    return environment


def _worker_main() -> None:
    try:
        source = Path(sys.argv[1])
        output = Path(sys.argv[2])
        ranges = json.loads(sys.argv[3])
        metrics = _execute_backend(source, ranges, output)
    except Exception as error:
        sys.stderr.write(f"{type(error).__name__}: {error}\n")
        raise SystemExit(1) from error
    sys.stdout.write(
        json.dumps(
            {
                "reencoded_duration_ms": metrics.reencoded_duration_ms,
                "copied_duration_ms": metrics.copied_duration_ms,
                "expected_frame_count": metrics.expected_frame_count,
                "duration_tolerance_ms": metrics.duration_tolerance_ms,
                "expected_audio_track_count": metrics.expected_audio_track_count,
            }
        )
    )


def _expected_frame_count(
    frame_times_pts: Sequence[int],
    time_base: Fraction,
    media_start_time: Fraction,
    ranges: Sequence[dict[str, int]],
) -> int:
    return sum(
        bisect_left(
            frame_times_pts,
            (
                Fraction(int(item["end_ms"]), 1000)
                + media_start_time
            )
            / time_base,
        )
        - bisect_left(
            frame_times_pts,
            (
                Fraction(int(item["start_ms"]), 1000)
                + media_start_time
            )
            / time_base,
        )
        for item in ranges
    )


def _execute_backend(
    source: Path,
    ranges: Sequence[dict[str, int]],
    output: Path,
) -> BackendMetrics:
    _validate_backend_ranges(ranges)
    codec = _probe_input_codec(source)
    if codec != "hevc":
        raise SmartCutError(
            f"smart-cut currently supports HEVC sources only, got {codec!r}"
        )

    try:
        import smartcut.cut_video as backend
        from smartcut.media_container import MediaContainer
    except (ImportError, ModuleNotFoundError) as error:
        raise SmartCutError(f"smartcut dependency unavailable: {error}") from error

    media = MediaContainer(str(source))
    try:
        stream = media.video_stream
        if stream is None or stream.time_base is None:
            raise SmartCutError("smart-cut source has no usable video stream")

        positive_segments = [
            (
                Fraction(int(item["start_ms"]), 1000),
                Fraction(int(item["end_ms"]), 1000),
            )
            for item in ranges
        ]
        adjusted_segments = backend.make_adjusted_segment_times(
            positive_segments,
            media,
        )
        cut_segments = backend.make_cut_segments(
            media,
            adjusted_segments,
            False,
        )
        metrics = summarize_cut_segments(cut_segments)
        expected_frame_count = _expected_frame_count(
            media.video_frame_times_pts,
            stream.time_base,
            media.start_time,
            ranges,
        )
        guessed_rate = stream.guessed_rate
        video_tolerance_ms = (
            math.ceil(1000 / float(guessed_rate))
            if guessed_rate is not None and guessed_rate > 0
            else 50
        )
        audio_packet_durations_ms = [
            float(packet.duration * track.av_stream.time_base) * 1000
            for track in media.audio_tracks
            for packet in track.packets
            if packet.duration is not None
        ]
        audio_tolerance_ms = (
            math.ceil(max(audio_packet_durations_ms))
            if audio_packet_durations_ms
            else 0
        )
        duration_tolerance_ms = max(
            video_tolerance_ms,
            audio_tolerance_ms,
        )
        metrics = BackendMetrics(
            reencoded_duration_ms=metrics.reencoded_duration_ms,
            copied_duration_ms=metrics.copied_duration_ms,
            expected_frame_count=expected_frame_count,
            duration_tolerance_ms=duration_tolerance_ms,
            expected_audio_track_count=len(media.audio_tracks),
        )

        with _BACKEND_SETUP_LOCK:
            if not getattr(
                backend.VideoCutter,
                "_cutpoint_lab_fast",
                False,
            ):
                backend.VideoCutter = make_fast_video_cutter(backend.VideoCutter)

        audio_info = backend.AudioExportInfo(
            output_tracks=[
                backend.AudioExportSettings(codec="passthru")
                for _ in media.audio_tracks
            ]
        )
        settings = backend.VideoSettings(
            backend.VideoExportMode.SMARTCUT,
            backend.VideoExportQuality.NORMAL,
            "copy",
        )
        output.parent.mkdir(parents=True, exist_ok=True)
        captured_stdout = io.StringIO()
        with redirect_stdout(captured_stdout):
            error = backend.smart_cut(
                media,
                positive_segments,
                str(output),
                audio_export_info=audio_info,
                video_settings=settings,
                log_level="error",
            )
        backend_stdout = captured_stdout.getvalue().strip()
        if backend_stdout:
            logger.warning(
                "smartcut backend stdout suppressed: %s",
                backend_stdout[-1000:],
            )
        if error is not None:
            raise SmartCutError(f"smartcut backend returned an error: {error}")
        return metrics
    finally:
        media.close()


def _probe_input_codec(source: Path) -> str:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise SmartCutError("ffprobe not found")
    result = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=codec_name",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(source),
        ],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=60,
    )
    codec = result.stdout.strip()
    if not codec:
        raise SmartCutError("smart-cut source has no video stream")
    return codec


def _probe_output(output: Path) -> dict[str, int | str]:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise SmartCutError("ffprobe not found")
    result = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type,codec_name,codec_tag_string,nb_frames,duration",
            "-show_entries",
            "format=duration",
            "-of",
            "json",
            str(output),
        ],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=60,
    )
    payload = json.loads(result.stdout)
    streams = payload.get("streams") or []
    stream = next(
        (item for item in streams if item.get("codec_type") == "video"),
        None,
    )
    if stream is None:
        raise SmartCutError("smart-cut output has no video stream")
    duration = (payload.get("format") or {}).get("duration") or stream.get("duration")
    try:
        return {
            "duration_ms": round(float(duration) * 1000),
            "codec": str(stream["codec_name"]),
            "codec_tag": str(stream.get("codec_tag_string") or ""),
            "frame_count": int(stream["nb_frames"]),
            "audio_track_count": sum(
                item.get("codec_type") == "audio" for item in streams
            ),
        }
    except (KeyError, TypeError, ValueError) as error:
        raise SmartCutError(f"invalid ffprobe output: {error}") from error
