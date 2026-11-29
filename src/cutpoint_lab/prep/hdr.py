"""HDR 转 bt709 SDR：macOS avconvert 优先（保留 Dolby Vision RPU 动态色调映射）+ FFmpeg tonemap 兜底。"""

from __future__ import annotations

import math
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from ..contracts import atomic_write_json
from .probe import HdrKind, MediaProbeReport, probe_media, resolve_media_tool


FFMPEG_ZSCALE_TONEMAP_FILTER = (
    "zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,"
    "tonemap=tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv,format=yuv420p"
)
FFMPEG_COLORSPACE_FALLBACK_FILTER = "colorspace=all=bt709:iall=bt2020:fast=1,format=yuv420p"


@dataclass(frozen=True)
class HdrConvertResult:
    """HDR 转 SDR 执行与回检结果。"""

    source_path: str
    output_path: str
    method: Literal["avconvert", "ffmpeg_tonemap", "skipped_already_sdr"]
    hdr_kind: HdrKind
    checks: dict[str, bool]
    warnings: list[str]
    report_path: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_path": self.source_path,
            "output_path": self.output_path,
            "method": self.method,
            "hdr_kind": self.hdr_kind,
            "checks": dict(self.checks),
            "warnings": list(self.warnings),
            "report_path": self.report_path,
        }


def estimate_hdr_output_bytes(report: MediaProbeReport) -> int:
    """估算 avconvert / SDR 转码产物大小，用于磁盘空间前置门禁。"""

    duration_s = max(1.0, report.duration_ms / 1000.0)
    w = max(1, report.width)
    h = max(1, report.height)
    fps = report.fps if report.fps > 0 else 30.0
    est = duration_s * 10.6e6 / 8.0 * (w * h) / (1920.0 * 1080.0) * (fps / 30.0)
    return max(int(est), 1024 * 1024)


def _ffmpeg_has_filter(ffmpeg_bin: str, filter_name: str) -> bool:
    try:
        res = subprocess.run(
            [ffmpeg_bin, "-hide_banner", "-h", f"filter={filter_name}"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=5.0,
        )
        combined = (res.stdout or "") + (res.stderr or "")
        return res.returncode == 0 and f"Unknown filter '{filter_name}'" not in combined
    except (OSError, subprocess.SubprocessError):
        return False


def build_ffmpeg_tonemap_filter(*, has_zscale: bool = True) -> str:
    """构造 FFmpeg HDR→SDR bt709 色调映射滤镜链。"""

    if has_zscale:
        return FFMPEG_ZSCALE_TONEMAP_FILTER
    return FFMPEG_COLORSPACE_FALLBACK_FILTER


def _verify_converted_output(
    src: MediaProbeReport,
    out: MediaProbeReport,
) -> dict[str, bool]:
    fps = src.fps if src.fps > 0 else (out.fps if out.fps > 0 else 30.0)
    bt709 = (
        out.color_primaries == "bt709"
        and out.color_transfer == "bt709"
        and out.color_space == "bt709"
    )
    if src.nb_frames is not None and out.nb_frames is not None and src.nb_frames > 0:
        frames_match = abs(src.nb_frames - out.nb_frames) <= 1
    else:
        src_frames = round((src.duration_ms / 1000.0) * fps)
        out_frames = round((out.duration_ms / 1000.0) * fps)
        frames_match = abs(src_frames - out_frames) <= 1

    start_tol = (1.0 / max(fps, 1.0)) + 1e-4
    start_match = abs(out.video_start_s - src.video_start_s) <= start_tol
    dur_tol_ms = math.ceil(1000.0 / max(fps, 1.0)) + 20
    duration_match = abs(out.duration_ms - src.duration_ms) <= dur_tol_ms

    return {
        "bt709": bt709,
        "frames_match": frames_match,
        "start_match": start_match,
        "duration_match": duration_match,
    }


def _check_disk_space(target_dir: Path, est_bytes: int, safety_factor: float) -> None:
    target_dir.mkdir(parents=True, exist_ok=True)
    usage = shutil.disk_usage(target_dir)
    free_bytes = int(usage.free) if hasattr(usage, "free") else int(usage[2])
    need_bytes = int(est_bytes * max(1.0, safety_factor))
    if free_bytes < need_bytes:
        need_gb = need_bytes / (1024 ** 3)
        free_gb = free_bytes / (1024 ** 3)
        raise RuntimeError(
            f"磁盘可用空间不足：预计至少需要 {need_gb:.2f} GB，当前仅剩 {free_gb:.2f} GB（目录：{target_dir}）"
        )


def convert_hdr_to_sdr(
    source: str | Path,
    output: str | Path,
    *,
    method: Literal["auto", "avconvert", "ffmpeg"] = "auto",
    force: bool = False,
    replace: bool = False,
    disk_safety_factor: float = 1.5,
    timeout_seconds: int = 3600,
) -> HdrConvertResult:
    """将 HDR (DOVI / HLG / PQ) 视频无损/高质转为 bt709 SDR 并强制执行 4 项帧级回检。

    注意：avconvert 重编码 AAC 会带 2112 样本 (-44ms) 预滚偏移，调用方必须始终保持
    ASR 抽音轨与 48kHz PCM 母带音轨从原始母片 original_path 提取。
    """

    src_path = Path(source)
    out_path = Path(output)
    src_report = probe_media(src_path)

    if not src_report.has_video:
        raise ValueError(f"纯音频文件不支持 HDR 转 SDR：{src_path}")

    if src_report.hdr_kind == "sdr" and not force:
        return HdrConvertResult(
            source_path=str(src_path),
            output_path=str(src_path),
            method="skipped_already_sdr",
            hdr_kind="sdr",
            checks={
                "bt709": True,
                "frames_match": True,
                "start_match": True,
                "duration_match": True,
            },
            warnings=[],
            report_path=None,
        )

    warnings: list[str] = []
    avconvert_bin = shutil.which("avconvert") if sys.platform == "darwin" else None

    if method == "avconvert":
        if sys.platform != "darwin" or not avconvert_bin:
            raise RuntimeError("当前环境不支持 avconvert（仅 macOS 可用），请改用 --hdr ffmpeg 或 --hdr auto")
        chosen: Literal["avconvert", "ffmpeg_tonemap"] = "avconvert"
    elif method == "ffmpeg":
        chosen = "ffmpeg_tonemap"
        if src_report.hdr_kind == "dovi":
            warnings.append(
                "已强制使用 FFmpeg 转换 Dolby Vision，Dolby Vision RPU 动态元数据未应用，画面可能偏亮/偏品红"
            )
    elif method == "auto":
        if src_report.hdr_kind == "dovi" and sys.platform == "darwin" and avconvert_bin:
            chosen = "avconvert"
        else:
            chosen = "ffmpeg_tonemap"
            if src_report.hdr_kind == "dovi":
                warnings.append(
                    "非 macOS 环境缺少 avconvert，Dolby Vision RPU 元数据未应用，画面可能偏亮/偏品红"
                )
    else:
        raise ValueError(f"未知 HDR 转换方式：{method!r}")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    est_bytes = estimate_hdr_output_bytes(src_report)
    _check_disk_space(out_path.parent, est_bytes, disk_safety_factor)

    suffix = out_path.suffix or (".mov" if chosen == "avconvert" else ".mp4")
    part_path = out_path.with_name(f".{out_path.stem}.part{suffix}")
    report_path = out_path.with_suffix(out_path.suffix + ".json") if out_path.suffix else Path(f"{out_path}.json")

    if part_path.exists():
        part_path.unlink()

    try:
        if chosen == "avconvert":
            assert avconvert_bin is not None
            cmd = [
                avconvert_bin,
                "--preset",
                "PresetHighestQuality",
                "--source",
                str(src_path),
                "--output",
                str(part_path),
                "--replace",
            ]
        else:
            ffmpeg = resolve_media_tool("ffmpeg")
            has_zscale = _ffmpeg_has_filter(ffmpeg, "zscale")
            vf = build_ffmpeg_tonemap_filter(has_zscale=has_zscale)
            if not has_zscale:
                warnings.append("当前 FFmpeg 未编译 zscale 滤镜，已回退至 colorspace=all=bt709 转换")
            cmd = [
                ffmpeg,
                "-hide_banner",
                "-nostdin",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(src_path),
                "-vf",
                vf,
                "-color_primaries",
                "bt709",
                "-color_trc",
                "bt709",
                "-colorspace",
                "bt709",
                "-c:v",
                "libx264",
                "-preset",
                "fast",
                "-crf",
                "18",
            ]
            if src_report.has_audio:
                cmd.extend(["-c:a", "copy"])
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
            raise RuntimeError(f"HDR 转 SDR 失败（{chosen}, exit {proc.returncode}）：{tail}")

        out_report = probe_media(part_path)
        checks = _verify_converted_output(src_report, out_report)
        report_payload = {
            "source_path": str(src_path),
            "output_path": str(out_path),
            "method": chosen,
            "hdr_kind": src_report.hdr_kind,
            "checks": checks,
            "warnings": warnings,
            "source_probe": src_report.to_dict(),
            "output_probe": out_report.to_dict(),
            "command": cmd,
        }
        atomic_write_json(report_path, report_payload)

        failed = [k for k, ok in checks.items() if not ok]
        if failed:
            raise RuntimeError(f"HDR 转 SDR 回检未通过：{', '.join(failed)}（详情见 {report_path}）")

        os.replace(part_path, out_path)
        final_path = out_path
        if replace and out_path.resolve() != src_path.resolve():
            os.replace(out_path, src_path)
            final_path = src_path

        return HdrConvertResult(
            source_path=str(src_path),
            output_path=str(final_path),
            method=chosen,
            hdr_kind=src_report.hdr_kind,
            checks=checks,
            warnings=warnings,
            report_path=str(report_path),
        )
    finally:
        if part_path.exists():
            try:
                part_path.unlink()
            except OSError:
                pass


__all__ = [
    "FFMPEG_COLORSPACE_FALLBACK_FILTER",
    "FFMPEG_ZSCALE_TONEMAP_FILTER",
    "HdrConvertResult",
    "build_ffmpeg_tonemap_filter",
    "convert_hdr_to_sdr",
    "estimate_hdr_output_bytes",
]
