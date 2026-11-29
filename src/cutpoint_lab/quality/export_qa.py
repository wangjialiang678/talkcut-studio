"""导出后自动回检（pe qa）：fast 空解码 + ebur128 核验 + full 接缝 ±1.5s ASR 防吃字/残音对比与 nudge 建议。"""

from __future__ import annotations

import subprocess
import tempfile
import wave
from dataclasses import dataclass
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Literal

from ..export.audio_master import measure_ebur128
from ..prep.probe import probe_media, resolve_media_tool
from .text_norm import canonical_qa_text

QaMode = Literal["fast", "full"]
QaStatus = Literal["pass", "warn", "fail"]

_CLOUD_BATCH_SEPARATOR_MS = 1200


@dataclass(frozen=True)
class SeamWindow:
    """围绕接缝合并生成的 ±1.5s 探测窗。"""

    window_index: int
    cut_indices: list[int]
    cut_at_ms: list[int]
    start_ms: int
    end_ms: int
    expected_text: str
    expected_tokens: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "window_index": self.window_index,
            "cut_indices": list(self.cut_indices),
            "cut_at_ms": list(self.cut_at_ms),
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "expected_text": self.expected_text,
            "expected_token_count": len(self.expected_tokens),
        }


@dataclass(frozen=True)
class SeamDefect:
    """接缝吃字或残音缺陷定位与可直接落刀的 nudge 建议。"""

    cut_index: int
    at_ms: int
    severity: Literal["error", "warn"]
    kind: Literal["swallowed_word", "residual_tail", "low_match_ratio"]
    expected_fragment: str
    heard_fragment: str
    char_distance_ms: int
    left_segment_id: str | None
    right_segment_id: str | None
    suggest_nudge: dict[str, Any] | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "cut_index": self.cut_index,
            "at_ms": self.at_ms,
            "severity": self.severity,
            "kind": self.kind,
            "expected_fragment": self.expected_fragment,
            "heard_fragment": self.heard_fragment,
            "char_distance_ms": self.char_distance_ms,
            "left_segment_id": self.left_segment_id,
            "right_segment_id": self.right_segment_id,
            "suggest_nudge": dict(self.suggest_nudge) if self.suggest_nudge else None,
        }


def check_decode_integrity(
    video_path: str | Path,
    *,
    timeout_seconds: int = 300,
) -> dict[str, Any]:
    """执行 ffmpeg -hide_banner -nostdin -v error -xerror -i <mp4> -f null - 秒级空解码检坏帧。"""

    path = Path(video_path)
    if not path.is_file():
        raise FileNotFoundError(f"待检视频不存在：{path}")

    ffmpeg = resolve_media_tool("ffmpeg")
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-v",
        "error",
        "-xerror",
        "-i",
        str(path),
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
    stderr_text = (proc.stderr or "").strip()
    decode_ok = proc.returncode == 0 and not stderr_text
    error_lines = [line for line in stderr_text.splitlines() if line.strip()]
    return {
        "decode_ok": decode_ok,
        "returncode": proc.returncode,
        "corrupt_frames": 0 if decode_ok else max(1, len(error_lines)),
        "stderr": "\n".join(error_lines[-10:]),
    }


def check_technical_specs(
    video_path: str | Path,
    *,
    expected_duration_ms: int | None = None,
    target_lufs: float = -16.0,
    lufs_tolerance: float = 1.5,
    tp_ceiling_dbtp: float = -1.0,
) -> dict[str, Any]:
    """ffprobe 校验视频/音频流、A/V 时长差 <= 80ms、计划时长差 <= 150ms、ebur128 响度与真峰值。"""

    path = Path(video_path)
    probe = probe_media(path)
    warnings: list[str] = []

    av_diff_ms: int | None = None
    av_sync_ok = True
    if probe.has_video and probe.has_audio:
        v_dur = probe.video_duration_ms if probe.video_duration_ms is not None else probe.duration_ms
        a_dur = probe.audio_duration_ms if probe.audio_duration_ms is not None else probe.duration_ms
        av_diff_ms = abs(v_dur - a_dur)
        if av_diff_ms > 80:
            av_sync_ok = False
            warnings.append(f"音画时长偏差 {av_diff_ms}ms 超过 80ms 阈值")

    duration_diff_ms: int | None = None
    duration_ok = True
    if expected_duration_ms is not None:
        duration_diff_ms = abs(probe.duration_ms - int(expected_duration_ms))
        if duration_diff_ms > 150:
            duration_ok = False
            warnings.append(f"实测时长 {probe.duration_ms}ms 与计划时长 {expected_duration_ms}ms 偏差超过 150ms")

    measured_lufs: float | None = None
    measured_tp: float | None = None
    loudness_ok: bool | None = None
    if probe.has_audio:
        meas = measure_ebur128(path)
        measured_lufs = round(meas.integrated_lufs, 2)
        measured_tp = round(meas.true_peak_dbtp, 2)
        lufs_in_range = abs(meas.integrated_lufs - target_lufs) <= lufs_tolerance
        tp_in_range = meas.true_peak_dbtp <= tp_ceiling_dbtp
        loudness_ok = lufs_in_range and tp_in_range
        if not lufs_in_range:
            warnings.append(
                f"综合响度 {meas.integrated_lufs:.2f} LUFS 超出目标 {target_lufs:.1f} ± {lufs_tolerance:.1f} LUFS"
            )
        if not tp_in_range:
            warnings.append(f"真峰值 {meas.true_peak_dbtp:.2f} dBTP 超过红线 {tp_ceiling_dbtp:.1f} dBTP")

    return {
        "has_video": probe.has_video,
        "has_audio": probe.has_audio,
        "duration_ms": probe.duration_ms,
        "expected_duration_ms": expected_duration_ms,
        "duration_diff_ms": duration_diff_ms,
        "duration_ok": duration_ok,
        "av_sync_diff_ms": av_diff_ms,
        "av_sync_ok": av_sync_ok,
        "measured_lufs": measured_lufs,
        "measured_true_peak_dbtp": measured_tp,
        "loudness_ok": loudness_ok,
        "warnings": warnings,
    }


def _cut_time_ms(cut: dict[str, Any]) -> int:
    raw = cut.get("timeline_ms", cut.get("at_ms", 0))
    return max(0, int(round(float(raw))))


def _handoff_duration_ms(handoff: dict[str, Any]) -> int:
    edited = handoff.get("edited") if isinstance(handoff.get("edited"), dict) else {}
    if edited.get("duration_ms") is not None:
        return int(edited["duration_ms"])
    video = handoff.get("video") if isinstance(handoff.get("video"), dict) else {}
    if video.get("duration_ms") is not None:
        return int(video["duration_ms"])
    segs = handoff.get("segments") or []
    return max((int(s.get("end_ms", 0)) for s in segs if isinstance(s, dict)), default=0)


def _collect_handoff_tokens(handoff: dict[str, Any]) -> list[dict[str, Any]]:
    tokens: list[dict[str, Any]] = []
    for seg in handoff.get("segments") or []:
        if not isinstance(seg, dict):
            continue
        seg_id = str(seg.get("source_segment_id") or seg.get("id") or "")
        seg_tokens = seg.get("tokens") or []
        if seg_tokens:
            for tok in seg_tokens:
                if not isinstance(tok, dict):
                    continue
                text = str(tok.get("text") or "").strip()
                if not text:
                    continue
                tokens.append(
                    {
                        "text": text,
                        "start_ms": int(tok.get("start_ms", seg.get("start_ms", 0))),
                        "end_ms": int(tok.get("end_ms", seg.get("end_ms", 0))),
                        "segment_id": seg_id,
                    }
                )
        elif str(seg.get("text") or "").strip():
            tokens.append(
                {
                    "text": str(seg["text"]).strip(),
                    "start_ms": int(seg.get("start_ms", 0)),
                    "end_ms": int(seg.get("end_ms", 0)),
                    "segment_id": seg_id,
                }
            )
    tokens.sort(key=lambda t: t["start_ms"])
    return tokens


def build_seam_windows(
    handoff: dict[str, Any],
    *,
    window_ms: int = 1500,
    max_seams: int = 60,
) -> list[SeamWindow]:
    """围绕 handoff.cuts[] 生成 ±1.5s 探测窗并合并重叠窗，按时间序提取窗口内核心预期词。"""

    raw_cuts = [c for c in (handoff.get("cuts") or []) if isinstance(c, dict)]
    if not raw_cuts:
        return []

    dur_ms = _handoff_duration_ms(handoff)
    indexed_cuts: list[tuple[int, dict[str, Any]]] = [
        (int(c.get("cut_index", idx)), c) for idx, c in enumerate(raw_cuts)
    ]

    # 接缝超限时优先抽检高风险接缝（word_cut / reorder / sentence_cut 且删减量更大）
    if len(indexed_cuts) > max_seams:
        kind_priority = {"word_cut": 3, "reorder": 3, "sentence_cut": 2, "gap_compact": 1}
        indexed_cuts.sort(
            key=lambda item: (
                -(kind_priority.get(str(item[1].get("kind") or ""), 1)),
                -int(item[1].get("gap_removed_ms", item[1].get("removed_source_ms", 0)) or 0),
                _cut_time_ms(item[1]),
            )
        )
        indexed_cuts = indexed_cuts[:max_seams]

    indexed_cuts.sort(key=lambda item: _cut_time_ms(item[1]))

    merged_raw: list[dict[str, Any]] = []
    for c_idx, cut in indexed_cuts:
        at = _cut_time_ms(cut)
        ws = max(0, at - window_ms)
        we = min(dur_ms, at + window_ms) if dur_ms > 0 else (at + window_ms)
        if we <= ws:
            continue
        if merged_raw and ws <= merged_raw[-1]["end_ms"]:
            merged_raw[-1]["end_ms"] = max(merged_raw[-1]["end_ms"], we)
            merged_raw[-1]["cut_indices"].append(c_idx)
            merged_raw[-1]["cut_at_ms"].append(at)
        else:
            merged_raw.append(
                {
                    "start_ms": ws,
                    "end_ms": we,
                    "cut_indices": [c_idx],
                    "cut_at_ms": [at],
                }
            )

    all_tokens = _collect_handoff_tokens(handoff)
    windows: list[SeamWindow] = []
    for win_idx, item in enumerate(merged_raw):
        ws = item["start_ms"]
        we = item["end_ms"]
        edge_margin = 150 if (we - ws) >= 450 else 0
        core_s = ws + edge_margin
        core_e = we - edge_margin
        win_tokens = [
            tok
            for tok in all_tokens
            if tok["start_ms"] >= core_s and tok["end_ms"] <= core_e
        ]
        # 边界过紧兜底取任何重叠词
        if not win_tokens:
            win_tokens = [tok for tok in all_tokens if tok["end_ms"] > ws and tok["start_ms"] < we]
        expected_text = "".join(tok["text"] for tok in win_tokens)
        windows.append(
            SeamWindow(
                window_index=win_idx,
                cut_indices=item["cut_indices"],
                cut_at_ms=item["cut_at_ms"],
                start_ms=ws,
                end_ms=we,
                expected_text=expected_text,
                expected_tokens=win_tokens,
            )
        )
    return windows


def _build_char_timeline(tokens: list[dict[str, Any]]) -> tuple[str, list[int], list[str | None]]:
    chars: list[str] = []
    times: list[int] = []
    seg_ids: list[str | None] = []
    for tok in tokens:
        norm = canonical_qa_text(str(tok.get("text") or ""), normalize_homophones=True)
        if not norm:
            continue
        ts = int(tok.get("start_ms", 0))
        te = max(ts + 1, int(tok.get("end_ms", ts + 1)))
        n = len(norm)
        for i, ch in enumerate(norm):
            mid = ts + int(round((te - ts) * (i + 0.5) / n))
            chars.append(ch)
            times.append(mid)
            seg_ids.append(str(tok["segment_id"]) if tok.get("segment_id") else None)
    return "".join(chars), times, seg_ids


def compare_seam_window(
    window: SeamWindow,
    heard_tokens: list[dict[str, Any]],
    handoff_cuts: list[dict[str, Any]],
) -> tuple[list[SeamDefect], int, int]:
    """比对单个接缝窗的预期词与 ASR 实听词，定位吃字 (swallowed_word) 与残音 (residual_tail) 及 nudge 建议。

    返回 (defects, dropped_chars, ref_chars)。
    """

    ref_str, ref_times, _ref_sids = _build_char_timeline(window.expected_tokens)
    hyp_str, hyp_times, _hyp_sids = _build_char_timeline(heard_tokens)
    if not ref_str:
        return [], 0, 0

    cuts_by_idx = {
        int(c.get("cut_index", idx)): c
        for idx, c in enumerate(handoff_cuts)
        if isinstance(c, dict)
    }

    def _nearest_cut(pos_ms: int) -> tuple[int, int, int]:
        best_cidx = window.cut_indices[0]
        best_at = window.cut_at_ms[0]
        best_dist = abs(pos_ms - best_at)
        for cidx, at in zip(window.cut_indices, window.cut_at_ms):
            d = abs(pos_ms - at)
            if d < best_dist:
                best_dist = d
                best_cidx = cidx
                best_at = at
        return best_cidx, best_at, best_dist

    defects: list[SeamDefect] = []
    dropped_chars = 0
    opcodes = SequenceMatcher(None, ref_str, hyp_str, autojunk=False).get_opcodes()

    for tag, a0, a1, b0, b1 in opcodes:
        if tag == "equal":
            continue
        expected_frag = ref_str[a0:a1]
        heard_frag = hyp_str[b0:b1]

        # 估计差异中心时刻
        if a1 > a0:
            mid_pos_ms = (ref_times[a0] + ref_times[a1 - 1]) // 2
        elif b1 > b0:
            mid_pos_ms = (hyp_times[b0] + hyp_times[b1 - 1]) // 2
        else:
            continue

        cut_idx, cut_at, dist_ms = _nearest_cut(mid_pos_ms)
        cut_meta = cuts_by_idx.get(cut_idx, {})
        left_sid = cut_meta.get("source_segment_before")
        right_sid = cut_meta.get("source_segment_after")

        # 1. 吃字判定（delete 或净丢字的 replace）
        if tag == "delete" or (tag == "replace" and (a1 - a0) > (b1 - b0)):
            lost = (a1 - a0) if tag == "delete" else ((a1 - a0) - (b1 - b0))
            dropped_chars += lost
            if dist_ms <= 600:
                severity: Literal["error", "warn"] | None = None
                if lost >= 2:
                    severity = "error"
                elif lost == 1 and dist_ms <= 250:
                    severity = "warn"
                if severity is not None:
                    nudge: dict[str, Any] | None = None
                    if mid_pos_ms <= cut_at and left_sid:
                        nudge = {"segment_id": str(left_sid), "end_ms": 60}
                    elif right_sid:
                        nudge = {"segment_id": str(right_sid), "start_ms": -60}
                    defects.append(
                        SeamDefect(
                            cut_index=cut_idx,
                            at_ms=cut_at,
                            severity=severity,
                            kind="swallowed_word",
                            expected_fragment=expected_frag,
                            heard_fragment=heard_frag,
                            char_distance_ms=dist_ms,
                            left_segment_id=str(left_sid) if left_sid else None,
                            right_segment_id=str(right_sid) if right_sid else None,
                            suggest_nudge=nudge,
                        )
                    )
        # 2. 残音 / 回弹字判定（insert >= 2 字且紧邻接缝 <= 400ms）
        elif tag == "insert" and (b1 - b0) >= 2 and dist_ms <= 400:
            nudge = None
            if mid_pos_ms <= cut_at and left_sid:
                nudge = {"segment_id": str(left_sid), "end_ms": -60}
            elif right_sid:
                nudge = {"segment_id": str(right_sid), "start_ms": 60}
            defects.append(
                SeamDefect(
                    cut_index=cut_idx,
                    at_ms=cut_at,
                    severity="warn",
                    kind="residual_tail",
                    expected_fragment="",
                    heard_fragment=heard_frag,
                    char_distance_ms=dist_ms,
                    left_segment_id=str(left_sid) if left_sid else None,
                    right_segment_id=str(right_sid) if right_sid else None,
                    suggest_nudge=nudge,
                )
            )

    return defects, dropped_chars, len(ref_str)


def _extract_window_wav(
    video_path: Path,
    start_ms: int,
    end_ms: int,
    out_wav: Path,
    *,
    timeout_seconds: int = 120,
) -> Path:
    ffmpeg = resolve_media_tool("ffmpeg")
    dur_s = max(0.05, (end_ms - start_ms) / 1000.0)
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        "-ss",
        f"{start_ms / 1000.0:.3f}",
        "-t",
        f"{dur_s:.3f}",
        "-i",
        str(video_path),
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-sample_fmt",
        "s16",
        str(out_wav),
    ]
    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout_seconds,
    )
    if proc.returncode != 0 or not out_wav.exists():
        tail = "\n".join((proc.stderr or "").strip().splitlines()[-8:])
        raise RuntimeError(f"抽取接缝短窗音频失败（{start_ms}-{end_ms}ms, exit {proc.returncode}）：{tail}")
    return out_wav


def concat_wavs_with_silence(
    wav_paths: list[Path],
    output_wav: Path,
    *,
    separator_ms: int = _CLOUD_BATCH_SEPARATOR_MS,
) -> list[tuple[int, int]]:
    """纯 stdlib 将多个 16kHz mono s16 短窗 WAV 以 1.2s 数字静音拼接为单条批处理音频，返回各窗时间槽 [(slot_s, slot_e)]。"""

    if not wav_paths:
        return []
    sample_rate = 16000
    silence_frames = int(round(sample_rate * separator_ms / 1000.0))
    silence_bytes = b"\x00\x00" * silence_frames

    slots: list[tuple[int, int]] = []
    cursor_frames = 0
    output_wav.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(output_wav), "wb") as out_wf:
        out_wf.setnchannels(1)
        out_wf.setsampwidth(2)
        out_wf.setframerate(sample_rate)
        for idx, wav_p in enumerate(wav_paths):
            if idx > 0:
                out_wf.writeframes(silence_bytes)
                cursor_frames += silence_frames
            with wave.open(str(wav_p), "rb") as in_wf:
                raw = in_wf.readframes(in_wf.getnframes())
                n_frames = len(raw) // 2
            slot_s_ms = int(round(cursor_frames * 1000.0 / sample_rate))
            slot_e_ms = int(round((cursor_frames + n_frames) * 1000.0 / sample_rate))
            out_wf.writeframes(raw)
            slots.append((slot_s_ms, slot_e_ms))
            cursor_frames += n_frames
    return slots


def _tokens_from_asr_result(asr_result: dict[str, Any]) -> list[dict[str, Any]]:
    transcript = asr_result.get("transcript") if isinstance(asr_result.get("transcript"), dict) else asr_result
    tokens: list[dict[str, Any]] = []
    for seg in transcript.get("segments") or []:
        if not isinstance(seg, dict):
            continue
        seg_toks = seg.get("tokens") or []
        if seg_toks:
            for tok in seg_toks:
                if isinstance(tok, dict) and str(tok.get("text") or "").strip():
                    tokens.append(
                        {
                            "text": str(tok["text"]).strip(),
                            "start_ms": int(tok.get("start_ms", 0)),
                            "end_ms": int(tok.get("end_ms", 0)),
                        }
                    )
        elif str(seg.get("text") or "").strip():
            tokens.append(
                {
                    "text": str(seg["text"]).strip(),
                    "start_ms": int(seg.get("start_ms", 0)),
                    "end_ms": int(seg.get("end_ms", 0)),
                }
            )
    tokens.sort(key=lambda t: t["start_ms"])
    return tokens


def map_batch_tokens_to_windows(
    batch_tokens: list[dict[str, Any]],
    windows: list[SeamWindow],
    slots: list[tuple[int, int]],
) -> list[list[dict[str, Any]]]:
    """按拼接槽位将单次批处理转写出的 tokens 精确还原回各个 SeamWindow 的成片时间坐标。"""

    per_window: list[list[dict[str, Any]]] = [[] for _ in windows]
    for tok in batch_tokens:
        mid = (tok["start_ms"] + tok["end_ms"]) // 2
        for idx, (slot_s, slot_e) in enumerate(slots):
            # 允许前后 150ms 静音缓冲吸附归属
            if (slot_s - 150) <= mid <= (slot_e + 150):
                offset = windows[idx].start_ms - slot_s
                per_window[idx].append(
                    {
                        "text": tok["text"],
                        "start_ms": max(windows[idx].start_ms, tok["start_ms"] + offset),
                        "end_ms": max(windows[idx].start_ms + 1, tok["end_ms"] + offset),
                    }
                )
                break
    return per_window


def verify_seams_with_asr(
    video_path: str | Path,
    handoff: dict[str, Any],
    *,
    asr_runner: Any,
    work_dir: Path,
    window_ms: int = 1500,
    max_seams: int = 60,
    batch_for_cloud: bool = True,
) -> dict[str, Any]:
    """仅抽取接缝 ±1.5s 短窗音频送入 ASR 回检，精准定位吃字与残音。"""

    vid_path = Path(video_path)
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)

    raw_cuts = [c for c in (handoff.get("cuts") or []) if isinstance(c, dict)]
    if not raw_cuts:
        return {
            "seam_asr_status": "pass",
            "windows_checked": 0,
            "cuts_total": 0,
            "sampled": False,
            "dropped_ratio": 0.0,
            "defects": [],
            "windows": [],
        }

    windows = build_seam_windows(handoff, window_ms=window_ms, max_seams=max_seams)
    sampled = len(raw_cuts) > max_seams

    wav_paths: list[Path] = []
    for win in windows:
        wp = work_dir / f"seam_{win.window_index:03d}.wav"
        _extract_window_wav(vid_path, win.start_ms, win.end_ms, wp)
        wav_paths.append(wp)

    # 双模高效路由：本地批处理单次加载模型 vs 云端 1.2s 静音拼接单次 API 调用
    per_window_tokens: list[list[dict[str, Any]]]
    if hasattr(asr_runner, "transcribe_batch"):
        batch_results = asr_runner.transcribe_batch(wav_paths, work_dir / "asr_batch", source_video=str(vid_path))
        per_window_tokens = []
        for win, res in zip(windows, batch_results):
            rel_tokens = _tokens_from_asr_result(res)
            per_window_tokens.append(
                [
                    {
                        "text": t["text"],
                        "start_ms": win.start_ms + t["start_ms"],
                        "end_ms": win.start_ms + t["end_ms"],
                    }
                    for t in rel_tokens
                ]
            )
    elif batch_for_cloud:
        batch_wav = work_dir / "qa_seams_batch.wav"
        slots = concat_wavs_with_silence(wav_paths, batch_wav)
        res = asr_runner.transcribe(batch_wav, work_dir / "asr_cloud_batch", source_video=str(vid_path))
        batch_tokens = _tokens_from_asr_result(res)
        per_window_tokens = map_batch_tokens_to_windows(batch_tokens, windows, slots)
    else:
        per_window_tokens = []
        for win, wp in zip(windows, wav_paths):
            res = asr_runner.transcribe(wp, work_dir / f"asr_win_{win.window_index:03d}", source_video=str(vid_path))
            rel_tokens = _tokens_from_asr_result(res)
            per_window_tokens.append(
                [
                    {
                        "text": t["text"],
                        "start_ms": win.start_ms + t["start_ms"],
                        "end_ms": win.start_ms + t["end_ms"],
                    }
                    for t in rel_tokens
                ]
            )

    all_defects: list[SeamDefect] = []
    total_dropped = 0
    total_ref = 0
    for win, heard_toks in zip(windows, per_window_tokens):
        defects, dropped, ref_len = compare_seam_window(win, heard_toks, raw_cuts)
        all_defects.extend(defects)
        total_dropped += dropped
        total_ref += ref_len

    error_count = sum(1 for d in all_defects if d.severity == "error")
    warn_count = sum(1 for d in all_defects if d.severity == "warn")
    if error_count > 0:
        seam_status: QaStatus = "fail"
    elif warn_count > 0:
        seam_status = "warn"
    else:
        seam_status = "pass"

    return {
        "seam_asr_status": seam_status,
        "windows_checked": len(windows),
        "cuts_total": len(raw_cuts),
        "sampled": sampled,
        "dropped_ratio": round(total_dropped / max(1, total_ref), 4),
        "error_count": error_count,
        "warn_count": warn_count,
        "defects": [d.to_dict() for d in all_defects],
        "windows": [w.to_dict() for w in windows],
    }


def run_export_qa(
    video_path: str | Path,
    *,
    handoff: dict[str, Any] | None = None,
    mode: QaMode = "full",
    asr_runner: Any | None = None,
    window_ms: int = 1500,
    max_seams: int = 60,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """执行导出后自动回检（fast: 空解码 + 技术/响度校验；full: 叠加接缝 ±1.5s ASR 防吃字对比）。"""

    vid_path = Path(video_path)
    checked_at = datetime.now().astimezone().isoformat(timespec="seconds")
    warnings: list[str] = []

    decode = check_decode_integrity(vid_path)
    expected_dur = _handoff_duration_ms(handoff) if isinstance(handoff, dict) else None
    audio_cfg = handoff.get("audio") if isinstance(handoff, dict) and isinstance(handoff.get("audio"), dict) else {}
    target_lufs = float(audio_cfg.get("target_lufs") or -16.0)

    technical = (
        check_technical_specs(
            vid_path,
            expected_duration_ms=expected_dur if expected_dur and expected_dur > 0 else None,
            target_lufs=target_lufs,
        )
        if decode["decode_ok"]
        else {
            "has_video": False,
            "has_audio": False,
            "duration_ms": 0,
            "av_sync_ok": False,
            "duration_ok": False,
            "loudness_ok": False,
            "warnings": ["视频解码失败，跳过技术规格检查"],
        }
    )
    warnings.extend(technical.get("warnings") or [])

    seam_asr: dict[str, Any] | None = None
    if mode == "full":
        if not decode["decode_ok"]:
            seam_asr = {"seam_asr_status": "skipped_decode_error", "windows_checked": 0, "defects": []}
        elif handoff is None:
            warnings.append("缺少 handoff.json，已跳过接缝 ASR 比对")
            seam_asr = {"seam_asr_status": "skipped_no_handoff", "windows_checked": 0, "defects": []}
        elif asr_runner is None:
            warnings.append("未提供 ASR Runner，已跳过接缝 ASR 比对")
            seam_asr = {"seam_asr_status": "skipped_no_asr", "windows_checked": 0, "defects": []}
        else:
            if work_dir is not None:
                seam_asr = verify_seams_with_asr(
                    vid_path,
                    handoff,
                    asr_runner=asr_runner,
                    work_dir=Path(work_dir),
                    window_ms=window_ms,
                    max_seams=max_seams,
                )
            else:
                with tempfile.TemporaryDirectory(prefix="talkcut-qa-") as tmp_dir:
                    seam_asr = verify_seams_with_asr(
                        vid_path,
                        handoff,
                        asr_runner=asr_runner,
                        work_dir=Path(tmp_dir),
                        window_ms=window_ms,
                        max_seams=max_seams,
                    )

    # 汇总总体状态
    overall: QaStatus = "pass"
    if not decode["decode_ok"]:
        overall = "fail"
    elif seam_asr is not None and seam_asr.get("seam_asr_status") == "fail":
        overall = "fail"
    elif (
        technical.get("av_sync_ok") is False
        or technical.get("duration_ok") is False
        or technical.get("loudness_ok") is False
        or (seam_asr is not None and seam_asr.get("seam_asr_status") == "warn")
    ):
        overall = "warn"

    return {
        "schema_version": "talkcut.qa_report/v1",
        "video_path": str(vid_path),
        "mode": mode,
        "status": overall,
        "checked_at": checked_at,
        "decode_ok": decode["decode_ok"],
        "corrupt_frames": decode["corrupt_frames"],
        "loudness_ok": technical.get("loudness_ok"),
        "av_sync_ok": technical.get("av_sync_ok"),
        "decode": decode,
        "technical": technical,
        "seam_asr": seam_asr,
        "warnings": warnings,
    }


__all__ = [
    "QaMode",
    "QaStatus",
    "SeamDefect",
    "SeamWindow",
    "build_seam_windows",
    "check_decode_integrity",
    "check_technical_specs",
    "compare_seam_window",
    "concat_wavs_with_silence",
    "map_batch_tokens_to_windows",
    "run_export_qa",
    "verify_seams_with_asr",
]
