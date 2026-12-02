from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import struct
import subprocess
import tempfile
import time
from typing import Any

from ..contracts import atomic_write_json, file_sha256, read_json


DEFAULT_LIBRARY_DIR = Path.home() / ".talkcut" / "broll-library"

VIDEO_EXTENSIONS: frozenset[str] = frozenset({".mp4", ".mov", ".m4v", ".mkv", ".webm"})
IMAGE_EXTENSIONS: frozenset[str] = frozenset({".jpg", ".jpeg", ".png", ".webp"})
ALLOWED_MEDIA_EXTENSIONS: frozenset[str] = VIDEO_EXTENSIONS | IMAGE_EXTENSIONS

MIN_VIDEO_DURATION_MS = 800

VALID_SHOT_TYPES: frozenset[str] = frozenset({"closeup", "medium", "wide", "aerial", "screen", "macro"})
VALID_CAMERA_MOTIONS: frozenset[str] = frozenset({"static", "pan", "tilt", "dolly", "handheld", "drone"})
VALID_COLOR_TONES: frozenset[str] = frozenset({"warm", "cool", "neutral", "cool_dark", "warm_dark", "bright"})
VALID_MOODS: frozenset[str] = frozenset(
    {"calm", "energetic", "tech", "cinematic", "corporate", "warm_life", "dramatic", "minimal"}
)

_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_EN_WORD_RE = re.compile(r"[a-zA-Z0-9]+")
_CAMEL_SPLIT_RE = re.compile(r"([a-z0-9])([A-Z])")
_HDR_TRANSFERS: frozenset[str] = frozenset({"arib-std-b67", "smpte2084", "smpte428"})

_SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS mounts (
    mount_id        TEXT PRIMARY KEY,
    root_path       TEXT NOT NULL,
    readonly        INTEGER NOT NULL DEFAULT 0,
    last_synced_at  TEXT,
    manifest_mtime  REAL
);

CREATE TABLE IF NOT EXISTS assets (
    sha256                TEXT PRIMARY KEY,
    media_type            TEXT NOT NULL CHECK (media_type IN ('video', 'image')),
    source_type           TEXT NOT NULL,
    width                 INTEGER NOT NULL,
    height                INTEGER NOT NULL,
    aspect_ratio          REAL NOT NULL,
    orientation           TEXT NOT NULL CHECK (orientation IN ('portrait', 'landscape', 'square')),
    fps                   REAL,
    duration_ms           INTEGER NOT NULL DEFAULT 0,
    codec                 TEXT,
    has_audio             INTEGER NOT NULL DEFAULT 0,
    needs_tonemap         INTEGER NOT NULL DEFAULT 0,
    thumb_strip_rel       TEXT,
    desc_zh               TEXT NOT NULL DEFAULT '',
    desc_en               TEXT NOT NULL DEFAULT '',
    tags_zh_json          TEXT NOT NULL DEFAULT '[]',
    tags_en_json          TEXT NOT NULL DEFAULT '[]',
    shot_type             TEXT,
    camera_motion         TEXT,
    has_frontal_face      INTEGER NOT NULL DEFAULT 0,
    face_count            INTEGER NOT NULL DEFAULT 0,
    has_text_or_watermark INTEGER NOT NULL DEFAULT 0,
    dominant_colors_json  TEXT NOT NULL DEFAULT '[]',
    color_tone            TEXT,
    mood_json             TEXT NOT NULL DEFAULT '[]',
    quality_score         REAL NOT NULL DEFAULT 3.0,
    tag_status            TEXT NOT NULL DEFAULT 'pending',
    attribution_json      TEXT,
    user_notes            TEXT NOT NULL DEFAULT '',
    use_count             INTEGER NOT NULL DEFAULT 0,
    last_used_at          TEXT,
    created_at            TEXT NOT NULL,
    updated_at            TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS asset_paths (
    sha256      TEXT NOT NULL REFERENCES assets(sha256) ON DELETE CASCADE,
    mount_id    TEXT NOT NULL REFERENCES mounts(mount_id) ON DELETE CASCADE,
    rel_path    TEXT NOT NULL,
    file_size   INTEGER NOT NULL,
    mtime_ns    INTEGER NOT NULL,
    PRIMARY KEY (mount_id, rel_path)
);

CREATE INDEX IF NOT EXISTS idx_asset_paths_sha ON asset_paths(sha256);

CREATE TABLE IF NOT EXISTS asset_segments (
    segment_id                TEXT PRIMARY KEY,
    asset_sha256              TEXT NOT NULL REFERENCES assets(sha256) ON DELETE CASCADE,
    start_ms                  INTEGER NOT NULL CHECK (start_ms >= 0),
    end_ms                    INTEGER NOT NULL CHECK (end_ms > start_ms),
    scene_type                TEXT NOT NULL CHECK (scene_type IN ('static_same_shot', 'multi_scene_progression')),
    reusable_as_distinct_shot INTEGER NOT NULL CHECK (reusable_as_distinct_shot IN (0, 1)),
    visual_summary_zh         TEXT NOT NULL,
    tags_zh_json              TEXT NOT NULL,
    tagged_at                 TEXT NOT NULL,
    tag_model                 TEXT NOT NULL,
    UNIQUE (asset_sha256, start_ms)
);

CREATE TABLE IF NOT EXISTS usage_history (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    sha256      TEXT NOT NULL REFERENCES assets(sha256) ON DELETE CASCADE,
    project_id  TEXT NOT NULL,
    slot_id     TEXT NOT NULL,
    used_at     TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_usage_project ON usage_history(project_id, sha256);

CREATE VIRTUAL TABLE IF NOT EXISTS assets_fts USING fts5(
    sha256 UNINDEXED,
    zh_tokens,
    en_tokens,
    user_notes,
    tokenize = 'unicode61 remove_diacritics 2'
);

CREATE TABLE IF NOT EXISTS api_cache (
    cache_key   TEXT PRIMARY KEY,
    provider    TEXT NOT NULL,
    payload     TEXT NOT NULL,
    fetched_at  INTEGER NOT NULL,
    ttl_seconds INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS rate_limit_state (
    provider        TEXT PRIMARY KEY,
    remaining       INTEGER,
    reset_epoch     INTEGER,
    circuit_until   INTEGER DEFAULT 0
);
"""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def resolve_library_dir(library_dir: str | Path | None = None) -> Path:
    """解析私房空镜库根目录（参数 > TALKCUT_BROLL_LIB > ~/.talkcut/broll-library）。"""

    if library_dir is not None:
        return Path(library_dir).expanduser().resolve()
    env_dir = os.environ.get("TALKCUT_BROLL_LIB")
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    return DEFAULT_LIBRARY_DIR


# ============ 中文 2-gram + 英文双列 FTS5 预处理 ============


def _stem_en_token(word: str) -> str:
    w = word.lower()
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) > 4 and w.endswith("ing"):
        return w[:-3]
    if len(w) > 3 and w.endswith("es") and not w.endswith(("ses", "xes", "zes")):
        return w[:-1]
    if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        return w[:-1]
    return w


def tokenize_zh_for_fts(text: str, tags: Sequence[str] = ()) -> str:
    """生成零依赖中文 2-gram + 完整标签空格串，写入 SQLite FTS5 zh_tokens 列。"""

    tokens: list[str] = []
    seen: set[str] = set()

    def _add(tok: str) -> None:
        cleaned = tok.strip().lower()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            tokens.append(cleaned)

    chunks = [str(text or "")] + [str(t or "") for t in tags]
    for raw in chunks:
        if not raw:
            continue
        # 保留完整标签短语（适合精确命中）
        stripped = raw.strip()
        if stripped and len(stripped) <= 12 and " " not in stripped:
            _add(stripped)
        for run in _CJK_RUN_RE.findall(raw):
            if len(run) <= 4:
                _add(run)
            if len(run) == 1:
                _add(run)
            else:
                for i in range(len(run) - 1):
                    _add(run[i : i + 2])
        for en in _EN_WORD_RE.findall(raw):
            _add(en)
    return " ".join(tokens)


def tokenize_en_for_fts(text: str, tags: Sequence[str] = ()) -> str:
    """生成英文小写词项 + 轻量词干串联，写入 SQLite FTS5 en_tokens 列。"""

    tokens: list[str] = []
    seen: set[str] = set()

    def _add(tok: str) -> None:
        cleaned = tok.strip().lower()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            tokens.append(cleaned)

    chunks = [str(text or "")] + [str(t or "") for t in tags]
    for raw in chunks:
        spaced = _CAMEL_SPLIT_RE.sub(r"\1 \2", raw)
        for en in _EN_WORD_RE.findall(spaced):
            lowered = en.lower()
            _add(lowered)
            stemmed = _stem_en_token(lowered)
            if stemmed != lowered and len(stemmed) >= 2:
                _add(stemmed)
    return " ".join(tokens)


def build_fts_match_query(query: str) -> str:
    """将中英文混合检索串构造为安全的 SQLite FTS5 MATCH 查询语句。"""

    raw = str(query or "").strip()
    if not raw:
        return ""

    zh_parts = tokenize_zh_for_fts(raw).split()
    en_parts = tokenize_en_for_fts(raw).split()

    terms: list[str] = []
    seen: set[str] = set()
    for tok in zh_parts + en_parts:
        safe = tok.replace('"', "").strip()
        if not safe or safe in seen:
            continue
        seen.add(safe)
        terms.append(f'"{safe}"')
    return " OR ".join(terms[:32])


# ============ 技术元数据探测（ffprobe + 旋转/EXIF/HDR） ============


@dataclass
class MediaMeta:
    """单条空镜素材的标准化技术元数据（已做旋转纠正与 HDR 标记）。"""

    media_type: str
    width: int
    height: int
    aspect_ratio: float
    orientation: str
    fps: float | None = None
    duration_ms: int = 0
    codec: str | None = None
    has_audio: bool = False
    needs_tonemap: bool = False
    rotation: int = 0


def classify_orientation(width: int, height: int) -> str:
    if width <= 0 or height <= 0:
        return "landscape"
    ratio = width / height
    if ratio < 0.95:
        return "portrait"
    if ratio > 1.05:
        return "landscape"
    return "square"


def _parse_fps(raw: Any) -> float | None:
    if not raw or not isinstance(raw, str):
        return None
    if "/" in raw:
        num_s, den_s = raw.split("/", 1)
        try:
            num, den = float(num_s), float(den_s)
            if den > 0 and num > 0:
                return round(num / den, 3)
        except ValueError:
            return None
        return None
    try:
        val = float(raw)
        return round(val, 3) if val > 0 else None
    except ValueError:
        return None


def _extract_stream_rotation(stream: Mapping[str, Any]) -> int:
    """读取视频流旋转角度（同时兼容 tags.rotate 与 side_data_list[].rotation）。"""

    tags = stream.get("tags")
    if isinstance(tags, Mapping):
        for key in ("rotate", "ROTATE"):
            val = tags.get(key)
            if val is not None:
                try:
                    return int(round(float(val)))
                except (ValueError, TypeError):
                    pass

    side_data = stream.get("side_data_list")
    if isinstance(side_data, Sequence):
        for item in side_data:
            if isinstance(item, Mapping) and "rotation" in item:
                try:
                    return int(round(float(item["rotation"])))
                except (ValueError, TypeError):
                    pass
    return 0


def _read_jpeg_exif_orientation(path: Path) -> int:
    """纯 stdlib 读取 JPEG EXIF Orientation（1..8），避免引入 Pillow 依赖。"""

    try:
        data = path.read_bytes()[:65536]
    except OSError:
        return 1
    if len(data) < 4 or data[0:2] != b"\xff\xd8":
        return 1
    pos = 2
    while pos + 4 <= len(data):
        if data[pos] != 0xFF:
            break
        marker = data[pos + 1]
        pos += 2
        if marker in {0xD8, 0xD9, 0x01}:
            continue
        if pos + 2 > len(data):
            break
        seg_len = struct.unpack(">H", data[pos : pos + 2])[0]
        if seg_len < 2 or pos + seg_len > len(data):
            break
        if marker == 0xE1 and data[pos + 2 : pos + 8] == b"Exif\x00\x00":
            tiff = data[pos + 8 : pos + seg_len]
            if len(tiff) < 8:
                return 1
            endian = "<" if tiff[:2] == b"II" else ">" if tiff[:2] == b"MM" else ""
            if not endian:
                return 1
            ifd0_offset = struct.unpack(endian + "I", tiff[4:8])[0]
            if ifd0_offset + 2 > len(tiff):
                return 1
            num_entries = struct.unpack(endian + "H", tiff[ifd0_offset : ifd0_offset + 2])[0]
            entry_pos = ifd0_offset + 2
            for _ in range(num_entries):
                if entry_pos + 12 > len(tiff):
                    break
                tag = struct.unpack(endian + "H", tiff[entry_pos : entry_pos + 2])[0]
                if tag == 0x0112:
                    orient = struct.unpack(endian + "H", tiff[entry_pos + 8 : entry_pos + 10])[0]
                    return int(orient)
                entry_pos += 12
            return 1
        pos += seg_len
    return 1


def parse_ffprobe_payload(
    payload: Mapping[str, Any],
    *,
    is_image: bool = False,
    exif_orientation: int = 1,
) -> MediaMeta:
    """将 ffprobe JSON 输出解析为旋转纠正后的 MediaMeta。"""

    streams = payload.get("streams") or []
    fmt = payload.get("format") or {}

    video_stream: Mapping[str, Any] | None = None
    has_audio = False
    for st in streams:
        if not isinstance(st, Mapping):
            continue
        ctype = str(st.get("codec_type") or "").lower()
        if ctype == "video" and video_stream is None:
            video_stream = st
        elif ctype == "audio":
            has_audio = True

    if video_stream is None:
        raise ValueError("ffprobe 未检测到视频/图像流")

    raw_w = int(video_stream.get("width") or 0)
    raw_h = int(video_stream.get("height") or 0)
    if raw_w <= 0 or raw_h <= 0:
        raise ValueError(f"非法媒体宽高: {raw_w}x{raw_h}")

    rotation = _extract_stream_rotation(video_stream)
    swap = (abs(rotation) % 180) == 90
    if is_image and exif_orientation in {5, 6, 7, 8}:
        swap = not swap
        if rotation == 0:
            rotation = 90 if exif_orientation == 6 else -90

    width, height = (raw_h, raw_w) if swap else (raw_w, raw_h)
    aspect_ratio = round(width / height, 6)
    orientation = classify_orientation(width, height)

    codec = str(video_stream.get("codec_name") or "") or None
    fps = None if is_image else (_parse_fps(video_stream.get("avg_frame_rate")) or _parse_fps(video_stream.get("r_frame_rate")))

    duration_ms = 0
    if not is_image:
        for raw_dur in (video_stream.get("duration"), fmt.get("duration")):
            if raw_dur is not None:
                try:
                    sec = float(raw_dur)
                    if sec > 0:
                        duration_ms = int(round(sec * 1000))
                        break
                except (ValueError, TypeError):
                    pass

    transfer = str(video_stream.get("color_transfer") or "").lower()
    primaries = str(video_stream.get("color_primaries") or "").lower()
    needs_tonemap = (transfer in _HDR_TRANSFERS) or (primaries == "bt2020" and transfer not in {"", "bt709"})

    return MediaMeta(
        media_type="image" if is_image else "video",
        width=width,
        height=height,
        aspect_ratio=aspect_ratio,
        orientation=orientation,
        fps=fps,
        duration_ms=duration_ms,
        codec=codec,
        has_audio=has_audio and not is_image,
        needs_tonemap=needs_tonemap,
        rotation=rotation,
    )


def probe_media_file(path: str | Path) -> MediaMeta:
    """调用 ffprobe 提取媒体技术元数据并自动纠正 iPhone 旋转与 HDR 标记。"""

    src = Path(path)
    ext = src.suffix.lower()
    is_image = ext in IMAGE_EXTENSIONS
    ffprobe_bin = shutil.which("ffprobe") or "ffprobe"
    proc = subprocess.run(
        [
            ffprobe_bin,
            "-v",
            "error",
            "-show_streams",
            "-show_format",
            "-of",
            "json",
            str(src),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe 失败 ({src.name}): {proc.stderr.strip()}")
    payload = json.loads(proc.stdout or "{}")
    exif_orient = _read_jpeg_exif_orientation(src) if ext in {".jpg", ".jpeg"} else 1
    return parse_ffprobe_payload(payload, is_image=is_image, exif_orientation=exif_orient)


# ============ 3 帧抽帧与 3×1 横拼精灵图（纯 FFmpeg，零 Pillow） ============


def extract_three_frame_strip(
    src_path: str | Path,
    *,
    sha256: str,
    thumbs_root: Path,
    meta: MediaMeta,
    window_ms: tuple[int, int] | None = None,
) -> Path:
    """在 15%/50%/85% 处抽 3 帧并水平拼装为 3×1 精灵图（纯 FFmpeg，Layer 1 零重依赖）。"""

    ffmpeg_bin = shutil.which("ffmpeg") or "ffmpeg"
    bucket = thumbs_root / sha256[:2]
    bucket.mkdir(parents=True, exist_ok=True)
    prefix = sha256[:16]

    frame_paths: list[Path] = []
    pcts = (15, 50, 85)
    strip_path = bucket / f"{prefix}_strip.jpg"

    if meta.media_type == "image":
        first_frame = bucket / f"{prefix}_50.jpg"
        subprocess.run(
            [
                ffmpeg_bin,
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(src_path),
                "-frames:v",
                "1",
                "-vf",
                "scale='min(480,iw)':-2",
                "-q:v",
                "4",
                str(first_frame),
            ],
            check=True,
            capture_output=True,
            timeout=30,
        )
        for pct in (15, 85):
            shutil.copyfile(first_frame, bucket / f"{prefix}_{pct}.jpg")
        frame_paths = [bucket / f"{prefix}_{pct}.jpg" for pct in pcts]
    else:
        start_ms, end_ms = window_ms or (0, meta.duration_ms)
        start_s = start_ms / 1000.0
        dur_s = max(0.2, (end_ms - start_ms) / 1000.0)
        for pct in pcts:
            seek_s = start_s + min(dur_s - 0.05, dur_s * (pct / 100.0))
            out_jpg = bucket / f"{prefix}_{pct}.jpg"
            proc = subprocess.run(
                [
                    ffmpeg_bin,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-ss",
                    f"{seek_s:.3f}",
                    "-i",
                    str(src_path),
                    "-frames:v",
                    "1",
                    "-vf",
                    "scale='min(640,iw)':-2",
                    "-q:v",
                    "4",
                    str(out_jpg),
                ],
                capture_output=True,
                timeout=30,
                check=False,
            )
            if proc.returncode != 0 or not out_jpg.is_file() or out_jpg.stat().st_size == 0:
                # 抽帧失败时回退至当前窗首帧
                subprocess.run(
                    [
                        ffmpeg_bin,
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-y",
                        "-ss",
                        f"{start_s:.3f}",
                        "-i",
                        str(src_path),
                        "-frames:v",
                        "1",
                        "-vf",
                        "scale='min(640,iw)':-2",
                        "-q:v",
                        "4",
                        str(out_jpg),
                    ],
                    check=True,
                    capture_output=True,
                    timeout=30,
                )
            frame_paths.append(out_jpg)

    # 统一三格尺寸后 hstack=inputs=3 生成 3×1 精灵图（每格 480px 宽，等比偶数高）
    panel_w = 480
    panel_h = max(160, min(854, int(round(panel_w / max(0.35, min(3.0, meta.aspect_ratio))))))
    if panel_h % 2 != 0:
        panel_h += 1

    scale_expr = (
        f"scale={panel_w}:{panel_h}:force_original_aspect_ratio=decrease,"
        f"pad={panel_w}:{panel_h}:(ow-iw)/2:(oh-ih)/2:color=0x0e0d0c"
    )
    filter_complex = (
        f"[0:v]{scale_expr}[f0];"
        f"[1:v]{scale_expr}[f1];"
        f"[2:v]{scale_expr}[f2];"
        f"[f0][f1][f2]hstack=inputs=3[out]"
    )
    subprocess.run(
        [
            ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(frame_paths[0]),
            "-i",
            str(frame_paths[1]),
            "-i",
            str(frame_paths[2]),
            "-filter_complex",
            filter_complex,
            "-map",
            "[out]",
            "-frames:v",
            "1",
            "-q:v",
            "5",
            str(strip_path),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    return strip_path


def video_segment_windows(duration_ms: int) -> list[tuple[int, int]]:
    """按原片时间划分 10 秒观察窗，少于 3 秒的尾窗并入前窗。"""

    if duration_ms < 14_000:
        return [(0, duration_ms)] if duration_ms > 0 else []
    boundaries = list(range(0, duration_ms, 10_000))
    if duration_ms - boundaries[-1] < 3_000:
        boundaries.pop()
    return list(zip(boundaries, [*boundaries[1:], duration_ms]))


# ============ 标签清洗与无 VLM 启发式分词 ============


def sanitize_vlm_tags(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    """按 §1.3 强枚举契约清洗 VLM 或启发式打标结果。"""

    data = raw if isinstance(raw, Mapping) else {}
    desc_zh = str(data.get("desc_zh") or "").strip()
    desc_en = str(data.get("desc_en") or "").strip()

    tags_zh = [str(t).strip() for t in (data.get("tags_zh") or []) if str(t).strip()]
    tags_en = [str(t).strip().lower() for t in (data.get("tags_en") or []) if str(t).strip()]

    shot_type = str(data.get("shot_type") or "").strip().lower()
    if shot_type not in VALID_SHOT_TYPES:
        shot_type = "medium"

    camera_motion = str(data.get("camera_motion") or "").strip().lower()
    if camera_motion not in VALID_CAMERA_MOTIONS:
        camera_motion = "static"

    color_tone = str(data.get("color_tone") or "").strip().lower()
    if color_tone not in VALID_COLOR_TONES:
        color_tone = "neutral"

    moods = [
        str(m).strip().lower()
        for m in (data.get("mood") or [])
        if str(m).strip().lower() in VALID_MOODS
    ]
    if not moods:
        moods = ["calm"]

    colors = [str(c).strip() for c in (data.get("dominant_colors") or []) if str(c).strip()][:5]

    try:
        quality = float(data.get("quality_score", 3.5))
    except (TypeError, ValueError):
        quality = 3.5
    quality = round(max(1.0, min(5.0, quality)), 2)

    try:
        face_count = max(0, int(data.get("face_count", 0)))
    except (TypeError, ValueError):
        face_count = 0

    has_frontal_face = bool(data.get("has_frontal_face", False))
    has_text_or_watermark = bool(data.get("has_text_or_watermark", False))
    tag_status = str(data.get("tag_status") or "vlm_cloud").strip()
    if tag_status not in {"pending", "vlm_cloud", "vlm_local", "heuristic", "failed"}:
        tag_status = "vlm_cloud"

    return {
        "desc_zh": desc_zh,
        "desc_en": desc_en,
        "tags_zh": tags_zh,
        "tags_en": tags_en,
        "shot_type": shot_type,
        "camera_motion": camera_motion,
        "has_frontal_face": has_frontal_face,
        "face_count": face_count,
        "has_text_or_watermark": has_text_or_watermark,
        "dominant_colors": colors,
        "color_tone": color_tone,
        "mood": moods,
        "quality_score": quality,
        "tag_status": tag_status,
    }


def extract_heuristic_tags(rel_path: str, meta: MediaMeta) -> dict[str, Any]:
    """无 VLM 离线降级：基于目录名、文件名中英文/驼峰/下划线切分生成启发式元数据。"""

    p = Path(rel_path)
    parts = [part for part in p.parts[:-1] if part and not part.startswith(".")]
    stem = _CAMEL_SPLIT_RE.sub(r"\1 \2", p.stem)
    raw_tokens = re.split(r"[\s_\-/\\.,;:()\[\]]+", " ".join(parts + [stem]))

    tags_zh: list[str] = []
    tags_en: list[str] = []
    for tok in raw_tokens:
        cleaned = tok.strip()
        if not cleaned:
            continue
        zh_runs = _CJK_RUN_RE.findall(cleaned)
        en_runs = _EN_WORD_RE.findall(cleaned)
        for zh in zh_runs:
            if zh not in tags_zh:
                tags_zh.append(zh)
        for en in en_runs:
            low = en.lower()
            if len(low) >= 2 and not low.isdigit() and low not in tags_en:
                tags_en.append(low)

    desc_zh = " ".join(tags_zh) or f"{meta.orientation} 本地空镜素材"
    desc_en = " ".join(tags_en) or f"{meta.orientation} local broll clip"
    return sanitize_vlm_tags(
        {
            "desc_zh": desc_zh,
            "desc_en": desc_en,
            "tags_zh": tags_zh,
            "tags_en": tags_en,
            "shot_type": "medium",
            "camera_motion": "static",
            "has_frontal_face": False,
            "face_count": 0,
            "has_text_or_watermark": False,
            "dominant_colors": [],
            "color_tone": "neutral",
            "mood": ["calm"],
            "quality_score": 3.5,
            "tag_status": "heuristic",
        }
    )


# ============ 核心库引擎类：BrollLibrary ============


@dataclass
class ScanSummary:
    scanned_files: int = 0
    skipped_unchanged: int = 0
    deduplicated_aliases: int = 0
    newly_indexed: int = 0
    rejected_too_short: int = 0
    failed: list[dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "scanned_files": self.scanned_files,
            "skipped_unchanged": self.skipped_unchanged,
            "deduplicated_aliases": self.deduplicated_aliases,
            "newly_indexed": self.newly_indexed,
            "rejected_too_short": self.rejected_too_short,
            "failed": list(self.failed),
        }


class BrollLibrary:
    """本地私房空镜库 + 团队共享 Sidecar Manifest 聚合 SQLite FTS5 索引引擎。"""

    def __init__(self, library_dir: str | Path | None = None) -> None:
        self.root = resolve_library_dir(library_dir)
        self.config_path = self.root / "config.json"
        self.db_path = self.root / "library.db"
        self.media_personal_dir = self.root / "media" / "personal"
        self.media_flywheel_dir = self.root / "media" / "flywheel"
        self.thumbs_dir = self.root / "thumbs"
        self.stock_thumbs_dir = self.root / "cache" / "stock_thumbs"
        self.pixabay_cache_dir = self.root / "cache" / "pixabay_api"
        self.init()

    def init(self) -> None:
        """初始化目录树、config.json 与 SQLite3 (WAL + FTS5) 数据库。"""

        for d in (
            self.root,
            self.media_personal_dir,
            self.media_flywheel_dir,
            self.thumbs_dir,
            self.stock_thumbs_dir,
            self.pixabay_cache_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)

        if not self.config_path.is_file():
            atomic_write_json(
                self.config_path,
                {
                    "version": 1,
                    "default_vlm_mode": "cloud",
                    "flywheel_enabled": True,
                    "flywheel_target_mount": None,
                    "mounts": {
                        "personal": {
                            "root_path": str(self.media_personal_dir),
                            "readonly": False,
                        },
                        "flywheel": {
                            "root_path": str(self.media_flywheel_dir),
                            "readonly": False,
                        },
                    },
                },
            )

        with self._connect() as conn:
            conn.executescript(_SCHEMA_SQL)
            now = _utc_now_iso()
            conn.execute(
                """
                INSERT INTO mounts (mount_id, root_path, readonly, last_synced_at)
                VALUES (?, ?, 0, ?)
                ON CONFLICT(mount_id) DO UPDATE SET root_path = excluded.root_path
                """,
                ("personal", str(self.media_personal_dir), now),
            )
            conn.execute(
                """
                INSERT INTO mounts (mount_id, root_path, readonly, last_synced_at)
                VALUES (?, ?, 0, ?)
                ON CONFLICT(mount_id) DO UPDATE SET root_path = excluded.root_path
                """,
                ("flywheel", str(self.media_flywheel_dir), now),
            )

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    # -------- 挂载与团队 Sidecar Manifest 同步（零网络 SQLite 锁损坏） --------

    def mount(self, root_path: str | Path, *, name: str, readonly: bool = True) -> dict[str, Any]:
        """挂载个人扩展目录或团队共享 NAS/同步盘目录。"""

        mount_id = str(name).strip()
        if not mount_id or "/" in mount_id or "\\" in mount_id:
            raise ValueError(f"非法 mount_id: {name!r}")
        resolved = Path(root_path).expanduser().resolve()
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO mounts (mount_id, root_path, readonly, last_synced_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(mount_id) DO UPDATE SET
                    root_path = excluded.root_path,
                    readonly = excluded.readonly
                """,
                (mount_id, str(resolved), 1 if readonly else 0, now),
            )
        cfg = read_json(self.config_path) if self.config_path.is_file() else {}
        mounts_cfg = cfg.setdefault("mounts", {})
        mounts_cfg[mount_id] = {"root_path": str(resolved), "readonly": bool(readonly)}
        atomic_write_json(self.config_path, cfg)
        return {"mount_id": mount_id, "root_path": str(resolved), "readonly": bool(readonly)}

    def unmount(self, name: str, *, purge_index: bool = False) -> dict[str, Any]:
        mount_id = str(name).strip()
        with self._connect() as conn:
            if purge_index:
                orphaned = [
                    r["sha256"]
                    for r in conn.execute(
                        """
                        SELECT sha256 FROM asset_paths WHERE mount_id = ?
                        AND sha256 NOT IN (
                            SELECT sha256 FROM asset_paths WHERE mount_id != ?
                        )
                        """,
                        (mount_id, mount_id),
                    ).fetchall()
                ]
                conn.execute("DELETE FROM asset_paths WHERE mount_id = ?", (mount_id,))
                for sha in orphaned:
                    conn.execute("DELETE FROM assets_fts WHERE sha256 = ?", (sha,))
                    conn.execute("DELETE FROM assets WHERE sha256 = ?", (sha,))
            conn.execute("DELETE FROM mounts WHERE mount_id = ?", (mount_id,))

        if self.config_path.is_file():
            cfg = read_json(self.config_path)
            if isinstance(cfg.get("mounts"), dict):
                cfg["mounts"].pop(mount_id, None)
                atomic_write_json(self.config_path, cfg)
        return {"mount_id": mount_id, "purged": bool(purge_index)}

    def list_mounts(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM mounts ORDER BY mount_id").fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            root = Path(row["root_path"])
            result.append(
                {
                    "mount_id": row["mount_id"],
                    "root_path": row["root_path"],
                    "readonly": bool(row["readonly"]),
                    "online": root.is_dir(),
                    "last_synced_at": row["last_synced_at"],
                    "manifest_mtime": row["manifest_mtime"],
                }
            )
        return result

    def online_mount_ids(self) -> list[str]:
        return [m["mount_id"] for m in self.list_mounts() if m["online"]]

    def export_manifest(self, mount_id: str) -> dict[str, Any]:
        """将指定挂载的打标元数据与精灵缩略图原子写入 <shared_dir>/.broll-index/manifest.jsonl。"""

        with self._connect() as conn:
            mount_row = conn.execute(
                "SELECT * FROM mounts WHERE mount_id = ?", (mount_id,)
            ).fetchone()
            if mount_row is None:
                raise KeyError(f"未找到挂载源: {mount_id}")
            root_dir = Path(mount_row["root_path"])
            if not root_dir.is_dir():
                raise FileNotFoundError(f"挂载目录不可达: {root_dir}")

            rows = conn.execute(
                """
                SELECT a.*, ap.rel_path, ap.file_size, ap.mtime_ns
                FROM assets a
                JOIN asset_paths ap ON a.sha256 = ap.sha256
                WHERE ap.mount_id = ?
                ORDER BY a.sha256 ASC, ap.rel_path ASC
                """,
                (mount_id,),
            ).fetchall()

        index_dir = root_dir / ".broll-index"
        shared_thumbs = index_dir / "thumbs"
        shared_thumbs.mkdir(parents=True, exist_ok=True)

        lines: list[str] = []
        seen_keys: set[tuple[str, str]] = set()
        for r in rows:
            key = (r["sha256"], r["rel_path"])
            if key in seen_keys:
                continue
            seen_keys.add(key)

            thumb_rel = r["thumb_strip_rel"]
            if thumb_rel:
                local_thumb = self.thumbs_dir / thumb_rel
                if local_thumb.is_file():
                    dest_thumb = shared_thumbs / thumb_rel
                    dest_thumb.parent.mkdir(parents=True, exist_ok=True)
                    if not dest_thumb.is_file():
                        shutil.copyfile(local_thumb, dest_thumb)

            entry = {
                "sha256": r["sha256"],
                "rel_path": r["rel_path"],
                "file_size": r["file_size"],
                "mtime_ns": r["mtime_ns"],
                "media_type": r["media_type"],
                "width": r["width"],
                "height": r["height"],
                "aspect_ratio": r["aspect_ratio"],
                "orientation": r["orientation"],
                "fps": r["fps"],
                "duration_ms": r["duration_ms"],
                "codec": r["codec"],
                "has_audio": bool(r["has_audio"]),
                "needs_tonemap": bool(r["needs_tonemap"]),
                "thumb_strip_rel": thumb_rel,
                "desc_zh": r["desc_zh"],
                "desc_en": r["desc_en"],
                "tags_zh": json.loads(r["tags_zh_json"] or "[]"),
                "tags_en": json.loads(r["tags_en_json"] or "[]"),
                "shot_type": r["shot_type"],
                "camera_motion": r["camera_motion"],
                "has_frontal_face": bool(r["has_frontal_face"]),
                "face_count": r["face_count"],
                "has_text_or_watermark": bool(r["has_text_or_watermark"]),
                "dominant_colors": json.loads(r["dominant_colors_json"] or "[]"),
                "color_tone": r["color_tone"],
                "mood": json.loads(r["mood_json"] or "[]"),
                "quality_score": r["quality_score"],
                "tag_status": r["tag_status"],
                "attribution": json.loads(r["attribution_json"]) if r["attribution_json"] else None,
                "user_notes": r["user_notes"],
            }
            lines.append(json.dumps(entry, ensure_ascii=False, sort_keys=True))

        manifest_path = index_dir / "manifest.jsonl"
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=index_dir,
                prefix=".manifest.",
                suffix=".tmp",
                delete=False,
            ) as fh:
                tmp_path = Path(fh.name)
                fh.write("\n".join(lines) + ("\n" if lines else ""))
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, manifest_path)
            tmp_path = None
        finally:
            if tmp_path is not None and tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

        return {
            "mount_id": mount_id,
            "manifest_path": str(manifest_path),
            "exported_count": len(lines),
        }

    def sync(self, mount_id: str | None = None, *, force: bool = False) -> dict[str, Any]:
        """从团队共享目录 .broll-index/manifest.jsonl 增量同步至本机 library.db（零 VLM 消耗）。"""

        mounts = self.list_mounts()
        if mount_id is not None:
            mounts = [m for m in mounts if m["mount_id"] == mount_id]

        synced_mounts: list[dict[str, Any]] = []
        skipped_offline: list[str] = []
        total_upserted = 0

        for m in mounts:
            mid = m["mount_id"]
            root_dir = Path(m["root_path"])
            if not m["online"]:
                skipped_offline.append(mid)
                continue
            manifest_path = root_dir / ".broll-index" / "manifest.jsonl"
            if not manifest_path.is_file():
                continue

            mtime = manifest_path.stat().st_mtime
            if not force and m["manifest_mtime"] is not None and abs(mtime - float(m["manifest_mtime"])) < 1e-6:
                synced_mounts.append({"mount_id": mid, "upserted": 0, "skipped_unchanged": True})
                continue

            shared_thumbs = root_dir / ".broll-index" / "thumbs"
            upserted = 0
            now = _utc_now_iso()
            with self._connect() as conn:
                for raw_line in manifest_path.read_text(encoding="utf-8").splitlines():
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    sha = str(rec.get("sha256") or "").strip()
                    rel_path = str(rec.get("rel_path") or "").strip()
                    if not sha or not rel_path:
                        continue

                    thumb_rel = rec.get("thumb_strip_rel")
                    if thumb_rel:
                        src_t = shared_thumbs / thumb_rel
                        dst_t = self.thumbs_dir / thumb_rel
                        if src_t.is_file() and not dst_t.is_file():
                            dst_t.parent.mkdir(parents=True, exist_ok=True)
                            shutil.copyfile(src_t, dst_t)

                    meta = MediaMeta(
                        media_type=str(rec.get("media_type") or "video"),
                        width=int(rec.get("width") or 1080),
                        height=int(rec.get("height") or 1920),
                        aspect_ratio=float(rec.get("aspect_ratio") or 0.5625),
                        orientation=str(rec.get("orientation") or "portrait"),
                        fps=rec.get("fps"),
                        duration_ms=int(rec.get("duration_ms") or 0),
                        codec=rec.get("codec"),
                        has_audio=bool(rec.get("has_audio", False)),
                        needs_tonemap=bool(rec.get("needs_tonemap", False)),
                    )
                    tags = sanitize_vlm_tags(rec)
                    source_type = "local_team" if mid not in {"personal", "flywheel"} else "local_personal"
                    self._upsert_asset_conn(
                        conn,
                        sha256=sha,
                        meta=meta,
                        source_type=source_type,
                        thumb_strip_rel=thumb_rel,
                        tags=tags,
                        attribution=rec.get("attribution"),
                        user_notes=str(rec.get("user_notes") or ""),
                        now=now,
                    )
                    conn.execute(
                        """
                        INSERT INTO asset_paths (sha256, mount_id, rel_path, file_size, mtime_ns)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(mount_id, rel_path) DO UPDATE SET
                            sha256 = excluded.sha256,
                            file_size = excluded.file_size,
                            mtime_ns = excluded.mtime_ns
                        """,
                        (sha, mid, rel_path, int(rec.get("file_size") or 0), int(rec.get("mtime_ns") or 0)),
                    )
                    upserted += 1

                conn.execute(
                    "UPDATE mounts SET last_synced_at = ?, manifest_mtime = ? WHERE mount_id = ?",
                    (now, mtime, mid),
                )
            total_upserted += upserted
            synced_mounts.append({"mount_id": mid, "upserted": upserted, "skipped_unchanged": False})

        return {
            "synced_mounts": synced_mounts,
            "skipped_offline": skipped_offline,
            "total_upserted": total_upserted,
        }

    # -------- 4 阶段增量入库扫描 --------

    @staticmethod
    def _discover_media_files(root_dir: Path) -> list[Path]:
        found: list[Path] = []
        for dirpath, dirnames, filenames in os.walk(root_dir):
            # 排除隐藏目录与 .broll-index
            dirnames[:] = sorted(
                d for d in dirnames if not d.startswith(".") and d != ".broll-index"
            )
            for fname in sorted(filenames):
                if fname.startswith(".") or fname.startswith("._"):
                    continue
                p = Path(dirpath) / fname
                if p.suffix.lower() in ALLOWED_MEDIA_EXTENSIONS:
                    found.append(p)
        return found

    def _upsert_asset_conn(
        self,
        conn: sqlite3.Connection,
        *,
        sha256: str,
        meta: MediaMeta,
        source_type: str,
        thumb_strip_rel: str | None,
        tags: Mapping[str, Any],
        attribution: Mapping[str, Any] | None = None,
        user_notes: str = "",
        now: str | None = None,
    ) -> None:
        ts = now or _utc_now_iso()
        tags_zh = list(tags.get("tags_zh") or [])
        tags_en = list(tags.get("tags_en") or [])
        desc_zh = str(tags.get("desc_zh") or "")
        desc_en = str(tags.get("desc_en") or "")

        conn.execute(
            """
            INSERT INTO assets (
                sha256, media_type, source_type, width, height, aspect_ratio, orientation,
                fps, duration_ms, codec, has_audio, needs_tonemap, thumb_strip_rel,
                desc_zh, desc_en, tags_zh_json, tags_en_json, shot_type, camera_motion,
                has_frontal_face, face_count, has_text_or_watermark, dominant_colors_json,
                color_tone, mood_json, quality_score, tag_status, attribution_json,
                user_notes, created_at, updated_at
            ) VALUES (
                ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?, ?, ?,
                ?, ?, ?
            )
            ON CONFLICT(sha256) DO UPDATE SET
                width = excluded.width,
                height = excluded.height,
                aspect_ratio = excluded.aspect_ratio,
                orientation = excluded.orientation,
                fps = COALESCE(excluded.fps, assets.fps),
                duration_ms = CASE WHEN excluded.duration_ms > 0 THEN excluded.duration_ms ELSE assets.duration_ms END,
                codec = COALESCE(excluded.codec, assets.codec),
                has_audio = excluded.has_audio,
                needs_tonemap = excluded.needs_tonemap,
                thumb_strip_rel = COALESCE(excluded.thumb_strip_rel, assets.thumb_strip_rel),
                desc_zh = CASE WHEN excluded.desc_zh != '' THEN excluded.desc_zh ELSE assets.desc_zh END,
                desc_en = CASE WHEN excluded.desc_en != '' THEN excluded.desc_en ELSE assets.desc_en END,
                tags_zh_json = CASE WHEN excluded.tags_zh_json != '[]' THEN excluded.tags_zh_json ELSE assets.tags_zh_json END,
                tags_en_json = CASE WHEN excluded.tags_en_json != '[]' THEN excluded.tags_en_json ELSE assets.tags_en_json END,
                shot_type = COALESCE(excluded.shot_type, assets.shot_type),
                camera_motion = COALESCE(excluded.camera_motion, assets.camera_motion),
                has_frontal_face = excluded.has_frontal_face,
                face_count = excluded.face_count,
                has_text_or_watermark = excluded.has_text_or_watermark,
                dominant_colors_json = CASE WHEN excluded.dominant_colors_json != '[]' THEN excluded.dominant_colors_json ELSE assets.dominant_colors_json END,
                color_tone = COALESCE(excluded.color_tone, assets.color_tone),
                mood_json = CASE WHEN excluded.mood_json != '[]' THEN excluded.mood_json ELSE assets.mood_json END,
                quality_score = excluded.quality_score,
                tag_status = excluded.tag_status,
                attribution_json = COALESCE(excluded.attribution_json, assets.attribution_json),
                user_notes = CASE WHEN excluded.user_notes != '' THEN excluded.user_notes ELSE assets.user_notes END,
                updated_at = excluded.updated_at
            """,
            (
                sha256,
                meta.media_type,
                source_type,
                meta.width,
                meta.height,
                meta.aspect_ratio,
                meta.orientation,
                meta.fps,
                meta.duration_ms,
                meta.codec,
                1 if meta.has_audio else 0,
                1 if meta.needs_tonemap else 0,
                thumb_strip_rel,
                desc_zh,
                desc_en,
                json.dumps(tags_zh, ensure_ascii=False),
                json.dumps(tags_en, ensure_ascii=False),
                tags.get("shot_type"),
                tags.get("camera_motion"),
                1 if tags.get("has_frontal_face") else 0,
                int(tags.get("face_count") or 0),
                1 if tags.get("has_text_or_watermark") else 0,
                json.dumps(list(tags.get("dominant_colors") or []), ensure_ascii=False),
                tags.get("color_tone"),
                json.dumps(list(tags.get("mood") or []), ensure_ascii=False),
                float(tags.get("quality_score") or 3.5),
                str(tags.get("tag_status") or "heuristic"),
                json.dumps(dict(attribution), ensure_ascii=False) if attribution else None,
                user_notes,
                ts,
                ts,
            ),
        )

        self._refresh_asset_fts(conn, sha256)

    @staticmethod
    def _refresh_asset_fts(conn: sqlite3.Connection, sha256: str) -> None:
        row = conn.execute(
            "SELECT desc_zh, desc_en, tags_zh_json, tags_en_json, user_notes FROM assets WHERE sha256 = ?",
            (sha256,),
        ).fetchone()
        if row is not None:
            zh_tokens = [tokenize_zh_for_fts(row["desc_zh"], json.loads(row["tags_zh_json"] or "[]"))]
            for segment in conn.execute(
                "SELECT visual_summary_zh, tags_zh_json FROM asset_segments WHERE asset_sha256 = ?",
                (sha256,),
            ):
                zh_tokens.append(tokenize_zh_for_fts(segment["visual_summary_zh"], json.loads(segment["tags_zh_json"])))
            zh_tok = " ".join(dict.fromkeys(" ".join(zh_tokens).split()))
            en_tok = tokenize_en_for_fts(row["desc_en"], json.loads(row["tags_en_json"] or "[]"))
            conn.execute("DELETE FROM assets_fts WHERE sha256 = ?", (sha256,))
            conn.execute(
                "INSERT INTO assets_fts (sha256, zh_tokens, en_tokens, user_notes) VALUES (?, ?, ?, ?)",
                (sha256, zh_tok, en_tok, row["user_notes"] or ""),
            )

    def scan(
        self,
        scan_dir: str | Path,
        *,
        mount_id: str | None = None,
        tagger: Callable[[Path, MediaMeta, Path], Mapping[str, Any]] | None = None,
        segment_tagger: Callable[[Sequence[Path], MediaMeta, Path], Sequence[Mapping[str, Any]]] | None = None,
        prober: Callable[[Path], MediaMeta] | None = None,
        thumb_extractor: Callable[[Path, str, Path, MediaMeta], Path] | None = None,
        concurrency: int = 4,
        rescan: bool = False,
    ) -> ScanSummary:
        """增量扫描目录入库：Stage1 去重 → Stage2 ffprobe → Stage3 3帧拼图 → Stage4 打标。"""

        root = Path(scan_dir).expanduser().resolve()
        if not root.is_dir():
            raise FileNotFoundError(f"扫描目录不存在: {root}")

        resolved_mount = mount_id or f"scan_{root.name}"
        # 确保 mount 已注册
        with self._connect() as conn:
            existing_mount = conn.execute(
                "SELECT root_path FROM mounts WHERE mount_id = ?", (resolved_mount,)
            ).fetchone()
        if existing_mount is None or Path(existing_mount["root_path"]).resolve() != root:
            self.mount(root, name=resolved_mount, readonly=False)

        source_type = "local_personal" if resolved_mount in {"personal", "flywheel"} or resolved_mount.startswith("scan_") else "local_team"
        files = self._discover_media_files(root)
        summary = ScanSummary(scanned_files=len(files))
        if not files:
            return summary

        probe_fn = prober or probe_media_file
        thumb_fn = thumb_extractor or (
            lambda p, sha, troot, m: extract_three_frame_strip(p, sha256=sha, thumbs_root=troot, meta=m)
        )

        # 读取已有路径与已知 sha256
        with self._connect() as conn:
            known_paths: dict[str, tuple[int, int, str]] = {
                row["rel_path"]: (int(row["file_size"]), int(row["mtime_ns"]), str(row["sha256"]))
                for row in conn.execute(
                    "SELECT rel_path, file_size, mtime_ns, sha256 FROM asset_paths WHERE mount_id = ?",
                    (resolved_mount,),
                ).fetchall()
            }
            known_tags = {
                row["sha256"]: row["tag_status"] for row in conn.execute("SELECT sha256, tag_status FROM assets")
            }
            pending_segments = {
                row["sha256"] for row in conn.execute(
                    """SELECT sha256 FROM assets a WHERE media_type = 'video'
                       AND NOT EXISTS (SELECT 1 FROM asset_segments s WHERE s.asset_sha256 = a.sha256)"""
                )
            } if segment_tagger is not None else set()

        # Stage 1: O(1) 跳过 + 流式 SHA-256 去重
        to_process: list[tuple[Path, str, str, int, int]] = []
        alias_only: list[tuple[str, str, int, int]] = []
        batch_seen_shas: set[str] = set()

        for fpath in files:
            rel = fpath.relative_to(root).as_posix()
            try:
                st = fpath.stat()
            except OSError as exc:
                summary.failed.append({"path": rel, "stage": "stat", "error": str(exc)})
                continue

            if not rescan and rel in known_paths:
                prev_size, prev_mtime, prev_sha = known_paths[rel]
                if prev_size == st.st_size and prev_mtime == st.st_mtime_ns and prev_sha not in pending_segments:
                    summary.skipped_unchanged += 1
                    continue

            try:
                sha = file_sha256(fpath)
            except OSError as exc:
                summary.failed.append({"path": rel, "stage": "hash", "error": str(exc)})
                continue

            if sha in batch_seen_shas or (sha in known_tags and sha not in pending_segments and not rescan):
                alias_only.append((sha, rel, st.st_size, st.st_mtime_ns))
                summary.deduplicated_aliases += 1
                continue

            batch_seen_shas.add(sha)
            to_process.append((fpath, rel, sha, st.st_size, st.st_mtime_ns))

        # Stage 2-4 并发执行（单条异常严格隔离）
        def _process_one(item: tuple[Path, str, str, int, int]) -> dict[str, Any]:
            fpath, rel, sha, fsize, mtime_ns = item
            meta = probe_fn(fpath)
            if meta.media_type == "video" and meta.duration_ms < MIN_VIDEO_DURATION_MS:
                return {"status": "too_short", "rel": rel}

            strip_path = thumb_fn(fpath, sha, self.thumbs_dir, meta)
            try:
                thumb_rel = strip_path.relative_to(self.thumbs_dir).as_posix()
            except ValueError:
                thumb_rel = strip_path.name

            backfill = sha in pending_segments and not rescan
            if backfill and (tagger is None or known_tags[sha] in {"vlm_cloud", "vlm_local"}):
                tags = None
            elif tagger is not None:
                try:
                    raw_tags = tagger(strip_path, meta, fpath)
                    tags = sanitize_vlm_tags(raw_tags)
                except Exception as exc:
                    tags = None if backfill else extract_heuristic_tags(rel, meta)
                    if tags is not None:
                        tags["tag_status"] = "failed"
                        tags["tag_error"] = str(exc)
            else:
                tags = extract_heuristic_tags(rel, meta)

            segment_rows = []
            segment_failed = False
            if segment_tagger is not None and meta.media_type == "video":
                windows = video_segment_windows(meta.duration_ms)
                try:
                    with tempfile.TemporaryDirectory(prefix="broll-segments-") as temp:
                        strips = [strip_path] if len(windows) == 1 else [
                            extract_three_frame_strip(
                                fpath, sha256=sha, thumbs_root=Path(temp) / str(start),
                                meta=meta, window_ms=(start, end),
                            )
                            for start, end in windows
                        ]
                        annotations = list(segment_tagger(strips, meta, fpath))
                    for (start, end), annotation in zip(windows, annotations, strict=True):
                        scene = annotation["scene_type"]
                        reusable = annotation["reusable_as_distinct_shot"]
                        visual = annotation["visual_summary_zh"]
                        keywords = annotation["tags_zh"]
                        model = annotation["tag_model"]
                        if (scene not in {"static_same_shot", "multi_scene_progression"}
                                or type(reusable) is not bool or not isinstance(visual, str) or not visual.strip()
                                or not isinstance(keywords, list) or not all(isinstance(t, str) for t in keywords)
                                or not isinstance(model, str) or not model.strip()):
                            raise ValueError("无效的分段标注")
                        segment_rows.append((
                            f"{sha}:{start}-{end}", sha, start, end, scene,
                            int(reusable and scene == "multi_scene_progression"), visual.strip(),
                            json.dumps(keywords, ensure_ascii=False), model,
                        ))
                except Exception:
                    segment_failed = True
                    segment_rows.clear()

            return {
                "status": "ok",
                "sha": sha,
                "rel": rel,
                "fsize": fsize,
                "mtime_ns": mtime_ns,
                "meta": meta,
                "thumb_rel": thumb_rel,
                "tags": tags,
                "segments": segment_rows,
                "segment_failed": segment_failed,
            }

        workers = max(1, int(concurrency))
        results: list[dict[str, Any]] = []
        if workers == 1 or len(to_process) <= 1:
            for item in to_process:
                try:
                    results.append(_process_one(item))
                except Exception as exc:
                    summary.failed.append({"path": item[1], "stage": "process", "error": str(exc)})
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                fut_map = {pool.submit(_process_one, item): item for item in to_process}
                for fut in as_completed(fut_map):
                    item = fut_map[fut]
                    try:
                        results.append(fut.result())
                    except Exception as exc:
                        summary.failed.append({"path": item[1], "stage": "process", "error": str(exc)})

        now = _utc_now_iso()
        with self._connect() as conn:
            for res in results:
                if res["status"] == "too_short":
                    summary.rejected_too_short += 1
                    continue
                if res["tags"] is not None:
                    self._upsert_asset_conn(
                        conn,
                        sha256=res["sha"],
                        meta=res["meta"],
                        source_type=source_type,
                        thumb_strip_rel=res["thumb_rel"],
                        tags=res["tags"],
                        now=now,
                    )
                elif conn.execute("SELECT 1 FROM assets WHERE sha256 = ?", (res["sha"],)).fetchone() is None:
                    continue  # 扫描期间被清理，交给下次扫描重新建档
                if res["segments"]:
                    conn.execute("DELETE FROM asset_segments WHERE asset_sha256 = ?", (res["sha"],))
                    conn.executemany(
                        """INSERT INTO asset_segments (
                            segment_id, asset_sha256, start_ms, end_ms, scene_type,
                            reusable_as_distinct_shot, visual_summary_zh, tags_zh_json, tag_model, tagged_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        ((*row, now) for row in res["segments"]),
                    )
                    self._refresh_asset_fts(conn, res["sha"])
                if res["segment_failed"]:
                    summary.failed.append({"path": res["rel"], "stage": "segments", "error": "分段打标失败，可重扫"})
                conn.execute(
                    """
                    INSERT INTO asset_paths (sha256, mount_id, rel_path, file_size, mtime_ns)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(mount_id, rel_path) DO UPDATE SET
                        sha256 = excluded.sha256,
                        file_size = excluded.file_size,
                        mtime_ns = excluded.mtime_ns
                    """,
                    (res["sha"], resolved_mount, res["rel"], res["fsize"], res["mtime_ns"]),
                )
                summary.newly_indexed += 1

            # 主素材写入完成后，再写入同批次与历史重复文件的纯别名映射（确保外键已存在，零重复抽帧/打标）
            for sha, rel, fsize, mtime_ns in alias_only:
                exists = conn.execute("SELECT 1 FROM assets WHERE sha256 = ?", (sha,)).fetchone()
                if exists is None:
                    continue
                conn.execute(
                    """
                    INSERT INTO asset_paths (sha256, mount_id, rel_path, file_size, mtime_ns)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(mount_id, rel_path) DO UPDATE SET
                        sha256 = excluded.sha256,
                        file_size = excluded.file_size,
                        mtime_ns = excluded.mtime_ns
                    """,
                    (sha, resolved_mount, rel, fsize, mtime_ns),
                )

        return summary

    # -------- 检索与综合重排打分 --------

    @staticmethod
    def _compute_crop_loss(asset_ar: float, target_ar: float) -> float:
        if asset_ar <= 0 or target_ar <= 0:
            return 0.0
        return max(0.0, min(1.0, 1.0 - min(asset_ar / target_ar, target_ar / asset_ar)))

    @staticmethod
    def _recency_penalty(use_count: int, last_used_at: str | None) -> float:
        freq_pen = 4.0 * math.log(1.0 + max(0, int(use_count)))
        recent_pen = 0.0
        if last_used_at:
            try:
                dt = datetime.fromisoformat(last_used_at)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                days = max(0.0, (datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).total_seconds() / 86400.0)
                if days < 14.0:
                    recent_pen = 8.0 * (1.0 - days / 14.0)
            except ValueError:
                pass
        return min(18.0, freq_pen + recent_pen)

    def search(
        self,
        query: str,
        *,
        orientation: str | None = None,
        mode: str = "cover",
        min_duration_ms: int = 0,
        allow_frontal_face: bool = False,
        allow_text: bool = False,
        project_id: str | None = None,
        target_aspect_ratio: float | None = None,
        preferred_moods: Sequence[str] = (),
        preferred_tone: str | None = None,
        limit: int = 10,
        context_summary: str | None = None,
    ) -> list[dict[str, Any]]:
        """SQLite FTS5 中文 2-gram + 英文混合检索，结合硬过滤与 0–100 综合重排打分。"""

        online_mounts = self.online_mount_ids()
        if not online_mounts:
            return []

        fts_expr = build_fts_match_query(query)
        target_ar = target_aspect_ratio
        if target_ar is None and orientation:
            if orientation == "portrait":
                target_ar = 1080.0 / 1920.0
            elif orientation == "landscape":
                target_ar = 1920.0 / 1080.0
            elif orientation == "square":
                target_ar = 1.0
        if mode == "split" and orientation == "portrait" and target_aspect_ratio is None:
            target_ar = 1080.0 / 860.0

        max_crop_loss = 0.35 if mode == "cover" else 0.48
        min_dur_threshold = int(round(max(0, min_duration_ms) * 0.85))
        mount_placeholders = ",".join("?" for _ in online_mounts)

        params: list[Any] = []
        where_clauses: list[str] = [
            f"EXISTS (SELECT 1 FROM asset_paths ap WHERE ap.sha256 = a.sha256 AND ap.mount_id IN ({mount_placeholders}))"
        ]
        params.extend(online_mounts)

        if not allow_text:
            where_clauses.append("a.has_text_or_watermark = 0")
        if not allow_frontal_face:
            where_clauses.append("a.has_frontal_face = 0")
        if min_dur_threshold > 0:
            where_clauses.append("(a.media_type = 'image' OR a.duration_ms >= ?)")
            params.append(min_dur_threshold)
        if project_id:
            where_clauses.append(
                "a.sha256 NOT IN (SELECT sha256 FROM usage_history WHERE project_id = ?)"
            )
            params.append(project_id)

        where_sql = " AND ".join(where_clauses)

        with self._connect() as conn:
            if fts_expr:
                sql = f"""
                    SELECT a.*, bm25(assets_fts, 0.0, 1.0, 1.0, 0.6) AS bm25_raw
                    FROM assets_fts
                    JOIN assets a ON a.sha256 = assets_fts.sha256
                    WHERE assets_fts MATCH ? AND {where_sql}
                    ORDER BY bm25_raw ASC
                    LIMIT ?
                """
                rows = conn.execute(sql, [fts_expr, *params, max(limit * 6, 40)]).fetchall()
            else:
                sql = f"""
                    SELECT a.*, 0.0 AS bm25_raw
                    FROM assets a
                    WHERE {where_sql}
                    ORDER BY a.quality_score DESC, a.use_count ASC
                    LIMIT ?
                """
                rows = conn.execute(sql, [*params, max(limit * 4, 30)]).fetchall()

            # 预取所有命中素材的在线物理路径
            shas = [r["sha256"] for r in rows]
            paths_by_sha: dict[str, tuple[str, str]] = {}
            segments_by_sha: dict[str, list[dict[str, Any]]] = {}
            if shas:
                sha_ph = ",".join("?" for _ in shas)
                path_rows = conn.execute(
                    f"""
                    SELECT ap.sha256, ap.mount_id, ap.rel_path, m.root_path
                    FROM asset_paths ap
                    JOIN mounts m ON m.mount_id = ap.mount_id
                    WHERE ap.sha256 IN ({sha_ph}) AND ap.mount_id IN ({mount_placeholders})
                    ORDER BY CASE WHEN ap.mount_id IN ('personal', 'flywheel') THEN 0 ELSE 1 END
                    """,
                    [*shas, *online_mounts],
                ).fetchall()
                for pr in path_rows:
                    sha = pr["sha256"]
                    if sha not in paths_by_sha:
                        full = str(Path(pr["root_path"]) / pr["rel_path"])
                        paths_by_sha[sha] = (pr["mount_id"], full)
                query_terms = set(tokenize_zh_for_fts(query).split())
                context_terms = set(tokenize_zh_for_fts(context_summary or "").split())
                for row in conn.execute(
                    f"SELECT * FROM asset_segments WHERE asset_sha256 IN ({sha_ph}) ORDER BY start_ms",
                    shas,
                ):
                    segment = dict(row)
                    tags = json.loads(segment.pop("tags_zh_json"))
                    terms = set(tokenize_zh_for_fts(segment["visual_summary_zh"], tags).split())
                    segment["tags_zh"] = tags
                    segment["reusable_as_distinct_shot"] = bool(segment["reusable_as_distinct_shot"])
                    segment["query_matches"] = len(terms & query_terms)
                    if context_terms:
                        segment["best_match_topics"] = [
                            tag for tag in tags if context_terms.intersection(tokenize_zh_for_fts(tag).split())
                        ]
                    segments_by_sha.setdefault(row["asset_sha256"], []).append(segment)

        if not rows:
            return []

        # BM25 归一化（SQLite bm25 越小越相关，通常为负数）
        raw_bm25s = [float(r["bm25_raw"]) for r in rows]
        best_bm25 = min(raw_bm25s)
        worst_bm25 = max(raw_bm25s)
        span = worst_bm25 - best_bm25

        pref_mood_set = {m.strip().lower() for m in preferred_moods if m.strip()}
        pref_tone_low = preferred_tone.strip().lower() if preferred_tone else None

        scored: list[dict[str, Any]] = []
        for r in rows:
            sha = r["sha256"]
            resolved_info = paths_by_sha.get(sha)
            if resolved_info is None:
                continue
            mount_used, abs_path = resolved_info

            crop_loss = self._compute_crop_loss(float(r["aspect_ratio"]), target_ar) if target_ar else 0.0
            if target_ar is not None and crop_loss > max_crop_loss:
                continue

            bm25_raw = float(r["bm25_raw"])
            if fts_expr:
                if span > 1e-9:
                    bm25_norm = 0.35 + 0.65 * ((worst_bm25 - bm25_raw) / span)
                else:
                    bm25_norm = 0.92
            else:
                bm25_norm = 0.55

            moods = set(json.loads(r["mood_json"] or "[]"))
            mood_score = 0.5
            if pref_mood_set or pref_tone_low:
                parts = []
                if pref_mood_set:
                    parts.append(1.0 if (moods & pref_mood_set) else 0.25)
                if pref_tone_low:
                    parts.append(1.0 if str(r["color_tone"] or "").lower() == pref_tone_low else 0.3)
                mood_score = sum(parts) / len(parts)

            local_bonus = 1.0 if r["source_type"] in {"local_personal", "local_team"} else 0.85
            recency_pen = self._recency_penalty(int(r["use_count"]), r["last_used_at"])
            quality = float(r["quality_score"] or 3.5)

            total_score = (
                45.0 * bm25_norm
                + 15.0 * (1.0 - crop_loss)
                + 12.0 * (quality / 5.0)
                + 10.0 * mood_score
                + 10.0 * local_bonus
                - recency_pen
            )
            segments = segments_by_sha.get(sha, [])
            segments.sort(key=lambda s: (-s["query_matches"], -len(s.get("best_match_topics", [])), s["start_ms"]))
            if segments and segments[0]["query_matches"]:
                total_score += min(3, len(segments[0].get("best_match_topics", [])))
            total_score = round(max(0.0, min(100.0, total_score)), 2)

            thumb_rel = r["thumb_strip_rel"]
            thumb_abs = str(self.thumbs_dir / thumb_rel) if thumb_rel and (self.thumbs_dir / thumb_rel).is_file() else None

            scored.append(
                {
                    "sha256": sha,
                    "mount_id": mount_used,
                    "local_path": abs_path,
                    "source_type": r["source_type"],
                    "media_type": r["media_type"],
                    "width": int(r["width"]),
                    "height": int(r["height"]),
                    "aspect_ratio": float(r["aspect_ratio"]),
                    "orientation": r["orientation"],
                    "fps": r["fps"],
                    "duration_ms": int(r["duration_ms"]),
                    "needs_tonemap": bool(r["needs_tonemap"]),
                    "thumb_strip_rel": thumb_rel,
                    "thumb_strip_path": thumb_abs,
                    "desc_zh": r["desc_zh"],
                    "desc_en": r["desc_en"],
                    "tags_zh": json.loads(r["tags_zh_json"] or "[]"),
                    "tags_en": json.loads(r["tags_en_json"] or "[]"),
                    "shot_type": r["shot_type"],
                    "camera_motion": r["camera_motion"],
                    "color_tone": r["color_tone"],
                    "mood": list(moods),
                    "quality_score": quality,
                    "tag_status": r["tag_status"],
                    "use_count": int(r["use_count"]),
                    "last_used_at": r["last_used_at"],
                    "crop_loss": round(crop_loss, 4),
                    "recency_penalty": round(recency_pen, 2),
                    "score": total_score,
                    "segments": segments,
                    "attribution": json.loads(r["attribution_json"]) if r["attribution_json"] else None,
                }
            )

        scored.sort(key=lambda item: (-item["score"], item["use_count"], item["sha256"]))
        return scored[: max(1, int(limit))]

    # -------- 使用记录与飞轮沉淀 --------

    def record_usage(
        self,
        sha256: str,
        *,
        project_id: str,
        slot_id: str,
        used_at: str | None = None,
    ) -> None:
        """登记素材在某项目中的使用记录，用于同项目零重复与跨项目近期衰减。"""

        ts = used_at or _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO usage_history (sha256, project_id, slot_id, used_at) VALUES (?, ?, ?, ?)",
                (sha256, project_id, slot_id, ts),
            )
            conn.execute(
                "UPDATE assets SET use_count = use_count + 1, last_used_at = ?, updated_at = ? WHERE sha256 = ?",
                (ts, ts, sha256),
            )

    def ingest_flywheel_asset(
        self,
        src_path: str | Path,
        *,
        slug: str,
        source_type: str,
        tags: Mapping[str, Any],
        attribution: Mapping[str, Any] | None = None,
        project_id: str | None = None,
        slot_id: str | None = None,
        prober: Callable[[Path], MediaMeta] | None = None,
        thumb_extractor: Callable[[Path, str, Path, MediaMeta], Path] | None = None,
    ) -> dict[str, Any]:
        """飞轮沉淀：将已锁定下载的在线高清素材归档至 media/flywheel/YYYY/MM/ 并复用标签入 FTS5。"""

        src = Path(src_path).expanduser().resolve()
        if not src.is_file():
            raise FileNotFoundError(f"待飞轮归档素材不存在: {src}")

        sha = file_sha256(src)
        safe_slug = re.sub(r"[^a-zA-Z0-9_\-]+", "_", str(slug or "clip")).strip("_")[:40] or "clip"
        now_dt = datetime.now(timezone.utc).astimezone()
        rel_dir = Path(f"{now_dt.year:04d}") / f"{now_dt.month:02d}"
        dest_dir = self.media_flywheel_dir / rel_dir
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_name = f"{sha[:12]}_{safe_slug}{src.suffix.lower() or '.mp4'}"
        dest_path = dest_dir / dest_name
        if not dest_path.is_file():
            shutil.copy2(src, dest_path)

        probe_fn = prober or probe_media_file
        meta = probe_fn(dest_path)

        thumb_fn = thumb_extractor or (
            lambda p, s, troot, m: extract_three_frame_strip(p, sha256=s, thumbs_root=troot, meta=m)
        )
        strip_path = thumb_fn(dest_path, sha, self.thumbs_dir, meta)
        try:
            thumb_rel = strip_path.relative_to(self.thumbs_dir).as_posix()
        except ValueError:
            thumb_rel = strip_path.name

        clean_tags = sanitize_vlm_tags(tags)
        st = dest_path.stat()
        rel_path = (rel_dir / dest_name).as_posix()
        now = _utc_now_iso()

        with self._connect() as conn:
            self._upsert_asset_conn(
                conn,
                sha256=sha,
                meta=meta,
                source_type=source_type,
                thumb_strip_rel=thumb_rel,
                tags=clean_tags,
                attribution=attribution,
                now=now,
            )
            conn.execute(
                """
                INSERT INTO asset_paths (sha256, mount_id, rel_path, file_size, mtime_ns)
                VALUES (?, 'flywheel', ?, ?, ?)
                ON CONFLICT(mount_id, rel_path) DO UPDATE SET
                    sha256 = excluded.sha256,
                    file_size = excluded.file_size,
                    mtime_ns = excluded.mtime_ns
                """,
                (sha, rel_path, st.st_size, st.st_mtime_ns),
            )

        if project_id and slot_id:
            self.record_usage(sha, project_id=project_id, slot_id=slot_id, used_at=now)

        return {
            "sha256": sha,
            "local_lib_asset_id": f"lib_{sha[:12]}",
            "flywheel_path": str(dest_path),
            "rel_path": rel_path,
            "thumb_strip_rel": thumb_rel,
            "width": meta.width,
            "height": meta.height,
            "duration_ms": meta.duration_ms,
        }

    # -------- API 缓存、限流状态与运维统计 --------

    def get_api_cache(self, cache_key: str, *, now_epoch: int | None = None) -> dict[str, Any] | None:
        now = int(time.time()) if now_epoch is None else int(now_epoch)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT payload, fetched_at, ttl_seconds FROM api_cache WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
        if row is None:
            return None
        if int(row["fetched_at"]) + int(row["ttl_seconds"]) < now:
            return None
        try:
            return json.loads(row["payload"])
        except json.JSONDecodeError:
            return None

    def set_api_cache(
        self,
        cache_key: str,
        *,
        provider: str,
        payload: Any,
        ttl_seconds: int = 86400,
        now_epoch: int | None = None,
    ) -> None:
        now = int(time.time()) if now_epoch is None else int(now_epoch)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO api_cache (cache_key, provider, payload, fetched_at, ttl_seconds)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    provider = excluded.provider,
                    payload = excluded.payload,
                    fetched_at = excluded.fetched_at,
                    ttl_seconds = excluded.ttl_seconds
                """,
                (cache_key, provider, json.dumps(payload, ensure_ascii=False), now, int(ttl_seconds)),
            )

    def get_rate_limit(self, provider: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT provider, remaining, reset_epoch, circuit_until FROM rate_limit_state WHERE provider = ?",
                (provider,),
            ).fetchone()
        return dict(row) if row is not None else None

    def update_rate_limit(
        self,
        provider: str,
        *,
        remaining: int | None = None,
        reset_epoch: int | None = None,
        circuit_until: int | None = None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO rate_limit_state (provider, remaining, reset_epoch, circuit_until)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(provider) DO UPDATE SET
                    remaining = COALESCE(excluded.remaining, rate_limit_state.remaining),
                    reset_epoch = COALESCE(excluded.reset_epoch, rate_limit_state.reset_epoch),
                    circuit_until = COALESCE(excluded.circuit_until, rate_limit_state.circuit_until)
                """,
                (provider, remaining, reset_epoch, circuit_until or 0),
            )

    def get_asset(self, sha256: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM assets WHERE sha256 = ?", (sha256,)).fetchone()
            if row is None:
                return None
            paths = [
                dict(p)
                for p in conn.execute(
                    "SELECT mount_id, rel_path, file_size, mtime_ns FROM asset_paths WHERE sha256 = ?",
                    (sha256,),
                ).fetchall()
            ]
        data = dict(row)
        data["paths"] = paths
        data["tags_zh"] = json.loads(data.pop("tags_zh_json") or "[]")
        data["tags_en"] = json.loads(data.pop("tags_en_json") or "[]")
        data["dominant_colors"] = json.loads(data.pop("dominant_colors_json") or "[]")
        data["mood"] = json.loads(data.pop("mood_json") or "[]")
        return data

    def stats(self, *, mount_id: str | None = None) -> dict[str, Any]:
        with self._connect() as conn:
            if mount_id:
                rows = conn.execute(
                    """
                    SELECT DISTINCT a.sha256, a.orientation, a.media_type, a.source_type, a.tag_status
                    FROM assets a
                    JOIN asset_paths ap ON a.sha256 = ap.sha256
                    WHERE ap.mount_id = ?
                    """,
                    (mount_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT sha256, orientation, media_type, source_type, tag_status FROM assets"
                ).fetchall()

        by_orient = {"portrait": 0, "landscape": 0, "square": 0}
        by_media = {"video": 0, "image": 0}
        flywheel_count = 0
        for r in rows:
            by_orient[r["orientation"]] = by_orient.get(r["orientation"], 0) + 1
            by_media[r["media_type"]] = by_media.get(r["media_type"], 0) + 1
            if str(r["source_type"]).startswith("stock_"):
                flywheel_count += 1

        return {
            "library_dir": str(self.root),
            "total_assets": len(rows),
            "by_orientation": by_orient,
            "by_media_type": by_media,
            "flywheel_assets": flywheel_count,
            "mounts": self.list_mounts(),
        }

    def prune(self, *, dry_run: bool = False, clean_cache: bool = False) -> dict[str, Any]:
        """清理失效路径映射（仅针对在线挂载）与过期 API 缓存。"""

        removed_paths: list[dict[str, str]] = []
        expired_cache = 0
        mounts = {m["mount_id"]: m for m in self.list_mounts()}
        now = int(time.time())

        with self._connect() as conn:
            path_rows = conn.execute("SELECT sha256, mount_id, rel_path FROM asset_paths").fetchall()
            for pr in path_rows:
                m = mounts.get(pr["mount_id"])
                if not m or not m["online"]:
                    continue
                full = Path(m["root_path"]) / pr["rel_path"]
                if not full.exists():
                    removed_paths.append({"mount_id": pr["mount_id"], "rel_path": pr["rel_path"]})
                    if not dry_run:
                        conn.execute(
                            "DELETE FROM asset_paths WHERE mount_id = ? AND rel_path = ?",
                            (pr["mount_id"], pr["rel_path"]),
                        )

            if clean_cache:
                expired_cache = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM api_cache WHERE fetched_at + ttl_seconds < ?",
                        (now,),
                    ).fetchone()[0]
                )
                if not dry_run:
                    conn.execute("DELETE FROM api_cache WHERE fetched_at + ttl_seconds < ?", (now,))

        return {
            "dry_run": dry_run,
            "removed_paths": removed_paths,
            "expired_cache_entries": expired_cache,
        }


__all__ = [
    "ALLOWED_MEDIA_EXTENSIONS",
    "BrollLibrary",
    "DEFAULT_LIBRARY_DIR",
    "IMAGE_EXTENSIONS",
    "MIN_VIDEO_DURATION_MS",
    "MediaMeta",
    "ScanSummary",
    "VIDEO_EXTENSIONS",
    "build_fts_match_query",
    "classify_orientation",
    "extract_heuristic_tags",
    "extract_three_frame_strip",
    "parse_ffprobe_payload",
    "probe_media_file",
    "resolve_library_dir",
    "sanitize_vlm_tags",
    "tokenize_en_for_fts",
    "tokenize_zh_for_fts",
]
