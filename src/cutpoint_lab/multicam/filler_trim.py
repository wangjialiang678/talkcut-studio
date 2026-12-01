"""多机位声道级全类别去口癖微切引擎（纯 Layer 1 标准库 + 系统 FFmpeg/FFprobe + wave/struct）。

核心流水线：
1. 读取 `handoff.json`（词级 `segments[].tokens[]` / `words[]`）、`edited.mp4` 及可选 `multicam_plan.json` / `camera_plan.json`；
2. 调用增强版 `studio.filler_detect.detect_detailed()` 扫描全片 5 类口癖，筛出 `safe_audio_cut=True` 的待切口癖并自动合并间隙 `< 80ms` 的连发口癖；
3. 从 `edited.mp4` 抽取 16kHz 单声道临时 PCM WAV，使用 Python 内置 `wave` + `struct` 在每个切点 `±45ms` 窗内按 `5ms` 滑窗计算真实 RMS 能量，
   将下刀点精准吸附到声学谷底（同时严守绝不侵入相邻保留词的核心发音段）；
4. 计算 `keep_intervals`，执行高精度单遍（超多段自动分批零 OOM）FFmpeg 裁剪 + 切点 `10ms` 等功率交叉淡化（`acrossfade=ns=...:c1=qsin:c2=qsin`，
   自动对称预留 `±5ms` 维持 0ms 音画漂移），优先使用 `h264_videotoolbox` 硬编并兼容 FFmpeg 9.1 `-/filter_complex`；
5. 保留原始 `edited.raw.mp4` 备份绝不毁源，原子替换目标视频（或写入新 cut 目录）；
6. 100% 同步重映射 `handoff.json`（segments/tokens/chapters/cuts/edited/fingerprints）、`edited.srt`、
   `multicam_plan.json`（shots/pieces/markers/chapters）与 `camera_plan.json`（shots/duration_ms），
   强制通过全部 `contracts.validate_contract` 强校验并输出审计报告 `filler_trim_report.json`。
"""

from __future__ import annotations

import array
import bisect
import contextlib
import copy
import math
import os
import re
import shutil
import struct
import subprocess
import tempfile
import uuid
import wave
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from typing import Any

from ..contracts import (
    SCHEMA_CAMERA_PLAN,
    SCHEMA_HANDOFF,
    SCHEMA_MULTICAM_PLAN,
    atomic_write_json,
    canonical_sha256,
    file_sha256,
    read_json,
    validate_contract,
)
from ..cut_resolver import cut_write_lock
from ..cutability import DEFAULT_MIN_VALLEY_CONTRAST_DB, evaluate_token_cutability
from ..features import AudioFrame
from ..hw_encoder import filter_complex_script_flag, pick_video_encoder
from ..prep.probe import MediaProbeReport, probe_media, resolve_media_tool
from ..studio.filler_detect import DEFAULT_MIN_AUDIO_CUT_MS, detect_detailed
from .director import compute_plan_sha256


DEFAULT_MERGE_GAP_MS = 80
DEFAULT_RMS_SEARCH_WINDOW_MS = 45
DEFAULT_RMS_STEP_MS = 5
DEFAULT_CROSSFADE_MS = 10.0
MIN_CROSSFADE_MS = 8.0
MAX_CROSSFADE_MS = 15.0
DEFAULT_MIN_KEEP_MS = 25
DEFAULT_MIN_CUT_MS = 40
DEFAULT_LOCK_TIMEOUT_S = 15.0
MAX_SINGLE_PASS_KEEP_SEGMENTS = 28
BATCH_VIDEO_KEEP_SEGMENTS = 24
REPORT_SCHEMA_VERSION = "talkcut.filler_trim_report/v1"
_RAW_SNAPSHOT_DIRNAME = ".filler_trim_raw_snapshot"
_RAW_SNAPSHOT_MANIFEST = "snapshot.json"
_TXN_JOURNAL_FILENAME = ".filler_trim_txn.json"

_LEADING_ORPHAN_PUNCT_RE = re.compile(r"^[，,、；;：:。！？!?]+")
_DUP_PUNCT_RE = re.compile(r"([，,、；;：:。！？!?])\1+")


class FillerTrimError(RuntimeError):
    """声道级去口癖微切执行失败。"""


def _now_iso_tz() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _rel_posix(target: Path, base_dir: Path | None) -> str:
    if base_dir is not None:
        try:
            return Path(os.path.relpath(target.resolve(), base_dir.resolve())).as_posix()
        except ValueError:
            pass
    return target.name


def _escape_concat_path(path: Path) -> str:
    return path.resolve().as_posix().replace("'", "'\\''")


def _extract_time_ms(item: Mapping[str, Any], ms_keys: Sequence[str], sec_keys: Sequence[str]) -> int | None:
    for key in ms_keys:
        val = item.get(key)
        if val is not None:
            return int(round(float(val)))
    for key in sec_keys:
        val = item.get(key)
        if val is not None:
            return int(round(float(val) * 1000.0))
    return None


def _get_segment_tokens(seg: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw = seg.get("tokens")
    if not isinstance(raw, list) or not raw:
        raw = seg.get("words")
    if not isinstance(raw, list):
        return []
    tokens: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        text = item.get("text")
        if text is None:
            text = item.get("word", "")
        s_ms = _extract_time_ms(item, ("start_ms", "begin_ms"), ("start", "begin"))
        e_ms = _extract_time_ms(item, ("end_ms",), ("end",))
        if s_ms is None or e_ms is None or e_ms <= s_ms:
            continue
        tok = dict(item)
        tok["text"] = str(text or "")
        tok["start_ms"] = s_ms
        tok["end_ms"] = e_ms
        tokens.append(tok)
    return tokens


# ============ 1. 真实 RMS 声学能量谷底吸附（纯 stdlib wave + struct） ============


def _extract_mono_16k_wav(
    video_path: Path,
    output_wav: Path,
    *,
    ffmpeg_bin: str,
    timeout_seconds: int = 180,
) -> Path:
    """用系统 FFmpeg 抽取 16kHz 单声道 16-bit PCM WAV 用于快速声学 RMS 谷底扫描（强制对齐容器零点 PTS）。"""
    output_wav.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(video_path),
        "-vn",
        "-af",
        "aresample=async=1:first_pts=0",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-c:a",
        "pcm_s16le",
        str(output_wav),
    ]
    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout_seconds,
    )
    if proc.returncode != 0 or not output_wav.is_file() or output_wav.stat().st_size <= 44:
        tail = "\n".join((proc.stderr or "").strip().splitlines()[-8:])
        raise FillerTrimError(f"抽取 16kHz 单声道 WAV 失败（exit {proc.returncode}）：{tail}")
    return output_wav


class WaveRmsSampler:
    """基于 Python 内置 `wave` + `struct`/`array` 的零重依赖声学 RMS 谷底探测采样器。"""

    def __init__(self, wav_path: str | Path) -> None:
        self.wav_path = Path(wav_path)
        with wave.open(str(self.wav_path), "rb") as wf:
            self.channels = wf.getnchannels()
            self.sample_width = wf.getsampwidth()
            self.sample_rate = wf.getframerate()
            self.n_frames = wf.getnframes()
            raw = wf.readframes(self.n_frames)

        if self.sample_rate <= 0 or self.n_frames <= 0:
            self._samples = array.array("h")
            self.duration_ms = 0
            return

        if self.sample_width == 2:
            arr = array.array("h")
            arr.frombytes(raw)
            # WAV PCM 规范为小端，检查本机字节序
            if struct.pack("=h", 1) != struct.pack("<h", 1):
                arr.byteswap()
            if self.channels == 1:
                self._samples = arr
            else:
                # 多声道下混为单声道均值
                mono = array.array("h", [0] * self.n_frames)
                ch = self.channels
                for i in range(self.n_frames):
                    base = i * ch
                    mono[i] = int(sum(arr[base : base + ch]) / ch)
                self._samples = mono
        else:
            # 兼容 8-bit 或 24/32-bit PCM：用 struct 解包归一化至 16-bit 量程
            mono = array.array("h", [0] * self.n_frames)
            step = self.sample_width * self.channels
            for i in range(self.n_frames):
                off = i * step
                if self.sample_width == 1:
                    val = (struct.unpack_from("<B", raw, off)[0] - 128) * 256
                elif self.sample_width == 4:
                    val = struct.unpack_from("<i", raw, off)[0] >> 16
                else:
                    # 24-bit signed little endian
                    b0, b1, b2 = raw[off], raw[off + 1], raw[off + 2]
                    raw24 = b0 | (b1 << 8) | (b2 << 16)
                    if raw24 & 0x800000:
                        raw24 -= 0x1000000
                    val = raw24 >> 8
                mono[i] = max(-32768, min(32767, int(val)))
            self._samples = mono

        self.duration_ms = int(round((len(self._samples) * 1000.0) / float(self.sample_rate)))
        self._frames_cache: dict[tuple[int, int], list[AudioFrame]] = {}

    def to_audio_frames(
        self,
        *,
        frame_ms: int = 10,
        step_ms: int = DEFAULT_RMS_STEP_MS,
    ) -> list[AudioFrame]:
        """将采样器 PCM 缓冲转为 `AudioFrame` RMS 序列（供声学可切性谷峰比门控复用）。"""
        f_ms = max(1, int(frame_ms))
        s_ms = max(1, int(step_ms))
        cache_key = (f_ms, s_ms)
        cached = self._frames_cache.get(cache_key)
        if cached is not None:
            return cached

        n = len(self._samples)
        sr = self.sample_rate
        if n == 0 or sr <= 0:
            self._frames_cache[cache_key] = []
            return []

        win_samples = max(1, int(round(f_ms * sr / 1000.0)))
        step_samples = max(1, int(round(s_ms * sr / 1000.0)))
        sumprod = getattr(math, "sumprod", None)
        inv_sq = 1.0 / (32768.0 * 32768.0)

        frames: list[AudioFrame] = []
        pos = 0
        while pos < n:
            end_i = min(n, pos + win_samples)
            chunk = self._samples[pos:end_i]
            if chunk:
                total_sq = sumprod(chunk, chunk) if sumprod else sum(v * v for v in chunk)
                mean_sq = (total_sq * inv_sq) / float(len(chunk))
                rms_db = -120.0 if mean_sq <= 0.0 else (20.0 * math.log10(max(math.sqrt(mean_sq), 1e-9)))
                start_t = int(round(pos * 1000.0 / float(sr)))
                end_t = int(round(end_i * 1000.0 / float(sr)))
                frames.append(AudioFrame(start_ms=start_t, end_ms=max(start_t + 1, end_t), rms_db=rms_db))
            if end_i >= n:
                break
            pos += step_samples

        self._frames_cache[cache_key] = frames
        return frames

    def window_rms(self, center_ms: int, window_ms: int = DEFAULT_RMS_STEP_MS) -> float:
        """计算以 `center_ms` 为中心、宽 `window_ms` 的归一化 RMS 能量（0.0 ~ 1.0）。"""
        n = len(self._samples)
        if n == 0 or self.sample_rate <= 0:
            return 0.0
        half_samples = max(1, int(round((window_ms * 0.5) * self.sample_rate / 1000.0)))
        center_idx = int(round(center_ms * self.sample_rate / 1000.0))
        lo = max(0, center_idx - half_samples)
        hi = min(n, center_idx + half_samples)
        if hi <= lo:
            lo = max(0, min(n - 1, center_idx))
            hi = lo + 1
        chunk = self._samples[lo:hi]
        inv = 1.0 / 32768.0
        mean_sq = sum((s * inv) ** 2 for s in chunk) / float(len(chunk))
        return math.sqrt(mean_sq)

    @staticmethod
    def rms_to_db(rms: float) -> float:
        return round(20.0 * math.log10(max(float(rms), 1e-7)), 2)

    def snap_to_valley(
        self,
        target_ms: int,
        *,
        lo_ms: int,
        hi_ms: int,
        search_window_ms: int = DEFAULT_RMS_SEARCH_WINDOW_MS,
        step_ms: int = DEFAULT_RMS_STEP_MS,
    ) -> tuple[int, float] | None:
        """在合法保护窗 `[lo_ms, hi_ms]` 与 `target_ms ± search_window_ms` 的交集内，按 `step_ms` 滑窗寻找 RMS 最低谷底。

        当合法保护窗无解（`hi_ms < lo_ms` 或交集为空）时返回 `None`，严禁退回原始 `target_ms` 切入相邻保留词。
        """
        if int(hi_ms) < int(lo_ms):
            return None
        win_lo = max(0, int(lo_ms), int(target_ms) - int(search_window_ms))
        win_hi = min(self.duration_ms, int(hi_ms), int(target_ms) + int(search_window_ms))
        if win_hi < win_lo:
            return None
        if win_hi == win_lo:
            return int(win_lo), self.window_rms(int(win_lo), window_ms=step_ms)

        step = max(1, int(step_ms))
        candidates: list[int] = list(range(win_lo, win_hi + 1, step))
        if win_hi not in candidates:
            candidates.append(win_hi)
        if win_lo <= target_ms <= win_hi and target_ms not in candidates:
            candidates.append(target_ms)

        scored: list[tuple[float, int, int]] = []
        for t in candidates:
            rms = self.window_rms(t, window_ms=step)
            scored.append((rms, abs(t - target_ms), t))

        min_rms = min(item[0] for item in scored)
        # 在同等静音平坦谷底内优先选离原始边界最近的点，避免无谓偏移
        flat_tol = max(1e-5, min_rms * 0.05)
        near_min = [item for item in scored if item[0] <= min_rms + flat_tol]
        near_min.sort(key=lambda item: (item[1], item[0], item[2]))
        best_rms, _dist, best_t = near_min[0]
        return int(best_t), float(best_rms)


# ============ 2. 规划与区间合并 ============


def plan_filler_trims(
    handoff: Mapping[str, Any],
    *,
    video_path: str | Path | None = None,
    wav_sampler: WaveRmsSampler | None = None,
    total_duration_ms: int | None = None,
    min_audio_cut_ms: int = DEFAULT_MIN_AUDIO_CUT_MS,
    merge_gap_ms: int = DEFAULT_MERGE_GAP_MS,
    rms_window_ms: int = DEFAULT_RMS_SEARCH_WINDOW_MS,
    rms_step_ms: int = DEFAULT_RMS_STEP_MS,
    min_valley_contrast_db: float = DEFAULT_MIN_VALLEY_CONTRAST_DB,
    include_crutch: bool = True,
    include_restarts: bool = True,
    ffmpeg_bin: str | None = None,
    work_dir: Path | None = None,
    fps_num: int | None = None,
    fps_den: int = 1,
    source_total_frames: int | None = None,
    min_cut_ms: int = DEFAULT_MIN_CUT_MS,
) -> dict[str, Any]:
    """扫描 `handoff.json` 全部段词级时间戳，合并连发口癖并可选执行真实 RMS 声学谷底吸附。"""
    segments = list(handoff.get("segments") or [])
    edited_block = handoff.get("edited") if isinstance(handoff.get("edited"), Mapping) else {}
    inferred_dur = int(edited_block.get("duration_ms") or 0)
    if total_duration_ms is None:
        total_duration_ms = inferred_dur
    if total_duration_ms <= 0:
        max_seg_end = max((int(s.get("end_ms") or 0) for s in segments if isinstance(s, Mapping)), default=0)
        total_duration_ms = max_seg_end

    raw_audio_hits: list[dict[str, Any]] = []
    skipped_audio_cuts: list[dict[str, Any]] = []
    # 记录每个 segment 内的删除/局部净化计划，用于下游文本重映射
    segment_token_actions: dict[str, dict[str, Any]] = {}
    all_kept_tokens: list[tuple[int, int]] = []
    segments_with_tokens = 0

    prev_seg_text: str | None = None
    for seg_idx, seg in enumerate(segments):
        if not isinstance(seg, Mapping):
            continue
        seg_id = str(seg.get("id") or f"seg_{seg_idx:04d}")
        tokens = _get_segment_tokens(seg)
        if not tokens:
            prev_seg_text = str(seg.get("text") or "")
            continue
        segments_with_tokens += 1

        hits = detect_detailed(
            tokens,
            include_crutch=include_crutch,
            include_restarts=include_restarts,
            allow_full_coverage=False,
            min_audio_cut_ms=min_audio_cut_ms,
            prev_segment_text=prev_seg_text,
        )

        candidate_audio_token_indices: set[int] = set()
        text_only_remove_indices: set[int] = set()
        partial_token_edits: dict[int, str] = {}

        for hit in hits:
            s_tok = int(hit["start_token"])
            e_tok = int(hit["end_token"])
            s_ms = hit.get("start_ms")
            e_ms = hit.get("end_ms")
            dur_ms = hit.get("duration_ms")
            entry = {
                "segment_id": seg_id,
                "start_token": s_tok,
                "end_token": e_tok,
                "text": str(hit["text"]),
                "kind": str(hit["kind"]),
                "category": str(hit["category"]),
                "orig_start_ms": int(s_ms) if s_ms is not None else None,
                "orig_end_ms": int(e_ms) if e_ms is not None else None,
                "duration_ms": int(dur_ms) if dur_ms is not None else None,
                "safe_audio_cut": bool(hit["safe_audio_cut"]),
                "cut_mode": str(hit["cut_mode"]),
                "reason": str(hit.get("reason") or ""),
            }
            if hit["safe_audio_cut"] and s_ms is not None and e_ms is not None and int(e_ms) > int(s_ms):
                raw_audio_hits.append(entry)
                for idx in range(s_tok, e_tok + 1):
                    candidate_audio_token_indices.add(idx)
            else:
                entry["audio_skip_reason"] = str(hit.get("audio_skip_reason") or "protected")
                skipped_audio_cuts.append(entry)
                # 低置信/仅人工审阅项不自动从字幕删除；仅明确词内粘连或极短气口进入字幕净化
                if hit.get("partial_trim") and isinstance(hit["partial_trim"].get("edits"), list):
                    for ed in hit["partial_trim"]["edits"]:
                        t_idx = int(ed["token_index"])
                        partial_token_edits[t_idx] = str(ed["replacement_text"])
                elif not hit.get("is_subtoken", False) and not hit.get("low_confidence", False):
                    for idx in range(s_tok, e_tok + 1):
                        text_only_remove_indices.add(idx)

        for idx, tok in enumerate(tokens):
            if idx not in candidate_audio_token_indices:
                all_kept_tokens.append((int(tok["start_ms"]), int(tok["end_ms"])))

        # audio_cut_indices 延后至最终音频切口全部校验并确认保留后再登记，杜绝弃切错位删字幕
        segment_token_actions[seg_id] = {
            "audio_cut_indices": [],
            "text_only_remove_indices": sorted(text_only_remove_indices),
            "partial_edits": partial_token_edits,
        }
        prev_seg_text = str(seg.get("text") or "")

    all_kept_tokens.sort()

    # 合并相邻间隙 < merge_gap_ms 且中间无保留词的连发待切口癖
    raw_audio_hits.sort(key=lambda item: (int(item["orig_start_ms"]), int(item["orig_end_ms"])))
    merged_cuts: list[dict[str, Any]] = []
    for item in raw_audio_hits:
        s_ms = max(0, int(item["orig_start_ms"]))
        e_ms = min(total_duration_ms, int(item["orig_end_ms"])) if total_duration_ms > 0 else int(item["orig_end_ms"])
        if e_ms <= s_ms:
            continue

        if merged_cuts:
            prev = merged_cuts[-1]
            gap_ms = s_ms - int(prev["orig_end_ms"])
            if gap_ms < int(merge_gap_ms) and not _has_kept_token_between(
                all_kept_tokens, int(prev["orig_end_ms"]), s_ms
            ):
                prev["orig_end_ms"] = max(int(prev["orig_end_ms"]), e_ms)
                prev["duration_ms"] = int(prev["orig_end_ms"]) - int(prev["orig_start_ms"])
                prev["items"].append(item)
                prev["text"] = str(prev["text"]) + str(item["text"])
                if item["category"] not in prev["categories"]:
                    prev["categories"].append(item["category"])
                continue

        merged_cuts.append(
            {
                "cut_index": len(merged_cuts),
                "segment_id": item["segment_id"],
                "text": str(item["text"]),
                "category": str(item["category"]),
                "categories": [str(item["category"])],
                "orig_start_ms": s_ms,
                "orig_end_ms": e_ms,
                "duration_ms": e_ms - s_ms,
                "snapped_start_ms": s_ms,
                "snapped_end_ms": e_ms,
                "start_snap_offset_ms": 0,
                "end_snap_offset_ms": 0,
                "rms_snapped": False,
                "items": [item],
            }
        )

    # 真实 RMS 声学能量谷底吸附
    sampler = wav_sampler
    managed_tmp_dir: Path | None = None
    try:
        if sampler is None and video_path is not None and merged_cuts:
            vpath = Path(video_path)
            if vpath.is_file():
                ff = ffmpeg_bin or resolve_media_tool("ffmpeg")
                if work_dir is not None:
                    wav_dir = Path(work_dir)
                    wav_dir.mkdir(parents=True, exist_ok=True)
                else:
                    managed_tmp_dir = Path(tempfile.mkdtemp(prefix="talkcut_filler_rms_"))
                    wav_dir = managed_tmp_dir
                tmp_wav = wav_dir / "rms_scan_16k.wav"
                _extract_mono_16k_wav(vpath, tmp_wav, ffmpeg_bin=ff)
                sampler = WaveRmsSampler(tmp_wav)
                if total_duration_ms <= 0 and sampler.duration_ms > 0:
                    total_duration_ms = sampler.duration_ms

        if sampler is not None and sampler.duration_ms > 0 and merged_cuts:
            _apply_rms_valley_snapping(
                merged_cuts,
                sampler=sampler,
                kept_tokens=all_kept_tokens,
                total_duration_ms=max(total_duration_ms, sampler.duration_ms),
                search_window_ms=rms_window_ms,
                step_ms=rms_step_ms,
                min_audio_cut_ms=min_audio_cut_ms,
                min_valley_contrast_db=min_valley_contrast_db,
            )
        elif merged_cuts:
            _validate_protection_windows_without_sampler(
                merged_cuts,
                kept_tokens=all_kept_tokens,
                total_duration_ms=total_duration_ms,
                search_window_ms=rms_window_ms,
            )
    finally:
        if managed_tmp_dir is not None and managed_tmp_dir.exists():
            shutil.rmtree(managed_tmp_dir, ignore_errors=True)

    # 规范化并防止相邻吸附后出现边界交叉；任何已弃切、无谷底降级或有效切口 < min_cut_ms 的候选安全放弃并保留原音
    min_cut_threshold = max(1, int(min_cut_ms))
    final_cuts: list[dict[str, Any]] = []
    for cut in merged_cuts:
        if cut.get("aborted"):
            abort_reason = str(cut.get("abort_reason") or "rms_protection_window_unsolvable")
            for sub_item in cut.get("items") or []:
                skipped_entry = dict(sub_item)
                skipped_entry["safe_audio_cut"] = False
                skipped_entry["cut_mode"] = "aborted_audio_cut"
                skipped_entry["audio_skip_reason"] = abort_reason
                skipped_audio_cuts.append(skipped_entry)
            continue
        if cut.get("downgraded_text_only"):
            downgrade_reason = str(cut.get("downgrade_reason") or "coarticulated_no_valley")
            for sub_item in cut.get("items") or []:
                skipped_entry = dict(sub_item)
                skipped_entry["safe_audio_cut"] = False
                skipped_entry["cut_mode"] = "text_only"
                skipped_entry["action"] = "text_only"
                skipped_entry["audio_skip_reason"] = downgrade_reason
                skipped_entry["cutability_reason"] = downgrade_reason
                if cut.get("valley_contrast_db") is not None:
                    skipped_entry["valley_contrast_db"] = cut["valley_contrast_db"]
                skipped_audio_cuts.append(skipped_entry)
                seg_id = str(sub_item["segment_id"])
                action_bucket = segment_token_actions.get(seg_id)
                if action_bucket is not None:
                    rm_set = set(action_bucket.get("text_only_remove_indices") or [])
                    for tok_i in range(int(sub_item["start_token"]), int(sub_item["end_token"]) + 1):
                        rm_set.add(tok_i)
                    action_bucket["text_only_remove_indices"] = sorted(rm_set)
            continue
        cs = max(0, int(cut["snapped_start_ms"]))
        ce = min(total_duration_ms, int(cut["snapped_end_ms"])) if total_duration_ms > 0 else int(cut["snapped_end_ms"])
        if final_cuts and cs < int(final_cuts[-1]["snapped_end_ms"]):
            cs = int(final_cuts[-1]["snapped_end_ms"])
        if ce - cs < min_cut_threshold:
            for sub_item in cut.get("items") or []:
                skipped_entry = dict(sub_item)
                skipped_entry["safe_audio_cut"] = False
                skipped_entry["cut_mode"] = "aborted_audio_cut"
                skipped_entry["audio_skip_reason"] = f"snapped_cut_below_{min_cut_threshold}ms"
                skipped_audio_cuts.append(skipped_entry)
            continue
        cut["cut_index"] = len(final_cuts)
        cut["snapped_start_ms"] = cs
        cut["snapped_end_ms"] = ce
        cut["trimmed_ms"] = ce - cs
        cut["start_snap_offset_ms"] = cs - int(cut["orig_start_ms"])
        cut["end_snap_offset_ms"] = ce - int(cut["orig_end_ms"])
        final_cuts.append(cut)

    # 向外保词帧量化预检（A4）：若给定/可解析帧率，对每个切口按左 ceil / 右 floor 向外保词取整；
    # 收缩至 <= 0 帧或不足 min_cut_threshold 时自动弃切，杜绝后续帧量化侵入保留词或音字错位
    eff_fps: Fraction | None = None
    if fps_num is not None and int(fps_num) > 0:
        eff_fps = Fraction(int(fps_num), max(1, int(fps_den or 1)))
    else:
        for blk_key in ("source", "edited"):
            blk = handoff.get(blk_key)
            if isinstance(blk, Mapping) and (
                (blk.get("fps_num") and blk.get("fps_den")) or float(blk.get("fps") or 0.0) > 0
            ):
                fn, fd = resolve_fps_fraction(None, handoff)
                eff_fps = Fraction(fn, fd)
                break

    if eff_fps is not None and final_cuts and total_duration_ms > 0:
        if source_total_frames is not None and int(source_total_frames) > 0:
            plan_total_frames = int(source_total_frames)
        else:
            plan_total_frames = max(1, math.ceil(Fraction(total_duration_ms, 1000) * eff_fps))
        min_cut_frac = Fraction(min_cut_threshold, 1)
        surviving_cuts: list[dict[str, Any]] = []
        for cut in final_cuts:
            cs = int(cut["snapped_start_ms"])
            ce = int(cut["snapped_end_ms"])
            q_sf = max(0, min(math.ceil(Fraction(cs, 1000) * eff_fps), plan_total_frames))
            q_ef = max(0, min(math.floor(Fraction(ce, 1000) * eff_fps), plan_total_frames))
            q_frames = q_ef - q_sf
            q_ms_frac = Fraction(q_frames * 1000, 1) / eff_fps
            if q_frames <= 0 or q_ms_frac < min_cut_frac:
                abort_reason = (
                    "frame_quantized_cut_collapsed"
                    if q_frames <= 0
                    else f"frame_quantized_cut_below_{min_cut_threshold}ms"
                )
                for sub_item in cut.get("items") or []:
                    skipped_entry = dict(sub_item)
                    skipped_entry["safe_audio_cut"] = False
                    skipped_entry["cut_mode"] = "aborted_audio_cut"
                    skipped_entry["audio_skip_reason"] = abort_reason
                    skipped_audio_cuts.append(skipped_entry)
                continue
            q_s_ms = int(round(Fraction(q_sf * 1000, 1) / eff_fps))
            q_e_ms = int(round(Fraction(q_ef * 1000, 1) / eff_fps))
            cut["cut_index"] = len(surviving_cuts)
            cut["quantized_start_frame"] = q_sf
            cut["quantized_end_frame"] = q_ef
            cut["quantized_start_ms"] = q_s_ms
            cut["quantized_end_ms"] = q_e_ms
            cut["quantized_trimmed_ms"] = max(0, q_e_ms - q_s_ms)
            surviving_cuts.append(cut)
        final_cuts = surviving_cuts

    # 仅在最终帧量化后真实存活的音频切口确认保留之后才登记词级字幕删除动作，彻底杜绝弃切错位删字幕
    confirmed_audio_indices: dict[str, set[int]] = {}
    for cut in final_cuts:
        for sub_item in cut.get("items") or []:
            seg_id = str(sub_item["segment_id"])
            s_tok = int(sub_item["start_token"])
            e_tok = int(sub_item["end_token"])
            bucket = confirmed_audio_indices.setdefault(seg_id, set())
            for idx in range(s_tok, e_tok + 1):
                bucket.add(idx)
    for seg_id, action in segment_token_actions.items():
        action["audio_cut_indices"] = sorted(confirmed_audio_indices.get(seg_id, set()))

    keep_intervals = _compute_keep_intervals(
        [(int(c["snapped_start_ms"]), int(c["snapped_end_ms"])) for c in final_cuts],
        total_duration_ms=total_duration_ms,
    )
    kept_total_ms = sum(e - s for s, e in keep_intervals)
    trimmed_total_ms = max(0, total_duration_ms - kept_total_ms) if final_cuts else 0

    category_counts: dict[str, int] = {}
    for cut in final_cuts:
        for sub_item in cut["items"]:
            cat = str(sub_item["category"])
            category_counts[cat] = category_counts.get(cat, 0) + 1

    return {
        "schema_version": REPORT_SCHEMA_VERSION,
        "segments_total": len(segments),
        "segments_with_tokens": segments_with_tokens,
        "original_duration_ms": total_duration_ms,
        "estimated_duration_ms": kept_total_ms if keep_intervals else total_duration_ms,
        "trimmed_total_ms": trimmed_total_ms,
        "audio_cut_count": len(final_cuts),
        "raw_audio_hit_count": len(raw_audio_hits),
        "skipped_audio_cut_count": len(skipped_audio_cuts),
        "category_counts": category_counts,
        "rms_snapped": any(bool(c.get("rms_snapped")) for c in final_cuts),
        "cuts": final_cuts,
        "skipped_audio_cuts": skipped_audio_cuts,
        "keep_intervals": [[s, e] for s, e in keep_intervals],
        "segment_token_actions": segment_token_actions,
    }


def _has_kept_token_between(
    kept_tokens: Sequence[tuple[int, int]],
    left_ms: int,
    right_ms: int,
) -> bool:
    """检查 `(left_ms, right_ms)` 间隙内是否存在非口癖的保留词。"""
    if right_ms <= left_ms or not kept_tokens:
        return False
    for ks, ke in kept_tokens:
        if ks >= right_ms:
            break
        if ke <= left_ms:
            continue
        # 只要保留词中点落于间隙内，或重叠超过 20ms，即认为中间有真实保留词，禁止跨词合并
        mid = (ks + ke) / 2.0
        ov = min(ke, right_ms) - max(ks, left_ms)
        if (left_ms < mid < right_ms) or ov >= 20:
            return True
    return False


def _find_adjacent_kept_tokens(
    kept_tokens: Sequence[tuple[int, int]],
    orig_s: int,
    orig_e: int,
) -> tuple[tuple[int, int] | None, tuple[int, int] | None]:
    """查找紧邻待切区间的左侧与右侧保留词。"""
    cut_mid = (orig_s + orig_e) // 2
    prev_kept: tuple[int, int] | None = None
    next_kept: tuple[int, int] | None = None
    for ks, ke in kept_tokens:
        k_mid = (ks + ke) // 2
        if k_mid < cut_mid and ks < orig_s + 25:
            prev_kept = (ks, ke)
        elif k_mid > cut_mid and ke > orig_e - 25:
            next_kept = (ks, ke)
            break
    return prev_kept, next_kept


def _compute_left_protection_window(
    orig_s: int,
    orig_e: int,
    *,
    prev_kept: tuple[int, int] | None,
    search_window_ms: int,
) -> tuple[int, int]:
    orig_dur = max(1, orig_e - orig_s)
    start_lo = max(0, orig_s - search_window_ms)
    if prev_kept is not None:
        ps, pe = prev_kept
        if pe <= orig_s:
            start_lo = max(start_lo, pe)
        else:
            prev_core_end = ps + int(round((pe - ps) * 0.85))
            start_lo = max(start_lo, prev_core_end)
    start_hi = min(orig_e - 40, orig_s + min(search_window_ms, max(10, orig_dur // 4)))
    return start_lo, start_hi


def _compute_right_protection_window(
    orig_s: int,
    orig_e: int,
    *,
    snapped_s: int,
    next_kept: tuple[int, int] | None,
    total_duration_ms: int,
    search_window_ms: int,
) -> tuple[int, int]:
    orig_dur = max(1, orig_e - orig_s)
    end_hi = min(total_duration_ms, orig_e + search_window_ms) if total_duration_ms > 0 else (orig_e + search_window_ms)
    if next_kept is not None:
        ns, ne = next_kept
        if ns >= orig_e:
            end_hi = min(end_hi, ns)
        else:
            next_core_start = ns + int(round((ne - ns) * 0.15))
            end_hi = min(end_hi, next_core_start)
    end_lo = max(snapped_s + 40, orig_e - min(search_window_ms, max(10, orig_dur // 4)))
    return end_lo, end_hi


def _validate_protection_windows_without_sampler(
    cuts: list[dict[str, Any]],
    *,
    kept_tokens: Sequence[tuple[int, int]],
    total_duration_ms: int,
    search_window_ms: int,
) -> None:
    """无 WAV 采样器时（如纯 dry-run），同样校核保留词保护窗可行性：无合法解时安全弃切。"""
    for cut in cuts:
        orig_s = int(cut["orig_start_ms"])
        orig_e = int(cut["orig_end_ms"])
        prev_kept, next_kept = _find_adjacent_kept_tokens(kept_tokens, orig_s, orig_e)
        start_lo, start_hi = _compute_left_protection_window(
            orig_s, orig_e, prev_kept=prev_kept, search_window_ms=search_window_ms
        )
        if start_lo >= start_hi:
            cut["aborted"] = True
            cut["abort_reason"] = "rms_left_protection_window_unsolvable"
            continue
        safe_s = max(orig_s, start_lo)
        end_lo, end_hi = _compute_right_protection_window(
            orig_s,
            orig_e,
            snapped_s=safe_s,
            next_kept=next_kept,
            total_duration_ms=total_duration_ms,
            search_window_ms=search_window_ms,
        )
        if end_lo >= end_hi:
            cut["aborted"] = True
            cut["abort_reason"] = "rms_right_protection_window_unsolvable"
            continue
        safe_e = min(orig_e, end_hi)
        if safe_e - safe_s < 40:
            cut["aborted"] = True
            cut["abort_reason"] = "rms_snapped_cut_below_40ms"
            continue
        cut["snapped_start_ms"] = safe_s
        cut["snapped_end_ms"] = safe_e


def _apply_rms_valley_snapping(
    cuts: list[dict[str, Any]],
    *,
    sampler: WaveRmsSampler,
    kept_tokens: Sequence[tuple[int, int]],
    total_duration_ms: int,
    search_window_ms: int,
    step_ms: int,
    min_audio_cut_ms: int = DEFAULT_MIN_AUDIO_CUT_MS,
    min_valley_contrast_db: float = DEFAULT_MIN_VALLEY_CONTRAST_DB,
) -> None:
    """对每条待切口癖边界在 `±search_window_ms` 内做 5ms 滑窗真实 RMS 谷底吸附 + 双侧谷峰比可切性门控。

    - 保护窗退化/无合法解（`start_lo >= start_hi` 或 `end_lo >= end_hi`）或吸附后有效切口 `< 40ms` 时，
      标记 `cut["aborted"] = True` 安全弃切（保留原音与字幕）；
    - 若双侧谷峰比未达 `min_valley_contrast_db`（连读无明显谷底），标记 `cut["downgraded_text_only"] = True`
      自动退回 `text_only`（保留原音不硬切、仅字幕净化，并在报告记录降级原因）。
    """
    audio_frames = sampler.to_audio_frames(frame_ms=10, step_ms=max(1, int(step_ms)))
    cutability_min_dur = min(max(1, int(min_audio_cut_ms)), 120)
    cutability_window = max(int(search_window_ms), 60)

    for cut in cuts:
        orig_s = int(cut["orig_start_ms"])
        orig_e = int(cut["orig_end_ms"])
        prev_kept, next_kept = _find_adjacent_kept_tokens(kept_tokens, orig_s, orig_e)

        # 左侧保护界：绝不侵入前词核心发音段（保留前词至少 85% 核心）
        start_lo, start_hi = _compute_left_protection_window(
            orig_s, orig_e, prev_kept=prev_kept, search_window_ms=search_window_ms
        )
        if start_lo >= start_hi:
            cut["aborted"] = True
            cut["abort_reason"] = "rms_left_protection_window_unsolvable"
            continue

        snap_s = sampler.snap_to_valley(
            orig_s,
            lo_ms=start_lo,
            hi_ms=start_hi,
            search_window_ms=search_window_ms,
            step_ms=step_ms,
        )
        if snap_s is None:
            cut["aborted"] = True
            cut["abort_reason"] = "rms_left_valley_unsolvable"
            continue
        snapped_s, rms_s = snap_s

        # 右侧保护界：绝不侵入后词核心发音段（保留后词从 15% 起的全部核心）
        end_lo, end_hi = _compute_right_protection_window(
            orig_s,
            orig_e,
            snapped_s=snapped_s,
            next_kept=next_kept,
            total_duration_ms=total_duration_ms,
            search_window_ms=search_window_ms,
        )
        if end_lo >= end_hi:
            cut["aborted"] = True
            cut["abort_reason"] = "rms_right_protection_window_unsolvable"
            continue

        snap_e = sampler.snap_to_valley(
            orig_e,
            lo_ms=end_lo,
            hi_ms=end_hi,
            search_window_ms=search_window_ms,
            step_ms=step_ms,
        )
        if snap_e is None:
            cut["aborted"] = True
            cut["abort_reason"] = "rms_right_valley_unsolvable"
            continue
        snapped_e, rms_e = snap_e

        if snapped_s < start_lo or snapped_e > end_hi or (snapped_e - snapped_s) < 40:
            cut["aborted"] = True
            cut["abort_reason"] = "rms_snapped_cut_below_40ms"
            continue

        # 双侧谷峰比可切性校验：对无谷底连读口癖自动退回 text_only
        if audio_frames:
            verdict = evaluate_token_cutability(
                audio_frames,
                orig_s,
                orig_e,
                prev_end_ms=prev_kept[1] if prev_kept is not None else None,
                next_start_ms=next_kept[0] if next_kept is not None else None,
                min_duration_ms=cutability_min_dur,
                min_valley_contrast_db=min_valley_contrast_db,
                search_window_ms=cutability_window,
            )
            cut["valley_contrast_db"] = verdict.valley_contrast_db
            cut["left_contrast_db"] = verdict.left_contrast_db
            cut["right_contrast_db"] = verdict.right_contrast_db
            cut["cutability_reason"] = verdict.reason
            if verdict.mode != "audio_cut":
                cut["downgraded_text_only"] = True
                cut["downgrade_reason"] = verdict.reason
                continue

        cut["snapped_start_ms"] = snapped_s
        cut["snapped_end_ms"] = snapped_e
        cut["start_snap_offset_ms"] = snapped_s - orig_s
        cut["end_snap_offset_ms"] = snapped_e - orig_e
        cut["start_rms_db"] = WaveRmsSampler.rms_to_db(rms_s)
        cut["end_rms_db"] = WaveRmsSampler.rms_to_db(rms_e)
        cut["rms_snapped"] = True


def _compute_keep_intervals(
    cut_ranges: Sequence[tuple[int, int]],
    *,
    total_duration_ms: int,
    min_keep_ms: int = DEFAULT_MIN_KEEP_MS,
) -> list[tuple[int, int]]:
    """根据有序互不重叠的待切区间计算全片 `keep_intervals`。"""
    total = max(0, int(total_duration_ms))
    if total <= 0:
        return []
    ordered = sorted((max(0, int(s)), min(total, int(e))) for s, e in cut_ranges if int(e) > int(s))
    if not ordered:
        return [(0, total)]

    merged_cuts: list[tuple[int, int]] = []
    for cs, ce in ordered:
        if merged_cuts and cs <= merged_cuts[-1][1]:
            merged_cuts[-1] = (merged_cuts[-1][0], max(merged_cuts[-1][1], ce))
        else:
            merged_cuts.append((cs, ce))

    keeps: list[tuple[int, int]] = []
    cursor = 0
    for cs, ce in merged_cuts:
        if cs - cursor >= min_keep_ms:
            keeps.append((cursor, cs))
        cursor = max(cursor, ce)
    if total - cursor >= min_keep_ms:
        keeps.append((cursor, total))

    if not keeps:
        return [(0, total)]
    return keeps


# ============ 3. 共享整数帧/对齐采样切表 & 全链时间轴精准重映射 ============


@dataclass(frozen=True)
class FrameCutSegment:
    """单段量化到精确物理帧时钟与 48kHz 整数采样时钟的保留切分段。"""

    index: int
    src_start_frame: int
    src_end_frame: int
    frame_count: int
    out_start_frame: int
    out_end_frame: int
    src_start_sample: int
    src_end_sample: int
    out_start_sample: int
    out_end_sample: int
    audio_sample_count: int
    src_start_ms: int
    src_end_ms: int
    out_start_ms: int
    out_end_ms: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "src_start_frame": self.src_start_frame,
            "src_end_frame": self.src_end_frame,
            "frame_count": self.frame_count,
            "out_start_frame": self.out_start_frame,
            "out_end_frame": self.out_end_frame,
            "src_start_sample": self.src_start_sample,
            "src_end_sample": self.src_end_sample,
            "out_start_sample": self.out_start_sample,
            "out_end_sample": self.out_end_sample,
            "audio_sample_count": self.audio_sample_count,
            "src_start_ms": self.src_start_ms,
            "src_end_ms": self.src_end_ms,
            "out_start_ms": self.out_start_ms,
            "out_end_ms": self.out_end_ms,
        }


@dataclass(frozen=True)
class SharedFrameCutSchedule:
    """单遍渲染、分批渲染与全链时间轴重映射共用的唯一权威帧/采样切表。"""

    fps_num: int
    fps_den: int
    sample_rate: int
    source_total_frames: int
    segments: tuple[FrameCutSegment, ...]
    total_out_frames: int
    total_out_samples: int
    total_duration_ms: int
    video_start_s: float = 0.0

    @property
    def fps(self) -> Fraction:
        return Fraction(self.fps_num, self.fps_den)

    @property
    def frame_duration_ms(self) -> float:
        return (1000.0 * float(self.fps_den)) / float(self.fps_num)

    def quantized_keep_intervals(self) -> list[tuple[int, int]]:
        return [(seg.src_start_ms, seg.src_end_ms) for seg in self.segments]

    def to_report_dict(self) -> dict[str, Any]:
        return {
            "fps_num": self.fps_num,
            "fps_den": self.fps_den,
            "fps": round(float(self.fps), 6),
            "sample_rate": self.sample_rate,
            "source_total_frames": self.source_total_frames,
            "segment_count": len(self.segments),
            "total_out_frames": self.total_out_frames,
            "total_out_samples": self.total_out_samples,
            "total_duration_ms": self.total_duration_ms,
            "frame_duration_ms": round(self.frame_duration_ms, 6),
            "segments": [seg.to_dict() for seg in self.segments],
        }


def resolve_fps_fraction(
    src_probe: MediaProbeReport | None,
    handoff: Mapping[str, Any] | None = None,
) -> tuple[int, int]:
    """解析精确有理帧率 `(fps_num, fps_den)`（支持 25/1、30/1、60000/1001、30000/1001 等）。"""

    if src_probe is not None and int(src_probe.fps_num or 0) > 0 and int(src_probe.fps_den or 0) > 0:
        frac = Fraction(int(src_probe.fps_num), int(src_probe.fps_den))
        return frac.numerator, frac.denominator

    if isinstance(handoff, Mapping):
        for blk_key in ("source", "edited"):
            blk = handoff.get(blk_key)
            if not isinstance(blk, Mapping):
                continue
            fn = blk.get("fps_num")
            fd = blk.get("fps_den")
            if fn and fd and int(fn) > 0 and int(fd) > 0:
                frac = Fraction(int(fn), int(fd))
                return frac.numerator, frac.denominator

    raw_fps = 0.0
    if src_probe is not None and float(src_probe.fps or 0.0) > 0:
        raw_fps = float(src_probe.fps)
    elif isinstance(handoff, Mapping):
        for blk_key in ("edited", "source"):
            blk = handoff.get(blk_key)
            if isinstance(blk, Mapping) and float(blk.get("fps") or 0.0) > 0:
                raw_fps = float(blk["fps"])
                break

    if raw_fps <= 0.0:
        return 30, 1
    for ntsc_num, ntsc_den in ((60000, 1001), (30000, 1001), (24000, 1001)):
        if abs(raw_fps - (ntsc_num / float(ntsc_den))) < 0.01:
            return ntsc_num, ntsc_den
    frac = Fraction(raw_fps).limit_denominator(1001)
    return max(1, frac.numerator), max(1, frac.denominator)


def build_shared_frame_cut_schedule(
    keep_intervals: Sequence[tuple[int, int]],
    *,
    fps_num: int,
    fps_den: int = 1,
    sample_rate: int = 48000,
    total_duration_ms: int | None = None,
    source_total_frames: int | None = None,
    video_start_s: float = 0.0,
    min_cut_ms: int = DEFAULT_MIN_CUT_MS,
) -> SharedFrameCutSchedule:
    """将毫秒保留区间量化为单遍/分批/重映射共享的精确物理帧 + 整数采样时钟切表。

    核心不变量：
    1. 每段严格包含 `>= 1` 个物理帧（彻底消除 25fps 下 25ms 0 帧空段）；
    2. 对紧邻保留词的切口边界严格向外（保护保留词方向）取整：保留段起点用 `floor`、终点用 `ceil`，
       确保 `quantized_left_end_ms >= cut_start_ms` 且 `quantized_right_start_ms <= cut_end_ms`（两侧侵入 0ms）；
    3. 若向外保词取整后切口收缩至 `<= 0` 帧或 `< min_cut_ms`（默认 40ms），自动放弃该切口并把两侧保留段合并为连续保留段；
    4. 音频采样数按累计输出帧在精确 `Fraction` 上求值并差分，确保总输出采样数与总输出帧数零累计漂移
       （即使在 59.94fps `60000/1001` 非整采样/帧下，任意多段拼接误差也 < 1 sample）。
    """

    fps = Fraction(max(1, int(fps_num)), max(1, int(fps_den)))
    sr = max(8000, int(sample_rate or 48000))
    min_cut_frac = Fraction(max(0, int(min_cut_ms)), 1)
    normalized = sorted((max(0, int(s)), max(0, int(e))) for s, e in keep_intervals if int(e) > int(s))
    if not normalized:
        raise ValueError("keep_intervals 不能为空")

    if source_total_frames is not None and int(source_total_frames) > 0:
        total_frames = int(source_total_frames)
    else:
        inferred_ms = int(total_duration_ms) if (total_duration_ms is not None and int(total_duration_ms) > 0) else normalized[-1][1]
        inferred_ms = max(inferred_ms, normalized[-1][1])
        total_frames = max(1, math.ceil(Fraction(inferred_ms, 1000) * fps))

    quantized_frames: list[tuple[int, int]] = []
    for s_ms, e_ms in normalized:
        # 严格向外（保护保留词方向）取整：起点 floor（不晚于右侧保留词起始）、终点 ceil（不早于左侧保留词结束）
        sf = math.floor(Fraction(s_ms, 1000) * fps)
        ef = math.ceil(Fraction(e_ms, 1000) * fps)
        sf = max(0, min(sf, total_frames))
        ef = max(0, min(ef, total_frames))
        if ef <= sf:
            if sf < total_frames:
                ef = sf + 1
            elif sf > 0 and (not quantized_frames or sf - 1 >= quantized_frames[-1][1]):
                sf = sf - 1
                ef = total_frames
            else:
                continue
        if quantized_frames:
            prev_sf, prev_ef = quantized_frames[-1]
            gap_frames = sf - prev_ef
            gap_ms_frac = Fraction(gap_frames * 1000, 1) / fps
            if gap_frames <= 0 or (min_cut_frac > 0 and gap_ms_frac < min_cut_frac):
                quantized_frames[-1] = (prev_sf, max(prev_ef, ef))
                continue
        quantized_frames.append((sf, ef))

    if quantized_frames and min_cut_frac > 0:
        first_sf, first_ef = quantized_frames[0]
        if first_sf > 0 and (Fraction(first_sf * 1000, 1) / fps) < min_cut_frac:
            quantized_frames[0] = (0, first_ef)
        last_sf, last_ef = quantized_frames[-1]
        if last_ef < total_frames and (Fraction((total_frames - last_ef) * 1000, 1) / fps) < min_cut_frac:
            quantized_frames[-1] = (last_sf, total_frames)

    if not quantized_frames:
        quantized_frames = [(0, total_frames)]

    segments: list[FrameCutSegment] = []
    cum_frames = 0
    for idx, (sf, ef) in enumerate(quantized_frames):
        nf = ef - sf
        out_sf = cum_frames
        out_ef = cum_frames + nf
        out_s_samp = int(round(Fraction(out_sf * sr, 1) / fps))
        out_e_samp = int(round(Fraction(out_ef * sr, 1) / fps))
        n_samp = max(1, out_e_samp - out_s_samp)
        src_s_samp = int(round(Fraction(sf * sr, 1) / fps))
        src_e_samp = src_s_samp + n_samp
        src_s_ms = int(round(Fraction(sf * 1000, 1) / fps))
        src_e_ms = int(round(Fraction(ef * 1000, 1) / fps))
        out_s_ms = int(round(Fraction(out_sf * 1000, 1) / fps))
        out_e_ms = int(round(Fraction(out_ef * 1000, 1) / fps))
        segments.append(
            FrameCutSegment(
                index=idx,
                src_start_frame=sf,
                src_end_frame=ef,
                frame_count=nf,
                out_start_frame=out_sf,
                out_end_frame=out_ef,
                src_start_sample=src_s_samp,
                src_end_sample=src_e_samp,
                out_start_sample=out_s_samp,
                out_end_sample=out_e_samp,
                audio_sample_count=n_samp,
                src_start_ms=src_s_ms,
                src_end_ms=src_e_ms,
                out_start_ms=out_s_ms,
                out_end_ms=out_e_ms,
            )
        )
        cum_frames = out_ef

    total_out_frames = cum_frames
    total_out_samples = segments[-1].out_end_sample
    total_out_ms = int(round(Fraction(total_out_frames * 1000, 1) / fps))

    return SharedFrameCutSchedule(
        fps_num=fps.numerator,
        fps_den=fps.denominator,
        sample_rate=sr,
        source_total_frames=total_frames,
        segments=tuple(segments),
        total_out_frames=total_out_frames,
        total_out_samples=total_out_samples,
        total_duration_ms=total_out_ms,
        video_start_s=float(video_start_s or 0.0),
    )


class TimelineRemapper:
    """将原视频毫秒坐标按共享帧切表（或 `keep_intervals`）单调精确映射到微切后的新时间轴。"""

    def __init__(
        self,
        keep_intervals: Sequence[tuple[int, int]] | None = None,
        *,
        schedule: SharedFrameCutSchedule | None = None,
    ) -> None:
        self.schedule: SharedFrameCutSchedule | None = schedule
        self.segments: list[tuple[int, int, int, int]] = []
        self._seg_fracs: list[tuple[Fraction, Fraction, Fraction, Fraction]] = []
        self._orig_starts: list[int] = []
        self._orig_starts_frac: list[Fraction] = []

        if schedule is not None:
            if not schedule.segments:
                raise ValueError("SharedFrameCutSchedule.segments 不能为空")
            fps = schedule.fps
            for seg in schedule.segments:
                os_f = Fraction(seg.src_start_frame * 1000, 1) / fps
                oe_f = Fraction(seg.src_end_frame * 1000, 1) / fps
                ns_f = Fraction(seg.out_start_frame * 1000, 1) / fps
                ne_f = Fraction(seg.out_end_frame * 1000, 1) / fps
                self.segments.append((seg.src_start_ms, seg.src_end_ms, seg.out_start_ms, seg.out_end_ms))
                self._seg_fracs.append((os_f, oe_f, ns_f, ne_f))
                self._orig_starts.append(seg.src_start_ms)
                self._orig_starts_frac.append(os_f)
            self.total_duration_ms: int = schedule.total_duration_ms
            return

        if not keep_intervals:
            raise ValueError("keep_intervals 不能为空")
        normalized = sorted((int(s), int(e)) for s, e in keep_intervals if int(e) > int(s))
        if not normalized:
            raise ValueError("keep_intervals 不能为空")
        acc = 0
        for os_ms, oe_ms in normalized:
            dur = oe_ms - os_ms
            self.segments.append((os_ms, oe_ms, acc, acc + dur))
            self._seg_fracs.append((Fraction(os_ms), Fraction(oe_ms), Fraction(acc), Fraction(acc + dur)))
            self._orig_starts.append(os_ms)
            self._orig_starts_frac.append(Fraction(os_ms))
            acc += dur
        self.total_duration_ms = acc

    @classmethod
    def from_schedule(cls, schedule: SharedFrameCutSchedule) -> TimelineRemapper:
        """基于共享物理帧/采样切表构造零累计漂移的时间轴重映射器。"""
        return cls(schedule=schedule)

    def map_point(self, t_ms: int) -> int:
        ti = int(t_ms)
        t = Fraction(ti, 1)
        if ti <= self.segments[0][0] or t <= self._seg_fracs[0][0]:
            return 0
        if ti >= self.segments[-1][1] or t >= self._seg_fracs[-1][1]:
            return self.total_duration_ms
        idx = bisect.bisect_right(self._orig_starts_frac, t) - 1
        idx = max(0, min(idx, len(self._seg_fracs) - 1))
        seg_os, seg_oe, seg_ns, seg_ne = self.segments[idx]
        if ti == seg_os:
            return seg_ns
        if ti == seg_oe:
            return seg_ne
        os_f, oe_f, ns_f, ne_f = self._seg_fracs[idx]
        if t <= oe_f:
            mapped = int(round(ns_f + (t - os_f)))
            return max(0, min(self.total_duration_ms, mapped))
        # 落在被切除区间内：吸附至精确累计导出接缝点
        return max(0, min(self.total_duration_ms, int(round(ne_f))))

    def map_interval(self, s_ms: int, e_ms: int) -> tuple[int, int] | None:
        if int(e_ms) <= int(s_ms):
            return None
        ns = self.map_point(int(s_ms))
        ne = self.map_point(int(e_ms))
        if ne <= ns:
            return None
        return ns, ne

    def intersect_interval(self, s_ms: int, e_ms: int) -> list[tuple[int, int, int, int]]:
        """返回 `[s_ms, e_ms]` 与全部保留段的有效交集：`(orig_ov_s, orig_ov_e, new_s, new_e)`。"""
        s = Fraction(int(s_ms), 1)
        e = Fraction(int(e_ms), 1)
        if e <= s:
            return []
        hits: list[tuple[int, int, int, int]] = []
        for os_f, oe_f, ns_f, ne_f in self._seg_fracs:
            if oe_f <= s:
                continue
            if os_f >= e:
                break
            ov_s = max(s, os_f)
            ov_e = min(e, oe_f)
            if ov_e > ov_s:
                new_s = max(0, min(self.total_duration_ms, int(round(ns_f + (ov_s - os_f)))))
                new_e = max(0, min(self.total_duration_ms, int(round(ns_f + (ov_e - os_f)))))
                if new_e <= new_s:
                    continue
                orig_s_i = int(round(ov_s))
                orig_e_i = max(orig_s_i + 1, int(round(ov_e)))
                hits.append((orig_s_i, orig_e_i, new_s, new_e))
        return hits


def _join_clean_tokens(tokens: Sequence[Mapping[str, Any]]) -> str:
    """将净化后的词序列拼回自然文本，处理英文字母间空格并清理切除口癖后残留的重复/句首孤立标点。"""
    parts: list[str] = []
    for tok in tokens:
        txt = str(tok.get("text") or "").strip()
        if not txt:
            continue
        if parts:
            prev_ch = parts[-1][-1]
            curr_ch = txt[0]
            need_space = (
                prev_ch.isascii()
                and curr_ch.isascii()
                and (
                    (prev_ch.isalpha() and curr_ch.isalpha())
                    or (prev_ch in ",;:!?" and curr_ch.isalnum())
                    or (prev_ch == "." and curr_ch.isalpha())
                )
            )
            parts.append((" " + txt) if need_space else txt)
        else:
            parts.append(txt)
    joined = "".join(parts).strip()
    joined = _DUP_PUNCT_RE.sub(r"\1", joined)
    joined = _LEADING_ORPHAN_PUNCT_RE.sub("", joined).strip()
    return joined


def _format_srt_time(value_ms: int) -> str:
    val = max(0, int(round(value_ms)))
    hours, rem = divmod(val, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1_000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def write_srt_from_segments(segments: Sequence[Mapping[str, Any]], output_path: str | Path) -> Path:
    """从重映射后的段列表原子写出标准 UTF-8 SRT 字幕文件。"""
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    cue_idx = 1
    for seg in segments:
        txt = str(seg.get("text") or "").strip()
        s_ms = int(seg.get("start_ms", 0))
        e_ms = int(seg.get("end_ms", 0))
        if not txt or e_ms <= s_ms:
            continue
        lines.extend(
            [
                str(cue_idx),
                f"{_format_srt_time(s_ms)} --> {_format_srt_time(e_ms)}",
                txt,
                "",
            ]
        )
        cue_idx += 1

    tmp_path = out.with_name(f".{out.stem}.{os.getpid()}.part.srt")
    try:
        tmp_path.write_text("\n".join(lines), encoding="utf-8")
        os.replace(tmp_path, out)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
    return out


def _remap_source_spans(
    raw_spans: Sequence[Mapping[str, Any]],
    remapper: TimelineRemapper,
    *,
    target_dur: int,
    default_speed: float = 1.0,
) -> list[dict[str, Any]]:
    """按共享帧切表重映射器同步裁剪与重定时 `source_spans[]`（保持 session/source 与 output 双坐标严丝合缝）。"""

    out_cursor = 0
    remapped: list[dict[str, Any]] = []
    for raw_sp in raw_spans:
        if not isinstance(raw_sp, Mapping):
            continue
        s_raw = raw_sp.get("session_start_ms")
        if s_raw is None:
            s_raw = raw_sp.get("source_start_ms")
        if s_raw is None:
            s_raw = raw_sp.get("start_ms")
        e_raw = raw_sp.get("session_end_ms")
        if e_raw is None:
            e_raw = raw_sp.get("source_end_ms")
        if e_raw is None:
            e_raw = raw_sp.get("end_ms")
        if s_raw is None or e_raw is None:
            continue
        sp_sess_s = max(0, int(round(float(s_raw))))
        sp_sess_e = max(0, int(round(float(e_raw))))
        if sp_sess_e <= sp_sess_s:
            continue

        o_s_raw = raw_sp.get("output_start_ms")
        if o_s_raw is None:
            o_s_raw = raw_sp.get("out_start_ms")
        o_e_raw = raw_sp.get("output_end_ms")
        if o_e_raw is None:
            o_e_raw = raw_sp.get("out_end_ms")

        sp_speed = float(raw_sp.get("speed") or default_speed or 1.0)
        if not math.isfinite(sp_speed) or sp_speed <= 0:
            sp_speed = 1.0

        if o_s_raw is not None and o_e_raw is not None and int(round(float(o_e_raw))) > int(round(float(o_s_raw))):
            sp_out_s = max(0, int(round(float(o_s_raw))))
            sp_out_e = max(sp_out_s + 1, int(round(float(o_e_raw))))
            out_cursor = sp_out_e
        else:
            sp_out_s = out_cursor
            sp_out_e = sp_out_s + max(1, int(round((sp_sess_e - sp_sess_s) / sp_speed)))
            out_cursor = sp_out_e

        sp_out_dur = max(1, sp_out_e - sp_out_s)
        sp_sess_dur = max(1, sp_sess_e - sp_sess_s)

        for ov_s, ov_e, new_s, new_e in remapper.intersect_interval(sp_out_s, sp_out_e):
            if new_e <= new_s:
                continue
            r0 = (ov_s - sp_out_s) / float(sp_out_dur)
            r1 = (ov_e - sp_out_s) / float(sp_out_dur)
            new_sess_s = sp_sess_s + int(round(r0 * sp_sess_dur))
            new_sess_e = max(new_sess_s + 1, sp_sess_s + int(round(r1 * sp_sess_dur)))
            entry: dict[str, Any] = {
                "span_index": len(remapped),
                "start_ms": int(new_sess_s),
                "end_ms": int(new_sess_e),
                "session_start_ms": int(new_sess_s),
                "session_end_ms": int(new_sess_e),
                "source_start_ms": int(new_sess_s),
                "source_end_ms": int(new_sess_e),
                "out_start_ms": int(new_s),
                "out_end_ms": int(new_e),
                "output_start_ms": int(new_s),
                "output_end_ms": int(new_e),
                "speed": round(sp_speed, 6),
            }
            if isinstance(raw_sp.get("source_segment_ids"), list):
                entry["source_segment_ids"] = [str(sid) for sid in raw_sp["source_segment_ids"]]
            remapped.append(entry)

    if not remapped:
        return []

    remapped[0]["out_start_ms"] = 0
    remapped[0]["output_start_ms"] = 0
    for i in range(len(remapped)):
        if i > 0:
            prev_e = int(remapped[i - 1]["output_end_ms"])
            remapped[i]["out_start_ms"] = prev_e
            remapped[i]["output_start_ms"] = prev_e
        if int(remapped[i]["output_end_ms"]) <= int(remapped[i]["output_start_ms"]):
            nxt_e = int(remapped[i]["output_start_ms"]) + 1
            remapped[i]["out_end_ms"] = nxt_e
            remapped[i]["output_end_ms"] = nxt_e
        remapped[i]["span_index"] = i

    if target_dur > int(remapped[-1]["output_start_ms"]):
        remapped[-1]["out_end_ms"] = int(target_dur)
        remapped[-1]["output_end_ms"] = int(target_dur)
    return remapped


def _synthesize_source_spans_from_shots(
    shots: Sequence[Mapping[str, Any]],
    *,
    default_speed: float = 1.0,
) -> list[dict[str, Any]]:
    """当输入 `multicam_plan` 缺失 `source_spans` 时，从重映射后的 `shots[].pieces[]` 合并推导出同轴 `source_spans`。"""

    spans: list[dict[str, Any]] = []
    for sh in shots:
        for pc in sh.get("pieces") or []:
            if not isinstance(pc, Mapping):
                continue
            out_s = int(pc.get("output_start_ms", 0))
            out_e = int(pc.get("output_end_ms", 0))
            sess_s = int(pc.get("session_start_ms", out_s))
            sess_e = int(pc.get("session_end_ms", out_e))
            if out_e <= out_s or sess_e <= sess_s:
                continue
            spd = float(pc.get("speed") or default_speed or 1.0)
            if not math.isfinite(spd) or spd <= 0:
                spd = 1.0
            if (
                spans
                and abs(float(spans[-1]["speed"]) - spd) <= 1e-5
                and int(spans[-1]["output_end_ms"]) == out_s
                and abs(int(spans[-1]["session_end_ms"]) - sess_s) <= 2
            ):
                spans[-1]["end_ms"] = sess_e
                spans[-1]["session_end_ms"] = sess_e
                spans[-1]["source_end_ms"] = sess_e
                spans[-1]["out_end_ms"] = out_e
                spans[-1]["output_end_ms"] = out_e
            else:
                spans.append(
                    {
                        "span_index": len(spans),
                        "start_ms": sess_s,
                        "end_ms": sess_e,
                        "session_start_ms": sess_s,
                        "session_end_ms": sess_e,
                        "source_start_ms": sess_s,
                        "source_end_ms": sess_e,
                        "out_start_ms": out_s,
                        "out_end_ms": out_e,
                        "output_start_ms": out_s,
                        "output_end_ms": out_e,
                        "speed": round(spd, 6),
                    }
                )
    return spans


def remap_handoff(
    handoff: Mapping[str, Any],
    remapper: TimelineRemapper,
    *,
    segment_token_actions: Mapping[str, Mapping[str, Any]],
    new_video_path: Path,
    new_srt_path: Path | None,
    handoff_dir: Path,
    actual_duration_ms: int | None = None,
    clean_text_only_subtitles: bool = True,
    trim_summary: Mapping[str, Any] | None = None,
    cut_name_override: str | None = None,
    video_sha256_override: str | None = None,
    srt_sha256_override: str | None = None,
    multicam_plan_meta: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """同步重映射 `handoff.json` 全部时间轴、文本、章节、切点、`source_spans` 与校验指纹，并强制通过 `SCHEMA_HANDOFF`。"""
    updated = copy.deepcopy(dict(handoff))
    final_dur = int(actual_duration_ms) if (actual_duration_ms and actual_duration_ms > 0) else remapper.total_duration_ms

    # 1. 重映射 segments & tokens
    new_segments: list[dict[str, Any]] = []
    for seg_idx, raw_seg in enumerate(handoff.get("segments") or []):
        if not isinstance(raw_seg, Mapping):
            continue
        seg_id = str(raw_seg.get("id") or f"seg_{seg_idx:04d}")
        actions = segment_token_actions.get(seg_id) or {}
        audio_cut_set = set(actions.get("audio_cut_indices") or [])
        text_only_rm_set = set(actions.get("text_only_remove_indices") or []) if clean_text_only_subtitles else set()
        partial_edits: dict[int, str] = (
            {int(k): str(v) for k, v in (actions.get("partial_edits") or {}).items()}
            if clean_text_only_subtitles
            else {}
        )

        tokens = _get_segment_tokens(raw_seg)
        if tokens:
            new_tokens: list[dict[str, Any]] = []
            mutated_text = bool(audio_cut_set or text_only_rm_set or partial_edits)
            for idx, tok in enumerate(tokens):
                if idx in audio_cut_set or idx in text_only_rm_set:
                    continue
                mapped = remapper.map_interval(int(tok["start_ms"]), int(tok["end_ms"]))
                if mapped is None:
                    mutated_text = True
                    continue
                ns, ne = mapped
                ns = max(0, min(final_dur, ns))
                ne = max(ns + 1, min(final_dur, ne)) if ns < final_dur else final_dur
                if ne <= ns:
                    continue
                new_tok = dict(tok)
                if idx in partial_edits:
                    new_tok["text"] = partial_edits[idx]
                    mutated_text = True
                if not str(new_tok.get("text") or "").strip():
                    mutated_text = True
                    continue
                if new_tokens and ns < new_tokens[-1]["end_ms"]:
                    prev_s = new_tokens[-1]["start_ms"]
                    if ns > prev_s:
                        new_tokens[-1]["end_ms"] = ns
                    else:
                        ns = new_tokens[-1]["end_ms"]
                        ne = max(ns + 1, ne)
                new_tok["start_ms"] = ns
                new_tok["end_ms"] = ne
                new_tokens.append(new_tok)

            if not new_tokens:
                continue
            seg_text = _join_clean_tokens(new_tokens) if mutated_text else str(raw_seg.get("text") or "").strip()
            if not seg_text:
                continue
            seg_s = int(new_tokens[0]["start_ms"])
            seg_e = max(seg_s + 1, int(new_tokens[-1]["end_ms"]))
            new_seg = dict(raw_seg)
            new_seg["start_ms"] = seg_s
            new_seg["end_ms"] = seg_e
            new_seg["text"] = seg_text
            if "tokens" in raw_seg or "words" not in raw_seg:
                new_seg["tokens"] = new_tokens
            if "words" in raw_seg:
                new_seg["words"] = copy.deepcopy(new_tokens)
            new_segments.append(new_seg)
        else:
            mapped_seg = remapper.map_interval(int(raw_seg.get("start_ms", 0)), int(raw_seg.get("end_ms", 0)))
            if mapped_seg is None:
                continue
            seg_s, seg_e = mapped_seg
            seg_s = max(0, min(final_dur - 1, seg_s))
            seg_e = max(seg_s + 1, min(final_dur, seg_e))
            new_seg = dict(raw_seg)
            new_seg["start_ms"] = seg_s
            new_seg["end_ms"] = seg_e
            new_segments.append(new_seg)

    # 防止相邻段因毫秒舍入重叠
    for i in range(len(new_segments) - 1):
        cur = new_segments[i]
        nxt = new_segments[i + 1]
        if cur["end_ms"] > nxt["start_ms"]:
            if nxt["start_ms"] > cur["start_ms"]:
                cur["end_ms"] = nxt["start_ms"]
            else:
                nxt["start_ms"] = cur["end_ms"]
                nxt["end_ms"] = max(nxt["start_ms"] + 1, nxt["end_ms"])

    updated["segments"] = new_segments

    # 2. 重映射 chapters
    new_chapters: list[dict[str, Any]] = []
    for raw_ch in handoff.get("chapters") or []:
        if not isinstance(raw_ch, Mapping):
            continue
        mapped_ch = remapper.map_interval(int(raw_ch.get("start_ms", 0)), int(raw_ch.get("end_ms", 0)))
        if mapped_ch is None:
            continue
        cs = max(0, min(final_dur - 1, mapped_ch[0]))
        ce = max(cs + 1, min(final_dur, mapped_ch[1]))
        ch = dict(raw_ch)
        ch["index"] = len(new_chapters) + 1
        ch["start_ms"] = cs
        ch["end_ms"] = ce
        ch["segment_ids"] = [
            str(s["id"])
            for s in new_segments
            if int(s.get("end_ms", 0)) > cs and int(s.get("start_ms", 0)) < ce
        ]
        new_chapters.append(ch)
    updated["chapters"] = new_chapters

    # 2b. 同步重映射 source_spans（保持成片、handoff 与 NLE 母带同轴）
    if isinstance(handoff.get("source_spans"), list) and handoff.get("source_spans"):
        pacing_spd = 1.0
        if isinstance(handoff.get("pacing"), Mapping) and handoff["pacing"].get("speed"):
            pacing_spd = float(handoff["pacing"]["speed"])
        remapped_h_spans = _remap_source_spans(
            handoff["source_spans"],
            remapper,
            target_dur=final_dur,
            default_speed=pacing_spd,
        )
        if remapped_h_spans:
            updated["source_spans"] = remapped_h_spans

    # 3. 重映射 cuts 与 cuts_ms（强不变量：cuts_ms == [c.timeline_ms for c in cuts]）
    new_cuts: list[dict[str, Any]] = []
    new_cuts_ms: list[int] = []
    seen_cut_ms: set[int] = set()
    for raw_cut in handoff.get("cuts") or []:
        if not isinstance(raw_cut, Mapping):
            continue
        old_t = int(raw_cut.get("timeline_ms", 0))
        new_t = max(0, min(final_dur, remapper.map_point(old_t)))
        if new_t <= 0 or new_t >= final_dur or new_t in seen_cut_ms:
            continue
        seen_cut_ms.add(new_t)
        c_entry = dict(raw_cut)
        c_entry["cut_index"] = len(new_cuts) + 1
        c_entry["timeline_ms"] = new_t
        new_cuts.append(c_entry)
        new_cuts_ms.append(new_t)
    updated["cuts"] = new_cuts
    updated["cuts_ms"] = new_cuts_ms

    # 4. 更新 edited 媒体元数据与 SHA-256（支持预提交阶段传入 staged 文件 SHA-256）
    if cut_name_override:
        updated["cut_name"] = cut_name_override
    edited = dict(updated.get("edited") or {})
    edited["video_rel_path"] = _rel_posix(new_video_path, handoff_dir)
    edited["duration_ms"] = final_dur
    if video_sha256_override:
        edited["sha256"] = str(video_sha256_override)
    elif new_video_path.is_file():
        edited["sha256"] = file_sha256(new_video_path)
    if new_srt_path is not None:
        if srt_sha256_override:
            edited["srt_rel_path"] = _rel_posix(new_srt_path, handoff_dir)
            edited["srt_sha256"] = str(srt_sha256_override)
        elif new_srt_path.is_file():
            edited["srt_rel_path"] = _rel_posix(new_srt_path, handoff_dir)
            edited["srt_sha256"] = file_sha256(new_srt_path)
    updated["edited"] = edited

    if isinstance(updated.get("pacing"), Mapping):
        pacing = dict(updated["pacing"])
        pacing["final_duration_ms"] = final_dur
        updated["pacing"] = pacing

    if multicam_plan_meta is not None and isinstance(updated.get("x_multicam"), Mapping):
        x_mc = dict(updated["x_multicam"])
        if multicam_plan_meta.get("multicam_plan_path"):
            x_mc["multicam_plan_path"] = str(multicam_plan_meta["multicam_plan_path"])
        if multicam_plan_meta.get("plan_sha256"):
            x_mc["multicam_plan_sha256"] = str(multicam_plan_meta["plan_sha256"])
        if multicam_plan_meta.get("plan_revision") is not None:
            x_mc["multicam_plan_revision"] = int(multicam_plan_meta["plan_revision"])
        if multicam_plan_meta.get("shot_count") is not None:
            x_mc["shot_count"] = int(multicam_plan_meta["shot_count"])
        updated["x_multicam"] = x_mc

    now = _now_iso_tz()
    updated["updated_at"] = now
    if trim_summary is not None:
        updated["x_filler_trim"] = dict(trim_summary)

    # 5. 重算 fingerprints
    fps_block = dict(updated.get("fingerprints") or {})
    fps_block["transcript_sha256"] = canonical_sha256({"segments": new_segments})
    if edited.get("sha256"):
        fps_block["edited_video_sha256"] = edited["sha256"]
    if multicam_plan_meta is not None and multicam_plan_meta.get("plan_sha256"):
        fps_block["edl_sha256"] = str(multicam_plan_meta["plan_sha256"])
    updated["fingerprints"] = fps_block
    updated["fingerprints"]["handoff_content_sha256"] = canonical_sha256(
        {k: v for k, v in updated.items() if k != "fingerprints"},
        strip_volatile=True,
    )

    errors = validate_contract(updated, SCHEMA_HANDOFF)
    if errors:
        raise FillerTrimError("重映射后的 handoff.json 未通过 talkcut.handoff/v1 契约校验：" + "; ".join(errors))
    return updated


def remap_multicam_plan(
    multicam_plan: Mapping[str, Any],
    remapper: TimelineRemapper,
    *,
    actual_duration_ms: int | None = None,
    cut_name_override: str | None = None,
    trim_applied_source_sha256: str | None = None,
) -> dict[str, Any]:
    """同步重映射 `multicam_plan.json` 的所有镜头、pieces、`source_spans`、splices、markers 与 chapters，
    保留稳定 `shot_id` 映射并刷新 `revision`/`plan_revision`/`plan_version`/`edit_sha256`/`plan_sha256`/`plan_fingerprint`。
    """
    updated = copy.deepcopy(dict(multicam_plan))
    target_dur = int(actual_duration_ms) if (actual_duration_ms and actual_duration_ms > 0) else remapper.total_duration_ms
    if cut_name_override:
        updated["cut_name"] = cut_name_override

    old_rev = int(multicam_plan.get("plan_revision", multicam_plan.get("revision", 1)) or 1)
    old_plan_sha = multicam_plan.get("plan_sha256")
    old_edit_sha = multicam_plan.get("edit_sha256")

    remapped_shots: list[dict[str, Any]] = []
    used_shot_ids: set[str] = set()
    shot_id_map: dict[str, str] = {}
    dropped_shot_ids: list[str] = []

    for raw_idx, raw_shot in enumerate(multicam_plan.get("shots") or [], start=1):
        if not isinstance(raw_shot, Mapping):
            continue
        orig_shot_id = str(raw_shot.get("shot_id") or "").strip()
        new_pieces: list[dict[str, Any]] = []
        for raw_piece in raw_shot.get("pieces") or []:
            if not isinstance(raw_piece, Mapping):
                continue
            po_s = int(raw_piece.get("output_start_ms", 0))
            po_e = int(raw_piece.get("output_end_ms", 0))
            ps_s = int(raw_piece.get("source_start_ms", 0))
            ps_e = int(raw_piece.get("source_end_ms", 0))
            ss_s = int(raw_piece.get("session_start_ms", 0))
            ss_e = int(raw_piece.get("session_end_ms", 0))
            po_dur = max(1, po_e - po_s)
            ps_dur = max(1, ps_e - ps_s)
            ss_dur = max(1, ss_e - ss_s)

            for ov_s, ov_e, new_s, new_e in remapper.intersect_interval(po_s, po_e):
                if new_e <= new_s:
                    continue
                r0 = (ov_s - po_s) / float(po_dur)
                r1 = (ov_e - po_s) / float(po_dur)
                new_ps_s = ps_s + int(round(r0 * ps_dur))
                new_ps_e = max(new_ps_s + 1, ps_s + int(round(r1 * ps_dur)))
                new_ss_s = ss_s + int(round(r0 * ss_dur))
                new_ss_e = max(new_ss_s + 1, ss_s + int(round(r1 * ss_dur)))
                p_entry = dict(raw_piece)
                p_entry["output_start_ms"] = int(new_s)
                p_entry["output_end_ms"] = int(new_e)
                p_entry["source_start_ms"] = int(new_ps_s)
                p_entry["source_end_ms"] = int(new_ps_e)
                p_entry["session_start_ms"] = int(new_ss_s)
                p_entry["session_end_ms"] = int(new_ss_e)
                new_pieces.append(p_entry)

        if not new_pieces:
            if orig_shot_id:
                dropped_shot_ids.append(orig_shot_id)
            continue

        # 确保 shot 内部 pieces 严丝合缝连续
        for i in range(1, len(new_pieces)):
            prev_e = int(new_pieces[i - 1]["output_end_ms"])
            if int(new_pieces[i]["output_start_ms"]) != prev_e:
                new_pieces[i]["output_start_ms"] = prev_e
                if int(new_pieces[i]["output_end_ms"]) <= prev_e:
                    new_pieces[i]["output_end_ms"] = prev_e + 1

        # 保留稳定 shot_id（严禁因前序镜头被裁空而静默重排后续镜头编号）
        base_id = orig_shot_id or f"shot_{raw_idx:04d}"
        if base_id not in used_shot_ids:
            stable_id = base_id
        else:
            k = 2
            while f"{base_id}_t{k}" in used_shot_ids:
                k += 1
            stable_id = f"{base_id}_t{k}"
        used_shot_ids.add(stable_id)
        if orig_shot_id:
            shot_id_map[orig_shot_id] = stable_id

        shot_entry = dict(raw_shot)
        shot_entry["shot_id"] = stable_id
        shot_entry["output_start_ms"] = int(new_pieces[0]["output_start_ms"])
        shot_entry["output_end_ms"] = int(new_pieces[-1]["output_end_ms"])
        shot_entry["pieces"] = new_pieces
        remapped_shots.append(shot_entry)

    if not remapped_shots:
        raise FillerTrimError("重映射 multicam_plan 失败：全部镜头被切空")

    # 强制严格连续性：首镜头 0 起、段间无空洞、末段终点对齐 target_dur
    remapped_shots[0]["output_start_ms"] = 0
    remapped_shots[0]["pieces"][0]["output_start_ms"] = 0
    for i in range(len(remapped_shots)):
        sh = remapped_shots[i]
        if i > 0:
            prev_end = int(remapped_shots[i - 1]["output_end_ms"])
            sh["output_start_ms"] = prev_end
            sh["pieces"][0]["output_start_ms"] = prev_end
        # 逐 piece 对齐，确保递增正时长
        for p_idx, pc in enumerate(sh["pieces"]):
            if p_idx > 0:
                pc["output_start_ms"] = int(sh["pieces"][p_idx - 1]["output_end_ms"])
            if int(pc["output_end_ms"]) <= int(pc["output_start_ms"]):
                pc["output_end_ms"] = int(pc["output_start_ms"]) + 1
        sh["output_end_ms"] = int(sh["pieces"][-1]["output_end_ms"])

    # 将末镜头对齐到最终视频时长（共享帧时钟下与 target_dur 完全一致）
    last_shot = remapped_shots[-1]
    if target_dur > int(last_shot["output_start_ms"]):
        last_piece = last_shot["pieces"][-1]
        if target_dur > int(last_piece["output_start_ms"]):
            last_piece["output_end_ms"] = target_dur
            last_shot["output_end_ms"] = target_dur
            eff_dur = target_dur
        else:
            eff_dur = int(last_shot["output_end_ms"])
    else:
        eff_dur = int(last_shot["output_end_ms"])

    updated["shots"] = remapped_shots
    updated["output_duration_ms"] = eff_dur

    # 同步裁剪并更新 source_spans（NLE 导出的母带音轨依赖该字段保持与成片 100% 同轴）
    plan_speed = float(multicam_plan.get("speed") or multicam_plan.get("pacing_speed") or 1.0)
    raw_spans = multicam_plan.get("source_spans")
    if isinstance(raw_spans, list) and raw_spans:
        remapped_spans = _remap_source_spans(raw_spans, remapper, target_dur=eff_dur, default_speed=plan_speed)
    else:
        remapped_spans = []
    if not remapped_spans:
        remapped_spans = _synthesize_source_spans_from_shots(remapped_shots, default_speed=plan_speed)
    updated["source_spans"] = remapped_spans

    # 重映射 splices（若存在）
    if isinstance(multicam_plan.get("splices"), list):
        new_splices: list[dict[str, Any]] = []
        for sp in multicam_plan["splices"]:
            if not isinstance(sp, Mapping):
                continue
            old_out_ms = int(sp.get("output_ms", 0))
            new_out_ms = max(0, min(eff_dur, remapper.map_point(old_out_ms)))
            if new_out_ms <= 0 or new_out_ms >= eff_dur:
                continue
            sp_entry = dict(sp)
            sp_entry["output_ms"] = new_out_ms
            new_splices.append(sp_entry)
        updated["splices"] = new_splices

    # 重映射 markers
    if isinstance(multicam_plan.get("markers"), list):
        new_markers: list[dict[str, Any]] = []
        for mk in multicam_plan["markers"]:
            if not isinstance(mk, Mapping):
                continue
            ms_s = int(mk.get("output_start_ms", 0))
            ms_d = max(0, int(mk.get("duration_ms", 0)))
            new_s = max(0, min(eff_dur, remapper.map_point(ms_s)))
            new_e = max(new_s, min(eff_dur, remapper.map_point(ms_s + ms_d)))
            mk_entry = dict(mk)
            mk_entry["output_start_ms"] = new_s
            mk_entry["duration_ms"] = max(0, new_e - new_s)
            new_markers.append(mk_entry)
        updated["markers"] = new_markers

    # 重映射 chapters（若存在）
    if isinstance(multicam_plan.get("chapters"), list):
        new_chs: list[dict[str, Any]] = []
        for ch in multicam_plan["chapters"]:
            if not isinstance(ch, Mapping):
                continue
            if ch.get("start_ms") is not None and ch.get("end_ms") is not None:
                mapped_ch = remapper.map_interval(int(ch["start_ms"]), int(ch["end_ms"]))
                if mapped_ch is None:
                    continue
                ch_entry = dict(ch)
                ch_entry["start_ms"] = max(0, min(eff_dur - 1, mapped_ch[0]))
                ch_entry["end_ms"] = max(ch_entry["start_ms"] + 1, min(eff_dur, mapped_ch[1]))
                ch_entry["index"] = len(new_chs) + 1
                new_chs.append(ch_entry)
            else:
                new_chs.append(dict(ch))
        updated["chapters"] = new_chs

    # 刷新单调版本与全部内容指纹（禁止复用微切前旧 edit_sha256 / plan_sha256 / plan_fingerprint）
    next_rev = old_rev + 1
    updated["revision"] = next_rev
    updated["plan_revision"] = next_rev
    updated["plan_version"] = next_rev

    sync_sha = str(updated.get("sync_manifest_sha256") or "")
    updated["edit_sha256"] = canonical_sha256({"sync_manifest_sha256": sync_sha, "source_spans": remapped_spans})

    cam_dur: dict[str, int] = {}
    piece_count = 0
    for sh in remapped_shots:
        cid = str(sh["camera_id"])
        cam_dur[cid] = cam_dur.get(cid, 0) + (int(sh["output_end_ms"]) - int(sh["output_start_ms"]))
        piece_count += len(sh.get("pieces") or [])
    summary = dict(updated.get("summary") or {}) if isinstance(updated.get("summary"), Mapping) else {}
    summary["shot_count"] = len(remapped_shots)
    summary["piece_count"] = piece_count
    summary["camera_duration_ms"] = cam_dur
    summary["output_duration_ms"] = eff_dur
    if isinstance(updated.get("splices"), list):
        same_spk = [sp for sp in updated["splices"] if isinstance(sp, Mapping) and sp.get("same_speaker")]
        summary["jumpcut_total"] = len(same_spk)
        summary["jumpcut_hidden"] = sum(1 for sp in same_spk if sp.get("hidden_by"))
    updated["summary"] = summary

    updated["x_filler_trim"] = {
        "applied": True,
        "previous_plan_revision": old_rev,
        "previous_plan_sha256": old_plan_sha,
        "previous_edit_sha256": old_edit_sha,
        "shot_id_map": shot_id_map,
        "dropped_shot_ids": dropped_shot_ids,
        "trim_applied_source_sha256": trim_applied_source_sha256,
    }

    new_plan_sha = compute_plan_sha256(updated)
    updated["plan_sha256"] = new_plan_sha
    updated["plan_fingerprint"] = new_plan_sha

    errors = validate_contract(updated, SCHEMA_MULTICAM_PLAN)
    if errors:
        raise FillerTrimError("重映射后的 multicam_plan.json 未通过契约校验：" + "; ".join(errors))
    return updated


def remap_camera_plan(
    camera_plan: Mapping[str, Any],
    remapper: TimelineRemapper,
    *,
    actual_duration_ms: int | None = None,
    new_video_sha256: str | None = None,
) -> dict[str, Any]:
    """同步重映射 `camera_plan.json`（含 9:16 人脸居中裁切镜头），保证 100% 通过 `SCHEMA_CAMERA_PLAN`。"""
    updated = copy.deepcopy(dict(camera_plan))
    target_dur = int(actual_duration_ms) if (actual_duration_ms and actual_duration_ms > 0) else remapper.total_duration_ms

    new_shots: list[dict[str, Any]] = []
    for raw_shot in camera_plan.get("shots") or []:
        if not isinstance(raw_shot, Mapping):
            continue
        mapped = remapper.map_interval(int(raw_shot.get("start_ms", 0)), int(raw_shot.get("end_ms", 0)))
        if mapped is None:
            continue
        ns, ne = mapped
        sh = dict(raw_shot)
        sh["start_ms"] = int(ns)
        sh["end_ms"] = int(ne)
        new_shots.append(sh)

    if not new_shots:
        # 极端兜底：保留首段构图覆盖全片
        first_raw = (camera_plan.get("shots") or [{}])[0]
        sh = dict(first_raw) if isinstance(first_raw, Mapping) else {}
        sh["start_ms"] = 0
        sh["end_ms"] = max(1, target_dur)
        new_shots = [sh]

    # 连续性校正：首段 0 起、段间严格相接、末段终点对齐 target_dur
    new_shots[0]["start_ms"] = 0
    for i in range(len(new_shots)):
        if i > 0:
            new_shots[i]["start_ms"] = int(new_shots[i - 1]["end_ms"])
        if int(new_shots[i]["end_ms"]) <= int(new_shots[i]["start_ms"]):
            new_shots[i]["end_ms"] = int(new_shots[i]["start_ms"]) + 1
        if "id" in new_shots[i]:
            new_shots[i]["id"] = f"shot_{i + 1:04d}"

    if target_dur > int(new_shots[-1]["start_ms"]):
        new_shots[-1]["end_ms"] = target_dur
        eff_dur = target_dur
    else:
        eff_dur = int(new_shots[-1]["end_ms"])

    updated["shots"] = new_shots
    updated["duration_ms"] = eff_dur
    if new_video_sha256 and "input_video_sha256" in updated:
        updated["input_video_sha256"] = new_video_sha256

    if isinstance(camera_plan.get("review_ranges"), list):
        new_ranges: list[Any] = []
        for rng in camera_plan["review_ranges"]:
            if isinstance(rng, Mapping) and rng.get("start_ms") is not None and rng.get("end_ms") is not None:
                mapped_r = remapper.map_interval(int(rng["start_ms"]), int(rng["end_ms"]))
                if mapped_r is not None:
                    r_entry = dict(rng)
                    r_entry["start_ms"] = max(0, min(eff_dur - 1, mapped_r[0]))
                    r_entry["end_ms"] = max(r_entry["start_ms"] + 1, min(eff_dur, mapped_r[1]))
                    new_ranges.append(r_entry)
            else:
                new_ranges.append(copy.deepcopy(rng))
        updated["review_ranges"] = new_ranges

    errors = validate_contract(updated, SCHEMA_CAMERA_PLAN)
    if errors:
        raise FillerTrimError("重映射后的 camera_plan.json 未通过契约校验：" + "; ".join(errors))
    return updated


# ============ 4. 共享帧/采样时钟 FFmpeg 渲染（单遍 & 分批共用） ============


def _video_track_timescale(fps_num: int, fps_den: int) -> int:
    """为 MP4 视频轨选择 `fps_num` 的精确整数倍 timescale，保证每帧持续精确整数 tick、跨批次无损拼接零漂移。"""
    num = max(1, int(fps_num))
    if num >= 10000:
        return num
    if num >= 1000:
        return num * 10
    return num * 1000


def _video_codec_args(codec: str, fps_num: int, fps_den: int = 1) -> list[str]:
    fps_val = float(fps_num) / float(max(1, fps_den))
    gop = max(1, int(round(fps_val if fps_val > 0 else 30.0)))
    rate_str = f"{int(fps_num)}/{int(fps_den)}"
    timescale_str = str(_video_track_timescale(fps_num, fps_den))
    common_tail = ["-g", str(gop), "-pix_fmt", "yuv420p", "-r", rate_str, "-video_track_timescale", timescale_str]
    if codec == "libx264":
        return [
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "19",
            *common_tail,
        ]
    return [
        "-c:v",
        codec,
        "-b:v",
        "8M",
        *common_tail,
    ]


def _wav_data_sample_count(wav_path: Path, *, channels: int, bytes_per_sample: int) -> int | None:
    """用纯 stdlib 解析 RIFF/WAVE `data` 块长度并计算精确采样帧数（兼容 pcm_f32le / pcm_s24le / pcm_s16le）。"""
    frame_bytes = max(1, int(channels) * int(bytes_per_sample))
    try:
        with wav_path.open("rb") as fh:
            hdr = fh.read(12)
            if len(hdr) < 12 or hdr[:4] != b"RIFF" or hdr[8:12] != b"WAVE":
                return None
            while True:
                chunk_hdr = fh.read(8)
                if len(chunk_hdr) < 8:
                    return None
                chunk_id = chunk_hdr[:4]
                chunk_size = struct.unpack("<I", chunk_hdr[4:8])[0]
                if chunk_id == b"data":
                    return int(chunk_size // frame_bytes)
                # RIFF 块按 2 字节对齐
                skip = chunk_size + (chunk_size % 2)
                fh.seek(skip, os.SEEK_CUR)
    except OSError:
        return None


def _extract_source_audio_wav(
    src_video: Path,
    output_wav: Path,
    *,
    sample_rate: int,
    channels: int,
    ffmpeg_bin: str,
    timeout_seconds: int,
) -> Path:
    """一次性无预跳转抽取完整 48kHz PCM WAV（单遍与分批路径共享，对齐容器零点 PTS 并规避 AAC `-ss` 抖动）。"""
    output_wav.parent.mkdir(parents=True, exist_ok=True)
    ext_cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(src_video),
        "-vn",
        "-af",
        "aresample=async=1:first_pts=0",
        "-ar",
        str(int(sample_rate)),
        "-ac",
        str(int(channels)),
        "-c:a",
        "pcm_f32le",
        str(output_wav),
    ]
    ext_proc = subprocess.run(
        ext_cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout_seconds,
    )
    if ext_proc.returncode != 0 or not output_wav.is_file() or output_wav.stat().st_size <= 44:
        tail = "\n".join((ext_proc.stderr or "").strip().splitlines()[-8:])
        raise FillerTrimError(f"抽取源音频 PCM 母带失败：{tail}")
    return output_wav


def _normalize_crossfade_ms(crossfade_ms: float) -> float:
    """将正值交叉淡化时长约束在 8.0–15.0ms（防止中文声调重影）；<= 0 时保留 0 表示关闭淡化。"""
    val = float(crossfade_ms)
    if val <= 0.0:
        return 0.0
    return max(MIN_CROSSFADE_MS, min(MAX_CROSSFADE_MS, val))


def _can_use_acrossfade_schedule(
    schedule: SharedFrameCutSchedule,
    crossfade_ms: float,
) -> tuple[bool, int]:
    """在整数采样域检验共享切表是否满足安全对称 `±half_xfade_samples` 的 `acrossfade=ns=...` 条件。"""
    segs = schedule.segments
    eff_xfade = _normalize_crossfade_ms(crossfade_ms)
    if len(segs) < 2 or eff_xfade <= 0.0:
        return False, 0
    half_xfade = int(round((eff_xfade / 2000.0) * float(schedule.sample_rate)))
    if half_xfade < 1:
        return False, 0
    xfade_samples = half_xfade * 2
    min_seg_samples = max(xfade_samples * 3, int(round(schedule.sample_rate * 0.030)))
    for idx, seg in enumerate(segs):
        if seg.audio_sample_count < min_seg_samples:
            return False, half_xfade
        if idx > 0:
            if seg.src_start_sample < half_xfade:
                return False, half_xfade
            prev = segs[idx - 1]
            if (seg.src_start_sample - prev.src_end_sample) < xfade_samples:
                return False, half_xfade
    return True, half_xfade


def _build_scheduled_audio_filter_chain(
    schedule: SharedFrameCutSchedule,
    *,
    audio_input_index: int = 0,
    crossfade_ms: float,
    out_label: str = "aout",
) -> tuple[list[str], bool]:
    """基于共享帧/采样切表构建单遍与分批完全一致的精确整数采样音频滤镜链。

    采用等功率 `qsin` 淡化曲线（`acrossfade=ns=...:c1=qsin:c2=qsin`），无论走 `acrossfade` 还是极短段降级
    `afade+concat`，输出采样总数均严格等于 `schedule.total_out_samples`（零样本漂移）。
    """
    segs = schedule.segments
    n = len(segs)
    if n == 1:
        seg = segs[0]
        return (
            [
                f"[{audio_input_index}:a:0]apad,"
                f"atrim=start_sample={seg.src_start_sample}:end_sample={seg.src_end_sample},"
                f"asetpts=N/SR/TB[{out_label}]"
            ],
            False,
        )

    eff_xfade = _normalize_crossfade_ms(crossfade_ms)
    use_acrossfade, half_xfade = _can_use_acrossfade_schedule(schedule, eff_xfade)
    xfade_samples = half_xfade * 2

    split_labels = "".join(f"[asrc{i}]" for i in range(n))
    lines: list[str] = [f"[{audio_input_index}:a:0]apad,asplit={n}{split_labels}"]
    trimmed_labels: list[str] = []

    if use_acrossfade:
        for idx, seg in enumerate(segs):
            r0 = seg.src_start_sample - (half_xfade if idx > 0 else 0)
            r1 = seg.src_end_sample + (half_xfade if idx < n - 1 else 0)
            lines.append(f"[asrc{idx}]atrim=start_sample={r0}:end_sample={r1},asetpts=N/SR/TB[a{idx}]")
            trimmed_labels.append(f"a{idx}")

        # 二叉树形归约等功率 acrossfade：精确样本重叠 ns=xfade_samples，深度 O(log N)，总样本数严格守恒
        current = list(trimmed_labels)
        stage = 0
        while len(current) > 1:
            next_level: list[str] = []
            for idx in range(0, len(current), 2):
                if idx + 1 >= len(current):
                    next_level.append(current[idx])
                    continue
                is_final = len(current) == 2
                dst = out_label if is_final else f"ax_s{stage}_{idx // 2}"
                lines.append(f"[{current[idx]}][{current[idx + 1]}]acrossfade=ns={xfade_samples}:c1=qsin:c2=qsin[{dst}]")
                next_level.append(dst)
            current = next_level
            stage += 1
        return lines, True

    # 降级安全路径：精确样本数 atrim + 采样级等功率 afade(qsin) + concat（同样严格 0 样本漂移）
    faded_labels: list[str] = []
    target_half_fd = max(1, int(round((max(0.0, eff_xfade) / 2000.0) * float(schedule.sample_rate))))
    for idx, seg in enumerate(segs):
        cnt = seg.audio_sample_count
        fd = min(target_half_fd, cnt // 3) if (eff_xfade > 0.0 and cnt >= 6) else 0
        chain = [f"[asrc{idx}]atrim=start_sample={seg.src_start_sample}:end_sample={seg.src_end_sample}", "asetpts=N/SR/TB"]
        if fd > 0:
            if idx > 0:
                chain.append(f"afade=t=in:ss=0:ns={fd}:curve=qsin")
            if idx < n - 1:
                chain.append(f"afade=t=out:ss={cnt - fd}:ns={fd}:curve=qsin")
        out_l = f"af{idx}"
        lines.append(",".join(chain) + f"[{out_l}]")
        faded_labels.append(out_l)
    concat_in = "".join(f"[{l}]" for l in faded_labels)
    lines.append(f"{concat_in}concat=n={n}:v=0:a=1[{out_label}]")
    return lines, False


def _build_scheduled_video_trim_input_and_filter(
    src_video: Path,
    seg: FrameCutSegment,
    schedule: SharedFrameCutSchedule,
    *,
    input_index: int,
    out_label: str,
) -> tuple[list[str], str]:
    """为单个共享切表分段构造 `-copyts` 精确预跳转输入参数与整数帧裁剪滤镜（单遍与分批共用）。"""
    fps = schedule.fps
    half_f = Fraction(1, 2) / fps
    base_start = Fraction(str(round(schedule.video_start_s, 6))) if abs(schedule.video_start_s) > 1e-6 else Fraction(0)
    seg_start_t = base_start + Fraction(seg.src_start_frame, 1) / fps
    seg_end_t = base_start + Fraction(seg.src_end_frame, 1) / fps

    pre_seek_s = max(0.0, float(seg_start_t) - 0.8)
    read_dur_s = (float(seg_end_t) - pre_seek_s) + 1.0
    input_args = ["-ss", f"{pre_seek_s:.6f}", "-t", f"{read_dur_s:.6f}", "-i", str(src_video)]

    if seg.src_start_frame == 0 and pre_seek_s == 0.0:
        filt = f"[{input_index}:v:0]trim=end_frame={seg.frame_count},setpts=PTS-STARTPTS[{out_label}]"
    else:
        trim_start_s = max(0.0, float(seg_start_t - half_f))
        filt = (
            f"[{input_index}:v:0]trim=start={trim_start_s:.9f},"
            f"trim=end_frame={seg.frame_count},setpts=PTS-STARTPTS[{out_label}]"
        )
    return input_args, filt


def _verify_rendered_av_sync(
    media_path: Path,
    schedule: SharedFrameCutSchedule,
    *,
    mode_label: str,
) -> tuple[MediaProbeReport, dict[str, Any]]:
    """拼接出口强校验：核对流完整、物理总帧数精确匹配、总音画时长差 `<= 1 帧` 且末尾无额外截断。"""
    probe_res = probe_media(media_path)
    if not probe_res.has_video or not probe_res.has_audio or probe_res.duration_ms <= 0:
        raise FillerTrimError(f"{mode_label}输出封装校验失败（缺失音轨或视频流）")

    vid_ms = int(probe_res.video_duration_ms) if probe_res.video_duration_ms is not None else int(probe_res.duration_ms)
    aud_ms = int(probe_res.audio_duration_ms) if probe_res.audio_duration_ms is not None else int(probe_res.duration_ms)
    expected_ms = int(schedule.total_duration_ms)
    frame_dur_ms = float(schedule.frame_duration_ms)
    # 严格门禁：总音画差与相对预期导出时长的偏差均必须 <= 1 个物理帧
    max_drift_ms = max(1.0, frame_dur_ms)
    av_diff_ms = abs(vid_ms - aud_ms)
    video_vs_expected_ms = abs(vid_ms - expected_ms)
    audio_vs_expected_ms = abs(aud_ms - expected_ms)

    frames_ok = (probe_res.nb_frames is None) or (int(probe_res.nb_frames) == schedule.total_out_frames)
    passed = (
        frames_ok
        and (av_diff_ms <= max_drift_ms)
        and (video_vs_expected_ms <= max_drift_ms)
        and (audio_vs_expected_ms <= max_drift_ms)
    )
    av_check = {
        "passed": passed,
        "expected_frames": schedule.total_out_frames,
        "actual_frames": int(probe_res.nb_frames) if probe_res.nb_frames is not None else None,
        "expected_samples": schedule.total_out_samples,
        "expected_duration_ms": expected_ms,
        "video_duration_ms": vid_ms,
        "audio_duration_ms": aud_ms,
        "av_diff_ms": av_diff_ms,
        "video_vs_expected_ms": video_vs_expected_ms,
        "audio_vs_expected_ms": audio_vs_expected_ms,
        "frame_duration_ms": round(frame_dur_ms, 6),
        "max_allowed_drift_ms": round(max_drift_ms, 6),
    }
    if not passed:
        raise FillerTrimError(
            f"{mode_label}音画时钟校验失败（超出 1 帧容差或发生帧截断）："
            f"frames={av_check['actual_frames']}/{av_check['expected_frames']}, "
            f"video={vid_ms}ms, audio={aud_ms}ms, expected={expected_ms}ms, "
            f"av_diff={av_diff_ms}ms > {max_drift_ms:.3f}ms"
        )
    return probe_res, av_check


def _ensure_schedule(
    keep_intervals: Sequence[tuple[int, int]] | None,
    *,
    schedule: SharedFrameCutSchedule | None,
    src_probe: MediaProbeReport,
) -> SharedFrameCutSchedule:
    if schedule is not None:
        return schedule
    if not keep_intervals:
        raise ValueError("keep_intervals 或 schedule 必须至少提供一个")
    fps_num, fps_den = resolve_fps_fraction(src_probe)
    sr = int(src_probe.audio_sample_rate or 48000)
    src_frames = int(src_probe.nb_frames) if (src_probe.nb_frames and src_probe.nb_frames > 0) else None
    src_dur = int(src_probe.video_duration_ms or src_probe.duration_ms or keep_intervals[-1][1])
    return build_shared_frame_cut_schedule(
        keep_intervals,
        fps_num=fps_num,
        fps_den=fps_den,
        sample_rate=sr,
        total_duration_ms=src_dur,
        source_total_frames=src_frames,
        video_start_s=float(src_probe.video_start_s or 0.0),
    )


def _render_single_pass_trim(
    src_video: Path,
    out_video: Path,
    keep_intervals: Sequence[tuple[int, int]] | None = None,
    *,
    schedule: SharedFrameCutSchedule | None = None,
    src_probe: MediaProbeReport,
    crossfade_ms: float,
    encoder_name: str,
    work_dir: Path,
    ffmpeg_bin: str,
    timeout_seconds: int,
) -> dict[str, Any]:
    """高精度单遍 FFmpeg 裁剪：消费共享帧/采样切表，视频按整数帧裁剪，音频按精确采样数衔接，禁止 `-shortest` 掩盖漂移。"""
    work_dir.mkdir(parents=True, exist_ok=True)
    sched = _ensure_schedule(keep_intervals, schedule=schedule, src_probe=src_probe)
    sample_rate = sched.sample_rate
    channels = int(src_probe.audio_channels or 2)
    fc_flag = filter_complex_script_flag(ffmpeg_bin)

    # 先一次性无预跳转抽取完整 PCM WAV，确保音频采样时钟 0 偏移（与分批路径共用完全一致的音频切表）
    full_audio_wav = work_dir / "full_src_audio.wav"
    _extract_source_audio_wav(
        src_video,
        full_audio_wav,
        sample_rate=sample_rate,
        channels=channels,
        ffmpeg_bin=ffmpeg_bin,
        timeout_seconds=timeout_seconds,
    )

    cmd_inputs: list[str] = ["-i", str(full_audio_wav)]
    v_lines: list[str] = []
    rate_expr = f"{sched.fps_num}/{sched.fps_den}"

    for idx, seg in enumerate(sched.segments):
        in_args, v_filt = _build_scheduled_video_trim_input_and_filter(
            src_video,
            seg,
            sched,
            input_index=idx + 1,
            out_label=f"v{idx}",
        )
        cmd_inputs.extend(in_args)
        v_lines.append(v_filt)

    if len(sched.segments) == 1:
        v_lines.append(f"[v0]setpts=N/({rate_expr})/TB,format=yuv420p[vout]")
    else:
        v_concat_in = "".join(f"[v{i}]" for i in range(len(sched.segments)))
        v_lines.append(f"{v_concat_in}concat=n={len(sched.segments)}:v=1:a=0,setpts=N/({rate_expr})/TB,format=yuv420p[vout]")

    a_lines, use_acrossfade = _build_scheduled_audio_filter_chain(
        sched,
        audio_input_index=0,
        crossfade_ms=crossfade_ms,
        out_label="aout",
    )

    script_path = work_dir / "filler_trim_single_pass.ffgraph"
    script_path.write_text(";\n".join(v_lines + a_lines) + "\n", encoding="utf-8")

    out_video.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = out_video.with_name(f".{out_video.stem}.{os.getpid()}.part.mp4")

    codecs_to_try = [encoder_name]
    if encoder_name != "libx264":
        codecs_to_try.append("libx264")

    last_err = ""
    warnings: list[str] = []

    try:
        for attempt_idx, codec in enumerate(codecs_to_try):
            cmd = [
                ffmpeg_bin,
                "-hide_banner",
                "-nostdin",
                "-loglevel",
                "error",
                "-y",
                "-copyts",
                *cmd_inputs,
                fc_flag,
                str(script_path),
                "-map",
                "[vout]",
                "-map",
                "[aout]",
                *_video_codec_args(codec, sched.fps_num, sched.fps_den),
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-ar",
                str(sample_rate),
                "-ac",
                str(channels),
                "-movflags",
                "+faststart",
                str(tmp_out),
            ]
            proc = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=timeout_seconds,
            )
            if proc.returncode == 0 and tmp_out.is_file() and tmp_out.stat().st_size > 0:
                if attempt_idx > 0:
                    warnings.append(f"硬编 {encoder_name} 失败，已自动回退 libx264")
                probe_res, av_check = _verify_rendered_av_sync(tmp_out, sched, mode_label="单遍微切")
                os.replace(tmp_out, out_video)
                return {
                    "mode": "single_pass",
                    "audio_blend": "acrossfade_qsin" if use_acrossfade else "afade_concat",
                    "crossfade_ms": _normalize_crossfade_ms(crossfade_ms),
                    "encoder_used": codec,
                    "probe": probe_res,
                    "schedule": sched,
                    "av_sync_check": av_check,
                    "batch_frame_checks": [
                        {
                            "batch_index": 0,
                            "segment_count": len(sched.segments),
                            "expected_frames": sched.total_out_frames,
                            "actual_frames": av_check["actual_frames"],
                        }
                    ],
                    "warnings": warnings,
                }
            last_err = "\n".join((proc.stderr or "").strip().splitlines()[-10:])
            if tmp_out.exists():
                try:
                    tmp_out.unlink()
                except OSError:
                    pass
    finally:
        if tmp_out.exists():
            try:
                tmp_out.unlink()
            except OSError:
                pass

    raise FillerTrimError(f"单遍 FFmpeg 去口癖微切失败：{last_err}")


def _render_batched_trim(
    src_video: Path,
    out_video: Path,
    keep_intervals: Sequence[tuple[int, int]] | None = None,
    *,
    schedule: SharedFrameCutSchedule | None = None,
    src_probe: MediaProbeReport,
    crossfade_ms: float,
    encoder_name: str,
    work_dir: Path,
    ffmpeg_bin: str,
    timeout_seconds: int,
) -> dict[str, Any]:
    """超多切口（> 28 段）分批渲染：与单遍共用同一份共享帧/采样切表，逐批校验帧数并无 `-shortest` 精准封装。"""
    work_dir.mkdir(parents=True, exist_ok=True)
    sched = _ensure_schedule(keep_intervals, schedule=schedule, src_probe=src_probe)
    sample_rate = sched.sample_rate
    channels = int(src_probe.audio_channels or 2)
    fc_flag = filter_complex_script_flag(ffmpeg_bin)
    rate_expr = f"{sched.fps_num}/{sched.fps_den}"
    warnings: list[str] = []

    # Step 1: 抽取完整 48kHz PCM WAV，复用与单遍完全相同的精确样本滤镜链产出无缝音轨
    full_audio_wav = work_dir / "full_src_audio.wav"
    _extract_source_audio_wav(
        src_video,
        full_audio_wav,
        sample_rate=sample_rate,
        channels=channels,
        ffmpeg_bin=ffmpeg_bin,
        timeout_seconds=timeout_seconds,
    )

    a_lines, eff_acrossfade = _build_scheduled_audio_filter_chain(
        sched,
        audio_input_index=0,
        crossfade_ms=crossfade_ms,
        out_label="aout",
    )
    a_script = work_dir / "audio_trim_all.ffgraph"
    a_script.write_text(";\n".join(a_lines) + "\n", encoding="utf-8")
    trimmed_audio_wav = work_dir / "trimmed_audio.wav"
    a_cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(full_audio_wav),
        fc_flag,
        str(a_script),
        "-map",
        "[aout]",
        "-vn",
        "-ar",
        str(sample_rate),
        "-ac",
        str(channels),
        "-c:a",
        "pcm_f32le",
        str(trimmed_audio_wav),
    ]
    a_proc = subprocess.run(a_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout_seconds)
    if a_proc.returncode != 0 or not trimmed_audio_wav.is_file():
        tail = "\n".join((a_proc.stderr or "").strip().splitlines()[-8:])
        raise FillerTrimError(f"全片音频精确采样微淡拼轨失败：{tail}")

    wav_samples = _wav_data_sample_count(trimmed_audio_wav, channels=channels, bytes_per_sample=4)
    if wav_samples is not None and wav_samples != sched.total_out_samples:
        raise FillerTrimError(
            f"分批音频总采样数不匹配：实际 {wav_samples} vs 切表预期 {sched.total_out_samples}"
        )

    # Step 2: 视频按每批 24 段消费共享切表渲染，并逐批核对精确帧数（杜绝批次接缝截断）
    batch_videos: list[Path] = []
    batch_frame_checks: list[dict[str, Any]] = []
    codecs_seen: set[str] = set()
    codecs_to_try = [encoder_name] + (["libx264"] if encoder_name != "libx264" else [])

    for batch_num, b_idx in enumerate(range(0, len(sched.segments), BATCH_VIDEO_KEEP_SEGMENTS)):
        batch = sched.segments[b_idx : b_idx + BATCH_VIDEO_KEEP_SEGMENTS]
        expected_batch_frames = sum(seg.frame_count for seg in batch)
        b_inputs: list[str] = []
        bv_lines: list[str] = []
        for idx, seg in enumerate(batch):
            in_args, v_filt = _build_scheduled_video_trim_input_and_filter(
                src_video,
                seg,
                sched,
                input_index=idx,
                out_label=f"v{idx}",
            )
            b_inputs.extend(in_args)
            bv_lines.append(v_filt)
        if len(batch) == 1:
            bv_lines.append(f"[v0]setpts=N/({rate_expr})/TB,format=yuv420p[vout]")
        else:
            v_in = "".join(f"[v{i}]" for i in range(len(batch)))
            bv_lines.append(f"{v_in}concat=n={len(batch)}:v=1:a=0,setpts=N/({rate_expr})/TB,format=yuv420p[vout]")

        b_script = work_dir / f"vbatch_{b_idx:04d}.ffgraph"
        b_script.write_text(";\n".join(bv_lines) + "\n", encoding="utf-8")
        b_out = work_dir / f"vbatch_{b_idx:04d}.mp4"

        ok = False
        last_err = ""
        for attempt_idx, codec in enumerate(codecs_to_try):
            v_cmd = [
                ffmpeg_bin,
                "-hide_banner",
                "-nostdin",
                "-loglevel",
                "error",
                "-y",
                "-copyts",
                *b_inputs,
                fc_flag,
                str(b_script),
                "-map",
                "[vout]",
                "-an",
                *_video_codec_args(codec, sched.fps_num, sched.fps_den),
                str(b_out),
            ]
            v_proc = subprocess.run(v_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout_seconds)
            if v_proc.returncode == 0 and b_out.is_file() and b_out.stat().st_size > 0:
                b_probe = probe_media(b_out)
                if b_probe.nb_frames is not None and int(b_probe.nb_frames) != expected_batch_frames:
                    last_err = f"batch {batch_num} 帧数偏差：{b_probe.nb_frames} != {expected_batch_frames}"
                    b_out.unlink(missing_ok=True)
                    continue
                codecs_seen.add(codec)
                if attempt_idx > 0:
                    warnings.append(f"视频批次 {b_idx} 硬编回退 libx264")
                batch_frame_checks.append(
                    {
                        "batch_index": batch_num,
                        "segment_count": len(batch),
                        "expected_frames": expected_batch_frames,
                        "actual_frames": int(b_probe.nb_frames) if b_probe.nb_frames is not None else None,
                    }
                )
                ok = True
                break
            last_err = "\n".join((v_proc.stderr or "").strip().splitlines()[-8:])
        if not ok:
            raise FillerTrimError(f"视频分批裁剪失败（batch {b_idx}）：{last_err}")
        batch_videos.append(b_out)

    # Step 3: 无损拼接视频批次 + 无 `-shortest` 精确封装无缝音轨，并在出口硬验总音画差 <= 1 帧
    concat_list = work_dir / "vbatches_concat.txt"
    concat_list.write_text(
        "\n".join(f"file '{_escape_concat_path(bv)}'" for bv in batch_videos) + "\n",
        encoding="utf-8",
    )
    out_video.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = out_video.with_name(f".{out_video.stem}.{os.getpid()}.part.mp4")
    try:
        mux_cmd = [
            ffmpeg_bin,
            "-hide_banner",
            "-nostdin",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_list),
            "-i",
            str(trimmed_audio_wav),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
        ]
        if len(codecs_seen) == 1:
            mux_cmd.extend(["-c:v", "copy"])
        else:
            mux_cmd.extend(_video_codec_args("libx264", sched.fps_num, sched.fps_den))
        mux_cmd.extend(
            [
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-ar",
                str(sample_rate),
                "-ac",
                str(channels),
                "-movflags",
                "+faststart",
                str(tmp_out),
            ]
        )
        m_proc = subprocess.run(mux_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout_seconds)
        if m_proc.returncode != 0 or not tmp_out.is_file():
            tail = "\n".join((m_proc.stderr or "").strip().splitlines()[-8:])
            raise FillerTrimError(f"分批音画封装失败：{tail}")
        probe_res, av_check = _verify_rendered_av_sync(tmp_out, sched, mode_label="分批微切")
        os.replace(tmp_out, out_video)
        return {
            "mode": "batched_pass",
            "audio_blend": "acrossfade_qsin" if eff_acrossfade else "afade_concat",
            "crossfade_ms": _normalize_crossfade_ms(crossfade_ms),
            "encoder_used": next(iter(codecs_seen)) if len(codecs_seen) == 1 else "libx264",
            "probe": probe_res,
            "schedule": sched,
            "av_sync_check": av_check,
            "batch_frame_checks": batch_frame_checks,
            "warnings": warnings,
        }
    finally:
        if tmp_out.exists():
            try:
                tmp_out.unlink()
            except OSError:
                pass


# ============ 5. 全契约可恢复原子提交、快照备份与端到端编排 ============


def _discover_camera_plan_paths(cut_dir: Path) -> list[Path]:
    found: list[Path] = []
    for cand in (cut_dir / "camera_plan.json", cut_dir / "polish" / "camera_plan.json"):
        if cand.is_file():
            found.append(cand)
    return found


def _resolve_multicam_plan_for_trim(
    src_cut_dir: Path,
    handoff: Mapping[str, Any],
    multicam_plan_path: str | Path | None,
) -> Path | None:
    """解析待联动重映射的 `multicam_plan.json` 路径：优先显式传入，其次同目录，再回查 `handoff.x_multicam.multicam_plan_path`。"""
    if multicam_plan_path is not None:
        explicit = Path(multicam_plan_path).expanduser().resolve()
        return explicit if explicit.is_file() else None
    same_dir = src_cut_dir / "multicam_plan.json"
    if same_dir.is_file():
        return same_dir
    x_mc = handoff.get("x_multicam")
    if isinstance(x_mc, Mapping):
        raw_p = x_mc.get("multicam_plan_path")
        if isinstance(raw_p, str) and raw_p.strip():
            cand = Path(raw_p.strip()).expanduser()
            if not cand.is_absolute():
                cand = (src_cut_dir / cand).resolve()
            else:
                cand = cand.resolve()
            if cand.is_file():
                return cand
    return None


def _atomic_replace_from_file(src_file: Path, dst_file: Path) -> None:
    """跨设备安全原子替换：同挂载直接 `os.replace`，跨挂载先拷入目标同目录临时文件再 `os.replace`。"""
    dst_file.parent.mkdir(parents=True, exist_ok=True)
    src_dev = src_file.stat().st_dev
    dst_dev = dst_file.parent.stat().st_dev
    if src_dev == dst_dev:
        os.replace(src_file, dst_file)
        return
    sibling_tmp = dst_file.with_name(f".{dst_file.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.part")
    try:
        shutil.copy2(src_file, sibling_tmp)
        os.replace(sibling_tmp, dst_file)
    finally:
        if sibling_tmp.exists():
            try:
                sibling_tmp.unlink()
            except OSError:
                pass
    try:
        src_file.unlink()
    except OSError:
        pass


def _commit_staged_artifact(role: str, staged_path: Path, target_path: Path) -> None:
    """可恢复事务单工件提交点（按 role 独立提交，便于单测精准注入任意节点失败并验证全量回滚）。"""
    _ = role  # role 用于事务追踪与故障注入识别
    _atomic_replace_from_file(staged_path, target_path)


def _restore_file_from_backup(backup_path: Path, target_path: Path) -> None:
    """从不可变 `.raw` 备份复制并原子还原目标文件（绝不消耗原备份文件）。"""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    sibling_tmp = target_path.with_name(f".{target_path.name}.restore.{os.getpid()}.{uuid.uuid4().hex[:8]}.part")
    try:
        shutil.copy2(backup_path, sibling_tmp)
        os.replace(sibling_tmp, target_path)
    finally:
        if sibling_tmp.exists():
            try:
                sibling_tmp.unlink()
            except OSError:
                pass


def _rollback_transaction_entries(entries: Sequence[Mapping[str, Any]]) -> list[str]:
    """按逆序回滚全部已提交或已触达的目标工件，恢复至完整原始基线（或清除新文件）。"""
    errors: list[str] = []
    for entry in reversed(list(entries)):
        target = Path(str(entry["target_path"]))
        existed = bool(entry.get("existed", False))
        backup_raw = entry.get("backup_path")
        orig_sha = entry.get("orig_sha256")
        try:
            if existed:
                if not backup_raw or not Path(str(backup_raw)).is_file():
                    errors.append(f"缺少回滚备份文件：{entry.get('role')} -> {backup_raw}")
                    continue
                _restore_file_from_backup(Path(str(backup_raw)), target)
                if orig_sha and file_sha256(target) != str(orig_sha):
                    errors.append(f"回滚校验失败（SHA 不一致）：{target}")
            else:
                if target.exists():
                    target.unlink()
        except Exception as exc:
            errors.append(f"回滚 {entry.get('role')} ({target}) 失败：{exc}")
    return errors


def _copy_file_atomic(src_file: Path, dst_file: Path) -> None:
    """原子复制文件至目标路径（经同目录临时文件 + os.replace，避免半写覆盖）。"""
    dst_file.parent.mkdir(parents=True, exist_ok=True)
    sibling_tmp = dst_file.with_name(f".{dst_file.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.copytmp")
    try:
        shutil.copy2(src_file, sibling_tmp)
        os.replace(sibling_tmp, dst_file)
    finally:
        if sibling_tmp.exists():
            try:
                sibling_tmp.unlink()
            except OSError:
                pass


def _reconcile_plan_cuts_with_schedule(
    plan: dict[str, Any],
    schedule: SharedFrameCutSchedule,
    *,
    min_cut_ms: int = DEFAULT_MIN_CUT_MS,
) -> bool:
    """核对 `plan["cuts"]` 与最终帧切表 `schedule` 的真实存活切口，并仅对真实存活切口登记字幕删除索引。

    返回 `True` 表示有切口在帧量化后被合并放弃并完成了降级与索引重算。
    """
    segs = schedule.segments
    if not segs or not plan.get("cuts"):
        return False

    excluded_gaps: list[tuple[int, int]] = []
    if segs[0].src_start_frame > 0:
        excluded_gaps.append((0, segs[0].src_start_frame))
    for i in range(len(segs) - 1):
        if segs[i + 1].src_start_frame > segs[i].src_end_frame:
            excluded_gaps.append((segs[i].src_end_frame, segs[i + 1].src_start_frame))
    if segs[-1].src_end_frame < schedule.source_total_frames:
        excluded_gaps.append((segs[-1].src_end_frame, schedule.source_total_frames))

    fps = schedule.fps
    min_cut_frac = Fraction(max(1, int(min_cut_ms)), 1)
    surviving_cuts: list[dict[str, Any]] = []
    skipped_audio_cuts: list[dict[str, Any]] = list(plan.get("skipped_audio_cuts") or [])
    mutated = False

    for cut in list(plan.get("cuts") or []):
        cs = int(cut["snapped_start_ms"])
        ce = int(cut["snapped_end_ms"])
        q_sf = int(cut.get("quantized_start_frame", math.ceil(Fraction(cs, 1000) * fps)))
        q_ef = int(cut.get("quantized_end_frame", math.floor(Fraction(ce, 1000) * fps)))
        q_sf = max(0, min(q_sf, schedule.source_total_frames))
        q_ef = max(0, min(q_ef, schedule.source_total_frames))

        matched_frames = 0
        for g_s, g_e in excluded_gaps:
            ov = min(q_ef, g_e) - max(q_sf, g_s)
            if ov > 0:
                matched_frames += ov

        if matched_frames <= 0 or (Fraction(matched_frames * 1000, 1) / fps) < min_cut_frac:
            mutated = True
            for sub_item in cut.get("items") or []:
                skipped_entry = dict(sub_item)
                skipped_entry["safe_audio_cut"] = False
                skipped_entry["cut_mode"] = "aborted_audio_cut"
                skipped_entry["audio_skip_reason"] = "frame_schedule_cut_merged"
                skipped_audio_cuts.append(skipped_entry)
            continue

        cut["cut_index"] = len(surviving_cuts)
        cut["quantized_start_frame"] = q_sf
        cut["quantized_end_frame"] = q_ef
        cut["quantized_start_ms"] = int(round(Fraction(q_sf * 1000, 1) / fps))
        cut["quantized_end_ms"] = int(round(Fraction(q_ef * 1000, 1) / fps))
        cut["quantized_trimmed_ms"] = max(0, cut["quantized_end_ms"] - cut["quantized_start_ms"])
        surviving_cuts.append(cut)

    if not mutated:
        return False

    confirmed_audio_indices: dict[str, set[int]] = {}
    category_counts: dict[str, int] = {}
    for cut in surviving_cuts:
        for sub_item in cut.get("items") or []:
            seg_id = str(sub_item["segment_id"])
            s_tok = int(sub_item["start_token"])
            e_tok = int(sub_item["end_token"])
            bucket = confirmed_audio_indices.setdefault(seg_id, set())
            for idx in range(s_tok, e_tok + 1):
                bucket.add(idx)
            cat = str(sub_item["category"])
            category_counts[cat] = category_counts.get(cat, 0) + 1

    for seg_id, action in (plan.get("segment_token_actions") or {}).items():
        if isinstance(action, dict):
            action["audio_cut_indices"] = sorted(confirmed_audio_indices.get(seg_id, set()))

    plan["cuts"] = surviving_cuts
    plan["skipped_audio_cuts"] = skipped_audio_cuts
    plan["audio_cut_count"] = len(surviving_cuts)
    plan["skipped_audio_cut_count"] = len(skipped_audio_cuts)
    plan["category_counts"] = category_counts
    return True


def _recover_incomplete_transaction(
    dst_cut_dir: Path,
    h_path: Path,
    src_video: Path,
) -> bool:
    """启动恢复门禁：若上次事务崩溃遗留 `.filler_trim_txn.json` 或出现「新视频 + 旧契约」半态，自动从完整 `.raw` 基线恢复。"""
    txn_path = dst_cut_dir / _TXN_JOURNAL_FILENAME
    if txn_path.is_file():
        try:
            txn_data = read_json(txn_path)
        except Exception as exc:
            raise FillerTrimError(f"无法读取未完成微切事务日志 {txn_path}：{exc}") from exc
        if isinstance(txn_data, Mapping) and h_path.is_file() and src_video.is_file():
            txn_src_sha = str(txn_data.get("trim_applied_source_sha256") or "")
            txn_trimmed_sha = str(txn_data.get("trimmed_video_sha256") or "")
            if txn_src_sha:
                try:
                    cur_h = read_json(h_path)
                except Exception:
                    cur_h = None
                if isinstance(cur_h, Mapping):
                    x_trim = cur_h.get("x_filler_trim")
                    already_marked = isinstance(x_trim, Mapping) and bool(x_trim.get("applied"))
                    h_vid_sha = str((cur_h.get("edited") or {}).get("sha256") or "")
                    cur_vid_sha = file_sha256(src_video)
                    if (
                        not already_marked
                        and cur_vid_sha == h_vid_sha
                        and cur_vid_sha != txn_src_sha
                        and (not txn_trimmed_sha or cur_vid_sha != txn_trimmed_sha)
                    ):
                        # 同一 Cut 已被全新重渲版本 B 完整覆盖：丢弃过期旧事务日志，严禁用旧版 A 快照覆盖新版 B
                        txn_path.unlink(missing_ok=True)
                        return False
        entries = list(txn_data.get("entries") or []) if isinstance(txn_data, Mapping) else []
        rb_errs = _rollback_transaction_entries(entries)
        if rb_errs:
            raise FillerTrimError("恢复上次未完成微切事务失败：" + "; ".join(rb_errs))
        txn_path.unlink(missing_ok=True)
        return True

    # 防御性半态检查：若当前 handoff 尚未标记 applied，但其 edited.sha256 与当前视频不符，
    # 且存在完整 .raw 基线快照与 handoff 原始 SHA 吻合，则自动还原至原始基线，绝不拿旧词时间二次误切新视频
    snapshot_manifest = dst_cut_dir / _RAW_SNAPSHOT_DIRNAME / _RAW_SNAPSHOT_MANIFEST
    if snapshot_manifest.is_file() and h_path.is_file() and src_video.is_file():
        try:
            cur_h = read_json(h_path)
            snap = read_json(snapshot_manifest)
        except Exception:
            return False
        if not isinstance(cur_h, Mapping) or not isinstance(snap, Mapping):
            return False
        x_trim = cur_h.get("x_filler_trim")
        already_marked = isinstance(x_trim, Mapping) and bool(x_trim.get("applied"))
        h_vid_sha = str((cur_h.get("edited") or {}).get("sha256") or "")
        snap_src_sha = str(snap.get("source_video_sha256") or "")
        cur_vid_sha = file_sha256(src_video)
        if not already_marked and snap_src_sha and h_vid_sha == snap_src_sha and cur_vid_sha != snap_src_sha:
            entries = list(snap.get("entries") or [])
            rb_errs = _rollback_transaction_entries(entries)
            if rb_errs:
                raise FillerTrimError("检测到新视频与旧契约半成品且自动回滚失败：" + "; ".join(rb_errs))
            return True
    return False


def _prepare_raw_baseline_snapshot(
    *,
    in_place: bool,
    dst_cut_dir: Path,
    staging_dir: Path,
    src_video: Path,
    commit_targets: Sequence[tuple[str, Path]],
) -> tuple[Path | None, Path | None, list[dict[str, Any]]]:
    """为所有即将覆盖的目标工件创建成套可恢复 `.raw` 事务前基线快照（视频 + 全部原契约）。

    A2 防混拼不变量：
    - 若当前 `edited.mp4` 已变成全新的未微切视频版本 B（SHA 不等于既有快照记录的
      `source_video_sha256` 且不等于 `trimmed_video_sha256`，或与现有 `edited.raw.mp4` 不一致），
      严禁复用旧版 A 的 `.raw` 快照，必须原子覆盖刷新为当前版本 B 的完整成套产物快照！
    """
    if in_place:
        cur_vid_sha = file_sha256(src_video)
        raw_video_backup = src_video.parent / f"{src_video.stem}.raw{src_video.suffix}"
        snap_dir = dst_cut_dir / _RAW_SNAPSHOT_DIRNAME
        snap_dir.mkdir(parents=True, exist_ok=True)
        snap_manifest_path = snap_dir / _RAW_SNAPSHOT_MANIFEST

        prev_snap: Mapping[str, Any] | None = None
        existing_by_target: dict[str, dict[str, Any]] = {}
        if snap_manifest_path.is_file():
            try:
                loaded_snap = read_json(snap_manifest_path)
                if isinstance(loaded_snap, Mapping):
                    prev_snap = loaded_snap
                    for item in loaded_snap.get("entries") or []:
                        if isinstance(item, Mapping) and item.get("target_path"):
                            existing_by_target[str(Path(str(item["target_path"])).resolve())] = dict(item)
            except Exception:
                prev_snap = None
                existing_by_target = {}

        prev_src_sha = str(prev_snap.get("source_video_sha256") or "") if isinstance(prev_snap, Mapping) else ""
        prev_trimmed_sha = str(prev_snap.get("trimmed_video_sha256") or "") if isinstance(prev_snap, Mapping) else ""
        is_new_source_version = (
            prev_snap is None
            or not prev_src_sha
            or (cur_vid_sha != prev_src_sha and (not prev_trimmed_sha or cur_vid_sha != prev_trimmed_sha))
            or not raw_video_backup.is_file()
            or file_sha256(raw_video_backup) != cur_vid_sha
        )
        if is_new_source_version:
            _copy_file_atomic(src_video, raw_video_backup)
            existing_by_target = {}

        entries: list[dict[str, Any]] = []
        keep_backup_paths: set[Path] = {snap_manifest_path.resolve()}
        for idx, (role, target_path) in enumerate(commit_targets):
            resolved_target = target_path.resolve()
            key = str(resolved_target)

            if not is_new_source_version and key in existing_by_target:
                prev_entry = dict(existing_by_target[key])
                prev_entry["role"] = role
                prev_existed = bool(prev_entry.get("existed"))
                prev_bpath = Path(str(prev_entry["backup_path"])).resolve() if prev_entry.get("backup_path") else None
                prev_sha = str(prev_entry.get("orig_sha256") or "")
                matches_live = (
                    (not prev_existed and not resolved_target.exists())
                    or (
                        prev_existed
                        and resolved_target.is_file()
                        and prev_bpath is not None
                        and prev_bpath.is_file()
                        and prev_sha
                        and file_sha256(resolved_target) == prev_sha
                        and file_sha256(prev_bpath) == prev_sha
                    )
                )
                if matches_live:
                    if prev_bpath is not None:
                        keep_backup_paths.add(prev_bpath)
                    entries.append(prev_entry)
                    continue

            if role == "video":
                entries.append(
                    {
                        "role": role,
                        "target_path": key,
                        "backup_path": str(raw_video_backup.resolve()),
                        "existed": True,
                        "orig_sha256": cur_vid_sha,
                    }
                )
            elif resolved_target.is_file():
                safe_name = f"{idx:02d}_{role}_{resolved_target.stem}.raw{resolved_target.suffix}"
                bpath = (snap_dir / safe_name).resolve()
                _copy_file_atomic(resolved_target, bpath)
                keep_backup_paths.add(bpath)
                entries.append(
                    {
                        "role": role,
                        "target_path": key,
                        "backup_path": str(bpath),
                        "existed": True,
                        "orig_sha256": file_sha256(bpath),
                    }
                )
            else:
                entries.append(
                    {
                        "role": role,
                        "target_path": key,
                        "backup_path": None,
                        "existed": False,
                        "orig_sha256": None,
                    }
                )

        snapshot_payload = {
            "schema_version": "talkcut.filler_trim_raw_snapshot/v1",
            "created_at": _now_iso_tz(),
            "source_video_sha256": cur_vid_sha,
            "trimmed_video_sha256": None,
            "raw_video_backup": str(raw_video_backup.resolve()),
            "entries": entries,
        }
        atomic_write_json(snap_manifest_path, snapshot_payload)

        # 清理旧版本残留在快照目录中但本次不再引用的陈旧备份文件
        for child in snap_dir.iterdir():
            try:
                if child.is_file() and child.resolve() not in keep_backup_paths:
                    child.unlink(missing_ok=True)
            except OSError:
                pass
        return raw_video_backup, snap_manifest_path, entries

    # 非原地（--out-cut）模式：也在 staging 内为目标目录已存在的旧文件保留回滚快照，确保失败不留半成品
    rb_dir = staging_dir / "_rollback_backup"
    rb_dir.mkdir(parents=True, exist_ok=True)
    entries = []
    for idx, (role, target_path) in enumerate(commit_targets):
        resolved_target = target_path.resolve()
        if resolved_target.is_file():
            bpath = rb_dir / f"{idx:02d}_{role}_{resolved_target.name}"
            shutil.copy2(resolved_target, bpath)
            entries.append(
                {
                    "role": role,
                    "target_path": str(resolved_target),
                    "backup_path": str(bpath.resolve()),
                    "existed": True,
                    "orig_sha256": file_sha256(bpath),
                }
            )
        else:
            entries.append(
                {
                    "role": role,
                    "target_path": str(resolved_target),
                    "backup_path": None,
                    "existed": False,
                    "orig_sha256": None,
                }
            )
    return None, None, entries


def _validate_staged_commit_bundle(
    *,
    staged_video: Path,
    staged_handoff: Path,
    staged_srt: Path | None,
    staged_mc_plan: Path | None,
    staged_cam_plans: Sequence[Path],
    staged_report: Path,
    schedule: SharedFrameCutSchedule,
    expected_video_sha: str,
    expected_duration_ms: int,
    expected_source_sha: str,
) -> None:
    """提交前全量门禁校验：严禁在任一产物缺失、空文件、契约非法或音画时钟不齐前覆盖目标 `edited.mp4`。"""
    required_files: list[tuple[str, Path]] = [
        ("video", staged_video),
        ("handoff", staged_handoff),
        ("report", staged_report),
    ]
    if staged_srt is not None:
        required_files.append(("srt", staged_srt))
    if staged_mc_plan is not None:
        required_files.append(("multicam_plan", staged_mc_plan))
    for i, cp in enumerate(staged_cam_plans):
        required_files.append((f"camera_plan_{i}", cp))

    for role, path in required_files:
        if not path.is_file():
            raise FillerTrimError(f"预提交校验失败：staging 中缺少 {role} 产物 ({path})")
        if role != "srt" and path.stat().st_size <= 0:
            raise FillerTrimError(f"预提交校验失败：staging 中 {role} 产物为空文件 ({path})")

    # 1. 视频复核：SHA-256 与音画同步 <= 1 帧
    if file_sha256(staged_video) != expected_video_sha:
        raise FillerTrimError("预提交校验失败：staging 视频 SHA-256 与预期不一致")
    _verify_rendered_av_sync(staged_video, schedule, mode_label="预提交视频")

    # 2. handoff.json 契约与时长/SHA 对齐校验
    ho_obj = read_json(staged_handoff)
    if not isinstance(ho_obj, Mapping):
        raise FillerTrimError("预提交校验失败：staging handoff.json 非法")
    ho_errs = validate_contract(ho_obj, SCHEMA_HANDOFF)
    if ho_errs:
        raise FillerTrimError("预提交校验失败：staging handoff.json 未通过契约校验：" + "; ".join(ho_errs))
    if int((ho_obj.get("edited") or {}).get("duration_ms") or 0) != expected_duration_ms:
        raise FillerTrimError("预提交校验失败：staging handoff.edited.duration_ms 与视频时长不一致")
    if str((ho_obj.get("edited") or {}).get("sha256") or "") != expected_video_sha:
        raise FillerTrimError("预提交校验失败：staging handoff.edited.sha256 与视频 SHA 不一致")
    if staged_srt is not None:
        if ho_obj.get("segments") and staged_srt.stat().st_size <= 0:
            raise FillerTrimError("预提交校验失败：staging SRT 存在非空段落但字幕文件为空")
        if str((ho_obj.get("edited") or {}).get("srt_sha256") or "") != file_sha256(staged_srt):
            raise FillerTrimError("预提交校验失败：staging SRT SHA-256 与 handoff.edited.srt_sha256 不一致")

    # 3. multicam_plan.json 契约、时长与新指纹校验
    if staged_mc_plan is not None:
        mc_obj = read_json(staged_mc_plan)
        if not isinstance(mc_obj, Mapping):
            raise FillerTrimError("预提交校验失败：staging multicam_plan.json 非法")
        mc_errs = validate_contract(mc_obj, SCHEMA_MULTICAM_PLAN)
        if mc_errs:
            raise FillerTrimError("预提交校验失败：staging multicam_plan.json 未通过契约校验：" + "; ".join(mc_errs))
        if int(mc_obj.get("output_duration_ms") or 0) != expected_duration_ms:
            raise FillerTrimError("预提交校验失败：staging multicam_plan.output_duration_ms 与视频时长不一致")

    # 4. camera_plan.json 契约与时长校验
    for cp in staged_cam_plans:
        cp_obj = read_json(cp)
        if not isinstance(cp_obj, Mapping):
            raise FillerTrimError(f"预提交校验失败：staging camera_plan 非法 ({cp})")
        cp_errs = validate_contract(cp_obj, SCHEMA_CAMERA_PLAN)
        if cp_errs:
            raise FillerTrimError("预提交校验失败：staging camera_plan.json 未通过契约校验：" + "; ".join(cp_errs))
        if int(cp_obj.get("duration_ms") or 0) != expected_duration_ms:
            raise FillerTrimError("预提交校验失败：staging camera_plan.duration_ms 与视频时长不一致")

    # 5. filler_trim_report.json 完整性与幂等标记校验
    rep_obj = read_json(staged_report)
    if not isinstance(rep_obj, Mapping) or not bool(rep_obj.get("applied")):
        raise FillerTrimError("预提交校验失败：staging filler_trim_report.json 缺少 applied=True")
    if str(rep_obj.get("trim_applied_source_sha256") or "") != expected_source_sha:
        raise FillerTrimError("预提交校验失败：staging 报告缺少一致的 trim_applied_source_sha256")


def trim_multicam_fillers(
    *,
    handoff_path: str | Path,
    video_path: str | Path | None = None,
    srt_path: str | Path | None = None,
    multicam_plan_path: str | Path | None = None,
    camera_plan_paths: Sequence[str | Path] | None = None,
    out_cut_dir: str | Path | None = None,
    out_cut_name: str | None = None,
    report_path: str | Path | None = None,
    dry_run: bool = False,
    min_audio_cut_ms: int = DEFAULT_MIN_AUDIO_CUT_MS,
    merge_gap_ms: int = DEFAULT_MERGE_GAP_MS,
    rms_window_ms: int = DEFAULT_RMS_SEARCH_WINDOW_MS,
    rms_step_ms: int = DEFAULT_RMS_STEP_MS,
    min_valley_contrast_db: float = DEFAULT_MIN_VALLEY_CONTRAST_DB,
    crossfade_ms: float = DEFAULT_CROSSFADE_MS,
    clean_text_only_subtitles: bool = True,
    encoder: str = "auto",
    work_dir: str | Path | None = None,
    timeout_seconds: int = 1200,
    lock_timeout_s: float = DEFAULT_LOCK_TIMEOUT_S,
) -> dict[str, Any]:
    """执行完整多机位声道级去口癖微切与全链时间轴同步重映射。

    特性：
    - 共享 `Fraction` 帧时钟 + 48kHz 整数采样时钟，单遍与分批消费同一份切表，出口强验音画差 <= 1 帧；
    - 全契约 staging 预校验 + 成套 `.raw` 原始基线备份 + 可恢复事务原子提交 + 幂等防二次误切；
    - 写入/恢复/提交/回滚全程受跨进程共享 `cut_write_lock` 保护，防止并发微切/锁字互相踩踏；
    - 无词级 `tokens` 或无 `safe_audio_cut=True` 切口时安全 no-op（仍输出审计报告）；
    - `dry_run=True` 时绝不修改任何视频或契约文件，仅执行全量扫描与真实 RMS 吸附预览。
    """
    h_path = Path(handoff_path).expanduser().resolve()
    if not h_path.is_file():
        raise FileNotFoundError(f"handoff.json 不存在：{h_path}")
    src_cut_dir = h_path.parent

    if out_cut_dir is not None:
        dst_cut_dir = Path(out_cut_dir).expanduser().resolve()
        if not dry_run:
            dst_cut_dir.mkdir(parents=True, exist_ok=True)
        in_place = dst_cut_dir == src_cut_dir
    else:
        dst_cut_dir = src_cut_dir
        in_place = True

    with contextlib.ExitStack() as lock_stack:
        if not dry_run:
            lock_stack.enter_context(cut_write_lock(dst_cut_dir, timeout_s=lock_timeout_s))

        return _trim_multicam_fillers_locked(
            h_path=h_path,
            src_cut_dir=src_cut_dir,
            dst_cut_dir=dst_cut_dir,
            in_place=in_place,
            video_path=video_path,
            srt_path=srt_path,
            multicam_plan_path=multicam_plan_path,
            camera_plan_paths=camera_plan_paths,
            out_cut_name=out_cut_name,
            report_path=report_path,
            dry_run=dry_run,
            min_audio_cut_ms=min_audio_cut_ms,
            merge_gap_ms=merge_gap_ms,
            rms_window_ms=rms_window_ms,
            rms_step_ms=rms_step_ms,
            min_valley_contrast_db=min_valley_contrast_db,
            crossfade_ms=_normalize_crossfade_ms(crossfade_ms),
            clean_text_only_subtitles=clean_text_only_subtitles,
            encoder=encoder,
            work_dir=work_dir,
            timeout_seconds=timeout_seconds,
        )


def _trim_multicam_fillers_locked(
    *,
    h_path: Path,
    src_cut_dir: Path,
    dst_cut_dir: Path,
    in_place: bool,
    video_path: str | Path | None,
    srt_path: str | Path | None,
    multicam_plan_path: str | Path | None,
    camera_plan_paths: Sequence[str | Path] | None,
    out_cut_name: str | None,
    report_path: str | Path | None,
    dry_run: bool,
    min_audio_cut_ms: int,
    merge_gap_ms: int,
    rms_window_ms: int,
    rms_step_ms: int,
    min_valley_contrast_db: float,
    crossfade_ms: float,
    clean_text_only_subtitles: bool,
    encoder: str,
    work_dir: str | Path | None,
    timeout_seconds: int,
) -> dict[str, Any]:
    handoff = read_json(h_path)
    if not isinstance(handoff, Mapping):
        raise FillerTrimError(f"handoff.json 根结构必须是 JSON 对象：{h_path}")

    # 解析视频路径
    if video_path is not None:
        src_video = Path(video_path).expanduser().resolve()
    else:
        rel_vid = str((handoff.get("edited") or {}).get("video_rel_path") or "edited.mp4")
        src_video = (src_cut_dir / rel_vid).resolve()

    # 原地非 dry-run 模式启动前先检查并自动恢复任何未完成事务或半态（绝不拿旧词时间二次误切新视频）
    recovered_from_txn = False
    if not dry_run and in_place:
        recovered_from_txn = _recover_incomplete_transaction(dst_cut_dir, h_path, src_video)
        if recovered_from_txn:
            handoff = read_json(h_path)
            if not isinstance(handoff, Mapping):
                raise FillerTrimError(f"事务恢复后的 handoff.json 根结构必须是 JSON 对象：{h_path}")

    # 解析 SRT / multicam_plan / camera_plan
    if srt_path is not None:
        src_srt: Path | None = Path(srt_path).expanduser().resolve()
    else:
        rel_srt = (handoff.get("edited") or {}).get("srt_rel_path")
        cand_srt = (src_cut_dir / str(rel_srt)).resolve() if rel_srt else (src_cut_dir / "edited.srt")
        src_srt = cand_srt if cand_srt.is_file() else None

    src_mc_plan = _resolve_multicam_plan_for_trim(src_cut_dir, handoff, multicam_plan_path)

    if camera_plan_paths is not None:
        src_cam_plans = [Path(p).expanduser().resolve() for p in camera_plan_paths if Path(p).is_file()]
    else:
        src_cam_plans = _discover_camera_plan_paths(src_cut_dir)

    dst_video = src_video if in_place else (dst_cut_dir / src_video.name)
    dst_handoff = h_path if in_place else (dst_cut_dir / "handoff.json")
    if in_place:
        dst_srt = src_srt
    else:
        dst_srt = dst_cut_dir / (src_srt.name if src_srt else "edited.srt")
    dst_report = (
        Path(report_path).expanduser().resolve()
        if report_path is not None
        else ((src_video.parent if in_place else dst_cut_dir) / "filler_trim_report.json")
    )

    # 幂等防二次误切检查：原地模式若 handoff 已记录该视频完成微切且当前视频 SHA 与微切后 SHA 一致，直接安全跳过
    if not dry_run and in_place and src_video.is_file():
        x_trim_prev = handoff.get("x_filler_trim")
        if isinstance(x_trim_prev, Mapping) and bool(x_trim_prev.get("applied")):
            prev_src_sha = str(x_trim_prev.get("trim_applied_source_sha256") or "")
            prev_trimmed_sha = str(x_trim_prev.get("trimmed_video_sha256") or "")
            if prev_src_sha and prev_trimmed_sha and file_sha256(src_video) == prev_trimmed_sha:
                cur_dur = int((handoff.get("edited") or {}).get("duration_ms") or 0)
                return {
                    "schema_version": REPORT_SCHEMA_VERSION,
                    "created_at": _now_iso_tz(),
                    "dry_run": False,
                    "applied": False,
                    "idempotent_skip": True,
                    "trim_applied_source_sha256": prev_src_sha,
                    "trimmed_video_sha256": prev_trimmed_sha,
                    "source_handoff": str(h_path),
                    "source_video": str(src_video),
                    "segments_total": len(handoff.get("segments") or []),
                    "segments_with_tokens": sum(
                        1 for s in (handoff.get("segments") or []) if isinstance(s, Mapping) and _get_segment_tokens(s)
                    ),
                    "original_duration_ms": int(x_trim_prev.get("original_duration_ms") or cur_dur),
                    "estimated_duration_ms": cur_dur,
                    "final_duration_ms": cur_dur,
                    "trimmed_total_ms": 0,
                    "audio_cut_count": 0,
                    "raw_audio_hit_count": 0,
                    "skipped_audio_cut_count": 0,
                    "category_counts": {},
                    "rms_snapped": False,
                    "cuts": [],
                    "skipped_audio_cuts": [],
                    "keep_intervals": [],
                    "outputs": {
                        "video": str(dst_video),
                        "handoff": str(dst_handoff),
                        "srt": str(dst_srt) if (dst_srt and dst_srt.is_file()) else None,
                        "multicam_plan": str(src_mc_plan) if (src_mc_plan and src_mc_plan.is_file()) else None,
                        "camera_plans": [str(p) for p in src_cam_plans],
                        "report": str(dst_report) if dst_report.is_file() else None,
                    },
                    "warnings": ["检测到已应用过声道级微切的幂等标记（trim_applied_source_sha256），跳过重复裁剪以防二次误切"],
                }

    src_probe: MediaProbeReport | None = None
    total_dur_ms: int | None = None
    if src_video.is_file():
        src_probe = probe_media(src_video)
        if src_probe.video_duration_ms and src_probe.video_duration_ms > 0:
            total_dur_ms = int(src_probe.video_duration_ms)
        elif src_probe.duration_ms and src_probe.duration_ms > 0:
            total_dur_ms = int(src_probe.duration_ms)

    managed_tmp: Path | None = None
    if work_dir is not None:
        active_work = Path(work_dir).expanduser().resolve()
        active_work.mkdir(parents=True, exist_ok=True)
    else:
        managed_tmp = Path(tempfile.mkdtemp(prefix="talkcut_mc_filler_trim_"))
        active_work = managed_tmp

    staging_dir: Path | None = None
    try:
        ffmpeg_bin = resolve_media_tool("ffmpeg")
        plan_fps_num, plan_fps_den = resolve_fps_fraction(src_probe, handoff)
        plan_src_total_frames = (
            int(src_probe.nb_frames)
            if (src_probe is not None and src_probe.nb_frames and src_probe.nb_frames > 0)
            else None
        )
        plan = plan_filler_trims(
            handoff,
            video_path=src_video if src_video.is_file() else None,
            total_duration_ms=total_dur_ms,
            min_audio_cut_ms=min_audio_cut_ms,
            merge_gap_ms=merge_gap_ms,
            rms_window_ms=rms_window_ms,
            rms_step_ms=rms_step_ms,
            min_valley_contrast_db=min_valley_contrast_db,
            ffmpeg_bin=ffmpeg_bin,
            work_dir=active_work,
            fps_num=plan_fps_num,
            fps_den=plan_fps_den,
            source_total_frames=plan_src_total_frames,
        )

        # 构建对外报告（剥离内部 segment_token_actions 字典避免报告冗杂）
        report: dict[str, Any] = {
            "schema_version": REPORT_SCHEMA_VERSION,
            "created_at": _now_iso_tz(),
            "dry_run": bool(dry_run),
            "applied": False,
            "recovered_from_incomplete_txn": bool(recovered_from_txn),
            "source_handoff": str(h_path),
            "source_video": str(src_video) if src_video.is_file() else None,
            "segments_total": plan["segments_total"],
            "segments_with_tokens": plan["segments_with_tokens"],
            "original_duration_ms": plan["original_duration_ms"],
            "estimated_duration_ms": plan["estimated_duration_ms"],
            "final_duration_ms": plan["original_duration_ms"],
            "trimmed_total_ms": plan["trimmed_total_ms"],
            "audio_cut_count": plan["audio_cut_count"],
            "raw_audio_hit_count": plan["raw_audio_hit_count"],
            "skipped_audio_cut_count": plan["skipped_audio_cut_count"],
            "category_counts": plan["category_counts"],
            "rms_snapped": plan["rms_snapped"],
            "cuts": plan["cuts"],
            "skipped_audio_cuts": plan["skipped_audio_cuts"],
            "keep_intervals": plan["keep_intervals"],
            "outputs": {},
            "warnings": [],
        }

        if dry_run:
            if report_path is not None:
                rp = Path(report_path).expanduser().resolve()
                atomic_write_json(rp, report)
                report["outputs"]["report"] = str(rp)
            return report

        def _finish_noop_report() -> dict[str, Any]:
            if not in_place:
                if src_video.is_file():
                    shutil.copy2(src_video, dst_video)
                if src_srt is not None and src_srt.is_file() and dst_srt is not None:
                    shutil.copy2(src_srt, dst_srt)
                shutil.copy2(h_path, dst_handoff)
                if src_mc_plan is not None and src_mc_plan.is_file():
                    shutil.copy2(src_mc_plan, dst_cut_dir / src_mc_plan.name)
            report["outputs"] = {
                "video": str(dst_video) if dst_video.is_file() else None,
                "handoff": str(dst_handoff),
                "srt": str(dst_srt) if (dst_srt and dst_srt.is_file()) else None,
                "multicam_plan": (
                    str(src_mc_plan if in_place else (dst_cut_dir / src_mc_plan.name))
                    if (src_mc_plan is not None and src_mc_plan.is_file())
                    else None
                ),
                "report": str(dst_report),
            }
            atomic_write_json(dst_report, report)
            return report

        # 若无任何安全音频切口，无需重编码视频（若是新 cut 可直接复制，或保持原状写报告）
        if plan["audio_cut_count"] == 0:
            return _finish_noop_report()

        if not src_video.is_file() or src_probe is None:
            raise FileNotFoundError(f"无法执行声道级微切，源视频文件不存在：{src_video}")

        # 构造单遍/分批/重映射三方共享的精确物理帧 + 整数采样时钟切表
        orig_video_sha = file_sha256(src_video)
        fps_num, fps_den = plan_fps_num, plan_fps_den
        sample_rate = int(src_probe.audio_sample_rate or 48000)
        src_total_frames = plan_src_total_frames
        raw_keep_tuples = [(int(s), int(e)) for s, e in plan["keep_intervals"]]
        schedule = build_shared_frame_cut_schedule(
            raw_keep_tuples,
            fps_num=fps_num,
            fps_den=fps_den,
            sample_rate=sample_rate,
            total_duration_ms=plan["original_duration_ms"],
            source_total_frames=src_total_frames,
            video_start_s=float(src_probe.video_start_s or 0.0),
        )

        # 二次复核：仅对最终在帧切表中真实存活的切口登记字幕删除索引；若全部切口在帧量化后被合并放弃，直接安全 no-op
        if _reconcile_plan_cuts_with_schedule(plan, schedule):
            report["audio_cut_count"] = plan["audio_cut_count"]
            report["skipped_audio_cut_count"] = plan["skipped_audio_cut_count"]
            report["category_counts"] = plan["category_counts"]
            report["cuts"] = plan["cuts"]
            report["skipped_audio_cuts"] = plan["skipped_audio_cuts"]
            report["keep_intervals"] = [[seg.src_start_ms, seg.src_end_ms] for seg in schedule.segments]
            if plan["audio_cut_count"] == 0:
                report["estimated_duration_ms"] = plan["original_duration_ms"]
                report["trimmed_total_ms"] = 0
                return _finish_noop_report()

        # 建立与目标目录同挂载的隔离 staging 目录（全套工件产出并强校验通过前，严禁触碰任何目标文件！）
        staging_dir = dst_cut_dir / f".filler_trim_stage_{os.getpid()}_{uuid.uuid4().hex[:8]}"
        staging_dir.mkdir(parents=True, exist_ok=True)

        # 确定全部目标写入路径（原地模式下显式传入的外部 multicam_plan 同步原位更新并纳入备份/回滚）
        dst_mc_plan: Path | None = None
        if src_mc_plan is not None and src_mc_plan.is_file():
            dst_mc_plan = src_mc_plan if in_place else (dst_cut_dir / src_mc_plan.name)

        cam_plan_pairs: list[tuple[Path, Path]] = []
        for src_cp in src_cam_plans:
            if in_place:
                dst_cp = src_cp
            else:
                try:
                    rel_cp = src_cp.relative_to(src_cut_dir)
                    dst_cp = dst_cut_dir / rel_cp
                except ValueError:
                    dst_cp = dst_cut_dir / src_cp.name
            cam_plan_pairs.append((src_cp, dst_cp))

        # 1) 在 staging 目录内渲染微切视频并做音画时钟 <= 1 帧强校验
        enc_override = None if str(encoder or "auto").strip().lower() == "auto" else str(encoder).strip()
        chosen_encoder = pick_video_encoder(ffmpeg_bin, override=enc_override)
        staged_video = staging_dir / dst_video.name
        if len(schedule.segments) <= MAX_SINGLE_PASS_KEEP_SEGMENTS:
            render_info = _render_single_pass_trim(
                src_video,
                staged_video,
                schedule=schedule,
                src_probe=src_probe,
                crossfade_ms=crossfade_ms,
                encoder_name=chosen_encoder,
                work_dir=active_work,
                ffmpeg_bin=ffmpeg_bin,
                timeout_seconds=timeout_seconds,
            )
        else:
            render_info = _render_batched_trim(
                src_video,
                staged_video,
                schedule=schedule,
                src_probe=src_probe,
                crossfade_ms=crossfade_ms,
                encoder_name=chosen_encoder,
                work_dir=active_work,
                ffmpeg_bin=ffmpeg_bin,
                timeout_seconds=timeout_seconds,
            )

        new_probe: MediaProbeReport = render_info["probe"]
        actual_dur_ms = int(new_probe.duration_ms)
        new_video_sha = file_sha256(staged_video)

        # 2) 基于同一份共享帧切表构建零累计漂移时间轴重映射器
        remapper = TimelineRemapper.from_schedule(schedule)

        # 预计算最终备份路径（用于写入 handoff.x_filler_trim；实际备份文件在预提交前生成）
        expected_raw_backup = (src_video.parent / f"{src_video.stem}.raw{src_video.suffix}") if in_place else None
        expected_snap_manifest = (dst_cut_dir / _RAW_SNAPSHOT_DIRNAME / _RAW_SNAPSHOT_MANIFEST) if in_place else None

        trim_summary = {
            "applied": True,
            "trim_applied_source_sha256": orig_video_sha,
            "trimmed_video_sha256": new_video_sha,
            "audio_cut_count": plan["audio_cut_count"],
            "skipped_audio_cut_count": plan["skipped_audio_cut_count"],
            "original_duration_ms": plan["original_duration_ms"],
            "final_duration_ms": actual_dur_ms,
            "trimmed_total_ms": max(0, plan["original_duration_ms"] - actual_dur_ms),
            "report_rel_path": _rel_posix(dst_report, dst_cut_dir),
            "raw_backup_rel_path": _rel_posix(expected_raw_backup, dst_cut_dir) if expected_raw_backup else None,
            "raw_snapshot_rel_path": _rel_posix(expected_snap_manifest, dst_cut_dir) if expected_snap_manifest else None,
            "audio_blend": render_info["audio_blend"],
            "crossfade_ms": crossfade_ms,
            "clock_fps_num": schedule.fps_num,
            "clock_fps_den": schedule.fps_den,
            "clock_total_frames": schedule.total_out_frames,
            "clock_total_samples": schedule.total_out_samples,
        }

        # 3) 在 staging 内重映射 multicam_plan.json（先于 handoff 定稿，便于回填最新 plan_sha256 / revision）
        staged_mc_plan: Path | None = None
        remapped_mc_meta: dict[str, Any] | None = None
        if src_mc_plan is not None and dst_mc_plan is not None and src_mc_plan.is_file():
            raw_mc = read_json(src_mc_plan)
            if not isinstance(raw_mc, Mapping):
                raise FillerTrimError(f"multicam_plan.json 根结构非法：{src_mc_plan}")
            remapped_mc = remap_multicam_plan(
                raw_mc,
                remapper,
                actual_duration_ms=actual_dur_ms,
                cut_name_override=out_cut_name,
                trim_applied_source_sha256=orig_video_sha,
            )
            staged_mc_plan = staging_dir / "multicam_plan.json"
            atomic_write_json(staged_mc_plan, remapped_mc)
            remapped_mc_meta = {
                "multicam_plan_path": str(dst_mc_plan.resolve()),
                "plan_sha256": remapped_mc["plan_sha256"],
                "plan_fingerprint": remapped_mc["plan_fingerprint"],
                "plan_revision": remapped_mc["plan_revision"],
                "plan_version": remapped_mc["plan_version"],
                "edit_sha256": remapped_mc["edit_sha256"],
                "shot_count": len(remapped_mc["shots"]),
            }

        # 4) 在 staging 内生成新 SRT 与最终 handoff.json（校验和均按 staging 实体精准计算，路径按最终落盘相对路径）
        preview_handoff = remap_handoff(
            handoff,
            remapper,
            segment_token_actions=plan["segment_token_actions"],
            new_video_path=dst_video,
            new_srt_path=None,
            handoff_dir=dst_cut_dir,
            actual_duration_ms=actual_dur_ms,
            clean_text_only_subtitles=clean_text_only_subtitles,
            trim_summary=trim_summary,
            cut_name_override=out_cut_name,
            video_sha256_override=new_video_sha,
            multicam_plan_meta=remapped_mc_meta,
        )
        staged_srt: Path | None = None
        staged_srt_sha: str | None = None
        if dst_srt is not None:
            staged_srt = staging_dir / dst_srt.name
            write_srt_from_segments(preview_handoff["segments"], staged_srt)
            staged_srt_sha = file_sha256(staged_srt)

        final_handoff = remap_handoff(
            handoff,
            remapper,
            segment_token_actions=plan["segment_token_actions"],
            new_video_path=dst_video,
            new_srt_path=dst_srt,
            handoff_dir=dst_cut_dir,
            actual_duration_ms=actual_dur_ms,
            clean_text_only_subtitles=clean_text_only_subtitles,
            trim_summary=trim_summary,
            cut_name_override=out_cut_name,
            video_sha256_override=new_video_sha,
            srt_sha256_override=staged_srt_sha,
            multicam_plan_meta=remapped_mc_meta,
        )
        staged_handoff = staging_dir / "handoff.json"
        atomic_write_json(staged_handoff, final_handoff)

        # 5) 在 staging 内重映射全部 camera_plan.json
        staged_cam_plans: list[tuple[Path, Path]] = []
        for idx_cp, (src_cp, dst_cp) in enumerate(cam_plan_pairs):
            raw_cp = read_json(src_cp)
            if not isinstance(raw_cp, Mapping):
                raise FillerTrimError(f"camera_plan.json 根结构非法：{src_cp}")
            remapped_cp = remap_camera_plan(
                raw_cp,
                remapper,
                actual_duration_ms=actual_dur_ms,
                new_video_sha256=new_video_sha,
            )
            st_cp = staging_dir / f"camera_plan_{idx_cp:02d}.json"
            atomic_write_json(st_cp, remapped_cp)
            staged_cam_plans.append((st_cp, dst_cp))

        # 6) 在 staging 内生成完整审计报告 filler_trim_report.json
        report["applied"] = True
        report["trim_applied_source_sha256"] = orig_video_sha
        report["trimmed_video_sha256"] = new_video_sha
        report["raw_keep_intervals"] = plan["keep_intervals"]
        report["keep_intervals"] = [[seg.src_start_ms, seg.src_end_ms] for seg in schedule.segments]
        report["estimated_duration_ms"] = schedule.total_duration_ms
        report["final_duration_ms"] = actual_dur_ms
        report["trimmed_total_ms"] = max(0, plan["original_duration_ms"] - actual_dur_ms)
        report["render_mode"] = render_info["mode"]
        report["audio_blend"] = render_info["audio_blend"]
        report["crossfade_ms"] = crossfade_ms
        report["encoder_used"] = render_info["encoder_used"]
        report["clock_schedule"] = schedule.to_report_dict()
        report["av_sync_check"] = render_info["av_sync_check"]
        report["batch_frame_checks"] = render_info.get("batch_frame_checks") or []
        report["warnings"] = list(render_info.get("warnings") or [])
        if remapped_mc_meta is not None:
            report["multicam_plan_meta"] = remapped_mc_meta
        report["outputs"] = {
            "video": str(dst_video),
            "raw_backup": str(expected_raw_backup) if expected_raw_backup else None,
            "raw_snapshot": str(expected_snap_manifest) if expected_snap_manifest else None,
            "handoff": str(dst_handoff),
            "srt": str(dst_srt) if (staged_srt is not None and dst_srt is not None) else None,
            "multicam_plan": str(dst_mc_plan) if (staged_mc_plan is not None and dst_mc_plan is not None) else None,
            "camera_plans": [str(dst_cp) for _, dst_cp in staged_cam_plans],
            "report": str(dst_report),
        }
        staged_report = staging_dir / "filler_trim_report.json"
        atomic_write_json(staged_report, report)

        # 7) 全套 staging 产物预提交强校验（未 100% 通过绝不触碰原 edited.mp4 及任何线上契约！）
        _validate_staged_commit_bundle(
            staged_video=staged_video,
            staged_handoff=staged_handoff,
            staged_srt=staged_srt,
            staged_mc_plan=staged_mc_plan,
            staged_cam_plans=[st_cp for st_cp, _ in staged_cam_plans],
            staged_report=staged_report,
            schedule=schedule,
            expected_video_sha=new_video_sha,
            expected_duration_ms=actual_dur_ms,
            expected_source_sha=orig_video_sha,
        )

        # 8) 构建提交清单并落盘完整 `.raw` 原始基线快照 + 事务日志，然后按顺序原子提交（任何单点失败自动全量回滚）
        commit_ops: list[tuple[str, Path, Path]] = [("video", staged_video, dst_video)]
        if staged_srt is not None and dst_srt is not None:
            commit_ops.append(("srt", staged_srt, dst_srt))
        if staged_mc_plan is not None and dst_mc_plan is not None:
            commit_ops.append(("multicam_plan", staged_mc_plan, dst_mc_plan))
        for idx_cp, (st_cp, dst_cp) in enumerate(staged_cam_plans):
            commit_ops.append((f"camera_plan" if idx_cp == 0 else f"camera_plan_{idx_cp}", st_cp, dst_cp))
        commit_ops.append(("handoff", staged_handoff, dst_handoff))
        commit_ops.append(("report", staged_report, dst_report))

        backup_video, snap_manifest_path, txn_entries = _prepare_raw_baseline_snapshot(
            in_place=in_place,
            dst_cut_dir=dst_cut_dir,
            staging_dir=staging_dir,
            src_video=src_video,
            commit_targets=[(role, target) for role, _, target in commit_ops],
        )
        if backup_video is not None:
            report["outputs"]["raw_backup"] = str(backup_video)
        if snap_manifest_path is not None:
            report["outputs"]["raw_snapshot"] = str(snap_manifest_path)

        txn_path = dst_cut_dir / _TXN_JOURNAL_FILENAME
        txn_payload = {
            "schema_version": "talkcut.filler_trim_txn/v1",
            "status": "committing",
            "started_at": _now_iso_tz(),
            "in_place": bool(in_place),
            "trim_applied_source_sha256": orig_video_sha,
            "trimmed_video_sha256": new_video_sha,
            "entries": txn_entries,
        }
        atomic_write_json(txn_path, txn_payload)

        attempted_entries: list[dict[str, Any]] = []
        try:
            for (role, st_path, dst_path), entry in zip(commit_ops, txn_entries):
                attempted_entries.append(entry)
                _commit_staged_artifact(role, st_path, dst_path)
        except Exception as commit_exc:
            rb_errs = _rollback_transaction_entries(attempted_entries)
            if not rb_errs:
                txn_path.unlink(missing_ok=True)
                raise FillerTrimError(
                    f"全契约原子提交在 {attempted_entries[-1]['role']} 阶段失败，已完整回滚至原始基线：{commit_exc}"
                ) from commit_exc
            raise FillerTrimError(
                f"全契约原子提交在 {attempted_entries[-1]['role']} 阶段失败（{commit_exc}），"
                f"部分回滚存在异常（事务日志已保留待重试恢复）：{'; '.join(rb_errs)}"
            ) from commit_exc

        # 全部工件提交成功 -> 在快照中登记已提交 trimmed_video_sha256，并清理事务日志
        if in_place and snap_manifest_path is not None and snap_manifest_path.is_file():
            try:
                committed_snap = read_json(snap_manifest_path)
                if isinstance(committed_snap, dict):
                    committed_snap["trimmed_video_sha256"] = new_video_sha
                    committed_snap["committed_at"] = _now_iso_tz()
                    atomic_write_json(snap_manifest_path, committed_snap)
            except Exception:
                pass
        txn_path.unlink(missing_ok=True)
        return report
    finally:
        if staging_dir is not None and staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)
        if managed_tmp is not None and managed_tmp.exists():
            shutil.rmtree(managed_tmp, ignore_errors=True)


__all__ = [
    "BATCH_VIDEO_KEEP_SEGMENTS",
    "DEFAULT_CROSSFADE_MS",
    "DEFAULT_MERGE_GAP_MS",
    "DEFAULT_MIN_AUDIO_CUT_MS",
    "DEFAULT_MIN_VALLEY_CONTRAST_DB",
    "DEFAULT_RMS_SEARCH_WINDOW_MS",
    "DEFAULT_RMS_STEP_MS",
    "FillerTrimError",
    "FrameCutSegment",
    "MAX_CROSSFADE_MS",
    "MAX_SINGLE_PASS_KEEP_SEGMENTS",
    "MIN_CROSSFADE_MS",
    "REPORT_SCHEMA_VERSION",
    "SharedFrameCutSchedule",
    "TimelineRemapper",
    "WaveRmsSampler",
    "build_shared_frame_cut_schedule",
    "plan_filler_trims",
    "remap_camera_plan",
    "remap_handoff",
    "remap_multicam_plan",
    "resolve_fps_fraction",
    "trim_multicam_fillers",
    "write_srt_from_segments",
]
