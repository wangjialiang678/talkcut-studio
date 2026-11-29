"""快捷媒体运维：视频压缩（CRF / target-mb）、音轨提取与无损换封装（替代外部 ffmpeg-skill）。"""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Literal

from ..hw_encoder import pick_video_encoder
from .probe import probe_media, resolve_media_tool


def compress_video(
    source: str | Path,
    output: str | Path,
    *,
    crf: int = 23,
    target_mb: float | None = None,
    max_height: int | None = None,
    encoder: str = "auto",
    timeout_seconds: int = 3600,
) -> dict[str, Any]:
    """按 CRF 或目标体积 MB 压缩视频，支持限制最大高度并保留 faststart。"""

    src_path = Path(source)
    out_path = Path(output)
    probe = probe_media(src_path)
    if not probe.has_video:
        raise ValueError(f"纯音频文件不支持视频压缩：{src_path}")
    if target_mb is not None and target_mb <= 0:
        raise ValueError("target_mb 必须大于 0")
    if not (0 <= crf <= 51):
        raise ValueError("crf 须在 0..51 范围内")
    if max_height is not None and max_height < 64:
        raise ValueError("max_height 必须 >= 64")

    ffmpeg = resolve_media_tool("ffmpeg")
    if target_mb is not None and encoder == "auto":
        # 目标体积控码率优先 libx264 两遍 VBR，码率更精确
        selected_encoder = "libx264"
    else:
        selected_encoder = pick_video_encoder(ffmpeg, override=None if encoder == "auto" else encoder)

    vf_args: list[str] = []
    if max_height is not None and probe.height > max_height:
        even_h = max_height - (max_height % 2)
        vf_args = ["-vf", f"scale=-2:{even_h}"]

    out_path.parent.mkdir(parents=True, exist_ok=True)
    suffix = out_path.suffix or ".mp4"
    part_path = out_path.with_name(f".{out_path.stem}.part{suffix}")

    target_bitrate_bps: int | None = None
    audio_bps = 128_000 if probe.has_audio else 0

    try:
        if target_mb is not None:
            duration_s = max(0.1, probe.duration_ms / 1000.0)
            target_bitrate_bps = max(
                300_000,
                int((target_mb * 8.0 * 1024.0 * 1024.0 * 0.94) / duration_s) - audio_bps,
            )
            maxrate = int(target_bitrate_bps * 1.25)
            bufsize = int(target_bitrate_bps * 2.0)

            if selected_encoder == "libx264":
                with tempfile.TemporaryDirectory(prefix="talkcut-2pass-") as pass_dir:
                    passlog = str(Path(pass_dir) / "ffmpeg2pass")
                    pass1_cmd = [
                        ffmpeg,
                        "-hide_banner",
                        "-nostdin",
                        "-loglevel",
                        "error",
                        "-y",
                        "-i",
                        str(src_path),
                        *vf_args,
                        "-c:v",
                        "libx264",
                        "-b:v",
                        str(target_bitrate_bps),
                        "-maxrate",
                        str(maxrate),
                        "-bufsize",
                        str(bufsize),
                        "-pass",
                        "1",
                        "-passlogfile",
                        passlog,
                        "-an",
                        "-f",
                        "null",
                        os.devnull,
                    ]
                    p1 = subprocess.run(
                        pass1_cmd,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        timeout=timeout_seconds,
                    )
                    if p1.returncode != 0:
                        tail = "\n".join((p1.stderr or "").strip().splitlines()[-10:])
                        raise RuntimeError(f"两遍压缩 Pass 1 失败（exit {p1.returncode}）：{tail}")

                    pass2_cmd = [
                        ffmpeg,
                        "-hide_banner",
                        "-nostdin",
                        "-loglevel",
                        "error",
                        "-y",
                        "-i",
                        str(src_path),
                        *vf_args,
                        "-pix_fmt",
                        "yuv420p",
                        "-c:v",
                        "libx264",
                        "-b:v",
                        str(target_bitrate_bps),
                        "-maxrate",
                        str(maxrate),
                        "-bufsize",
                        str(bufsize),
                        "-pass",
                        "2",
                        "-passlogfile",
                        passlog,
                    ]
                    if probe.has_audio:
                        pass2_cmd.extend(["-c:a", "aac", "-b:a", "128k"])
                    else:
                        pass2_cmd.append("-an")
                    if suffix.lower() in {".mp4", ".mov", ".m4v"}:
                        pass2_cmd.extend(["-movflags", "+faststart"])
                    pass2_cmd.append(str(part_path))
                    p2 = subprocess.run(
                        pass2_cmd,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        timeout=timeout_seconds,
                    )
                    if p2.returncode != 0 or not part_path.exists():
                        tail = "\n".join((p2.stderr or "").strip().splitlines()[-10:])
                        raise RuntimeError(f"两遍压缩 Pass 2 失败（exit {p2.returncode}）：{tail}")
            else:
                cmd = [
                    ffmpeg,
                    "-hide_banner",
                    "-nostdin",
                    "-loglevel",
                    "error",
                    "-y",
                    "-i",
                    str(src_path),
                    *vf_args,
                    "-pix_fmt",
                    "yuv420p",
                    "-c:v",
                    selected_encoder,
                    "-b:v",
                    str(target_bitrate_bps),
                    "-maxrate",
                    str(maxrate),
                    "-bufsize",
                    str(bufsize),
                ]
                if probe.has_audio:
                    cmd.extend(["-c:a", "aac", "-b:a", "128k"])
                else:
                    cmd.append("-an")
                if suffix.lower() in {".mp4", ".mov", ".m4v"}:
                    cmd.extend(["-movflags", "+faststart"])
                cmd.append(str(part_path))
                proc = subprocess.run(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=timeout_seconds,
                )
                if proc.returncode != 0 or not part_path.exists():
                    tail = "\n".join((proc.stderr or "").strip().splitlines()[-10:])
                    raise RuntimeError(f"视频压缩失败（exit {proc.returncode}）：{tail}")
        else:
            cmd = [
                ffmpeg,
                "-hide_banner",
                "-nostdin",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(src_path),
                *vf_args,
                "-pix_fmt",
                "yuv420p",
                "-c:v",
                selected_encoder,
            ]
            if selected_encoder == "libx264":
                cmd.extend(["-preset", "medium", "-crf", str(crf)])
            elif selected_encoder == "h264_videotoolbox":
                q_val = max(25, min(85, round(100 - crf * 1.8)))
                cmd.extend(["-q:v", str(q_val)])
            if probe.has_audio:
                cmd.extend(["-c:a", "aac", "-b:a", "128k"])
            else:
                cmd.append("-an")
            if suffix.lower() in {".mp4", ".mov", ".m4v"}:
                cmd.extend(["-movflags", "+faststart"])
            cmd.append(str(part_path))
            proc = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=timeout_seconds,
            )
            if proc.returncode != 0 or not part_path.exists():
                tail = "\n".join((proc.stderr or "").strip().splitlines()[-10:])
                raise RuntimeError(f"视频压缩失败（exit {proc.returncode}）：{tail}")

        os.replace(part_path, out_path)
    finally:
        if part_path.exists():
            try:
                part_path.unlink()
            except OSError:
                pass

    out_size = out_path.stat().st_size
    return {
        "source_path": str(src_path),
        "output_path": str(out_path),
        "encoder": selected_encoder,
        "crf": crf if target_mb is None else None,
        "target_mb": target_mb,
        "target_bitrate_bps": target_bitrate_bps,
        "source_bytes": probe.size_bytes,
        "output_bytes": out_size,
        "compression_ratio": round(out_size / max(1, probe.size_bytes), 4),
    }


def extract_audio_file(
    source: str | Path,
    output: str | Path,
    *,
    audio_format: Literal["m4a", "wav", "mp3", "flac"] = "m4a",
    sample_rate: int | None = None,
    mono: bool = False,
    timeout_seconds: int = 600,
) -> dict[str, Any]:
    """提取音频文件；当目标为 m4a 且源音频已是 AAC 且无采样率/声道变换时自动无损 copy。"""

    src_path = Path(source)
    out_path = Path(output)
    probe = probe_media(src_path)
    if not probe.has_audio:
        raise ValueError(f"输入媒体不含音轨，无法提取音频：{src_path}")
    if audio_format not in {"m4a", "wav", "mp3", "flac"}:
        raise ValueError(f"不支持的音频格式：{audio_format!r}")

    ffmpeg = resolve_media_tool("ffmpeg")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    suffix = out_path.suffix or f".{audio_format}"
    part_path = out_path.with_name(f".{out_path.stem}.part{suffix}")

    can_copy = (
        audio_format == "m4a"
        and (probe.audio_codec or "").lower() == "aac"
        and sample_rate is None
        and not mono
    )

    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-y", "-i", str(src_path), "-vn"]
    if can_copy:
        cmd.extend(["-c:a", "copy"])
    else:
        if sample_rate is not None:
            cmd.extend(["-ar", str(int(sample_rate))])
        if mono:
            cmd.extend(["-ac", "1"])
        if audio_format == "m4a":
            cmd.extend(["-c:a", "aac", "-b:a", "192k"])
        elif audio_format == "wav":
            cmd.extend(["-c:a", "pcm_s16le"])
        elif audio_format == "mp3":
            cmd.extend(["-c:a", "libmp3lame", "-q:a", "2"])
        elif audio_format == "flac":
            cmd.extend(["-c:a", "flac"])
    cmd.append(str(part_path))

    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout_seconds,
        )
        if proc.returncode != 0 or not part_path.exists():
            tail = "\n".join((proc.stderr or "").strip().splitlines()[-10:])
            raise RuntimeError(f"提取音频失败（exit {proc.returncode}）：{tail}")
        os.replace(part_path, out_path)
    finally:
        if part_path.exists():
            try:
                part_path.unlink()
            except OSError:
                pass

    return {
        "source_path": str(src_path),
        "output_path": str(out_path),
        "audio_format": audio_format,
        "stream_copy": can_copy,
        "sample_rate": sample_rate or probe.audio_sample_rate,
        "mono": mono,
        "output_bytes": out_path.stat().st_size,
    }


def remux_media(
    source: str | Path,
    output: str | Path,
    *,
    faststart: bool = True,
    timeout_seconds: int = 600,
) -> dict[str, Any]:
    """零重编码无损换封装（-map 0 -c copy）。"""

    src_path = Path(source)
    out_path = Path(output)
    if not src_path.exists():
        raise FileNotFoundError(f"媒体文件不存在：{src_path}")

    ffmpeg = resolve_media_tool("ffmpeg")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    suffix = out_path.suffix or ".mp4"
    part_path = out_path.with_name(f".{out_path.stem}.part{suffix}")

    cmd = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(src_path),
        "-map",
        "0",
        "-c",
        "copy",
    ]
    if faststart and suffix.lower() in {".mp4", ".mov", ".m4v", ".m4a"}:
        cmd.extend(["-movflags", "+faststart"])
    cmd.append(str(part_path))

    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout_seconds,
        )
        if proc.returncode != 0 or not part_path.exists():
            tail = "\n".join((proc.stderr or "").strip().splitlines()[-10:])
            raise RuntimeError(f"无损换封装失败（exit {proc.returncode}）：{tail}")
        os.replace(part_path, out_path)
    finally:
        if part_path.exists():
            try:
                part_path.unlink()
            except OSError:
                pass

    return {
        "source_path": str(src_path),
        "output_path": str(out_path),
        "faststart": faststart,
        "output_bytes": out_path.stat().st_size,
    }


__all__ = [
    "compress_video",
    "extract_audio_file",
    "remux_media",
]
