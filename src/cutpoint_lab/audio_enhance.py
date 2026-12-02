from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path
from statistics import quantiles
from typing import Any

from .features import extract_audio, load_rms_frames
from .plugin_runner import run_plugin


ENHANCE_MODES = ("auto", "deepfilter", "clearervoice", "ffmpeg")
EXPORT_DENOISE_MODES = ("off", *ENHANCE_MODES)
_PLUGIN = "audio_enhance"
_MODEL_ENV_KEYS = (
    "TALKCUT_DEEPFILTER_MODEL_DIR",
    "TALKCUT_CLEARVOICE_MODEL_DIR",
    "TALKCUT_RESEMBLE_MODEL_DIR",
    "TALKCUT_RESEMBLE_PYTHON",
)
# Worker 的 --out 是 WAV，而调度器的 --out 是 JSON。仅在子进程内转换参数，
# 并将主流程的 auto 限制为 DeepFilterNet3 → ClearerVoice → FFmpeg。
_WORKER_ENTRY = """
import runpy
import sys

worker, source, output, mode, mix, polish = sys.argv[1:]
sys.argv = [worker, '--in', source, '--out', output, '--mode', mode, '--mix', mix, '--json']
if polish == 'yes':
    sys.argv.append('--polish-eq')
main = runpy.run_path(worker)['main']
if mode == 'auto':
    main.__globals__['MODELS'] = ('deepfilter', 'clearervoice')
raise SystemExit(main())
"""


def _require_tool(name: str) -> str:
    path = shutil.which(name)
    if path is None:
        raise RuntimeError(f"找不到必需工具 {name}，请先安装并确保其在 PATH 中。")
    return path


def assess_ambient_noise(
    media_path: str | Path, *, timeout_seconds: int = 300,
) -> dict[str, Any]:
    """用 10ms RMS 帧估算底噪和人声高能区的电平差。"""
    source = Path(media_path).expanduser().resolve(strict=True)
    _require_tool("ffmpeg")
    with tempfile.TemporaryDirectory(prefix="talkcut-noise-") as tmp:
        analysis_wav = Path(tmp) / "analysis.wav"
        try:
            extract_audio(source, analysis_wav, timeout_seconds=timeout_seconds)
        except ValueError as exc:
            # 抽音校验将全静音视为 ASR 错误，此处仍可测量已经落盘的静音帧。
            if str(exc) != "Extracted wav appears to be silent":
                raise
        levels = [frame.rms_db for frame in load_rms_frames(analysis_wav, frame_ms=10)]
    if not levels:
        raise ValueError("音轨没有可用于底噪评估的 RMS 帧")
    if len(levels) == 1:
        p10_db = p90_db = levels[0]
    else:
        deciles = quantiles(levels, n=10, method="inclusive")
        p10_db, p90_db = deciles[0], deciles[-1]
    snr_proxy_db = p90_db - p10_db
    noisy = p10_db > -38.0 and snr_proxy_db < 24.0
    reason = (
        "底噪偏高且与人声高能区的电平差较小，建议降噪。" if noisy
        else "底噪较低或与人声高能区的电平差足够，建议保留原声。"
    )
    return {
        "p10_db": p10_db,
        "p90_db": p90_db,
        "snr_proxy_db": snr_proxy_db,
        "noisy": noisy,
        "recommended_mode": "deepfilter" if noisy else "off",
        "reason": reason,
    }


def validate_denoise_mix(value: float) -> float:
    mix = float(value)
    if not 0 <= mix <= 1:
        raise ValueError("降噪混合比例必须在 0 到 1 之间")
    return mix


def _run_command(cmd: list[str], timeout_seconds: int) -> str:
    # 回收超时的 worker 及其 FFmpeg 子进程。
    with subprocess.Popen(
        cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", start_new_session=(os.name == "posix"),
    ) as proc:
        try:
            stdout, stderr = proc.communicate(timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            try:
                if os.name == "posix":
                    os.killpg(proc.pid, signal.SIGKILL)
                else:
                    proc.kill()
            except ProcessLookupError:
                pass
            proc.communicate()
            raise
        if proc.returncode:
            lines = (stderr.strip() or stdout.strip()).splitlines()
            detail = lines[-1][:500] if lines else f"退出码 {proc.returncode}"
            raise RuntimeError(f"音频增强失败：{detail}")
        return stdout


def _worker_manifest(lines: list[str], wav: Path) -> dict[str, Any]:
    manifest = json.loads(lines[-1]) if lines else None
    if not isinstance(manifest, dict) or manifest.get("status") != "ok" or not wav.is_file():
        raise RuntimeError("音频增强插件未生成有效的 WAV 输出")
    return manifest


def _enhance_wav(
    source: Path, wav: Path, *, mode: str, mix: float, polish_eq: bool, timeout_seconds: int,
) -> dict[str, Any]:
    root = Path(__file__).resolve().parents[2]
    configured_home = os.environ.get("TALKCUT_HOME")
    if configured_home and Path(configured_home).expanduser().is_dir():
        root = Path(configured_home).expanduser().resolve()
    worker = root / "plugins" / _PLUGIN / "worker.py"
    fallback: list[dict[str, str]] = []
    if mode != "ffmpeg":
        # 尊重已配置的插件 Python。uv 复用预装环境，导出时不安装依赖。
        plugin_env = {key: os.environ[key] for key in _MODEL_ENV_KEYS if key in os.environ}
        plugin_env.update(UV_NO_SYNC="true", UV_OFFLINE="true")
        local_venv = worker.parent / ".venv"
        venv_python = local_venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        if venv_python.is_file():
            plugin_env["UV_PROJECT_ENVIRONMENT"] = str(local_venv)
        try:
            result = run_plugin(
                _PLUGIN,
                ["-c", _WORKER_ENTRY, str(worker), str(source), str(wav), mode, str(mix),
                 "yes" if polish_eq else "no"],
                repo_root=root, env_extra=plugin_env, timeout_sec=timeout_seconds,
            )
            if result.ok:
                return _worker_manifest(result.stdout_lines, wav)
        except (OSError, ValueError, RuntimeError):
            pass
        fallback.append({"mode": mode, "error": "模型插件环境未启动或未返回有效音轨"})

    cmd = [sys.executable, "-I", str(worker), "--in", str(source), "--out", str(wav),
           "--mode", "ffmpeg", "--mix", str(mix), "--json"]
    if polish_eq:
        cmd.append("--polish-eq")
    manifest = _worker_manifest(_run_command(cmd, timeout_seconds).splitlines(), wav)
    manifest["fallbacks"] = fallback + manifest["fallbacks"]
    return manifest


def enhance_media_audio(
    input_path: str | Path,
    output_path: str | Path,
    *,
    mode: str = "off",
    mix: float = 0.90,
    polish_eq: bool = True,
    timeout_seconds: int = 300,
) -> dict[str, Any]:
    """按需增强首条音轨，以 WAV 输出或将音轨封回原 MP4 视频流。"""
    if mode == "off":
        return {"status": "skipped", "mode": "off", "requested_mode": mode, "skipped_reason": "off"}
    if mode not in (*ENHANCE_MODES, "resemble"):
        raise ValueError(f"未知降噪模式：{mode!r}")
    mix = validate_denoise_mix(mix)
    source = Path(input_path).expanduser().resolve(strict=True)
    assessment = None
    if mode == "auto":
        assessment = assess_ambient_noise(source, timeout_seconds=timeout_seconds)
        if not assessment["noisy"]:
            return {"status": "skipped", "mode": "off", "requested_mode": mode,
                    "skipped_reason": "clean_audio", "assessment": assessment}

    output = Path(output_path).expanduser().resolve()
    if output == source or (output.exists() and output.samefile(source)):
        raise ValueError("降噪输出必须与输入文件不同")
    suffix = output.suffix.lower()
    if suffix not in {".mp4", ".wav"} or (source.suffix.lower() == ".mp4" and suffix != ".mp4"):
        raise ValueError("输出须为 .wav 或 .mp4，MP4 输入须输出 .mp4")
    ffmpeg = _require_tool("ffmpeg")
    _require_tool("ffprobe")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".talkcut-enhance-", dir=output.parent) as tmp:
        wav = Path(tmp) / "enhanced.wav"
        manifest = _enhance_wav(source, wav, mode=mode, mix=mix, polish_eq=polish_eq,
                                timeout_seconds=timeout_seconds)
        staged = wav
        if suffix == ".mp4":
            staged = Path(tmp) / "enhanced.mp4"
            # 两次读取原视频使用相同的容器时钟。Worker 的 WAV 已补齐前导偏移。
            _run_command([
                ffmpeg, "-nostdin", "-v", "error", "-i", str(source), "-i", str(wav),
                "-map", "0:v?", "-map", "1:a:0", "-c:v", "copy", "-c:a", "aac",
                "-ar", "48000", "-b:a", "256k", "-aac_coder", "fast", "-movflags", "+faststart",
                str(staged),
            ], timeout_seconds)
        staged.replace(output)
    if assessment is not None:
        manifest["assessment"] = assessment
    return {**manifest, "requested_mode": mode, "output_path": str(output)}


def enhance_export_audio(media: Path, *, mode: str, mix: float) -> dict[str, Any]:
    """在导出工作区替换已生成的媒体，失败时由导出调用方保留干声并报告原因。"""
    try:
        with tempfile.TemporaryDirectory(prefix=".denoise-", dir=media.parent) as tmp:
            enhanced = Path(tmp) / media.name
            result = enhance_media_audio(media, enhanced, mode=mode, mix=mix, polish_eq=False)
            if result["status"] == "ok":
                enhanced.replace(media)
                result.pop("output_path")
            return result
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        return {"status": "skipped", "mode": "off", "requested_mode": mode,
                "skipped_reason": "enhancement_failed", "error": str(exc)}
