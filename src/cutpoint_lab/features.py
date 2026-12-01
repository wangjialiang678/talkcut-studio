from __future__ import annotations

import array
import json
import math
import shutil
import subprocess
import sys
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence


@dataclass(frozen=True)
class AudioFrame:
    start_ms: int
    end_ms: int
    rms_db: float


def probe_audio_start_offset_ms(input_media: str | Path, *, timeout_seconds: int = 30) -> int:
    """探测媒体容器音轨起点相对视频起点的偏移（毫秒，正值表示音轨晚于视频起点）。

    仅依赖 Python 标准库与 ffprobe；无音轨、纯音频零偏移，或 ffprobe 不可用/探测失败时返回 0。
    """
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return 0
    cmd = [
        ffprobe,
        "-v",
        "error",
        "-show_streams",
        "-show_format",
        "-of",
        "json",
        str(input_media),
    ]
    try:
        proc = subprocess.run(
            cmd,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout_seconds,
        )
        payload = json.loads(proc.stdout.decode("utf-8", errors="replace"))
    except (subprocess.SubprocessError, OSError, ValueError):
        return 0
    if not isinstance(payload, dict):
        return 0
    streams = payload.get("streams")
    if not isinstance(streams, list):
        return 0

    audio_stream: dict[str, Any] | None = None
    video_stream: dict[str, Any] | None = None
    for stream in streams:
        if not isinstance(stream, dict):
            continue
        codec_type = stream.get("codec_type")
        if codec_type == "audio" and audio_stream is None:
            audio_stream = stream
        elif codec_type == "video" and video_stream is None:
            disposition = stream.get("disposition")
            if isinstance(disposition, dict) and disposition.get("attached_pic"):
                continue
            video_stream = stream

    if audio_stream is None:
        return 0
    audio_start_s = _parse_optional_float(audio_stream.get("start_time"))
    if audio_start_s is None:
        return 0

    fmt = payload.get("format")
    format_start_s = _parse_optional_float(fmt.get("start_time")) if isinstance(fmt, dict) else None
    if video_stream is not None:
        ref_start_s = _parse_optional_float(video_stream.get("start_time"))
        if ref_start_s is None:
            ref_start_s = format_start_s if format_start_s is not None else 0.0
    else:
        ref_start_s = format_start_s if format_start_s is not None else 0.0
    return round((audio_start_s - ref_start_s) * 1000)


def _parse_optional_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def extract_audio(input_media: str | Path, output_wav: str | Path, timeout_seconds: int = 600) -> None:
    """抽取 16kHz 单声道 PCM WAV，并通过 aresample 对齐视频 t=0 容器时钟。"""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found")
    base_cmd = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(input_media),
        "-vn",
    ]
    tail_cmd = [
        "-ac",
        "1",
        "-ar",
        "16000",
        "-sample_fmt",
        "s16",
        str(output_wav),
    ]
    # 使用 aresample=async=1:first_pts=0 补齐手机 MP4 常见的 audio_start_s 正偏移，
    # 同时不引用 0:v 以天然兼容纯音频输入。
    aligned_cmd = [*base_cmd, "-af", "aresample=async=1:first_pts=0", *tail_cmd]
    try:
        subprocess.run(
            aligned_cmd,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout_seconds,
        )
    except subprocess.CalledProcessError as exc:
        stderr_text = (exc.stderr or b"").decode("utf-8", errors="ignore").lower()
        # 仅在滤镜链不受支持/初始化失败时回退无滤镜抽取；无音轨等硬错误直接上抛。
        if any(marker in stderr_text for marker in ("aresample", "first_pts", "filter")):
            subprocess.run(
                [*base_cmd, *tail_cmd],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout_seconds,
            )
        else:
            raise
    validate_wav_content(output_wav)


def validate_wav_content(wav_path: str | Path, silence_floor_db: float = -90.0) -> None:
    frames = load_rms_frames(wav_path)
    if not frames:
        raise ValueError("Extracted wav contains no audio frames")
    if max(frame.rms_db for frame in frames) <= silence_floor_db:
        raise ValueError("Extracted wav appears to be silent")


def load_rms_frames(wav_path: str | Path, frame_ms: int = 20) -> list[AudioFrame]:
    with wave.open(str(wav_path), "rb") as wav:
        channels = wav.getnchannels()
        sample_width = wav.getsampwidth()
        sample_rate = wav.getframerate()
        if sample_width != 2:
            raise ValueError("Expected 16-bit PCM wav")
        frame_samples = max(1, int(sample_rate * frame_ms / 1000))
        frames: list[AudioFrame] = []
        index = 0
        while True:
            raw = wav.readframes(frame_samples)
            if not raw:
                break
            samples = _decode_pcm16(raw, channels)
            rms_db = _rms_db(samples)
            start_ms = round(index * 1000 / sample_rate)
            end_ms = round((index + len(samples)) * 1000 / sample_rate)
            frames.append(AudioFrame(start_ms=start_ms, end_ms=end_ms, rms_db=rms_db))
            index += len(samples)
        return frames


def _decode_pcm16(raw: bytes, channels: int) -> Sequence[int]:
    """PCM16 解码。单声道走 C 实现的 array 快速路径。"""
    values = array.array("h")
    values.frombytes(raw)
    if sys.byteorder != "little":
        values.byteswap()
    if channels == 1:
        return values
    return [
        round(sum(values[offset : offset + channels]) / channels)
        for offset in range(0, len(values) - channels + 1, channels)
    ]


def _rms_db(samples: Sequence[int]) -> float:
    if not samples:
        return -120.0
    # Python 3.12+ 的 sumprod 在 C 层完成乘加；3.11 仍保持原兼容路径。
    sumprod = getattr(math, "sumprod", None)
    total = sumprod(samples, samples) if sumprod else sum(sample * sample for sample in samples)
    mean_square = total / len(samples)
    if mean_square <= 0:
        return -120.0
    rms = math.sqrt(mean_square) / 32768.0
    return 20.0 * math.log10(max(rms, 1e-9))
