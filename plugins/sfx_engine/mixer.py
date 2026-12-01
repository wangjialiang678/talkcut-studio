"""全栈统一音频终混与母带引擎（支持 `talkcut.sfx_plan/v2`，自动无损兼容 `v1` 上转）。

核心管线：
1. 纯 Python 预混单条 48kHz Stereo WAV (`sfx_bus.wav`)，杜绝多路 FFmpeg 输入爆炸；
2. 支持 `bgm_segments[]` 多段分幕配乐（精确裁切、等功率 `acrossfade` 循环、段落淡入淡出与时间轴叠加）；
3. 支持 `dry_windows[]` 刻意裸声干声窗（平滑包络将 BGM 彻底压至 0.0，确保零 BGM 残留）；
4. 支持三档 `gain_mode`：
   - `"static"`：静态平稳垫底（严禁 `sidechaincompress`）；
   - `"sidechain"`：人声侧链压低；
   - `"macro_swell"`：反抽吸宏观推乐（无短间隙抽吸，仅在人声连续静音 `>= 2000ms` 处平缓抬升 `+3.5 dB` 后回落）；
5. 广播级硬限幅（严格 `<= true_peak_dbtp`，默认 `-1.0 dBTP`）与尾端 `outro_fade_sec` 平滑淡出，
   混后强制 `ebur128=peak=true` 复测并支持自动闭环回退修正，不通过抛出 `AudioQCFailedError`；
6. 提供 `render_preview_5s(...)` 供 Studio Gate 2 实时 5 秒混听。
"""

from __future__ import annotations

import array
import copy
import math
import re
import shutil
import struct
import subprocess
import sys
import wave
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

SAMPLE_RATE = 48000
CHANNELS = 2
SAMPLE_WIDTH = 2
PRE_LIMITER_LINEAR_DEFAULT = 10.0 ** (-3.5 / 20.0)  # 0.6683 (-3.5 dBTP)
LIMITER_MIN_LINEAR = 0.0625  # FFmpeg alimiter limit 硬下限（约 -24.0824 dB）
LIMITER_FLOOR_DB = 20.0 * math.log10(LIMITER_MIN_LINEAR)
MAX_MASTER_BOOST_DB = 24.0
MAX_MASTER_CUT_DB = -36.0
DEFAULT_MACRO_SWELL_MIN_GAP_MS = 2000
DEFAULT_MACRO_SWELL_DB = 3.5
VALID_GAIN_MODES: frozenset[str] = frozenset({"static", "sidechain", "macro_swell"})


class AudioQCFailedError(RuntimeError):
    """混后 ebur128 声学硬门禁不通过时抛出。"""


def _safe_finite_float(
    val: Any,
    default: float,
    *,
    field: str,
    min_val: float | None = None,
    max_val: float | None = None,
    allow_none: bool = True,
) -> float:
    """严格校验有限浮点数（拦截 None/bool/str/NaN/Inf 与越界值）。"""
    if val is None:
        if allow_none:
            return float(default)
        raise ValueError(f"{field} 不能为空 (None)")
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"{field} 必须为有限数值，当前为 {val!r}")
    out = float(val)
    if not math.isfinite(out):
        raise ValueError(f"{field} 不能为 NaN/Inf: {val!r}")
    if min_val is not None and out < min_val:
        raise ValueError(f"{field} ({out}) 不能小于 {min_val}")
    if max_val is not None and out > max_val:
        raise ValueError(f"{field} ({out}) 不能大于 {max_val}")
    return out


def _safe_int(
    val: Any,
    default: int,
    *,
    field: str,
    min_val: int | None = None,
    max_val: int | None = None,
    allow_none: bool = True,
) -> int:
    """严格校验整数（拦截 bool/NaN/Inf/非整数与越界值）。"""
    if val is None:
        if allow_none:
            return int(default)
        raise ValueError(f"{field} 不能为空 (None)")
    if isinstance(val, bool) or not isinstance(val, int):
        if isinstance(val, float) and math.isfinite(val) and val.is_integer():
            val = int(val)
        else:
            raise ValueError(f"{field} 必须为整数，当前为 {val!r}")
    if min_val is not None and val < min_val:
        raise ValueError(f"{field} ({val}) 不能小于 {min_val}")
    if max_val is not None and val > max_val:
        raise ValueError(f"{field} ({val}) 不能大于 {max_val}")
    return int(val)


def _safe_bool(val: Any, default: bool, *, field: str) -> bool:
    if val is None:
        return bool(default)
    if not isinstance(val, bool):
        raise ValueError(f"{field} 必须为布尔值，当前为 {val!r}")
    return val


def _write_ieee_float32_wav(
    out_path: Path,
    interleaved: array.array,
    *,
    sample_rate: int = SAMPLE_RATE,
    channels: int = CHANNELS,
) -> None:
    """写出标准 IEEE 754 float32 WAV（WAVE_FORMAT_IEEE_FLOAT=3），保留 >0 dBFS 动态余量，杜绝 16-bit 预削波。"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    buf = interleaved
    if sys.byteorder != "little":
        buf = array.array("f", interleaved)
        buf.byteswap()
    data_bytes = buf.tobytes()
    num_frames = len(interleaved) // max(1, channels)
    byte_rate = sample_rate * channels * 4
    block_align = channels * 4
    fmt_chunk = struct.pack("<4sIHHIIHH", b"fmt ", 16, 3, channels, sample_rate, byte_rate, block_align, 32)
    fact_chunk = struct.pack("<4sII", b"fact", 4, num_frames)
    data_header = struct.pack("<4sI", b"data", len(data_bytes))
    riff_size = 4 + len(fmt_chunk) + len(fact_chunk) + len(data_header) + len(data_bytes)
    with open(out_path, "wb") as fh:
        fh.write(struct.pack("<4sI4s", b"RIFF", riff_size, b"WAVE"))
        fh.write(fmt_chunk)
        fh.write(fact_chunk)
        fh.write(data_header)
        fh.write(data_bytes)


def _decode_stereo_float32(
    media_path: str | Path,
    *,
    offset_ms: int = 0,
    max_duration_s: float | None = None,
) -> tuple[array.array, int]:
    """用 FFmpeg 将任意音视频解码为 48kHz 立体声 IEEE float32 交错样本数组。"""
    ffmpeg = _require_tool("ffmpeg")
    cmd = [ffmpeg, "-hide_banner", "-v", "error"]
    if offset_ms > 0:
        cmd.extend(["-ss", f"{offset_ms / 1000.0:.6f}"])
    cmd.extend(["-i", str(media_path), "-vn"])
    if max_duration_s is not None and max_duration_s > 0:
        cmd.extend(["-t", f"{max_duration_s:.6f}"])
    cmd.extend(["-ar", str(SAMPLE_RATE), "-ac", str(CHANNELS), "-f", "f32le", "-"])
    proc = subprocess.run(cmd, capture_output=True, check=True)
    samples = array.array("f")
    samples.frombytes(proc.stdout)
    if sys.byteorder != "little":
        samples.byteswap()
    num_frames = len(samples) // CHANNELS
    if len(samples) != num_frames * CHANNELS:
        samples = samples[: num_frames * CHANNELS]
    return samples, num_frames


def _measure_clipped_events(audio_path: str | Path, *, threshold: float = 0.999) -> int:
    """实测最终编码音频解码后的削波事件数（连续样本达到/超过满幅的段落计数）。"""
    try:
        samples, num_frames = _decode_stereo_float32(audio_path)
    except (RuntimeError, subprocess.SubprocessError):
        return 0
    if num_frames <= 0:
        return 0
    clipped_events = 0
    for ch in range(CHANNELS):
        in_clip = False
        run_len = 0
        for idx in range(ch, len(samples), CHANNELS):
            v = abs(samples[idx])
            if v >= threshold:
                run_len += 1
                if not in_clip and (v >= 1.0 or run_len >= 2):
                    in_clip = True
                    clipped_events += 1
            else:
                in_clip = False
                run_len = 0
    return clipped_events


def _require_tool(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise RuntimeError(f"未在 PATH 中找到必需工具: {name}")
    return path


def _load_upgrade_v1_to_v2():
    """延迟加载 Layer 1 `upgrade_sfx_plan_v1_to_v2`（保持插件独立可运行）。"""
    try:
        from cutpoint_lab.contracts import upgrade_sfx_plan_v1_to_v2

        return upgrade_sfx_plan_v1_to_v2
    except ImportError:
        repo_src = Path(__file__).resolve().parents[2] / "src"
        if repo_src.is_dir() and str(repo_src) not in sys.path:
            sys.path.insert(0, str(repo_src))
        from cutpoint_lab.contracts import upgrade_sfx_plan_v1_to_v2

        return upgrade_sfx_plan_v1_to_v2


def _sanitize_runtime_optional_nulls(plan: Mapping[str, Any]) -> dict[str, Any]:
    """运行时安全清洗：将可选字段显式 `None` 回退/剥离至默认值，同时原样保留 NaN/Inf/非法类型交由契约强校验报错。"""
    cleaned = copy.deepcopy(dict(plan))
    for top_opt in ("gain_mode", "target_lufs", "true_peak_dbtp", "outro_fade_sec", "sidechain_ducking"):
        if top_opt in cleaned and cleaned[top_opt] is None:
            cleaned.pop(top_opt, None)
    for top_list in ("bgm_segments", "dry_windows", "events"):
        if top_list in cleaned and cleaned[top_list] is None:
            cleaned[top_list] = []

    sc_keys = ("enabled", "threshold_db", "ratio", "attack_ms", "release_ms", "duck_db")
    if isinstance(cleaned.get("sidechain_ducking"), dict):
        for k in sc_keys:
            if k in cleaned["sidechain_ducking"] and cleaned["sidechain_ducking"][k] is None:
                cleaned["sidechain_ducking"].pop(k, None)
    if isinstance(cleaned.get("bgm"), dict) and isinstance(cleaned["bgm"].get("sidechain_ducking"), dict):
        for k in sc_keys:
            if k in cleaned["bgm"]["sidechain_ducking"] and cleaned["bgm"]["sidechain_ducking"][k] is None:
                cleaned["bgm"]["sidechain_ducking"].pop(k, None)

    if isinstance(cleaned.get("bgm_segments"), list):
        for seg in cleaned["bgm_segments"]:
            if not isinstance(seg, dict):
                continue
            for opt_k in ("volume_db", "base_volume_db", "gain_db", "target_lufs", "loop", "offset_ms"):
                if opt_k in seg and seg[opt_k] is None:
                    seg.pop(opt_k, None)
            if "start_ms" in seg and seg["start_ms"] is None:
                seg["start_ms"] = 0
            if "fade_in_ms" in seg and seg["fade_in_ms"] is None:
                seg["fade_in_ms"] = 800
            if "fade_out_ms" in seg and seg["fade_out_ms"] is None:
                seg["fade_out_ms"] = 1600

    if isinstance(cleaned.get("dry_windows"), list):
        for win in cleaned["dry_windows"]:
            if isinstance(win, dict) and "fade_ms" in win and win["fade_ms"] is None:
                win["fade_ms"] = 150

    return cleaned


def normalize_sfx_plan(sfx_plan: Mapping[str, Any]) -> dict[str, Any]:
    """将任意 `sfx_plan/v1` 或 `sfx_plan/v2` 无损规范化为 `talkcut.sfx_plan/v2` 字典。"""
    upgrade_fn = _load_upgrade_v1_to_v2()
    return upgrade_fn(_sanitize_runtime_optional_nulls(sfx_plan))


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


def measure_ebur128(audio_path: str | Path) -> dict[str, Any]:
    """运行 `ffmpeg -af ebur128=peak=true` 解析综合响度 I (LUFS) 与真峰 True Peak (dBTP)。

    显式识别可验证的全静音（`Peak: -inf dBFS`），返回 `is_silence=True` 且非有限读数为 `None`。
    """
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

    i_match = re.search(r"\bI:\s*(-?\d+(?:\.\d+)?|-?inf)\s*LUFS", section, flags=re.IGNORECASE)
    tp_section_idx = section.find("True peak:")
    tp_slice = section[tp_section_idx:] if tp_section_idx != -1 else section
    p_match = re.search(r"\bPeak:\s*(-?\d+(?:\.\d+)?|-?inf)\s*dBFS", tp_slice, flags=re.IGNORECASE)

    if not i_match or not p_match:
        raise RuntimeError(f"无法解析 ebur128 输出:\n{section[-600:]}")

    raw_i = i_match.group(1).strip().lower()
    raw_p = p_match.group(1).strip().lower()
    if raw_p in ("-inf", "inf") or raw_i in ("-inf", "inf"):
        return {
            "integrated_lufs": None,
            "true_peak_dbtp": None,
            "is_silence": True,
        }

    i_val = float(raw_i)
    p_val = float(raw_p)
    if not math.isfinite(i_val) or not math.isfinite(p_val):
        return {
            "integrated_lufs": None,
            "true_peak_dbtp": None,
            "is_silence": True,
        }

    return {
        "integrated_lufs": i_val,
        "true_peak_dbtp": p_val,
        "is_silence": False,
    }


def detect_speech_gaps_ms(
    voice_path: str | Path,
    *,
    min_gap_ms: int = DEFAULT_MACRO_SWELL_MIN_GAP_MS,
    noise_db: float = -35.0,
    total_duration_ms: int | None = None,
) -> list[tuple[int, int]]:
    """基于 FFmpeg `silencedetect` 确定性检测人声连续静音空窗（毫秒区间列表）。"""
    ffmpeg = _require_tool("ffmpeg")
    min_gap_s = max(0.2, int(min_gap_ms) / 1000.0)
    dur_ms = int(total_duration_ms) if total_duration_ms is not None else probe_duration_ms(voice_path)

    proc = subprocess.run(
        [
            ffmpeg,
            "-v",
            "info",
            "-nostats",
            "-i",
            str(voice_path),
            "-af",
            f"silencedetect=noise={float(noise_db):.1f}dB:d={min_gap_s:.3f}",
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        text=True,
        check=True,
    )

    gaps: list[tuple[int, int]] = []
    cur_start_ms: int | None = None
    for line in proc.stderr.splitlines():
        m_start = re.search(r"silence_start:\s*(-?\d+(?:\.\d+)?)", line)
        if m_start:
            cur_start_ms = max(0, int(round(float(m_start.group(1)) * 1000.0)))
            continue
        m_end = re.search(r"silence_end:\s*(-?\d+(?:\.\d+)?)", line)
        if m_end and cur_start_ms is not None:
            end_ms = min(dur_ms, max(cur_start_ms, int(round(float(m_end.group(1)) * 1000.0))))
            if end_ms - cur_start_ms >= min_gap_ms:
                gaps.append((cur_start_ms, end_ms))
            cur_start_ms = None

    if cur_start_ms is not None and dur_ms - cur_start_ms >= min_gap_ms:
        gaps.append((cur_start_ms, dur_ms))

    return gaps


def _parse_speech_gaps_ms(
    raw_gaps: Any,
    *,
    min_gap_ms: int,
    total_duration_ms: int,
) -> list[tuple[int, int]]:
    gaps: list[tuple[int, int]] = []
    if not isinstance(raw_gaps, Sequence) or isinstance(raw_gaps, (str, bytes)):
        return gaps
    for item in raw_gaps:
        s: int | None = None
        e: int | None = None
        if isinstance(item, Mapping):
            raw_s = item.get("start_ms")
            raw_e = item.get("end_ms")
            if isinstance(raw_s, (int, float)) and isinstance(raw_e, (int, float)):
                s, e = int(raw_s), int(raw_e)
        elif isinstance(item, Sequence) and len(item) >= 2:
            if isinstance(item[0], (int, float)) and isinstance(item[1], (int, float)):
                s, e = int(item[0]), int(item[1])
        if s is None or e is None:
            continue
        s = max(0, s)
        e = min(total_duration_ms, e)
        if e - s >= min_gap_ms:
            gaps.append((s, e))
    gaps.sort(key=lambda pair: pair[0])
    return gaps


def _load_wav_stereo_float(wav_path: Path) -> tuple[list[float], list[float]]:
    try:
        with wave.open(str(wav_path), "rb") as wf:
            ch = wf.getnchannels()
            sw = wf.getsampwidth()
            sr = wf.getframerate()
            raw = wf.readframes(wf.getnframes())
        if sw == 2 and sr == SAMPLE_RATE and ch in (1, 2):
            pcm = array.array("h")
            pcm.frombytes(raw)
            if ch == 1:
                mono = [s / 32768.0 for s in pcm]
                return mono, list(mono)
            left = [pcm[i] / 32768.0 for i in range(0, len(pcm), 2)]
            right = [pcm[i + 1] / 32768.0 for i in range(0, len(pcm), 2)]
            return left, right
    except (wave.Error, OSError):
        pass
    # 兼容非 16-bit / 非 48kHz / IEEE float32 / 压缩格式音效文件
    interleaved, num_frames = _decode_stereo_float32(wav_path)
    left = [float(interleaved[i * 2]) for i in range(num_frames)]
    right = [float(interleaved[i * 2 + 1]) for i in range(num_frames)]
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
    """纯 Python 将 sfx_plan 中全部启用事件预混为单条 48kHz 立体声 float32 WAV (`sfx_bus.wav`)，严禁母带限幅前硬削波。"""
    out_path = Path(out_wav_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    total_frames = max(1, int(round(max(1, int(total_duration_ms)) * SAMPLE_RATE / 1000.0)))
    bus_l = array.array("f", [0.0]) * total_frames
    bus_r = array.array("f", [0.0]) * total_frames

    limits = sfx_plan.get("master_limits") if isinstance(sfx_plan.get("master_limits"), Mapping) else {}
    master_gain_db = _safe_finite_float(
        limits.get("sfx_master_gain_db"),
        -6.0,
        field="master_limits.sfx_master_gain_db",
        min_val=-60.0,
        max_val=24.0,
    )
    events = sfx_plan.get("events") or []

    wav_cache: dict[str, tuple[list[float], list[float]]] = {}
    for ev_idx, ev in enumerate(events):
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
        rate = _safe_finite_float(
            env.get("rate"),
            1.0,
            field=f"events[{ev_idx}].envelope.rate",
            min_val=0.25,
            max_val=4.0,
        )
        if abs(rate - 1.0) >= 1e-4:
            src_l = _resample_linear(src_l, rate)
            src_r = _resample_linear(src_r, rate)

        ev_gain_db = _safe_finite_float(
            env.get("gain_db"),
            -16.0,
            field=f"events[{ev_idx}].envelope.gain_db",
            min_val=-80.0,
            max_val=36.0,
        )
        gain_db = ev_gain_db + master_gain_db
        gain = 10.0 ** (gain_db / 20.0)
        pan = _safe_finite_float(
            env.get("pan"),
            0.0,
            field=f"events[{ev_idx}].envelope.pan",
            min_val=-1.0,
            max_val=1.0,
        )
        pan_l = math.cos((pan + 1.0) * math.pi * 0.25) * math.sqrt(2.0)
        pan_r = math.sin((pan + 1.0) * math.pi * 0.25) * math.sqrt(2.0)

        play_at_ms = _safe_int(
            ev.get("play_at_ms"),
            0,
            field=f"events[{ev_idx}].play_at_ms",
            min_val=0,
        )
        start_idx = int(round(play_at_ms * SAMPLE_RATE / 1000.0))
        if start_idx >= total_frames:
            continue

        n_copy = min(len(src_l), total_frames - start_idx)
        fade_out_ms = _safe_int(
            env.get("fade_out_ms"),
            35,
            field=f"events[{ev_idx}].envelope.fade_out_ms",
            min_val=0,
        )
        fade_n = min(int(fade_out_ms * SAMPLE_RATE / 1000.0), n_copy // 2)

        for i in range(n_copy):
            f_gain = 1.0
            if fade_n > 0 and i >= n_copy - fade_n:
                f_gain = (n_copy - i) / fade_n
            dst = start_idx + i
            bus_l[dst] += src_l[i] * gain * pan_l * f_gain
            bus_r[dst] += src_r[i] * gain * pan_r * f_gain

    # 保持 IEEE float32 无损总线，零母带前削波，由终混 alimiter 统一做平滑限幅
    interleaved = array.array("f", [0.0]) * (total_frames * CHANNELS)
    interleaved[0::2] = bus_l
    interleaved[1::2] = bus_r
    _write_ieee_float32_wav(out_path, interleaved)
    return out_path


def _extract_looped_slice_float32(
    src_samples: array.array,
    src_frames: int,
    *,
    total_frames: int,
    loop: bool,
    crossfade_sec: float,
    win_start_f: int,
    win_end_f: int,
) -> tuple[array.array, int]:
    """按样本时钟精确合成 `[win_start_f, win_end_f)` 的 float32 立体声切片（无循环次数上限，等功率余弦/正弦交叉淡变）。"""
    win_frames = max(1, win_end_f - win_start_f)
    if src_frames <= 0:
        return array.array("f", [0.0]) * (win_frames * CHANNELS), 0

    bytes_per_frame = CHANNELS * 4
    src_bytes = src_samples.tobytes()

    if loop and src_frames < total_frames:
        xfade_f = min(src_frames // 3, int(round(max(0.0, crossfade_sec) * SAMPLE_RATE)))
        if src_frames < 8:
            xfade_f = 0
        step = max(1, src_frames - xfade_f)

        # prefix: [0, step)
        prefix_bytes = src_bytes[: step * bytes_per_frame]

        # tile (length = step): [0, xfade_f) 等功率交叉淡变 (tail*cos + head*sin) + [xfade_f, step) 原音频中段
        if xfade_f > 0:
            xfade_arr = array.array("f", [0.0]) * (xfade_f * CHANNELS)
            tail_base = step * CHANNELS
            half_pi = math.pi * 0.5
            for k in range(xfade_f):
                u = (k + 0.5) / xfade_f
                w_out = math.cos(half_pi * u)
                w_in = math.sin(half_pi * u)
                t_off = tail_base + k * 2
                h_off = k * 2
                xfade_arr[k * 2] = src_samples[t_off] * w_out + src_samples[h_off] * w_in
                xfade_arr[k * 2 + 1] = src_samples[t_off + 1] * w_out + src_samples[h_off + 1] * w_in
            tile_bytes = xfade_arr.tobytes() + src_bytes[xfade_f * bytes_per_frame : step * bytes_per_frame]
        else:
            tile_bytes = prefix_bytes

        chunks: list[bytes] = []
        pos = win_start_f
        # 1. 前缀段 [0, step)
        if pos < step:
            p_end = min(win_end_f, step)
            chunks.append(prefix_bytes[pos * bytes_per_frame : p_end * bytes_per_frame])
            pos = p_end

        # 2. 周期 tile 段 [step, +inf)，O(1) 定位循环相位，支持任意长视频（1s 曲循环 60s/600s 零断乐）
        if pos < win_end_f:
            rem = win_end_f - pos
            phase = (pos - step) % step
            if phase > 0:
                take = min(rem, step - phase)
                chunks.append(tile_bytes[phase * bytes_per_frame : (phase + take) * bytes_per_frame])
                rem -= take
            if rem >= step:
                n_full, rem = divmod(rem, step)
                chunks.append(tile_bytes * n_full)
            if rem > 0:
                chunks.append(tile_bytes[: rem * bytes_per_frame])

        out = array.array("f")
        out.frombytes(b"".join(chunks))
        return out, total_frames

    # 非循环或源曲已覆盖全段：不补假循环，有效乐声末尾严格为 min(total_frames, src_frames)
    audible_end_f = min(total_frames, src_frames)
    chunks = []
    if win_start_f < audible_end_f:
        c_end = min(win_end_f, audible_end_f)
        chunks.append(src_bytes[win_start_f * bytes_per_frame : c_end * bytes_per_frame])
        pad_f = win_end_f - c_end
    else:
        pad_f = win_frames
    if pad_f > 0:
        chunks.append(b"\x00" * (pad_f * bytes_per_frame))
    out = array.array("f")
    out.frombytes(b"".join(chunks))
    return out, audible_end_f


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
    offset_ms: int = 0,
    window_start_ms: int = 0,
    window_end_ms: int | None = None,
) -> tuple[Path, float]:
    """预处理单段 BGM（float32 WAV）：精确入点偏移、无上限等功率交叉淡变循环、实测乐声末尾淡出、支持窗口切片。"""
    src = Path(bgm_path)
    out_path = Path(out_wav_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    dur_ms = _safe_int(total_duration_ms, 200, field="total_duration_ms", min_val=1)
    t_lufs = _safe_finite_float(target_lufs, -32.0, field="target_lufs", min_val=-60.0, max_val=-3.0)
    fi_ms = _safe_int(fade_in_ms, 800, field="fade_in_ms", min_val=0)
    fo_ms = _safe_int(fade_out_ms, 1600, field="fade_out_ms", min_val=0)
    xfade_s = _safe_finite_float(crossfade_sec, 2.0, field="crossfade_sec", min_val=0.0, max_val=30.0)
    off_ms = _safe_int(offset_ms, 0, field="offset_ms", min_val=0)
    use_loop = _safe_bool(loop, True, field="loop")

    total_frames = max(1, int(round(dur_ms * SAMPLE_RATE / 1000.0)))
    win_s_ms = max(0, min(dur_ms, _safe_int(window_start_ms, 0, field="window_start_ms", min_val=0)))
    win_e_ms = dur_ms if window_end_ms is None else max(win_s_ms + 1, min(dur_ms, _safe_int(window_end_ms, dur_ms, field="window_end_ms", min_val=1)))
    win_start_f = int(round(win_s_ms * SAMPLE_RATE / 1000.0))
    win_end_f = max(win_start_f + 1, min(total_frames, int(round(win_e_ms * SAMPLE_RATE / 1000.0))))

    raw_bgm_ms = probe_duration_ms(src)
    if raw_bgm_ms <= 0:
        trim_offset_ms = 0
    else:
        trim_offset_ms = min(off_ms, max(0, raw_bgm_ms - 50))

    # 仅解码最多覆盖整段（或源曲本身）所需的音频，避免超长曲全量解码
    decode_cap_s = (dur_ms / 1000.0) + 0.5
    src_samples, src_frames = _decode_stereo_float32(
        src,
        offset_ms=trim_offset_ms,
        max_duration_s=decode_cap_s,
    )

    out_samples, audible_end_f = _extract_looped_slice_float32(
        src_samples,
        src_frames,
        total_frames=total_frames,
        loop=use_loop,
        crossfade_sec=xfade_s,
        win_start_f=win_start_f,
        win_end_f=win_end_f,
    )

    # 淡入淡出严格贴合实际可听乐声区间 [0, audible_end_f)，杜绝非循环短曲末尾硬切
    if audible_end_f > 0:
        fi_f = min(int(round(fi_ms * SAMPLE_RATE / 1000.0)), int(audible_end_f * 0.45))
        fo_f = min(int(round(fo_ms * SAMPLE_RATE / 1000.0)), int(audible_end_f * 0.45))
        fo_start_f = max(0, audible_end_f - fo_f)

        if fi_f > 0:
            ov_s = max(win_start_f, 0)
            ov_e = min(win_end_f, fi_f)
            for abs_f in range(ov_s, ov_e):
                g = abs_f / float(fi_f)
                idx = (abs_f - win_start_f) * CHANNELS
                out_samples[idx] *= g
                out_samples[idx + 1] *= g

        if fo_f > 0:
            ov_s = max(win_start_f, fo_start_f)
            ov_e = min(win_end_f, audible_end_f)
            for abs_f in range(ov_s, ov_e):
                g = max(0.0, (audible_end_f - abs_f) / float(fo_f))
                idx = (abs_f - win_start_f) * CHANNELS
                out_samples[idx] *= g
                out_samples[idx + 1] *= g

    _write_ieee_float32_wav(out_path, out_samples)

    stats = measure_ebur128(out_path)
    bgm_lufs = stats["integrated_lufs"]
    if stats.get("is_silence") or bgm_lufs is None or bgm_lufs < -65.0:
        gain_db = 0.0
    else:
        gain_db = max(-30.0, min(18.0, t_lufs - bgm_lufs))
    return out_path, round(gain_db, 2)


def _resolve_segment_gain_db(seg: Mapping[str, Any], auto_lufs_gain_db: float, *, seg_prefix: str = "bgm_segments") -> float:
    """解析单个 BGM 段落的增益（v2 显式 volume_db 优先，否则沿用 target_lufs 响度标定）。"""
    if seg.get("volume_db") is not None:
        return _safe_finite_float(seg["volume_db"], -20.0, field=f"{seg_prefix}.volume_db", min_val=-80.0, max_val=24.0)
    if seg.get("target_lufs") is not None:
        return float(auto_lufs_gain_db)
    if seg.get("gain_db") is not None:
        return _safe_finite_float(seg["gain_db"], -20.0, field=f"{seg_prefix}.gain_db", min_val=-80.0, max_val=24.0)
    if seg.get("base_volume_db") is not None:
        return _safe_finite_float(seg["base_volume_db"], -20.0, field=f"{seg_prefix}.base_volume_db", min_val=-80.0, max_val=24.0)
    return float(auto_lufs_gain_db)


def prepare_bgm_segments_bed(
    bgm_segments: Sequence[Mapping[str, Any]],
    total_duration_ms: int,
    out_wav_path: str | Path,
    *,
    work_dir: str | Path | None = None,
    outro_fade_sec: float = 1.2,
    window_start_ms: int = 0,
    window_duration_ms: int | None = None,
) -> Path | None:
    """将多段分幕 `bgm_segments[]` 精确裁切、循环、淡入淡出并叠加为单条 float32 `bgm_bed.wav`。

    - 全程保持 IEEE float32 (`pcm_f32le`)，两段强音重叠区绝不在母带限幅前硬削波；
    - 支持 `window_start_ms` / `window_duration_ms`，供 `preview-5s` 精确复用正式多段相位与淡变。
    """
    ffmpeg = _require_tool("ffmpeg")
    out_path = Path(out_wav_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    seg_dir = Path(work_dir) if work_dir is not None else out_path.parent
    seg_dir.mkdir(parents=True, exist_ok=True)

    full_dur_ms = _safe_int(total_duration_ms, 200, field="total_duration_ms", min_val=1)
    outro_s = _safe_finite_float(outro_fade_sec, 1.2, field="outro_fade_sec", min_val=0.0, max_val=60.0)
    win_start = _safe_int(window_start_ms, 0, field="window_start_ms", min_val=0)
    win_dur = full_dur_ms if window_duration_ms is None else _safe_int(window_duration_ms, full_dur_ms, field="window_duration_ms", min_val=1)
    win_end = win_start + win_dur

    rendered_segments: list[tuple[Path, int, float]] = []
    for idx, seg in enumerate(bgm_segments):
        sp = f"bgm_segments[{idx}]"
        if not isinstance(seg, Mapping):
            raise ValueError(f"{sp} 必须为对象 (dict)")
        raw_path = seg.get("track_path")
        if raw_path is None:
            continue
        if not isinstance(raw_path, str):
            raise ValueError(f"{sp}.track_path 必须为字符串")
        if not raw_path.strip():
            continue
        track = Path(raw_path)
        if not track.is_file():
            continue

        start_ms = _safe_int(seg.get("start_ms"), 0, field=f"{sp}.start_ms", min_val=0)
        raw_end = seg.get("end_ms")
        if raw_end is None:
            end_ms = full_dur_ms
        else:
            parsed_end = _safe_int(raw_end, full_dur_ms, field=f"{sp}.end_ms", min_val=1)
            if parsed_end <= start_ms:
                raise ValueError(f"{sp}.end_ms ({parsed_end}) 必须大于 start_ms ({start_ms})")
            end_ms = min(full_dur_ms, parsed_end)

        # 校验段内全部数值字段（即使当前窗口未命中也提前发现非法参数）
        seg_loop = _safe_bool(seg.get("loop"), True, field=f"{sp}.loop")
        seg_fade_in = _safe_int(seg.get("fade_in_ms"), 800, field=f"{sp}.fade_in_ms", min_val=0)
        seg_fade_out = _safe_int(seg.get("fade_out_ms"), 1600, field=f"{sp}.fade_out_ms", min_val=0)
        seg_offset = _safe_int(seg.get("offset_ms"), 0, field=f"{sp}.offset_ms", min_val=0)
        target_lufs = _safe_finite_float(
            seg.get("target_lufs"),
            -32.0,
            field=f"{sp}.target_lufs",
            min_val=-60.0,
            max_val=-3.0,
        )
        # 先预检增益字段合法性
        _resolve_segment_gain_db(seg, 0.0, seg_prefix=sp)

        if start_ms >= full_dur_ms or end_ms <= start_ms:
            continue

        # 计算与输出窗口的交集 [ov_s, ov_e)
        ov_s = max(win_start, start_ms)
        ov_e = min(win_end, end_ms)
        if ov_e <= ov_s:
            continue

        seg_dur_ms = end_ms - start_ms
        seg_wav = seg_dir / f"bgm_seg_{idx:02d}.wav"
        seg_path, auto_gain_db = prepare_bgm_bed(
            track,
            seg_dur_ms,
            seg_wav,
            loop=seg_loop,
            target_lufs=target_lufs,
            fade_in_ms=seg_fade_in,
            fade_out_ms=seg_fade_out,
            offset_ms=seg_offset,
            window_start_ms=ov_s - start_ms,
            window_end_ms=ov_e - start_ms,
        )
        gain_db = _resolve_segment_gain_db(seg, auto_gain_db, seg_prefix=sp)
        rendered_segments.append((seg_path, ov_s - win_start, gain_db))

    if not rendered_segments:
        return None

    out_total_s = max(0.05, win_dur / 1000.0)
    inputs: list[str] = []
    filter_parts: list[str] = []
    labels: list[str] = []

    for idx, (seg_path, local_start_ms, gain_db) in enumerate(rendered_segments):
        inputs.extend(["-i", str(seg_path)])
        chain = [
            f"aresample={SAMPLE_RATE}:first_pts=0",
            "aformat=sample_fmts=fltp:channel_layouts=stereo",
            f"volume={gain_db:.2f}dB",
        ]
        if local_start_ms > 0:
            chain.append(f"adelay={local_start_ms}|{local_start_ms}")
        chain.extend(
            [
                f"apad=whole_dur={out_total_s:.6f}",
                f"atrim=0:{out_total_s:.6f}",
                "asetpts=PTS-STARTPTS",
            ]
        )
        lbl = f"bs{idx}"
        filter_parts.append(f"[{idx}:a]{','.join(chain)}[{lbl}]")
        labels.append(f"[{lbl}]")

    if len(labels) == 1:
        cur = "bs0"
    else:
        filter_parts.append(f"{''.join(labels)}amix=inputs={len(labels)}:normalize=0:duration=first[bmix]")
        cur = "bmix"

    # 尾端 outro_fade_sec 精确映射到当前输出窗口
    if outro_s > 0.01:
        full_total_s = full_dur_ms / 1000.0
        fade_d = min(outro_s, full_total_s)
        abs_fade_st = max(0.0, full_total_s - fade_d)
        win_s_sec = win_start / 1000.0
        win_e_sec = win_end / 1000.0
        if win_e_sec > abs_fade_st:
            if abs_fade_st >= win_s_sec:
                local_st = abs_fade_st - win_s_sec
                filter_parts.append(f"[{cur}]afade=t=out:st={local_st:.6f}:d={fade_d:.6f}[bout]")
                cur = "bout"
            else:
                # 窗口起点已落入淡出坡道内：逐样本精确线性衰减，与正式渲染完全一致
                expr = f"max(0,({full_total_s:.6f}-(t+{win_s_sec:.6f}))/{fade_d:.6f})"
                filter_parts.append(f"[{cur}]aeval=exprs='val(0)*({expr})|val(1)*({expr})':c=stereo[bout]")
                cur = "bout"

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
            f"[{cur}]",
            "-ar",
            str(SAMPLE_RATE),
            "-ac",
            str(CHANNELS),
            "-c:a",
            "pcm_f32le",
            str(out_path),
        ],
        check=True,
        capture_output=True,
    )
    return out_path


def _build_dry_window_filters(
    dry_windows: Sequence[Mapping[str, Any]],
    total_duration_ms: int,
) -> list[str]:
    """为 `dry_windows[]` 生成逐样本精确 `aeval` 静音包络滤镜链（杜绝 `volume=eval=frame` 短窗漏音）。

    在 `[start_ms, end_ms]` 全窗内严格将 BGM 压至 0.0，窗外两侧按 `fade_ms` 平滑过渡。
    """
    gain_terms: list[str] = []
    for idx, win in enumerate(dry_windows):
        wp = f"dry_windows[{idx}]"
        if not isinstance(win, Mapping):
            raise ValueError(f"{wp} 必须为对象 (dict)")
        s_ms = _safe_int(win.get("start_ms"), 0, field=f"{wp}.start_ms", min_val=0)
        e_ms_raw = _safe_int(win.get("end_ms"), 0, field=f"{wp}.end_ms", min_val=0)
        if e_ms_raw <= s_ms:
            continue
        e_ms = min(total_duration_ms, e_ms_raw)
        if e_ms <= s_ms:
            continue
        fade_ms = _safe_int(win.get("fade_ms"), 200, field=f"{wp}.fade_ms", min_val=0)
        s = s_ms / 1000.0
        e = e_ms / 1000.0
        f = fade_ms / 1000.0

        if f <= 0.001:
            expr = f"if(between(t,{s:.6f},{e:.6f}),0,1)"
        else:
            s_in = max(0.0, s - f)
            e_out = e + f
            ramp_in_dur = s - s_in
            if ramp_in_dur > 0.001:
                expr = (
                    f"if(between(t,{s:.6f},{e:.6f}),0,"
                    f"if(between(t,{s_in:.6f},{s:.6f}),({s:.6f}-t)/{ramp_in_dur:.6f},"
                    f"if(between(t,{e:.6f},{e_out:.6f}),(t-{e:.6f})/{f:.6f},1)))"
                )
            else:
                expr = (
                    f"if(between(t,{s:.6f},{e:.6f}),0,"
                    f"if(between(t,{e:.6f},{e_out:.6f}),(t-{e:.6f})/{f:.6f},1))"
                )
        gain_terms.append(f"({expr})")

    if not gain_terms:
        return []
    combined = "*".join(gain_terms)
    return [f"aeval=exprs='val(0)*({combined})|val(1)*({combined})':c=stereo"]


def _build_macro_swell_filters(
    speech_gaps_ms: Sequence[tuple[int, int]],
    *,
    swell_db: float = DEFAULT_MACRO_SWELL_DB,
) -> list[str]:
    """为 `macro_swell` 生成逐样本平滑的反抽吸宏观推乐包络滤镜链（仅在长静音空窗平缓抬升 `+3~+4 dB` 后回落）。"""
    swell_lin = 10.0 ** (float(swell_db) / 20.0)
    delta = swell_lin - 1.0
    if abs(delta) < 1e-4:
        return []

    gain_terms: list[str] = []
    for gs_ms, ge_ms in speech_gaps_ms:
        if ge_ms <= gs_ms:
            continue
        gs = gs_ms / 1000.0
        ge = ge_ms / 1000.0
        dur = ge - gs
        ramp = min(0.45, dur * 0.25)
        if ramp <= 0.01:
            expr = f"if(between(t,{gs:.6f},{ge:.6f}),{swell_lin:.6f},1)"
        else:
            g1 = gs + ramp
            g2 = ge - ramp
            expr = (
                f"if(between(t,{g1:.6f},{g2:.6f}),{swell_lin:.6f},"
                f"if(between(t,{gs:.6f},{g1:.6f}),1+{delta:.6f}*(t-{gs:.6f})/{ramp:.6f},"
                f"if(between(t,{g2:.6f},{ge:.6f}),1+{delta:.6f}*({ge:.6f}-t)/{ramp:.6f},1)))"
            )
        gain_terms.append(f"({expr})")

    if not gain_terms:
        return []
    combined = "*".join(gain_terms)
    return [f"aeval=exprs='val(0)*({combined})|val(1)*({combined})':c=stereo"]


def _run_master_mix_pass(
    *,
    ffmpeg: str,
    voice_path: Path,
    sfx_bus_path: Path,
    bgm_bed_path: Path | None,
    bgm_gain_db: float,
    gain_mode: str,
    sidechain_cfg: Mapping[str, Any],
    dry_window_filters: Sequence[str],
    macro_swell_filters: Sequence[str],
    limiter_linear: float,
    post_limiter_gain_db: float,
    extra_master_gain_db: float,
    total_duration_ms: int,
    out_audio_path: Path,
    use_aac_at: bool,
) -> None:
    inputs = ["-i", str(voice_path)]
    filter_parts: list[str] = []
    total_s = max(0.05, total_duration_ms / 1000.0)
    voice_norm = (
        f"[0:a]aresample={SAMPLE_RATE}:async=1:first_pts=0,"
        f"aformat=sample_fmts=fltp:channel_layouts=stereo,"
        f"apad=whole_dur={total_s:.6f},atrim=0:{total_s:.6f},asetpts=PTS-STARTPTS"
    )
    sfx_norm = (
        f"aresample={SAMPLE_RATE}:first_pts=0,"
        f"aformat=sample_fmts=fltp:channel_layouts=stereo,"
        f"apad=whole_dur={total_s:.6f},atrim=0:{total_s:.6f},asetpts=PTS-STARTPTS"
    )

    if bgm_bed_path is not None:
        inputs.extend(["-i", str(bgm_bed_path), "-i", str(sfx_bus_path)])

        if gain_mode == "sidechain":
            thr_db = _safe_finite_float(
                sidechain_cfg.get("threshold_db"),
                -34.0,
                field="sidechain_ducking.threshold_db",
                min_val=-60.0,
                max_val=0.0,
            )
            thr_lin = max(0.001, min(1.0, 10.0 ** (thr_db / 20.0)))
            ratio = _safe_finite_float(
                sidechain_cfg.get("ratio"),
                2.5,
                field="sidechain_ducking.ratio",
                min_val=1.0,
                max_val=20.0,
            )
            attack_ms = _safe_finite_float(
                sidechain_cfg.get("attack_ms"),
                20.0,
                field="sidechain_ducking.attack_ms",
                min_val=0.1,
                max_val=2000.0,
            )
            release_ms = _safe_finite_float(
                sidechain_cfg.get("release_ms"),
                350.0,
                field="sidechain_ducking.release_ms",
                min_val=1.0,
                max_val=9000.0,
            )
            knee_db = _safe_finite_float(
                sidechain_cfg.get("knee_db"),
                4.0,
                field="sidechain_ducking.knee_db",
                min_val=1.0,
                max_val=8.0,
            )

            filter_parts.append(f"{voice_norm},asplit[v][sc]")
            if abs(bgm_gain_db) >= 0.01:
                filter_parts.append(f"[1:a]volume={bgm_gain_db:.2f}dB[b]")
                sc_bgm_in = "b"
            else:
                # 直连 [1:a] 避免在 sidechaincompress 链路插入冗余 acopy/anull（规避 FFmpeg 8.0.1 多路滤镜图随机死锁）
                sc_bgm_in = "1:a"
            filter_parts.append(
                f"[{sc_bgm_in}][sc]sidechaincompress=threshold={thr_lin:.4f}:ratio={ratio:.2f}"
                f":attack={attack_ms:.1f}:release={release_ms:.1f}:knee={knee_db:.1f}[bd0]"
            )
            bgm_cur = "bd0"
        else:
            # static 或 macro_swell：严禁启用 sidechaincompress
            filter_parts.append(f"{voice_norm}[v]")
            if abs(bgm_gain_db) >= 0.01:
                filter_parts.append(f"[1:a]volume={bgm_gain_db:.2f}dB[bd0]")
                bgm_cur = "bd0"
            else:
                bgm_cur = "1:a"

        post_bgm_filters: list[str] = []
        if gain_mode == "macro_swell":
            post_bgm_filters.extend(macro_swell_filters)
        # dry_windows 置于最后，确保任何 gain_mode 下干声窗内 BGM 逐样本严格归零
        post_bgm_filters.extend(dry_window_filters)

        if post_bgm_filters:
            filter_parts.append(f"[{bgm_cur}]{','.join(post_bgm_filters)}[bd]")
            bgm_mix_in = "bd"
        else:
            bgm_mix_in = bgm_cur

        filter_parts.append(f"[2:a]{sfx_norm}[sfx]")
        mix_inputs = f"[v][{bgm_mix_in}][sfx]amix=inputs=3:normalize=0:duration=first"
    else:
        inputs.extend(["-i", str(sfx_bus_path)])
        filter_parts.append(f"{voice_norm}[v]")
        filter_parts.append(f"[1:a]{sfx_norm}[sfx]")
        mix_inputs = "[v][sfx]amix=inputs=2:normalize=0:duration=first"

    clamped_limit = max(LIMITER_MIN_LINEAR, min(1.0, float(limiter_linear)))
    master_chain = [mix_inputs]
    if abs(extra_master_gain_db) >= 0.05:
        master_chain.append(f"volume={extra_master_gain_db:.2f}dB")
    master_chain.append(f"alimiter=limit={clamped_limit:.6f}:attack=2:release=50:level=disabled:latency=1")
    if abs(post_limiter_gain_db) >= 0.01:
        master_chain.append(f"volume={post_limiter_gain_db:.2f}dB")
    master_chain.extend([f"atrim=0:{total_s:.6f}", "asetpts=PTS-STARTPTS"])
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
    target_duration_ms: int | None = None,
    bgm_window_start_ms: int = 0,
    bgm_full_duration_ms: int | None = None,
) -> dict[str, Any]:
    """执行完整多轨母带混音（支持 `sfx_plan/v2` 并自动上转 `v1`）+ 混后 ebur128 强制复测。"""
    ffmpeg = _require_tool("ffmpeg")
    voice = Path(voice_path)
    out_path = Path(out_audio_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(work_dir) if work_dir is not None else out_path.parent / "_mix_work"
    tmp_dir.mkdir(parents=True, exist_ok=True)

    voice_duration_ms = probe_duration_ms(voice)
    if target_duration_ms is not None:
        total_duration_ms = _safe_int(target_duration_ms, voice_duration_ms, field="target_duration_ms", min_val=1)
    else:
        total_duration_ms = voice_duration_ms
    if total_duration_ms <= 0:
        raise ValueError(f"无法读取主轨人声时长或时长为 0: {voice}")

    # 0. 自动将 v1 无损上转为 v2（对 v2 幂等）
    plan_v2 = normalize_sfx_plan(sfx_plan)
    gain_mode = str(plan_v2.get("gain_mode") or "static")
    if gain_mode not in VALID_GAIN_MODES:
        raise ValueError(f"不支持的 gain_mode: {gain_mode!r}，允许 {sorted(VALID_GAIN_MODES)}")

    # 1. 纯 Python 预混单条 float32 sfx_bus.wav
    sfx_bus_path = render_sfx_bus(plan_v2, total_duration_ms, tmp_dir / "sfx_bus.wav")

    # 2. 多段分幕 float32 BGM 预处理（bgm_segments[] 为空时优雅跳过）
    bgm_segments = plan_v2.get("bgm_segments") or []
    outro_fade_sec = _safe_finite_float(
        plan_v2.get("outro_fade_sec"),
        1.2,
        field="outro_fade_sec",
        min_val=0.0,
        max_val=60.0,
    )
    bgm_total_ms = (
        _safe_int(bgm_full_duration_ms, total_duration_ms, field="bgm_full_duration_ms", min_val=1)
        if bgm_full_duration_ms is not None
        else total_duration_ms
    )
    bgm_bed_path = prepare_bgm_segments_bed(
        bgm_segments,
        bgm_total_ms,
        tmp_dir / "bgm_bed.wav",
        work_dir=tmp_dir,
        outro_fade_sec=outro_fade_sec,
        window_start_ms=bgm_window_start_ms,
        window_duration_ms=total_duration_ms if bgm_full_duration_ms is not None else None,
    )

    # 3. 逐样本干声窗 dry_windows[] 与 macro_swell 宏观推乐包络
    dry_windows = plan_v2.get("dry_windows") or []
    dry_window_filters = _build_dry_window_filters(dry_windows, total_duration_ms)

    macro_swell_filters: list[str] = []
    speech_gaps_used: list[list[int]] = []
    if gain_mode == "macro_swell" and bgm_bed_path is not None:
        ms_cfg = plan_v2.get("macro_swell") if isinstance(plan_v2.get("macro_swell"), Mapping) else {}
        min_gap_ms = _safe_int(
            ms_cfg.get("min_gap_ms", plan_v2.get("macro_swell_min_gap_ms")),
            DEFAULT_MACRO_SWELL_MIN_GAP_MS,
            field="macro_swell.min_gap_ms",
            min_val=200,
        )
        swell_db = _safe_finite_float(
            ms_cfg.get("swell_db", plan_v2.get("macro_swell_db")),
            DEFAULT_MACRO_SWELL_DB,
            field="macro_swell.swell_db",
            min_val=-12.0,
            max_val=12.0,
        )
        if plan_v2.get("speech_gaps_ms") is not None:
            gaps = _parse_speech_gaps_ms(
                plan_v2.get("speech_gaps_ms"),
                min_gap_ms=min_gap_ms,
                total_duration_ms=total_duration_ms,
            )
        else:
            gaps = detect_speech_gaps_ms(
                voice,
                min_gap_ms=min_gap_ms,
                total_duration_ms=total_duration_ms,
            )
        speech_gaps_used = [[s, e] for s, e in gaps]
        macro_swell_filters = _build_macro_swell_filters(gaps, swell_db=swell_db)

    # 4. 响度目标与广播级硬限幅参数（自动兼顾 v1 -3.0 dBTP、v2 -1.0 dBTP 及极低真峰值目标如 -30 dBTP）
    limits = plan_v2.get("master_limits") if isinstance(plan_v2.get("master_limits"), Mapping) else {}
    default_lufs = _safe_finite_float(limits.get("target_lufs"), -16.0, field="master_limits.target_lufs", min_val=-40.0, max_val=-6.0)
    target_lufs = _safe_finite_float(plan_v2.get("target_lufs"), default_lufs, field="target_lufs", min_val=-40.0, max_val=-6.0)
    max_lufs = target_lufs + 0.5

    default_tp = _safe_finite_float(limits.get("max_true_peak_dbtp"), -1.0, field="master_limits.max_true_peak_dbtp", min_val=-60.0, max_val=-0.5)
    max_tp = _safe_finite_float(plan_v2.get("true_peak_dbtp"), default_tp, field="true_peak_dbtp", min_val=-60.0, max_val=-0.5)

    use_aac_at = _has_aac_at_encoder(ffmpeg)
    is_wav = out_path.suffix.lower() == ".wav"
    # alimiter 仅控制样点峰值；AAC 编码及下游片尾 afade 二次 AAC 192k 封装均可能引入 0.4~0.8 dB 采样间真峰抬升，
    # 因而非 WAV 母带预留更充裕的限幅安全余量，并保留下游再封装安全护栏。
    aac_headroom = 0.75 if use_aac_at else 0.85
    if limits.get("pre_encode_limiter_dbtp") is not None:
        pre_lim = _safe_finite_float(
            limits.get("pre_encode_limiter_dbtp"),
            max_tp - (0.2 if is_wav else aac_headroom),
            field="master_limits.pre_encode_limiter_dbtp",
            min_val=-60.0,
            max_val=-0.5,
        )
        base_lim_dbtp = min(pre_lim, max_tp - (0.15 if is_wav else aac_headroom))
    else:
        headroom = 0.2 if is_wav else aac_headroom
        base_lim_dbtp = max_tp - headroom

    if not is_wav and not use_aac_at:
        effective_lim_dbtp = min(base_lim_dbtp, max_tp - 0.85)
    else:
        effective_lim_dbtp = base_lim_dbtp

    bgm_cfg = plan_v2.get("bgm") if isinstance(plan_v2.get("bgm"), Mapping) else {}
    sidechain_cfg = bgm_cfg.get("sidechain_ducking") if isinstance(bgm_cfg.get("sidechain_ducking"), Mapping) else {}

    # 5. 混音 + 强制 ebur128 复测（支持带上下限的双向响度修正 + 真峰值严格闭环回退）
    extra_gain_db = 0.0
    retries = 0
    stats: dict[str, Any] = {}
    max_attempts = 5
    effective_min_lufs = min(target_lufs - 1.0, max_tp - 3.5)
    tp_safe_ceiling = max_tp if is_wav else (max_tp - 0.25)
    audibility_warnings: list[str] = []

    for attempt in range(max_attempts):
        # 低于 alimiter 0.0625 下限的极低真峰值目标（如 -30 dBTP）拆分为可达限幅 + 限幅后衰减
        limiter_db = max(effective_lim_dbtp, LIMITER_FLOOR_DB)
        post_limiter_gain_db = effective_lim_dbtp - limiter_db
        limiter_linear = max(LIMITER_MIN_LINEAR, min(1.0, 10.0 ** (limiter_db / 20.0)))

        _run_master_mix_pass(
            ffmpeg=ffmpeg,
            voice_path=voice,
            sfx_bus_path=sfx_bus_path,
            bgm_bed_path=bgm_bed_path,
            bgm_gain_db=0.0,
            gain_mode=gain_mode,
            sidechain_cfg=sidechain_cfg,
            dry_window_filters=dry_window_filters,
            macro_swell_filters=macro_swell_filters,
            limiter_linear=limiter_linear,
            post_limiter_gain_db=post_limiter_gain_db,
            extra_master_gain_db=extra_gain_db,
            total_duration_ms=total_duration_ms,
            out_audio_path=out_path,
            use_aac_at=use_aac_at,
        )
        stats = measure_ebur128(out_path)
        if stats.get("is_silence"):
            break

        lufs = float(stats["integrated_lufs"])
        tp = float(stats["true_peak_dbtp"])
        ceilings_ok = lufs <= max_lufs and tp <= tp_safe_ceiling
        hard_ceilings_ok = lufs <= max_lufs and tp <= max_tp
        # alimiter 已在前置硬保护样点峰值，短片带震撼 SFX 时仍允许向上收敛综合响度至目标区间
        too_quiet = lufs < effective_min_lufs and extra_gain_db < (MAX_MASTER_BOOST_DB - 0.1)

        if ceilings_ok and not too_quiet:
            break

        if attempt < max_attempts - 1:
            if not ceilings_ok:
                delta_lufs = (target_lufs - 0.2 - lufs) if lufs > max_lufs else 0.0
                delta_tp = (tp_safe_ceiling - 0.25 - tp) if tp > tp_safe_ceiling else 0.0
                if lufs > max_lufs:
                    extra_gain_db = max(MAX_MASTER_CUT_DB, extra_gain_db + min(delta_lufs, delta_tp) - 0.15)
                elif tp > tp_safe_ceiling and lufs >= effective_min_lufs:
                    extra_gain_db = max(MAX_MASTER_CUT_DB, extra_gain_db + delta_tp - 0.1)
                if tp > tp_safe_ceiling:
                    effective_lim_dbtp -= max(0.3, tp - tp_safe_ceiling + 0.2)
            else:
                # 有界向上响度修正（如 -35 LUFS 轻声口播平滑拉升至目标响度，受 MAX_MASTER_BOOST_DB 与真峰限幅双重保护）
                delta_up = min((target_lufs - 0.2) - lufs, MAX_MASTER_BOOST_DB - extra_gain_db)
                extra_gain_db = min(MAX_MASTER_BOOST_DB, extra_gain_db + delta_up)
            retries += 1
        else:
            if not hard_ceilings_ok:
                raise AudioQCFailedError(
                    f"混后 ebur128 复测不通过: I={lufs:.2f} LUFS (上限 {max_lufs}), "
                    f"True Peak={tp:.2f} dBTP (上限 {max_tp})"
                )
            if lufs < effective_min_lufs:
                audibility_warnings.append(
                    f"综合响度 {lufs:.2f} LUFS 低于目标下限 {effective_min_lufs:.2f} LUFS（已达安全增益上限）"
                )
            break

    is_silence = bool(stats.get("is_silence", False))
    if is_silence:
        measured_lufs: float | None = None
        measured_tp: float | None = None
        clipped_events = 0
        verification_status = "verified_silence"
        audibility_warnings.append("整片音频为可验证全静音")
    else:
        measured_lufs = round(float(stats["integrated_lufs"]), 2)
        measured_tp = round(float(stats["true_peak_dbtp"]), 2)
        clipped_events = _measure_clipped_events(out_path)
        verification_status = "verified"

    return {
        "ok": True,
        "output_path": str(out_path),
        "sfx_bus_path": str(sfx_bus_path),
        "bgm_bed_path": str(bgm_bed_path) if bgm_bed_path else None,
        "gain_mode": gain_mode,
        "bgm_segment_count": len(bgm_segments),
        "dry_window_count": len(dry_windows),
        "macro_swell_gaps_ms": speech_gaps_used,
        "outro_fade_sec": outro_fade_sec,
        "encoder": "pcm_s16le" if is_wav else ("aac_at" if use_aac_at else "aac"),
        "retries": retries,
        "is_silence": is_silence,
        "measured_lufs": measured_lufs,
        "measured_tp_dbtp": measured_tp,
        "post_mix_verification": {
            "verified": True,
            "status": verification_status,
            "is_silence": is_silence,
            "measured_lufs": measured_lufs,
            "measured_true_peak_dbtp": measured_tp,
            "clipped_events": clipped_events,
            "phone_audibility_warnings": audibility_warnings,
        },
    }


def render_preview_5s(
    voice_path: str | Path,
    bgm_path: str | Path | None,
    out_audio_path: str | Path,
    *,
    start_ms: int = 0,
    duration_ms: int = 5000,
    gain_mode: str = "static",
    bgm_volume_db: float = -18.0,
    target_lufs: float = -16.0,
    true_peak_dbtp: float = -1.0,
    outro_fade_sec: float = 1.2,
    dry_windows: Sequence[Mapping[str, Any]] | None = None,
    bgm_segments: Sequence[Mapping[str, Any]] | None = None,
    no_bgm: bool = False,
    bgm_mode: str | None = None,
    sidechain: Mapping[str, Any] | None = None,
    macro_swell: Mapping[str, Any] | None = None,
    work_dir: str | Path | None = None,
) -> dict[str, Any]:
    """截取指定窗口（默认 5.0 秒）口播与正式多段 BGM 时间轴，精确对齐分段/循环相位/淡变与干声窗产出试听音频。"""
    ffmpeg = _require_tool("ffmpeg")
    if gain_mode not in VALID_GAIN_MODES:
        raise ValueError(f"不支持的 gain_mode: {gain_mode!r}，允许 {sorted(VALID_GAIN_MODES)}")

    voice = Path(voice_path)
    out_path = Path(out_audio_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(work_dir) if work_dir is not None else out_path.parent / "_preview_work"
    tmp_dir.mkdir(parents=True, exist_ok=True)

    full_dur_ms = probe_duration_ms(voice)
    if full_dur_ms <= 0:
        raise ValueError(f"无法读取试听人声时长或时长为 0: {voice}")

    req_start = _safe_int(start_ms, 0, field="start_ms", min_val=0)
    req_dur = _safe_int(duration_ms, 5000, field="duration_ms", min_val=200)
    if req_start >= full_dur_ms:
        req_start = max(0, full_dur_ms - min(full_dur_ms, max(500, req_dur)))
    actual_dur_ms = max(200, min(req_dur, full_dur_ms - req_start))

    bgm_vol = _safe_finite_float(bgm_volume_db, -18.0, field="bgm_volume_db", min_val=-80.0, max_val=12.0)
    t_lufs = _safe_finite_float(target_lufs, -16.0, field="target_lufs", min_val=-40.0, max_val=-6.0)
    tp_dbtp = _safe_finite_float(true_peak_dbtp, -1.0, field="true_peak_dbtp", min_val=-60.0, max_val=-0.5)
    outro_s = _safe_finite_float(outro_fade_sec, 1.2, field="outro_fade_sec", min_val=0.0, max_val=60.0)

    # 1. 截取真实口播窗口（保持 float32 避免二次 16-bit 量化削波）
    voice_clip_wav = tmp_dir / "preview_voice.wav"
    subprocess.run(
        [
            ffmpeg,
            "-y",
            "-v",
            "error",
            "-ss",
            f"{req_start / 1000.0:.6f}",
            "-t",
            f"{actual_dur_ms / 1000.0:.6f}",
            "-i",
            str(voice),
            "-vn",
            "-ar",
            str(SAMPLE_RATE),
            "-ac",
            str(CHANNELS),
            "-c:a",
            "pcm_f32le",
            str(voice_clip_wav),
        ],
        check=True,
        capture_output=True,
    )

    # 2. 按正式多段 BGM 计划解析曲段（支持多幕 bgm_segments、非零窗口循环相位对齐与显式 no_bgm；
    #    bgm_segments 为空数组时若提供了有效单曲 bgm_path 则按单曲混入，杜绝单曲试听退化为纯人声）
    disable_music = bool(no_bgm) or (isinstance(bgm_mode, str) and bgm_mode.strip().lower() == "none")
    resolved_segments: list[dict[str, Any]] = []
    if not disable_music:
        has_explicit_segments = (
            isinstance(bgm_segments, Sequence)
            and not isinstance(bgm_segments, (str, bytes))
            and len(bgm_segments) > 0
        )
        if has_explicit_segments:
            for idx, seg in enumerate(bgm_segments, start=1):
                if not isinstance(seg, Mapping):
                    continue
                tp = seg.get("track_path")
                if not isinstance(tp, str) or not tp.strip() or not Path(tp).is_file():
                    continue
                item = copy.deepcopy(dict(seg))
                item.setdefault("segment_id", f"preview_bgm_{idx:02d}")
                item["start_ms"] = max(0, int(item.get("start_ms", 0)))
                if item.get("end_ms") is not None:
                    item["end_ms"] = int(item["end_ms"])
                item.setdefault("fade_in_ms", 800)
                item.setdefault("fade_out_ms", 1600)
                if item.get("volume_db") is None and item.get("target_lufs") is None and item.get("gain_db") is None and item.get("base_volume_db") is None:
                    item["volume_db"] = bgm_vol
                resolved_segments.append(item)
        elif bgm_path and Path(bgm_path).is_file():
            resolved_segments.append(
                {
                    "segment_id": "preview_bgm_01",
                    "start_ms": 0,
                    "end_ms": full_dur_ms,
                    "track_path": str(Path(bgm_path)),
                    "volume_db": bgm_vol,
                    "fade_in_ms": min(800, full_dur_ms // 4),
                    "fade_out_ms": min(1600, full_dur_ms // 3),
                    "loop": True,
                }
            )

    shifted_dry_windows: list[dict[str, Any]] = []
    for win in dry_windows or []:
        if not isinstance(win, Mapping):
            continue
        ws = _safe_int(win.get("start_ms"), 0, field="dry_windows.start_ms", min_val=0) - req_start
        we = _safe_int(win.get("end_ms"), 0, field="dry_windows.end_ms", min_val=0) - req_start
        ws_clamped = max(0, ws)
        we_clamped = min(actual_dur_ms, we)
        if we_clamped > ws_clamped:
            shifted_dry_windows.append(
                {
                    "start_ms": ws_clamped,
                    "end_ms": we_clamped,
                    "fade_ms": _safe_int(win.get("fade_ms"), 150, field="dry_windows.fade_ms", min_val=0),
                }
            )

    preview_plan: dict[str, Any] = {
        "schema": "talkcut.sfx_plan/v2",
        "schema_version": "talkcut.sfx_plan/v2",
        "gain_mode": gain_mode,
        "bgm_segments": resolved_segments,
        "dry_windows": shifted_dry_windows,
        "events": [],
        "target_lufs": t_lufs,
        "true_peak_dbtp": tp_dbtp,
        "outro_fade_sec": outro_s,
    }
    if isinstance(sidechain, Mapping) and sidechain:
        preview_plan["bgm"] = {"sidechain_ducking": dict(sidechain)}
    if isinstance(macro_swell, Mapping) and macro_swell:
        preview_plan["macro_swell"] = dict(macro_swell)

    mix_res = mix_audio_master(
        voice_clip_wav,
        preview_plan,
        out_path,
        work_dir=tmp_dir,
        target_duration_ms=actual_dur_ms,
        bgm_window_start_ms=req_start,
        bgm_full_duration_ms=full_dur_ms,
    )
    out_dur_ms = probe_duration_ms(out_path)
    return {
        "ok": True,
        "output_path": str(out_path),
        "start_ms": req_start,
        "duration_ms": out_dur_ms,
        "requested_duration_ms": actual_dur_ms,
        "gain_mode": gain_mode,
        "bgm_volume_db": bgm_vol,
        "bgm_segment_count": len(resolved_segments),
        "is_silence": mix_res["is_silence"],
        "measured_lufs": mix_res["measured_lufs"],
        "measured_tp_dbtp": mix_res["measured_tp_dbtp"],
        "post_mix_verification": copy.deepcopy(mix_res["post_mix_verification"]),
    }
