"""多机位声道级全类别去口癖微切引擎（纯 Layer 1 标准库 + 系统 FFmpeg/FFprobe + wave/struct）。

核心流水线：
1. 读取 `handoff.json`（词级 `segments[].tokens[]` / `words[]`）、`edited.mp4` 及可选 `multicam_plan.json` / `camera_plan.json`；
2. 调用增强版 `studio.filler_detect.detect_detailed()` 扫描全片 5 类口癖，筛出 `safe_audio_cut=True` 的待切口癖并自动合并间隙 `< 80ms` 的连发口癖；
3. 从 `edited.mp4` 抽取 16kHz 单声道临时 PCM WAV，使用 Python 内置 `wave` + `struct` 在每个切点 `±45ms` 窗内按 `5ms` 滑窗计算真实 RMS 能量，
   将下刀点精准吸附到声学谷底（同时严守绝不侵入相邻保留词的核心发音段）；
4. 计算 `keep_intervals`，执行高精度单遍（超多段自动分批零 OOM）FFmpeg 裁剪 + 切点 `8ms` 三角音频交叉淡化（`acrossfade=d=0.008:c1=tri:c2=tri`，
   自动对称预留 `±4ms` 维持 0ms 音画漂移），优先使用 `h264_videotoolbox` 硬编并兼容 FFmpeg 9.1 `-/filter_complex`；
5. 保留原始 `edited.raw.mp4` 备份绝不毁源，原子替换目标视频（或写入新 cut 目录）；
6. 100% 同步重映射 `handoff.json`（segments/tokens/chapters/cuts/edited/fingerprints）、`edited.srt`、
   `multicam_plan.json`（shots/pieces/markers/chapters）与 `camera_plan.json`（shots/duration_ms），
   强制通过全部 `contracts.validate_contract` 强校验并输出审计报告 `filler_trim_report.json`。
"""

from __future__ import annotations

import array
import bisect
import copy
import math
import os
import re
import shutil
import struct
import subprocess
import tempfile
import wave
from collections.abc import Mapping, Sequence
from datetime import datetime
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
from ..hw_encoder import filter_complex_script_flag, pick_video_encoder
from ..prep.probe import MediaProbeReport, probe_media, resolve_media_tool
from ..studio.filler_detect import DEFAULT_MIN_AUDIO_CUT_MS, detect_detailed


DEFAULT_MERGE_GAP_MS = 80
DEFAULT_RMS_SEARCH_WINDOW_MS = 45
DEFAULT_RMS_STEP_MS = 5
DEFAULT_CROSSFADE_MS = 8.0
DEFAULT_MIN_KEEP_MS = 25
MAX_SINGLE_PASS_KEEP_SEGMENTS = 28
BATCH_VIDEO_KEEP_SEGMENTS = 24
REPORT_SCHEMA_VERSION = "talkcut.filler_trim_report/v1"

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
    """用系统 FFmpeg 抽取 16kHz 单声道 16-bit PCM WAV 用于快速声学 RMS 谷底扫描。"""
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
    ) -> tuple[int, float]:
        """在合法保护窗 `[lo_ms, hi_ms]` 与 `target_ms ± search_window_ms` 的交集内，按 `step_ms` 滑窗寻找 RMS 最低谷底。"""
        win_lo = max(0, int(lo_ms), int(target_ms) - int(search_window_ms))
        win_hi = min(self.duration_ms, int(hi_ms), int(target_ms) + int(search_window_ms))
        if win_hi <= win_lo:
            clamped = max(0, min(self.duration_ms, int(target_ms)))
            return clamped, self.window_rms(clamped, window_ms=step_ms)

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
    include_crutch: bool = True,
    include_restarts: bool = True,
    ffmpeg_bin: str | None = None,
    work_dir: Path | None = None,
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

        audio_cut_token_indices: set[int] = set()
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
                    audio_cut_token_indices.add(idx)
            else:
                entry["audio_skip_reason"] = str(hit.get("audio_skip_reason") or "protected")
                skipped_audio_cuts.append(entry)
                if hit.get("partial_trim") and isinstance(hit["partial_trim"].get("edits"), list):
                    for ed in hit["partial_trim"]["edits"]:
                        t_idx = int(ed["token_index"])
                        partial_token_edits[t_idx] = str(ed["replacement_text"])
                elif not hit.get("is_subtoken", False):
                    for idx in range(s_tok, e_tok + 1):
                        text_only_remove_indices.add(idx)

        for idx, tok in enumerate(tokens):
            if idx not in audio_cut_token_indices:
                all_kept_tokens.append((int(tok["start_ms"]), int(tok["end_ms"])))

        segment_token_actions[seg_id] = {
            "audio_cut_indices": sorted(audio_cut_token_indices),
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
            )
    finally:
        if managed_tmp_dir is not None and managed_tmp_dir.exists():
            shutil.rmtree(managed_tmp_dir, ignore_errors=True)

    # 规范化并防止相邻吸附后出现边界交叉
    final_cuts: list[dict[str, Any]] = []
    for cut in merged_cuts:
        cs = max(0, int(cut["snapped_start_ms"]))
        ce = min(total_duration_ms, int(cut["snapped_end_ms"])) if total_duration_ms > 0 else int(cut["snapped_end_ms"])
        if final_cuts and cs < int(final_cuts[-1]["snapped_end_ms"]):
            cs = int(final_cuts[-1]["snapped_end_ms"])
        if ce - cs < 40:
            continue
        cut["cut_index"] = len(final_cuts)
        cut["snapped_start_ms"] = cs
        cut["snapped_end_ms"] = ce
        cut["trimmed_ms"] = ce - cs
        cut["start_snap_offset_ms"] = cs - int(cut["orig_start_ms"])
        cut["end_snap_offset_ms"] = ce - int(cut["orig_end_ms"])
        final_cuts.append(cut)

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


def _apply_rms_valley_snapping(
    cuts: list[dict[str, Any]],
    *,
    sampler: WaveRmsSampler,
    kept_tokens: Sequence[tuple[int, int]],
    total_duration_ms: int,
    search_window_ms: int,
    step_ms: int,
) -> None:
    """对每条待切口癖边界在 `±search_window_ms` 内做 5ms 滑窗真实 RMS 谷底吸附，严防侵入相邻保留词核心段。"""
    for cut in cuts:
        orig_s = int(cut["orig_start_ms"])
        orig_e = int(cut["orig_end_ms"])
        orig_dur = max(1, orig_e - orig_s)
        cut_mid = (orig_s + orig_e) // 2

        # 查找紧邻左侧与右侧最近的保留词
        prev_kept: tuple[int, int] | None = None
        next_kept: tuple[int, int] | None = None
        for ks, ke in kept_tokens:
            k_mid = (ks + ke) // 2
            if k_mid < cut_mid and ks < orig_s + 25:
                prev_kept = (ks, ke)
            elif k_mid > cut_mid and ke > orig_e - 25:
                next_kept = (ks, ke)
                break

        # 左侧保护界：绝不侵入前词核心发音段（保留前词至少 85% 核心）
        start_lo = max(0, orig_s - search_window_ms)
        if prev_kept is not None:
            ps, pe = prev_kept
            if pe <= orig_s:
                start_lo = max(start_lo, pe)
            else:
                prev_core_end = ps + int(round((pe - ps) * 0.85))
                start_lo = max(start_lo, prev_core_end)
        start_hi = min(orig_e - 40, orig_s + min(search_window_ms, max(10, orig_dur // 4)))

        snapped_s, rms_s = sampler.snap_to_valley(
            orig_s,
            lo_ms=start_lo,
            hi_ms=max(start_lo, start_hi),
            search_window_ms=search_window_ms,
            step_ms=step_ms,
        )

        # 右侧保护界：绝不侵入后词核心发音段（保留后词从 15% 起的全部核心）
        end_hi = min(total_duration_ms, orig_e + search_window_ms)
        if next_kept is not None:
            ns, ne = next_kept
            if ns >= orig_e:
                end_hi = min(end_hi, ns)
            else:
                next_core_start = ns + int(round((ne - ns) * 0.15))
                end_hi = min(end_hi, next_core_start)
        end_lo = max(snapped_s + 40, orig_e - min(search_window_ms, max(10, orig_dur // 4)))

        snapped_e, rms_e = sampler.snap_to_valley(
            orig_e,
            lo_ms=min(end_lo, end_hi),
            hi_ms=end_hi,
            search_window_ms=search_window_ms,
            step_ms=step_ms,
        )

        if snapped_e - snapped_s >= 40:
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


# ============ 3. 全链时间轴精准重映射（Piecewise Monotonic） ============


class TimelineRemapper:
    """将原视频毫秒坐标按 `keep_intervals` 单调精确映射到微切后的新时间轴。"""

    def __init__(self, keep_intervals: Sequence[tuple[int, int]]) -> None:
        normalized = sorted((int(s), int(e)) for s, e in keep_intervals if int(e) > int(s))
        if not normalized:
            raise ValueError("keep_intervals 不能为空")
        self.segments: list[tuple[int, int, int, int]] = []
        self._orig_starts: list[int] = []
        acc = 0
        for os_ms, oe_ms in normalized:
            dur = oe_ms - os_ms
            self.segments.append((os_ms, oe_ms, acc, acc + dur))
            self._orig_starts.append(os_ms)
            acc += dur
        self.total_duration_ms: int = acc

    def map_point(self, t_ms: int) -> int:
        t = int(t_ms)
        if t <= self.segments[0][0]:
            return 0
        if t >= self.segments[-1][1]:
            return self.total_duration_ms
        idx = bisect.bisect_right(self._orig_starts, t) - 1
        idx = max(0, min(idx, len(self.segments) - 1))
        os_ms, oe_ms, ns_ms, ne_ms = self.segments[idx]
        if t <= oe_ms:
            return ns_ms + (t - os_ms)
        # 落在被切除区间内：吸附至接缝点
        return ne_ms

    def map_interval(self, s_ms: int, e_ms: int) -> tuple[int, int] | None:
        if int(e_ms) <= int(s_ms):
            return None
        ns = self.map_point(int(s_ms))
        ne = self.map_point(int(e_ms))
        if ne <= ns:
            return None
        return ns, ne

    def intersect_interval(self, s_ms: int, e_ms: int) -> list[tuple[int, int, int, int]]:
        """返回 `[s_ms, e_ms]` 与全部 `keep_intervals` 的有效交集：`(orig_ov_s, orig_ov_e, new_s, new_e)`。"""
        s = int(s_ms)
        e = int(e_ms)
        if e <= s:
            return []
        hits: list[tuple[int, int, int, int]] = []
        for os_ms, oe_ms, ns_ms, _ne_ms in self.segments:
            if oe_ms <= s:
                continue
            if os_ms >= e:
                break
            ov_s = max(s, os_ms)
            ov_e = min(e, oe_ms)
            if ov_e > ov_s:
                hits.append((ov_s, ov_e, ns_ms + (ov_s - os_ms), ns_ms + (ov_e - os_ms)))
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
) -> dict[str, Any]:
    """同步重映射 `handoff.json` 全部时间轴、文本、章节、切点与校验指纹，并强制通过 `SCHEMA_HANDOFF`。"""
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

    # 4. 更新 edited 媒体元数据与 SHA-256
    if cut_name_override:
        updated["cut_name"] = cut_name_override
    edited = dict(updated.get("edited") or {})
    edited["video_rel_path"] = _rel_posix(new_video_path, handoff_dir)
    edited["duration_ms"] = final_dur
    if new_video_path.is_file():
        edited["sha256"] = file_sha256(new_video_path)
    if new_srt_path is not None and new_srt_path.is_file():
        edited["srt_rel_path"] = _rel_posix(new_srt_path, handoff_dir)
        edited["srt_sha256"] = file_sha256(new_srt_path)
    updated["edited"] = edited

    if isinstance(updated.get("pacing"), Mapping):
        pacing = dict(updated["pacing"])
        pacing["final_duration_ms"] = final_dur
        updated["pacing"] = pacing

    now = _now_iso_tz()
    updated["updated_at"] = now
    if trim_summary is not None:
        updated["x_filler_trim"] = dict(trim_summary)

    # 5. 重算 fingerprints
    fps_block = dict(updated.get("fingerprints") or {})
    fps_block["transcript_sha256"] = canonical_sha256({"segments": new_segments})
    if edited.get("sha256"):
        fps_block["edited_video_sha256"] = edited["sha256"]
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
) -> dict[str, Any]:
    """同步重映射 `multicam_plan.json` 的所有镜头、pieces、markers 与 chapters，保证 100% 通过 `SCHEMA_MULTICAM_PLAN`。"""
    updated = copy.deepcopy(dict(multicam_plan))
    target_dur = int(actual_duration_ms) if (actual_duration_ms and actual_duration_ms > 0) else remapper.total_duration_ms
    if cut_name_override:
        updated["cut_name"] = cut_name_override

    remapped_shots: list[dict[str, Any]] = []
    for raw_shot in multicam_plan.get("shots") or []:
        if not isinstance(raw_shot, Mapping):
            continue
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
            continue

        # 确保 shot 内部 pieces 严丝合缝连续
        for i in range(1, len(new_pieces)):
            prev_e = int(new_pieces[i - 1]["output_end_ms"])
            if int(new_pieces[i]["output_start_ms"]) != prev_e:
                new_pieces[i]["output_start_ms"] = prev_e
                if int(new_pieces[i]["output_end_ms"]) <= prev_e:
                    new_pieces[i]["output_end_ms"] = prev_e + 1

        shot_entry = dict(raw_shot)
        shot_entry["shot_id"] = f"shot_{len(remapped_shots) + 1:04d}"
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

    # 将末镜头对齐到最终视频时长（容差来自编码帧对齐，通常 <= 33ms）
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

    if isinstance(updated.get("summary"), Mapping):
        summary = dict(updated["summary"])
        summary["shot_count"] = len(remapped_shots)
        summary["output_duration_ms"] = eff_dur
        updated["summary"] = summary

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


# ============ 4. 高精度单遍 FFmpeg 裁剪 + 8ms 三角交叉淡化 ============


def _video_codec_args(codec: str, fps_val: float) -> list[str]:
    gop = max(1, int(round(fps_val if fps_val > 0 else 30.0)))
    if codec == "libx264":
        return [
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "19",
            "-g",
            str(gop),
            "-pix_fmt",
            "yuv420p",
        ]
    return [
        "-c:v",
        codec,
        "-b:v",
        "8M",
        "-g",
        str(gop),
        "-pix_fmt",
        "yuv420p",
    ]


def _can_use_acrossfade(
    keep_intervals: Sequence[tuple[int, int]],
    total_duration_ms: int,
    crossfade_ms: float,
) -> bool:
    """检查是否所有保留段长度与切口宽度均满足安全对称 ±(crossfade_ms/2) acrossfade 条件。"""
    if len(keep_intervals) < 2 or crossfade_ms <= 0:
        return False
    min_seg_ms = max(crossfade_ms * 3.0, 30.0)
    half_ms = crossfade_ms / 2.0
    for idx, (s_ms, e_ms) in enumerate(keep_intervals):
        if (e_ms - s_ms) < min_seg_ms:
            return False
        if idx > 0 and s_ms < half_ms:
            return False
        if idx < len(keep_intervals) - 1 and (total_duration_ms - e_ms) < half_ms:
            return False
    return True


def _build_audio_filter_chain(
    input_labels: Sequence[str],
    keep_intervals: Sequence[tuple[int, int]],
    *,
    crossfade_ms: float,
    use_acrossfade: bool,
    out_label: str = "aout",
) -> list[str]:
    """构建音频衔接滤镜：优先 `acrossfade=d=0.008:c1=tri:c2=tri`，极短段自动退回对称 `afade + concat`。"""
    n = len(input_labels)
    if n == 1:
        return [f"[{input_labels[0]}]anull[{out_label}]"]

    if use_acrossfade:
        # 二叉树形归约 acrossfade：滤镜深度 O(log N)，任意段数下零栈深风险且精确维持 0ms 总漂移
        fade_s = crossfade_ms / 1000.0
        lines: list[str] = []
        current = list(input_labels)
        stage = 0
        while len(current) > 1:
            next_level: list[str] = []
            for idx in range(0, len(current), 2):
                if idx + 1 >= len(current):
                    next_level.append(current[idx])
                    continue
                is_final = len(current) == 2
                dst = out_label if is_final else f"ax_s{stage}_{idx // 2}"
                lines.append(f"[{current[idx]}][{current[idx + 1]}]acrossfade=d={fade_s:.6f}:c1=tri:c2=tri[{dst}]")
                next_level.append(dst)
            current = next_level
            stage += 1
        return lines

    # 降级安全路径：段首/段尾各 4ms 微淡 + concat
    faded_labels: list[str] = []
    lines = []
    half_fade_s = max(0.001, (crossfade_ms * 0.5) / 1000.0)
    for idx, (lbl, (s_ms, e_ms)) in enumerate(zip(input_labels, keep_intervals)):
        dur_s = max(0.005, (e_ms - s_ms) / 1000.0)
        fd = min(half_fade_s, dur_s / 3.0)
        chain: list[str] = []
        if idx > 0:
            chain.append(f"afade=t=in:d={fd:.6f}")
        if idx < n - 1:
            st = max(0.0, dur_s - fd)
            chain.append(f"afade=t=out:st={st:.6f}:d={fd:.6f}")
        out_l = f"af{idx}"
        if chain:
            lines.append(f"[{lbl}]" + ",".join(chain) + f"[{out_l}]")
        else:
            lines.append(f"[{lbl}]anull[{out_l}]")
        faded_labels.append(out_l)
    concat_in = "".join(f"[{l}]" for l in faded_labels)
    lines.append(f"{concat_in}concat=n={n}:v=0:a=1[{out_label}]")
    return lines


def _render_single_pass_trim(
    src_video: Path,
    out_video: Path,
    keep_intervals: Sequence[tuple[int, int]],
    *,
    src_probe: MediaProbeReport,
    crossfade_ms: float,
    encoder_name: str,
    work_dir: Path,
    ffmpeg_bin: str,
    timeout_seconds: int,
) -> dict[str, Any]:
    """真正单遍 FFmpeg 音画同步裁剪 + 8ms 三角交叉淡化（输入前 `-ss` 预跳转，零 `split` 内存积压）。"""
    work_dir.mkdir(parents=True, exist_ok=True)
    total_dur_ms = int(src_probe.duration_ms or keep_intervals[-1][1])
    total_dur_s = max(0.05, total_dur_ms / 1000.0)
    use_acrossfade = _can_use_acrossfade(keep_intervals, total_dur_ms, crossfade_ms)
    half_fade_s = (crossfade_ms / 2000.0) if use_acrossfade else 0.0
    sample_rate = int(src_probe.audio_sample_rate or 48000)
    channels = int(src_probe.audio_channels or 2)
    ch_layout = "mono" if channels == 1 else "stereo"
    fps_val = float(src_probe.fps or 30.0)

    cmd_inputs: list[str] = []
    v_lines: list[str] = []
    a_lines: list[str] = []
    a_labels: list[str] = []

    for idx, (s_ms, e_ms) in enumerate(keep_intervals):
        v_s = s_ms / 1000.0
        v_e = e_ms / 1000.0
        a_s = max(0.0, v_s - (half_fade_s if idx > 0 else 0.0))
        a_e = min(total_dur_s, v_e + (half_fade_s if idx < len(keep_intervals) - 1 else 0.0))

        # 精确输入前预跳转，留 0.5s 余量防止极端关键帧边角抖动
        pre_seek_s = max(0.0, min(v_s, a_s) - 0.5)
        read_dur_s = (max(v_e, a_e) - pre_seek_s) + 0.5
        cmd_inputs.extend(["-ss", f"{pre_seek_s:.6f}", "-t", f"{read_dur_s:.6f}", "-i", str(src_video)])

        v_fine_s = max(0.0, v_s - pre_seek_s)
        v_fine_e = max(v_fine_s + 0.001, v_e - pre_seek_s)
        a_fine_s = max(0.0, a_s - pre_seek_s)
        a_fine_e = max(a_fine_s + 0.001, a_e - pre_seek_s)

        v_lines.append(f"[{idx}:v:0]trim=start={v_fine_s:.6f}:end={v_fine_e:.6f},setpts=PTS-STARTPTS[v{idx}]")
        a_lines.append(
            f"[{idx}:a:0]aresample={sample_rate},"
            f"aformat=sample_fmts=fltp:sample_rates={sample_rate}:channel_layouts={ch_layout},"
            f"atrim=start={a_fine_s:.6f}:end={a_fine_e:.6f},asetpts=N/SR/TB[a{idx}]"
        )
        a_labels.append(f"a{idx}")

    if len(keep_intervals) == 1:
        v_lines.append("[v0]format=yuv420p[vout]")
    else:
        v_concat_in = "".join(f"[v{i}]" for i in range(len(keep_intervals)))
        v_lines.append(f"{v_concat_in}concat=n={len(keep_intervals)}:v=1:a=0,format=yuv420p[vout]")

    a_merge_lines = _build_audio_filter_chain(
        a_labels,
        keep_intervals,
        crossfade_ms=crossfade_ms,
        use_acrossfade=use_acrossfade,
        out_label="aout",
    )

    script_path = work_dir / "filler_trim_single_pass.ffgraph"
    script_path.write_text(";\n".join(v_lines + a_lines + a_merge_lines) + "\n", encoding="utf-8")

    out_video.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = out_video.with_name(f".{out_video.stem}.{os.getpid()}.part.mp4")

    codecs_to_try = [encoder_name]
    if encoder_name != "libx264":
        codecs_to_try.append("libx264")

    fc_flag = filter_complex_script_flag(ffmpeg_bin)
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
                *cmd_inputs,
                fc_flag,
                str(script_path),
                "-map",
                "[vout]",
                "-map",
                "[aout]",
                *_video_codec_args(codec, fps_val),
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
                probe_res = probe_media(tmp_out)
                if not probe_res.has_video or not probe_res.has_audio or probe_res.duration_ms <= 0:
                    raise FillerTrimError("去口癖微切输出封装校验失败（缺失音轨或视频流）")
                os.replace(tmp_out, out_video)
                return {
                    "mode": "single_pass",
                    "audio_blend": "acrossfade_tri" if use_acrossfade else "afade_concat",
                    "crossfade_ms": crossfade_ms,
                    "encoder_used": codec,
                    "probe": probe_res,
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
    keep_intervals: Sequence[tuple[int, int]],
    *,
    src_probe: MediaProbeReport,
    crossfade_ms: float,
    encoder_name: str,
    work_dir: Path,
    ffmpeg_bin: str,
    timeout_seconds: int,
) -> dict[str, Any]:
    """超多切口（> 28 段）分批无损视频拼合 + 全程单轨 8ms 音频交叉淡化，防 FD 耗尽与内存尖峰。"""
    work_dir.mkdir(parents=True, exist_ok=True)
    total_dur_ms = int(src_probe.duration_ms or keep_intervals[-1][1])
    total_dur_s = max(0.05, total_dur_ms / 1000.0)
    use_acrossfade = _can_use_acrossfade(keep_intervals, total_dur_ms, crossfade_ms)
    half_fade_s = (crossfade_ms / 2000.0) if use_acrossfade else 0.0
    sample_rate = int(src_probe.audio_sample_rate or 48000)
    channels = int(src_probe.audio_channels or 2)
    ch_layout = "mono" if channels == 1 else "stereo"
    fps_val = float(src_probe.fps or 30.0)
    fc_flag = filter_complex_script_flag(ffmpeg_bin)
    warnings: list[str] = []

    # Step 1: 抽取完整 48kHz PCM WAV，再单遍或分批 8ms 交叉淡化出全片无缝音轨
    full_audio_wav = work_dir / "full_src_audio.wav"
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
        "-ar",
        str(sample_rate),
        "-ac",
        str(channels),
        "-c:a",
        "pcm_f32le",
        str(full_audio_wav),
    ]
    ext_proc = subprocess.run(ext_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout_seconds)
    if ext_proc.returncode != 0 or not full_audio_wav.is_file():
        tail = "\n".join((ext_proc.stderr or "").strip().splitlines()[-8:])
        raise FillerTrimError(f"抽取源音频母带失败：{tail}")

    # 用单输入 WAV 做全片样本级 atrim + 8ms 交叉淡化（WAV 纯音频内存占用极小）
    a_lines: list[str] = []
    a_labels: list[str] = []
    for idx, (s_ms, e_ms) in enumerate(keep_intervals):
        a_s = max(0.0, s_ms / 1000.0 - (half_fade_s if idx > 0 else 0.0))
        a_e = min(total_dur_s, e_ms / 1000.0 + (half_fade_s if idx < len(keep_intervals) - 1 else 0.0))
        a_lines.append(
            f"[0:a:0]atrim=start={a_s:.6f}:end={a_e:.6f},asetpts=N/SR/TB[a{idx}]"
        )
        a_labels.append(f"a{idx}")
    # 树形归约 acrossfade 支持任意段数全程 8ms 三角交叉淡化（仅在存在极短段时自动降级 afade+concat）
    eff_acrossfade = use_acrossfade
    a_merge_lines = _build_audio_filter_chain(
        a_labels,
        keep_intervals,
        crossfade_ms=crossfade_ms,
        use_acrossfade=eff_acrossfade,
        out_label="aout",
    )
    a_script = work_dir / "audio_trim_all.ffgraph"
    a_script.write_text(";\n".join(a_lines + a_merge_lines) + "\n", encoding="utf-8")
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
        raise FillerTrimError(f"全片音频 8ms 微淡拼轨失败：{tail}")

    # Step 2: 视频按每批 24 段渲染后无损 concat
    batch_videos: list[Path] = []
    codecs_seen: set[str] = set()
    codecs_to_try = [encoder_name] + (["libx264"] if encoder_name != "libx264" else [])

    for b_idx in range(0, len(keep_intervals), BATCH_VIDEO_KEEP_SEGMENTS):
        batch = keep_intervals[b_idx : b_idx + BATCH_VIDEO_KEEP_SEGMENTS]
        b_inputs: list[str] = []
        bv_lines: list[str] = []
        for idx, (s_ms, e_ms) in enumerate(batch):
            v_s = s_ms / 1000.0
            v_e = e_ms / 1000.0
            pre_seek_s = max(0.0, v_s - 0.5)
            read_dur_s = (v_e - pre_seek_s) + 0.5
            b_inputs.extend(["-ss", f"{pre_seek_s:.6f}", "-t", f"{read_dur_s:.6f}", "-i", str(src_video)])
            v_fine_s = max(0.0, v_s - pre_seek_s)
            v_fine_e = max(v_fine_s + 0.001, v_e - pre_seek_s)
            bv_lines.append(f"[{idx}:v:0]trim=start={v_fine_s:.6f}:end={v_fine_e:.6f},setpts=PTS-STARTPTS[v{idx}]")
        if len(batch) == 1:
            bv_lines.append("[v0]format=yuv420p[vout]")
        else:
            v_in = "".join(f"[v{i}]" for i in range(len(batch)))
            bv_lines.append(f"{v_in}concat=n={len(batch)}:v=1:a=0,format=yuv420p[vout]")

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
                *b_inputs,
                fc_flag,
                str(b_script),
                "-map",
                "[vout]",
                "-an",
                *_video_codec_args(codec, fps_val),
                str(b_out),
            ]
            v_proc = subprocess.run(v_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout_seconds)
            if v_proc.returncode == 0 and b_out.is_file() and b_out.stat().st_size > 0:
                codecs_seen.add(codec)
                if attempt_idx > 0:
                    warnings.append(f"视频批次 {b_idx} 硬编回退 libx264")
                ok = True
                break
            last_err = "\n".join((v_proc.stderr or "").strip().splitlines()[-8:])
        if not ok:
            raise FillerTrimError(f"视频分批裁剪失败（batch {b_idx}）：{last_err}")
        batch_videos.append(b_out)

    # Step 3: 无损拼接视频批次 + 封装无缝音轨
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
            mux_cmd.extend(_video_codec_args("libx264", fps_val))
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
                "-shortest",
                "-movflags",
                "+faststart",
                str(tmp_out),
            ]
        )
        m_proc = subprocess.run(mux_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout_seconds)
        if m_proc.returncode != 0 or not tmp_out.is_file():
            tail = "\n".join((m_proc.stderr or "").strip().splitlines()[-8:])
            raise FillerTrimError(f"分批音画封装失败：{tail}")
        probe_res = probe_media(tmp_out)
        if not probe_res.has_video or not probe_res.has_audio or probe_res.duration_ms <= 0:
            raise FillerTrimError("分批微切输出封装校验失败")
        os.replace(tmp_out, out_video)
        return {
            "mode": "batched_pass",
            "audio_blend": "acrossfade_tri" if eff_acrossfade else "afade_concat",
            "crossfade_ms": crossfade_ms,
            "encoder_used": next(iter(codecs_seen)) if len(codecs_seen) == 1 else "libx264",
            "probe": probe_res,
            "warnings": warnings,
        }
    finally:
        if tmp_out.exists():
            try:
                tmp_out.unlink()
            except OSError:
                pass


# ============ 5. 端到端编排主入口 ============


def _discover_camera_plan_paths(cut_dir: Path) -> list[Path]:
    found: list[Path] = []
    for cand in (cut_dir / "camera_plan.json", cut_dir / "polish" / "camera_plan.json"):
        if cand.is_file():
            found.append(cand)
    return found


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
    crossfade_ms: float = DEFAULT_CROSSFADE_MS,
    clean_text_only_subtitles: bool = True,
    encoder: str = "auto",
    work_dir: str | Path | None = None,
    timeout_seconds: int = 1200,
) -> dict[str, Any]:
    """执行完整多机位声道级去口癖微切与全链时间轴同步重映射。

    特性：
    - 保留原始 `edited.raw.mp4` 备份绝不毁源（原地替换时首次自动备份；指定 `out_cut_dir` 时原 cut 目录 100% 不动）；
    - 无词级 `tokens` 或无 `safe_audio_cut=True` 切口时安全 no-op（仍输出审计报告）；
    - `dry_run=True` 时绝不修改任何视频或契约文件，仅执行全量扫描与真实 RMS 吸附预览。
    """
    h_path = Path(handoff_path).expanduser().resolve()
    if not h_path.is_file():
        raise FileNotFoundError(f"handoff.json 不存在：{h_path}")
    src_cut_dir = h_path.parent
    handoff = read_json(h_path)
    if not isinstance(handoff, Mapping):
        raise FillerTrimError(f"handoff.json 根结构必须是 JSON 对象：{h_path}")

    # 解析视频路径
    if video_path is not None:
        src_video = Path(video_path).expanduser().resolve()
    else:
        rel_vid = str((handoff.get("edited") or {}).get("video_rel_path") or "edited.mp4")
        src_video = (src_cut_dir / rel_vid).resolve()

    # 解析 SRT / multicam_plan / camera_plan
    if srt_path is not None:
        src_srt: Path | None = Path(srt_path).expanduser().resolve()
    else:
        rel_srt = (handoff.get("edited") or {}).get("srt_rel_path")
        cand_srt = (src_cut_dir / str(rel_srt)).resolve() if rel_srt else (src_cut_dir / "edited.srt")
        src_srt = cand_srt if cand_srt.is_file() else None

    if multicam_plan_path is not None:
        src_mc_plan: Path | None = Path(multicam_plan_path).expanduser().resolve()
    else:
        cand_mc = src_cut_dir / "multicam_plan.json"
        src_mc_plan = cand_mc if cand_mc.is_file() else None

    if camera_plan_paths is not None:
        src_cam_plans = [Path(p).expanduser().resolve() for p in camera_plan_paths if Path(p).is_file()]
    else:
        src_cam_plans = _discover_camera_plan_paths(src_cut_dir)

    src_probe: MediaProbeReport | None = None
    total_dur_ms: int | None = None
    if src_video.is_file():
        src_probe = probe_media(src_video)
        if src_probe.duration_ms and src_probe.duration_ms > 0:
            total_dur_ms = int(src_probe.duration_ms)

    managed_tmp: Path | None = None
    if work_dir is not None:
        active_work = Path(work_dir).expanduser().resolve()
        active_work.mkdir(parents=True, exist_ok=True)
    else:
        managed_tmp = Path(tempfile.mkdtemp(prefix="talkcut_mc_filler_trim_"))
        active_work = managed_tmp

    try:
        ffmpeg_bin = resolve_media_tool("ffmpeg")
        plan = plan_filler_trims(
            handoff,
            video_path=src_video if src_video.is_file() else None,
            total_duration_ms=total_dur_ms,
            min_audio_cut_ms=min_audio_cut_ms,
            merge_gap_ms=merge_gap_ms,
            rms_window_ms=rms_window_ms,
            rms_step_ms=rms_step_ms,
            ffmpeg_bin=ffmpeg_bin,
            work_dir=active_work,
        )

        # 构建对外报告（剥离内部 segment_token_actions 字典避免报告冗杂）
        report: dict[str, Any] = {
            "schema_version": REPORT_SCHEMA_VERSION,
            "created_at": _now_iso_tz(),
            "dry_run": bool(dry_run),
            "applied": False,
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

        # 目标目录与原片备份策略
        if out_cut_dir is not None:
            dst_cut_dir = Path(out_cut_dir).expanduser().resolve()
            dst_cut_dir.mkdir(parents=True, exist_ok=True)
            in_place = dst_cut_dir == src_cut_dir
        else:
            dst_cut_dir = src_cut_dir
            in_place = True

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

        # 若无任何安全音频切口，无需重编码视频（若是新 cut 可直接复制，或保持原状写报告）
        if plan["audio_cut_count"] == 0:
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
                "report": str(dst_report),
            }
            atomic_write_json(dst_report, report)
            return report

        if not src_video.is_file() or src_probe is None:
            raise FileNotFoundError(f"无法执行声道级微切，源视频文件不存在：{src_video}")

        # 备份原始视频（原地模式首次执行保留 edited.raw.mp4 绝不毁源）
        backup_video: Path | None = None
        if in_place:
            raw_backup_name = f"{src_video.stem}.raw{src_video.suffix}"
            backup_candidate = src_video.parent / raw_backup_name
            if not backup_candidate.exists():
                shutil.copy2(src_video, backup_candidate)
            backup_video = backup_candidate

        keep_tuples = [(int(s), int(e)) for s, e in plan["keep_intervals"]]
        enc_override = None if str(encoder or "auto").strip().lower() == "auto" else str(encoder).strip()
        chosen_encoder = pick_video_encoder(ffmpeg_bin, override=enc_override)

        # 渲染到干净目标（先落 edited_clean.mp4，校验通过再原子替换 edited.mp4）
        clean_staging = dst_video.parent / f"{dst_video.stem}_clean{dst_video.suffix}"
        if len(keep_tuples) <= MAX_SINGLE_PASS_KEEP_SEGMENTS:
            render_info = _render_single_pass_trim(
                src_video,
                clean_staging,
                keep_tuples,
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
                clean_staging,
                keep_tuples,
                src_probe=src_probe,
                crossfade_ms=crossfade_ms,
                encoder_name=chosen_encoder,
                work_dir=active_work,
                ffmpeg_bin=ffmpeg_bin,
                timeout_seconds=timeout_seconds,
            )

        os.replace(clean_staging, dst_video)
        new_probe: MediaProbeReport = render_info["probe"]
        actual_dur_ms = int(new_probe.duration_ms)
        new_video_sha = file_sha256(dst_video)

        # 全链时间轴 100% 重映射
        remapper = TimelineRemapper(keep_tuples)
        trim_summary = {
            "applied": True,
            "audio_cut_count": plan["audio_cut_count"],
            "skipped_audio_cut_count": plan["skipped_audio_cut_count"],
            "original_duration_ms": plan["original_duration_ms"],
            "final_duration_ms": actual_dur_ms,
            "trimmed_total_ms": max(0, plan["original_duration_ms"] - actual_dur_ms),
            "report_rel_path": _rel_posix(dst_report, dst_cut_dir),
            "raw_backup_rel_path": _rel_posix(backup_video, dst_cut_dir) if backup_video else None,
            "audio_blend": render_info["audio_blend"],
            "crossfade_ms": crossfade_ms,
        }

        # 先算新 segments 写出新 SRT，确保 handoff.edited.srt_sha256 精确对齐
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
        )
        written_srt: Path | None = None
        if dst_srt is not None:
            write_srt_from_segments(preview_handoff["segments"], dst_srt)
            written_srt = dst_srt

        final_handoff = remap_handoff(
            handoff,
            remapper,
            segment_token_actions=plan["segment_token_actions"],
            new_video_path=dst_video,
            new_srt_path=written_srt,
            handoff_dir=dst_cut_dir,
            actual_duration_ms=actual_dur_ms,
            clean_text_only_subtitles=clean_text_only_subtitles,
            trim_summary=trim_summary,
            cut_name_override=out_cut_name,
        )
        atomic_write_json(dst_handoff, final_handoff)

        # 重映射 multicam_plan.json（若存在）
        written_mc_plan: Path | None = None
        if src_mc_plan is not None and src_mc_plan.is_file():
            raw_mc = read_json(src_mc_plan)
            if isinstance(raw_mc, Mapping):
                remapped_mc = remap_multicam_plan(
                    raw_mc,
                    remapper,
                    actual_duration_ms=actual_dur_ms,
                    cut_name_override=out_cut_name,
                )
                dst_mc_plan = dst_cut_dir / src_mc_plan.name
                atomic_write_json(dst_mc_plan, remapped_mc)
                written_mc_plan = dst_mc_plan

        # 重映射 camera_plan.json（支持 cut 根目录与 polish/camera_plan.json）
        written_cam_plans: list[str] = []
        for src_cp in src_cam_plans:
            raw_cp = read_json(src_cp)
            if not isinstance(raw_cp, Mapping):
                continue
            remapped_cp = remap_camera_plan(
                raw_cp,
                remapper,
                actual_duration_ms=actual_dur_ms,
                new_video_sha256=new_video_sha,
            )
            try:
                rel_cp = src_cp.relative_to(src_cut_dir)
                dst_cp = dst_cut_dir / rel_cp
            except ValueError:
                dst_cp = dst_cut_dir / src_cp.name
            atomic_write_json(dst_cp, remapped_cp)
            written_cam_plans.append(str(dst_cp))

        report["applied"] = True
        report["final_duration_ms"] = actual_dur_ms
        report["trimmed_total_ms"] = max(0, plan["original_duration_ms"] - actual_dur_ms)
        report["render_mode"] = render_info["mode"]
        report["audio_blend"] = render_info["audio_blend"]
        report["crossfade_ms"] = crossfade_ms
        report["encoder_used"] = render_info["encoder_used"]
        report["warnings"] = list(render_info.get("warnings") or [])
        report["outputs"] = {
            "video": str(dst_video),
            "raw_backup": str(backup_video) if backup_video else None,
            "handoff": str(dst_handoff),
            "srt": str(written_srt) if written_srt else None,
            "multicam_plan": str(written_mc_plan) if written_mc_plan else None,
            "camera_plans": written_cam_plans,
            "report": str(dst_report),
        }
        atomic_write_json(dst_report, report)
        return report
    finally:
        if managed_tmp is not None and managed_tmp.exists():
            shutil.rmtree(managed_tmp, ignore_errors=True)


__all__ = [
    "DEFAULT_CROSSFADE_MS",
    "DEFAULT_MERGE_GAP_MS",
    "DEFAULT_MIN_AUDIO_CUT_MS",
    "DEFAULT_RMS_SEARCH_WINDOW_MS",
    "DEFAULT_RMS_STEP_MS",
    "FillerTrimError",
    "REPORT_SCHEMA_VERSION",
    "TimelineRemapper",
    "WaveRmsSampler",
    "plan_filler_trims",
    "remap_camera_plan",
    "remap_handoff",
    "remap_multicam_plan",
    "trim_multicam_fillers",
    "write_srt_from_segments",
]
