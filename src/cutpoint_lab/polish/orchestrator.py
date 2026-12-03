from __future__ import annotations

__doc__ = """`video-polish` 总控编排与单遍 FFmpeg 复杂滤镜合成管线（Layer 1 零重依赖）。

核心职责：
1. 双入口归一化（`PolishInputContext`）：同时兼容 `talkcut` 产出的 `handoff.json (v1)` 与任意外部 `MP4 (+ 可选 SRT)`；
2. 旁路契约与三维风格包解析：自动发现 `brand_profile` / `polish_style_state.json` / `camera_plan` / `broll_plan`[仅 `status=="locked"` 且 `assets_ready==True`] / `overlay_spec` / `sfx_plan` (v1/v2) / BGM，并通过 `resolve_effective_plan` 产出确定性 `effective_plan`；
3. 通过 `PluginRunner` 隔离调度 `visual_ass`（`render_track_a`） / `overlay_bridge` / `sfx_engine`（`plan` & `mix`，全栈唯一音频终混母带路径） / `cover_engine` / `camera_cv` / `nle_export`，
   并在 `camera_cv` 缺依赖（退出码 10）时自动回退 Tier 1 `light-director`；
4. 单遍 FFmpeg 复杂滤镜图编译落盘 `filter_complex.txt`（严格 Z-Order、`letterbox_blur` 模糊自填充空镜视窗、`tpad` 在 `ass` 之前、`title_enable_from_ms` 正文起显顶标、外接 `sfx_engine` 终混母带音频、特写段及 `picture_locked` 禁用跳切推近、仅音频变更 100% 走 `-c:v copy` 零重编码快路径）；
5. 支持 `--preview-window` 极速短窗预演、SHA-256 阶段增量缓存（`.state.json`）、渲染后机器质检（`-xerror` + `ebur128` + `bt709`）与
   `talkcut.polish_manifest/v1` 强校验落盘（四态硬隔离，`human_review` 永不自动通过）。
"""

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
import concurrent.futures
import copy
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import functools
import hashlib
import json
import math
import os
from pathlib import Path
import re
import statistics
import subprocess
import time
from typing import Any, Literal

from ..brand_profile import brand_slice_hash, deep_merge, load_brand_profile
from ..cover_brief import DEFAULT_COVER_TEMPLATE, load_cover_selection, normalize_multiline_text
from ..contracts import (
    SCHEMA_BROLL_PLAN,
    SCHEMA_CAMERA_PLAN,
    SCHEMA_HANDOFF,
    SCHEMA_OVERLAY_SPEC,
    SCHEMA_POLISH_MANIFEST,
    SCHEMA_SFX_PLAN,
    SCHEMA_SFX_PLAN_V2,
    atomic_write_json,
    canonical_sha256,
    compute_stage_fingerprint,
    file_sha256,
    normalize_schema_version,
    read_json,
    upgrade_sfx_plan_v1_to_v2,
    validate_contract,
)
from ..cut_resolver import (
    CutLockTimeoutError,
    check_broll_plan_freshness,
    cut_write_lock,
    resolve_cut,
)
from ..hw_encoder import filter_complex_script_flag, pick_video_encoder
from ..plugin_runner import PluginError, PluginExitCode, PluginResult, PluginRunner
from ..style_pack import (
    DEFAULT_STYLE_PACK_ID,
    SCENE_FORMATS,
    compute_bgm_confirm_sha256,
    resolve_effective_plan,
)
from .copy_sheet import (
    CAMERA_FILENAME_RE,
    compute_overlay_copy_sha256,
    export_copy_sheet,
    verify_copy_confirmation,
)
from .gate2_snapshot import (
    compute_overlay_window_fingerprint,
    discover_effective_multicam_plan,
    is_overlay_visual_qc_rejection,
    overlay_spec_has_visual_events,
    retime_multicam_plan_for_preview,
    summarize_multicam_plan_for_fingerprint,
    verify_locked_subtitle_diff_integrity,
    verify_overlay_render_windows_cache,
)
from .light_director import (
    build_camera_filtergraph,
    build_center_camera_plan,
    detect_framing_recommendation,
    even_floor,
    even_round,
    generate_light_director_plan,
    normalize_aspect_label,
    resolve_target_size,
    validate_camera_plan,
)
from .machine_qc import (
    _EBUR128_I_RE,
    _EBUR128_PEAK_RE,
    probe_media_info as _probe_media_info_impl,
    run_machine_qc as _run_machine_qc_impl,
)
from .review_dashboard import build_review_dashboard
from .subtitle_polisher import (
    DEFAULT_MAX_CHARS_PER_LINE,
    DEFAULT_MIN_BACKCHANNEL_MS,
    polish_subtitles,
    render_diff_markdown,
    write_polish_diff_json,
    write_polished_srt,
)


_SRT_TIME_RE = re.compile(
    r"^\s*(\d{2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2})[,.](\d{3})\s*$"
)
_ASS_CONTROL_RE = re.compile(r"[{}\\]")
_HEX_COLOR_RE = re.compile(r"^(?:#|0[xX])([0-9A-Fa-f]{6})$")
_STATIC_IMAGE_EXTS: frozenset[str] = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"})
_VISUAL_HARD_ERROR_CODES: frozenset[str] = frozenset(
    {
        "SAFE_AREA_VIOLATION",
        "TITLE_EXCEEDS_SAFE_WIDTH",
        "CHAPTER_LABEL_OVERFLOW",
        "LAYOUT_OVERFLOW",
    }
)

_ORCHESTRATOR_ALGO_VERSION = "polish-v3.3"
_DEFAULT_BRAND_PLACEHOLDERS: frozenset[str] = frozenset(
    {"default", "default brand", "默认品牌", "默认品牌配置"}
)
_FFMPEG_FILTER_CACHE: dict[tuple[str, str], bool] = {}

_VALID_STYLE_AUDIO_TWEAK_KEYS: frozenset[str] = frozenset(
    {
        "gain_mode",
        "bgm_mode",
        "dry_windows_enabled",
        "overlay_sfx_enabled",
        "transition_whoosh_scope",
        "target_lufs",
        "true_peak_dbtp",
        "outro_fade_sec",
    }
)


def _ffmpeg_supports_filter(ffmpeg_bin: str, filter_name: str) -> bool:
    """缓存探测指定 ffmpeg 二进制是否编入了目标滤镜（如 libass `ass`）。"""

    key = (str(ffmpeg_bin), str(filter_name))
    if key in _FFMPEG_FILTER_CACHE:
        return _FFMPEG_FILTER_CACHE[key]
    try:
        proc = subprocess.run(
            [ffmpeg_bin, "-hide_banner", "-filters"],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=15,
        )
        supported = proc.returncode == 0 and (f" {filter_name} " in (proc.stdout or ""))
    except (OSError, subprocess.SubprocessError):
        supported = False
    _FFMPEG_FILTER_CACHE[key] = supported
    return supported


class PolishError(RuntimeError):
    """`video-polish` 总控校验或执行失败异常。"""

    def __init__(self, message: str, *, exit_code: int | None = None) -> None:
        super().__init__(message)
        self.exit_code = exit_code


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _rel_posix(target: Path, base: Path) -> str:
    try:
        return target.resolve().relative_to(base.resolve()).as_posix()
    except ValueError:
        return os.path.relpath(str(target), str(base)).replace("\\", "/")


def _escape_ffmpeg_filter_path(path: str | Path) -> str:
    """安全转义 FFmpeg 单引号 filter 参数内的路径特殊字符（反斜杠、冒号、单引号）。"""

    text = Path(path).as_posix()
    text = text.replace("\\", "\\\\")
    text = text.replace(":", "\\:")
    # FFmpeg av_get_token 单引号字符串内用 '\'' 断开重拼表达字面单引号
    text = text.replace("'", "'\\''")
    return text


def _sanitize_ffmpeg_hex_color(color: Any, *, default: str = "#0E0D0C") -> str:
    """严格校验 6 位十六进制颜色值，阻断非法字符注入 FFmpeg 滤镜表达式。"""

    raw = str(color or "").strip()
    m = _HEX_COLOR_RE.fullmatch(raw)
    if m:
        return f"#{m.group(1).upper()}"
    return default


def _format_ffmpeg_color_0x(color: Any, *, default: str = "#0E0D0C") -> str:
    clean = _sanitize_ffmpeg_hex_color(color, default=default)
    return "0x" + clean[1:]


def _db_to_linear(db: float) -> float:
    return round(10.0 ** (float(db) / 20.0), 6)


# ============ 媒体探测与严格 SRT 校验 ============


def probe_media_info(
    video_path: str | Path,
    *,
    ffprobe_bin: str = "ffprobe",
) -> dict[str, Any]:
    """使用 `ffprobe` 探测媒体宽高、帧率、时长、色彩空间与音轨存在性（委托 `polish.machine_qc` 保持向后兼容）。"""

    return _probe_media_info_impl(
        video_path,
        ffprobe_bin=ffprobe_bin,
        subprocess_run=subprocess.run,
        error_cls=PolishError,
    )


def parse_and_validate_srt(
    srt_path: str | Path,
    *,
    duration_ms: int | None = None,
) -> list[dict[str, Any]]:
    """严格解析并校验外部 SRT：拦截时间倒挂、相邻重叠、越界与裸 ASS 控制符 `{}\\`。"""

    spath = Path(srt_path)
    if not spath.is_file():
        raise PolishError(f"SRT 字幕文件不存在: {spath}")

    raw_text = spath.read_text(encoding="utf-8-sig")
    blocks = re.split(r"\r?\n\r?\n+", raw_text.strip())
    segments: list[dict[str, Any]] = []
    prev_end_ms = -1

    for idx, block in enumerate(blocks, start=1):
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if not lines:
            continue
        # 跳过纯数字序号行
        time_line_idx = 0
        if lines[0].isdigit() and len(lines) >= 2:
            time_line_idx = 1

        match = _SRT_TIME_RE.match(lines[time_line_idx])
        if not match:
            raise PolishError(f"SRT 第 {idx} 条时间轴格式非法: {lines[time_line_idx]!r}")

        sh, sm, ss, sms, eh, em, es, ems = (int(g) for g in match.groups())
        start_ms = ((sh * 3600 + sm * 60 + ss) * 1000) + sms
        end_ms = ((eh * 3600 + em * 60 + es) * 1000) + ems

        if end_ms <= start_ms:
            raise PolishError(f"SRT 第 {idx} 条起止时间非法: {start_ms}ms -> {end_ms}ms")
        if prev_end_ms > 0 and start_ms < prev_end_ms:
            raise PolishError(
                f"SRT 第 {idx} 条时间戳与前一条重叠: start_ms={start_ms} < prev_end_ms={prev_end_ms}"
            )
        if duration_ms is not None and start_ms > duration_ms + 500:
            raise PolishError(
                f"SRT 第 {idx} 条时间戳越出视频总时长: start_ms={start_ms} > duration_ms={duration_ms}"
            )

        text_lines = lines[time_line_idx + 1 :]
        text = " ".join(text_lines).strip()
        if not text:
            raise PolishError(f"SRT 第 {idx} 条字幕正文为空")
        if _ASS_CONTROL_RE.search(text):
            raise PolishError(f"SRT 第 {idx} 条包含非法裸 ASS 控制字符 ({{, }}, \\): {text!r}")

        prev_end_ms = end_ms
        segments.append(
            {
                "id": f"seg_{len(segments) + 1:04d}",
                "start_ms": start_ms,
                "end_ms": end_ms,
                "text": text,
                "tokens": [],
            }
        )

    return segments


# ============ 1.1 双入口归一化 PolishInputContext ============


@dataclass(frozen=True)
class PolishInputContext:
    """`pe polish` 归一化后的只读输入上下文（统一封装 handoff 模式与外部 MP4 模式）。"""

    mode: Literal["from_handoff", "standalone_video"]
    project_id: str
    cut_name: str
    project_dir: Path
    polish_dir: Path
    handoff_path: Path | None
    handoff_sha256: str | None
    video_path: Path
    video_sha256: str
    srt_path: Path | None
    srt_sha256: str | None
    width: int
    height: int
    fps: float
    duration_ms: int
    has_audio: bool
    speed: float
    source_video_path: Path | None
    source_spans: list[dict[str, Any]]
    cuts: list[dict[str, Any]]
    cuts_ms: list[int]
    chapters: list[dict[str, Any]]
    quotes: list[dict[str, Any]]
    speakers: list[dict[str, Any]]
    segments: list[dict[str, Any]]
    theme: dict[str, Any]
    upstream_qc: dict[str, Any]
    visual_only: bool = False
    needs_transcribe: bool = False
    discovered_sidecars: dict[str, Path | None] = field(default_factory=dict)
    handoff: dict[str, Any] | None = None


def discover_sidecars(
    project_dir: Path,
    polish_dir: Path,
    *,
    brand_arg: str | None = None,
    handoff_brand_id: str | None = None,
    camera_plan_arg: str | Path | None = None,
    multicam_plan_arg: str | Path | None = None,
    broll_plan_arg: str | Path | None = None,
    overlay_spec_arg: str | Path | None = None,
    sfx_plan_arg: str | Path | None = None,
    bgm_arg: str | Path | None = None,
    brands_dir: str | Path | None = None,
    handoff: Mapping[str, Any] | None = None,
    handoff_sha256: str | None = None,
    expected_duration_ms: int | None = None,
) -> dict[str, Any]:
    """按「CLI 显式参数 > Cut 级 polish_style_state.json > handoff / 项目同级文件 > 全局默认」优先级探测旁路文件。

    严格规则：
    - `broll_plan.json` 必须同时满足：契约合法 + 未相对当前 `handoff.json` 过期 (`stale`) +
      `status == "locked"` 且 `assets_ready == True`，否则拒绝合入（显式 `--broll-plan` 过期直接抛 `PolishError`，
      自动探测过期置为 `None` 并记入 `skipped_reasons["broll_plan"]` 标注 `stale`）。
    """

    def _first_existing(explicit: str | Path | None, candidates: Sequence[Path]) -> Path | None:
        if explicit is not None:
            p = Path(explicit).expanduser()
            if not p.is_file():
                raise PolishError(f"显式指定的旁路文件不存在: {p}")
            return p
        for cand in candidates:
            if cand.is_file():
                return cand
        return None

    skipped_reasons: dict[str, str] = {}

    # 优先读取 Cut/项目级风格与 BGM 状态文件，保证品牌选择按 CLI > Cut 状态 > handoff > 默认 生效（P1-05）
    style_state_path = _first_existing(
        None,
        [project_dir / "polish_style_state.json", polish_dir / "polish_style_state.json"],
    )
    style_state_data: dict[str, Any] | None = None
    if style_state_path is not None:
        try:
            raw_ss = read_json(style_state_path)
            if isinstance(raw_ss, Mapping):
                style_state_data = dict(raw_ss)
        except (OSError, ValueError) as exc:
            skipped_reasons["polish_style_state"] = f"polish_style_state.json 解析失败，已跳过: {exc}"

    state_brand_id: str | None = None
    if isinstance(style_state_data, Mapping):
        raw_sb = style_state_data.get("brand_id")
        if isinstance(raw_sb, str) and raw_sb.strip() and raw_sb.strip() != "default":
            state_brand_id = raw_sb.strip()

    cli_brand_id = brand_arg.strip() if isinstance(brand_arg, str) and brand_arg.strip() else None
    hf_brand_id = handoff_brand_id.strip() if isinstance(handoff_brand_id, str) and handoff_brand_id.strip() else None
    effective_brand_arg = cli_brand_id or state_brand_id or hf_brand_id

    brand_profile = load_brand_profile(
        effective_brand_arg,
        project_dir=project_dir,
        brands_dir=brands_dir,
    )

    camera_path = _first_existing(
        camera_plan_arg,
        [polish_dir / "camera_plan.json", project_dir / "camera_plan.json"],
    )
    broll_candidate = _first_existing(
        broll_plan_arg,
        [project_dir / "broll" / "broll_plan.json", polish_dir / "broll_plan.json", project_dir / "broll_plan.json"],
    )
    overlay_path = _first_existing(
        overlay_spec_arg,
        [polish_dir / "overlay_spec.json", project_dir / "overlay_spec.json"],
    )
    sfx_path = _first_existing(
        sfx_plan_arg,
        [polish_dir / "sfx_plan.json", project_dir / "sfx_plan.json"],
    )

    # 校验并筛选 broll_plan：先验 schema，再强校验 handoff_sha256 拦截过期 (stale) 空镜，最后验 locked & assets_ready
    broll_path: Path | None = None
    broll_data: dict[str, Any] | None = None
    if broll_candidate is not None:
        raw_broll = read_json(broll_candidate)
        errs = validate_contract(raw_broll, SCHEMA_BROLL_PLAN)
        if errs:
            skipped_reasons["broll_plan"] = f"broll_plan 契约校验失败: {'; '.join(errs)}"
        else:
            broll_freshness = check_broll_plan_freshness(
                raw_broll,
                handoff=handoff,
                handoff_sha256=handoff_sha256,
            )
            if broll_freshness["is_stale"]:
                stale_msg = str(
                    broll_freshness["reason"]
                    or "broll_plan 已过期 (stale): handoff_sha256 与当前 handoff.json 不匹配"
                )
                if broll_plan_arg is not None:
                    raise PolishError(
                        f"显式传入的 --broll-plan 已过期 (stale)，拒绝将旧时间轴空镜合入新底片：{stale_msg}",
                        exit_code=3,
                    )
                skipped_reasons["broll_plan"] = stale_msg
            elif raw_broll.get("status") != "locked" or raw_broll.get("assets_ready") is not True:
                skipped_reasons["broll_plan"] = (
                    f"broll_plan 未锁定或素材未就绪 (status={raw_broll.get('status')!r}, assets_ready={raw_broll.get('assets_ready')!r})，零开销跳过"
                )
            else:
                broll_path = broll_candidate
                broll_data = raw_broll

    overlay_data: dict[str, Any] | None = None
    if overlay_path is not None:
        raw_ov = overlay_path.read_text(encoding="utf-8").strip()
        parsed_ov = json.loads(raw_ov) if raw_ov else {}
        if overlay_spec_arg is None and parsed_ov == {}:
            overlay_path = None
        else:
            errs = validate_contract(parsed_ov, SCHEMA_OVERLAY_SPEC)
            if errs:
                raise PolishError(f"overlay_spec.json 契约校验失败: {'; '.join(errs)}")
            overlay_data = parsed_ov

    sfx_data: dict[str, Any] | None = None
    if sfx_path is not None:
        raw_sfx = read_json(sfx_path)
        raw_sfx_schema = (
            raw_sfx.get("schema_version")
            if isinstance(raw_sfx, Mapping) and raw_sfx.get("schema_version") is not None
            else (raw_sfx.get("schema") if isinstance(raw_sfx, Mapping) else None)
        )
        expected_sfx_schema = (
            SCHEMA_SFX_PLAN_V2
            if normalize_schema_version(raw_sfx_schema) == SCHEMA_SFX_PLAN_V2
            else SCHEMA_SFX_PLAN
        )
        errs = validate_contract(raw_sfx, expected_sfx_schema)
        if errs:
            raise PolishError(f"sfx_plan.json 契约校验失败: {'; '.join(errs)}")
        sfx_data = raw_sfx

    def _resolve_candidate_audio(raw_path: Any) -> Path | None:
        if not isinstance(raw_path, str) or not raw_path.strip():
            return None
        cand = Path(raw_path).expanduser()
        if not cand.is_absolute():
            cand = (project_dir / cand).resolve()
        return cand if cand.is_file() else None

    # BGM 优先级：CLI --bgm > polish_style_state.bgm_config > sfx_plan.bgm_segments / bgm.track_path > brand_profile
    bgm_explicit = bgm_arg is not None
    bgm_path: Path | None = None
    style_bgm_cfg = (
        style_state_data.get("bgm_config")
        if isinstance(style_state_data, Mapping) and isinstance(style_state_data.get("bgm_config"), Mapping)
        else None
    )
    style_bgm_disabled = isinstance(style_bgm_cfg, Mapping) and (
        style_bgm_cfg.get("no_bgm") is True
        or str(style_bgm_cfg.get("bgm_mode") or "").strip().lower() == "none"
    )
    if bgm_arg is not None:
        bp = Path(bgm_arg).expanduser()
        if not bp.is_file():
            raise PolishError(f"指定的 BGM 文件不存在: {bp}")
        bgm_path = bp
    elif style_bgm_disabled:
        bgm_path = None
    elif isinstance(style_bgm_cfg, Mapping):
        cand = _resolve_candidate_audio(style_bgm_cfg.get("bgm_path") or style_bgm_cfg.get("track_path"))
        if cand is None and isinstance(style_bgm_cfg.get("bgm_segments"), list):
            for seg in style_bgm_cfg["bgm_segments"]:
                if isinstance(seg, Mapping):
                    cand = _resolve_candidate_audio(seg.get("track_path"))
                    if cand is not None:
                        break
        bgm_path = cand
    if bgm_path is None and not bgm_explicit and not style_bgm_disabled:
        if sfx_data and isinstance(sfx_data.get("bgm_segments"), list):
            for seg in sfx_data["bgm_segments"]:
                if isinstance(seg, Mapping):
                    cand = _resolve_candidate_audio(seg.get("track_path"))
                    if cand is not None:
                        bgm_path = cand
                        break
        if bgm_path is None and sfx_data and isinstance(sfx_data.get("bgm"), Mapping) and sfx_data["bgm"].get("enabled"):
            bgm_path = _resolve_candidate_audio(sfx_data["bgm"].get("track_path"))
        if bgm_path is None:
            brand_bgm = (brand_profile.get("audio_defaults") or {}).get("bgm_path")
            if isinstance(brand_bgm, str) and brand_bgm.strip():
                cand = Path(brand_bgm).expanduser()
                if cand.is_file():
                    bgm_path = cand

    try:
        multicam_plan_data, multicam_plan_path, mc_warn = discover_effective_multicam_plan(
            project_dir,
            polish_dir,
            handoff=handoff,
            explicit_path=multicam_plan_arg,
            expected_duration_ms=expected_duration_ms,
        )
    except ValueError as exc:
        raise PolishError(str(exc)) from exc
    if mc_warn:
        skipped_reasons["multicam_plan"] = mc_warn

    return {
        "brand_profile": brand_profile,
        "camera_plan_path": camera_path,
        "multicam_plan_path": multicam_plan_path,
        "multicam_plan": multicam_plan_data,
        "broll_plan_path": broll_path,
        "broll_plan": broll_data,
        "overlay_spec_path": overlay_path,
        "overlay_spec": overlay_data,
        "sfx_plan_path": sfx_path,
        "sfx_plan": sfx_data,
        "bgm_path": bgm_path,
        "bgm_explicit": bgm_explicit,
        "style_state_path": style_state_path,
        "style_state": style_state_data,
        "skipped_reasons": skipped_reasons,
    }


_LEGACY_SAMPLED_V1_SAMPLE_BYTES = 2 * 1024 * 1024
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


def _compute_legacy_sampled_v1_fingerprint(
    path: Path,
    *,
    sample_bytes: int = _LEGACY_SAMPLED_V1_SAMPLE_BYTES,
) -> tuple[int, int, str]:
    """复现旧版多机位大文件头/中/尾抽样指纹，仅用于兼容校验历史 sampled-v1: handoff。"""

    st = path.stat()
    size = st.st_size
    chunk_len = max(1, min(int(sample_bytes), size))
    mid_offset = max(0, (size - chunk_len) // 2)
    tail_offset = max(0, size - chunk_len)
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for offset in (0, mid_offset, tail_offset):
            fh.seek(offset)
            remaining = chunk_len
            while remaining > 0:
                buf = fh.read(min(remaining, 1024 * 1024))
                if not buf:
                    break
                digest.update(buf)
                remaining -= len(buf)
    return size, st.st_mtime_ns, digest.hexdigest()


def _verify_legacy_sampled_v1_fingerprint(path: Path, expected: str) -> tuple[bool, str]:
    """校验遗留 `sampled-v1:<size>:<mtime_ns>:<sha256>` 指纹，返回 `(ok, reason)`。"""

    parts = expected.split(":")
    if len(parts) != 4 or parts[0] != "sampled-v1":
        return False, "遗留 sampled-v1 指纹格式非法"
    try:
        exp_size = int(parts[1])
        exp_mtime_ns = int(parts[2])
    except ValueError:
        return False, "遗留 sampled-v1 指纹长度或时间戳字段非法"
    exp_digest = parts[3].strip().lower()
    if not _HEX64_RE.match(exp_digest):
        return False, "遗留 sampled-v1 指纹哈希段非法"

    actual_size, actual_mtime_ns, actual_digest = _compute_legacy_sampled_v1_fingerprint(path)
    if actual_size != exp_size:
        return False, f"文件大小不一致（期望 {exp_size}，实际 {actual_size}）"
    if actual_digest != exp_digest:
        return False, f"抽样内容摘要不一致（期望 {exp_digest[:12]}，实际 {actual_digest[:12]}）"
    if actual_mtime_ns != exp_mtime_ns:
        return False, f"文件修改时间已变化（期望 mtime_ns={exp_mtime_ns}，实际 {actual_mtime_ns}）"
    return True, "legacy_sampled_v1_matched"


def _is_handoff_json_file(path: Path) -> bool:
    return path.is_file() and (
        path.name == "handoff.json"
        or (path.name.startswith("handoff-") and path.suffix.lower() == ".json")
    )


def _find_handoff_in_dir(directory: Path) -> Path | None:
    if not directory.is_dir():
        return None
    latest = directory / "handoff.json"
    if latest.is_file():
        return latest
    versioned = sorted(
        (p for p in directory.glob("handoff-*.json") if p.is_file()),
        key=lambda p: (p.stat().st_mtime_ns, p.name),
        reverse=True,
    )
    return versioned[0] if versioned else None


def _resolve_polish_directory_cut(directory: Path) -> tuple[Path, Path | None, str]:
    """统一使用 `resolve_cut` 解析目录/项目入口的目标 Cut 目录与 `handoff.json`。

    保证写锁目标（`_resolve_orchestrator_lock_dir`）与实际读写目标（`load_polish_input_context`）
    严格遵循同一套 `state.default_cut` 与多机位 Cut 优先级，绝不出现「锁 A 读 B」。
    """

    resolved_dir = directory.resolve(strict=False)
    try:
        resolved_cut = resolve_cut(resolved_dir)
    except (OSError, PermissionError, ValueError):
        return resolved_dir, _find_handoff_in_dir(resolved_dir), "default"
    handoff_file = resolved_cut.handoff_path
    if handoff_file is None:
        handoff_file = _find_handoff_in_dir(resolved_cut.cut_dir)
    return resolved_cut.cut_dir, handoff_file, resolved_cut.cut_name


def load_polish_input_context(
    input_path: str | Path,
    *,
    srt_path: str | Path | None = None,
    visual_only: bool = False,
    rehash: bool = False,
    workdir: str | Path | None = None,
    brand_arg: str | None = None,
    camera_plan_arg: str | Path | None = None,
    multicam_plan_arg: str | Path | None = None,
    broll_plan_arg: str | Path | None = None,
    overlay_spec_arg: str | Path | None = None,
    sfx_plan_arg: str | Path | None = None,
    bgm_arg: str | Path | None = None,
    brands_dir: str | Path | None = None,
    ffprobe_bin: str = "ffprobe",
) -> tuple[PolishInputContext, dict[str, Any]]:
    """双入口归一化加载器：自动识别 `handoff.json` / `handoff-*.json` 模式或外部任意 `MP4 (+ SRT)` 模式。"""

    target = Path(input_path).expanduser().resolve()
    handoff_file: Path | None = None
    if target.is_dir():
        _cut_dir, cand, resolved_cut_name = _resolve_polish_directory_cut(target)
        if cand is not None:
            handoff_file = cand
        else:
            raise PolishError(
                f"目录 {target} (cut={resolved_cut_name}) 中未找到 handoff.json 或 handoff-*.json"
            )
    elif _is_handoff_json_file(target):
        handoff_file = target
    elif not target.is_file():
        raise PolishError(f"输入路径不存在: {target}")

    if handoff_file is not None:
        handoff = read_json(handoff_file)
        errs = validate_contract(handoff, SCHEMA_HANDOFF)
        if errs:
            raise PolishError(f"handoff.json 契约校验失败: {'; '.join(errs)}")

        project_dir = handoff_file.parent
        polish_dir = Path(workdir).expanduser().resolve() if workdir else (project_dir / "polish")
        edited = handoff["edited"]
        vpath = Path(edited["video_rel_path"])
        if not vpath.is_absolute():
            vpath = (project_dir / vpath).resolve()
        if not vpath.is_file():
            raise PolishError(f"handoff.json 引用的 edited 视频不存在: {vpath}")

        actual_video_sha = file_sha256(vpath)
        expected_video_sha = str(
            edited.get("sha256") or (handoff.get("fingerprints") or {}).get("edited_video_sha256") or ""
        ).strip()
        legacy_sha_warning: str | None = None
        if expected_video_sha and not rehash and actual_video_sha != expected_video_sha:
            if expected_video_sha.startswith("sampled-v1:"):
                ok_legacy, legacy_reason = _verify_legacy_sampled_v1_fingerprint(vpath, expected_video_sha)
                if not ok_legacy:
                    raise PolishError(
                        f"edited 视频遗留 sampled-v1 抽样指纹校验失败（{legacy_reason}；"
                        f"当前全量 SHA-256={actual_video_sha[:12]}）："
                        "请重新执行 pe multicam render 写出标准 64 位 SHA-256，或传 rehash=True 强制重算"
                    )
                legacy_sha_warning = (
                    "handoff.json 使用了旧版 sampled-v1 抽样指纹，已通过兼容校验并升级为标准全量 SHA-256；"
                    "建议后续重新运行 pe multicam render 写出标准 64 位 SHA-256。"
                )
            else:
                raise PolishError(
                    f"edited 视频 SHA-256 校验失败（疑似被外部篡改）：期望 {expected_video_sha[:12]}，实际 {actual_video_sha[:12]}（如需强制重算请传 rehash=True）"
                )

        resolved_srt: Path | None = None
        if srt_path is not None:
            resolved_srt = Path(srt_path).expanduser().resolve()
        elif edited.get("srt_rel_path"):
            cand_srt = Path(edited["srt_rel_path"])
            if not cand_srt.is_absolute():
                cand_srt = (project_dir / cand_srt).resolve()
            if cand_srt.is_file():
                resolved_srt = cand_srt
        srt_sha = file_sha256(resolved_srt) if resolved_srt is not None and resolved_srt.is_file() else None

        source_info = handoff.get("source") or {}
        raw_source_path = source_info.get("original_path") or source_info.get("path")
        src_vpath = Path(raw_source_path).expanduser() if isinstance(raw_source_path, str) and raw_source_path else None

        # 读取 cuts 与 cuts_ms
        cuts = [dict(c) for c in (handoff.get("cuts") or []) if isinstance(c, Mapping)]
        cuts_ms = [int(c) for c in (handoff.get("cuts_ms") or [c["timeline_ms"] for c in cuts if "timeline_ms" in c])]

        # 检查是否含音轨（优先从 handoff.audio 推断，避免无谓阻塞；有 ffprobe 也可按需核验）
        has_audio = bool(handoff.get("audio") is not None)
        handoff_file_sha = file_sha256(handoff_file)

        sidecars = discover_sidecars(
            project_dir,
            polish_dir,
            brand_arg=brand_arg,
            handoff_brand_id=handoff.get("brand_id"),
            camera_plan_arg=camera_plan_arg,
            multicam_plan_arg=multicam_plan_arg,
            broll_plan_arg=broll_plan_arg,
            overlay_spec_arg=overlay_spec_arg,
            sfx_plan_arg=sfx_plan_arg,
            bgm_arg=bgm_arg,
            brands_dir=brands_dir,
            handoff=handoff,
            handoff_sha256=handoff_file_sha,
            expected_duration_ms=int(edited["duration_ms"]),
        )
        if legacy_sha_warning:
            sidecars.setdefault("warnings", []).append(legacy_sha_warning)

        ctx = PolishInputContext(
            mode="from_handoff",
            project_id=str(handoff["project_id"]),
            cut_name=str(handoff["cut_name"]),
            project_dir=project_dir,
            polish_dir=polish_dir,
            handoff_path=handoff_file,
            handoff_sha256=handoff_file_sha,
            video_path=vpath,
            video_sha256=actual_video_sha,
            srt_path=resolved_srt,
            srt_sha256=srt_sha,
            width=int(edited["width"]),
            height=int(edited["height"]),
            fps=float(edited.get("fps") or source_info.get("fps") or 30.0),
            duration_ms=int(edited["duration_ms"]),
            has_audio=has_audio,
            speed=float((handoff.get("pacing") or {}).get("speed") or 1.0),
            source_video_path=src_vpath,
            source_spans=[dict(s) for s in (handoff.get("source_spans") or []) if isinstance(s, Mapping)],
            cuts=cuts,
            cuts_ms=cuts_ms,
            chapters=[dict(c) for c in (handoff.get("chapters") or []) if isinstance(c, Mapping)],
            quotes=[dict(q) for q in (handoff.get("quotes") or []) if isinstance(q, Mapping)],
            speakers=[dict(s) for s in (handoff.get("speakers") or []) if isinstance(s, Mapping)],
            segments=[dict(s) for s in (handoff.get("segments") or []) if isinstance(s, Mapping)],
            theme=dict(handoff.get("theme") or {}) if isinstance(handoff.get("theme"), Mapping) else {},
            upstream_qc=dict(handoff.get("qc") or {}) if isinstance(handoff.get("qc"), Mapping) else {},
            visual_only=visual_only,
            needs_transcribe=False,
            discovered_sidecars={
                "camera_plan": sidecars["camera_plan_path"],
                "multicam_plan": sidecars["multicam_plan_path"],
                "broll_plan": sidecars["broll_plan_path"],
                "overlay_spec": sidecars["overlay_spec_path"],
                "sfx_plan": sidecars["sfx_plan_path"],
                "bgm": sidecars["bgm_path"],
            },
            handoff=dict(handoff),
        )
        return ctx, sidecars

    # 模式 2：外部任意 MP4 (+ 可选 SRT) 独立模式
    info = probe_media_info(target, ffprobe_bin=ffprobe_bin)
    video_sha = file_sha256(target)
    project_id = f"{target.stem}-{video_sha[:8]}"
    project_dir = Path(workdir).expanduser().resolve() if workdir else target.parent / f"{target.stem}.talkcut"
    polish_dir = project_dir / "polish"

    resolved_srt = None
    segments: list[dict[str, Any]] = []
    needs_transcribe = False

    if not visual_only:
        if srt_path is not None:
            resolved_srt = Path(srt_path).expanduser().resolve()
        else:
            sibling_srt = target.with_suffix(".srt")
            if sibling_srt.is_file():
                resolved_srt = sibling_srt

        if resolved_srt is not None:
            segments = parse_and_validate_srt(resolved_srt, duration_ms=info["duration_ms"])
        else:
            needs_transcribe = True

    srt_sha = file_sha256(resolved_srt) if resolved_srt is not None and resolved_srt.is_file() else None
    sidecars = discover_sidecars(
        project_dir,
        polish_dir,
        brand_arg=brand_arg,
        camera_plan_arg=camera_plan_arg,
        multicam_plan_arg=multicam_plan_arg,
        broll_plan_arg=broll_plan_arg,
        overlay_spec_arg=overlay_spec_arg,
        sfx_plan_arg=sfx_plan_arg,
        bgm_arg=bgm_arg,
        brands_dir=brands_dir,
        expected_duration_ms=int(info["duration_ms"]),
    )

    ctx = PolishInputContext(
        mode="standalone_video",
        project_id=project_id,
        cut_name="default",
        project_dir=project_dir,
        polish_dir=polish_dir,
        handoff_path=None,
        handoff_sha256=None,
        video_path=target,
        video_sha256=video_sha,
        srt_path=resolved_srt,
        srt_sha256=srt_sha,
        width=info["width"],
        height=info["height"],
        fps=info["fps"],
        duration_ms=info["duration_ms"],
        has_audio=info["has_audio"],
        speed=1.0,
        source_video_path=target,
        source_spans=[
            {
                "span_index": 0,
                "source_start_ms": 0,
                "source_end_ms": info["duration_ms"],
                "out_start_ms": 0,
                "out_end_ms": info["duration_ms"],
                "speed": 1.0,
            }
        ],
        cuts=[],
        cuts_ms=[],
        chapters=[],
        quotes=[],
        speakers=[],
        segments=segments,
        theme={"title": target.stem, "subtitle": "", "summary": ""},
        upstream_qc={
            "machine_qc": {"status": "pending"},
            "semantic_review": {"status": "skipped"},
            "copy_confirmation": {"status": "pending"},
            "human_review": {"status": "pending"},
        },
        visual_only=visual_only,
        needs_transcribe=needs_transcribe,
        discovered_sidecars={
            "camera_plan": sidecars["camera_plan_path"],
            "multicam_plan": sidecars["multicam_plan_path"],
            "broll_plan": sidecars["broll_plan_path"],
            "overlay_spec": sidecars["overlay_spec_path"],
            "sfx_plan": sidecars["sfx_plan_path"],
            "bgm": sidecars["bgm_path"],
        },
    )
    return ctx, sidecars


# ============ 1.4 单遍 FFmpeg 复杂滤镜图构建器 ============


def _resolve_jump_cut_points(
    *,
    duration_ms: int,
    cuts: Sequence[Mapping[str, Any]],
    cuts_ms: Sequence[int],
    zoom_scale: float = 1.14,
) -> list[int]:
    eligible_cuts: list[int] = []
    if cuts:
        for c in cuts:
            kind = str(c.get("kind") or "sentence_cut")
            eligible = c.get("jump_cut_eligible")
            if eligible is False:
                continue
            if eligible is True or kind in {"sentence_cut", "reorder"}:
                t_ms = int(c.get("timeline_ms", 0) or 0)
                if 300 < t_ms < duration_ms - 300:
                    eligible_cuts.append(t_ms)
    else:
        eligible_cuts = [int(t) for t in cuts_ms if 300 < int(t) < duration_ms - 300]

    points = sorted(set(eligible_cuts))
    if not points or zoom_scale <= 1.01:
        return []
    if len(points) > 48:
        points = points[:48]
    return points


def _build_jump_cut_zoom_filters(
    input_label: str,
    output_label: str,
    *,
    duration_ms: int,
    target_w: int,
    target_h: int,
    cuts: Sequence[Mapping[str, Any]],
    cuts_ms: Sequence[int],
    zoom_scale: float = 1.14,
) -> tuple[list[str], list[int]]:
    """构建交替跳切推近 `1.0 ↔ 1.14` 滤镜（默认跳过高频 gap_compact），并返回真实生效切点列表。"""

    points = _resolve_jump_cut_points(
        duration_ms=duration_ms,
        cuts=cuts,
        cuts_ms=cuts_ms,
        zoom_scale=zoom_scale,
    )
    if not points:
        return [f"[{input_label}]null[{output_label}]"], []

    boundaries = [0, *points, duration_ms]
    n_seg = len(boundaries) - 1
    split_labels = "".join(f"[jc_s{i}]" for i in range(n_seg))
    lines = [f"[{input_label}]split={n_seg}{split_labels}"]

    sw = max(target_w, even_round(target_w * zoom_scale))
    sh = max(target_h, even_round(target_h * zoom_scale))
    ox = max(0, even_floor((sw - target_w) / 2.0))
    oy = max(0, even_floor((sh - target_h) * 0.35))

    parts: list[str] = []
    for i in range(n_seg):
        s_s = boundaries[i] / 1000.0
        e_s = boundaries[i + 1] / 1000.0
        pl = f"[jc_p{i}]"
        parts.append(pl)
        if i % 2 == 1:
            lines.append(
                f"[jc_s{i}]trim=start={s_s:.6f}:end={e_s:.6f},setpts=PTS-STARTPTS,"
                f"scale={sw}:{sh}:flags=lanczos,crop={target_w}:{target_h}:{ox}:{oy},setsar=1{pl}"
            )
        else:
            lines.append(f"[jc_s{i}]trim=start={s_s:.6f}:end={e_s:.6f},setpts=PTS-STARTPTS{pl}")
    lines.append(f"{''.join(parts)}concat=n={n_seg}:v=1:a=0[{output_label}]")
    return lines, points


def _build_title_enable_expr(
    title_enable_from_ms: int | None,
    title_disable_from_ms: int | None,
) -> str | None:
    en_ms = int(title_enable_from_ms) if isinstance(title_enable_from_ms, int) and not isinstance(title_enable_from_ms, bool) else 0
    dis_ms = int(title_disable_from_ms) if isinstance(title_disable_from_ms, int) and not isinstance(title_disable_from_ms, bool) else None
    if dis_ms is not None and dis_ms > en_ms:
        return f"between(t,{en_ms / 1000.0:.3f},{dis_ms / 1000.0:.3f})"
    if en_ms > 0:
        return f"gte(t,{en_ms / 1000.0:.3f})"
    return None


def _resolve_valid_overlay_windows(
    overlay_windows: Sequence[Mapping[str, Any]],
    *,
    project_dir: Path | None = None,
) -> list[tuple[Mapping[str, Any], Path]]:
    """筛出磁盘真实存在且非空的 Track B 透明前景窗口文件。"""

    valid: list[tuple[Mapping[str, Any], Path]] = []
    for win in overlay_windows:
        if not isinstance(win, Mapping):
            continue
        wpath_raw = win.get("path") or win.get("output_path") or win.get("output_rel_path")
        if not wpath_raw:
            continue
        wpath = Path(str(wpath_raw))
        if not wpath.is_absolute() and project_dir is not None:
            wpath = (project_dir / wpath).resolve()
        if wpath.is_file() and wpath.stat().st_size > 0:
            valid.append((win, wpath))
    return valid


def _collect_window_event_ids(valid_windows: Sequence[tuple[Mapping[str, Any], Path]]) -> set[str]:
    ids: set[str] = set()
    for win, _ in valid_windows:
        raw_eids = win.get("event_ids")
        if isinstance(raw_eids, Sequence) and not isinstance(raw_eids, (str, bytes)):
            for eid in raw_eids:
                if str(eid).strip():
                    ids.add(str(eid).strip())
        raw_levs = win.get("local_events")
        if isinstance(raw_levs, Sequence) and not isinstance(raw_levs, (str, bytes)):
            for lev in raw_levs:
                if isinstance(lev, Mapping) and str(lev.get("event_id") or "").strip():
                    ids.add(str(lev["event_id"]).strip())
    return ids


def _filter_backed_frosted_regions(
    frosted_regions: Sequence[Mapping[str, Any]],
    valid_windows: Sequence[tuple[Mapping[str, Any], Path]],
    *,
    require_backing: bool = True,
) -> list[dict[str, Any]]:
    """仅保留拥有实际存在 Track B 前景窗口支撑的毛玻璃模糊区，绝不烧出“空毛玻璃方框”。"""

    regions = [dict(r) for r in frosted_regions if isinstance(r, Mapping)]
    if not regions:
        return []
    if not require_backing:
        return regions
    if not valid_windows:
        return []

    valid_event_ids = _collect_window_event_ids(valid_windows)
    valid_ranges: list[tuple[int, int]] = []
    for win, _ in valid_windows:
        ws = int(win.get("start_ms", 0) or 0)
        we = int(win.get("end_ms", ws) or ws)
        if we > ws:
            valid_ranges.append((ws, we))

    kept: list[dict[str, Any]] = []
    for reg in regions:
        reg_eid = str(reg.get("event_id") or "").strip()
        if reg_eid and valid_event_ids:
            if reg_eid in valid_event_ids:
                kept.append(reg)
            continue
        rs = int(reg.get("start_ms", 0) or 0)
        re_ = int(reg.get("end_ms", rs) or rs)
        if re_ > rs and any(rs < we and re_ > ws for ws, we in valid_ranges):
            kept.append(reg)
    return kept


# ============ Sprint 3 护栏：同机位三脚架 crop_x 防抖锁 + 精确帧 PTS 切点吸附 + Track B 字幕让位 ============

_SCDET_PTS_RE = re.compile(r"pts_time:([0-9]+(?:\.[0-9]+)?)")
_SCDET_SCORE_RE = re.compile(r"lavfi\.scd\.score=([0-9]+(?:\.[0-9]+)?)")
_TRACK_B_SUBTITLE_SUPPRESS_KINDS: frozenset[str] = frozenset(
    {
        "popIn",
        "editorialHook",
        "editorial_hook",
        "wordKaraoke",
        "typewriter",
        "highlightPill",
        "qaCard",
    }
)
_TOP_SUBTITLE_BIO_MARKERS: tuple[str, ...] = (
    "CEO",
    "CTO",
    "CFO",
    "COO",
    "创始人",
    "联合创始人",
    "纽交所",
    "上市",
    "孵化器",
    "毕业于",
    "投资人",
    "合伙人",
    "总裁",
    "董事长",
    "教授",
    "博士",
    "主任",
    "学者",
    "总监",
)


def _extract_shot_camera_tag(shot: Mapping[str, Any]) -> tuple[str | None, str | None]:
    """返回 `(physical_camera_tag, speaker_tag)`；区分物理机位标签与说话人标签。"""

    for key in ("camera_id", "angle_id", "angle", "source_camera", "cam_id"):
        val = shot.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip(), None
    for key in ("speaker_id", "speaker"):
        val = shot.get(key)
        if isinstance(val, str) and val.strip():
            return None, val.strip()
    return None, None


def _cluster_indices_by_crop_x(
    items: Sequence[tuple[int, int]],
    *,
    max_span_px: int,
) -> list[list[int]]:
    """按 `crop_x` 空间近邻聚类（单机位摇头微抖落入同簇，跨机位 200px+ 切换自动分簇）。"""

    if not items:
        return []
    ordered = sorted(items, key=lambda pair: pair[1])
    clusters: list[list[tuple[int, int]]] = [[ordered[0]]]
    for idx, cx in ordered[1:]:
        cur_vals = [v for _, v in clusters[-1]]
        cur_med = statistics.median(cur_vals)
        if abs(cx - cur_med) <= max_span_px:
            clusters[-1].append((idx, cx))
        else:
            clusters.append([(idx, cx)])
    return [[idx for idx, _ in cluster] for cluster in clusters]


def stabilize_camera_plan_tripod_lock(
    camera_plan: Mapping[str, Any],
    *,
    tripod_lock: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """同机位三脚架 `crop_x` 防抖锁：对同一机位的多段 focus 镜头取中位数 `crop_x` 锁死，彻底消灭单机位左右微抖。

    触发条件：
    - 显式启用 `tripod_lock=True`（如 `signature-interview-v1`）；或
    - `camera_plan.shots` 中带有 `camera_id` / `angle` / `speaker_id` / `speaker` 标签。
    """

    plan_out = copy.deepcopy(dict(camera_plan))
    shots = plan_out.get("shots")
    if not isinstance(shots, list) or len(shots) <= 1:
        return plan_out, {"applied": False, "groups_locked": 0, "shots_adjusted": 0, "max_delta_x_px": 0}

    src_size = plan_out.get("source_size") or [1920, 1080]
    src_w = max(2, int(src_size[0]))
    src_h = max(2, int(src_size[1]))
    max_src_w = even_floor(src_w)
    max_src_h = even_floor(src_h)
    spatial_cluster_tol = max(96, min(160, int(round(src_w * 0.085))))

    has_any_tag = False
    cam_groups: dict[tuple[str, int, int], list[int]] = {}
    speaker_buckets: dict[tuple[str, int, int], list[tuple[int, int]]] = {}
    untagged_buckets: dict[tuple[int, int], list[tuple[int, int]]] = {}

    for idx, shot in enumerate(shots):
        if not isinstance(shot, Mapping):
            continue
        rect = shot.get("crop_rect")
        if not isinstance(rect, Sequence) or len(rect) != 4:
            continue
        cx, cy, cw, ch = (int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))
        is_focus = (str(shot.get("mode") or "") == "focus") or (cw < max_src_w)
        if not is_focus:
            continue
        cam_tag, spk_tag = _extract_shot_camera_tag(shot)
        if cam_tag is not None:
            has_any_tag = True
            cam_groups.setdefault((cam_tag, cw, ch), []).append(idx)
        elif spk_tag is not None:
            has_any_tag = True
            speaker_buckets.setdefault((spk_tag, cw, ch), []).append((idx, cx))
        elif tripod_lock:
            untagged_buckets.setdefault((cw, ch), []).append((idx, cx))

    if not tripod_lock and not has_any_tag:
        return plan_out, {"applied": False, "groups_locked": 0, "shots_adjusted": 0, "max_delta_x_px": 0}

    final_groups: list[list[int]] = []
    for idxs in cam_groups.values():
        if len(idxs) >= 2:
            final_groups.append(idxs)

    for items in speaker_buckets.values():
        if len(items) < 2:
            continue
        xs = [cx for _, cx in items]
        if (max(xs) - min(xs)) <= spatial_cluster_tol:
            final_groups.append([idx for idx, _ in items])
        else:
            # 同一说话人若跨不同物理机位（如特写 vs 全景差距 >160px），按空间簇分别锁死各机位中位数
            for cluster in _cluster_indices_by_crop_x(items, max_span_px=spatial_cluster_tol):
                if len(cluster) >= 2:
                    final_groups.append(cluster)

    for items in untagged_buckets.values():
        if len(items) < 2:
            continue
        for cluster in _cluster_indices_by_crop_x(items, max_span_px=spatial_cluster_tol):
            if len(cluster) >= 2:
                final_groups.append(cluster)

    groups_locked = 0
    shots_adjusted = 0
    max_delta_x = 0

    for idxs in final_groups:
        xs = [int(shots[i]["crop_rect"][0]) for i in idxs]
        ys = [int(shots[i]["crop_rect"][1]) for i in idxs]
        cw = int(shots[idxs[0]]["crop_rect"][2])
        ch = int(shots[idxs[0]]["crop_rect"][3])
        med_x = even_round(statistics.median(xs))
        med_y = even_round(statistics.median(ys))
        med_x = max(0, min(max(0, max_src_w - cw), med_x))
        med_y = max(0, min(max(0, max_src_h - ch), med_y))
        if med_x % 2 != 0:
            med_x = max(0, med_x - 1)
        if med_y % 2 != 0:
            med_y = max(0, med_y - 1)

        groups_locked += 1
        for i in idxs:
            old_x = int(shots[i]["crop_rect"][0])
            old_y = int(shots[i]["crop_rect"][1])
            if old_x != med_x or old_y != med_y:
                max_delta_x = max(max_delta_x, abs(old_x - med_x))
                shots[i]["crop_rect"] = [med_x, med_y, cw, ch]
                shots_adjusted += 1

    return plan_out, {
        "applied": groups_locked > 0,
        "groups_locked": groups_locked,
        "shots_adjusted": shots_adjusted,
        "max_delta_x_px": max_delta_x,
    }


def _probe_scene_cut_in_window(
    video_path: Path,
    boundary_ms: int,
    *,
    window_ms: int = 120,
    ffmpeg_bin: str = "ffmpeg",
) -> dict[str, Any] | None:
    """使用 `-copyts -ss ... -to ... + scdet` 在 `boundary_ms ± window_ms` 窄窗内精确定位真实切帧 PTS（单窗 ~25ms）。"""

    lead_ms = 40
    win_start_ms = max(0, int(boundary_ms) - int(window_ms))
    win_end_ms = int(boundary_ms) + int(window_ms)
    probe_start_s = max(0.0, (win_start_ms - lead_ms) / 1000.0)
    probe_end_s = (win_end_ms + lead_ms) / 1000.0

    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-v",
        "error",
        "-copyts",
        "-ss",
        f"{probe_start_s:.6f}",
        "-i",
        str(video_path),
        "-to",
        f"{probe_end_s:.6f}",
        "-an",
        "-sn",
        "-vf",
        "scale=160:90,scdet=t=0,metadata=mode=print:file=-",
        "-f",
        "null",
        "-",
    ]
    try:
        proc = subprocess.run(
            cmd,
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not proc.stdout:
        return None

    frames: list[tuple[float, float]] = []
    cur_pts: float | None = None
    for line in proc.stdout.splitlines():
        m_pts = _SCDET_PTS_RE.search(line)
        if m_pts:
            cur_pts = float(m_pts.group(1))
            continue
        m_sc = _SCDET_SCORE_RE.search(line)
        if m_sc and cur_pts is not None:
            frames.append((cur_pts, float(m_sc.group(1))))
            cur_pts = None

    if len(frames) < 2:
        return None

    win_lo_s = win_start_ms / 1000.0
    win_hi_s = win_end_ms / 1000.0
    in_window: list[tuple[int, float, float]] = [
        (idx, pts_s, score)
        for idx, (pts_s, score) in enumerate(frames)
        if idx >= 1 and win_lo_s <= pts_s <= win_hi_s
    ]
    if not in_window:
        return None

    # 优先检测真实视觉场景切换峰值帧（物理多机位切镜 scd.score 通常 12–80，正常口播帧差 < 1.5）
    best_idx, best_pts_s, best_score = max(in_window, key=lambda item: item[2])
    other_scores = [sc for idx, _, sc in in_window if idx != best_idx]
    baseline_med = statistics.median(other_scores) if other_scores else 0.0
    is_scene_cut = bool(best_score >= 4.0 and best_score >= max(4.0, baseline_med * 3.0))

    if is_scene_cut:
        chosen_idx = best_idx
        chosen_pts_s = best_pts_s
        method = "scene_cut_pts"
    else:
        # 连续无场景切的虚拟切镜：吸附到距离原切点最近的真实视频帧边界
        target_s = boundary_ms / 1000.0
        chosen_idx, chosen_pts_s, _ = min(in_window, key=lambda item: abs(item[1] - target_s))
        method = "nearest_frame_pts"

    prev_pts_s = frames[chosen_idx - 1][0]
    # 向下取 `floor(pts_k * 1000 - 0.5)`：误差严格 ∈ [0.5, 1.5]ms (< 2ms)，且严格满足 prev_pts < snapped_s < pts_k，
    # 保证 FFmpeg trim 把旧机位全部帧归入前段、新机位首帧起全部归入后段，零跨帧闪跳与零丢/重帧！
    snapped_ms = int(math.floor(chosen_pts_s * 1000.0 - 0.5))
    prev_ms_ceil = int(math.ceil(prev_pts_s * 1000.0))
    if snapped_ms <= prev_ms_ceil:
        snapped_ms = int(round(((prev_pts_s + chosen_pts_s) * 0.5) * 1000.0))

    return {
        "original_ms": int(boundary_ms),
        "snapped_ms": snapped_ms,
        "true_pts_ms": round(chosen_pts_s * 1000.0, 3),
        "prev_pts_ms": round(prev_pts_s * 1000.0, 3),
        "error_ms": round(abs(chosen_pts_s * 1000.0 - snapped_ms), 3),
        "shift_ms": snapped_ms - int(boundary_ms),
        "score": round(best_score, 3),
        "method": method,
    }


def snap_camera_plan_cuts_to_frames(
    camera_plan: Mapping[str, Any],
    video_path: str | Path | None,
    *,
    window_ms: int = 120,
    ffmpeg_bin: str = "ffmpeg",
    min_shot_ms: int = 100,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """精确帧 PTS 吸附：在每个 `shot.start_ms ± 120ms` 窄窗内定位真实切帧并对齐切点（误差 < 2ms，耗时 < 1s）。"""

    plan_out = copy.deepcopy(dict(camera_plan))
    shots = plan_out.get("shots")
    if not isinstance(shots, list) or len(shots) <= 1 or video_path is None:
        return plan_out, {
            "applied": False,
            "cuts_probed": 0,
            "cuts_snapped": 0,
            "max_shift_ms": 0,
            "snapped_cuts": [],
        }

    vpath = Path(video_path)
    if not vpath.is_file() or vpath.stat().st_size <= 0:
        return plan_out, {
            "applied": False,
            "cuts_probed": 0,
            "cuts_snapped": 0,
            "max_shift_ms": 0,
            "snapped_cuts": [],
        }

    boundary_indices: list[tuple[int, int]] = []
    for i in range(1, len(shots)):
        prev_s = shots[i - 1]
        cur_s = shots[i]
        if not (isinstance(prev_s, Mapping) and isinstance(cur_s, Mapping)):
            continue
        if prev_s.get("crop_rect") != cur_s.get("crop_rect") or prev_s.get("mode") != cur_s.get("mode"):
            b_ms = int(cur_s.get("start_ms", 0) or 0)
            if b_ms > 0:
                boundary_indices.append((i, b_ms))

    if not boundary_indices:
        return plan_out, {
            "applied": False,
            "cuts_probed": 0,
            "cuts_snapped": 0,
            "max_shift_ms": 0,
            "snapped_cuts": [],
        }

    probed_map: dict[int, dict[str, Any]] = {}
    max_workers = min(6, len(boundary_indices))
    if max_workers <= 1:
        for i, b_ms in boundary_indices:
            res = _probe_scene_cut_in_window(vpath, b_ms, window_ms=window_ms, ffmpeg_bin=ffmpeg_bin)
            if res is not None:
                probed_map[i] = res
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            fut_map = {
                pool.submit(_probe_scene_cut_in_window, vpath, b_ms, window_ms=window_ms, ffmpeg_bin=ffmpeg_bin): i
                for i, b_ms in boundary_indices
            }
            for fut in concurrent.futures.as_completed(fut_map):
                idx = fut_map[fut]
                try:
                    res = fut.result()
                except Exception:
                    res = None
                if res is not None:
                    probed_map[idx] = res

    snapped_cuts: list[dict[str, Any]] = []
    max_shift_ms = 0
    for i, _ in boundary_indices:
        hit = probed_map.get(i)
        if hit is None:
            continue
        snapped_ms = int(hit["snapped_ms"])
        prev_start = int(shots[i - 1]["start_ms"])
        next_end = int(shots[i]["end_ms"])
        if snapped_ms >= prev_start + min_shot_ms and snapped_ms <= next_end - min_shot_ms:
            shots[i - 1]["end_ms"] = snapped_ms
            shots[i]["start_ms"] = snapped_ms
            max_shift_ms = max(max_shift_ms, abs(int(hit["shift_ms"])))
            snapped_cuts.append({"shot_index": i, **hit})

    return plan_out, {
        "applied": bool(snapped_cuts),
        "cuts_probed": len(boundary_indices),
        "cuts_snapped": len(snapped_cuts),
        "max_shift_ms": max_shift_ms,
        "snapped_cuts": snapped_cuts,
    }


def _extract_track_b_suppress_ranges(
    overlay_spec: Mapping[str, Any] | None,
    *,
    raw_suppress_ranges: Sequence[Mapping[str, Any] | Sequence[int]] | None = None,
    active_event_ids: set[str] | None = None,
    dry_run: bool = False,
    has_valid_windows: bool = False,
) -> list[dict[str, int]]:
    """收集需让位普通 ASS 字幕的 Track B 时间窗（如冷开场 `popIn` / `editorialHook`），防双字幕重叠打架。"""

    if not dry_run and not has_valid_windows:
        return []

    intervals: list[tuple[int, int]] = []

    def _event_is_active(eid: str) -> bool:
        if dry_run or not active_event_ids or not eid:
            return True
        return eid in active_event_ids

    # 1. 收集 overlay_bridge 显式产出的 suppress_ranges
    sources: list[Sequence[Any]] = []
    if isinstance(raw_suppress_ranges, Sequence) and not isinstance(raw_suppress_ranges, (str, bytes)):
        sources.append(raw_suppress_ranges)
    if isinstance(overlay_spec, Mapping):
        spec_sup = overlay_spec.get("suppress_ranges")
        if isinstance(spec_sup, Sequence) and not isinstance(spec_sup, (str, bytes)):
            sources.append(spec_sup)

    for src in sources:
        for item in src:
            if isinstance(item, Mapping):
                eids = [str(e).strip() for e in (item.get("event_ids") or []) if str(e).strip()]
                if eids and not any(_event_is_active(eid) for eid in eids):
                    continue
                s = int(item.get("start_ms", 0) or 0)
                e = int(item.get("end_ms", 0) or 0)
            elif isinstance(item, Sequence) and not isinstance(item, (str, bytes)) and len(item) >= 2:
                s, e = int(item[0]), int(item[1])
            else:
                continue
            if e > s:
                intervals.append((max(0, s), e))

    # 2. 兜底扫描 overlay_spec.events 中的字幕替代/编辑态大金句事件（popIn / editorialHook / highlightPill / qaCard 等）
    if isinstance(overlay_spec, Mapping):
        for ev in overlay_spec.get("events") or []:
            if not isinstance(ev, Mapping):
                continue
            eid = str(ev.get("event_id") or "").strip()
            if not _event_is_active(eid):
                continue
            kind = str(ev.get("kind") or "").strip()
            explicit = ev.get("suppress_ass")
            should_suppress = (explicit is True) or (explicit is not False and kind in _TRACK_B_SUBTITLE_SUPPRESS_KINDS)
            if not should_suppress:
                continue
            s = max(0, int(ev.get("start_ms", 0) or 0))
            e = int(ev.get("end_ms", 0) or 0)
            if e > s:
                intervals.append((s, e))

    if not intervals:
        return []
    intervals.sort()
    merged: list[list[int]] = [[intervals[0][0], intervals[0][1]]]
    for s, e in intervals[1:]:
        if s <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    return [{"start_ms": s, "end_ms": e} for s, e in merged]


def _looks_like_personal_bio(text: str) -> bool:
    cleaned = str(text or "").strip()
    if not cleaned:
        return False
    # 明确节目联名格式（含 ×）直接放行
    if "×" in cleaned:
        return False
    upper = cleaned.upper()
    if any(marker.upper() in upper for marker in _TOP_SUBTITLE_BIO_MARKERS):
        return True
    if len(cleaned) > 22 and any(sep in cleaned for sep in ("·", "|", "｜", "/", "、", "，")):
        return True
    return False


def _resolve_editorial_top_subtitle(
    raw_subtitle: str,
    *,
    compiled_spec: Mapping[str, Any],
    ctx: PolishInputContext,
    brand_profile: Mapping[str, Any],
) -> str:
    """顶标副标洁净门禁：绝不把嘉宾个人履历塞进顶标副标，仅保留简洁栏目/节目联名（如「深度访谈 × 特邀嘉宾」）。"""

    cleaned = str(raw_subtitle or "").strip()
    if cleaned and not _looks_like_personal_bio(cleaned):
        return cleaned

    # 若原副标含嘉宾履历或被清洗，尝试组合干净的「节目名 × 嘉宾名」
    identity = brand_profile.get("identity") if isinstance(brand_profile.get("identity"), Mapping) else {}
    channel = (
        _clean_brand_text(compiled_spec.get("series_name"))
        or _clean_brand_text(identity.get("channel_name"))
        or _clean_brand_text(brand_profile.get("display_name"))
    )
    guest_name = ""
    for spk in ctx.speakers:
        if not isinstance(spk, Mapping):
            continue
        role = str(spk.get("role") or "").strip().lower()
        name = str(spk.get("label") or spk.get("name") or "").strip()
        if not name or name.lower().startswith("spk"):
            continue
        if role in {"guest", "interviewee", "嘉宾"} or not guest_name:
            guest_name = name
            if role in {"guest", "interviewee", "嘉宾"}:
                break

    if channel and guest_name and guest_name not in channel:
        return f"{channel} × {guest_name}"
    if channel:
        return channel
    return ""


def build_single_pass_filtergraph(
    *,
    video_path: Path,
    duration_ms: int,
    camera_plan: Mapping[str, Any],
    brand_profile: Mapping[str, Any],
    fps: float = 30.0,
    picture_locked: bool = False,
    tripod_lock: bool = False,
    snap_cuts_to_frames: bool = True,
    ffmpeg_bin: str = "ffmpeg",
    cuts: Sequence[Mapping[str, Any]] = (),
    cuts_ms: Sequence[int] = (),
    jump_cut_zoom: bool = False,
    zoom_scale: float | None = None,
    opening_blur_at_ms: int | None = None,
    broll_plan: Mapping[str, Any] | None = None,
    broll_placement: str | None = None,
    broll_letterbox_y_bottom: float | None = None,
    project_dir: Path | None = None,
    backdrop_png: Path | None = None,
    title_plate_png: Path | None = None,
    title_enable_from_ms: int | None = None,
    title_disable_from_ms: int | None = None,
    ass_path: Path | None = None,
    fonts_dir: Path | None = None,
    frosted_regions: Sequence[Mapping[str, Any]] = (),
    overlay_windows: Sequence[Mapping[str, Any]] = (),
    require_overlay_backing: bool = True,
    sfx_plan: Mapping[str, Any] | None = None,
    bgm_path: Path | None = None,
    master_audio_path: Path | None = None,
    has_voice_audio: bool = True,
    tail_pad_s: float = 0.0,
    tail_fade_out_s: float = 0.0,
) -> dict[str, Any]:
    """编译完整单遍 FFmpeg 输入参数与 `filter_complex` 文本。

    严格遵守 Z-Order 与执行收口铁律：
    - Layer 0: 构图/导播切镜（编译前自动执行同机位三脚架 `crop_x` 中位数锁 + 精确帧 PTS 吸附消闪跳）+ 跳切推近 + 可选开场→正文短模糊转场
    - Layer 1: B-roll（仅 `status == "locked"` && `assets_ready == True`；静态图片按目标帧率 `-loop 1` 填满槽长；9:16 支持 `letterbox_blur`）
    - Layer 2: `tpad=stop_mode=clone`（必须在 `ass` 烧录前，防止尾帧冻结冻死字幕）
    - Layer 3: 常驻底图 `backdrop.png`（永不延迟）+ 可选独立可定时标题层 `backdrop_title.png`（仅对标题层挂 `enable=`）
    - Layer 3b: 单遍局部真毛玻璃衬底 `frosted_regions`（必须在 `ass=...` 之前，绝不糊掉章节条或字幕；且无有效前景窗口时同步跳过）
    - Layer 4: `ass=...` 动态章节条与双行高亮字幕
    - Layer 5: Track B 透明动效 ProRes 4444 / VP9 Alpha（`.webm` 显式 `-c:v libvpx-vp9` 保留 Alpha）
    - Audio: 全栈统一收敛至 `plugins/sfx_engine --action mix` 产出的终混母带 `master_audio_path`，此处零内联混音滤镜。
    """

    inputs: list[list[str]] = [["-i", str(video_path)]]
    visual_input_files: list[tuple[str, str]] = [("source_video", str(video_path))]
    lines: list[str] = []

    target_w, target_h = int(camera_plan["target_size"][0]), int(camera_plan["target_size"][1])
    src_size = camera_plan.get("source_size") or [target_w, target_h]
    src_w, src_h = max(1, int(src_size[0])), max(1, int(src_size[1]))
    palette = brand_profile.get("palette") if isinstance(brand_profile.get("palette"), Mapping) else {}
    bg_color = _sanitize_ffmpeg_hex_color(palette.get("bg_dark") or "#0E0D0C")
    bg_color_0x = _format_ffmpeg_color_0x(bg_color)
    target_fps = max(1.0, float(fps or camera_plan.get("fps") or 30.0))

    # Layer 0a: 构图 / 导播切镜（先过同机位三脚架中位数锁 + 精确帧 PTS 吸附两道零风险护栏，根治 59.94fps 切镜闪跳与微抖）
    src_ar = src_w / float(src_h)
    tgt_ar = target_w / float(max(1, target_h))
    cam_shots = camera_plan.get("shots") if isinstance(camera_plan.get("shots"), Sequence) else ()
    has_explicit_focus_shots = any(isinstance(s, Mapping) and s.get("mode") == "focus" for s in cam_shots)
    cross_aspect_locked = bool(
        picture_locked
        and not has_explicit_focus_shots
        and abs(src_ar - tgt_ar) > 0.02
        and not (target_h > target_w and src_ar >= 1.05)
    )
    tripod_stats: dict[str, Any] = {"applied": False, "groups_locked": 0, "shots_adjusted": 0, "max_delta_x_px": 0}
    frame_snap_stats: dict[str, Any] = {
        "applied": False,
        "cuts_probed": 0,
        "cuts_snapped": 0,
        "max_shift_ms": 0,
        "snapped_cuts": [],
    }
    if cross_aspect_locked:
        lines.append(
            f"[0:v]scale={target_w}:{target_h}:force_original_aspect_ratio=decrease:force_divisible_by=2:flags=lanczos,"
            f"pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2:color={bg_color_0x},setsar=1[v_cam]"
        )
        cam_built = {"mode": "picture_locked_fit", "has_focus_shots": False}
    else:
        effective_cam_plan, tripod_stats = stabilize_camera_plan_tripod_lock(
            camera_plan,
            tripod_lock=tripod_lock,
        )
        if snap_cuts_to_frames:
            effective_cam_plan, frame_snap_stats = snap_camera_plan_cuts_to_frames(
                effective_cam_plan,
                video_path,
                ffmpeg_bin=ffmpeg_bin,
            )
        cam_built = build_camera_filtergraph(
            effective_cam_plan,
            input_label="0:v",
            output_label="v_cam",
            bg_color=bg_color,
        )
        lines.extend(cam_built["filters"])
    current_v = "v_cam"

    # Layer 0b: 跳切推近（与导播特写镜头及 picture_locked 互斥，避免二次裁剪切掉人脸）
    jump_cut_applied = False
    jump_cut_points: list[int] = []
    has_focus = bool(cam_built["has_focus_shots"])
    if jump_cut_zoom and not has_focus and not picture_locked and (cuts or cuts_ms):
        eff_zoom = (
            float(zoom_scale)
            if zoom_scale is not None
            else float((brand_profile.get("camera") or {}).get("jump_cut_scale") or 1.14)
        )
        jc_lines, jump_cut_points = _build_jump_cut_zoom_filters(
            current_v,
            "v_jc",
            duration_ms=duration_ms,
            target_w=target_w,
            target_h=target_h,
            cuts=cuts,
            cuts_ms=cuts_ms,
            zoom_scale=eff_zoom,
        )
        lines.extend(jc_lines)
        current_v = "v_jc"
        jump_cut_applied = bool(jump_cut_points)

    # Layer 0c: 开场→正文段落短模糊转场（响应 effective_plan.sections.opening.pacing.transition == "short_blur"）
    opening_blur_applied = False
    if (
        isinstance(opening_blur_at_ms, int)
        and not isinstance(opening_blur_at_ms, bool)
        and 0 < opening_blur_at_ms < duration_ms
    ):
        center_s = opening_blur_at_ms / 1000.0
        half_win_s = 0.12
        b_start = max(0.0, center_s - half_win_s)
        b_end = min(duration_ms / 1000.0, center_s + half_win_s)
        if b_end > b_start + 0.02:
            lines.append(
                f"[{current_v}]gblur=sigma=3.0:enable='between(t,{b_start:.3f},{b_end:.3f})'[v_trans]"
            )
            current_v = "v_trans"
            opening_blur_applied = True

    # Layer 1: B-roll 叠层（严格校验 status=="locked" && assets_ready==True；静态图片按目标帧率循环填满槽长）
    broll_slots_applied = 0
    broll_letterbox_applied = 0
    resolved_y_bottom = (
        max(0.2, min(0.95, float(broll_letterbox_y_bottom)))
        if broll_letterbox_y_bottom is not None
        else 0.6
    )
    resolved_y_bottom_px = even_round(target_h * resolved_y_bottom)
    if (
        isinstance(broll_plan, Mapping)
        and broll_plan.get("status") == "locked"
        and broll_plan.get("assets_ready") is True
    ):
        for slot in broll_plan.get("slots") or []:
            if not isinstance(slot, Mapping) or slot.get("enabled") is not True:
                continue
            local_rel = slot.get("local_path")
            if not isinstance(local_rel, str) or not local_rel.strip():
                continue
            bpath = Path(local_rel).expanduser()
            if not bpath.is_absolute() and project_dir is not None:
                bpath = (project_dir / bpath).resolve()
            if not bpath.is_file():
                continue

            s_s = max(0.0, int(slot["start_ms"]) / 1000.0)
            e_s = max(s_s + 0.1, int(slot["end_ms"]) / 1000.0)
            dur_s = e_s - s_s
            in_idx = len(inputs)
            is_static_img = bpath.suffix.lower() in _STATIC_IMAGE_EXTS
            if is_static_img:
                # 静态空镜（如网页截图 PNG/JPG）按目标帧率循环补齐整段槽长，防止单帧在 alpha=0 处消失
                inputs.append(["-loop", "1", "-framerate", f"{target_fps:.4f}", "-t", f"{dur_s:.6f}", "-i", str(bpath)])
            else:
                selected_cand = slot.get("selected") if isinstance(slot.get("selected"), Mapping) else {}
                raw_trim_start = slot.get("trim_start_ms")
                if raw_trim_start is None:
                    raw_trim_start = selected_cand.get("trim_start_ms")
                trim_start_s = (
                    max(0.0, float(raw_trim_start) / 1000.0)
                    if isinstance(raw_trim_start, (int, float)) and not isinstance(raw_trim_start, bool)
                    else 0.0
                )
                if trim_start_s > 0.0:
                    inputs.append(["-ss", f"{trim_start_s:.6f}", "-i", str(bpath)])
                else:
                    inputs.append(["-i", str(bpath)])
            visual_input_files.append((f"broll_{broll_slots_applied}", str(bpath)))

            fade_s = max(0.05, min(0.35, int(slot.get("fade_ms") or 200) / 1000.0))
            fade_out_st = max(0.0, dur_s - fade_s)
            raw_mode = str(slot.get("mode") or "cover").strip().lower()
            slot_placement = slot.get("placement") if isinstance(slot.get("placement"), Mapping) else {}
            slot_placement_mode = str(slot_placement.get("mode") or "").strip().lower()
            sel_meta = slot.get("selected") if isinstance(slot.get("selected"), Mapping) else {}
            sel_w = int(sel_meta.get("width") or 0)
            sel_h = int(sel_meta.get("height") or 0)
            is_native_portrait_broll = sel_w > 0 and sel_h > sel_w
            use_letterbox_blur = (
                raw_mode == "letterbox_blur"
                or slot_placement_mode == "letterbox_blur"
                or (
                    str(broll_placement or "").strip().lower() == "letterbox_blur"
                    and target_h > target_w
                    and raw_mode == "cover"
                    and not is_native_portrait_broll
                )
            )
            b_lbl = f"br_v{broll_slots_applied}"
            next_v = f"v_br{broll_slots_applied}"

            if use_letterbox_blur:
                # 9:16 竖屏横版空镜模糊自填充居中视窗：同源画面高斯模糊铺底 + 清晰视窗下沿精准锁在 y = y_bottom * H
                slot_y_raw = slot_placement.get("broll_letterbox_y_bottom")
                slot_y_ratio = (
                    max(0.2, min(0.95, float(slot_y_raw)))
                    if isinstance(slot_y_raw, (int, float)) and not isinstance(slot_y_raw, bool)
                    else resolved_y_bottom
                )
                y_bottom_px = even_round(target_h * slot_y_ratio)
                max_fg_h = max(64, min(even_round(target_w * 9.0 / 16.0), y_bottom_px))
                blur_w = max(64, even_round(target_w / 4.0))
                blur_h = max(64, even_round(target_h / 4.0))
                bg_in = f"br_bgin{broll_slots_applied}"
                fg_in = f"br_fgin{broll_slots_applied}"
                bg_lbl = f"br_bg{broll_slots_applied}"
                fg_lbl = f"br_fg{broll_slots_applied}"
                lines.append(f"[{in_idx}:v]trim=0:{dur_s:.6f},setpts=PTS-STARTPTS,split=2[{bg_in}][{fg_in}]")
                lines.append(
                    f"[{bg_in}]scale={blur_w}:{blur_h}:force_original_aspect_ratio=increase:flags=bilinear,"
                    f"crop={blur_w}:{blur_h},gblur=sigma=8,scale={target_w}:{target_h}:flags=bilinear[{bg_lbl}]"
                )
                lines.append(
                    f"[{fg_in}]scale={target_w}:{max_fg_h}:force_original_aspect_ratio=decrease:flags=lanczos[{fg_lbl}]"
                )
                lines.append(
                    f"[{bg_lbl}][{fg_lbl}]overlay=x=(W-w)/2:y={y_bottom_px}-h,format=yuva420p,"
                    f"fade=t=in:st=0:d={fade_s:.3f}:alpha=1,"
                    f"fade=t=out:st={fade_out_st:.3f}:d={fade_s:.3f}:alpha=1,"
                    f"setpts=PTS-STARTPTS+{s_s:.6f}/TB[{b_lbl}]"
                )
                lines.append(
                    f"[{current_v}][{b_lbl}]overlay=0:0:eof_action=pass:shortest=0:"
                    f"enable='between(t,{s_s:.6f},{e_s:.6f})'[{next_v}]"
                )
                broll_letterbox_applied += 1
                resolved_y_bottom_px = y_bottom_px
            elif raw_mode == "overlay":
                obox = (slot_placement.get("overlay_box") or {}) if isinstance(slot_placement.get("overlay_box"), Mapping) else {}
                bw = max(64, even_round(target_w * float(obox.get("width_ratio") or 0.84)))
                bh = max(64, even_round(target_h * float(obox.get("height_ratio") or 0.34)))
                bx = max(0, even_round(target_w * float(obox.get("x_ratio") or 0.08)))
                by = max(0, even_round(target_h * float(obox.get("y_ratio") or 0.14)))
                lines.append(
                    f"[{in_idx}:v]trim=0:{dur_s:.6f},setpts=PTS-STARTPTS,"
                    f"scale={bw}:{bh}:force_original_aspect_ratio=increase:flags=lanczos,crop={bw}:{bh},"
                    f"format=yuva420p,fade=t=in:st=0:d={fade_s:.3f}:alpha=1,"
                    f"fade=t=out:st={fade_out_st:.3f}:d={fade_s:.3f}:alpha=1,"
                    f"setpts=PTS-STARTPTS+{s_s:.6f}/TB[{b_lbl}]"
                )
                lines.append(
                    f"[{current_v}][{b_lbl}]overlay={bx}:{by}:eof_action=pass:shortest=0:"
                    f"enable='between(t,{s_s:.6f},{e_s:.6f})'[{next_v}]"
                )
            elif raw_mode == "split":
                ratio_top = float(slot_placement.get("split_ratio_top") or 0.48)
                sh = max(64, even_round(target_h * min(0.75, max(0.25, ratio_top))))
                lines.append(
                    f"[{in_idx}:v]trim=0:{dur_s:.6f},setpts=PTS-STARTPTS,"
                    f"scale={target_w}:{sh}:force_original_aspect_ratio=increase:flags=lanczos,crop={target_w}:{sh},"
                    f"format=yuva420p,fade=t=in:st=0:d={fade_s:.3f}:alpha=1,"
                    f"fade=t=out:st={fade_out_st:.3f}:d={fade_s:.3f}:alpha=1,"
                    f"setpts=PTS-STARTPTS+{s_s:.6f}/TB[{b_lbl}]"
                )
                lines.append(
                    f"[{current_v}][{b_lbl}]overlay=0:0:eof_action=pass:shortest=0:"
                    f"enable='between(t,{s_s:.6f},{e_s:.6f})'[{next_v}]"
                )
            else:
                # cover 模式：铺满主画面并淡入淡出
                lines.append(
                    f"[{in_idx}:v]trim=0:{dur_s:.6f},setpts=PTS-STARTPTS,"
                    f"scale={target_w}:{target_h}:force_original_aspect_ratio=increase:flags=lanczos,"
                    f"crop={target_w}:{target_h},format=yuva420p,"
                    f"fade=t=in:st=0:d={fade_s:.3f}:alpha=1,"
                    f"fade=t=out:st={fade_out_st:.3f}:d={fade_s:.3f}:alpha=1,"
                    f"setpts=PTS-STARTPTS+{s_s:.6f}/TB[{b_lbl}]"
                )
                lines.append(
                    f"[{current_v}][{b_lbl}]overlay=0:0:eof_action=pass:shortest=0:"
                    f"enable='between(t,{s_s:.6f},{e_s:.6f})'[{next_v}]"
                )

            current_v = next_v
            broll_slots_applied += 1

    # Layer 2: 尾帧防截断（必须在烧录 ASS 之前！）
    if tail_pad_s > 0.001:
        lines.append(f"[{current_v}]tpad=stop_mode=clone:stop_duration={float(tail_pad_s):.3f}[v_tpad]")
        current_v = "v_tpad"

    # Layer 3: Pillow 常驻底图 + 独立可定时标题层（P1-13: 存在独立 title_plate_png 时，常驻渐变/水印绝不随正文起显延迟）
    backdrop_applied = False
    title_plate_applied = False
    title_enable_expr = _build_title_enable_expr(title_enable_from_ms, title_disable_from_ms)
    has_split_title = title_plate_png is not None and Path(title_plate_png).is_file()

    if backdrop_png is not None and Path(backdrop_png).is_file():
        bg_idx = len(inputs)
        inputs.append(["-i", str(backdrop_png)])
        visual_input_files.append(("backdrop_png", str(backdrop_png)))
        if not has_split_title and title_enable_expr:
            lines.append(
                f"[{current_v}][{bg_idx}:v]overlay=0:0:format=auto:eof_action=repeat:"
                f"enable='{title_enable_expr}'[v_bg]"
            )
        else:
            lines.append(f"[{current_v}][{bg_idx}:v]overlay=0:0:format=auto:eof_action=repeat[v_bg]")
        current_v = "v_bg"
        backdrop_applied = True

    if has_split_title and title_plate_png is not None:
        tp_idx = len(inputs)
        inputs.append(["-i", str(title_plate_png)])
        visual_input_files.append(("title_plate_png", str(title_plate_png)))
        if title_enable_expr:
            lines.append(
                f"[{current_v}][{tp_idx}:v]overlay=0:0:format=auto:eof_action=repeat:"
                f"enable='{title_enable_expr}'[v_title]"
            )
        else:
            lines.append(f"[{current_v}][{tp_idx}:v]overlay=0:0:format=auto:eof_action=repeat[v_title]")
        current_v = "v_title"
        title_plate_applied = True

    # 先解析真实存在的 Track B 前景窗口，保证仅对有真实前景的毛玻璃区域启用局部模糊（P1-05：绝不烧出空毛玻璃方框）
    valid_overlay_windows = _resolve_valid_overlay_windows(overlay_windows, project_dir=project_dir)
    active_frosted_regions = _filter_backed_frosted_regions(
        frosted_regions,
        valid_overlay_windows,
        require_backing=require_overlay_backing,
    )

    # Layer 3b: 单遍局部真毛玻璃衬底（必须在 ASS 章节条/字幕烧录之前，仅模糊裸底片/空镜流，绝不糊掉章节条与字幕！）
    frosted_regions_applied = 0
    for reg in active_frosted_regions:
        if not isinstance(reg, Mapping) or target_w < 8 or target_h < 8:
            continue
        raw_x = int(round(float(reg.get("x", 0) or 0)))
        raw_y = int(round(float(reg.get("y", 0) or 0)))
        raw_w = int(round(float(reg.get("w", reg.get("width", 0)) or 0)))
        raw_h = int(round(float(reg.get("h", reg.get("height", 0)) or 0)))
        if raw_w <= 0 or raw_h <= 0:
            continue
        rx = max(0, min(even_floor(target_w - 4), even_floor(raw_x)))
        ry = max(0, min(even_floor(target_h - 4), even_floor(raw_y)))
        max_w = max(4, even_floor(target_w - rx))
        max_h = max(4, even_floor(target_h - ry))
        rw = max(4, min(max_w, even_floor(raw_w)))
        rh = max(4, min(max_h, even_floor(raw_h)))

        reg_start_ms = max(0, int(reg.get("start_ms", 0) or 0))
        reg_end_ms = int(reg.get("end_ms", reg_start_ms) or reg_start_ms)
        if reg_end_ms <= reg_start_ms:
            continue
        fs_s = reg_start_ms / 1000.0
        fe_s = reg_end_ms / 1000.0
        span_s = fe_s - fs_s
        sigma = max(1.0, min(60.0, float(reg.get("blur_sigma", 16.0) or 16.0)))
        tint_color = _format_ffmpeg_color_0x(reg.get("tint_hex") or "#12161E", default="#12161E")
        raw_alpha = reg.get("tint_alpha")
        tint_alpha = max(0.0, min(1.0, float(raw_alpha) if raw_alpha is not None and not isinstance(raw_alpha, bool) else 0.42))
        fi_ms = max(0, int(reg.get("fade_in_ms", 0) or 0))
        fo_ms = max(0, int(reg.get("fade_out_ms", 0) or 0))
        fi_s = min(fi_ms / 1000.0, span_s * 0.45) if fi_ms > 0 else 0.0
        fo_s = min(fo_ms / 1000.0, span_s * 0.45) if fo_ms > 0 else 0.0

        base_lbl = f"fr_base_{frosted_regions_applied}"
        src_lbl = f"fr_src_{frosted_regions_applied}"
        patch_lbl = f"fr_patch_{frosted_regions_applied}"
        next_v = f"v_fr_{frosted_regions_applied}"
        win_expr = f"between(t,{fs_s:.3f},{fe_s:.3f})"

        lines.append(f"[{current_v}]split=2[{base_lbl}][{src_lbl}]")
        patch_chain = [
            f"crop={rw}:{rh}:{rx}:{ry}",
            f"gblur=sigma={sigma:.2f}:enable='{win_expr}'",
            f"drawbox=x=0:y=0:w=iw:h=ih:color={tint_color}@{tint_alpha:.3f}:t=fill:enable='{win_expr}'",
        ]
        if fi_s > 0.001 or fo_s > 0.001:
            patch_chain.append("format=yuva420p")
            if fi_s > 0.001:
                patch_chain.append(f"fade=t=in:st={fs_s:.3f}:d={fi_s:.3f}:alpha=1")
            if fo_s > 0.001:
                fo_st = max(fs_s, fe_s - fo_s)
                patch_chain.append(f"fade=t=out:st={fo_st:.3f}:d={fo_s:.3f}:alpha=1")
        lines.append(f"[{src_lbl}]{','.join(patch_chain)}[{patch_lbl}]")
        lines.append(
            f"[{base_lbl}][{patch_lbl}]overlay={rx}:{ry}:eof_action=pass:shortest=0:"
            f"enable='{win_expr}'[{next_v}]"
        )
        current_v = next_v
        frosted_regions_applied += 1

    # Layer 4: libass 动态金色章节条 + 双行高亮字幕（位于真毛玻璃衬底之后，绝不被 gblur 模糊）
    ass_applied = False
    if ass_path is not None and Path(ass_path).is_file():
        visual_input_files.append(("ass_file", str(ass_path)))
        esc_ass = _escape_ffmpeg_filter_path(ass_path)
        if fonts_dir is not None and Path(fonts_dir).is_dir():
            esc_fonts = _escape_ffmpeg_filter_path(fonts_dir)
            lines.append(f"[{current_v}]ass=filename='{esc_ass}':fontsdir='{esc_fonts}'[v_ass]")
        else:
            lines.append(f"[{current_v}]ass=filename='{esc_ass}'[v_ass]")
        current_v = "v_ass"
        ass_applied = True

    # Layer 5: Track B 透明动效 ProRes 4444 / VP9 Alpha 窗口（.webm 显式指定 libvpx-vp9 保留透明通道）
    overlay_windows_applied = 0
    for win, wpath in valid_overlay_windows:
        ov_idx = len(inputs)
        is_vp9_alpha = wpath.suffix.lower() == ".webm" or str(win.get("codec") or "").strip().lower() == "vp9_alpha"
        if is_vp9_alpha:
            inputs.append(["-c:v", "libvpx-vp9", "-i", str(wpath)])
        else:
            inputs.append(["-i", str(wpath)])
        visual_input_files.append((f"overlay_win_{overlay_windows_applied}", str(wpath)))
        s_s = max(0.0, int(win.get("start_ms", 0)) / 1000.0)
        e_s = max(s_s + 0.05, int(win.get("end_ms", duration_ms)) / 1000.0)
        ov_lbl = f"ov_w{overlay_windows_applied}"
        next_v = f"v_ov{overlay_windows_applied}"
        lines.append(f"[{ov_idx}:v]setpts=PTS-STARTPTS+{s_s:.6f}/TB,format=yuva444p[{ov_lbl}]")
        lines.append(
            f"[{current_v}][{ov_lbl}]overlay=0:0:eof_action=pass:shortest=0:"
            f"enable='between(t,{s_s:.6f},{e_s:.6f})'[{next_v}]"
        )
        current_v = next_v
        overlay_windows_applied += 1

    # Layer 6: 片尾自然淡出（仅当 tail_fade_out_s > 0 时启用，保障旧风格零回归）
    eff_tail_pad_s = max(0.0, float(tail_pad_s or 0.0))
    eff_tail_fade_out_s = max(0.0, float(tail_fade_out_s or 0.0))
    total_dur_s = max(0.05, duration_ms / 1000.0) + eff_tail_pad_s
    tail_fade_applied = False
    tail_fade_start_s = 0.0
    tail_fade_dur_s = 0.0
    if eff_tail_fade_out_s > 0.001:
        tail_fade_dur_s = min(eff_tail_fade_out_s, max(0.05, total_dur_s * 0.5))
        tail_fade_start_s = max(0.0, total_dur_s - tail_fade_dur_s)
        lines.append(
            f"[{current_v}]fade=t=out:st={tail_fade_start_s:.3f}:d={tail_fade_dur_s:.3f}[v_tfade]"
        )
        current_v = "v_tfade"
        tail_fade_applied = True

    lines.append(
        f"[{current_v}]format=yuv420p,"
        "setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv[v_out]"
    )
    video_filter_complex_text = ";\n".join(lines) + "\n"

    # ============ 音频接入支路（统一消费 sfx_engine --action mix 终混母带，零内联混音） ============
    sfx_events_count = 0
    if isinstance(sfx_plan, Mapping) and sfx_plan.get("enabled", True) is not False:
        for ev in sfx_plan.get("events") or []:
            if not isinstance(ev, Mapping) or ev.get("enabled") is False:
                continue
            asset = ev.get("asset") if isinstance(ev.get("asset"), Mapping) else {}
            lpath = asset.get("local_path") or ev.get("local_path")
            if not isinstance(lpath, str) or not lpath.strip():
                continue
            epath = Path(lpath).expanduser()
            if not epath.is_absolute() and project_dir is not None:
                epath = (project_dir / epath).resolve()
            if epath.is_file():
                sfx_events_count += 1

    has_bgm = bgm_path is not None and Path(bgm_path).is_file()
    if not has_bgm and isinstance(sfx_plan, Mapping):
        for seg in sfx_plan.get("bgm_segments") or []:
            if isinstance(seg, Mapping):
                tp = seg.get("track_path")
                if isinstance(tp, str) and tp.strip():
                    cand = Path(tp).expanduser()
                    if not cand.is_absolute() and project_dir is not None:
                        cand = (project_dir / cand).resolve()
                    if cand.is_file():
                        has_bgm = True
                        break

    master_audio_used = master_audio_path is not None and Path(master_audio_path).is_file()
    audio_mixed = False
    audio_tail_filtered = False
    audio_tail_filter_expr: str | None = None
    audio_map_label: str | None = None
    raw_audio_ref: str | None = None

    if master_audio_used and master_audio_path is not None:
        ma_idx = len(inputs)
        inputs.append(["-i", str(master_audio_path)])
        raw_audio_ref = f"{ma_idx}:a:0"
        audio_mixed = True
    elif has_voice_audio:
        raw_audio_ref = "0:a"

    # 仅在需要片尾淡出（tail_fade_out_s > 0）或直通原片人声需补静音尾气口（未走 sfx_engine 终混母带）时挂音频尾滤镜；
    # sfx_engine 终混母带本身已按 target_duration_ms = duration_ms + tail_pad_ms 对齐，无淡出时直接透传 -c:a copy。
    need_audio_tail_filter = raw_audio_ref is not None and (
        (tail_fade_applied and tail_fade_dur_s > 0.001)
        or (not master_audio_used and eff_tail_pad_s > 0.001)
    )
    if need_audio_tail_filter and raw_audio_ref is not None:
        achain: list[str] = []
        if eff_tail_pad_s > 0.001:
            achain.append(f"apad=pad_dur={eff_tail_pad_s:.3f}")
            achain.append(f"atrim=0:{total_dur_s:.3f}")
            achain.append("asetpts=PTS-STARTPTS")
        if tail_fade_applied and tail_fade_dur_s > 0.001:
            achain.append(f"afade=t=out:st={tail_fade_start_s:.3f}:d={tail_fade_dur_s:.3f}")
        audio_tail_filter_expr = ",".join(achain)
        lines.append(f"[{raw_audio_ref}]{audio_tail_filter_expr}[a_out]")
        audio_map_label = "[a_out]"
        audio_tail_filtered = True
    elif master_audio_used and raw_audio_ref is not None:
        audio_map_label = raw_audio_ref
    elif has_voice_audio:
        audio_map_label = "0:a?"

    filter_complex_text = ";\n".join(lines) + "\n"
    return {
        "inputs": inputs,
        "visual_input_files": visual_input_files,
        "filter_complex_text": filter_complex_text,
        "video_filter_complex_text": video_filter_complex_text,
        "video_map": "[v_out]",
        "audio_map": audio_map_label,
        "camera_mode": cam_built["mode"],
        "camera_tripod_lock": tripod_stats,
        "camera_frame_snap": frame_snap_stats,
        "jump_cut_applied": jump_cut_applied,
        "jump_cut_points": jump_cut_points,
        "opening_blur_applied": opening_blur_applied,
        "broll_slots_applied": broll_slots_applied,
        "broll_letterbox_applied": broll_letterbox_applied,
        "broll_letterbox_y_bottom": round(resolved_y_bottom, 4),
        "broll_letterbox_y_bottom_px": resolved_y_bottom_px,
        "backdrop_applied": backdrop_applied,
        "title_plate_applied": title_plate_applied,
        "title_enable_from_ms": title_enable_from_ms,
        "title_disable_from_ms": title_disable_from_ms,
        "ass_applied": ass_applied,
        "frosted_regions_applied": frosted_regions_applied,
        "overlay_windows_applied": overlay_windows_applied,
        "tail_pad_s": round(eff_tail_pad_s, 4),
        "tail_fade_out_s": round(tail_fade_dur_s, 4) if tail_fade_applied else 0.0,
        "tail_fade_applied": tail_fade_applied,
        "audio_tail_filtered": audio_tail_filtered,
        "audio_tail_filter_expr": audio_tail_filter_expr,
        "bgm_applied": has_bgm and has_voice_audio,
        "sfx_events_applied": sfx_events_count if has_voice_audio else 0,
        "audio_mixed": audio_mixed,
        "master_audio_used": master_audio_used,
        "master_audio_path": str(master_audio_path) if master_audio_used and master_audio_path is not None else None,
    }


# ============ 渲染后机器质检（-xerror + ebur128 + bt709） ============


def run_machine_qc(
    video_path: str | Path,
    *,
    expected_size: tuple[int, int] | None = None,
    target_lufs: float = -16.0,
    max_true_peak_dbtp: float = -1.0,
    ffmpeg_bin: str = "ffmpeg",
    ffprobe_bin: str = "ffprobe",
) -> dict[str, Any]:
    """执行渲染后全片机器质检（委托 `polish.machine_qc`，保留原符号与 mock 兼容）。"""

    return _run_machine_qc_impl(
        video_path,
        expected_size=expected_size,
        target_lufs=target_lufs,
        max_true_peak_dbtp=max_true_peak_dbtp,
        ffmpeg_bin=ffmpeg_bin,
        ffprobe_bin=ffprobe_bin,
        media_prober=probe_media_info,
        subprocess_run=subprocess.run,
    )


# ============ v3 三维风格解析、开场/正文分界与预演辅助 ============


def _is_picture_locked_context(ctx: PolishInputContext) -> bool:
    return bool(
        isinstance(ctx.handoff, Mapping)
        and (
            bool(ctx.handoff.get("picture_locked", False))
            or (
                isinstance(ctx.handoff.get("x_multicam"), Mapping)
                and bool(ctx.handoff["x_multicam"].get("picture_locked", False))
            )
        )
    )


def _infer_scene_from_context(ctx: PolishInputContext, *, is_picture_locked: bool) -> str:
    if is_picture_locked:
        return "multi-person-interview"
    raw_totals = [int(s.get("total_ms", 0) or 0) for s in ctx.speakers if isinstance(s, Mapping)]
    sum_total = sum(v for v in raw_totals if v > 0)
    active = 0
    for spk in ctx.speakers:
        if not isinstance(spk, Mapping):
            continue
        total_ms = int(spk.get("total_ms", 0) or 0)
        raw_ratio = spk.get("ratio")
        if isinstance(raw_ratio, (int, float)) and not isinstance(raw_ratio, bool):
            ratio = float(raw_ratio)
        elif sum_total > 0:
            ratio = total_ms / sum_total
        else:
            ratio = 0.0
        if ratio >= 0.08 and total_ms >= 3000:
            active += 1
    return "multi-person-interview" if active >= 2 else "solo-talking-head"


def _extract_style_state_pack_id(style_state: Mapping[str, Any] | None) -> str | None:
    if not isinstance(style_state, Mapping):
        return None
    for key in ("pack_id", "style_pack"):
        val = style_state.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, Mapping):
            nested = val.get("pack_id")
            if isinstance(nested, str) and nested.strip():
                return nested.strip()
    return None


def _resolve_polish_style_bundle(
    ctx: PolishInputContext,
    *,
    brand_profile: Mapping[str, Any],
    is_picture_locked: bool,
    style_arg: str | None = None,
    scene_arg: str | None = None,
    tweaks_arg: Mapping[str, Any] | None = None,
    style_state: Mapping[str, Any] | None = None,
    spec_meta: Mapping[str, Any] | None = None,
    user_packs_dir: str | Path | None = None,
) -> dict[str, Any]:
    """合并 CLI 参数、Studio Gate 2 `polish_style_state.json` 与 `polish_spec.json` 并解析 `effective_plan`。"""

    state_scene = (
        str(style_state.get("scene")).strip()
        if isinstance(style_state, Mapping) and isinstance(style_state.get("scene"), str) and style_state.get("scene").strip()
        else None
    )
    spec_scene = (
        str(spec_meta.get("scene")).strip()
        if isinstance(spec_meta, Mapping) and isinstance(spec_meta.get("scene"), str) and spec_meta.get("scene").strip()
        else None
    )
    resolved_scene = (
        style_scene_val
        if (style_scene_val := (scene_arg.strip() if isinstance(scene_arg, str) and scene_arg.strip() else None))
        else (state_scene if state_scene in SCENE_FORMATS else (spec_scene if spec_scene in SCENE_FORMATS else _infer_scene_from_context(ctx, is_picture_locked=is_picture_locked)))
    )
    if resolved_scene not in SCENE_FORMATS:
        raise PolishError(f"未知的 scene {resolved_scene!r}，允许范围: {sorted(SCENE_FORMATS)}")

    state_pack_id = _extract_style_state_pack_id(style_state)
    spec_pack_id = (
        str(spec_meta.get("style_pack")).strip()
        if isinstance(spec_meta, Mapping) and isinstance(spec_meta.get("style_pack"), str) and spec_meta.get("style_pack").strip()
        else None
    )
    cli_pack_id = style_arg.strip() if isinstance(style_arg, str) and style_arg.strip() else None

    explicit_scene_chosen = bool(
        (isinstance(scene_arg, str) and scene_arg.strip())
        or (state_scene in SCENE_FORMATS)
        or (spec_scene in SCENE_FORMATS)
    )
    if cli_pack_id is not None:
        resolved_pack_id: str | None = cli_pack_id
    elif state_pack_id is not None:
        resolved_pack_id = state_pack_id
    elif spec_pack_id is not None:
        resolved_pack_id = spec_pack_id
    elif explicit_scene_chosen:
        # 仅显式指定场景未指定风格包时，交由场景默认风格包决策
        resolved_pack_id = None
    else:
        resolved_pack_id = DEFAULT_STYLE_PACK_ID

    bgm_config = (
        dict(style_state["bgm_config"])
        if isinstance(style_state, Mapping) and isinstance(style_state.get("bgm_config"), Mapping)
        else None
    )
    bgm_overrides = (
        dict(style_state["bgm_overrides"])
        if isinstance(style_state, Mapping) and isinstance(style_state.get("bgm_overrides"), Mapping)
        else None
    )
    state_tweaks = (
        dict(style_state["tweaks"])
        if isinstance(style_state, Mapping) and isinstance(style_state.get("tweaks"), Mapping)
        else {}
    )

    def _extract_audio_tweak(src_cfg: Mapping[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k in _VALID_STYLE_AUDIO_TWEAK_KEYS:
            if k in src_cfg and src_cfg[k] is not None:
                out[k] = src_cfg[k]
        if src_cfg.get("no_bgm") is True:
            out["bgm_mode"] = "none"
        if isinstance(src_cfg.get("dry_windows"), list) and len(src_cfg["dry_windows"]) > 0:
            out["dry_windows_enabled"] = True
        return out

    # 统一优先级（P1-05）：若有显式 bgm_overrides 则仅覆盖显式字段，避免旧默认快照覆写 tweaks；
    # 无 bgm_overrides 时以 bgm_config 作底、state_tweaks 覆盖其上（显式 no_bgm=True 始终尊重），CLI tweaks_arg 最高。
    merged_tweaks: dict[str, Any] = {}
    if bgm_overrides is not None:
        if state_tweaks:
            merged_tweaks = deep_merge(merged_tweaks, state_tweaks)
        ov_audio = _extract_audio_tweak(bgm_overrides)
        if bgm_config is not None and bgm_config.get("no_bgm") is True:
            ov_audio["bgm_mode"] = "none"
        if ov_audio:
            merged_tweaks = deep_merge(merged_tweaks, {"audio": ov_audio})
    else:
        if bgm_config is not None:
            cfg_audio = _extract_audio_tweak(bgm_config)
            if cfg_audio:
                merged_tweaks = deep_merge(merged_tweaks, {"audio": cfg_audio})
        if state_tweaks:
            merged_tweaks = deep_merge(merged_tweaks, state_tweaks)
        if bgm_config is not None and bgm_config.get("no_bgm") is True:
            merged_tweaks = deep_merge(merged_tweaks, {"audio": {"bgm_mode": "none"}})

    if isinstance(tweaks_arg, Mapping) and tweaks_arg:
        merged_tweaks = deep_merge(merged_tweaks, tweaks_arg)

    packs_dir_path = Path(user_packs_dir).expanduser() if user_packs_dir is not None else None
    effective_plan = resolve_effective_plan(
        scene=resolved_scene,
        pack_id=resolved_pack_id,
        brand_profile=brand_profile,
        tweaks=merged_tweaks or None,
        picture_locked=is_picture_locked,
        user_packs_dir=packs_dir_path,
    )
    style_explicit = bool(
        cli_pack_id
        or state_pack_id
        or spec_pack_id
        or explicit_scene_chosen
        or merged_tweaks
        or bgm_config
    )
    return {
        "effective_plan": effective_plan,
        "scene": resolved_scene,
        "pack_id": effective_plan["pack_id"],
        "style_explicit": style_explicit,
        "bgm_config": bgm_config,
    }


def _detect_opening_reorder_ms(
    duration_ms: int,
    cuts: Sequence[Mapping[str, Any]],
    segments: Sequence[Mapping[str, Any]],
) -> int:
    limit = min(30_000, duration_ms * 35 // 100)
    reorder_times = [
        cut["timeline_ms"]
        for cut in cuts
        if isinstance(cut, Mapping)
        and cut.get("kind") == "reorder"
        and type(cut.get("timeline_ms")) is int
        and 0 < cut["timeline_ms"] <= limit
    ]
    if reorder_times:
        return min(reorder_times)

    for spans, time_key in ((cuts, "timeline_ms"), (segments, "start_ms")):
        previous_source = None
        for span in spans:
            if not isinstance(span, Mapping):
                previous_source = None
                continue
            source_start = span.get("source_start_ms")
            timeline = span.get(time_key)
            if (
                type(source_start) is int
                and previous_source is not None
                and source_start < previous_source
                and type(timeline) is int
                and 0 < timeline <= limit
            ):
                return timeline
            previous_source = source_start if type(source_start) is int else None
    return 0


def _is_explicit_opening_chapter(chapter: Mapping[str, Any]) -> bool:
    """判定章节是否明确标注为冷开场/金句/钩子/序/引言（严防普通顺叙或「程序/排序/顺序」误判）。"""
    kind = str(chapter.get("kind") or "").strip().lower()
    if kind in {"opening", "hook", "intro"}:
        return True
    title = str(chapter.get("title") or chapter.get("label") or chapter.get("short_title") or "").strip().lower()
    if not title:
        return False
    if title in {"序", "序章", "序幕", "序言", "前言", "引言", "引子"}:
        return True
    if title.startswith(("序 ", "序：", "序:", "序·", "序-")):
        return True
    return any(
        word in title
        for word in ("开场", "金句", "钩子", "导语", "片头", "引子", "引言", "序幕", "序言", "序章", "前言", "opening", "hook", "intro")
    )


def _resolve_body_start_ms(
    duration_ms: int,
    chapters: Sequence[Mapping[str, Any]],
    segments: Sequence[Mapping[str, Any]],
    *,
    cuts: Sequence[Mapping[str, Any]] = (),
    handoff: Mapping[str, Any] | None = None,
    effective_plan: Mapping[str, Any] | None = None,
    style_state: Mapping[str, Any] | None = None,
) -> int:
    """推导开场段结束 / 正文起始时间戳（毫秒），供 `title_appear_section == 'body'` 与 `opening_only` 音效使用。

    优先级：
    1. 显式 `body_start_ms` / `opening_end_ms`（含 `0`）最高优先；
    2. 重排开场证据（`handoff.cuts` `kind=="reorder"` 或 `source_start_ms` 倒退）；
    3. 明确带有开场/钩子/序/引言标签的首章（普通顺叙分章绝不误判为冷开场，直接返回 `0`）。
    """

    for src in (style_state, effective_plan):
        if isinstance(src, Mapping):
            for key in ("body_start_ms", "opening_end_ms"):
                val = src.get(key)
                if type(val) is int and 0 <= val < duration_ms:
                    return val

    handoff = handoff or {}
    reorder_ms = _detect_opening_reorder_ms(
        duration_ms,
        handoff.get("cuts") or cuts,
        segments or handoff.get("segments") or (),
    )
    if reorder_ms:
        return reorder_ms

    valid_chapters = [ch for ch in chapters if isinstance(ch, Mapping)]
    if not valid_chapters:
        return 0
    first = valid_chapters[0]
    start = first.get("start_ms", 0)
    if first.get("kind") == "body":
        return start if type(start) is int and 0 < start < duration_ms * 0.4 else 0
    if start != 0:
        return 0
    if not _is_explicit_opening_chapter(first):
        return 0
    if len(valid_chapters) == 1:
        end = first.get("end_ms")
        if type(end) is int and 0 < end <= min(30_000, duration_ms * 35 // 100):
            return end
    else:
        next_start = valid_chapters[1].get("start_ms")
        chapter_limit = min(35_000, duration_ms // 2)
        if type(next_start) is int and 0 < next_start <= chapter_limit:
            return next_start
    return 0


def _clean_default_title(raw_title: str) -> str:
    cleaned = CAMERA_FILENAME_RE.sub(" ", raw_title)
    cleaned = re.sub(r"\.(?:mp4|mov|m4v|mxf)$", "", cleaned, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", cleaned).strip(" _-—–·.()[]（）【】")


def _default_polish_chapters(
    ctx: PolishInputContext,
    body_start_ms: int,
    title: str,
) -> list[dict[str, Any]]:
    duration_ms = ctx.duration_ms
    body_segments = sorted(
        (
            seg for seg in ctx.segments
            if type(seg.get("start_ms")) is int and body_start_ms <= seg["start_ms"] < duration_ms
        ),
        key=lambda seg: seg["start_ms"],
    )
    boundaries = [body_start_ms]
    body_duration = duration_ms - body_start_ms
    if duration_ms >= 45_000 and body_duration >= 3_000:
        count = 4 if duration_ms >= 120_000 and body_duration >= 4_000 else 3
        natural_starts = sorted({seg["start_ms"] for seg in body_segments if seg["start_ms"] > body_start_ms})
        next_candidate = 0
        for index in range(1, count):
            ideal = body_start_ms + body_duration * index // count
            if len(natural_starts) >= count - 1:
                # 留出足够的后续字幕边界，保证每章都有独立时间窗。
                end_candidate = len(natural_starts) - (count - 1 - index)
                picked = min(range(next_candidate, end_candidate), key=lambda i: abs(natural_starts[i] - ideal))
                boundaries.append(natural_starts[picked])
                next_candidate = picked + 1
            else:
                radius = body_duration // (2 * count)
                candidates = (start for start in natural_starts if abs(start - ideal) < radius)
                boundaries.append(min(candidates, key=lambda start: (abs(start - ideal), start), default=ideal))
    boundaries.append(duration_ms)

    chapters = []
    for index, (start, end) in enumerate(zip(boundaries, boundaries[1:]), start=1):
        label = ""
        if len(boundaries) > 2:
            for seg in body_segments:
                if not start <= seg["start_ms"] < end:
                    continue
                phrase = re.sub(
                    r"^(?:(?:嗯+|啊+|然后|就是|就是说|那个|这个|那么)[ ，,、。]+)+",
                    "",
                    str(seg.get("text") or "").strip(),
                )
                phrase = re.split(r"[，。！？、；,.!?;]", phrase, maxsplit=1)[0].strip()
                if len(phrase) >= 3:
                    label = " ".join(phrase.split()[:5])[:16].strip()
                    break
        label = label or (f"第{index}节" if len(boundaries) > 2 else title)
        chapters.append({
            "chapter_id": f"ch_{index:02d}",
            "index": index,
            "kind": "body",
            "title": label,
            "short_title": label[:8],
            "start_ms": start,
            "end_ms": end,
        })
    return chapters


def _select_visual_layout_mode(
    norm_aspect: str,
    camera_plan: Mapping[str, Any],
    source_size: tuple[int, int],
) -> str:
    if norm_aspect == "16:9":
        return "landscape_169"
    src_ar = source_size[0] / max(1, source_size[1])
    shots = camera_plan.get("shots") if isinstance(camera_plan.get("shots"), Sequence) else ()
    has_focus = any(isinstance(s, Mapping) and s.get("mode") == "focus" for s in shots)
    if src_ar >= 1.05 and str(camera_plan.get("tier") or "center") == "center" and not has_focus:
        return "wide_in_vertical"
    return "portrait_full"


def _build_synthesized_handoff(
    ctx: PolishInputContext,
    *,
    video_path: Path,
    duration_ms: int,
    segments: Sequence[Mapping[str, Any]],
    chapters: Sequence[Mapping[str, Any]],
    cuts: Sequence[Mapping[str, Any]],
    cuts_ms: Sequence[int],
) -> dict[str, Any]:
    """为 `sfx_engine --action plan` 构造完整 handoff 字典（同时兼容 from_handoff 与 standalone_video）。"""

    base = copy.deepcopy(ctx.handoff) if isinstance(ctx.handoff, Mapping) else {}
    base["project_id"] = ctx.project_id
    base["cut_name"] = ctx.cut_name
    edited = dict(base.get("edited") or {}) if isinstance(base.get("edited"), Mapping) else {}
    edited.update(
        {
            "video_rel_path": str(video_path),
            "duration_ms": int(duration_ms),
            "width": ctx.width,
            "height": ctx.height,
            "fps": ctx.fps,
        }
    )
    base["edited"] = edited
    base["segments"] = [dict(s) for s in segments]
    base["chapters"] = [dict(c) for c in chapters]
    base["cuts"] = [dict(c) for c in cuts]
    base["cuts_ms"] = [int(t) for t in cuts_ms]
    return base


def _retime_span_list(
    items: Sequence[Mapping[str, Any]],
    *,
    win_start_ms: int,
    win_dur_ms: int,
    start_key: str = "start_ms",
    end_key: str = "end_ms",
    allow_open_end: bool = False,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    win_end_ms = win_start_ms + win_dur_ms
    for raw in items:
        if not isinstance(raw, Mapping):
            continue
        s = int(raw.get(start_key, 0) or 0)
        raw_e = raw.get(end_key)
        if raw_e is None and allow_open_end:
            e = win_end_ms
        elif isinstance(raw_e, (int, float)) and not isinstance(raw_e, bool):
            e = int(raw_e)
        else:
            continue
        cs = max(win_start_ms, s) - win_start_ms
        ce = min(win_end_ms, e) - win_start_ms
        if ce <= cs:
            continue
        cloned = copy.deepcopy(dict(raw))
        cloned[start_key] = cs
        cloned[end_key] = ce
        out.append(cloned)
    return out


def _extract_preview_source_clip(
    *,
    source_video: Path,
    source_sha256: str,
    win_start_ms: int,
    win_dur_ms: int,
    has_audio: bool,
    work_dir: Path,
    ffmpeg_bin: str,
    ffprobe_bin: str,
) -> tuple[Path, str, int]:
    """帧精确裁切 `--preview-window` 短窗预演源片并按输入指纹缓存。"""

    clip_tag = canonical_sha256(
        {"sha": source_sha256, "start_ms": win_start_ms, "dur_ms": win_dur_ms, "has_audio": has_audio}
    )[:12]
    preview_src = work_dir / f"preview_src_{clip_tag}.mp4"
    if not preview_src.is_file():
        cmd = [
            ffmpeg_bin,
            "-hide_banner",
            "-v",
            "error",
            "-y",
            "-ss",
            f"{win_start_ms / 1000.0:.6f}",
            "-t",
            f"{win_dur_ms / 1000.0:.6f}",
            "-i",
            str(source_video),
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
        ]
        if has_audio:
            cmd.extend(["-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2"])
        else:
            cmd.append("-an")
        cmd.append(str(preview_src))
        proc = subprocess.run(cmd, check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=180)
        if proc.returncode != 0 or not preview_src.is_file():
            raise PolishError(f"裁切预演窗口片段失败 (exit={proc.returncode}): {proc.stderr.strip()[-400:]}")
    info = probe_media_info(preview_src, ffprobe_bin=ffprobe_bin)
    return preview_src, file_sha256(preview_src), int(info["duration_ms"])


def _resolve_audio_path(raw_path: Any, project_dir: Path) -> str | None:
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    cand = Path(raw_path).expanduser()
    if not cand.is_absolute():
        cand = (project_dir / cand).resolve()
    return str(cand) if cand.is_file() else None


def _normalize_bgm_segments_for_mix(
    *,
    duration_ms: int,
    project_dir: Path,
    brand_profile: Mapping[str, Any],
    effective_audio: Mapping[str, Any],
    bgm_path: Path | None,
    bgm_explicit: bool,
    bgm_config: Mapping[str, Any] | None,
    existing_sfx_plan_v2: Mapping[str, Any] | None,
    style_explicit: bool,
) -> list[dict[str, Any]]:
    """按严格优先级解析传给 `sfx_engine` 的多段 `bgm_segments[]` 列表。"""

    default_vol = float((brand_profile.get("audio_defaults") or {}).get("bgm_volume_db", -20.0))
    if isinstance(bgm_config, Mapping) and isinstance(bgm_config.get("bgm_volume_db"), (int, float)):
        default_vol = float(bgm_config["bgm_volume_db"])

    def _single_seg(track: Path, *, vol_db: float | None = None, fade_in: int = 800, fade_out: int = 1600) -> dict[str, Any]:
        seg: dict[str, Any] = {
            "segment_id": "bgm_01",
            "start_ms": 0,
            "end_ms": int(duration_ms),
            "track_path": str(track),
            "fade_in_ms": min(max(0, int(fade_in)), max(100, duration_ms // 4)),
            "fade_out_ms": min(max(0, int(fade_out)), max(100, duration_ms // 3)),
            "loop": True,
            "offset_ms": 0,
        }
        if vol_db is not None:
            seg["volume_db"] = float(vol_db)
        return seg

    # 1. CLI 显式 --bgm 最高优先
    if bgm_explicit and bgm_path is not None and bgm_path.is_file():
        existing_vol: float | None = None
        fi, fo = 800, 1600
        if isinstance(existing_sfx_plan_v2, Mapping):
            ex_bgm = existing_sfx_plan_v2.get("bgm") if isinstance(existing_sfx_plan_v2.get("bgm"), Mapping) else {}
            if isinstance(ex_bgm.get("base_volume_db"), (int, float)):
                existing_vol = float(ex_bgm["base_volume_db"])
            if isinstance(ex_bgm.get("fade_in_ms"), int):
                fi = ex_bgm["fade_in_ms"]
            if isinstance(ex_bgm.get("fade_out_ms"), int):
                fo = ex_bgm["fade_out_ms"]
        vol = existing_vol if existing_vol is not None else default_vol
        return [_single_seg(bgm_path, vol_db=vol, fade_in=fi, fade_out=fo)]

    # 2. 解析结果为无音乐（effective_audio.bgm_mode=="none" 或 bgm_config.no_bgm==True）时，先归零空曲段再谈路径回退（P1-05）
    if (
        (isinstance(bgm_config, Mapping) and (bgm_config.get("no_bgm") is True or str(bgm_config.get("bgm_mode") or "").strip().lower() == "none"))
        or (style_explicit and str(effective_audio.get("bgm_mode") or "").strip().lower() == "none")
    ):
        return []

    # 3. Studio Gate 2 polish_style_state.json 的 bgm_config
    if isinstance(bgm_config, Mapping):
        raw_segs = bgm_config.get("bgm_segments")
        if isinstance(raw_segs, list) and raw_segs:
            resolved_list: list[dict[str, Any]] = []
            for idx, seg in enumerate(raw_segs, start=1):
                if not isinstance(seg, Mapping):
                    continue
                tpath = _resolve_audio_path(seg.get("track_path"), project_dir)
                if not tpath:
                    continue
                item = copy.deepcopy(dict(seg))
                item.setdefault("segment_id", f"bgm_{idx:02d}")
                item["track_path"] = tpath
                item["start_ms"] = max(0, int(item.get("start_ms", 0)))
                if item.get("end_ms") is not None:
                    item["end_ms"] = int(item["end_ms"])
                item["fade_in_ms"] = max(0, int(item.get("fade_in_ms", 800)))
                item["fade_out_ms"] = max(0, int(item.get("fade_out_ms", 1600)))
                if item.get("volume_db") is None and item.get("target_lufs") is None and item.get("base_volume_db") is None:
                    item["volume_db"] = default_vol
                resolved_list.append(item)
            if resolved_list:
                return resolved_list
        cfg_track = _resolve_audio_path(bgm_config.get("bgm_path") or bgm_config.get("track_path"), project_dir)
        if cfg_track is not None:
            return [_single_seg(Path(cfg_track), vol_db=default_vol)]

    # 4. 已有 sfx_plan (已上转 v2) 的 bgm_segments
    if isinstance(existing_sfx_plan_v2, Mapping):
        ex_segs = existing_sfx_plan_v2.get("bgm_segments")
        if isinstance(ex_segs, list) and ex_segs:
            resolved_ex: list[dict[str, Any]] = []
            for idx, seg in enumerate(ex_segs, start=1):
                if not isinstance(seg, Mapping):
                    continue
                tpath = _resolve_audio_path(seg.get("track_path"), project_dir)
                if not tpath:
                    continue
                item = copy.deepcopy(dict(seg))
                item.setdefault("segment_id", f"bgm_{idx:02d}")
                item["track_path"] = tpath
                resolved_ex.append(item)
            if resolved_ex:
                return resolved_ex

    # 5. 兜底 bgm_path（如 brand_profile 默认配乐）
    if bgm_path is not None and bgm_path.is_file():
        return [_single_seg(bgm_path, vol_db=default_vol)]

    return []


def _audio_plan_file_hashes(sfx_plan_v2: Mapping[str, Any] | None, project_dir: Path) -> dict[str, Any]:
    """提取音频终混依赖的全部外部音频文件指纹，确保仅换曲/改参数精准失效音频缓存。"""

    bgm_hashes: list[str | None] = []
    sfx_hashes: list[str | None] = []
    if isinstance(sfx_plan_v2, Mapping):
        for seg in sfx_plan_v2.get("bgm_segments") or []:
            if isinstance(seg, Mapping):
                tp = _resolve_audio_path(seg.get("track_path"), project_dir)
                bgm_hashes.append(file_sha256(tp) if tp else None)
        for ev in sfx_plan_v2.get("events") or []:
            if isinstance(ev, Mapping) and ev.get("enabled", True) is not False:
                asset = ev.get("asset") if isinstance(ev.get("asset"), Mapping) else {}
                lp = _resolve_audio_path(asset.get("local_path") or ev.get("local_path"), project_dir)
                sfx_hashes.append(file_sha256(lp) if lp else None)
    return {"bgm_file_hashes": bgm_hashes, "sfx_file_hashes": sfx_hashes}


def _run_subtitle_polish_if_enabled(
    segments: Sequence[Mapping[str, Any]],
    *,
    effective_plan: Mapping[str, Any],
    brand_profile: Mapping[str, Any],
    out_dir: Path,
    disable_subtitle_polish: bool = False,
    visual_only: bool = False,
    srt_filename: str = "subtitle_polished.srt",
    diff_filename: str = "subtitle_polish_diff.json",
) -> dict[str, Any] | None:
    """按风格包开关执行展示字幕非破坏性精校（绝不改写 handoff.json 与 edited.mp4）。"""

    if disable_subtitle_polish or visual_only or not segments:
        return None
    typo = effective_plan.get("typography") if isinstance(effective_plan.get("typography"), Mapping) else {}
    if not bool(typo.get("subtitle_polish_enabled", False)):
        return None

    corrections_raw = typo.get("subtitle_corrections") or typo.get("corrections")
    if not isinstance(corrections_raw, Mapping):
        bp_typo = brand_profile.get("typography") if isinstance(brand_profile.get("typography"), Mapping) else {}
        corrections_raw = bp_typo.get("subtitle_corrections") if isinstance(bp_typo.get("subtitle_corrections"), Mapping) else None
    corrections = {str(k): str(v) for k, v in corrections_raw.items()} if isinstance(corrections_raw, Mapping) else None

    max_chars_raw = typo.get("max_chars_per_line")
    max_chars = (
        int(max_chars_raw)
        if isinstance(max_chars_raw, int) and not isinstance(max_chars_raw, bool) and max_chars_raw > 0
        else DEFAULT_MAX_CHARS_PER_LINE
    )
    min_bc_raw = typo.get("min_backchannel_ms")
    min_bc = (
        int(min_bc_raw)
        if isinstance(min_bc_raw, int) and not isinstance(min_bc_raw, bool) and min_bc_raw >= 0
        else DEFAULT_MIN_BACKCHANNEL_MS
    )

    polish_res = polish_subtitles(
        [dict(s) for s in segments if isinstance(s, Mapping)],
        corrections=corrections,
        max_chars_per_line=max_chars,
        min_backchannel_ms=min_bc,
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    srt_out = write_polished_srt(polish_res["polished_segments"], out_dir / srt_filename)
    diff_out = write_polish_diff_json(polish_res, out_dir / diff_filename)
    visible_segments = [
        dict(seg)
        for seg in polish_res.get("polished_segments") or []
        if isinstance(seg, Mapping) and not seg.get("hidden")
    ]
    return {
        "enabled": True,
        "result": polish_res,
        "visible_segments": visible_segments,
        "srt_path": srt_out,
        "diff_json_path": diff_out,
        "diff_markdown": render_diff_markdown(polish_res),
        "stats": dict(polish_res.get("stats") or {}),
    }


def _clean_brand_text(val: Any) -> str:
    """过滤“默认品牌配置”等默认占位品牌名，禁止泄露到封面角标/系列名与开场标题卡。"""

    text = str(val or "").strip()
    if not text:
        return ""
    if text.lower() in _DEFAULT_BRAND_PLACEHOLDERS:
        return ""
    return text


def _sync_file_atomic(src: Path, dst: Path) -> None:
    """将已有文件内容原子同步至目标路径（纯标准库，零外部依赖）。"""

    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.tmp.{os.getpid()}")
    try:
        tmp.write_bytes(src.read_bytes())
        os.replace(tmp, dst)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _is_auto_planned_overlay_spec(spec: Mapping[str, Any] | None) -> bool:
    """判定一份 overlay_spec 是否由系统 auto_plan 自动生成（区分于用户手工锁版文件）。"""

    if not isinstance(spec, Mapping):
        return False
    if str(spec.get("source") or "").strip().lower() == "auto_plan":
        return True
    meta = spec.get("auto_plan_meta")
    if isinstance(meta, Mapping):
        if str(meta.get("source") or "").strip().lower() == "auto_plan":
            return True
        if "auto_overlay_enabled" in meta or "plan_fingerprint" in meta:
            return True
    return False


def _auto_overlay_matches_subtitle_policy(
    spec: Mapping[str, Any],
    *,
    opening_captions_enabled: bool,
    uniform_subtitle_lock: bool,
    portrait: bool,
) -> bool:
    """防止旧 Gate 2 文案锁版沿用已停用的开场字幕或旧版竖屏名牌。"""

    meta = spec.get("auto_plan_meta") if isinstance(spec.get("auto_plan_meta"), Mapping) else {}
    for event in spec.get("events") or []:
        if not isinstance(event, Mapping):
            continue
        event_id = str(event.get("event_id") or "")
        payload = event.get("payload") if isinstance(event.get("payload"), Mapping) else {}
        is_opening_caption = event_id.startswith(("ov_open_caption_", "ov_hook_pop_", "ov_hook_slam_")) or (
            payload.get("role") in ("opening_caption", "opening_hook")
        )
        if not opening_captions_enabled and is_opening_caption:
            return False
        if portrait and event_id.startswith("ov_lt_") and bool(meta.get("uniform_subtitle_lock")) != uniform_subtitle_lock:
            return False
    return True


def _strip_legacy_opening_captions(spec: dict[str, Any]) -> dict[str, Any]:
    """移除旧版开场替代字幕及其渲染缓存，保留其余手工动效。"""

    events = spec.get("events") or []
    kept = [
        event for event in events
        if not isinstance(event, Mapping) or not str(event.get("event_id") or "").startswith("ov_open_caption_")
    ]
    if len(kept) == len(events):
        return spec
    stripped = {**spec, "events": kept}
    stripped.pop("render_windows", None)
    stripped.pop("suppress_ranges", None)
    return stripped


def _compute_copy_sheet_hash_for_overlay(spec_meta: Mapping[str, Any] | None) -> str:
    """对 auto_spec 实际消费的语义文案切片计算稳定 SHA-256（polish_spec 与未改动 compiled_spec 哈希一致）。"""

    if not isinstance(spec_meta, Mapping):
        return canonical_sha256({})
    chapters_norm: list[dict[str, Any]] = []
    for ch in spec_meta.get("chapters") or []:
        if not isinstance(ch, Mapping):
            continue
        chapters_norm.append(
            {
                "title": str(ch.get("short_title") or ch.get("label") or ch.get("title") or "").strip(),
                "start_ms": ch.get("start_ms"),
                "end_ms": ch.get("end_ms"),
            }
        )
    cover_raw = spec_meta.get("cover") if isinstance(spec_meta.get("cover"), Mapping) else {}
    payload = {
        "title": str(spec_meta.get("title") or "").strip(),
        "subtitle": str(spec_meta.get("subtitle") or "").strip(),
        "descriptor": str(spec_meta.get("descriptor") or "").strip(),
        "badge": str(spec_meta.get("badge") or spec_meta.get("column_tag") or spec_meta.get("series") or "").strip(),
        "series_name": str(spec_meta.get("series_name") or "").strip(),
        "cover": {
            "headline": str(cover_raw.get("headline") or "").strip(),
            "subhead": str(cover_raw.get("subhead") or "").strip(),
            "badge": str(cover_raw.get("badge") or cover_raw.get("tag_pill") or "").strip(),
        },
        "chapters": chapters_norm,
        "speakers": spec_meta.get("speakers") or [],
        "guests": spec_meta.get("guests") or [],
        "lower_thirds": spec_meta.get("lower_thirds") or [],
        "opening_hooks": spec_meta.get("opening_hooks") or [],
        "hook_phrases": spec_meta.get("hook_phrases") or [],
        "hook_quotes": spec_meta.get("hook_quotes") or [],
        "cold_open_quotes": spec_meta.get("cold_open_quotes") or [],
        "slam_quotes": spec_meta.get("slam_quotes") or [],
        "keypoints": spec_meta.get("keypoints") or [],
        "key_points": spec_meta.get("key_points") or [],
        "punchlines": spec_meta.get("punchlines") or [],
    }
    return canonical_sha256(payload, strip_volatile=False)


def _compute_auto_overlay_plan_fingerprint(
    *,
    style_id: str,
    aspect: str,
    target_size: tuple[int, int],
    fps: float,
    duration_ms: int,
    body_start_ms: int,
    preview_window: float | None,
    copy_hash: str,
    effective_plan: Mapping[str, Any],
    brand_profile: Mapping[str, Any],
    broll_plan: Mapping[str, Any] | None,
    segments: Sequence[Mapping[str, Any]],
    chapters: Sequence[Mapping[str, Any]],
    speakers: Sequence[Mapping[str, Any]],
    quotes: Sequence[Mapping[str, Any]],
    theme: Mapping[str, Any],
    multicam_plan: Mapping[str, Any] | None = None,
) -> str:
    """计算自动编排 overlay_spec 的规划指纹（严禁纳入 audio 字段，保证仅换 BGM 绝不击穿 Track B 与 -c:v copy 缓存）。"""

    broll_busy: list[list[int]] = []
    if isinstance(broll_plan, Mapping):
        for sl in broll_plan.get("slots") or []:
            if isinstance(sl, Mapping) and str(sl.get("status") or "locked").lower() != "skipped":
                try:
                    broll_busy.append([int(sl.get("start_ms", 0)), int(sl.get("end_ms", 0))])
                except (TypeError, ValueError):
                    continue
    identity = brand_profile.get("identity") if isinstance(brand_profile.get("identity"), Mapping) else {}
    palette = brand_profile.get("palette") if isinstance(brand_profile.get("palette"), Mapping) else {}
    typography = effective_plan.get("typography") if isinstance(effective_plan.get("typography"), Mapping) else {}
    seg_digest = [
        {
            "s": int(s.get("start_ms", 0) or 0),
            "e": int(s.get("end_ms", 0) or 0),
            "t": str(s.get("text") or "").strip(),
            "sp": s.get("speaker_id") or s.get("speaker"),
        }
        for s in segments
        if isinstance(s, Mapping)
    ]
    payload = {
        "algo": _ORCHESTRATOR_ALGO_VERSION,
        "style_id": str(style_id or ""),
        "aspect": str(aspect or "9:16"),
        "target_size": [int(target_size[0]), int(target_size[1])],
        "fps": round(float(fps or 30.0), 3),
        "duration_ms": int(duration_ms),
        "body_start_ms": int(body_start_ms),
        "preview_window": round(float(preview_window), 3) if preview_window is not None else None,
        "copy_hash": str(copy_hash or ""),
        "overlay_cfg": effective_plan.get("overlay") if isinstance(effective_plan.get("overlay"), Mapping) else {},
        "motion_cfg": effective_plan.get("motion") if isinstance(effective_plan.get("motion"), Mapping) else {},
        "uniform_subtitle_lock": typography.get("uniform_subtitle_lock", True),
        "brand_visual": {
            "display_name": str(brand_profile.get("display_name") or ""),
            "identity": dict(identity),
            "palette": dict(palette),
        },
        "broll_busy": broll_busy,
        "multicam_plan": summarize_multicam_plan_for_fingerprint(multicam_plan),
        "theme": dict(theme) if isinstance(theme, Mapping) else {},
        "speakers": [dict(sp) for sp in speakers if isinstance(sp, Mapping)],
        "chapters": [
            {
                "title": str(c.get("short_title") or c.get("label") or c.get("title") or "").strip(),
                "start_ms": c.get("start_ms"),
                "end_ms": c.get("end_ms"),
            }
            for c in chapters
            if isinstance(c, Mapping)
        ],
        "quotes": [dict(q) for q in quotes if isinstance(q, Mapping)],
        "segments": seg_digest,
    }
    return canonical_sha256(payload, strip_volatile=False)


def _overlay_spec_matches_canvas(
    spec: Mapping[str, Any] | None,
    *,
    style_id: str,
    target_w: int,
    target_h: int,
    duration_ms: int,
) -> bool:
    """检查已有 overlay_spec 的画幅尺寸、时长与风格是否与当前渲染一致。"""

    if not isinstance(spec, Mapping):
        return False
    canvas = spec.get("canvas") if isinstance(spec.get("canvas"), Mapping) else {}
    try:
        cw = int(canvas.get("width") or 0)
        ch = int(canvas.get("height") or 0)
        cdur = int(canvas.get("duration_ms") or 0)
    except (TypeError, ValueError):
        return False
    if cw != int(target_w) or ch != int(target_h):
        return False
    if cdur > 0 and abs(cdur - int(duration_ms)) > 250:
        return False
    meta = spec.get("auto_plan_meta") if isinstance(spec.get("auto_plan_meta"), Mapping) else {}
    recorded_style = str(meta.get("style_id") or "").strip()
    if recorded_style and style_id and recorded_style != style_id:
        return False
    return True


def _has_frosted_title_event(
    overlay_spec: Mapping[str, Any] | None,
    *,
    active_event_ids: set[str] | None = None,
) -> bool:
    """判断 overlay_spec 中是否存在有效（且在已渲染窗口中落地）的毛玻璃开场标题卡事件。"""

    if not isinstance(overlay_spec, Mapping):
        return False
    for ev in overlay_spec.get("events") or []:
        if not isinstance(ev, Mapping):
            continue
        kind = str(ev.get("kind") or "")
        payload = ev.get("payload") if isinstance(ev.get("payload"), Mapping) else {}
        is_frosted_title = kind == "frostedTitleCard" or (
            kind == "chapterCard" and bool(payload.get("frosted_backdrop"))
        )
        if not is_frosted_title:
            continue
        if active_event_ids is None:
            return True
        eid = str(ev.get("event_id") or "").strip()
        if eid and eid in active_event_ids:
            return True
    return False


def _filter_overlay_spec_for_sfx(
    overlay_spec: Mapping[str, Any] | None,
    *,
    disable_track_b: bool,
    dry_run: bool,
    valid_overlay_windows: Sequence[Mapping[str, Any]],
) -> dict[str, Any] | None:
    """仅向 sfx_engine 传入真实启用且实际参与渲染的动效事件（P1-08：--no-track-b 或前景缺失绝不凭空挂音效）。"""

    if disable_track_b or not isinstance(overlay_spec, Mapping):
        return None
    if dry_run:
        return dict(overlay_spec)
    active_ids: set[str] = set()
    for win in valid_overlay_windows:
        if not isinstance(win, Mapping):
            continue
        for eid in win.get("event_ids") or []:
            if isinstance(eid, str) and eid.strip():
                active_ids.add(eid.strip())
    kept_events: list[dict[str, Any]] = []
    for ev in overlay_spec.get("events") or []:
        if not isinstance(ev, Mapping):
            continue
        render_mode = str(ev.get("render_mode") or "").strip().lower()
        eid = str(ev.get("event_id") or "").strip()
        if render_mode == "ffmpeg_native" or (eid and eid in active_ids) or (not active_ids and bool(valid_overlay_windows)):
            kept_events.append(dict(ev))
    if not kept_events:
        return None
    filtered = dict(overlay_spec)
    filtered["events"] = kept_events
    return filtered


def _load_locked_subtitle_segments(
    locked_srt_path: Path,
    locked_diff_path: Path | None,
    *,
    duration_ms: int | None = None,
    expected_diff_sha256: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """从 Gate 2 冻结的精校字幕快照恢复可见字幕段与统计（消费 diff JSON 前强校验 SHA-256）。"""

    stats: dict[str, Any] = {}
    if locked_diff_path is not None and locked_diff_path.is_file():
        norm_expected = str(expected_diff_sha256 or "").strip().lower()
        if not norm_expected:
            raise PolishError(
                "Gate 2 精校字幕 diff 缺少校验哈希 subtitle_polish_diff_sha256，拒绝消费未校验的 polished_segments"
            )
        actual_diff_sha = file_sha256(locked_diff_path)
        if actual_diff_sha != norm_expected:
            raise PolishError(
                f"Gate 2 精校字幕 diff 内容哈希校验失败（期望 {norm_expected[:12]}，实际 {actual_diff_sha[:12]}），拒绝渲染"
            )
        try:
            diff_doc = read_json(locked_diff_path)
        except (OSError, ValueError) as exc:
            raise PolishError(f"Gate 2 精校字幕 diff 文件损坏无法解析: {exc}") from exc
        if isinstance(diff_doc, Mapping):
            if isinstance(diff_doc.get("stats"), Mapping):
                stats = dict(diff_doc["stats"])
            raw_segs = diff_doc.get("polished_segments")
            if isinstance(raw_segs, Sequence) and not isinstance(raw_segs, (str, bytes)):
                visible = [
                    dict(s)
                    for s in raw_segs
                    if isinstance(s, Mapping) and not s.get("hidden")
                ]
                if visible:
                    return visible, stats
    parsed = parse_and_validate_srt(locked_srt_path, duration_ms=duration_ms)
    return parsed, stats


_COVER_ASPECT_ALIAS_MAP: dict[str, str] = {
    "34": "34",
    "3:4": "34",
    "3x4": "34",
    "916": "916",
    "9:16": "916",
    "9x16": "916",
    "43": "43",
    "4:3": "43",
    "4x3": "43",
    "169": "169",
    "16:9": "169",
    "16x9": "169",
}
_ALL_COVER_ASPECTS: tuple[str, ...] = ("34", "916", "43", "169")


def resolve_cover_aspects(
    target_aspect: str,
    *,
    embed_first_frame: bool,
    explicit_aspects: str | Sequence[str] | None = None,
) -> list[str]:
    """按目标画幅智能分流封面出图列表，避免竖屏默认出横版封面、横屏默认出竖版封面。

    - 显式传入 `"all"` → `["34", "916", "43", "169"]`；
    - 显式传入逗号列表或序列（如 `"34,43,169"` / `["34", "916"]`）→ 按显式列表保序去重渲染；
    - 未传或传入 `"auto"`：
      - 目标画幅为竖屏（`9:16` / `9x16`）→ `["34", "916"]`（开首帧）或 `["34"]`（关首帧）；
      - 目标画幅为横屏（`16:9` / `16x9`）→ `["169", "43"]`。
    """
    tokens: list[str] = []
    if isinstance(explicit_aspects, str):
        tokens = [
            tok.strip().lower().replace("：", ":").replace("×", "x")
            for tok in re.split(r"[,，\s]+", explicit_aspects)
            if tok.strip()
        ]
    elif isinstance(explicit_aspects, Sequence) and not isinstance(explicit_aspects, (bytes, bytearray)):
        for item in explicit_aspects:
            for tok in re.split(r"[,，\s]+", str(item or "")):
                cleaned = tok.strip().lower().replace("：", ":").replace("×", "x")
                if cleaned:
                    tokens.append(cleaned)

    if tokens and not all(tok == "auto" for tok in tokens):
        if "all" in tokens:
            return list(_ALL_COVER_ASPECTS)
        resolved: list[str] = []
        seen: set[str] = set()
        for tok in tokens:
            if tok == "auto":
                continue
            mapped = _COVER_ASPECT_ALIAS_MAP.get(tok)
            if mapped is None:
                raise PolishError(
                    f"不支持的封面画幅参数 {tok!r}（可选: auto / all / 34 / 916 / 43 / 169）"
                )
            if mapped not in seen:
                seen.add(mapped)
                resolved.append(mapped)
        if resolved:
            return resolved

    norm_raw = str(target_aspect or "9:16").strip().lower().replace("：", ":").replace("×", "x")
    is_portrait = norm_raw in {"9:16", "9x16", "916", "portrait", "vertical", "3:4", "3x4", "34"}
    if not is_portrait and norm_raw not in {"16:9", "16x9", "169", "landscape", "horizontal", "4:3", "4x3", "43"}:
        is_portrait = normalize_aspect_label(target_aspect) == "9:16"
    if is_portrait:
        return ["34", "916"] if embed_first_frame else ["34"]
    return ["169", "43"]


def _resolve_subtitle_size(
    typo: Mapping[str, Any] | None,
    brand_typo: Mapping[str, Any] | None,
    *,
    is_portrait: bool,
) -> int:
    """兼容读取 subtitle_size_9_16 / subtitle_size_9x16（及 16_9 / 16x9），消除风格包与 brand_profile 键名差异。"""
    keys = ("subtitle_size_9_16", "subtitle_size_9x16") if is_portrait else ("subtitle_size_16_9", "subtitle_size_16x9")
    default_val = 62 if is_portrait else 46
    for src in (typo, brand_typo):
        if not isinstance(src, Mapping):
            continue
        for key in keys:
            val = src.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and int(val) > 0:
                return int(val)
    return default_val


def _clean_optional_cover_text(raw: Any) -> str:
    if raw is None:
        return ""
    cleaned = str(raw).strip()
    if cleaned in ("", "[留空]", "留空"):
        return ""
    return cleaned


def _build_cover_spec_from_copy(
    cover_copy: Mapping[str, Any] | None,
    *,
    compiled_spec: Mapping[str, Any],
    theme: Mapping[str, Any],
    brand_profile: Mapping[str, Any],
    project_id: str,
    cover_selection: Mapping[str, Any] | None = None,
    template_override: str | None = None,
) -> dict[str, Any]:
    """将 Gate 1/2 锁版封面文案桥接为 `plugins/cover_engine` 标准 `cover_spec` 结构（含场景标题与风格模板）。

    严格区分「key 缺失」与「Gate 2 显式留空 `""` / `[留空]`」，杜绝 Gate 2 显式清空后被 Gate 1 旧值回填覆盖。
    """

    src = dict(cover_copy) if isinstance(cover_copy, Mapping) else {}
    sel = dict(cover_selection) if isinstance(cover_selection, Mapping) else {}
    brand_cover = (
        brand_profile.get("cover")
        if isinstance(brand_profile, Mapping) and isinstance(brand_profile.get("cover"), Mapping)
        else {}
    )
    brand_default_tpl = str(brand_cover.get("default_template") or DEFAULT_COVER_TEMPLATE).strip().lower()
    raw_tpl = str(
        template_override
        or src.get("template")
        or sel.get("template")
        or brand_default_tpl
    ).strip().lower()
    if raw_tpl == "auto":
        raw_tpl = str(sel.get("template") or src.get("template") or brand_default_tpl).strip().lower()

    headline = str(
        src.get("headline")
        or sel.get("headline")
        or src.get("title")
        or compiled_spec.get("title")
        or theme.get("title")
        or project_id
    ).strip()

    if "subhead" in src:
        subhead = _clean_optional_cover_text(src.get("subhead"))
    elif "subhead" in sel:
        subhead = _clean_optional_cover_text(sel.get("subhead"))
    else:
        subhead = _clean_optional_cover_text(compiled_spec.get("subtitle") or theme.get("subtitle") or "")

    if "scene_title" in src:
        scene_title = normalize_multiline_text(src.get("scene_title"))
    elif "scene_title" in sel:
        scene_title = normalize_multiline_text(sel.get("scene_title"))
    else:
        scene_title = normalize_multiline_text(
            brand_cover.get("default_scene_prefix")
            or src.get("badge")
            or src.get("tag_pill")
            or ""
        )
    if scene_title and not _clean_brand_text(scene_title.replace("\n", " ")):
        scene_title = ""

    badge = _clean_brand_text(
        scene_title.replace("\n", " · ")
        if scene_title
        else (src.get("tag_pill") or src.get("badge"))
    )
    identity = brand_profile.get("identity") if isinstance(brand_profile.get("identity"), Mapping) else {}
    series_name = (
        _clean_brand_text(src.get("series_name"))
        or _clean_brand_text(compiled_spec.get("series_name"))
        or _clean_brand_text(identity.get("channel_name"))
        or _clean_brand_text(brand_profile.get("display_name"))
    )
    raw_small = src.get("small_lines")
    raw_accent = src.get("accent_lines")
    small_lines = (
        [str(x).strip() for x in raw_small if str(x).strip()]
        if isinstance(raw_small, Sequence) and not isinstance(raw_small, (str, bytes))
        else ([subhead] if subhead else [])
    )
    accent_lines = (
        [str(x).strip() for x in raw_accent if str(x).strip()]
        if isinstance(raw_accent, Sequence) and not isinstance(raw_accent, (str, bytes))
        else ([headline] if headline else [])
    )
    if "embed_first_frame" in src:
        embed_first = bool(src.get("embed_first_frame"))
    elif "embed_first_frame" in sel:
        embed_first = bool(sel.get("embed_first_frame"))
    else:
        embed_first = bool(brand_cover.get("embed_first_frame", True))

    out: dict[str, Any] = {
        "template": raw_tpl or DEFAULT_COVER_TEMPLATE,
        "title": headline,
        "headline": headline,
        "subhead": subhead,
        "scene_title": scene_title,
        "badge": badge,
        "tag_pill": badge,
        "small_lines": small_lines,
        "accent_lines": accent_lines,
        "series_name": series_name,
        "embed_first_frame": embed_first,
    }
    if isinstance(src.get("palette"), Mapping) and src["palette"]:
        out["palette"] = dict(src["palette"])
    ev_path = src.get("evidence_image_path") or sel.get("evidence_image_path")
    if ev_path:
        out["evidence_image_path"] = str(ev_path)
    return out


def prepend_cover_first_frame(
    video_path: str | Path,
    cover_image_path: str | Path,
    *,
    duration_s: float = 0.10,
    encoder: str = "auto",
    ffmpeg_bin: str = "ffmpeg",
) -> dict[str, Any]:
    """将定版封面作为极短首帧（默认 0.10s / 约 3 帧）原子压入成片第 1 帧，不偏移正文口播与字幕时间轴。"""
    import shutil

    src_video = Path(video_path).resolve()
    cover_img = Path(cover_image_path).resolve()
    if not src_video.is_file():
        raise PolishError(f"待压入首帧的成片不存在: {src_video}")
    if not cover_img.is_file():
        raise PolishError(f"待压入首帧的封面图片不存在: {cover_img}")

    ffmpeg = shutil.which(ffmpeg_bin) or ffmpeg_bin
    ffprobe_cand = Path(ffmpeg).with_name("ffprobe")
    ffprobe = str(ffprobe_cand) if ffprobe_cand.is_file() else (shutil.which("ffprobe") or "ffprobe")
    probe = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-show_streams",
            "-of",
            "json",
            str(src_video),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    streams = (json.loads(probe.stdout or "{}").get("streams") or [])
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if v_stream is None:
        raise PolishError(f"成片缺少视频流，无法压入封面首帧: {src_video}")

    w = int(v_stream.get("width") or 1080)
    h = int(v_stream.get("height") or 1920)
    fps_raw = str(v_stream.get("avg_frame_rate") or v_stream.get("r_frame_rate") or "30/1")
    try:
        if "/" in fps_raw:
            num, den = fps_raw.split("/", 1)
            fps_val = max(15.0, min(60.0, float(num) / max(1.0, float(den))))
        else:
            fps_val = max(15.0, min(60.0, float(fps_raw)))
    except ValueError:
        fps_val = 30.0
    fps_str = f"{fps_val:.3f}".rstrip("0").rstrip(".")

    lead_s = max(0.04, min(0.5, float(duration_s)))
    enc = pick_video_encoder(ffmpeg) if encoder == "auto" else encoder
    tmp_out = src_video.with_name(f".{src_video.stem}.firstframe{src_video.suffix}")

    cmd = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        "-loop",
        "1",
        "-t",
        f"{lead_s:.3f}",
        "-i",
        str(cover_img),
    ]
    if a_stream is not None:
        sr = int(a_stream.get("sample_rate") or 48000)
        ch = int(a_stream.get("channels") or 2)
        cl = "mono" if ch == 1 else "stereo"
        cmd.extend(
            [
                "-f",
                "lavfi",
                "-t",
                f"{lead_s:.3f}",
                "-i",
                f"anullsrc=r={sr}:cl={cl}",
                "-i",
                str(src_video),
                "-filter_complex",
                (
                    f"[0:v]scale={w}:{h}:force_original_aspect_ratio=decrease,"
                    f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=#070F1D,"
                    f"fps={fps_str},format=yuv420p,setsar=1,setpts=PTS-STARTPTS[cv];"
                    f"[2:v]fps={fps_str},format=yuv420p,setsar=1,setpts=PTS-STARTPTS[mv];"
                    f"[1:a]aresample={sr},aformat=sample_rates={sr}:channel_layouts={cl},asetpts=PTS-STARTPTS[ca];"
                    f"[2:a]aresample={sr},aformat=sample_rates={sr}:channel_layouts={cl},asetpts=PTS-STARTPTS[ma];"
                    f"[cv][ca][mv][ma]concat=n=2:v=1:a=1[outv][outa]"
                ),
                "-map",
                "[outv]",
                "-map",
                "[outa]",
            ]
        )
    else:
        cmd.extend(
            [
                "-i",
                str(src_video),
                "-filter_complex",
                (
                    f"[0:v]scale={w}:{h}:force_original_aspect_ratio=decrease,"
                    f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=#070F1D,"
                    f"fps={fps_str},format=yuv420p,setsar=1,setpts=PTS-STARTPTS[cv];"
                    f"[1:v]fps={fps_str},format=yuv420p,setsar=1,setpts=PTS-STARTPTS[mv];"
                    f"[cv][mv]concat=n=2:v=1:a=0[outv]"
                ),
                "-map",
                "[outv]",
            ]
        )

    cmd.extend(["-c:v", enc])
    if enc == "libx264":
        cmd.extend(["-preset", "fast", "-crf", "18"])
    elif enc == "h264_videotoolbox":
        cmd.extend(["-b:v", "10M"])
    cmd.extend(
        [
            "-pix_fmt",
            "yuv420p",
            "-color_primaries",
            "bt709",
            "-color_trc",
            "bt709",
            "-colorspace",
            "bt709",
        ]
    )
    if a_stream is not None:
        cmd.extend(["-c:a", "aac", "-b:a", "192k"])
    cmd.extend(["-movflags", "+faststart", str(tmp_out)])

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0 or not tmp_out.is_file():
            raise PolishError(f"封面压入视频第 1 帧失败: {(proc.stderr or '')[-400:]}")
        os.replace(tmp_out, src_video)
    finally:
        if tmp_out.exists():
            try:
                tmp_out.unlink()
            except OSError:
                pass

    return {
        "embedded": True,
        "duration_s": lead_s,
        "cover_image": str(cover_img),
        "video_path": str(src_video),
        "sha256": file_sha256(src_video),
        "file_size_bytes": src_video.stat().st_size,
    }


# ============ 总控编排器 PolishOrchestrator ============


def _resolve_orchestrator_lock_dir(input_path: str | Path, workdir: str | Path | None = None) -> Path | None:
    """推导写锁目标 Cut 目录（与 `load_polish_input_context` 共用 `_resolve_polish_directory_cut`，不提前创建不存在路径）。"""

    target = Path(input_path).expanduser()
    if not target.exists():
        return None
    resolved = target.resolve()
    if resolved.is_dir():
        cut_dir, _handoff_file, _cut_name = _resolve_polish_directory_cut(resolved)
        return cut_dir
    if _is_handoff_json_file(resolved):
        return resolved.parent
    if workdir is not None:
        return Path(workdir).expanduser().resolve()
    return resolved.parent / f"{resolved.stem}.talkcut"


def _invalidate_manifest_before_video_replace(manifest_path: Path) -> bool:
    """在原子替换磁盘 `final.mp4` 前先让旧 `polish_manifest.json` 失效并清空旧 Gate 3 审批绑定。

    彻底杜绝替换后至新清单落盘前中断留下「磁盘视频 B + 旧清单 A 仍可被旧审批通过」窗口。
    """

    if not manifest_path.is_file():
        return False
    try:
        prev = read_json(manifest_path)
    except (OSError, ValueError):
        return False
    if not isinstance(prev, dict):
        return False
    qc = prev.get("qc")
    if not isinstance(qc, dict):
        qc = {}
        prev["qc"] = qc
    qc["human_review"] = {
        "status": "pending",
        "board_html_rel_path": None,
        "reviewed_at": None,
        "reviewer": None,
        "decision_json_rel_path": None,
        "final_video_sha256": None,
        "notes": "",
    }
    outputs = prev.get("outputs")
    if isinstance(outputs, dict) and isinstance(outputs.get("final_video"), dict):
        outputs["final_video"]["sha256"] = ""
    prev["updated_at"] = _utc_now_iso()
    atomic_write_json(manifest_path, prev)
    return True


def _sync_transitional_manifest_after_video_replace(
    manifest_path: Path,
    *,
    final_video_meta: Mapping[str, Any],
    machine_qc: Mapping[str, Any],
    delivery_checklist: Mapping[str, Any],
) -> None:
    """紧接 `os.replace` 后立即同步过渡清单的新成片 SHA 与 `human_review=pending`，防止后续阶段异常留下失配清单。"""

    if not manifest_path.is_file():
        return
    try:
        prev = read_json(manifest_path)
    except (OSError, ValueError):
        return
    if not isinstance(prev, dict):
        return
    outputs = prev.get("outputs")
    if not isinstance(outputs, dict):
        outputs = {}
        prev["outputs"] = outputs
    outputs["final_video"] = copy.deepcopy(dict(final_video_meta))
    qc = prev.get("qc")
    if not isinstance(qc, dict):
        qc = {}
        prev["qc"] = qc
    qc["machine_qc"] = copy.deepcopy(dict(machine_qc))
    qc["delivery_checklist"] = copy.deepcopy(dict(delivery_checklist))
    qc["human_review"] = {
        "status": "pending",
        "board_html_rel_path": None,
        "reviewed_at": None,
        "reviewer": None,
        "decision_json_rel_path": None,
        "final_video_sha256": None,
        "notes": "",
    }
    prev["updated_at"] = _utc_now_iso()
    atomic_write_json(manifest_path, prev)


def _locked_input_op(fn: Callable[..., Any]) -> Callable[..., Any]:
    """在 `init_project` / `render` 入口统一获取共享 Cut 目录级跨进程写锁。"""

    @functools.wraps(fn)
    def _wrapper(self: PolishOrchestrator, input_path: str | Path, *args: Any, **kwargs: Any) -> Any:
        pw = kwargs.get("preview_window")
        if pw is not None and (isinstance(pw, bool) or float(pw) <= 0.0):
            raise PolishError(f"preview_window 必须大于 0 秒，当前为: {pw!r}")
        lock_dir = _resolve_orchestrator_lock_dir(input_path, workdir=kwargs.get("workdir"))
        with self._acquire_cut_lock(lock_dir):
            return fn(self, input_path, *args, **kwargs)

    return _wrapper


def _locked_ctx_op(fn: Callable[..., Any]) -> Callable[..., Any]:
    """在基于 `PolishInputContext` 的写操作入口获取共享 Cut 目录级跨进程写锁。"""

    @functools.wraps(fn)
    def _wrapper(self: PolishOrchestrator, ctx: PolishInputContext, *args: Any, **kwargs: Any) -> Any:
        with self._acquire_cut_lock(ctx.project_dir):
            return fn(self, ctx, *args, **kwargs)

    return _wrapper


class PolishOrchestrator:
    """`pe polish` 端到端单遍合成与插件调度总控。"""

    def __init__(
        self,
        *,
        repo_root: str | Path | None = None,
        plugin_runner: PluginRunner | None = None,
        ffmpeg_bin: str = "ffmpeg",
        ffprobe_bin: str = "ffprobe",
        lock_timeout_s: float = 15.0,
    ) -> None:
        self.plugin_runner = plugin_runner or PluginRunner(repo_root=repo_root)
        self.ffmpeg_bin = ffmpeg_bin
        self.ffprobe_bin = ffprobe_bin
        self.lock_timeout_s = max(0.0, float(lock_timeout_s))

    @contextmanager
    def _acquire_cut_lock(
        self,
        cut_dir: Path | None,
        *,
        timeout_s: float | None = None,
    ) -> Iterator[Path | None]:
        """在写/渲染入口获取共享跨进程目录级文件锁，超时转为可读 `PolishError`。"""

        if cut_dir is None:
            yield None
            return
        eff_timeout = self.lock_timeout_s if timeout_s is None else max(0.0, float(timeout_s))
        try:
            with cut_write_lock(cut_dir, timeout_s=eff_timeout) as lock_path:
                yield lock_path
        except CutLockTimeoutError as exc:
            raise PolishError(
                f"无法获取 Cut 目录写锁，请等待另一 Studio 实例或 CLI 渲染/写入任务完成：{exc}",
                exit_code=1,
            ) from exc

    def _load_state(self, polish_dir: Path) -> dict[str, Any]:
        state_path = polish_dir / ".state.json"
        if state_path.is_file():
            try:
                data = read_json(state_path)
                if isinstance(data, dict):
                    return data
            except (OSError, ValueError):
                pass
        return {"stages": {}}

    def _save_state(self, polish_dir: Path, state: Mapping[str, Any]) -> None:
        atomic_write_json(polish_dir / ".state.json", state)

    def _is_stage_cache_hit(
        self,
        state: Mapping[str, Any],
        stage_name: str,
        sig: str,
        required_files: Sequence[Path],
    ) -> bool:
        entry = (state.get("stages") or {}).get(stage_name)
        if not isinstance(entry, Mapping) or entry.get("sig") != sig:
            return False
        recorded_hashes = entry.get("output_hashes")
        if not isinstance(recorded_hashes, Mapping):
            return False
        for fpath in required_files:
            if not fpath.is_file():
                return False
            key = fpath.name
            if recorded_hashes.get(key) != file_sha256(fpath):
                return False
        return True

    def _record_stage_cache(
        self,
        state: dict[str, Any],
        stage_name: str,
        sig: str,
        output_files: Sequence[Path],
        *,
        meta: Mapping[str, Any] | None = None,
    ) -> None:
        hashes = {f.name: file_sha256(f) for f in output_files if f.is_file()}
        entry: dict[str, Any] = {
            "sig": sig,
            "output_hashes": hashes,
            "updated_at": _utc_now_iso(),
        }
        if meta is not None:
            entry["meta"] = copy.deepcopy(dict(meta))
        state.setdefault("stages", {})[stage_name] = entry

    def _get_stage_cache_meta(self, state: Mapping[str, Any], stage_name: str) -> dict[str, Any]:
        entry = (state.get("stages") or {}).get(stage_name)
        if isinstance(entry, Mapping) and isinstance(entry.get("meta"), Mapping):
            return copy.deepcopy(dict(entry["meta"]))
        return {}

    def _try_run_plugin(
        self,
        plugin_name: str,
        command_args: Sequence[str],
        *,
        input_payload: Mapping[str, Any],
        output_path: Path,
        secret_keys: Sequence[str] = (),
        timeout_sec: float = 600,
    ) -> PluginResult | None:
        """安全调度 Layer 2 插件：目录缺失或执行返回非 0 时保留完整退出码信息不直接崩毁总控。"""

        try:
            return self.plugin_runner.run(
                plugin_name,
                command_args,
                input_payload=input_payload,
                output_path=output_path,
                secret_keys=secret_keys,
                timeout_sec=timeout_sec,
                check=False,
            )
        except PluginError as exc:
            return PluginResult(
                ok=False,
                plugin_name=plugin_name,
                exit_code=exc.exit_code,
                exit_category=exc.exit_category,
                duration_ms=0,
                output_path=output_path,
                error={"code": exc.exit_category.name, "message": exc.message},
            )

    def _prepare_draft_overlay(
        self,
        ctx: PolishInputContext,
        sidecars: Mapping[str, Any],
        *,
        style_bundle: Mapping[str, Any],
        aspect: str,
        polish_spec: Mapping[str, Any],
        visual_segments: Sequence[Mapping[str, Any]],
        refresh_stale: bool = False,
    ) -> tuple[dict[str, Any] | None, Path | None, list[str]]:
        """复用 Track B 自动规划，给 Gate 2 编订表提供可审阅的动效文案。"""

        effective_plan = style_bundle["effective_plan"]
        brand_profile = sidecars["brand_profile"]
        warnings: list[str] = []
        overlay_spec: dict[str, Any] | None = (
            copy.deepcopy(dict(sidecars["overlay_spec"]))
            if isinstance(sidecars.get("overlay_spec"), Mapping)
            else None
        )
        overlay_spec_path: Path | None = sidecars.get("overlay_spec_path")
        plan_overlay_cfg = effective_plan.get("overlay") if isinstance(effective_plan.get("overlay"), Mapping) else {}
        auto_overlay_enabled = bool(plan_overlay_cfg.get("auto_overlay_enabled"))
        ov_plugin_ok = (self.plugin_runner.repo_root / "plugins" / "overlay_bridge").is_dir()

        if overlay_spec is not None and _is_auto_planned_overlay_spec(overlay_spec) and not auto_overlay_enabled:
            overlay_spec = None
            overlay_spec_path = None
        elif auto_overlay_enabled and not ctx.visual_only and ov_plugin_ok:
            target_size = resolve_target_size(aspect, (ctx.width, ctx.height))
            chapters = [dict(c) for c in (polish_spec.get("chapters") or ctx.chapters) if isinstance(c, Mapping)]
            body_start_ms = _resolve_body_start_ms(
                ctx.duration_ms,
                chapters,
                ctx.segments,
                cuts=ctx.cuts,
                effective_plan=effective_plan,
                style_state=sidecars.get("style_state"),
            )
            copy_hash = _compute_copy_sheet_hash_for_overlay(polish_spec)
            multicam_plan = sidecars.get("multicam_plan")
            auto_ov_fp = _compute_auto_overlay_plan_fingerprint(
                style_id=style_bundle["pack_id"],
                aspect=aspect,
                target_size=target_size,
                fps=ctx.fps,
                duration_ms=ctx.duration_ms,
                body_start_ms=body_start_ms,
                preview_window=None,
                copy_hash=copy_hash,
                effective_plan=effective_plan,
                brand_profile=brand_profile,
                broll_plan=sidecars.get("broll_plan"),
                segments=visual_segments,
                chapters=chapters,
                speakers=ctx.speakers,
                quotes=ctx.quotes,
                theme=ctx.theme,
                multicam_plan=multicam_plan,
            )
            need_auto_plan = (
                overlay_spec is None
                or not overlay_spec.get("events")
                or (
                    refresh_stale
                    and _is_auto_planned_overlay_spec(overlay_spec)
                    and str(overlay_spec.get("plan_fingerprint") or "") != auto_ov_fp
                )
            )
            if need_auto_plan:
                work_dir = ctx.polish_dir / "work"
                work_dir.mkdir(parents=True, exist_ok=True)
                auto_spec_target = ctx.polish_dir / "overlay_spec.json"
                synth_handoff = _build_synthesized_handoff(
                    ctx,
                    video_path=ctx.video_path,
                    duration_ms=ctx.duration_ms,
                    segments=visual_segments,
                    chapters=chapters,
                    cuts=ctx.cuts,
                    cuts_ms=ctx.cuts_ms,
                )
                plan_backend = str(plan_overlay_cfg.get("backend") or "auto").strip().lower()
                brand_backend = str((brand_profile.get("engines") or {}).get("overlay_backend") or "auto").strip().lower()
                overlay_backend = (
                    plan_backend
                    if plan_backend in {"rk", "hyperframes"}
                    else (brand_backend if brand_backend in {"auto", "rk", "hyperframes"} else "auto")
                )
                ap_params: dict[str, Any] = {
                    "handoff": synth_handoff,
                    "effective_plan": effective_plan,
                    "aspect": aspect,
                    "style_id": style_bundle["pack_id"],
                    "preview_window": None,
                    "copy_hash": copy_hash,
                    "plan_fingerprint": auto_ov_fp,
                    "copy_sheet": polish_spec,
                    "brand_profile": brand_profile,
                    "broll_plan": sidecars.get("broll_plan"),
                    "body_start_ms": body_start_ms,
                    "backend": overlay_backend,
                    "canvas": {
                        "width": target_size[0],
                        "height": target_size[1],
                        "fps": ctx.fps,
                        "duration_ms": ctx.duration_ms,
                    },
                }
                if isinstance(multicam_plan, Mapping):
                    ap_params["multicam_plan"] = dict(multicam_plan)
                ap_result = self._try_run_plugin(
                    "overlay_bridge",
                    [],
                    input_payload={
                        "schema_version": "talkcut.plugin_req/v1",
                        "action": "auto_plan",
                        "workdir": str(work_dir),
                        "params": ap_params,
                    },
                    output_path=work_dir / "overlay_auto_plan_init_result.json",
                )
                if ap_result is not None and ap_result.ok and isinstance(ap_result.output_data, Mapping):
                    ap_data = (
                        ap_result.output_data.get("data")
                        if isinstance(ap_result.output_data.get("data"), Mapping)
                        else ap_result.output_data
                    )
                    planned_spec = ap_data.get("overlay_spec")
                    if isinstance(planned_spec, Mapping):
                        overlay_spec = dict(planned_spec)
                        overlay_spec_path = auto_spec_target
                        atomic_write_json(auto_spec_target, overlay_spec)
                    for w in ap_result.warnings:
                        if w not in warnings:
                            warnings.append(w)
                else:
                    ap_err = (
                        (ap_result.error or {}).get("message")
                        if ap_result is not None and isinstance(ap_result.error, Mapping)
                        else "auto_plan 执行失败"
                    )
                    warnings.append(f"编订表预跑 overlay_bridge auto_plan 不可用 ({ap_err})，编订表暂不含自动动效草案")

        return overlay_spec, overlay_spec_path, warnings

    def _prepare_export_overlay(
        self,
        polish_dir: Path,
        polish_spec: Mapping[str, Any],
        *,
        subtitle_polish_enabled: bool,
    ) -> tuple[dict[str, Any] | None, list[str]]:
        input_ref = polish_spec.get("input_rel_path")
        source = polish_dir / input_ref if isinstance(input_ref, str) and input_ref else None
        if source is None or not source.is_file():
            source = _find_handoff_in_dir(polish_dir.parent)
        if source is None:
            return None, []
        is_handoff = _is_handoff_json_file(source)
        with self._acquire_cut_lock(source.parent if is_handoff else polish_dir.parent):
            ctx, sidecars = load_polish_input_context(
                source,
                workdir=polish_dir if is_handoff else polish_dir.parent,
                visual_only=polish_spec.get("visual_only") is True,
                ffprobe_bin=self.ffprobe_bin,
            )
            style_bundle = _resolve_polish_style_bundle(
                ctx,
                brand_profile=sidecars["brand_profile"],
                is_picture_locked=_is_picture_locked_context(ctx),
                style_state=sidecars.get("style_state"),
                spec_meta=polish_spec,
            )
            visual_segments = ctx.segments
            if subtitle_polish_enabled and (diff_path := polish_dir / "subtitle_polish_diff.json").is_file():
                diff = read_json(diff_path)
                if isinstance(diff, Mapping) and isinstance(diff.get("polished_segments"), list):
                    visual_segments = diff["polished_segments"]
            overlay, _, warnings = self._prepare_draft_overlay(
                ctx,
                sidecars,
                style_bundle=style_bundle,
                aspect=normalize_aspect_label(str(polish_spec.get("aspect") or "9:16")),
                polish_spec=polish_spec,
                visual_segments=visual_segments,
            )
            return overlay, warnings

    @_locked_input_op
    def init_project(
        self,
        input_path: str | Path,
        *,
        aspect: str = "9:16",
        framing: str = "auto",
        brand: str | None = None,
        style: str | None = None,
        scene: str | None = None,
        tweaks: Mapping[str, Any] | None = None,
        user_packs_dir: str | Path | None = None,
        srt_path: str | Path | None = None,
        visual_only: bool = False,
        disable_subtitle_polish: bool = False,
        multicam_plan_path: str | Path | None = None,
        workdir: str | Path | None = None,
        brands_dir: str | Path | None = None,
    ) -> dict[str, Any]:
        """`pe polish init`：归一化双入口、解析三维风格包、探测旁路文件、判定双人切镜策略并生成初始 `polish_spec.json` + Gate 2 草稿表。"""

        ctx, sidecars = load_polish_input_context(
            input_path,
            srt_path=srt_path,
            visual_only=visual_only,
            workdir=workdir,
            brand_arg=brand,
            multicam_plan_arg=multicam_plan_path,
            brands_dir=brands_dir,
            ffprobe_bin=self.ffprobe_bin,
        )
        ctx.polish_dir.mkdir(parents=True, exist_ok=True)
        brand_profile = sidecars["brand_profile"]
        norm_aspect = normalize_aspect_label(aspect)
        is_picture_locked = _is_picture_locked_context(ctx)

        spec_path = ctx.polish_dir / "polish_spec.json"
        existing_spec = read_json(spec_path) if spec_path.is_file() else None
        style_bundle = _resolve_polish_style_bundle(
            ctx,
            brand_profile=brand_profile,
            is_picture_locked=is_picture_locked,
            style_arg=style,
            scene_arg=scene,
            tweaks_arg=tweaks,
            style_state=sidecars.get("style_state"),
            spec_meta=existing_spec if isinstance(existing_spec, Mapping) else None,
            user_packs_dir=user_packs_dir,
        )
        effective_plan = style_bundle["effective_plan"]

        recommendation = detect_framing_recommendation(
            (ctx.width, ctx.height),
            ctx.speakers,
            target_aspect=norm_aspect,
            brand_profile=brand_profile,
            requested_framing=framing,
            handoff=ctx.handoff,
        )
        if "product_demo_disable_face_crop" in (effective_plan.get("guardrails_applied") or []):
            recommendation = {
                **recommendation,
                "selected_tier": "center",
                "recommended_tier": "center",
                "auto_activated": False,
                "needs_confirmation": False,
            }

        # 生成初始 polish_spec.json（草稿，后续由 copy_sheet 编译为 polish_spec.compiled.json）
        if not spec_path.is_file():
            palette = brand_profile.get("palette") or {}
            typo = effective_plan["typography"]
            title = _clean_default_title(str(ctx.theme.get("title") or ctx.project_id)) or "视频分享"
            body_start_ms = _resolve_body_start_ms(
                ctx.duration_ms,
                ctx.chapters,
                ctx.segments,
                cuts=ctx.cuts,
                effective_plan=effective_plan,
                style_state=sidecars.get("style_state"),
            )
            chapters = (
                _default_polish_chapters(ctx, body_start_ms, title)
                if not ctx.chapters or (len(ctx.chapters) == 1 and ctx.duration_ms >= 45_000)
                else ctx.chapters
            )
            if len(chapters) == 1 and CAMERA_FILENAME_RE.search(str(chapters[0].get("title") or "")):
                chapter_title = _clean_default_title(str(chapters[0]["title"])) or title
                chapters = [{**chapters[0], "title": chapter_title, "short_title": chapter_title[:8]}]
            raw_init_subtitle = str(ctx.theme.get("subtitle") or "")
            init_title_style = str(effective_plan["visual"].get("title_style") or "").strip()
            if init_title_style == "editorial_frameless" and _looks_like_personal_bio(raw_init_subtitle):
                raw_init_subtitle = _resolve_editorial_top_subtitle(
                    raw_init_subtitle,
                    compiled_spec={},
                    ctx=ctx,
                    brand_profile=brand_profile,
                )
            brand_cover = (
                brand_profile.get("cover")
                if isinstance(brand_profile.get("cover"), Mapping)
                else {}
            )
            init_cover_sel = load_cover_selection(ctx.project_dir) or {}
            init_cover_tpl = str(
                init_cover_sel.get("template")
                or brand_cover.get("default_template")
                or DEFAULT_COVER_TEMPLATE
            ).strip().lower()
            init_cover_embed = (
                bool(init_cover_sel.get("embed_first_frame"))
                if "embed_first_frame" in init_cover_sel
                else bool(brand_cover.get("embed_first_frame", True))
            )
            init_cover_scene = str(
                init_cover_sel.get("scene_title")
                if "scene_title" in init_cover_sel
                else (
                    _clean_brand_text(brand_cover.get("default_scene_prefix"))
                    or _clean_brand_text((brand_profile.get("identity") or {}).get("channel_name"))
                    or ""
                )
            )
            init_cover_subhead = str(
                init_cover_sel.get("subhead")
                if "subhead" in init_cover_sel
                else (ctx.theme.get("subtitle") or "")
            )
            polish_spec: dict[str, Any] = {
                "clip_id": ctx.cut_name,
                "project_id": ctx.project_id,
                "cut_name": ctx.cut_name,
                "input_rel_path": _rel_posix(ctx.handoff_path or ctx.video_path, ctx.polish_dir),
                "visual_only": ctx.visual_only,
                "aspect": norm_aspect,
                "scene": style_bundle["scene"],
                "style_pack": style_bundle["pack_id"],
                "effective_plan_sha256": effective_plan["plan_sha256"],
                "title": title,
                "subtitle": raw_init_subtitle,
                "descriptor": "",
                "footer": "",
                "footer_policy": "explicitly_omitted",
                "chapters": chapters,
                "quotes": ctx.quotes,
                "cover": {
                    "template": init_cover_tpl or DEFAULT_COVER_TEMPLATE,
                    "headline": str(init_cover_sel.get("headline") or title),
                    "subhead": init_cover_subhead,
                    "scene_title": init_cover_scene,
                    "badge": _clean_brand_text((brand_profile.get("identity") or {}).get("channel_name")),
                    "embed_first_frame": init_cover_embed,
                },
                "palette": {
                    "accent_color": str(palette.get("accent") or "#E5A84B"),
                    "reason": "来自 brand_profile 默认配置",
                },
                "font_sizes": {
                    "title": 62,
                    "subtitle": 54,
                    "caption": _resolve_subtitle_size(
                        typo,
                        brand_profile.get("typography") if isinstance(brand_profile.get("typography"), Mapping) else None,
                        is_portrait=(norm_aspect == "9:16"),
                    ),
                },
            }
            atomic_write_json(spec_path, polish_spec)
        else:
            polish_spec = dict(existing_spec) if isinstance(existing_spec, Mapping) else read_json(spec_path)
            if style is not None or scene is not None:
                polish_spec["scene"] = style_bundle["scene"]
                polish_spec["style_pack"] = style_bundle["pack_id"]
                polish_spec["effective_plan_sha256"] = effective_plan["plan_sha256"]
                atomic_write_json(spec_path, polish_spec)

        # 展示字幕自动精校（仅写 polish/subtitle_polished.srt + subtitle_polish_diff.json，绝不触碰 handoff.json）
        sub_polish = _run_subtitle_polish_if_enabled(
            ctx.segments,
            effective_plan=effective_plan,
            brand_profile=brand_profile,
            out_dir=ctx.polish_dir,
            disable_subtitle_polish=disable_subtitle_polish,
            visual_only=ctx.visual_only,
        )
        # 在 polish_spec.json 显式记录精校字幕开关态，供 Gate 2 锁版快照精确识别漂移（P1-01）
        desired_sub_polish_flag = bool(sub_polish is not None)
        if polish_spec.get("subtitle_polish_enabled") is not desired_sub_polish_flag or polish_spec.get("aspect") != norm_aspect:
            polish_spec["subtitle_polish_enabled"] = desired_sub_polish_flag
            polish_spec["aspect"] = norm_aspect
            atomic_write_json(spec_path, polish_spec)

        init_overlay_spec, init_overlay_spec_path, overlay_warnings = self._prepare_draft_overlay(
            ctx,
            sidecars,
            style_bundle=style_bundle,
            aspect=norm_aspect,
            polish_spec=polish_spec,
            visual_segments=sub_polish["visible_segments"] if sub_polish is not None else ctx.segments,
            refresh_stale=True,
        )
        init_warnings = [*(sidecars.get("warnings") or []), *overlay_warnings]

        # 导出 Gate 2 画面文字编订.md（附带展示字幕精校对比区块与精校/动效文案哈希供人工确认锁版）
        sheet_path = ctx.polish_dir / "画面文字编订.md"
        srt_rel = _rel_posix(ctx.srt_path, ctx.polish_dir) if ctx.srt_path is not None else None
        sheet_info = export_copy_sheet(
            polish_spec,
            sheet_path,
            overlay_spec=init_overlay_spec,
            srt_rel_path=srt_rel,
            subtitle_polish_diff_md=sub_polish["diff_markdown"] if sub_polish else None,
            subtitle_polished_srt_path=sub_polish["srt_path"] if sub_polish else None,
            subtitle_polish_diff_path=sub_polish["diff_json_path"] if sub_polish else None,
            discover_overlay=False,
        )

        # 若 auto_activated 且尚无 camera_plan.json，则自动产出 camera_plan
        camera_plan_path: Path | None = sidecars.get("camera_plan_path")
        if camera_plan_path is None and recommendation["auto_activated"]:
            cam_res = self.generate_camera_plan(
                ctx,
                brand_profile=brand_profile,
                target_aspect=norm_aspect,
                tier=recommendation["selected_tier"],
            )
            camera_plan_path = Path(cam_res["camera_plan_path"])

        return {
            "ok": True,
            "mode": ctx.mode,
            "project_id": ctx.project_id,
            "cut_name": ctx.cut_name,
            "project_dir": str(ctx.project_dir),
            "polish_dir": str(ctx.polish_dir),
            "aspect": norm_aspect,
            "scene": style_bundle["scene"],
            "style_pack": style_bundle["pack_id"],
            "effective_plan": effective_plan,
            "effective_plan_sha256": effective_plan["plan_sha256"],
            "framing_recommendation": recommendation,
            "polish_spec_path": str(spec_path),
            "copy_sheet_path": str(sheet_path),
            "copy_sheet_sha256": sheet_info["copy_sheet_sha256"],
            "overlay_spec_path": str(init_overlay_spec_path) if init_overlay_spec_path else None,
            "subtitle_polished_srt_path": str(sub_polish["srt_path"]) if sub_polish else None,
            "subtitle_polish_diff_path": str(sub_polish["diff_json_path"]) if sub_polish else None,
            "subtitle_polish_stats": sub_polish["stats"] if sub_polish else None,
            "camera_plan_path": str(camera_plan_path) if camera_plan_path else None,
            "discovered_sidecars": {k: (str(v) if v else None) for k, v in ctx.discovered_sidecars.items()},
            "skipped_sidecars": sidecars["skipped_reasons"],
            "warnings": init_warnings,
            "needs_transcribe": ctx.needs_transcribe,
        }

    @_locked_ctx_op
    def generate_camera_plan(
        self,
        ctx: PolishInputContext,
        *,
        brand_profile: Mapping[str, Any],
        target_aspect: str = "9:16",
        tier: str = "center",
        calibrate_roi: str | None = None,
        force: bool = False,
        output_path: str | Path | None = None,
        cache_stage: str = "camera_plan",
        work_dir: str | Path | None = None,
    ) -> dict[str, Any]:
        """生成并落盘 `camera_plan.json`（支持自定义 output_path 与独立 cache_stage 隔离预演）；`heavy-director` 缺依赖自动回退 `light-director`。"""

        ctx.polish_dir.mkdir(parents=True, exist_ok=True)
        out_path = Path(output_path).expanduser().resolve() if output_path is not None else (ctx.polish_dir / "camera_plan.json")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        cam_work_dir = Path(work_dir).expanduser().resolve() if work_dir is not None else (ctx.polish_dir / "work")
        norm_aspect = normalize_aspect_label(target_aspect)
        target_size = resolve_target_size(norm_aspect, (ctx.width, ctx.height))
        state = self._load_state(ctx.polish_dir)

        cam_sig = compute_stage_fingerprint(
            {
                "video_sha256": ctx.video_sha256,
                "duration_ms": ctx.duration_ms,
                "tier": tier,
                "target_aspect": norm_aspect,
                "calibrate_roi": calibrate_roi,
                "speakers": ctx.speakers,
                "cuts_ms": ctx.cuts_ms,
                "brand_camera": brand_slice_hash(brand_profile, "camera"),
            },
            stage_name=cache_stage,
            algo_version=_ORCHESTRATOR_ALGO_VERSION,
        )

        if not force and self._is_stage_cache_hit(state, cache_stage, cam_sig, [out_path]):
            cached_plan = read_json(out_path)
            if not validate_camera_plan(cached_plan):
                return {
                    "camera_plan": cached_plan,
                    "camera_plan_path": str(out_path),
                    "tier_used": cached_plan["tier"],
                    "fallback_used": False,
                    "cached": True,
                    "warnings": [],
                }

        warnings: list[str] = []
        fallback_used = False
        plan: dict[str, Any] | None = None

        if tier == "heavy-director":
            plugin_out = cam_work_dir / "camera_cv_result.json"
            plugin_out.parent.mkdir(parents=True, exist_ok=True)
            req_payload = {
                "schema_version": "talkcut.plugin_req/v1",
                "action": "direct",
                "params": {
                    "video_path": str(ctx.video_path),
                    "input_video_sha256": ctx.video_sha256,
                    "source_size": [ctx.width, ctx.height],
                    "target_size": [target_size[0], target_size[1]],
                    "fps": ctx.fps,
                    "duration_ms": ctx.duration_ms,
                    "speakers": ctx.speakers,
                    "cuts_ms": ctx.cuts_ms,
                    "chapters": ctx.chapters,
                    "camera_policy": brand_profile.get("camera") or {},
                },
            }
            res = self._try_run_plugin(
                "camera_cv",
                ["--action", "direct"],
                input_payload=req_payload,
                output_path=plugin_out,
                timeout_sec=600,
            )
            if res is not None and res.ok and isinstance(res.output_data, Mapping):
                candidate = res.output_data.get("camera_plan") or (res.output_data.get("data") or {}).get("camera_plan")
                if isinstance(candidate, Mapping) and not validate_camera_plan(candidate):
                    plan = dict(candidate)
            if plan is None:
                code = res.exit_code if res is not None else int(PluginExitCode.MISSING_DEP)
                msg = (res.error or {}).get("message") if res and isinstance(res.error, Mapping) else "插件不可用"
                warnings.append(
                    f"heavy-director (plugins/camera_cv) 不可用 (exit={code}: {msg})，已自动安全回退 Tier 1 light-director"
                )
                fallback_used = True
                tier = "light-director"

        if plan is None and tier == "light-director":
            plan = generate_light_director_plan(
                ctx.video_path,
                (ctx.width, ctx.height),
                ctx.duration_ms,
                target_aspect=norm_aspect,
                fps=ctx.fps,
                input_video_sha256=ctx.video_sha256,
                speakers=ctx.speakers,
                cuts_ms=ctx.cuts_ms,
                chapters=ctx.chapters,
                brand_profile=brand_profile,
                calibrate_roi=calibrate_roi,
                ffmpeg_bin=self.ffmpeg_bin,
            )

        if plan is None:
            plan = build_center_camera_plan(
                (ctx.width, ctx.height),
                ctx.duration_ms,
                target_aspect=norm_aspect,
                fps=ctx.fps,
                input_video_sha256=ctx.video_sha256,
                brand_profile=brand_profile,
            )

        atomic_write_json(out_path, plan)
        self._record_stage_cache(state, cache_stage, cam_sig, [out_path])
        self._save_state(ctx.polish_dir, state)

        return {
            "camera_plan": plan,
            "camera_plan_path": str(out_path),
            "tier_used": plan["tier"],
            "fallback_used": fallback_used,
            "cached": False,
            "warnings": warnings,
        }

    @_locked_input_op
    def render(
        self,
        input_path: str | Path,
        *,
        aspect: str = "9:16",
        framing: str = "auto",
        brand: str | None = None,
        style: str | None = None,
        scene: str | None = None,
        preview_window: float | None = None,
        tweaks: Mapping[str, Any] | None = None,
        user_packs_dir: str | Path | None = None,
        srt_path: str | Path | None = None,
        visual_only: bool = False,
        camera_plan_path: str | Path | None = None,
        multicam_plan_path: str | Path | None = None,
        broll_plan_path: str | Path | None = None,
        overlay_spec_path: str | Path | None = None,
        sfx_plan_path: str | Path | None = None,
        disable_sfx: bool = False,
        bgm_path: str | Path | None = None,
        workdir: str | Path | None = None,
        brands_dir: str | Path | None = None,
        encoder: str = "auto",
        overlay_backend: str = "auto",
        skip_cover: bool = False,
        cover_template: str | None = None,
        cover_first_frame: bool | None = None,
        cover_aspects: str | Sequence[str] | None = None,
        skip_review_board: bool = False,
        export_nle_formats: Sequence[str] = (),
        allow_unconfirmed_copy: bool = False,
        allow_unconfirmed_bgm: bool = False,
        disable_subtitle_polish: bool = False,
        disable_track_b: bool = False,
        force: bool = False,
        dry_run: bool = False,
        tail_pad_s: float = 0.0,
        tail_fade_out_s: float | None = None,
    ) -> dict[str, Any]:
        """执行 `pe polish render` 完整单遍合成管线并输出通过强校验的 `polish_manifest.json`。"""

        if preview_window is not None:
            if isinstance(preview_window, bool) or float(preview_window) <= 0.0:
                raise PolishError(f"preview_window 必须大于 0 秒，当前为: {preview_window!r}")

        is_preview = preview_window is not None
        t_total_start = time.monotonic()
        ctx, sidecars = load_polish_input_context(
            input_path,
            srt_path=srt_path,
            visual_only=visual_only,
            workdir=workdir,
            brand_arg=brand,
            camera_plan_arg=camera_plan_path,
            multicam_plan_arg=multicam_plan_path,
            broll_plan_arg=broll_plan_path,
            overlay_spec_arg=overlay_spec_path,
            sfx_plan_arg=sfx_plan_path,
            bgm_arg=bgm_path,
            brands_dir=brands_dir,
            ffprobe_bin=self.ffprobe_bin,
        )
        ctx.polish_dir.mkdir(parents=True, exist_ok=True)
        work_dir = ctx.polish_dir / "work"
        work_dir.mkdir(parents=True, exist_ok=True)
        # 预演全量中间产物严格隔离于独立 preview 子目录，绝不覆写正式计划或产物（P1-12）
        active_work_dir = (work_dir / "preview") if is_preview else work_dir
        active_work_dir.mkdir(parents=True, exist_ok=True)

        brand_profile = sidecars["brand_profile"]
        norm_aspect = normalize_aspect_label(aspect)
        target_w, target_h = resolve_target_size(norm_aspect, (ctx.width, ctx.height))
        effective_is_portrait = (norm_aspect == "9:16") or (norm_aspect == "source" and target_h > target_w)
        aspect_key = "9x16" if effective_is_portrait else "16x9"

        # Gate 2 文案锁版门禁检查（沉默不是同意）
        sheet_path = ctx.polish_dir / "画面文字编订.md"
        compiled_spec_path = ctx.polish_dir / "polish_spec.compiled.json"
        copy_check = verify_copy_confirmation(compiled_spec_path, sheet_path if sheet_path.is_file() else None)
        if not copy_check["ok"] and not allow_unconfirmed_copy:
            raise PolishError(
                f"Gate 2 文案尚未锁版，拒绝正式渲染（{copy_check.get('reason')}）。"
                "请先执行 `pe polish copy export` 审阅确认后再执行 `pe polish copy apply`。"
            )

        # Gate 2 音乐锁版门禁检查（P1-03）：存在 polish_style_state.json 且为正式渲染时强制校验 bgm_confirm_sha256 + 磁盘音频内容哈希
        raw_style_state = sidecars.get("style_state")
        if (
            sidecars.get("style_state_path") is not None
            and not is_preview
            and not force
            and not allow_unconfirmed_bgm
        ):
            if not isinstance(raw_style_state, Mapping):
                raise PolishError(
                    "Gate 2 音乐状态文件 polish_style_state.json 无法解析，拒绝跳过音乐锁进行正式渲染。"
                    "请修复状态文件并在 Studio 重新确认音乐，或显式传 --allow-unconfirmed-bgm。"
                )
            state_bgm_cfg = raw_style_state.get("bgm_config")
            expected_bgm_sha, live_bgm_assets = compute_bgm_confirm_sha256(
                state_bgm_cfg if isinstance(state_bgm_cfg, Mapping) else {},
                ctx.project_dir,
            )
            stored_bgm_sha = str(raw_style_state.get("bgm_confirm_sha256") or "").strip()
            cli_bgm_mismatch = False
            if sidecars.get("bgm_explicit") and sidecars.get("bgm_path") is not None:
                cli_bgm_resolved = str(Path(sidecars["bgm_path"]).resolve())
                cli_bgm_hash = file_sha256(cli_bgm_resolved)
                if cli_bgm_resolved not in live_bgm_assets or live_bgm_assets.get(cli_bgm_resolved) != cli_bgm_hash:
                    cli_bgm_mismatch = True
            if (
                not stored_bgm_sha
                or stored_bgm_sha != expected_bgm_sha
                or "__missing__" in live_bgm_assets.values()
                or cli_bgm_mismatch
            ):
                raise PolishError(
                    "Gate 2 音乐配置或素材尚未确认锁版（bgm_confirm_sha256 为空、配置已变更或同路径音频文件已替换），拒绝正式渲染。"
                    "请先在 Studio 完成音乐确认，或显式传 --force / --allow-unconfirmed-bgm。"
                )

        compiled_spec = read_json(compiled_spec_path) if compiled_spec_path.is_file() else {}
        base_spec_path = ctx.polish_dir / "polish_spec.json"
        base_spec = read_json(base_spec_path) if base_spec_path.is_file() else {}
        spec_meta = compiled_spec if isinstance(compiled_spec, Mapping) and compiled_spec else (
            base_spec if isinstance(base_spec, Mapping) else {}
        )

        state = self._load_state(ctx.polish_dir)
        stage_timings: dict[str, int] = {}
        cache_hits: list[str] = []
        cache_misses: list[str] = []
        warnings: list[str] = list(sidecars["skipped_reasons"].values()) + list(sidecars.get("warnings") or [])

        # 阶段 0：三维风格解析（Scene × Style Pack × Brand + polish_style_state.json）
        is_picture_locked = _is_picture_locked_context(ctx)
        style_bundle = _resolve_polish_style_bundle(
            ctx,
            brand_profile=brand_profile,
            is_picture_locked=is_picture_locked,
            style_arg=style,
            scene_arg=scene,
            tweaks_arg=tweaks,
            style_state=raw_style_state,
            spec_meta=spec_meta,
            user_packs_dir=user_packs_dir,
        )
        effective_plan = style_bundle["effective_plan"]
        style_explicit = bool(style_bundle["style_explicit"])
        bgm_config = style_bundle["bgm_config"]

        # 解析片尾自然气口与淡出参数（仅 > 0 时启用，保障旧风格零回归）
        pacing_cfg = effective_plan.get("pacing") if isinstance(effective_plan.get("pacing"), Mapping) else {}
        raw_plan_tail_pad = pacing_cfg.get("tail_pad_s")
        plan_tail_pad_s = (
            float(raw_plan_tail_pad)
            if isinstance(raw_plan_tail_pad, (int, float))
            and not isinstance(raw_plan_tail_pad, bool)
            and float(raw_plan_tail_pad) > 0.0
            else 0.0
        )
        eff_tail_pad_s = float(tail_pad_s) if float(tail_pad_s) > 0.0 else plan_tail_pad_s

        raw_plan_tail_fade = pacing_cfg.get("tail_fade_out_s")
        plan_tail_fade_s = (
            float(raw_plan_tail_fade)
            if isinstance(raw_plan_tail_fade, (int, float))
            and not isinstance(raw_plan_tail_fade, bool)
            and float(raw_plan_tail_fade) > 0.0
            else 0.0
        )
        eff_tail_fade_out_s = (
            float(tail_fade_out_s)
            if tail_fade_out_s is not None
            and not isinstance(tail_fade_out_s, bool)
            and float(tail_fade_out_s) > 0.0
            else plan_tail_fade_s
        )

        # 阶段 0b：--preview-window 短窗预演裁切与时间轴重映射
        preview_info: dict[str, Any] | None = None
        eff_ctx = ctx
        eff_broll_plan = copy.deepcopy(sidecars.get("broll_plan")) if isinstance(sidecars.get("broll_plan"), Mapping) else None
        eff_overlay_spec = copy.deepcopy(sidecars.get("overlay_spec")) if isinstance(sidecars.get("overlay_spec"), Mapping) else None
        eff_multicam_plan = copy.deepcopy(sidecars.get("multicam_plan")) if isinstance(sidecars.get("multicam_plan"), Mapping) else None
        eff_chapters = [dict(c) for c in (spec_meta.get("chapters") or ctx.chapters) if isinstance(c, Mapping)]
        if is_preview and preview_window is not None:
            req_dur_ms = max(200, int(round(float(preview_window) * 1000.0)))
            win_start_ms = 0
            win_dur_ms = min(ctx.duration_ms, req_dur_ms)
            if not dry_run:
                prev_vid, prev_sha, actual_dur_ms = _extract_preview_source_clip(
                    source_video=ctx.video_path,
                    source_sha256=ctx.video_sha256,
                    win_start_ms=win_start_ms,
                    win_dur_ms=win_dur_ms,
                    has_audio=ctx.has_audio,
                    work_dir=active_work_dir,
                    ffmpeg_bin=self.ffmpeg_bin,
                    ffprobe_bin=self.ffprobe_bin,
                )
            else:
                prev_vid, prev_sha, actual_dur_ms = ctx.video_path, ctx.video_sha256, win_dur_ms

            prev_segments = _retime_span_list(ctx.segments, win_start_ms=win_start_ms, win_dur_ms=actual_dur_ms)
            eff_chapters = _retime_span_list(eff_chapters, win_start_ms=win_start_ms, win_dur_ms=actual_dur_ms)
            prev_cuts = [
                {**dict(c), "timeline_ms": int(c["timeline_ms"]) - win_start_ms}
                for c in ctx.cuts
                if isinstance(c, Mapping)
                and isinstance(c.get("timeline_ms"), int)
                and win_start_ms < int(c["timeline_ms"]) < win_start_ms + actual_dur_ms
            ]
            prev_cuts_ms = [
                int(t) - win_start_ms
                for t in ctx.cuts_ms
                if win_start_ms < int(t) < win_start_ms + actual_dur_ms
            ]
            if isinstance(eff_broll_plan, dict) and isinstance(eff_broll_plan.get("slots"), list):
                eff_broll_plan["slots"] = _retime_span_list(
                    eff_broll_plan["slots"], win_start_ms=win_start_ms, win_dur_ms=actual_dur_ms
                )
            if isinstance(eff_multicam_plan, Mapping):
                eff_multicam_plan = retime_multicam_plan_for_preview(
                    eff_multicam_plan, win_start_ms=win_start_ms, win_dur_ms=actual_dur_ms
                )
            if isinstance(eff_overlay_spec, dict):
                if overlay_spec_path is None and _is_auto_planned_overlay_spec(eff_overlay_spec):
                    # P1-04: 预演短窗禁止复用正式长片的自动规划 overlay_spec.json，置空以触发预演独立重算
                    eff_overlay_spec = None
                else:
                    if isinstance(eff_overlay_spec.get("events"), list):
                        eff_overlay_spec["events"] = _retime_span_list(
                            eff_overlay_spec["events"], win_start_ms=win_start_ms, win_dur_ms=actual_dur_ms
                        )
                    kept_ev_ids = {
                        str(ev.get("event_id") or "").strip()
                        for ev in (eff_overlay_spec.get("events") or [])
                        if isinstance(ev, Mapping) and str(ev.get("event_id") or "").strip()
                    }
                    if isinstance(eff_overlay_spec.get("frosted_regions"), list):
                        retimed_fr = _retime_span_list(
                            eff_overlay_spec["frosted_regions"], win_start_ms=win_start_ms, win_dur_ms=actual_dur_ms
                        )
                        eff_overlay_spec["frosted_regions"] = [
                            r
                            for r in retimed_fr
                            if not str(r.get("event_id") or "").strip()
                            or str(r.get("event_id") or "").strip() in kept_ev_ids
                        ]
                    if isinstance(eff_overlay_spec.get("canvas"), dict):
                        eff_overlay_spec["canvas"]["duration_ms"] = actual_dur_ms
                    # 剥离正式全片预渲染缓存窗口，防止短窗预演误复用错位 .mov
                    eff_overlay_spec.pop("render_windows", None)
            eff_ctx = replace(
                ctx,
                video_path=prev_vid,
                video_sha256=prev_sha,
                duration_ms=actual_dur_ms,
                segments=prev_segments,
                chapters=eff_chapters,
                cuts=prev_cuts,
                cuts_ms=prev_cuts_ms,
            )
            preview_info = {
                "requested_sec": float(preview_window),
                "window_start_ms": win_start_ms,
                "window_end_ms": win_start_ms + actual_dur_ms,
                "duration_ms": actual_dur_ms,
                "source_clip": str(prev_vid),
            }

        # 阶段 0c：展示字幕自动精校与 Gate 2 锁版快照消费（P1-01：绝不改写 handoff.json 与 edited.mp4，锁版后严防漂移）
        t0 = time.monotonic()
        gate2_snapshot = (
            copy_check.get("gate2_snapshot")
            if isinstance(copy_check.get("gate2_snapshot"), Mapping)
            else None
        )
        sub_polish: dict[str, Any] | None = None
        if not is_preview and not allow_unconfirmed_copy and gate2_snapshot is not None:
            probe_sub = _run_subtitle_polish_if_enabled(
                eff_ctx.segments,
                effective_plan=effective_plan,
                brand_profile=brand_profile,
                out_dir=active_work_dir / "_gate2_sub_check",
                disable_subtitle_polish=disable_subtitle_polish,
                visual_only=eff_ctx.visual_only,
                srt_filename="subtitle_polished.srt",
                diff_filename="subtitle_polish_diff.json",
            )
            locked_srt_rel = gate2_snapshot.get("subtitle_polished_srt_rel_path")
            locked_srt_sha = gate2_snapshot.get("subtitle_polished_sha256")
            locked_diff_rel = gate2_snapshot.get("subtitle_polish_diff_rel_path")
            sp_state = str(gate2_snapshot.get("subtitle_polish_explicit_state") or "unspecified")
            live_srt_sha = file_sha256(probe_sub["srt_path"]) if probe_sub is not None else None

            if isinstance(locked_srt_sha, str) and locked_srt_sha.strip():
                if probe_sub is None or live_srt_sha != locked_srt_sha:
                    raise PolishError(
                        "Gate 2 精校字幕文案漂移拦截：当前渲染参数生成的精校字幕与锁版快照不一致"
                        "（可能切换了风格/词表或传入了 --no-subtitle-polish）。"
                        "请重新执行 `pe polish init` / 导出并锁版 画面文字编订.md，或显式传 --allow-unconfirmed-copy。"
                    )
                diff_ok, diff_reason, verified_locked_diff, verified_diff_sha = verify_locked_subtitle_diff_integrity(
                    ctx.polish_dir,
                    gate2_snapshot,
                    live_diff_path=probe_sub.get("diff_json_path") if isinstance(probe_sub, Mapping) else None,
                )
                if not diff_ok:
                    raise PolishError(diff_reason)
                locked_srt_file = ctx.polish_dir / str(locked_srt_rel or "subtitle_polished.locked.srt")
                canonical_srt = ctx.polish_dir / "subtitle_polished.srt"
                canonical_diff = ctx.polish_dir / "subtitle_polish_diff.json"
                if locked_srt_file.is_file():
                    _sync_file_atomic(locked_srt_file, canonical_srt)
                if verified_locked_diff is not None and verified_locked_diff.is_file() and not canonical_diff.is_file():
                    _sync_file_atomic(verified_locked_diff, canonical_diff)
                diff_to_consume = (
                    (canonical_diff if canonical_diff.is_file() else verified_locked_diff)
                    if verified_locked_diff is not None
                    else None
                )
                locked_vis_segs, locked_stats = _load_locked_subtitle_segments(
                    canonical_srt if canonical_srt.is_file() else locked_srt_file,
                    diff_to_consume,
                    duration_ms=eff_ctx.duration_ms,
                    expected_diff_sha256=verified_diff_sha,
                )
                sub_polish = {
                    "enabled": True,
                    "result": probe_sub.get("result") if isinstance(probe_sub, Mapping) else None,
                    "visible_segments": locked_vis_segs,
                    "srt_path": canonical_srt if canonical_srt.is_file() else locked_srt_file,
                    "diff_json_path": (
                        diff_to_consume
                        if diff_to_consume is not None and diff_to_consume.is_file()
                        else probe_sub["diff_json_path"]
                    ),
                    "diff_markdown": probe_sub.get("diff_markdown", "") if isinstance(probe_sub, Mapping) else "",
                    "stats": locked_stats or (dict(probe_sub.get("stats") or {}) if isinstance(probe_sub, Mapping) else {}),
                }
            elif sp_state == "disabled":
                if probe_sub is not None:
                    raise PolishError(
                        "Gate 2 精校字幕文案漂移拦截：锁版时已关闭展示字幕精校，当前渲染却启用了字幕精校。"
                        "请重新导出并锁版 画面文字编订.md，或传 --no-subtitle-polish / --allow-unconfirmed-copy。"
                    )
                sub_polish = None
            else:
                # 兼容未经过 init_project 的手动编订表：仅在实时精校未发生任何正文增删改时静默放行，若发生字幕改写则拦截漂移
                if probe_sub is not None:
                    pstats = probe_sub.get("stats") if isinstance(probe_sub.get("stats"), Mapping) else {}
                    mutated = any(
                        int(pstats.get(k, 0) or 0) > 0
                        for k in ("stutter_fixed", "backchannel_hidden", "glossary_applied", "corrections_applied", "segments_modified")
                    )
                    if mutated:
                        raise PolishError(
                            "Gate 2 精校字幕文案漂移拦截：锁版快照未包含精校字幕，但当前渲染将改写展示字幕。"
                            "请先执行 `pe polish init` 重新导出并锁版 画面文字编订.md，或显式传 --allow-unconfirmed-copy。"
                        )
                    canonical_srt = ctx.polish_dir / "subtitle_polished.srt"
                    canonical_diff = ctx.polish_dir / "subtitle_polish_diff.json"
                    _sync_file_atomic(probe_sub["srt_path"], canonical_srt)
                    _sync_file_atomic(probe_sub["diff_json_path"], canonical_diff)
                    sub_polish = {**probe_sub, "srt_path": canonical_srt, "diff_json_path": canonical_diff}
        else:
            sub_polish = _run_subtitle_polish_if_enabled(
                eff_ctx.segments,
                effective_plan=effective_plan,
                brand_profile=brand_profile,
                out_dir=active_work_dir if is_preview else ctx.polish_dir,
                disable_subtitle_polish=disable_subtitle_polish,
                visual_only=eff_ctx.visual_only,
                srt_filename="subtitle_polished_preview.srt" if is_preview else "subtitle_polished.srt",
                diff_filename="subtitle_polish_diff_preview.json" if is_preview else "subtitle_polish_diff.json",
            )
        visual_segments = sub_polish["visible_segments"] if sub_polish is not None else eff_ctx.segments
        visual_srt_path: Path | None = (
            sub_polish["srt_path"]
            if sub_polish is not None
            else (eff_ctx.srt_path if (eff_ctx.srt_path and not is_preview) else None)
        )
        visual_srt_sha = (
            file_sha256(visual_srt_path)
            if (visual_srt_path is not None and visual_srt_path.is_file())
            else eff_ctx.srt_sha256
        )
        stage_timings["subtitle_polish"] = int((time.monotonic() - t0) * 1000)

        # 阶段 1：构图 / 导播切镜 camera_plan.json（严守 picture_locked / product-demo 护栏 + 预演完全隔离 + 正式 sidecar 复用一致性校验）
        t0 = time.monotonic()
        guardrails_applied = set(effective_plan.get("guardrails_applied") or [])
        product_demo_no_crop = "product_demo_disable_face_crop" in guardrails_applied
        cam_out_target = (active_work_dir / "camera_plan_preview.json") if is_preview else (ctx.polish_dir / "camera_plan.json")
        cam_cache_stage = "preview_camera_plan" if is_preview else "camera_plan"
        resolved_cam_path: Path | None = None if is_preview else sidecars["camera_plan_path"]

        if is_picture_locked and norm_aspect == "9:16" and camera_plan_path is not None and not product_demo_no_crop:
            # 物理多机位横屏成片转 9:16 竖屏时，显式传入 --camera-plan 必须予以尊重（绝不强覆写为黑边 center），仅禁用 jump_cut_zoom
            explicit_cam_file = Path(camera_plan_path).expanduser()
            cand_cam = read_json(explicit_cam_file)
            cam_errs = validate_camera_plan(cand_cam)
            if cam_errs:
                raise PolishError(f"显式 camera_plan.json 校验失败: {'; '.join(cam_errs)}")
            if is_preview:
                cand_cam = copy.deepcopy(cand_cam)
                cand_cam["shots"] = _retime_span_list(
                    cand_cam.get("shots") or [], win_start_ms=0, win_dur_ms=eff_ctx.duration_ms
                )
                cand_cam["duration_ms"] = eff_ctx.duration_ms
            camera_plan = cand_cam
            resolved_cam_path = explicit_cam_file
            cache_hits.append("camera_plan")
            warnings.append(
                "检测到物理多机位锁画 (picture_locked)，已保留显式 9:16 --camera-plan 人脸聚焦构图并仅禁用跳切推近 (jump_cut_zoom)"
            )
        elif is_picture_locked:
            # 物理多机位已锁画且未显式提供 9:16 导播计划：忽略旧旁路 camera_plan.json，强制满画幅 center 构图防二次虚拟裁切
            cam_res = self.generate_camera_plan(
                eff_ctx,
                brand_profile=brand_profile,
                target_aspect=norm_aspect,
                tier="center",
                force=force,
                output_path=cam_out_target,
                cache_stage=cam_cache_stage,
                work_dir=active_work_dir,
            )
            camera_plan = cam_res["camera_plan"]
            resolved_cam_path = Path(cam_res["camera_plan_path"])
            (cache_hits if cam_res["cached"] else cache_misses).append("camera_plan")
            warnings.append("检测到物理多机位锁画 (picture_locked)，已强制跳过旧 camera_plan 虚拟裁切与跳切推近")
        elif product_demo_no_crop:
            # P1-15: product-demo 禁人脸裁切护栏优先于任何显式 framing 与旧旁路 sidecar
            if framing not in ("auto", "center"):
                warnings.append(
                    f"product-demo 场景已激活禁人脸裁切护栏，已强制覆盖显式 framing={framing!r} 为 center 构图并关闭跳切推近"
                )
            cam_res = self.generate_camera_plan(
                eff_ctx,
                brand_profile=brand_profile,
                target_aspect=norm_aspect,
                tier="center",
                force=force,
                output_path=cam_out_target,
                cache_stage=cam_cache_stage,
                work_dir=active_work_dir,
            )
            camera_plan = cam_res["camera_plan"]
            resolved_cam_path = Path(cam_res["camera_plan_path"])
            (cache_hits if cam_res["cached"] else cache_misses).append("camera_plan")
        else:
            reused_formal_cam = False
            if not is_preview and resolved_cam_path is not None and resolved_cam_path.is_file():
                cand_cam = read_json(resolved_cam_path)
                cam_errs = validate_camera_plan(cand_cam)
                if cam_errs:
                    raise PolishError(f"camera_plan.json 校验失败: {'; '.join(cam_errs)}")
                # P1-12: 正式 sidecar 复用前核验底片 SHA-256、总时长与目标尺寸，拦截过期或截断计划
                cand_sha = str(cand_cam.get("input_video_sha256") or "").strip()
                cand_dur = int(cand_cam.get("duration_ms") or 0)
                cand_target = cand_cam.get("target_size")
                sha_ok = (not cand_sha) or (cand_sha == eff_ctx.video_sha256) or (camera_plan_path is not None)
                dur_ok = abs(cand_dur - eff_ctx.duration_ms) <= 150
                size_ok = cand_target == [target_w, target_h]
                if sha_ok and dur_ok and size_ok:
                    camera_plan = cand_cam
                    cache_hits.append("camera_plan")
                    reused_formal_cam = True
                else:
                    warnings.append(
                        f"旁路 camera_plan.json 与当前成片不匹配（sha_ok={sha_ok}, dur={cand_dur} vs {eff_ctx.duration_ms}, size={cand_target} vs {[target_w, target_h]}），已重新生成"
                    )
            if not reused_formal_cam:
                rec = detect_framing_recommendation(
                    (eff_ctx.width, eff_ctx.height),
                    eff_ctx.speakers,
                    target_aspect=norm_aspect,
                    brand_profile=brand_profile,
                    requested_framing=framing,
                    handoff=eff_ctx.handoff,
                )
                cam_res = self.generate_camera_plan(
                    eff_ctx,
                    brand_profile=brand_profile,
                    target_aspect=norm_aspect,
                    tier=rec["selected_tier"],
                    force=force,
                    output_path=cam_out_target,
                    cache_stage=cam_cache_stage,
                    work_dir=active_work_dir,
                )
                camera_plan = cam_res["camera_plan"]
                resolved_cam_path = Path(cam_res["camera_plan_path"])
                warnings.extend(cam_res["warnings"])
                (cache_hits if cam_res["cached"] else cache_misses).append("camera_plan")
        stage_timings["camera_plan"] = int((time.monotonic() - t0) * 1000)

        # 阶段 3（前置）：Track B overlay_bridge（P1-04 来源指纹失效重算 + P1-01 Gate 2 动效锁版防漂移 + P1-05 失败联动跳过毛玻璃与保底静态标题）
        opening_hook_detected = bool(_detect_opening_reorder_ms(eff_ctx.duration_ms, eff_ctx.cuts, eff_ctx.segments))
        resolved_body_start_ms = _resolve_body_start_ms(
            eff_ctx.duration_ms,
            eff_chapters,
            eff_ctx.segments,
            cuts=eff_ctx.cuts,
            effective_plan=effective_plan,
            style_state=raw_style_state,
        )
        plan_overlay_cfg = effective_plan.get("overlay") if isinstance(effective_plan.get("overlay"), Mapping) else {}
        opening_captions_enabled = plan_overlay_cfg.get("opening_captions_enabled") is True
        plan_typography = effective_plan.get("typography") or {}
        uniform_subtitle_lock = bool(plan_typography.get("uniform_subtitle_lock", True))
        plan_auto_rules = (
            plan_overlay_cfg.get("auto_overlay_rules")
            if isinstance(plan_overlay_cfg.get("auto_overlay_rules"), Mapping)
            else {}
        )
        plan_frosted_title_rule = (
            plan_auto_rules.get("opening_frosted_title")
            if isinstance(plan_auto_rules.get("opening_frosted_title"), Mapping)
            else {}
        )

        t0 = time.monotonic()
        overlay_spec: dict[str, Any] | None = (
            copy.deepcopy(dict(eff_overlay_spec)) if isinstance(eff_overlay_spec, Mapping) else None
        )
        overlay_spec_path_resolved: Path | None = None if is_preview else sidecars.get("overlay_spec_path")
        overlay_windows: list[dict[str, Any]] = []
        valid_ov_pairs: list[tuple[dict[str, Any], Path]] = []
        frosted_regions: list[dict[str, Any]] = []
        overlay_suppress_ranges: list[Any] = []
        overlay_backend_used = "none"
        overlay_auto_planned = False
        requested_overlay_backend = str(overlay_backend or "auto").strip().lower()
        if requested_overlay_backend == "auto":
            plan_backend = str(plan_overlay_cfg.get("backend") or "auto").strip().lower()
            if plan_backend in {"rk", "hyperframes"}:
                requested_overlay_backend = plan_backend
            else:
                brand_backend = str((brand_profile.get("engines") or {}).get("overlay_backend") or "auto").strip().lower()
                if brand_backend in {"auto", "rk", "hyperframes"}:
                    requested_overlay_backend = brand_backend
        if requested_overlay_backend not in {"auto", "rk", "hyperframes"}:
            raise PolishError(f"非法 overlay_backend: {overlay_backend!r}（允许 auto | rk | hyperframes）")

        auto_overlay_enabled = bool(plan_overlay_cfg.get("auto_overlay_enabled"))
        overlay_plugin_available = (self.plugin_runner.repo_root / "plugins" / "overlay_bridge").is_dir()
        explicit_cli_overlay = overlay_spec_path is not None

        expected_copy_hash = _compute_copy_sheet_hash_for_overlay(spec_meta)
        expected_auto_overlay_fp = _compute_auto_overlay_plan_fingerprint(
            style_id=style_bundle["pack_id"],
            aspect=norm_aspect,
            target_size=(target_w, target_h),
            fps=eff_ctx.fps,
            duration_ms=eff_ctx.duration_ms,
            body_start_ms=resolved_body_start_ms,
            preview_window=float(preview_window) if preview_window is not None else None,
            copy_hash=expected_copy_hash,
            effective_plan=effective_plan,
            brand_profile=brand_profile,
            broll_plan=eff_broll_plan,
            segments=visual_segments,
            chapters=eff_chapters,
            speakers=eff_ctx.speakers,
            quotes=eff_ctx.quotes,
            theme=eff_ctx.theme,
            multicam_plan=eff_multicam_plan,
        )

        if disable_track_b:
            overlay_spec = None
            overlay_spec_path_resolved = None
        else:
            # P1-04: 自动规划的 overlay_spec.json 必须校验来源与指纹；手工文件（无 auto_plan 标记）或显式 --overlay-spec 始终优先尊重
            if not explicit_cli_overlay and isinstance(overlay_spec, Mapping) and _is_auto_planned_overlay_spec(overlay_spec):
                if not auto_overlay_enabled:
                    overlay_spec = None
                    overlay_spec_path_resolved = None
                    warnings.append(
                        "检测到先前风格自动生成的 overlay_spec.json (source=auto_plan)，当前风格未开启 auto_overlay_enabled，已自动跳过不再复用"
                    )
                else:
                    stored_fp = str(overlay_spec.get("plan_fingerprint") or "").strip()
                    gate2_locked_ov_sha = (
                        str(gate2_snapshot.get("overlay_copy_sha256") or "").strip()
                        if isinstance(gate2_snapshot, Mapping)
                        else ""
                    )
                    matches_gate2_locked_copy = (
                        not is_preview
                        and not force
                        and bool(gate2_locked_ov_sha)
                        and compute_overlay_copy_sha256(overlay_spec) == gate2_locked_ov_sha
                        and _overlay_spec_matches_canvas(
                            overlay_spec,
                            style_id=style_bundle["pack_id"],
                            target_w=target_w,
                            target_h=target_h,
                            duration_ms=eff_ctx.duration_ms,
                        )
                    )
                    matches_subtitle_policy = _auto_overlay_matches_subtitle_policy(
                        overlay_spec,
                        opening_captions_enabled=opening_captions_enabled,
                        uniform_subtitle_lock=uniform_subtitle_lock,
                        portrait=norm_aspect == "9:16",
                    )
                    if (
                        force or is_preview or not matches_subtitle_policy
                        or (stored_fp != expected_auto_overlay_fp and not matches_gate2_locked_copy)
                    ):
                        overlay_spec = None
                        overlay_spec_path_resolved = None
                        warnings.append(
                            "检测到 auto_plan overlay_spec.json 指纹已失效（风格/画幅/文案/预演窗口变更），将自动重新编排"
                        )

            if overlay_spec is None and auto_overlay_enabled and overlay_plugin_available:
                synth_handoff_for_ov = _build_synthesized_handoff(
                    eff_ctx,
                    video_path=eff_ctx.video_path,
                    duration_ms=eff_ctx.duration_ms,
                    segments=visual_segments,
                    chapters=eff_chapters,
                    cuts=eff_ctx.cuts,
                    cuts_ms=eff_ctx.cuts_ms,
                )
                auto_spec_target = (
                    active_work_dir / "overlay_spec_preview.json"
                    if is_preview
                    else (ctx.polish_dir / "overlay_spec.json")
                )
                auto_plan_out = active_work_dir / (
                    "overlay_auto_plan_preview_result.json" if is_preview else "overlay_auto_plan_result.json"
                )
                ap_params: dict[str, Any] = {
                    "handoff": synth_handoff_for_ov,
                    "effective_plan": effective_plan,
                    "aspect": norm_aspect,
                    "style_id": style_bundle["pack_id"],
                    "preview_window": float(preview_window) if preview_window is not None else None,
                    "copy_hash": expected_copy_hash,
                    "plan_fingerprint": expected_auto_overlay_fp,
                    "copy_sheet": spec_meta,
                    "brand_profile": brand_profile,
                    "broll_plan": eff_broll_plan,
                    "body_start_ms": resolved_body_start_ms,
                    "backend": requested_overlay_backend,
                    "canvas": {
                        "width": target_w,
                        "height": target_h,
                        "fps": eff_ctx.fps,
                        "duration_ms": eff_ctx.duration_ms,
                    },
                    "out_spec_path": str(auto_spec_target),
                }
                if isinstance(eff_multicam_plan, Mapping):
                    ap_params["multicam_plan"] = dict(eff_multicam_plan)
                ap_res = self._try_run_plugin(
                    "overlay_bridge",
                    [],
                    input_payload={
                        "schema_version": "talkcut.plugin_req/v1",
                        "action": "auto_plan",
                        "workdir": str(active_work_dir),
                        "params": ap_params,
                    },
                    output_path=auto_plan_out,
                )
                if ap_res is not None and ap_res.ok and isinstance(ap_res.output_data, Mapping):
                    ap_data = (
                        ap_res.output_data.get("data")
                        if isinstance(ap_res.output_data.get("data"), Mapping)
                        else ap_res.output_data
                    )
                    planned_spec = ap_data.get("overlay_spec")
                    if isinstance(planned_spec, Mapping):
                        overlay_spec = dict(planned_spec)
                        overlay_spec["source"] = "auto_plan"
                        overlay_spec["plan_fingerprint"] = expected_auto_overlay_fp
                        overlay_auto_planned = True
                        overlay_spec_path_resolved = auto_spec_target
                        atomic_write_json(auto_spec_target, overlay_spec)
                        raw_fr = ap_data.get("frosted_regions")
                        if isinstance(raw_fr, Sequence) and not isinstance(raw_fr, (str, bytes)):
                            frosted_regions = [dict(r) for r in raw_fr if isinstance(r, Mapping)]
                        raw_sr = ap_data.get("suppress_ranges")
                        if isinstance(raw_sr, Sequence) and not isinstance(raw_sr, (str, bytes)):
                            overlay_suppress_ranges = [
                                dict(r) if isinstance(r, Mapping) else list(r)
                                for r in raw_sr
                                if isinstance(r, (Mapping, Sequence)) and not isinstance(r, (str, bytes))
                            ]
                            if overlay_suppress_ranges and "suppress_ranges" not in overlay_spec:
                                overlay_spec["suppress_ranges"] = copy.deepcopy(overlay_suppress_ranges)
                                atomic_write_json(auto_spec_target, overlay_spec)
                    for w in ap_res.warnings:
                        if w not in warnings:
                            warnings.append(w)
                else:
                    ap_err = (
                        (ap_res.error or {}).get("message")
                        if ap_res is not None and isinstance(ap_res.error, Mapping)
                        else "auto_plan 执行失败"
                    )
                    warnings.append(f"overlay_bridge auto_plan 不可用 ({ap_err})，已回退纯 Track A 合成")

            # P1-01: Gate 2 动效文案锁版漂移拦截（正式渲染且未放行 --allow-unconfirmed-copy 时，严禁未审阅动效文案漂移进成片）
            if not is_preview and not allow_unconfirmed_copy and gate2_snapshot is not None:
                locked_ov_copy_sha = gate2_snapshot.get("overlay_copy_sha256")
                live_ov_copy_sha = compute_overlay_copy_sha256(overlay_spec)
                if live_ov_copy_sha != locked_ov_copy_sha:
                    raise PolishError(
                        "Gate 2 动效文案漂移拦截：当前渲染期的 Track B 动效文案与锁版快照不一致"
                        "（可能切换了开启/关闭自动动效的风格或直接篡改了 overlay_spec.json）。"
                        "请重新执行 `pe polish init` 并确认锁版 画面文字编订.md，或显式传 --allow-unconfirmed-copy。"
                    )

            if isinstance(overlay_spec, Mapping):
                if not opening_captions_enabled:
                    filtered_spec = _strip_legacy_opening_captions(overlay_spec)
                    if filtered_spec is not overlay_spec:
                        overlay_spec = filtered_spec
                        overlay_spec_path_resolved = None
                if not frosted_regions and isinstance(overlay_spec.get("frosted_regions"), Sequence):
                    frosted_regions = [
                        dict(r) for r in (overlay_spec.get("frosted_regions") or []) if isinstance(r, Mapping)
                    ]
                existing_wins = [
                    dict(w) for w in (overlay_spec.get("render_windows") or []) if isinstance(w, Mapping)
                ]
                resolved_in_spec = str((overlay_spec.get("backend") or {}).get("resolved") or "").strip().lower()
                backend_matches_cache = (
                    requested_overlay_backend == "auto"
                    or (resolved_in_spec and resolved_in_spec == requested_overlay_backend)
                )
                canvas_matches_cache = _overlay_spec_matches_canvas(
                    overlay_spec,
                    style_id=style_bundle["pack_id"] if _is_auto_planned_overlay_spec(overlay_spec) else "",
                    target_w=target_w,
                    target_h=target_h,
                    duration_ms=eff_ctx.duration_ms,
                )
                live_ov_copy_sha_for_cache = compute_overlay_copy_sha256(overlay_spec)
                win_cache_ok, _win_cache_reason, cached_resolved_wins = verify_overlay_render_windows_cache(
                    overlay_spec,
                    existing_wins,
                    polish_dir=ctx.polish_dir,
                    project_dir=ctx.project_dir,
                    backend=resolved_in_spec,
                    style_id=style_bundle["pack_id"],
                    target_size=(target_w, target_h),
                    fps=eff_ctx.fps,
                    overlay_copy_sha256=live_ov_copy_sha_for_cache,
                )
                all_ready = (
                    (not is_preview)
                    and backend_matches_cache
                    and canvas_matches_cache
                    and win_cache_ok
                )
                if dry_run:
                    overlay_backend_used = resolved_in_spec or requested_overlay_backend
                elif all_ready and not force:
                    overlay_windows.extend(cached_resolved_wins)
                    overlay_backend_used = resolved_in_spec
                    cache_hits.append("overlay_alpha")
                elif overlay_plugin_available:
                    ov_out = active_work_dir / ("overlay_bridge_preview_result.json" if is_preview else "overlay_bridge_result.json")
                    ov_render_params: dict[str, Any] = {
                        "overlay_spec": overlay_spec,
                        "backend": requested_overlay_backend,
                        "out_dir": str(active_work_dir / "overlays"),
                        "force": force,
                    }
                    if isinstance(eff_multicam_plan, Mapping):
                        ov_render_params["multicam_plan"] = dict(eff_multicam_plan)
                    ov_res = self._try_run_plugin(
                        "overlay_bridge",
                        [],
                        input_payload={
                            "schema_version": "talkcut.plugin_req/v1",
                            "action": "render",
                            "workdir": str(active_work_dir),
                            "params": ov_render_params,
                        },
                        output_path=ov_out,
                    )
                    if ov_res is not None and ov_res.ok and isinstance(ov_res.output_data, Mapping):
                        odata = ov_res.output_data.get("data") if isinstance(ov_res.output_data.get("data"), Mapping) else ov_res.output_data
                        for w in odata.get("render_windows") or odata.get("clips") or []:
                            if isinstance(w, Mapping):
                                overlay_windows.append(dict(w))
                        raw_fr_out = odata.get("frosted_regions")
                        if isinstance(raw_fr_out, Sequence) and not isinstance(raw_fr_out, (str, bytes)):
                            frosted_regions = [dict(r) for r in raw_fr_out if isinstance(r, Mapping)]
                        raw_sr_out = odata.get("suppress_ranges")
                        if isinstance(raw_sr_out, Sequence) and not isinstance(raw_sr_out, (str, bytes)):
                            overlay_suppress_ranges = [
                                dict(r) if isinstance(r, Mapping) else list(r)
                                for r in raw_sr_out
                                if isinstance(r, (Mapping, Sequence)) and not isinstance(r, (str, bytes))
                            ]
                        overlay_backend_used = str(odata.get("backend_used") or requested_overlay_backend)
                        for w in ov_res.warnings:
                            if w not in warnings:
                                warnings.append(w)
                        # A6：写回带强内容指纹 render_fingerprint 的 render_windows（保留锁版 events 不改写，保障仅换 BGM 命中 -c:v copy 快路径）
                        local_polish_spec_writable = (
                            overlay_spec_path_resolved is not None
                            and not explicit_cli_overlay
                            and (
                                overlay_auto_planned
                                or _is_auto_planned_overlay_spec(overlay_spec)
                                or overlay_spec_path_resolved.parent.resolve() == ctx.polish_dir.resolve()
                            )
                        )
                        if local_polish_spec_writable and overlay_spec_path_resolved is not None and not is_preview:
                            updated_ov = copy.deepcopy(dict(overlay_spec))
                            if (
                                "theme_tokens" not in updated_ov
                                and isinstance(odata.get("overlay_spec"), Mapping)
                                and isinstance(odata["overlay_spec"].get("theme_tokens"), Mapping)
                            ):
                                updated_ov["theme_tokens"] = copy.deepcopy(dict(odata["overlay_spec"]["theme_tokens"]))
                            backend_blk = updated_ov.get("backend")
                            if not isinstance(backend_blk, dict):
                                backend_blk = {"preferred": requested_overlay_backend}
                                updated_ov["backend"] = backend_blk
                            backend_blk["resolved"] = overlay_backend_used
                            if frosted_regions:
                                updated_ov["frosted_regions"] = copy.deepcopy(frosted_regions)
                            if overlay_suppress_ranges:
                                updated_ov["suppress_ranges"] = copy.deepcopy(overlay_suppress_ranges)
                            persisted_ov_copy_sha = compute_overlay_copy_sha256(updated_ov)
                            persisted_wins: list[dict[str, Any]] = []
                            for win_item in overlay_windows:
                                w_copy = dict(win_item)
                                w_path_raw = w_copy.get("path")
                                if w_path_raw and Path(str(w_path_raw)).is_file() and Path(str(w_path_raw)).stat().st_size > 0:
                                    w_path_obj = Path(str(w_path_raw))
                                    w_copy["output_rel_path"] = _rel_posix(w_path_obj, ctx.polish_dir)
                                    w_copy["output_file_sha256"] = file_sha256(w_path_obj)
                                    w_copy["render_fingerprint"] = compute_overlay_window_fingerprint(
                                        w_copy,
                                        updated_ov,
                                        backend=overlay_backend_used,
                                        style_id=style_bundle["pack_id"],
                                        target_size=(target_w, target_h),
                                        fps=eff_ctx.fps,
                                        overlay_copy_sha256=persisted_ov_copy_sha,
                                    )
                                    w_copy.pop("path", None)
                                    persisted_wins.append(w_copy)
                            if persisted_wins:
                                updated_ov["render_windows"] = persisted_wins
                            else:
                                updated_ov.pop("render_windows", None)
                            atomic_write_json(overlay_spec_path_resolved, updated_ov)
                            overlay_spec = updated_ov
                        cache_misses.append("overlay_alpha")
                    else:
                        ov_err = (
                            (ov_res.error or {}).get("message")
                            if ov_res is not None and isinstance(ov_res.error, Mapping)
                            else "渲染失败"
                        )
                        # A8：正式渲染含 Track B 已确认视觉事件且 overlay_bridge 因 Visual QC 报错拒绝时，严禁静默降级 Track A 吞卡假装成功
                        if (
                            not is_preview
                            and not disable_track_b
                            and overlay_spec_has_visual_events(overlay_spec)
                            and is_overlay_visual_qc_rejection(ov_res)
                        ):
                            raise PolishError(
                                f"Track B Visual QC 硬拦截，拒绝静默降级为纯 Track A 吞掉已确认动效卡片 ({ov_err})。"
                                "请修复动效坐标/安全区/时间重叠后重试，或显式传 --no-track-b 关闭 Track B。",
                                exit_code=3,
                            )
                        overlay_windows = []
                        frosted_regions = []
                        warnings.append(f"overlay_bridge 插件不可用 ({ov_err})，已回退纯 Track A 合成并跳过对应毛玻璃框")

                if not dry_run:
                    # P1-05: 仅保留真实落盘且非空的 Track B 窗口，并据此过滤 frosted_regions（杜绝空毛玻璃方框）
                    valid_ov_pairs = _resolve_valid_overlay_windows(overlay_windows, project_dir=ctx.project_dir)
                    overlay_windows = [{**win, "path": str(wpath)} for win, wpath in valid_ov_pairs]
                    raw_fr_count = len(frosted_regions)
                    frosted_regions = _filter_backed_frosted_regions(
                        frosted_regions,
                        valid_ov_pairs,
                        require_backing=True,
                    )
                    if raw_fr_count > len(frosted_regions):
                        warnings.append(
                            f"检测到 {raw_fr_count - len(frosted_regions)} 条毛玻璃区域缺少有效 Track B 前景窗口，已自动跳过避免空毛玻璃方框"
                        )
        stage_timings["overlay_alpha"] = int((time.monotonic() - t0) * 1000)

        # 阶段 2：Track A visual_ass 插件调度（在 Track B 落盘确认后执行，若 Track B 毛玻璃标题失败则自动保留静态标题底板兜底）
        t0 = time.monotonic()
        backdrop_png: Path | None = None
        title_plate_png: Path | None = None
        ass_path: Path | None = None
        fonts_dir: Path | None = None
        layout_mode = _select_visual_layout_mode(norm_aspect, camera_plan, (eff_ctx.width, eff_ctx.height))
        eff_title = (
            str(spec_meta["title"])
            if spec_meta.get("title") is not None
            else _clean_default_title(str(eff_ctx.theme.get("title") or ""))
        )
        raw_title_style = effective_plan["visual"].get("title_style")
        resolved_title_style: str | None = (
            str(raw_title_style).strip()
            if isinstance(raw_title_style, str) and raw_title_style.strip()
            else None
        )
        eff_subtitle = str(compiled_spec.get("subtitle") if compiled_spec.get("subtitle") is not None else (eff_ctx.theme.get("subtitle") or ""))
        if _looks_like_personal_bio(eff_subtitle) or (
            not eff_subtitle.strip()
            and resolved_title_style == "editorial_frameless"
            and compiled_spec.get("subtitle") is None
        ):
            eff_subtitle = _resolve_editorial_top_subtitle(
                eff_subtitle,
                compiled_spec=compiled_spec,
                ctx=eff_ctx,
                brand_profile=brand_profile,
            )
        eff_descriptor = str(compiled_spec.get("descriptor") or "")
        eff_footer = str(compiled_spec.get("footer") or "")
        eff_highlight_keywords = list(compiled_spec.get("highlight_keywords") or [])

        # 提取严格排除 audio 的 sections 视觉/节奏切片（确保音频改动绝不击穿视觉与 -c:v copy 缓存）
        visual_sections_slice: dict[str, Any] = {}
        raw_plan_sections = effective_plan.get("sections")
        if isinstance(raw_plan_sections, Mapping):
            for sec_k, sec_v in raw_plan_sections.items():
                if isinstance(sec_v, Mapping):
                    visual_sections_slice[str(sec_k)] = {k: v for k, v in sec_v.items() if k != "audio"}

        resolved_typography = (
            dict(effective_plan.get("typography") or {})
            if isinstance(effective_plan.get("typography"), Mapping)
            else {}
        )
        resolved_progress_bar_appear_section = str(
            effective_plan["visual"].get("progress_bar_appear_section") or "opening"
        )
        raw_progress_bar_style = effective_plan["visual"].get("progress_bar_style")
        resolved_progress_bar_style: str | None = (
            str(raw_progress_bar_style).strip()
            if isinstance(raw_progress_bar_style, str) and raw_progress_bar_style.strip()
            else None
        )
        raw_title_hold_s = effective_plan["visual"].get("title_hold_s")
        resolved_title_hold_s: float | None = (
            float(raw_title_hold_s)
            if isinstance(raw_title_hold_s, (int, float)) and not isinstance(raw_title_hold_s, bool)
            else None
        )
        raw_title_delay_s = effective_plan["visual"].get("title_delay_s")
        resolved_title_delay_s: float | None = (
            max(0.0, float(raw_title_delay_s))
            if isinstance(raw_title_delay_s, (int, float)) and not isinstance(raw_title_delay_s, bool)
            else None
        )
        if resolved_body_start_ms == 0:
            resolved_title_delay_s = 0.0
        resolved_title_delay_ms = int(round((resolved_title_delay_s or 0.0) * 1000.0))
        valid_ov_eids: set[str] = set() if (disable_track_b or dry_run) else _collect_window_event_ids(valid_ov_pairs)
        raw_suppress_plate = effective_plan["visual"].get("suppress_static_title_plate")
        if isinstance(raw_suppress_plate, bool):
            resolved_suppress_static_title_plate = raw_suppress_plate
        elif disable_track_b:
            resolved_suppress_static_title_plate = False
        elif dry_run:
            resolved_suppress_static_title_plate = bool(
                _has_frosted_title_event(overlay_spec)
                or (
                    overlay_spec is None
                    and plan_overlay_cfg.get("auto_overlay_enabled") is True
                    and plan_frosted_title_rule.get("enabled") is True
                )
            )
        else:
            resolved_suppress_static_title_plate = bool(
                overlay_windows
                and _has_frosted_title_event(
                    overlay_spec,
                    active_event_ids=valid_ov_eids if valid_ov_eids else None,
                )
            )

        # 统一字幕模式持续渲染底部 ASS，旧版字幕替代模式仍按有效 Track B 窗口让位。
        resolved_suppress_ranges: list[dict[str, int]] = (
            []
            if disable_track_b or (
                uniform_subtitle_lock and not opening_captions_enabled and _is_auto_planned_overlay_spec(overlay_spec)
            )
            else _extract_track_b_suppress_ranges(
                overlay_spec,
                raw_suppress_ranges=overlay_suppress_ranges,
                active_event_ids=valid_ov_eids if valid_ov_eids else None,
                dry_run=dry_run,
                has_valid_windows=bool(valid_ov_pairs),
            )
        )

        visual_stage = "preview_visual_ass" if is_preview else "visual_ass"
        visual_sig = compute_stage_fingerprint(
            {
                "video_sha256": eff_ctx.video_sha256,
                "srt_sha256": visual_srt_sha,
                "segments": visual_segments,
                "highlight_keywords": eff_highlight_keywords,
                "copy_sheet_sha256": copy_check.get("copy_sheet_sha256"),
                "brand_visual": brand_slice_hash(brand_profile, "visual"),
                "aspect": aspect_key,
                "layout_mode": layout_mode,
                "style_visual": effective_plan["visual"],
                "style_typography": resolved_typography,
                "style_broll": effective_plan["broll"],
                "style_sections_visual": visual_sections_slice,
                "progress_bar_appear_section": resolved_progress_bar_appear_section,
                "progress_bar_style": resolved_progress_bar_style,
                "title_hold_s": resolved_title_hold_s,
                "title_delay_s": resolved_title_delay_s,
                "title_style": resolved_title_style,
                "suppress_static_title_plate": resolved_suppress_static_title_plate,
                "suppress_ranges": resolved_suppress_ranges,
                "body_start_ms": resolved_body_start_ms,
                "title": eff_title,
                "subtitle": eff_subtitle,
                "descriptor": eff_descriptor,
                "footer": eff_footer,
                "chapters": eff_chapters[:6],
                "duration_ms": eff_ctx.duration_ms,
                "tail_pad_s": eff_tail_pad_s,
            },
            stage_name=visual_stage,
            algo_version=_ORCHESTRATOR_ALGO_VERSION,
        )
        expected_bg = active_work_dir / ("backdrop_preview.png" if is_preview else "backdrop.png")
        expected_title_bg = active_work_dir / ("backdrop_preview_title.png" if is_preview else "backdrop_title.png")
        expected_ass = active_work_dir / ("styled_preview.ass" if is_preview else "styled.ass")
        visual_receipt: dict[str, Any] = {
            "title_enable_from_ms": (
                None
                if (effective_plan["visual"].get("title_appear_section") == "never" or resolved_suppress_static_title_plate)
                else (
                    (resolved_body_start_ms if effective_plan["visual"].get("title_appear_section") == "body" else 0)
                    + resolved_title_delay_ms
                )
            ),
            "title_disable_from_ms": None,
            "title_delay_s": resolved_title_delay_s,
            "title_style": resolved_title_style,
            "suppress_ranges_count": len(resolved_suppress_ranges),
            "static_title_plate_suppressed": resolved_suppress_static_title_plate,
            "split_title_layer": False,
            "title_plate_path": None,
            "scrim_enabled": bool(effective_plan["visual"].get("scrim_enabled", False)),
            "progress_bar_enabled": bool(effective_plan["visual"].get("progress_bar_enabled", False)),
            "progress_bar_appear_section": resolved_progress_bar_appear_section,
            "title_appear_section": str(effective_plan["visual"].get("title_appear_section") or "opening"),
            "subtitle_backdrop": str(effective_plan["visual"].get("subtitle_backdrop") or "none"),
            "safe_area_clamped": False,
            "broll_letterbox_y_bottom": float(effective_plan["broll"].get("broll_letterbox_y_bottom", 0.6)),
        }

        cached_visual_meta = self._get_stage_cache_meta(state, visual_stage)
        required_visual_files: list[Path] = [expected_bg, expected_ass]
        if cached_visual_meta.get("split_title_layer") and cached_visual_meta.get("title_plate_path"):
            required_visual_files.append(Path(str(cached_visual_meta["title_plate_path"])))

        if (
            not eff_ctx.visual_only
            and not force
            and self._is_stage_cache_hit(state, visual_stage, visual_sig, required_visual_files)
        ):
            backdrop_png, ass_path = expected_bg, expected_ass
            if isinstance(cached_visual_meta.get("visual_receipt"), Mapping):
                visual_receipt.update(dict(cached_visual_meta["visual_receipt"]))
            if (
                not visual_receipt.get("static_title_plate_suppressed")
                and cached_visual_meta.get("split_title_layer")
                and cached_visual_meta.get("title_plate_path")
            ):
                cand_tp = Path(str(cached_visual_meta["title_plate_path"]))
                if cand_tp.is_file():
                    title_plate_png = cand_tp
            cached_fonts = cached_visual_meta.get("fonts_dir")
            if cached_fonts and Path(str(cached_fonts)).is_dir():
                fonts_dir = Path(str(cached_fonts))
            cache_hits.append("visual_ass")
        elif not eff_ctx.visual_only and (self.plugin_runner.repo_root / "plugins" / "visual_ass").is_dir():
            va_out = active_work_dir / ("visual_ass_preview_result.json" if is_preview else "visual_ass_result.json")
            va_res = self._try_run_plugin(
                "visual_ass",
                ["--action", "render_track_a", "--workdir", str(active_work_dir)],
                input_payload={
                    "schema_version": "talkcut.plugin_req/v1",
                    "action": "render_track_a",
                    "workdir": str(active_work_dir),
                    "params": {
                        "video_path": str(eff_ctx.video_path),
                        "srt_path": str(visual_srt_path) if visual_srt_path else None,
                        "segments": visual_segments,
                        "chapters": eff_chapters[:6],
                        "highlight_terms": eff_highlight_keywords,
                        "brand_profile": brand_profile,
                        "layout_mode": layout_mode,
                        "duration_ms": eff_ctx.duration_ms,
                        "tail_hold_ms": int(round(max(0.0, float(eff_tail_pad_s)) * 1000.0)),
                        "title": eff_title,
                        "subtitle": eff_subtitle,
                        "descriptor": eff_descriptor,
                        "footer": eff_footer,
                        "force_show_titles": bool(eff_title.strip()),
                        "effective_plan": effective_plan,
                        "style_visual": effective_plan["visual"],
                        "typography": resolved_typography,
                        "progress_bar_appear_section": resolved_progress_bar_appear_section,
                        "progress_bar_style": resolved_progress_bar_style,
                        "title_hold_s": resolved_title_hold_s,
                        "title_delay_s": resolved_title_delay_s,
                        "title_style": resolved_title_style,
                        "suppress_static_title_plate": resolved_suppress_static_title_plate,
                        "suppress_ranges": resolved_suppress_ranges,
                        "sections": effective_plan.get("sections"),
                        "body_start_ms": resolved_body_start_ms,
                        "output_png": str(expected_bg),
                        "output_title_png": str(expected_title_bg),
                        "output_ass": str(expected_ass),
                    },
                },
                output_path=va_out,
            )
            if va_res is not None and va_res.ok and isinstance(va_res.output_data, Mapping):
                data_block = (
                    va_res.output_data.get("data")
                    if isinstance(va_res.output_data.get("data"), Mapping)
                    else va_res.output_data
                )
                plate_block = data_block.get("plate") if isinstance(data_block.get("plate"), Mapping) else {}
                ass_block = data_block.get("ass") if isinstance(data_block.get("ass"), Mapping) else {}
                fonts_block = data_block.get("fonts") if isinstance(data_block.get("fonts"), Mapping) else {}

                bg_cand = (
                    plate_block.get("output_path")
                    or data_block.get("backdrop_path")
                    or data_block.get("overlay_png")
                )
                tp_cand = plate_block.get("title_plate_path") or data_block.get("title_plate_path")
                ass_cand = (
                    ass_block.get("output_path")
                    or data_block.get("ass_path")
                    or data_block.get("captions_ass")
                )
                fdir_cand = fonts_block.get("fontsdir") or data_block.get("fonts_dir")
                if bg_cand and Path(str(bg_cand)).is_file():
                    backdrop_png = Path(str(bg_cand))
                if tp_cand and Path(str(tp_cand)).is_file():
                    title_plate_png = Path(str(tp_cand))
                if ass_cand and Path(str(ass_cand)).is_file():
                    ass_path = Path(str(ass_cand))
                if fdir_cand and Path(str(fdir_cand)).is_dir():
                    fonts_dir = Path(str(fdir_cand))

                for rkey in (
                    "title_enable_from_ms",
                    "title_disable_from_ms",
                    "static_title_plate_suppressed",
                    "split_title_layer",
                    "title_plate_path",
                    "scrim_enabled",
                    "progress_bar_enabled",
                    "progress_bar_appear_section",
                    "progress_bar_start_ms",
                    "title_appear_section",
                    "subtitle_backdrop",
                    "safe_area_clamped",
                    "broll_letterbox_y_bottom",
                ):
                    if rkey in data_block:
                        visual_receipt[rkey] = data_block[rkey]
                if visual_receipt.get("static_title_plate_suppressed"):
                    title_plate_png = None

                for w in va_res.warnings:
                    if w not in warnings:
                        warnings.append(w)

                self._record_stage_cache(
                    state,
                    visual_stage,
                    visual_sig,
                    [p for p in (backdrop_png, title_plate_png, ass_path) if p],
                    meta={
                        "visual_receipt": visual_receipt,
                        "split_title_layer": bool(title_plate_png is not None),
                        "title_plate_path": str(title_plate_png) if title_plate_png else None,
                        "fonts_dir": str(fonts_dir) if fonts_dir else None,
                    },
                )
                cache_misses.append("visual_ass")
            else:
                va_err_code = str((va_res.error or {}).get("code") or "") if va_res and isinstance(va_res.error, Mapping) else ""
                va_err_msg = str((va_res.error or {}).get("message") or "插件执行失败") if va_res and isinstance(va_res.error, Mapping) else "插件执行失败"
                # P1-14: 安全区越界 / 标题溢屏等结构化布局硬错误必须直接中止，严禁静默降级为无包装成功出片
                if va_err_code in _VISUAL_HARD_ERROR_CODES or any(code in va_err_msg for code in _VISUAL_HARD_ERROR_CODES):
                    raise PolishError(
                        f"安全区或标题排版硬拦截 ({va_err_code or 'LAYOUT_OVERFLOW'}): {va_err_msg}",
                        exit_code=3,
                    )
                warnings.append(f"visual_ass 插件未产出底图/ASS ({va_err_msg})，已降级为纯净画面合成")
        stage_timings["visual_ass"] = int((time.monotonic() - t0) * 1000)

        # 阶段 4：全栈唯一音频规划与终混路径（sfx_engine --action plan & --action mix，零内联混音）
        t0 = time.monotonic()
        effective_audio = effective_plan["audio"]
        # P1-06: --sfx off 时先保留读取既有 sfx_plan 以继承完整多段 BGM 计划，最后仅清空音效 events
        raw_sfx_plan = sidecars.get("sfx_plan")
        sfx_plan_path_resolved = sidecars.get("sfx_plan_path")
        existing_sfx_v2: dict[str, Any] | None = (
            upgrade_sfx_plan_v1_to_v2(dict(raw_sfx_plan))
            if isinstance(raw_sfx_plan, Mapping)
            else None
        )

        # P1-05: 统一消费单一解析器 effective_plan["audio"] 确定的 gain_mode（不再被旧 bgm_config 默认快照覆盖）
        if style_explicit or isinstance(bgm_config, Mapping):
            resolved_gain_mode = str(effective_audio.get("gain_mode") or "static")
        elif existing_sfx_v2 is not None:
            resolved_gain_mode = str(existing_sfx_v2.get("gain_mode") or "static")
        else:
            resolved_gain_mode = str(effective_audio.get("gain_mode") or "static")

        resolved_bgm_segments = _normalize_bgm_segments_for_mix(
            duration_ms=eff_ctx.duration_ms,
            project_dir=ctx.project_dir,
            brand_profile=brand_profile,
            effective_audio=effective_audio,
            bgm_path=sidecars.get("bgm_path"),
            bgm_explicit=bool(sidecars.get("bgm_explicit", False)),
            bgm_config=bgm_config,
            existing_sfx_plan_v2=existing_sfx_v2,
            style_explicit=style_explicit,
        )
        if is_preview and resolved_bgm_segments:
            resolved_bgm_segments = _retime_span_list(
                resolved_bgm_segments,
                win_start_ms=0,
                win_dur_ms=eff_ctx.duration_ms,
                allow_open_end=True,
            )

        raw_dry_windows = (
            bgm_config.get("dry_windows")
            if isinstance(bgm_config, Mapping) and isinstance(bgm_config.get("dry_windows"), list)
            else (
                existing_sfx_v2.get("dry_windows")
                if isinstance(existing_sfx_v2, Mapping) and isinstance(existing_sfx_v2.get("dry_windows"), list)
                else []
            )
        )
        resolved_dry_windows = _retime_span_list(
            raw_dry_windows,
            win_start_ms=0,
            win_dur_ms=eff_ctx.duration_ms,
        )

        if style_explicit:
            resolved_target_lufs = float(effective_audio.get("target_lufs", -16.0))
            resolved_true_peak_dbtp = float(effective_audio.get("true_peak_dbtp", -1.0))
        elif existing_sfx_v2 is not None:
            resolved_target_lufs = float(existing_sfx_v2.get("target_lufs", -16.0))
            resolved_true_peak_dbtp = float(existing_sfx_v2.get("true_peak_dbtp", -1.0))
        else:
            resolved_target_lufs = float(effective_audio.get("target_lufs", -16.0))
            resolved_true_peak_dbtp = float(effective_audio.get("true_peak_dbtp", -1.0))
        resolved_outro_fade_sec = max(0.0, float(effective_audio.get("outro_fade_sec", 1.2))) if resolved_bgm_segments else 0.0

        sfx_plan_v2: dict[str, Any] | None = existing_sfx_v2
        sfx_plugin_available = (self.plugin_runner.repo_root / "plugins" / "sfx_engine").is_dir()
        brand_sfx_enabled = bool((brand_profile.get("audio_defaults") or {}).get("sfx_enabled", False))

        # P1-08: --no-track-b 或 Track B 渲染失败时，严禁把未上屏的动效事件传给 sfx_engine 凭空挂音效
        effective_overlay_for_sfx = _filter_overlay_spec_for_sfx(
            overlay_spec,
            disable_track_b=disable_track_b,
            dry_run=dry_run,
            valid_overlay_windows=overlay_windows,
        )

        # P1-06: 将 effective_plan["plan_sha256"] / sections / 生效 overlay / broll / disable_track_b 纳入 sfx_plan 缓存指纹
        sfx_plan_stage = "preview_sfx_plan" if is_preview else "sfx_plan"
        sfx_plan_sig = compute_stage_fingerprint(
            {
                "video_sha256": eff_ctx.video_sha256,
                "effective_plan_sha256": effective_plan["plan_sha256"],
                "style_audio": effective_audio,
                "sections": effective_plan.get("sections"),
                "opening_end_ms": resolved_body_start_ms,
                "cuts": eff_ctx.cuts,
                "chapters": eff_chapters,
                "disable_track_b": bool(disable_track_b),
                "overlay_spec_sha256": (
                    canonical_sha256(effective_overlay_for_sfx, strip_volatile=True)
                    if effective_overlay_for_sfx
                    else None
                ),
                "broll_plan_sha256": canonical_sha256(eff_broll_plan, strip_volatile=True) if eff_broll_plan else None,
            },
            stage_name=sfx_plan_stage,
            algo_version=_ORCHESTRATOR_ALGO_VERSION,
        )
        cached_sfx_entry = (state.get("stages") or {}).get(sfx_plan_stage)
        cached_sfx_sig = cached_sfx_entry.get("sig") if isinstance(cached_sfx_entry, Mapping) else None
        explicit_cli_sfx = sfx_plan_path is not None
        auto_plan_needs_refresh = (
            sfx_plan_v2 is not None
            and not explicit_cli_sfx
            and (force or cached_sfx_sig != sfx_plan_sig)
            and (style_explicit or (sfx_plan_path_resolved is not None and sfx_plan_path_resolved == ctx.polish_dir / "sfx_plan.json"))
        )
        need_initial_sfx_plan = sfx_plan_v2 is None and (
            bool(resolved_bgm_segments)
            or bool(resolved_dry_windows)
            or style_explicit
            or bool(effective_overlay_for_sfx)
            or (brand_sfx_enabled and (eff_ctx.cuts_ms or effective_overlay_for_sfx or eff_broll_plan))
        )

        if not disable_sfx and sfx_plugin_available and (need_initial_sfx_plan or auto_plan_needs_refresh):
            synth_handoff = _build_synthesized_handoff(
                eff_ctx,
                video_path=eff_ctx.video_path,
                duration_ms=eff_ctx.duration_ms,
                segments=eff_ctx.segments,
                chapters=eff_chapters,
                cuts=eff_ctx.cuts,
                cuts_ms=eff_ctx.cuts_ms,
            )
            sfx_plan_out_res = active_work_dir / ("sfx_plan_preview_result.json" if is_preview else "sfx_engine_plan_result.json")
            managed_origins_req = ["polish", "video-broll"] if eff_broll_plan is not None else ["polish"]
            sfx_res = self._try_run_plugin(
                "sfx_engine",
                ["--action", "plan"],
                input_payload={
                    "schema_version": "talkcut.plugin_req/v1",
                    "action": "plan",
                    "params": {
                        "handoff": synth_handoff,
                        "overlay_spec": effective_overlay_for_sfx,
                        "broll_plan": eff_broll_plan,
                        "existing_plan": existing_sfx_v2,
                        "managed_origins": managed_origins_req,
                        "effective_plan": effective_plan,
                        "style_audio": effective_audio,
                        "sections": effective_plan.get("sections"),
                        "bgm_segments": resolved_bgm_segments,
                        "dry_windows": resolved_dry_windows,
                        "gain_mode": resolved_gain_mode,
                        "opening_end_ms": resolved_body_start_ms,
                        "schema_version": SCHEMA_SFX_PLAN_V2,
                        "density": "standard",
                    },
                },
                output_path=sfx_plan_out_res,
            )
            if sfx_res is not None and sfx_res.ok and isinstance(sfx_res.output_data, Mapping):
                sdata = (
                    sfx_res.output_data.get("data")
                    if isinstance(sfx_res.output_data.get("data"), Mapping)
                    else sfx_res.output_data
                )
                cand_sfx = sdata.get("sfx_plan")
                if isinstance(cand_sfx, Mapping):
                    sfx_plan_v2 = upgrade_sfx_plan_v1_to_v2(dict(cand_sfx))
                    cache_misses.append("sfx_plan")
        elif sfx_plan_v2 is not None and not disable_sfx:
            cache_hits.append("sfx_plan")

        # P1-08: 所有有声正式出口均构建/收口至 sfx_plan_v2 并过统一母带与真峰限幅，禁止无显式风格时旁路放行
        if sfx_plan_v2 is None and (
            resolved_bgm_segments
            or resolved_dry_windows
            or style_explicit
            or (eff_ctx.has_audio and sfx_plugin_available)
        ):
            sfx_plan_v2 = {
                "schema": SCHEMA_SFX_PLAN_V2,
                "schema_version": SCHEMA_SFX_PLAN_V2,
                "project_id": eff_ctx.project_id,
                "cut_name": eff_ctx.cut_name,
                "enabled": bool(resolved_bgm_segments or resolved_dry_windows),
                "density": "off" if disable_sfx else "standard",
                "gain_mode": resolved_gain_mode,
                "bgm_segments": resolved_bgm_segments,
                "dry_windows": resolved_dry_windows,
                "target_lufs": resolved_target_lufs,
                "true_peak_dbtp": resolved_true_peak_dbtp,
                "outro_fade_sec": resolved_outro_fade_sec,
                "events": [],
            }

        if sfx_plan_v2 is not None:
            sfx_plan_v2 = copy.deepcopy(sfx_plan_v2)
            sfx_plan_v2["schema"] = SCHEMA_SFX_PLAN_V2
            sfx_plan_v2["schema_version"] = SCHEMA_SFX_PLAN_V2
            sfx_plan_v2["gain_mode"] = resolved_gain_mode
            sfx_plan_v2["bgm_segments"] = resolved_bgm_segments
            sfx_plan_v2["dry_windows"] = resolved_dry_windows
            sfx_plan_v2["target_lufs"] = resolved_target_lufs
            sfx_plan_v2["true_peak_dbtp"] = resolved_true_peak_dbtp
            sfx_plan_v2["outro_fade_sec"] = resolved_outro_fade_sec
            if disable_sfx:
                sfx_plan_v2["events"] = []
            else:
                resolved_events: list[dict[str, Any]] = []
                for ev in sfx_plan_v2.get("events") or []:
                    if not isinstance(ev, Mapping):
                        continue
                    play_at = int(ev.get("play_at_ms", 0) or 0)
                    if is_preview and play_at >= eff_ctx.duration_ms:
                        continue
                    ev_copy = copy.deepcopy(dict(ev))
                    asset = ev_copy.get("asset") if isinstance(ev_copy.get("asset"), Mapping) else None
                    if isinstance(asset, Mapping):
                        lp = _resolve_audio_path(asset.get("local_path"), ctx.project_dir)
                        if lp:
                            ev_copy["asset"] = {**dict(asset), "local_path": lp}
                    resolved_events.append(ev_copy)
                sfx_plan_v2["events"] = resolved_events
            sfx_plan_v2["enabled"] = bool(
                sfx_plan_v2.get("bgm_segments")
                or sfx_plan_v2.get("dry_windows")
                or any(ev.get("enabled", True) is not False for ev in sfx_plan_v2["events"])
            )
            sfx_v2_errs = validate_contract(sfx_plan_v2, SCHEMA_SFX_PLAN_V2)
            if sfx_v2_errs:
                raise PolishError(f"sfx_plan/v2 契约校验失败: {'; '.join(sfx_v2_errs)}")

            sfx_resolved_disk = active_work_dir / ("sfx_plan_preview.json" if is_preview else "sfx_plan.resolved.json")
            atomic_write_json(sfx_resolved_disk, sfx_plan_v2)
            # --sfx off 仅跳过本轮 SFX 渲染，绝不将清空后的事件表覆写回磁盘正式 sfx_plan.json，也绝不登记假缓存指纹
            if not is_preview and not disable_sfx and (sfx_plan_path_resolved is None or auto_plan_needs_refresh):
                sfx_plan_path_resolved = atomic_write_json(ctx.polish_dir / "sfx_plan.json", sfx_plan_v2)
            if not disable_sfx:
                self._record_stage_cache(state, sfx_plan_stage, sfx_plan_sig, [sfx_resolved_disk])
        stage_timings["sfx_plan"] = int((time.monotonic() - t0) * 1000)

        # 阶段 4b：通过 sfx_engine --action mix 产出唯一终混母带音频 master_audio.m4a（P1-08 全有声出口覆盖 + P1-10 传入画布总时长）
        t0 = time.monotonic()
        active_sfx_count = (
            sum(1 for ev in (sfx_plan_v2.get("events") or []) if isinstance(ev, Mapping) and ev.get("enabled", True) is not False)
            if isinstance(sfx_plan_v2, Mapping)
            else 0
        )
        should_mix_audio = bool(
            eff_ctx.has_audio
            and sfx_plan_v2 is not None
            and (
                sfx_plugin_available
                or bool(sfx_plan_v2.get("bgm_segments"))
                or bool(sfx_plan_v2.get("dry_windows"))
                or active_sfx_count > 0
                or style_explicit
            )
        )
        sfx_plan_for_sig = None
        if isinstance(sfx_plan_v2, Mapping):
            sfx_plan_for_sig = {k: v for k, v in sfx_plan_v2.items() if k != "post_mix_verification"}

        target_audio_duration_ms = eff_ctx.duration_ms + int(round(max(0.0, float(eff_tail_pad_s)) * 1000.0))
        audio_cache_stage = "preview_audio_master" if is_preview else "audio_master"
        audio_sig = compute_stage_fingerprint(
            {
                "video_sha256": eff_ctx.video_sha256,
                "target_audio_duration_ms": target_audio_duration_ms,
                "tail_fade_out_s": eff_tail_fade_out_s,
                "should_mix_audio": should_mix_audio,
                "sfx_plan_v2": sfx_plan_for_sig,
                "audio_files": _audio_plan_file_hashes(sfx_plan_v2, ctx.project_dir),
            },
            stage_name="final_audio_track",
            algo_version=_ORCHESTRATOR_ALGO_VERSION,
        )

        master_audio_path: Path | None = None
        audio_mix_meta: dict[str, Any] = {
            "engine": "passthrough",
            "gain_mode": resolved_gain_mode,
            "bgm_segment_count": len(resolved_bgm_segments),
            "dry_window_count": len(resolved_dry_windows),
            "sfx_events_count": active_sfx_count,
            "measured_lufs": None,
            "measured_tp_dbtp": None,
            "master_audio_path": None,
        }
        if should_mix_audio and not dry_run:
            if not sfx_plugin_available:
                raise PolishError("缺少 plugins/sfx_engine，无法执行统一音频终混（已禁止回退内联混音）")
            candidate_master = active_work_dir / ("master_audio_preview.m4a" if is_preview else "master_audio.m4a")
            if not force and self._is_stage_cache_hit(state, audio_cache_stage, audio_sig, [candidate_master]):
                master_audio_path = candidate_master
                cached_audio_meta = self._get_stage_cache_meta(state, audio_cache_stage)
                if isinstance(cached_audio_meta.get("audio_mix"), Mapping):
                    audio_mix_meta.update(dict(cached_audio_meta["audio_mix"]))
                audio_mix_meta["master_audio_path"] = str(master_audio_path)
                cache_hits.append("audio_master")
            else:
                mix_out_json = active_work_dir / ("sfx_mix_preview_result.json" if is_preview else "sfx_mix_result.json")
                mix_work_dir = active_work_dir / ("sfx_mix_preview_work" if is_preview else "sfx_mix_work")
                mix_res = self._try_run_plugin(
                    "sfx_engine",
                    ["--action", "mix"],
                    input_payload={
                        "schema_version": "talkcut.plugin_req/v1",
                        "action": "mix",
                        "params": {
                            "speech_audio": str(eff_ctx.video_path),
                            "sfx_plan": sfx_plan_v2,
                            "target_duration_ms": target_audio_duration_ms,
                            "output_path": str(candidate_master),
                            "work_dir": str(mix_work_dir),
                            "sfx_plan_out": str(active_work_dir / ("sfx_plan_preview.json" if is_preview else "sfx_plan.resolved.json")),
                        },
                    },
                    output_path=mix_out_json,
                )
                if mix_res is None or not mix_res.ok or not candidate_master.is_file():
                    err_msg = (
                        (mix_res.error or {}).get("message")
                        if mix_res is not None and isinstance(mix_res.error, Mapping)
                        else "sfx_engine --action mix 执行失败"
                    )
                    raise PolishError(f"sfx_engine 音频终混失败: {err_msg}")
                master_audio_path = candidate_master
                out_d = mix_res.output_data if isinstance(mix_res.output_data, Mapping) else {}
                mix_d = out_d.get("mix") if isinstance(out_d.get("mix"), Mapping) else out_d
                audio_mix_meta.update(
                    {
                        "engine": "sfx_engine",
                        "gain_mode": str(mix_d.get("gain_mode") or resolved_gain_mode),
                        "bgm_segment_count": int(mix_d.get("bgm_segment_count", len(resolved_bgm_segments))),
                        "dry_window_count": int(mix_d.get("dry_window_count", len(resolved_dry_windows))),
                        "measured_lufs": out_d.get("measured_lufs", mix_d.get("measured_lufs")),
                        "measured_tp_dbtp": out_d.get("measured_tp_dbtp", mix_d.get("measured_tp_dbtp")),
                        "master_audio_path": str(master_audio_path),
                    }
                )
                if isinstance(out_d.get("sfx_plan"), Mapping):
                    sfx_plan_v2 = dict(out_d["sfx_plan"])
                self._record_stage_cache(
                    state,
                    audio_cache_stage,
                    audio_sig,
                    [master_audio_path],
                    meta={"audio_mix": audio_mix_meta},
                )
                cache_misses.append("audio_master")
        elif should_mix_audio and dry_run:
            audio_mix_meta["engine"] = "sfx_engine"
        stage_timings["audio_master"] = int((time.monotonic() - t0) * 1000)

        # 阶段 5：单遍 FFmpeg 复杂滤镜图编译与执行（含完备视觉指纹防误复用 + 100% -c:v copy 音频快路径 + 质检通过后再落盘与缓存）
        t0 = time.monotonic()
        jump_cut_enabled = (
            False
            if (is_picture_locked or product_demo_no_crop)
            else bool(effective_plan["camera"].get("jump_cut_zoom", False))
        )
        jump_cut_zoom_scale = (
            1.0
            if (is_picture_locked or product_demo_no_crop)
            else float(effective_plan["camera"].get("zoom_scale", 1.12))
        )

        # P1-06: 消费 sections.opening.pacing.transition == "short_blur"（或 visual.short_blur_transition）
        opening_sec_cfg = (
            effective_plan["sections"].get("opening")
            if isinstance(effective_plan.get("sections"), Mapping) and isinstance(effective_plan["sections"].get("opening"), Mapping)
            else {}
        )
        opening_pacing_trans = str((opening_sec_cfg.get("pacing") or {}).get("transition") or "").strip().lower() if isinstance(opening_sec_cfg.get("pacing"), Mapping) else ""
        opening_vis_blur = bool((opening_sec_cfg.get("visual") or {}).get("short_blur_transition", False)) if isinstance(opening_sec_cfg.get("visual"), Mapping) else False
        opening_blur_at_ms = (
            resolved_body_start_ms
            if (opening_pacing_trans == "short_blur" or (opening_vis_blur and opening_pacing_trans != "hard_cut"))
            and 0 < resolved_body_start_ms < eff_ctx.duration_ms
            else None
        )

        # 检测本机 ffmpeg 是否具备 libass（ass 滤镜）；需烧录字幕却缺失 libass 时标记失败防止漏字幕假绿
        burn_ass_path: Path | None = ass_path
        subtitles_burn_failed = False
        if ass_path is not None and not dry_run and not _ffmpeg_supports_filter(self.ffmpeg_bin, "ass"):
            burn_ass_path = None
            subtitles_burn_failed = True
            warnings.append(
                "当前 ffmpeg 未编入 libass (ass 滤镜)，未能硬烧录 ASS 字幕（已保留 styled.ass，但交付质检判定失败）；请安装 ffmpeg-full"
            )

        resolved_title_enable_ms = visual_receipt.get("title_enable_from_ms")
        resolved_title_disable_ms = visual_receipt.get("title_disable_from_ms")
        if (
            resolved_title_disable_ms is None
            and not visual_receipt.get("static_title_plate_suppressed")
            and resolved_title_hold_s is not None
            and resolved_title_hold_s > 0.0
            and isinstance(resolved_title_enable_ms, int)
            and not isinstance(resolved_title_enable_ms, bool)
        ):
            resolved_title_disable_ms = resolved_title_enable_ms + int(round(resolved_title_hold_s * 1000.0))
            visual_receipt["title_disable_from_ms"] = resolved_title_disable_ms
        resolved_broll_placement = str(effective_plan["broll"].get("placement") or "cover")
        resolved_broll_y_bottom = float(
            visual_receipt.get("broll_letterbox_y_bottom")
            if visual_receipt.get("broll_letterbox_y_bottom") is not None
            else effective_plan["broll"].get("broll_letterbox_y_bottom", 0.6)
        )

        fg = build_single_pass_filtergraph(
            video_path=eff_ctx.video_path,
            duration_ms=eff_ctx.duration_ms,
            camera_plan=camera_plan,
            brand_profile=brand_profile,
            fps=eff_ctx.fps,
            picture_locked=is_picture_locked,
            tripod_lock=bool(effective_plan["camera"].get("tripod_lock", False)),
            snap_cuts_to_frames=(not dry_run),
            ffmpeg_bin=self.ffmpeg_bin,
            cuts=eff_ctx.cuts,
            cuts_ms=eff_ctx.cuts_ms,
            jump_cut_zoom=jump_cut_enabled,
            zoom_scale=jump_cut_zoom_scale,
            opening_blur_at_ms=opening_blur_at_ms,
            broll_plan=eff_broll_plan,
            broll_placement=resolved_broll_placement,
            broll_letterbox_y_bottom=resolved_broll_y_bottom,
            project_dir=ctx.project_dir,
            backdrop_png=backdrop_png,
            title_plate_png=title_plate_png,
            title_enable_from_ms=(
                int(resolved_title_enable_ms)
                if isinstance(resolved_title_enable_ms, int) and not isinstance(resolved_title_enable_ms, bool)
                else None
            ),
            title_disable_from_ms=(
                int(resolved_title_disable_ms)
                if isinstance(resolved_title_disable_ms, int) and not isinstance(resolved_title_disable_ms, bool)
                else None
            ),
            ass_path=burn_ass_path,
            fonts_dir=fonts_dir,
            frosted_regions=frosted_regions,
            overlay_windows=overlay_windows,
            require_overlay_backing=not dry_run,
            sfx_plan=sfx_plan_v2,
            bgm_path=sidecars.get("bgm_path") if resolved_bgm_segments else None,
            master_audio_path=master_audio_path,
            has_voice_audio=eff_ctx.has_audio,
            tail_pad_s=eff_tail_pad_s,
            tail_fade_out_s=eff_tail_fade_out_s,
        )
        overlay_events = (effective_overlay_for_sfx or {}).get("events") or []
        title_starts_in_video = (
            type(resolved_title_enable_ms) is int
            and 0 <= resolved_title_enable_ms < eff_ctx.duration_ms
        )
        title_visible = bool(
            title_starts_in_video
            and eff_title.strip()
            and (title_plate_png or backdrop_png)
            and (resolved_title_disable_ms is None or resolved_title_disable_ms > resolved_title_enable_ms)
        ) or _has_frosted_title_event(effective_overlay_for_sfx)
        completeness_warnings: list[str] = []
        late_title = (
            type(resolved_title_enable_ms) is int
            and resolved_title_enable_ms >= eff_ctx.duration_ms * 0.5
        )
        if late_title:
            completeness_warnings.append(
                f"顶标起显时间 {resolved_title_enable_ms}ms 已到达成片中点或更晚，包装完整度质检失败"
            )
        if auto_overlay_enabled and not disable_track_b and not overlay_events:
            completeness_warnings.append("当前风格已启用自动动效，但 Track B 没有可用动效事件")
        if subtitles_burn_failed:
            completeness_warnings.append("本次渲染需要硬烧录字幕，但当前 ffmpeg 缺少 libass (ass 滤镜)，字幕未烧录")
        warnings.extend(completeness_warnings)
        delivery_checklist = {
            "body_start_ms": resolved_body_start_ms,
            "opening_hook_detected": opening_hook_detected,
            "title_visible": title_visible,
            "subtitles_burned": (burn_ass_path is not None) if ass_path is not None else None,
            "chapter_count": len(eff_chapters),
            "overlay_event_count": len(overlay_events),
            "sfx_cue_count": active_sfx_count,
            "broll_slot_count": fg["broll_slots_applied"],
            "completeness_warnings": completeness_warnings,
        }
        filter_script_path = (active_work_dir / "filter_complex_preview.txt") if is_preview else (ctx.polish_dir / "filter_complex.txt")
        filter_script_path.write_text(fg["filter_complex_text"], encoding="utf-8")

        final_video_path = ctx.polish_dir / ("preview.mp4" if is_preview else "final.mp4")
        selected_encoder = (
            pick_video_encoder(self.ffmpeg_bin)
            if encoder == "auto"
            else ("h264_videotoolbox" if encoder == "videotoolbox" else encoder)
        )

        # P1-11 + P1-06: 完备纯视频轨指纹（仅哈希纯视频滤镜图 video_filter_complex_text 与视觉素材/片尾视觉参数，绝不混入音频字段，保障仅换 BGM 100% 走 -c:v copy）
        visual_asset_hashes: list[list[str]] = []
        for role, fpath_str in fg["visual_input_files"]:
            fp = Path(fpath_str)
            visual_asset_hashes.append([role, file_sha256(fp) if fp.is_file() else "__missing__"])
        fonts_hashes: list[list[str]] = []
        if burn_ass_path is not None and fonts_dir is not None and fonts_dir.is_dir():
            for fitem in sorted(fonts_dir.iterdir(), key=lambda p: p.name):
                try:
                    resolved_f = fitem.resolve()
                    if resolved_f.is_file():
                        fonts_hashes.append([fitem.name, file_sha256(resolved_f)])
                except OSError:
                    continue

        video_stage = "preview_video_track" if is_preview else "final_video_track"
        composite_stage = "preview_composite" if is_preview else "final_composite"
        video_sig = compute_stage_fingerprint(
            {
                "video_sha256": eff_ctx.video_sha256,
                "fps": eff_ctx.fps,
                "camera_plan_sha256": canonical_sha256(camera_plan, strip_volatile=True),
                "video_filter_complex_sha256": canonical_sha256({"fc": fg["video_filter_complex_text"]}),
                "visual_asset_hashes": visual_asset_hashes,
                "fonts_hashes": fonts_hashes,
                "effective_plan_visual": {
                    "visual": effective_plan["visual"],
                    "typography": resolved_typography,
                    "camera": effective_plan["camera"],
                    "broll": effective_plan["broll"],
                    "sections_visual": visual_sections_slice,
                },
                "frosted_regions": frosted_regions,
                "jump_cut": fg["jump_cut_applied"],
                "jump_cut_points": fg["jump_cut_points"],
                "zoom_scale": jump_cut_zoom_scale if fg["jump_cut_applied"] else 1.0,
                "opening_blur_at_ms": opening_blur_at_ms,
                "tail_pad_s": eff_tail_pad_s,
                "tail_fade_out_s": eff_tail_fade_out_s,
                "encoder": selected_encoder,
                "preview_window": float(preview_window) if preview_window is not None else None,
            },
            stage_name=video_stage,
            algo_version=_ORCHESTRATOR_ALGO_VERSION,
        )
        render_sig = compute_stage_fingerprint(
            {"video_sig": video_sig, "audio_sig": audio_sig},
            stage_name=composite_stage,
            algo_version=_ORCHESTRATOR_ALGO_VERSION,
        )

        audio_only_remux_used = False
        ffmpeg_cmd: list[str] = []
        staging_video_path: Path | None = None

        if not dry_run:
            if not force and self._is_stage_cache_hit(state, composite_stage, render_sig, [final_video_path]):
                cache_hits.append("final_composite")
            elif (
                not force
                and eff_ctx.has_audio
                and self._is_stage_cache_hit(state, video_stage, video_sig, [final_video_path])
            ):
                # P1-06 音频快路径：即使启用了 tail_pad_s / tail_fade_out_s，只要纯视频指纹命中，直接 -c:v copy 复用视频流，仅重混/淡出音频轨（零视频重编码）
                tmp_remux = active_work_dir / ("preview_remux_stage.mp4" if is_preview else "final_remux_stage.mp4")
                remux_audio_src = master_audio_path if (master_audio_path is not None and master_audio_path.is_file()) else eff_ctx.video_path
                remux_audio_tail_expr = fg.get("audio_tail_filter_expr")
                if isinstance(remux_audio_tail_expr, str) and remux_audio_tail_expr.strip():
                    remux_audio_codec = [
                        "-af",
                        remux_audio_tail_expr,
                        "-c:a",
                        "aac",
                        "-b:a",
                        "192k",
                        "-ar",
                        "48000",
                        "-ac",
                        "2",
                    ]
                elif master_audio_path is not None and master_audio_path.suffix.lower() in {".m4a", ".aac"}:
                    remux_audio_codec = ["-c:a", "copy"]
                else:
                    remux_audio_codec = ["-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2"]
                remux_cmd = [
                    self.ffmpeg_bin,
                    "-hide_banner",
                    "-v",
                    "error",
                    "-y",
                    "-i",
                    str(final_video_path),
                    "-i",
                    str(remux_audio_src),
                    "-map",
                    "0:v:0",
                    "-map",
                    "1:a:0",
                    "-c:v",
                    "copy",
                    *remux_audio_codec,
                    "-movflags",
                    "+faststart",
                    str(tmp_remux),
                ]
                proc = subprocess.run(remux_cmd, check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=300)
                if proc.returncode == 0 and tmp_remux.is_file():
                    staging_video_path = tmp_remux
                    ffmpeg_cmd = remux_cmd
                    audio_only_remux_used = True
                    cache_hits.append("final_video_track")
                    cache_misses.append("final_audio_remux")
                else:
                    if tmp_remux.exists():
                        try:
                            tmp_remux.unlink()
                        except OSError:
                            pass
                    warnings.append(f"-c:v copy 音频快路径回退单遍重编: {proc.stderr.strip()[-200:]}")

            if not audio_only_remux_used and "final_composite" not in cache_hits:
                tmp_stage = active_work_dir / ("preview_stage.mp4" if is_preview else "final_stage.mp4")
                ffmpeg_cmd = [self.ffmpeg_bin, "-hide_banner", "-v", "error", "-y"]
                for inp in fg["inputs"]:
                    ffmpeg_cmd.extend(inp)
                ffmpeg_cmd.extend(
                    [
                        "-filter_complex_threads",
                        "2",
                        filter_complex_script_flag(self.ffmpeg_bin),
                        str(filter_script_path),
                        "-map",
                        fg["video_map"],
                    ]
                )
                if fg["audio_map"] is not None:
                    ffmpeg_cmd.extend(["-map", fg["audio_map"]])

                if selected_encoder == "h264_videotoolbox":
                    ffmpeg_cmd.extend(
                        [
                            "-c:v",
                            "h264_videotoolbox",
                            "-b:v",
                            "12M",
                            "-maxrate",
                            "18M",
                            "-bufsize",
                            "24M",
                            "-profile:v",
                            "high",
                        ]
                    )
                else:
                    ffmpeg_cmd.extend(["-c:v", "libx264", "-crf", "18", "-preset", "fast"])

                ffmpeg_cmd.extend(
                    [
                        "-pix_fmt",
                        "yuv420p",
                        "-color_primaries",
                        "bt709",
                        "-color_trc",
                        "bt709",
                        "-colorspace",
                        "bt709",
                        "-color_range",
                        "tv",
                        "-r",
                        f"{eff_ctx.fps:.4f}",
                    ]
                )
                if fg["audio_map"] is not None:
                    if (
                        not fg.get("audio_tail_filtered")
                        and fg["master_audio_used"]
                        and master_audio_path is not None
                        and master_audio_path.suffix.lower() in {".m4a", ".aac"}
                    ):
                        # 直接无损封入 sfx_engine ebur128 复测通过的 AAC 母带，避免二次有损压缩导致真峰抬升
                        ffmpeg_cmd.extend(["-c:a", "copy"])
                    else:
                        ffmpeg_cmd.extend(["-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2"])
                ffmpeg_cmd.extend(["-movflags", "+faststart", str(tmp_stage)])

                proc = subprocess.run(
                    ffmpeg_cmd,
                    check=False,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=1800,
                )
                if proc.returncode != 0 or not tmp_stage.is_file():
                    if tmp_stage.exists():
                        try:
                            tmp_stage.unlink()
                        except OSError:
                            pass
                    raise PolishError(
                        f"单遍 FFmpeg 合成失败 (exit={proc.returncode}): {proc.stderr.strip()[-600:]}"
                    )
                staging_video_path = tmp_stage
                cache_misses.append("final_composite")
        stage_timings["final_composite"] = int((time.monotonic() - t0) * 1000)

        # 阶段 5b / 8：先在暂存成片上执行机器质检硬门禁（P1-08：真峰值超限或测量失败时拒绝替换正式成片与登记缓存）
        qc_target_path = staging_video_path if (staging_video_path is not None and staging_video_path.is_file()) else final_video_path
        if not dry_run and qc_target_path.is_file():
            mqc_raw = run_machine_qc(
                qc_target_path,
                expected_size=(target_w, target_h),
                target_lufs=resolved_target_lufs,
                max_true_peak_dbtp=resolved_true_peak_dbtp,
                ffmpeg_bin=self.ffmpeg_bin,
                ffprobe_bin=self.ffprobe_bin,
            )
            hard_audio_fail = bool(
                mqc_raw["video_info"].get("has_audio")
                and (not mqc_raw["true_peak_ok"] or mqc_raw.get("audio_measurement_failed"))
            )
            if not mqc_raw["decode_ok"] or hard_audio_fail:
                if staging_video_path is not None and staging_video_path.exists():
                    try:
                        staging_video_path.unlink()
                    except OSError:
                        pass
                raise PolishError(
                    f"成片音频/解码机器质检硬拦截，已拒绝接收新成片与缓存登记: {'; '.join(mqc_raw['warnings'])}"
                )

            manifest_filename = "polish_manifest_preview.json" if is_preview else "polish_manifest.json"
            target_manifest_path = ctx.polish_dir / manifest_filename
            replaced_final_video = False
            manifest_invalidated_before_replace = False
            if staging_video_path is not None and staging_video_path.is_file():
                # Gate 3 原子覆盖顺序：先使旧清单失效并清空旧审批 SHA，再原子替换磁盘视频，
                # 彻底消除中途崩溃留下「视频 B + 旧清单 A（仍可被旧审批通过）」窗口。
                manifest_invalidated_before_replace = _invalidate_manifest_before_video_replace(target_manifest_path)
                os.replace(staging_video_path, final_video_path)
                staging_video_path = None
                replaced_final_video = True
                self._record_stage_cache(state, video_stage, video_sig, [final_video_path])
                self._record_stage_cache(state, composite_stage, render_sig, [final_video_path])
                self._save_state(ctx.polish_dir, state)

            vinfo = mqc_raw["video_info"]
            final_video_sha = file_sha256(final_video_path)
            machine_qc = {
                "status": "fail" if (late_title or subtitles_burn_failed) else mqc_raw["status"],
                "checked_at": mqc_raw["checked_at"],
                "decode_ok": mqc_raw["decode_ok"],
                "audio_lufs_ok": mqc_raw["audio_lufs_ok"],
                "true_peak_ok": mqc_raw["true_peak_ok"],
                "audio_qc_status": mqc_raw["audio_qc_status"],
                "is_silence": mqc_raw["is_silence"],
                "color_bt709_ok": mqc_raw["color_bt709_ok"],
                "overlay_stills_checked": len(overlay_windows),
                "overlay_stills_passed": len(overlay_windows),
                "warnings": [*mqc_raw["warnings"], *completeness_warnings],
            }
            final_video_meta = {
                "rel_path": _rel_posix(final_video_path, ctx.polish_dir),
                "sha256": final_video_sha,
                "duration_ms": vinfo["duration_ms"],
                "width": vinfo["width"],
                "height": vinfo["height"],
                "fps": vinfo["fps"],
                "bitrate_kbps": vinfo["bitrate_kbps"],
                "file_size_bytes": vinfo["file_size_bytes"],
                "codec": vinfo["codec"],
                "color_space": vinfo["color_space"],
                "measured_lufs": mqc_raw["measured_lufs"],
                "measured_true_peak_dbtp": mqc_raw["measured_true_peak_dbtp"],
            }
            if replaced_final_video and manifest_invalidated_before_replace:
                _sync_transitional_manifest_after_video_replace(
                    target_manifest_path,
                    final_video_meta=final_video_meta,
                    machine_qc=machine_qc,
                    delivery_checklist=delivery_checklist,
                )
        else:
            machine_qc = {
                "status": "fail" if late_title else "pending",
                "checked_at": _utc_now_iso(),
                "decode_ok": False,
                "audio_lufs_ok": False,
                "true_peak_ok": False,
                "color_bt709_ok": False,
                "overlay_stills_checked": 0,
                "overlay_stills_passed": 0,
                "warnings": ["dry_run 模式未执行实际编码", *completeness_warnings],
            }
            final_video_sha = ""
            final_video_meta = {
                "rel_path": None,
                "dry_run": True,
                "sha256": "",
                "duration_ms": eff_ctx.duration_ms,
                "width": target_w,
                "height": target_h,
                "fps": eff_ctx.fps,
                "bitrate_kbps": 0,
                "file_size_bytes": 0,
                "codec": "h264",
                "color_space": "bt709",
                "measured_lufs": None,
                "measured_true_peak_dbtp": None,
            }

        # 阶段 6：封面引擎调度（可选，预演跳过；严格对齐 plugins/cover_engine/worker.py 顶层 action="full" + cover_spec 契约）
        t0 = time.monotonic()
        covers_out: list[dict[str, Any]] = []
        if not skip_cover and not dry_run and not is_preview and (self.plugin_runner.repo_root / "plugins" / "cover_engine").is_dir():
            cov_out = active_work_dir / "cover_engine_result.json"
            cover_work_dir = active_work_dir / "cover_frames"
            cover_out_dir = ctx.polish_dir / "covers"
            cover_selection = load_cover_selection(ctx.project_dir)
            cover_spec = _build_cover_spec_from_copy(
                compiled_spec.get("cover") if isinstance(compiled_spec.get("cover"), Mapping) else None,
                compiled_spec=compiled_spec if isinstance(compiled_spec, Mapping) else {},
                theme=eff_ctx.theme,
                brand_profile=brand_profile,
                project_id=eff_ctx.project_id,
                cover_selection=cover_selection,
                template_override=cover_template,
            )
            want_first_frame = (
                bool(cover_first_frame)
                if cover_first_frame is not None
                else bool(cover_spec.get("embed_first_frame", False))
            )
            render_aspects = resolve_cover_aspects(
                aspect_key,
                embed_first_frame=want_first_frame,
                explicit_aspects=cover_aspects,
            )
            cov_res = self._try_run_plugin(
                "cover_engine",
                [],
                input_payload={
                    "action": "full",
                    # 封面抽帧强制使用无字幕/无毛玻璃/无章节条的干净底片 edited.mp4，杜绝叠字重影封面
                    "video_path": str(eff_ctx.video_path),
                    "cuts_ms": list(eff_ctx.cuts_ms),
                    "work_dir": str(cover_work_dir),
                    "out_dir": str(cover_out_dir),
                    "cover_spec": cover_spec,
                    "brand_profile": brand_profile,
                    "aspects": render_aspects,
                },
                output_path=cov_out,
            )
            preferred_code = "916" if effective_is_portrait else "169"
            if cov_res is not None and cov_res.ok and isinstance(cov_res.output_data, Mapping):
                cdata = cov_res.output_data.get("data") if isinstance(cov_res.output_data.get("data"), Mapping) else cov_res.output_data
                raw_covers = cdata.get("covers")
                if isinstance(raw_covers, Mapping):
                    aspect_label_map = {
                        "34": "3:4",
                        "916": "9:16",
                        "43": "4:3",
                        "169": "16:9",
                        "3:4": "3:4",
                        "9:16": "9:16",
                        "4:3": "4:3",
                        "16:9": "16:9",
                    }
                    for aspect_code, item in raw_covers.items():
                        if isinstance(item, Mapping):
                            entry = dict(item)
                            code_str = str(aspect_code)
                            entry["aspect_code"] = code_str
                            entry["aspect"] = aspect_label_map.get(code_str, code_str)
                            if entry.get("cover_path"):
                                cov_rel = _rel_posix(Path(str(entry["cover_path"])), ctx.polish_dir)
                                entry["rel_path"] = cov_rel
                                entry["image_rel_path"] = cov_rel
                            if entry.get("thumb_path"):
                                entry["thumb_rel_path"] = _rel_posix(Path(str(entry["thumb_path"])), ctx.polish_dir)
                            covers_out.append(entry)
                elif isinstance(raw_covers, Sequence) and not isinstance(raw_covers, (str, bytes)):
                    for item in raw_covers:
                        if isinstance(item, Mapping):
                            covers_out.append(dict(item))
                cache_misses.append("covers")

                # 可选将定版封面压入成片第 1 帧：严守同方向匹配母版（9:16 仅认 cover_916.png，16:9 仅认 cover_169.png），绝不混图
                if want_first_frame:
                    lead_cover = next(
                        (
                            Path(str(c["cover_path"]))
                            for c in covers_out
                            if str(c.get("aspect_code")) == preferred_code and c.get("cover_path")
                        ),
                        None,
                    )
                    if lead_cover is None or not lead_cover.is_file() or not final_video_path.is_file():
                        delivery_checklist["cover_first_frame_ok"] = False
                        miss_msg = (
                            f"已开启首帧封面压制，但缺少同方向匹配母版 cover_{preferred_code}.png（绝不混用异向封面），已跳过首帧压制"
                        )
                        warnings.append(miss_msg)
                        completeness_warnings.append(miss_msg)
                        machine_qc["warnings"] = [*machine_qc.get("warnings", ()), miss_msg]
                    else:
                        lead_cover_sha = file_sha256(lead_cover)
                        cached_comp_meta = self._get_stage_cache_meta(state, composite_stage)
                        if (
                            "final_composite" in cache_hits
                            and cached_comp_meta.get("cover_first_frame_sha256") == lead_cover_sha
                        ):
                            final_video_meta["cover_first_frame_embedded"] = True
                            final_video_meta["cover_first_frame_rel_path"] = _rel_posix(lead_cover, ctx.polish_dir)
                            delivery_checklist["cover_first_frame_ok"] = True
                        else:
                            try:
                                prepend_cover_first_frame(
                                    final_video_path,
                                    lead_cover,
                                    duration_s=0.10,
                                    encoder=encoder,
                                    ffmpeg_bin=self.ffmpeg_bin,
                                )
                                mqc_ff = run_machine_qc(
                                    final_video_path,
                                    expected_size=(target_w, target_h),
                                    target_lufs=resolved_target_lufs,
                                    max_true_peak_dbtp=resolved_true_peak_dbtp,
                                    ffmpeg_bin=self.ffmpeg_bin,
                                    ffprobe_bin=self.ffprobe_bin,
                                )
                                vinfo_ff = mqc_ff["video_info"]
                                final_video_sha = file_sha256(final_video_path)
                                machine_qc = {
                                    "status": "fail" if (late_title or subtitles_burn_failed) else mqc_ff["status"],
                                    "checked_at": mqc_ff["checked_at"],
                                    "decode_ok": mqc_ff["decode_ok"],
                                    "audio_lufs_ok": mqc_ff["audio_lufs_ok"],
                                    "true_peak_ok": mqc_ff["true_peak_ok"],
                                    "audio_qc_status": mqc_ff["audio_qc_status"],
                                    "is_silence": mqc_ff["is_silence"],
                                    "color_bt709_ok": mqc_ff["color_bt709_ok"],
                                    "overlay_stills_checked": len(overlay_windows),
                                    "overlay_stills_passed": len(overlay_windows),
                                    "warnings": [*mqc_ff["warnings"], *completeness_warnings],
                                }
                                final_video_meta = {
                                    "rel_path": _rel_posix(final_video_path, ctx.polish_dir),
                                    "sha256": final_video_sha,
                                    "duration_ms": vinfo_ff["duration_ms"],
                                    "width": vinfo_ff["width"],
                                    "height": vinfo_ff["height"],
                                    "fps": vinfo_ff["fps"],
                                    "bitrate_kbps": vinfo_ff["bitrate_kbps"],
                                    "file_size_bytes": vinfo_ff["file_size_bytes"],
                                    "codec": vinfo_ff["codec"],
                                    "color_space": vinfo_ff["color_space"],
                                    "measured_lufs": mqc_ff["measured_lufs"],
                                    "measured_true_peak_dbtp": mqc_ff["measured_true_peak_dbtp"],
                                    "cover_first_frame_embedded": True,
                                    "cover_first_frame_rel_path": _rel_posix(lead_cover, ctx.polish_dir),
                                }
                                ff_meta = {
                                    "cover_first_frame_sha256": lead_cover_sha,
                                    "cover_first_frame_rel_path": _rel_posix(lead_cover, ctx.polish_dir),
                                }
                                # 仅刷新 composite_stage 缓存（不覆写 video_stage，防止后续仅换音频走 -c:v copy 时出现 100ms 音画错位）
                                self._record_stage_cache(state, composite_stage, render_sig, [final_video_path], meta=ff_meta)
                                self._save_state(ctx.polish_dir, state)
                                delivery_checklist["cover_first_frame_ok"] = bool(mqc_ff.get("decode_ok", False))
                            except Exception as exc:  # noqa: BLE001
                                delivery_checklist["cover_first_frame_ok"] = False
                                ff_err_msg = f"封面压入视频第 1 帧失败（保留原成片）: {exc}"
                                warnings.append(ff_err_msg)
                                completeness_warnings.append(ff_err_msg)
                                machine_qc["warnings"] = [*machine_qc.get("warnings", ()), ff_err_msg]
            else:
                cov_err = (
                    (cov_res.error or {}).get("message")
                    if cov_res is not None and isinstance(cov_res.error, Mapping)
                    else "封面引擎执行失败"
                )
                warnings.append(f"cover_engine 未能生成封面 ({cov_err})")
                if want_first_frame:
                    delivery_checklist["cover_first_frame_ok"] = False
                    miss_msg = f"已开启首帧封面压制，但封面引擎未产出匹配母版 cover_{preferred_code}.png ({cov_err})"
                    warnings.append(miss_msg)
                    completeness_warnings.append(miss_msg)
                    machine_qc["warnings"] = [*machine_qc.get("warnings", ()), miss_msg]
        stage_timings["covers"] = int((time.monotonic() - t0) * 1000)

        # 阶段 7：NLE 工程导出（P1-12 预演强制使用 eff_ctx 与独立 preview/nle 目录；P1-16 关乐时绝不传品牌回退 BGM）
        t0 = time.monotonic()
        nle_exports: list[dict[str, Any]] = []
        if export_nle_formats and not dry_run:
            nle_res = self.export_nle(
                eff_ctx if is_preview else ctx,
                formats=export_nle_formats,
                camera_plan=camera_plan,
                broll_plan=eff_broll_plan,
                overlay_spec=overlay_spec,
                sfx_plan=sfx_plan_v2,
                bgm_path=sidecars.get("bgm_path") if resolved_bgm_segments else None,
                out_dir=(active_work_dir / "nle") if is_preview else None,
                work_dir=active_work_dir,
            )
            nle_exports = nle_res.get("exports", [])
        stage_timings["nle_export"] = int((time.monotonic() - t0) * 1000)

        # 透传上游 semantic_review，绝不篡改；human_review 铁律永远 pending
        upstream_sem = (
            dict(ctx.upstream_qc.get("semantic_review") or {})
            if isinstance(ctx.upstream_qc.get("semantic_review"), Mapping)
            else {}
        )
        semantic_review = {
            "status": str(upstream_sem.get("status") or "skipped"),
            "checked_at": upstream_sem.get("checked_at"),
            "issues_found": int(upstream_sem.get("issues_found", 0) or 0),
            "inherited_from_handoff": ctx.mode == "from_handoff",
        }
        copy_confirmation = {
            "status": str(copy_check["status"]),
            "copy_sheet_rel_path": _rel_posix(sheet_path, ctx.polish_dir) if sheet_path.is_file() else None,
            "copy_sheet_sha256": copy_check.get("copy_sheet_sha256"),
            "visibility_firewall_pass": bool(copy_check.get("visibility_firewall_pass", True)),
            "cold_reader_pass": bool(copy_check.get("cold_reader_pass", True)),
            "confirmed_at": copy_check.get("confirmed_at"),
        }
        human_review = {
            "status": "pending",
            "board_html_rel_path": None,
            "reviewed_at": None,
            "reviewer": None,
            "decision_json_rel_path": None,
            "notes": "",
        }

        # 阶段 9：生成 Gate 3 离线看板（预演隔离至 preview/review，绝不覆盖正式看板）
        t0 = time.monotonic()
        review_board_meta: dict[str, Any] | None = None
        if not skip_review_board and not dry_run:
            dashboard_cover_paths: dict[str, str] = {}
            dash_aspect_map = {
                "3:4": "3x4",
                "34": "3x4",
                "4:3": "4x3",
                "43": "4x3",
                "16:9": "16x9",
                "169": "16x9",
                "9:16": "9x16",
                "916": "9x16",
            }
            for cov in covers_out:
                if not isinstance(cov, Mapping):
                    continue
                dk = dash_aspect_map.get(str(cov.get("aspect") or cov.get("aspect_code") or ""))
                cpath_raw = cov.get("cover_path")
                if dk and isinstance(cpath_raw, str) and Path(cpath_raw).is_file():
                    dashboard_cover_paths[dk] = cpath_raw
            board_res = build_review_dashboard(
                [
                    {
                        "clip_id": ctx.cut_name,
                        "project_id": ctx.project_id,
                        "cut_name": ctx.cut_name,
                        "theme": str(ctx.theme.get("title") or "默认主题"),
                        "title": str(compiled_spec.get("title") or ctx.theme.get("title") or ctx.cut_name),
                        "duration_ms": final_video_meta["duration_ms"],
                        "framing_tier": camera_plan["tier"],
                        "aspect_ratio": aspect_key,
                        "video_path": str(final_video_path) if final_video_path.is_file() else None,
                        "srt_path": str(ctx.srt_path) if ctx.srt_path else None,
                        "cover_paths": dashboard_cover_paths,
                        "final_video_sha256": final_video_sha,
                        "chapters": eff_chapters,
                        "segments": eff_ctx.segments,
                        "highlight_keywords": eff_highlight_keywords,
                        "quotes": ctx.quotes,
                        "camera_plan": camera_plan,
                        "broll_plan": eff_broll_plan,
                        "qc": {
                            "machine_qc": machine_qc,
                            "semantic_review": semantic_review,
                            "copy_confirmation": copy_confirmation,
                            "human_review": human_review,
                        },
                    }
                ],
                (active_work_dir / "review") if is_preview else (ctx.polish_dir / "review"),
                batch_title=f"{ctx.project_id} · Gate 3 验收看板",
                extract_frames=False,
                generate_previews=False,
                ffmpeg_bin=self.ffmpeg_bin,
            )
            board_rel = _rel_posix(Path(board_res["index_html"]), ctx.polish_dir)
            human_review["board_html_rel_path"] = board_rel
            review_board_meta = {
                "html_rel_path": board_rel,
                "sha256": board_res["index_sha256"],
                "preview_video_rel_path": None,
                "keyframe_thumbs": [],
                "clip_count": 1,
            }
        stage_timings["review_board"] = int((time.monotonic() - t0) * 1000)
        stage_timings["total"] = int((time.monotonic() - t_total_start) * 1000)

        now_iso = _utc_now_iso()
        manifest: dict[str, Any] = {
            "schema_version": SCHEMA_POLISH_MANIFEST,
            "created_at": now_iso,
            "updated_at": now_iso,
            "project_id": ctx.project_id,
            "cut_name": ctx.cut_name,
            "mode": ctx.mode,
            "inputs": {
                "handoff_rel_path": _rel_posix(ctx.handoff_path, ctx.polish_dir) if ctx.handoff_path else None,
                "handoff_sha256": ctx.handoff_sha256,
                "edited_video_sha256": eff_ctx.video_sha256,
                "brand_id": brand_profile.get("brand_id"),
                "brand_profile_sha256": brand_slice_hash(brand_profile, "all"),
                "scene": style_bundle["scene"],
                "style_pack": style_bundle["pack_id"],
                "effective_plan_sha256": effective_plan["plan_sha256"],
                "style_state_rel_path": (
                    _rel_posix(sidecars["style_state_path"], ctx.polish_dir)
                    if sidecars.get("style_state_path")
                    else None
                ),
                "copy_sheet_rel_path": copy_confirmation["copy_sheet_rel_path"],
                "copy_sheet_sha256": copy_confirmation["copy_sheet_sha256"],
                "camera_plan_rel_path": _rel_posix(resolved_cam_path, ctx.polish_dir) if resolved_cam_path else None,
                "camera_plan_sha256": file_sha256(resolved_cam_path) if resolved_cam_path and resolved_cam_path.is_file() else None,
                "overlay_spec_rel_path": (
                    _rel_posix(overlay_spec_path_resolved, ctx.polish_dir)
                    if overlay_spec_path_resolved is not None and overlay_spec_path_resolved.is_file()
                    else None
                ),
                "overlay_spec_sha256": (
                    file_sha256(overlay_spec_path_resolved)
                    if overlay_spec_path_resolved is not None and overlay_spec_path_resolved.is_file()
                    else None
                ),
                "broll_plan_rel_path": (
                    _rel_posix(sidecars["broll_plan_path"], ctx.polish_dir) if sidecars.get("broll_plan_path") else None
                ),
                "broll_plan_sha256": (
                    file_sha256(sidecars["broll_plan_path"]) if sidecars.get("broll_plan_path") else None
                ),
                "sfx_plan_rel_path": _rel_posix(sfx_plan_path_resolved, ctx.polish_dir) if sfx_plan_path_resolved else None,
                "sfx_plan_sha256": file_sha256(sfx_plan_path_resolved) if sfx_plan_path_resolved and sfx_plan_path_resolved.is_file() else None,
            },
            "pipeline_config": {
                "aspect_ratio": aspect_key,
                "scene": style_bundle["scene"],
                "style_pack": style_bundle["pack_id"],
                "effective_plan_sha256": effective_plan["plan_sha256"],
                "track_a_enabled": bool(backdrop_png or ass_path),
                "track_b_enabled": bool(overlay_windows or (dry_run and bool(frosted_regions))),
                "overlay_backend": overlay_backend_used,
                "frosted_region_count": int(fg["frosted_regions_applied"]),
                "subtitle_polish_enabled": bool(sub_polish is not None),
                "subtitle_polish_stats": dict(sub_polish["stats"]) if sub_polish is not None else None,
                "tail_pad_s": fg["tail_pad_s"],
                "tail_fade_out_s": fg["tail_fade_out_s"],
                "framing_tier": camera_plan["tier"],
                "jump_cut_zoom": fg["jump_cut_applied"],
                "single_pass_encode": True,
                "audio_only_remux_used": audio_only_remux_used,
                "audio_mix_engine": audio_mix_meta["engine"],
                "gain_mode": audio_mix_meta["gain_mode"],
                "scrim_enabled": bool(visual_receipt.get("scrim_enabled", False)),
                "progress_bar_enabled": bool(visual_receipt.get("progress_bar_enabled", False)),
                "progress_bar_appear_section": str(
                    visual_receipt.get("progress_bar_appear_section") or resolved_progress_bar_appear_section
                ),
                "title_appear_section": str(visual_receipt.get("title_appear_section") or "opening"),
                "title_enable_from_ms": visual_receipt.get("title_enable_from_ms"),
                "title_disable_from_ms": visual_receipt.get("title_disable_from_ms"),
                "static_title_plate_suppressed": bool(visual_receipt.get("static_title_plate_suppressed", False)),
                "subtitle_backdrop": str(visual_receipt.get("subtitle_backdrop") or "none"),
                "broll_placement": resolved_broll_placement,
                "broll_letterbox_y_bottom": resolved_broll_y_bottom,
                "preview_window_sec": float(preview_window) if preview_window is not None else None,
                "hw_encoder": selected_encoder,
                "color_space": "bt709",
                "faststart": True,
            },
            "outputs": {
                "final_video": final_video_meta,
                "subtitles": {
                    "ass_rel_path": _rel_posix(ass_path, ctx.polish_dir) if ass_path else None,
                    "srt_rel_path": _rel_posix(ctx.srt_path, ctx.polish_dir) if ctx.srt_path else None,
                    "polished_srt_rel_path": _rel_posix(sub_polish["srt_path"], ctx.polish_dir) if sub_polish is not None else None,
                    "polish_diff_rel_path": _rel_posix(sub_polish["diff_json_path"], ctx.polish_dir) if sub_polish is not None else None,
                },
                "backdrop_png": (
                    {
                        "rel_path": _rel_posix(backdrop_png, ctx.polish_dir),
                        "sha256": file_sha256(backdrop_png),
                    }
                    if backdrop_png
                    else None
                ),
                "master_audio": (
                    {
                        "rel_path": _rel_posix(master_audio_path, ctx.polish_dir),
                        "sha256": file_sha256(master_audio_path),
                        "gain_mode": audio_mix_meta["gain_mode"],
                        "measured_lufs": audio_mix_meta["measured_lufs"],
                        "measured_tp_dbtp": audio_mix_meta["measured_tp_dbtp"],
                    }
                    if master_audio_path is not None and master_audio_path.is_file()
                    else None
                ),
                "covers": covers_out,
                "review_board": review_board_meta,
                "nle_exports": nle_exports,
                "filter_complex_rel_path": _rel_posix(filter_script_path, ctx.polish_dir),
            },
            "execution": {
                "stage_timings_ms": stage_timings,
                "cache_hits": cache_hits,
                "cache_misses": cache_misses,
            },
            "qc": {
                "machine_qc": machine_qc,
                "semantic_review": semantic_review,
                "copy_confirmation": copy_confirmation,
                "human_review": human_review,
                "delivery_checklist": delivery_checklist,
            },
        }

        manifest_errors = validate_contract(manifest, SCHEMA_POLISH_MANIFEST)
        if manifest_errors:
            raise PolishError(f"polish_manifest.json 契约校验失败: {'; '.join(manifest_errors)}")

        manifest_filename = "polish_manifest_preview.json" if is_preview else "polish_manifest.json"
        manifest_path = atomic_write_json(ctx.polish_dir / manifest_filename, manifest)
        return {
            "ok": True,
            "manifest_path": str(manifest_path),
            "manifest": manifest,
            "effective_plan": effective_plan,
            "visual_receipt": visual_receipt,
            "audio_mix": audio_mix_meta,
            "preview_window": preview_info,
            "filter_complex_path": str(filter_script_path),
            "filter_summary": fg,
            "ffmpeg_command": ffmpeg_cmd,
            "skipped_sidecars": dict(sidecars["skipped_reasons"]),
            "warnings": warnings,
        }

    def export_nle(
        self,
        ctx: PolishInputContext,
        *,
        formats: Sequence[str] = ("fcpxml", "otio", "jianying"),
        camera_plan: Mapping[str, Any] | None = None,
        broll_plan: Mapping[str, Any] | None = None,
        overlay_spec: Mapping[str, Any] | None = None,
        sfx_plan: Mapping[str, Any] | None = None,
        bgm_path: Path | None = None,
        out_dir: str | Path | None = None,
        work_dir: str | Path | None = None,
        copy_media: bool = False,
        jianying_drafts_dir: str | Path | None = None,
    ) -> dict[str, Any]:
        """通过 `plugin_runner` 调度 `plugins/nle_export/` 导出可编辑 NLE 工程包。"""

        nle_dir = Path(out_dir).expanduser().resolve() if out_dir else (ctx.polish_dir / "nle")
        nle_dir.mkdir(parents=True, exist_ok=True)
        nle_work_dir = Path(work_dir).expanduser().resolve() if work_dir else (ctx.polish_dir / "work")
        out_json = nle_work_dir / "nle_export_result.json"
        out_json.parent.mkdir(parents=True, exist_ok=True)

        x_mc = ctx.handoff.get("x_multicam") if isinstance(ctx.handoff, Mapping) else None
        is_sanitized_multicam = isinstance(x_mc, Mapping) and str(x_mc.get("package_mode") or "").lower() == "sanitized"
        nle_source_path = str(ctx.video_path) if is_sanitized_multicam else str(ctx.source_video_path or ctx.video_path)
        nle_source_spans = [] if is_sanitized_multicam else ctx.source_spans

        req_payload = {
            "schema_version": "talkcut.plugin_req/v1",
            "action": "export",
            "params": {
                "project_id": ctx.project_id,
                "cut_name": ctx.cut_name,
                "project_dir": str(ctx.project_dir),
                "out_dir": str(nle_dir),
                "formats": list(formats),
                "copy_media": bool(copy_media),
                "jianying_drafts_dir": str(jianying_drafts_dir) if jianying_drafts_dir else None,
                "handoff": {
                    "project_id": ctx.project_id,
                    "cut_name": ctx.cut_name,
                    "source": {
                        "path": nle_source_path,
                        "width": ctx.width,
                        "height": ctx.height,
                        "fps": ctx.fps,
                        "duration_ms": ctx.duration_ms,
                    },
                    "edited": {
                        "video_path": str(ctx.video_path),
                        "srt_path": str(ctx.srt_path) if ctx.srt_path else None,
                        "width": ctx.width,
                        "height": ctx.height,
                        "fps": ctx.fps,
                        "duration_ms": ctx.duration_ms,
                    },
                    "source_spans": nle_source_spans,
                    "segments": ctx.segments,
                    "chapters": ctx.chapters,
                    "quotes": ctx.quotes,
                    "cuts": ctx.cuts,
                    "cuts_ms": ctx.cuts_ms,
                },
                "camera_plan": camera_plan,
                "broll_plan": broll_plan,
                "overlay_spec": overlay_spec,
                "sfx_plan": sfx_plan,
                "bgm_path": str(bgm_path) if bgm_path else None,
            },
        }
        res = self._try_run_plugin(
            "nle_export",
            ["--action", "export"],
            input_payload=req_payload,
            output_path=out_json,
            timeout_sec=300,
        )
        if res is None or not res.ok:
            msg = (res.error or {}).get("message") if res and isinstance(res.error, Mapping) else "nle_export 插件执行失败"
            raise PolishError(f"NLE 工程导出失败: {msg}")

        data = res.output_data.get("data") if isinstance(res.output_data, Mapping) and isinstance(res.output_data.get("data"), Mapping) else (res.output_data or {})
        return dict(data)


__all__ = [
    "PolishError",
    "PolishInputContext",
    "PolishOrchestrator",
    "build_single_pass_filtergraph",
    "compute_bgm_confirm_sha256",
    "discover_sidecars",
    "load_polish_input_context",
    "parse_and_validate_srt",
    "prepend_cover_first_frame",
    "probe_media_info",
    "resolve_cover_aspects",
    "run_machine_qc",
    "snap_camera_plan_cuts_to_frames",
    "stabilize_camera_plan_tripod_lock",
]
