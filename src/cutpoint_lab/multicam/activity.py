"""多机位说话人活跃度检测：ISO 分轨麦跨通道相关去串音与转写说话人时间线（Layer 1 纯 stdlib）。

核心能力：
- 拓扑 1（`iso_mics`）：分块流式读取 16kHz PCM，按 `offset_us` 对齐至 `session` 时钟，
  以 20ms RMS dB（10ms 步长）+ 每轨 15th/90th 百分位自适应归一，叠加 100ms 短窗
  `[-10ms, +10ms]` 跨通道互相关校验，精准区分「麦克风串音（Mic Bleed）」与「真实双人抢话（Overlap）」；
- 拓扑 2/3（`mixed_audio` / `camera_only`）：消费带 `speaker_id` 的转写片段/词级时间戳，
  自动投影为连续无空洞的 `ActivitySegment` 列表；
- 显式输出四种状态：`speaker` / `overlap` / `silence` / `unknown`（存疑保守态）。
"""

from __future__ import annotations

import array
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..models import Transcript
from .sync import (
    _dot,
    _downsample_boxcar,
    _pearson_over_lag,
    _prefix_stats,
    read_pcm16_window,
)

_VALID_ACTIVITY_STATES = frozenset({"speaker", "overlap", "silence", "unknown"})


@dataclass(frozen=True)
class ActivitySegment:
    """`session` 主时钟坐标系下的说话人活跃区间。"""

    session_start_ms: int
    session_end_ms: int
    speaker_id: str | None
    state: str
    confidence: float
    energies: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_start_ms": int(self.session_start_ms),
            "session_end_ms": int(self.session_end_ms),
            "speaker_id": self.speaker_id,
            "state": self.state,
            "confidence": round(float(self.confidence), 4),
            "energies": {k: round(float(v), 4) for k, v in self.energies.items()},
        }


def _percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return -80.0
    ordered = sorted(values)
    idx = (len(ordered) - 1) * (max(0.0, min(100.0, float(pct))) / 100.0)
    lo = int(math.floor(idx))
    hi = min(len(ordered) - 1, lo + 1)
    frac = idx - lo
    return ordered[lo] * (1.0 - frac) + ordered[hi] * frac


def _read_aligned_session_chunk(
    path: Path,
    *,
    offset_us: int,
    chunk_start_s: float,
    chunk_dur_s: float,
    sample_rate: int = 16000,
    timeout_seconds: int = 120,
) -> array.array:
    """按 `offset_us = t_session_us - t_source_us` 读取并严格对齐到 `session` 窗口的 16kHz PCM。"""

    target_len = max(1, int(round(chunk_dur_s * sample_rate)))
    offset_s = offset_us / 1_000_000.0
    src_start_s = chunk_start_s - offset_s
    src_end_s = src_start_s + chunk_dur_s

    if src_end_s <= 0.0:
        return array.array("h", [0]) * target_len

    lead_zeros = 0
    read_start_s = src_start_s
    read_dur_s = chunk_dur_s
    if src_start_s < 0.0:
        lead_zeros = min(target_len, int(round(-src_start_s * sample_rate)))
        read_start_s = 0.0
        read_dur_s = max(0.05, src_end_s)

    samples, _sr = read_pcm16_window(
        path,
        start_s=read_start_s,
        duration_s=read_dur_s,
        sample_rate=sample_rate,
        timeout_seconds=timeout_seconds,
    )

    out = array.array("h")
    if lead_zeros > 0:
        out.extend([0] * lead_zeros)
    need = max(0, target_len - len(out))
    if need > 0:
        out.extend(samples[:need])
    if len(out) < target_len:
        out.extend([0] * (target_len - len(out)))
    return out


def _compute_rms_db_frames(
    samples: array.array,
    sr: int,
    *,
    frame_ms: int,
    hop_ms: int,
    n_frames: int,
) -> list[float]:
    frame_n = max(1, int(round(sr * frame_ms / 1000.0)))
    hop_n = max(1, int(round(sr * hop_ms / 1000.0)))
    total_n = len(samples)
    dbs: list[float] = []
    for idx in range(n_frames):
        s0 = idx * hop_n
        s1 = min(total_n, s0 + frame_n)
        if s1 <= s0:
            dbs.append(-80.0)
            continue
        chunk = samples[s0:s1]
        mean_sq = _dot(chunk, chunk) / float(len(chunk))
        rms = math.sqrt(mean_sq) / 32768.0
        if rms <= 1e-4:
            dbs.append(-80.0)
        else:
            dbs.append(max(-80.0, min(0.0, 20.0 * math.log10(rms))))
    return dbs


def _smooth_series(values: Sequence[float], radius: int) -> list[float]:
    n = len(values)
    if radius <= 0 or n <= 2:
        return list(values)
    ps = [0.0] * (n + 1)
    acc = 0.0
    for i, v in enumerate(values):
        acc += v
        ps[i + 1] = acc
    out: list[float] = []
    for i in range(n):
        lo = max(0, i - radius)
        hi = min(n, i + radius + 1)
        out.append((ps[hi] - ps[lo]) / float(hi - lo))
    return out


def _short_window_max_corr_4k(
    pcm_a_4k: array.array,
    pcm_b_4k: array.array,
    center_sample_4k: int,
    *,
    win_samples_4k: int = 400,
    max_lag_4k: int = 40,
) -> float:
    """在 100ms 短窗（400 样本 @ 4kHz）内计算 `[-10ms, +10ms]` 声学滞后下的最大绝对归一化互相关。"""

    half = win_samples_4k // 2
    n_min = min(len(pcm_a_4k), len(pcm_b_4k))
    if n_min < 120:
        return 0.0

    s0 = max(0, center_sample_4k - half)
    s1 = min(n_min, s0 + win_samples_4k)
    s0 = max(0, s1 - win_samples_4k)
    if s1 - s0 < 120:
        return 0.0

    seg_a = pcm_a_4k[s0:s1]
    seg_b = pcm_b_4k[s0:s1]
    a_ps, a_pss = _prefix_stats(seg_a)
    b_ps, b_pss = _prefix_stats(seg_b)
    min_ov = max(80, int(len(seg_a) * 0.6))
    eff_lag = min(max_lag_4k, max(0, len(seg_a) - min_ov))

    best = 0.0
    for lag in range(-eff_lag, eff_lag + 1):
        r = abs(_pearson_over_lag(seg_a, seg_b, a_ps, a_pss, b_ps, b_pss, lag, min_ov))
        if r > best:
            best = r
    return best


def _track_speaker_key(track: Mapping[str, Any], index: int) -> str:
    spk = track.get("speaker_id")
    if spk is not None and str(spk).strip():
        return str(spk).strip()
    role = track.get("role")
    if role is not None and str(role).strip() and str(role).strip() not in {"master", "iso"}:
        return str(role).strip()
    tid = track.get("track_id")
    if tid is not None and str(tid).strip():
        return str(tid).strip()
    return f"speaker_{index + 1}"


def analyze_iso_activity(
    program_tracks: Sequence[Mapping[str, Any]],
    *,
    session_duration_ms: int,
    frame_ms: int = 20,
    hop_ms: int = 10,
    active_threshold: float = 0.25,
    bleed_margin: float = 0.15,
    overlap_threshold: float = 0.45,
    bleed_corr_threshold: float = 0.38,
    smooth_ms: int = 150,
    chunk_s: float = 60.0,
    timeout_seconds: int = 120,
) -> list[ActivitySegment]:
    """对多路独立 ISO 麦执行流式分块响度归一 + 跨通道相关去串音分析，输出 `ActivitySegment` 列表。"""

    dur_ms = max(1, int(session_duration_ms))
    hop = max(1, int(hop_ms))
    f_ms = max(hop, int(frame_ms))
    n_frames = max(1, int(math.ceil(dur_ms / float(hop))))

    tracks = [dict(tr) for tr in program_tracks if isinstance(tr, Mapping) and tr.get("path")]
    if not tracks:
        return [
            ActivitySegment(
                session_start_ms=0,
                session_end_ms=dur_ms,
                speaker_id=None,
                state="unknown",
                confidence=0.0,
                energies={},
            )
        ]

    track_keys: list[str] = []
    seen_keys: set[str] = set()
    for idx, tr in enumerate(tracks):
        key = _track_speaker_key(tr, idx)
        if key in seen_keys:
            key = f"{key}_{idx + 1}"
        seen_keys.add(key)
        track_keys.append(key)

    sr = 16000
    chunk_frames = max(100, int(round((max(5.0, float(chunk_s)) * 1000.0) / hop)))
    keep_4k_in_memory = dur_ms <= 120_000

    # Pass 1：流式分块计算每轨 20ms RMS dB（短片顺带缓存 4kHz 波形，避免二次读取）
    track_dbs: list[list[float]] = [[] for _ in tracks]
    cached_4k: list[dict[int, array.array]] = [{} for _ in tracks]

    chunk_idx = 0
    for f_start in range(0, n_frames, chunk_frames):
        f_end = min(n_frames, f_start + chunk_frames)
        cnt = f_end - f_start
        c_start_s = (f_start * hop) / 1000.0
        # 补足最后一个帧宽 + 120ms 边界裕量以供短窗互相关
        c_dur_s = (cnt * hop + f_ms + 120) / 1000.0

        for t_idx, tr in enumerate(tracks):
            pcm = _read_aligned_session_chunk(
                Path(str(tr["path"])),
                offset_us=int(tr.get("offset_us", 0)),
                chunk_start_s=c_start_s,
                chunk_dur_s=c_dur_s,
                sample_rate=sr,
                timeout_seconds=timeout_seconds,
            )
            dbs = _compute_rms_db_frames(pcm, sr, frame_ms=f_ms, hop_ms=hop, n_frames=cnt)
            track_dbs[t_idx].extend(dbs)
            if keep_4k_in_memory:
                cached_4k[t_idx][chunk_idx] = _downsample_boxcar(pcm, 4)
        chunk_idx += 1

    # 每轨基于活跃语音帧的自适应归一化：绝不因全局 P90 < -55dB 抹杀稀疏发言轨
    track_norms: list[list[float]] = []
    smooth_radius = max(0, int(round(15.0 / hop)))  # 轻量 30ms 居中平滑抑瞬态毛刺
    for dbs in track_dbs:
        max_db = max(dbs) if dbs else -80.0
        if max_db < -55.0:
            track_norms.append([0.0] * n_frames)
            continue
        floor_db = _percentile(dbs, 15.0)
        active_gate_db = max(-50.0, floor_db + 10.0)
        active_dbs = [db for db in dbs if db >= active_gate_db]
        if len(active_dbs) >= 5:
            peak_db = _percentile(active_dbs, 85.0)
        else:
            peak_db = max_db
        if (peak_db - floor_db) < 12.0:
            eff_floor = peak_db - 28.0
        else:
            eff_floor = max(floor_db, peak_db - 36.0)
        span_db = max(12.0, peak_db - eff_floor)
        raw_norm = [max(0.0, min(1.2, (db - eff_floor) / span_db)) for db in dbs]
        track_norms.append(_smooth_series(raw_norm, smooth_radius))

    # Pass 2：仅对双轨同时超过 active_threshold 的候选帧执行 100ms [-10ms, +10ms] 4kHz 跨通道相关检测
    corr_step = max(1, int(round(30.0 / hop)))
    frame_states: list[tuple[str, str | None, float]] = [("", None, 0.0)] * n_frames

    chunk_idx = 0
    for f_start in range(0, n_frames, chunk_frames):
        f_end = min(n_frames, f_start + chunk_frames)
        cnt = f_end - f_start

        # 先检查本块是否存在双轨活跃帧（无则零 I/O 跳过）
        dual_active_frames: list[tuple[int, int, int]] = []
        for f in range(f_start, f_end):
            vals = [(track_norms[ti][f], ti) for ti in range(len(tracks))]
            vals.sort(key=lambda item: item[0], reverse=True)
            if len(vals) >= 2 and vals[0][0] >= active_threshold and vals[1][0] >= active_threshold:
                dual_active_frames.append((f, vals[0][1], vals[1][1]))

        chunk_pcm_4k: dict[int, array.array] = {}
        if dual_active_frames:
            needed_tracks = {t1 for _, t1, _ in dual_active_frames} | {t2 for _, _, t2 in dual_active_frames}
            c_start_s = (f_start * hop) / 1000.0
            c_dur_s = (cnt * hop + f_ms + 120) / 1000.0
            for ti in needed_tracks:
                if chunk_idx in cached_4k[ti]:
                    chunk_pcm_4k[ti] = cached_4k[ti][chunk_idx]
                else:
                    pcm = _read_aligned_session_chunk(
                        Path(str(tracks[ti]["path"])),
                        offset_us=int(tracks[ti].get("offset_us", 0)),
                        chunk_start_s=c_start_s,
                        chunk_dur_s=c_dur_s,
                        sample_rate=sr,
                        timeout_seconds=timeout_seconds,
                    )
                    chunk_pcm_4k[ti] = _downsample_boxcar(pcm, 4)

        corr_cache: dict[tuple[int, int, int], float] = {}
        strong_same_source_thresh = max(0.75, bleed_corr_threshold + 0.30)

        for f in range(f_start, f_end):
            vals = [(track_norms[ti][f], ti) for ti in range(len(tracks))]
            vals.sort(key=lambda item: item[0], reverse=True)
            n1, t1 = vals[0]
            spk1 = track_keys[t1]

            if n1 < active_threshold:
                conf = max(0.0, min(1.0, 1.0 - n1 / max(active_threshold, 1e-6)))
                frame_states[f] = ("silence", None, conf)
                continue

            if len(vals) == 1 or vals[1][0] < active_threshold:
                conf = max(0.5, min(1.0, 0.5 + 0.5 * (n1 - active_threshold) / max(1.0 - active_threshold, 0.1)))
                frame_states[f] = ("speaker", spk1, conf)
                continue

            n2, t2 = vals[1]
            diff = n1 - n2
            pair = (min(t1, t2), max(t1, t2))
            bucket = (f - f_start) // corr_step
            ck = (bucket, pair[0], pair[1])
            if ck not in corr_cache:
                center_f = min(cnt - 1, bucket * corr_step + corr_step // 2)
                center_sample_4k = int(round((center_f * hop + f_ms * 0.5) * 4.0))
                corr_cache[ck] = _short_window_max_corr_4k(
                    chunk_pcm_4k[pair[0]],
                    chunk_pcm_4k[pair[1]],
                    center_sample_4k,
                    win_samples_4k=400,
                    max_lag_4k=40,
                )
            corr = corr_cache[ck]

            if corr >= bleed_corr_threshold and diff >= bleed_margin:
                # 高相关 + 显著能量差：确认为单人发言引发的麦克风串音（Mic Bleed）
                conf = min(1.0, 0.60 + 0.40 * corr)
                frame_states[f] = ("speaker", spk1, conf)
            elif corr >= strong_same_source_thresh and diff < bleed_margin:
                # 极高同源相关但双麦能量几乎相等，无法可靠归因 -> 存疑保守态 unknown
                frame_states[f] = ("unknown", None, max(0.2, 1.0 - diff))
            elif n2 < overlap_threshold and diff >= bleed_margin:
                conf = min(1.0, 0.55 + diff)
                frame_states[f] = ("speaker", spk1, conf)
            elif n1 >= overlap_threshold and n2 >= overlap_threshold and (
                corr < bleed_corr_threshold or diff < bleed_margin * 0.5
            ):
                # 双麦均高于抢话阈值且非同源串音 -> 真实双人重叠抢话
                conf = min(1.0, 0.65 + 0.35 * max(0.0, 1.0 - corr))
                frame_states[f] = ("overlap", None, conf)
            else:
                frame_states[f] = ("unknown", None, 0.4)

        chunk_idx += 1

    # 迟滞平滑：吸收过短毛刺跳变（smooth_ms），防止话轮交界瞬态伪 overlap
    labels: list[tuple[str, str | None]] = [(st, spk) for st, spk, _ in frame_states]
    min_run_f = max(1, int(round((max(0, int(smooth_ms)) * 0.6) / hop)))
    tiny_run_f = max(1, min_run_f // 2)

    for _pass in range(2):
        runs: list[list[Any]] = []
        for idx, lbl in enumerate(labels):
            if not runs or runs[-1][2] != lbl:
                runs.append([idx, idx + 1, lbl])
            else:
                runs[-1][1] = idx + 1
        if len(runs) <= 1:
            break
        changed = False
        for r_idx, (r_s, r_e, _lbl) in enumerate(runs):
            r_len = r_e - r_s
            if r_len >= min_run_f:
                continue
            prev_run = runs[r_idx - 1] if r_idx > 0 else None
            next_run = runs[r_idx + 1] if r_idx + 1 < len(runs) else None
            target_lbl: tuple[str, str | None] | None = None
            if prev_run is not None and next_run is not None and prev_run[2] == next_run[2]:
                target_lbl = prev_run[2]
            elif r_len <= tiny_run_f:
                if prev_run is not None and next_run is not None:
                    prev_len = prev_run[1] - prev_run[0]
                    next_len = next_run[1] - next_run[0]
                    target_lbl = prev_run[2] if prev_len >= next_len else next_run[2]
                elif prev_run is not None:
                    target_lbl = prev_run[2]
                elif next_run is not None:
                    target_lbl = next_run[2]
            if target_lbl is not None:
                for pos in range(r_s, r_e):
                    labels[pos] = target_lbl
                changed = True
        if not changed:
            break

    # 合并相邻同态帧并构建覆盖 [0, session_duration_ms) 的 ActivitySegment 序列
    segments: list[ActivitySegment] = []
    run_start = 0
    while run_start < n_frames:
        cur_state, cur_spk = labels[run_start]
        run_end = run_start + 1
        while run_end < n_frames and labels[run_end] == (cur_state, cur_spk):
            run_end += 1

        seg_start_ms = run_start * hop
        seg_end_ms = dur_ms if run_end >= n_frames else min(dur_ms, run_end * hop)
        if seg_end_ms <= seg_start_ms:
            run_start = run_end
            continue

        count = run_end - run_start
        avg_conf = sum(frame_states[i][2] for i in range(run_start, run_end)) / float(count)
        avg_energies = {
            track_keys[ti]: round(
                sum(track_norms[ti][i] for i in range(run_start, run_end)) / float(count),
                4,
            )
            for ti in range(len(tracks))
        }
        segments.append(
            ActivitySegment(
                session_start_ms=seg_start_ms,
                session_end_ms=seg_end_ms,
                speaker_id=cur_spk,
                state=cur_state,
                confidence=round(avg_conf, 4),
                energies=avg_energies,
            )
        )
        run_start = run_end

    if not segments:
        return [
            ActivitySegment(
                session_start_ms=0,
                session_end_ms=dur_ms,
                speaker_id=None,
                state="silence",
                confidence=1.0,
                energies={},
            )
        ]

    # 保证末段严格收口到 session_duration_ms
    if segments[-1].session_end_ms < dur_ms:
        last = segments[-1]
        segments[-1] = ActivitySegment(
            session_start_ms=last.session_start_ms,
            session_end_ms=dur_ms,
            speaker_id=last.speaker_id,
            state=last.state,
            confidence=last.confidence,
            energies=last.energies,
        )
    return segments


def _extract_transcript_speaker_spans(
    transcript: Any,
    speaker_to_participant: Mapping[str, str] | None,
) -> tuple[list[tuple[int, int, str | None]], int]:
    spans: list[tuple[int, int, str | None]] = []
    max_end = 0

    def _map_spk(raw: Any) -> str | None:
        if raw is None:
            return None
        s = str(raw).strip()
        if not s:
            return None
        if speaker_to_participant and s in speaker_to_participant:
            mapped = str(speaker_to_participant[s]).strip()
            return mapped or s
        return s

    if isinstance(transcript, Transcript):
        if transcript.duration_ms:
            max_end = max(max_end, int(transcript.duration_ms))
        for seg in transcript.segments:
            s0 = max(0, int(seg.start_ms))
            s1 = max(s0, int(seg.end_ms))
            if s1 > s0:
                spans.append((s0, s1, _map_spk(seg.speaker_id)))
                max_end = max(max_end, s1)
    elif isinstance(transcript, Mapping):
        if transcript.get("duration_ms") is not None:
            max_end = max(max_end, int(round(float(transcript["duration_ms"]))))
        raw_segments = transcript.get("segments") or []
        raw_words = transcript.get("words") or []
        if raw_segments:
            for seg in raw_segments:
                if not isinstance(seg, Mapping):
                    continue
                seg_spk = _map_spk(seg.get("speaker_id") or seg.get("speaker"))
                sub_words = seg.get("words") or seg.get("tokens") or []
                word_has_spk = any(
                    isinstance(w, Mapping) and (w.get("speaker_id") or w.get("speaker"))
                    for w in sub_words
                )
                if word_has_spk:
                    for w in sub_words:
                        if not isinstance(w, Mapping):
                            continue
                        ws = max(0, int(round(float(w.get("session_start_ms", w.get("source_start_ms", w.get("start_ms", 0)))))))
                        we = max(ws, int(round(float(w.get("session_end_ms", w.get("source_end_ms", w.get("end_ms", 0)))))))
                        if we > ws:
                            spans.append((ws, we, _map_spk(w.get("speaker_id") or w.get("speaker")) or seg_spk))
                            max_end = max(max_end, we)
                else:
                    s0 = max(0, int(round(float(seg.get("session_start_ms", seg.get("source_start_ms", seg.get("start_ms", 0)))))))
                    s1 = max(s0, int(round(float(seg.get("session_end_ms", seg.get("source_end_ms", seg.get("end_ms", 0)))))))
                    if s1 > s0:
                        spans.append((s0, s1, seg_spk))
                        max_end = max(max_end, s1)
        elif raw_words:
            for w in raw_words:
                if not isinstance(w, Mapping):
                    continue
                ws = max(0, int(round(float(w.get("session_start_ms", w.get("source_start_ms", w.get("start_ms", 0)))))))
                we = max(ws, int(round(float(w.get("session_end_ms", w.get("source_end_ms", w.get("end_ms", 0)))))))
                if we > ws:
                    spans.append((ws, we, _map_spk(w.get("speaker_id") or w.get("speaker"))))
                    max_end = max(max_end, we)

    return spans, max_end


def analyze_transcript_activity(
    transcript: Any,
    *,
    speaker_to_participant: Mapping[str, str] | None = None,
    session_duration_ms: int | None = None,
) -> list[ActivitySegment]:
    """从带 `speaker_id` 的转写对象/字典中提取连续无空洞的 `ActivitySegment` 时间线。"""

    spans, inferred_end = _extract_transcript_speaker_spans(transcript, speaker_to_participant)
    total_ms = int(session_duration_ms) if session_duration_ms is not None and session_duration_ms > 0 else max(1, inferred_end)
    if not spans:
        return [
            ActivitySegment(
                session_start_ms=0,
                session_end_ms=total_ms,
                speaker_id=None,
                state="unknown",
                confidence=0.0,
                energies={},
            )
        ]

    # O(N log N) 起止事件扫描线：精确捕捉重叠发言与静默缝隙，避免长播客 O(N^2) 退化
    events: list[tuple[int, int, str | None]] = []
    for s0, s1, spk in spans:
        cs = max(0, min(total_ms, s0))
        ce = max(0, min(total_ms, s1))
        if ce > cs:
            events.append((cs, 1, spk))
            events.append((ce, -1, spk))

    if not events:
        return [
            ActivitySegment(
                session_start_ms=0,
                session_end_ms=total_ms,
                speaker_id=None,
                state="silence",
                confidence=0.8,
                energies={},
            )
        ]

    events.sort(key=lambda item: (item[0], item[1]))
    speaker_counts: dict[str, int] = {}
    unlabeled_count = 0
    raw_segs: list[ActivitySegment] = []

    def _emit_interval(a: int, b: int) -> None:
        if b <= a:
            return
        if len(speaker_counts) >= 2:
            active_spks = sorted(speaker_counts.keys())
            seg = ActivitySegment(
                session_start_ms=a,
                session_end_ms=b,
                speaker_id=None,
                state="overlap",
                confidence=0.85,
                energies={spk: 1.0 for spk in active_spks},
            )
        elif len(speaker_counts) == 1:
            spk_only = next(iter(speaker_counts.keys()))
            seg = ActivitySegment(
                session_start_ms=a,
                session_end_ms=b,
                speaker_id=spk_only,
                state="speaker",
                confidence=0.9,
                energies={spk_only: 1.0},
            )
        elif unlabeled_count > 0:
            seg = ActivitySegment(
                session_start_ms=a,
                session_end_ms=b,
                speaker_id=None,
                state="unknown",
                confidence=0.3,
                energies={},
            )
        else:
            seg = ActivitySegment(
                session_start_ms=a,
                session_end_ms=b,
                speaker_id=None,
                state="silence",
                confidence=0.8,
                energies={},
            )

        if raw_segs and raw_segs[-1].state == seg.state and raw_segs[-1].speaker_id == seg.speaker_id:
            prev = raw_segs[-1]
            raw_segs[-1] = ActivitySegment(
                session_start_ms=prev.session_start_ms,
                session_end_ms=seg.session_end_ms,
                speaker_id=prev.speaker_id,
                state=prev.state,
                confidence=round(0.5 * (prev.confidence + seg.confidence), 4),
                energies=prev.energies,
            )
        else:
            raw_segs.append(seg)

    prev_t = 0
    idx = 0
    n_events = len(events)
    while idx < n_events:
        cur_t = events[idx][0]
        if cur_t > prev_t:
            _emit_interval(prev_t, cur_t)
        while idx < n_events and events[idx][0] == cur_t:
            _, delta, spk = events[idx]
            if spk is None:
                unlabeled_count += delta
            else:
                new_count = speaker_counts.get(spk, 0) + delta
                if new_count <= 0:
                    speaker_counts.pop(spk, None)
                else:
                    speaker_counts[spk] = new_count
            idx += 1
        prev_t = cur_t

    if prev_t < total_ms:
        _emit_interval(prev_t, total_ms)

    return raw_segs


def extract_speaker_activity(
    sync_manifest: Mapping[str, Any],
    *,
    transcript: Any = None,
    speaker_map: Mapping[str, str] | None = None,
) -> list[ActivitySegment]:
    """按 `sync_manifest["topology"]` 自动分发提取 `session` 坐标系说话人活跃段。"""

    clock = sync_manifest.get("master_clock") or {}
    session_duration_ms = max(1, int(clock.get("session_duration_ms", 1)))
    topology = str(sync_manifest.get("topology") or "camera_only")

    if topology == "iso_mics":
        routing = sync_manifest.get("audio_routing") or {}
        tracks = list(routing.get("program_tracks") or [])
        if tracks and all(isinstance(t, Mapping) and t.get("path") and Path(str(t["path"])).exists() for t in tracks):
            segs = analyze_iso_activity(tracks, session_duration_ms=session_duration_ms)
            if speaker_map:
                remapped: list[ActivitySegment] = []
                for seg in segs:
                    new_spk = speaker_map.get(seg.speaker_id, seg.speaker_id) if seg.speaker_id else None
                    new_energies = {speaker_map.get(k, k): v for k, v in seg.energies.items()}
                    remapped.append(
                        ActivitySegment(
                            session_start_ms=seg.session_start_ms,
                            session_end_ms=seg.session_end_ms,
                            speaker_id=new_spk,
                            state=seg.state,
                            confidence=seg.confidence,
                            energies=new_energies,
                        )
                    )
                return remapped
            return segs

    if transcript is not None:
        spans, _ = _extract_transcript_speaker_spans(transcript, speaker_map)
        if any(spk is not None for _, _, spk in spans):
            return analyze_transcript_activity(
                transcript,
                speaker_to_participant=speaker_map,
                session_duration_ms=session_duration_ms,
            )

    return [
        ActivitySegment(
            session_start_ms=0,
            session_end_ms=session_duration_ms,
            speaker_id=None,
            state="unknown",
            confidence=0.0,
            energies={},
        )
    ]


__all__ = [
    "ActivitySegment",
    "analyze_iso_activity",
    "analyze_transcript_activity",
    "extract_speaker_activity",
]
