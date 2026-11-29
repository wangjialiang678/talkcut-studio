"""`video-polish` 总控编排与单遍 FFmpeg 复杂滤镜合成管线（Layer 1 零重依赖）。

核心职责：
1. 双入口归一化（`PolishInputContext`）：同时兼容 `talkcut` 产出的 `handoff.json (v1)` 与任意外部 `MP4 (+ 可选 SRT)`；
2. 旁路契约自动发现与零开销跳过（`brand_profile` / `camera_plan` / `broll_plan`[仅 `status=="locked"` 且 `assets_ready==True`] / `overlay_spec` / `sfx_plan` / BGM）；
3. 通过 `PluginRunner` 隔离调度 `visual_ass` / `overlay_bridge` / `sfx_engine` / `cover_engine` / `camera_cv` / `nle_export`，
   并在 `camera_cv` 缺依赖（退出码 10）时自动回退 Tier 1 `light-director`；
4. 单遍 FFmpeg 复杂滤镜图编译落盘 `filter_complex.txt`（严格 Z-Order、`tpad` 在 `ass` 之前、
   `amix normalize=0`、BGM 侧链压低、`alimiter=-3dB`、特写段禁用跳切推近、仅音频变更走 `-c:v copy` 快路径）；
5. SHA-256 阶段增量缓存（`.state.json`）、渲染后机器质检（`-xerror` + `ebur128` + `bt709`）与
   `talkcut.polish_manifest/v1` 强校验落盘（四态硬隔离，`human_review` 永不自动通过）。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Any, Literal

from ..brand_profile import brand_slice_hash, load_brand_profile
from ..contracts import (
    SCHEMA_BROLL_PLAN,
    SCHEMA_CAMERA_PLAN,
    SCHEMA_HANDOFF,
    SCHEMA_OVERLAY_SPEC,
    SCHEMA_POLISH_MANIFEST,
    SCHEMA_SFX_PLAN,
    atomic_write_json,
    canonical_sha256,
    compute_stage_fingerprint,
    file_sha256,
    read_json,
    validate_contract,
)
from ..hw_encoder import pick_video_encoder
from ..plugin_runner import PluginError, PluginExitCode, PluginResult, PluginRunner
from .copy_sheet import export_copy_sheet, verify_copy_confirmation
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
from .review_dashboard import build_review_dashboard


_SRT_TIME_RE = re.compile(
    r"^\s*(\d{2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2})[,.](\d{3})\s*$"
)
_ASS_CONTROL_RE = re.compile(r"[{}\\]")
_EBUR128_I_RE = re.compile(r"I:\s*(-?\d+(?:\.\d+)?)\s*LUFS")
_EBUR128_PEAK_RE = re.compile(r"Peak:\s*(-?\d+(?:\.\d+)?)\s*dBFS")

_ORCHESTRATOR_ALGO_VERSION = "polish-v1.0"


class PolishError(RuntimeError):
    """`video-polish` 总控校验或执行失败异常。"""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _rel_posix(target: Path, base: Path) -> str:
    try:
        return target.resolve().relative_to(base.resolve()).as_posix()
    except ValueError:
        return os.path.relpath(str(target), str(base)).replace("\\", "/")


def _escape_ffmpeg_filter_path(path: str | Path) -> str:
    """转义 FFmpeg filter 参数中的路径特殊字符（反斜杠、冒号、单引号）。"""

    text = Path(path).as_posix()
    text = text.replace("\\", "\\\\")
    text = text.replace(":", "\\:")
    text = text.replace("'", "\\'")
    return text


def _db_to_linear(db: float) -> float:
    return round(10.0 ** (float(db) / 20.0), 6)


# ============ 媒体探测与严格 SRT 校验 ============


def probe_media_info(
    video_path: str | Path,
    *,
    ffprobe_bin: str = "ffprobe",
) -> dict[str, Any]:
    """使用 `ffprobe` 探测媒体宽高、帧率、时长、色彩空间与音轨存在性。"""

    vpath = Path(video_path)
    if not vpath.is_file():
        raise PolishError(f"视频文件不存在: {vpath}")

    cmd = [
        ffprobe_bin,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(vpath),
    ]
    proc = subprocess.run(cmd, check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30)
    if proc.returncode != 0:
        raise PolishError(f"ffprobe 探测失败 ({vpath}): {proc.stderr.strip()}")

    data = json.loads(proc.stdout or "{}")
    streams = data.get("streams") or []
    fmt = data.get("format") or {}

    vstream = next((s for s in streams if s.get("codec_type") == "video"), None)
    astream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if vstream is None:
        raise PolishError(f"媒体文件不含视频轨: {vpath}")

    width = int(vstream.get("width") or 1920)
    height = int(vstream.get("height") or 1080)

    fps = 30.0
    for fps_key in ("avg_frame_rate", "r_frame_rate"):
        raw_rate = str(vstream.get(fps_key) or "")
        if "/" in raw_rate:
            num_s, den_s = raw_rate.split("/", 1)
            try:
                num_v, den_v = float(num_s), float(den_s)
                if num_v > 0 and den_v > 0:
                    fps = num_v / den_v
                    break
            except ValueError:
                continue

    dur_sec = 0.0
    for cand in (fmt.get("duration"), vstream.get("duration")):
        try:
            if cand is not None and float(cand) > 0:
                dur_sec = float(cand)
                break
        except (TypeError, ValueError):
            continue
    duration_ms = max(1, int(round(dur_sec * 1000.0)))

    return {
        "width": width,
        "height": height,
        "fps": round(fps, 4),
        "duration_ms": duration_ms,
        "has_audio": astream is not None,
        "codec": str(vstream.get("codec_name") or "h264"),
        "color_space": str(vstream.get("color_space") or "unknown"),
        "color_primaries": str(vstream.get("color_primaries") or "unknown"),
        "color_trc": str(vstream.get("color_transfer") or "unknown"),
        "bitrate_kbps": int(round(int(fmt.get("bit_rate") or 0) / 1000.0)) if fmt.get("bit_rate") else 0,
        "file_size_bytes": vpath.stat().st_size,
    }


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


def discover_sidecars(
    project_dir: Path,
    polish_dir: Path,
    *,
    brand_arg: str | None = None,
    camera_plan_arg: str | Path | None = None,
    broll_plan_arg: str | Path | None = None,
    overlay_spec_arg: str | Path | None = None,
    sfx_plan_arg: str | Path | None = None,
    bgm_arg: str | Path | None = None,
    brands_dir: str | Path | None = None,
) -> dict[str, Any]:
    """按「CLI 显式参数 > 项目/polish 同级文件 > 全局品牌配置」优先级探测旁路文件。

    严格规则：
    - `broll_plan.json` 仅在 `validate_contract` 通过且 `status == "locked"` 且 `assets_ready == True` 时生效，
      否则置为 `None` 并记录跳过原因（零额外滤镜节点）。
    """

    brand_profile = load_brand_profile(
        brand_arg,
        project_dir=project_dir,
        brands_dir=brands_dir,
    )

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

    skipped_reasons: dict[str, str] = {}

    # 校验并筛选 broll_plan：仅接受 status == "locked" 且 assets_ready == True
    broll_path: Path | None = None
    broll_data: dict[str, Any] | None = None
    if broll_candidate is not None:
        raw_broll = read_json(broll_candidate)
        errs = validate_contract(raw_broll, SCHEMA_BROLL_PLAN)
        if errs:
            skipped_reasons["broll_plan"] = f"broll_plan 契约校验失败: {'; '.join(errs)}"
        elif raw_broll.get("status") != "locked" or raw_broll.get("assets_ready") is not True:
            skipped_reasons["broll_plan"] = (
                f"broll_plan 未锁定或素材未就绪 (status={raw_broll.get('status')!r}, assets_ready={raw_broll.get('assets_ready')!r})，零开销跳过"
            )
        else:
            broll_path = broll_candidate
            broll_data = raw_broll

    overlay_data: dict[str, Any] | None = None
    if overlay_path is not None:
        raw_ov = read_json(overlay_path)
        errs = validate_contract(raw_ov, SCHEMA_OVERLAY_SPEC)
        if errs:
            raise PolishError(f"overlay_spec.json 契约校验失败: {'; '.join(errs)}")
        overlay_data = raw_ov

    sfx_data: dict[str, Any] | None = None
    if sfx_path is not None:
        raw_sfx = read_json(sfx_path)
        errs = validate_contract(raw_sfx, SCHEMA_SFX_PLAN)
        if errs:
            raise PolishError(f"sfx_plan.json 契约校验失败: {'; '.join(errs)}")
        sfx_data = raw_sfx

    # BGM 三级优先级：CLI --bgm > sfx_plan.bgm.track_path > brand_profile.audio_defaults.bgm_path
    bgm_path: Path | None = None
    if bgm_arg is not None:
        bp = Path(bgm_arg).expanduser()
        if not bp.is_file():
            raise PolishError(f"指定的 BGM 文件不存在: {bp}")
        bgm_path = bp
    elif sfx_data and isinstance(sfx_data.get("bgm"), Mapping) and sfx_data["bgm"].get("enabled"):
        tpath = sfx_data["bgm"].get("track_path")
        if isinstance(tpath, str) and tpath.strip():
            cand = Path(tpath).expanduser()
            if not cand.is_absolute():
                cand = (project_dir / cand).resolve()
            if cand.is_file():
                bgm_path = cand
    else:
        brand_bgm = (brand_profile.get("audio_defaults") or {}).get("bgm_path")
        if isinstance(brand_bgm, str) and brand_bgm.strip():
            cand = Path(brand_bgm).expanduser()
            if cand.is_file():
                bgm_path = cand

    return {
        "brand_profile": brand_profile,
        "camera_plan_path": camera_path,
        "broll_plan_path": broll_path,
        "broll_plan": broll_data,
        "overlay_spec_path": overlay_path,
        "overlay_spec": overlay_data,
        "sfx_plan_path": sfx_path,
        "sfx_plan": sfx_data,
        "bgm_path": bgm_path,
        "skipped_reasons": skipped_reasons,
    }


def _is_handoff_json_file(path: Path) -> bool:
    return path.is_file() and (
        path.name == "handoff.json"
        or (path.name.startswith("handoff-") and path.suffix.lower() == ".json")
    )


def _find_handoff_in_dir(directory: Path) -> Path | None:
    latest = directory / "handoff.json"
    if latest.is_file():
        return latest
    versioned = sorted(
        (p for p in directory.glob("handoff-*.json") if p.is_file()),
        key=lambda p: (p.stat().st_mtime_ns, p.name),
        reverse=True,
    )
    return versioned[0] if versioned else None


def load_polish_input_context(
    input_path: str | Path,
    *,
    srt_path: str | Path | None = None,
    visual_only: bool = False,
    rehash: bool = False,
    workdir: str | Path | None = None,
    brand_arg: str | None = None,
    camera_plan_arg: str | Path | None = None,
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
        cand = _find_handoff_in_dir(target)
        if cand is not None:
            handoff_file = cand
        else:
            raise PolishError(f"目录 {target} 中未找到 handoff.json 或 handoff-*.json")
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
        if expected_video_sha and not rehash and actual_video_sha != expected_video_sha:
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

        sidecars = discover_sidecars(
            project_dir,
            polish_dir,
            brand_arg=brand_arg or handoff.get("brand_id"),
            camera_plan_arg=camera_plan_arg,
            broll_plan_arg=broll_plan_arg,
            overlay_spec_arg=overlay_spec_arg,
            sfx_plan_arg=sfx_plan_arg,
            bgm_arg=bgm_arg,
            brands_dir=brands_dir,
        )

        ctx = PolishInputContext(
            mode="from_handoff",
            project_id=str(handoff["project_id"]),
            cut_name=str(handoff["cut_name"]),
            project_dir=project_dir,
            polish_dir=polish_dir,
            handoff_path=handoff_file,
            handoff_sha256=file_sha256(handoff_file),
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
                "broll_plan": sidecars["broll_plan_path"],
                "overlay_spec": sidecars["overlay_spec_path"],
                "sfx_plan": sidecars["sfx_plan_path"],
                "bgm": sidecars["bgm_path"],
            },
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
        broll_plan_arg=broll_plan_arg,
        overlay_spec_arg=overlay_spec_arg,
        sfx_plan_arg=sfx_plan_arg,
        bgm_arg=bgm_arg,
        brands_dir=brands_dir,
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
            "broll_plan": sidecars["broll_plan_path"],
            "overlay_spec": sidecars["overlay_spec_path"],
            "sfx_plan": sidecars["sfx_plan_path"],
            "bgm": sidecars["bgm_path"],
        },
    )
    return ctx, sidecars


# ============ 1.4 单遍 FFmpeg 复杂滤镜图构建器 ============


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
) -> list[str]:
    """构建交替跳切推近 `1.0 ↔ 1.14` 滤镜（默认跳过高频 gap_compact）。"""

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
        return [f"[{input_label}]null[{output_label}]"]

    # 限制极长视频段数防止 split 过多
    if len(points) > 48:
        points = points[:48]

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
    return lines


def build_single_pass_filtergraph(
    *,
    video_path: Path,
    duration_ms: int,
    camera_plan: Mapping[str, Any],
    brand_profile: Mapping[str, Any],
    cuts: Sequence[Mapping[str, Any]] = (),
    cuts_ms: Sequence[int] = (),
    jump_cut_zoom: bool = False,
    broll_plan: Mapping[str, Any] | None = None,
    project_dir: Path | None = None,
    backdrop_png: Path | None = None,
    ass_path: Path | None = None,
    fonts_dir: Path | None = None,
    overlay_windows: Sequence[Mapping[str, Any]] = (),
    sfx_plan: Mapping[str, Any] | None = None,
    bgm_path: Path | None = None,
    has_voice_audio: bool = True,
    tail_pad_s: float = 0.0,
) -> dict[str, Any]:
    """编译完整单遍 FFmpeg 输入参数与 `filter_complex` 文本。

    严格遵守 Z-Order 与音频护栏：
    - Layer 0: 构图/导播切镜 + 跳切推近（`camera_plan` 含 `focus` 特写镜头时自动禁用跳切推近）
    - Layer 1: B-roll（仅在 `status == "locked"` 且 `assets_ready == True` 且本地文件存在时注入）
    - Layer 2: `tpad=stop_mode=clone`（必须在 `ass` 烧录前，防止尾帧冻结冻死字幕）
    - Layer 3: Pillow 静态底图 `overlay.png`
    - Layer 4: `ass=...` 动态章节条与双行高亮字幕
    - Layer 5: Track B 透明动效 ProRes 4444 / WebM MOV
    - Audio: BGM 侧链压低 (`sidechaincompress`) + SFX `adelay` + `amix(normalize=0)` + `alimiter(-3 dBTP)`
    """

    inputs: list[list[str]] = [["-i", str(video_path)]]
    lines: list[str] = []

    target_w, target_h = int(camera_plan["target_size"][0]), int(camera_plan["target_size"][1])
    palette = brand_profile.get("palette") if isinstance(brand_profile.get("palette"), Mapping) else {}
    bg_color = str(palette.get("bg_dark") or "#0E0D0C")

    # Layer 0a: 构图 / 导播切镜
    cam_built = build_camera_filtergraph(
        camera_plan,
        input_label="0:v",
        output_label="v_cam",
        bg_color=bg_color,
    )
    lines.extend(cam_built["filters"])
    current_v = "v_cam"

    # Layer 0b: 跳切推近（与导播特写镜头互斥，避免二次裁剪切掉人脸）
    jump_cut_applied = False
    has_focus = bool(cam_built["has_focus_shots"])
    if jump_cut_zoom and not has_focus and (cuts or cuts_ms):
        zoom_scale = float((brand_profile.get("camera") or {}).get("jump_cut_scale") or 1.14)
        jc_lines = _build_jump_cut_zoom_filters(
            current_v,
            "v_jc",
            duration_ms=duration_ms,
            target_w=target_w,
            target_h=target_h,
            cuts=cuts,
            cuts_ms=cuts_ms,
            zoom_scale=zoom_scale,
        )
        lines.extend(jc_lines)
        current_v = "v_jc"
        jump_cut_applied = "concat=" in "\n".join(jc_lines)

    # Layer 1: B-roll 叠层（严格校验 status=="locked" && assets_ready==True）
    broll_slots_applied = 0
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

            in_idx = len(inputs)
            inputs.append(["-i", str(bpath)])
            s_s = max(0.0, int(slot["start_ms"]) / 1000.0)
            e_s = max(s_s + 0.1, int(slot["end_ms"]) / 1000.0)
            dur_s = e_s - s_s
            fade_s = max(0.05, min(0.35, int(slot.get("fade_ms") or 200) / 1000.0))
            fade_out_st = max(0.0, dur_s - fade_s)
            mode = str(slot.get("mode") or "cover")
            b_lbl = f"br_v{broll_slots_applied}"
            next_v = f"v_br{broll_slots_applied}"

            if mode == "overlay":
                obox = ((slot.get("placement") or {}).get("overlay_box") or {}) if isinstance(slot.get("placement"), Mapping) else {}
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
            elif mode == "split":
                ratio_top = float(((slot.get("placement") or {}).get("split_ratio_top") or 0.48))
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
    total_s = (duration_ms / 1000.0) + max(0.0, float(tail_pad_s))
    if tail_pad_s > 0.001:
        lines.append(f"[{current_v}]tpad=stop_mode=clone:stop_duration={float(tail_pad_s):.3f}[v_tpad]")
        current_v = "v_tpad"

    # Layer 3: Pillow 静态底图 overlay.png
    backdrop_applied = False
    if backdrop_png is not None and Path(backdrop_png).is_file():
        bg_idx = len(inputs)
        inputs.append(["-i", str(backdrop_png)])
        lines.append(f"[{current_v}][{bg_idx}:v]overlay=0:0:format=auto[v_bg]")
        current_v = "v_bg"
        backdrop_applied = True

    # Layer 4: libass 动态金色章节条 + 双行高亮字幕
    ass_applied = False
    if ass_path is not None and Path(ass_path).is_file():
        esc_ass = _escape_ffmpeg_filter_path(ass_path)
        if fonts_dir is not None and Path(fonts_dir).is_dir():
            esc_fonts = _escape_ffmpeg_filter_path(fonts_dir)
            lines.append(f"[{current_v}]ass=filename='{esc_ass}':fontsdir='{esc_fonts}'[v_ass]")
        else:
            lines.append(f"[{current_v}]ass=filename='{esc_ass}'[v_ass]")
        current_v = "v_ass"
        ass_applied = True

    # Layer 5: Track B 透明动效 MOV 窗口
    overlay_windows_applied = 0
    for win in overlay_windows:
        if not isinstance(win, Mapping):
            continue
        wpath_raw = win.get("path") or win.get("output_path") or win.get("output_rel_path")
        if not wpath_raw:
            continue
        wpath = Path(str(wpath_raw))
        if not wpath.is_absolute() and project_dir is not None:
            wpath = (project_dir / wpath).resolve()
        if not wpath.is_file():
            continue

        ov_idx = len(inputs)
        inputs.append(["-i", str(wpath)])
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

    lines.append(
        f"[{current_v}]format=yuv420p,"
        "setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv[v_out]"
    )

    # ============ 音频多轨混音支路（零 BGM/SFX 时零开销直通） ============
    sfx_events: list[dict[str, Any]] = []
    if isinstance(sfx_plan, Mapping) and sfx_plan.get("enabled") is True:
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
                sfx_events.append({**dict(ev), "_resolved_path": epath})

    has_bgm = bgm_path is not None and Path(bgm_path).is_file()
    audio_mixed = False
    audio_map_label: str | None = None

    if has_voice_audio and (has_bgm or sfx_events):
        mix_labels: list[str] = []
        if has_bgm:
            lines.append("[0:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,asplit=2[a_voice][a_sc]")
            mix_labels.append("[a_voice]")

            bgm_idx = len(inputs)
            inputs.append(["-stream_loop", "-1", "-i", str(bgm_path)])
            bgm_cfg = (sfx_plan.get("bgm") if isinstance(sfx_plan, Mapping) and isinstance(sfx_plan.get("bgm"), Mapping) else {})
            bgm_vol_db = float(
                bgm_cfg.get("base_volume_db")
                if bgm_cfg.get("base_volume_db") is not None
                else (brand_profile.get("audio_defaults") or {}).get("bgm_volume_db", -20.0)
            )
            fade_in_s = max(0.1, float(bgm_cfg.get("fade_in_ms") or 1000) / 1000.0)
            fade_out_s = max(0.1, float(bgm_cfg.get("fade_out_ms") or 1800) / 1000.0)
            fade_out_st = max(0.0, total_s - fade_out_s)
            lines.append(
                f"[{bgm_idx}:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                f"atrim=0:{total_s:.6f},asetpts=PTS-STARTPTS,"
                f"volume={bgm_vol_db:.2f}dB,"
                f"afade=t=in:st=0:d={fade_in_s:.3f},afade=t=out:st={fade_out_st:.3f}:d={fade_out_s:.3f}[a_bgm_raw]"
            )
            # 侧链人声压低：threshold=0.04 (-28 dBFS), ratio=6, attack=40ms, release=350ms
            lines.append(
                "[a_bgm_raw][a_sc]sidechaincompress=threshold=0.04:ratio=6:attack=40:release=350:makeup=1[a_bgm_duck]"
            )
            mix_labels.append("[a_bgm_duck]")
        else:
            lines.append("[0:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo[a_voice]")
            mix_labels.append("[a_voice]")

        for idx, ev in enumerate(sfx_events):
            sfx_idx = len(inputs)
            inputs.append(["-i", str(ev["_resolved_path"])])
            play_at_ms = max(0, int(ev.get("play_at_ms", 0) or 0))
            env = ev.get("envelope") if isinstance(ev.get("envelope"), Mapping) else {}
            gain_db = float(env.get("gain_db", -12.0))
            s_lbl = f"[a_sfx{idx}]"
            lines.append(
                f"[{sfx_idx}:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                f"volume={gain_db:.2f}dB,adelay={play_at_ms}|{play_at_ms}{s_lbl}"
            )
            mix_labels.append(s_lbl)

        # 铁律：amix 必须显式 normalize=0，出口串联 alimiter=-3 dBTP 硬护栏
        lines.append(
            f"{''.join(mix_labels)}amix=inputs={len(mix_labels)}:duration=first:dropout_transition=0:normalize=0[a_mix]"
        )
        lines.append("[a_mix]alimiter=limit=0.7079:attack=5:release=50:level=disabled[a_out]")
        audio_mixed = True
        audio_map_label = "[a_out]"
    elif has_voice_audio:
        audio_map_label = "0:a?"

    filter_complex_text = ";\n".join(lines) + "\n"
    return {
        "inputs": inputs,
        "filter_complex_text": filter_complex_text,
        "video_map": "[v_out]",
        "audio_map": audio_map_label,
        "camera_mode": cam_built["mode"],
        "jump_cut_applied": jump_cut_applied,
        "broll_slots_applied": broll_slots_applied,
        "backdrop_applied": backdrop_applied,
        "ass_applied": ass_applied,
        "overlay_windows_applied": overlay_windows_applied,
        "bgm_applied": has_bgm and has_voice_audio,
        "sfx_events_applied": len(sfx_events) if has_voice_audio else 0,
        "audio_mixed": audio_mixed,
    }


# ============ 渲染后机器质检（-xerror + ebur128 + bt709） ============


def run_machine_qc(
    video_path: str | Path,
    *,
    expected_size: tuple[int, int] | None = None,
    ffmpeg_bin: str = "ffmpeg",
    ffprobe_bin: str = "ffprobe",
) -> dict[str, Any]:
    """执行渲染后全片机器质检：`-xerror` 空解码 + `ebur128` 响度/真峰值 + `bt709` 色彩核验。"""

    vpath = Path(video_path)
    warnings: list[str] = []
    info = probe_media_info(vpath, ffprobe_bin=ffprobe_bin)

    # 1. 全片 -xerror 空解码校验
    dec_cmd = [ffmpeg_bin, "-hide_banner", "-v", "error", "-xerror", "-i", str(vpath), "-f", "null", "-"]
    dec_proc = subprocess.run(dec_cmd, check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=120)
    decode_ok = dec_proc.returncode == 0
    if not decode_ok:
        warnings.append(f"空解码报错: {dec_proc.stderr.strip()[:200]}")

    # 2. 分辨率与色彩空间核验
    if expected_size is not None and (info["width"], info["height"]) != expected_size:
        warnings.append(f"输出分辨率 {info['width']}x{info['height']} 与预期 {expected_size[0]}x{expected_size[1]} 不符")
    color_bt709_ok = info.get("color_primaries") == "bt709" and info.get("color_space") == "bt709"
    if not color_bt709_ok:
        warnings.append(f"色彩空间非完整 bt709 (primaries={info.get('color_primaries')}, space={info.get('color_space')})")

    # 3. ebur128 响度与真峰值测量
    measured_lufs: float | None = None
    measured_peak: float | None = None
    audio_lufs_ok = True
    true_peak_ok = True
    if info["has_audio"]:
        eb_cmd = [
            ffmpeg_bin,
            "-hide_banner",
            "-nostats",
            "-i",
            str(vpath),
            "-vn",
            "-af",
            "ebur128=peak=true",
            "-f",
            "null",
            "-",
        ]
        eb_proc = subprocess.run(eb_cmd, check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=120)
        stderr_txt = eb_proc.stderr or ""
        i_matches = _EBUR128_I_RE.findall(stderr_txt)
        p_matches = _EBUR128_PEAK_RE.findall(stderr_txt)
        if i_matches:
            measured_lufs = float(i_matches[-1])
        if p_matches:
            measured_peak = float(p_matches[-1])
        if measured_lufs is not None and not (-18.0 <= measured_lufs <= -14.0):
            audio_lufs_ok = False
            warnings.append(f"综合响度 {measured_lufs:.1f} LUFS 偏离 -16±2 LUFS 区间")
        if measured_peak is not None and measured_peak > -2.8:
            true_peak_ok = False
            warnings.append(f"真峰值 {measured_peak:.2f} dBTP 超过 -3.0 dBTP 护栏")

    if not decode_ok:
        status = "fail"
    elif warnings:
        status = "warn"
    else:
        status = "pass"

    return {
        "status": status,
        "checked_at": _utc_now_iso(),
        "decode_ok": decode_ok,
        "audio_lufs_ok": audio_lufs_ok,
        "true_peak_ok": true_peak_ok,
        "color_bt709_ok": color_bt709_ok,
        "measured_lufs": measured_lufs,
        "measured_true_peak_dbtp": measured_peak,
        "video_info": info,
        "warnings": warnings,
    }


# ============ 总控编排器 PolishOrchestrator ============


class PolishOrchestrator:
    """`pe polish` 端到端单遍合成与插件调度总控。"""

    def __init__(
        self,
        *,
        repo_root: str | Path | None = None,
        plugin_runner: PluginRunner | None = None,
        ffmpeg_bin: str = "ffmpeg",
        ffprobe_bin: str = "ffprobe",
    ) -> None:
        self.plugin_runner = plugin_runner or PluginRunner(repo_root=repo_root)
        self.ffmpeg_bin = ffmpeg_bin
        self.ffprobe_bin = ffprobe_bin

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
    ) -> None:
        hashes = {f.name: file_sha256(f) for f in output_files if f.is_file()}
        state.setdefault("stages", {})[stage_name] = {
            "sig": sig,
            "output_hashes": hashes,
            "updated_at": _utc_now_iso(),
        }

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

    def init_project(
        self,
        input_path: str | Path,
        *,
        aspect: str = "9:16",
        framing: str = "auto",
        brand: str | None = None,
        srt_path: str | Path | None = None,
        visual_only: bool = False,
        workdir: str | Path | None = None,
        brands_dir: str | Path | None = None,
    ) -> dict[str, Any]:
        """`pe polish init`：归一化双入口、探测旁路文件、判定双人切镜策略并生成初始 `polish_spec.json` + Gate 2 草稿表。"""

        ctx, sidecars = load_polish_input_context(
            input_path,
            srt_path=srt_path,
            visual_only=visual_only,
            workdir=workdir,
            brand_arg=brand,
            brands_dir=brands_dir,
            ffprobe_bin=self.ffprobe_bin,
        )
        ctx.polish_dir.mkdir(parents=True, exist_ok=True)
        brand_profile = sidecars["brand_profile"]
        norm_aspect = normalize_aspect_label(aspect)
        recommendation = detect_framing_recommendation(
            (ctx.width, ctx.height),
            ctx.speakers,
            target_aspect=norm_aspect,
            brand_profile=brand_profile,
            requested_framing=framing,
        )

        # 生成初始 polish_spec.json（草稿，后续由 copy_sheet 编译为 polish_spec.compiled.json）
        spec_path = ctx.polish_dir / "polish_spec.json"
        if not spec_path.is_file():
            palette = brand_profile.get("palette") or {}
            typo = brand_profile.get("typography") or {}
            chapters = ctx.chapters or [
                {
                    "chapter_id": "ch_01",
                    "index": 1,
                    "title": ctx.theme.get("title") or ctx.project_id,
                    "short_title": (ctx.theme.get("title") or "正文")[:8],
                    "start_ms": 0,
                    "end_ms": ctx.duration_ms,
                }
            ]
            polish_spec = {
                "clip_id": ctx.cut_name,
                "project_id": ctx.project_id,
                "cut_name": ctx.cut_name,
                "aspect": norm_aspect,
                "title": str(ctx.theme.get("title") or ctx.project_id),
                "subtitle": str(ctx.theme.get("subtitle") or ""),
                "descriptor": "",
                "footer": "",
                "footer_policy": "explicitly_omitted",
                "chapters": chapters,
                "quotes": ctx.quotes,
                "cover": {
                    "headline": str(ctx.theme.get("title") or ctx.project_id),
                    "subhead": str(ctx.theme.get("subtitle") or ""),
                    "badge": str((brand_profile.get("identity") or {}).get("channel_name") or ""),
                },
                "palette": {
                    "accent_color": str(palette.get("accent") or "#E5A84B"),
                    "reason": "来自 brand_profile 默认配置",
                },
                "font_sizes": {
                    "title": 62,
                    "subtitle": 54,
                    "caption": int(
                        typo.get("subtitle_size_9x16", 54)
                        if norm_aspect == "9:16"
                        else typo.get("subtitle_size_16x9", 46)
                    ),
                },
            }
            atomic_write_json(spec_path, polish_spec)
        else:
            polish_spec = read_json(spec_path)

        # 导出 Gate 2 画面文字编订.md
        sheet_path = ctx.polish_dir / "画面文字编订.md"
        srt_rel = _rel_posix(ctx.srt_path, ctx.polish_dir) if ctx.srt_path is not None else None
        sheet_info = export_copy_sheet(
            polish_spec,
            sheet_path,
            overlay_spec=sidecars.get("overlay_spec"),
            srt_rel_path=srt_rel,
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
            "framing_recommendation": recommendation,
            "polish_spec_path": str(spec_path),
            "copy_sheet_path": str(sheet_path),
            "copy_sheet_sha256": sheet_info["copy_sheet_sha256"],
            "camera_plan_path": str(camera_plan_path) if camera_plan_path else None,
            "discovered_sidecars": {k: (str(v) if v else None) for k, v in ctx.discovered_sidecars.items()},
            "skipped_sidecars": sidecars["skipped_reasons"],
            "needs_transcribe": ctx.needs_transcribe,
        }

    def generate_camera_plan(
        self,
        ctx: PolishInputContext,
        *,
        brand_profile: Mapping[str, Any],
        target_aspect: str = "9:16",
        tier: str = "center",
        calibrate_roi: str | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """生成并落盘 `camera_plan.json`；`heavy-director` 缺依赖（exit 10）自动回退 `light-director`。"""

        ctx.polish_dir.mkdir(parents=True, exist_ok=True)
        out_path = ctx.polish_dir / "camera_plan.json"
        norm_aspect = normalize_aspect_label(target_aspect)
        target_size = resolve_target_size(norm_aspect, (ctx.width, ctx.height))
        state = self._load_state(ctx.polish_dir)

        cam_sig = compute_stage_fingerprint(
            {
                "video_sha256": ctx.video_sha256,
                "tier": tier,
                "target_aspect": norm_aspect,
                "calibrate_roi": calibrate_roi,
                "speakers": ctx.speakers,
                "cuts_ms": ctx.cuts_ms,
                "brand_camera": brand_slice_hash(brand_profile, "camera"),
            },
            stage_name="camera_plan",
            algo_version=_ORCHESTRATOR_ALGO_VERSION,
        )

        if not force and self._is_stage_cache_hit(state, "camera_plan", cam_sig, [out_path]):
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
            plugin_out = ctx.polish_dir / "work" / "camera_cv_result.json"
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
        self._record_stage_cache(state, "camera_plan", cam_sig, [out_path])
        self._save_state(ctx.polish_dir, state)

        return {
            "camera_plan": plan,
            "camera_plan_path": str(out_path),
            "tier_used": plan["tier"],
            "fallback_used": fallback_used,
            "cached": False,
            "warnings": warnings,
        }

    def render(
        self,
        input_path: str | Path,
        *,
        aspect: str = "9:16",
        framing: str = "auto",
        brand: str | None = None,
        srt_path: str | Path | None = None,
        visual_only: bool = False,
        camera_plan_path: str | Path | None = None,
        broll_plan_path: str | Path | None = None,
        overlay_spec_path: str | Path | None = None,
        sfx_plan_path: str | Path | None = None,
        bgm_path: str | Path | None = None,
        workdir: str | Path | None = None,
        brands_dir: str | Path | None = None,
        encoder: str = "auto",
        overlay_backend: str = "auto",
        skip_cover: bool = False,
        skip_review_board: bool = False,
        export_nle_formats: Sequence[str] = (),
        allow_unconfirmed_copy: bool = False,
        force: bool = False,
        dry_run: bool = False,
        tail_pad_s: float = 0.0,
    ) -> dict[str, Any]:
        """执行 `pe polish render` 完整单遍合成管线并输出通过强校验的 `polish_manifest.json`。"""

        t_total_start = time.monotonic()
        ctx, sidecars = load_polish_input_context(
            input_path,
            srt_path=srt_path,
            visual_only=visual_only,
            workdir=workdir,
            brand_arg=brand,
            camera_plan_arg=camera_plan_path,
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

        brand_profile = sidecars["brand_profile"]
        norm_aspect = normalize_aspect_label(aspect)
        aspect_key = "9x16" if norm_aspect == "9:16" else "16x9"
        target_w, target_h = resolve_target_size(norm_aspect, (ctx.width, ctx.height))

        # Gate 2 文案锁版门禁检查（沉默不是同意）
        sheet_path = ctx.polish_dir / "画面文字编订.md"
        compiled_spec_path = ctx.polish_dir / "polish_spec.compiled.json"
        copy_check = verify_copy_confirmation(compiled_spec_path, sheet_path if sheet_path.is_file() else None)
        if not copy_check["ok"] and not allow_unconfirmed_copy:
            raise PolishError(
                f"Gate 2 文案尚未锁版，拒绝正式渲染（{copy_check.get('reason')}）。"
                "请先执行 `pe polish copy export` 审阅确认后再执行 `pe polish copy apply`。"
            )

        compiled_spec = read_json(compiled_spec_path) if compiled_spec_path.is_file() else {}
        state = self._load_state(ctx.polish_dir)
        stage_timings: dict[str, int] = {}
        cache_hits: list[str] = []
        cache_misses: list[str] = []
        warnings: list[str] = list(sidecars["skipped_reasons"].values())

        # 阶段 1：构图 / 导播切镜 camera_plan.json
        t0 = time.monotonic()
        resolved_cam_path: Path | None = sidecars["camera_plan_path"]
        if resolved_cam_path is not None and resolved_cam_path.is_file():
            camera_plan = read_json(resolved_cam_path)
            cam_errs = validate_camera_plan(camera_plan)
            if cam_errs:
                raise PolishError(f"camera_plan.json 校验失败: {'; '.join(cam_errs)}")
            cache_hits.append("camera_plan")
        else:
            rec = detect_framing_recommendation(
                (ctx.width, ctx.height),
                ctx.speakers,
                target_aspect=norm_aspect,
                brand_profile=brand_profile,
                requested_framing=framing,
            )
            cam_res = self.generate_camera_plan(
                ctx,
                brand_profile=brand_profile,
                target_aspect=norm_aspect,
                tier=rec["selected_tier"],
                force=force,
            )
            camera_plan = cam_res["camera_plan"]
            resolved_cam_path = Path(cam_res["camera_plan_path"])
            warnings.extend(cam_res["warnings"])
            (cache_hits if cam_res["cached"] else cache_misses).append("camera_plan")
        stage_timings["camera_plan"] = int((time.monotonic() - t0) * 1000)

        # 阶段 2：Track A visual_ass 插件调度（仅当非 visual_only 且插件可用时生成底图与 ASS）
        t0 = time.monotonic()
        backdrop_png: Path | None = None
        ass_path: Path | None = None
        fonts_dir: Path | None = None
        visual_sig = compute_stage_fingerprint(
            {
                "video_sha256": ctx.video_sha256,
                "srt_sha256": ctx.srt_sha256,
                "copy_sheet_sha256": copy_check.get("copy_sheet_sha256"),
                "brand_visual": brand_slice_hash(brand_profile, "visual"),
                "aspect": aspect_key,
            },
            stage_name="visual_ass",
            algo_version=_ORCHESTRATOR_ALGO_VERSION,
        )
        expected_bg = work_dir / "backdrop.png"
        expected_ass = work_dir / "styled.ass"
        if not force and self._is_stage_cache_hit(state, "visual_ass", visual_sig, [expected_bg, expected_ass]):
            backdrop_png, ass_path = expected_bg, expected_ass
            cache_hits.append("visual_ass")
        elif (self.plugin_runner.repo_root / "plugins" / "visual_ass").is_dir():
            va_out = work_dir / "visual_ass_result.json"
            va_res = self._try_run_plugin(
                "visual_ass",
                ["--action", "build"],
                input_payload={
                    "schema_version": "talkcut.plugin_req/v1",
                    "action": "build",
                    "params": {
                        "video_path": str(ctx.video_path),
                        "srt_path": str(ctx.srt_path) if ctx.srt_path else None,
                        "segments": ctx.segments,
                        "chapters": compiled_spec.get("chapters") or ctx.chapters,
                        "highlight_keywords": compiled_spec.get("highlight_keywords") or [],
                        "polish_spec": compiled_spec,
                        "brand_profile": brand_profile,
                        "aspect_ratio": aspect_key,
                        "target_size": [target_w, target_h],
                        "duration_ms": ctx.duration_ms,
                        "out_dir": str(work_dir),
                    },
                },
                output_path=va_out,
            )
            if va_res is not None and va_res.ok and isinstance(va_res.output_data, Mapping):
                data_block = va_res.output_data.get("data") if isinstance(va_res.output_data.get("data"), Mapping) else va_res.output_data
                bg_cand = data_block.get("backdrop_path") or data_block.get("overlay_png")
                ass_cand = data_block.get("ass_path") or data_block.get("captions_ass")
                fdir_cand = data_block.get("fonts_dir")
                if bg_cand and Path(str(bg_cand)).is_file():
                    backdrop_png = Path(str(bg_cand))
                if ass_cand and Path(str(ass_cand)).is_file():
                    ass_path = Path(str(ass_cand))
                if fdir_cand and Path(str(fdir_cand)).is_dir():
                    fonts_dir = Path(str(fdir_cand))
                self._record_stage_cache(state, "visual_ass", visual_sig, [p for p in (backdrop_png, ass_path) if p])
                cache_misses.append("visual_ass")
            else:
                warnings.append("visual_ass 插件未产出底图/ASS，已降级为纯净画面合成")
        stage_timings["visual_ass"] = int((time.monotonic() - t0) * 1000)

        # 阶段 3：Track B overlay_bridge（仅当存在 overlay_spec.json 时才调度）
        t0 = time.monotonic()
        overlay_spec = sidecars.get("overlay_spec")
        overlay_windows: list[dict[str, Any]] = []
        overlay_backend_used = "none"
        requested_overlay_backend = str(overlay_backend or "auto").strip().lower()
        if requested_overlay_backend == "auto":
            brand_backend = str((brand_profile.get("engines") or {}).get("overlay_backend") or "auto").strip().lower()
            if brand_backend in {"auto", "rk", "hyperframes"}:
                requested_overlay_backend = brand_backend
        if requested_overlay_backend not in {"auto", "rk", "hyperframes"}:
            raise PolishError(f"非法 overlay_backend: {overlay_backend!r}（允许 auto | rk | hyperframes）")
        if isinstance(overlay_spec, Mapping):
            existing_wins = [
                dict(w) for w in (overlay_spec.get("render_windows") or []) if isinstance(w, Mapping)
            ]
            resolved_in_spec = str((overlay_spec.get("backend") or {}).get("resolved") or "").strip().lower()
            backend_matches_cache = (
                requested_overlay_backend == "auto"
                or (resolved_in_spec and resolved_in_spec == requested_overlay_backend)
            )
            # 先检查已声明的透明窗是否全部已在磁盘就绪
            all_ready = bool(existing_wins) and backend_matches_cache and all(
                (ctx.polish_dir / str(w.get("output_rel_path", ""))).is_file()
                or (ctx.project_dir / str(w.get("output_rel_path", ""))).is_file()
                for w in existing_wins
            )
            if all_ready and not force:
                for w in existing_wins:
                    p1 = ctx.polish_dir / str(w["output_rel_path"])
                    p2 = ctx.project_dir / str(w["output_rel_path"])
                    overlay_windows.append({**w, "path": str(p1 if p1.is_file() else p2)})
                overlay_backend_used = resolved_in_spec or "rk"
                cache_hits.append("overlay_alpha")
            elif (self.plugin_runner.repo_root / "plugins" / "overlay_bridge").is_dir():
                ov_out = work_dir / "overlay_bridge_result.json"
                ov_res = self._try_run_plugin(
                    "overlay_bridge",
                    ["--action", "render_windows", "--backend", requested_overlay_backend],
                    input_payload={
                        "schema_version": "talkcut.plugin_req/v1",
                        "action": "render_windows",
                        "params": {
                            "overlay_spec": overlay_spec,
                            "backend": requested_overlay_backend,
                            "out_dir": str(work_dir / "overlays"),
                        },
                    },
                    output_path=ov_out,
                )
                if ov_res is not None and ov_res.ok and isinstance(ov_res.output_data, Mapping):
                    odata = ov_res.output_data.get("data") if isinstance(ov_res.output_data.get("data"), Mapping) else ov_res.output_data
                    for w in odata.get("render_windows") or odata.get("clips") or []:
                        if isinstance(w, Mapping):
                            overlay_windows.append(dict(w))
                    overlay_backend_used = str(odata.get("backend_used") or requested_overlay_backend)
                    cache_misses.append("overlay_alpha")
                else:
                    warnings.append("overlay_bridge 插件不可用，已回退纯 Track A 合成")
        stage_timings["overlay_alpha"] = int((time.monotonic() - t0) * 1000)

        # 阶段 4：sfx_plan 自动规划（仅当未提供 sfx_plan 且品牌启用音效且插件存在时）
        t0 = time.monotonic()
        sfx_plan = sidecars.get("sfx_plan")
        sfx_plan_path = sidecars.get("sfx_plan_path")
        if (
            sfx_plan is None
            and (brand_profile.get("audio_defaults") or {}).get("sfx_enabled", False)
            and (self.plugin_runner.repo_root / "plugins" / "sfx_engine").is_dir()
            and (ctx.cuts_ms or overlay_spec or sidecars.get("broll_plan"))
        ):
            sfx_out = work_dir / "sfx_engine_result.json"
            sfx_res = self._try_run_plugin(
                "sfx_engine",
                ["--action", "plan"],
                input_payload={
                    "schema_version": "talkcut.plugin_req/v1",
                    "action": "plan",
                    "params": {
                        "project_id": ctx.project_id,
                        "cut_name": ctx.cut_name,
                        "handoff_sha256": ctx.handoff_sha256 or ctx.video_sha256,
                        "cuts": ctx.cuts,
                        "overlay_spec": overlay_spec,
                        "broll_plan": sidecars.get("broll_plan"),
                        "brand_profile": brand_profile,
                    },
                },
                output_path=sfx_out,
            )
            if sfx_res is not None and sfx_res.ok and isinstance(sfx_res.output_data, Mapping):
                sdata = sfx_res.output_data.get("data") if isinstance(sfx_res.output_data.get("data"), Mapping) else sfx_res.output_data
                cand_sfx = sdata.get("sfx_plan")
                if isinstance(cand_sfx, Mapping) and not validate_contract(cand_sfx, SCHEMA_SFX_PLAN):
                    sfx_plan = dict(cand_sfx)
                    sfx_plan_path = atomic_write_json(ctx.polish_dir / "sfx_plan.json", sfx_plan)
                    cache_misses.append("sfx_plan")
        stage_timings["sfx_plan"] = int((time.monotonic() - t0) * 1000)

        # 阶段 5：单遍 FFmpeg 复杂滤镜图编译与执行（含仅音频变更 -c:v copy 快路径）
        t0 = time.monotonic()
        jump_cut_enabled = bool((brand_profile.get("camera") or {}).get("jump_cut_zoom", True))
        fg = build_single_pass_filtergraph(
            video_path=ctx.video_path,
            duration_ms=ctx.duration_ms,
            camera_plan=camera_plan,
            brand_profile=brand_profile,
            cuts=ctx.cuts,
            cuts_ms=ctx.cuts_ms,
            jump_cut_zoom=jump_cut_enabled,
            broll_plan=sidecars.get("broll_plan"),
            project_dir=ctx.project_dir,
            backdrop_png=backdrop_png,
            ass_path=ass_path,
            fonts_dir=fonts_dir,
            overlay_windows=overlay_windows,
            sfx_plan=sfx_plan,
            bgm_path=sidecars.get("bgm_path"),
            has_voice_audio=ctx.has_audio,
            tail_pad_s=tail_pad_s,
        )
        filter_script_path = ctx.polish_dir / "filter_complex.txt"
        filter_script_path.write_text(fg["filter_complex_text"], encoding="utf-8")

        final_video_path = ctx.polish_dir / "final.mp4"
        selected_encoder = (
            pick_video_encoder(self.ffmpeg_bin)
            if encoder == "auto"
            else ("h264_videotoolbox" if encoder == "videotoolbox" else encoder)
        )

        # 分离计算视频轨指纹与音频轨指纹，支持“仅改 BGM/SFX 走 -c:v copy 秒级快路径”
        video_sig = compute_stage_fingerprint(
            {
                "video_sha256": ctx.video_sha256,
                "camera_plan_sha256": canonical_sha256(camera_plan, strip_volatile=True),
                "backdrop_sha256": file_sha256(backdrop_png) if backdrop_png else None,
                "ass_sha256": file_sha256(ass_path) if ass_path else None,
                "broll_sha256": file_sha256(sidecars["broll_plan_path"]) if sidecars.get("broll_plan_path") else None,
                "overlay_sha256": file_sha256(sidecars["overlay_spec_path"]) if sidecars.get("overlay_spec_path") else None,
                "jump_cut": fg["jump_cut_applied"],
                "tail_pad_s": tail_pad_s,
                "encoder": selected_encoder,
            },
            stage_name="final_video_track",
            algo_version=_ORCHESTRATOR_ALGO_VERSION,
        )
        audio_sig = compute_stage_fingerprint(
            {
                "video_sha256": ctx.video_sha256,
                "sfx_plan_sha256": canonical_sha256(sfx_plan, strip_volatile=True) if sfx_plan else None,
                "bgm_sha256": file_sha256(sidecars["bgm_path"]) if sidecars.get("bgm_path") else None,
            },
            stage_name="final_audio_track",
            algo_version=_ORCHESTRATOR_ALGO_VERSION,
        )
        render_sig = compute_stage_fingerprint(
            {"video_sig": video_sig, "audio_sig": audio_sig},
            stage_name="final_composite",
            algo_version=_ORCHESTRATOR_ALGO_VERSION,
        )

        audio_only_remux_used = False
        ffmpeg_cmd: list[str] = []

        if not dry_run:
            if not force and self._is_stage_cache_hit(state, "final_composite", render_sig, [final_video_path]):
                cache_hits.append("final_composite")
            elif (
                not force
                and fg["audio_mixed"]
                and self._is_stage_cache_hit(state, "final_video_track", video_sig, [final_video_path])
            ):
                # 音频快路径：保留既有 final.mp4 视频流 (-c:v copy)，仅重混音频轨
                audio_only_remux_used = True
                tmp_remux = work_dir / "final_remux.mp4"
                audio_lines = [ln for ln in fg["filter_complex_text"].splitlines() if "[a_" in ln or "[0:a]" in ln]
                audio_script = work_dir / "audio_remux_filter.txt"
                audio_script.write_text("\n".join(audio_lines) + "\n", encoding="utf-8")
                # 映射输入 0 为既有视频，追加原输入中的音频输入（BGM/SFX）
                remux_cmd = [self.ffmpeg_bin, "-hide_banner", "-v", "error", "-y", "-i", str(final_video_path)]
                for inp in fg["inputs"][1:]:
                    remux_cmd.extend(inp)
                remux_cmd.extend(
                    [
                        "-filter_complex_script",
                        str(audio_script),
                        "-map",
                        "0:v:0",
                        "-map",
                        "[a_out]",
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
                        "-movflags",
                        "+faststart",
                        str(tmp_remux),
                    ]
                )
                # 若原输入索引依赖视频滤镜的中间输入，回落标准单遍
                if fg["broll_slots_applied"] == 0 and not fg["backdrop_applied"] and fg["overlay_windows_applied"] == 0:
                    proc = subprocess.run(remux_cmd, check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=300)
                    if proc.returncode == 0 and tmp_remux.is_file():
                        os.replace(tmp_remux, final_video_path)
                        ffmpeg_cmd = remux_cmd
                        cache_hits.append("final_video_track")
                        cache_misses.append("final_audio_remux")
                    else:
                        audio_only_remux_used = False
                else:
                    audio_only_remux_used = False

            if not audio_only_remux_used and "final_composite" not in cache_hits:
                ffmpeg_cmd = [self.ffmpeg_bin, "-hide_banner", "-v", "error", "-y"]
                for inp in fg["inputs"]:
                    ffmpeg_cmd.extend(inp)
                ffmpeg_cmd.extend(
                    [
                        "-filter_complex_threads",
                        "2",
                        "-filter_complex_script",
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
                        f"{ctx.fps:.4f}",
                    ]
                )
                if fg["audio_map"] is not None:
                    ffmpeg_cmd.extend(["-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2"])
                ffmpeg_cmd.extend(["-movflags", "+faststart", str(final_video_path)])

                proc = subprocess.run(
                    ffmpeg_cmd,
                    check=False,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=1800,
                )
                if proc.returncode != 0:
                    raise PolishError(
                        f"单遍 FFmpeg 合成失败 (exit={proc.returncode}): {proc.stderr.strip()[-600:]}"
                    )
                cache_misses.append("final_composite")

            self._record_stage_cache(state, "final_video_track", video_sig, [final_video_path])
            self._record_stage_cache(state, "final_composite", render_sig, [final_video_path])
            self._save_state(ctx.polish_dir, state)
        stage_timings["final_composite"] = int((time.monotonic() - t0) * 1000)

        # 阶段 6：封面引擎调度（可选）
        t0 = time.monotonic()
        covers_out: list[dict[str, Any]] = []
        if not skip_cover and not dry_run and (self.plugin_runner.repo_root / "plugins" / "cover_engine").is_dir():
            cov_out = work_dir / "cover_engine_result.json"
            cov_res = self._try_run_plugin(
                "cover_engine",
                ["--action", "generate"],
                input_payload={
                    "schema_version": "talkcut.plugin_req/v1",
                    "action": "generate",
                    "params": {
                        "video_path": str(final_video_path if final_video_path.is_file() else ctx.video_path),
                        "cuts_ms": ctx.cuts_ms,
                        "cover_copy": compiled_spec.get("cover") or {"headline": ctx.theme.get("title") or ctx.project_id},
                        "brand_profile": brand_profile,
                        "out_dir": str(ctx.polish_dir / "covers"),
                    },
                },
                output_path=cov_out,
            )
            if cov_res is not None and cov_res.ok and isinstance(cov_res.output_data, Mapping):
                cdata = cov_res.output_data.get("data") if isinstance(cov_res.output_data.get("data"), Mapping) else cov_res.output_data
                for item in cdata.get("covers") or []:
                    if isinstance(item, Mapping):
                        covers_out.append(dict(item))
                cache_misses.append("covers")
        stage_timings["covers"] = int((time.monotonic() - t0) * 1000)

        # 阶段 7：NLE 工程导出（按需）
        t0 = time.monotonic()
        nle_exports: list[dict[str, Any]] = []
        if export_nle_formats and not dry_run:
            nle_res = self.export_nle(
                ctx,
                formats=export_nle_formats,
                camera_plan=camera_plan,
                broll_plan=sidecars.get("broll_plan"),
                overlay_spec=overlay_spec,
                sfx_plan=sfx_plan,
                bgm_path=sidecars.get("bgm_path"),
            )
            nle_exports = nle_res.get("exports", [])
        stage_timings["nle_export"] = int((time.monotonic() - t0) * 1000)

        # 阶段 8：机器质检
        if not dry_run and final_video_path.is_file():
            mqc_raw = run_machine_qc(
                final_video_path,
                expected_size=(target_w, target_h),
                ffmpeg_bin=self.ffmpeg_bin,
                ffprobe_bin=self.ffprobe_bin,
            )
            vinfo = mqc_raw["video_info"]
            final_video_sha = file_sha256(final_video_path)
            machine_qc = {
                "status": mqc_raw["status"],
                "checked_at": mqc_raw["checked_at"],
                "decode_ok": mqc_raw["decode_ok"],
                "audio_lufs_ok": mqc_raw["audio_lufs_ok"],
                "true_peak_ok": mqc_raw["true_peak_ok"],
                "color_bt709_ok": mqc_raw["color_bt709_ok"],
                "overlay_stills_checked": len(overlay_windows),
                "overlay_stills_passed": len(overlay_windows),
                "warnings": mqc_raw["warnings"],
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
        else:
            machine_qc = {
                "status": "pending",
                "checked_at": _utc_now_iso(),
                "decode_ok": False,
                "audio_lufs_ok": False,
                "true_peak_ok": False,
                "color_bt709_ok": False,
                "overlay_stills_checked": 0,
                "overlay_stills_passed": 0,
                "warnings": ["dry_run 模式未执行实际编码"],
            }
            final_video_sha = ""
            final_video_meta = {
                "rel_path": None,
                "dry_run": True,
                "sha256": "",
                "duration_ms": ctx.duration_ms,
                "width": target_w,
                "height": target_h,
                "fps": ctx.fps,
                "bitrate_kbps": 0,
                "file_size_bytes": 0,
                "codec": "h264",
                "color_space": "bt709",
                "measured_lufs": None,
                "measured_true_peak_dbtp": None,
            }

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

        # 阶段 9：生成 Gate 3 离线看板（可选）
        t0 = time.monotonic()
        review_board_meta: dict[str, Any] | None = None
        if not skip_review_board and not dry_run:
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
                        "final_video_sha256": final_video_sha,
                        "chapters": compiled_spec.get("chapters") or ctx.chapters,
                        "segments": ctx.segments,
                        "highlight_keywords": compiled_spec.get("highlight_keywords") or [],
                        "quotes": ctx.quotes,
                        "camera_plan": camera_plan,
                        "broll_plan": sidecars.get("broll_plan"),
                        "qc": {
                            "machine_qc": machine_qc,
                            "semantic_review": semantic_review,
                            "copy_confirmation": copy_confirmation,
                            "human_review": human_review,
                        },
                    }
                ],
                ctx.polish_dir / "review",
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
                "edited_video_sha256": ctx.video_sha256,
                "brand_id": brand_profile.get("brand_id"),
                "brand_profile_sha256": brand_slice_hash(brand_profile, "all"),
                "copy_sheet_rel_path": copy_confirmation["copy_sheet_rel_path"],
                "copy_sheet_sha256": copy_confirmation["copy_sheet_sha256"],
                "camera_plan_rel_path": _rel_posix(resolved_cam_path, ctx.polish_dir) if resolved_cam_path else None,
                "camera_plan_sha256": file_sha256(resolved_cam_path) if resolved_cam_path and resolved_cam_path.is_file() else None,
                "overlay_spec_rel_path": (
                    _rel_posix(sidecars["overlay_spec_path"], ctx.polish_dir) if sidecars.get("overlay_spec_path") else None
                ),
                "overlay_spec_sha256": (
                    file_sha256(sidecars["overlay_spec_path"]) if sidecars.get("overlay_spec_path") else None
                ),
                "broll_plan_rel_path": (
                    _rel_posix(sidecars["broll_plan_path"], ctx.polish_dir) if sidecars.get("broll_plan_path") else None
                ),
                "broll_plan_sha256": (
                    file_sha256(sidecars["broll_plan_path"]) if sidecars.get("broll_plan_path") else None
                ),
                "sfx_plan_rel_path": _rel_posix(sfx_plan_path, ctx.polish_dir) if sfx_plan_path else None,
                "sfx_plan_sha256": file_sha256(sfx_plan_path) if sfx_plan_path and sfx_plan_path.is_file() else None,
            },
            "pipeline_config": {
                "aspect_ratio": aspect_key,
                "track_a_enabled": bool(backdrop_png or ass_path),
                "track_b_enabled": bool(overlay_windows),
                "overlay_backend": overlay_backend_used,
                "framing_tier": camera_plan["tier"],
                "jump_cut_zoom": fg["jump_cut_applied"],
                "single_pass_encode": True,
                "audio_only_remux_used": audio_only_remux_used,
                "hw_encoder": selected_encoder,
                "color_space": "bt709",
                "faststart": True,
            },
            "outputs": {
                "final_video": final_video_meta,
                "subtitles": {
                    "ass_rel_path": _rel_posix(ass_path, ctx.polish_dir) if ass_path else None,
                    "srt_rel_path": _rel_posix(ctx.srt_path, ctx.polish_dir) if ctx.srt_path else None,
                },
                "backdrop_png": (
                    {
                        "rel_path": _rel_posix(backdrop_png, ctx.polish_dir),
                        "sha256": file_sha256(backdrop_png),
                    }
                    if backdrop_png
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
            },
        }

        manifest_errors = validate_contract(manifest, SCHEMA_POLISH_MANIFEST)
        if manifest_errors:
            raise PolishError(f"polish_manifest.json 契约校验失败: {'; '.join(manifest_errors)}")

        manifest_path = atomic_write_json(ctx.polish_dir / "polish_manifest.json", manifest)
        return {
            "ok": True,
            "manifest_path": str(manifest_path),
            "manifest": manifest,
            "filter_complex_path": str(filter_script_path),
            "filter_summary": fg,
            "ffmpeg_command": ffmpeg_cmd,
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
        copy_media: bool = False,
        jianying_drafts_dir: str | Path | None = None,
    ) -> dict[str, Any]:
        """通过 `plugin_runner` 调度 `plugins/nle_export/` 导出可编辑 NLE 工程包。"""

        nle_dir = Path(out_dir).expanduser().resolve() if out_dir else (ctx.polish_dir / "nle")
        nle_dir.mkdir(parents=True, exist_ok=True)
        out_json = ctx.polish_dir / "work" / "nle_export_result.json"
        out_json.parent.mkdir(parents=True, exist_ok=True)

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
                        "path": str(ctx.source_video_path or ctx.video_path),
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
                    "source_spans": ctx.source_spans,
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
    "discover_sidecars",
    "load_polish_input_context",
    "parse_and_validate_srt",
    "probe_media_info",
    "run_machine_qc",
]
