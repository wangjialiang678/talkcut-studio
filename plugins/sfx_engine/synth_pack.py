"""原创 CC0 核心拟音合成器与资产预处理管线（纯 Python stdlib，零第三方依赖）。

生成 12 枚 48kHz 立体声 16-bit PCM 核心拟音 WAV（总大小 <= 720KB），
自动执行裁头静音、尾部淡出、峰值归一至 -0.5 dBFS、精确峰点 t_hit_ms
与有效尾音 effective_tail_ms 测算，并产出 assets/manifest.json。
"""

from __future__ import annotations

import array
import hashlib
import json
import math
import random
import wave
from pathlib import Path
from typing import Any

SAMPLE_RATE = 48000
CHANNELS = 2
SAMPLE_WIDTH = 2  # 16-bit signed PCM
TARGET_PEAK_DBFS = -0.5
TARGET_PEAK_LINEAR = 10.0 ** (TARGET_PEAK_DBFS / 20.0)
MAX_TOTAL_BYTES = 720 * 1024  # 720 KB 硬上限

CORE_SFX_IDS: tuple[str, ...] = (
    "whoosh_soft",
    "whoosh_fast",
    "pop_soft",
    "pop_bright",
    "stamp_thud",
    "impact_sub",
    "ding_warm",
    "typewriter_tick",
    "riser_short",
    "camera_shutter",
    "page_flip",
    "chapter_chime",
)

# 每个音效的标称配置（供 planner.py 默认增益与场景绑定参考）
CORE_SFX_META: dict[str, dict[str, Any]] = {
    "whoosh_soft": {"default_gain_db": -19.0, "description": "轻柔气流感滑入", "transient": False},
    "whoosh_fast": {"default_gain_db": -18.0, "description": "短促疾风切换", "transient": False},
    "pop_soft": {"default_gain_db": -18.0, "description": "克制木质轻点", "transient": True},
    "pop_bright": {"default_gain_db": -18.0, "description": "清脆短促弹泡", "transient": True},
    "stamp_thud": {"default_gain_db": -12.0, "description": "扎实低频+中频盖章撞击", "transient": True},
    "impact_sub": {"default_gain_db": -13.0, "description": "深沉低频冲击+中频敲击体", "transient": True},
    "ding_warm": {"default_gain_db": -15.0, "description": "温暖清亮泛音提示", "transient": True},
    "typewriter_tick": {"default_gain_db": -24.0, "description": "机械微键轻嗒", "transient": True},
    "riser_short": {"default_gain_db": -18.0, "description": "轻柔气浪铺垫上升", "transient": False},
    "camera_shutter": {"default_gain_db": -16.0, "description": "干净机械双叶快门声", "transient": True},
    "page_flip": {"default_gain_db": -17.0, "description": "纸张柔和翻页划声", "transient": False},
    "chapter_chime": {"default_gain_db": -16.0, "description": "柔和章节双音金属轻钟", "transient": True},
}


# ============ 轻量二阶滤波器与基础 DSP 原语（纯 stdlib） ============


def _biquad_bandpass(samples: list[float], freq_hz: float, q: float, sr: int = SAMPLE_RATE) -> list[float]:
    """恒定 0dB 峰值增益二阶带通滤波器。"""
    f = max(30.0, min(sr * 0.45, freq_hz))
    w0 = 2.0 * math.pi * f / sr
    cos_w0 = math.cos(w0)
    alpha = math.sin(w0) / (2.0 * max(0.1, q))
    b0 = alpha
    b1 = 0.0
    b2 = -alpha
    a0 = 1.0 + alpha
    a1 = -2.0 * cos_w0
    a2 = 1.0 - alpha

    inv_a0 = 1.0 / a0
    b0 *= inv_a0
    b1 *= inv_a0
    b2 *= inv_a0
    a1 *= inv_a0
    a2 *= inv_a0

    out = [0.0] * len(samples)
    x1 = x2 = y1 = y2 = 0.0
    for i, x0 in enumerate(samples):
        y0 = b0 * x0 + b1 * x1 + b2 * x2 - a1 * y1 - a2 * y2
        out[i] = y0
        x2, x1 = x1, x0
        y2, y1 = y1, y0
    return out


def _sweep_bandpass_noise(
    n_samples: int,
    f_start: float,
    f_end: float,
    q: float,
    rng: random.Random,
    *,
    sr: int = SAMPLE_RATE,
) -> list[float]:
    """时变中心频率带通滤波噪声，适合气流 / 翻页 / 上升音效。"""
    out = [0.0] * n_samples
    x1 = x2 = y1 = y2 = 0.0
    # 每 32 样本更新一次滤波器系数，兼顾平滑与速度
    block = 32
    b0 = b1 = b2 = a1 = a2 = 0.0
    for i in range(n_samples):
        if i % block == 0:
            p = i / max(1, n_samples - 1)
            freq = f_start * ((f_end / max(1.0, f_start)) ** p)
            freq = max(40.0, min(sr * 0.45, freq))
            w0 = 2.0 * math.pi * freq / sr
            cos_w0 = math.cos(w0)
            alpha = math.sin(w0) / (2.0 * max(0.15, q))
            inv_a0 = 1.0 / (1.0 + alpha)
            b0 = alpha * inv_a0
            b1 = 0.0
            b2 = -alpha * inv_a0
            a1 = (-2.0 * cos_w0) * inv_a0
            a2 = (1.0 - alpha) * inv_a0
        x0 = rng.uniform(-1.0, 1.0)
        y0 = b0 * x0 + b1 * x1 + b2 * x2 - a1 * y1 - a2 * y2
        out[i] = y0
        x2, x1 = x1, x0
        y2, y1 = y1, y0
    return out


def _stereo_from_mono(mono: list[float], delay_samples: int = 0, pan: float = 0.0) -> tuple[list[float], list[float]]:
    """从单声道构造微立体声（可选 Haas 延迟与轻度声像偏移）。"""
    n = len(mono)
    gain_l = math.cos((pan + 1.0) * math.pi * 0.25)
    gain_r = math.sin((pan + 1.0) * math.pi * 0.25)
    left = [0.0] * n
    right = [0.0] * n
    for i in range(n):
        left[i] = mono[i] * gain_l
        j = i - delay_samples
        right[i] = (mono[j] if 0 <= j < n else 0.0) * gain_r
    return left, right


# ============ 12 枚原创 CC0 拟音合成配方 ============


def _synth_whoosh_soft() -> tuple[list[float], list[float]]:
    n = int(0.300 * SAMPLE_RATE)
    rng_l = random.Random(101)
    rng_r = random.Random(102)
    raw_l = _sweep_bandpass_noise(n, 280.0, 1450.0, 1.4, rng_l)
    raw_r = _sweep_bandpass_noise(n, 310.0, 1520.0, 1.4, rng_r)
    left, right = [0.0] * n, [0.0] * n
    peak_pos = 0.36
    for i in range(n):
        p = i / (n - 1)
        if p < peak_pos:
            env = math.sin((p / peak_pos) * math.pi * 0.5) ** 1.6
        else:
            env = math.cos(((p - peak_pos) / (1.0 - peak_pos)) * math.pi * 0.5) ** 2.1
        # 轻度左到右声像移动
        pan_l = 0.85 + 0.15 * (1.0 - p)
        pan_r = 0.85 + 0.15 * p
        t = i / SAMPLE_RATE
        air_tone = 0.12 * math.sin(2.0 * math.pi * (240.0 + 300.0 * p) * t)
        left[i] = (raw_l[i] + air_tone) * env * pan_l
        right[i] = (raw_r[i] + air_tone) * env * pan_r
    return left, right


def _synth_whoosh_fast() -> tuple[list[float], list[float]]:
    n = int(0.200 * SAMPLE_RATE)
    rng_l = random.Random(201)
    rng_r = random.Random(202)
    raw_l = _sweep_bandpass_noise(n, 420.0, 2600.0, 1.8, rng_l)
    raw_r = _sweep_bandpass_noise(n, 460.0, 2750.0, 1.8, rng_r)
    left, right = [0.0] * n, [0.0] * n
    peak_pos = 0.32
    for i in range(n):
        p = i / (n - 1)
        if p < peak_pos:
            env = (p / peak_pos) ** 1.3
        else:
            env = math.exp(-5.2 * (p - peak_pos))
        left[i] = raw_l[i] * env * (1.05 - 0.15 * p)
        right[i] = raw_r[i] * env * (0.90 + 0.15 * p)
    return left, right


def _synth_pop_soft() -> tuple[list[float], list[float]]:
    n = int(0.110 * SAMPLE_RATE)
    mono = [0.0] * n
    phase = 0.0
    for i in range(n):
        t = i / SAMPLE_RATE
        # 木质克制轻点：380Hz 快速滑落至 190Hz + 微弱 950Hz 敲击
        freq = 190.0 + 220.0 * math.exp(-t * 42.0)
        phase += 2.0 * math.pi * freq / SAMPLE_RATE
        env = (1.0 - math.exp(-t * 480.0)) * math.exp(-t * 34.0)
        wood_click = 0.25 * math.sin(2.0 * math.pi * 1050.0 * t) * math.exp(-t * 140.0)
        mono[i] = (math.sin(phase) + wood_click) * env
    return _stereo_from_mono(mono, delay_samples=6)


def _synth_pop_bright() -> tuple[list[float], list[float]]:
    n = int(0.130 * SAMPLE_RATE)
    mono = [0.0] * n
    phase = 0.0
    for i in range(n):
        t = i / SAMPLE_RATE
        # 清脆弹泡：从 460Hz 向上轻挑至 920Hz 再回落
        freq = 540.0 + 420.0 * math.exp(-((t - 0.014) / 0.018) ** 2)
        phase += 2.0 * math.pi * freq / SAMPLE_RATE
        env = (1.0 - math.exp(-t * 600.0)) * math.exp(-t * 30.0)
        overtone = 0.28 * math.sin(phase * 2.0) * math.exp(-t * 55.0)
        mono[i] = (math.sin(phase) + overtone) * env
    return _stereo_from_mono(mono, delay_samples=8)


def _synth_stamp_thud() -> tuple[list[float], list[float]]:
    n = int(0.340 * SAMPLE_RATE)
    rng = random.Random(501)
    noise = [rng.uniform(-1.0, 1.0) for _ in range(n)]
    mid_snap = _biquad_bandpass(noise, 1350.0, 1.2)
    mono = [0.0] * n
    phase_sub = 0.0
    phase_mid = 0.0
    for i in range(n):
        t = i / SAMPLE_RATE
        # 80Hz 扎实底盘 + 900-2200Hz 瞬态敲击体（确保手机外放 300-4000Hz 占比 >= 35%）
        f_sub = 58.0 + 95.0 * math.exp(-t * 28.0)
        f_mid = 920.0 + 980.0 * math.exp(-t * 65.0)
        phase_sub += 2.0 * math.pi * f_sub / SAMPLE_RATE
        phase_mid += 2.0 * math.pi * f_mid / SAMPLE_RATE
        env_sub = (1.0 - math.exp(-t * 500.0)) * math.exp(-t * 15.0)
        env_mid = (1.0 - math.exp(-t * 900.0)) * math.exp(-t * 16.0)
        env_snap = math.exp(-t * 28.0)
        body = 0.42 * math.sin(phase_sub) * env_sub
        punch = 0.78 * math.sin(phase_mid) * env_mid
        snap = 1.15 * mid_snap[i] * env_snap
        mono[i] = math.tanh((body + punch + snap) * 1.35)
    return _stereo_from_mono(mono, delay_samples=7)


def _synth_impact_sub() -> tuple[list[float], list[float]]:
    n = int(0.360 * SAMPLE_RATE)
    rng = random.Random(601)
    noise = [rng.uniform(-1.0, 1.0) for _ in range(n)]
    mid_body = _biquad_bandpass(noise, 1100.0, 1.0)
    mono = [0.0] * n
    phase_sub = 0.0
    phase_harm = 0.0
    for i in range(n):
        t = i / SAMPLE_RATE
        f_sub = 48.0 + 72.0 * math.exp(-t * 18.0)
        f_harm = 680.0 + 760.0 * math.exp(-t * 45.0)
        phase_sub += 2.0 * math.pi * f_sub / SAMPLE_RATE
        phase_harm += 2.0 * math.pi * f_harm / SAMPLE_RATE
        env_sub = (1.0 - math.exp(-t * 380.0)) * math.exp(-t * 12.0)
        env_harm = (1.0 - math.exp(-t * 750.0)) * math.exp(-t * 14.0)
        mono[i] = math.tanh(
            (0.45 * math.sin(phase_sub) * env_sub + 0.75 * math.sin(phase_harm) * env_harm + 1.05 * mid_body[i] * env_harm)
            * 1.3
        )
    return _stereo_from_mono(mono, delay_samples=10)


def _synth_ding_warm() -> tuple[list[float], list[float]]:
    n = int(0.440 * SAMPLE_RATE)
    left, right = [0.0] * n, [0.0] * n
    # 温暖双泛音钟（A5 880Hz + E6 1318.5Hz + 轻度失谐立体声扩散）
    partials = [
        (880.0, 1.00, 7.5),
        (1318.5, 0.42, 10.5),
        (1760.0, 0.25, 13.0),
        (2637.0, 0.12, 18.0),
    ]
    for i in range(n):
        t = i / SAMPLE_RATE
        attack = 1.0 - math.exp(-t * 700.0)
        vl = vr = 0.0
        for idx, (freq, amp, decay) in enumerate(partials):
            detune = 1.5 if idx % 2 == 0 else -1.5
            env = attack * math.exp(-t * decay)
            vl += amp * math.sin(2.0 * math.pi * (freq + detune) * t) * env
            vr += amp * math.sin(2.0 * math.pi * (freq - detune) * t) * env
        left[i] = vl
        right[i] = vr
    return left, right


def _synth_typewriter_tick() -> tuple[list[float], list[float]]:
    n = int(0.055 * SAMPLE_RATE)
    rng = random.Random(801)
    noise = [rng.uniform(-1.0, 1.0) for _ in range(n)]
    bp_hi = _biquad_bandpass(noise, 2900.0, 2.2)
    bp_mid = _biquad_bandpass(noise, 1400.0, 1.8)
    mono = [0.0] * n
    for i in range(n):
        t = i / SAMPLE_RATE
        env1 = math.exp(-t * 140.0)
        env2 = math.exp(-max(0.0, t - 0.008) * 190.0) if t >= 0.008 else 0.0
        tone = 0.30 * math.sin(2.0 * math.pi * 1850.0 * t) * math.exp(-t * 180.0)
        mono[i] = (bp_hi[i] * 1.1 + bp_mid[i] * 0.7 + tone) * env1 + bp_hi[i] * 0.35 * env2
    return _stereo_from_mono(mono, delay_samples=3)


def _synth_riser_short() -> tuple[list[float], list[float]]:
    n = int(0.680 * SAMPLE_RATE)
    rng_l = random.Random(901)
    rng_r = random.Random(902)
    raw_l = _sweep_bandpass_noise(n, 240.0, 3200.0, 2.2, rng_l)
    raw_r = _sweep_bandpass_noise(n, 260.0, 3350.0, 2.2, rng_r)
    left, right = [0.0] * n, [0.0] * n
    phase = 0.0
    peak_pos = 0.88
    for i in range(n):
        p = i / (n - 1)
        freq = 220.0 * (4.0 ** p)
        phase += 2.0 * math.pi * freq / SAMPLE_RATE
        if p < peak_pos:
            env = (p / peak_pos) ** 2.2
        else:
            env = math.cos(((p - peak_pos) / (1.0 - peak_pos)) * math.pi * 0.5)
        harmonic = 0.25 * math.sin(phase)
        left[i] = (raw_l[i] + harmonic) * env
        right[i] = (raw_r[i] + harmonic) * env
    return left, right


def _synth_camera_shutter() -> tuple[list[float], list[float]]:
    n = int(0.160 * SAMPLE_RATE)
    rng = random.Random(1001)
    noise = [rng.uniform(-1.0, 1.0) for _ in range(n)]
    bp_blade = _biquad_bandpass(noise, 2400.0, 1.6)
    bp_mech = _biquad_bandpass(noise, 950.0, 2.0)
    mono = [0.0] * n
    # 双叶快门：0ms 打开喀嚓 + 48ms 闭合轻嗒
    for i in range(n):
        t = i / SAMPLE_RATE
        e1 = math.exp(-t * 95.0)
        e2 = math.exp(-(t - 0.048) * 110.0) if t >= 0.048 else 0.0
        click1 = (bp_blade[i] * 1.1 + bp_mech[i] * 0.6) * e1
        click2 = (bp_blade[i] * 0.85 + bp_mech[i] * 0.45) * e2
        mono[i] = click1 + click2
    return _stereo_from_mono(mono, delay_samples=5)


def _synth_page_flip() -> tuple[list[float], list[float]]:
    n = int(0.220 * SAMPLE_RATE)
    rng_l = random.Random(1101)
    rng_r = random.Random(1102)
    raw_l = _sweep_bandpass_noise(n, 1600.0, 3800.0, 1.5, rng_l)
    raw_r = _sweep_bandpass_noise(n, 1750.0, 4100.0, 1.5, rng_r)
    left, right = [0.0] * n, [0.0] * n
    for i in range(n):
        p = i / (n - 1)
        # 纸张翻页双峰包络（起手划纸 + 落页微抖）
        flutter = 0.72 + 0.28 * math.sin(2.0 * math.pi * 16.0 * p)
        env = math.sin(p * math.pi) ** 1.3 * flutter
        left[i] = raw_l[i] * env * (1.05 - 0.2 * p)
        right[i] = raw_r[i] * env * (0.85 + 0.2 * p)
    return left, right


def _synth_chapter_chime() -> tuple[list[float], list[float]]:
    n = int(0.520 * SAMPLE_RATE)
    left, right = [0.0] * n, [0.0] * n
    # 双音章节钟：C6 (1046.5Hz) + 60ms 后 G6 (1568Hz) 和声叠入
    for i in range(n):
        t = i / SAMPLE_RATE
        # 音 1
        a1 = 1.0 - math.exp(-t * 600.0)
        e1 = a1 * math.exp(-t * 6.2)
        n1_l = math.sin(2.0 * math.pi * 1046.5 * t) + 0.30 * math.sin(2.0 * math.pi * 2093.0 * t) * math.exp(-t * 5.0)
        n1_r = math.sin(2.0 * math.pi * 1048.0 * t) + 0.30 * math.sin(2.0 * math.pi * 2095.0 * t) * math.exp(-t * 5.0)
        # 音 2（延迟 55ms）
        n2_l = n2_r = 0.0
        if t >= 0.055:
            t2 = t - 0.055
            a2 = 1.0 - math.exp(-t2 * 600.0)
            e2 = a2 * math.exp(-t2 * 6.8) * 0.75
            n2_l = (math.sin(2.0 * math.pi * 1568.0 * t2) + 0.25 * math.sin(2.0 * math.pi * 3136.0 * t2) * math.exp(-t2 * 6.0)) * e2
            n2_r = (math.sin(2.0 * math.pi * 1566.5 * t2) + 0.25 * math.sin(2.0 * math.pi * 3134.0 * t2) * math.exp(-t2 * 6.0)) * e2
        left[i] = n1_l * e1 + n2_l
        right[i] = n1_r * e1 + n2_r
    return left, right


_SYNTH_REGISTRY = {
    "whoosh_soft": _synth_whoosh_soft,
    "whoosh_fast": _synth_whoosh_fast,
    "pop_soft": _synth_pop_soft,
    "pop_bright": _synth_pop_bright,
    "stamp_thud": _synth_stamp_thud,
    "impact_sub": _synth_impact_sub,
    "ding_warm": _synth_ding_warm,
    "typewriter_tick": _synth_typewriter_tick,
    "riser_short": _synth_riser_short,
    "camera_shutter": _synth_camera_shutter,
    "page_flip": _synth_page_flip,
    "chapter_chime": _synth_chapter_chime,
}


# ============ 预处理、声学测算与 WAV 落盘 ============


def _trim_leading_silence(left: list[float], right: list[float], ratio: float = 0.01) -> tuple[list[float], list[float]]:
    peak = max((max(abs(a), abs(b)) for a, b in zip(left, right)), default=0.0)
    if peak <= 1e-9:
        return left, right
    threshold = peak * ratio
    start_idx = 0
    for i, (a, b) in enumerate(zip(left, right)):
        if max(abs(a), abs(b)) >= threshold:
            start_idx = i
            break
    return left[start_idx:], right[start_idx:]


def _apply_fade_out(left: list[float], right: list[float], fade_ms: int = 35) -> None:
    n = len(left)
    fade_n = min(int(fade_ms * SAMPLE_RATE / 1000), max(1, n // 3))
    for k in range(fade_n):
        gain = 1.0 - (k + 1) / fade_n
        idx = n - fade_n + k
        left[idx] *= gain
        right[idx] *= gain


def _normalize_peak(left: list[float], right: list[float], target_linear: float = TARGET_PEAK_LINEAR) -> None:
    peak = max((max(abs(a), abs(b)) for a, b in zip(left, right)), default=0.0)
    if peak <= 1e-9:
        return
    scale = target_linear / peak
    for i in range(len(left)):
        left[i] = max(-1.0, min(1.0, left[i] * scale))
        right[i] = max(-1.0, min(1.0, right[i] * scale))


def analyze_stereo_samples(
    left: list[float],
    right: list[float],
    *,
    sr: int = SAMPLE_RATE,
    tail_threshold_db: float = -48.0,
) -> dict[str, Any]:
    """纯 stdlib 10ms 窗口声学测算：峰点 t_hit_ms、有效尾音 effective_tail_ms、中频占比等。"""
    n = len(left)
    duration_ms = round(n * 1000.0 / sr)
    win = max(1, int(0.010 * sr))  # 10ms 窗口
    rms_windows: list[float] = []
    peak_abs = 0.0
    sq_sum = 0.0

    for start in range(0, n, win):
        end = min(n, start + win)
        w_sq = 0.0
        for i in range(start, end):
            a = left[i]
            b = right[i]
            m = 0.5 * (a + b)
            pa = max(abs(a), abs(b))
            if pa > peak_abs:
                peak_abs = pa
            sq_sum += 0.5 * (a * a + b * b)
            w_sq += m * m
        rms_windows.append(math.sqrt(w_sq / max(1, end - start)))

    total_rms = math.sqrt(sq_sum / max(1, n))
    peak_dbfs = 20.0 * math.log10(max(1e-9, peak_abs))
    rms_dbfs = 20.0 * math.log10(max(1e-9, total_rms))

    max_win_rms = max(rms_windows, default=0.0)
    hit_win_idx = rms_windows.index(max_win_rms) if rms_windows else 0
    t_hit_ms = min(duration_ms, hit_win_idx * 10 + 5)

    tail_ratio = 10.0 ** (tail_threshold_db / 20.0)
    tail_thresh = max_win_rms * tail_ratio
    active_start_idx = 0
    active_end_idx = len(rms_windows) - 1
    for idx, val in enumerate(rms_windows):
        if val >= max_win_rms * 0.01:
            active_start_idx = idx
            break
    for idx in range(len(rms_windows) - 1, -1, -1):
        if rms_windows[idx] >= tail_thresh:
            active_end_idx = idx
            break

    active_start_ms = active_start_idx * 10
    active_end_ms = min(duration_ms, (active_end_idx + 1) * 10)
    effective_tail_ms = max(0, active_end_ms - t_hit_ms)

    # 300Hz–4000Hz 手机外放中频能量占比测算（带通滤波能量比）
    mono = [0.5 * (a + b) for a, b in zip(left, right)]
    mid_filtered = _biquad_bandpass(mono, 1100.0, 0.38, sr=sr)
    e_total = sum(x * x for x in mono)
    e_mid = sum(x * x for x in mid_filtered)
    mid_energy_ratio = round(min(1.0, e_mid / max(1e-9, e_total)), 3)

    return {
        "duration_ms": duration_ms,
        "t_hit_ms": t_hit_ms,
        "active_start_ms": active_start_ms,
        "active_end_ms": active_end_ms,
        "effective_tail_ms": effective_tail_ms,
        "sample_peak_dbfs": round(peak_dbfs, 2),
        "rms_dbfs": round(rms_dbfs, 2),
        "mid_energy_ratio": mid_energy_ratio,
    }


def _write_stereo_wav(path: Path, left: list[float], right: list[float]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    interleaved = array.array("h")
    for a, b in zip(left, right):
        interleaved.append(max(-32767, min(32767, int(round(a * 32767.0)))))
        interleaved.append(max(-32767, min(32767, int(round(b * 32767.0)))))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(CHANNELS)
        wf.setsampwidth(SAMPLE_WIDTH)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(interleaved.tobytes())


def generate_core_pack(assets_dir: Path | None = None) -> dict[str, Any]:
    """生成全部 12 枚原创 CC0 核心拟音 WAV 并写入 assets/manifest.json。"""
    target_dir = assets_dir or (Path(__file__).resolve().parent / "assets")
    target_dir.mkdir(parents=True, exist_ok=True)

    items: dict[str, dict[str, Any]] = {}
    total_bytes = 0

    for sfx_id in CORE_SFX_IDS:
        synth_fn = _SYNTH_REGISTRY[sfx_id]
        left, right = synth_fn()
        left, right = _trim_leading_silence(left, right, ratio=0.01)
        _apply_fade_out(left, right, fade_ms=35)
        _normalize_peak(left, right, target_linear=TARGET_PEAK_LINEAR)

        wav_path = target_dir / f"{sfx_id}.wav"
        _write_stereo_wav(wav_path, left, right)
        raw_bytes = wav_path.read_bytes()
        size_bytes = len(raw_bytes)
        total_bytes += size_bytes
        sha256 = hashlib.sha256(raw_bytes).hexdigest()

        metrics = analyze_stereo_samples(left, right)
        meta = CORE_SFX_META[sfx_id]
        items[sfx_id] = {
            "id": sfx_id,
            "asset_id": f"core_{sfx_id}_v1",
            "filename": f"{sfx_id}.wav",
            "sample_rate": SAMPLE_RATE,
            "channels": CHANNELS,
            "sample_width": SAMPLE_WIDTH,
            "size_bytes": size_bytes,
            "sha256": sha256,
            "license": "CC0-1.0",
            "origin": "builtin_core_cc0",
            "default_gain_db": meta["default_gain_db"],
            "description": meta["description"],
            "transient": meta["transient"],
            **metrics,
        }

    if total_bytes > MAX_TOTAL_BYTES:
        raise RuntimeError(
            f"核心拟音包总大小 {total_bytes} bytes 超出硬上限 {MAX_TOTAL_BYTES} bytes (720KB)"
        )

    manifest = {
        "schema_version": "talkcut.sfx_core_pack/v1",
        "license": "CC0-1.0",
        "sample_rate": SAMPLE_RATE,
        "channels": CHANNELS,
        "count": len(items),
        "total_size_bytes": total_bytes,
        "assets": items,
    }
    manifest_path = target_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest


def load_core_manifest(assets_dir: Path | None = None) -> dict[str, Any]:
    """读取核心拟音包 assets/manifest.json。"""
    target_dir = assets_dir or (Path(__file__).resolve().parent / "assets")
    manifest_path = target_dir / "manifest.json"
    if not manifest_path.is_file():
        return generate_core_pack(target_dir)
    return json.loads(manifest_path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    result = generate_core_pack()
    print(
        f"Generated {result['count']} CC0 SFX WAVs, total={result['total_size_bytes']} bytes "
        f"({result['total_size_bytes'] / 1024:.1f} KB <= 720 KB)"
    )
