"""纯 stdlib Freesound CC0 可选补充检索器 + `-48dB` 尾音衰减测算 + 本地缓存。

硬原则：
- 零第三方依赖（仅 Python stdlib + 可选 ffmpeg 音频解码）。
- 无 FREESOUND_API_KEY 或离线 / 网络异常时，**优雅返回空结果不报错**，绝不阻断离线主链路。
- 仅检索并接受 CC0-1.0（Public Domain）素材，自动缓存至 `~/.talkcut/cache/sfx/`。
"""

from __future__ import annotations

import array
import hashlib
import json
import math
import os
import shutil
import subprocess
import urllib.error
import urllib.parse
import urllib.request
import wave
from pathlib import Path
from typing import Any

DEFAULT_SFX_CACHE_DIR = Path.home() / ".talkcut" / "cache" / "sfx"
FREESOUND_API_SEARCH_URL = "https://freesound.org/apiv2/search/text/"
CC0_LICENSE_URL_MARKER = "creativecommons.org/publicdomain/zero/1.0"


def _read_pcm_stereo_48k(audio_path: Path) -> tuple[list[float], list[float], int]:
    """读取音频为 48kHz 立体声浮点样本。优先直接读 16-bit WAV，其余格式走 ffmpeg 管道。"""
    if audio_path.suffix.lower() == ".wav":
        try:
            with wave.open(str(audio_path), "rb") as wf:
                sr = wf.getframerate()
                ch = wf.getnchannels()
                sw = wf.getsampwidth()
                if sw == 2 and ch in (1, 2):
                    raw = wf.readframes(wf.getnframes())
                    pcm = array.array("h")
                    pcm.frombytes(raw)
                    if ch == 1:
                        mono = [s / 32768.0 for s in pcm]
                        return mono, list(mono), sr
                    left = [pcm[i] / 32768.0 for i in range(0, len(pcm), 2)]
                    right = [pcm[i + 1] / 32768.0 for i in range(0, len(pcm), 2)]
                    return left, right, sr
        except wave.Error:
            pass

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("未找到 ffmpeg，无法解码非 16-bit WAV 音频")

    proc = subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-i",
            str(audio_path),
            "-ar",
            "48000",
            "-ac",
            "2",
            "-f",
            "f32le",
            "pipe:1",
        ],
        capture_output=True,
        check=True,
    )
    floats = array.array("f")
    floats.frombytes(proc.stdout)
    left = [floats[i] for i in range(0, len(floats), 2)]
    right = [floats[i + 1] for i in range(0, len(floats), 2)]
    return left, right, 48000


def measure_tail_decay(
    audio_path: str | Path,
    *,
    threshold_db: float = -48.0,
    window_ms: int = 10,
) -> dict[str, Any]:
    """按 10ms RMS 窗口测算音频主峰 `t_hit_ms` 与 `-48dB` 有效尾音 `effective_tail_ms`。"""
    path = Path(audio_path)
    left, right, sr = _read_pcm_stereo_48k(path)
    n = len(left)
    duration_ms = round(n * 1000.0 / max(1, sr))
    if n == 0:
        return {
            "duration_ms": 0,
            "t_hit_ms": 0,
            "active_start_ms": 0,
            "active_end_ms": 0,
            "effective_tail_ms": 0,
            "sample_peak_dbfs": -96.0,
            "rms_dbfs": -96.0,
            "threshold_db": threshold_db,
        }

    win = max(1, int(sr * window_ms / 1000.0))
    rms_windows: list[float] = []
    peak_abs = 0.0
    sq_sum = 0.0

    for start in range(0, n, win):
        end = min(n, start + win)
        w_sq = 0.0
        for i in range(start, end):
            a = left[i]
            b = right[i]
            pa = max(abs(a), abs(b))
            if pa > peak_abs:
                peak_abs = pa
            sq_sum += 0.5 * (a * a + b * b)
            m = 0.5 * (a + b)
            w_sq += m * m
        rms_windows.append(math.sqrt(w_sq / max(1, end - start)))

    total_rms = math.sqrt(sq_sum / max(1, n))
    peak_dbfs = 20.0 * math.log10(max(1e-9, peak_abs))
    rms_dbfs = 20.0 * math.log10(max(1e-9, total_rms))

    max_win_rms = max(rms_windows, default=0.0)
    hit_idx = rms_windows.index(max_win_rms) if rms_windows else 0
    t_hit_ms = min(duration_ms, hit_idx * window_ms + window_ms // 2)

    start_thresh = max_win_rms * 0.01  # -40dB 裁头阈值
    tail_thresh = max_win_rms * (10.0 ** (threshold_db / 20.0))  # 默认 -48dB 尾音衰减阈值

    active_start_idx = 0
    for idx, val in enumerate(rms_windows):
        if val >= start_thresh:
            active_start_idx = idx
            break

    active_end_idx = len(rms_windows) - 1
    for idx in range(len(rms_windows) - 1, -1, -1):
        if rms_windows[idx] >= tail_thresh:
            active_end_idx = idx
            break

    active_start_ms = active_start_idx * window_ms
    active_end_ms = min(duration_ms, (active_end_idx + 1) * window_ms)
    effective_tail_ms = max(0, active_end_ms - t_hit_ms)

    return {
        "duration_ms": duration_ms,
        "t_hit_ms": t_hit_ms,
        "active_start_ms": active_start_ms,
        "active_end_ms": active_end_ms,
        "effective_tail_ms": effective_tail_ms,
        "sample_peak_dbfs": round(peak_dbfs, 2),
        "rms_dbfs": round(rms_dbfs, 2),
        "threshold_db": threshold_db,
    }


def search_freesound_cc0(
    query: str,
    *,
    api_key: str | None = None,
    limit: int = 5,
    max_duration_sec: float = 4.0,
    timeout_sec: float = 8.0,
) -> list[dict[str, Any]]:
    """通过 Freesound API v2 检索 CC0 拟音素材。无 Key 或离线时优雅返回空列表。"""
    cleaned = (query or "").strip()
    if not cleaned:
        return []

    token = (api_key or os.environ.get("FREESOUND_API_KEY") or "").strip()
    if not token:
        return []

    params = urllib.parse.urlencode(
        {
            "query": cleaned,
            "filter": f'license:"Creative Commons 0" duration:[0.05 TO {max_duration_sec:.2f}]',
            "fields": "id,name,duration,license,previews,username,url",
            "page_size": max(1, min(15, int(limit))),
            "token": token,
        }
    )
    url = f"{FREESOUND_API_SEARCH_URL}?{params}"
    req = urllib.request.Request(url, headers={"User-Agent": "talkcut-sfx-engine/1.0"})

    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            if resp.status != 200:
                return []
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, json.JSONDecodeError):
        return []

    results: list[dict[str, Any]] = []
    for item in data.get("results", []):
        if not isinstance(item, dict):
            continue
        lic = str(item.get("license") or "")
        if CC0_LICENSE_URL_MARKER not in lic and "Creative Commons 0" not in lic:
            continue
        previews = item.get("previews") if isinstance(item.get("previews"), dict) else {}
        preview_url = previews.get("preview-hq-mp3") or previews.get("preview-lq-mp3")
        if not preview_url:
            continue
        results.append(
            {
                "id": str(item.get("id", "")),
                "name": str(item.get("name", "")),
                "duration_sec": float(item.get("duration", 0.0)),
                "license": "CC0-1.0",
                "username": str(item.get("username", "")),
                "url": str(item.get("url", "")),
                "preview_url": str(preview_url),
            }
        )
    return results


def download_and_cache_sfx(
    preview_url: str,
    *,
    freesound_id: str,
    cache_dir: str | Path | None = None,
    timeout_sec: float = 15.0,
) -> dict[str, Any] | None:
    """下载 CC0 音效并转换为 48kHz 立体声 WAV 缓存至 ~/.talkcut/cache/sfx/，附 -48dB 尾音测算。

    网络异常或下载失败时优雅返回 None，不抛出阻断主流程。
    """
    if not preview_url:
        return None

    target_dir = Path(cache_dir).expanduser() if cache_dir is not None else DEFAULT_SFX_CACHE_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    url_hash = hashlib.sha256(preview_url.encode("utf-8")).hexdigest()[:8]
    safe_id = "".join(c for c in str(freesound_id) if c.isalnum() or c in ("_", "-")) or "item"
    cached_wav = target_dir / f"fs_{safe_id}_{url_hash}.wav"
    meta_path = cached_wav.with_suffix(".json")

    if cached_wav.is_file() and meta_path.is_file():
        try:
            return json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pass

    req = urllib.request.Request(preview_url, headers={"User-Agent": "talkcut-sfx-engine/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            raw_audio = resp.read()
    except (urllib.error.URLError, TimeoutError, OSError):
        return None

    tmp_in = target_dir / f".tmp_{safe_id}_{url_hash}.bin"
    tmp_wav = target_dir / f".tmp_{safe_id}_{url_hash}.wav"
    try:
        tmp_in.write_bytes(raw_audio)
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            return None
        subprocess.run(
            [
                ffmpeg,
                "-y",
                "-v",
                "error",
                "-i",
                str(tmp_in),
                "-ar",
                "48000",
                "-ac",
                "2",
                "-c:a",
                "pcm_s16le",
                str(tmp_wav),
            ],
            check=True,
            capture_output=True,
        )
        os.replace(tmp_wav, cached_wav)
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        for p in (tmp_in, tmp_wav):
            if p.exists():
                try:
                    p.unlink()
                except OSError:
                    pass

    metrics = measure_tail_decay(cached_wav, threshold_db=-48.0)
    sha256 = hashlib.sha256(cached_wav.read_bytes()).hexdigest()
    record = {
        "origin": "freesound_cc0",
        "asset_id": f"fs_{safe_id}_{url_hash}",
        "local_path": str(cached_wav),
        "sha256": sha256,
        "license": "CC0-1.0",
        "source_url": preview_url,
        **metrics,
    }
    meta_path.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return record
