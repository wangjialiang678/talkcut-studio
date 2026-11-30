"""跨平台 ffmpeg H.264 硬件编码器探测与滤镜脚本参数兼容层。"""

from __future__ import annotations

import functools
import re
import subprocess
import sys

_FFMPEG_MAJOR_VERSION_RE = re.compile(r"ffmpeg\s+version\s+n?(\d+)(?:\.\d+)*", re.IGNORECASE)


@functools.lru_cache(maxsize=16)
def filter_complex_script_flag(ffmpeg_bin: str = "ffmpeg") -> str:
    """探测 FFmpeg 支持的复杂滤镜脚本参数。

    FFmpeg 7.0+ 引入 `-/filter_complex <file>` 并在 FFmpeg 9.x 中移除旧参数
    `-filter_complex_script`。按 `ffmpeg_bin` 缓存探测结果：
    - 主版本 >= 7 -> 返回 `"-/filter_complex"`；
    - 主版本 < 7 -> 返回 `"-filter_complex_script"`；
    - 非数字版本（如 git nightly 构建）-> 回退探测 `-h long` / `-h`：
      含 `-/filter_complex` 或含 `-filter_complex` 且不含 `-filter_complex_script` 时
      返回 `"-/filter_complex"`，否则兼容老版本返回 `"-filter_complex_script"`。
    """
    try:
        ver_proc = subprocess.run(
            [ffmpeg_bin, "-version"],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=5.0,
        )
    except (OSError, subprocess.SubprocessError):
        return "-filter_complex_script"

    ver_text = (ver_proc.stdout or "") + "\n" + (ver_proc.stderr or "")
    match = _FFMPEG_MAJOR_VERSION_RE.search(ver_text)
    if match is not None:
        major = int(match.group(1))
        return "-/filter_complex" if major >= 7 else "-filter_complex_script"

    for help_args in (["-hide_banner", "-h", "long"], ["-hide_banner", "-h"]):
        try:
            help_proc = subprocess.run(
                [ffmpeg_bin, *help_args],
                check=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=5.0,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        help_text = (help_proc.stdout or "") + "\n" + (help_proc.stderr or "")
        if "-/filter_complex" in help_text:
            return "-/filter_complex"
        if "-filter_complex_script" in help_text:
            return "-filter_complex_script"
        if "-filter_complex" in help_text:
            return "-/filter_complex"

    return "-filter_complex_script"


def list_ffmpeg_encoders(ffmpeg_bin: str) -> set[str]:
    """返回当前 ffmpeg 构建声明支持的视频编码器名称。"""
    try:
        result = subprocess.run(
            [ffmpeg_bin, "-hide_banner", "-encoders"],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=5.0,
        )
    except (OSError, subprocess.SubprocessError):
        return set()

    if result.returncode != 0:
        return set()

    encoders: set[str] = set()
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) < 2 or fields[1] == "=":
            continue
        flags = fields[0]
        if len(flags) == 6 and flags.startswith("V"):
            encoders.add(fields[1])
    return encoders


def probe_encoder(ffmpeg_bin: str, name: str, timeout: float = 5.0) -> bool:
    """用单帧黑色视频验证编码器能在当前驱动和硬件上实际初始化。"""
    command = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        "color=c=black:s=128x128:d=1",
        "-frames:v",
        "1",
        "-c:v",
        name,
        "-f",
        "null",
        "-",
    ]
    try:
        result = subprocess.run(
            command,
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def pick_video_encoder(ffmpeg_bin: str, *, override: str | None = None) -> str:
    """选择可用硬编；不能确认可用时始终回退到现有 libx264 路径。"""
    if override:
        return override

    candidates = {
        "darwin": ["h264_videotoolbox"],
        "win32": ["h264_nvenc", "h264_qsv", "h264_amf"],
    }.get(sys.platform, [])
    if not candidates:
        return "libx264"

    try:
        advertised = list_ffmpeg_encoders(ffmpeg_bin)
        for name in candidates:
            if name in advertised and probe_encoder(ffmpeg_bin, name):
                return name
    except Exception:
        return "libx264"
    return "libx264"
