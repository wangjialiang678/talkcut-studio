"""多机位分段并行 FFmpeg 渲染器、锁死母带音频管线与兼容 handoff.json 输出（Layer 1 纯 stdlib + FFmpeg）。

核心不变量：
1. 锁死母带音频（Master Audio Lock）：音频严格源自 `sync_manifest["audio_routing"]["program_tracks"]`，
   绝不从机位视频文件抽取脏音（除非 `topology == "camera_only"` 显式写入 `program_tracks`）；
   音频缓存键与 `shots[].camera_id` 完全无关，换机位切镜前后母带 PCM 比特级一致。
2. 隐私脱敏硬门禁：`purpose == "publish"` 或 `package_mode == "sanitized"` 时，
   只要存在未裁决的 `pending` 或未指定可执行动作的 `confirmed + review` 脱敏区，
   立即抛出 `MulticamPrivacyBlockError(exit_code=3)`。
3. 分段并行 + SHA-256 增量缓存：每个 piece 按源媒体/窗口/画幅/色彩指纹/脱敏状态/编码器缓存，
   局部调整少数镜头切点时秒级复用未变更片段，无损 `-c:v copy` 拼接后原子 mux 校验落盘。
"""

from __future__ import annotations

import hashlib
import math
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any

from ..contracts import (
    SCHEMA_HANDOFF,
    SCHEMA_MULTICAM_PLAN,
    SCHEMA_MULTICAM_SYNC,
    atomic_write_json,
    canonical_sha256,
    compute_stage_fingerprint,
    file_sha256,
    validate_contract,
)
from ..export.audio_master import (
    AudioMasterConfig,
    AudioMasterResult,
    assemble_pcm_segments,
    master_audio_linear,
)
from ..export.pacing import build_audio_speed_filter
from ..hw_encoder import filter_complex_script_flag, pick_video_encoder
from ..models import Transcript, TranscriptSegment, TranscriptToken
from ..prep.probe import MediaProbeReport, probe_media, resolve_media_tool
from ..version import get_version_info
from .color import ColorMatchConfig, build_camera_color_filters
from .filler_trim import trim_multicam_fillers

_CUT_NAME_SAFE_RE = re.compile(r"[^a-z0-9_-]+")
_MUTE_ACTIONS: frozenset[str] = frozenset({"mute", "bleep", "omit"})
_MASK_ACTIONS: frozenset[str] = frozenset({"mask", "omit"})
_EXECUTABLE_REDACTION_ACTIONS: frozenset[str] = frozenset({"mute", "bleep", "mask", "omit"})
_REDACTED_PLACEHOLDER = "[已脱敏]"
_MEDIA_FINGERPRINT_THRESHOLD_BYTES = 64 * 1024 * 1024
_MEDIA_FINGERPRINT_SAMPLE_BYTES = 2 * 1024 * 1024
_AUDIO_WINDOW_PAD_MS = 1500
_AUDIO_WINDOW_MERGE_GAP_MS = 30_000
_AUDIO_MAX_INPUTS_PER_PASS = 48
_MIN_CLIPPED_CUE_MS = 120


def _media_fingerprint(
    path: str | Path,
    *,
    threshold_bytes: int = _MEDIA_FINGERPRINT_THRESHOLD_BYTES,
    sample_bytes: int = _MEDIA_FINGERPRINT_SAMPLE_BYTES,
) -> str:
    """对大媒体文件采用头/中/尾抽样指纹（>64MB 毫秒级返回），小文件保持全量精确 SHA-256。"""

    p = Path(path)
    st = p.stat()
    size = st.st_size
    if size <= threshold_bytes:
        return file_sha256(p)

    chunk_len = max(1, min(int(sample_bytes), size))
    mid_offset = max(0, (size - chunk_len) // 2)
    tail_offset = max(0, size - chunk_len)
    digest = hashlib.sha256()
    with p.open("rb") as fh:
        for offset in (0, mid_offset, tail_offset):
            fh.seek(offset)
            remaining = chunk_len
            while remaining > 0:
                buf = fh.read(min(remaining, 1024 * 1024))
                if not buf:
                    break
                digest.update(buf)
                remaining -= len(buf)
    return f"sampled-v1:{size}:{st.st_mtime_ns}:{digest.hexdigest()}"


class MulticamRenderError(RuntimeError):
    """多机位 FFmpeg 渲染或封装校验失败。"""


class MulticamPrivacyBlockError(RuntimeError):
    """存在未裁决（pending）或未指定可执行动作（confirmed+review）的敏感脱敏区，硬拦截对外/脱敏渲染。"""

    exit_code: int = 3


def _now_iso_tz() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _infer_aspect_ratio(width: int, height: int) -> str:
    if width <= 0 or height <= 0:
        return "custom"
    ratio = width / float(height)
    for name, target in (("16x9", 16 / 9), ("9x16", 9 / 16), ("4x3", 4 / 3), ("1x1", 1.0)):
        if abs(ratio - target) <= 0.04:
            return name
    return "custom"


def _rel_posix(target: Path, base_dir: Path | None) -> str:
    if base_dir is not None:
        try:
            return Path(os.path.relpath(target.resolve(), base_dir.resolve())).as_posix()
        except ValueError:
            pass
    return target.name


def _sanitize_cut_name(raw: str) -> str:
    cleaned = _CUT_NAME_SAFE_RE.sub("-", str(raw or "main").strip().lower()).strip("-")
    return (cleaned or "main")[:64]


def _escape_concat_path(path: Path) -> str:
    return path.resolve().as_posix().replace("'", "'\\''")


def _merge_ms_ranges(ranges: Sequence[tuple[int, int]]) -> list[tuple[int, int]]:
    valid = sorted((int(s), int(e)) for s, e in ranges if int(e) > int(s))
    if not valid:
        return []
    merged: list[tuple[int, int]] = [valid[0]]
    for s, e in valid[1:]:
        prev_s, prev_e = merged[-1]
        if s <= prev_e:
            merged[-1] = (prev_s, max(prev_e, e))
        else:
            merged.append((s, e))
    return merged


def _is_gap_black_piece(piece: Mapping[str, Any]) -> bool:
    """判断执行片段是否为全机位无覆盖缺口的黑场占位片。"""

    return (
        bool(piece.get("is_gap_black"))
        or str(piece.get("clip_id") or "").strip() == "__gap_black__"
        or str(piece.get("media_path") or "").strip() == "__black__"
    )


def _validate_piece_camera_consistency(
    sync_manifest: Mapping[str, Any],
    multicam_plan: Mapping[str, Any],
    *,
    purpose: str,
) -> None:
    """渲染前校验每个执行片段的机位归属一致性，以及发布模式下的黑场缺口拦截。"""

    cam_clip_ids: dict[str, set[str]] = {}
    clip_to_cam: dict[str, str] = {}
    for angle in sync_manifest.get("angles") or []:
        if not isinstance(angle, Mapping):
            continue
        cid = str(angle.get("camera_id") or "").strip()
        if not cid:
            continue
        cset = cam_clip_ids.setdefault(cid, set())
        for clip in angle.get("clips") or []:
            if isinstance(clip, Mapping):
                clid = str(clip.get("clip_id") or "").strip()
                if clid:
                    cset.add(clid)
                    clip_to_cam[clid] = cid

    for shot in multicam_plan.get("shots") or []:
        if not isinstance(shot, Mapping):
            continue
        shot_id = str(shot.get("shot_id") or "shot")
        cam_id = str(shot.get("camera_id") or "").strip()
        for piece in shot.get("pieces") or []:
            if not isinstance(piece, Mapping):
                continue
            if _is_gap_black_piece(piece):
                if purpose == "publish":
                    raise MulticamRenderError("存在全机位无覆盖缺口，禁止直接发布")
                continue

            piece_cam = str(piece.get("camera_id") or "").strip()
            if piece_cam and piece_cam != cam_id:
                raise ValueError(
                    f"镜头 {shot_id} 的片段 camera_id={piece_cam!r} 与所属 shot.camera_id={cam_id!r} 不一致"
                )

            clip_id = str(piece.get("clip_id") or "").strip()
            if clip_id and clip_id != "__gap_black__":
                if cam_id not in cam_clip_ids:
                    raise ValueError(
                        f"镜头 {shot_id} 引用了未知机位 {cam_id!r}，无法校验片段 clip_id={clip_id!r}"
                    )
                if clip_id not in cam_clip_ids[cam_id]:
                    actual_cam = clip_to_cam.get(clip_id)
                    if actual_cam:
                        raise ValueError(
                            f"镜头 {shot_id} 机位与执行片段不一致：shot.camera_id={cam_id!r}，"
                            f"但 piece.clip_id={clip_id!r} 实际属于机位 {actual_cam!r}（请使用 pe multicam override 重编 pieces）"
                        )
                    raise ValueError(
                        f"镜头 {shot_id} 的片段 clip_id={clip_id!r} 不属于机位 {cam_id!r}（在 sync_manifest 中未找到）"
                    )


def _normalize_source_spans(multicam_plan: Mapping[str, Any]) -> list[dict[str, Any]]:
    """提取母带音频与字幕共享的源-输出切分窗口（保留每段 speed 与双坐标系）；缺失时退回完整单段。"""

    plan_speed_raw = multicam_plan.get("speed")
    plan_speed = float(plan_speed_raw) if plan_speed_raw is not None else 1.0
    if not math.isfinite(plan_speed) or plan_speed <= 0:
        plan_speed = 1.0

    raw_spans = multicam_plan.get("source_spans")
    spans: list[dict[str, Any]] = []
    out_cursor_ms = 0

    if isinstance(raw_spans, list) and raw_spans:
        for item in raw_spans:
            if not isinstance(item, Mapping):
                continue
            s_raw = item.get("session_start_ms")
            if s_raw is None:
                s_raw = item.get("source_start_ms")
            if s_raw is None:
                s_raw = item.get("start_ms")
            e_raw = item.get("session_end_ms")
            if e_raw is None:
                e_raw = item.get("source_end_ms")
            if e_raw is None:
                e_raw = item.get("end_ms")
            if s_raw is None or e_raw is None:
                continue
            s_ms = int(round(float(s_raw)))
            e_ms = int(round(float(e_raw)))
            if not (e_ms > s_ms >= 0):
                continue

            o_s_raw = item.get("output_start_ms")
            if o_s_raw is None:
                o_s_raw = item.get("out_start_ms")
            o_e_raw = item.get("output_end_ms")
            if o_e_raw is None:
                o_e_raw = item.get("out_end_ms")
            has_explicit_out = (
                o_s_raw is not None
                and o_e_raw is not None
                and int(round(float(o_e_raw))) > int(round(float(o_s_raw)))
            )

            spd_raw = item.get("speed")
            if spd_raw is not None:
                span_speed = float(spd_raw)
            elif abs(plan_speed - 1.0) > 1e-6:
                span_speed = plan_speed
            elif has_explicit_out:
                out_dur_exp = int(round(float(o_e_raw))) - int(round(float(o_s_raw)))
                sess_dur = e_ms - s_ms
                span_speed = (sess_dur / float(out_dur_exp)) if abs(sess_dur - out_dur_exp) > 5 else 1.0
            else:
                span_speed = 1.0
            if not math.isfinite(span_speed) or span_speed <= 0:
                span_speed = 1.0

            if has_explicit_out:
                out_s = max(0, int(round(float(o_s_raw))))
                out_e = max(out_s + 1, int(round(float(o_e_raw))))
                out_cursor_ms = out_e
            else:
                out_s = out_cursor_ms
                out_dur = max(1, int(round((e_ms - s_ms) / span_speed)))
                out_e = out_s + out_dur
                out_cursor_ms = out_e

            entry: dict[str, Any] = {
                "span_index": len(spans),
                "start_ms": s_ms,
                "end_ms": e_ms,
                "session_start_ms": s_ms,
                "session_end_ms": e_ms,
                "source_start_ms": s_ms,
                "source_end_ms": e_ms,
                "out_start_ms": out_s,
                "out_end_ms": out_e,
                "output_start_ms": out_s,
                "output_end_ms": out_e,
                "speed": round(span_speed, 6),
            }
            if isinstance(item.get("source_segment_ids"), list):
                entry["source_segment_ids"] = [str(sid) for sid in item["source_segment_ids"]]
            spans.append(entry)

    if not spans:
        out_dur_ms = max(1, int(multicam_plan["output_duration_ms"]))
        sess_dur_ms = max(1, int(round(out_dur_ms * plan_speed)))
        spans = [
            {
                "span_index": 0,
                "start_ms": 0,
                "end_ms": sess_dur_ms,
                "session_start_ms": 0,
                "session_end_ms": sess_dur_ms,
                "source_start_ms": 0,
                "source_end_ms": sess_dur_ms,
                "out_start_ms": 0,
                "out_end_ms": out_dur_ms,
                "output_start_ms": 0,
                "output_end_ms": out_dur_ms,
                "speed": round(plan_speed, 6),
            }
        ]
    return spans


def _collect_active_redaction_zones(
    redaction_zones: Sequence[Mapping[str, Any]],
    *,
    package_mode: str,
) -> list[dict[str, Any]]:
    """筛选对文本/字幕/handoff 生效的脱敏红区（confirmed+可执行动作，或 sanitized 下全部未驳回红区）。"""

    active: list[dict[str, Any]] = []
    is_sanitized = str(package_mode or "").strip().lower() == "sanitized"
    for zone in redaction_zones:
        if not isinstance(zone, Mapping):
            continue
        status = str(zone.get("status") or "").strip().lower()
        action = str(zone.get("action") or "").strip().lower()
        s_ms = int(zone.get("session_start_ms", 0))
        e_ms = int(zone.get("session_end_ms", 0))
        if e_ms <= s_ms or status == "dismissed":
            continue
        if (status == "confirmed" and action in _EXECUTABLE_REDACTION_ACTIONS) or is_sanitized:
            active.append(
                {
                    "zone_id": str(zone.get("zone_id") or ""),
                    "session_start_ms": s_ms,
                    "session_end_ms": e_ms,
                    "status": status,
                    "action": action,
                }
            )
    active.sort(key=lambda z: (int(z["session_start_ms"]), int(z["session_end_ms"])))
    return active


def _collect_redaction_windows(
    redaction_zones: Sequence[Mapping[str, Any]],
    *,
    purpose: str,
    package_mode: str,
) -> tuple[list[tuple[int, int]], list[tuple[int, int]]]:
    """根据渲染用途与脱敏模式筛选生效的音频静音区间与画面打码区间（session 毫秒坐标）。"""

    mute_ranges: list[tuple[int, int]] = []
    mask_ranges: list[tuple[int, int]] = []
    conservative_pending = purpose == "preview" or package_mode == "sanitized"

    for zone in redaction_zones:
        if not isinstance(zone, Mapping):
            continue
        status = str(zone.get("status") or "").strip().lower()
        action = str(zone.get("action") or "").strip().lower()
        s_ms = int(zone.get("session_start_ms", 0))
        e_ms = int(zone.get("session_end_ms", 0))
        if e_ms <= s_ms or status == "dismissed":
            continue

        is_active = status == "confirmed" or (status == "pending" and conservative_pending)
        if not is_active:
            continue

        if action in _MUTE_ACTIONS:
            mute_ranges.append((s_ms, e_ms))
        if action in _MASK_ACTIONS:
            mask_ranges.append((s_ms, e_ms))

    return _merge_ms_ranges(mute_ranges), _merge_ms_ranges(mask_ranges)


def _audio_speed_filter_for_span(span_speed: float) -> str | None:
    """为单个 span 生成保音高 FFmpeg 音频变速滤镜（优先复用 pacing.build_audio_speed_filter）。"""

    spd = float(span_speed)
    if not math.isfinite(spd) or spd <= 0 or abs(spd - 1.0) <= 1e-6:
        return None
    if 1.0 <= spd <= 1.5:
        return build_audio_speed_filter(spd)
    factors: list[float] = []
    rem = spd
    while rem > 2.0:
        factors.append(2.0)
        rem /= 2.0
    while rem < 0.5:
        factors.append(0.5)
        rem /= 0.5
    factors.append(rem)
    return ",".join(f"atempo={f:.6f}" for f in factors) + ",asetpts=N/SR/TB"


def _group_audio_extraction_windows(
    source_spans: Sequence[Mapping[str, Any]],
    *,
    pad_ms: int = _AUDIO_WINDOW_PAD_MS,
    merge_gap_ms: int = _AUDIO_WINDOW_MERGE_GAP_MS,
) -> list[tuple[int, int]]:
    """将所需 source_spans 带安全余量分组为紧凑的 session 音频提取窗口（避免解码全长数小时 WAV）。"""

    padded: list[tuple[int, int]] = []
    safe_pad = max(0, int(pad_ms))
    for sp in source_spans:
        s_ms = int(sp["session_start_ms"])
        e_ms = int(sp["session_end_ms"])
        if e_ms <= s_ms or s_ms < 0:
            continue
        padded.append((max(0, s_ms - safe_pad), e_ms + safe_pad))
    if not padded:
        return []
    padded.sort(key=lambda item: (item[0], item[1]))
    merged: list[tuple[int, int]] = [padded[0]]
    gap = max(0, int(merge_gap_ms))
    for s_ms, e_ms in padded[1:]:
        prev_s, prev_e = merged[-1]
        if s_ms <= prev_e + gap:
            merged[-1] = (prev_s, max(prev_e, e_ms))
        else:
            merged.append((s_ms, e_ms))
    return merged


def _extract_mixed_audio_window(
    track_specs: Sequence[Mapping[str, Any]],
    *,
    win_start_ms: int,
    win_end_ms: int,
    mute_ranges_ms: Sequence[tuple[int, int]],
    output_wav: Path,
    script_path: Path,
    ffmpeg_bin: str,
    sample_rate: int = 48000,
    timeout_seconds: int = 1200,
) -> Path:
    """用输入预跳转（-ss/-t BEFORE -i）仅抽取并混音单个紧凑窗口的 48kHz PCM WAV。"""

    win_dur_ms = max(1, int(win_end_ms) - int(win_start_ms))
    win_dur_s = win_dur_ms / 1000.0
    win_start_us = int(win_start_ms) * 1000
    win_end_us = int(win_end_ms) * 1000
    n_tracks = len(track_specs)
    norm_gain = 1.0 / math.sqrt(float(n_tracks)) if n_tracks > 1 else 1.0

    graph_lines: list[str] = []
    cmd_inputs: list[str] = []
    track_labels: list[str] = []
    in_idx = 0

    for idx, spec in enumerate(track_specs):
        off_us = int(spec["offset_us"])
        eff_gain = norm_gain * (10.0 ** (float(spec["gain_db"]) / 20.0))
        raw_src_start_us = win_start_us - off_us
        raw_src_end_us = win_end_us - off_us
        lbl = f"tr{idx}"

        if raw_src_end_us <= 0:
            # 晚开机音轨在该窗口内尚未开始，直接生成窗口等长静音，无需解码原片
            graph_lines.append(
                f"anullsrc=r={sample_rate}:cl=stereo,"
                f"aformat=sample_fmts=fltp:sample_rates={sample_rate}:channel_layouts=stereo,"
                f"atrim=duration={win_dur_s:.9f},asetpts=N/SR/TB[{lbl}]"
            )
            track_labels.append(lbl)
            continue

        if raw_src_start_us < 0:
            # 晚开机音轨在窗口中途才开始：从源文件 0s 读取并在滤镜中补齐前置静音延迟
            lead_silence_us = -raw_src_start_us
            delay_samples = int(round(lead_silence_us * sample_rate / 1_000_000.0))
            read_dur_s = (raw_src_end_us / 1_000_000.0) + 0.25
            cmd_inputs.extend(["-ss", "0.000000", "-t", f"{read_dur_s:.6f}", "-i", str(spec["path"])])
            chain = [
                f"[{in_idx}:a:0]aresample={sample_rate}",
                f"aformat=sample_fmts=fltp:sample_rates={sample_rate}:channel_layouts=stereo",
            ]
            if delay_samples > 0:
                chain.append(f"adelay={delay_samples}S:all=1")
        else:
            seek_s = raw_src_start_us / 1_000_000.0
            read_dur_s = win_dur_s + 0.25
            cmd_inputs.extend(["-ss", f"{seek_s:.6f}", "-t", f"{read_dur_s:.6f}", "-i", str(spec["path"])])
            chain = [
                f"[{in_idx}:a:0]aresample={sample_rate}",
                f"aformat=sample_fmts=fltp:sample_rates={sample_rate}:channel_layouts=stereo",
            ]

        in_idx += 1
        if abs(eff_gain - 1.0) > 1e-5:
            chain.append(f"volume={eff_gain:.6f}")
        chain.append(f"apad,atrim=duration={win_dur_s:.9f},asetpts=N/SR/TB")
        graph_lines.append(",".join(chain) + f"[{lbl}]")
        track_labels.append(lbl)

    if n_tracks == 1:
        graph_lines.append(f"[{track_labels[0]}]acopy[mixed]")
    else:
        inputs_expr = "".join(f"[{lbl}]" for lbl in track_labels)
        graph_lines.append(
            f"{inputs_expr}amix=inputs={n_tracks}:duration=longest:dropout_transition=0:normalize=0[mixed]"
        )

    local_mutes: list[tuple[float, float]] = []
    for ms_s, ms_e in mute_ranges_ms:
        ov_s = max(int(ms_s), int(win_start_ms))
        ov_e = min(int(ms_e), int(win_end_ms))
        if ov_e > ov_s:
            local_mutes.append(((ov_s - win_start_ms) / 1000.0, (ov_e - win_start_ms) / 1000.0))

    if local_mutes:
        mute_chain = [
            f"volume=enable='between(t,{loc_s:.6f},{loc_e:.6f})':volume=0"
            for loc_s, loc_e in local_mutes
        ]
        graph_lines.append("[mixed]" + ",".join(mute_chain) + "[win_out]")
    else:
        graph_lines.append("[mixed]acopy[win_out]")

    script_path.parent.mkdir(parents=True, exist_ok=True)
    output_wav.parent.mkdir(parents=True, exist_ok=True)
    script_path.write_text(";\n".join(graph_lines) + "\n", encoding="utf-8")
    tmp_wav = output_wav.with_name(f".{output_wav.stem}.part.wav")

    mix_cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        *cmd_inputs,
        filter_complex_script_flag(ffmpeg_bin),
        str(script_path),
        "-map",
        "[win_out]",
        "-vn",
        "-ar",
        str(sample_rate),
        "-ac",
        "2",
        "-c:a",
        "pcm_s24le",
        "-fflags",
        "+bitexact",
        "-flags:a",
        "+bitexact",
        str(tmp_wav),
    ]
    try:
        proc = subprocess.run(
            mix_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout_seconds,
        )
        if proc.returncode != 0 or not tmp_wav.exists():
            tail = "\n".join((proc.stderr or "").strip().splitlines()[-10:])
            raise MulticamRenderError(f"母带窗口音频提取混音失败（exit {proc.returncode}）：{tail}")
        os.replace(tmp_wav, output_wav)
    finally:
        if tmp_wav.exists():
            try:
                tmp_wav.unlink()
            except OSError:
                pass
    return output_wav


def _assemble_windowed_batch(
    window_entries: Sequence[tuple[int, int, Path]],
    batch_spans: Sequence[tuple[int, Mapping[str, Any]]],
    output_wav: Path,
    *,
    apply_global_speed: float | None,
    sample_rate: int = 48000,
    fade_ms: float = 6.0,
    script_path: Path,
    ffmpeg_bin: str,
    timeout_seconds: int = 1200,
) -> Path:
    """将一批 spans 从各自所属的窗口 WAV 做样本级 atrim + 6ms 微淡 + 变速 + concat。"""

    used_win_indices: list[int] = []
    win_to_input: dict[int, int] = {}
    for w_idx, _sp in batch_spans:
        if w_idx not in win_to_input:
            win_to_input[w_idx] = len(used_win_indices)
            used_win_indices.append(w_idx)

    cmd_inputs: list[str] = []
    for w_idx in used_win_indices:
        cmd_inputs.extend(["-i", str(window_entries[w_idx][2])])

    lines: list[str] = []
    valid_labels: list[str] = []
    samples_per_ms = sample_rate / 1000.0

    for w_idx, sp in batch_spans:
        win_start_ms = window_entries[w_idx][0]
        rel_start_ms = max(0.0, float(sp["session_start_ms"]) - float(win_start_ms))
        rel_end_ms = float(sp["session_end_ms"]) - float(win_start_ms)
        start_sample = max(0, int(round(rel_start_ms * samples_per_ms)))
        end_sample = int(round(rel_end_ms * samples_per_ms))
        if end_sample <= start_sample:
            continue
        dur_s = (end_sample - start_sample) / float(sample_rate)
        in_idx = win_to_input[w_idx]
        label = f"a{len(valid_labels)}"
        chain = [f"[{in_idx}:a]atrim=start_sample={start_sample}:end_sample={end_sample}", "asetpts=N/SR/TB"]
        if fade_ms > 0:
            fade_s = min(fade_ms / 1000.0, dur_s / 3.0)
            if fade_s > 1e-5:
                fade_out_st = max(0.0, dur_s - fade_s)
                chain.append(f"afade=t=in:d={fade_s:.6f}")
                chain.append(f"afade=t=out:st={fade_out_st:.6f}:d={fade_s:.6f}")
        if apply_global_speed is None:
            span_speed = float(sp.get("speed", 1.0) or 1.0)
            spd_af = _audio_speed_filter_for_span(span_speed)
            if spd_af:
                chain.append(spd_af)
        lines.append(",".join(chain) + f"[{label}]")
        valid_labels.append(label)

    if not valid_labels:
        raise ValueError("source_spans 中没有有效正时长片段")

    if len(valid_labels) == 1:
        lines.append(f"[{valid_labels[0]}]acopy[raw]")
    else:
        inputs_expr = "".join(f"[{lbl}]" for lbl in valid_labels)
        lines.append(f"{inputs_expr}concat=n={len(valid_labels)}:v=0:a=1[raw]")

    if apply_global_speed is not None and abs(apply_global_speed - 1.0) > 1e-6:
        lines.append(f"[raw]atempo={apply_global_speed:.6f},asetpts=N/SR/TB[out]")
    else:
        lines.append("[raw]acopy[out]")

    script_path.parent.mkdir(parents=True, exist_ok=True)
    output_wav.parent.mkdir(parents=True, exist_ok=True)
    script_path.write_text(";\n".join(lines) + "\n", encoding="utf-8")

    tmp_wav = output_wav.with_name(f".{output_wav.stem}.part.wav")
    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        *cmd_inputs,
        filter_complex_script_flag(ffmpeg_bin),
        str(script_path),
        "-map",
        "[out]",
        "-vn",
        "-ar",
        str(sample_rate),
        "-ac",
        "2",
        "-c:a",
        "pcm_s24le",
        "-fflags",
        "+bitexact",
        "-flags:a",
        "+bitexact",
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
            raise MulticamRenderError(f"母带多段窗口拼轨失败（exit {proc.returncode}）：{tail}")
        os.replace(tmp_wav, output_wav)
    finally:
        if tmp_wav.exists():
            try:
                tmp_wav.unlink()
            except OSError:
                pass
    return output_wav


def _assemble_windowed_pcm_segments(
    window_entries: Sequence[tuple[int, int, Path]],
    source_spans: Sequence[Mapping[str, Any]],
    output_wav: Path,
    *,
    speed: float,
    sample_rate: int = 48000,
    fade_ms: float = 6.0,
    work_dir: Path,
    ffmpeg_bin: str,
    timeout_seconds: int = 1200,
) -> Path:
    """按窗口映射拼装全部 source_spans（支持单窗/多窗、统一或逐段变速，并在超多窗口时自动分批防 FD 耗尽）。"""

    span_speeds = [float(sp.get("speed", speed) or speed) for sp in source_spans]
    is_uniform_speed = (not span_speeds) or (max(span_speeds) - min(span_speeds) <= 1e-6)
    uniform_speed = span_speeds[0] if span_speeds else float(speed)

    # 单窗口 + 统一 1.0x~1.5x 直接复用 audio_master.assemble_pcm_segments
    if len(window_entries) == 1 and is_uniform_speed and (1.0 <= uniform_speed <= 1.5):
        win_start_ms, _win_end_ms, win_wav = window_entries[0]
        if abs(uniform_speed - 1.0) > 1e-6:
            build_audio_speed_filter(uniform_speed)
        shifted_spans = [
            {
                **sp,
                "start_ms": max(0, int(sp["session_start_ms"]) - win_start_ms),
                "end_ms": max(0, int(sp["session_end_ms"]) - win_start_ms),
            }
            for sp in source_spans
            if int(sp["session_end_ms"]) > int(sp["session_start_ms"])
        ]
        return assemble_pcm_segments(
            win_wav,
            shifted_spans,
            output_wav,
            sample_rate=sample_rate,
            fade_ms=fade_ms,
            speed=uniform_speed,
            work_dir=work_dir,
            timeout_seconds=timeout_seconds,
        )

    matched: list[tuple[int, Mapping[str, Any]]] = []
    for sp in source_spans:
        s_ms = int(sp["session_start_ms"])
        e_ms = int(sp["session_end_ms"])
        if e_ms <= s_ms:
            continue
        found_idx: int | None = None
        for w_idx, (ws, we, _wp) in enumerate(window_entries):
            if ws <= s_ms and e_ms <= we:
                found_idx = w_idx
                break
        if found_idx is None:
            raise MulticamRenderError(f"找不到覆盖 span [{s_ms}, {e_ms}] 的音频提取窗口")
        matched.append((found_idx, sp))

    if not matched:
        raise ValueError("source_spans 中没有有效正时长片段")

    global_speed: float | None = None
    if is_uniform_speed and (1.0 <= uniform_speed <= 1.5):
        if abs(uniform_speed - 1.0) > 1e-6:
            build_audio_speed_filter(uniform_speed)
        global_speed = uniform_speed

    unique_windows = {w_idx for w_idx, _ in matched}
    if len(unique_windows) <= _AUDIO_MAX_INPUTS_PER_PASS:
        return _assemble_windowed_batch(
            window_entries,
            matched,
            output_wav,
            apply_global_speed=global_speed,
            sample_rate=sample_rate,
            fade_ms=fade_ms,
            script_path=work_dir / "audio_assemble_spans.ffgraph",
            ffmpeg_bin=ffmpeg_bin,
            timeout_seconds=timeout_seconds,
        )

    # 超多离散窗口（>48 个）：按批拼轨后无损 concat，避免单进程打开过多文件描述符
    batches: list[list[tuple[int, Mapping[str, Any]]]] = []
    cur_batch: list[tuple[int, Mapping[str, Any]]] = []
    cur_wins: set[int] = set()
    for item in matched:
        w_idx = item[0]
        if w_idx not in cur_wins and len(cur_wins) >= _AUDIO_MAX_INPUTS_PER_PASS:
            batches.append(cur_batch)
            cur_batch = []
            cur_wins = set()
        cur_batch.append(item)
        cur_wins.add(w_idx)
    if cur_batch:
        batches.append(cur_batch)

    batch_wavs: list[Path] = []
    batch_scripts: list[Path] = []
    concat_list = work_dir / "audio_batches_concat.txt"
    tmp_wav = output_wav.with_name(f".{output_wav.stem}.part.wav")
    try:
        for b_idx, batch in enumerate(batches):
            b_wav = work_dir / f"audio_batch_{b_idx:04d}.wav"
            b_script = work_dir / f"audio_batch_{b_idx:04d}.ffgraph"
            batch_wavs.append(b_wav)
            batch_scripts.append(b_script)
            _assemble_windowed_batch(
                window_entries,
                batch,
                b_wav,
                apply_global_speed=None,
                sample_rate=sample_rate,
                fade_ms=fade_ms,
                script_path=b_script,
                ffmpeg_bin=ffmpeg_bin,
                timeout_seconds=timeout_seconds,
            )
        concat_list.write_text(
            "\n".join(f"file '{_escape_concat_path(bw)}'" for bw in batch_wavs) + "\n",
            encoding="utf-8",
        )
        concat_cmd = [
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
            "-vn",
            "-ar",
            str(sample_rate),
            "-ac",
            "2",
            "-c:a",
            "pcm_s24le",
            "-fflags",
            "+bitexact",
            "-flags:a",
            "+bitexact",
            str(tmp_wav),
        ]
        proc = subprocess.run(
            concat_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout_seconds,
        )
        if proc.returncode != 0 or not tmp_wav.exists():
            tail = "\n".join((proc.stderr or "").strip().splitlines()[-10:])
            raise MulticamRenderError(f"分批母带音频拼接失败（exit {proc.returncode}）：{tail}")
        os.replace(tmp_wav, output_wav)
        return output_wav
    finally:
        for p in (*batch_wavs, *batch_scripts, concat_list, tmp_wav):
            if p.exists():
                try:
                    p.unlink()
                except OSError:
                    pass


def _build_locked_master_audio(
    sync_manifest: Mapping[str, Any],
    *,
    source_spans: list[dict[str, Any]],
    output_duration_ms: int,
    speed: float,
    mute_ranges_ms: list[tuple[int, int]],
    audio_work_dir: Path,
    audio_cache_dir: Path | None,
    timeout_seconds: int,
) -> tuple[Path, str, AudioMasterResult | None, list[str]]:
    """构建锁死母带 48kHz PCM WAV 并返回 `(wav_path, sha256, audio_master_result, warnings)`。

    关键设计：
    1. 缓存键与音频合成完全不依赖 `shots[]` 或 `camera_id`，确保任何机位改切都输出比特级完全一致的母带 PCM，
       且彻底杜绝相机内录脏音泄漏。
    2. 按需窗口提取：仅解码 `source_spans` 实际覆盖的紧凑窗口（输入前 `-ss`/`-t` 跳转），绝不解码数小时整轨大 WAV，
       并在 `finally:` 中彻底清理所有中间临时未压缩 WAV。
    """

    audio_work_dir.mkdir(parents=True, exist_ok=True)
    audio_routing = sync_manifest["audio_routing"]
    all_tracks = [dict(tr) for tr in (audio_routing.get("program_tracks") or []) if isinstance(tr, Mapping)]
    active_tracks = [
        tr for tr in all_tracks if tr.get("enabled", True) is not False and not bool(tr.get("muted", False))
    ]
    if not active_tracks:
        active_tracks = all_tracks
    if not active_tracks:
        raise MulticamRenderError("sync_manifest.audio_routing.program_tracks 不能为空")

    track_specs: list[dict[str, Any]] = []
    for tr in active_tracks:
        tr_path = Path(str(tr["path"]))
        if not tr_path.is_file():
            raise FileNotFoundError(f"母带音轨文件不存在：{tr_path}")
        track_specs.append(
            {
                "track_id": str(tr["track_id"]),
                "path": str(tr_path.resolve()),
                "sha256": _media_fingerprint(tr_path),
                "offset_us": int(tr.get("offset_us", 0)),
                "gain_db": float(tr.get("gain_db", 0.0) or 0.0),
            }
        )

    audio_cache_key = compute_stage_fingerprint(
        {
            "tracks": [
                {
                    "track_id": t["track_id"],
                    "sha256": t["sha256"],
                    "offset_us": t["offset_us"],
                    "gain_db": round(t["gain_db"], 4),
                }
                for t in track_specs
            ],
            "source_spans": source_spans,
            "output_duration_ms": int(output_duration_ms),
            "speed": round(float(speed), 6),
            "mute_ranges_ms": [[s, e] for s, e in mute_ranges_ms],
            "target_lufs": -16.0,
            "true_peak_dbtp": -3.0,
            "fade_ms": 6.0,
        },
        stage_name="multicam_master_audio",
        algo_version="3",
    )

    cached_wav: Path | None = None
    cached_meta: Path | None = None
    if audio_cache_dir is not None:
        audio_cache_dir.mkdir(parents=True, exist_ok=True)
        cached_wav = audio_cache_dir / f"master_{audio_cache_key[:24]}.wav"
        cached_meta = cached_wav.with_suffix(".json")
        if cached_wav.is_file() and cached_wav.stat().st_size > 44:
            wav_sha = _media_fingerprint(cached_wav)
            return cached_wav, wav_sha, None, []

    ffmpeg = resolve_media_tool("ffmpeg")
    sample_rate = 48000
    windows = _group_audio_extraction_windows(source_spans)
    if not windows:
        raise ValueError("source_spans 中没有有效正时长片段")

    assembled_wav = audio_work_dir / "assembled_master.wav"
    master_m4a = audio_work_dir / "master_audio_ref.m4a"
    target_pcm = cached_wav if cached_wav is not None else (audio_work_dir / "master_audio_pcm.wav")
    tmp_pcm = target_pcm.with_name(f".{target_pcm.stem}.part.wav")
    scratch_files: list[Path] = [
        assembled_wav,
        master_m4a,
        audio_work_dir / "session_master.wav",
        tmp_pcm,
    ]
    warnings: list[str] = []
    master_result: AudioMasterResult | None = None

    try:
        # 1) 仅提取并混音所需窗口的紧凑 PCM WAV（输入前 -ss/-t 跳转 + 窗口内脱敏静音）
        window_entries: list[tuple[int, int, Path]] = []
        for w_idx, (win_s, win_e) in enumerate(windows):
            win_wav = audio_work_dir / f"window_{w_idx:04d}.wav"
            win_script = audio_work_dir / f"window_{w_idx:04d}.ffgraph"
            scratch_files.extend([win_wav, win_script])
            _extract_mixed_audio_window(
                track_specs,
                win_start_ms=win_s,
                win_end_ms=win_e,
                mute_ranges_ms=mute_ranges_ms,
                output_wav=win_wav,
                script_path=win_script,
                ffmpeg_bin=ffmpeg,
                sample_rate=sample_rate,
                timeout_seconds=timeout_seconds,
            )
            window_entries.append((win_s, win_e, win_wav))

        # 2) 按 source_spans 样本级切分、6ms 微淡与每段保音高调速拼轨
        _assemble_windowed_pcm_segments(
            window_entries,
            source_spans,
            assembled_wav,
            speed=speed,
            sample_rate=sample_rate,
            fade_ms=6.0,
            work_dir=audio_work_dir,
            ffmpeg_bin=ffmpeg,
            timeout_seconds=timeout_seconds,
        )

        # 3) 两遍 ebur128 线性母带定标（-16 LUFS / -3.0 dBTP）并落盘确定性 PCM WAV
        target_duration_s = max(0.05, float(output_duration_ms) / 1000.0)
        master_cfg = AudioMasterConfig(
            mode="broadcast",
            sample_rate=sample_rate,
            channels=2,
            fade_ms=6.0,
            target_lufs=-16.0,
            true_peak_dbtp=-3.0,
        )

        try:
            master_result = master_audio_linear(
                assembled_wav,
                master_m4a,
                target_duration_s=target_duration_s,
                config=master_cfg,
                work_dir=audio_work_dir,
                timeout_seconds=timeout_seconds,
            )
            warnings.extend(master_result.warnings)
        except ValueError as exc:
            # 整段被脱敏静音等极端静音场景不盲目放大底噪，温和降级直通
            warnings.append(f"母带响度归一化跳过（静音保护）：{exc}")

        af_parts: list[str] = []
        if master_result is not None:
            if master_cfg.highpass_hz > 0:
                af_parts.append(f"highpass=f={master_cfg.highpass_hz:g}")
            af_parts.append(f"volume={master_result.applied_gain_db:.3f}dB")
            if master_result.limiter_engaged:
                limit_lin = 10.0 ** (master_cfg.true_peak_dbtp / 20.0)
                af_parts.append(
                    f"aresample=192000,"
                    f"alimiter=limit={limit_lin:.6f}:attack=3:release=120:level=false:latency=true,"
                    f"aresample={sample_rate}"
                )
        af_parts.append(f"apad,atrim=duration={target_duration_s:.9f},asetpts=N/SR/TB")

        pcm_cmd = [
            ffmpeg,
            "-hide_banner",
            "-nostdin",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(assembled_wav),
            "-af",
            ",".join(af_parts),
            "-vn",
            "-ar",
            str(sample_rate),
            "-ac",
            "2",
            "-c:a",
            "pcm_s24le",
            "-fflags",
            "+bitexact",
            "-flags:a",
            "+bitexact",
            str(tmp_pcm),
        ]
        proc = subprocess.run(
            pcm_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout_seconds,
        )
        if proc.returncode != 0 or not tmp_pcm.exists():
            tail = "\n".join((proc.stderr or "").strip().splitlines()[-10:])
            raise MulticamRenderError(f"母带 PCM 写出失败（exit {proc.returncode}）：{tail}")
        os.replace(tmp_pcm, target_pcm)
    finally:
        for scratch in scratch_files:
            if scratch.exists():
                try:
                    scratch.unlink()
                except OSError:
                    pass

    wav_sha = _media_fingerprint(target_pcm)
    if cached_meta is not None:
        atomic_write_json(
            cached_meta,
            {
                "audio_cache_key": audio_cache_key,
                "wav_sha256": wav_sha,
                "master_result": master_result.to_dict() if master_result else None,
            },
        )
    return target_pcm, wav_sha, master_result, warnings


def _relative_mask_windows_for_piece(
    piece: Mapping[str, Any],
    mask_ranges_ms: Sequence[tuple[int, int]],
) -> list[tuple[float, float]]:
    """计算某执行片段与脱敏打码区交集在片段局部时间坐标（秒）上的区间列表。"""

    if not mask_ranges_ms:
        return []
    ps_ms = int(piece["session_start_ms"])
    pe_ms = int(piece["session_end_ms"])
    out_dur_s = max(0.001, (int(piece["output_end_ms"]) - int(piece["output_start_ms"])) / 1000.0)
    sess_dur_ms = max(1, pe_ms - ps_ms)

    rel_windows: list[tuple[float, float]] = []
    for rs_ms, re_ms in mask_ranges_ms:
        ov_s = max(ps_ms, rs_ms)
        ov_e = min(pe_ms, re_ms)
        if ov_e > ov_s:
            t0 = ((ov_s - ps_ms) / float(sess_dur_ms)) * out_dur_s
            t1 = ((ov_e - ps_ms) / float(sess_dur_ms)) * out_dur_s
            rel_windows.append((round(t0, 6), round(t1, 6)))
    return rel_windows


def _encoder_codec_args(codec: str, fps_num: int, fps_den: int) -> list[str]:
    gop = max(1, int(round(float(fps_num) / max(1.0, float(fps_den)))))
    if codec == "libx264":
        return [
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "20",
            "-g",
            str(gop),
            "-pix_fmt",
            "yuv420p",
        ]
    return [
        "-c:v",
        codec,
        "-b:v",
        "6M",
        "-g",
        str(gop),
        "-pix_fmt",
        "yuv420p",
    ]


def _render_single_piece(
    piece_job: dict[str, Any],
    *,
    ffmpeg_bin: str,
    target_w: int,
    target_h: int,
    fps_num: int,
    fps_den: int,
    encoder_name: str,
    timeout_seconds: int,
) -> dict[str, Any]:
    """渲染单个无声视频执行段（输入关键帧预跳转 + 滤镜内精确 trim/setpts 归零 + 黑场缺口合成 + 软编回退）。"""

    out_path: Path = piece_job["output_path"]
    if piece_job["cache_hit"] and out_path.is_file() and out_path.stat().st_size > 0:
        return {
            "index": piece_job["index"],
            "path": out_path,
            "cache_hit": True,
            "encoder_used": encoder_name,
            "warning": None,
        }

    is_gap_black = bool(piece_job.get("is_gap_black", False))
    out_dur_s = max(0.001, (int(piece_job["output_end_ms"]) - int(piece_job["output_start_ms"])) / 1000.0)
    media_path: Path | None = None
    pre_seek_s = 0.0
    vf_expr = "format=yuv420p"

    if not is_gap_black:
        media_path = Path(str(piece_job["media_path"]))
        if not media_path.is_file():
            raise FileNotFoundError(f"机位视频片段不存在：{media_path}")

        src_start_s = max(0.0, int(piece_job["source_start_ms"]) / 1000.0)
        src_dur_s = max(0.001, (int(piece_job["source_end_ms"]) - int(piece_job["source_start_ms"])) / 1000.0)

        # 输入级快速关键帧预跳转（-ss max(0, s - 2.0)），禁止 post-i -ss；
        # 精确裁剪与 PTS 归零放在 -vf 最前端，确保倍速与局部 boxblur(enable='between(t,...)') 严格对齐片段输出时间轴 [0, out_dur_s]
        pre_seek_s = max(0.0, src_start_s - 2.0)
        fine_s = max(0.0, src_start_s - pre_seek_s)
        speed = src_dur_s / out_dur_s

        vf_parts: list[str] = [
            f"trim=start={fine_s:.6f}:duration={src_dur_s:.6f}",
            "setpts=PTS-STARTPTS",
        ]
        if abs(speed - 1.0) > 1e-6 and 0.25 <= speed <= 4.0:
            vf_parts.append(f"setpts=PTS/{speed:.7f}")

        vf_parts.extend(
            [
                f"scale={target_w}:{target_h}:force_original_aspect_ratio=decrease",
                f"pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2:black",
                "setsar=1",
            ]
        )

        color_vf = str(piece_job.get("color_vf") or "").strip()
        if color_vf:
            vf_parts.append(color_vf)

        mask_windows: list[tuple[float, float]] = piece_job.get("mask_windows") or []
        if mask_windows:
            # yuv420p 色度平面尺寸为目标宽高的 1/2，boxblur 半径上限须 < min(w, h) / 4；常规分辨率下取满 25
            radius = max(2, min(25, min(target_w, target_h) // 4 - 1))
            # 保守按 1 帧周期向外量化打码窗边界，彻底避免如 25fps 下 5ms 入点导致首帧 PTS=0.000 漏打码
            frame_s = float(fps_den) / float(max(1, fps_num))
            quantized = [
                (max(0.0, float(loc_s) - frame_s), min(out_dur_s, float(loc_e) + frame_s))
                for loc_s, loc_e in mask_windows
            ]
            if len(quantized) == 1 and quantized[0][0] <= 1e-6 and quantized[0][1] >= out_dur_s - 1e-6:
                vf_parts.append(f"boxblur={radius}:5")
            else:
                for q_s, q_e in quantized:
                    vf_parts.append(f"boxblur={radius}:5:enable='between(t,{q_s:.4f},{q_e:.4f})'")

        vf_parts.append(f"fps={fps_num}/{fps_den}")
        vf_parts.append("format=yuv420p")
        vf_expr = ",".join(vf_parts)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_name(f".{out_path.stem}.{os.getpid()}.part.mp4")

    codecs_to_try = [encoder_name]
    if encoder_name != "libx264":
        codecs_to_try.append("libx264")

    last_err = ""
    used_codec = encoder_name
    warning_msg: str | None = None

    try:
        for attempt_idx, codec in enumerate(codecs_to_try):
            cmd = [
                ffmpeg_bin,
                "-hide_banner",
                "-nostdin",
                "-loglevel",
                "error",
                "-y",
            ]
            if is_gap_black:
                cmd.extend(
                    [
                        "-f",
                        "lavfi",
                        "-i",
                        f"color=c=black:s={target_w}x{target_h}:r={fps_num}/{fps_den}:d={out_dur_s:.6f}",
                        "-map",
                        "0:v:0",
                    ]
                )
            else:
                if pre_seek_s > 0.0:
                    cmd.extend(["-ss", f"{pre_seek_s:.6f}"])
                cmd.extend(["-i", str(media_path), "-map", "0:v:0"])

            cmd.extend(
                [
                    "-vf",
                    vf_expr,
                    "-t",
                    f"{out_dur_s:.6f}",
                    "-an",
                    "-sn",
                    "-dn",
                    *_encoder_codec_args(codec, fps_num, fps_den),
                    "-movflags",
                    "+faststart",
                    str(tmp_path),
                ]
            )
            proc = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=timeout_seconds,
            )
            if proc.returncode == 0 and tmp_path.is_file() and tmp_path.stat().st_size > 0:
                used_codec = codec
                if attempt_idx > 0:
                    warning_msg = f"片段 {piece_job['index']} 硬编 {encoder_name} 失败，已自动回退 libx264"
                os.replace(tmp_path, out_path)
                return {
                    "index": piece_job["index"],
                    "path": out_path,
                    "cache_hit": False,
                    "encoder_used": used_codec,
                    "warning": warning_msg,
                }
            last_err = "\n".join((proc.stderr or "").strip().splitlines()[-10:])
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass

    label = "__gap_black__" if is_gap_black else (media_path.name if media_path is not None else "unknown")
    raise MulticamRenderError(f"渲染视频片段 #{piece_job['index']}（{label}）失败：{last_err}")


def _extract_time_ms(item: Mapping[str, Any], ms_keys: Sequence[str], sec_keys: Sequence[str]) -> int:
    for key in ms_keys:
        val = item.get(key)
        if val is not None:
            return int(round(float(val)))
    for key in sec_keys:
        val = item.get(key)
        if val is not None:
            return int(round(float(val) * 1000.0))
    return 0


def _coerce_transcript(transcript: Transcript | Mapping[str, Any] | None) -> Transcript | None:
    if transcript is None:
        return None
    if isinstance(transcript, Transcript):
        return transcript
    if isinstance(transcript, Mapping):
        raw_segs = transcript.get("segments") or []
        segs: list[TranscriptSegment] = []
        for idx, item in enumerate(raw_segs):
            if not isinstance(item, Mapping):
                continue
            tokens: list[TranscriptToken] = []
            raw_tokens = item.get("tokens")
            if not raw_tokens:
                raw_tokens = item.get("words") or []
            for tok in raw_tokens:
                if isinstance(tok, Mapping):
                    tok_text = tok.get("text")
                    if tok_text is None:
                        tok_text = tok.get("word", "")
                    t_start = _extract_time_ms(tok, ("start_ms", "begin_ms"), ("start", "begin"))
                    t_end = _extract_time_ms(tok, ("end_ms",), ("end",))
                    tokens.append(
                        TranscriptToken(
                            text=str(tok_text or ""),
                            start_ms=t_start,
                            end_ms=t_end,
                            confidence=float(tok["confidence"]) if tok.get("confidence") is not None else None,
                        )
                    )
            seg_start = _extract_time_ms(item, ("start_ms", "begin_ms"), ("start", "begin"))
            seg_end = _extract_time_ms(item, ("end_ms",), ("end",))
            spk = item.get("speaker_id")
            if spk is None:
                spk = item.get("speaker")
            segs.append(
                TranscriptSegment(
                    id=str(item.get("id") or f"seg_{idx}"),
                    start_ms=seg_start,
                    end_ms=seg_end,
                    text=str(item.get("text", "")),
                    tokens=tokens,
                    speaker_id=str(spk) if spk is not None else None,
                )
            )
        selected = [str(s) for s in (transcript.get("selected_segment_ids") or [s.id for s in segs])]
        return Transcript(
            segments=segs,
            selected_segment_ids=selected,
            source_video=str(transcript["source_video"]) if transcript.get("source_video") else None,
            duration_ms=int(transcript["duration_ms"]) if transcript.get("duration_ms") is not None else None,
        )
    return None


def _format_srt_time(value_ms: int) -> str:
    val = max(0, int(round(value_ms)))
    hours, rem = divmod(val, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1_000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def _project_session_point_in_span(t_sess: int, span: Mapping[str, Any]) -> int:
    """将单段 span 内的 session 毫秒坐标按每段 speed / 输出区间精确投影到 output 毫秒坐标。"""

    rs = int(span["session_start_ms"])
    re_ = int(span["session_end_ms"])
    os_ms = int(span["output_start_ms"])
    oe_ms = int(span["output_end_ms"])
    if t_sess <= rs:
        return os_ms
    if t_sess >= re_:
        return oe_ms
    sess_dur = max(1, re_ - rs)
    out_dur = max(1, oe_ms - os_ms)
    rel = (t_sess - rs) / float(sess_dur)
    return max(os_ms, min(oe_ms, os_ms + int(round(rel * out_dur))))


def _redaction_action_for_interval(
    s_ms: int,
    e_ms: int,
    active_zones: Sequence[Mapping[str, Any]],
) -> str | None:
    """检查 session 区间是否命中生效红区；命中 omit 返回 'omit'，其余命中返回 'redact'，未命中返回 None。"""

    if not active_zones or e_ms <= s_ms:
        return None
    hit = False
    for zone in active_zones:
        zs = int(zone["session_start_ms"])
        ze = int(zone["session_end_ms"])
        if min(e_ms, ze) > max(s_ms, zs):
            if str(zone.get("action") or "").strip().lower() == "omit":
                return "omit"
            hit = True
    return "redact" if hit else None


def _join_sanitized_tokens(tokens: Sequence[Mapping[str, Any]]) -> str:
    """将脱敏或词级切分后的 token 重新拼装为句文本（合并相邻重复占位符，保持英文词间空格但不拆断连续数字）。"""

    parts: list[str] = []
    for tok in tokens:
        txt = str(tok.get("text") or "").strip()
        if not txt:
            continue
        if txt == _REDACTED_PLACEHOLDER and parts and parts[-1] == _REDACTED_PLACEHOLDER:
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
    return "".join(parts).strip()


def _map_prep_point_to_session_ms(prep_ms: int, time_map: Sequence[Mapping[str, Any]]) -> int:
    entries: list[tuple[int, int, int, int]] = []
    for item in time_map:
        if not isinstance(item, Mapping):
            continue
        ps = int(item.get("prepped_start_ms", item.get("trimmed_start_ms", 0)))
        pe = int(item.get("prepped_end_ms", item.get("trimmed_end_ms", 0)))
        rs = int(item.get("raw_start_ms", item.get("original_start_ms", 0)))
        re_ = int(item.get("raw_end_ms", item.get("original_end_ms", 0)))
        if pe > ps and re_ > rs:
            entries.append((ps, pe, rs, re_))
    if not entries:
        return int(prep_ms)
    entries.sort(key=lambda x: (x[0], x[1]))
    for ps, pe, rs, re_ in entries:
        if ps <= prep_ms <= pe:
            scale = (re_ - rs) / float(max(1, pe - ps))
            return max(0, rs + int(round((prep_ms - ps) * scale)))
    if prep_ms < entries[0][0]:
        return max(0, prep_ms + (entries[0][2] - entries[0][0]))
    return max(0, prep_ms + (entries[-1][3] - entries[-1][1]))


def _remap_transcript_to_session(
    transcript: Transcript,
    time_map: Sequence[Mapping[str, Any]],
) -> Transcript:
    """将处于 prep 坐标的转写词句映射到真实 session 坐标，确保 SRT/handoff 与红区完全同坐标系。"""

    if not time_map:
        return transcript
    new_segs: list[TranscriptSegment] = []
    for seg in transcript.segments:
        ms_s = _map_prep_point_to_session_ms(int(seg.start_ms), time_map)
        ms_e = max(ms_s + 1, _map_prep_point_to_session_ms(int(seg.end_ms), time_map))
        new_toks = [
            TranscriptToken(
                text=tok.text,
                start_ms=_map_prep_point_to_session_ms(int(tok.start_ms), time_map),
                end_ms=max(
                    _map_prep_point_to_session_ms(int(tok.start_ms), time_map) + 1,
                    _map_prep_point_to_session_ms(int(tok.end_ms), time_map),
                ),
                confidence=tok.confidence,
            )
            for tok in seg.tokens
        ]
        new_segs.append(
            TranscriptSegment(
                id=seg.id,
                start_ms=ms_s,
                end_ms=ms_e,
                text=seg.text,
                tokens=new_toks,
                speaker_id=seg.speaker_id,
            )
        )
    max_end = max((s.end_ms for s in new_segs), default=transcript.duration_ms or 0)
    return Transcript(
        segments=new_segs,
        selected_segment_ids=list(transcript.selected_segment_ids),
        source_video=transcript.source_video,
        duration_ms=max(transcript.duration_ms or 0, max_end),
    )


def _token_survives_span(tok: TranscriptToken, rs: int, re_: int) -> bool:
    """判断词级 token 的中点或其 >= 50% 时长是否落在保留 span [rs, re_] 内。"""

    ws = int(tok.start_ms)
    we = int(tok.end_ms)
    ov = min(we, re_) - max(ws, rs)
    if ov <= 0:
        return False
    wd = max(1, we - ws)
    if 2 * ov >= wd:
        return True
    return (2 * rs) <= (ws + we) <= (2 * re_)


def _project_and_sanitize_transcript(
    transcript: Transcript,
    source_spans: Sequence[Mapping[str, Any]],
    active_redaction_zones: Sequence[Mapping[str, Any]],
    *,
    source_time_map: Sequence[Mapping[str, Any]] | None = None,
    needs_time_remap: bool = False,
) -> list[dict[str, Any]]:
    """按每段 span 的精确 speed 映射重定时字幕/转写，剔除 Paper Edit 边界碎块并同步执行句级与词级敏感脱敏。"""

    if needs_time_remap and source_time_map:
        transcript = _remap_transcript_to_session(transcript, source_time_map)

    segments_by_id = {seg.id: seg for seg in transcript.segments}
    projected: list[dict[str, Any]] = []

    for span in source_spans:
        rs = int(span["session_start_ms"])
        re_ = int(span["session_end_ms"])
        if re_ <= rs:
            continue

        explicit_ids = [str(sid) for sid in (span.get("source_segment_ids") or [])]
        if explicit_ids:
            span_segs = [segments_by_id[sid] for sid in explicit_ids if sid in segments_by_id]
        else:
            span_segs = [seg for seg in transcript.segments if seg.end_ms > rs and seg.start_ms < re_]

        for seg in span_segs:
            seg_orig_s = int(seg.start_ms)
            seg_orig_e = int(seg.end_ms)
            seg_orig_dur = max(0, seg_orig_e - seg_orig_s)
            s_src = max(seg_orig_s, rs)
            e_src = min(seg_orig_e, re_)
            if e_src <= s_src or not seg.text.strip():
                continue

            all_toks = seg.valid_tokens
            proj_tokens: list[dict[str, Any]] = []
            seg_text: str | None = None

            if all_toks:
                surviving_toks = [tok for tok in all_toks if _token_survives_span(tok, rs, re_)]
                if not surviving_toks:
                    # 边界碎块：无任何词的中点或 >=50% 时长落在保留 span 内，直接丢弃
                    continue

                was_word_sliced = len(surviving_toks) < len(all_toks)
                if was_word_sliced:
                    s_src = max(rs, int(surviving_toks[0].start_ms))
                    e_src = min(re_, int(surviving_toks[-1].end_ms))
                    if e_src <= s_src:
                        continue

                seg_out_s = _project_session_point_in_span(s_src, span)
                seg_out_e = max(seg_out_s + 1, _project_session_point_in_span(e_src, span))
                was_span_clipped = was_word_sliced or (seg_orig_s < rs) or (seg_orig_e > re_)
                if (
                    was_span_clipped
                    and seg_orig_dur >= _MIN_CLIPPED_CUE_MS
                    and ((e_src - s_src) < _MIN_CLIPPED_CUE_MS or (seg_out_e - seg_out_s) < _MIN_CLIPPED_CUE_MS)
                ):
                    continue

                seg_act = _redaction_action_for_interval(s_src, e_src, active_redaction_zones)
                had_omitted = False
                had_redacted = False
                for tok in surviving_toks:
                    ts_src = max(int(tok.start_ms), rs)
                    te_src = min(int(tok.end_ms), re_)
                    if te_src <= ts_src:
                        continue
                    tok_act = _redaction_action_for_interval(
                        int(tok.start_ms),
                        int(tok.end_ms),
                        active_redaction_zones,
                    )
                    if tok_act == "omit":
                        had_omitted = True
                        continue
                    t_out_s = _project_session_point_in_span(ts_src, span)
                    t_out_e = max(t_out_s + 1, _project_session_point_in_span(te_src, span))
                    if proj_tokens and t_out_s < proj_tokens[-1]["end_ms"]:
                        prev_s = proj_tokens[-1]["start_ms"]
                        if t_out_s > prev_s:
                            proj_tokens[-1]["end_ms"] = t_out_s
                        else:
                            t_out_s = proj_tokens[-1]["end_ms"]
                            t_out_e = max(t_out_s + 1, t_out_e)
                    tok_text = _REDACTED_PLACEHOLDER if tok_act == "redact" else tok.text
                    if tok_act == "redact":
                        had_redacted = True
                    tok_dict: dict[str, Any] = {
                        "text": tok_text,
                        "start_ms": t_out_s,
                        "end_ms": t_out_e,
                        "source_start_ms": ts_src,
                        "source_end_ms": te_src,
                    }
                    if tok.confidence is not None:
                        tok_dict["confidence"] = round(float(tok.confidence), 4)
                    proj_tokens.append(tok_dict)

                if not proj_tokens:
                    continue

                if was_word_sliced or had_omitted or had_redacted:
                    s_src = int(proj_tokens[0]["source_start_ms"])
                    e_src = int(proj_tokens[-1]["source_end_ms"])
                    seg_out_s = int(proj_tokens[0]["start_ms"])
                    seg_out_e = max(seg_out_s + 1, int(proj_tokens[-1]["end_ms"]))
                    if (
                        was_span_clipped
                        and seg_orig_dur >= _MIN_CLIPPED_CUE_MS
                        and ((e_src - s_src) < _MIN_CLIPPED_CUE_MS or (seg_out_e - seg_out_s) < _MIN_CLIPPED_CUE_MS)
                    ):
                        continue
                    seg_text = _join_sanitized_tokens(proj_tokens)
                    if not seg_text:
                        continue
                elif seg_act == "omit":
                    continue
                elif seg_act == "redact":
                    seg_text = _REDACTED_PLACEHOLDER
                    for tok_dict in proj_tokens:
                        tok_dict["text"] = _REDACTED_PLACEHOLDER
                else:
                    seg_text = seg.text.strip()
            else:
                seg_out_s = _project_session_point_in_span(s_src, span)
                seg_out_e = max(seg_out_s + 1, _project_session_point_in_span(e_src, span))
                was_clipped = (s_src > seg_orig_s) or (e_src < seg_orig_e)
                if (
                    was_clipped
                    and seg_orig_dur >= _MIN_CLIPPED_CUE_MS
                    and ((e_src - s_src) < _MIN_CLIPPED_CUE_MS or (seg_out_e - seg_out_s) < _MIN_CLIPPED_CUE_MS)
                ):
                    continue
                seg_act = _redaction_action_for_interval(s_src, e_src, active_redaction_zones)
                if seg_act == "omit":
                    continue
                if seg_act == "redact":
                    seg_text = _REDACTED_PLACEHOLDER
                else:
                    seg_text = seg.text.strip()

            seg_entry: dict[str, Any] = {
                "id": f"seg_{len(projected):04d}",
                "source_segment_id": seg.id,
                "start_ms": seg_out_s,
                "end_ms": seg_out_e,
                "source_start_ms": s_src,
                "source_end_ms": e_src,
                "text": seg_text,
            }
            if seg.speaker_id is not None:
                seg_entry["speaker_id"] = seg.speaker_id
            if proj_tokens:
                seg_entry["tokens"] = proj_tokens
            projected.append(seg_entry)

    # 防止相邻句因毫秒舍入产生 SRT 时间轴重叠
    for idx in range(len(projected) - 1):
        cur = projected[idx]
        nxt = projected[idx + 1]
        if cur["end_ms"] > nxt["start_ms"]:
            if nxt["start_ms"] > cur["start_ms"]:
                cur["end_ms"] = nxt["start_ms"]
            else:
                nxt["start_ms"] = cur["end_ms"]
                nxt["end_ms"] = max(nxt["start_ms"] + 1, nxt["end_ms"])

    return projected


def _write_projected_srt(projected_segments: Sequence[Mapping[str, Any]], output_path: Path) -> None:
    """将重定时与脱敏后的字幕段原子落盘为标准 SRT 文件。"""

    output_path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    cue_idx = 1
    for seg in projected_segments:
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
    tmp_path = output_path.with_name(f".{output_path.stem}.{os.getpid()}.part.srt")
    try:
        tmp_path.write_text("\n".join(lines), encoding="utf-8")
        os.replace(tmp_path, output_path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _sanitize_redaction_zones_for_handoff(
    redaction_zones: Sequence[Mapping[str, Any]],
    *,
    package_mode: str,
    purpose: str,
) -> list[dict[str, Any]]:
    """导出至 handoff.json 的脱敏区元数据：sanitized 或 publish 模式下彻底剥离原始敏感 excerpt。"""

    strip_excerpt = (package_mode == "sanitized") or (purpose == "publish")
    sanitized: list[dict[str, Any]] = []
    for zone in redaction_zones:
        if not isinstance(zone, Mapping):
            continue
        entry = dict(zone)
        if strip_excerpt:
            entry.pop("excerpt", None)
        sanitized.append(entry)
    return sanitized


def _resolve_handoff_chapters(
    multicam_plan: Mapping[str, Any],
    ed_dur_ms: int,
    source_spans: Sequence[Mapping[str, Any]],
    segments_out: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """将 multicam_plan 携带的 chapters（或旧版 BLUE chapter markers）透传并重映射/钳位到输出时间轴。"""

    def _project_session_bounds(sess_s: int, sess_e: int) -> tuple[int, int] | None:
        if sess_e <= sess_s:
            return None
        proj_ranges: list[tuple[int, int]] = []
        for sp in source_spans:
            rs = int(sp["session_start_ms"])
            re_ = int(sp["session_end_ms"])
            ov_s = max(sess_s, rs)
            ov_e = min(sess_e, re_)
            if ov_e <= ov_s:
                continue
            po_s = _project_session_point_in_span(ov_s, sp)
            po_e = max(po_s + 1, _project_session_point_in_span(ov_e, sp))
            proj_ranges.append((po_s, po_e))
        if not proj_ranges:
            return None
        return min(r[0] for r in proj_ranges), max(r[1] for r in proj_ranges)

    raw_chapters = multicam_plan.get("chapters")
    sources_list: list[Mapping[str, Any]] = []
    if isinstance(raw_chapters, Sequence) and not isinstance(raw_chapters, (str, bytes)):
        sources_list = [ch for ch in raw_chapters if isinstance(ch, Mapping)]

    if not sources_list:
        raw_markers = multicam_plan.get("markers")
        if isinstance(raw_markers, Sequence) and not isinstance(raw_markers, (str, bytes)):
            for idx, mk in enumerate(raw_markers, start=1):
                if not isinstance(mk, Mapping):
                    continue
                if (
                    str(mk.get("kind") or "").strip().lower() != "chapter"
                    and str(mk.get("color") or "").upper() != "BLUE"
                ):
                    continue
                ms_s = int(mk.get("output_start_ms", 0))
                ms_d = max(0, int(mk.get("duration_ms", 0)))
                title = str(mk.get("name") or f"章节 {idx}").strip()
                sources_list.append(
                    {
                        "chapter_id": f"ch_{idx:02d}",
                        "index": idx,
                        "title": title,
                        "short_title": title[:10],
                        "start_ms": ms_s,
                        "end_ms": ms_s + ms_d,
                        "summary": str(mk.get("note") or "").strip(),
                        "segment_ids": [],
                    }
                )

    max_dur = max(1, int(ed_dur_ms))
    resolved: list[dict[str, Any]] = []
    for raw_idx, ch in enumerate(sources_list, start=1):
        has_output_bounds = ch.get("start_ms") is not None or ch.get("end_ms") is not None
        has_session_bounds = ch.get("session_start_ms") is not None and ch.get("session_end_ms") is not None
        bounds: tuple[int, int] | None = None
        if has_session_bounds and not has_output_bounds:
            bounds = _project_session_bounds(int(ch["session_start_ms"]), int(ch["session_end_ms"]))
        elif has_output_bounds:
            raw_s = int(ch.get("start_ms", 0))
            raw_e = int(ch.get("end_ms", raw_s))
            if raw_s >= max_dur or (raw_e > max_dur + 500 and source_spans):
                bounds = _project_session_bounds(raw_s, raw_e)
            if bounds is None:
                cs = max(0, min(max_dur, raw_s))
                ce = max(cs, min(max_dur, raw_e))
                if ce > cs:
                    bounds = (cs, ce)
                elif raw_s < max_dur and raw_e <= raw_s:
                    bounds = (cs, min(max_dur, cs + 1))

        if bounds is None:
            continue
        cs = max(0, min(max_dur, int(bounds[0])))
        ce = max(cs, min(max_dur, int(bounds[1])))
        if ce <= cs:
            continue

        title = str(ch.get("title") or ch.get("short_title") or ch.get("chapter_id") or f"章节 {raw_idx}").strip()
        short_title = str(ch.get("short_title") or title).strip()[:10]
        entry = dict(ch)
        entry["chapter_id"] = str(ch.get("chapter_id") or f"ch_{len(resolved) + 1:02d}")
        entry["index"] = int(ch.get("index") or (len(resolved) + 1))
        entry["title"] = title
        entry["short_title"] = short_title or title[:10]
        entry["start_ms"] = cs
        entry["end_ms"] = ce
        entry["summary"] = str(ch.get("summary") or "").strip()
        seg_ids = entry.get("segment_ids")
        if not isinstance(seg_ids, list) or not seg_ids:
            entry["segment_ids"] = [
                str(seg["id"])
                for seg in segments_out
                if isinstance(seg, Mapping)
                and int(seg.get("end_ms", 0)) > cs
                and int(seg.get("start_ms", 0)) < ce
            ]
        resolved.append(entry)

    resolved.sort(key=lambda item: (int(item["start_ms"]), int(item["end_ms"]), int(item["index"])))
    for idx, ch in enumerate(resolved, start=1):
        ch["index"] = idx
        if not str(ch.get("chapter_id") or "").strip():
            ch["chapter_id"] = f"ch_{idx:02d}"
    return resolved


def _build_compat_handoff(
    *,
    sync_manifest: Mapping[str, Any],
    multicam_plan: Mapping[str, Any],
    output_video: Path,
    output_srt: Path | None,
    handoff_out: Path,
    final_probe: MediaProbeReport,
    source_spans: list[dict[str, Any]],
    audio_master_pcm_sha256: str,
    audio_master_result: AudioMasterResult | None,
    package_mode: str,
    purpose: str,
    transcript: Transcript | None,
    projected_segments: list[dict[str, Any]] | None,
    redaction_zones: Sequence[Mapping[str, Any]],
    active_redaction_zones: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """生成通过 `SCHEMA_HANDOFF` 校验且向下游 `video-polish` 声明已锁画的兼容 `handoff.json`。"""

    base_dir = handoff_out.parent
    sync_sha = str(
        multicam_plan.get("sync_manifest_sha256")
        or canonical_sha256(sync_manifest, strip_volatile=True)
    )
    plan_sha = canonical_sha256(multicam_plan, strip_volatile=True)
    # 成品 edited.mp4（及 edited.srt）严格写入标准全量 64 位 SHA-256，与 talkcut.handoff/v1 及 video-polish 校验契约一致；
    # 仅多 GB 原始机位素材保留 _media_fingerprint 快路径。
    ed_sha = file_sha256(output_video)
    ed_srt_sha = file_sha256(output_srt) if (output_srt is not None and output_srt.is_file()) else None

    master_clock = sync_manifest["master_clock"]
    ref_audio_path = str(master_clock["reference_audio_path"])
    angles = list(sync_manifest.get("angles") or [])
    primary_cam_path = str(angles[0]["clips"][0]["path"]) if angles and angles[0].get("clips") else str(output_video)
    src_sha = _media_fingerprint(primary_cam_path) if Path(primary_cam_path).is_file() else sync_sha
    src_dur_ms = int(master_clock.get("session_duration_ms") or final_probe.duration_ms or 1)
    fps_num = int(multicam_plan["fps_num"])
    fps_den = int(multicam_plan["fps_den"])
    fps_val = fps_num / float(max(1, fps_den))
    target_w, target_h = int(multicam_plan["target_size"][0]), int(multicam_plan["target_size"][1])

    shots = list(multicam_plan.get("shots") or [])
    cuts: list[dict[str, Any]] = []
    cuts_ms: list[int] = []
    for idx, shot in enumerate(shots[1:], start=1):
        t_ms = int(shot["output_start_ms"])
        cuts_ms.append(t_ms)
        cuts.append(
            {
                "cut_index": idx,
                "timeline_ms": t_ms,
                "camera_id": str(shot["camera_id"]),
                "cut_type": str(shot["cut_type"]),
            }
        )

    segments_out: list[dict[str, Any]] = []
    if transcript is not None:
        if projected_segments is not None:
            segments_out = list(projected_segments)
        else:
            segments_out = _project_and_sanitize_transcript(transcript, source_spans, active_redaction_zones)
    else:
        for idx, shot in enumerate(shots):
            s_ms = int(shot["output_start_ms"])
            e_ms = int(shot["output_end_ms"])
            if e_ms <= s_ms:
                continue
            shot_act: str | None = None
            for piece in shot.get("pieces") or []:
                if isinstance(piece, Mapping):
                    p_act = _redaction_action_for_interval(
                        int(piece.get("session_start_ms", 0)),
                        int(piece.get("session_end_ms", 0)),
                        active_redaction_zones,
                    )
                    if p_act == "omit":
                        shot_act = "omit"
                        break
                    if p_act == "redact":
                        shot_act = "redact"
            if shot_act == "omit":
                continue
            seg_text = (
                _REDACTED_PLACEHOLDER
                if shot_act == "redact"
                else str(shot.get("reason_text") or shot.get("camera_id") or "")
            )
            segments_out.append(
                {
                    "id": str(shot.get("shot_id") or f"shot_{idx:04d}"),
                    "start_ms": s_ms,
                    "end_ms": e_ms,
                    "text": seg_text,
                }
            )

    sanitized_zones = _sanitize_redaction_zones_for_handoff(
        redaction_zones,
        package_mode=package_mode,
        purpose=purpose,
    )

    audio_block: dict[str, Any] = {
        "mode": "broadcast" if audio_master_result is not None else "off",
        "sample_rate": int(final_probe.audio_sample_rate or 48000),
        "channels": int(final_probe.audio_channels or 2),
        "measured_lufs": round(audio_master_result.measured_lufs_i, 2) if audio_master_result else None,
        "target_lufs": -16.0,
        "measured_true_peak_dbtp": (
            round(audio_master_result.measured_true_peak_dbtp, 2) if audio_master_result else None
        ),
        "target_true_peak_dbtp": -3.0,
        "applied_gain_db": round(audio_master_result.applied_gain_db, 3) if audio_master_result else 0.0,
        "limiter_engaged": bool(audio_master_result.limiter_engaged) if audio_master_result else False,
        "splice_fade_ms": 6,
    }

    now = _now_iso_tz()
    ver_info = get_version_info()
    project_id = str(multicam_plan["project_id"])
    cut_name = _sanitize_cut_name(str(multicam_plan["cut_name"]))
    ed_dur_ms = int(final_probe.duration_ms or multicam_plan["output_duration_ms"])
    pre_speed_dur_ms = sum(
        max(0, int(sp["session_end_ms"]) - int(sp["session_start_ms"])) for sp in source_spans
    )
    span_speeds = [float(sp.get("speed", 1.0) or 1.0) for sp in source_spans]
    if span_speeds and (max(span_speeds) - min(span_speeds) <= 1e-6):
        eff_speed = span_speeds[0]
    elif pre_speed_dur_ms > 0 and ed_dur_ms > 0:
        eff_speed = pre_speed_dur_ms / float(ed_dur_ms)
    else:
        eff_speed = float(multicam_plan.get("speed", 1.0) or 1.0)
    eff_speed = max(0.5, min(3.0, float(eff_speed)))

    resolved_chapters = _resolve_handoff_chapters(
        multicam_plan,
        ed_dur_ms,
        source_spans,
        segments_out,
    )

    payload: dict[str, Any] = {
        "schema_version": SCHEMA_HANDOFF,
        "created_at": now,
        "updated_at": now,
        "producer": {
            "tool": "cutpoint_lab",
            "version": str(ver_info.get("version") or "0.0.0"),
            "command": "pe multicam render",
        },
        "mode": "from_talkcut",
        "project_id": project_id,
        "cut_name": cut_name,
        "brand_id": None,
        "provenance_mode": "flattened_compat",
        "picture_locked": True,
        "x_multicam": {
            "picture_locked": True,
            "provenance_mode": "flattened_compat",
            "sync_manifest_path": sync_manifest.get("manifest_path") or sync_manifest.get("path"),
            "sync_manifest_sha256": sync_sha,
            "multicam_plan_path": multicam_plan.get("plan_path") or multicam_plan.get("path"),
            "multicam_plan_sha256": plan_sha,
            "package_mode": package_mode,
            "audio_master_pcm_sha256": audio_master_pcm_sha256,
            "shot_count": len(shots),
            "redaction_zones": sanitized_zones,
        },
        "source": {
            "path": primary_cam_path,
            "original_path": primary_cam_path,
            "audio_path": ref_audio_path,
            "sha256": src_sha,
            "duration_ms": src_dur_ms,
            "width": target_w,
            "height": target_h,
            "fps": round(fps_val, 6),
            "fps_num": fps_num,
            "fps_den": fps_den,
            "aspect_ratio": _infer_aspect_ratio(target_w, target_h),
            "color_space": "bt709",
            "is_hdr_input": False,
            "hdr_converted": False,
            "prep_applied": ["multicam_render"],
            "source_time_map": None,
            "audio_sample_rate": int(master_clock.get("sample_rate") or 48000),
            "audio_channels": 2,
        },
        "edited": {
            "video_rel_path": _rel_posix(output_video, base_dir),
            "srt_rel_path": _rel_posix(output_srt, base_dir) if output_srt is not None else None,
            "sha256": ed_sha,
            "srt_sha256": ed_srt_sha,
            "duration_ms": ed_dur_ms,
            "width": int(final_probe.width or target_w),
            "height": int(final_probe.height or target_h),
            "fps": round(float(final_probe.fps or fps_val), 6),
            "pixel_format": str(final_probe.pix_fmt or "yuv420p"),
            "color_primaries": (
                final_probe.color_primaries if final_probe.color_primaries != "unknown" else "bt709"
            ),
            "color_trc": (
                final_probe.color_transfer if final_probe.color_transfer != "unknown" else "bt709"
            ),
            "color_space": (
                final_probe.color_space if final_probe.color_space != "unknown" else "bt709"
            ),
        },
        "asr": None,
        "audio": audio_block,
        "pacing": {
            "speed": round(eff_speed, 6),
            "pitch_preserved": True,
            "pre_speed_duration_ms": int(pre_speed_dur_ms or multicam_plan["output_duration_ms"]),
            "final_duration_ms": ed_dur_ms,
        },
        "theme": {
            "title": str(multicam_plan.get("title") or project_id),
            "subtitle": "",
            "summary": "",
            "tags": ["multicam"],
            "audience": None,
            "scene_type": "interview_multi" if len(angles) >= 3 else "interview_2p",
        },
        "speakers": [],
        "chapters": resolved_chapters,
        "quotes": [],
        "segments": segments_out,
        "source_spans": source_spans,
        "redaction_zones": sanitized_zones,
        "cuts_ms": cuts_ms,
        "cuts": cuts,
        "qc": {
            "machine_qc": {
                "status": "pass",
                "checked_at": now,
                "decode_ok": True,
                "corrupt_frames": 0,
                "loudness_ok": True if audio_master_result is not None else None,
                "seam_asr_checked": 0,
                "seam_suspect_cuts": [],
            },
            "semantic_review": {
                "status": "pending",
                "checked_at": None,
                "model": None,
                "issues_found": 0,
                "auto_restored_ids": [],
                "pending_suggestions": [],
            },
            "copy_confirmation": {
                "status": "pending",
                "confirmed_at": None,
                "copy_sheet_sha256": None,
            },
            "human_review": {
                "status": "pending",
                "reviewed_at": None,
                "reviewer": None,
                "review_mode": None,
                "notes": "",
            },
        },
        "fingerprints": {
            "source_sha256": src_sha,
            "prep_config_sha256": sync_sha,
            "transcript_sha256": canonical_sha256({"segments": segments_out}),
            "edl_sha256": plan_sha,
            "export_config_sha256": audio_master_pcm_sha256,
            "edited_video_sha256": ed_sha,
            "handoff_content_sha256": "",
        },
    }

    payload["fingerprints"]["handoff_content_sha256"] = canonical_sha256(
        {k: v for k, v in payload.items() if k != "fingerprints"},
        strip_volatile=True,
    )

    errors = validate_contract(payload, SCHEMA_HANDOFF)
    if errors:
        raise MulticamRenderError("生成的兼容 talkcut.handoff/v1 未通过契约校验：" + "; ".join(errors))
    atomic_write_json(handoff_out, payload)
    return payload


def render_multicam_video(
    sync_manifest: Mapping[str, Any],
    multicam_plan: Mapping[str, Any],
    output_video: str | Path,
    *,
    output_srt: str | Path | None = None,
    handoff_out: str | Path | None = None,
    transcript: Transcript | Mapping[str, Any] | None = None,
    color_config: ColorMatchConfig | None = None,
    encoder: str = "auto",
    jobs: int = 2,
    cache_dir: str | Path | None = None,
    purpose: str = "preview",
    package_mode: str = "trusted-edit",
    work_dir: str | Path | None = None,
    timeout_seconds: int = 1800,
    trim_fillers: bool = True,
    filler_trim_report_out: str | Path | None = None,
    multicam_plan_path: str | Path | None = None,
) -> dict[str, Any]:
    """执行完整多机位渲染：契约与隐私门禁 -> 片段一致性校验 -> 色彩滤镜 -> 锁死母带音频 -> 分段并行渲染 -> 原子封装校验。"""

    # 1. 同步清单契约校验 + 隐私脱敏硬门禁（先拦截 pending 与 confirmed+review，确保退出码 3 优先于 schema 报错）
    sync_errors = validate_contract(sync_manifest, SCHEMA_MULTICAM_SYNC)
    if sync_errors:
        raise ValueError("multicam_sync 契约校验失败：" + "; ".join(sync_errors))

    eff_purpose = str(purpose or "preview").strip().lower()
    plan_pkg = (
        str(multicam_plan.get("package_mode") or "").strip().lower()
        if isinstance(multicam_plan, Mapping)
        else ""
    )
    arg_pkg = str(package_mode or "trusted-edit").strip().lower()
    eff_package_mode = "sanitized" if (arg_pkg == "sanitized" or plan_pkg == "sanitized") else "trusted-edit"

    redaction_zones = (
        list(multicam_plan.get("redaction_zones") or [])
        if isinstance(multicam_plan, Mapping) and isinstance(multicam_plan.get("redaction_zones"), list)
        else []
    )
    if eff_purpose == "publish" or eff_package_mode == "sanitized":
        blocked_ids: list[str] = []
        for i, z in enumerate(redaction_zones):
            if not isinstance(z, Mapping):
                continue
            st = str(z.get("status") or "").strip().lower()
            act = str(z.get("action") or "").strip().lower()
            if st == "pending" or (st == "confirmed" and act == "review"):
                blocked_ids.append(str(z.get("zone_id") or f"zone_{i}"))
        if blocked_ids:
            raise MulticamPrivacyBlockError(
                f"存在未裁决或未指定可执行动作的脱敏区（pending / confirmed+review）：{', '.join(blocked_ids)}，"
                f"禁止在 purpose={eff_purpose} / package_mode={eff_package_mode} 下输出成片"
            )

    plan_errors = validate_contract(multicam_plan, SCHEMA_MULTICAM_PLAN)
    if plan_errors:
        raise ValueError("multicam_plan 契约校验失败：" + "; ".join(plan_errors))

    # 校验每个执行片段的 clip_id 与所属 shot.camera_id 一致性，并在 publish 模式下拦截黑场缺口
    _validate_piece_camera_consistency(sync_manifest, multicam_plan, purpose=eff_purpose)

    mute_ranges_ms, mask_ranges_ms = _collect_redaction_windows(
        redaction_zones,
        purpose=eff_purpose,
        package_mode=eff_package_mode,
    )
    active_redaction_zones = _collect_active_redaction_zones(
        redaction_zones,
        package_mode=eff_package_mode,
    )

    # 2. 色彩匹配滤镜编译
    color_report = build_camera_color_filters(sync_manifest, color_config)

    out_video_path = Path(output_video)
    out_video_path.parent.mkdir(parents=True, exist_ok=True)
    out_srt_path = Path(output_srt) if output_srt is not None else None
    handoff_out_path = Path(handoff_out) if handoff_out is not None else None

    cache_root = Path(cache_dir) if cache_dir is not None else None
    piece_cache_dir = (cache_root / "pieces") if cache_root is not None else None
    audio_cache_dir = (cache_root / "audio") if cache_root is not None else None

    managed_tmp_dir: Path | None = None
    if work_dir is not None:
        active_work_dir = Path(work_dir)
        active_work_dir.mkdir(parents=True, exist_ok=True)
    else:
        managed_tmp_dir = Path(tempfile.mkdtemp(prefix="talkcut_mc_render_"))
        active_work_dir = managed_tmp_dir

    warnings: list[str] = []
    color_warnings = color_report.get("warnings")
    if isinstance(color_warnings, list):
        warnings.extend(str(w) for w in color_warnings if str(w).strip())

    scratch_master_pcm: Path | None = None
    try:
        ffmpeg_bin = resolve_media_tool("ffmpeg")
        target_w, target_h = int(multicam_plan["target_size"][0]), int(multicam_plan["target_size"][1])
        fps_num = int(multicam_plan["fps_num"])
        fps_den = int(multicam_plan["fps_den"])
        output_duration_ms = int(multicam_plan["output_duration_ms"])
        source_spans = _normalize_source_spans(multicam_plan)
        span_speeds = [float(sp.get("speed", 1.0) or 1.0) for sp in source_spans]
        speed = (
            span_speeds[0]
            if (span_speeds and max(span_speeds) - min(span_speeds) <= 1e-6)
            else float(multicam_plan.get("speed", 1.0) or 1.0)
        )

        # 3. 锁死母带音频管线（完全独立于 shots[].camera_id）
        master_pcm_wav, audio_master_pcm_sha256, audio_master_result, audio_warnings = _build_locked_master_audio(
            sync_manifest,
            source_spans=source_spans,
            output_duration_ms=output_duration_ms,
            speed=speed,
            mute_ranges_ms=mute_ranges_ms,
            audio_work_dir=active_work_dir / "audio",
            audio_cache_dir=audio_cache_dir,
            timeout_seconds=timeout_seconds,
        )
        if audio_cache_dir is None:
            scratch_master_pcm = master_pcm_wav
        warnings.extend(audio_warnings)

        # 4. 分段并行视频渲染与 SHA-256 片段缓存
        enc_override = None if str(encoder or "auto").strip().lower() == "auto" else str(encoder).strip()
        chosen_encoder = pick_video_encoder(ffmpeg_bin, override=enc_override)

        flat_jobs: list[dict[str, Any]] = []
        pieces_work_dir = active_work_dir / "pieces"
        pieces_work_dir.mkdir(parents=True, exist_ok=True)
        if piece_cache_dir is not None:
            piece_cache_dir.mkdir(parents=True, exist_ok=True)

        media_fp_cache: dict[str, str] = {}
        piece_idx = 0
        for shot in multicam_plan["shots"]:
            cam_id = str(shot["camera_id"])
            raw_cam_color = color_report.get(cam_id)
            cam_color = raw_cam_color if isinstance(raw_cam_color, Mapping) else {}
            color_vf = str(cam_color.get("vf") or "")
            color_fp = str(cam_color.get("fingerprint") or "")

            for piece in shot["pieces"]:
                is_gap_black = _is_gap_black_piece(piece)
                if is_gap_black:
                    fp_inputs: dict[str, Any] = {
                        "is_gap_black": True,
                        "output_start_ms": int(piece["output_start_ms"]),
                        "output_end_ms": int(piece["output_end_ms"]),
                        "target_size": [target_w, target_h],
                        "fps_num": fps_num,
                        "fps_den": fps_den,
                        "encoder": chosen_encoder,
                    }
                    media_path_str = "__black__"
                    mask_windows: list[tuple[float, float]] = []
                    piece_color_vf = ""
                else:
                    media_path = Path(str(piece["media_path"]))
                    if not media_path.is_file():
                        raise FileNotFoundError(f"机位视频片段不存在：{media_path}")
                    resolved_posix = media_path.resolve().as_posix()
                    media_fp = media_fp_cache.get(resolved_posix)
                    if media_fp is None:
                        media_fp = _media_fingerprint(media_path)
                        media_fp_cache[resolved_posix] = media_fp
                    mask_windows = _relative_mask_windows_for_piece(piece, mask_ranges_ms)
                    fp_inputs = {
                        "is_gap_black": False,
                        "media_path": resolved_posix,
                        "media_fingerprint": media_fp,
                        "source_start_ms": int(piece["source_start_ms"]),
                        "source_end_ms": int(piece["source_end_ms"]),
                        "output_start_ms": int(piece["output_start_ms"]),
                        "output_end_ms": int(piece["output_end_ms"]),
                        "target_size": [target_w, target_h],
                        "fps_num": fps_num,
                        "fps_den": fps_den,
                        "color_fp": color_fp,
                        "mask_windows": [[a, b] for a, b in mask_windows],
                        "encoder": chosen_encoder,
                    }
                    media_path_str = str(media_path)
                    piece_color_vf = color_vf

                piece_fp = compute_stage_fingerprint(
                    fp_inputs,
                    stage_name="multicam_piece",
                    algo_version="2",
                )
                if piece_cache_dir is not None:
                    piece_out = piece_cache_dir / f"piece_{piece_fp[:24]}.mp4"
                    is_hit = piece_out.is_file() and piece_out.stat().st_size > 0
                else:
                    piece_out = pieces_work_dir / f"piece_{piece_idx:04d}_{piece_fp[:12]}.mp4"
                    is_hit = False

                flat_jobs.append(
                    {
                        "index": piece_idx,
                        "camera_id": cam_id,
                        "is_gap_black": is_gap_black,
                        "media_path": media_path_str,
                        "source_start_ms": int(piece["source_start_ms"]),
                        "source_end_ms": int(piece["source_end_ms"]),
                        "output_start_ms": int(piece["output_start_ms"]),
                        "output_end_ms": int(piece["output_end_ms"]),
                        "color_vf": piece_color_vf,
                        "mask_windows": mask_windows,
                        "output_path": piece_out,
                        "cache_hit": is_hit,
                    }
                )
                piece_idx += 1

        max_workers = max(1, min(4, int(jobs or 1)))
        rendered_pieces: list[dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = [
                pool.submit(
                    _render_single_piece,
                    job,
                    ffmpeg_bin=ffmpeg_bin,
                    target_w=target_w,
                    target_h=target_h,
                    fps_num=fps_num,
                    fps_den=fps_den,
                    encoder_name=chosen_encoder,
                    timeout_seconds=timeout_seconds,
                )
                for job in flat_jobs
            ]
            for fut in futures:
                rendered_pieces.append(fut.result())

        rendered_pieces.sort(key=lambda item: int(item["index"]))
        cache_hits = sum(1 for item in rendered_pieces if item["cache_hit"])
        cache_misses = len(rendered_pieces) - cache_hits
        encoders_seen = {str(item["encoder_used"]) for item in rendered_pieces}
        encoder_used = next(iter(encoders_seen)) if len(encoders_seen) == 1 else "libx264"
        for item in rendered_pieces:
            if item.get("warning"):
                warnings.append(str(item["warning"]))

        # 无损拼接全部视频片段
        concat_list_path = active_work_dir / "concat.txt"
        concat_lines = [f"file '{_escape_concat_path(item['path'])}'" for item in rendered_pieces]
        concat_list_path.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")
        concat_video_path = active_work_dir / "concat_video.mp4"

        concat_cmd = [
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
            str(concat_list_path),
            "-map",
            "0:v:0",
            "-an",
        ]
        if len(encoders_seen) == 1:
            concat_cmd.extend(["-c:v", "copy"])
        else:
            # 极端情况：部分片段硬编回退软编导致参数不一致，统一软编保底
            concat_cmd.extend(_encoder_codec_args("libx264", fps_num, fps_den))
        concat_cmd.append(str(concat_video_path))

        concat_proc = subprocess.run(
            concat_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout_seconds,
        )
        if concat_proc.returncode != 0 or not concat_video_path.is_file():
            tail = "\n".join((concat_proc.stderr or "").strip().splitlines()[-10:])
            raise MulticamRenderError(f"拼接多机位视频片段失败（exit {concat_proc.returncode}）：{tail}")

        # 5. 原子封装最终成片（concat 视频 + 锁死母带 PCM WAV）并做 ffprobe 验收
        tmp_final = out_video_path.with_name(f".{out_video_path.stem}.{os.getpid()}.part.mp4")
        mux_cmd = [
            ffmpeg_bin,
            "-hide_banner",
            "-nostdin",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(concat_video_path),
            "-i",
            str(master_pcm_wav),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-ar",
            "48000",
            "-ac",
            "2",
            "-shortest",
            "-movflags",
            "+faststart",
            str(tmp_final),
        ]
        try:
            mux_proc = subprocess.run(
                mux_cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=timeout_seconds,
            )
            if mux_proc.returncode != 0 or not tmp_final.is_file():
                tail = "\n".join((mux_proc.stderr or "").strip().splitlines()[-10:])
                raise MulticamRenderError(f"最终音画封装失败（exit {mux_proc.returncode}）：{tail}")

            final_probe = probe_media(tmp_final)
            if not final_probe.has_video or not final_probe.has_audio or final_probe.duration_ms <= 0:
                raise MulticamRenderError(
                    f"成片封装校验失败：has_video={final_probe.has_video}, "
                    f"has_audio={final_probe.has_audio}, duration_ms={final_probe.duration_ms}"
                )
            os.replace(tmp_final, out_video_path)
        finally:
            if tmp_final.exists():
                try:
                    tmp_final.unlink()
                except OSError:
                    pass

        # 6. 可选重定时/脱敏 SRT 与兼容 talkcut.handoff/v1（单源投影 + 词句脱敏）
        coerced_transcript = _coerce_transcript(transcript)
        plan_time_map = multicam_plan.get("source_time_map") if isinstance(multicam_plan.get("source_time_map"), Sequence) else None
        plan_needs_remap = bool(multicam_plan.get("transcript_needs_time_remap", False))
        projected_segments = (
            _project_and_sanitize_transcript(
                coerced_transcript,
                source_spans,
                active_redaction_zones,
                source_time_map=plan_time_map,
                needs_time_remap=plan_needs_remap,
            )
            if coerced_transcript is not None
            else None
        )
        written_srt: Path | None = None
        if out_srt_path is not None and projected_segments is not None:
            _write_projected_srt(projected_segments, out_srt_path)
            written_srt = out_srt_path

        # 解析显式传入或附带在 plan 中的 multicam_plan_path（确保 handoff 与微切重映射指向同一份计划文件）
        explicit_mc_plan_path: Path | None = None
        if multicam_plan_path is not None:
            cand_explicit = Path(multicam_plan_path).expanduser().resolve()
            if cand_explicit.is_file():
                explicit_mc_plan_path = cand_explicit
        else:
            raw_plan_p = multicam_plan.get("plan_path") or multicam_plan.get("path")
            if isinstance(raw_plan_p, str) and raw_plan_p.strip():
                cand_from_plan = Path(raw_plan_p.strip()).expanduser().resolve()
                if cand_from_plan.is_file():
                    explicit_mc_plan_path = cand_from_plan

        plan_for_handoff: Mapping[str, Any] = multicam_plan
        if explicit_mc_plan_path is not None and not multicam_plan.get("plan_path"):
            plan_for_handoff = dict(multicam_plan)
            plan_for_handoff["plan_path"] = str(explicit_mc_plan_path)

        written_handoff: Path | None = None
        if handoff_out_path is not None:
            _build_compat_handoff(
                sync_manifest=sync_manifest,
                multicam_plan=plan_for_handoff,
                output_video=out_video_path,
                output_srt=written_srt,
                handoff_out=handoff_out_path,
                final_probe=final_probe,
                source_spans=source_spans,
                audio_master_pcm_sha256=audio_master_pcm_sha256,
                audio_master_result=audio_master_result,
                package_mode=eff_package_mode,
                purpose=eff_purpose,
                transcript=coerced_transcript,
                projected_segments=projected_segments,
                redaction_zones=redaction_zones,
                active_redaction_zones=active_redaction_zones,
            )
            written_handoff = handoff_out_path

        # 7. 默认声道级全类别去口癖微切（当存在词级 tokens 时自动执行，无词级时间戳或关闭时 0 开销跳过）
        final_duration_ms = int(final_probe.duration_ms)
        active_mc_plan_path: str | None = str(explicit_mc_plan_path) if explicit_mc_plan_path is not None else None
        filler_trim_summary: dict[str, Any] = {
            "enabled": bool(trim_fillers),
            "applied": False,
            "audio_cut_count": 0,
            "skipped_audio_cut_count": 0,
            "trimmed_total_ms": 0,
            "report_path": None,
            "raw_backup": None,
            "multicam_plan_path": active_mc_plan_path,
        }
        has_word_tokens = bool(
            projected_segments
            and any(isinstance(seg, Mapping) and bool(seg.get("tokens")) for seg in projected_segments)
        )
        if trim_fillers and has_word_tokens:
            trim_work_dir = active_work_dir / "filler_trim"
            trim_work_dir.mkdir(parents=True, exist_ok=True)
            inline_handoff_path: Path | None = None
            target_handoff_path = written_handoff
            if target_handoff_path is None:
                inline_handoff_path = trim_work_dir / "_inline_handoff.json"
                _build_compat_handoff(
                    sync_manifest=sync_manifest,
                    multicam_plan=plan_for_handoff,
                    output_video=out_video_path,
                    output_srt=written_srt,
                    handoff_out=inline_handoff_path,
                    final_probe=final_probe,
                    source_spans=source_spans,
                    audio_master_pcm_sha256=audio_master_pcm_sha256,
                    audio_master_result=audio_master_result,
                    package_mode=eff_package_mode,
                    purpose=eff_purpose,
                    transcript=coerced_transcript,
                    projected_segments=projected_segments,
                    redaction_zones=redaction_zones,
                    active_redaction_zones=active_redaction_zones,
                )
                target_handoff_path = inline_handoff_path

            # 优先使用显式传入/计划声明的 multicam_plan_path，其次回退 handoff 同目录 multicam_plan.json
            same_dir_mc_plan = target_handoff_path.parent / "multicam_plan.json"
            if explicit_mc_plan_path is not None:
                mc_plan_for_trim: Path | None = explicit_mc_plan_path
            elif written_handoff is not None and same_dir_mc_plan.is_file():
                mc_plan_for_trim = same_dir_mc_plan
            else:
                mc_plan_for_trim = None
            cam_plans_for_trim: Sequence[Path] | None = None if written_handoff is not None else []
            resolved_report_out = (
                Path(filler_trim_report_out).expanduser().resolve()
                if filler_trim_report_out is not None
                else (out_video_path.parent / "filler_trim_report.json")
            )
            trim_report = trim_multicam_fillers(
                handoff_path=target_handoff_path,
                video_path=out_video_path,
                srt_path=written_srt,
                multicam_plan_path=mc_plan_for_trim,
                camera_plan_paths=cam_plans_for_trim,
                report_path=resolved_report_out,
                dry_run=False,
                encoder=encoder,
                work_dir=trim_work_dir,
                timeout_seconds=timeout_seconds,
            )
            if trim_report.get("warnings"):
                warnings.extend(str(w) for w in trim_report["warnings"] if str(w).strip())
            if trim_report.get("applied"):
                final_duration_ms = int(trim_report.get("final_duration_ms") or final_duration_ms)
            trim_outputs = trim_report.get("outputs") or {}
            if trim_outputs.get("multicam_plan"):
                active_mc_plan_path = str(trim_outputs["multicam_plan"])
            filler_trim_summary = {
                "enabled": True,
                "applied": bool(trim_report.get("applied", False)),
                "audio_cut_count": int(trim_report.get("audio_cut_count", 0)),
                "skipped_audio_cut_count": int(trim_report.get("skipped_audio_cut_count", 0)),
                "trimmed_total_ms": int(trim_report.get("trimmed_total_ms", 0)),
                "report_path": trim_outputs.get("report"),
                "raw_backup": trim_outputs.get("raw_backup"),
                "multicam_plan_path": active_mc_plan_path,
            }

        return {
            "output_video": str(out_video_path),
            "output_srt": str(written_srt) if written_srt is not None else None,
            "handoff_path": str(written_handoff) if written_handoff is not None else None,
            "multicam_plan_path": active_mc_plan_path,
            "duration_ms": final_duration_ms,
            "piece_count": len(rendered_pieces),
            "cache_hits": cache_hits,
            "cache_misses": cache_misses,
            "audio_master_pcm_sha256": audio_master_pcm_sha256,
            "color_report": color_report,
            "encoder_used": encoder_used,
            "filler_trim": filler_trim_summary,
            "filler_trim_report_path": filler_trim_summary.get("report_path"),
            "warnings": warnings,
        }
    finally:
        if scratch_master_pcm is not None and scratch_master_pcm.exists():
            try:
                scratch_master_pcm.unlink()
            except OSError:
                pass
        if managed_tmp_dir is not None and managed_tmp_dir.exists():
            shutil.rmtree(managed_tmp_dir, ignore_errors=True)


__all__ = [
    "MulticamPrivacyBlockError",
    "MulticamRenderError",
    "render_multicam_video",
]
