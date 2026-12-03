from __future__ import annotations

import argparse
import copy
import http.server
import inspect
import json
import logging
import mimetypes
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
import tomllib
import urllib.parse
import webbrowser
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

from cutpoint_lab.audio_enhance import (
    ENHANCE_MODES,
    EXPORT_DENOISE_MODES,
    assess_ambient_noise,
    enhance_export_audio,
    enhance_media_audio,
    validate_denoise_mix,
)
from cutpoint_lab.engine import (
    DEFAULT_API_VAULT_PATH,
    DEFAULT_BRANDS_DIR,
    LOCAL_ASR_DEFAULT_MODELS,
    SCENE_FORMATS,
    SCHEMA_MULTICAM_PLAN,
    SCHEMA_MULTICAM_SYNC,
    AiSelector,
    AsrRunner,
    AudioMasterConfig,
    AudioMasterResult,
    AudioTrackInput,
    BrollGateError,
    BrollLibrary,
    BrollPlanError,
    CachingAsrRunner,
    CameraAngleInput,
    ColorMatchConfig,
    CopySheetError,
    CorrectionSet,
    CutNameConflict,
    EnvStore,
    GapCompactConfig,
    LlmClient,
    LocalSubprocessAsrRunner,
    MulticamDirectorPolicy,
    MulticamPrivacyBlockError,
    MulticamRenderError,
    PluginError,
    PluginExitCode,
    PluginRunner,
    PolishError,
    PolishOrchestrator,
    PrivacyGateError,
    Project,
    PromptStore,
    SemanticReviewPolicy,
    Transcript,
    Video2mdAsrRunner,
    VocabularyClient,
    VocabularyError,
    Workspace,
    align_reference,
    align_retakes_with_script,
    analyze_content_map,
    analyze_quote_candidates,
    apply_copy_sheet,
    apply_corrections,
    apply_grade,
    apply_manual_nudges,
    apply_shot_override,
    assemble_pcm_segments,
    assert_publish_privacy_safe,
    atomic_write_json,
    backfill_cache_entry,
    budget_report,
    build_audio_speed_filter,
    build_handoff_v1,
    build_multicam_plan,
    build_plan_from_selection,
    build_review_dashboard,
    build_semantic_review_payload,
    build_video_speed_filter,
    compact_plan_gaps,
    compose,
    compress_video,
    convert_hdr_to_sdr,
    default_asr_runner,
    default_brand_profile,
    detect_deadzones,
    detect_framing_recommendation,
    detect_scriptless_retakes,
    ensure_source_pcm48k,
    export_copy_sheet,
    export_video_plan,
    extract_audio,
    extract_audio_file,
    extract_speaker_activity,
    fetch_broll,
    ffprobe_duration_ms,
    file_sha256,
    fit_budget,
    generate_plans,
    generate_synthetic_multicam_fixture,
    import_review_decisions,
    list_brands,
    load_brand_profile,
    load_changeset,
    load_polish_input_context,
    load_report,
    load_rms_frames,
    load_transcript,
    lock_broll,
    master_audio_linear,
    merge_report,
    merge_topic_candidates,
    parse_reference,
    pick_video_encoder,
    plan_broll,
    preview_corrections,
    probe_media,
    read_json,
    relocate_handoff_v1,
    remux_media,
    render_multicam_review_html,
    render_multicam_video,
    render_redline_markdown,
    render_review_html,
    resolve_library_dir,
    resolve_local_engine,
    resolve_media_tool,
    resolve_secret_key,
    resolve_transcript_cache_dir,
    review_broll,
    review_quality,
    run_export_qa,
    run_semantic_review,
    save_brand_profile,
    save_changeset,
    save_report,
    save_suggestion,
    scan_confidence,
    scan_library,
    scan_redaction_candidates,
    search_library,
    strip_deadzones,
    sync_external_audio,
    sync_multicam_sources,
    undo_changeset,
    update_handoff_qc,
    update_redaction_zone,
    validate_contract,
    validate_speed,
    validate_speed_with_mode,
    verify_copy_confirmation,
    write_handoff_v1,
    write_json,
    write_retake_report,
    write_retimed_srt,
    write_srt,
)
from cutpoint_lab.cut_resolver import cut_write_lock, validate_cut_name
from cutpoint_lab.multicam.filler_trim import trim_multicam_fillers
from cutpoint_lab.version import get_version_info

_REPO_ROOT = Path(__file__).resolve().parents[2]
_CUT_LOCK_TIMEOUT_S = 15.0
DEFAULT_PROMPTS_DIR = _REPO_ROOT / "prompts"
FRAME_STRATEGIES = {"rms_snap", "anchored_rms", "visual_waveform", "hybrid_valley"}
EXPORT_MODES = ("smartcut", "direct_copy", "reencode")
ASR_MODES = ("cloud", "local", "auto")
LOCAL_ASR_ENGINES = ("auto", "mlx-qwen3", "sherpa-paraformer")
QA_MODES = ("fast", "full", "none")
MAX_REVIEW_CONFIRM_BODY_BYTES = 10 * 1024 * 1024

DEFAULT_SEMANTIC_REVIEW_SYSTEM_PROMPT = (
    "你是口播剪辑的独立语义反审员。请对照原始字幕窗口 source 与剪后实际播出文本 playback、"
    "删减空隙 gaps 和句内删词 token_cuts，仅排查 8 类真实语义失真风险："
    "subject（主语丢失）、negation（否定词误删导致反转）、condition（前提条件缺失）、"
    "scope（限定范围丢失）、contrast（转折关系断裂）、causation（因果错配）、"
    "attribution（归因/引用主体混淆）、reference（指代悬空）。\n"
    "铁律：\n"
    "1. 绝不改写任何原句文本，禁止返回 new_text/rewrite 等改写字段；\n"
    "2. 仅允许最小捞回被删原句 ID（restore_segment_ids 必须全部来自 restorable_ids）"
    "或撤销句内删词（restore_token_cuts 必须来自 restorable_token_cuts）；\n"
    "3. 严格返回 JSON 对象：{\"verdict\": \"pass|repair|manual\", \"issues\": ["
    "{\"kind\": \"...\", \"evidence_segment_ids\": [...], "
    "\"original_meaning\": \"原意概括\", \"edited_meaning\": \"剪后变味概括\", "
    "\"restore_segment_ids\": [...], \"restore_token_cuts\": [...]}], "
    "\"reason\": \"...\"}。"
)


def _accepts_kwarg(func: Any, name: str) -> bool:
    try:
        sig = inspect.signature(func)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == name and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


def _render_review_html_safe(
    transcript: Transcript,
    rows: list[dict[str, Any]],
    decisions: dict[str, dict[str, Any]] | None = None,
    **kwargs: Any,
) -> str:
    """安全调用 render_review_html，仅透传当前签名支持的扩展关键字参数。"""

    try:
        sig = inspect.signature(render_review_html)
        accepts_var_kw = any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
        if accepts_var_kw:
            filtered = kwargs
        else:
            filtered = {k: v for k, v in kwargs.items() if k in sig.parameters}
    except (TypeError, ValueError):
        filtered = {k: v for k, v in kwargs.items() if k in {"title", "confirm_url", "order"}}
    return render_review_html(transcript, rows, decisions, **filtered)


def _parse_byte_range(range_header: str, file_size: int) -> tuple[int, int] | None:
    """解析标准单区间 HTTP Range 头（bytes=start-end / start- / -suffix）。"""

    if not range_header or not range_header.startswith("bytes="):
        return None
    spec = range_header[len("bytes=") :].split(",", 1)[0].strip()
    if "-" not in spec:
        return None
    start_s, end_s = spec.split("-", 1)
    try:
        if not start_s:
            suffix = int(end_s)
            if suffix <= 0:
                return None
            start = max(0, file_size - suffix)
            end = file_size - 1
        else:
            start = int(start_s)
            end = int(end_s) if end_s else (file_size - 1)
    except ValueError:
        return None
    if start < 0 or start >= file_size or end < start:
        return None
    return start, min(end, file_size - 1)


class _ReviewConfirmationServer:
    """仅供一次本地确认使用的 HTTP 服务（支持音频 206 Range 试听与 /open-studio 接管）。"""

    def __init__(
        self,
        page_html: str,
        selection_writer: Callable[[dict[str, Any]], None],
        *,
        media_path: Path | None = None,
        open_studio_handler: Callable[[dict[str, Any] | None], dict[str, Any]] | None = None,
    ) -> None:
        self._page = page_html.encode("utf-8")
        self._selection_writer = selection_writer
        self._media_path = Path(media_path) if media_path is not None else None
        self._open_studio_handler = open_studio_handler
        self.confirmed = threading.Event()
        self.handoff_to_studio = False
        self.open_studio_response: dict[str, Any] | None = None
        self._confirmation_lock = threading.Lock()

        owner = self

        class RequestHandler(http.server.BaseHTTPRequestHandler):
            def do_HEAD(self) -> None:  # noqa: N802 - HTTP handler hook.
                req_path = urllib.parse.urlsplit(self.path).path
                if req_path == "/media/source":
                    owner._serve_media(self, head_only=True)
                    return
                if req_path == "/":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(owner._page)))
                    self.end_headers()
                    return
                self.send_error(404)

            def do_GET(self) -> None:  # noqa: N802 - HTTP handler hook.
                req_path = urllib.parse.urlsplit(self.path).path
                if req_path == "/":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(owner._page)))
                    self.end_headers()
                    self.wfile.write(owner._page)
                    return
                if req_path == "/media/source":
                    owner._serve_media(self, head_only=False)
                    return
                self.send_error(404)

            def do_POST(self) -> None:  # noqa: N802 - HTTP handler hook.
                req_path = urllib.parse.urlsplit(self.path).path
                if req_path == "/confirm":
                    owner._confirm(self)
                    return
                if req_path == "/open-studio":
                    owner._open_studio(self)
                    return
                self.send_error(404)

            def log_message(self, _format: str, *_args: object) -> None:
                return

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RequestHandler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="pe-review-confirm",
            daemon=True,
        )

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/"

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    def _serve_media(
        self,
        request: http.server.BaseHTTPRequestHandler,
        *,
        head_only: bool = False,
    ) -> None:
        media = self._media_path
        if media is None or not media.is_file():
            self._send_json(request, 404, {"ok": False, "error": "试听媒体不可用"})
            return
        file_size = media.stat().st_size
        content_type = mimetypes.guess_type(str(media))[0] or "application/octet-stream"
        range_header = request.headers.get("Range")

        if range_header:
            parsed = _parse_byte_range(range_header, file_size)
            if parsed is None:
                request.send_response(416)
                request.send_header("Content-Range", f"bytes */{file_size}")
                request.send_header("Content-Length", "0")
                request.end_headers()
                return
            start, end = parsed
            length = end - start + 1
            request.send_response(206)
            request.send_header("Content-Type", content_type)
            request.send_header("Accept-Ranges", "bytes")
            request.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
            request.send_header("Content-Length", str(length))
            request.end_headers()
            if not head_only:
                with open(media, "rb") as fh:
                    fh.seek(start)
                    remaining = length
                    while remaining > 0:
                        chunk = fh.read(min(65536, remaining))
                        if not chunk:
                            break
                        request.wfile.write(chunk)
                        remaining -= len(chunk)
            return

        request.send_response(200)
        request.send_header("Content-Type", content_type)
        request.send_header("Accept-Ranges", "bytes")
        request.send_header("Content-Length", str(file_size))
        request.end_headers()
        if not head_only:
            with open(media, "rb") as fh:
                shutil.copyfileobj(fh, request.wfile, length=65536)

    def _open_studio(self, request: http.server.BaseHTTPRequestHandler) -> None:
        content_length = request.headers.get("Content-Length")
        body_length = 0
        if content_length is not None:
            try:
                body_length = int(content_length)
            except ValueError:
                self._send_json(request, 400, {"ok": False, "error": "非法 Content-Length"})
                return
        if body_length > MAX_REVIEW_CONFIRM_BODY_BYTES:
            self._send_json(request, 413, {"ok": False, "error": "请求内容超过 10MB"})
            return

        payload: dict[str, Any] | None = None
        if body_length > 0:
            try:
                parsed = json.loads(request.rfile.read(body_length).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(request, 400, {"ok": False, "error": "请求体不是合法 JSON"})
                return
            if not isinstance(parsed, dict):
                self._send_json(request, 400, {"ok": False, "error": "请求体必须为 JSON 对象"})
                return
            payload = parsed

        with self._confirmation_lock:
            if payload is not None and isinstance(payload.get("rows"), list) and payload["rows"]:
                try:
                    self._selection_writer(payload)
                except OSError as exc:
                    self._send_json(request, 500, {"ok": False, "error": str(exc)})
                    return
            if self._open_studio_handler is not None:
                resp = dict(self._open_studio_handler(payload))
            else:
                resp = {
                    "ok": True,
                    "handoff": "studio",
                    "saved": bool(payload and payload.get("rows")),
                }
            self.handoff_to_studio = True
            self.open_studio_response = resp
            self._send_json(request, 200, resp)
            self.confirmed.set()
            threading.Thread(
                target=self._server.shutdown,
                name="pe-review-open-studio-shutdown",
                daemon=True,
            ).start()

    def _confirm(self, request: http.server.BaseHTTPRequestHandler) -> None:
        content_length = request.headers.get("Content-Length")
        try:
            body_length = int(content_length) if content_length is not None else -1
        except ValueError:
            body_length = -1
        if body_length < 0:
            self._send_json(request, 411, {"ok": False, "error": "缺少有效 Content-Length"})
            return
        if body_length > MAX_REVIEW_CONFIRM_BODY_BYTES:
            self._send_json(request, 413, {"ok": False, "error": "确认内容超过 10MB"})
            return

        try:
            payload = json.loads(request.rfile.read(body_length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(request, 400, {"ok": False, "error": "确认内容不是合法 JSON"})
            return
        if not isinstance(payload, dict) or not isinstance(payload.get("rows"), list) or not payload["rows"]:
            self._send_json(request, 400, {"ok": False, "error": "确认内容缺少非空 rows 列表"})
            return

        with self._confirmation_lock:
            if self.confirmed.is_set():
                self._send_json(request, 200, {"ok": True})
                return
            try:
                self._selection_writer(payload)
            except OSError as exc:
                self._send_json(request, 500, {"ok": False, "error": str(exc)})
                return
            self._send_json(request, 200, {"ok": True})
            self.confirmed.set()
            threading.Thread(
                target=self._server.shutdown,
                name="pe-review-confirm-shutdown",
                daemon=True,
            ).start()

    @staticmethod
    def _send_json(
        request: http.server.BaseHTTPRequestHandler,
        status: int,
        payload: dict[str, Any],
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request.send_response(status)
        request.send_header("Content-Type", "application/json; charset=utf-8")
        request.send_header("Content-Length", str(len(body)))
        request.end_headers()
        request.wfile.write(body)
        request.wfile.flush()


def _format_srt_time(value_ms: int) -> str:
    value_ms = max(0, int(round(value_ms)))
    hours, remainder = divmod(value_ms, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds, milliseconds = divmod(remainder, 1_000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{milliseconds:03d}"


def _write_full_srt(transcript: Transcript, output_path: Path) -> None:
    lines: list[str] = []
    for index, segment in enumerate(transcript.segments, start=1):
        lines.extend(
            [
                str(index),
                f"{_format_srt_time(segment.start_ms)} --> {_format_srt_time(segment.end_ms)}",
                segment.text.strip(),
                "",
            ]
        )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text("\n".join(lines), encoding="utf-8")


def _describe_asr_runner(asr_runner: AsrRunner, *, cache_status: str = "miss") -> dict[str, Any]:
    inner = getattr(asr_runner, "inner", asr_runner)
    is_local = isinstance(inner, LocalSubprocessAsrRunner)
    mode = "local" if is_local else "cloud"
    engine = (
        str(getattr(inner, "resolved_engine", "local"))
        if is_local
        else ("video2md" if isinstance(inner, Video2mdAsrRunner) else "dashscope-qwen3-asr")
    )
    model = str(getattr(inner, "model", "") or ("fun-asr" if isinstance(inner, Video2mdAsrRunner) else ""))
    namespace = getattr(asr_runner, "cache_namespace", None) or getattr(inner, "cache_namespace", None)
    diarize = bool(getattr(inner, "diarize", getattr(inner, "diarization_enabled", False)))
    return {
        "mode": mode,
        "engine": engine,
        "model": model or None,
        "cache_namespace": str(namespace) if namespace else None,
        "diarize": diarize,
        "cache": cache_status,
    }


def ingest_media(
    project: Project,
    *,
    asr_runner: AsrRunner,
    auto_prep: bool = False,
) -> dict[str, Any]:
    source = project.source_path
    if source is None or not source.is_file():
        raise RuntimeError(f"源媒体不存在：{source}")

    warnings: list[str] = []
    prep_outputs: dict[str, Any] = {}
    audio_source = source
    video_source = source

    project.set_stage("probing", "读取媒体信息")
    if auto_prep:
        try:
            probe = probe_media(source)
            if probe.has_video and probe.hdr_kind != "sdr":
                project.set_stage("prepping", f"检测到 {probe.hdr_kind} HDR，正在自动转 bt709 SDR")
                sdr_path = project.dir / "prep" / f"{source.stem}-sdr.mp4"
                hdr_res = convert_hdr_to_sdr(source, sdr_path, method="auto")
                video_source = Path(hdr_res.output_path)
                prep_outputs["hdr_sdr_video"] = str(video_source)
                prep_outputs["hdr_method"] = hdr_res.method
                warnings.extend(hdr_res.warnings)
                state = project.read_state()
                src_meta = dict(state.get("source") or {})
                src_meta.setdefault("original_path", str(source))
                src_meta.setdefault("audio_path", str(source))
                src_meta["path"] = str(video_source)
                src_meta["is_hdr_input"] = True
                prep_list = list(src_meta.get("prep_applied") or [])
                if "hdr_to_sdr" not in prep_list:
                    prep_list.append("hdr_to_sdr")
                src_meta["prep_applied"] = prep_list
                project.update_state(source=src_meta)
        except Exception as exc:  # noqa: BLE001 - auto-prep 失败记录告警但不破坏原流程
            warnings.append(f"auto-prep 前置检查/转码告警：{exc}")

    duration_ms = ffprobe_duration_ms(video_source)
    project.update_state(duration_ms=duration_ms)

    project.set_stage("extracting_audio", "提取 16kHz 分析音频")
    if not project.analysis_wav_path.exists():
        # 音频始终从原始母片提取，规避 avconvert AAC -44ms 预滚漂移
        extract_audio(audio_source, project.analysis_wav_path)

    project.set_stage("transcribing", "语音识别中")
    transcribe_kwargs: dict[str, Any] = {"source_video": str(video_source)}
    if project.analysis_wav_path.is_file() and _accepts_kwarg(asr_runner.transcribe, "analysis_wav"):
        transcribe_kwargs["analysis_wav"] = project.analysis_wav_path
    converted = asr_runner.transcribe(audio_source, project.asr_dir, **transcribe_kwargs)
    cache_status = str(converted.get("cache") or "miss")
    if cache_status == "hit":
        _progress("复用已有字幕（内容指纹命中）")
    write_json(project.transcript_path, converted["transcript"])
    write_json(project.vad_path, converted["vad"])
    transcript = load_transcript(project.transcript_path)
    full_srt_path = project.dir / f"{source.stem}.srt"
    _write_full_srt(transcript, full_srt_path)
    asr_meta = _describe_asr_runner(asr_runner, cache_status=cache_status)
    asr_meta["segment_count"] = len(transcript.segments)
    project.update_state(asr=asr_meta)
    project.set_stage("ready", "字幕就绪，可以开始剪辑")

    outputs: dict[str, Any] = {
        "transcript": str(project.transcript_path),
        "vad": str(project.vad_path),
        "full_srt": str(full_srt_path),
        "analysis_wav": str(project.analysis_wav_path),
        **prep_outputs,
    }
    return {
        "outputs": outputs,
        "warnings": warnings,
    }


def run_select(
    project: Project,
    *,
    selector: AiSelector,
    brief: str = "",
    target_duration: str = "",
    redline_path: str | Path | None = None,
    cut: str = "default",
) -> dict[str, Any]:
    if not selector.available():
        raise RuntimeError("缺少 LLM API Key，无法运行 AI 选段")
    if not project.transcript_path.is_file():
        raise RuntimeError(f"字幕文件不存在：{project.transcript_path}")

    transcript = load_transcript(project.transcript_path)
    suggestion = selector.suggest(
        transcript,
        "koubo_tighten",
        brief=brief or "",
        target_duration=target_duration or "",
    )
    suggestion_path = save_suggestion(project.ai_dir, suggestion)
    keeps = set(suggestion.payload.get("keep_segment_ids") or [])
    decisions = {
        str(item["segment_id"]): item
        for item in (suggestion.payload.get("decisions") or [])
        if isinstance(item, dict) and item.get("segment_id") is not None
    }
    rows = [
        {"id": segment.id, "checked": segment.id in keeps, "text": segment.text}
        for segment in transcript.segments
    ]
    edl_path = project.write_edl(
        cut,
        {
            "rows": rows,
            "source": "cli_select",
            "reasons_available": bool(decisions),
        },
    )

    state = project.read_state()
    ai_state = state.get("ai") or {}
    ai_state["koubo_tighten"] = {
        "status": "done",
        "file": str(suggestion_path),
        "warnings": list(suggestion.warnings),
    }
    project.update_state(ai=ai_state)

    outputs = {
        "suggestion": str(suggestion_path),
        "selection": str(edl_path),
    }
    if redline_path is not None:
        target = Path(redline_path).expanduser()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            render_redline_markdown(transcript, keeps, decisions),
            encoding="utf-8",
        )
        outputs["redline"] = str(target)

    return {"outputs": outputs, "warnings": list(suggestion.warnings)}


def run_review(
    project: Project,
    *,
    out_path: str | Path | None = None,
    serve: bool = False,
    timeout_seconds: int = 1800,
    open_browser: bool = False,
    cut: str = "default",
) -> dict[str, Any]:
    if not project.transcript_path.is_file():
        raise RuntimeError(f"字幕文件不存在：{project.transcript_path}")

    transcript = load_transcript(project.transcript_path)
    selection = project.read_edl(cut)
    order: list[str] | None = None
    if selection:
        rows = selection.get("rows")
        if not isinstance(rows, list):
            raise ValueError(f"EDL 缺少 rows：{project.cut_dir(cut) / 'edl.json'}")
        raw_order = selection.get("order")
        if isinstance(raw_order, list):
            order = [str(segment_id) for segment_id in raw_order]
            ordered_ids = set(order)
            for row in rows:
                if isinstance(row, dict):
                    row["checked"] = str(row.get("id")) in ordered_ids
    else:
        rows = [
            {"id": segment.id, "checked": True, "text": segment.text}
            for segment in transcript.segments
        ]

    decisions: dict[str, dict[str, Any]] | None = None
    try:
        tighten = (project.read_state().get("ai") or {}).get("koubo_tighten") or {}
        if tighten.get("status") == "done" and tighten.get("file"):
            suggestion = read_json(tighten["file"])
            decision_rows = suggestion.get("decisions")
            if isinstance(decision_rows, list):
                decisions = {
                    str(item["segment_id"]): item
                    for item in decision_rows
                    if isinstance(item, dict) and item.get("segment_id") is not None
                }
    except Exception:  # noqa: BLE001 - AI 理由缺失不影响人工确认页生成。
        decisions = None

    semantic_items: list[dict[str, Any]] | None = None
    sem_path = project.cut_dir(cut) / "semantic_review.json"
    if sem_path.is_file():
        try:
            sem_data = read_json(sem_path)
            if isinstance(sem_data, dict) and isinstance(sem_data.get("issues"), list):
                semantic_items = sem_data["issues"]
        except Exception:  # noqa: BLE001
            semantic_items = None

    retake_clusters: list[dict[str, Any]] | None = None
    retake_path = project.cut_dir(cut) / "retake_report.json"
    if retake_path.is_file():
        try:
            retake_data = read_json(retake_path)
            if isinstance(retake_data, dict):
                raw_clusters = retake_data.get("clusters") or retake_data.get("matches")
                if isinstance(raw_clusters, list):
                    retake_clusters = raw_clusters
        except Exception:  # noqa: BLE001
            retake_clusters = None

    state = project.read_state()
    pacing_speed = float((state.get("pacing") or {}).get("speed") or 1.0)
    serve_media: Path | None = None
    if project.analysis_wav_path.is_file():
        serve_media = project.analysis_wav_path
    elif project.source_path is not None and project.source_path.is_file():
        serve_media = project.source_path

    cut_dir = project.cut_dir(cut)
    cut_dir.mkdir(parents=True, exist_ok=True)
    # 自动生成/同步 Gate 1 封面确认单（独立 cover_brief.md + Gate 1 HTML 封面面板）
    from .cover_brief import (
        build_cover_brief_candidates,
        load_cover_selection,
        load_template_sample_data_uris,
        render_cover_brief_markdown,
        save_cover_selection,
    )

    existing_cover_sel = load_cover_selection(cut_dir)
    custom_samples: dict[str, str] = {}
    sample_dir = cut_dir / "cover_samples"
    if sample_dir.is_dir():
        for tid in ("scene-dual-blue", "poster-cutout-blue"):
            for ext in (".png", ".jpg", ".jpeg", ".svg"):
                cand = sample_dir / f"{tid}{ext}"
                if cand.is_file():
                    custom_samples[tid] = str(cand)
                    break

    review_brand_profile: dict[str, Any] | None = None
    try:
        review_brand_profile = load_brand_profile(project_dir=cut_dir)
    except Exception:
        review_brand_profile = None

    cover_brief = build_cover_brief_candidates(
        transcript.segments,
        project_title=str(state.get("title") or project.id),
        existing_selection=existing_cover_sel,
        custom_samples=custom_samples,
        brand_profile=review_brand_profile,
        source_video=project.source_path,
    )
    cover_brief_md_path = cut_dir / "cover_brief.md"
    if not cover_brief_md_path.is_file() or existing_cover_sel is not None:
        cover_brief_md_path.write_text(
            render_cover_brief_markdown(
                cover_brief,
                cut_dir=cut_dir,
                repo_root=_REPO_ROOT,
                confirmed=existing_cover_sel is not None,
            ),
            encoding="utf-8",
        )
    cover_brief_for_html = dict(cover_brief)
    cover_brief_for_html["sample_data_uris"] = load_template_sample_data_uris(
        _REPO_ROOT, custom_samples=custom_samples
    )

    common_review_kwargs: dict[str, Any] = {
        "order": order,
        "semantic_items": semantic_items,
        "retake_clusters": retake_clusters,
        "pacing_speed": pacing_speed,
        "project_id": project.id,
        "cut_name": cut,
        "cover_brief": cover_brief_for_html,
    }

    target = Path(out_path).expanduser() if out_path is not None else cut_dir / "review.html"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        _render_review_html_safe(transcript, rows, decisions, **common_review_kwargs),
        encoding="utf-8",
    )
    outputs: dict[str, Any] = {
        "review_html": str(target),
        "cover_brief_md": str(cover_brief_md_path),
    }
    if not serve:
        if open_browser:
            webbrowser.open(target.resolve().as_uri())
        return {"outputs": outputs, "warnings": []}

    if timeout_seconds <= 0:
        raise ValueError("确认超时时间必须大于 0 秒")
    confirmation_page = _render_review_html_safe(
        transcript,
        rows,
        decisions,
        confirm_url="/confirm",
        media_url="/media/source" if serve_media is not None else None,
        open_studio_url="/open-studio",
        **common_review_kwargs,
    )
    studio_command = f"pe studio {project.id} --open"

    def _on_review_confirm(confirmed: dict[str, Any]) -> None:
        project.write_edl(cut, confirmed)
        if isinstance(confirmed.get("cover_selection"), dict):
            save_cover_selection(
                cut_dir,
                confirmed["cover_selection"],
                brief=cover_brief,
                repo_root=_REPO_ROOT,
                confirmed=True,
            )

    def _on_open_studio(payload: dict[str, Any]) -> dict[str, Any]:
        if isinstance(payload.get("cover_selection"), dict):
            save_cover_selection(
                cut_dir,
                payload["cover_selection"],
                brief=cover_brief,
                repo_root=_REPO_ROOT,
                confirmed=True,
            )
        return {
            "ok": True,
            "handoff": "studio",
            "project_id": project.id,
            "cut": cut,
            "saved": bool(payload and isinstance(payload.get("rows"), list) and payload["rows"]),
            "studio_command": studio_command,
            "message": f"已保存当前剪辑调整，请运行 `{studio_command}` 进入完整版 Studio 工作台。",
        }

    server = _ReviewConfirmationServer(
        confirmation_page,
        _on_review_confirm,
        media_path=serve_media,
        open_studio_handler=_on_open_studio,
    )
    server.start()
    _progress(f"[{project.id}] 确认页面：{server.url}")
    _progress("在网页里确认后我会自动继续")
    try:
        if open_browser:
            webbrowser.open(server.url)
        if not server.confirmed.wait(timeout_seconds):
            timeout_label = f"{timeout_seconds:g}"
            raise RuntimeError(
                f"确认超时（{timeout_label}s）：可在页面点“下载 selection.json”后手动覆盖 "
                f"workspace/{project.id}/cuts/{cut}/edl.json"
            )
    finally:
        server.close()

    outputs.update({"selection": str(project.cut_dir(cut) / "edl.json"), "confirmed": True})
    if server.handoff_to_studio:
        outputs["handoff_to_studio"] = True
        outputs["studio_command"] = studio_command
    return {"outputs": outputs, "warnings": []}


def _apply_speed_to_video(
    input_video: Path,
    output_video: Path,
    *,
    speed: float,
    has_video: bool,
    has_audio: bool,
    include_audio: bool = True,
    timeout_seconds: int = 1800,
) -> None:
    ffmpeg = resolve_media_tool("ffmpeg")
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-y", "-i", str(input_video)]
    vf = build_video_speed_filter(speed) if has_video else None
    af = build_audio_speed_filter(speed) if (has_audio and include_audio) else None
    if has_video:
        if vf:
            cmd.extend(["-vf", vf])
        enc = pick_video_encoder(ffmpeg)
        cmd.extend(["-c:v", enc])
        if enc == "libx264":
            cmd.extend(["-preset", "fast", "-crf", "18"])
        elif enc == "h264_videotoolbox":
            cmd.extend(["-q:v", "65"])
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
    else:
        cmd.append("-vn")

    if has_audio and include_audio:
        if af:
            cmd.extend(["-af", af])
        cmd.extend(["-c:a", "aac", "-b:a", "256k", "-ar", "48000", "-ac", "2"])
    else:
        cmd.append("-an")

    cmd.extend(["-movflags", "+faststart", str(output_video)])
    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout_seconds,
    )
    if proc.returncode != 0 or not output_video.is_file():
        tail = "\n".join((proc.stderr or "").strip().splitlines()[-10:])
        raise RuntimeError(f"保音高微加速转码失败（speed={speed}, exit {proc.returncode}）：{tail}")


def _encode_pcm_to_aac(
    assembled_wav: Path,
    output_m4a: Path,
    *,
    target_duration_s: float,
    timeout_seconds: int = 600,
) -> None:
    ffmpeg = resolve_media_tool("ffmpeg")
    af = f"apad,atrim=duration={max(0.05, target_duration_s):.9f},asetpts=N/SR/TB"
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(assembled_wav),
        "-af",
        af,
        "-vn",
        "-c:a",
        "aac",
        "-b:a",
        "256k",
        "-ar",
        "48000",
        "-ac",
        "2",
        str(output_m4a),
    ]
    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout_seconds,
    )
    if proc.returncode != 0 or not output_m4a.is_file():
        tail = "\n".join((proc.stderr or "").strip().splitlines()[-10:])
        raise RuntimeError(f"48kHz PCM 拼轨 AAC 编码失败（exit {proc.returncode}）：{tail}")


def _mux_video_and_audio(
    video_path: Path,
    audio_path: Path,
    output_path: Path,
    *,
    timeout_seconds: int = 600,
) -> None:
    ffmpeg = resolve_media_tool("ffmpeg")
    tmp_out = output_path.with_name(f".{output_path.stem}.mux{output_path.suffix}")
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(video_path),
        "-i",
        str(audio_path),
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-c:v",
        "copy",
        "-c:a",
        "copy",
        "-shortest",
        "-movflags",
        "+faststart",
        str(tmp_out),
    ]
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout_seconds,
        )
        if proc.returncode != 0 or not tmp_out.is_file():
            tail = "\n".join((proc.stderr or "").strip().splitlines()[-10:])
            raise RuntimeError(f"音视频母带合轨失败（exit {proc.returncode}）：{tail}")
        os.replace(tmp_out, output_path)
    finally:
        if tmp_out.exists():
            try:
                tmp_out.unlink()
            except OSError:
                pass


def run_export(
    project: Project,
    *,
    strategy: str = "hybrid_valley",
    out_dir: str | Path | None = None,
    cut: str = "default",
    mode: str | None = None,
    speed: float = 1.0,
    max_gap: int | None = None,
    max_intra_gap: int | None = None,
    normalize: bool = False,
    target_lufs: float = -16.0,
    true_peak: float = -3.0,
    pcm_crossfade: float | None = None,
    qa_mode: str = "none",
    brand_id: str | None = None,
    qa_asr_runner: AsrRunner | None = None,
    denoise: str = "off",
    denoise_mix: float = 0.90,
) -> dict[str, Any]:
    source = project.source_path
    if source is None or not source.is_file():
        raise RuntimeError(f"源媒体不存在：{source}")
    if not project.transcript_path.is_file():
        raise RuntimeError(f"字幕文件不存在：{project.transcript_path}")

    spd = validate_speed(speed)
    if abs(spd - 1.0) > 1e-6:
        effective_mode: str | None = validate_speed_with_mode(spd, mode)
    else:
        effective_mode = mode

    if qa_mode not in QA_MODES:
        raise ValueError(f"未知导出回检模式：{qa_mode!r}（允许 fast | full | none）")
    if denoise not in EXPORT_DENOISE_MODES:
        raise ValueError(f"未知降噪模式：{denoise!r}")
    denoise_mix = validate_denoise_mix(denoise_mix)

    base = load_transcript(project.transcript_path)
    transcript = Transcript(
        source_video=str(source),
        duration_ms=base.duration_ms,
        selected_segment_ids=base.selected_segment_ids,
        segments=base.segments,
    )
    selection = project.read_edl(cut)
    rows = selection.get("rows")
    if not isinstance(rows, list):
        raise ValueError(f"EDL 缺少 rows：{project.cut_dir(cut) / 'edl.json'}")

    warnings: list[str] = []
    effective_strategy = strategy
    frames = []
    if (strategy in FRAME_STRATEGIES or max_gap is not None or max_intra_gap is not None) and project.analysis_wav_path.exists():
        frames = load_rms_frames(project.analysis_wav_path, frame_ms=10)
    if strategy in FRAME_STRATEGIES and not frames:
        effective_strategy = "token_padding"
        warnings.append(
            f"切点策略 {strategy} 缺少可用 RMS 数据，已回退到 token_padding"
        )

    edited, plan = build_plan_from_selection(
        transcript,
        selection,
        strategy=effective_strategy,
        frames=frames,
        vad=None,
    )
    plan.pop("groups", None)

    gap_stats: dict[str, Any] | None = None
    if max_gap is not None or max_intra_gap is not None:
        if frames:
            gap_cfg = GapCompactConfig(
                max_inter_gap_ms=int(max_gap) if max_gap is not None else 280,
                max_intra_gap_ms=int(max_intra_gap) if max_intra_gap is not None else 180,
                compact_intra_sentence=True,
            )
            plan, gap_stats = compact_plan_gaps(plan, frames, config=gap_cfg, transcript=edited)
        else:
            warnings.append("缺少 16kHz 分析音频 RMS 数据，已跳过句间/句内死气压实")

    clip_plan_path = project.cut_clip_plan_path(cut)
    write_json(clip_plan_path, plan)

    stamp = time.strftime("%Y%m%d-%H%M%S")
    if denoise != "off":
        # 同一秒内重跑降噪，仍保留各次交付文件和对应的哈希。
        stamp = f"{stamp}-{uuid4().hex[:8]}"
    exports_dir = project.cut_exports_dir(cut)
    output_video = exports_dir / f"edited-{stamp}.mp4"
    output_srt = exports_dir / f"edited-{stamp}.srt"
    versioned_handoff = exports_dir / f"handoff-{stamp}.json"
    latest_handoff = project.cut_dir(cut) / "handoff.json"
    work_dir = exports_dir / f"segments-{stamp}"

    use_speed = abs(spd - 1.0) > 1e-6
    use_pcm_master = bool(normalize or pcm_crossfade is not None)
    audio_master_result: AudioMasterResult | None = None
    denoise_result: dict[str, Any] | None = None

    try:
        work_dir.mkdir(parents=True, exist_ok=True)
        stage_video = (work_dir / "stage_cut.mp4") if (use_speed or use_pcm_master) else output_video
        manifest = export_video_plan(
            source,
            plan,
            stage_video,
            work_dir=work_dir / "cut_work",
            mode=effective_mode,
        )
        # direct-copy 会在成功自检后把真实切点写入内存计划，必须同步到工作区。
        write_json(clip_plan_path, plan)

        current_video = stage_video
        stage_probe = probe_media(stage_video)

        if use_speed:
            paced_video = (work_dir / "stage_paced.mp4") if use_pcm_master else output_video
            _apply_speed_to_video(
                current_video,
                paced_video,
                speed=spd,
                has_video=stage_probe.has_video,
                has_audio=stage_probe.has_audio,
                include_audio=not use_pcm_master,
            )
            current_video = paced_video

        if use_pcm_master:
            state = project.read_state()
            src_meta = state.get("source") if isinstance(state.get("source"), dict) else {}
            audio_src_path = Path(
                str(src_meta.get("audio_path") or src_meta.get("original_path") or source)
            )
            audio_src_probe = probe_media(audio_src_path) if audio_src_path.is_file() else None
            if audio_src_probe is not None and audio_src_probe.has_audio:
                fade_ms = float(pcm_crossfade) if pcm_crossfade is not None else 6.0
                pcm48_wav = ensure_source_pcm48k(audio_src_path, project.dir / "audio_48k.wav")
                ranges = list(plan.get("actual_ranges") or plan.get("ranges") or [])
                assembled_wav = assemble_pcm_segments(
                    pcm48_wav,
                    ranges,
                    work_dir / "assembled_48k.wav",
                    fade_ms=fade_ms,
                    speed=spd,
                    work_dir=work_dir / "pcm_work",
                )
                if denoise != "off":
                    denoise_result = enhance_export_audio(assembled_wav, mode=denoise, mix=denoise_mix)
                target_dur_s = max(0.05, ffprobe_duration_ms(current_video) / 1000.0)
                master_m4a = work_dir / "master.m4a"
                if normalize:
                    master_cfg = AudioMasterConfig(
                        fade_ms=fade_ms,
                        target_lufs=float(target_lufs),
                        true_peak_dbtp=float(true_peak),
                    )
                    try:
                        audio_master_result = master_audio_linear(
                            assembled_wav,
                            master_m4a,
                            target_duration_s=target_dur_s,
                            config=master_cfg,
                            work_dir=work_dir / "master_work",
                        )
                        warnings.extend(audio_master_result.warnings)
                    except ValueError as exc:
                        warnings.append(f"母带响度归一化跳过：{exc}")
                        _encode_pcm_to_aac(assembled_wav, master_m4a, target_duration_s=target_dur_s)
                else:
                    _encode_pcm_to_aac(assembled_wav, master_m4a, target_duration_s=target_dur_s)

                if stage_probe.has_video:
                    _mux_video_and_audio(current_video, master_m4a, output_video)
                else:
                    shutil.copy2(master_m4a, output_video)
            else:
                warnings.append("源媒体不含音轨，已跳过 48kHz PCM 音频母带")
                if current_video != output_video:
                    shutil.copy2(current_video, output_video)

        if denoise != "off" and denoise_result is None:
            denoise_result = enhance_export_audio(output_video, mode=denoise, mix=denoise_mix)
        if denoise_result and denoise_result.get("error"):
            warnings.append(f"已保留原音轨，降噪失败：{denoise_result['error']}")

        if use_speed:
            write_retimed_srt(edited, plan, output_srt, speed=spd)
        else:
            write_srt(edited, plan, output_srt)

        sem_result: dict[str, Any] | None = None
        sem_path = project.cut_dir(cut) / "semantic_review.json"
        if sem_path.is_file():
            try:
                loaded_sem = read_json(sem_path)
                if isinstance(loaded_sem, dict):
                    sem_result = loaded_sem
            except Exception:  # noqa: BLE001
                sem_result = None

        handoff_payload = build_handoff_v1(
            project,
            cut=cut,
            edited_transcript=edited,
            clip_plan=plan,
            output_video=output_video,
            output_srt=output_srt,
            speed=spd,
            audio_master=audio_master_result,
            semantic_review_result=sem_result,
            brand_id=brand_id,
            max_inter_gap_ms=max_gap,
            max_intra_gap_ms=max_intra_gap,
            command="pe export",
        )
        write_handoff_v1(handoff_payload, versioned_handoff, latest_handoff)

        qa_report: dict[str, Any] | None = None
        qa_report_path: Path | None = None
        if qa_mode in {"fast", "full"}:
            qa_report = run_export_qa(
                output_video,
                handoff=handoff_payload,
                mode=qa_mode,  # type: ignore[arg-type]
                asr_runner=(qa_asr_runner if qa_mode == "full" else None),
                work_dir=work_dir / "qa_work",
            )
            qa_report_path = project.cut_dir(cut) / "qa_report.json"
            atomic_write_json(qa_report_path, qa_report)
            qc_update = {**qa_report, "report_path": str(qa_report_path)}
            update_handoff_qc(latest_handoff, machine_qc=qc_update)
            update_handoff_qc(versioned_handoff, machine_qc=qc_update)
            warnings.extend(qa_report.get("warnings") or [])
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)

    final_duration_ms = ffprobe_duration_ms(output_video) if output_video.is_file() else manifest.get("duration_ms")
    completed_at = time.strftime("%Y-%m-%dT%H:%M:%S")
    export_state: dict[str, Any] = {
        "status": "done",
        "cut": cut,
        "video": str(output_video),
        "srt": str(output_srt),
        "handoff": str(latest_handoff),
        "duration_ms": final_duration_ms,
        "range_count": manifest.get("range_count"),
        "speed": spd,
        "brand_id": brand_id,
        "completed_at": completed_at,
    }
    if audio_master_result is not None:
        export_state["audio"] = audio_master_result.to_dict()
    if denoise_result is not None:
        export_state["denoise"] = denoise_result
    if qa_report is not None:
        export_state["qa"] = {
            "status": qa_report["status"],
            "mode": qa_report["mode"],
            "decode_ok": qa_report["decode_ok"],
            "loudness_ok": qa_report.get("loudness_ok"),
            "checked_at": qa_report.get("checked_at"),
            "report_path": str(qa_report_path),
        }
    prev_state = project.read_state()
    exports_by_cut = dict(prev_state.get("exports_by_cut") or {})
    exports_by_cut[cut] = dict(export_state)
    project.update_state(export=export_state, exports_by_cut=exports_by_cut, pacing={"speed": spd})

    outputs: dict[str, Any] = {
        "clip_plan": str(clip_plan_path),
        "video": str(output_video),
        "srt": str(output_srt),
        "handoff": str(latest_handoff),
        "handoff_versioned": str(versioned_handoff),
        "reordered": bool(plan.get("reordered")),
        "speed": spd,
    }
    if gap_stats is not None:
        outputs["gap_compact"] = gap_stats
    if audio_master_result is not None:
        outputs["audio_master"] = audio_master_result.to_dict()
    if denoise_result is not None:
        outputs["denoise"] = denoise_result
    if qa_report is not None and qa_report_path is not None:
        outputs["qa_report"] = str(qa_report_path)
        outputs["qa_status"] = qa_report["status"]
    if out_dir is not None:
        target_dir = Path(out_dir).expanduser().resolve()
        target_dir.mkdir(parents=True, exist_ok=True)
        copied_video = target_dir / output_video.name
        copied_srt = target_dir / output_srt.name
        copied_handoff = target_dir / versioned_handoff.name
        if copied_video.resolve() != output_video.resolve():
            shutil.copy2(output_video, copied_video)
        if copied_srt.resolve() != output_srt.resolve():
            shutil.copy2(output_srt, copied_srt)
        if copied_handoff.resolve() != versioned_handoff.resolve():
            latest_doc = read_json(versioned_handoff)
            relocated = relocate_handoff_v1(
                latest_doc,
                target_dir=target_dir,
                video_path=copied_video,
                srt_path=copied_srt,
            )
            write_handoff_v1(relocated, copied_handoff)
        outputs["copied_video"] = str(copied_video)
        outputs["copied_srt"] = str(copied_srt)
        outputs["copied_handoff"] = str(copied_handoff)

    return {"outputs": outputs, "warnings": warnings}


def run(
    project: Project,
    *,
    asr_runner: AsrRunner,
    selector: AiSelector,
    brief: str = "",
    target_duration: str = "",
    strategy: str = "hybrid_valley",
    redline_path: str | Path | None = None,
    out_dir: str | Path | None = None,
    cut: str = "default",
    mode: str | None = None,
    auto_prep: bool = False,
    speed: float = 1.0,
    max_gap: int | None = None,
    max_intra_gap: int | None = None,
    normalize: bool = False,
    target_lufs: float = -16.0,
    true_peak: float = -3.0,
    pcm_crossfade: float | None = None,
    qa_mode: str = "none",
    brand_id: str | None = None,
    qa_asr_runner: AsrRunner | None = None,
) -> dict[str, Any]:
    ingest_result = ingest_media(project, asr_runner=asr_runner, auto_prep=auto_prep)
    select_result = run_select(
        project,
        selector=selector,
        brief=brief,
        target_duration=target_duration,
        redline_path=redline_path,
        cut=cut,
    )
    effective_qa_asr = (
        qa_asr_runner
        if qa_asr_runner is not None
        else (asr_runner if qa_mode == "full" else None)
    )
    export_result = run_export(
        project,
        strategy=strategy,
        out_dir=out_dir,
        cut=cut,
        mode=mode,
        speed=speed,
        max_gap=max_gap,
        max_intra_gap=max_intra_gap,
        normalize=normalize,
        target_lufs=target_lufs,
        true_peak=true_peak,
        pcm_crossfade=pcm_crossfade,
        qa_mode=qa_mode,
        brand_id=brand_id,
        qa_asr_runner=effective_qa_asr,
    )
    outputs = {
        **ingest_result["outputs"],
        **select_result["outputs"],
        **export_result["outputs"],
    }
    warnings = [
        *ingest_result["warnings"],
        *select_result["warnings"],
        *export_result["warnings"],
    ]
    return {"outputs": outputs, "warnings": warnings}


def _add_shared_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--workspace", default="workspace", help="项目工作区目录")
    parser.add_argument("--json", action="store_true", dest="json_output", help="输出 JSON manifest")


def _add_asr_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--asr-mode",
        choices=ASR_MODES,
        default=None,
        help="ASR 模式：cloud（默认）/ local（本地离线）/ auto（无 Key 自动切本地）",
    )
    parser.add_argument(
        "--local-engine",
        choices=LOCAL_ASR_ENGINES,
        default=None,
        help="本地 ASR 引擎：auto / mlx-qwen3 / sherpa-paraformer",
    )
    parser.add_argument("--local-model", default=None, help="本地 ASR 模型名或本地目录")
    parser.add_argument(
        "--diarize",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="开关说话人分离（--diarize / --no-diarize）",
    )
    parser.add_argument("--vocab", default=None, help="热词文件或逗号分隔专名列表")


def _add_export_v2_arguments(parser: argparse.ArgumentParser, *, default_qa: str = "fast") -> None:
    parser.add_argument(
        "--speed",
        type=float,
        default=1.0,
        help="保音高微加速倍率（1.0–1.5，默认 1.0）",
    )
    parser.add_argument(
        "--max-gap",
        type=int,
        default=None,
        metavar="MS",
        help="句间静音压实上限毫秒数（如 280）",
    )
    parser.add_argument(
        "--max-intra-gap",
        "--in-sentence-gap",
        dest="max_intra_gap",
        type=int,
        default=None,
        metavar="MS",
        help="句内静音压实上限毫秒数（如 180）",
    )
    parser.add_argument(
        "--normalize",
        action="store_true",
        help="启用 48kHz PCM 拼轨与两遍 ebur128 广电静态线性母带响度（-16 LUFS / -3 dBTP）",
    )
    parser.add_argument(
        "--target-lufs",
        type=float,
        default=-16.0,
        help="母带目标综合响度 LUFS（默认：-16.0）",
    )
    parser.add_argument(
        "--true-peak",
        type=float,
        default=-3.0,
        help="母带真峰值上限 dBTP（默认：-3.0）",
    )
    parser.add_argument(
        "--pcm-crossfade",
        "--fade-ms",
        dest="pcm_crossfade",
        type=float,
        default=None,
        metavar="MS",
        help="48kHz PCM 样本级拼轨微淡毫秒数（如 6.0）",
    )
    parser.add_argument(
        "--qa",
        choices=QA_MODES,
        default=default_qa,
        help=f"导出后自动回检模式：fast / full / none（默认：{default_qa}）",
    )
    parser.add_argument("--brand", default=None, help="关联品牌配置名（写入 handoff.json）")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pe", description="文字剪视频的无头批处理 CLI")
    parser.add_argument(
        "--version",
        action="version",
        version=get_version_info()["display"],
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    transcribe = subparsers.add_parser("transcribe", help="批量转写视频")
    transcribe.add_argument("videos", nargs="+", metavar="VIDEO")
    transcribe.add_argument("--name", default=None, help="项目名称")
    transcribe.add_argument("--auto-prep", action="store_true", help="转写前自动检测 HDR 并转 SDR")
    _add_asr_arguments(transcribe)
    _add_shared_arguments(transcribe)

    select = subparsers.add_parser("select", help="为已有项目生成 AI 选段")
    select.add_argument("projects", nargs="*", metavar="PROJECT")
    select.add_argument("--all", action="store_true", help="处理工作区内全部项目")
    select.add_argument("--brief", default="", help="选段补充要求")
    select.add_argument("--target-duration", default="", help="目标时长")
    select.add_argument("--cut", default="default", help="目标 Cut（默认：default）")
    select.add_argument("--prompts-dir", default=str(DEFAULT_PROMPTS_DIR), help="提示词目录")
    select_redline = select.add_mutually_exclusive_group()
    select_redline.add_argument("--redline", default=None, metavar="PATH", help="单项目修订文件")
    select_redline.add_argument("--redline-dir", default=None, metavar="DIR", help="批量修订文件目录")
    _add_shared_arguments(select)

    review = subparsers.add_parser("review", help="生成交互式剪辑确认 HTML")
    review.add_argument("projects", nargs="*", metavar="PROJECT")
    review.add_argument("--all", action="store_true", help="处理工作区内全部项目")
    review.add_argument("--out", default=None, metavar="PATH", help="单项目 HTML 输出路径")
    review.add_argument("--serve", action="store_true", help="启动本机确认服务并等待网页确认")
    review.add_argument(
        "--timeout",
        type=int,
        default=1800,
        metavar="SECONDS",
        help="--serve 的确认等待秒数（默认：1800）",
    )
    review.add_argument("--open", action="store_true", help="生成后在浏览器中打开")
    review.add_argument("--cut", default="default", help="目标 Cut（默认：default）")
    _add_shared_arguments(review)

    export = subparsers.add_parser("export", help="批量导出已有项目")
    export.add_argument("projects", nargs="*", metavar="PROJECT")
    export.add_argument("--all", action="store_true", help="处理工作区内全部项目")
    export.add_argument("--strategy", default="hybrid_valley", help="切点策略")
    export.add_argument("--mode", choices=EXPORT_MODES, default=None, help="导出模式")
    export.add_argument("--out", default=None, metavar="DIR", help="额外复制导出文件到此目录")
    export.add_argument("--cut", default="default", help="目标 Cut（默认：default）")
    export.add_argument("--denoise", choices=EXPORT_DENOISE_MODES, default="off", help="导出人声降噪（默认关闭）")
    export.add_argument("--denoise-mix", type=_denoise_mix_arg, default=0.90, help="降噪混合比例（0–1，默认 0.90）")
    _add_export_v2_arguments(export, default_qa="fast")
    _add_shared_arguments(export)

    enhance = subparsers.add_parser("enhance-audio", help="独立评估底噪或增强人声音轨")
    enhance.add_argument("input", metavar="INPUT")
    enhance.add_argument("--out", metavar="OUTPUT", help="输出 .wav 或 .mp4")
    enhance.add_argument("--mode", choices=ENHANCE_MODES, default="auto", help="降噪模式（默认自动）")
    enhance.add_argument("--mix", type=_denoise_mix_arg, default=0.90, help="降噪混合比例（0–1）")
    enhance.add_argument("--polish-eq", action=argparse.BooleanOptionalAction, default=True, help="人声均衡与动态润色")
    enhance.add_argument("--probe-only", action="store_true", help="仅评估底噪，无需 --out")
    enhance.add_argument("--json", action="store_true", dest="json_output", help="输出 JSON manifest")

    run_parser = subparsers.add_parser("run", help="批量执行转写、选段和导出")
    run_parser.add_argument("videos", nargs="+", metavar="VIDEO")
    run_parser.add_argument("--brief", default="", help="选段补充要求")
    run_parser.add_argument("--target-duration", default="", help="目标时长")
    run_parser.add_argument("--strategy", default="hybrid_valley", help="切点策略")
    run_parser.add_argument("--mode", choices=EXPORT_MODES, default=None, help="导出模式")
    run_parser.add_argument("--prompts-dir", default=str(DEFAULT_PROMPTS_DIR), help="提示词目录")
    run_redline = run_parser.add_mutually_exclusive_group()
    run_redline.add_argument("--redline", action="store_true", help="生成 Markdown 修订文件")
    run_redline.add_argument("--redline-dir", default=None, metavar="DIR", help="修订文件目录")
    run_parser.add_argument("--out", default=None, metavar="DIR", help="额外复制导出文件到此目录")
    run_parser.add_argument("--cut", default="default", help="目标 Cut（默认：default）")
    run_parser.add_argument("--auto-prep", action="store_true", help="转写前自动检测 HDR 并转 SDR")
    _add_asr_arguments(run_parser)
    _add_export_v2_arguments(run_parser, default_qa="fast")
    _add_shared_arguments(run_parser)

    corrections = subparsers.add_parser("corrections", help="管理字幕纠错词典")
    correction_commands = corrections.add_subparsers(
        dest="corrections_command", required=True
    )
    corrections_list = correction_commands.add_parser("list", help="列出纠错词典")
    _add_shared_arguments(corrections_list)
    corrections_add = correction_commands.add_parser("add", help="添加纠错词对")
    corrections_add.add_argument("pair", metavar="错词=>正词")
    corrections_add.add_argument("--term", action="store_true", help="标记正词为专有名词")
    _add_shared_arguments(corrections_add)

    check = subparsers.add_parser("check", help="分析已有项目的字幕质量")
    check.add_argument("project", metavar="PROJECT")
    check.add_argument("--cut", default="default", help="目标 Cut（默认：default）")
    _add_shared_arguments(check)

    fix = subparsers.add_parser("fix", help="应用字幕纠错")
    fix.add_argument("project", metavar="PROJECT")
    fix.add_argument("--cut", default="default", help="目标 Cut（默认：default）")
    fix_mode = fix.add_mutually_exclusive_group(required=True)
    fix_mode.add_argument("--dict-only", action="store_true", help="仅应用纠错词典")
    fix_mode.add_argument("--auto", action="store_true", help="运行 AI 复核并应用高置信纠错")
    fix.add_argument("--yes", action="store_true", help="不询问直接应用")
    _add_shared_arguments(fix)

    reference = subparsers.add_parser("reference", help="登记外部参考字幕")
    reference.add_argument("project", metavar="PROJECT")
    reference.add_argument("subtitle", metavar="SUBTITLE")
    reference.add_argument("--cut", default="default", help="目标 Cut（默认：default）")
    _add_shared_arguments(reference)

    undo = subparsers.add_parser("undo", help="撤销一次字幕修改")
    undo.add_argument("project", metavar="PROJECT")
    undo.add_argument("change_id", metavar="CHANGE_ID")
    undo.add_argument("--cut", default="default", help="目标 Cut（默认：default）")
    _add_shared_arguments(undo)

    cuts = subparsers.add_parser("cuts", help="列出或创建项目 Cut")
    cuts.add_argument("project", metavar="PROJECT")
    cuts.add_argument("--create", default=None, metavar="NAME", help="创建 Cut")
    cuts.add_argument("--label", default=None, help="Cut 显示名称")
    cuts.add_argument("--from", dest="cut_source", default="blank", help="blank、copy:<cut> 或 topic:<topic_id>")
    _add_shared_arguments(cuts)

    compose_parser = subparsers.add_parser("compose", help="从外部成片文稿生成 Cut")
    compose_parser.add_argument("project", metavar="PROJECT")
    compose_parser.add_argument("script", metavar="SCRIPT")
    compose_parser.add_argument("--cut", required=True, help="新建 Cut 名称")
    compose_parser.add_argument("--ai", action="store_true", help="灰区段落使用 AI 裁决")
    _add_shared_arguments(compose_parser)

    content_map = subparsers.add_parser("content-map", help="读取或分析项目内容地图")
    content_map.add_argument("project", metavar="PROJECT")
    content_map.add_argument("--analyze", action="store_true", help="同步运行 AI 内容地图分析")
    _add_shared_arguments(content_map)

    quotes = subparsers.add_parser("quotes", help="读取或分析项目金句候选")
    quotes.add_argument("project", metavar="PROJECT")
    quotes.add_argument("--analyze", action="store_true", help="同步运行 AI 金句分析")
    quotes.add_argument("--topic", default=None, metavar="TOPIC_ID", help="只分析一个已确认主题")
    _add_shared_arguments(quotes)

    budget = subparsers.add_parser("budget", help="查看时长预算或生成删减建议")
    budget.add_argument("project", metavar="PROJECT")
    budget.add_argument("--cut", required=True, help="目标 Cut")
    budget.add_argument(
        "--fit",
        choices=("strict", "complete", "keep_quotes"),
        default=None,
        help="生成指定策略的删减建议（不修改 EDL）",
    )
    _add_shared_arguments(budget)

    plan = subparsers.add_parser("plan", help="为已有项目生成新的 AI 剪辑方案")
    plan.add_argument("project", metavar="PROJECT")
    plan.add_argument(
        "--duration",
        default="3-5",
        metavar="MIN-MAX",
        help="每条成片目标分钟区间（默认：3-5）",
    )
    plan.add_argument(
        "--intent",
        default="cut_fillers,hook_first",
        help="逗号分隔的意图 key",
    )
    plan.add_argument("--brief", default="", help="自由补充剪辑意图")
    plan.add_argument(
        "--tightness",
        choices=("standard", "tight"),
        default="standard",
        help="内容压缩强度：standard（保留约 60-70%%）或 tight（紧凑干货，保留约 45-60%%）",
    )
    plan.add_argument(
        "--repeat-hook",
        action="store_true",
        help="允许把冷开场金句在正文原位置再次完整复播（默认不复播）",
    )
    split_group = plan.add_mutually_exclusive_group()
    split_group.add_argument(
        "--split",
        dest="split_topics",
        action="store_true",
        help="先按大主题拆分（默认）",
    )
    split_group.add_argument(
        "--no-split",
        dest="split_topics",
        action="store_false",
        help="整片作为单主题",
    )
    plan.set_defaults(split_topics=True)
    _add_shared_arguments(plan)

    cache = subparsers.add_parser("cache", help="管理转写内容指纹缓存")
    cache_commands = cache.add_subparsers(dest="cache_command", required=True)
    cache_backfill = cache_commands.add_parser("backfill", help="登记现有项目的转写缓存")
    cache_backfill.add_argument("--namespace", default=None, help="可选：缓存命名空间（默认按项目 ASR 元数据隔离）")
    _add_shared_arguments(cache_backfill)

    studio = subparsers.add_parser("studio", help="启动完整版 Paper Edit Studio 本地网页工作台")
    studio.add_argument(
        "project_id",
        nargs="?",
        default=None,
        metavar="PROJECT",
        help="可选：启动后自动打开的项目 ID",
    )
    studio.add_argument("--workspace", default="workspace", help="项目工作区目录")
    studio.add_argument("--host", default="127.0.0.1", help="监听地址（默认：127.0.0.1；非回环监听须配合 --auth-token 或 TALKCUT_STUDIO_TOKEN）")
    studio.add_argument("--port", type=int, default=0, help="监听端口（默认：0=自动分配）")
    studio.add_argument("--auth-token", default=None, help="可选：Studio 访问令牌（监听非回环地址时必填）")
    studio.add_argument("--open", action="store_true", help="启动后自动打开浏览器")
    studio.add_argument(
        "--feedback-url",
        default="",
        help="反馈入口地址（默认空字符串，隐藏私有反馈入口）",
    )
    studio.add_argument(
        "--prompts-dir",
        default=str(DEFAULT_PROMPTS_DIR),
        help="提示词目录",
    )

    # ---- v2 新增子命令 ----
    prep_parser = subparsers.add_parser("prep", help="前置媒体诊断与清洗（HDR/提亮/死区/同步/压缩/抽音/换封装）")
    prep_parser.add_argument("video", metavar="VIDEO")
    prep_parser.add_argument("--probe-only", "--probe", dest="probe_only", action="store_true", help="仅探针诊断，不改写文件")
    prep_parser.add_argument("--luma", action="store_true", help="探针时执行采样亮度诊断")
    prep_parser.add_argument(
        "--hdr",
        nargs="?",
        const="auto",
        default=None,
        choices=("auto", "avconvert", "ffmpeg"),
        help="将 HDR 视频转为 bt709 SDR（auto / avconvert / ffmpeg）",
    )
    prep_parser.add_argument(
        "--grade",
        "--brighten",
        dest="grade",
        nargs="?",
        const="bright-documentary",
        default=None,
        choices=("neutral", "bright-documentary", "warm-studio"),
        help="应用暗光提亮预设（neutral / bright-documentary / warm-studio）",
    )
    prep_parser.add_argument("--preview", type=float, default=None, metavar="SECONDS", help="提亮预览截取秒数")
    prep_parser.add_argument(
        "--deadzone",
        "--strip-deadzones",
        dest="deadzone",
        action="store_true",
        help="检测并粗砍超长茶歇/黑屏/静音死区",
    )
    prep_parser.add_argument("--min-deadzone", type=float, default=15.0, metavar="SECONDS", help="最短死区秒数（默认：15）")
    prep_parser.add_argument("--silence-db", type=float, default=-42.0, help="死区静音阈值 dB（默认：-42）")
    prep_parser.add_argument("--dry-run", action="store_true", help="仅检测死区不执行导出")
    prep_parser.add_argument("--sync", default=None, metavar="EXT_AUDIO", help="与外部高质量录音自动同步合轨")
    prep_parser.add_argument("--offset-ms", type=float, default=None, help="手动指定外录音频偏移毫秒数")
    prep_parser.add_argument("--max-offset", type=float, default=30.0, help="互相关最大搜索偏移秒数（默认：30）")
    prep_parser.add_argument("--keep-original-audio", action="store_true", help="同步合轨时保留原视频音轨作为第二轨")
    prep_parser.add_argument("--compress", action="store_true", help="压缩视频体积")
    prep_parser.add_argument("--crf", type=int, default=23, help="压缩 CRF 质量值（0..51，默认：23）")
    prep_parser.add_argument("--target-mb", type=float, default=None, help="目标压缩体积 MB（启用两遍码率控制）")
    prep_parser.add_argument("--max-height", type=int, default=None, help="压缩最大高度像素（如 1080 / 720）")
    prep_parser.add_argument("--extract-audio", action="store_true", help="从视频提取独立音频文件")
    prep_parser.add_argument("--format", dest="audio_format", choices=("m4a", "wav", "mp3", "flac"), default="m4a", help="抽音输出格式")
    prep_parser.add_argument("--ar", type=int, default=None, help="抽音采样率（如 16000 / 48000）")
    prep_parser.add_argument("--mono", action="store_true", help="抽音转单声道")
    prep_parser.add_argument("--remux", action="store_true", help="零重编码无损换封装")
    prep_parser.add_argument("--to", dest="remux_to", choices=("mp4", "mov", "mkv"), default="mp4", help="换封装目标格式")
    prep_parser.add_argument("--out", default=None, metavar="PATH", help="输出文件路径")
    prep_parser.add_argument("--encoder", default="auto", help="视频编码器（auto / libx264 / h264_videotoolbox）")
    _add_shared_arguments(prep_parser)

    retake_parser = subparsers.add_parser("retake-align", help="多遍重读择优（支持提词器脚本或无脚本重复检测）")
    retake_parser.add_argument("project", metavar="PROJECT")
    retake_parser.add_argument("--script", default=None, metavar="FILE", help="可选：提词器脚本文件（.md / .txt / .json）")
    retake_parser.add_argument("--cut", default="default", help="目标 Cut（默认：default）")
    retake_parser.add_argument("--min-score", type=float, default=0.60, help="有脚本模式最低匹配阈值（默认：0.60）")
    retake_parser.add_argument("--later-bonus", type=float, default=0.06, help="偏好靠后重读的递增加分（默认：0.06）")
    retake_parser.add_argument("--apply", action="store_true", help="将择优结果写回 selection/edl.json")
    _add_shared_arguments(retake_parser)

    sem_parser = subparsers.add_parser("semantic-review", help="独立语义反审员（排查 8 类语义失真，绝不改字）")
    sem_parser.add_argument("project", metavar="PROJECT")
    sem_parser.add_argument("--cut", default="default", help="目标 Cut（默认：default）")
    sem_parser.add_argument("--auto-apply", action="store_true", help="自动最小捞回被删原句 ID 并记录可撤回变更集")
    sem_parser.add_argument("--max-repairs", type=int, default=2, help="自动捞回最大迭代轮数（默认：2）")
    sem_parser.add_argument("--max-restore-ids", type=int, default=2, help="单轮最大捞回句数（默认：2）")
    sem_parser.add_argument("--max-restore-seconds", type=float, default=12.0, help="单轮最大捞回秒数（默认：12.0）")
    sem_parser.add_argument("--max-total-seconds", type=float, default=None, help="可选成片总时长上限（秒），超出仅记录报告不自动捞回")
    sem_parser.add_argument("--prompts-dir", default=str(DEFAULT_PROMPTS_DIR), help="提示词目录")
    _add_shared_arguments(sem_parser)

    qa_parser = subparsers.add_parser("qa", help="导出成片机器质检与接缝 ASR 防吃字回检")
    qa_parser.add_argument("project", metavar="PROJECT")
    qa_parser.add_argument("--cut", default="default", help="目标 Cut（默认：default）")
    qa_parser.add_argument("--mode", choices=("fast", "full"), default="fast", help="回检模式：fast / full（默认：fast）")
    qa_parser.add_argument("--video", default=None, metavar="PATH", help="显式指定待检视频路径")
    qa_parser.add_argument("--window-ms", type=int, default=1500, help="接缝短窗半径毫秒数（默认：1500）")
    qa_parser.add_argument("--max-seams", type=int, default=60, help="最大抽检接缝数（默认：60）")
    qa_parser.add_argument("--strict", action="store_true", help="warn 状态下也返回非零退出码")
    _add_asr_arguments(qa_parser)
    _add_shared_arguments(qa_parser)

    brand_parser = subparsers.add_parser("brand", help="管理品牌视觉与引擎配置（零密钥防火墙 + 显式确认写回）")
    brand_sub = brand_parser.add_subparsers(dest="brand_command", required=True)
    brand_list = brand_sub.add_parser("list", help="列出全部品牌配置")
    brand_list.add_argument("--brands-dir", default=None, help="自定义品牌目录")
    _add_shared_arguments(brand_list)

    brand_show = brand_sub.add_parser("show", help="查看品牌配置详情")
    brand_show.add_argument("name", nargs="?", default="default", metavar="NAME")
    brand_show.add_argument("--project-dir", default=None, help="可选：叠加项目级覆写目录")
    brand_show.add_argument("--brands-dir", default=None, help="自定义品牌目录")
    _add_shared_arguments(brand_show)

    brand_init = brand_sub.add_parser("init", help="初始化品牌配置文件")
    brand_init.add_argument("name", nargs="?", default="default", metavar="NAME")
    brand_init.add_argument("--display-name", default=None, help="品牌展示名称")
    brand_init.add_argument("--confirm", action="store_true", help="显式确认持久化写入")
    brand_init.add_argument("--brands-dir", default=None, help="自定义品牌目录")
    _add_shared_arguments(brand_init)

    brand_set = brand_sub.add_parser("set", help="修改品牌配置字段（强制 --confirm 且经密钥防火墙）")
    brand_set.add_argument("key", nargs="?", default=None, metavar="KEY", help="点分字段路径（如 palette.accent）")
    brand_set.add_argument("value", nargs="?", default=None, metavar="VALUE", help="字段值（自动识别 JSON 标量/对象）")
    brand_set.add_argument("--name", default="default", help="目标品牌 ID（默认：default）")
    brand_set.add_argument("--patch-json", default=None, help="可选：JSON 对象批量合并补丁")
    brand_set.add_argument("--confirm", action="store_true", help="显式确认持久化写入")
    brand_set.add_argument("--brands-dir", default=None, help="自定义品牌目录")
    _add_shared_arguments(brand_set)

    doctor_parser = subparsers.add_parser("doctor", help="体检全部工具链、双模 ASR、视觉插件与三套 Skill 同步状态")
    doctor_parser.add_argument("--init", action="store_true", help="初始化本地配置目录、默认品牌与空镜库")
    doctor_parser.add_argument("--full", action="store_true", help="输出更详细的扩展探测项")
    _add_shared_arguments(doctor_parser)

    polish_parser = subparsers.add_parser("polish", help="video-polish 成片精加工与包装管线")
    polish_sub = polish_parser.add_subparsers(dest="polish_command", required=True)

    polish_init = polish_sub.add_parser("init", help="初始化精加工项目、探测旁路文件并生成 Gate 2 编订表")
    polish_init.add_argument("target", metavar="TARGET", help="项目 ID、目录、handoff.json 或外部视频路径")
    polish_init.add_argument("--cut", default="default", help="当 TARGET 为项目 ID 时的 Cut 名")
    polish_init.add_argument("--aspect", default="9:16", help="目标画幅（9:16 / 16:9 / auto）")
    polish_init.add_argument("--framing", choices=("auto", "center", "light-director", "heavy-director"), default="auto")
    polish_init.add_argument("--brand", default=None)
    polish_init.add_argument("--brands-dir", default=None)
    polish_init.add_argument("--style", default=None, metavar="PACK_ID", help="风格包 ID（如 dense-knowledge-v2 / ceibs-cinema-restraint）")
    polish_init.add_argument("--scene", choices=sorted(SCENE_FORMATS), default=None, help="场景形态（如 solo-talking-head / multi-person-interview）")
    polish_init.add_argument("--srt", default=None)
    polish_init.add_argument("--visual-only", action="store_true")
    polish_init.add_argument(
        "--subtitle-polish",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="是否启用展示字幕自动精校（--no-subtitle-polish 可显式关闭）",
    )
    polish_init.add_argument("--workdir", default=None)
    _add_shared_arguments(polish_init)

    polish_copy = polish_sub.add_parser("copy-sheet", aliases=["copy"], help="Gate 2 画面文字编订表导出 / 回写锁版 / 校验")
    polish_copy.add_argument("target", metavar="TARGET", help="项目 ID、目录、handoff.json 或 polish_spec.json")
    polish_copy.add_argument("action", nargs="?", choices=("export", "apply", "verify"), default=None, help="子动作：export / apply / verify")
    polish_copy.add_argument("--apply", dest="do_apply", action="store_true", help="回写确认后的编订表并生成 polish_spec.compiled.json")
    polish_copy.add_argument("--verify", dest="do_verify", action="store_true", help="校验当前编订锁版状态")
    polish_copy.add_argument("--cut", default="default")
    polish_copy.add_argument("--sheet", default=None, metavar="PATH", help="画面文字编订.md 路径")
    polish_copy.add_argument("--approval", default="", help="用户确认依据（沉默不是同意）")
    polish_copy.add_argument("--accept-default", action="store_true", help="显式确认接受默认建议值")
    polish_copy.add_argument("--overlay-spec", default=None)
    polish_copy.add_argument("--srt", default=None)
    polish_copy.add_argument("--brand", default=None)
    polish_copy.add_argument("--brands-dir", default=None)
    polish_copy.add_argument("--style", default=None, metavar="PACK_ID", help="风格包 ID（可选，用于导出编订表时同步字幕精校）")
    polish_copy.add_argument("--scene", choices=sorted(SCENE_FORMATS), default=None, help="场景形态（可选）")
    polish_copy.add_argument(
        "--subtitle-polish",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="是否启用展示字幕自动精校（--no-subtitle-polish 可显式关闭）",
    )
    polish_copy.add_argument("--workdir", default=None)
    _add_shared_arguments(polish_copy)

    polish_camera = polish_sub.add_parser("camera", help="生成构图与导播切镜方案 camera_plan.json")
    polish_camera.add_argument("target", metavar="TARGET")
    polish_camera.add_argument("--cut", default="default")
    polish_camera.add_argument("--aspect", default="9:16")
    polish_camera.add_argument("--framing", choices=("auto", "center", "light-director", "heavy-director"), default="auto")
    polish_camera.add_argument("--brand", default=None)
    polish_camera.add_argument("--brands-dir", default=None)
    polish_camera.add_argument("--calibrate-roi", default=None)
    polish_camera.add_argument("--force", action="store_true")
    polish_camera.add_argument("--srt", default=None)
    polish_camera.add_argument("--visual-only", action="store_true")
    polish_camera.add_argument("--workdir", default=None)
    _add_shared_arguments(polish_camera)

    polish_render = polish_sub.add_parser("render", help="执行单遍 FFmpeg 精加工合成并输出 polish_manifest.json")
    polish_render.add_argument("target", metavar="TARGET")
    polish_render.add_argument("--cut", default="default")
    polish_render.add_argument("--aspect", default="9:16")
    polish_render.add_argument("--framing", choices=("auto", "center", "light-director", "heavy-director"), default="auto")
    polish_render.add_argument("--overlay-backend", choices=("auto", "rk", "hyperframes"), default="auto")
    polish_render.add_argument("--bgm", default=None, metavar="PATH")
    polish_render.add_argument("--sfx", default=None, metavar="PATH", help="sfx_plan.json 路径或 off")
    polish_render.add_argument("--cover", action=argparse.BooleanOptionalAction, default=True, help="是否生成封面（--cover / --no-cover）")
    polish_render.add_argument(
        "--cover-template",
        choices=("auto", "scene-dual-blue", "poster-cutout-blue", "legacy"),
        default="auto",
        help="封面风格模板（scene-dual-blue 默认实拍双行 / poster-cutout-blue 手工川海报 / legacy 旧版）",
    )
    polish_render.add_argument(
        "--cover-first-frame",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="是否将定版封面压入成片第 1 帧（--cover-first-frame / --no-cover-first-frame，默认跟随 Gate 1 确认单）",
    )
    polish_render.add_argument(
        "--cover-aspects",
        default="auto",
        help="封面输出画幅集合：auto（按成片画幅自动匹配）/ all（全部画幅）/ 逗号分隔如 34,916 或 169,43",
    )
    polish_render.add_argument("--brand", default=None)
    polish_render.add_argument("--brands-dir", default=None)
    polish_render.add_argument("--style", default=None, metavar="PACK_ID", help="风格包 ID（如 dense-knowledge-v2 / ceibs-cinema-restraint）")
    polish_render.add_argument("--scene", choices=sorted(SCENE_FORMATS), default=None, help="场景形态（如 solo-talking-head / multi-person-interview）")
    polish_render.add_argument("--preview-window", type=float, default=None, metavar="SECONDS", help="极速短窗预演时长秒数（如 15 或 30）")
    polish_render.add_argument("--srt", default=None)
    polish_render.add_argument("--visual-only", action="store_true")
    polish_render.add_argument(
        "--subtitle-polish",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="是否启用展示字幕自动精校（--no-subtitle-polish 可显式关闭）",
    )
    polish_render.add_argument(
        "--track-b",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="是否启用 Track B 自动动效与毛玻璃叠层（--no-track-b 可显式关闭）",
    )
    polish_render.add_argument("--camera-plan", default=None)
    polish_render.add_argument("--broll-plan", default=None)
    polish_render.add_argument("--overlay-spec", default=None)
    polish_render.add_argument("--encoder", default="auto")
    polish_render.add_argument("--allow-unconfirmed-copy", action="store_true")
    polish_render.add_argument("--allow-unconfirmed-bgm", action="store_true")
    polish_render.add_argument("--force", action="store_true")
    polish_render.add_argument("--dry-run", action="store_true")
    polish_render.add_argument("--skip-review-board", action="store_true")
    polish_render.add_argument("--export-nle", default="", help="逗号分隔的 NLE 导出格式（fcpxml,otio,jianying）")
    polish_render.add_argument("--workdir", default=None)
    _add_shared_arguments(polish_render)

    polish_dashboard = polish_sub.add_parser("dashboard", aliases=["review"], help="生成 Gate 3 离线验收看板或导入人类审片决策")
    polish_dashboard.add_argument("target", metavar="TARGET")
    polish_dashboard.add_argument("--cut", default="default")
    polish_dashboard.add_argument("--out", default=None, metavar="DIR")
    polish_dashboard.add_argument("--open", action="store_true")
    polish_dashboard.add_argument("--import-decisions", "--import", dest="import_decisions", default=None, metavar="JSON", help="回写人类审片 decisions.json 到 polish_manifest.json")
    polish_dashboard.add_argument("--title", default=None, help="看板标题")
    polish_dashboard.add_argument("--generate-previews", action="store_true")
    polish_dashboard.add_argument("--extract-frames", action="store_true")
    polish_dashboard.add_argument("--workdir", default=None)
    _add_shared_arguments(polish_dashboard)

    polish_nle = polish_sub.add_parser("nle", aliases=["export-nle"], help="导出剪映 / FCPXML / OTIO 可编辑 NLE 工程包")
    polish_nle.add_argument("target", metavar="TARGET")
    polish_nle.add_argument("--cut", default="default")
    polish_nle.add_argument("--format", dest="nle_formats", default="fcpxml,otio,jianying", help="逗号分隔格式列表")
    polish_nle.add_argument("--out", default=None, metavar="DIR")
    polish_nle.add_argument("--copy-media", action="store_true")
    polish_nle.add_argument("--jianying-drafts-dir", default=None)
    polish_nle.add_argument("--brand", default=None)
    polish_nle.add_argument("--brands-dir", default=None)
    polish_nle.add_argument("--camera-plan", default=None)
    polish_nle.add_argument("--broll-plan", default=None)
    polish_nle.add_argument("--overlay-spec", default=None)
    polish_nle.add_argument("--sfx", default=None)
    polish_nle.add_argument("--bgm", default=None)
    polish_nle.add_argument("--srt", default=None)
    polish_nle.add_argument("--workdir", default=None)
    _add_shared_arguments(polish_nle)

    broll_parser = subparsers.add_parser("broll", help="B-roll 智能空镜规划、Contact Sheet 选片锁版与下载")
    broll_sub = broll_parser.add_subparsers(dest="broll_command", required=True)

    broll_plan = broll_sub.add_parser("plan", help="生成 B-roll 插入槽位与候选清单 broll_plan.json")
    broll_plan.add_argument("target", metavar="TARGET", help="项目 ID、handoff.json、目录或外部视频路径")
    broll_plan.add_argument("--cut", default=None, help="目标 Cut 名称（未传时优先 default，若缺失则自动匹配唯一已导出 Cut）")
    broll_plan.add_argument("--srt", default=None)
    broll_plan.add_argument("--library-dir", default=None)
    broll_plan.add_argument("--brand", default=None)
    broll_plan.add_argument("--brands-dir", default=None)
    broll_plan.add_argument("--density", choices=("sparse", "balanced", "dense", "rich", "auto"), default="balanced")
    broll_plan.add_argument("--style", default="talking_head")
    broll_plan.add_argument("--sources", default=None, help="逗号分隔来源白名单（local,stock,proof,graphic；local_lib 是 local 的别名）")
    broll_plan.add_argument("--offline", action="store_true")
    broll_plan.add_argument("--out", default=None, metavar="PATH")
    broll_plan.add_argument("--context-summary", default=None, help="可选主片 2-3 句摘要（仅用于本片排序加分，不覆盖素材库事实）")
    broll_plan.add_argument("--no-sfx", action="store_true")
    _add_shared_arguments(broll_plan)

    broll_review = broll_sub.add_parser("review", help="生成或伺服 Contact Sheet 选片锁版页面")
    broll_review.add_argument("target", metavar="PLAN_OR_PROJECT")
    broll_review.add_argument("--cut", default="default")
    broll_review.add_argument("--serve", action="store_true")
    broll_review.add_argument("--open", action="store_true")
    broll_review.add_argument("--out", default=None, metavar="HTML")
    broll_review.add_argument("--timeout", type=float, default=1800.0)
    broll_review.add_argument("--library-dir", default=None)
    broll_review.add_argument("--media", default=None)
    _add_shared_arguments(broll_review)

    broll_lock = broll_sub.add_parser("lock", help="锁定 broll_plan.json（通过 --from 或显式 --accept-top1-unsafe）")
    broll_lock.add_argument("target", metavar="PLAN_OR_PROJECT")
    broll_lock.add_argument("--cut", default="default")
    broll_lock.add_argument("--from", dest="from_plan", default=None, metavar="JSON")
    broll_lock.add_argument("--accept-top1-unsafe", action="store_true")
    _add_shared_arguments(broll_lock)

    broll_fetch = broll_sub.add_parser("fetch", help="下载已锁定 B-roll 高清资产并自动沉淀到本地库")
    broll_fetch.add_argument("target", metavar="PLAN_OR_PROJECT")
    broll_fetch.add_argument("--cut", default="default")
    broll_fetch.add_argument("--out", default=None, metavar="DIR")
    broll_fetch.add_argument("--library-dir", default=None)
    broll_fetch.add_argument("--accept-top1-unsafe", action="store_true")
    broll_fetch.add_argument("--no-copy", action="store_true")
    broll_fetch.add_argument("--no-flywheel", action="store_true")
    broll_fetch.add_argument("--no-sfx", action="store_true")
    broll_fetch.add_argument("--sfx-plan", default=None)
    broll_fetch.add_argument("--overlay-spec", default=None)
    _add_shared_arguments(broll_fetch)

    blib_parser = subparsers.add_parser("broll-lib", help="本地私房空镜库与团队 Sidecar 索引管理")
    blib_sub = blib_parser.add_subparsers(dest="broll_lib_command", required=True)

    blib_init = blib_sub.add_parser("init", help="初始化空镜库目录与 SQLite FTS5 索引")
    blib_init.add_argument("--library-dir", default=None)
    _add_shared_arguments(blib_init)

    blib_scan = blib_sub.add_parser("scan", help="扫描素材目录并入库")
    blib_scan.add_argument("scan_dir", metavar="DIR")
    blib_scan.add_argument("--library-dir", default=None)
    blib_scan.add_argument("--mount-id", default=None)
    blib_scan.add_argument("--vlm", choices=("none", "cloud", "mlx", "ollama"), default="none")
    blib_scan.add_argument("--vlm-model", default=None)
    blib_scan.add_argument("--concurrency", type=int, default=4)
    blib_scan.add_argument("--rescan", action="store_true")
    _add_shared_arguments(blib_scan)

    blib_search = blib_sub.add_parser("search", help="使用 FTS5 检索本地空镜素材")
    blib_search.add_argument("query", metavar="QUERY")
    blib_search.add_argument("--library-dir", default=None)
    blib_search.add_argument("--orientation", choices=("portrait", "landscape", "square"), default=None)
    blib_search.add_argument("--mode", choices=("cover", "overlay"), default="cover")
    blib_search.add_argument("--min-duration-ms", type=int, default=0)
    blib_search.add_argument("--allow-frontal-face", action="store_true")
    blib_search.add_argument("--allow-text", action="store_true")
    blib_search.add_argument("--project-id", default=None)
    blib_search.add_argument("--limit", type=int, default=10)
    _add_shared_arguments(blib_search)

    blib_stats = blib_sub.add_parser("stats", help="查看空镜库素材与挂载统计")
    blib_stats.add_argument("--library-dir", default=None)
    blib_stats.add_argument("--mount-id", default=None)
    _add_shared_arguments(blib_stats)

    blib_sync = blib_sub.add_parser("sync-sidecar", aliases=["sync"], help="同步团队共享 Sidecar Manifest（支持导出与拉取）")
    blib_sync.add_argument("--library-dir", default=None)
    blib_sync.add_argument("--mount-id", default=None)
    blib_sync.add_argument("--export-manifest", action="store_true", help="先将本地索引导出为共享 .broll-index/manifest.jsonl")
    blib_sync.add_argument("--force", action="store_true")
    _add_shared_arguments(blib_sync)

    blib_mount = blib_sub.add_parser("mount", help="挂载个人扩展盘或团队共享素材目录")
    blib_mount.add_argument("root_path", metavar="DIR")
    blib_mount.add_argument("--name", required=True, help="挂载名称（mount_id）")
    blib_mount.add_argument("--readonly", action=argparse.BooleanOptionalAction, default=True)
    blib_mount.add_argument("--library-dir", default=None)
    _add_shared_arguments(blib_mount)

    blib_unmount = blib_sub.add_parser("unmount", help="卸载素材目录挂载")
    blib_unmount.add_argument("name", metavar="MOUNT_ID")
    blib_unmount.add_argument("--purge", action="store_true")
    blib_unmount.add_argument("--library-dir", default=None)
    _add_shared_arguments(blib_unmount)

    mc_parser = subparsers.add_parser("multicam", help="物理多机位同步、智能导播、锁母带渲染与多格式 NLE 导出")
    mc_sub = mc_parser.add_subparsers(dest="multicam_command", required=True)

    mc_sync = mc_sub.add_parser("sync", help="探测多机位分卷与外录音轨，执行自适应漂移同步并产出 multicam_sync.json")
    mc_sync.add_argument("--manifest", default=None, metavar="JSON", help="会话素材清单 JSON（可替代或配合 --cam）")
    mc_sync.add_argument(
        "--cam",
        action="append",
        default=[],
        metavar="SPEC",
        help="机位素材声明（可重复）：role=path1,path2 或 cam_id:role=path1,path2",
    )
    mc_sync.add_argument(
        "--audio-iso",
        action="append",
        default=[],
        metavar="SPEC",
        help="独立 ISO 麦音轨（可重复）：role=wav 或 track_id:role=wav",
    )
    mc_sync.add_argument("--master-audio", default=None, metavar="WAV", help="单路外录 Master 混音轨路径")
    mc_sync.add_argument("--project", default=None, help="项目 ID（默认取清单或 multicam）")
    mc_sync.add_argument("--anchor-interval", type=float, default=900.0, metavar="SEC", help="长片自适应锚点采样间隔秒数")
    mc_sync.add_argument("--search-radius", type=float, default=30.0, metavar="SEC", help="首窗互相关搜索半径秒数")
    mc_sync.add_argument("--window", type=float, default=45.0, metavar="SEC", help="声学互相关分析窗长秒数")
    mc_sync.add_argument("--min-confidence", type=float, default=0.60, help="同步锚点最低置信度阈值")
    mc_sync.add_argument(
        "--manual-anchor",
        action="append",
        default=[],
        metavar="CLIP:SESS_MS:SRC_MS",
        help="手动注入同步锚点（可重复）：clip_id:session_ms:source_ms",
    )
    mc_sync.add_argument("--work-dir", default=None, metavar="DIR", help="同步中间参考音轨输出目录")
    mc_sync.add_argument("--out", default=None, metavar="JSON", help="multicam_sync.json 输出路径")
    _add_shared_arguments(mc_sync)

    mc_plan = mc_sub.add_parser("plan", help="基于同步清单与说话人活动生成多机位导播方案 multicam_plan.json")
    mc_plan.add_argument("target", metavar="SYNC_OR_PROJECT", help="multicam_sync.json 路径、目录或项目 ID")
    mc_plan.add_argument("--handoff", default=None, metavar="JSON", help="可选 TalkCut Paper Edit handoff.json")
    mc_plan.add_argument("--transcript", default=None, metavar="JSON", help="可选带 speaker_id 的转写 transcript.json")
    mc_plan.add_argument("--cut", default="multicam", help="切口名称（默认 multicam）")
    mc_plan.add_argument(
        "--speaker-map",
        action="append",
        default=[],
        metavar="MAP",
        help="说话人到机位映射（可重复或逗号分隔）：SPEAKER_00=cam_a,SPEAKER_01=cam_b",
    )
    mc_plan.add_argument("--min-shot", type=int, default=None, metavar="MS", help="最短镜头时长（ms）")
    mc_plan.add_argument("--max-shot", type=int, default=None, metavar="MS", help="单机位最大连续时长（ms）")
    mc_plan.add_argument("--breather", type=int, default=None, metavar="MS", help="超长镜头切全景呼吸时长（ms）")
    mc_plan.add_argument("--l-cut", type=int, default=None, metavar="MS", help="L-Cut 声音提前量（ms）")
    mc_plan.add_argument("--j-cut", type=int, default=None, metavar="MS", help="J-Cut 画面提前量（ms）")
    mc_plan.add_argument("--opening-wide", type=int, default=None, metavar="MS", help="开场全景建立时长（ms）")
    mc_plan.add_argument("--closing-wide", type=int, default=None, metavar="MS", help="结尾全景收尾时长（ms）")
    mc_plan.add_argument("--no-hide-jumpcuts", action="store_true", help="关闭 Paper Edit 内部跳切自动遮罩")
    mc_plan.add_argument("--reaction-bridge", action="store_true", help="允许使用严格静默的听者反应镜桥接跳切")
    mc_plan.add_argument("--size", default=None, metavar="WxH", help="目标成片分辨率（如 1920x1080）")
    mc_plan.add_argument("--package-mode", choices=("trusted-edit", "sanitized"), default="trusted-edit")
    mc_plan.add_argument("--preserve-locks", action="store_true", help="更新已有计划时保留人工已锁定镜头")
    mc_plan.add_argument("--out", default=None, metavar="JSON", help="multicam_plan.json 输出路径")
    _add_shared_arguments(mc_plan)

    mc_override = mc_sub.add_parser("override", aliases=["lock"], help="人工指定镜头/区间的机位并锁定")
    mc_override.add_argument("plan_json", metavar="PLAN_JSON", help="multicam_plan.json 路径或所在目录")
    mc_override.add_argument("--sync", default=None, metavar="JSON", help="multicam_sync.json 路径（缺省自动解析）")
    mc_override.add_argument("--cam", default=None, metavar="CAMERA_ID", help="目标机位 ID（单条覆写必填；--from-file 模式可省略）")
    mc_override.add_argument("--shot", default=None, metavar="SHOT_ID", help="目标镜头 ID（与 --from-ms/--to-ms 二选一）")
    mc_override.add_argument("--from-ms", type=int, default=None, metavar="MS", help="区间起点输出毫秒")
    mc_override.add_argument("--to-ms", type=int, default=None, metavar="MS", help="区间终点输出毫秒")
    mc_override.add_argument("--from-file", default=None, metavar="JSON", help="批量导入 review_html 导出的 talkcut.multicam_overrides/v1 补丁 JSON")
    mc_override.add_argument("--unlock", action="store_true", help="取消人工锁定（默认 locked_by_human=True）")
    mc_override.add_argument("--expect-edit-sha", default=None, metavar="SHA", help="乐观锁校验的 edit_sha256")
    mc_override.add_argument("--expect-plan-revision", type=int, default=None, metavar="REV", help="乐观锁校验的 plan_revision / revision 版本号")
    mc_override.add_argument("--out", default=None, metavar="JSON", help="输出路径（默认原子覆写原计划）")
    _add_shared_arguments(mc_override)

    mc_privacy = mc_sub.add_parser("privacy", help="列出或裁决多机位敏感红区（redaction_zones）")
    mc_privacy.add_argument("plan_json", metavar="PLAN_JSON", help="multicam_plan.json 路径或所在目录")
    mc_privacy.add_argument("--list", action="store_true", help="列出全部敏感红区（默认行为）")
    mc_privacy.add_argument("--zone", default=None, metavar="ZONE_ID", help="待更新的红区 ID")
    mc_privacy.add_argument("--status", choices=("pending", "confirmed", "dismissed"), default=None)
    mc_privacy.add_argument("--action", choices=("review", "mute", "bleep", "mask", "omit"), default=None)
    mc_privacy.add_argument("--out", default=None, metavar="JSON", help="输出路径（默认原子覆写原计划）")
    _add_shared_arguments(mc_privacy)

    mc_review = mc_sub.add_parser("review", help="生成零 CDN 离线多机位审看与覆写 HTML 页面")
    mc_review.add_argument("plan_json", metavar="PLAN_JSON", help="multicam_plan.json 路径或所在目录")
    mc_review.add_argument("--out", default=None, metavar="HTML", help="审看 HTML 输出路径")
    mc_review.add_argument("--title", default=None, help="审看页面标题")
    mc_review.add_argument("--open", action="store_true", help="生成后在默认浏览器中打开")
    _add_shared_arguments(mc_review)

    mc_render = mc_sub.add_parser("render", help="锁母带分段并行渲染多机位成片并可选导出兼容 handoff.json")
    mc_render.add_argument("plan_json", metavar="PLAN_JSON", help="multicam_plan.json 路径或所在目录")
    mc_render.add_argument("--sync", default=None, metavar="JSON", help="multicam_sync.json 路径（缺省自动解析）")
    mc_render.add_argument("--out", default=None, metavar="MP4", help="最终成片 MP4 输出路径")
    mc_render.add_argument("--srt", default=None, metavar="SRT", help="可选重定时字幕 SRT 输出路径")
    mc_render.add_argument("--handoff-out", default=None, metavar="JSON", help="可选兼容 talkcut.handoff/v1 输出路径")
    mc_render.add_argument("--transcript", default=None, metavar="JSON", help="可选转写 JSON（用于生成 SRT 与 handoff 片段）")
    mc_render.add_argument("--color-match", choices=("off", "lut", "match"), default="off")
    mc_render.add_argument("--ref-cam", default=None, metavar="CAMERA_ID", help="色彩匹配参考机位 ID")
    mc_render.add_argument("--lut", action="append", default=[], metavar="CAM=FILE", help="机位技术 .cube LUT（可重复）")
    mc_render.add_argument("--color-roi", default=None, metavar="X,Y,W,H", help="色彩采样 ROI 框")
    mc_render.add_argument("--encoder", default="auto", help="视频编码器（auto / libx264 / h264_videotoolbox 等）")
    mc_render.add_argument("--jobs", type=int, default=2, help="分段并行渲染线程数（1-4，默认 2）")
    mc_render.add_argument("--cache-dir", default=None, metavar="DIR", help="SHA-256 分段与母带增量缓存目录")
    mc_render.add_argument("--purpose", choices=("preview", "publish"), default="preview")
    mc_render.add_argument("--package-mode", choices=("trusted-edit", "sanitized"), default="trusted-edit")
    mc_render.add_argument(
        "--trim-fillers",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="当存在词级时间戳时默认执行声道级全类别去口癖微切（使用 --no-trim-fillers 关闭）",
    )
    mc_render.add_argument("--work-dir", default=None, metavar="DIR", help="渲染临时工作目录")
    _add_shared_arguments(mc_render)

    mc_trim = mc_sub.add_parser(
        "trim-fillers",
        help="对已有缓存多机位 edited.mp4 执行声道级全类别去口癖微切、RMS 谷底吸附与全链时间轴重映射",
    )
    mc_trim.add_argument("target", metavar="PROJECT_OR_DIR", help="项目 ID、cut 目录或 handoff.json 路径")
    mc_trim.add_argument(
        "--cut",
        default=None,
        help="源切口名称（缺省自动尝试 default/multicam；显式指定时若不存在直接报错，绝不静默回退）",
    )
    mc_trim.add_argument("--out-cut", default=None, metavar="NEW_CUT", help="可选输出新切口名（不改原 cut 目录）")
    mc_trim.add_argument("--dry-run", action="store_true", help="仅检测口癖与执行 RMS 谷底吸附预览，不修改视频与契约")
    mc_trim.add_argument("--min-audio-cut-ms", type=int, default=140, metavar="MS", help="允许音频微切的最小口癖时长（默认 140ms）")
    mc_trim.add_argument("--merge-gap-ms", type=int, default=80, metavar="MS", help="自动合并相邻连发口癖的最大间隙（默认 80ms）")
    mc_trim.add_argument("--crossfade-ms", type=float, default=8.0, metavar="MS", help="切点音频交叉淡化时长（默认 8.0ms）")
    mc_trim.add_argument("--encoder", default="auto", help="视频编码器（auto / libx264 / h264_videotoolbox 等）")
    mc_trim.add_argument("--multicam-plan", default=None, metavar="JSON", help="可选显式指定待联动重映射的 multicam_plan.json 路径")
    mc_trim.add_argument("--report-out", default=None, metavar="JSON", help="可选显式指定 filler_trim_report.json 输出路径")
    _add_shared_arguments(mc_trim)

    mc_nle = mc_sub.add_parser("export-nle", aliases=["nle"], help="导出堆叠多机位 OTIO / FCPXML / Premiere XML / EDL / 剪映草稿")
    mc_nle.add_argument("plan_json", metavar="PLAN_JSON", help="multicam_plan.json 路径或所在目录")
    mc_nle.add_argument("--sync", default=None, metavar="JSON", help="multicam_sync.json 路径（缺省自动解析）")
    mc_nle.add_argument("--handoff", default=None, metavar="JSON", help="可选 handoff.json（注入字幕/章节/金句）")
    mc_nle.add_argument(
        "--format",
        dest="nle_formats",
        default="otio,xmeml,fcpxml,jianying",
        help="逗号分隔导出格式或 all（otio|fcpxml|xmeml|edl|jianying|all）",
    )
    mc_nle.add_argument("--layout", choices=("stacked", "flat"), default="stacked")
    mc_nle.add_argument("--package-mode", choices=("trusted-edit", "sanitized"), default="trusted-edit")
    mc_nle.add_argument("--drift-mode", choices=("portable-reanchor", "native-retime"), default="portable-reanchor")
    mc_nle.add_argument("--include-sync-map", action="store_true", help="同时导出完整未裁切的 SYNC_MAP 同步序列")
    mc_nle.add_argument("--copy-media", action="store_true", help="将多机位音视频素材一并打包至 media/ 目录")
    mc_nle.add_argument("--out-dir", "--out", dest="out_dir", default=None, metavar="DIR", help="NLE 工程包输出目录")
    mc_nle.add_argument("--jianying-drafts-dir", default=None, metavar="DIR", help="剪映草稿目标目录")
    _add_shared_arguments(mc_nle)

    mc_run = mc_sub.add_parser("run", help="一键串联多机位全流程（sync -> plan -> render，可选 review HTML 与 NLE 导出）")
    mc_run.add_argument("--manifest", default=None, metavar="JSON", help="会话素材清单 JSON")
    mc_run.add_argument("--cam", action="append", default=[], metavar="SPEC", help="机位声明（可重复）")
    mc_run.add_argument("--audio-iso", action="append", default=[], metavar="SPEC", help="独立 ISO 麦（可重复）")
    mc_run.add_argument("--master-audio", default=None, metavar="WAV", help="单路 Master 混音轨")
    mc_run.add_argument("--project", default=None, help="项目 ID")
    mc_run.add_argument("--cut", default="multicam", help="切口名称（默认 multicam）")
    mc_run.add_argument("--handoff", default=None, metavar="JSON", help="可选 Paper Edit handoff.json")
    mc_run.add_argument("--transcript", default=None, metavar="JSON", help="可选转写 transcript.json")
    mc_run.add_argument("--speaker-map", action="append", default=[], metavar="MAP", help="说话人到机位映射")
    mc_run.add_argument("--anchor-interval", type=float, default=900.0, metavar="SEC")
    mc_run.add_argument("--search-radius", type=float, default=30.0, metavar="SEC")
    mc_run.add_argument("--manual-anchor", action="append", default=[], metavar="CLIP:SESS_MS:SRC_MS")
    mc_run.add_argument("--min-shot", type=int, default=None, metavar="MS")
    mc_run.add_argument("--max-shot", type=int, default=None, metavar="MS")
    mc_run.add_argument("--breather", type=int, default=None, metavar="MS")
    mc_run.add_argument("--l-cut", type=int, default=None, metavar="MS")
    mc_run.add_argument("--j-cut", type=int, default=None, metavar="MS")
    mc_run.add_argument("--no-hide-jumpcuts", action="store_true")
    mc_run.add_argument("--reaction-bridge", action="store_true")
    mc_run.add_argument("--size", default=None, metavar="WxH")
    mc_run.add_argument("--out", default=None, metavar="MP4", help="最终成片 MP4 输出路径")
    mc_run.add_argument("--srt", default=None, metavar="SRT", help="可选 SRT 输出路径")
    mc_run.add_argument("--handoff-out", default=None, metavar="JSON", help="兼容 handoff.json 输出路径")
    mc_run.add_argument("--color-match", choices=("off", "lut", "match"), default="off")
    mc_run.add_argument("--ref-cam", default=None, metavar="CAMERA_ID")
    mc_run.add_argument("--lut", action="append", default=[], metavar="CAM=FILE")
    mc_run.add_argument("--color-roi", default=None, metavar="X,Y,W,H")
    mc_run.add_argument("--encoder", default="auto")
    mc_run.add_argument("--jobs", type=int, default=2)
    mc_run.add_argument("--cache-dir", default=None, metavar="DIR")
    mc_run.add_argument("--purpose", choices=("preview", "publish"), default="preview")
    mc_run.add_argument("--package-mode", choices=("trusted-edit", "sanitized"), default="trusted-edit")
    mc_run.add_argument(
        "--trim-fillers",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="当存在词级时间戳时默认执行声道级全类别去口癖微切（使用 --no-trim-fillers 关闭）",
    )
    mc_run.add_argument("--export-nle", default="", metavar="FORMATS", help="可选导出 NLE 格式（如 otio,xmeml,jianying 或 all）")
    mc_run.add_argument("--nle-layout", choices=("stacked", "flat"), default="stacked")
    mc_run.add_argument("--drift-mode", choices=("portable-reanchor", "native-retime"), default="portable-reanchor")
    mc_run.add_argument("--include-sync-map", action="store_true")
    mc_run.add_argument("--copy-media", action="store_true")
    mc_run.add_argument("--jianying-drafts-dir", default=None, metavar="DIR")
    mc_run.add_argument(
        "--review-html",
        nargs="?",
        const="__AUTO__",
        default=None,
        metavar="HTML",
        help="生成离线审看 HTML（不带参数则自动写入 work-dir/multicam_review.html）",
    )
    mc_run.add_argument("--work-dir", default=None, metavar="DIR", help="中间产物与工程文件目录")
    _add_shared_arguments(mc_run)

    mc_synth = mc_sub.add_parser("synth", help="生成带真值 truth.json 的 3 机位合成测试素材套件")
    mc_synth.add_argument("--out-dir", required=True, metavar="DIR", help="测试素材输出目录")
    mc_synth.add_argument("--duration", type=float, default=16.0, metavar="SEC", help="合成时长秒数（默认 16.0）")
    mc_synth.add_argument("--fps", type=int, default=25, help="帧率（默认 25）")
    mc_synth.add_argument("--size", default="640x360", metavar="WxH", help="视频分辨率（默认 640x360）")
    mc_synth.add_argument("--bleed-db", type=float, default=-10.0, help="双麦串音电平 dB（默认 -10.0）")
    mc_synth.add_argument("--split-gap", action="store_true", help="为 cam_b 注入换电池 2s 分卷缺口")
    mc_synth.add_argument("--color-shift", action="store_true", help="为 cam_b/cam_c 注入色偏测试色彩匹配")
    mc_synth.add_argument("--no-contamination", action="store_true", help="关闭相机内录污染指纹音")
    mc_synth.add_argument("--seed", type=int, default=42, help="确定性随机种子")
    _add_shared_arguments(mc_synth)

    return parser


def _selector(workspace: Workspace, prompts_dir: str | Path) -> AiSelector:
    return AiSelector(
        Path(prompts_dir),
        client=LlmClient(
            env_store=EnvStore(),
            api_vault_path=DEFAULT_API_VAULT_PATH,
        ),
        workspace_root=workspace.root,
    )


def _cached_asr_runner(
    workspace: Workspace,
    *,
    asr_mode: str | None = None,
    local_engine: str | None = None,
    local_model: str | None = None,
    diarization: bool | None = None,
    vocab: str | None = None,
) -> AsrRunner:
    cache_dir = resolve_transcript_cache_dir(workspace.root, EnvStore())
    corrections_file = _corrections_path(workspace)
    kwargs: dict[str, Any] = {}
    if _accepts_kwarg(default_asr_runner, "asr_mode"):
        if asr_mode is not None:
            kwargs["asr_mode"] = asr_mode
        if local_engine is not None:
            kwargs["local_engine"] = local_engine
        if local_model is not None:
            kwargs["local_model"] = local_model
        if diarization is not None:
            kwargs["diarization"] = diarization
        if vocab is not None:
            kwargs["vocab"] = vocab
        if corrections_file.is_file():
            kwargs["corrections_path"] = corrections_file
        kwargs["api_vault_path"] = DEFAULT_API_VAULT_PATH
    runner = default_asr_runner(**kwargs) if kwargs else default_asr_runner()
    return CachingAsrRunner(runner, cache_dir)


def _project_ids(workspace: Workspace, requested: list[str], include_all: bool) -> list[str]:
    project_ids = list(requested)
    if include_all:
        project_ids.extend(str(item["id"]) for item in workspace.list_projects())
    return list(dict.fromkeys(project_ids))


def _new_result(*, project_id: str | None, source: str | None) -> dict[str, Any]:
    return {
        "project_id": project_id,
        "source": source,
        "outputs": {},
        "warnings": [],
        "error": None,
    }


def _progress(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def _handle_transcribe(args: argparse.Namespace, workspace: Workspace) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    try:
        asr_runner = _cached_asr_runner(
            workspace,
            asr_mode=getattr(args, "asr_mode", None),
            local_engine=getattr(args, "local_engine", None),
            local_model=getattr(args, "local_model", None),
            diarization=getattr(args, "diarize", None),
            vocab=getattr(args, "vocab", None),
        )
    except Exception as exc:  # noqa: BLE001 - 每个输入都要记录初始化失败。
        return [
            {
                **_new_result(project_id=None, source=str(Path(raw).expanduser())),
                "error": str(exc),
            }
            for raw in args.videos
        ]

    for raw in args.videos:
        source = Path(raw).expanduser().resolve()
        result = _new_result(project_id=None, source=str(source))
        try:
            if not source.is_file():
                raise ValueError(f"文件不存在：{source}")
            project = workspace.create_project(
                args.name or source.stem,
                source_path=source,
                imported_via="cli",
            )
            result["project_id"] = project.id
            _progress(f"[{project.id}] 开始转写 {source.name}")
            payload = ingest_media(
                project,
                asr_runner=asr_runner,
                auto_prep=bool(getattr(args, "auto_prep", False)),
            )
            result["outputs"] = payload["outputs"]
            result["warnings"] = payload["warnings"]
            _progress(f"[{project.id}] 转写完成")
        except Exception as exc:  # noqa: BLE001 - 批量任务逐项隔离失败。
            result["error"] = str(exc)
            _progress(f"[{result['project_id'] or source.name}] 失败：{exc}")
        results.append(result)
    return results


def _redline_for_select(args: argparse.Namespace, project: Project, count: int) -> Path | None:
    if args.redline:
        if count != 1:
            raise ValueError("--redline 仅适用于单个项目；批量请使用 --redline-dir")
        return Path(args.redline).expanduser()
    if args.redline_dir:
        return Path(args.redline_dir).expanduser() / f"{project.id}.md"
    return None


def _handle_select(args: argparse.Namespace, workspace: Workspace) -> list[dict[str, Any]]:
    project_ids = _project_ids(workspace, args.projects, args.all)
    if not project_ids:
        raise ValueError("请指定 PROJECT，或使用 --all")
    selector = _selector(workspace, args.prompts_dir)
    results: list[dict[str, Any]] = []
    for project_id in project_ids:
        project = workspace.get(project_id)
        result = _new_result(
            project_id=project_id,
            source=str(project.source_path) if project and project.source_path else None,
        )
        try:
            if project is None:
                raise ValueError(f"项目不存在：{project_id}")
            _progress(f"[{project.id}] 开始 AI 选段")
            payload = run_select(
                project,
                selector=selector,
                brief=args.brief,
                target_duration=args.target_duration,
                redline_path=_redline_for_select(args, project, len(project_ids)),
                cut=args.cut,
            )
            result["outputs"] = payload["outputs"]
            result["warnings"] = payload["warnings"]
            _progress(f"[{project.id}] 选段完成")
        except Exception as exc:  # noqa: BLE001 - 批量任务逐项隔离失败。
            result["error"] = str(exc)
            _progress(f"[{project_id}] 失败：{exc}")
        results.append(result)
    return results


def _handle_review(args: argparse.Namespace, workspace: Workspace) -> list[dict[str, Any]]:
    if args.out and args.all:
        raise ValueError("--out 仅适用于显式指定的单个项目，不能与 --all 同时使用")
    if args.serve and args.all:
        raise ValueError("--serve 仅适用于显式指定的单个项目，不能与 --all 同时使用")
    project_ids = _project_ids(workspace, args.projects, args.all)
    if not project_ids:
        raise ValueError("请指定 PROJECT，或使用 --all")
    if args.out and len(project_ids) != 1:
        raise ValueError("--out 仅适用于单个项目")
    if args.serve and len(project_ids) != 1:
        raise ValueError("--serve 仅适用于单个项目")
    if args.serve and args.timeout <= 0:
        raise ValueError("--timeout 必须是大于 0 的秒数")

    results: list[dict[str, Any]] = []
    for project_id in project_ids:
        project = workspace.get(project_id)
        result = _new_result(
            project_id=project_id,
            source=str(project.source_path) if project and project.source_path else None,
        )
        try:
            if project is None:
                raise ValueError(f"项目不存在：{project_id}")
            _progress(f"[{project.id}] 开始生成剪辑确认页")
            payload = run_review(
                project,
                out_path=args.out,
                serve=args.serve,
                timeout_seconds=args.timeout,
                open_browser=args.open,
                cut=args.cut,
            )
            result["outputs"] = payload["outputs"]
            result["warnings"] = payload["warnings"]
            _progress(f"[{project.id}] 剪辑确认页生成完成")
        except Exception as exc:  # noqa: BLE001 - 批量任务逐项隔离失败。
            result["error"] = str(exc)
            _progress(f"[{project_id}] 失败：{exc}")
        results.append(result)
    return results


def _handle_export(args: argparse.Namespace, workspace: Workspace) -> list[dict[str, Any]]:
    project_ids = _project_ids(workspace, args.projects, args.all)
    if not project_ids:
        raise ValueError("请指定 PROJECT，或使用 --all")
    qa_mode = getattr(args, "qa", "fast")
    qa_asr_runner: AsrRunner | None = None
    if qa_mode == "full":
        try:
            qa_asr_runner = default_asr_runner(
                diarization=False,
                api_vault_path=DEFAULT_API_VAULT_PATH,
            )
        except Exception:  # noqa: BLE001 - 缺 ASR 时交由 run_export_qa 给出友好告警
            qa_asr_runner = None
    results: list[dict[str, Any]] = []
    for project_id in project_ids:
        project = workspace.get(project_id)
        result = _new_result(
            project_id=project_id,
            source=str(project.source_path) if project and project.source_path else None,
        )
        try:
            if project is None:
                raise ValueError(f"项目不存在：{project_id}")
            _progress(f"[{project.id}] 开始导出")
            payload = run_export(
                project,
                strategy=args.strategy,
                out_dir=args.out,
                cut=args.cut,
                mode=args.mode,
                speed=float(getattr(args, "speed", 1.0)),
                max_gap=getattr(args, "max_gap", None),
                max_intra_gap=getattr(args, "max_intra_gap", None),
                normalize=bool(getattr(args, "normalize", False)),
                target_lufs=float(getattr(args, "target_lufs", -16.0)),
                true_peak=float(getattr(args, "true_peak", -3.0)),
                pcm_crossfade=getattr(args, "pcm_crossfade", None),
                qa_mode=qa_mode,
                brand_id=getattr(args, "brand", None),
                qa_asr_runner=qa_asr_runner,
                denoise=getattr(args, "denoise", "off"),
                denoise_mix=getattr(args, "denoise_mix", 0.90),
            )
            result["outputs"] = payload["outputs"]
            result["warnings"] = payload["warnings"]
            _progress(f"[{project.id}] 导出完成")
        except Exception as exc:  # noqa: BLE001 - 批量任务逐项隔离失败。
            result["error"] = str(exc)
            _progress(f"[{project_id}] 失败：{exc}")
        results.append(result)
    return results


def _denoise_mix_arg(raw: str) -> float:
    try:
        return validate_denoise_mix(float(raw))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _handle_enhance_audio(args: argparse.Namespace) -> list[dict[str, Any]]:
    source = Path(args.input).expanduser()
    result = _new_result(project_id=None, source=str(source))
    if args.probe_only:
        outputs = assess_ambient_noise(source)
        if not args.json_output:
            _progress(f"{outputs['reason']} 底噪 {outputs['p10_db']:.2f} dBFS，电平差 {outputs['snr_proxy_db']:.2f} dB。")
    else:
        if args.out is None:
            raise ValueError("音频增强须使用 --out 指定输出文件")
        outputs = enhance_media_audio(source, args.out, mode=args.mode, mix=args.mix, polish_eq=args.polish_eq)
        if not args.json_output:
            if outputs["status"] == "ok":
                _progress(f"已使用 {outputs['mode']} 增强音轨，输出到 {outputs['output_path']}")
            else:
                _progress(outputs["assessment"]["reason"])
    result["outputs"] = outputs
    return [result]


def _new_cut_edl(project: Project, source: str) -> dict[str, Any]:
    if source.startswith("copy:"):
        return copy.deepcopy(project.read_edl(source.removeprefix("copy:")))

    if source not in {"blank"} and not source.startswith("topic:"):
        raise ValueError("--from 必须是 blank、copy:<cut> 或 topic:<topic_id>")
    if not project.transcript_path.is_file():
        if source == "blank":
            return {"rows": [], "order": []}
        raise ValueError(f"字幕文件不存在：{project.transcript_path}")
    transcript = load_transcript(project.transcript_path)
    selected: set[str] = set()
    if source.startswith("topic:"):
        topic_id = source.removeprefix("topic:")
        suggestions = sorted(
            (path for path in project.ai_dir.glob("topic_slicing-*.json") if path.is_file()),
            key=lambda path: path.stat().st_mtime_ns,
            reverse=True,
        )
        if not suggestions:
            raise ValueError("没有可用的 topic_slicing 建议")
        payload = read_json(suggestions[0])
        topic = next(
            (
                item
                for item in payload.get("topics") or []
                if isinstance(item, dict) and str(item.get("topic_id") or "") == topic_id
            ),
            None,
        )
        best_clip = topic.get("best_clip") if isinstance(topic, dict) else None
        segment_ids = best_clip.get("segment_ids") if isinstance(best_clip, dict) else None
        if not isinstance(segment_ids, list):
            raise ValueError(f"主题 {topic_id} 缺少可用 best_clip")
        selected = {str(segment_id) for segment_id in segment_ids}
    return {
        "rows": [
            {"id": segment.id, "checked": segment.id in selected, "text": segment.text}
            for segment in transcript.segments
        ],
        "order": [],
    }


def _handle_cuts(args: argparse.Namespace, workspace: Workspace) -> list[dict[str, Any]]:
    project = workspace.get(args.project)
    if project is None:
        raise ValueError(f"项目不存在：{args.project}")
    if args.create:
        project.create_cut(args.create, args.label, _new_cut_edl(project, args.cut_source))
    result = _project_result(project)
    result["cuts"] = project.list_cuts()
    return [result]


def _handle_compose(args: argparse.Namespace, workspace: Workspace) -> list[dict[str, Any]]:
    project = workspace.get(args.project)
    if project is None:
        raise ValueError(f"项目不存在：{args.project}")
    script_path = Path(args.script).expanduser().resolve()
    if not script_path.is_file():
        raise ValueError(f"文稿文件不存在：{script_path}")
    if script_path.suffix.lower() not in {".md", ".txt"}:
        raise ValueError("文稿文件只支持 .md/.txt")
    if project.cut_dir(args.cut).exists():
        raise ValueError(f"Cut 已存在：{args.cut}")
    script_text = script_path.read_text(encoding="utf-8")
    chat_json_fn = None
    assemble_prompt_fn = None
    if args.ai:
        client = LlmClient(
            env_store=EnvStore(),
            api_vault_path=DEFAULT_API_VAULT_PATH,
        )
        if not client.available():
            raise ValueError("缺少 LLM API Key，无法运行文稿对齐 AI 裁决")
        prompt_store = PromptStore(
            DEFAULT_PROMPTS_DIR,
            workspace.root / "_settings" / "prompts",
        )
        chat_json_fn = client.chat_json
        assemble_prompt_fn = lambda: prompt_store.assemble("compose_align")

    transcript = load_transcript(project.transcript_path)
    payload = compose(
        transcript.segments,
        script_text,
        chat_json_fn=chat_json_fn,
        assemble_prompt_fn=assemble_prompt_fn,
    )
    cut = project.create_cut(args.cut, None, payload["edl"])
    report_path = project.cut_compose_report_path(args.cut)
    write_json(report_path, payload["report"])
    stats = payload["report"]["stats"]
    if not args.json_output:
        _progress(
            "文稿对齐："
            f"auto={stats['auto']}，ai={stats['ai']}，unmatched={stats['unmatched']}"
        )
        for paragraph in payload["report"]["paragraphs"]:
            if paragraph["status"] == "unmatched":
                _progress(
                    f"[unmatched #{paragraph['index']}] {paragraph['text']}：{paragraph['note']}"
                )
    result = _project_result(project)
    result.update(
        {
            "cut": cut,
            "report": payload["report"],
            "outputs": {
                "edl": str(project.cut_dir(args.cut) / "edl.json"),
                "compose_report": str(report_path),
            },
        }
    )
    return [result]


def _planning_ai(
    workspace: Workspace,
    mode: str,
) -> tuple[Callable[[str, str], dict], Callable[[], str], str]:
    client = LlmClient(
        env_store=EnvStore(),
        api_vault_path=DEFAULT_API_VAULT_PATH,
    )
    if not client.available():
        raise ValueError("缺少 LLM API Key，无法运行 AI 内容规划")
    prompt_store = PromptStore(
        DEFAULT_PROMPTS_DIR,
        workspace.root / "_settings" / "prompts",
    )
    return (
        client.chat_json,
        lambda: prompt_store.assemble(mode),
        str(getattr(client.config, "model", "") or ""),
    )


def _planning_pipeline_ai(
    workspace: Workspace,
) -> tuple[
    Callable[[str, str], dict],
    Callable[[str], str],
    str,
]:
    client = LlmClient(
        env_store=EnvStore(),
        api_vault_path=DEFAULT_API_VAULT_PATH,
    )
    if not client.available():
        raise ValueError("缺少 LLM API Key，无法生成剪辑方案")
    prompt_store = PromptStore(
        DEFAULT_PROMPTS_DIR,
        workspace.root / "_settings" / "prompts",
    )
    return (
        client.chat_json,
        prompt_store.assemble,
        str(getattr(client.config, "model", "") or ""),
    )


def _duration_range(raw: str) -> tuple[int | float, int | float]:
    match = re.fullmatch(
        r"\s*(\d+(?:\.\d+)?)\s*-\s*(\d+(?:\.\d+)?)\s*",
        str(raw),
    )
    if match is None:
        raise ValueError("--duration 必须是 MIN-MAX 分钟，例如 3-5")
    minimum = float(match.group(1))
    maximum = float(match.group(2))
    if minimum <= 0 or maximum <= 0 or minimum > maximum:
        raise ValueError("--duration 必须是递增的正数分钟区间")

    def seconds(value: float) -> int | float:
        result = value * 60
        return int(result) if result.is_integer() else result

    return seconds(minimum), seconds(maximum)


def _handle_plan(
    args: argparse.Namespace,
    workspace: Workspace,
) -> list[dict[str, Any]]:
    project = workspace.get(args.project)
    if project is None:
        raise ValueError(f"项目不存在：{args.project}")
    if not project.transcript_path.is_file():
        raise ValueError(f"字幕文件不存在：{project.transcript_path}")
    duration_min_s, duration_max_s = _duration_range(args.duration)
    intent = [
        key.strip()
        for key in str(args.intent).split(",")
        if key.strip()
    ]
    chat_json_fn, assemble_prompt_fn, model = _planning_pipeline_ai(workspace)
    transcript = load_transcript(project.transcript_path)

    def progress(update: dict[str, Any]) -> None:
        current = dict(project.read_state().get("plan_ai") or {})
        current.update(update)
        current.update({"status": "running", "cuts": [], "error": None})
        project.update_state(plan_ai=current)
        _progress(str(update["detail"]))

    def create_cut(
        name: str,
        label: str,
        edl: dict[str, Any],
    ) -> dict[str, Any]:
        try:
            return project.create_cut(name, label, edl)
        except ValueError as exc:
            if str(exc).startswith("Cut 已存在："):
                raise CutNameConflict(str(exc)) from exc
            raise

    project.update_state(
        plan_ai={
            "status": "running",
            "stage": "topics" if args.split_topics else "quotes",
            "detail": (
                "正在划分大主题…"
                if args.split_topics
                else "正在给整片挑金句…"
            ),
            "topics_total": 0 if args.split_topics else 1,
            "topics_done": 0,
            "cuts": [],
            "error": None,
        }
    )
    try:
        generated = generate_plans(
            transcript.segments,
            intent=intent,
            intent_extra=args.brief,
            duration_min_s=duration_min_s,
            duration_max_s=duration_max_s,
            split_topics=args.split_topics,
            chat_json_fn=chat_json_fn,
            assemble_prompt_fn=assemble_prompt_fn,
            list_cut_names_fn=lambda: [
                item["name"] for item in project.list_cuts()
            ],
            create_cut_fn=create_cut,
            write_content_map_fn=project.write_content_map,
            write_quote_candidates_fn=project.write_quote_candidates,
            progress_fn=progress,
            model=model,
            tightness=getattr(args, "tightness", "standard"),
            repeat_hook=bool(getattr(args, "repeat_hook", False)),
        )
    except Exception as exc:
        current = dict(project.read_state().get("plan_ai") or {})
        project.update_state(
            plan_ai={
                **current,
                "status": "error",
                "detail": "剪辑方案生成失败",
                "cuts": [],
                "error": str(exc),
            }
        )
        raise

    current = dict(project.read_state().get("plan_ai") or {})
    project.update_state(
        plan_ai={
            **current,
            "status": "done",
            "stage": "select",
            "detail": f"已生成 {len(generated['cuts'])} 个剪辑方案",
            "topics_done": current.get("topics_total", 0),
            "cuts": list(generated["cuts"]),
            "warnings": list(generated["warnings"]),
            "error": None,
        }
    )
    result = _project_result(project)
    result.update(
        {
            "cuts": list(generated["cuts"]),
            "warnings": list(generated["warnings"]),
            "outputs": {
                "edls": [
                    str(project.cut_dir(name) / "edl.json")
                    for name in generated["cuts"]
                ],
                "content_map": (
                    str(project.content_map_path)
                    if generated["content_map"] is not None
                    else None
                ),
                "quote_candidates": str(project.quote_candidates_path),
            },
        }
    )
    return [result]


def _handle_content_map(
    args: argparse.Namespace,
    workspace: Workspace,
) -> list[dict[str, Any]]:
    project = workspace.get(args.project)
    if project is None:
        raise ValueError(f"项目不存在：{args.project}")
    if args.analyze:
        chat_json_fn, assemble_prompt_fn, model = _planning_ai(
            workspace,
            "content_map",
        )
        transcript = load_transcript(project.transcript_path)
        document = analyze_content_map(
            transcript.segments,
            chat_json_fn=chat_json_fn,
            assemble_prompt_fn=assemble_prompt_fn,
            model=model,
        )
        project.write_content_map(document)
    else:
        document = project.read_content_map()
        if not document:
            raise ValueError("content_map 不存在")
    if not args.json_output:
        _progress(
            "内容地图："
            f"claims={len(document.get('claims') or [])}，"
            f"backgrounds={len(document.get('backgrounds') or [])}，"
            f"topics={len(document.get('topics') or [])}"
        )
        for topic in document.get("topics") or []:
            if isinstance(topic, dict):
                _progress(
                    f"[{topic.get('id')}] {topic.get('name')} "
                    f"{topic.get('duration_ms', 0) / 1000:.1f}s "
                    f"status={topic.get('status')}"
                )
    result = _project_result(project)
    result.update(
        {
            "content_map": document,
            "outputs": {"content_map": str(project.content_map_path)},
        }
    )
    return [result]


def _handle_quotes(
    args: argparse.Namespace,
    workspace: Workspace,
) -> list[dict[str, Any]]:
    project = workspace.get(args.project)
    if project is None:
        raise ValueError(f"项目不存在：{args.project}")
    if args.topic is not None and not args.analyze:
        raise ValueError("--topic 只能与 --analyze 一起使用")
    if args.analyze:
        content_map = project.read_content_map()
        if not content_map:
            raise ValueError("content_map 不存在，无法分析金句")
        chat_json_fn, assemble_prompt_fn, model = _planning_ai(
            workspace,
            "quote_candidates",
        )
        transcript = load_transcript(project.transcript_path)
        document = analyze_quote_candidates(
            content_map,
            transcript.segments,
            chat_json_fn=chat_json_fn,
            assemble_prompt_fn=assemble_prompt_fn,
            topic_id=args.topic,
            model=model,
        )
        if args.topic is not None:
            previous = project.read_quote_candidates()
            document = merge_topic_candidates(
                previous,
                document,
                args.topic,
            )
        project.write_quote_candidates(document)
    else:
        document = project.read_quote_candidates()
        if not document:
            raise ValueError("quote_candidates 不存在")
    if not args.json_output:
        _progress(f"金句候选：{len(document.get('candidates') or [])} 条")
        for candidate in document.get("candidates") or []:
            if isinstance(candidate, dict):
                _progress(
                    f"[{candidate.get('id')}] topic={candidate.get('topic_id')} "
                    f"segment={candidate.get('segment_id')} "
                    f"type={candidate.get('type')} status={candidate.get('status')}"
                )
    result = _project_result(project)
    result.update(
        {
            "quotes": document,
            "outputs": {
                "quote_candidates": str(project.quote_candidates_path)
            },
        }
    )
    return [result]


def _budget_plan_builder(project: Project):
    transcript = load_transcript(project.transcript_path)

    def build(candidate_edl: dict[str, Any]) -> dict[str, Any]:
        rows = candidate_edl.get("rows") or []
        order = candidate_edl.get("order")
        selected = (
            [str(item) for item in order]
            if isinstance(order, list) and order
            else [
                str(row.get("id"))
                for row in rows
                if isinstance(row, dict) and bool(row.get("checked"))
            ]
        )
        if not selected:
            return {"strategy": "token_padding", "ranges": []}
        _edited, plan = build_plan_from_selection(
            transcript,
            candidate_edl,
            strategy="token_padding",
        )
        nudges = {
            str(row.get("id")): row["nudge"]
            for row in rows
            if isinstance(row, dict)
            and isinstance(row.get("nudge"), dict)
            and (
                row["nudge"].get("start_ms")
                or row["nudge"].get("end_ms")
            )
        }
        apply_manual_nudges(plan, nudges)
        return plan

    return build


def _handle_budget(
    args: argparse.Namespace,
    workspace: Workspace,
) -> list[dict[str, Any]]:
    project = workspace.get(args.project)
    if project is None:
        raise ValueError(f"项目不存在：{args.project}")
    edl = project.read_edl(args.cut)
    if not edl:
        raise ValueError(f"Cut 没有 EDL：{args.cut}")
    plan_builder = _budget_plan_builder(project)
    report = budget_report(edl, plan_builder=plan_builder)
    fitted = (
        fit_budget(
            edl,
            strategy=args.fit,
            plan_builder=plan_builder,
        )
        if args.fit
        else None
    )
    if not args.json_output:
        target = (
            "未设置"
            if report["target_s"] is None
            else f"{report['target_s']}±{report['tolerance_s']}s"
        )
        _progress(
            f"时长预算：目标={target}，预计={report['estimated_ms'] / 1000:.1f}s"
        )
        if fitted is not None:
            for item in fitted["suggestions"]:
                _progress(
                    f"建议删除 [{item['id']}] {item['role']} "
                    f"-{item['ms'] / 1000:.1f}s：{item['reason']}"
                )
    result = _project_result(project)
    result["budget"] = report
    if fitted is not None:
        result["fit"] = fitted
    return [result]


def _redline_for_run(args: argparse.Namespace, project: Project) -> Path | None:
    if args.redline_dir:
        return Path(args.redline_dir).expanduser() / f"{project.id}.md"
    if not args.redline:
        return None
    if args.out:
        return Path(args.out).expanduser() / f"{project.id}.md"
    return project.dir / "redline.md"


def _handle_run(args: argparse.Namespace, workspace: Workspace) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    try:
        asr_runner = _cached_asr_runner(
            workspace,
            asr_mode=getattr(args, "asr_mode", None),
            local_engine=getattr(args, "local_engine", None),
            local_model=getattr(args, "local_model", None),
            diarization=getattr(args, "diarize", None),
            vocab=getattr(args, "vocab", None),
        )
    except Exception as exc:  # noqa: BLE001 - 每个输入都要记录初始化失败。
        return [
            {
                **_new_result(project_id=None, source=str(Path(raw).expanduser())),
                "error": str(exc),
            }
            for raw in args.videos
        ]
    selector = _selector(workspace, args.prompts_dir)

    for raw in args.videos:
        source = Path(raw).expanduser().resolve()
        result = _new_result(project_id=None, source=str(source))
        try:
            if not source.is_file():
                raise ValueError(f"文件不存在：{source}")
            project = workspace.create_project(
                source.stem,
                source_path=source,
                imported_via="cli",
            )
            result["project_id"] = project.id
            _progress(f"[{project.id}] 开始处理 {source.name}")
            payload = run(
                project,
                asr_runner=asr_runner,
                selector=selector,
                brief=args.brief,
                target_duration=args.target_duration,
                strategy=args.strategy,
                redline_path=_redline_for_run(args, project),
                out_dir=args.out,
                cut=args.cut,
                mode=args.mode,
                auto_prep=bool(getattr(args, "auto_prep", False)),
                speed=float(getattr(args, "speed", 1.0)),
                max_gap=getattr(args, "max_gap", None),
                max_intra_gap=getattr(args, "max_intra_gap", None),
                normalize=bool(getattr(args, "normalize", False)),
                target_lufs=float(getattr(args, "target_lufs", -16.0)),
                true_peak=float(getattr(args, "true_peak", -3.0)),
                pcm_crossfade=getattr(args, "pcm_crossfade", None),
                qa_mode=getattr(args, "qa", "fast"),
                brand_id=getattr(args, "brand", None),
                qa_asr_runner=(asr_runner if getattr(args, "qa", "fast") == "full" else None),
            )
            result["outputs"] = payload["outputs"]
            result["warnings"] = payload["warnings"]
            _progress(f"[{project.id}] 全流程完成")
        except Exception as exc:  # noqa: BLE001 - 批量任务逐项隔离失败。
            result["error"] = str(exc)
            _progress(f"[{result['project_id'] or source.name}] 失败：{exc}")
        results.append(result)
    return results


def _corrections_path(workspace: Workspace) -> Path:
    return workspace.root / "_settings" / "corrections.json"


def _parse_correction_pair(raw: str) -> tuple[str, str]:
    wrong, separator, right = raw.partition("=>")
    wrong = wrong.strip()
    right = right.strip()
    if separator != "=>" or not wrong or not right:
        raise ValueError('纠错词对格式应为 "错词=>正词"')
    return wrong, right


def _handle_corrections(
    args: argparse.Namespace, workspace: Workspace
) -> list[dict[str, Any]]:
    path = _corrections_path(workspace)
    correction_set = CorrectionSet.load(path)
    if args.corrections_command == "add":
        wrong, right = _parse_correction_pair(args.pair)
        correction_set.add_pair(wrong, right, is_term=args.term)
        correction_set.save(path)
    elif not args.json_output:
        for pair in correction_set.pairs:
            for wrong in pair["wrong"]:
                _progress(f"{wrong} => {pair['right']}")

    result = _new_result(project_id=None, source=None)
    result.update(correction_set.to_dict())
    result["outputs"] = {"corrections": str(path)}
    return [result]


def _selection_payload(
    project: Project,
    cut: str = "default",
) -> tuple[Path, dict[str, Any], list[dict[str, Any]]]:
    payload = project.read_edl(cut)
    edl_path = project.cut_dir(cut) / "edl.json"
    if payload:
        rows = payload.get("rows")
        if not isinstance(rows, list):
            raise ValueError(f"EDL 缺少 rows：{edl_path}")
        return edl_path, payload, rows

    if not project.transcript_path.is_file():
        raise ValueError(f"字幕文件不存在：{project.transcript_path}")
    transcript = load_transcript(project.transcript_path)
    selected = set(transcript.selected_segment_ids)
    rows = [
        {
            "id": segment.id,
            "checked": segment.id in selected,
            "text": segment.text,
        }
        for segment in transcript.segments
    ]
    return edl_path, {"rows": rows}, rows


def _quality_rows(project: Project, cut: str = "default") -> list[dict[str, Any]]:
    """以 transcript 的时间/token 为底，叠加 selection 的当前文字。"""
    if not project.transcript_path.is_file():
        raise ValueError(f"字幕文件不存在：{project.transcript_path}")
    transcript_payload = read_json(project.transcript_path)
    segments = transcript_payload.get("segments")
    if not isinstance(segments, list):
        raise ValueError(f"字幕文件缺少 segments：{project.transcript_path}")

    current_text: dict[str, str] = {}
    selection = project.read_edl(cut)
    if selection:
        for row in selection.get("rows") or []:
            if isinstance(row, dict) and row.get("id") is not None:
                current_text[str(row["id"])] = str(row.get("text") or "")

    rows = copy.deepcopy([row for row in segments if isinstance(row, dict)])
    for row in rows:
        segment_id = str(row.get("id", row.get("segment_id", "")))
        if segment_id in current_text:
            row["text"] = current_text[segment_id]
    return rows


def _reference_path(project: Project) -> Path | None:
    candidates = sorted(
        (
            path
            for path in project.dir.glob("reference.*")
            if path.is_file() and path.suffix.lower() in {".srt", ".vtt"}
        ),
        key=lambda path: path.stat().st_mtime_ns,
        reverse=True,
    )
    return candidates[0] if candidates else None


def _analyze_project(project: Project, cut: str = "default") -> dict[str, Any]:
    rows = _quality_rows(project, cut)
    issues = scan_confidence(rows)
    reference = _reference_path(project)
    if reference is not None:
        cues = parse_reference(reference.read_text(encoding="utf-8-sig"))
        issues.extend(align_reference(rows, cues))
    report = merge_report(load_report(project.dir), issues)
    if reference is not None:
        report["meta"]["reference_file"] = reference.name
    save_report(project.dir, report)
    return report


def _print_quality_report(report: dict[str, Any]) -> None:
    stats = report.get("stats") or {}
    if stats:
        _progress("质检统计：" + "，".join(f"{kind}={count}" for kind, count in stats.items()))
    else:
        _progress("质检统计：未发现问题")
    for issue in (report.get("issues") or [])[:20]:
        span = issue.get("span") or {}
        _progress(
            f"[{issue.get('segment_id')}] {issue.get('kind')} "
            f"「{span.get('text', '')}」：{issue.get('reason', '')}"
        )


def _handle_check(args: argparse.Namespace, workspace: Workspace) -> list[dict[str, Any]]:
    project = workspace.get(args.project)
    if project is None:
        raise ValueError(f"项目不存在：{args.project}")
    report = _analyze_project(project, args.cut)
    if not args.json_output:
        _print_quality_report(report)
    result = _project_result(project)
    result.update(report)
    result["outputs"] = {
        "quality_report": str(project.dir / "quality_report.json")
    }
    return [result]


def _project_result(project: Project) -> dict[str, Any]:
    return _new_result(
        project_id=project.id,
        source=str(project.source_path) if project.source_path else None,
    )


def _print_correction_preview(preview: list[dict[str, Any]]) -> None:
    for item in preview:
        _progress(
            f"[{item['segment_id']}] {item['wrong']} => {item['right']} "
            f"× {item['count']}：{item['context']}"
        )


def _confirmed(args: argparse.Namespace) -> bool:
    if args.yes:
        return True
    _progress("应用上述纠错？[y/N]")
    return sys.stdin.readline().strip().lower() in {"y", "yes"}


def _handle_fix(args: argparse.Namespace, workspace: Workspace) -> list[dict[str, Any]]:
    project = workspace.get(args.project)
    if project is None:
        raise ValueError(f"项目不存在：{args.project}")
    if args.auto:
        return _handle_ai_fix(args, workspace, project)

    selection_path, selection, rows = _selection_payload(project, args.cut)
    correction_set = CorrectionSet.load(_corrections_path(workspace))
    preview = preview_corrections(rows, correction_set)
    _print_correction_preview(preview)

    result = _project_result(project)
    result["applied"] = 0
    result["rows"] = rows
    if not preview or not _confirmed(args):
        return [result]

    new_rows, changeset = apply_corrections(rows, correction_set)
    changeset_path = save_changeset(project.dir, changeset)
    updated_selection = dict(selection)
    updated_selection["rows"] = new_rows
    selection_path = project.write_edl(args.cut, updated_selection)

    result["applied"] = sum(int(item["count"]) for item in preview)
    result["changeset_id"] = changeset["change_id"]
    result["rows"] = new_rows
    result["outputs"] = {
        "selection": str(selection_path),
        "changeset": str(changeset_path),
    }
    return [result]


def _print_ai_preview(findings: list[dict[str, Any]]) -> None:
    for finding in findings:
        if finding.get("verdict") != "auto_fix":
            continue
        _progress(
            f"[{finding['segment_id']}] {finding['span_text']} => "
            f"{finding.get('replacement', '')}（{finding.get('confidence')}）"
        )


def _handle_ai_fix(
    args: argparse.Namespace,
    workspace: Workspace,
    project: Project,
) -> list[dict[str, Any]]:
    report = _analyze_project(project, args.cut)
    quality_rows = _quality_rows(project, args.cut)
    client = LlmClient(
        env_store=EnvStore(),
        api_vault_path=DEFAULT_API_VAULT_PATH,
    )
    if not client.available():
        raise ValueError("缺少 LLM API Key，无法运行 AI 复核")
    prompt_store = PromptStore(
        DEFAULT_PROMPTS_DIR,
        workspace.root / "_settings" / "prompts",
    )
    correction_set = CorrectionSet.load(_corrections_path(workspace))
    corrections_rights = [
        str(pair["right"])
        for pair in correction_set.pairs
        if pair.get("right")
    ]
    findings, changeset, new_issues = review_quality(
        quality_rows,
        report["issues"],
        chat_json_fn=client.chat_json,
        assemble_prompt_fn=lambda: prompt_store.assemble("quality_review"),
        known_terms=_cli_known_terms(),
        corrections_rights=corrections_rights,
    )
    _print_ai_preview(findings)
    ask_user = [
        issue
        for issue in new_issues
        if issue.get("kind") in {"ai_suspect", "term_candidate"}
    ]
    for issue in ask_user:
        suggestion = (
            f" => {issue['suggestion']}" if issue.get("suggestion") else ""
        )
        _progress(
            f"[{issue['segment_id']}] 待人工确认"
            f"「{issue['span']['text']}」{suggestion}"
        )

    auto_findings = [
        finding for finding in findings if finding.get("verdict") == "auto_fix"
    ]
    apply_auto = bool(changeset and auto_findings) and _confirmed(args)
    _selection_path, _selection, original_rows = _selection_payload(project, args.cut)
    result = _project_result(project)
    result.update(
        {
            "applied": 0,
            "ask_user": ask_user,
            "rows": original_rows,
        }
    )
    applied_segment_ids: set[str] = set()
    changeset_path: Path | None = None
    if apply_auto and changeset is not None:
        selection_path, selection, selection_rows = _selection_payload(project, args.cut)
        pending_changes = {
            str(change.get("segment_id") or ""): change
            for change in changeset.get("changes") or []
            if isinstance(change, dict)
        }
        new_rows = copy.deepcopy(selection_rows)
        for row in new_rows:
            segment_id = str(row.get("id", row.get("segment_id", "")))
            change = pending_changes.get(segment_id)
            if change is None or row.get("text") != change.get("old"):
                continue
            row["text"] = str(change.get("new") or "")
            applied_segment_ids.add(segment_id)
        applied_changes = [
            change
            for change in changeset.get("changes") or []
            if str(change.get("segment_id") or "") in applied_segment_ids
        ]
        if applied_changes:
            applied_count = sum(
                1
                for finding in auto_findings
                if str(finding.get("segment_id") or "")
                in applied_segment_ids
            )
            changeset["changes"] = applied_changes
            changeset["label"] = f"AI 自动纠错 {applied_count} 处"
            selection["rows"] = new_rows
            selection_path = project.write_edl(args.cut, selection)
            changeset_path = save_changeset(project.dir, changeset)
            result.update(
                {
                    "applied": applied_count,
                    "changeset_id": changeset["change_id"],
                    "rows": new_rows,
                    "outputs": {
                        "selection": str(selection_path),
                        "changeset": str(changeset_path),
                        "quality_report": str(
                            project.dir / "quality_report.json"
                        ),
                    },
                }
            )

    skipped_auto_keys = {
        (
            str(finding.get("segment_id") or ""),
            str(finding.get("span_text") or ""),
        )
        for finding in auto_findings
        if str(finding.get("segment_id") or "") not in applied_segment_ids
    }
    for issue in report["issues"]:
        key = (
            str(issue.get("segment_id") or ""),
            str((issue.get("span") or {}).get("text") or ""),
        )
        if key in skipped_auto_keys:
            issue["status"] = "open"

    combined = merge_report(report, [*report["issues"], *new_issues])
    combined["meta"]["ai_findings"] = findings
    if changeset_path is not None and changeset is not None:
        combined["meta"]["ai_changeset_id"] = changeset["change_id"]
    save_report(project.dir, combined)
    return [result]


def _cli_known_terms() -> list[str]:
    env_store = EnvStore()
    vocabulary_id, _ = env_store.effective("ASR_BASE_VOCABULARY_ID")
    if not vocabulary_id:
        return []
    api_key, _ = resolve_secret_key(
        "DASHSCOPE_API_KEY",
        env_store,
        api_vault_path=DEFAULT_API_VAULT_PATH,
    )
    if not api_key:
        return []
    try:
        details = VocabularyClient(api_key).query(vocabulary_id)
    except (ValueError, VocabularyError):
        _progress("热词表暂不可用，AI 复核继续使用纠错词典")
        return []
    return [
        str(item["text"])
        for item in details.get("vocabulary") or []
        if isinstance(item, dict) and item.get("text")
    ]


def _handle_reference(
    args: argparse.Namespace,
    workspace: Workspace,
) -> list[dict[str, Any]]:
    project = workspace.get(args.project)
    if project is None:
        raise ValueError(f"项目不存在：{args.project}")
    source = Path(args.subtitle).expanduser().resolve()
    if not source.is_file():
        raise ValueError(f"参考字幕不存在：{source}")
    if source.suffix.lower() not in {".srt", ".vtt"}:
        raise ValueError("参考字幕只支持 SRT/VTT")
    project.cut_dir(args.cut)
    target = project.dir / f"reference{source.suffix}"
    shutil.copyfile(source, target)
    result = _project_result(project)
    result["filename"] = target.name
    result["outputs"] = {"reference": str(target)}
    return [result]


def _handle_undo(args: argparse.Namespace, workspace: Workspace) -> list[dict[str, Any]]:
    project = workspace.get(args.project)
    if project is None:
        raise ValueError(f"项目不存在：{args.project}")

    selection_path, selection, rows = _selection_payload(project, args.cut)
    changeset = load_changeset(project.dir, args.change_id)
    restored_rows, report = undo_changeset(rows, changeset)
    updated_selection = dict(selection)
    updated_selection["rows"] = restored_rows
    selection_path = project.write_edl(args.cut, updated_selection)

    result = _project_result(project)
    result.update(report)
    result["change_id"] = args.change_id
    result["rows"] = restored_rows
    result["outputs"] = {"selection": str(selection_path)}
    return [result]


def _handle_cache_backfill(
    args: argparse.Namespace, workspace: Workspace
) -> list[dict[str, Any]]:
    cache_dir = resolve_transcript_cache_dir(workspace.root, EnvStore())
    registered = 0
    skipped = 0
    entries: list[dict[str, Any]] = []

    for summary in workspace.list_projects():
        project_id = str(summary["id"])
        project = workspace.get(project_id)
        source = project.source_path if project is not None else None
        missing = []
        if source is None or not source.is_file():
            missing.append("source")
        if project is None or not project.transcript_path.is_file():
            missing.append("transcript")
        if project is None or not project.vad_path.is_file():
            missing.append("vad")
        if missing:
            skipped += 1
            entries.append(
                {"project_id": project_id, "status": "skipped", "missing": missing}
            )
            continue

        try:
            explicit_ns = getattr(args, "namespace", None)
            state_asr = (project.read_state().get("asr") or {}) if project is not None else {}
            entry_ns = explicit_ns if explicit_ns is not None else state_asr.get("cache_namespace")
            cached = backfill_cache_entry(
                source,
                project.transcript_path,
                project.vad_path,
                cache_dir,
                namespace=entry_ns,
            )
            if cached["created"]:
                registered += 1
                status = "registered"
            else:
                skipped += 1
                status = "skipped"
            entries.append({"project_id": project_id, "status": status, **cached})
        except Exception as exc:  # noqa: BLE001 - 回填时单项失败不影响其他项目。
            skipped += 1
            entries.append(
                {"project_id": project_id, "status": "skipped", "error": str(exc)}
            )

    result = _new_result(project_id=None, source=None)
    result.update(
        {
            "registered": registered,
            "skipped": skipped,
            "entries": entries,
            "outputs": {"cache_dir": str(cache_dir)},
        }
    )
    return [result]


# ---- v2 新增子命令处理函数 ----


def _default_prep_output(source: Path, suffix_tag: str, ext: str | None = None) -> Path:
    final_ext = ext if ext is not None else (source.suffix or ".mp4")
    if not final_ext.startswith("."):
        final_ext = f".{final_ext}"
    return source.with_name(f"{source.stem}.{suffix_tag}{final_ext}")


def _handle_prep(args: argparse.Namespace, workspace: Workspace) -> list[dict[str, Any]]:
    del workspace
    source = Path(args.video).expanduser().resolve()
    if not source.is_file():
        raise ValueError(f"媒体文件不存在：{source}")

    probe = probe_media(source, sample_luma=bool(args.luma))
    result = _new_result(project_id=None, source=str(source))
    result["probe"] = probe.to_dict()

    has_ops = any(
        [
            args.hdr,
            args.grade,
            args.deadzone,
            args.sync,
            args.compress,
            args.extract_audio,
            args.remux,
        ]
    )
    if args.probe_only or not has_ops:
        if not args.json_output:
            _progress(
                f"探针：{source.name} | {probe.width}x{probe.height} @ {probe.fps:.2f}fps | "
                f"{probe.duration_ms / 1000:.2f}s | hdr={probe.hdr_kind} | audio={probe.has_audio}"
            )
        return [result]

    current_media = source
    steps: list[dict[str, Any]] = []
    explicit_out = Path(args.out).expanduser().resolve() if args.out else None
    requested_op_count = sum(
        1
        for flag in (
            args.hdr,
            args.grade,
            args.deadzone and not args.dry_run,
            args.sync,
            args.compress,
            args.extract_audio,
            args.remux,
        )
        if flag
    )
    op_index = 0

    def _step_out(tag: str, ext: str | None = None) -> Path:
        nonlocal op_index
        op_index += 1
        if explicit_out is not None and op_index == requested_op_count:
            return explicit_out
        return _default_prep_output(current_media, tag, ext=ext)

    if args.hdr:
        out_hdr = _step_out("sdr", ".mp4")
        hdr_res = convert_hdr_to_sdr(current_media, out_hdr, method=args.hdr)
        hdr_dict = hdr_res.to_dict()
        steps.append({"op": "hdr", **hdr_dict})
        result["warnings"].extend(hdr_res.warnings)
        current_media = Path(hdr_res.output_path)
        result["outputs"]["hdr"] = str(current_media)

    if args.grade:
        out_grade = _step_out(f"grade-{args.grade}", ".mp4")
        grade_res = apply_grade(
            current_media,
            out_grade,
            preset=args.grade,
            preview_seconds=args.preview,
            encoder=args.encoder,
        )
        steps.append({"op": "grade", **grade_res})
        current_media = Path(grade_res["output_path"])
        result["outputs"]["grade"] = str(current_media)

    if args.deadzone:
        dz_report = detect_deadzones(
            current_media,
            min_deadzone_s=float(args.min_deadzone),
            silence_db=float(args.silence_db),
        )
        result["warnings"].extend(dz_report.warnings)
        if args.dry_run:
            steps.append({"op": "deadzone", "dry_run": True, **dz_report.to_dict()})
        else:
            out_dz = _step_out("trimmed", ".mp4")
            dz_res = strip_deadzones(current_media, dz_report, out_dz)
            steps.append({"op": "deadzone", "report": dz_report.to_dict(), **dz_res})
            current_media = Path(dz_res["output_path"])
            result["outputs"]["deadzone"] = str(current_media)
            result["outputs"]["timeline_map"] = str(dz_res["map_path"])

    if args.sync:
        ext_audio = Path(args.sync).expanduser().resolve()
        out_sync = _step_out("synced", ".mp4")
        sync_res = sync_external_audio(
            current_media,
            ext_audio,
            out_sync,
            offset_ms=args.offset_ms,
            max_offset_s=float(args.max_offset),
            keep_original_track=bool(args.keep_original_audio),
        )
        steps.append({"op": "sync", **sync_res})
        current_media = Path(sync_res["output_path"])
        result["outputs"]["sync"] = str(current_media)

    if args.compress:
        out_cmp = _step_out("compressed", ".mp4")
        cmp_res = compress_video(
            current_media,
            out_cmp,
            crf=int(args.crf),
            target_mb=args.target_mb,
            max_height=args.max_height,
            encoder=args.encoder,
        )
        steps.append({"op": "compress", **cmp_res})
        current_media = Path(cmp_res["output_path"])
        result["outputs"]["compress"] = str(current_media)

    if args.extract_audio:
        out_audio = _step_out("audio", f".{args.audio_format}")
        aud_res = extract_audio_file(
            current_media,
            out_audio,
            audio_format=args.audio_format,
            sample_rate=args.ar,
            mono=bool(args.mono),
        )
        steps.append({"op": "extract_audio", **aud_res})
        result["outputs"]["audio"] = str(aud_res["output_path"])

    if args.remux:
        out_remux = _step_out("remux", f".{args.remux_to}")
        remux_res = remux_media(current_media, out_remux)
        steps.append({"op": "remux", **remux_res})
        current_media = Path(remux_res["output_path"])
        result["outputs"]["remux"] = str(current_media)

    if steps:
        result["outputs"]["final"] = str(
            steps[-1].get("output_path") or current_media
        )
    result["steps"] = steps
    return [result]


def _handle_retake_align(args: argparse.Namespace, workspace: Workspace) -> list[dict[str, Any]]:
    project = workspace.get(args.project)
    if project is None:
        raise ValueError(f"项目不存在：{args.project}")
    if not project.transcript_path.is_file():
        raise ValueError(f"字幕文件不存在：{project.transcript_path}")

    transcript = load_transcript(project.transcript_path)
    if args.script:
        script_path = Path(args.script).expanduser().resolve()
        if not script_path.is_file():
            raise ValueError(f"提词器脚本不存在：{script_path}")
        if script_path.suffix.lower() == ".json":
            script_input: Any = read_json(script_path)
        else:
            script_input = script_path.read_text(encoding="utf-8")
        payload = align_retakes_with_script(
            transcript,
            script_input,
            min_score=float(args.min_score),
            later_bonus=float(args.later_bonus),
        )
    else:
        payload = detect_scriptless_retakes(transcript)

    report_path = write_retake_report(
        payload["report"],
        project.cut_dir(args.cut) / "retake_report.json",
    )
    outputs: dict[str, Any] = {"retake_report": str(report_path)}
    if args.apply:
        edl_to_write = dict(payload["edl"])
        edl_to_write["source"] = "retake_align"
        edl_path = project.write_edl(args.cut, edl_to_write)
        outputs["selection"] = str(edl_path)

    result = _project_result(project)
    result["applied"] = bool(args.apply)
    result["report"] = payload["report"]
    result["outputs"] = outputs
    if not args.json_output:
        rep = payload["report"]
        if rep.get("mode") == "script":
            _progress(
                f"[{project.id}] 有脚本重读择优：命中 {rep.get('matched_count', 0)}/{rep.get('line_count', 0)}，"
                f"舍弃 {rep.get('discarded_takes_count', 0)} 遍"
            )
        else:
            _progress(
                f"[{project.id}] 无脚本重复检测：发现 {rep.get('cluster_count', 0)} 组重读簇，"
                f"建议删除 {rep.get('dropped_count', 0)} 句"
            )
    return [result]


def _semantic_review_ai(
    workspace: Workspace,
    prompts_dir: str | Path,
) -> tuple[Callable[[str, str], dict[str, Any]], Callable[[], str], str]:
    del workspace
    client = LlmClient(
        env_store=EnvStore(),
        api_vault_path=DEFAULT_API_VAULT_PATH,
    )
    if not client.available():
        raise ValueError("缺少 LLM API Key，无法运行独立语义反审")
    prompt_file = Path(prompts_dir) / "semantic-review.md"

    def _assemble() -> str:
        if prompt_file.is_file():
            text = prompt_file.read_text(encoding="utf-8").strip()
            if text:
                return text
        return DEFAULT_SEMANTIC_REVIEW_SYSTEM_PROMPT

    return (
        client.chat_json,
        _assemble,
        str(getattr(client.config, "model", "") or ""),
    )


def _handle_semantic_review(args: argparse.Namespace, workspace: Workspace) -> list[dict[str, Any]]:
    project = workspace.get(args.project)
    if project is None:
        raise ValueError(f"项目不存在：{args.project}")
    if not project.transcript_path.is_file():
        raise ValueError(f"字幕文件不存在：{project.transcript_path}")

    transcript = load_transcript(project.transcript_path)
    _sel_path, selection, _rows = _selection_payload(project, args.cut)
    policy = SemanticReviewPolicy(
        max_repairs=max(0, int(args.max_repairs)),
        max_restore_ids=max(1, int(args.max_restore_ids)),
        max_restore_seconds=max(1.0, float(args.max_restore_seconds)),
    )

    # 无删减直接零费用短路，不强依赖 LLM Key
    initial = build_semantic_review_payload(
        transcript,
        selection,
        context_padding=policy.context_padding_segments,
    )
    model_name: str | None = None
    if not initial["gaps"] and not initial["token_cuts"]:
        review_res = run_semantic_review(
            transcript,
            selection,
            chat_json_fn=lambda _s, _u: {"verdict": "pass", "issues": []},
            assemble_prompt_fn=lambda: DEFAULT_SEMANTIC_REVIEW_SYSTEM_PROMPT,
            auto_apply=bool(args.auto_apply),
            policy=policy,
            max_total_seconds=getattr(args, "max_total_seconds", None),
        )
    else:
        chat_json_fn, assemble_prompt_fn, model_name = _semantic_review_ai(
            workspace, args.prompts_dir
        )
        review_res = run_semantic_review(
            transcript,
            selection,
            chat_json_fn=chat_json_fn,
            assemble_prompt_fn=assemble_prompt_fn,
            auto_apply=bool(args.auto_apply),
            policy=policy,
            max_total_seconds=getattr(args, "max_total_seconds", None),
        )

    changeset_ids: list[str] = []
    outputs: dict[str, Any] = {}
    if args.auto_apply:
        for cs in review_res.get("changesets") or []:
            save_changeset(project.dir, cs)
            cid = cs.get("change_id")
            if cid:
                changeset_ids.append(str(cid))
        if review_res.get("auto_restored_ids") or changeset_ids:
            edl_path = project.write_edl(args.cut, review_res["selection"])
            outputs["selection"] = str(edl_path)

    checked_at = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    report_payload: dict[str, Any] = {
        "schema_version": "talkcut.semantic_review/v1",
        "cut": args.cut,
        "verdict": review_res["verdict"],
        "status": review_res["status"],
        "checked_at": checked_at,
        "model": model_name,
        "rounds": review_res.get("rounds", 0),
        "issues": review_res.get("issues") or [],
        "issues_found": len(review_res.get("issues") or []),
        "reason": review_res.get("reason"),
        "skipped_reason": review_res.get("skipped_reason"),
        "auto_applied": bool(args.auto_apply),
        "auto_restored_ids": list(review_res.get("auto_restored_ids") or []),
        "changeset_ids": changeset_ids,
    }
    report_path = project.cut_dir(args.cut) / "semantic_review.json"
    atomic_write_json(report_path, report_payload)
    outputs["semantic_review"] = str(report_path)

    handoff_path = project.cut_dir(args.cut) / "handoff.json"
    if handoff_path.is_file():
        update_handoff_qc(
            handoff_path,
            semantic_review={**report_payload, "report_path": str(report_path)},
        )
        outputs["handoff"] = str(handoff_path)

    result = _project_result(project)
    result.update(report_payload)
    result["outputs"] = outputs
    if not args.json_output:
        _progress(
            f"[{project.id}] 语义反审：{report_payload['verdict']}（问题 {report_payload['issues_found']} 项，"
            f"自动捞回 {len(report_payload['auto_restored_ids'])} 句）"
        )
    return [result]


def _resolve_qa_video_path(
    project: Project,
    cut: str,
    explicit_video: str | None,
    handoff: dict[str, Any] | None,
) -> Path:
    if explicit_video:
        p = Path(explicit_video).expanduser().resolve()
        if not p.is_file():
            raise ValueError(f"指定待检视频不存在：{p}")
        return p
    if isinstance(handoff, dict):
        rel = (handoff.get("edited") or {}).get("video_rel_path")
        if rel:
            cand = (project.cut_dir(cut) / str(rel)).resolve()
            if cand.is_file():
                return cand
    exports_dir = project.cut_exports_dir(cut)
    if exports_dir.is_dir():
        mp4s = sorted(
            (p for p in exports_dir.glob("edited-*.mp4") if p.is_file()),
            key=lambda p: p.stat().st_mtime_ns,
            reverse=True,
        )
        if mp4s:
            return mp4s[0]
    state = project.read_state()
    cut_exp = (state.get("exports_by_cut") or {}).get(cut)
    if isinstance(cut_exp, dict) and cut_exp.get("video"):
        cand = Path(str(cut_exp["video"])).expanduser().resolve()
        if cand.is_file():
            return cand
    # 严禁跨 Cut 兜底误读其他 Cut 成片：仅当旧状态 export.video 确属本 Cut 目录时才采信
    legacy_exp = state.get("export") if isinstance(state.get("export"), dict) else {}
    legacy_video = legacy_exp.get("video")
    if legacy_video:
        cand = Path(str(legacy_video)).expanduser().resolve()
        cut_root = project.cut_dir(cut).resolve()
        if cand.is_file() and cand.is_relative_to(cut_root):
            return cand
    raise ValueError(f"Cut {cut} 尚未导出成片，无可供质检的视频（请先执行 pe export {project.id} --cut {cut} 或传 --video）")


def _handle_qa(args: argparse.Namespace, workspace: Workspace) -> list[dict[str, Any]]:
    project = workspace.get(args.project)
    if project is None:
        raise ValueError(f"项目不存在：{args.project}")

    handoff_path = project.cut_dir(args.cut) / "handoff.json"
    handoff_data: dict[str, Any] | None = None
    if handoff_path.is_file():
        loaded = read_json(handoff_path)
        if isinstance(loaded, dict):
            handoff_data = loaded

    video_path = _resolve_qa_video_path(project, args.cut, args.video, handoff_data)
    asr_runner: AsrRunner | None = None
    if args.mode == "full":
        try:
            asr_runner = default_asr_runner(
                asr_mode=getattr(args, "asr_mode", None),
                local_engine=getattr(args, "local_engine", None),
                local_model=getattr(args, "local_model", None),
                diarization=False,
                api_vault_path=DEFAULT_API_VAULT_PATH,
            )
        except Exception:  # noqa: BLE001 - 交由 run_export_qa 给出缺失告警
            asr_runner = None

    qa_report = run_export_qa(
        video_path,
        handoff=handoff_data,
        mode=args.mode,
        asr_runner=asr_runner,
        window_ms=int(args.window_ms),
        max_seams=int(args.max_seams),
    )
    qa_report_path = project.cut_dir(args.cut) / "qa_report.json"
    atomic_write_json(qa_report_path, qa_report)

    outputs: dict[str, Any] = {
        "qa_report": str(qa_report_path),
        "video": str(video_path),
    }
    if handoff_path.is_file():
        update_handoff_qc(
            handoff_path,
            machine_qc={**qa_report, "report_path": str(qa_report_path)},
        )
        outputs["handoff"] = str(handoff_path)

    state = project.read_state()
    qa_summary = {
        "status": qa_report["status"],
        "mode": qa_report["mode"],
        "decode_ok": qa_report["decode_ok"],
        "loudness_ok": qa_report.get("loudness_ok"),
        "checked_at": qa_report.get("checked_at"),
        "report_path": str(qa_report_path),
    }
    exports_by_cut = dict(state.get("exports_by_cut") or {})
    cut_exp = dict(exports_by_cut.get(args.cut) or {})
    cut_exp["cut"] = args.cut
    cut_exp["qa"] = qa_summary
    exports_by_cut[args.cut] = cut_exp
    top_exp = dict(state.get("export") or {})
    if not top_exp or top_exp.get("cut", "default") == args.cut:
        top_exp["qa"] = qa_summary
        project.update_state(export=top_exp, exports_by_cut=exports_by_cut)
    else:
        project.update_state(exports_by_cut=exports_by_cut)

    result = _project_result(project)
    result["qa"] = qa_report
    result["status"] = qa_report["status"]
    result["warnings"] = list(qa_report.get("warnings") or [])
    result["outputs"] = outputs
    if qa_report["status"] == "fail" or (args.strict and qa_report["status"] != "pass"):
        result["error"] = f"导出质量回检未通过（status={qa_report['status']}）"
    if not args.json_output:
        _progress(
            f"[{project.id}] QA({args.mode})：{qa_report['status']} | decode_ok={qa_report['decode_ok']} | "
            f"loudness_ok={qa_report.get('loudness_ok')}"
        )
    return [result]


def _parse_cli_scalar(raw: str) -> Any:
    trimmed = raw.strip()
    if trimmed == "":
        return ""
    try:
        return json.loads(trimmed)
    except json.JSONDecodeError:
        return raw


def _set_dotted_key(target: dict[str, Any], dotted_key: str, value: Any) -> None:
    parts = [part.strip() for part in dotted_key.split(".") if part.strip()]
    if not parts:
        raise ValueError("字段路径 KEY 不能为空")
    cursor: dict[str, Any] = target
    for part in parts[:-1]:
        existing = cursor.get(part)
        if not isinstance(existing, dict):
            existing = {}
            cursor[part] = existing
        cursor = existing
    cursor[parts[-1]] = value


def _handle_brand(args: argparse.Namespace, workspace: Workspace) -> list[dict[str, Any]]:
    del workspace
    brands_dir = Path(args.brands_dir).expanduser() if getattr(args, "brands_dir", None) else None
    result = _new_result(project_id=None, source=None)

    if args.brand_command == "list":
        brands = list_brands(brands_dir=brands_dir)
        result["brands"] = brands
        if not args.json_output:
            for item in brands:
                _progress(f"- {item['brand_id']} ({item['display_name']}) [{item['source']}] rev={item['revision']}")
        return [result]

    if args.brand_command == "show":
        profile = load_brand_profile(
            args.name,
            project_dir=args.project_dir,
            brands_dir=brands_dir,
        )
        result["brand"] = profile
        if not args.json_output:
            _progress(f"品牌 {profile['brand_id']} ({profile.get('display_name', '')}) rev={profile.get('revision', 1)}")
        return [result]

    if args.brand_command == "init":
        profile = default_brand_profile(args.name)
        if args.display_name:
            profile["display_name"] = args.display_name
        saved_path = save_brand_profile(
            profile,
            args.name,
            confirm=bool(args.confirm),
            brands_dir=brands_dir,
        )
        loaded = load_brand_profile(args.name, brands_dir=brands_dir)
        result["brand"] = loaded
        result["outputs"] = {"brand_file": str(saved_path)}
        if not args.json_output:
            _progress(f"已初始化品牌配置：{saved_path}")
        return [result]

    if args.brand_command == "set":
        profile = load_brand_profile(args.name, brands_dir=brands_dir)
        changed = False
        if args.patch_json:
            patch_data = json.loads(args.patch_json)
            if not isinstance(patch_data, dict):
                raise ValueError("--patch-json 必须为 JSON 对象")
            for k, v in patch_data.items():
                if "." in str(k):
                    _set_dotted_key(profile, str(k), v)
                elif isinstance(v, dict) and isinstance(profile.get(k), dict):
                    profile[k].update(v)
                else:
                    profile[k] = v
            changed = True
        if args.key is not None:
            if args.value is None:
                raise ValueError("brand set 缺少 VALUE 参数")
            _set_dotted_key(profile, args.key, _parse_cli_scalar(args.value))
            changed = True
        if not changed:
            raise ValueError("请提供 KEY VALUE 或 --patch-json")
        saved_path = save_brand_profile(
            profile,
            args.name,
            confirm=bool(args.confirm),
            brands_dir=brands_dir,
        )
        loaded = load_brand_profile(args.name, brands_dir=brands_dir)
        result["brand"] = loaded
        result["outputs"] = {"brand_file": str(saved_path)}
        if not args.json_output:
            _progress(f"已更新品牌配置：{saved_path}")
        return [result]

    raise ValueError(f"未知 brand 子命令：{args.brand_command}")


def _probe_dashscope_key_presence() -> dict[str, Any]:
    """仅返回密钥存在状态与来源，严禁返回或打印明文密钥。"""
    if (os.environ.get("DASHSCOPE_API_KEY") or "").strip():
        return {"ok": True, "present": True, "source": "env"}
    env_vals = EnvStore(_REPO_ROOT / ".env").read()
    if (env_vals.get("DASHSCOPE_API_KEY") or "").strip():
        return {"ok": True, "present": True, "source": ".env"}
    vault_val = resolve_secret_key(
        "DASHSCOPE_API_KEY",
        env_store=EnvStore(_REPO_ROOT / ".env"),
        api_vault_path=DEFAULT_API_VAULT_PATH,
    )
    if vault_val and vault_val.strip():
        return {"ok": True, "present": True, "source": "api_vault"}
    return {"ok": False, "present": False, "source": "none"}


def _probe_skills_sync() -> dict[str, Any]:
    repo_skills = _REPO_ROOT / "skills"
    installed_root = Path(os.environ.get("TALKCUT_SKILLS_HOME") or (Path.home() / ".agents" / "skills"))
    skill_names = ("talkcut", "video-polish", "video-broll")
    items: list[dict[str, Any]] = []
    synced_count = 0
    for name in skill_names:
        repo_md = repo_skills / name / "SKILL.md"
        inst_md = installed_root / name / "SKILL.md"
        repo_exists = repo_md.is_file()
        inst_exists = inst_md.is_file()
        in_sync = False
        if repo_exists and inst_exists:
            in_sync = file_sha256(repo_md) == file_sha256(inst_md)
        if in_sync:
            synced_count += 1
        items.append(
            {
                "name": name,
                "repo_present": repo_exists,
                "installed_present": inst_exists,
                "in_sync": in_sync,
                "repo_path": str(repo_md) if repo_exists else None,
                "installed_path": str(inst_md) if inst_exists else None,
            }
        )
    return {
        "ok": synced_count == len(skill_names),
        "synced_count": synced_count,
        "total": len(skill_names),
        "installed_root": str(installed_root),
        "skills": items,
    }


def _probe_plugin_ready(plugin_dir: Path) -> bool:
    """探测 Layer 2 插件目录是否具备有效入口脚本（plugin.toml entry / worker.py / run.py）。"""
    if not plugin_dir.is_dir():
        return False
    manifest_path = plugin_dir / "plugin.toml"
    if manifest_path.is_file():
        try:
            with manifest_path.open("rb") as fh:
                data = tomllib.load(fh)
            entry = str((data.get("plugin") or {}).get("entry", "")).strip()
            if entry and (plugin_dir / entry).is_file():
                return True
        except Exception:
            pass
    return (plugin_dir / "worker.py").is_file() or (plugin_dir / "run.py").is_file()


def _probe_ffmpeg_libass(ffmpeg_bin: str | None) -> bool:
    """探测指定 ffmpeg 是否编入 libass（ass/subtitles 滤镜）。"""
    if not ffmpeg_bin:
        return False
    try:
        proc = subprocess.run(
            [ffmpeg_bin, "-hide_banner", "-filters"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        output = (proc.stdout or "") + "\n" + (proc.stderr or "")
        return bool(
            re.search(r"^\s*[.TDSC]{2,}\s+ass\b", output, re.MULTILINE)
            or re.search(r"\b(?:ass|subtitles)\b.*libass", output, re.IGNORECASE)
        )
    except Exception:
        return False


def _handle_doctor(args: argparse.Namespace, workspace: Workspace) -> list[dict[str, Any]]:
    del workspace
    py_ver = sys.version_info
    py_ok = (py_ver.major, py_ver.minor) >= (3, 11)

    ffmpeg_bin: str | None = None
    if sys.platform == "darwin":
        for cand in ("/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg", "/usr/local/opt/ffmpeg-full/bin/ffmpeg"):
            if Path(cand).is_file():
                ffmpeg_bin = cand
                break
    if not ffmpeg_bin:
        ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        for cand in ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"):
            if Path(cand).is_file():
                ffmpeg_bin = cand
                break

    ffprobe_bin: str | None = None
    if sys.platform == "darwin":
        for cand in ("/opt/homebrew/opt/ffmpeg-full/bin/ffprobe", "/usr/local/opt/ffmpeg-full/bin/ffprobe"):
            if Path(cand).is_file():
                ffprobe_bin = cand
                break
    if not ffprobe_bin:
        ffprobe_bin = shutil.which("ffprobe")
    if not ffprobe_bin:
        for cand in ("/opt/homebrew/bin/ffprobe", "/usr/local/bin/ffprobe"):
            if Path(cand).is_file():
                ffprobe_bin = cand
                break
    libass_ok = _probe_ffmpeg_libass(ffmpeg_bin)
    avconvert_bin = shutil.which("avconvert") if sys.platform == "darwin" else None
    uv_bin = shutil.which("uv")
    rk_bin = shutil.which("rk")
    swift_bin = shutil.which("swift") if sys.platform == "darwin" else None

    chrome_candidates = [
        shutil.which("google-chrome"),
        shutil.which("chromium"),
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" if sys.platform == "darwin" else None,
    ]
    chrome_bin = next((c for c in chrome_candidates if c and Path(c).exists()), None)

    plat = sys.platform
    arch = platform.machine().lower()
    mlx_supported = plat == "darwin" and arch in {"arm64", "aarch64"}
    auto_engine = resolve_local_engine("auto")
    model_cache_dir = Path(
        os.environ.get("TALKCUT_MODEL_CACHE_DIR") or (Path.home() / ".talkcut" / "cache" / "models")
    ).expanduser()
    cached_models = (
        sorted(p.name for p in model_cache_dir.iterdir() if not p.name.startswith("."))
        if model_cache_dir.is_dir()
        else []
    )
    asr_plugin_ready = _probe_plugin_ready(_REPO_ROOT / "plugins" / "asr_local")
    broll_plugin_ready = _probe_plugin_ready(_REPO_ROOT / "plugins" / "broll_engine")
    cover_plugin_ready = _probe_plugin_ready(_REPO_ROOT / "plugins" / "cover_engine")
    overlay_plugin_ready = _probe_plugin_ready(_REPO_ROOT / "plugins" / "overlay_bridge")

    key_info = _probe_dashscope_key_presence()
    skills_info = _probe_skills_sync()

    init_actions: list[str] = []
    if args.init:
        brands_dir = Path(os.environ.get("TALKCUT_BRANDS_DIR") or DEFAULT_BRANDS_DIR).expanduser()
        brands_dir.mkdir(parents=True, exist_ok=True)
        model_cache_dir.mkdir(parents=True, exist_ok=True)
        default_brand_file = brands_dir / "default.json"
        if not default_brand_file.is_file():
            save_brand_profile(
                default_brand_profile("default"),
                "default",
                confirm=True,
                brands_dir=brands_dir,
            )
            init_actions.append(f"initialized_brand:{default_brand_file}")
        lib = BrollLibrary(resolve_library_dir(None))
        init_actions.append(f"initialized_broll_library:{lib.root}")

    cloud_llm_ready = bool(key_info["present"])
    models_cached = bool(cached_models)
    key_info_ext = {**key_info, "cloud_llm_ready": cloud_llm_ready}

    checks: dict[str, Any] = {
        "python": {
            "ok": py_ok,
            "version": f"{py_ver.major}.{py_ver.minor}.{py_ver.micro}",
            "executable": sys.executable,
            "required": ">=3.11",
        },
        "ffmpeg": {
            "ok": bool(ffmpeg_bin and ffprobe_bin),
            "ffmpeg": ffmpeg_bin,
            "ffprobe": ffprobe_bin,
            "libass_ok": libass_ok,
            "avconvert": avconvert_bin,
        },
        "uv": {
            "ok": bool(uv_bin),
            "path": uv_bin,
        },
        "dashscope_api_key": key_info_ext,
        "cloud_llm": {
            "ok": cloud_llm_ready,
            "cloud_llm_ready": cloud_llm_ready,
            "source": key_info["source"],
            "note": (
                "已就绪（支持云端 plan/select/semantic-review 与云端 ASR）"
                if cloud_llm_ready
                else "未配置 DASHSCOPE_API_KEY（离线可用 local ASR + review 人工选句 + export + polish）"
            ),
        },
        "local_asr": {
            "ok": asr_plugin_ready,
            "platform": plat,
            "arch": arch,
            "mlx_supported": mlx_supported,
            "resolved_auto_engine": auto_engine,
            "default_models": dict(LOCAL_ASR_DEFAULT_MODELS),
            "plugin_present": asr_plugin_ready,
            "plugin_ready": asr_plugin_ready,
            "models_cached": models_cached,
            "model_cache_warm": models_cached,
            "offline_ready": bool(asr_plugin_ready and models_cached),
            "model_cache_dir": str(model_cache_dir),
            "cached_models": cached_models,
            "hf_endpoint": os.environ.get("HF_ENDPOINT") or None,
        },
        "chrome_playwright": {
            "ok": bool(chrome_bin or broll_plugin_ready),
            "chrome_path": chrome_bin,
            "broll_plugin_present": broll_plugin_ready,
        },
        "swift_vision": {
            "ok": bool(swift_bin and cover_plugin_ready),
            "supported_platform": plat == "darwin",
            "swift_path": swift_bin,
            "cover_plugin_present": cover_plugin_ready,
        },
        "rk": {
            "ok": bool(rk_bin),
            "path": rk_bin,
            "overlay_plugin_present": overlay_plugin_ready,
        },
        "skills_sync": skills_info,
    }

    required_errors: list[str] = []
    warnings: list[str] = []
    if not checks["python"]["ok"]:
        required_errors.append(f"Python 版本过低：{checks['python']['version']}（需要 >=3.11）")
    if not checks["ffmpeg"]["ok"]:
        required_errors.append("缺少 ffmpeg 或 ffprobe")
    elif not libass_ok:
        warnings.append("当前 ffmpeg 缺少 libass（ass/subtitles 滤镜），macOS 建议安装 brew install ffmpeg-full")
    if not checks["uv"]["ok"]:
        warnings.append("未检测到 uv（Layer 2 插件隔离环境将无法自动创建）")
    if not cloud_llm_ready and not asr_plugin_ready:
        warnings.append("未检测到 DASHSCOPE_API_KEY 且本地 ASR 插件不可用")
    if not skills_info["ok"]:
        warnings.append(
            f"Skills 同步未完全一致（{skills_info['synced_count']}/{skills_info['total']}），可运行 scripts/sync_skills.py"
        )

    if not args.json_output:
        rows_table = [
            ("Python >=3.11", "OK" if checks["python"]["ok"] else "FAIL", checks["python"]["version"]),
            (
                "FFmpeg/FFprobe",
                "OK" if checks["ffmpeg"]["ok"] else "FAIL",
                f"{ffmpeg_bin or 'missing'} (libass={'yes' if libass_ok else 'no'})",
            ),
            ("uv", "OK" if checks["uv"]["ok"] else "WARN", uv_bin or "missing"),
            (
                "Cloud LLM (Key)",
                "OK" if cloud_llm_ready else "WARN",
                f"cloud_llm_ready={'yes' if cloud_llm_ready else 'no'}, source={key_info['source']}",
            ),
            (
                "Local ASR",
                "OK" if checks["local_asr"]["ok"] else "WARN",
                f"auto={auto_engine} (plugin={'yes' if asr_plugin_ready else 'no'}, models_warm={'yes' if models_cached else 'no'}:{len(cached_models)})",
            ),
            ("Chrome/Playwright", "OK" if checks["chrome_playwright"]["ok"] else "WARN", chrome_bin or "plugin-only"),
            ("Swift/Vision", "OK" if checks["swift_vision"]["ok"] else "WARN", swift_bin or "unavailable"),
            ("Remotion (rk)", "OK" if checks["rk"]["ok"] else "WARN", rk_bin or "not installed"),
            ("3 Skills Sync", "OK" if skills_info["ok"] else "WARN", f"{skills_info['synced_count']}/{skills_info['total']}"),
        ]
        _progress("TalkCut Doctor 体检报告")
        _progress("-" * 68)
        for label, status_label, detail in rows_table:
            _progress(f"  {label:<20} [{status_label:<4}]  {detail}")
        _progress("-" * 68)

    result = _new_result(project_id=None, source=None)
    result["cloud_llm_ready"] = cloud_llm_ready
    result["checks"] = checks
    result["init_actions"] = init_actions
    result["warnings"] = warnings
    if required_errors:
        result["error"] = "; ".join(required_errors)
    return [result]


def _find_fallback_project_dir(target: str, workspace: Workspace) -> Path | None:
    """当多机位项目不含 state.json 时，安全定位 `<workspace>/<project_id>` 目录。"""

    cleaned = str(target or "").strip()
    if not cleaned or cleaned in {".", ".."} or "/" in cleaned or "\\" in cleaned:
        return None
    ws_root = workspace.root.resolve()
    cand = (ws_root / cleaned).resolve()
    if cand.parent != ws_root or not cand.is_dir():
        return None
    return cand


def _find_handoff_in_dir_cli(directory: Path) -> Path | None:
    if not directory.is_dir():
        return None
    direct = directory / "handoff.json"
    if direct.is_file():
        return direct.resolve()
    versioned = sorted(
        (p for p in directory.glob("handoff-*.json") if p.is_file()),
        key=lambda p: (p.stat().st_mtime_ns, p.name),
        reverse=True,
    )
    return versioned[0].resolve() if versioned else None


def _resolve_polish_target(target: str, workspace: Workspace, cut: str) -> Path:
    raw = Path(target).expanduser()
    if raw.exists():
        return raw.resolve()
    project = workspace.get(target)
    if project is not None:
        cut_dir = project.cut_dir(cut)
        handoff_file = _find_handoff_in_dir_cli(cut_dir)
        if handoff_file is not None:
            return handoff_file
        if cut_dir.is_dir():
            return cut_dir
        return project.dir

    # 多机位等无 state.json 项目兜底：只要 <workspace>/<project_id>/cuts/<cut>/handoff.json 存在即命中
    fallback_dir = _find_fallback_project_dir(target, workspace)
    if fallback_dir is not None:
        cut_name = str(cut or "default").strip() or "default"
        candidate_dirs = [fallback_dir / "cuts" / cut_name]
        if cut_name == "default":
            candidate_dirs.extend([fallback_dir / "cuts" / "multicam", fallback_dir])
        for cand_dir in candidate_dirs:
            hfile = _find_handoff_in_dir_cli(cand_dir)
            if hfile is not None:
                return hfile
        cut_dir = fallback_dir / "cuts" / cut_name
        if (cut_dir / "polish" / "polish_manifest.json").is_file() or (cut_dir / "polish" / "polish_spec.json").is_file():
            return cut_dir.resolve()
    raise ValueError(f"未找到精加工目标路径或项目：{target}")


def _handle_polish(args: argparse.Namespace, workspace: Workspace) -> list[dict[str, Any]]:
    target_path = _resolve_polish_target(args.target, workspace, args.cut)
    orch = PolishOrchestrator(repo_root=_REPO_ROOT)
    cmd = args.polish_command
    result = _new_result(project_id=None, source=str(target_path))

    if cmd == "init":
        disable_sub_polish = getattr(args, "subtitle_polish", None) is False
        payload = orch.init_project(
            target_path,
            aspect=args.aspect,
            framing=args.framing,
            brand=args.brand,
            style=args.style,
            scene=args.scene,
            srt_path=args.srt,
            visual_only=bool(args.visual_only),
            disable_subtitle_polish=disable_sub_polish,
            workdir=args.workdir,
            brands_dir=args.brands_dir,
        )
        result["project_id"] = payload.get("project_id")
        result.update(payload)
        result["outputs"] = {
            "polish_dir": payload["polish_dir"],
            "polish_spec": payload["polish_spec_path"],
            "copy_sheet": payload["copy_sheet_path"],
            "subtitle_polished_srt": payload.get("subtitle_polished_srt_path"),
            "subtitle_polish_diff": payload.get("subtitle_polish_diff_path"),
            "camera_plan": payload.get("camera_plan_path"),
        }
        return [result]

    if cmd in {"copy-sheet", "copy"}:
        action = args.action
        if action is None:
            if args.do_apply:
                action = "apply"
            elif args.do_verify:
                action = "verify"
            else:
                action = "export"

        disable_sub_polish = getattr(args, "subtitle_polish", None) is False
        ctx = None
        sidecars = None
        if target_path.is_file() and target_path.name == "polish_spec.json":
            polish_dir = target_path.parent
            spec_path = target_path
            ctx_srt: Path | None = Path(args.srt).expanduser().resolve() if args.srt else None
        else:
            ctx, sidecars = load_polish_input_context(
                target_path,
                srt_path=args.srt,
                workdir=args.workdir,
                brand_arg=args.brand,
                overlay_spec_arg=args.overlay_spec,
                brands_dir=args.brands_dir,
            )
            polish_dir = ctx.polish_dir
            spec_path = polish_dir / "polish_spec.json"
            if not spec_path.is_file() and action == "export":
                orch.init_project(
                    target_path,
                    brand=args.brand,
                    style=getattr(args, "style", None),
                    scene=getattr(args, "scene", None),
                    srt_path=args.srt,
                    disable_subtitle_polish=disable_sub_polish,
                    workdir=args.workdir,
                    brands_dir=args.brands_dir,
                )
            ctx_srt = ctx.srt_path

        sheet_path = Path(args.sheet).expanduser().resolve() if args.sheet else (polish_dir / "画面文字编订.md")
        compiled_path = polish_dir / "polish_spec.compiled.json"
        copy_lock_dir = (
            ctx.project_dir
            if ctx is not None
            else (polish_dir.parent if polish_dir.name == "polish" else polish_dir)
        )

        if action == "export":
            if not spec_path.is_file():
                raise CopySheetError(f"未找到 polish_spec.json：{spec_path}，请先执行 pe polish init")
            with cut_write_lock(copy_lock_dir, timeout_s=_CUT_LOCK_TIMEOUT_S):
                ov_path = Path(args.overlay_spec).expanduser().resolve() if args.overlay_spec else None
                ov_data = read_json(ov_path) if (ov_path and ov_path.is_file()) else None
                spec_data = read_json(spec_path)
                sub_diff_md: str | None = None
                sub_polish_info: dict[str, Any] | None = None
                if ctx is not None and sidecars is not None:
                    from cutpoint_lab.polish.orchestrator import (
                        _is_picture_locked_context,
                        _resolve_polish_style_bundle,
                        _run_subtitle_polish_if_enabled,
                    )

                    style_bundle = _resolve_polish_style_bundle(
                        ctx,
                        brand_profile=sidecars["brand_profile"],
                        is_picture_locked=_is_picture_locked_context(ctx),
                        style_arg=getattr(args, "style", None),
                        scene_arg=getattr(args, "scene", None),
                        style_state=sidecars.get("style_state"),
                        spec_meta=spec_data if isinstance(spec_data, dict) else None,
                    )
                    sub_polish_info = _run_subtitle_polish_if_enabled(
                        ctx.segments,
                        effective_plan=style_bundle["effective_plan"],
                        brand_profile=sidecars["brand_profile"],
                        out_dir=polish_dir,
                        disable_subtitle_polish=disable_sub_polish,
                        visual_only=ctx.visual_only,
                    )
                    if sub_polish_info is not None:
                        sub_diff_md = sub_polish_info["diff_markdown"]
                elif not disable_sub_polish:
                    existing_diff_path = polish_dir / "subtitle_polish_diff.json"
                    if existing_diff_path.is_file():
                        try:
                            from cutpoint_lab.polish.subtitle_polisher import render_diff_markdown

                            diff_doc = read_json(existing_diff_path)
                            if isinstance(diff_doc, dict):
                                sub_diff_md = render_diff_markdown(diff_doc)
                        except (OSError, ValueError):
                            pass

                info = export_copy_sheet(
                    spec_data,
                    sheet_path,
                    overlay_spec=ov_data,
                    srt_rel_path=str(ctx_srt) if ctx_srt else None,
                    subtitle_polish_diff_md=sub_diff_md,
                )
            result.update(info)
            if sub_polish_info is not None:
                result["subtitle_polished_srt_path"] = str(sub_polish_info["srt_path"])
                result["subtitle_polish_diff_path"] = str(sub_polish_info["diff_json_path"])
                result["subtitle_polish_stats"] = sub_polish_info["stats"]
            result["outputs"] = {
                "copy_sheet": str(sheet_path),
                "polish_spec": str(spec_path),
                "subtitle_polished_srt": str(sub_polish_info["srt_path"]) if sub_polish_info else None,
                "subtitle_polish_diff": str(sub_polish_info["diff_json_path"]) if sub_polish_info else None,
            }
            return [result]

        if action == "apply":
            with cut_write_lock(copy_lock_dir, timeout_s=_CUT_LOCK_TIMEOUT_S):
                brand_prof = load_brand_profile(
                    args.brand,
                    project_dir=polish_dir.parent,
                    brands_dir=args.brands_dir,
                )
                info = apply_copy_sheet(
                    spec_path,
                    sheet_path,
                    approval=args.approval,
                    accept_default=bool(args.accept_default),
                    overlay_spec_path=args.overlay_spec,
                    srt_path=ctx_srt,
                    brand_profile=brand_prof,
                    compiled_out_path=compiled_path,
                )
            result.update(info)
            result["outputs"] = {"compiled_spec": info["compiled_path"], "copy_sheet": str(sheet_path)}
            return [result]

        # verify
        verify_info = verify_copy_confirmation(compiled_path, sheet_path if sheet_path.is_file() else None)
        result.update(verify_info)
        result["outputs"] = {"compiled_spec": str(compiled_path), "copy_sheet": str(sheet_path)}
        if not verify_info.get("ok"):
            result["error"] = str(verify_info.get("reason") or "文案尚未锁版")
        return [result]

    if cmd == "camera":
        ctx, sidecars = load_polish_input_context(
            target_path,
            srt_path=args.srt,
            visual_only=bool(args.visual_only),
            workdir=args.workdir,
            brand_arg=args.brand,
            brands_dir=args.brands_dir,
        )
        brand_prof = sidecars["brand_profile"]
        handoff_payload = read_json(ctx.handoff_path) if (ctx.handoff_path and ctx.handoff_path.is_file()) else None
        rec = detect_framing_recommendation(
            (ctx.width, ctx.height),
            ctx.speakers,
            target_aspect=args.aspect,
            brand_profile=brand_prof,
            requested_framing=args.framing,
            handoff=handoff_payload,
        )
        cam_res = orch.generate_camera_plan(
            ctx,
            brand_profile=brand_prof,
            target_aspect=args.aspect,
            tier=rec["selected_tier"],
            calibrate_roi=args.calibrate_roi,
            force=bool(args.force),
        )
        result["project_id"] = ctx.project_id
        result["recommendation"] = rec
        result.update(cam_res)
        result["warnings"] = list(cam_res.get("warnings") or [])
        result["outputs"] = {"camera_plan": cam_res["camera_plan_path"]}
        return [result]

    if cmd == "render":
        nle_formats = [f.strip() for f in (args.export_nle or "").split(",") if f.strip()]
        sfx_off = bool(args.sfx and str(args.sfx).strip().lower() == "off")
        sfx_arg = None if sfx_off else args.sfx
        extra_render_kwargs: dict[str, Any] = {}
        render_params = inspect.signature(orch.render).parameters
        if "cover_aspects" in render_params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in render_params.values()
        ):
            extra_render_kwargs["cover_aspects"] = getattr(args, "cover_aspects", "auto")
        payload = orch.render(
            target_path,
            aspect=args.aspect,
            framing=args.framing,
            brand=args.brand,
            style=args.style,
            scene=args.scene,
            preview_window=args.preview_window,
            srt_path=args.srt,
            visual_only=bool(args.visual_only),
            camera_plan_path=args.camera_plan,
            broll_plan_path=args.broll_plan,
            overlay_spec_path=args.overlay_spec,
            sfx_plan_path=sfx_arg,
            disable_sfx=sfx_off,
            bgm_path=args.bgm,
            workdir=args.workdir,
            brands_dir=args.brands_dir,
            encoder=args.encoder,
            overlay_backend=args.overlay_backend,
            skip_cover=not bool(args.cover),
            cover_template=None if getattr(args, "cover_template", "auto") == "auto" else args.cover_template,
            cover_first_frame=getattr(args, "cover_first_frame", None),
            skip_review_board=bool(args.skip_review_board),
            export_nle_formats=nle_formats,
            allow_unconfirmed_copy=bool(args.allow_unconfirmed_copy),
            allow_unconfirmed_bgm=bool(getattr(args, "allow_unconfirmed_bgm", False)),
            disable_subtitle_polish=(getattr(args, "subtitle_polish", None) is False),
            disable_track_b=(getattr(args, "track_b", True) is False),
            force=bool(args.force),
            dry_run=bool(args.dry_run),
            **extra_render_kwargs,
        )
        result["project_id"] = (payload.get("manifest") or {}).get("project_id")
        result["overlay_backend_requested"] = args.overlay_backend
        result["style_pack"] = ((payload.get("manifest") or {}).get("pipeline_config") or {}).get("style_pack")
        result["scene"] = ((payload.get("manifest") or {}).get("pipeline_config") or {}).get("scene")
        result["preview_window"] = payload.get("preview_window")
        result["manifest"] = payload["manifest"]
        result["warnings"] = list(payload.get("warnings") or [])
        outputs_map: dict[str, Any] = {
            "manifest": payload["manifest_path"],
            "filter_complex": payload["filter_complex_path"],
        }
        final_rel = ((payload["manifest"].get("outputs") or {}).get("final_video") or {}).get("rel_path")
        if not args.dry_run and final_rel:
            outputs_map["final_video"] = str(Path(payload["manifest_path"]).parent / final_rel)
        result["outputs"] = outputs_map
        return [result]

    if cmd in {"dashboard", "review"}:
        if target_path.is_file() and target_path.name == "polish_manifest.json":
            polish_dir = target_path.parent
            manifest_paths = [target_path]
        elif (target_path / "polish_manifest.json").is_file():
            polish_dir = target_path
            manifest_paths = [target_path / "polish_manifest.json"]
        elif (target_path / "polish" / "polish_manifest.json").is_file():
            polish_dir = target_path / "polish"
            manifest_paths = [polish_dir / "polish_manifest.json"]
        elif target_path.is_file() and (
            target_path.name == "handoff.json"
            or (target_path.name.startswith("handoff-") and target_path.suffix.lower() == ".json")
        ):
            polish_dir = target_path.parent / "polish"
            cand_m = polish_dir / "polish_manifest.json"
            manifest_paths = [cand_m] if cand_m.is_file() else []
        else:
            polish_dir = Path(args.workdir).expanduser().resolve() if args.workdir else (target_path / "polish")
            manifest_paths = sorted(target_path.rglob("polish_manifest.json")) if target_path.is_dir() else []

        if args.import_decisions:
            if not manifest_paths:
                raise PolishError(f"未找到可回写的 polish_manifest.json：{target_path}")
            imp_res = import_review_decisions(args.import_decisions, manifest_paths)
            result.update(imp_res)
            result["outputs"] = {"decisions": imp_res["decisions_path"]}
            return [result]

        clips_input: list[dict[str, Any]] = []
        for mp in manifest_paths:
            mdata = read_json(mp)
            mdir = mp.parent
            fv_rel = ((mdata.get("outputs") or {}).get("final_video") or {}).get("rel_path")
            fv_path = (mdir / fv_rel) if fv_rel else None
            srt_rel = ((mdata.get("outputs") or {}).get("subtitles") or {}).get("srt_rel_path")
            srt_p = (mdir / srt_rel) if srt_rel else None
            clips_input.append(
                {
                    "clip_id": mdata.get("cut_name") or mdir.name,
                    "project_id": mdata.get("project_id") or mdir.parent.name,
                    "cut_name": mdata.get("cut_name") or "default",
                    "title": mdata.get("project_id") or mdir.name,
                    "duration_ms": ((mdata.get("outputs") or {}).get("final_video") or {}).get("duration_ms", 0),
                    "framing_tier": (mdata.get("pipeline_config") or {}).get("framing_tier", "center"),
                    "aspect_ratio": (mdata.get("pipeline_config") or {}).get("aspect_ratio", "9x16"),
                    "video_path": str(fv_path) if (fv_path and fv_path.is_file()) else None,
                    "srt_path": str(srt_p) if (srt_p and srt_p.is_file()) else None,
                    "final_video_sha256": ((mdata.get("outputs") or {}).get("final_video") or {}).get("sha256", ""),
                    "qc": mdata.get("qc") or {},
                }
            )
        if not clips_input:
            ctx, _sidecars = load_polish_input_context(target_path, workdir=args.workdir)
            clips_input.append(
                {
                    "clip_id": ctx.cut_name,
                    "project_id": ctx.project_id,
                    "cut_name": ctx.cut_name,
                    "title": str(ctx.theme.get("title") or ctx.project_id),
                    "duration_ms": ctx.duration_ms,
                    "video_path": str(ctx.video_path),
                    "srt_path": str(ctx.srt_path) if ctx.srt_path else None,
                    "chapters": ctx.chapters,
                    "segments": ctx.segments,
                    "quotes": ctx.quotes,
                    "qc": ctx.upstream_qc,
                }
            )
            polish_dir = ctx.polish_dir

        out_dir = Path(args.out).expanduser().resolve() if args.out else (polish_dir / "review")
        board_res = build_review_dashboard(
            clips_input,
            out_dir,
            batch_title=args.title or "成片批次验收看板",
            generate_previews=bool(args.generate_previews),
            extract_frames=bool(args.extract_frames),
        )
        if args.open:
            webbrowser.open(Path(board_res["index_html"]).resolve().as_uri())
        result.update(board_res)
        result["outputs"] = {
            "index_html": board_res["index_html"],
            "manifest_json": board_res["manifest_json"],
        }
        return [result]

    if cmd in {"nle", "export-nle"}:
        ctx, sidecars = load_polish_input_context(
            target_path,
            srt_path=args.srt,
            workdir=args.workdir,
            brand_arg=args.brand,
            camera_plan_arg=args.camera_plan,
            broll_plan_arg=args.broll_plan,
            overlay_spec_arg=args.overlay_spec,
            sfx_plan_arg=args.sfx,
            bgm_arg=args.bgm,
            brands_dir=args.brands_dir,
        )
        formats = [f.strip() for f in (args.nle_formats or "fcpxml,otio,jianying").split(",") if f.strip()]
        camera_plan_data: dict[str, Any] | None = None
        cam_plan_path = sidecars.get("camera_plan_path")
        if cam_plan_path is not None and Path(cam_plan_path).is_file():
            loaded_cam = read_json(cam_plan_path)
            if isinstance(loaded_cam, dict):
                camera_plan_data = loaded_cam
        nle_res = orch.export_nle(
            ctx,
            formats=formats,
            camera_plan=camera_plan_data,
            broll_plan=sidecars.get("broll_plan"),
            overlay_spec=sidecars.get("overlay_spec"),
            sfx_plan=sidecars.get("sfx_plan"),
            bgm_path=sidecars.get("bgm_path"),
            out_dir=args.out,
            copy_media=bool(args.copy_media),
            jianying_drafts_dir=args.jianying_drafts_dir,
        )
        result["project_id"] = ctx.project_id
        result.update(nle_res)
        result["outputs"] = {"nle_exports": nle_res.get("exports", [])}
        return [result]

    raise ValueError(f"未知 polish 子命令：{cmd}")


def _resolve_broll_plan_path(target: str, workspace: Workspace, cut: str) -> Path:
    raw = Path(target).expanduser()
    if raw.is_file():
        return raw.resolve()
    if raw.is_dir():
        cand = raw / "broll_plan.json"
        if cand.is_file():
            return cand.resolve()
        raise BrollPlanError(f"目录中未找到 broll_plan.json：{raw}", exit_code=2)
    project = workspace.get(target)
    if project is not None:
        cut_name = str(cut or "default").strip() or "default"
        for cand in (
            project.cut_dir(cut_name) / "broll_plan.json",
            project.cut_dir(cut_name) / "polish" / "broll_plan.json",
            project.dir / "broll_plan.json",
        ):
            if cand.is_file():
                return cand.resolve()
        if cut_name == "default":
            cuts_root = project.dir / "cuts"
            if cuts_root.is_dir():
                matched_plans: list[Path] = []
                for cdir in sorted(p for p in cuts_root.iterdir() if p.is_dir()):
                    for sub_cand in (cdir / "broll_plan.json", cdir / "polish" / "broll_plan.json"):
                        if sub_cand.is_file():
                            matched_plans.append(sub_cand.resolve())
                            break
                if len(matched_plans) == 1:
                    return matched_plans[0]
        raise BrollPlanError(f"项目 {project.id} (cut={cut_name}) 尚未生成 broll_plan.json", exit_code=2)

    # 多机位等无 state.json 项目兜底寻址
    fallback_dir = _find_fallback_project_dir(target, workspace)
    if fallback_dir is not None:
        cut_name = str(cut or "default").strip() or "default"
        candidates = [
            fallback_dir / "cuts" / cut_name / "broll_plan.json",
            fallback_dir / "cuts" / cut_name / "polish" / "broll_plan.json",
        ]
        if cut_name == "default":
            candidates.extend(
                [
                    fallback_dir / "cuts" / "multicam" / "broll_plan.json",
                    fallback_dir / "cuts" / "multicam" / "polish" / "broll_plan.json",
                ]
            )
        candidates.append(fallback_dir / "broll_plan.json")
        for cand in candidates:
            if cand.is_file():
                return cand.resolve()
        if _find_handoff_in_dir_cli(fallback_dir / "cuts" / cut_name) is not None or (
            cut_name == "default" and _find_handoff_in_dir_cli(fallback_dir / "cuts" / "multicam") is not None
        ):
            raise BrollPlanError(f"项目 {fallback_dir.name} (cut={cut_name}) 尚未生成 broll_plan.json", exit_code=2)
    raise BrollPlanError(f"未找到 B-roll 方案文件或项目：{target}", exit_code=2)


def _handle_broll(args: argparse.Namespace, workspace: Workspace) -> list[dict[str, Any]]:
    cmd = args.broll_command
    result = _new_result(project_id=None, source=args.target)

    if cmd == "plan":
        raw = Path(args.target).expanduser()
        handoff_path: Path | None = None
        video_path: Path | None = None
        project_id: str | None = None
        project_dir: Path | None = None
        if raw.exists():
            resolved = raw.resolve()
            if resolved.is_file() and resolved.suffix.lower() == ".json":
                handoff_path = resolved
                project_dir = resolved.parent
            elif resolved.is_dir():
                if (resolved / "handoff.json").is_file():
                    handoff_path = resolved / "handoff.json"
                    project_dir = resolved
                else:
                    versioned_h = sorted(
                        (p for p in resolved.glob("handoff-*.json") if p.is_file()),
                        key=lambda p: (p.stat().st_mtime_ns, p.name),
                        reverse=True,
                    )
                    if versioned_h:
                        handoff_path = versioned_h[0]
                        project_dir = resolved
                    else:
                        raise BrollPlanError(f"目录中缺少 handoff.json 或 handoff-*.json：{resolved}", exit_code=2)
            else:
                video_path = resolved
                project_dir = resolved.parent
        else:
            project = workspace.get(args.target)
            explicit_cut = str(args.cut).strip() if args.cut is not None and str(args.cut).strip() else None
            cut_name = explicit_cut or "default"
            if project is not None:
                project_id = project.id
                project_dir = project.cut_dir(cut_name)
                hfile = _find_handoff_in_dir_cli(project_dir)
                if hfile is not None:
                    handoff_path = hfile
                elif explicit_cut is None:
                    cuts_root = project.dir / "cuts"
                    cut_matches: list[tuple[str, Path, Path]] = []
                    if cuts_root.is_dir():
                        for cdir in sorted(p for p in cuts_root.iterdir() if p.is_dir()):
                            cand_h = _find_handoff_in_dir_cli(cdir)
                            if cand_h is not None:
                                cut_matches.append((cdir.name, cdir, cand_h))
                    if len(cut_matches) == 1:
                        _, project_dir, handoff_path = cut_matches[0]
                    elif len(cut_matches) > 1:
                        available = ", ".join(name for name, _, _ in cut_matches)
                        raise BrollPlanError(
                            f"项目 {project.id} 存在多个已导出 Cut（{available}），请显式传入 --cut <name> 或直接传入目标 handoff.json 路径",
                            exit_code=2,
                        )
                    else:
                        raise BrollPlanError(
                            f"项目 {project.id} 尚未产出定稿 handoff.json（禁止静默回退到未剪辑原片）；请先完成 `pe export {project.id}`，或显式传入 handoff.json / --cut",
                            exit_code=2,
                        )
                else:
                    raise BrollPlanError(
                        f"项目 {project.id} (cut={cut_name}) 缺少定稿 handoff.json；请先完成 `pe export {project.id} --cut {cut_name}` 或显式传入 handoff.json 路径",
                        exit_code=2,
                    )
            else:
                # 多机位等无 state.json 项目兜底：只要 <workspace>/<project_id>/cuts/<cut>/handoff.json 存在即命中
                fallback_dir = _find_fallback_project_dir(args.target, workspace)
                found_hfile: Path | None = None
                if fallback_dir is not None:
                    cand_dirs = [fallback_dir / "cuts" / cut_name]
                    if explicit_cut is None:
                        cand_dirs.extend([fallback_dir / "cuts" / "multicam", fallback_dir])
                    for cdir in cand_dirs:
                        found_hfile = _find_handoff_in_dir_cli(cdir)
                        if found_hfile is not None:
                            break
                    if found_hfile is None and explicit_cut is None and (fallback_dir / "cuts").is_dir():
                        fb_matches = [
                            cand_h
                            for cdir in sorted(p for p in (fallback_dir / "cuts").iterdir() if p.is_dir())
                            if (cand_h := _find_handoff_in_dir_cli(cdir)) is not None
                        ]
                        if len(fb_matches) == 1:
                            found_hfile = fb_matches[0]
                if found_hfile is None:
                    raise BrollPlanError(f"未找到目标文件或项目：{args.target}", exit_code=2)
                project_id = fallback_dir.name if fallback_dir is not None else args.target
                project_dir = found_hfile.parent
                handoff_path = found_hfile

        brand_prof = (
            load_brand_profile(args.brand, project_dir=project_dir, brands_dir=args.brands_dir)
            if args.brand
            else None
        )
        sources_list = (
            [s.strip() for s in args.sources.split(",") if s.strip()]
            if args.sources
            else None
        )
        payload = plan_broll(
            handoff_path=handoff_path,
            video_path=video_path,
            srt_path=args.srt,
            project_id=project_id,
            project_dir=project_dir,
            library_dir=args.library_dir,
            brand_profile=brand_prof,
            density=args.density,
            style=args.style,
            sources=sources_list,
            offline=bool(args.offline),
            output_plan_path=args.out,
            enable_sfx=not bool(args.no_sfx),
            repo_root=_REPO_ROOT,
            context_summary=getattr(args, "context_summary", None),
        )
        result["project_id"] = project_id or (payload["plan"].get("project_id") if isinstance(payload.get("plan"), dict) else None)
        result.update(payload)
        result["outputs"] = {
            "broll_plan": payload["plan_path"],
            "graphic_overlays": payload["graphic_overlays_path"],
        }
        return [result]

    plan_path = _resolve_broll_plan_path(args.target, workspace, args.cut)
    result["source"] = str(plan_path)

    if cmd == "review":
        payload = review_broll(
            plan_path,
            output_html_path=args.out,
            serve=bool(args.serve),
            open_browser=bool(args.open),
            timeout_sec=float(args.timeout),
            media_source_path=args.media,
            library_dir=args.library_dir,
        )
        result.update(payload)
        result["outputs"] = {
            "contact_sheet": payload["html_path"],
            "broll_plan": payload["plan_path"],
        }
        if args.serve and not payload.get("confirmed"):
            result["error"] = "Contact Sheet 选片锁定超时未确认"
        return [result]

    if cmd == "lock":
        payload = lock_broll(
            plan_path,
            from_plan_path=args.from_plan,
            accept_top1_unsafe=bool(args.accept_top1_unsafe),
        )
        result.update(payload)
        result["outputs"] = {"broll_plan": payload["plan_path"]}
        return [result]

    if cmd == "fetch":
        payload = fetch_broll(
            plan_path,
            output_dir=args.out,
            library_dir=args.library_dir,
            accept_top1_unsafe=bool(args.accept_top1_unsafe),
            copy_assets=not bool(args.no_copy),
            flywheel=not bool(args.no_flywheel),
            write_sfx=not bool(args.no_sfx),
            sfx_plan_path=args.sfx_plan,
            overlay_spec_path=args.overlay_spec,
            repo_root=_REPO_ROOT,
        )
        result.update(payload)
        result["outputs"] = {
            "broll_plan": payload.get("plan_path", str(plan_path)),
            "assets_dir": payload.get("assets_dir"),
        }
        failed_items = payload.get("failed") or []
        if failed_items:
            failed_ids = ", ".join(str(item.get("slot_id") or "?") for item in failed_items if isinstance(item, dict))
            result["error"] = f"B-roll 素材拉取失败（{len(failed_items)} 个槽位）：{failed_ids}"
        return [result]

    raise ValueError(f"未知 broll 子命令：{cmd}")


def _handle_broll_lib(args: argparse.Namespace, workspace: Workspace) -> list[dict[str, Any]]:
    del workspace
    cmd = args.broll_lib_command
    result = _new_result(project_id=None, source=None)

    if cmd == "init":
        lib = BrollLibrary(args.library_dir)
        result["library_dir"] = str(lib.root)
        result["outputs"] = {"library_dir": str(lib.root), "db": str(lib.db_path)}
        return [result]

    if cmd == "scan":
        payload = scan_library(
            args.scan_dir,
            library_dir=args.library_dir,
            mount_id=args.mount_id,
            vlm_mode=args.vlm,
            vlm_model=args.vlm_model,
            concurrency=int(args.concurrency),
            rescan=bool(args.rescan),
            repo_root=_REPO_ROOT,
        )
        result["source"] = str(Path(args.scan_dir).expanduser().resolve())
        result.update(payload)
        result["outputs"] = {"library_dir": payload["library_dir"]}
        return [result]

    if cmd == "search":
        hits = search_library(
            args.query,
            library_dir=args.library_dir,
            orientation=args.orientation,
            mode=args.mode,
            min_duration_ms=int(args.min_duration_ms),
            allow_frontal_face=bool(args.allow_frontal_face),
            allow_text=bool(args.allow_text),
            project_id=args.project_id,
            limit=int(args.limit),
        )
        result["query"] = args.query
        result["count"] = len(hits)
        result["hits"] = hits
        return [result]

    if cmd == "stats":
        lib = BrollLibrary(args.library_dir)
        st = lib.stats(mount_id=args.mount_id)
        result.update(st)
        result["outputs"] = {"library_dir": str(lib.root)}
        return [result]

    if cmd in {"sync-sidecar", "sync"}:
        lib = BrollLibrary(args.library_dir)
        exported: list[dict[str, Any]] = []
        if args.export_manifest:
            target_mounts = [args.mount_id] if args.mount_id else lib.online_mount_ids()
            for mid in target_mounts:
                exported.append(lib.export_manifest(mid))
        sync_res = lib.sync(mount_id=args.mount_id, force=bool(args.force))
        result["exported"] = exported
        result["sync"] = sync_res
        result["outputs"] = {"library_dir": str(lib.root)}
        return [result]

    if cmd == "mount":
        lib = BrollLibrary(args.library_dir)
        mounted = lib.mount(args.root_path, name=args.name, readonly=bool(args.readonly))
        result["mount"] = mounted
        result["outputs"] = {"library_dir": str(lib.root)}
        return [result]

    if cmd == "unmount":
        lib = BrollLibrary(args.library_dir)
        unmounted = lib.unmount(args.name, purge_index=bool(args.purge))
        result["unmount"] = unmounted
        result["outputs"] = {"library_dir": str(lib.root)}
        return [result]

    raise ValueError(f"未知 broll-lib 子命令：{cmd}")


_MULTICAM_ANGLE_ROLES = frozenset({"host", "guest", "wide", "aux", "speaker_close", "alternate", "detail"})


class _CliExitError(RuntimeError):
    """携带标准 CLI 退出码的受控错误（1=业务错误，2=依赖缺失，3=隐私拦截，4=契约校验失败）。"""

    def __init__(self, message: str, *, exit_code: int = 1, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.exit_code = int(exit_code)
        self.details = dict(details or {})


def _parse_multicam_size(raw: str | None) -> list[int] | None:
    if not raw:
        return None
    text = str(raw).strip().lower().replace(":", "x")
    parts = [p.strip() for p in text.split("x") if p.strip()]
    if len(parts) != 2:
        raise ValueError(f"非法分辨率参数 {raw!r}，应为 WxH（例如 1920x1080）")
    try:
        w, h = int(parts[0]), int(parts[1])
    except ValueError as exc:
        raise ValueError(f"分辨率必须为正偶数整数：{raw!r}") from exc
    if w < 64 or h < 64 or w % 2 != 0 or h % 2 != 0:
        raise ValueError(f"分辨率必须为 >=64 的正偶数：{w}x{h}")
    return [w, h]


def _parse_multicam_color_roi(raw: str | None) -> tuple[int, int, int, int] | None:
    if not raw:
        return None
    parts = [p.strip() for p in str(raw).split(",") if p.strip()]
    if len(parts) != 4:
        raise ValueError(f"非法 --color-roi 参数 {raw!r}，应为 x,y,w,h")
    try:
        vals = tuple(int(p) for p in parts)
    except ValueError as exc:
        raise ValueError(f"--color-roi 必须为 4 个整数：{raw!r}") from exc
    return (vals[0], vals[1], vals[2], vals[3])


def _parse_multicam_cam_specs(specs: list[str], *, seen_ids: set[str] | None = None) -> list[CameraAngleInput]:
    angles: list[CameraAngleInput] = []
    used_ids = set(seen_ids or ())
    for idx, raw in enumerate(specs):
        text = str(raw or "").strip()
        if "=" not in text:
            raise ValueError(
                f"非法 --cam 参数 {raw!r}，格式应为 role=path1,path2 或 cam_id:role=path1,path2"
            )
        lhs, rhs = text.split("=", 1)
        lhs = lhs.strip()
        clip_paths = [str(Path(p.strip()).expanduser().resolve()) for p in rhs.split(",") if p.strip()]
        if not clip_paths:
            raise ValueError(f"--cam {raw!r} 缺少视频文件路径")

        speaker_id: str | None = None
        if ":" in lhs:
            parts = [p.strip() for p in lhs.split(":")]
            if len(parts) not in (2, 3) or not parts[0] or not parts[1]:
                raise ValueError(f"非法机位声明 {lhs!r}，应为 cam_id:role 或 cam_id:role:speaker_id")
            cam_id = parts[0]
            role = parts[1].lower()
            if len(parts) == 3 and parts[2]:
                speaker_id = parts[2]
        else:
            role = lhs.lower()
            if role not in _MULTICAM_ANGLE_ROLES:
                allowed = ", ".join(sorted(_MULTICAM_ANGLE_ROLES))
                raise ValueError(
                    f"未知机位角色 {lhs!r}（支持：{allowed}），自定义机位 ID 请使用 cam_id:role=path 语法"
                )
            base_id = role
            cam_id = base_id
            suffix = 2
            while cam_id in used_ids:
                cam_id = f"{base_id}_{suffix}"
                suffix += 1

        if role not in _MULTICAM_ANGLE_ROLES:
            allowed = ", ".join(sorted(_MULTICAM_ANGLE_ROLES))
            raise ValueError(f"机位 {cam_id!r} 的角色 {role!r} 非法，允许：{allowed}")
        if cam_id in used_ids:
            raise ValueError(f"重复的机位 ID：{cam_id!r}")
        used_ids.add(cam_id)
        angles.append(
            CameraAngleInput(
                camera_id=cam_id,
                role=role,
                clip_paths=clip_paths,
                speaker_id=speaker_id,
                priority=idx,
            )
        )
    return angles


def _parse_multicam_audio_specs(
    iso_specs: list[str],
    master_audio: str | None,
) -> list[AudioTrackInput]:
    if iso_specs and master_audio:
        raise ValueError("--audio-iso 与 --master-audio 不能同时指定，请按录音拓扑二选一")

    tracks: list[AudioTrackInput] = []
    used_ids: set[str] = set()
    for raw in iso_specs:
        text = str(raw or "").strip()
        if "=" not in text:
            raise ValueError(f"非法 --audio-iso 参数 {raw!r}，格式应为 role=wav 或 track_id:role=wav")
        lhs, rhs = text.split("=", 1)
        lhs = lhs.strip()
        audio_path = str(Path(rhs.strip()).expanduser().resolve())
        if not rhs.strip():
            raise ValueError(f"--audio-iso {raw!r} 缺少音频文件路径")

        if ":" in lhs:
            parts = [p.strip() for p in lhs.split(":")]
            if len(parts) not in (2, 3) or not parts[0] or not parts[1]:
                raise ValueError(f"非法 ISO 音轨声明 {lhs!r}，应为 track_id:role 或 track_id:role:speaker_id")
            track_id = parts[0]
            role = parts[1].lower()
            speaker_id = parts[2] if len(parts) == 3 and parts[2] else (role if role in {"host", "guest"} else track_id)
        else:
            key = lhs
            role_l = key.lower()
            if role_l in {"host", "guest", "iso"}:
                role = role_l
                base_tid = f"iso_{role_l}"
                track_id = base_tid
                suffix = 2
                while track_id in used_ids:
                    track_id = f"{base_tid}_{suffix}"
                    suffix += 1
                speaker_id = role_l if role_l in {"host", "guest"} else track_id
            else:
                role = "iso"
                track_id = key
                speaker_id = key

        if track_id in used_ids:
            raise ValueError(f"重复的音轨 ID：{track_id!r}")
        used_ids.add(track_id)
        tracks.append(
            AudioTrackInput(
                track_id=track_id,
                path=audio_path,
                role=role,
                speaker_id=speaker_id,
            )
        )

    if master_audio:
        tracks.append(
            AudioTrackInput(
                track_id="master",
                path=str(Path(master_audio).expanduser().resolve()),
                role="master",
                speaker_id=None,
            )
        )
    return tracks


def _parse_multicam_manual_anchors(specs: list[str]) -> dict[str, list[dict[str, int]]]:
    anchors: dict[str, list[dict[str, int]]] = {}
    for raw in specs:
        text = str(raw or "").strip()
        parts = text.rsplit(":", 2)
        if len(parts) != 3 or not parts[0].strip():
            raise ValueError(f"非法 --manual-anchor {raw!r}，格式应为 clip_id:session_ms:source_ms")
        clip_id = parts[0].strip()
        try:
            sess_ms = int(round(float(parts[1].strip())))
            src_ms = int(round(float(parts[2].strip())))
        except ValueError as exc:
            raise ValueError(f"--manual-anchor 时间戳必须为整数毫秒：{raw!r}") from exc
        anchors.setdefault(clip_id, []).append({"session_ms": sess_ms, "source_ms": src_ms})
    return anchors


def _parse_multicam_speaker_map(specs: list[str] | None) -> dict[str, str] | None:
    if not specs:
        return None
    mapping: dict[str, str] = {}
    for entry in specs:
        for item in str(entry or "").split(","):
            piece = item.strip()
            if not piece:
                continue
            if "=" not in piece:
                raise ValueError(f"非法 --speaker-map 项 {piece!r}，应为 SPEAKER_ID=CAMERA_ID")
            k, v = piece.split("=", 1)
            k_s, v_s = k.strip(), v.strip()
            if not k_s or not v_s:
                raise ValueError(f"非法 --speaker-map 项 {piece!r}")
            mapping[k_s] = v_s
    return mapping or None


def _parse_multicam_luts(specs: list[str] | None) -> dict[str, str]:
    luts: dict[str, str] = {}
    for raw in specs or ():
        text = str(raw or "").strip()
        if "=" not in text:
            raise ValueError(f"非法 --lut 参数 {raw!r}，应为 camera_id=path/to/lut.cube")
        cam_id, lut_path = text.split("=", 1)
        cam_s = cam_id.strip()
        path_s = lut_path.strip()
        if not cam_s or not path_s:
            raise ValueError(f"非法 --lut 参数 {raw!r}")
        luts[cam_s] = str(Path(path_s).expanduser().resolve())
    return luts


def _load_multicam_session_manifest(
    manifest_path: Path,
) -> tuple[str | None, list[CameraAngleInput], list[AudioTrackInput], dict[str, list[dict[str, Any]]]]:
    if not manifest_path.is_file():
        raise FileNotFoundError(f"会话清单不存在：{manifest_path}")
    try:
        raw = read_json(manifest_path)
    except Exception as exc:  # noqa: BLE001
        raise _CliExitError(f"会话清单 JSON 解析失败：{exc}", exit_code=4) from exc
    if not isinstance(raw, Mapping):
        raise _CliExitError("会话清单必须为 JSON 对象", exit_code=4)

    base_dir = manifest_path.parent

    def _resolve_rel(p: str) -> str:
        cand = Path(str(p)).expanduser()
        if not cand.is_absolute():
            cand = base_dir / cand
        return str(cand.resolve())

    project_id = str(raw.get("project_id")).strip() if raw.get("project_id") else None

    angles: list[CameraAngleInput] = []
    raw_angles = raw.get("angles") or raw.get("cameras") or []
    for idx, item in enumerate(raw_angles):
        if not isinstance(item, Mapping):
            continue
        cam_id = str(item.get("camera_id") or item.get("id") or f"cam_{idx + 1}").strip()
        role = str(item.get("role") or "aux").strip().lower()
        raw_clips = item.get("clip_paths") or item.get("clips")
        if raw_clips is None and item.get("path"):
            raw_clips = [item["path"]]
        clip_paths: list[str] = []
        for cp in raw_clips or ():
            if isinstance(cp, Mapping) and cp.get("path"):
                clip_paths.append(_resolve_rel(str(cp["path"])))
            elif isinstance(cp, str) and cp.strip():
                clip_paths.append(_resolve_rel(cp.strip()))
        angles.append(
            CameraAngleInput(
                camera_id=cam_id,
                role=role,
                clip_paths=clip_paths,
                speaker_id=str(item["speaker_id"]).strip() if item.get("speaker_id") else None,
                priority=int(item.get("priority", idx)),
            )
        )

    audio_tracks: list[AudioTrackInput] = []
    raw_tracks = raw.get("audio_tracks") or []
    for idx, tr in enumerate(raw_tracks):
        if not isinstance(tr, Mapping) or not tr.get("path"):
            continue
        audio_tracks.append(
            AudioTrackInput(
                track_id=str(tr.get("track_id") or tr.get("id") or f"track_{idx + 1}").strip(),
                path=_resolve_rel(str(tr["path"])),
                role=str(tr.get("role") or "master").strip().lower(),
                speaker_id=str(tr["speaker_id"]).strip() if tr.get("speaker_id") else None,
            )
        )
    if not audio_tracks and isinstance(raw.get("audio_iso"), Mapping):
        for k, v in raw["audio_iso"].items():
            if v:
                key = str(k).strip()
                role = key.lower() if key.lower() in {"host", "guest", "iso"} else "iso"
                audio_tracks.append(
                    AudioTrackInput(
                        track_id=f"iso_{key}",
                        path=_resolve_rel(str(v)),
                        role=role,
                        speaker_id=key,
                    )
                )
    if not audio_tracks and raw.get("master_audio"):
        audio_tracks.append(
            AudioTrackInput(
                track_id="master",
                path=_resolve_rel(str(raw["master_audio"])),
                role="master",
                speaker_id=None,
            )
        )

    manual_anchors: dict[str, list[dict[str, Any]]] = {}
    if isinstance(raw.get("manual_anchors"), Mapping):
        for k, v in raw["manual_anchors"].items():
            if isinstance(v, list):
                manual_anchors[str(k)] = [dict(a) for a in v if isinstance(a, Mapping)]

    return project_id, angles, audio_tracks, manual_anchors


def _load_and_validate_multicam_json(path: Path, schema_version: str, label: str) -> dict[str, Any]:
    if not path.is_file():
        raise FileNotFoundError(f"{label} 不存在：{path}")
    try:
        payload = read_json(path)
    except Exception as exc:  # noqa: BLE001
        raise _CliExitError(f"{label} JSON 解析失败（{path}）：{exc}", exit_code=4) from exc
    if not isinstance(payload, dict):
        raise _CliExitError(f"{label} 必须为 JSON 对象：{path}", exit_code=4)
    errs = validate_contract(payload, schema_version)
    if errs:
        raise _CliExitError(
            f"{label} 契约校验失败（{schema_version}）：" + "; ".join(errs),
            exit_code=4,
            details={"validation_errors": errs},
        )
    return payload


def _resolve_multicam_sync_target(target: str, workspace: Workspace) -> Path:
    raw = Path(target).expanduser()
    if raw.is_file():
        return raw.resolve()
    if raw.is_dir():
        cand = raw / "multicam_sync.json"
        if cand.is_file():
            return cand.resolve()
        raise FileNotFoundError(f"目录中未找到 multicam_sync.json：{raw}")
    for cand in (
        workspace.root / target / "multicam_sync.json",
        workspace.root / target / "cuts" / "multicam" / "multicam_sync.json",
    ):
        if cand.is_file():
            return cand.resolve()
    project = workspace.get(target)
    if project is not None:
        cand = project.dir / "multicam_sync.json"
        if cand.is_file():
            return cand.resolve()
    raise FileNotFoundError(f"未找到 multicam_sync.json 或对应项目：{target}")


def _resolve_multicam_plan_target(target: str, workspace: Workspace) -> Path:
    raw = Path(target).expanduser()
    if raw.is_file():
        return raw.resolve()
    if raw.is_dir():
        for cand in (
            raw / "multicam_plan.json",
            raw / "cuts" / "multicam" / "multicam_plan.json",
        ):
            if cand.is_file():
                return cand.resolve()
        raise FileNotFoundError(f"目录中未找到 multicam_plan.json：{raw}")
    for cand in (
        workspace.root / target / "cuts" / "multicam" / "multicam_plan.json",
        workspace.root / target / "multicam_plan.json",
    ):
        if cand.is_file():
            return cand.resolve()
    project = workspace.get(target)
    if project is not None:
        for cand in (
            project.cut_dir("multicam") / "multicam_plan.json",
            project.dir / "multicam_plan.json",
        ):
            if cand.is_file():
                return cand.resolve()
    raise FileNotFoundError(f"未找到 multicam_plan.json：{target}")


def _resolve_multicam_trim_target(
    target: str,
    cut_name: str | None,
    workspace: Workspace,
    *,
    explicit_cut: bool | None = None,
) -> tuple[Path, Path | None, str]:
    """解析 `pe multicam trim-fillers` 目标为 `(handoff_path, project_dir, resolved_cut)`。

    当 `explicit_cut=True`（即用户显式传入 `--cut <name>`）时，严格只解析指定切口，
    绝不静默回退到 `default` 或 `multicam`；目标切口不存在或与显式切口不一致时直接抛出 `FileNotFoundError`。
    """
    normalized_cut = str(cut_name).strip() if cut_name is not None else None
    is_explicit = (normalized_cut is not None) if explicit_cut is None else bool(explicit_cut)
    if is_explicit:
        if not normalized_cut:
            raise ValueError("--cut 不能为空")
        validate_cut_name(normalized_cut)
        candidate_cuts: tuple[str, ...] = (normalized_cut,)
    else:
        seen_defaults: list[str] = []
        for c in (normalized_cut or "default", "default", "multicam"):
            if c and c not in seen_defaults:
                seen_defaults.append(c)
        candidate_cuts = tuple(seen_defaults)

    raw = Path(target).expanduser()
    if raw.is_file():
        resolved = raw.resolve()
        parent = resolved.parent
        if parent.parent.name == "cuts":
            proj_dir: Path | None = parent.parent.parent
            inferred_cut = parent.name
        elif parent.name == "exports" and parent.parent.parent.name == "cuts":
            proj_dir = parent.parent.parent.parent
            inferred_cut = parent.parent.name
        else:
            proj_dir = None
            inferred_cut = normalized_cut or "default"
        if is_explicit and proj_dir is not None and inferred_cut != normalized_cut:
            raise FileNotFoundError(
                f"显式指定的 --cut {normalized_cut!r} 与目标 handoff 所属切口 {inferred_cut!r} 不一致，拒绝静默回退：{resolved}"
            )
        return resolved, proj_dir, inferred_cut

    if raw.is_dir():
        resolved_dir = raw.resolve()
        # 显式指定 --cut 且传入的是包含 cuts/ 的项目根目录：严格只在 cuts/<cut_name> 下查找，绝不落到根目录或 default
        if is_explicit and (resolved_dir / "cuts").is_dir():
            assert normalized_cut is not None
            for cand in (
                resolved_dir / "cuts" / normalized_cut / "handoff.json",
                resolved_dir / "cuts" / normalized_cut / "exports" / "handoff.json",
            ):
                if cand.is_file():
                    return cand.resolve(), resolved_dir, normalized_cut
            raise FileNotFoundError(
                f"显式指定的切口 cut={normalized_cut!r} 不存在或缺少 handoff.json（拒绝静默回退）：{resolved_dir / 'cuts' / normalized_cut}"
            )

        # 直接传 cut 目录（含 handoff.json）
        direct = resolved_dir / "handoff.json"
        if direct.is_file():
            if resolved_dir.parent.name == "cuts":
                proj_dir = resolved_dir.parent.parent
                inferred_cut = resolved_dir.name
            elif resolved_dir.name == "exports" and resolved_dir.parent.parent.name == "cuts":
                proj_dir = resolved_dir.parent.parent.parent
                inferred_cut = resolved_dir.parent.name
            else:
                proj_dir = None
                inferred_cut = normalized_cut or "default"
            if is_explicit and proj_dir is not None and inferred_cut != normalized_cut:
                raise FileNotFoundError(
                    f"显式指定的 --cut {normalized_cut!r} 与目标目录所属切口 {inferred_cut!r} 不一致，拒绝静默回退：{resolved_dir}"
                )
            return direct, proj_dir, inferred_cut

        # 传项目根目录
        for cand_cut in candidate_cuts:
            cand = resolved_dir / "cuts" / cand_cut / "handoff.json"
            if cand.is_file():
                return cand, resolved_dir, cand_cut
            cand_exp = resolved_dir / "cuts" / cand_cut / "exports" / "handoff.json"
            if cand_exp.is_file():
                return cand_exp, resolved_dir, cand_cut
        label_cut = normalized_cut if is_explicit else candidate_cuts[0]
        raise FileNotFoundError(f"目录中未找到 handoff.json（cut={label_cut}）：{resolved_dir}")

    # 按 project_id 在 workspace 中查找
    candidates_base: list[Path] = [workspace.root / target]
    project = workspace.get(target)
    if project is not None and project.dir not in candidates_base:
        candidates_base.insert(0, project.dir)

    for base in candidates_base:
        if not base.is_dir():
            continue
        for cand_cut in candidate_cuts:
            for cand in (
                base / "cuts" / cand_cut / "handoff.json",
                base / "cuts" / cand_cut / "exports" / "handoff.json",
            ):
                if cand.is_file():
                    return cand.resolve(), base.resolve(), cand_cut
    label_cut = normalized_cut if is_explicit else candidate_cuts[0]
    raise FileNotFoundError(
        f"未在工作区 {workspace.root} 中找到项目 {target!r} (cut={label_cut}) 的 handoff.json"
        + ("（显式指定 --cut 时拒绝静默回退至 default）" if is_explicit else "")
    )


def _resolve_sync_for_plan(plan: Mapping[str, Any], plan_path: Path, explicit_sync: str | None) -> Path:
    if explicit_sync:
        p = Path(explicit_sync).expanduser()
        if not p.is_file():
            raise FileNotFoundError(f"指定的 multicam_sync.json 不存在：{p}")
        return p.resolve()
    embedded = plan.get("sync_manifest_path")
    if isinstance(embedded, str) and embedded.strip():
        cand = Path(embedded).expanduser()
        if not cand.is_absolute():
            cand = plan_path.parent / cand
        if cand.is_file():
            return cand.resolve()
    for ancestor in (plan_path.parent, plan_path.parent.parent, plan_path.parent.parent.parent):
        cand = ancestor / "multicam_sync.json"
        if cand.is_file():
            return cand.resolve()
    raise FileNotFoundError("无法自动解析 multicam_sync.json，请通过 --sync 显式指定路径")


def _build_multicam_policy_from_args(args: argparse.Namespace) -> MulticamDirectorPolicy:
    kwargs: dict[str, Any] = {}
    if getattr(args, "min_shot", None) is not None:
        kwargs["min_shot_ms"] = max(200, int(args.min_shot))
    if getattr(args, "max_shot", None) is not None:
        kwargs["max_single_shot_ms"] = max(1000, int(args.max_shot))
    if getattr(args, "breather", None) is not None:
        kwargs["breather_ms"] = max(500, int(args.breather))
    if getattr(args, "l_cut", None) is not None:
        kwargs["l_cut_lead_ms"] = max(0, int(args.l_cut))
    if getattr(args, "j_cut", None) is not None:
        kwargs["j_cut_lag_ms"] = max(0, int(args.j_cut))
    if getattr(args, "opening_wide", None) is not None:
        kwargs["opening_wide_ms"] = max(0, int(args.opening_wide))
    if getattr(args, "closing_wide", None) is not None:
        kwargs["closing_wide_ms"] = max(0, int(args.closing_wide))
    if getattr(args, "no_hide_jumpcuts", False):
        kwargs["hide_jumpcuts"] = False
    if getattr(args, "reaction_bridge", False):
        kwargs["reaction_bridge"] = True
    return MulticamDirectorPolicy(**kwargs)


def _run_multicam_nle_export(
    *,
    sync_manifest: Mapping[str, Any],
    plan: Mapping[str, Any],
    handoff: Mapping[str, Any] | None,
    formats_raw: str,
    layout: str,
    package_mode: str,
    drift_mode: str,
    include_sync_map: bool,
    copy_media: bool,
    out_dir: Path,
    project_dir: Path,
    jianying_drafts_dir: str | None,
) -> dict[str, Any]:
    """通过隔离插件 `plugins/nle_export/worker.py` 执行多机位 NLE 工程导出。"""

    # 隐私门禁：sanitized 模式下若仍存在 pending 红区，直接触发 exit_code=3 硬拦截
    assert_publish_privacy_safe(plan, package_mode=package_mode, purpose="export")

    formats = [f.strip() for f in str(formats_raw or "").split(",") if f.strip()]
    if not formats:
        formats = ["otio", "xmeml", "fcpxml", "jianying"]

    out_dir.mkdir(parents=True, exist_ok=True)
    plugin_out_json = out_dir / ".nle_plugin_result.json"
    req_payload = {
        "schema_version": "talkcut.plugin_req/v1",
        "action": "export",
        "params": {
            "multicam_sync": dict(sync_manifest),
            "multicam_plan": dict(plan),
            "handoff": dict(handoff) if isinstance(handoff, Mapping) else None,
            "layout": layout,
            "package_mode": package_mode,
            "drift_mode": drift_mode,
            "include_sync_map": bool(include_sync_map),
            "copy_media": bool(copy_media),
            "project_dir": str(project_dir),
            "out_dir": str(out_dir),
            "formats": formats,
            "jianying_drafts_dir": str(Path(jianying_drafts_dir).expanduser().resolve()) if jianying_drafts_dir else None,
        },
    }

    runner = PluginRunner(repo_root=_REPO_ROOT)
    try:
        res = runner.run(
            "nle_export",
            ["--action", "export"],
            input_payload=req_payload,
            output_path=plugin_out_json,
            timeout_sec=300,
            check=False,
        )
    except PluginError as exc:
        code = 2 if exc.exit_category == PluginExitCode.MISSING_DEP else 1
        raise _CliExitError(f"调用 nle_export 插件失败：{exc.message}", exit_code=code) from exc

    if not res.ok:
        err_msg = (
            str(res.error.get("message"))
            if isinstance(res.error, Mapping) and res.error.get("message")
            else f"nle_export 插件执行失败 (exit_code={res.exit_code})"
        )
        if res.exit_category == PluginExitCode.MISSING_DEP:
            raise _CliExitError(f"NLE 导出插件依赖缺失：{err_msg}", exit_code=2)
        if "sanitized" in err_msg and (
            "pending" in err_msg or "未脱敏" in err_msg or "红区" in err_msg or "SYNC_MAP" in err_msg
        ):
            raise PrivacyGateError(err_msg)
        raise RuntimeError(f"多机位 NLE 工程导出失败：{err_msg}")

    data = (
        res.output_data.get("data")
        if isinstance(res.output_data, Mapping) and isinstance(res.output_data.get("data"), Mapping)
        else (res.output_data or {})
    )
    return dict(data)


def _summarize_sync_manifest(sync_manifest: Mapping[str, Any]) -> list[dict[str, Any]]:
    summary: list[dict[str, Any]] = []
    for angle in sync_manifest.get("angles") or []:
        if not isinstance(angle, Mapping):
            continue
        clips_info = []
        for clip in angle.get("clips") or []:
            if not isinstance(clip, Mapping):
                continue
            off_us = int(clip.get("offset_us", 0))
            clips_info.append(
                {
                    "clip_id": clip.get("clip_id"),
                    "path": clip.get("path"),
                    "offset_us": off_us,
                    "offset_ms": round(off_us / 1000.0, 3),
                    "drift_ppm": clip.get("drift_ppm", 0.0),
                    "reliable": bool(clip.get("reliable", False)),
                    "confidence": clip.get("confidence", 0.0),
                    "anchors_count": len(clip.get("anchors") or []),
                }
            )
        summary.append(
            {
                "camera_id": angle.get("camera_id"),
                "role": angle.get("role"),
                "clips": clips_info,
                "coverage_gaps_ms": angle.get("coverage_gaps_ms") or [],
            }
        )
    return summary


def _collect_sync_inputs_from_args(
    args: argparse.Namespace,
) -> tuple[str, list[CameraAngleInput], list[AudioTrackInput], dict[str, list[dict[str, Any]]]]:
    project_id_from_manifest: str | None = None
    angles: list[CameraAngleInput] = []
    audio_tracks: list[AudioTrackInput] = []
    manual_anchors: dict[str, list[dict[str, Any]]] = {}

    if args.manifest:
        m_path = Path(args.manifest).expanduser().resolve()
        project_id_from_manifest, angles, audio_tracks, manual_anchors = _load_multicam_session_manifest(m_path)

    if args.cam:
        cli_angles = _parse_multicam_cam_specs(args.cam, seen_ids={a.camera_id for a in angles})
        angles.extend(cli_angles)

    if args.audio_iso or args.master_audio:
        audio_tracks = _parse_multicam_audio_specs(list(args.audio_iso or ()), args.master_audio)

    if args.manual_anchor:
        cli_anchors = _parse_multicam_manual_anchors(args.manual_anchor)
        for clip_id, items in cli_anchors.items():
            manual_anchors.setdefault(clip_id, []).extend(items)

    if not angles:
        raise ValueError("必须通过 --manifest 或至少一个 --cam 提供多机位视频素材")

    project_id = str(args.project or project_id_from_manifest or "multicam").strip() or "multicam"
    return project_id, angles, audio_tracks, manual_anchors


def _handle_multicam(args: argparse.Namespace, workspace: Workspace) -> list[dict[str, Any]]:
    cmd = args.multicam_command
    result = _new_result(project_id=None, source=None)
    result["subcommand"] = cmd

    if cmd == "synth":
        out_dir = Path(args.out_dir).expanduser().resolve()
        size = _parse_multicam_size(args.size) or [640, 360]
        truth = generate_synthetic_multicam_fixture(
            out_dir,
            duration_s=float(args.duration),
            fps=int(args.fps),
            width=size[0],
            height=size[1],
            bleed_db=float(args.bleed_db),
            include_split_gap=bool(args.split_gap),
            include_color_shift=bool(args.color_shift),
            include_camera_contamination=not bool(args.no_contamination),
            seed=int(args.seed),
        )
        result["project_id"] = out_dir.name
        result["source"] = str(out_dir)
        result["truth"] = truth
        result["outputs"] = {
            "out_dir": str(out_dir),
            "truth": truth["truth_path"],
        }
        return [result]

    if cmd == "sync":
        project_id, angles, audio_tracks, manual_anchors = _collect_sync_inputs_from_args(args)
        out_path = (
            Path(args.out).expanduser().resolve()
            if args.out
            else (workspace.root / project_id / "multicam_sync.json").resolve()
        )
        work_dir = Path(args.work_dir).expanduser().resolve() if args.work_dir else None
        sync_manifest = sync_multicam_sources(
            angles,
            audio_tracks=audio_tracks or None,
            project_id=project_id,
            anchor_interval_s=float(args.anchor_interval),
            search_radius_s=float(args.search_radius),
            window_s=float(args.window),
            min_confidence=float(args.min_confidence),
            manual_anchors=manual_anchors or None,
            out_path=out_path,
            work_dir=work_dir,
        )
        result["project_id"] = project_id
        result["source"] = args.manifest or (angles[0].clip_paths[0] if angles else None)
        result["topology"] = sync_manifest["topology"]
        result["master_clock"] = sync_manifest["master_clock"]
        result["angles"] = _summarize_sync_manifest(sync_manifest)
        result["warnings"] = list(sync_manifest.get("warnings") or [])
        result["outputs"] = {"multicam_sync": str(out_path)}
        return [result]

    if cmd == "plan":
        sync_path = _resolve_multicam_sync_target(args.target, workspace)
        sync_manifest = _load_and_validate_multicam_json(sync_path, SCHEMA_MULTICAM_SYNC, "multicam_sync.json")
        project_id = str(sync_manifest["project_id"])
        cut_name = str(args.cut or "multicam").strip() or "multicam"
        out_path = (
            Path(args.out).expanduser().resolve()
            if args.out
            else (sync_path.parent / "cuts" / cut_name / "multicam_plan.json").resolve()
        )

        handoff_data: dict[str, Any] | None = None
        if args.handoff:
            hp = Path(args.handoff).expanduser().resolve()
            if not hp.is_file():
                raise FileNotFoundError(f"handoff.json 不存在：{hp}")
            handoff_data = read_json(hp)

        transcript_data: Any = None
        if args.transcript:
            tp = Path(args.transcript).expanduser().resolve()
            if not tp.is_file():
                raise FileNotFoundError(f"transcript.json 不存在：{tp}")
            transcript_data = read_json(tp)

        speaker_map = _parse_multicam_speaker_map(args.speaker_map)

        existing_overrides: list[dict[str, Any]] | None = None
        prev_plan_revision = 0
        if out_path.is_file():
            try:
                prev_plan = _load_and_validate_multicam_json(out_path, SCHEMA_MULTICAM_PLAN, "现有 multicam_plan.json")
                prev_plan_revision = int(prev_plan.get("plan_revision") or prev_plan.get("revision") or 1)
                if args.preserve_locks:
                    existing_overrides = [
                        {
                            "camera_id": sh["camera_id"],
                            "output_start_ms": int(sh["output_start_ms"]),
                            "output_end_ms": int(sh["output_end_ms"]),
                            "locked_by_human": True,
                        }
                        for sh in (prev_plan.get("shots") or [])
                        if isinstance(sh, Mapping) and bool(sh.get("locked_by_human", False))
                    ]
            except Exception:
                if args.preserve_locks:
                    raise

        policy = _build_multicam_policy_from_args(args)
        target_size = _parse_multicam_size(args.size)
        plan = build_multicam_plan(
            sync_manifest,
            handoff=handoff_data,
            transcript=transcript_data,
            policy=policy,
            cut_name=cut_name,
            target_size=target_size,
            speaker_map=speaker_map,
            existing_overrides=existing_overrides,
            base_plan_revision=prev_plan_revision,
            package_mode=args.package_mode,
            out_path=None,
        )
        plan["sync_manifest_path"] = str(sync_path.resolve())
        plan["available_cameras"] = [
            str(a["camera_id"]) for a in (sync_manifest.get("angles") or []) if isinstance(a, Mapping)
        ]
        errs = validate_contract(plan, SCHEMA_MULTICAM_PLAN)
        if errs:
            raise _CliExitError("生成的 multicam_plan.json 契约校验失败：" + "; ".join(errs), exit_code=4)
        atomic_write_json(out_path, plan)

        result["project_id"] = project_id
        result["source"] = str(sync_path)
        result["cut_name"] = cut_name
        result["edit_sha256"] = plan["edit_sha256"]
        result["revision"] = plan["revision"]
        result["plan_revision"] = plan.get("plan_revision", plan["revision"])
        result["output_duration_ms"] = plan["output_duration_ms"]
        result["speaker_camera_map"] = plan.get("speaker_camera_map", {})
        result["summary"] = plan["summary"]
        result["splices"] = plan.get("splices", [])
        result["redaction_zones"] = plan.get("redaction_zones", [])
        result["warnings"] = list(plan.get("warnings") or [])
        result["outputs"] = {"multicam_plan": str(out_path)}
        return [result]

    if cmd in {"override", "lock"}:
        plan_path = _resolve_multicam_plan_target(args.plan_json, workspace)
        plan = _load_and_validate_multicam_json(plan_path, SCHEMA_MULTICAM_PLAN, "multicam_plan.json")
        sync_path = _resolve_sync_for_plan(plan, plan_path, args.sync)
        sync_manifest = _load_and_validate_multicam_json(sync_path, SCHEMA_MULTICAM_SYNC, "multicam_sync.json")

        current_rev_raw = plan.get("plan_revision")
        if current_rev_raw is None:
            current_rev_raw = plan.get("revision", 1)
        current_rev = int(current_rev_raw)
        if args.expect_plan_revision is not None and current_rev != int(args.expect_plan_revision):
            raise ValueError(
                f"plan_revision 冲突：期望 {args.expect_plan_revision}，当前计划为 {current_rev}，拒绝应用过期锁镜覆盖"
            )
        if args.expect_edit_sha is not None and str(args.expect_edit_sha) != str(plan.get("edit_sha256") or ""):
            raise ValueError(
                f"edit_sha256 冲突：期望 {args.expect_edit_sha!r}，当前计划为 {plan.get('edit_sha256')!r}，拒绝应用过期锁镜覆盖"
            )

        supports_expect_rev = _accepts_kwarg(apply_shot_override, "expect_plan_revision")

        if args.from_file:
            ov_path = Path(args.from_file).expanduser().resolve()
            if not ov_path.is_file():
                raise FileNotFoundError(f"overrides 补丁文件不存在：{ov_path}")
            try:
                patch = read_json(ov_path)
            except (OSError, ValueError) as exc:
                raise _CliExitError(f"无法解析 overrides 补丁 JSON ({ov_path})：{exc}", exit_code=4) from exc
            if not isinstance(patch, Mapping):
                raise _CliExitError("overrides 补丁根对象必须为 JSON 对象 (dict)", exit_code=4)
            patch_schema = patch.get("schema_version")
            if patch_schema is not None and str(patch_schema).strip() != "talkcut.multicam_overrides/v1":
                raise _CliExitError(
                    f"不支持的 overrides 补丁 schema_version={patch_schema!r}（期望 'talkcut.multicam_overrides/v1'）",
                    exit_code=4,
                )
            overrides_list = patch.get("overrides")
            if not isinstance(overrides_list, list):
                raise _CliExitError("overrides 补丁缺少合法的 overrides 数组", exit_code=4)

            patch_edit_sha = patch.get("base_edit_sha256") or patch.get("edit_sha256")
            if isinstance(patch_edit_sha, str) and patch_edit_sha.strip():
                if patch_edit_sha.strip() != str(plan.get("edit_sha256") or ""):
                    raise ValueError(
                        f"overrides 补丁的 base_edit_sha256 ({patch_edit_sha.strip()!r}) 与当前计划不匹配，拒绝应用"
                    )
            patch_plan_rev = patch.get("base_plan_revision")
            if patch_plan_rev is None:
                patch_plan_rev = patch.get("plan_revision")
            if isinstance(patch_plan_rev, int) and not isinstance(patch_plan_rev, bool):
                if patch_plan_rev != current_rev:
                    raise ValueError(
                        f"overrides 补丁的 base_plan_revision ({patch_plan_rev}) 与当前计划版本 ({current_rev}) 冲突，拒绝应用"
                    )
            patch_plan_sha = patch.get("base_plan_sha256")
            plan_sha_current = plan.get("plan_sha256")
            if (
                isinstance(patch_plan_sha, str)
                and patch_plan_sha.strip()
                and isinstance(plan_sha_current, str)
                and plan_sha_current.strip()
            ):
                if patch_plan_sha.strip() not in {plan_sha_current.strip(), str(plan.get("edit_sha256") or "")}:
                    raise ValueError(
                        f"overrides 补丁的 base_plan_sha256 ({patch_plan_sha.strip()!r}) 与当前计划哈希不匹配，拒绝应用"
                    )

            initial_shot_ids = {
                str(sh.get("shot_id"))
                for sh in (plan.get("shots") or [])
                if isinstance(sh, Mapping) and sh.get("shot_id")
            }
            updated = plan
            for idx_ov, entry in enumerate(overrides_list):
                if not isinstance(entry, Mapping):
                    raise _CliExitError(f"overrides[{idx_ov}] 必须为对象 (dict)", exit_code=4)
                cam_id = str(entry.get("camera_id") or "").strip()
                if not cam_id:
                    raise _CliExitError(f"overrides[{idx_ov}] 缺少非空 camera_id", exit_code=4)
                ov_shot_id = entry.get("shot_id")
                if ov_shot_id is not None and str(ov_shot_id).strip():
                    ov_shot_str: str | None = str(ov_shot_id).strip()
                    if ov_shot_str not in initial_shot_ids:
                        raise ValueError(f"overrides[{idx_ov}] 引用了不存在的镜头：{ov_shot_str!r}")
                else:
                    ov_shot_str = None
                ov_start = entry.get("output_start_ms")
                ov_end = entry.get("output_end_ms")
                if "locked_by_human" in entry:
                    ov_lock = bool(entry["locked_by_human"])
                elif "lock" in entry:
                    ov_lock = bool(entry["lock"])
                else:
                    ov_lock = not bool(args.unlock)

                # 当补丁同时给出精确输出区间 [output_start_ms, output_end_ms) 时按区间定向覆写，
                # 避免批量应用中前序拆镜影响后续镜头 ID 查找
                use_shot_id = None if (ov_start is not None and ov_end is not None) else ov_shot_str
                ov_kwargs: dict[str, Any] = {
                    "camera_id": cam_id,
                    "shot_id": use_shot_id,
                    "output_start_ms": int(ov_start) if ov_start is not None else None,
                    "output_end_ms": int(ov_end) if ov_end is not None else None,
                    "lock": ov_lock,
                    "expect_edit_sha": args.expect_edit_sha if idx_ov == 0 else None,
                }
                if supports_expect_rev and idx_ov == 0 and args.expect_plan_revision is not None:
                    ov_kwargs["expect_plan_revision"] = int(args.expect_plan_revision)
                updated = apply_shot_override(updated, sync_manifest, **ov_kwargs)
            applied_count = len(overrides_list)
        else:
            if not args.cam:
                raise ValueError("单条覆写模式必须提供 --cam CAMERA_ID（或使用 --from-file 批量导入）")
            ov_kwargs = {
                "camera_id": args.cam,
                "shot_id": args.shot,
                "output_start_ms": args.from_ms,
                "output_end_ms": args.to_ms,
                "lock": not bool(args.unlock),
                "expect_edit_sha": args.expect_edit_sha,
            }
            if supports_expect_rev and args.expect_plan_revision is not None:
                ov_kwargs["expect_plan_revision"] = int(args.expect_plan_revision)
            updated = apply_shot_override(plan, sync_manifest, **ov_kwargs)
            applied_count = 1

        errs = validate_contract(updated, SCHEMA_MULTICAM_PLAN)
        if errs:
            raise _CliExitError("应用人工覆盖后的 multicam_plan.json 契约校验失败：" + "; ".join(errs), exit_code=4)

        out_path = Path(args.out).expanduser().resolve() if args.out else plan_path
        atomic_write_json(out_path, updated)

        locked_shots = [
            {
                "shot_id": sh["shot_id"],
                "camera_id": sh["camera_id"],
                "output_start_ms": sh["output_start_ms"],
                "output_end_ms": sh["output_end_ms"],
            }
            for sh in (updated.get("shots") or [])
            if isinstance(sh, Mapping) and sh.get("locked_by_human")
        ]
        result["project_id"] = updated["project_id"]
        result["source"] = str(plan_path)
        result["revision"] = updated["revision"]
        result["plan_revision"] = updated.get("plan_revision", updated["revision"])
        result["edit_sha256"] = updated["edit_sha256"]
        result["applied_overrides_count"] = applied_count
        result["summary"] = updated["summary"]
        result["locked_shots"] = locked_shots
        result["outputs"] = {"multicam_plan": str(out_path)}
        return [result]

    if cmd == "privacy":
        plan_path = _resolve_multicam_plan_target(args.plan_json, workspace)
        plan = _load_and_validate_multicam_json(plan_path, SCHEMA_MULTICAM_PLAN, "multicam_plan.json")
        out_path = Path(args.out).expanduser().resolve() if args.out else plan_path

        if args.zone:
            if not args.status:
                raise ValueError("更新敏感红区时必须指定 --status (pending|confirmed|dismissed)")
            updated = update_redaction_zone(
                plan,
                args.zone,
                status=args.status,
                action=args.action,
            )
            errs = validate_contract(updated, SCHEMA_MULTICAM_PLAN)
            if errs:
                raise _CliExitError("更新红区后的 multicam_plan.json 契约校验失败：" + "; ".join(errs), exit_code=4)
            atomic_write_json(out_path, updated)
            active_plan = updated
            result["updated_zone_id"] = args.zone
        else:
            active_plan = plan

        zones = list(active_plan.get("redaction_zones") or [])
        pending_count = sum(1 for z in zones if isinstance(z, Mapping) and z.get("status") == "pending")
        result["project_id"] = active_plan["project_id"]
        result["source"] = str(plan_path)
        result["redaction_zones"] = zones
        result["pending_count"] = pending_count
        result["summary"] = active_plan.get("summary", {})
        result["outputs"] = {"multicam_plan": str(out_path if args.zone else plan_path)}
        return [result]

    if cmd == "review":
        plan_path = _resolve_multicam_plan_target(args.plan_json, workspace)
        plan = _load_and_validate_multicam_json(plan_path, SCHEMA_MULTICAM_PLAN, "multicam_plan.json")
        out_html = (
            Path(args.out).expanduser().resolve()
            if args.out
            else (plan_path.parent / "multicam_review.html").resolve()
        )
        render_multicam_review_html(plan, out_path=out_html, title=args.title)
        if args.open:
            webbrowser.open(out_html.resolve().as_uri())

        result["project_id"] = plan["project_id"]
        result["source"] = str(plan_path)
        result["shot_count"] = len(plan.get("shots") or [])
        result["outputs"] = {"review_html": str(out_html)}
        return [result]

    if cmd == "render":
        plan_path = _resolve_multicam_plan_target(args.plan_json, workspace)
        plan = _load_and_validate_multicam_json(plan_path, SCHEMA_MULTICAM_PLAN, "multicam_plan.json")
        sync_path = _resolve_sync_for_plan(plan, plan_path, args.sync)
        sync_manifest = _load_and_validate_multicam_json(sync_path, SCHEMA_MULTICAM_SYNC, "multicam_sync.json")

        sync_for_render = dict(sync_manifest)
        sync_for_render["manifest_path"] = str(sync_path.resolve())
        plan_for_render = dict(plan)
        plan_for_render["plan_path"] = str(plan_path.resolve())

        out_video = (
            Path(args.out).expanduser().resolve()
            if args.out
            else (plan_path.parent / "exports" / "multicam_edited.mp4").resolve()
        )
        out_srt = Path(args.srt).expanduser().resolve() if args.srt else None
        handoff_out = Path(args.handoff_out).expanduser().resolve() if args.handoff_out else None
        transcript_data: Any = None
        if args.transcript:
            tp = Path(args.transcript).expanduser().resolve()
            if not tp.is_file():
                raise FileNotFoundError(f"transcript.json 不存在：{tp}")
            transcript_data = read_json(tp)

        color_cfg = ColorMatchConfig(
            mode=args.color_match,
            reference_camera_id=args.ref_cam,
            camera_luts=_parse_multicam_luts(args.lut),
            roi=_parse_multicam_color_roi(args.color_roi),
        )
        render_res = render_multicam_video(
            sync_for_render,
            plan_for_render,
            out_video,
            output_srt=out_srt,
            handoff_out=handoff_out,
            transcript=transcript_data,
            color_config=color_cfg,
            encoder=args.encoder,
            jobs=int(args.jobs),
            cache_dir=Path(args.cache_dir).expanduser().resolve() if args.cache_dir else None,
            purpose=args.purpose,
            package_mode=args.package_mode,
            work_dir=Path(args.work_dir).expanduser().resolve() if args.work_dir else None,
            trim_fillers=bool(getattr(args, "trim_fillers", True)),
            multicam_plan_path=plan_path,
        )
        outputs_map: dict[str, Any] = {"output_video": render_res["output_video"]}
        if render_res.get("output_srt"):
            outputs_map["output_srt"] = render_res["output_srt"]
        if render_res.get("handoff_path"):
            outputs_map["handoff"] = render_res["handoff_path"]
        if render_res.get("multicam_plan_path"):
            outputs_map["multicam_plan"] = render_res["multicam_plan_path"]
        if render_res.get("filler_trim_report_path"):
            outputs_map["filler_trim_report"] = render_res["filler_trim_report_path"]

        result["project_id"] = plan["project_id"]
        result["source"] = str(plan_path)
        result.update(render_res)
        result["warnings"] = list(render_res.get("warnings") or [])
        result["outputs"] = outputs_map
        return [result]

    if cmd == "trim-fillers":
        raw_cut = getattr(args, "cut", None)
        explicit_cut_name = str(raw_cut).strip() if raw_cut is not None else None
        if raw_cut is not None and not explicit_cut_name:
            raise ValueError("--cut 不能为空字符串")
        handoff_path, project_dir, resolved_cut = _resolve_multicam_trim_target(
            args.target,
            explicit_cut_name,
            workspace,
            explicit_cut=(explicit_cut_name is not None),
        )
        out_cut_name = str(args.out_cut).strip() if args.out_cut else None
        out_cut_dir: Path | None = None
        if out_cut_name:
            validate_cut_name(out_cut_name)
            if project_dir is not None:
                out_cut_dir = (project_dir / "cuts" / out_cut_name).resolve()
            else:
                out_cut_dir = (handoff_path.parent.parent / out_cut_name).resolve()

        report_out = Path(args.report_out).expanduser().resolve() if args.report_out else None
        explicit_mc_plan = Path(args.multicam_plan).expanduser().resolve() if getattr(args, "multicam_plan", None) else None
        trim_res = trim_multicam_fillers(
            handoff_path=handoff_path,
            multicam_plan_path=explicit_mc_plan,
            out_cut_dir=out_cut_dir,
            out_cut_name=out_cut_name,
            report_path=report_out,
            dry_run=bool(args.dry_run),
            min_audio_cut_ms=int(args.min_audio_cut_ms),
            merge_gap_ms=int(args.merge_gap_ms),
            crossfade_ms=float(args.crossfade_ms),
            encoder=args.encoder,
        )
        handoff_meta = read_json(handoff_path)
        result["project_id"] = (
            str(handoff_meta.get("project_id"))
            if isinstance(handoff_meta, Mapping) and handoff_meta.get("project_id")
            else str(args.target)
        )
        result["source"] = str(handoff_path)
        result["cut_name"] = out_cut_name or resolved_cut
        result.update(trim_res)
        result["warnings"] = list(trim_res.get("warnings") or [])
        result["outputs"] = dict(trim_res.get("outputs") or {})
        return [result]

    if cmd in {"export-nle", "nle"}:
        plan_path = _resolve_multicam_plan_target(args.plan_json, workspace)
        plan = _load_and_validate_multicam_json(plan_path, SCHEMA_MULTICAM_PLAN, "multicam_plan.json")
        sync_path = _resolve_sync_for_plan(plan, plan_path, args.sync)
        sync_manifest = _load_and_validate_multicam_json(sync_path, SCHEMA_MULTICAM_SYNC, "multicam_sync.json")

        handoff_data: dict[str, Any] | None = None
        if args.handoff:
            hp = Path(args.handoff).expanduser().resolve()
            if not hp.is_file():
                raise FileNotFoundError(f"handoff.json 不存在：{hp}")
            handoff_data = read_json(hp)

        out_dir = (
            Path(args.out_dir).expanduser().resolve()
            if args.out_dir
            else (plan_path.parent / "nle").resolve()
        )
        nle_res = _run_multicam_nle_export(
            sync_manifest=sync_manifest,
            plan=plan,
            handoff=handoff_data,
            formats_raw=args.nle_formats,
            layout=args.layout,
            package_mode=args.package_mode,
            drift_mode=args.drift_mode,
            include_sync_map=bool(args.include_sync_map),
            copy_media=bool(args.copy_media),
            out_dir=out_dir,
            project_dir=plan_path.parent,
            jianying_drafts_dir=args.jianying_drafts_dir,
        )
        result["project_id"] = plan["project_id"]
        result["source"] = str(plan_path)
        result.update(nle_res)
        result["outputs"] = {
            "out_dir": str(out_dir),
            "nle_exports": nle_res.get("exports", []),
            "sync_map_exports": nle_res.get("sync_map_exports", []),
            "report_path": nle_res.get("report_path"),
            "compatibility_report": nle_res.get("compatibility_report_path"),
        }
        return [result]

    if cmd == "run":
        project_id, angles, audio_tracks, manual_anchors = _collect_sync_inputs_from_args(args)
        cut_name = str(args.cut or "multicam").strip() or "multicam"
        if args.work_dir:
            work_dir = Path(args.work_dir).expanduser().resolve()
        elif args.out:
            work_dir = Path(args.out).expanduser().resolve().parent / f"{project_id}_work"
        else:
            work_dir = (workspace.root / project_id / "cuts" / cut_name).resolve()
        work_dir.mkdir(parents=True, exist_ok=True)

        sync_path = work_dir / "multicam_sync.json"
        plan_path = work_dir / "multicam_plan.json"
        out_video = (
            Path(args.out).expanduser().resolve()
            if args.out
            else (work_dir / "exports" / "multicam_edited.mp4").resolve()
        )
        out_srt = Path(args.srt).expanduser().resolve() if args.srt else None
        handoff_out = (
            Path(args.handoff_out).expanduser().resolve()
            if args.handoff_out
            else (out_video.parent / "handoff.json").resolve()
        )

        # 1) sync
        sync_manifest = sync_multicam_sources(
            angles,
            audio_tracks=audio_tracks or None,
            project_id=project_id,
            anchor_interval_s=float(args.anchor_interval),
            search_radius_s=float(args.search_radius),
            manual_anchors=manual_anchors or None,
            out_path=sync_path,
            work_dir=work_dir / "sync_work",
        )

        # 2) plan
        handoff_in: dict[str, Any] | None = None
        if args.handoff:
            hp = Path(args.handoff).expanduser().resolve()
            if not hp.is_file():
                raise FileNotFoundError(f"handoff.json 不存在：{hp}")
            handoff_in = read_json(hp)
        transcript_data = None
        if args.transcript:
            tp = Path(args.transcript).expanduser().resolve()
            if not tp.is_file():
                raise FileNotFoundError(f"transcript.json 不存在：{tp}")
            transcript_data = read_json(tp)

        speaker_map = _parse_multicam_speaker_map(args.speaker_map)
        policy = _build_multicam_policy_from_args(args)
        target_size = _parse_multicam_size(args.size)
        plan = build_multicam_plan(
            sync_manifest,
            handoff=handoff_in,
            transcript=transcript_data,
            policy=policy,
            cut_name=cut_name,
            target_size=target_size,
            speaker_map=speaker_map,
            package_mode=args.package_mode,
            out_path=None,
        )
        plan["sync_manifest_path"] = str(sync_path.resolve())
        plan["available_cameras"] = [
            str(a["camera_id"]) for a in (sync_manifest.get("angles") or []) if isinstance(a, Mapping)
        ]
        atomic_write_json(plan_path, plan)

        outputs_map: dict[str, Any] = {
            "multicam_sync": str(sync_path),
            "multicam_plan": str(plan_path),
        }

        # 3) optional review HTML（若后续微切生效将在步骤 4 后基于最新重映射计划自动刷新）
        review_html_path: Path | None = None
        if args.review_html is not None:
            review_html_path = (
                (work_dir / "multicam_review.html").resolve()
                if args.review_html == "__AUTO__"
                else Path(args.review_html).expanduser().resolve()
            )
            render_multicam_review_html(plan, out_path=review_html_path)
            outputs_map["review_html"] = str(review_html_path)

        # 4) render（显式传入实际 plan_path，确保开启 --trim-fillers 时原位同轴重映射 multicam_plan.json）
        sync_for_render = dict(sync_manifest)
        sync_for_render["manifest_path"] = str(sync_path.resolve())
        plan_for_render = dict(plan)
        plan_for_render["plan_path"] = str(plan_path.resolve())
        color_cfg = ColorMatchConfig(
            mode=args.color_match,
            reference_camera_id=args.ref_cam,
            camera_luts=_parse_multicam_luts(args.lut),
            roi=_parse_multicam_color_roi(args.color_roi),
        )
        render_res = render_multicam_video(
            sync_for_render,
            plan_for_render,
            out_video,
            output_srt=out_srt,
            handoff_out=handoff_out,
            transcript=transcript_data,
            color_config=color_cfg,
            encoder=args.encoder,
            jobs=int(args.jobs),
            cache_dir=Path(args.cache_dir).expanduser().resolve() if args.cache_dir else None,
            purpose=args.purpose,
            package_mode=args.package_mode,
            work_dir=work_dir / "render_work",
            trim_fillers=bool(getattr(args, "trim_fillers", True)),
            multicam_plan_path=plan_path,
        )
        outputs_map["output_video"] = render_res["output_video"]
        if render_res.get("output_srt"):
            outputs_map["output_srt"] = render_res["output_srt"]
        if render_res.get("handoff_path"):
            outputs_map["handoff"] = render_res["handoff_path"]
        if render_res.get("filler_trim_report_path"):
            outputs_map["filler_trim_report"] = render_res["filler_trim_report_path"]

        # 若声道级微切生效，重新加载已重映射落盘的最新 multicam_plan 与 handoff，确保成片/审看页/NLE 100% 同轴
        trim_applied = bool((render_res.get("filler_trim") or {}).get("applied", False))
        active_plan_path = (
            Path(str(render_res["multicam_plan_path"])).expanduser().resolve()
            if render_res.get("multicam_plan_path")
            else plan_path
        )
        active_plan = plan
        if trim_applied and active_plan_path.is_file():
            active_plan = _load_and_validate_multicam_json(
                active_plan_path,
                SCHEMA_MULTICAM_PLAN,
                "微切重映射后的 multicam_plan.json",
            )
            outputs_map["multicam_plan"] = str(active_plan_path)
            if review_html_path is not None:
                render_multicam_review_html(active_plan, out_path=review_html_path)

        all_warnings = list(sync_manifest.get("warnings") or []) + list(render_res.get("warnings") or [])

        # 5) optional NLE export（消费最新同轴 active_plan 与最新 handoff，绝不传入剪前旧内存计划）
        nle_res: dict[str, Any] | None = None
        if args.export_nle and str(args.export_nle).strip():
            nle_out_dir = work_dir / "nle"
            emitted_handoff_path = (
                Path(str(render_res["handoff_path"])).expanduser().resolve()
                if render_res.get("handoff_path")
                else handoff_out
            )
            if emitted_handoff_path.is_file() and (trim_applied or handoff_in is None):
                handoff_for_nle = read_json(emitted_handoff_path)
            else:
                handoff_for_nle = handoff_in
            nle_res = _run_multicam_nle_export(
                sync_manifest=sync_manifest,
                plan=active_plan,
                handoff=handoff_for_nle,
                formats_raw=args.export_nle,
                layout=args.nle_layout,
                package_mode=args.package_mode,
                drift_mode=args.drift_mode,
                include_sync_map=bool(args.include_sync_map),
                copy_media=bool(args.copy_media),
                out_dir=nle_out_dir,
                project_dir=work_dir,
                jianying_drafts_dir=args.jianying_drafts_dir,
            )
            outputs_map["nle_out_dir"] = str(nle_out_dir)
            outputs_map["nle_exports"] = nle_res.get("exports", [])
            outputs_map["compatibility_report"] = nle_res.get("compatibility_report_path")

        result["project_id"] = project_id
        result["source"] = args.manifest or (angles[0].clip_paths[0] if angles else None)
        result["topology"] = sync_manifest["topology"]
        result["angles"] = _summarize_sync_manifest(sync_manifest)
        result["plan_summary"] = active_plan["summary"]
        result["plan_revision"] = active_plan.get("plan_revision", active_plan.get("revision"))
        result["plan_version"] = active_plan.get("plan_version", active_plan.get("plan_revision", active_plan.get("revision")))
        result["plan_sha256"] = active_plan.get("plan_sha256")
        result["plan_fingerprint"] = active_plan.get("plan_fingerprint", active_plan.get("plan_sha256"))
        result["render"] = render_res
        if nle_res is not None:
            result["nle"] = {
                "exports": nle_res.get("exports", []),
                "sync_map_exports": nle_res.get("sync_map_exports", []),
                "report_path": nle_res.get("report_path"),
                "compatibility_report_path": nle_res.get("compatibility_report_path"),
            }
        result["warnings"] = all_warnings
        result["outputs"] = outputs_map
        return [result]

    raise ValueError(f"未知 multicam 子命令：{cmd}")


def _build_studio_url(host: str, port: int, project_id: str | None) -> str:
    """构造本地 Studio 访问地址；传入 project_id 时附带 ?project= 查询参数。"""
    from urllib.parse import urlencode

    base_url = f"http://{host}:{port}/"
    if project_id:
        return f"{base_url}?{urlencode({'project': project_id})}"
    return base_url


def _handle_studio(args: argparse.Namespace) -> int:
    # 延迟导入网页服务层，保持其他无头 CLI 子命令零耦合、轻快启动。
    from cutpoint_lab.studio.server import (
        StudioApplication,
        bind_server,
        default_asr_runner as studio_default_asr_runner,
    )

    workspace = Workspace(args.workspace)
    app_kwargs: dict[str, Any] = {
        "prompts_dir": Path(args.prompts_dir),
        "asr_runner": studio_default_asr_runner(),
        "auto_ai": True,
        "feedback_url": args.feedback_url,
    }
    if getattr(args, "auth_token", None):
        app_kwargs["auth_token"] = args.auth_token
    if str(getattr(args, "host", "127.0.0.1") or "").strip().lower() in {"127.0.0.1", "localhost", "::1"}:
        # 本机回环 Studio 自动放行工作区既有 CLI 项目的原片所在目录，防止命令行转写的外部视频预览 403 黑屏。
        media_roots: list[Path] = []
        seen_roots: set[Path] = set()
        for item in workspace.list_projects():
            raw_src = None
            if isinstance(item, dict):
                src_meta = item.get("source")
                if isinstance(src_meta, dict):
                    raw_src = src_meta.get("path")
                if not raw_src and item.get("id"):
                    try:
                        p_obj = workspace.get(str(item["id"]))
                        raw_src = str(p_obj.source_path) if p_obj.source_path else None
                    except Exception:
                        raw_src = None
            else:
                src_attr = getattr(item, "source_path", None)
                raw_src = str(src_attr) if src_attr else None
            if not raw_src:
                continue
            try:
                resolved_src = Path(str(raw_src)).expanduser().resolve()
            except OSError:
                continue
            if resolved_src.is_file():
                parent = resolved_src.parent
                if parent not in seen_roots:
                    seen_roots.add(parent)
                    media_roots.append(parent)
        if media_roots:
            app_kwargs["allowed_import_roots"] = media_roots
    app = StudioApplication(
        workspace,
        **app_kwargs,
    )
    server, actual_port = bind_server(app, host=args.host, port=args.port)
    url = _build_studio_url(args.host, actual_port, args.project_id)
    print(url, flush=True)
    if args.open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(levelname)s %(name)s %(message)s",
    )
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.command == "studio":
        return _handle_studio(args)

    json_mode = bool(getattr(args, "json_output", False))
    root_logger = logging.getLogger()
    prev_level = root_logger.level
    if json_mode:
        root_logger.setLevel(logging.WARNING)

    exit_code_override: int | None = None
    try:
        if args.command != "enhance-audio":
            workspace = Workspace(args.workspace)
        if args.command == "enhance-audio":
            results = _handle_enhance_audio(args)
        elif args.command == "transcribe":
            results = _handle_transcribe(args, workspace)
        elif args.command == "select":
            results = _handle_select(args, workspace)
        elif args.command == "review":
            results = _handle_review(args, workspace)
        elif args.command == "export":
            results = _handle_export(args, workspace)
        elif args.command == "run":
            results = _handle_run(args, workspace)
        elif args.command == "corrections":
            results = _handle_corrections(args, workspace)
        elif args.command == "check":
            results = _handle_check(args, workspace)
        elif args.command == "fix":
            results = _handle_fix(args, workspace)
        elif args.command == "reference":
            results = _handle_reference(args, workspace)
        elif args.command == "undo":
            results = _handle_undo(args, workspace)
        elif args.command == "cuts":
            results = _handle_cuts(args, workspace)
        elif args.command == "compose":
            results = _handle_compose(args, workspace)
        elif args.command == "content-map":
            results = _handle_content_map(args, workspace)
        elif args.command == "quotes":
            results = _handle_quotes(args, workspace)
        elif args.command == "budget":
            results = _handle_budget(args, workspace)
        elif args.command == "plan":
            results = _handle_plan(args, workspace)
        elif args.command == "cache":
            results = _handle_cache_backfill(args, workspace)
        elif args.command == "prep":
            results = _handle_prep(args, workspace)
        elif args.command == "retake-align":
            results = _handle_retake_align(args, workspace)
        elif args.command == "semantic-review":
            results = _handle_semantic_review(args, workspace)
        elif args.command == "qa":
            results = _handle_qa(args, workspace)
        elif args.command == "brand":
            results = _handle_brand(args, workspace)
        elif args.command == "doctor":
            results = _handle_doctor(args, workspace)
        elif args.command == "polish":
            results = _handle_polish(args, workspace)
        elif args.command == "broll":
            results = _handle_broll(args, workspace)
        elif args.command == "broll-lib":
            results = _handle_broll_lib(args, workspace)
        elif args.command == "multicam":
            results = _handle_multicam(args, workspace)
        else:
            raise ValueError(f"未知命令：{args.command}")
    except (BrollGateError, BrollPlanError) as exc:
        exit_code_override = int(getattr(exc, "exit_code", 2) or 2)
        results = [
            {
                **_new_result(project_id=None, source=None),
                "error": str(exc),
                "exit_code": exit_code_override,
            }
        ]
    except (PrivacyGateError, MulticamPrivacyBlockError) as exc:
        exit_code_override = int(getattr(exc, "exit_code", 3) or 3)
        err_item: dict[str, Any] = {
            **_new_result(project_id=None, source=None),
            "error": str(exc),
            "exit_code": exit_code_override,
        }
        pending = getattr(exc, "pending_zones", None)
        if pending is not None:
            err_item["pending_zones"] = pending
        results = [err_item]
    except _CliExitError as exc:
        exit_code_override = exc.exit_code
        results = [
            {
                **_new_result(project_id=None, source=None),
                "error": str(exc),
                "exit_code": exit_code_override,
                **exc.details,
            }
        ]
    except PluginError as exc:
        exit_code_override = 2 if exc.exit_category == PluginExitCode.MISSING_DEP else 1
        results = [
            {
                **_new_result(project_id=None, source=None),
                "error": exc.message,
                "exit_code": exit_code_override,
            }
        ]
    except Exception as exc:  # noqa: BLE001 - 参数关联错误也输出统一 manifest。
        err_msg = str(exc)
        if isinstance(exc, PolishError) and exc.exit_code is not None:
            exit_code_override = int(exc.exit_code)
        elif isinstance(exc, RuntimeError) and "找不到必需工具" in err_msg:
            exit_code_override = 2
        results = [
            {
                **_new_result(project_id=None, source=None),
                "error": err_msg,
                **({"exit_code": exit_code_override} if exit_code_override is not None else {}),
            }
        ]
    finally:
        root_logger.setLevel(prev_level)

    ok = all(item["error"] is None for item in results)
    manifest = {"ok": ok, "command": args.command, "results": results}
    if args.json_output:
        print(json.dumps(manifest, ensure_ascii=False))
    else:
        succeeded = sum(1 for item in results if item["error"] is None)
        _progress(f"{args.command}: {succeeded}/{len(results)} 项成功")
    if ok:
        return 0
    if exit_code_override is not None:
        return exit_code_override
    for item in results:
        if item.get("error") is not None and isinstance(item.get("exit_code"), int) and not isinstance(item.get("exit_code"), bool) and item["exit_code"] != 0:
            return int(item["exit_code"])
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
