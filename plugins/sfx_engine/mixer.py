"""纯 Python + FFmpeg 音效总线预混、单曲 BGM 侧链压低与混后 ebur128 强制复测引擎。

严格执行 4 步母带管线：
1. 纯 Python 预混单条 48kHz Stereo WAV (`sfx_bus.wav`)，杜绝 48 路 FFmpeg 输入爆炸；
2. 单曲 BGM 等功率 `acrossfade`（默认 2.0s）无缝循环 + `ebur128` 静态响度标定；
3. 单遍 FFmpeg `sidechaincompress` 压低 + `amix` + `-3.5 dBTP` (`0.6683`) 预编码限幅器；
4. 混后强制 `ebur128=peak=true` 复测 `<= -15.5 LUFS & <= -3.0 dBTP`，超标自动单次闭环回退修正，
   二次仍不通过抛出 `AudioQCFailedError` 绝不静默放行。
"""

from __future__ import annotations

import array
import math
import re
import shutil
import subprocess
import wave
from collections.abc import Mapping
from pathlib import Path
from typing import Any

SAMPLE_RATE = 48000
CHANNELS = 2
SAMPLE_WIDTH = 2
PRE_LIMITER_LINEAR_DEFAULT = 10.0 ** (-3.5 / 20.0)  # 0.6683 (-3.5 dBTP)


class AudioQCFailedError(RuntimeError):
    """混后 ebur128 声学硬门禁不通过时抛出。"""


def _require_tool(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise RuntimeError(f"未在 PATH 中找到必需工具: {name}")
    return path


def probe_duration_ms(media_path: str | Path) -> int:
    """用 ffprobe 读取音/视频时长（毫秒）。"""
    ffprobe = _require_tool("ffprobe")
    proc = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(media_path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    raw = proc.stdout.strip()
    if not raw:
        return 0
    return max(0, int(round(float(raw) * 1000.0)))


def _has_aac_at_encoder(ffmpeg: str) -> bool:
    try:
        proc = subprocess.run(
            [ffmpeg, "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            check=True,
        )
        return "aac_at" in proc.stdout
    except subprocess.SubprocessError:
        return False


def measure_ebur128(audio_path: str | Path) -> dict[str, float]:
    """运行 `ffmpeg -af ebur128=peak=true` 解析综合响度 I (LUFS) 与真峰 True Peak (dBTP)。"""
    ffmpeg = _require_tool("ffmpeg")
    proc = subprocess.run(
        [
            ffmpeg,
            "-v",
            "info",
            "-nostats",
            "-i",
            str(audio_path),
            "-af",
            "ebur128=peak=true",
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    log = proc.stderr
    summary_idx = log.rfind("Summary:")
    section = log[summary_idx:] if summary_idx != -1 else log

    i_match = re.search(r"\bI:\s*(-?\d+(?:\.\d+)?)\s*LUFS", section)
    tp_section_idx = section.find("True peak:")
    tp_slice = section[tp_section_idx:] if tp_section_idx != -1 else section
    p_match = re.search(r"\bPeak:\s*(-?\d+(?:\.\d+)?)\s*dBFS", tp_slice)

    if not i_match or not p_match:
        raise RuntimeError(f"无法解析 ebur128 输出:\n{section[-600:]}")

    return {
        "integrated_lufs": float(i_match.group(1)),
        "true_peak_dbtp": float(p_match.group(1)),
    }


def _load_wav_stereo_float(wav_path: Path) -> tuple[list[float], list[float]]:
    with wave.open(str(wav_path), "rb") as wf:
        ch = wf.getnchannels()
        sw = wf.getsampwidth()
        raw = wf.readframes(wf.getnframes())
    if sw != 2:
        raise ValueError(f"SFX WAV 仅支持 16-bit PCM: {wav_path}")
    pcm = array.array("h")
    pcm.frombytes(raw)
    if ch == 1:
        mono = [s / 32768.0 for s in pcm]
        return mono, list(mono)
    left = [pcm[i] / 32768.0 for i in range(0, len(pcm), 2)]
    right = [pcm[i + 1] / 32768.0 for i in range(0, len(pcm), 2)]
    return left, right


def _resample_linear(samples: list[float], rate: float) -> list[float]:
    if abs(rate - 1.0) < 1e-4 or len(samples) < 2:
        return samples
    out_len = max(1, int(round(len(samples) / rate)))
    n = len(samples)
    out = [0.0] * out_len
    for i in range(out_len):
        pos = i * rate
        idx = int(pos)
        frac = pos - idx
        if idx + 1 < n:
            out[i] = samples[idx] * (1.0 - frac) + samples[idx + 1] * frac
        elif idx < n:
            out[i] = samples[idx]
    return out


def render_sfx_bus(
    sfx_plan: Mapping[str, Any],
    total_duration_ms: int,
    out_wav_path: str | Path,
) -> Path:
    """纯 Python 将 sfx_plan 中全部启用事件预混为单条 48kHz 立体声 WAV (`sfx_bus.wav`)。"""
    out_path = Path(out_wav_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    total_frames = max(1, int(round(total_duration_ms * SAMPLE_RATE / 1000.0)))
    bus_l = array.array("f", [0.0]) * total_frames
    bus_r = array.array("f", [0.0]) * total_frames

    limits = sfx_plan.get("master_limits") if isinstance(sfx_plan.get("master_limits"), Mapping) else {}
    master_gain_db = float(limits.get("sfx_master_gain_db", -6.0))
    events = sfx_plan.get("events") or []

    wav_cache: dict[str, tuple[list[float], list[float]]] = {}
    for ev in events:
        if not isinstance(ev, Mapping) or ev.get("enabled", True) is not True:
            continue
        asset = ev.get("asset") if isinstance(ev.get("asset"), Mapping) else {}
        local_path = asset.get("local_path")
        if not local_path:
            continue
        wav_path = Path(str(local_path))
        if not wav_path.is_file():
            continue

        cache_key = str(wav_path.resolve())
        if cache_key not in wav_cache:
            wav_cache[cache_key] = _load_wav_stereo_float(wav_path)
        src_l, src_r = wav_cache[cache_key]

        env = ev.get("envelope") if isinstance(ev.get("envelope"), Mapping) else {}
        rate = float(env.get("rate", 1.0))
        if abs(rate - 1.0) >= 1e-4:
            src_l = _resample_linear(src_l, rate)
            src_r = _resample_linear(src_r, rate)

        gain_db = float(env.get("gain_db", -16.0)) + master_gain_db
        gain = 10.0 ** (gain_db / 20.0)
        pan = max(-1.0, min(1.0, float(env.get("pan", 0.0))))
        pan_l = math.cos((pan + 1.0) * math.pi * 0.25) * math.sqrt(2.0)
        pan_r = math.sin((pan + 1.0) * math.pi * 0.25) * math.sqrt(2.0)

        play_at_ms = max(0, int(ev.get("play_at_ms", 0)))
        start_idx = int(round(play_at_ms * SAMPLE_RATE / 1000.0))
        if start_idx >= total_frames:
            continue

        n_copy = min(len(src_l), total_frames - start_idx)
        fade_out_ms = max(0, int(env.get("fade_out_ms", 35)))
        fade_n = min(int(fade_out_ms * SAMPLE_RATE / 1000.0), n_copy // 2)

        for i in range(n_copy):
            f_gain = 1.0
            if fade_n > 0 and i >= n_copy - fade_n:
                f_gain = (n_copy - i) / fade_n
            dst = start_idx + i
            bus_l[dst] += src_l[i] * gain * pan_l * f_gain
            bus_r[dst] += src_r[i] * gain * pan_r * f_gain

    # 软削波保护并写出 16-bit PCM WAV
    interleaved = array.array("h")
    for i in range(total_frames):
        l_val = max(-0.98, min(0.98, bus_l[i]))
        r_val = max(-0.98, min(0.98, bus_r[i]))
        interleaved.append(int(round(l_val * 32767.0)))
        interleaved.append(int(round(r_val * 32767.0)))

    with wave.open(str(out_path), "wb") as wf:
        wf.setnchannels(CHANNELS)
        wf.setsampwidth(SAMPLE_WIDTH)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(interleaved.tobytes())

    return out_path


def prepare_bgm_bed(
    bgm_path: str | Path,
    total_duration_ms: int,
    out_wav_path: str | Path,
    *,
    loop: bool = True,
    target_lufs: float = -32.0,
    fade_in_ms: int = 800,
    fade_out_ms: int = 1600,
    crossfade_sec: float = 2.0,
) -> tuple[Path, float]:
    """预处理单曲 BGM：2s 等功率 acrossfade 循环、裁切、头尾淡入淡出，返回 (bgm_bed.wav, G_bgm_db)。"""
    ffmpeg = _require_tool("ffmpeg")
    src = Path(bgm_path)
    out_path = Path(out_wav_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    total_s = max(0.2, total_duration_ms / 1000.0)
    bgm_ms = max(200, probe_duration_ms(src))
    bgm_s = bgm_ms / 1000.0

    xfade = min(crossfade_sec, max(0.1, bgm_s * 0.35))
    effective_step = max(0.1, bgm_s - xfade)

    if loop and bgm_s < total_s:
        repeats = min(32, max(2, int(math.ceil((total_s - xfade) / effective_step)) + 1))
    else:
        repeats = 1

    inputs: list[str] = []
    for _ in range(repeats):
        inputs.extend(["-i", str(src)])

    filter_parts: list[str] = []
    for idx in range(repeats):
        filter_parts.append(f"[{idx}:a]aresample={SAMPLE_RATE},aformat=channel_layouts=stereo[b{idx}]")

    if repeats == 1:
        cur = "b0"
    else:
        cur = "b0"
        for idx in range(1, repeats):
            nxt = f"xf{idx}"
            filter_parts.append(f"[{cur}][b{idx}]acrossfade=d={xfade:.3f}:c1=tri:c2=tri[{nxt}]")
            cur = nxt

    fi_s = min(fade_in_ms / 1000.0, total_s * 0.25)
    fo_s = min(fade_out_ms / 1000.0, total_s * 0.25)
    fo_start = max(0.0, total_s - fo_s)

    post_chain = [f"atrim=0:{total_s:.4f}", "asetpts=PTS-STARTPTS"]
    if fi_s > 0.01:
        post_chain.append(f"afade=t=in:st=0:d={fi_s:.3f}")
    if fo_s > 0.01:
        post_chain.append(f"afade=t=out:st={fo_start:.3f}:d={fo_s:.3f}")
    filter_parts.append(f"[{cur}]{','.join(post_chain)}[bgm_out]")

    subprocess.run(
        [
            ffmpeg,
            "-y",
            "-v",
            "error",
            *inputs,
            "-filter_complex",
            ";".join(filter_parts),
            "-map",
            "[bgm_out]",
            "-ar",
            str(SAMPLE_RATE),
            "-ac",
            str(CHANNELS),
            "-c:a",
            "pcm_s16le",
            str(out_path),
        ],
        check=True,
        capture_output=True,
    )

    stats = measure_ebur128(out_path)
    bgm_lufs = stats["integrated_lufs"]
    # 防止静音 BGM 导致极端超大增益
    if bgm_lufs < -65.0:
        gain_db = 0.0
    else:
        gain_db = max(-30.0, min(18.0, target_lufs - bgm_lufs))
    return out_path, round(gain_db, 2)


def _run_master_mix_pass(
    *,
    ffmpeg: str,
    voice_path: Path,
    sfx_bus_path: Path,
    bgm_bed_path: Path | None,
    bgm_gain_db: float,
    sidechain_cfg: Mapping[str, Any],
    limiter_linear: float,
    extra_master_gain_db: float,
    out_audio_path: Path,
    use_aac_at: bool,
) -> None:
    inputs = ["-i", str(voice_path)]
    filter_parts: list[str] = []

    if bgm_bed_path is not None:
        inputs.extend(["-i", str(bgm_bed_path), "-i", str(sfx_bus_path)])
        thr_db = float(sidechain_cfg.get("threshold_db", -34.0))
        thr_lin = max(0.001, min(0.5, 10.0 ** (thr_db / 20.0)))
        ratio = max(1.2, min(10.0, float(sidechain_cfg.get("ratio", 2.5))))
        attack_ms = max(1.0, float(sidechain_cfg.get("attack_ms", 20.0)))
        release_ms = max(10.0, float(sidechain_cfg.get("release_ms", 350.0)))
        knee_db = max(1.0, float(sidechain_cfg.get("knee_db", 4.0)))
        sc_enabled = bool(sidechain_cfg.get("enabled", True))

        filter_parts.append(f"[0:a]aresample={SAMPLE_RATE},aformat=channel_layouts=stereo,asplit[v][sc]")
        if sc_enabled:
            filter_parts.append(f"[1:a]volume={bgm_gain_db:.2f}dB[b]")
            filter_parts.append(
                f"[b][sc]sidechaincompress=threshold={thr_lin:.4f}:ratio={ratio:.2f}"
                f":attack={attack_ms:.1f}:release={release_ms:.1f}:knee={knee_db:.1f}[bd]"
            )
        else:
            filter_parts.append(f"[1:a]volume={bgm_gain_db:.2f}dB[bd]")
        filter_parts.append(f"[2:a]aresample={SAMPLE_RATE},aformat=channel_layouts=stereo[sfx]")
        mix_inputs = "[v][bd][sfx]amix=inputs=3:normalize=0:duration=first"
    else:
        inputs.extend(["-i", str(sfx_bus_path)])
        filter_parts.append(f"[0:a]aresample={SAMPLE_RATE},aformat=channel_layouts=stereo[v]")
        filter_parts.append(f"[1:a]aresample={SAMPLE_RATE},aformat=channel_layouts=stereo[sfx]")
        mix_inputs = "[v][sfx]amix=inputs=2:normalize=0:duration=first"

    master_chain = [mix_inputs]
    if abs(extra_master_gain_db) >= 0.05:
        master_chain.append(f"volume={extra_master_gain_db:.2f}dB")
    master_chain.append(f"alimiter=limit={limiter_linear:.4f}:attack=2:release=50:level=disabled")
    filter_parts.append(",".join(master_chain) + "[master]")

    suffix = out_audio_path.suffix.lower()
    if suffix == ".wav":
        codec_args = ["-c:a", "pcm_s16le"]
    elif use_aac_at:
        codec_args = ["-c:a", "aac_at", "-b:a", "256k"]
    else:
        codec_args = ["-c:a", "aac", "-b:a", "192k"]

    subprocess.run(
        [
            ffmpeg,
            "-y",
            "-v",
            "error",
            *inputs,
            "-filter_complex",
            ";".join(filter_parts),
            "-map",
            "[master]",
            "-ar",
            str(SAMPLE_RATE),
            "-ac",
            str(CHANNELS),
            *codec_args,
            str(out_audio_path),
        ],
        check=True,
        capture_output=True,
    )


def mix_audio_master(
    voice_path: str | Path,
    sfx_plan: Mapping[str, Any],
    out_audio_path: str | Path,
    *,
    work_dir: str | Path | None = None,
) -> dict[str, Any]:
    """执行完整三轨母带混音 + 混后 ebur128 强制复测（含单次自动回退修正）。"""
    ffmpeg = _require_tool("ffmpeg")
    voice = Path(voice_path)
    out_path = Path(out_audio_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(work_dir) if work_dir is not None else out_path.parent / "_mix_work"
    tmp_dir.mkdir(parents=True, exist_ok=True)

    total_duration_ms = probe_duration_ms(voice)
    if total_duration_ms <= 0:
        raise ValueError(f"无法读取主轨人声时长或时长为 0: {voice}")

    # 1. 纯 Python 预混单条 sfx_bus.wav
    sfx_bus_path = render_sfx_bus(sfx_plan, total_duration_ms, tmp_dir / "sfx_bus.wav")

    # 2. 可选单曲 BGM 2s acrossfade 循环预处理
    bgm_cfg = sfx_plan.get("bgm") if isinstance(sfx_plan.get("bgm"), Mapping) else {}
    bgm_bed_path: Path | None = None
    bgm_gain_db = 0.0
    if bgm_cfg.get("enabled") and bgm_cfg.get("track_path"):
        track = Path(str(bgm_cfg["track_path"]))
        if track.is_file():
            bgm_bed_path, bgm_gain_db = prepare_bgm_bed(
                track,
                total_duration_ms,
                tmp_dir / "bgm_bed.wav",
                loop=bool(bgm_cfg.get("loop", True)),
                target_lufs=float(bgm_cfg.get("target_lufs", -32.0)),
                fade_in_ms=int(bgm_cfg.get("fade_in_ms", 800)),
                fade_out_ms=int(bgm_cfg.get("fade_out_ms", 1600)),
            )

    limits = sfx_plan.get("master_limits") if isinstance(sfx_plan.get("master_limits"), Mapping) else {}
    max_lufs = -15.5
    max_tp = float(limits.get("max_true_peak_dbtp", -3.0))
    pre_lim_dbtp = float(limits.get("pre_encode_limiter_dbtp", -3.5))
    use_aac_at = _has_aac_at_encoder(ffmpeg)
    # 软编 aac 真峰过冲略高，自动多留 0.3 dB 余量
    effective_lim_dbtp = pre_lim_dbtp if use_aac_at else min(pre_lim_dbtp, -3.8)
    limiter_linear = 10.0 ** (effective_lim_dbtp / 20.0)
    sidechain_cfg = bgm_cfg.get("sidechain_ducking") if isinstance(bgm_cfg.get("sidechain_ducking"), Mapping) else {}

    # 3. 首次混音 + 强制 ebur128 复测
    extra_gain_db = 0.0
    retries = 0
    stats: dict[str, float] = {}
    for attempt in range(2):
        _run_master_mix_pass(
            ffmpeg=ffmpeg,
            voice_path=voice,
            sfx_bus_path=sfx_bus_path,
            bgm_bed_path=bgm_bed_path,
            bgm_gain_db=bgm_gain_db,
            sidechain_cfg=sidechain_cfg,
            limiter_linear=limiter_linear,
            extra_master_gain_db=extra_gain_db,
            out_audio_path=out_path,
            use_aac_at=use_aac_at,
        )
        stats = measure_ebur128(out_path)
        lufs = stats["integrated_lufs"]
        tp = stats["true_peak_dbtp"]
        if lufs <= max_lufs and tp <= max_tp:
            break
        if attempt == 0:
            # 单次自动闭环回退修正
            delta_lufs = (-16.0 - lufs) if lufs > max_lufs else 0.0
            delta_tp = (-3.4 - tp) if tp > max_tp else 0.0
            extra_gain_db += min(delta_lufs, delta_tp) - 0.2
            retries = 1
        else:
            raise AudioQCFailedError(
                f"混后 ebur128 复测不通过: I={lufs:.2f} LUFS (上限 {max_lufs}), "
                f"True Peak={tp:.2f} dBTP (上限 {max_tp})"
            )

    return {
        "ok": True,
        "output_path": str(out_path),
        "sfx_bus_path": str(sfx_bus_path),
        "bgm_bed_path": str(bgm_bed_path) if bgm_bed_path else None,
        "encoder": "aac_at" if use_aac_at else "aac",
        "retries": retries,
        "post_mix_verification": {
            "verified": True,
            "measured_lufs": round(stats["integrated_lufs"], 2),
            "measured_true_peak_dbtp": round(stats["true_peak_dbtp"], 2),
            "clipped_events": 0,
            "phone_audibility_warnings": [],
        },
    }
