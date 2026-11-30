"""广电声学母带管线：48kHz PCM 样本级拼轨 + 6ms 微淡 + 滤镜脚本 + 两遍 ebur128 静态线性增益。"""

from __future__ import annotations

import math
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from ..contracts import atomic_write_json, file_sha256, read_json
from ..hw_encoder import filter_complex_script_flag
from ..prep.probe import probe_media, resolve_media_tool

_EBUR128_I_RE = re.compile(r"^\s*I:\s*(-?[0-9]+(?:\.[0-9]+)?|-inf|inf|nan)\s*LUFS", re.MULTILINE | re.IGNORECASE)
_EBUR128_LRA_RE = re.compile(r"^\s*LRA:\s*(-?[0-9]+(?:\.[0-9]+)?|-inf|inf|nan)\s*LU", re.MULTILINE | re.IGNORECASE)
_EBUR128_PEAK_RE = re.compile(r"^\s*Peak:\s*(-?[0-9]+(?:\.[0-9]+)?|-inf|inf|nan)\s*dBFS", re.MULTILINE | re.IGNORECASE)


@dataclass(frozen=True)
class AudioMasterConfig:
    """广电声学母带导出参数。"""

    mode: Literal["broadcast", "off"] = "broadcast"
    sample_rate: int = 48000
    channels: int = 2
    fade_ms: float = 6.0
    highpass_hz: float = 70.0
    target_lufs: float = -16.0
    true_peak_dbtp: float = -3.0
    lufs_tolerance: float = 1.0
    aac_tp_ceiling_dbtp: float = -1.0
    max_gain_db: float = 18.0
    max_master_attempts: int = 3
    aac_bitrate: str = "256k"


@dataclass(frozen=True)
class LoudnessMeasurement:
    """FFmpeg ebur128=peak=true 实测响度结果。"""

    integrated_lufs: float
    true_peak_dbtp: float
    lra_lu: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "integrated_lufs": round(self.integrated_lufs, 2) if math.isfinite(self.integrated_lufs) else None,
            "true_peak_dbtp": round(self.true_peak_dbtp, 2) if math.isfinite(self.true_peak_dbtp) else None,
            "lra_lu": round(self.lra_lu, 2) if self.lra_lu is not None and math.isfinite(self.lra_lu) else None,
        }


@dataclass(frozen=True)
class AudioMasterResult:
    """静态线性母带导出产物与实测指标。"""

    master_m4a_path: str
    master_wav_path: str
    duration_ms: int
    pre_lufs_i: float
    pre_true_peak_dbtp: float
    measured_lufs_i: float
    measured_true_peak_dbtp: float
    applied_gain_db: float
    limiter_engaged: bool
    attempts: int
    fade_ms: float
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "master_m4a_path": self.master_m4a_path,
            "master_wav_path": self.master_wav_path,
            "duration_ms": self.duration_ms,
            "pre_lufs_i": round(self.pre_lufs_i, 2),
            "pre_true_peak_dbtp": round(self.pre_true_peak_dbtp, 2),
            "measured_lufs_i": round(self.measured_lufs_i, 2),
            "measured_true_peak_dbtp": round(self.measured_true_peak_dbtp, 2),
            "applied_gain_db": round(self.applied_gain_db, 3),
            "limiter_engaged": self.limiter_engaged,
            "attempts": self.attempts,
            "fade_ms": self.fade_ms,
            "warnings": list(self.warnings),
        }


def ensure_source_pcm48k(
    audio_source: str | Path,
    cache_wav_path: str | Path,
    *,
    sample_rate: int = 48000,
    channels: int = 2,
    timeout_seconds: int = 600,
) -> Path:
    """将原始母片音轨一次性解为 48kHz stereo pcm_s24le 并带 SHA-256 sidecar 缓存，避免 AAC 边界吃字。"""

    src_path = Path(audio_source)
    wav_path = Path(cache_wav_path)
    if not src_path.is_file():
        raise FileNotFoundError(f"母带源音频文件不存在：{src_path}")

    sidecar_path = wav_path.with_suffix(".json")
    source_sha = file_sha256(src_path)

    if wav_path.is_file() and sidecar_path.is_file():
        try:
            meta = read_json(sidecar_path)
            if (
                isinstance(meta, dict)
                and meta.get("source_sha256") == source_sha
                and meta.get("sample_rate") == sample_rate
                and meta.get("channels") == channels
                and meta.get("wav_sha256") == file_sha256(wav_path)
            ):
                return wav_path
        except Exception:  # noqa: BLE001
            pass

    ffmpeg = resolve_media_tool("ffmpeg")
    wav_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_wav = wav_path.with_name(f".{wav_path.stem}.part.wav")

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
        "0:a:0",
        "-vn",
        "-ar",
        str(sample_rate),
        "-ac",
        str(channels),
        "-c:a",
        "pcm_s24le",
        str(tmp_wav),
    ]
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout_seconds,
        )
        if proc.returncode != 0 or not tmp_wav.exists():
            tail = "\n".join((proc.stderr or "").strip().splitlines()[-10:])
            raise RuntimeError(f"解码 48kHz PCM 母带源音轨失败（exit {proc.returncode}）：{tail}")
        os.replace(tmp_wav, wav_path)
    finally:
        if tmp_wav.exists():
            try:
                tmp_wav.unlink()
            except OSError:
                pass

    atomic_write_json(
        sidecar_path,
        {
            "source_path": str(src_path),
            "source_sha256": source_sha,
            "wav_sha256": file_sha256(wav_path),
            "sample_rate": sample_rate,
            "channels": channels,
            "codec": "pcm_s24le",
        },
    )
    return wav_path


def build_pcm_assemble_filtergraph(
    ranges: list[dict[str, Any]],
    *,
    sample_rate: int = 48000,
    fade_ms: float = 6.0,
    speed: float = 1.0,
) -> str:
    """生成 48kHz 样本级 atrim + 6ms 微淡 + concat（+ 可选 atempo）滤镜图文本。"""

    if not ranges:
        raise ValueError("ranges 不能为空")
    if sample_rate <= 0:
        raise ValueError("sample_rate 必须大于 0")
    if fade_ms < 0:
        raise ValueError("fade_ms 不能为负数")
    if not (1.0 <= speed <= 1.5):
        raise ValueError("微加速倍率须在 1.0–1.5 之间")

    lines: list[str] = []
    valid_labels: list[str] = []
    samples_per_ms = sample_rate / 1000.0

    for idx, rng in enumerate(ranges):
        start_ms = max(0.0, float(rng["start_ms"]))
        end_ms = float(rng["end_ms"])
        start_sample = max(0, int(round(start_ms * samples_per_ms)))
        end_sample = int(round(end_ms * samples_per_ms))
        if end_sample <= start_sample:
            continue
        dur_s = (end_sample - start_sample) / float(sample_rate)
        label = f"a{len(valid_labels)}"
        chain = [f"[0:a]atrim=start_sample={start_sample}:end_sample={end_sample}", "asetpts=N/SR/TB"]
        if fade_ms > 0:
            # 防极短片段 fade 重叠越界，严格限幅至 dur_s / 3.0
            fade_s = min(fade_ms / 1000.0, dur_s / 3.0)
            if fade_s > 1e-5:
                fade_out_st = max(0.0, dur_s - fade_s)
                chain.append(f"afade=t=in:d={fade_s:.6f}")
                chain.append(f"afade=t=out:st={fade_out_st:.6f}:d={fade_s:.6f}")
        lines.append(",".join(chain) + f"[{label}]")
        valid_labels.append(label)

    if not valid_labels:
        raise ValueError("ranges 中没有有效正时长片段")

    if len(valid_labels) == 1:
        lines.append(f"[{valid_labels[0]}]acopy[raw]")
    else:
        inputs_expr = "".join(f"[{lbl}]" for lbl in valid_labels)
        lines.append(f"{inputs_expr}concat=n={len(valid_labels)}:v=0:a=1[raw]")

    if abs(speed - 1.0) > 1e-6:
        lines.append(f"[raw]atempo={speed:.6f},asetpts=N/SR/TB[out]")
    else:
        lines.append("[raw]acopy[out]")

    return ";\n".join(lines) + "\n"


def assemble_pcm_segments(
    source_pcm_wav: str | Path,
    ranges: list[dict[str, Any]],
    output_wav: str | Path,
    *,
    sample_rate: int = 48000,
    fade_ms: float = 6.0,
    speed: float = 1.0,
    work_dir: Path,
    timeout_seconds: int = 1200,
) -> Path:
    """通过复杂滤镜脚本（-/filter_complex 或 -filter_complex_script）执行 48kHz PCM 样本级拼轨，彻底规避 ARG_MAX 命令行超长。"""

    src_wav = Path(source_pcm_wav)
    out_wav = Path(output_wav)
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    out_wav.parent.mkdir(parents=True, exist_ok=True)

    graph_text = build_pcm_assemble_filtergraph(
        ranges,
        sample_rate=sample_rate,
        fade_ms=fade_ms,
        speed=speed,
    )
    script_path = work_dir / "audio_assemble.ffgraph"
    script_path.write_text(graph_text, encoding="utf-8")

    ffmpeg = resolve_media_tool("ffmpeg")
    tmp_wav = out_wav.with_name(f".{out_wav.stem}.part.wav")
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(src_wav),
        filter_complex_script_flag(ffmpeg),
        str(script_path),
        "-map",
        "[out]",
        "-ar",
        str(sample_rate),
        "-ac",
        "2",
        "-c:a",
        "pcm_s24le",
        str(tmp_wav),
    ]
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout_seconds,
        )
        if proc.returncode != 0 or not tmp_wav.exists():
            tail = "\n".join((proc.stderr or "").strip().splitlines()[-10:])
            raise RuntimeError(f"48kHz PCM 样本级拼轨失败（exit {proc.returncode}）：{tail}")
        os.replace(tmp_wav, out_wav)
    finally:
        if tmp_wav.exists():
            try:
                tmp_wav.unlink()
            except OSError:
                pass
    return out_wav


def parse_ebur128_summary(stderr_text: str) -> LoudnessMeasurement:
    """解析 FFmpeg ebur128=peak=true stderr 最后一段 Summary 输出。"""

    idx = stderr_text.rfind("Summary:")
    section = stderr_text[idx:] if idx >= 0 else stderr_text

    m_i = _EBUR128_I_RE.search(section)
    m_peak = _EBUR128_PEAK_RE.search(section)
    m_lra = _EBUR128_LRA_RE.search(section)

    if not m_i or not m_peak:
        raise RuntimeError("未能从 FFmpeg ebur128 输出中解析 Summary 响度与真峰值")

    integrated = float(m_i.group(1))
    peak = float(m_peak.group(1))
    lra = float(m_lra.group(1)) if m_lra else None
    return LoudnessMeasurement(integrated_lufs=integrated, true_peak_dbtp=peak, lra_lu=lra)


def measure_ebur128(
    media_path: str | Path,
    *,
    prefilter: str = "",
    timeout_seconds: int = 300,
) -> LoudnessMeasurement:
    """纯 FFmpeg ebur128=peak=true 实测综合响度 I (LUFS) 与真峰值 True Peak (dBTP)。"""

    path = Path(media_path)
    if not path.is_file():
        raise FileNotFoundError(f"待测响度文件不存在：{path}")

    ffmpeg = resolve_media_tool("ffmpeg")
    af = f"{prefilter},ebur128=peak=true" if prefilter.strip() else "ebur128=peak=true"
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-v",
        "info",
        "-nostats",
        "-i",
        str(path),
        "-af",
        af,
        "-vn",
        "-f",
        "null",
        "-",
    ]
    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout_seconds,
    )
    if proc.returncode != 0:
        tail = "\n".join((proc.stderr or "").strip().splitlines()[-10:])
        raise RuntimeError(f"ebur128 响度测量失败（exit {proc.returncode}）：{tail}")
    return parse_ebur128_summary(proc.stderr or "")


def master_audio_linear(
    assembled_wav: str | Path,
    output_m4a: str | Path,
    *,
    target_duration_s: float,
    config: AudioMasterConfig | None = None,
    work_dir: Path,
    timeout_seconds: int = 600,
) -> AudioMasterResult:
    """纯 FFmpeg 两遍 ebur128 测量 + 单一静态线性增益（仅峰值超限时启 4x 过采样真峰值限幅器）。"""

    cfg = config or AudioMasterConfig()
    in_wav = Path(assembled_wav)
    out_m4a = Path(output_m4a)
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    out_m4a.parent.mkdir(parents=True, exist_ok=True)

    if target_duration_s <= 0:
        raise ValueError("target_duration_s 必须大于 0")

    prefilter = f"highpass=f={cfg.highpass_hz:g}" if cfg.highpass_hz > 0 else ""
    pre = measure_ebur128(in_wav, prefilter=prefilter, timeout_seconds=timeout_seconds)

    if (
        not math.isfinite(pre.integrated_lufs)
        or pre.integrated_lufs <= -70.0
        or (not math.isfinite(pre.true_peak_dbtp) and pre.true_peak_dbtp < 0)
    ):
        raise ValueError(
            f"音频几乎为纯静音（I={pre.integrated_lufs} LUFS, TP={pre.true_peak_dbtp} dBTP），拒绝盲目放大底噪"
        )

    warnings: list[str] = []
    raw_needed_gain = cfg.target_lufs - pre.integrated_lufs
    if raw_needed_gain > cfg.max_gain_db:
        warnings.append(
            f"原始录音电平极低（{pre.integrated_lufs:.1f} LUFS），静态增益已封顶 +{cfg.max_gain_db:.1f} dB"
        )
    base_gain_db = max(-24.0, min(cfg.max_gain_db, raw_needed_gain))

    ffmpeg = resolve_media_tool("ffmpeg")
    limit_lin = 10.0 ** (cfg.true_peak_dbtp / 20.0)
    post_gain_db = 0.0
    force_limiter = False

    final_gain_db = base_gain_db
    final_limiter = False
    actual = pre
    attempts = 0
    tmp_m4a = out_m4a.with_name(f".{out_m4a.stem}.part{out_m4a.suffix or '.m4a'}")

    try:
        for attempt in range(1, max(1, cfg.max_master_attempts) + 1):
            attempts = attempt
            gain_db = max(-24.0, min(cfg.max_gain_db, base_gain_db + post_gain_db))
            predicted_tp = pre.true_peak_dbtp + gain_db
            limiter_engaged = force_limiter or (predicted_tp > cfg.true_peak_dbtp)

            af_parts: list[str] = []
            if prefilter:
                af_parts.append(prefilter)
            af_parts.append(f"volume={gain_db:.3f}dB")
            if limiter_engaged:
                af_parts.append(
                    f"aresample=192000,"
                    f"alimiter=limit={limit_lin:.6f}:attack=3:release=120:level=false:latency=true,"
                    f"aresample={cfg.sample_rate}"
                )
            af_parts.append(f"apad,atrim=duration={target_duration_s:.9f},asetpts=N/SR/TB")
            af_chain = ",".join(af_parts)

            cmd = [
                ffmpeg,
                "-hide_banner",
                "-nostdin",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(in_wav),
                "-af",
                af_chain,
                "-vn",
                "-c:a",
                "aac",
                "-b:a",
                cfg.aac_bitrate,
                "-ar",
                str(cfg.sample_rate),
                "-ac",
                str(cfg.channels),
                str(tmp_m4a),
            ]
            proc = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=timeout_seconds,
            )
            if proc.returncode != 0 or not tmp_m4a.exists():
                tail = "\n".join((proc.stderr or "").strip().splitlines()[-10:])
                raise RuntimeError(f"母带 AAC 编码失败（attempt {attempt}, exit {proc.returncode}）：{tail}")

            actual = measure_ebur128(tmp_m4a, timeout_seconds=timeout_seconds)
            final_gain_db = gain_db
            final_limiter = limiter_engaged

            lufs_ok = abs(actual.integrated_lufs - cfg.target_lufs) <= cfg.lufs_tolerance
            tp_ok = actual.true_peak_dbtp <= cfg.aac_tp_ceiling_dbtp
            if lufs_ok and tp_ok:
                break

            if not tp_ok:
                force_limiter = True
                delta = min(cfg.target_lufs - actual.integrated_lufs, cfg.true_peak_dbtp - actual.true_peak_dbtp)
            else:
                delta = cfg.target_lufs - actual.integrated_lufs
            post_gain_db += delta

        os.replace(tmp_m4a, out_m4a)
    finally:
        if tmp_m4a.exists():
            try:
                tmp_m4a.unlink()
            except OSError:
                pass

    out_probe = probe_media(out_m4a)
    return AudioMasterResult(
        master_m4a_path=str(out_m4a),
        master_wav_path=str(in_wav),
        duration_ms=out_probe.duration_ms or int(round(target_duration_s * 1000.0)),
        pre_lufs_i=pre.integrated_lufs,
        pre_true_peak_dbtp=pre.true_peak_dbtp,
        measured_lufs_i=actual.integrated_lufs,
        measured_true_peak_dbtp=actual.true_peak_dbtp,
        applied_gain_db=final_gain_db,
        limiter_engaged=final_limiter,
        attempts=attempts,
        fade_ms=cfg.fade_ms,
        warnings=warnings,
    )


__all__ = [
    "AudioMasterConfig",
    "AudioMasterResult",
    "LoudnessMeasurement",
    "assemble_pcm_segments",
    "build_pcm_assemble_filtergraph",
    "ensure_source_pcm48k",
    "master_audio_linear",
    "measure_ebur128",
    "parse_ebur128_summary",
]
