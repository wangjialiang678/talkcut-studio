from __future__ import annotations

import argparse
import copy
import hmac
import ipaddress
import json
import logging
import math
import mimetypes
import os
import platform
import shutil
import subprocess
import sys
import threading
import time
import unicodedata
import uuid
import wave
import webbrowser
from contextlib import contextmanager
from datetime import datetime, timezone
from difflib import SequenceMatcher
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    import fcntl
except ImportError:  # Windows 等非 POSIX 平台无 fcntl
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:
    msvcrt = None  # type: ignore[assignment]
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, unquote, urlparse
from urllib.request import Request, urlopen

from ..asr_cache import CachingAsrRunner
from ..asr_local import (
    DEFAULT_MODELS as LOCAL_ASR_DEFAULT_MODELS,
    LocalSubprocessAsrRunner,
    resolve_local_engine,
)
from ..audio_enhance import enhance_export_audio
from ..brand_profile import list_brands, load_brand_profile
from ..broll import plan_broll
from ..contracts import atomic_write_json, canonical_sha256, file_sha256
from ..cut_resolver import summarize_cut_gates
from ..export.audio_master import (
    AudioMasterConfig,
    AudioMasterResult,
    assemble_pcm_segments,
    ensure_source_pcm48k,
    master_audio_linear,
)
from ..export.handoff import build_handoff_v1, update_handoff_qc, write_handoff_v1
from ..export.pacing import (
    build_audio_speed_filter,
    build_video_speed_filter,
    project_output_timeline,
    validate_speed,
    validate_speed_with_mode,
    write_retimed_srt,
)
from ..export.subtitles import write_srt
from ..export.video import export_video_plan, ffprobe_duration_ms
from ..features import AudioFrame, load_rms_frames
from ..hw_encoder import filter_complex_script_flag, pick_video_encoder
from ..io import load_transcript, load_vad, read_json, write_json
from ..models import Transcript, TranscriptSegment, TranscriptToken
from ..paper_edit.gap_compact import GapCompactConfig, compact_plan_gaps
from ..paper_edit.retake_align import (
    align_retakes_with_script,
    detect_scriptless_retakes,
    parse_script_lines,
    write_retake_report,
)
from ..paper_edit.state import (
    apply_editor_rows,
    build_editor_state,
    build_plan_from_selection,
)
from ..planning import (
    accept_quote,
    analyze_content_map,
    analyze_quote_candidates,
    budget_report,
    build_export_checklist,
    fit_budget,
    merge_topic_candidates,
    update_brief,
    update_candidate_status,
    validate_content_map,
)
from ..planning.budget import EDL_ROLES
from ..planning.pipeline import (
    CUT_SCHEME_PRESETS,
    CutNameConflict,
    INTENT_PRESETS,
    PlanPipelineError,
    generate_plans,
    get_cut_scheme_preset,
    next_cut_label,
    next_cut_name,
    validate_plan_request,
)
from ..plugin_runner import run_plugin
from ..polish import PolishError, PolishOrchestrator, verify_copy_confirmation
from ..polish.subtitle_polisher import SUBTITLE_POLISH_SCHEMA
from ..style_pack import (
    DEFAULT_STYLE_PACK_ID,
    SCENE_FORMATS,
    StylePackError,
    StylePackNotFoundError,
    compute_bgm_confirm_sha256,
    discover_style_packs,
    list_style_packs as list_ordered_style_packs,
    resolve_effective_plan,
)
from ..style_packs_builtin import BUILTIN_STYLE_PACKS_DIR
from ..prep.probe import probe_media, resolve_media_tool
from ..quality import (
    CorrectionSet,
    align_reference,
    apply_corrections,
    compose,
    load_changeset,
    load_report,
    merge_report,
    parse_reference,
    preview_corrections,
    review_quality,
    save_changeset,
    save_report,
    scan_confidence,
    undo_changeset,
)
from ..quality.export_qa import run_export_qa
from ..quality.semantic_review import (
    SemanticReviewPolicy,
    apply_semantic_restores,
    build_semantic_review_payload,
    run_semantic_review,
)
from ..version import get_version_info
from .ai_selector import HARD_CONSTRAINTS, AiSelector, save_suggestion
from .asr_runner import DEFAULT_ASR_MODEL, Qwen3AsrRunner, ShellAsrRunner, Video2mdAsrRunner, default_asr_runner
from .config import (
    DEFAULT_API_VAULT_PATH,
    EnvStore,
    mask_api_key,
    resolve_llm_api_key,
    resolve_secret_key,
    resolve_transcript_cache_dir,
)
from .diagnostics import (
    build_diagnostics,
    diagnostics_extra_json,
    diagnostics_logs_text,
    selected_diagnostics,
)
from .filler_detect import detect as detect_filler_cuts
from .llm_client import DEFAULT_BASE_URL as DEFAULT_LLM_BASE_URL, LlmClient, LlmConfig
from .pipeline import PipelineManager
from .plans import apply_manual_nudges, build_ordered_plan, silence_gaps
from .polish_runner import read_polish_status, start_polish_handoff_job
from .prompt_store import PromptStore
from .span_match import join_tokens, sanitize_cut
from .vocabulary import VocabularyClient, VocabularyError, VocabularyHttpError
from .workspace import Project, Workspace, is_within_root

logger = logging.getLogger("studio.server")

_REPO_ROOT = Path(__file__).resolve().parents[3]
STATIC_DIR = Path(__file__).parent / "static"
DEFAULT_PROMPTS_DIR = _REPO_ROOT / "prompts"

_SEMANTIC_RISK_LABELS: dict[str, str] = {
    "subject": "主语漂移",
    "negation": "否定反转",
    "condition": "前提遗漏",
    "scope": "范围失真",
    "contrast": "转折缺失",
    "causation": "因果断层",
    "attribution": "归属错位",
    "reference": "指代悬空",
}

_DEFAULT_SEMANTIC_REVIEW_PROMPT = (
    "你是口播剪辑的独立语义反审员。请对照原始字幕窗口 source 与剪后实际播出文本 playback、"
    "删减空隙 gaps 和句内删词 token_cuts，仅排查 8 类真实语义失真风险："
    "subject、negation、condition、scope、contrast、causation、attribution、reference。\n"
    "铁律：1. 绝不改写任何原句文本，禁止返回 new_text/rewrite 等字段；"
    "2. 仅允许最小捞回被删原句 ID（来自 restorable_ids）或撤销句内删词（来自 restorable_token_cuts）；"
    "3. 严格返回 JSON 对象：{\"verdict\": \"pass|repair|manual\", \"issues\": ["
    "{\"kind\": \"...\", \"evidence_segment_ids\": [...], \"original_meaning\": \"...\", "
    "\"edited_meaning\": \"...\", \"restore_segment_ids\": [...], \"restore_token_cuts\": [...]}], "
    "\"reason\": \"...\"}。"
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _normalize_speaker_id(raw: Any) -> str:
    if raw is None or not str(raw).strip():
        return "spk_0"
    text = str(raw).strip()
    return text if text.startswith("spk_") else f"spk_{text}"


def _describe_asr_runner_meta(runner: Any, *, cache_status: str | None = None) -> dict[str, Any]:
    inner = getattr(runner, "inner", runner)
    is_local = isinstance(inner, LocalSubprocessAsrRunner)
    mode = "local" if is_local else "cloud"
    engine = (
        str(getattr(inner, "resolved_engine", "local"))
        if is_local
        else ("video2md" if isinstance(inner, Video2mdAsrRunner) else "dashscope-qwen3-asr")
    )
    model = str(getattr(inner, "model", "") or ("fun-asr" if isinstance(inner, Video2mdAsrRunner) else DEFAULT_ASR_MODEL))
    namespace = getattr(runner, "cache_namespace", None) or getattr(inner, "cache_namespace", None)
    diarize = bool(getattr(inner, "diarize", getattr(inner, "diarization_enabled", True)))
    meta: dict[str, Any] = {
        "mode": mode,
        "engine": engine,
        "model": model,
        "cache_namespace": str(namespace) if namespace else "default",
        "diarize": diarize,
    }
    if cache_status is not None:
        meta["cache"] = cache_status
    return meta


class _StudioAsrDispatcher:
    """支持项目级双模 ASR 切换与命名空间缓存隔离的薄调度器（无需改动 pipeline.py）。"""

    def __init__(
        self,
        *,
        default_cached_runner: CachingAsrRunner,
        explicit_runner: Any | None,
        cache_dir: Path,
        settings_resolver,
    ) -> None:
        self._default_cached = default_cached_runner
        self._explicit_runner = explicit_runner
        self._cache_dir = cache_dir
        self._settings_resolver = settings_resolver
        self._overrides: dict[str, tuple[CachingAsrRunner, dict[str, Any]]] = {}
        self._last_meta: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    @property
    def display_name(self) -> str:
        return str(getattr(self._default_cached, "display_name", "DashScope ASR"))

    def set_project_override(
        self,
        project_id: str,
        cached_runner: CachingAsrRunner,
        meta: dict[str, Any],
    ) -> None:
        with self._lock:
            self._overrides[project_id] = (cached_runner, dict(meta))
            self._last_meta[project_id] = dict(meta)

    def last_meta(self, project_id: str) -> dict[str, Any] | None:
        with self._lock:
            meta = self._last_meta.get(project_id)
            return dict(meta) if meta is not None else None

    def _active_runner_for(self, project_id: str) -> tuple[CachingAsrRunner, dict[str, Any]]:
        with self._lock:
            override = self._overrides.get(project_id)
        if override is not None:
            return override
        if self._explicit_runner is None:
            dynamic = self._settings_resolver()
            if dynamic is not None:
                return dynamic
        return self._default_cached, _describe_asr_runner_meta(self._default_cached)

    def for_project(
        self,
        project_id: str,
        *,
        update_last_meta: bool = False,
    ) -> "_ProjectBoundAsrRunner":
        return _ProjectBoundAsrRunner(self, project_id, update_last_meta=update_last_meta)

    def transcribe_for_project(
        self,
        project_id: str,
        media_path: Path,
        run_root: Path,
        *,
        source_video: str,
        force: bool = False,
        update_last_meta: bool = True,
    ) -> dict[str, Any]:
        cached_runner, meta = self._active_runner_for(project_id)
        analysis_wav = Path(run_root).parent / "analysis_16k.wav"
        result = cached_runner.transcribe(
            media_path,
            run_root,
            source_video=source_video,
            force=force,
            analysis_wav=analysis_wav if analysis_wav.is_file() else None,
        )
        if update_last_meta:
            updated = dict(meta)
            updated["cache"] = str(result.get("cache") or "miss")
            with self._lock:
                self._last_meta[project_id] = updated
        return result

    def transcribe(
        self,
        media_path: Path,
        run_root: Path,
        *,
        source_video: str,
        force: bool = False,
    ) -> dict[str, Any]:
        project_id = Path(run_root).parent.name
        return self.transcribe_for_project(
            project_id,
            media_path,
            run_root,
            source_video=source_video,
            force=force,
            update_last_meta=True,
        )


class _ProjectBoundAsrRunner:
    """显式绑定 project_id 的 ASR 适配器，防止 QA 等临时目录回检绕过项目级本地引擎覆盖。"""

    def __init__(
        self,
        dispatcher: _StudioAsrDispatcher,
        project_id: str,
        *,
        update_last_meta: bool = False,
    ) -> None:
        self._dispatcher = dispatcher
        self._project_id = project_id
        self._update_last_meta = update_last_meta

    @property
    def display_name(self) -> str:
        runner, _ = self._dispatcher._active_runner_for(self._project_id)
        return str(getattr(runner, "display_name", self._dispatcher.display_name))

    def transcribe(
        self,
        media_path: Path,
        run_root: Path,
        *,
        source_video: str,
        force: bool = False,
    ) -> dict[str, Any]:
        return self._dispatcher.transcribe_for_project(
            self._project_id,
            media_path,
            run_root,
            source_video=source_video,
            force=force,
            update_last_meta=self._update_last_meta,
        )


# 反馈闭环入口：默认空字符串（隐藏 UI 入口），仅通过环境变量 STUDIO_FEEDBACK_URL / FEEDBACK_URL 注入。
DEFAULT_FEEDBACK_URL = ""
FEEDBACK_RESPONSE_LIMIT = 1024 * 1024


def _feedback_url_from_env() -> str:
    if "STUDIO_FEEDBACK_URL" in os.environ:
        return os.environ["STUDIO_FEEDBACK_URL"]
    if "FEEDBACK_URL" in os.environ:
        return os.environ["FEEDBACK_URL"]
    return DEFAULT_FEEDBACK_URL


def _feedback_api_url(feedback_url: str) -> str:
    parsed = urlparse(feedback_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("反馈地址必须是有效的 HTTP/HTTPS URL")
    path = parsed.path.rstrip("/")
    if path == "/api/report":
        api_path = path
    elif path.endswith("/report"):
        api_path = f"{path.removesuffix('/report')}/api/report"
    else:
        raise ValueError("反馈地址路径必须以 /report 或 /api/report 结尾")
    return parsed._replace(path=api_path, params="", query="", fragment="").geturl()


def _post_feedback_json(url: str, payload: dict[str, Any]) -> dict[str, Any]:
    request = Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=15) as response:
            raw = response.read(FEEDBACK_RESPONSE_LIMIT + 1)
    except HTTPError as exc:
        logger.warning(
            "feedback endpoint returned HTTP error",
            extra={"diagnostic_code": "feedback_http_error", "http_status": exc.code},
        )
        detail = exc.read(1000).decode("utf-8", errors="replace")
        raise ValueError(f"反馈系统拒绝提交（HTTP {exc.code}）：{detail[:300]}") from exc
    except URLError as exc:
        logger.warning("feedback endpoint unavailable", extra={"diagnostic_code": "feedback_unavailable"})
        raise ValueError(f"无法连接反馈系统：{exc.reason}") from exc
    if len(raw) > FEEDBACK_RESPONSE_LIMIT:
        raise ValueError("反馈系统响应过大")
    try:
        result = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("反馈系统返回了无效响应") from exc
    if not isinstance(result, dict) or result.get("ok") is not True:
        detail = result.get("error") if isinstance(result, dict) else "反馈提交失败"
        raise ValueError(str(detail))
    return result


def _safe_ticket_url(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    parsed = urlparse(value)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return None
    return value


STUDIO_STRATEGIES = [
    "hybrid_valley",
    "token_padding",
    "anchored_rms",
    "visual_waveform",
    "rms_snap",
    "vad_snap",
]
FRAME_STRATEGIES = {"rms_snap", "anchored_rms", "visual_waveform", "hybrid_valley"}
AI_MODES = ["koubo_tighten"]
FILLER_SWEEP_MODE = "filler_sweep"
RETIRED_AI_MODES = {"topic_slicing", "highlight_remix"}


class ConflictError(ValueError):
    """请求与当前 Cut 状态冲突（HTTP 409）。"""

    def __init__(self, message: str, *, payload: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.payload = payload


class UnauthorizedError(ValueError):
    """未提供有效 Studio 访问令牌（HTTP 401）。"""


class ForbiddenError(ValueError):
    """路径越界、未授权媒体访问或非法标识符拦截（HTTP 403）。"""


class PreconditionRequiredError(ValueError):
    """缺少乐观并发控制前置条件 base_sha256（HTTP 428）。"""

    def __init__(self, message: str, *, payload: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.payload = payload


_ALLOWED_BGM_EXTENSIONS: frozenset[str] = frozenset({".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"})
_PREVIEW_AUDIO_EXTENSIONS: frozenset[str] = frozenset({".m4a", ".wav", ".mp3", ".aac", ".ogg"})
_ALLOWED_SOURCE_MEDIA_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".mp4",
        ".mov",
        ".m4v",
        ".mkv",
        ".webm",
        ".avi",
        ".ts",
        ".mts",
        ".m2ts",
        ".flv",
        ".wav",
        ".mp3",
        ".m4a",
        ".aac",
        ".flac",
        ".ogg",
        ".opus",
    }
)
_PROXY_FORWARD_HEADERS: tuple[str, ...] = (
    "X-Forwarded-For",
    "X-Forwarded-Host",
    "X-Forwarded-Proto",
    "X-Real-IP",
    "Forwarded",
)


def _is_loopback_host(host: str | None) -> bool:
    if not host:
        return False
    cleaned = host.strip().lower()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    if cleaned in {"localhost", "localhost."}:
        return True
    try:
        return ipaddress.ip_address(cleaned).is_loopback
    except ValueError:
        return False


def _extract_host_hostname(host_header: str | None) -> str:
    raw = (host_header or "").strip()
    if not raw:
        return ""
    if raw.startswith("["):
        end = raw.find("]")
        if end != -1:
            return raw[1:end].strip().lower()
        return raw.strip().lower()
    if raw.count(":") == 1:
        return raw.split(":", 1)[0].strip().lower()
    return raw.lower()


# Gate 2 专业微调（5 组人话开关：严格遵守 3 层精简披露，严禁展开 200 字段大表单）
STYLE_TWEAK_GROUPS: list[dict[str, Any]] = [
    {
        "group": "camera",
        "label": "镜头",
        "field": "motion",
        "description": "控制口播画面是否跟随语义微推或锁定构图",
        "options": [
            {"value": "static", "label": "固定稳定", "hint": "零缩放，适合访谈与演示"},
            {"value": "subtle", "label": "克制微推 (1.08×)", "hint": "句间轻推拉，增强节奏"},
            {"value": "dynamic", "label": "动感跳切 (1.12×)", "hint": "高密口播强化情绪"},
        ],
    },
    {
        "group": "text",
        "label": "文字",
        "field": "density",
        "description": "控制顶黑压暗、进度条与标题出现时机",
        "options": [
            {"value": "minimal", "label": "极简干净", "hint": "无压暗、无进度条、仅字幕"},
            {"value": "clean", "label": "正文轻标", "hint": "无压暗，正文段显示简洁标题"},
            {"value": "structured", "label": "结构强化", "hint": "顶黑压暗 + 章节进度条"},
        ],
    },
    {
        "group": "audio",
        "label": "声音",
        "field": "style",
        "description": "控制背景音乐与轻拟音的克制程度",
        "options": [
            {"value": "dry", "label": "纯人声干声", "hint": "零配乐、零花字音效"},
            {"value": "restraint", "label": "电影克制", "hint": "宏推乐 + 干声窗，仅开场轻转场"},
            {"value": "punchy", "label": "饱满节奏", "hint": "单曲侧链压低 + 适度轻音效"},
        ],
    },
    {
        "group": "broll",
        "label": "空镜",
        "field": "density",
        "description": "控制 B-roll 视觉外延的插入密度",
        "options": [
            {"value": "none", "label": "不插空镜", "hint": "全程保留人物原画"},
            {"value": "sparse", "label": "稀疏点缀", "hint": "仅关键转折处插入"},
            {"value": "balanced", "label": "均衡铺放", "hint": "默认推荐节奏"},
            {"value": "dense", "label": "高密视觉", "hint": "高频画面切换增强留存"},
        ],
    },
    {
        "group": "pacing",
        "label": "节奏",
        "field": "pause_retention",
        "description": "控制气口与自然停顿的保留程度",
        "options": [
            {"value": "tight", "label": "紧凑利落", "hint": "快节奏知识输出"},
            {"value": "balanced", "label": "自然平衡", "hint": "兼顾信息量与呼吸感"},
            {"value": "reflective", "label": "留白呼吸", "hint": "适合深度访谈与叙事"},
        ],
    },
]

_VALID_BGM_MODES = {"single", "segmented", "none"}
_VALID_GAIN_MODES = {"static", "sidechain", "macro_swell"}
_POLISH_STYLE_STATE_SCHEMA = "talkcut.polish_style_state/v1"
_BUILTIN_PACK_ORDER = (
    "dense-knowledge-v2",
    "ceibs-cinema-restraint",
    "supplier-talking-head-v1",
)


class NotFoundError(ValueError):
    """请求的项目内资源不存在。"""


class GoneError(ValueError):
    """请求的旧能力已经被新管线替代。"""


class PayloadTooLargeError(ValueError):
    """请求体超出安全上限（HTTP 413）。"""


_MAX_JSON_BODY_BYTES = 4 * 1024 * 1024


class StudioApplication:
    def __init__(
        self,
        workspace: Workspace,
        *,
        prompts_dir: Path = DEFAULT_PROMPTS_DIR,
        asr_runner=None,
        selector: AiSelector | None = None,
        auto_ai: bool = True,
        feedback_url: str | None = None,
        env_store: EnvStore | None = None,
        api_vault_path: str | Path = DEFAULT_API_VAULT_PATH,
        vocabulary_transport=None,
        feedback_transport=None,
        allowed_bgm_roots: list[str | Path] | tuple[str | Path, ...] | None = None,
        allowed_import_roots: list[str | Path] | tuple[str | Path, ...] | None = None,
        auth_token: str | None = None,
    ):
        self.workspace = workspace
        self._allowed_bgm_roots_extra: list[Path] = [
            Path(p).expanduser().resolve() for p in (allowed_bgm_roots or [])
        ]
        self._allowed_import_roots_extra: list[Path] = [
            Path(p).expanduser().resolve() for p in (allowed_import_roots or [])
        ]
        env_token = os.environ.get("TALKCUT_STUDIO_TOKEN", "").strip()
        resolved_token = (auth_token.strip() if isinstance(auth_token, str) else "") or env_token
        self.auth_token: str | None = resolved_token or None
        self.feedback_url = _feedback_url_from_env() if feedback_url is None else feedback_url
        self.env_store = env_store or EnvStore()
        self.api_vault_path = Path(api_vault_path).expanduser()
        self.feedback_transport = feedback_transport or _post_feedback_json
        self.started_at = time.time()
        self.transcript_cache_dir = resolve_transcript_cache_dir(
            self.workspace.root,
            self.env_store,
        )
        self.vocabulary_transport = vocabulary_transport
        self.prompts_dir = Path(prompts_dir)
        self.prompt_store = PromptStore(prompts_dir, self.workspace.root / "_settings" / "prompts")
        self.selector = (
            selector
            if selector is not None
            else AiSelector(
                prompts_dir,
                client=LlmClient(env_store=self.env_store, api_vault_path=self.api_vault_path),
                prompt_store=self.prompt_store,
            )
        )
        self.quality_llm = getattr(
            self.selector,
            "client",
            LlmClient(env_store=self.env_store, api_vault_path=self.api_vault_path),
        )
        self._explicit_asr_runner = asr_runner
        default_cached = CachingAsrRunner(
            asr_runner or default_asr_runner(api_vault_path=self.api_vault_path),
            self.transcript_cache_dir,
        )
        self._asr_dispatcher = _StudioAsrDispatcher(
            default_cached_runner=default_cached,
            explicit_runner=asr_runner,
            cache_dir=self.transcript_cache_dir,
            settings_resolver=self._build_configured_cached_asr_runner,
        )
        self.pipeline = PipelineManager(
            self._asr_dispatcher,
            auto_ai=self._auto_ai if auto_ai else None,
        )
        self._frames_cache: dict[str, list[AudioFrame]] = {}
        self._ai_threads: dict[str, threading.Thread] = {}
        self._quality_threads: dict[str, threading.Thread] = {}
        self._filler_sweep_threads: dict[str, threading.Thread] = {}
        self._content_map_threads: dict[str, threading.Thread] = {}
        self._quotes_threads: dict[str, threading.Thread] = {}
        self._plan_threads: dict[str, threading.Thread] = {}
        self._export_threads: dict[str, threading.Thread] = {}
        self._semantic_threads: dict[str, threading.Thread] = {}
        self._polish_threads: dict[str, threading.Thread] = {}
        self._polish_active: set[str] = set()
        self._lock = threading.Lock()
        self._quality_io_lock = threading.RLock()
        # EDL、内容地图与金句候选的读改写共用一把进程内锁，避免 Web
        # 后台任务和手工保存互相覆盖。
        self._planning_io_lock = self._quality_io_lock

    def diagnostics(self, *, service_port: int | None = None) -> dict[str, Any]:
        return build_diagnostics(
            started_at=self.started_at,
            service_port=service_port,
            env_store=self.env_store,
            api_vault_path=self.api_vault_path,
        )

    def submit_feedback(
        self,
        payload: dict[str, Any],
        *,
        service_port: int | None = None,
    ) -> dict[str, Any]:
        title = str(payload.get("title") or "").strip()
        if not title:
            raise ValueError("反馈标题不能为空")
        if len(title) > 200:
            raise ValueError("反馈标题不能超过 200 个字符")
        body = str(payload.get("body") or "").strip()
        if len(body) > 20_000:
            raise ValueError("反馈描述不能超过 20000 个字符")
        snapshot = payload.get("diagnostic_snapshot")
        if not isinstance(snapshot, dict):
            raise ValueError("diagnostic_snapshot 必须是对象")
        sections = payload.get("diagnostic_sections")
        if sections is not None and not isinstance(sections, list):
            raise ValueError("diagnostic_sections 必须是数组")
        diagnostics = selected_diagnostics(
            snapshot,
            [str(item) for item in sections] if sections is not None else None,
        )
        product = diagnostics.get("product") or {}
        system = diagnostics.get("system") or {}
        outgoing = {
            "type": str(payload.get("type") or "bug").strip()[:40],
            "title": title,
            "body": body,
            "contact": str(payload.get("contact") or "").strip()[:500],
            "appVersion": " ".join(
                str(part).strip()
                for part in (product.get("version"), product.get("commit"))
                if part
            ),
            "os": " ".join(
                str(part).strip()
                for part in (system.get("os"), system.get("release"), system.get("architecture"))
                if part
            ),
            "logs": diagnostics_logs_text(diagnostics),
            "extra": {
                "diagnostics": diagnostics_extra_json(diagnostics),
                "source": "paper-edit-studio/local-feedback",
            },
        }
        result = self.feedback_transport(_feedback_api_url(self.feedback_url), outgoing)
        if not isinstance(result, dict) or result.get("ok") is not True:
            raise ValueError("反馈提交失败")
        response: dict[str, Any] = {
            "ok": True,
            "ticketId": result.get("ticketId"),
        }
        ticket_url = _safe_ticket_url(result.get("ticketUrl"))
        if ticket_url is not None:
            response["ticketUrl"] = ticket_url
        confirm_url = _safe_ticket_url(result.get("confirmUrl"))
        if confirm_url is not None:
            response["confirmUrl"] = confirm_url
        return response

    # ---------- 设置与提示词 ----------
    def settings(self) -> dict[str, Any]:
        dashscope_key, dashscope_source = resolve_secret_key(
            "DASHSCOPE_API_KEY",
            self.env_store,
            api_vault_path=self.api_vault_path,
        )
        _, key_name, key_source = resolve_llm_api_key(
            self.env_store,
            api_vault_path=self.api_vault_path,
        )
        llm = LlmConfig.from_env(self.env_store, api_vault_path=self.api_vault_path)
        vocabulary_id, _ = self.env_store.effective("ASR_BASE_VOCABULARY_ID")
        return {
            "dashscope_key": {
                "masked": mask_api_key(dashscope_key),
                "source": dashscope_source,
            },
            "llm": {
                "model": llm.model,
                "base_url": llm.base_url,
                "key_name": key_name,
                "key_source": key_source,
            },
            "vocabulary_id": vocabulary_id or None,
            "env_path": str(self.env_store.path),
            "transcript_cache_dir": str(self.transcript_cache_dir),
        }

    def _asr_settings_path(self) -> Path:
        return self.workspace.root / "_settings" / "asr.json"

    def _read_asr_config(self) -> dict[str, Any]:
        default_cfg: dict[str, Any] = {
            "mode": "cloud",
            "local_engine": "auto",
            "local_model": LOCAL_ASR_DEFAULT_MODELS.get(resolve_local_engine("auto"), "0.6b-8bit"),
            "diarize": True,
            "local_hotwords": [],
        }
        path = self._asr_settings_path()
        if path.is_file():
            try:
                loaded = read_json(path)
                if isinstance(loaded, dict):
                    default_cfg.update(loaded)
            except (OSError, ValueError, json.JSONDecodeError):
                pass
        return default_cfg

    def _asr_capabilities(self) -> dict[str, Any]:
        """探测本机双模 ASR 能力与云端 Key 存在态（严禁返回任何密钥明文）。"""
        dashscope_key, dashscope_source = resolve_secret_key(
            "DASHSCOPE_API_KEY",
            self.env_store,
            api_vault_path=self.api_vault_path,
        )
        plat = sys.platform
        arch = platform.machine().lower()
        mlx_supported = plat == "darwin" and arch in {"arm64", "aarch64"}
        plugin_ready = (_REPO_ROOT / "plugins" / "asr_local" / "run.py").is_file()
        uv_installed = bool(shutil.which("uv"))
        model_cache_dir = Path(
            os.environ.get("TALKCUT_MODEL_CACHE_DIR") or (Path.home() / ".talkcut" / "cache" / "models")
        ).expanduser()
        cached_models = (
            sorted(p.name for p in model_cache_dir.iterdir() if not p.name.startswith("."))
            if model_cache_dir.is_dir()
            else []
        )
        return {
            "platform": plat,
            "arch": arch,
            "mlx_supported": mlx_supported,
            "mlx_qwen3_available": bool(mlx_supported and plugin_ready),
            "sherpa_paraformer_available": bool(plugin_ready),
            "resolved_auto_engine": resolve_local_engine("auto"),
            "default_models": dict(LOCAL_ASR_DEFAULT_MODELS),
            "uv_installed": uv_installed,
            "plugin_ready": plugin_ready,
            "cached_models": cached_models,
            "hf_endpoint": os.environ.get("HF_ENDPOINT") or "https://hf-mirror.com",
            "cloud_key_ready": bool(dashscope_key and dashscope_key.strip()),
            "cloud_key_source": dashscope_source,
        }

    def settings_asr(self) -> dict[str, Any]:
        return {
            "ok": True,
            "config": self._read_asr_config(),
            "capabilities": self._asr_capabilities(),
        }

    def save_settings_asr(self, payload: dict[str, Any]) -> dict[str, Any]:
        current = self._read_asr_config()
        mode = str(payload.get("mode", current["mode"]) or "cloud").strip().lower()
        if mode not in {"cloud", "local", "auto"}:
            raise ValueError(f"mode 必须为 cloud / local / auto，收到：{mode!r}")

        local_engine = str(payload.get("local_engine", current["local_engine"]) or "auto").strip().lower()
        if local_engine not in {"auto", "mlx-qwen3", "sherpa-paraformer"}:
            raise ValueError(f"local_engine 必须为 auto / mlx-qwen3 / sherpa-paraformer，收到：{local_engine!r}")
        if local_engine == "mlx-qwen3":
            # 校验当前平台是否支持 mlx-qwen3
            resolve_local_engine("mlx-qwen3")

        local_model = payload.get("local_model", current.get("local_model"))
        if local_model is not None:
            local_model = str(local_model).strip() or None

        diarize = payload.get("diarize", current.get("diarize", True))
        if not isinstance(diarize, bool):
            raise ValueError("diarize 必须是 JSON boolean")

        hotwords_raw = payload.get("local_hotwords", current.get("local_hotwords", []))
        if not isinstance(hotwords_raw, list):
            raise ValueError("local_hotwords 必须是数组")
        cleaned_hotwords: list[dict[str, Any]] = []
        for entry in hotwords_raw:
            if isinstance(entry, str) and entry.strip():
                cleaned_hotwords.append({"text": entry.strip(), "weight": 2.0})
            elif isinstance(entry, dict) and str(entry.get("text") or "").strip():
                cleaned_hotwords.append(
                    {
                        "text": str(entry["text"]).strip(),
                        "weight": max(0.5, min(10.0, float(entry.get("weight", 2.0)))),
                    }
                )

        updated = {
            "mode": mode,
            "local_engine": local_engine,
            "local_model": local_model,
            "diarize": diarize,
            "local_hotwords": cleaned_hotwords,
        }
        atomic_write_json(self._asr_settings_path(), updated)
        return {
            "ok": True,
            "config": updated,
            "capabilities": self._asr_capabilities(),
        }

    def _build_configured_cached_asr_runner(self) -> tuple[CachingAsrRunner, dict[str, Any]] | None:
        path = self._asr_settings_path()
        if not path.is_file():
            return None
        cfg = self._read_asr_config()
        corrections_file = self._corrections_path()
        runner = default_asr_runner(
            env_file=self.env_store.path,
            asr_mode=cfg["mode"],
            local_engine=cfg["local_engine"],
            local_model=cfg.get("local_model"),
            diarization=bool(cfg.get("diarize", True)),
            corrections_path=corrections_file if corrections_file.is_file() else None,
            api_vault_path=self.api_vault_path,
        )
        cached = CachingAsrRunner(runner, self.transcript_cache_dir)
        return cached, _describe_asr_runner_meta(cached)

    def corrections(self) -> dict[str, Any]:
        return CorrectionSet.load(self._corrections_path()).to_dict()

    def save_corrections(self, payload: dict[str, Any]) -> dict[str, Any]:
        correction_set = CorrectionSet.from_dict(payload)
        correction_set.save(self._corrections_path())
        return correction_set.to_dict()

    def save_api_key(self, payload: dict[str, Any]) -> dict[str, Any]:
        key = _validated_api_key(payload.get("key"))
        self.env_store.write_key("DASHSCOPE_API_KEY", key)
        result: dict[str, Any] = {"ok": True}
        if "DASHSCOPE_API_KEY" in os.environ:
            result["warning"] = (
                "进程环境变量 DASHSCOPE_API_KEY 会覆盖 .env，本次修改在当前会话可能不生效"
            )
        return result

    def test_api_key(self, payload: dict[str, Any]) -> dict[str, Any]:
        if "key" in payload:
            key = _validated_api_key(payload.get("key"))
        else:
            key, _ = resolve_secret_key(
                "DASHSCOPE_API_KEY",
                self.env_store,
                api_vault_path=self.api_vault_path,
            )
        if not key:
            return {"ok": False, "detail": "尚未配置 API Key", "vocab_access": None}

        request = Request(
            f"{DEFAULT_LLM_BASE_URL}/models",
            headers={"Authorization": f"Bearer {key}"},
            method="GET",
        )
        try:
            with urlopen(request, timeout=10) as response:
                response.read(1024)
        except HTTPError as exc:
            if exc.code in (401, 403):
                detail = f"API Key 无效或无访问权限（HTTP {exc.code}）"
            else:
                detail = f"服务返回 HTTP {exc.code}"
            return {"ok": False, "detail": detail, "vocab_access": None}
        except (URLError, TimeoutError, OSError) as exc:
            detail = _redacted_network_error(exc, key)
            return {"ok": False, "detail": detail, "vocab_access": None}
        vocab_access: bool | None
        try:
            self._vocabulary_client(key).list_page_one()
        except VocabularyHttpError as exc:
            vocab_access = False if exc.status in (401, 403) else None
        except VocabularyError:
            vocab_access = None
        else:
            vocab_access = True
        return {"ok": True, "detail": "API Key 验证成功", "vocab_access": vocab_access}

    def vocabulary(self) -> dict[str, Any]:
        vocabulary_id, _ = self.env_store.effective("ASR_BASE_VOCABULARY_ID")
        if not vocabulary_id:
            return {"vocabulary_id": None, "items": [], "exists": False}
        details = self._vocabulary_client().query(vocabulary_id)
        return {
            "vocabulary_id": vocabulary_id,
            "items": list(details.get("vocabulary") or []),
            "exists": True,
            "status": details.get("status"),
            "target_model": details.get("target_model"),
        }

    def save_vocabulary(self, payload: dict[str, Any]) -> dict[str, Any]:
        items = payload.get("items")
        create = payload.get("create", False)
        if not isinstance(create, bool):
            raise ValueError("create 必须是 JSON boolean")
        if create:
            client = self._vocabulary_client()
            raw_model, _ = self.env_store.effective("ASR_MODEL")
            target_model = (raw_model or "").strip() or DEFAULT_ASR_MODEL
            created = client.create("pes", target_model, items)
            vocabulary_id = created.get("vocabulary_id")
            if not isinstance(vocabulary_id, str) or not vocabulary_id:
                raise VocabularyError("Vocabulary 创建响应缺少 vocabulary_id")
            self.env_store.write_key("ASR_BASE_VOCABULARY_ID", vocabulary_id)
            for attempt in range(5):
                details = client.query(vocabulary_id)
                if details.get("status") == "OK":
                    return {"ok": True, "vocabulary_id": vocabulary_id}
                if attempt < 4:
                    time.sleep(1)
            raise VocabularyError("Vocabulary 创建后未在规定时间内就绪")

        vocabulary_id, _ = self.env_store.effective("ASR_BASE_VOCABULARY_ID")
        if not vocabulary_id:
            raise ValueError("尚未配置 ASR_BASE_VOCABULARY_ID，无法更新 vocabulary")
        client = self._vocabulary_client()
        client.update(vocabulary_id, items)
        details = client.query(vocabulary_id)
        status = details.get("status")
        if status != "OK":
            raise VocabularyError("Vocabulary 更新后状态不是 OK")
        return {"ok": True, "vocabulary_id": vocabulary_id, "status": status}

    def _vocabulary_client(self, key: str | None = None) -> VocabularyClient:
        if key is None:
            key, _ = resolve_secret_key(
                "DASHSCOPE_API_KEY",
                self.env_store,
                api_vault_path=self.api_vault_path,
            )
        if not key:
            raise ValueError("尚未配置 DASHSCOPE_API_KEY")
        if self.vocabulary_transport is None:
            return VocabularyClient(key)
        return VocabularyClient(key, transport=self.vocabulary_transport)

    def prompt(self, mode: str) -> dict[str, Any]:
        result = self.prompt_store.get(mode)
        result["hard_constraints"] = HARD_CONSTRAINTS
        return result

    def save_prompt(self, mode: str, payload: dict[str, Any]) -> dict[str, Any]:
        result = self.prompt_store.write(mode, payload.get("content"))
        result["hard_constraints"] = HARD_CONSTRAINTS
        return result

    def reset_prompt(self, mode: str) -> None:
        self.prompt_store.reset(mode)

    # ---------- 导入 ----------
    def _allowed_import_roots(self) -> list[Path]:
        roots: list[Path] = [self.workspace.root.resolve()]
        talkcut_home = (Path.home() / ".talkcut").resolve()
        for sub in ("media", "bgm", "audio", "assets", "broll-library"):
            roots.append((talkcut_home / sub).resolve())
        roots.extend(self._allowed_import_roots_extra)
        env_dirs = os.environ.get("TALKCUT_ALLOWED_IMPORT_DIRS", "")
        for item in env_dirs.split(os.pathsep):
            cleaned = item.strip()
            if cleaned:
                roots.append(Path(cleaned).expanduser().resolve())
        return roots

    def _is_authorized_source_media(self, project: Project, resolved: Path) -> bool:
        proj_root = project.dir.resolve()
        if resolved.is_relative_to(proj_root):
            return True
        return any(resolved.is_relative_to(root) for root in self._allowed_import_roots())

    def import_path(
        self,
        raw_path: str,
        name: str | None = None,
        *,
        enforce_allowed_roots: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise ValueError("缺少本地媒体文件路径")
        if "\x00" in raw_path:
            raise ForbiddenError("导入路径包含非法空字节，已拒绝")
        source = Path(raw_path.strip()).expanduser().resolve()
        if not source.is_file():
            raise ValueError(f"文件不存在：{source}")
        if source.suffix.lower() not in _ALLOWED_SOURCE_MEDIA_EXTENSIONS:
            raise ForbiddenError(
                f"拒绝导入非音视频媒体文件（后缀 {source.suffix or '<无>'!r} 不在安全白名单中）"
            )
        if enforce_allowed_roots:
            allowed_roots = self._allowed_import_roots()
            if not any(source.is_relative_to(root) for root in allowed_roots):
                raise ForbiddenError(
                    "本地路径导入越出授权目录边界，已拒绝；请改用文件上传或配置 TALKCUT_ALLOWED_IMPORT_DIRS"
                )
        project = self.workspace.create_project(name or source.stem, source_path=source, imported_via="path")
        self.pipeline.start(project)
        return project.read_state()

    def import_upload(self, filename: str, body_stream, content_length: int) -> dict[str, Any]:
        # filename 来自 parse_qs，已完成 URL 解码；这里不再 unquote，避免含 % 的文件名被二次解码。
        safe_name = Path(filename).name
        if not safe_name:
            raise ValueError("缺少文件名")
        if content_length <= 0:
            raise ValueError("上传内容为空")
        # 先落到临时名，成功后再建项目，避免半截文件成为项目源。
        project = self.workspace.create_project(Path(safe_name).stem, source_path=Path("/dev/null"), imported_via="upload")
        project.uploads_dir.mkdir(parents=True, exist_ok=True)
        target = project.uploads_dir / safe_name
        remaining = content_length
        with target.open("wb") as file_obj:
            while remaining > 0:
                chunk = body_stream.read(min(1024 * 1024, remaining))
                if not chunk:
                    raise ValueError("上传中断")
                file_obj.write(chunk)
                remaining -= len(chunk)
        state = project.read_state()
        state_source = state.get("source") or {}
        state_source.update({"path": str(target), "filename": safe_name})
        project.update_state(source=state_source)
        self.pipeline.start(project)
        return project.read_state()

    def retry(self, project: Project) -> dict[str, Any]:
        if self.pipeline.is_running(project):
            raise ValueError("流水线正在运行")
        project.set_stage("imported", "重新处理", error=None)
        self.pipeline.start(project)
        return project.read_state()

    def retranscribe(
        self,
        project: Project,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if self.pipeline.is_running(project):
            raise ValueError("流水线正在运行")
        body = payload if isinstance(payload, dict) else {}
        has_override = any(
            body.get(key) is not None
            for key in ("asr_mode", "mode", "local_engine", "local_model", "diarize")
        )
        asr_meta: dict[str, Any] | None = None
        if has_override:
            cfg = self._read_asr_config()
            asr_mode = body.get("asr_mode", body.get("mode", cfg["mode"]))
            local_engine = body.get("local_engine", cfg["local_engine"])
            local_model = body.get("local_model", cfg.get("local_model"))
            diarize_val = body.get("diarize", cfg.get("diarize", True))
            if diarize_val is not None and not isinstance(diarize_val, bool):
                raise ValueError("diarize 必须是 JSON boolean")
            corrections_file = self._corrections_path()
            runner = default_asr_runner(
                env_file=self.env_store.path,
                asr_mode=str(asr_mode),
                local_engine=str(local_engine) if local_engine is not None else None,
                local_model=str(local_model) if local_model is not None else None,
                diarization=diarize_val,
                corrections_path=corrections_file if corrections_file.is_file() else None,
                api_vault_path=self.api_vault_path,
            )
            cached = CachingAsrRunner(runner, self.transcript_cache_dir)
            asr_meta = _describe_asr_runner_meta(cached)
            self._asr_dispatcher.set_project_override(project.id, cached, asr_meta)
            project.update_state(asr_config=asr_meta)

        logger.info(
            "retranscribe requested: project=%s force=true override=%s",
            project.id,
            has_override,
        )
        project.set_stage("imported", "重新转写", error=None)
        self.pipeline.start(project, force=True)
        detail = self.project_detail(project)
        if asr_meta is not None:
            detail["asr"] = {**(detail.get("asr") or {}), **asr_meta}
        return {"ok": True, **detail}

    # ---------- 编辑器 ----------
    @staticmethod
    def _transcript_sha256(project: Project, *, cut: str = "default") -> str | None:
        trusted_root = project._trusted_root()
        if project.transcript_path.is_file() and is_within_root(project.transcript_path, trusted_root):
            try:
                return file_sha256(project.transcript_path)
            except OSError:
                return None
        found = project.find_fallback_handoff(cut)
        if found is not None and is_within_root(found[1], trusted_root):
            try:
                return file_sha256(found[1])
            except OSError:
                return None
        return None

    def get_project_gates(self, project: Project, *, cut: str | None = None) -> dict[str, Any]:
        """只读汇总单机位或无 state.json 多机位项目的当前 Cut 与五阶段/四闸门待确认版本。"""
        ws_root = self.workspace.root.resolve(strict=False)
        proj_root = project.dir.resolve(strict=False)
        if not proj_root.is_relative_to(ws_root) or proj_root == ws_root:
            raise ForbiddenError("非法项目路径访问")
        try:
            return summarize_cut_gates(
                project.dir,
                cut=cut,
                trusted_root=ws_root,
                project_id=project.id,
            )
        except PermissionError as exc:
            raise ForbiddenError(str(exc)) from exc

    def project_detail(self, project: Project, *, cut: str | None = None) -> dict[str, Any]:
        state = project.read_state()
        state["transcript_ready"] = project.transcript_ready()
        state["pipeline_running"] = self.pipeline.is_running(project)
        exports_by_cut = dict(state.get("exports_by_cut") or {})
        state["exports_by_cut"] = exports_by_cut
        if cut is not None:
            if cut in exports_by_cut:
                state["export"] = copy.deepcopy(exports_by_cut[cut])
            else:
                legacy_exp = state.get("export")
                if isinstance(legacy_exp, dict) and (
                    legacy_exp.get("cut") == cut or ("cut" not in legacy_exp and cut == "default")
                ):
                    state["export"] = copy.deepcopy(legacy_exp)
                else:
                    state["export"] = None
        merged_asr: dict[str, Any] = {}
        if isinstance(state.get("asr_config"), dict):
            merged_asr.update(state["asr_config"])
        last_meta = self._asr_dispatcher.last_meta(project.id)
        if isinstance(last_meta, dict):
            merged_asr.update(last_meta)
        if isinstance(state.get("asr"), dict):
            merged_asr.update(state["asr"])
        if merged_asr:
            state["asr"] = merged_asr
        try:
            gates_overview = self.get_project_gates(project, cut=cut)
            state["active_cut"] = gates_overview["cut"]
            state["gates_overview"] = gates_overview
        except (ForbiddenError, ValueError, OSError):
            pass
        return state

    def _build_ui_rows_for_edl(
        self,
        project: Project,
        transcript,
        edl: dict[str, Any] | None,
    ) -> list[dict[str, Any]]:
        state = build_editor_state(
            transcript,
            transcript_path=str(project.transcript_path),
            source_video=self._source_str(project),
        )
        rows = state["rows"]
        segs_by_id = {seg.id: seg for seg in transcript.segments}
        for row in rows:
            seg = segs_by_id.get(row["id"])
            row["speaker_id"] = _normalize_speaker_id(seg.speaker_id if seg is not None else row.get("speaker_id"))
            row["suggested_cuts"] = (
                detect_filler_cuts(row["tokens"])
                if row.get("has_word_timestamps")
                else []
            )
        if edl:
            saved = {str(r.get("id")): r for r in (edl.get("rows") or []) if isinstance(r, dict)}
            ordered_ids = set(edl.get("order") or [])
            for row in rows:
                update = saved.get(row["id"])
                if update is not None:
                    row["checked"] = (
                        row["id"] in ordered_ids
                        if ordered_ids
                        else bool(update.get("checked", row["checked"]))
                    )
                    row["text"] = str(update.get("text", row["text"]))
                    if update.get("trim"):
                        row["trim"] = copy.deepcopy(update["trim"])
                    if update.get("nudge"):
                        row["nudge"] = copy.deepcopy(update["nudge"])
                    if "cuts" in update:
                        row["cuts"] = copy.deepcopy(update["cuts"])
                    self._sync_row_tokens_with_text(row, row["text"])
                    role = update.get("role")
                    if role in EDL_ROLES:
                        row["role"] = role
                    if isinstance(update.get("locked"), bool):
                        row["locked"] = update["locked"]
        decisions = self._koubo_decisions(project)
        for row in rows:
            decision = decisions.get(row["id"])
            if decision:
                row["ai_keep"] = decision.get("keep")
                row["ai_reason"] = decision.get("reason")
                row["ai_labels"] = decision.get("labels") or []
        self._annotate_rows_cutability(project, rows)
        return rows

    def _load_transcript_for_project(self, project: Project, *, cut: str = "default") -> tuple[Transcript, str]:
        """优先读取 transcript.json；多机位无 state.json/transcript.json 项目回退从 handoff.json 构建只读 Transcript（严守符号链接越界校验）。"""
        ws_root = self.workspace.root.resolve(strict=False)
        proj_root = project.dir.resolve(strict=False)
        if not proj_root.is_relative_to(ws_root) or proj_root == ws_root:
            raise ForbiddenError("非法项目路径访问")
        if project.transcript_path.exists():
            if not is_within_root(project.transcript_path, proj_root) or not is_within_root(project.transcript_path, ws_root):
                raise ForbiddenError("非法转写路径访问")
            if project.transcript_path.is_file():
                return load_transcript(project.transcript_path), str(project.transcript_path)
        found = project.find_fallback_handoff(cut)
        if found is not None:
            _cut_name, hpath = found
            if not is_within_root(hpath, proj_root) or not is_within_root(hpath, ws_root):
                raise ForbiddenError("非法 handoff 路径访问")
            try:
                handoff = read_json(hpath)
            except (OSError, ValueError, json.JSONDecodeError):
                handoff = {}
            if isinstance(handoff, dict):
                segs: list[TranscriptSegment] = []
                for idx, raw_seg in enumerate(handoff.get("segments") or [], start=1):
                    if not isinstance(raw_seg, dict):
                        continue
                    sid = str(raw_seg.get("id") or f"seg_{idx:04d}")
                    s_ms = max(0, int(raw_seg.get("start_ms", 0) or 0))
                    e_ms = max(s_ms + 1, int(raw_seg.get("end_ms", s_ms + 1) or (s_ms + 1)))
                    txt = str(raw_seg.get("text") or "")
                    raw_toks = raw_seg.get("tokens") if isinstance(raw_seg.get("tokens"), list) else raw_seg.get("words")
                    toks: list[TranscriptToken] = []
                    if isinstance(raw_toks, list):
                        for rt in raw_toks:
                            if not isinstance(rt, dict):
                                continue
                            w_txt = str(rt.get("text") if rt.get("text") is not None else (rt.get("word") or ""))
                            if not w_txt:
                                continue
                            if "start_ms" in rt and "end_ms" in rt:
                                ws = max(0, int(rt["start_ms"]))
                                we = max(ws + 1, int(rt["end_ms"]))
                            elif "start" in rt and "end" in rt:
                                ws = max(0, int(round(float(rt["start"]) * 1000.0)))
                                we = max(ws + 1, int(round(float(rt["end"]) * 1000.0)))
                            else:
                                continue
                            conf_val = rt.get("confidence")
                            conf = float(conf_val) if isinstance(conf_val, (int, float)) and not isinstance(conf_val, bool) else None
                            toks.append(TranscriptToken(text=w_txt, start_ms=ws, end_ms=we, confidence=conf))
                    segs.append(
                        TranscriptSegment(
                            id=sid,
                            start_ms=s_ms,
                            end_ms=e_ms,
                            text=txt,
                            tokens=toks,
                            speaker_id=str(raw_seg["speaker_id"]) if raw_seg.get("speaker_id") is not None else None,
                        )
                    )
                edited = handoff.get("edited") if isinstance(handoff.get("edited"), dict) else {}
                dur_ms = int(edited.get("duration_ms") or 0) or (max((s.end_ms for s in segs), default=0) or None)
                return (
                    Transcript(
                        segments=segs,
                        selected_segment_ids=[s.id for s in segs],
                        source_video=self._source_str(project),
                        duration_ms=dur_ms,
                    ),
                    str(hpath),
                )
        pstate = project.read_state()
        return (
            Transcript(
                segments=[],
                selected_segment_ids=[],
                source_video=self._source_str(project),
                duration_ms=pstate.get("duration_ms"),
            ),
            str(project.transcript_path),
        )

    def editor_state(self, project: Project, *, cut: str = "default") -> dict[str, Any]:
        if not project.transcript_ready():
            raise ValueError("字幕尚未就绪")
        transcript, transcript_ref = self._load_transcript_for_project(project, cut=cut)
        state = build_editor_state(
            transcript,
            transcript_path=transcript_ref,
            source_video=self._source_str(project),
        )
        segs_by_id = {seg.id: seg for seg in transcript.segments}
        for row in state["rows"]:
            seg = segs_by_id.get(row["id"])
            row["speaker_id"] = _normalize_speaker_id(seg.speaker_id if seg is not None else row.get("speaker_id"))
            row["suggested_cuts"] = (
                detect_filler_cuts(row["tokens"])
                if row.get("has_word_timestamps")
                else []
            )
        edl = self._apply_saved_selection(project, state["rows"], cut=cut)
        self._annotate_rows_cutability(project, state["rows"])
        cached_plan = self._current_clip_plan(project, cut=cut)
        return {
            "project": self.project_detail(project, cut=cut),
            "rows": state["rows"],
            "duration_ms": state.get("duration_ms"),
            "silence_gaps": silence_gaps(transcript),
            "strategies": list(STUDIO_STRATEGIES),
            "ai": self._ai_overview(project),
            "order": list(edl.get("order") or []),
            "label": edl.get("label"),
            "brief": edl.get("brief"),
            "transcript_sha256": self._transcript_sha256(project, cut=cut),
            "edl_reset": bool(edl.get("transcript_reset")),
            # 打开已有方案时直接恢复播放范围，不重做音频分析。
            "plan": cached_plan,
            # v2 首屏扩展字段（零瀑布请求，旧客户端忽略即可）
            "speakers": self.project_speakers(project)["speakers"],
            "retake_clusters": self.retake_report(project, cut=cut)["clusters"],
            "semantic_review": self.get_semantic_review(project, cut=cut),
            "qa_summary": self.get_qa_report(project, cut=cut),
            "brands": self.list_brand_presets()["brands"],
        }

    def _current_clip_plan(self, project: Project, *, cut: str) -> dict[str, Any] | None:
        plan_path = project.cut_clip_plan_path(cut)
        plan_revision = _file_revision(plan_path)
        edl_revision = _file_revision(project.cut_edl_path(cut))
        if plan_revision is None or (edl_revision is not None and plan_revision < edl_revision):
            return None
        try:
            plan = read_json(plan_path)
        except (OSError, ValueError, json.JSONDecodeError):
            return None
        if not isinstance(plan, dict):
            return None
        current_sha = self._transcript_sha256(project, cut=cut)
        plan_sha = plan.get("transcript_sha256")
        if current_sha and isinstance(plan_sha, str) and plan_sha and plan_sha != current_sha:
            return None
        return plan

    def save_plan(
        self,
        project: Project,
        payload: dict[str, Any],
        *,
        cut: str = "default",
    ) -> dict[str, Any]:
        strategy = str(payload.get("strategy") or STUDIO_STRATEGIES[0])
        if strategy not in STUDIO_STRATEGIES:
            raise ValueError(f"未知切点策略：{strategy}")
        rows = payload.get("rows") or []
        if not isinstance(rows, list):
            raise ValueError("rows 必须是数组")
        transcript = self._transcript_with_source(project, cut=cut)
        with self._planning_io_lock:
            current = project.read_edl(cut)
            edl = dict(current)
            if "label" in payload:
                label = payload.get("label")
                if label is not None and not isinstance(label, str):
                    raise ValueError("label 必须是字符串")
                if label is None:
                    edl.pop("label", None)
                else:
                    edl["label"] = label
            if "brief" in payload:
                brief = payload.get("brief")
                if brief is not None and not isinstance(brief, dict):
                    raise ValueError("brief 必须是对象")
                if brief is None:
                    edl.pop("brief", None)
                else:
                    edl["brief"] = copy.deepcopy(brief)
            if rows:
                edl["rows"] = _full_editor_rows(transcript, rows)
            elif not isinstance(edl.get("rows"), list):
                raise ValueError("rows 必须是数组")
            groups = payload.get("groups")
            if "order" in payload:
                order = payload.get("order")
                if not isinstance(order, list):
                    raise ValueError("order 必须是数组")
                edl["order"] = [str(segment_id) for segment_id in order]
            elif groups is not None:
                edl["order"] = _order_from_groups(groups)
            elif "order" not in edl:
                edl["order"] = []
            if edl["order"]:
                selected = set(edl["order"])
                for row in edl["rows"]:
                    if isinstance(row, dict):
                        row["checked"] = str(row.get("id")) in selected

            cutability_stats = self._annotate_rows_cutability(
                project,
                edl["rows"],
                transcript=transcript,
            )

            # 可选 v2 参数：pacing.speed & gap_compact
            speed = 1.0
            pacing_in = payload.get("pacing")
            if pacing_in is not None:
                if not isinstance(pacing_in, dict):
                    raise ValueError("pacing 必须是对象")
                speed = validate_speed(pacing_in.get("speed", 1.0))
                edl["pacing"] = {"speed": round(speed, 4)}
            elif isinstance(edl.get("pacing"), dict) and edl["pacing"].get("speed") is not None:
                speed = validate_speed(edl["pacing"]["speed"])

            gap_compact_in = payload.get("gap_compact")
            gap_compact_cfg: dict[str, Any] | None = None
            if gap_compact_in is not None:
                if not isinstance(gap_compact_in, dict):
                    raise ValueError("gap_compact 必须是对象")
                enabled = bool(gap_compact_in.get("enabled", True))
                gap_compact_cfg = {
                    "enabled": enabled,
                    "max_inter_gap_ms": int(gap_compact_in.get("max_inter_gap_ms", 280)),
                    "max_intra_gap_ms": int(gap_compact_in.get("max_intra_gap_ms", 180)),
                }
                edl["gap_compact"] = dict(gap_compact_cfg)
            elif isinstance(edl.get("gap_compact"), dict) and edl["gap_compact"].get("enabled"):
                gap_compact_cfg = dict(edl["gap_compact"])

            clip_plan_path = project.cut_clip_plan_path(cut)
            srt_path = project.cut_dir(cut) / "edited_preview.srt"
            # 页面重开会提交同一份 EDL；产物完整时直接复用，不触发大音频重算。
            if (
                groups is None
                and pacing_in is None
                and gap_compact_in is None
                and edl == current
                and clip_plan_path.is_file()
                and srt_path.is_file()
            ):
                cached_plan = self._current_clip_plan(project, cut=cut)
                if cached_plan is not None and cached_plan.get("strategy") == strategy:
                    logger.info("plan cache hit: project=%s cut=%s strategy=%s", project.id, cut, strategy)
                    return {
                        "ok": True,
                        "cached": True,
                        "plan": cached_plan,
                        "rows": copy.deepcopy(edl["rows"]),
                        "cutability": cutability_stats,
                        "paths": {"clip_plan": str(clip_plan_path), "subtitle": str(srt_path)},
                    }

            if groups and "order" not in payload:
                edited = apply_editor_rows(transcript, edl["rows"])
                plan = build_ordered_plan(
                    edited,
                    groups,
                    strategy=strategy,
                    frames=self._frames(project, strategy),
                    vad=self._vad(project, strategy),
                )
            else:
                edited, plan = build_plan_from_selection(
                    transcript,
                    edl,
                    strategy=strategy,
                    frames=self._frames(project, strategy),
                    vad=self._vad(project, strategy),
                )
            plan["reordered"] = bool(edl.get("order"))
            # groups 只是旧请求载荷的兼容输入；EDL 与持久化计划都只保留 order。
            plan.pop("groups", None)
            apply_manual_nudges(plan, _nudges_from_rows(rows))

            if gap_compact_cfg and gap_compact_cfg.get("enabled"):
                frames_10ms: list[AudioFrame] = []
                if project.analysis_wav_path.is_file():
                    frames_10ms = self._frames_for(project)
                if frames_10ms:
                    plan, gap_stats = compact_plan_gaps(
                        plan,
                        frames_10ms,
                        config=GapCompactConfig(
                            max_inter_gap_ms=int(gap_compact_cfg["max_inter_gap_ms"]),
                            max_intra_gap_ms=int(gap_compact_cfg["max_intra_gap_ms"]),
                            compact_intra_sentence=True,
                        ),
                        transcript=edited,
                    )
                    plan["gap_compact"] = gap_stats

            timeline = project_output_timeline(edited, plan, speed=speed)
            plan["cuts"] = _format_studio_cuts(timeline["cuts"])
            plan["pacing"] = {
                "speed": round(speed, 4),
                "pre_speed_duration_ms": int(timeline["unpaced_duration_ms"]),
                "final_duration_ms": int(timeline["duration_ms"]),
            }

            current_sha = self._transcript_sha256(project)
            edl.pop("transcript_reset", None)
            edl.pop("reset_reason", None)
            if current_sha:
                edl["transcript_sha256"] = current_sha
                plan["transcript_sha256"] = current_sha
            project.write_edl(cut, edl)
            write_json(clip_plan_path, plan)
            if abs(speed - 1.0) > 1e-6:
                write_retimed_srt(edited, plan, srt_path, speed=speed)
            else:
                write_srt(edited, plan, srt_path)
        return {
            "ok": True,
            "plan": plan,
            "rows": copy.deepcopy(edl["rows"]),
            "cutability": cutability_stats,
            "paths": {"clip_plan": str(clip_plan_path), "subtitle": str(srt_path)},
        }

    def list_cuts(self, project: Project) -> dict[str, Any]:
        return {"cuts": project.list_cuts()}

    def create_cut(self, project: Project, payload: dict[str, Any]) -> dict[str, Any]:
        name = str(payload.get("name") or "")
        label = payload.get("label")
        if label is not None and not isinstance(label, str):
            raise ValueError("label 必须是字符串")
        source = str(payload.get("from") or "blank")
        transcript = self._transcript_with_source(project)
        if source == "blank":
            edl = {"rows": _editor_rows_from_transcript(transcript), "order": []}
        elif source.startswith("copy:"):
            edl = copy.deepcopy(project.read_edl(source.removeprefix("copy:")))
        elif source.startswith("topic:"):
            topic_id = source.removeprefix("topic:")
            topic = self._topic_slicing_topic(project, topic_id)
            best_clip = topic.get("best_clip") if isinstance(topic, dict) else None
            segment_ids = best_clip.get("segment_ids") if isinstance(best_clip, dict) else None
            if not isinstance(segment_ids, list):
                raise ValueError(f"主题 {topic_id} 缺少可用 best_clip")
            selected = {str(segment_id) for segment_id in segment_ids}
            edl = {
                "rows": [
                    {"id": segment.id, "checked": segment.id in selected, "text": segment.text}
                    for segment in transcript.segments
                ],
                "order": [],
            }
        else:
            raise ValueError("from 必须是 blank、copy:<cut> 或 topic:<topic_id>")
        current_sha = self._transcript_sha256(project)
        if current_sha and "transcript_sha256" not in edl:
            edl["transcript_sha256"] = current_sha
        return project.create_cut(name, label, edl)

    def create_cut_from_script(
        self,
        project: Project,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        name = str(payload.get("name") or "")
        label = payload.get("label")
        script = payload.get("script")
        ai = payload.get("ai", False)
        if label is not None and not isinstance(label, str):
            raise ValueError("label 必须是字符串")
        if not isinstance(script, str) or not script.strip():
            raise ValueError("script 必须是非空字符串")
        if not isinstance(ai, bool):
            raise ValueError("ai 必须是 JSON boolean")
        if project.cut_dir(name).exists():
            raise ConflictError(f"Cut 已存在：{name}")
        if ai and not self.quality_llm.available():
            raise ValueError("缺少 LLM API Key，无法运行文稿对齐 AI 裁决")

        transcript = self._transcript_with_source(project)
        result = compose(
            transcript.segments,
            script,
            chat_json_fn=self.quality_llm.chat_json if ai else None,
            assemble_prompt_fn=(
                lambda: self.prompt_store.assemble("compose_align")
                if ai
                else None
            ),
        )
        try:
            composed_edl = dict(result["edl"])
            current_sha = self._transcript_sha256(project)
            if current_sha:
                composed_edl["transcript_sha256"] = current_sha
            cut = project.create_cut(name, label, composed_edl)
        except ValueError as exc:
            if str(exc).startswith("Cut 已存在："):
                raise ConflictError(str(exc)) from exc
            raise
        report_path = project.cut_compose_report_path(name)
        write_json(report_path, result["report"])
        logger.info(
            "compose cut created: project=%s cut=%s stats=%s",
            project.id,
            name,
            result["report"]["stats"],
        )
        return {"ok": True, "cut": cut, "report": result["report"]}

    def compose_report(self, project: Project, name: str) -> dict[str, Any]:
        project.read_edl(name)
        report_path = project.cut_compose_report_path(name)
        if not report_path.is_file():
            raise ValueError(f"Cut 没有文稿对齐报告：{name}")
        report = read_json(report_path)
        if not isinstance(report, dict):
            raise ValueError("文稿对齐报告必须是 JSON 对象")
        return report

    def delete_cut(self, project: Project, name: str) -> dict[str, Any]:
        project.delete_cut(name)
        return {"ok": True}

    # ---------- V2 内容规划 ----------
    def plan_intents(self) -> dict[str, Any]:
        return {
            "intents": copy.deepcopy(list(INTENT_PRESETS)),
            "presets": copy.deepcopy(list(CUT_SCHEME_PRESETS)),
        }

    def _create_instant_preset_cut(
        self,
        project: Project,
        preset: dict[str, Any],
        request: dict[str, Any],
    ) -> dict[str, Any]:
        """秒出方案（raw_polish / full_clean）：纯本地同步生成 Cut，不依赖 LLM Key。"""
        transcript = self._transcript_with_source(project)
        if not transcript.segments:
            raise ValueError("字幕没有可用于出方案的句子")
        mode = str(preset.get("mode") or "")
        preset_key = str(preset["key"])
        base_name = preset_key.replace("_", "-")
        rows: list[dict[str, Any]] = []
        total_cuts = 0
        prev_text: str | None = None

        for seg in transcript.segments:
            row: dict[str, Any] = {
                "id": seg.id,
                "checked": True,
                "text": seg.text,
            }
            if mode == "instant_clean" and seg.valid_tokens:
                tok_dicts = [
                    {"text": tok.text, "start_ms": tok.start_ms, "end_ms": tok.end_ms}
                    for tok in seg.valid_tokens
                ]
                detected = detect_filler_cuts(tok_dicts, prev_segment_text=prev_text)
                if detected:
                    resolved = _resolve_post_cut_duplicates(tok_dicts, detected)
                    safe_spans: list[dict[str, Any]] = []
                    for sp in resolved:
                        try:
                            st = int(sp["start_token"])
                            en = int(sp["end_token"])
                        except (KeyError, TypeError, ValueError):
                            continue
                        if st > en:
                            st, en = en, st
                        if st < 0 or en >= len(tok_dicts):
                            continue
                        if st == 0 and en == len(tok_dicts) - 1:
                            continue
                        safe_spans.append(
                            {
                                "start_token": st,
                                "end_token": en,
                                "kind": str(sp.get("kind") or "filler"),
                                "text": join_tokens(tok_dicts[st : en + 1]),
                            }
                        )
                    if safe_spans:
                        row["cuts"] = safe_spans
                        total_cuts += len(safe_spans)
            rows.append(row)
            prev_text = seg.text

        cutability_stats = {"audio_cut": 0, "subtitle_only": 0, "forced": 0}
        if mode == "instant_clean" and total_cuts > 0:
            cutability_stats = self._annotate_rows_cutability(
                project,
                rows,
                transcript=transcript,
            )

        current_sha = self._transcript_sha256(project)
        with self._planning_io_lock:
            existing_cuts = project.list_cuts()
            existing_names = [item["name"] for item in existing_cuts]
            existing_labels = [item.get("label") for item in existing_cuts]
            cut_name = next_cut_name(base_name, existing_names)
            label = next_cut_label(str(preset["short_label"]), existing_labels)
            edl: dict[str, Any] = {
                "label": label,
                "rows": rows,
                "order": [],
                "brief": {
                    "claim": label,
                    "preset_key": preset_key,
                    "intent": list(request["intent"]),
                    "intent_extra": request["intent_extra"],
                    "title_suggestions": [],
                },
                "source": f"preset_{mode}",
            }
            if current_sha:
                edl["transcript_sha256"] = current_sha
            project.create_cut(cut_name, label, edl)

        project.update_state(
            plan_ai={
                "status": "done",
                "instant": True,
                "preset_key": preset_key,
                "stage": "select",
                "detail": f"已秒出方案「{label}」",
                "topics_total": 1,
                "topics_done": 1,
                "cuts": [cut_name],
                "warnings": [],
                "error": None,
                "completed_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            }
        )
        logger.info(
            "instant preset plan done: project=%s preset=%s cut=%s label=%s filler_cuts=%s",
            project.id,
            preset_key,
            cut_name,
            label,
            total_cuts,
        )
        return {
            "ok": True,
            "status": "done",
            "instant": True,
            "cut": cut_name,
            "cuts": [cut_name],
            "label": label,
            "preset_key": preset_key,
            "filler_cuts_count": total_cuts,
            "cutability": cutability_stats,
        }

    def start_plan_generation(
        self,
        project: Project,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        if not project.transcript_ready():
            raise ValueError("字幕尚未就绪")
        request = validate_plan_request(payload)
        preset = get_cut_scheme_preset(request.get("preset_key"))
        if preset is not None and preset.get("mode") in {"instant_raw", "instant_clean"}:
            return self._create_instant_preset_cut(project, preset, request)
        if not self.quality_llm.available():
            raise ValueError("缺少 LLM API Key，无法生成剪辑方案")
        initial_stage = "topics" if request["split_topics"] else "quotes"
        initial_total = 0 if request["split_topics"] else 1
        initial_detail = (
            "正在划分大主题…"
            if request["split_topics"]
            else "正在给整片挑金句…"
        )

        def _progress(update: dict[str, Any]) -> None:
            current = dict(project.read_state().get("plan_ai") or {})
            current.update(update)
            current["status"] = "running"
            current["cuts"] = []
            current["error"] = None
            project.update_state(plan_ai=current)

        def _create_cut(
            name: str,
            label: str,
            edl: dict[str, Any],
        ) -> dict[str, Any]:
            with self._planning_io_lock:
                try:
                    return project.create_cut(name, label, edl)
                except ValueError as exc:
                    if str(exc).startswith("Cut 已存在："):
                        raise CutNameConflict(str(exc)) from exc
                    raise

        def _list_cut_names() -> list[str]:
            with self._planning_io_lock:
                return [item["name"] for item in project.list_cuts()]

        def _list_cut_labels() -> list[str | None]:
            with self._planning_io_lock:
                return [item.get("label") for item in project.list_cuts()]

        def _write_content_map(document: dict[str, Any]) -> None:
            with self._planning_io_lock:
                project.write_content_map(document)

        def _write_quotes(document: dict[str, Any]) -> None:
            with self._planning_io_lock:
                project.write_quote_candidates(document)

        def _run() -> None:
            try:
                transcript = load_transcript(project.transcript_path)
                result = generate_plans(
                    transcript.segments,
                    **request,
                    chat_json_fn=self.quality_llm.chat_json,
                    assemble_prompt_fn=self.prompt_store.assemble,
                    list_cut_names_fn=_list_cut_names,
                    list_cut_labels_fn=_list_cut_labels,
                    create_cut_fn=_create_cut,
                    write_content_map_fn=_write_content_map,
                    write_quote_candidates_fn=_write_quotes,
                    progress_fn=_progress,
                    model=self._planning_model(),
                )
                current = dict(project.read_state().get("plan_ai") or {})
                project.update_state(
                    plan_ai={
                        **current,
                        "status": "done",
                        "stage": "select",
                        "detail": f"已生成 {len(result['cuts'])} 个剪辑方案",
                        "topics_done": current.get("topics_total", 0),
                        "cuts": list(result["cuts"]),
                        "warnings": [
                            _redact_known_secrets(str(item))
                            for item in result["warnings"]
                        ],
                        "error": None,
                        "completed_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    }
                )
                logger.info(
                    "plan AI done: project=%s cuts=%s",
                    project.id,
                    len(result["cuts"]),
                )
            except Exception as exc:  # noqa: BLE001 - 后台异常必须落到项目状态。
                current = dict(project.read_state().get("plan_ai") or {})
                warnings = (
                    exc.warnings
                    if isinstance(exc, PlanPipelineError)
                    else current.get("warnings") or []
                )
                project.update_state(
                    plan_ai={
                        **current,
                        "status": "error",
                        "detail": "剪辑方案生成失败",
                        "cuts": [],
                        "warnings": [
                            _redact_known_secrets(str(item))
                            for item in warnings
                        ],
                        "error": _redact_known_secrets(str(exc)),
                    }
                )
                logger.error(
                    "plan AI failed: project=%s error_type=%s",
                    project.id,
                    type(exc).__name__,
                )

        thread = threading.Thread(
            target=_run,
            daemon=True,
            name=f"plan-ai-{project.id}",
        )
        with self._lock:
            existing = self._plan_threads.get(project.id)
            if existing and existing.is_alive():
                raise ConflictError("该项目的剪辑方案生成任务已在运行")
            self._plan_threads[project.id] = thread
            project.update_state(
                plan_ai={
                    "status": "running",
                    "stage": initial_stage,
                    "detail": initial_detail,
                    "topics_total": initial_total,
                    "topics_done": 0,
                    "cuts": [],
                    "error": None,
                    "started_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                }
            )
            try:
                thread.start()
            except Exception:
                self._plan_threads.pop(project.id, None)
                raise
        return {"ok": True, "status": "running"}

    def get_content_map(self, project: Project) -> dict[str, Any]:
        payload = project.read_content_map()
        if not payload:
            raise NotFoundError("content_map 不存在")
        return payload

    def save_content_map(
        self,
        project: Project,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        if not project.transcript_ready():
            raise ValueError("字幕尚未就绪")
        transcript = load_transcript(project.transcript_path)
        validated = validate_content_map(
            payload,
            transcript.segments,
            source="human",
        )
        with self._planning_io_lock:
            project.write_content_map(validated)
        logger.info(
            "content map saved: project=%s topics=%s source=human",
            project.id,
            len(validated["topics"]),
        )
        return validated

    def start_content_map_analysis(self, project: Project) -> dict[str, Any]:
        if not project.transcript_ready():
            raise ValueError("字幕尚未就绪")
        if not self.quality_llm.available():
            raise ValueError("缺少 LLM API Key，无法分析内容地图")
        started_revision = _file_revision(project.content_map_path)

        def _run() -> None:
            try:
                transcript = load_transcript(project.transcript_path)
                result = analyze_content_map(
                    transcript.segments,
                    chat_json_fn=self.quality_llm.chat_json,
                    assemble_prompt_fn=lambda: self.prompt_store.assemble(
                        "content_map"
                    ),
                    model=self._planning_model(),
                )
                warning: str | None = None
                with self._planning_io_lock:
                    if _file_revision(project.content_map_path) != started_revision:
                        warning = "分析期间内容地图已被人工修改，本次 AI 结果未覆盖人工稿"
                    else:
                        project.write_content_map(result)
                done: dict[str, Any] = {
                    "status": "done",
                    "completed_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                }
                if warning is not None:
                    done["warning"] = warning
                else:
                    done["warnings"] = list(result["meta"]["warnings"])
                project.update_state(content_map_ai=done)
                logger.info(
                    "content map AI done: project=%s topics=%s saved=%s",
                    project.id,
                    len(result["topics"]),
                    warning is None,
                )
            except Exception as exc:  # noqa: BLE001 - 后台异常必须落到项目状态。
                logger.error(
                    "content map AI failed: project=%s error_type=%s",
                    project.id,
                    type(exc).__name__,
                )
                project.update_state(
                    content_map_ai={
                        "status": "error",
                        "error": _redact_known_secrets(str(exc)),
                    }
                )

        thread = threading.Thread(
            target=_run,
            daemon=True,
            name=f"content-map-ai-{project.id}",
        )
        with self._lock:
            existing = self._content_map_threads.get(project.id)
            if existing and existing.is_alive():
                raise ConflictError("该项目的内容地图分析任务已在运行")
            self._content_map_threads[project.id] = thread
            project.update_state(
                content_map_ai={
                    "status": "running",
                    "started_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                }
            )
            try:
                thread.start()
            except Exception:
                self._content_map_threads.pop(project.id, None)
                raise
        return {"ok": True, "status": "running"}

    def create_cut_from_content_topic(
        self,
        project: Project,
        topic_id: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        content_map = self.get_content_map(project)
        topic = next(
            (
                item
                for item in content_map.get("topics") or []
                if isinstance(item, dict)
                and str(item.get("id") or "") == topic_id
            ),
            None,
        )
        if topic is None:
            raise NotFoundError(f"content_map 中不存在 topic：{topic_id}")
        if topic.get("status") != "confirmed":
            raise ValueError(f"topic {topic_id} 尚未 confirmed")
        name = payload.get("name", f"topic-{topic_id}")
        if not isinstance(name, str):
            raise ValueError("name 必须是字符串")
        label = payload.get("label")
        if label is not None and not isinstance(label, str):
            raise ValueError("label 必须是字符串")
        selected = {str(item) for item in topic.get("segment_ids") or []}
        transcript = load_transcript(project.transcript_path)
        edl = {
            "brief": {"claim": str(topic.get("name") or "")},
            "order": [],
            "rows": [
                {
                    "id": segment.id,
                    "checked": segment.id in selected,
                    "text": segment.text,
                }
                for segment in transcript.segments
            ],
        }
        try:
            with self._planning_io_lock:
                return project.create_cut(name, label, edl)
        except ValueError as exc:
            if str(exc).startswith("Cut 已存在："):
                raise ConflictError(str(exc)) from exc
            raise

    def get_quote_candidates(self, project: Project) -> dict[str, Any]:
        payload = project.read_quote_candidates()
        if not payload:
            raise NotFoundError("quote_candidates 不存在")
        return payload

    def start_quote_analysis(
        self,
        project: Project,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        topic_id = payload.get("topic_id")
        if topic_id is not None and not isinstance(topic_id, str):
            raise ValueError("topic_id 必须是字符串")
        with self._planning_io_lock:
            content_map = project.read_content_map()
            if not content_map:
                raise ValueError("content_map 不存在，无法分析金句")
            started_content_map_revision = _file_revision(
                project.content_map_path
            )
            started_revision = _file_revision(project.quote_candidates_path)
        confirmed = [
            item
            for item in content_map.get("topics") or []
            if isinstance(item, dict)
            and item.get("status") == "confirmed"
            and (
                topic_id is None
                or str(item.get("id") or "") == topic_id
            )
        ]
        if not confirmed:
            raise ValueError("content_map 中没有可分析的 confirmed topic")
        if not project.transcript_ready():
            raise ValueError("字幕尚未就绪")
        if not self.quality_llm.available():
            raise ValueError("缺少 LLM API Key，无法分析金句候选")

        def _run() -> None:
            try:
                transcript = load_transcript(project.transcript_path)
                result = analyze_quote_candidates(
                    content_map,
                    transcript.segments,
                    chat_json_fn=self.quality_llm.chat_json,
                    assemble_prompt_fn=lambda: self.prompt_store.assemble(
                        "quote_candidates"
                    ),
                    topic_id=topic_id,
                    model=self._planning_model(),
                )
                warning: str | None = None
                with self._planning_io_lock:
                    if (
                        _file_revision(project.content_map_path)
                        != started_content_map_revision
                    ):
                        warning = "分析期间内容地图已被修改，本次 AI 结果未写入"
                    elif (
                        _file_revision(project.quote_candidates_path)
                        != started_revision
                    ):
                        warning = "分析期间金句候选已被修改，本次 AI 结果未覆盖现稿"
                    else:
                        if topic_id is not None:
                            previous = project.read_quote_candidates()
                            result = merge_topic_candidates(
                                previous,
                                result,
                                topic_id,
                            )
                        project.write_quote_candidates(result)
                done: dict[str, Any] = {
                    "status": "done",
                    "completed_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                }
                if warning is not None:
                    done["warning"] = warning
                else:
                    done["warnings"] = list(result["meta"]["warnings"])
                project.update_state(quotes_ai=done)
                logger.info(
                    "quotes AI done: project=%s candidates=%s saved=%s",
                    project.id,
                    len(result["candidates"]),
                    warning is None,
                )
            except Exception as exc:  # noqa: BLE001 - 后台异常必须落到项目状态。
                logger.error(
                    "quotes AI failed: project=%s error_type=%s",
                    project.id,
                    type(exc).__name__,
                )
                project.update_state(
                    quotes_ai={
                        "status": "error",
                        "error": _redact_known_secrets(str(exc)),
                    }
                )

        thread = threading.Thread(
            target=_run,
            daemon=True,
            name=f"quotes-ai-{project.id}",
        )
        with self._lock:
            existing = self._quotes_threads.get(project.id)
            if existing and existing.is_alive():
                raise ConflictError("该项目的金句分析任务已在运行")
            self._quotes_threads[project.id] = thread
            project.update_state(
                quotes_ai={
                    "status": "running",
                    "started_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                }
            )
            try:
                thread.start()
            except Exception:
                self._quotes_threads.pop(project.id, None)
                raise
        return {"ok": True, "status": "running"}

    def accept_quote_candidate(
        self,
        project: Project,
        candidate_id: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        cut = payload.get("cut")
        if not isinstance(cut, str) or not cut:
            raise ValueError("cut 必须是非空字符串")
        promote = payload.get("promote", False)
        if not isinstance(promote, bool):
            raise ValueError("promote 必须是 JSON boolean")
        with self._planning_io_lock:
            document = self.get_quote_candidates(project)
            candidate = next(
                (
                    item
                    for item in document.get("candidates") or []
                    if isinstance(item, dict)
                    and str(item.get("id") or "") == candidate_id
                ),
                None,
            )
            if candidate is None:
                raise NotFoundError(f"金句候选不存在：{candidate_id}")
            try:
                edl = project.read_edl(cut)
            except ValueError as exc:
                if str(exc).startswith("Cut 不存在："):
                    raise NotFoundError(str(exc)) from exc
                raise
            if not edl:
                raise NotFoundError(f"Cut 没有 EDL：{cut}")
            updated_edl = accept_quote(edl, candidate, promote=promote)
            updated_document = update_candidate_status(
                document,
                candidate_id,
                "accepted",
            )
            project.write_edl(cut, updated_edl)
            project.write_quote_candidates(updated_document)
        selected = {
            str(item)
            for item in updated_edl.get("order") or []
        } or {
            str(row.get("id"))
            for row in updated_edl.get("rows") or []
            if isinstance(row, dict) and bool(row.get("checked"))
        }
        quote_count = sum(
            1
            for row in updated_edl.get("rows") or []
            if isinstance(row, dict)
            and str(row.get("id") or "") in selected
            and row.get("role") == "quote"
        )
        accepted = next(
            item
            for item in updated_document["candidates"]
            if str(item.get("id") or "") == candidate_id
        )
        return {
            "ok": True,
            "candidate": accepted,
            "edl": {
                "cut": cut,
                "selected_count": len(selected),
                "quote_count": quote_count,
                "order": list(updated_edl.get("order") or []),
            },
        }

    def reject_quote_candidate(
        self,
        project: Project,
        candidate_id: str,
    ) -> dict[str, Any]:
        with self._planning_io_lock:
            document = self.get_quote_candidates(project)
            try:
                updated = update_candidate_status(
                    document,
                    candidate_id,
                    "rejected",
                )
            except KeyError as exc:
                raise NotFoundError(
                    f"金句候选不存在：{candidate_id}"
                ) from exc
            project.write_quote_candidates(updated)
        candidate = next(
            item
            for item in updated["candidates"]
            if str(item.get("id") or "") == candidate_id
        )
        return {"ok": True, "candidate": candidate}

    def duration_budget(
        self,
        project: Project,
        *,
        cut: str = "default",
    ) -> dict[str, Any]:
        edl = self._read_edl_or_404(project, cut)
        return budget_report(
            edl,
            plan_builder=self._budget_plan_builder(project),
        )

    def fit_duration_budget(
        self,
        project: Project,
        payload: dict[str, Any],
        *,
        cut: str = "default",
    ) -> dict[str, Any]:
        edl = self._read_edl_or_404(project, cut)
        return fit_budget(
            edl,
            strategy=str(payload.get("strategy") or ""),
            plan_builder=self._budget_plan_builder(project),
        )

    def save_brief(
        self,
        project: Project,
        payload: dict[str, Any],
        *,
        cut: str = "default",
    ) -> dict[str, Any]:
        with self._planning_io_lock:
            edl = self._read_edl_or_404(project, cut)
            edl["brief"] = update_brief(edl.get("brief"), payload)
            project.write_edl(cut, edl)
        return {"ok": True, "brief": edl["brief"]}

    def export_checklist(
        self,
        project: Project,
        *,
        cut: str = "default",
    ) -> dict[str, Any]:
        edl = self._read_edl_or_404(project, cut)
        transcript = load_transcript(project.transcript_path)
        content_map = project.read_content_map() or None
        budget = budget_report(
            edl,
            plan_builder=self._budget_plan_builder(project),
        )
        return build_export_checklist(
            edl,
            transcript_segments=transcript.segments,
            content_map=content_map,
            budget=budget,
        )

    @staticmethod
    def _read_edl_or_404(project: Project, cut: str) -> dict[str, Any]:
        try:
            edl = project.read_edl(cut)
        except ValueError as exc:
            if str(exc).startswith("Cut 不存在："):
                raise NotFoundError(str(exc)) from exc
            raise
        if not edl:
            raise NotFoundError(f"Cut 没有 EDL：{cut}")
        return edl

    def _planning_model(self) -> str:
        config = getattr(self.quality_llm, "config", None)
        return str(getattr(config, "model", "") or "")

    def _budget_plan_builder(self, project: Project):
        transcript = self._transcript_with_source(project)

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
            apply_manual_nudges(plan, _nudges_from_rows(rows))
            return plan

        return build

    # ---------- 字幕质量 ----------
    def corrections_preview(self, project: Project, *, cut: str = "default") -> dict[str, Any]:
        rows, _ = self._correction_rows(project, cut=cut)
        items = preview_corrections(rows, CorrectionSet.load(self._corrections_path()))
        return {"items": items, "total": sum(item["count"] for item in items)}

    def apply_dictionary_corrections(self, project: Project, *, cut: str = "default") -> dict[str, Any]:
        rows, selection = self._correction_rows(project, cut=cut)
        correction_set = CorrectionSet.load(self._corrections_path())
        items = preview_corrections(rows, correction_set)
        new_rows, changeset = apply_corrections(rows, correction_set)
        selection["rows"] = new_rows
        project.write_edl(cut, selection)
        save_changeset(project.dir, changeset)
        applied = sum(item["count"] for item in items)
        logger.info(
            "corrections applied: project=%s changeset=%s replacements=%s",
            project.id,
            changeset["change_id"],
            applied,
        )
        return {
            "ok": True,
            "changeset_id": changeset["change_id"],
            "applied": applied,
            "rows": new_rows,
        }

    def undo_dictionary_changeset(
        self,
        project: Project,
        change_id: str,
        *,
        cut: str = "default",
    ) -> dict[str, Any]:
        selection = project.read_edl(cut)
        if not selection:
            raise ValueError("尚未保存编辑状态，无法撤销")
        rows = selection.get("rows")
        if not isinstance(rows, list):
            raise ValueError("EDL 的 rows 必须是数组")
        restored_rows, report = undo_changeset(
            rows,
            load_changeset(project.dir, change_id),
        )
        selection["rows"] = restored_rows
        project.write_edl(cut, selection)
        logger.info(
            "corrections undone: project=%s changeset=%s reverted=%s skipped=%s",
            project.id,
            change_id,
            report["reverted"],
            len(report["skipped"]),
        )
        return {"ok": True, **report, "rows": restored_rows}

    def quality_report(self, project: Project, *, cut: str = "default") -> dict[str, Any]:
        project.read_edl(cut)
        with self._quality_io_lock:
            return load_report(project.dir)

    def analyze_quality(
        self,
        project: Project,
        payload: dict[str, Any],
        *,
        cut: str = "default",
    ) -> dict[str, Any]:
        run_ai = payload.get("ai", False)
        if not isinstance(run_ai, bool):
            raise ValueError("ai 必须是 JSON boolean")
        rows = self._quality_rows(project, cut=cut)
        issues = scan_confidence(rows)
        reference = self._reference_path(project)
        if reference is not None:
            cues = parse_reference(reference.read_text(encoding="utf-8-sig"))
            issues.extend(align_reference(rows, cues))
        with self._quality_io_lock:
            report = merge_report(load_report(project.dir), issues)
            if reference is not None:
                report["meta"]["reference_file"] = reference.name
            save_report(project.dir, report)
        logger.info(
            "quality analyzed: project=%s issues=%s reference=%s ai=%s",
            project.id,
            len(report["issues"]),
            reference.name if reference is not None else None,
            run_ai,
        )
        if run_ai:
            self._start_quality_ai(project, cut=cut)
        return report

    def update_quality_issue(
        self,
        project: Project,
        issue_id: str,
        payload: dict[str, Any],
        *,
        cut: str = "default",
    ) -> dict[str, Any]:
        project.read_edl(cut)
        status = payload.get("status")
        if status not in {"resolved", "ignored"}:
            raise ValueError("status 只能是 resolved 或 ignored")
        with self._quality_io_lock:
            report = load_report(project.dir)
            for issue in report.get("issues") or []:
                if str(issue.get("id") or "") != issue_id:
                    continue
                issue["status"] = status
                save_report(project.dir, report)
                return report
        raise KeyError(issue_id)

    def reference_info(self, project: Project, *, cut: str = "default") -> dict[str, Any]:
        project.read_edl(cut)
        path = self._reference_path(project)
        return {
            "exists": path is not None,
            "filename": path.name if path is not None else None,
        }

    def save_reference_path(
        self,
        project: Project,
        raw_path: Any,
        *,
        cut: str = "default",
    ) -> dict[str, Any]:
        project.read_edl(cut)
        source = Path(str(raw_path or "")).expanduser().resolve()
        if not source.is_file():
            raise ValueError(f"参考字幕不存在：{source}")
        target = self._reference_target(project, source.name)
        shutil.copyfile(source, target)
        logger.info("reference imported: project=%s filename=%s", project.id, target.name)
        return {"ok": True, "path": str(target), **self.reference_info(project, cut=cut)}

    def save_reference_upload(
        self,
        project: Project,
        filename: str,
        body_stream,
        content_length: int,
        *,
        cut: str = "default",
    ) -> dict[str, Any]:
        project.read_edl(cut)
        target = self._reference_target(project, filename)
        if content_length <= 0:
            raise ValueError("上传内容为空")
        temporary = target.with_name(f".{target.name}.{time.time_ns()}.tmp")
        remaining = content_length
        try:
            with temporary.open("wb") as file_obj:
                while remaining > 0:
                    chunk = body_stream.read(min(1024 * 1024, remaining))
                    if not chunk:
                        raise ValueError("上传中断")
                    file_obj.write(chunk)
                    remaining -= len(chunk)
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
        logger.info("reference uploaded: project=%s filename=%s", project.id, target.name)
        return {"ok": True, "path": str(target), **self.reference_info(project, cut=cut)}

    def _start_quality_ai(self, project: Project, *, cut: str = "default") -> None:
        if not self.quality_llm.available():
            raise ValueError("缺少 LLM API Key，无法运行 AI 复核")

        def _run() -> None:
            try:
                rows = self._quality_rows(project, cut=cut)
                with self._quality_io_lock:
                    report = load_report(project.dir)
                correction_set = CorrectionSet.load(self._corrections_path())
                corrections_rights = [
                    str(pair["right"])
                    for pair in correction_set.pairs
                    if pair.get("right")
                ]
                findings, changeset, new_issues = review_quality(
                    rows,
                    report["issues"],
                    chat_json_fn=self.quality_llm.chat_json,
                    assemble_prompt_fn=lambda: self.prompt_store.assemble(
                        "quality_review"
                    ),
                    known_terms=self._known_quality_terms(),
                    corrections_rights=corrections_rights,
                )
                changeset_path: Path | None = None
                applied_segment_ids: set[str] = set()
                if changeset is not None and changeset.get("changes"):
                    with self._quality_io_lock:
                        selection_rows, selection = self._correction_rows(project, cut=cut)
                        pending_changes = {
                            str(change.get("segment_id") or ""): change
                            for change in changeset["changes"]
                        }
                        updated_rows = copy.deepcopy(selection_rows)
                        for row in updated_rows:
                            segment_id = str(
                                row.get("id", row.get("segment_id", ""))
                            )
                            change = pending_changes.get(segment_id)
                            if (
                                change is None
                                or row.get("text") != change.get("old")
                            ):
                                continue
                            row["text"] = str(change.get("new") or "")
                            applied_segment_ids.add(segment_id)
                        applied_changes = [
                            change
                            for change in changeset["changes"]
                            if str(change.get("segment_id") or "")
                            in applied_segment_ids
                        ]
                        if applied_changes:
                            applied_count = sum(
                                1
                                for finding in findings
                                if finding.get("verdict") == "auto_fix"
                                and str(finding.get("segment_id") or "")
                                in applied_segment_ids
                            )
                            changeset["changes"] = applied_changes
                            changeset["label"] = (
                                f"AI 自动纠错 {applied_count} 处"
                            )
                            selection["rows"] = updated_rows
                            project.write_edl(cut, selection)
                            changeset_path = save_changeset(
                                project.dir,
                                changeset,
                            )
                        else:
                            changeset = None

                skipped_auto_keys = {
                    (
                        str(finding.get("segment_id") or ""),
                        str(finding.get("span_text") or ""),
                    )
                    for finding in findings
                    if finding.get("verdict") == "auto_fix"
                    and str(finding.get("segment_id") or "")
                    not in applied_segment_ids
                }
                for issue in report["issues"]:
                    issue_key = (
                        str(issue.get("segment_id") or ""),
                        str((issue.get("span") or {}).get("text") or ""),
                    )
                    if issue_key in skipped_auto_keys:
                        issue["status"] = "open"

                reviewed_status = {
                    (
                        str(issue.get("segment_id") or ""),
                        str(issue.get("kind") or ""),
                        str((issue.get("span") or {}).get("text") or ""),
                    ): str(issue.get("status") or "open")
                    for issue in report["issues"]
                }
                ok_review_reasons = {
                    (
                        str(finding.get("segment_id") or ""),
                        "low_confidence",
                        str(finding.get("span_text") or ""),
                    ): str(finding.get("reason") or "")
                    for finding in findings
                    if finding.get("verdict") == "ok"
                }
                with self._quality_io_lock:
                    latest = load_report(project.dir)
                    for issue in latest.get("issues") or []:
                        key = (
                            str(issue.get("segment_id") or ""),
                            str(issue.get("kind") or ""),
                            str((issue.get("span") or {}).get("text") or ""),
                        )
                        if (
                            issue.get("status", "open") == "open"
                            and reviewed_status.get(key) == "resolved"
                        ):
                            issue["status"] = "resolved"
                            ok_reason = ok_review_reasons.get(key)
                            if ok_reason:
                                issue["reason"] = (
                                    f"{str(issue.get('reason') or '')}"
                                    f"；AI 复核通过：{ok_reason}"
                                )
                    refreshed = merge_report(
                        latest,
                        [*latest["issues"], *new_issues],
                    )
                    refreshed["meta"]["ai_findings"] = findings
                    if changeset_path is not None and changeset is not None:
                        refreshed["meta"]["ai_changeset_id"] = changeset["change_id"]
                    save_report(project.dir, refreshed)
                done: dict[str, Any] = {
                    "status": "done",
                    "finding_count": len(findings),
                    "completed_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                }
                if changeset_path is not None and changeset is not None:
                    done["changeset_id"] = changeset["change_id"]
                project.update_state(quality_ai=done)
                logger.info(
                    "quality AI done: project=%s findings=%s auto_changeset=%s",
                    project.id,
                    len(findings),
                    done.get("changeset_id"),
                )
            except Exception as exc:  # noqa: BLE001 - 后台任务异常落回 state。
                logger.exception("quality AI failed: project=%s", project.id)
                project.update_state(
                    quality_ai={
                        "status": "error",
                        "error": _redact_known_secrets(str(exc)),
                    }
                )

        thread = threading.Thread(
            target=_run,
            daemon=True,
            name=f"quality-ai-{project.id}",
        )
        with self._lock:
            quality_key = f"{project.id}:{cut}"
            existing = self._quality_threads.get(quality_key)
            if existing and existing.is_alive():
                raise ValueError("该项目的 AI 质检任务已在运行")
            self._quality_threads[quality_key] = thread
            project.update_state(
                quality_ai={
                    "status": "running",
                    "started_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                }
            )
            try:
                thread.start()
            except Exception:
                self._quality_threads.pop(quality_key, None)
                raise

    # ---------- AI 句内气口复核 ----------
    def start_filler_sweep(
        self,
        project: Project,
        *,
        cut: str = "default",
    ) -> dict[str, Any]:
        project.read_edl(cut)
        if not project.transcript_ready():
            raise ValueError("字幕尚未就绪")
        if not self.quality_llm.available():
            raise ValueError("缺少 LLM API Key，无法运行 AI 气口复核")

        sweep_key = f"{project.id}:{cut}"
        with self._lock:
            existing = self._filler_sweep_threads.get(sweep_key)
            if existing and existing.is_alive():
                raise ValueError("该 Cut 的 AI 气口复核任务已在运行")

        def _run() -> None:
            try:
                rows = self._filler_sweep_rows(project, cut=cut)
                system = self.prompt_store.assemble(FILLER_SWEEP_MODE)
                system = system.replace("{{USER_BRIEF}}", "")
                user = "\n".join(
                    f"[{row['id']}] {join_tokens(row['tokens'])}"
                    for row in rows
                )
                if rows:
                    raw = self.quality_llm.chat_json(system, user)
                    suggestions, dropped = self._parse_filler_sweep(raw, rows)
                    if suggestions and project.analysis_wav_path.is_file():
                        frames = self._try_frames_for(project)
                        if frames:
                            rows_by_id = {str(r["id"]): r for r in rows}
                            grouped: dict[str, list[dict[str, Any]]] = {}
                            for item in suggestions:
                                sid = str(item.get("segment_id") or "")
                                if sid in rows_by_id:
                                    grouped.setdefault(sid, []).append(item)
                            hydrated = [
                                {
                                    "id": sid,
                                    "tokens": rows_by_id[sid]["tokens"],
                                    "cuts": spans,
                                }
                                for sid, spans in grouped.items()
                            ]
                            if hydrated:
                                _annotate_row_cuts_cutability(
                                    hydrated,
                                    frames,
                                    min_duration_ms=120,
                                    min_valley_contrast_db=12.0,
                                )
                else:
                    suggestions, dropped = [], 0
                done = {
                    "status": "done",
                    "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    "suggestions": suggestions,
                    "dropped": dropped,
                }
                self._set_ai_state(project, FILLER_SWEEP_MODE, done)
                logger.info(
                    "filler sweep done: project=%s cut=%s suggestions=%s dropped=%s",
                    project.id,
                    cut,
                    len(suggestions),
                    dropped,
                )
            except Exception as exc:  # noqa: BLE001 - 后台任务异常落回 state。
                logger.exception(
                    "filler sweep failed: project=%s cut=%s",
                    project.id,
                    cut,
                )
                self._set_ai_state(
                    project,
                    FILLER_SWEEP_MODE,
                    {
                        "status": "error",
                        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                        "error": _redact_known_secrets(str(exc)),
                    },
                )

        thread = threading.Thread(
            target=_run,
            daemon=True,
            name=f"filler-sweep-{project.id}-{cut}",
        )
        with self._lock:
            existing = self._filler_sweep_threads.get(sweep_key)
            if existing and existing.is_alive():
                raise ValueError("该 Cut 的 AI 气口复核任务已在运行")
            self._filler_sweep_threads[sweep_key] = thread
            self._set_ai_state(
                project,
                FILLER_SWEEP_MODE,
                {
                    "status": "running",
                    "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                },
            )
            try:
                thread.start()
            except Exception:
                self._filler_sweep_threads.pop(sweep_key, None)
                raise
        logger.info("filler sweep started: project=%s cut=%s", project.id, cut)
        return {
            "ok": True,
            "mode": FILLER_SWEEP_MODE,
            "status": "running",
        }

    def filler_sweep_report(
        self,
        project: Project,
        *,
        cut: str = "default",
    ) -> dict[str, Any]:
        project.read_edl(cut)
        entry = (
            (project.read_state().get("ai") or {}).get(FILLER_SWEEP_MODE)
            or {}
        )
        if not entry:
            return {
                "status": "idle",
                "suggestions": [],
                "dropped": 0,
            }
        return dict(entry)

    # ---------- 导出 ----------
    def _update_cut_export_state(
        self,
        project: Project,
        cut: str,
        export_state: dict[str, Any],
        *,
        pacing: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        entry = {"cut": cut, **export_state}
        with self._lock:
            state = project.read_state()
            exports_by_cut = dict(state.get("exports_by_cut") or {})
            exports_by_cut[cut] = entry
            patch: dict[str, Any] = {
                "export": entry,
                "exports_by_cut": exports_by_cut,
            }
            if pacing is not None:
                patch["pacing"] = pacing
            project.update_state(**patch)
        return entry

    def start_export(
        self,
        project: Project,
        payload: dict[str, Any],
        *,
        cut: str = "default",
    ) -> dict[str, Any]:
        project.read_edl(cut)
        export_key = f"{project.id}:{cut}"
        with self._lock:
            thread = self._export_threads.get(export_key)
            if thread and thread.is_alive():
                raise ValueError("导出任务已在运行")

        # 解析并前置校验 v2 导出参数（错误立即返回 400）
        raw_speed = payload.get("speed")
        if raw_speed is None and isinstance(payload.get("pacing"), dict):
            raw_speed = payload["pacing"].get("speed")
        speed = validate_speed(raw_speed if raw_speed is not None else 1.0)
        raw_mode = payload.get("mode")
        if raw_mode is not None and str(raw_mode) not in {"smartcut", "direct_copy", "reencode"}:
            raise ValueError(f"未知导出模式：{raw_mode!r}")
        if abs(speed - 1.0) > 1e-6:
            export_mode: str | None = validate_speed_with_mode(speed, str(raw_mode) if raw_mode else None)
        else:
            export_mode = str(raw_mode) if raw_mode else None

        max_inter_gap_ms = payload.get("max_inter_gap_ms")
        max_intra_gap_ms = payload.get("max_intra_gap_ms")
        if max_inter_gap_ms is not None:
            max_inter_gap_ms = int(max_inter_gap_ms)
        if max_intra_gap_ms is not None:
            max_intra_gap_ms = int(max_intra_gap_ms)

        normalize_lufs_raw = payload.get("normalize_lufs")
        normalize_lufs: float | None = None
        if isinstance(normalize_lufs_raw, bool):
            normalize_lufs = -16.0 if normalize_lufs_raw else None
        elif normalize_lufs_raw is not None:
            normalize_lufs = float(normalize_lufs_raw)
        true_peak_dbtp = float(payload.get("true_peak_dbtp", -3.0))
        pcm_crossfade_raw = payload.get("pcm_crossfade_ms")
        pcm_crossfade_ms: float | None = float(pcm_crossfade_raw) if pcm_crossfade_raw is not None else None

        denoise = payload.get("denoise", "off")
        if denoise not in ("off", "auto", "deepfilter", "ffmpeg"):
            raise ValueError(f"未知降噪模式：{denoise!r}")

        raw_qa_mode = payload.get("qa_mode")
        parsed_qa_mode: str | None = None
        if raw_qa_mode is not None and str(raw_qa_mode).strip() != "":
            parsed_qa_mode = str(raw_qa_mode).strip().lower()
            if parsed_qa_mode not in {"fast", "full", "none"}:
                raise ValueError(f"未知 qa_mode：{raw_qa_mode!r}")
        if "run_qa" in payload and payload["run_qa"] is False:
            qa_mode = "none"
        elif parsed_qa_mode is not None:
            qa_mode = parsed_qa_mode
        elif payload.get("run_qa"):
            qa_mode = "fast"
        else:
            qa_mode = "none"
        brand_id = str(payload["brand_id"]).strip() if payload.get("brand_id") else None

        plan_payload = dict(payload)
        if "pacing" not in plan_payload and abs(speed - 1.0) > 1e-6:
            plan_payload["pacing"] = {"speed": speed}
        if "gap_compact" not in plan_payload and (max_inter_gap_ms is not None or max_intra_gap_ms is not None):
            plan_payload["gap_compact"] = {
                "enabled": True,
                "max_inter_gap_ms": max_inter_gap_ms or 280,
                "max_intra_gap_ms": max_intra_gap_ms or 180,
            }
        # 若调用方仅传导出选项而未传 rows，复用当前已保存的 EDL rows
        if not plan_payload.get("rows"):
            saved_edl = project.read_edl(cut)
            if saved_edl and isinstance(saved_edl.get("rows"), list):
                plan_payload["rows"] = saved_edl["rows"]

        plan_result = self.save_plan(project, plan_payload, cut=cut)
        plan = plan_result["plan"]
        stamp = time.strftime("%Y%m%d-%H%M%S")
        job_id = f"exp_{stamp}_{uuid.uuid4().hex[:6]}"
        file_stamp = job_id.removeprefix("exp_") if denoise != "off" else stamp
        exports_dir = project.cut_exports_dir(cut)
        output_video = exports_dir / f"edited-{file_stamp}.mp4"
        output_srt = exports_dir / f"edited-{file_stamp}.srt"
        versioned_handoff = exports_dir / f"handoff-{file_stamp}.json"
        latest_handoff = project.cut_dir(cut) / "handoff.json"
        work_dir = exports_dir / f"segments-{file_stamp}"
        rows = project.read_edl(cut).get("rows") or []
        source_transcript = self._transcript_with_source(project, cut=cut)
        transcript = apply_editor_rows(source_transcript, rows) if rows else source_transcript
        self._update_cut_export_state(
            project,
            cut,
            {"status": "running", "job_id": job_id, "started_at": stamp, "speed": speed, "qa_mode": qa_mode},
        )

        def _run() -> None:
            use_speed = abs(speed - 1.0) > 1e-6
            use_pcm_master = bool(normalize_lufs is not None or pcm_crossfade_ms is not None)
            audio_master_result: AudioMasterResult | None = None
            denoise_result: dict[str, Any] | None = None
            export_warnings: list[str] = []
            try:
                source = project.source_path
                if source is None or not source.exists():
                    raise RuntimeError("源媒体不存在")
                work_dir.mkdir(parents=True, exist_ok=True)
                stage_video = (work_dir / "stage_cut.mp4") if (use_speed or use_pcm_master) else output_video
                manifest = export_video_plan(
                    source,
                    plan,
                    stage_video,
                    work_dir=work_dir / "cut_work",
                    mode=export_mode,
                )
                # direct-copy 会在成功自检后写回 actual_ranges；持久化后再生成字幕。
                write_json(project.cut_clip_plan_path(cut), plan)

                current_video = stage_video
                stage_probe = _safe_probe_media(stage_video)
                if use_speed:
                    paced_video = (work_dir / "stage_paced.mp4") if use_pcm_master else output_video
                    _studio_apply_speed(
                        current_video,
                        paced_video,
                        speed=speed,
                        has_video=stage_probe.has_video if stage_probe else True,
                        has_audio=stage_probe.has_audio if stage_probe else True,
                        include_audio=not use_pcm_master,
                    )
                    current_video = paced_video

                if use_pcm_master:
                    state_now = project.read_state()
                    src_meta = state_now.get("source") if isinstance(state_now.get("source"), dict) else {}
                    audio_src = Path(str(src_meta.get("audio_path") or src_meta.get("original_path") or source))
                    audio_probe = _safe_probe_media(audio_src) if audio_src.is_file() else None
                    if audio_probe is not None and audio_probe.has_audio:
                        fade_ms = float(pcm_crossfade_ms) if pcm_crossfade_ms is not None else 6.0
                        pcm48_wav = ensure_source_pcm48k(audio_src, project.dir / "audio_48k.wav")
                        ranges = list(plan.get("actual_ranges") or plan.get("ranges") or [])
                        assembled_wav = assemble_pcm_segments(
                            pcm48_wav,
                            ranges,
                            work_dir / "assembled_48k.wav",
                            fade_ms=fade_ms,
                            speed=speed,
                            work_dir=work_dir / "pcm_work",
                        )
                        if denoise != "off":
                            denoise_result = enhance_export_audio(assembled_wav, mode=denoise, mix=0.90)
                        target_dur_s = max(0.05, ffprobe_duration_ms(current_video) / 1000.0)
                        master_m4a = work_dir / "master.m4a"
                        if normalize_lufs is not None:
                            try:
                                audio_master_result = master_audio_linear(
                                    assembled_wav,
                                    master_m4a,
                                    target_duration_s=target_dur_s,
                                    config=AudioMasterConfig(
                                        fade_ms=fade_ms,
                                        target_lufs=normalize_lufs,
                                        true_peak_dbtp=true_peak_dbtp,
                                    ),
                                    work_dir=work_dir / "master_work",
                                )
                                export_warnings.extend(audio_master_result.warnings)
                            except ValueError as exc:
                                export_warnings.append(f"响度归一化跳过：{exc}")
                                _studio_encode_pcm_aac(assembled_wav, master_m4a, target_duration_s=target_dur_s)
                        else:
                            _studio_encode_pcm_aac(assembled_wav, master_m4a, target_duration_s=target_dur_s)
                        if stage_probe is None or stage_probe.has_video:
                            _studio_mux_av(current_video, master_m4a, output_video)
                        else:
                            shutil.copy2(master_m4a, output_video)
                    else:
                        export_warnings.append("源媒体不含音轨，已跳过 48kHz PCM 母带")
                        if current_video != output_video:
                            shutil.copy2(current_video, output_video)

                if denoise != "off" and denoise_result is None:
                    denoise_result = enhance_export_audio(output_video, mode=denoise, mix=0.90)
                if denoise_result and denoise_result.get("error"):
                    error = _redact_known_secrets(str(denoise_result["error"]))
                    denoise_result["error"] = error
                    export_warnings.append(f"已保留原音轨，降噪失败：{error}")

                if use_speed:
                    write_retimed_srt(transcript, plan, output_srt, speed=speed)
                else:
                    write_srt(transcript, plan, output_srt)

                sem_raw = self._read_semantic_review_raw(project, cut=cut)
                src_probe = _safe_probe_media(source)
                ed_probe = _safe_probe_media(output_video)
                handoff_payload = build_handoff_v1(
                    project,
                    cut=cut,
                    edited_transcript=transcript,
                    clip_plan=plan,
                    output_video=output_video,
                    output_srt=output_srt,
                    speed=speed,
                    audio_master=audio_master_result,
                    semantic_review_result=sem_raw,
                    source_probe=src_probe,
                    edited_probe=ed_probe,
                    brand_id=brand_id,
                    max_inter_gap_ms=max_inter_gap_ms,
                    max_intra_gap_ms=max_intra_gap_ms,
                    command="studio export",
                )
                write_handoff_v1(handoff_payload, versioned_handoff, latest_handoff)

                qa_summary: dict[str, Any] | None = None
                if qa_mode in {"fast", "full"} and ed_probe is not None:
                    qa_raw = run_export_qa(
                        output_video,
                        handoff=handoff_payload,
                        mode=qa_mode,  # type: ignore[arg-type]
                        asr_runner=(
                            self._asr_dispatcher.for_project(project.id, update_last_meta=False)
                            if qa_mode == "full"
                            else None
                        ),
                        work_dir=work_dir / "qa_work",
                    )
                    qa_path = project.cut_dir(cut) / "qa_report.json"
                    atomic_write_json(qa_path, qa_raw)
                    qc_patch = {**qa_raw, "report_path": str(qa_path)}
                    update_handoff_qc(latest_handoff, machine_qc=qc_patch)
                    update_handoff_qc(versioned_handoff, machine_qc=qc_patch)
                    qa_summary = _normalize_qa_response(qa_raw)

                final_dur_ms = (
                    ed_probe.duration_ms
                    if ed_probe is not None and ed_probe.duration_ms > 0
                    else manifest.get("duration_ms")
                )
                export_state: dict[str, Any] = {
                    "status": "done",
                    "cut": cut,
                    "job_id": job_id,
                    "video": str(output_video),
                    "video_name": output_video.name,
                    "srt": str(output_srt),
                    "srt_name": output_srt.name,
                    "handoff_path": str(latest_handoff),
                    "handoff_versioned_path": str(versioned_handoff),
                    "duration_ms": final_dur_ms,
                    "range_count": manifest.get("range_count"),
                    "speed": speed,
                    "brand_id": brand_id,
                    "audio": audio_master_result.to_dict() if audio_master_result is not None else handoff_payload["audio"],
                    "qa": qa_summary,
                    "warnings": export_warnings,
                    "completed_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                }
                if denoise_result is not None:
                    export_state["denoise"] = denoise_result
                shutil.rmtree(work_dir, ignore_errors=True)
                with self._lock:
                    if self._export_threads.get(export_key) is threading.current_thread():
                        self._export_threads.pop(export_key, None)
                self._update_cut_export_state(project, cut, export_state, pacing={"speed": speed})
            except Exception as exc:  # noqa: BLE001 - 后台导出线程需把异常落回 state。
                logger.exception("export %s failed", project.id)
                shutil.rmtree(work_dir, ignore_errors=True)
                with self._lock:
                    if self._export_threads.get(export_key) is threading.current_thread():
                        self._export_threads.pop(export_key, None)
                self._update_cut_export_state(
                    project,
                    cut,
                    {
                        "status": "error",
                        "cut": cut,
                        "job_id": job_id,
                        "error": _redact_known_secrets(str(exc)),
                    },
                )
            finally:
                shutil.rmtree(work_dir, ignore_errors=True)
                with self._lock:
                    if self._export_threads.get(export_key) is threading.current_thread():
                        self._export_threads.pop(export_key, None)

        thread = threading.Thread(target=_run, daemon=True, name=f"export-{project.id}-{cut}")
        with self._lock:
            self._export_threads[export_key] = thread
        thread.start()
        return {
            "ok": True,
            "cut": cut,
            "job_id": job_id,
            "status": "running",
            "qa_mode": qa_mode,
            "export": {"status": "running", "cut": cut, "job_id": job_id, "qa_mode": qa_mode},
        }

    # ---------- V2：说话人管理 ----------
    def _speakers_path(self, project: Project) -> Path:
        return project.dir / "speakers.json"

    def _read_speaker_overrides(self, project: Project) -> dict[str, dict[str, Any]]:
        path = self._speakers_path(project)
        if not path.is_file():
            return {}
        try:
            data = read_json(path)
        except (OSError, ValueError, json.JSONDecodeError):
            return {}
        items = data.get("speakers") if isinstance(data, dict) else data
        result: dict[str, dict[str, Any]] = {}
        if isinstance(items, list):
            for entry in items:
                if isinstance(entry, dict) and entry.get("speaker_id"):
                    sid = _normalize_speaker_id(entry["speaker_id"])
                    result[sid] = {
                        "speaker_id": sid,
                        "label": str(entry.get("label") or "").strip(),
                        "role": str(entry.get("role") or "").strip(),
                    }
        return result

    def project_speakers(self, project: Project) -> dict[str, Any]:
        overrides = self._read_speaker_overrides(project)
        stats: dict[str, dict[str, Any]] = {}
        handoff_speaker_meta: dict[str, dict[str, Any]] = {}
        total_ms = 0
        if project.transcript_path.is_file():
            try:
                transcript = load_transcript(project.transcript_path)
                for seg in transcript.segments:
                    sid = _normalize_speaker_id(seg.speaker_id)
                    dur = max(0, seg.end_ms - seg.start_ms)
                    total_ms += dur
                    bucket = stats.setdefault(sid, {"speaking_ms": 0, "segment_count": 0})
                    bucket["speaking_ms"] += dur
                    bucket["segment_count"] += 1
            except Exception:  # noqa: BLE001
                pass
        else:
            found = project.find_fallback_handoff()
            if found is not None:
                try:
                    handoff = read_json(found[1])
                except Exception:  # noqa: BLE001
                    handoff = {}
                if isinstance(handoff, dict):
                    for sp in handoff.get("speakers") or []:
                        if isinstance(sp, dict):
                            sid = _normalize_speaker_id(sp.get("speaker_id") or sp.get("id"))
                            handoff_speaker_meta[sid] = sp
                            stats.setdefault(sid, {"speaking_ms": 0, "segment_count": 0})
                    for seg in handoff.get("segments") or []:
                        if not isinstance(seg, dict):
                            continue
                        sid = _normalize_speaker_id(seg.get("speaker_id"))
                        dur = max(0, int(seg.get("end_ms", 0) or 0) - int(seg.get("start_ms", 0) or 0))
                        total_ms += dur
                        bucket = stats.setdefault(sid, {"speaking_ms": 0, "segment_count": 0})
                        bucket["speaking_ms"] += dur
                        bucket["segment_count"] += 1

        for sid in overrides:
            stats.setdefault(sid, {"speaking_ms": 0, "segment_count": 0})

        ordered_ids = sorted(stats.keys())
        speakers: list[dict[str, Any]] = []
        for idx, sid in enumerate(ordered_ids, start=1):
            ov = overrides.get(sid) or {}
            hmeta = handoff_speaker_meta.get(sid) or {}
            speaking_ms = int(stats[sid]["speaking_ms"])
            seg_count = int(stats[sid]["segment_count"])
            ratio = round(speaking_ms / total_ms, 4) if total_ms > 0 else 0.0
            label = ov.get("label") or hmeta.get("name") or hmeta.get("label") or f"说话人 {idx}"
            role = ov.get("role") or hmeta.get("role") or ("host" if idx == 1 else "guest")
            speakers.append(
                {
                    "speaker_id": sid,
                    "label": label,
                    "role": role,
                    "speaking_ms": speaking_ms,
                    "segment_count": seg_count,
                    "ratio": ratio,
                }
            )
        return {"ok": True, "speakers": speakers}

    def save_project_speakers(self, project: Project, payload: dict[str, Any]) -> dict[str, Any]:
        raw_list = payload.get("speakers")
        if not isinstance(raw_list, list):
            raise ValueError("speakers 必须是数组")
        overrides = self._read_speaker_overrides(project)
        for item in raw_list:
            if not isinstance(item, dict) or not str(item.get("speaker_id") or "").strip():
                raise ValueError("每条 speaker 记录必须包含非空 speaker_id")
            sid = _normalize_speaker_id(item["speaker_id"])
            entry = dict(overrides.get(sid) or {"speaker_id": sid, "label": "", "role": ""})
            if "label" in item and item["label"] is not None:
                entry["label"] = str(item["label"]).strip()
            if "role" in item and item["role"] is not None:
                entry["role"] = str(item["role"]).strip()
            overrides[sid] = entry
        atomic_write_json(
            self._speakers_path(project),
            {
                "updated_at": _utc_now_iso(),
                "speakers": list(overrides.values()),
            },
        )
        return self.project_speakers(project)

    # ---------- V2：多遍重读择优 ----------
    def _retake_report_path(self, project: Project, *, cut: str = "default") -> Path:
        return project.cut_dir(cut) / "retake_report.json"

    def run_retake_align(
        self,
        project: Project,
        payload: dict[str, Any],
        *,
        cut: str = "default",
    ) -> dict[str, Any]:
        if not project.transcript_ready():
            raise ValueError("字幕尚未就绪")
        project.read_edl(cut)
        transcript = load_transcript(project.transcript_path)

        script = payload.get("script")
        min_score = float(payload.get("min_score", 0.60))
        later_bonus = float(payload.get("later_bonus", 0.06))
        target_cut = payload.get("target_cut")
        apply_flag = bool(payload.get("apply", True))

        if script is not None and (
            (isinstance(script, str) and script.strip())
            or (isinstance(script, (list, dict)) and bool(script))
        ):
            aligned = align_retakes_with_script(
                transcript,
                script,
                min_score=min_score,
                later_bonus=later_bonus,
            )
            script_lines_map = {
                line.id: line.text for line in parse_script_lines(script)
            }
            ui_clusters = _build_retake_clusters_for_ui(
                transcript,
                aligned["report"],
                script_lines_map=script_lines_map,
            )
            review_needed = list(aligned["report"].get("review_needed") or [])
        else:
            aligned = detect_scriptless_retakes(transcript)
            ui_clusters = _build_retake_clusters_for_ui(transcript, aligned["report"])
            review_needed = []

        effective_cut = cut
        with self._planning_io_lock:
            base_edl = project.read_edl(cut)
            merged_edl, word_changes = _merge_retake_edl(
                transcript,
                base_edl,
                aligned["edl"],
                mode=str(aligned["report"].get("mode") or "scriptless"),
            )
            current_sha = self._transcript_sha256(project)
            if current_sha:
                merged_edl["transcript_sha256"] = current_sha

            if target_cut is not None and str(target_cut).strip():
                effective_cut = str(target_cut).strip()
                if project.cut_dir(effective_cut).exists():
                    raise ConflictError(f"Cut 已存在：{effective_cut}")
                edl_doc = {**merged_edl, "source": "retake_align"}
                project.create_cut(effective_cut, None, edl_doc)
            elif apply_flag:
                edl_doc = {**merged_edl, "source": "retake_align"}
                project.write_edl(cut, edl_doc)

        stored_report = {
            **aligned["report"],
            "clusters": ui_clusters,
            "review_needed": review_needed,
            "cut": effective_cut,
            "updated_at": _utc_now_iso(),
        }
        write_retake_report(stored_report, self._retake_report_path(project, cut=effective_cut))
        ui_rows = self._build_ui_rows_for_edl(project, transcript, merged_edl)
        return {
            "ok": True,
            "mode": stored_report.get("mode"),
            "cut": effective_cut,
            "applied": bool(apply_flag or (target_cut is not None and str(target_cut).strip())),
            "clusters": ui_clusters,
            "review_needed": review_needed,
            "word_changes": word_changes,
            "rows": ui_rows,
            "order": list(merged_edl.get("order") or []),
            "report": stored_report,
        }

    def retake_report(self, project: Project, *, cut: str = "default") -> dict[str, Any]:
        path = self._retake_report_path(project, cut=cut)
        if not path.is_file():
            return {
                "ok": True,
                "mode": None,
                "cut": cut,
                "clusters": [],
                "review_needed": [],
            }
        try:
            data = read_json(path)
        except (OSError, ValueError, json.JSONDecodeError):
            return {"ok": True, "mode": None, "cut": cut, "clusters": [], "review_needed": []}
        if not isinstance(data, dict):
            return {"ok": True, "mode": None, "cut": cut, "clusters": [], "review_needed": []}
        return {
            "ok": True,
            "mode": data.get("mode"),
            "cut": cut,
            "clusters": list(data.get("clusters") or []),
            "review_needed": list(data.get("review_needed") or []),
            "report": data,
        }

    # ---------- V2：独立语义反审员 ----------
    def _semantic_review_path(self, project: Project, *, cut: str = "default") -> Path:
        return project.cut_dir(cut) / "semantic_review.json"

    def _read_semantic_review_raw(self, project: Project, *, cut: str = "default") -> dict[str, Any] | None:
        path = self._semantic_review_path(project, cut=cut)
        if not path.is_file():
            return None
        try:
            data = read_json(path)
            return data if isinstance(data, dict) else None
        except (OSError, ValueError, json.JSONDecodeError):
            return None

    def _semantic_prompt_text(self) -> str:
        candidate = self.prompts_dir / "semantic-review.md"
        if candidate.is_file():
            text = candidate.read_text(encoding="utf-8").strip()
            if text:
                return text
        return _DEFAULT_SEMANTIC_REVIEW_PROMPT

    def get_semantic_review(self, project: Project, *, cut: str = "default") -> dict[str, Any]:
        with self._planning_io_lock:
            raw = self._read_semantic_review_raw(project, cut=cut)
        if raw is None:
            return {
                "status": "idle",
                "verdict": None,
                "checked_at": None,
                "model": None,
                "items": [],
                "issues": [],
            }
        edl_rows: list[dict[str, Any]] | None = None
        try:
            edl = project.read_edl(cut)
            if isinstance(edl, dict) and isinstance(edl.get("rows"), list):
                edl_rows = edl["rows"]
        except ValueError:
            edl_rows = None
        raw_items = raw.get("items")
        if isinstance(raw_items, list) and raw_items:
            items = _enrich_semantic_items_token_ranges(raw_items, edl_rows=edl_rows)
        else:
            items = _normalize_semantic_issues_for_ui(raw.get("issues") or [], edl_rows=edl_rows)
        return {
            "status": str(raw.get("status") or "done"),
            "verdict": raw.get("verdict"),
            "checked_at": raw.get("checked_at"),
            "model": raw.get("model"),
            "reason": raw.get("reason"),
            "error": raw.get("error"),
            "items": items,
            "issues": list(raw.get("issues") or []),
        }

    def start_semantic_review(
        self,
        project: Project,
        payload: dict[str, Any],
        *,
        cut: str = "default",
    ) -> dict[str, Any]:
        if not project.transcript_ready():
            raise ValueError("字幕尚未就绪")
        transcript = load_transcript(project.transcript_path)
        selection = project.read_edl(cut)
        if not selection or not isinstance(selection.get("rows"), list):
            selection = {"rows": _editor_rows_from_transcript(transcript), "order": []}

        auto_apply = bool(payload.get("auto_apply", False))
        sync_mode = bool(payload.get("sync", False))
        policy = SemanticReviewPolicy(
            max_repairs=int(payload.get("max_repairs", 2)),
            max_restore_ids=int(payload.get("max_restore_ids", 2)),
            max_restore_seconds=float(payload.get("max_restore_seconds", 12.0)),
        )
        raw_max_total = payload.get("max_total_seconds")
        max_total_seconds = float(raw_max_total) if raw_max_total is not None else None
        initial = build_semantic_review_payload(
            transcript,
            selection,
            context_padding=policy.context_padding_segments,
        )
        report_path = self._semantic_review_path(project, cut=cut)
        if not initial["gaps"] and not initial["token_cuts"]:
            done_doc = {
                "schema_version": "talkcut.semantic_review/v1",
                "status": "done",
                "verdict": "pass",
                "checked_at": _utc_now_iso(),
                "model": None,
                "skipped_reason": "no_edits",
                "items": [],
                "issues": [],
                "issues_found": 0,
                "auto_restored_ids": [],
            }
            atomic_write_json(report_path, done_doc)
            return {"ok": True, **self.get_semantic_review(project, cut=cut)}

        if not self.quality_llm.available():
            raise ValueError("缺少 LLM API Key，无法运行独立语义反审")

        sem_key = f"{project.id}:{cut}"
        with self._lock:
            existing = self._semantic_threads.get(sem_key)
            if existing and existing.is_alive():
                raise ConflictError("该 Cut 的语义反审任务已在运行")

        def _execute() -> dict[str, Any]:
            try:
                res = run_semantic_review(
                    transcript,
                    selection,
                    chat_json_fn=self.quality_llm.chat_json,
                    assemble_prompt_fn=self._semantic_prompt_text,
                    auto_apply=auto_apply,
                    policy=policy,
                    max_total_seconds=max_total_seconds,
                )
                changeset_ids: list[str] = []
                if auto_apply:
                    with self._planning_io_lock:
                        for cs in res.get("changesets") or []:
                            save_changeset(project.dir, cs)
                            if cs.get("change_id"):
                                changeset_ids.append(str(cs["change_id"]))
                        if res.get("auto_restored_ids") or changeset_ids:
                            project.write_edl(cut, res["selection"])

                raw_issues = list(res.get("issues") or [])
                edl_for_ranges = res.get("selection") if isinstance(res.get("selection"), dict) else selection
                ui_items = _normalize_semantic_issues_for_ui(
                    raw_issues,
                    edl_rows=edl_for_ranges.get("rows") if isinstance(edl_for_ranges, dict) else None,
                )
                doc = {
                    "schema_version": "talkcut.semantic_review/v1",
                    "status": "done",
                    "verdict": res["verdict"],
                    "checked_at": _utc_now_iso(),
                    "model": self._planning_model() or None,
                    "reason": res.get("reason"),
                    "rounds": res.get("rounds", 1),
                    "items": ui_items,
                    "issues": raw_issues,
                    "issues_found": len(raw_issues),
                    "auto_restored_ids": list(res.get("auto_restored_ids") or []),
                    "changeset_ids": changeset_ids,
                }
                with self._planning_io_lock:
                    atomic_write_json(report_path, doc)
                handoff_path = project.cut_dir(cut) / "handoff.json"
                if handoff_path.is_file():
                    try:
                        update_handoff_qc(
                            handoff_path,
                            semantic_review={**doc, "report_path": str(report_path)},
                        )
                    except Exception:  # noqa: BLE001
                        pass
                return doc
            except Exception as exc:  # noqa: BLE001
                logger.exception("semantic review failed: project=%s cut=%s", project.id, cut)
                err_doc = {
                    "schema_version": "talkcut.semantic_review/v1",
                    "status": "error",
                    "verdict": None,
                    "checked_at": _utc_now_iso(),
                    "model": self._planning_model() or None,
                    "error": _redact_known_secrets(str(exc)),
                    "items": [],
                    "issues": [],
                }
                with self._planning_io_lock:
                    atomic_write_json(report_path, err_doc)
                return err_doc

        if sync_mode:
            _execute()
            return {"ok": True, **self.get_semantic_review(project, cut=cut)}

        with self._planning_io_lock:
            atomic_write_json(
                report_path,
                {
                    "schema_version": "talkcut.semantic_review/v1",
                    "status": "running",
                    "verdict": None,
                    "checked_at": None,
                    "model": self._planning_model() or None,
                    "items": [],
                    "issues": [],
                },
            )
        thread = threading.Thread(target=_execute, daemon=True, name=f"semantic-{project.id}-{cut}")
        with self._lock:
            self._semantic_threads[sem_key] = thread
        thread.start()
        return {"ok": True, "status": "running"}

    def resolve_semantic_item(
        self,
        project: Project,
        item_id: str,
        payload: dict[str, Any],
        *,
        cut: str = "default",
    ) -> dict[str, Any]:
        action = str(payload.get("action") or "").strip().lower()
        if action not in {"restore", "dismiss", "ignore"}:
            raise ValueError("action 只能是 restore 或 dismiss")
        report_path = self._semantic_review_path(project, cut=cut)
        transcript = load_transcript(project.transcript_path) if project.transcript_path.is_file() else None

        with self._planning_io_lock:
            raw = self._read_semantic_review_raw(project, cut=cut)
            if raw is None:
                raise NotFoundError("尚未生成语义反审报告")

            current_edl = project.read_edl(cut)
            edl_rows = current_edl.get("rows") if isinstance(current_edl, dict) and isinstance(current_edl.get("rows"), list) else None
            raw_items = raw.get("items")
            if isinstance(raw_items, list) and raw_items:
                items = _enrich_semantic_items_token_ranges(raw_items, edl_rows=edl_rows)
            else:
                items = _normalize_semantic_issues_for_ui(raw.get("issues") or [], edl_rows=edl_rows)
            target_item = next(
                (it for it in items if isinstance(it, dict) and str(it.get("id")) == item_id),
                None,
            )
            if target_item is None:
                raise NotFoundError(f"语义反审条目不存在：{item_id}")

            changeset_id: str | None = None
            latest_edl = current_edl
            if action == "restore":
                if transcript is None:
                    raise ValueError("字幕尚未就绪")
                selection = self._read_edl_or_404(project, cut)
                resolved_token_cuts = _resolve_current_token_cuts(target_item, selection.get("rows") or [])
                restore_issue = {
                    "kind": target_item.get("kind") or target_item.get("risk_type") or "reference",
                    "severity": target_item.get("severity") or "high",
                    "summary": target_item.get("reason") or "",
                    "evidence_segment_ids": list(target_item.get("evidence_segment_ids") or []),
                    "restore_segment_ids": list(
                        target_item.get("restore_segment_ids")
                        if target_item.get("restore_segment_ids") is not None
                        else target_item.get("segment_ids") or []
                    ),
                    "restore_token_cuts": resolved_token_cuts,
                }
                next_sel, changeset, manual_reason = apply_semantic_restores(
                    transcript,
                    selection,
                    [restore_issue],
                    policy=SemanticReviewPolicy(),
                )
                if manual_reason is not None:
                    raise ValueError(manual_reason)
                if changeset is not None:
                    save_changeset(project.dir, changeset)
                    changeset_id = str(changeset.get("change_id") or "")
                current_sha = self._transcript_sha256(project)
                if current_sha:
                    next_sel["transcript_sha256"] = current_sha
                project.write_edl(cut, next_sel)
                latest_edl = next_sel
                target_item["status"] = "restored"
                if changeset_id:
                    target_item["changeset_id"] = changeset_id
            else:
                target_item["status"] = "dismissed"

            raw["items"] = items
            raw["updated_at"] = _utc_now_iso()
            atomic_write_json(report_path, raw)
            report = self.get_semantic_review(project, cut=cut)
            ui_rows = (
                self._build_ui_rows_for_edl(project, transcript, latest_edl)
                if transcript is not None
                else list((latest_edl or {}).get("rows") or [])
            )
            latest_order = list((latest_edl or {}).get("order") or [])

        return {
            "ok": True,
            "item": target_item,
            "changeset_id": changeset_id,
            "report": report,
            "rows": ui_rows,
            "order": latest_order,
        }

    # ---------- V2：导出回检 QA ----------
    def _qa_report_path(self, project: Project, *, cut: str = "default") -> Path:
        return project.cut_dir(cut) / "qa_report.json"

    def get_qa_report(self, project: Project, *, cut: str = "default") -> dict[str, Any]:
        path = self._qa_report_path(project, cut=cut)
        if not path.is_file():
            return {
                "status": "pending",
                "mode": None,
                "checked_at": None,
                "decode_ok": None,
                "corrupt_frames": 0,
                "measured_lufs": None,
                "measured_true_peak_dbtp": None,
                "loudness_ok": None,
                "seam_asr_checked": 0,
                "seam_suspect_cuts": [],
                "warnings": [],
            }
        try:
            raw = read_json(path)
        except (OSError, ValueError, json.JSONDecodeError):
            return {
                "status": "pending",
                "mode": None,
                "checked_at": None,
                "decode_ok": None,
                "corrupt_frames": 0,
                "measured_lufs": None,
                "measured_true_peak_dbtp": None,
                "loudness_ok": None,
                "seam_asr_checked": 0,
                "seam_suspect_cuts": [],
                "warnings": [],
            }
        return _normalize_qa_response(raw if isinstance(raw, dict) else {})

    def run_qa(
        self,
        project: Project,
        payload: dict[str, Any],
        *,
        cut: str = "default",
    ) -> dict[str, Any]:
        mode = str(payload.get("mode") or "fast").strip().lower()
        if mode not in {"fast", "full"}:
            raise ValueError(f"mode 只能是 fast 或 full，收到：{mode!r}")
        window_ms = int(payload.get("seam_window_ms", payload.get("window_ms", 1500)))
        max_seams = int(payload.get("max_seams", 60))

        handoff_path = project.cut_dir(cut) / "handoff.json"
        handoff_data: dict[str, Any] | None = None
        if handoff_path.is_file():
            loaded = read_json(handoff_path)
            if isinstance(loaded, dict):
                handoff_data = loaded

        video_path = _resolve_studio_export_video(project, cut, handoff_data, payload.get("video_path"))
        qa_raw = run_export_qa(
            video_path,
            handoff=handoff_data,
            mode=mode,  # type: ignore[arg-type]
            asr_runner=(
                self._asr_dispatcher.for_project(project.id, update_last_meta=False)
                if mode == "full"
                else None
            ),
            window_ms=window_ms,
            max_seams=max_seams,
        )
        qa_path = self._qa_report_path(project, cut=cut)
        atomic_write_json(qa_path, qa_raw)
        if handoff_path.is_file():
            try:
                update_handoff_qc(
                    handoff_path,
                    machine_qc={**qa_raw, "report_path": str(qa_path)},
                )
            except Exception:  # noqa: BLE001
                pass
        normalized = _normalize_qa_response(qa_raw)
        with self._lock:
            state = project.read_state()
            exports_by_cut = dict(state.get("exports_by_cut") or {})
            cut_exp = dict(exports_by_cut.get(cut) or {})
            cut_exp["cut"] = cut
            cut_exp["qa"] = normalized
            exports_by_cut[cut] = cut_exp
            top_exp = dict(state.get("export") or {})
            if not top_exp or top_exp.get("cut", "default") == cut:
                top_exp["qa"] = normalized
                project.update_state(export=top_exp, exports_by_cut=exports_by_cut)
            else:
                project.update_state(exports_by_cut=exports_by_cut)
        return {"ok": True, **normalized}

    # ---------- V2：品牌预设与送入 video-polish ----------
    def list_brand_presets(self) -> dict[str, Any]:
        brands_raw = list_brands()
        items: list[dict[str, Any]] = []
        for entry in brands_raw:
            bid = str(entry["brand_id"])
            try:
                prof = load_brand_profile(bid)
            except Exception:  # noqa: BLE001
                prof = {}
            palette = prof.get("palette") if isinstance(prof.get("palette"), dict) else {}
            camera = prof.get("camera") if isinstance(prof.get("camera"), dict) else {}
            items.append(
                {
                    "id": bid,
                    "brand_id": bid,
                    "name": str(entry.get("display_name") or bid),
                    "display_name": str(entry.get("display_name") or bid),
                    "source": entry.get("source", "builtin"),
                    "revision": entry.get("revision", 1),
                    "palette": {
                        "accent": palette.get("accent", "#E5A84B"),
                        "primary": palette.get("primary", "#D4AF37"),
                        "bg": palette.get("bg_dark", "#0E0D0C"),
                    },
                    "interview_auto_camera": bool(camera.get("interview_auto_camera", False)),
                    "interview_default_tier": str(camera.get("interview_default_tier", "light-director")),
                }
            )
        return {"ok": True, "brands": items}

    def _polish_status_path(self, project: Project, *, cut: str = "default") -> Path:
        return project.cut_dir(cut) / "polish" / "studio_polish_status.json"

    def _polish_style_state_path(self, project: Project, *, cut: str = "default") -> Path:
        return project.cut_dir(cut) / "polish_style_state.json"

    def _polish_bgm_preview_dir(self, project: Project, *, cut: str = "default") -> Path:
        return project.cut_dir(cut) / "polish" / "bgm_previews"

    def list_style_packs(self, *, user_packs_dir: Path | None = None) -> dict[str, Any]:
        """发现全部风格包（调用 style_pack.list_style_packs() 保序，旗舰模板置顶）、场景列表与 5 组微调选项。"""
        ordered_packs = list_ordered_style_packs(user_packs_dir=user_packs_dir)
        builtin_ids = {
            p.stem for p in BUILTIN_STYLE_PACKS_DIR.glob("*.json")
        } if BUILTIN_STYLE_PACKS_DIR.is_dir() else set()

        packs_list: list[dict[str, Any]] = []
        for pack in ordered_packs:
            pid = str(pack["pack_id"])
            packs_list.append(
                {
                    "pack_id": pid,
                    "name": pack["name"],
                    "display_name": pack.get("display_name") or pack["name"],
                    "version": pack.get("version", "1.0.0"),
                    "description": pack.get("description", ""),
                    "compatible_scenes": list(pack.get("compatible_scenes") or []),
                    "source": "builtin" if pid in builtin_ids else "user",
                    "preview_meta": copy.deepcopy(pack.get("preview_meta") or {}),
                    "defaults": copy.deepcopy(pack.get("defaults") or {}),
                }
            )

        scenes_list: list[dict[str, Any]] = []
        for scene_id, spec in SCENE_FORMATS.items():
            scenes_list.append(
                {
                    "scene_id": scene_id,
                    "display_name": spec["display_name"],
                    "default_pack_id": spec["default_pack_id"],
                    "description": spec.get("description", ""),
                    "hard_guardrails": copy.deepcopy(spec.get("hard_guardrails") or {}),
                }
            )

        return {
            "ok": True,
            "default_pack_id": DEFAULT_STYLE_PACK_ID,
            "style_packs": packs_list,
            "scene_formats": scenes_list,
            "tweak_groups": copy.deepcopy(STYLE_TWEAK_GROUPS),
        }

    def get_subtitle_polish_diff(
        self,
        project: Project | None,
        *,
        cut: str = "default",
    ) -> dict[str, Any]:
        """只读读取当前 cut 的 `polish/subtitle_polish_diff.json`（存在则返回 diffs + stats，不存在返回空结构）。"""
        empty_stats = {
            "total_in": 0,
            "total_out": 0,
            "stutter_fixed": 0,
            "backchannel_hidden": 0,
            "splits": 0,
            "merged_broken": 0,
            "corrections": 0,
        }
        if project is None:
            return {
                "ok": True,
                "exists": False,
                "project_id": None,
                "cut": cut,
                "schema": SUBTITLE_POLISH_SCHEMA,
                "diffs": [],
                "stats": dict(empty_stats),
                "polished_srt_exists": False,
            }

        ws_root = self.workspace.root.resolve(strict=False)
        proj_root = project.dir.resolve(strict=False)
        cut_root = project.cut_dir(cut).resolve(strict=False)
        polish_root = (project.cut_dir(cut) / "polish").resolve(strict=False)
        diff_path = (polish_root / "subtitle_polish_diff.json").resolve(strict=False)
        if (
            not proj_root.is_relative_to(ws_root)
            or proj_root == ws_root
            or not cut_root.is_relative_to(proj_root)
            or not polish_root.is_relative_to(cut_root)
            or not diff_path.is_relative_to(polish_root)
        ):
            raise ForbiddenError("非法路径访问")

        srt_path = (polish_root / "subtitle_polished.srt").resolve(strict=False)
        srt_exists = (
            srt_path.is_relative_to(polish_root)
            and srt_path.is_relative_to(ws_root)
            and srt_path.is_file()
        )

        if not diff_path.is_file():
            return {
                "ok": True,
                "exists": False,
                "project_id": project.id,
                "cut": cut,
                "schema": SUBTITLE_POLISH_SCHEMA,
                "diffs": [],
                "stats": dict(empty_stats),
                "polished_srt_exists": srt_exists,
            }

        try:
            payload = read_json(diff_path)
        except (OSError, ValueError, json.JSONDecodeError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}

        raw_stats = payload.get("stats") if isinstance(payload.get("stats"), dict) else {}
        merged_stats = {k: int(raw_stats.get(k, 0) or 0) for k in empty_stats}
        raw_diffs = payload.get("diffs") if isinstance(payload.get("diffs"), list) else []
        diffs = [dict(item) for item in raw_diffs if isinstance(item, dict)]

        return {
            "ok": True,
            "exists": True,
            "project_id": project.id,
            "cut": cut,
            "schema": str(payload.get("schema") or SUBTITLE_POLISH_SCHEMA),
            "diffs": diffs,
            "stats": merged_stats,
            "polished_srt_exists": srt_exists,
        }

    @staticmethod
    def _validate_safe_brand_id(brand_id: str) -> str:
        cleaned = brand_id.strip() or "default"
        if (
            cleaned in {".", ".."}
            or "/" in cleaned
            or "\\" in cleaned
            or "\x00" in cleaned
            or ".." in cleaned
        ):
            raise ForbiddenError(f"非法 brand_id: {brand_id!r}")
        return cleaned

    def _allowed_bgm_roots(self, project: Project) -> list[Path]:
        roots: list[Path] = [project.dir.resolve()]
        talkcut_home = (Path.home() / ".talkcut").resolve()
        for sub in ("bgm", "audio", "assets", "brands", "broll-library"):
            roots.append((talkcut_home / sub).resolve())
        roots.extend(self._allowed_bgm_roots_extra)
        env_dirs = os.environ.get("TALKCUT_ALLOWED_BGM_DIRS", "")
        for item in env_dirs.split(os.pathsep):
            cleaned = item.strip()
            if cleaned:
                roots.append(Path(cleaned).expanduser().resolve())
        return roots

    def _validate_bgm_audio_path(
        self,
        project: Project,
        raw_path: Any,
        *,
        field_name: str = "bgm_path",
        require_exists: bool = False,
    ) -> str | None:
        if raw_path is None:
            return None
        if not isinstance(raw_path, str):
            raise ValueError(f"{field_name} 必须为字符串路径")
        cleaned = raw_path.strip()
        if not cleaned:
            return None
        if "\x00" in cleaned:
            raise ForbiddenError(f"{field_name} 包含非法空字节，已拒绝")
        cand = Path(cleaned).expanduser()
        if not cand.is_absolute():
            cand = project.dir / cand
        try:
            resolved = cand.resolve(strict=False)
        except OSError as exc:
            raise ForbiddenError(f"{field_name} 路径解析失败，已拒绝") from exc
        if resolved.suffix.lower() not in _ALLOWED_BGM_EXTENSIONS:
            raise ForbiddenError(
                f"{field_name} 后缀 {resolved.suffix!r} 不在安全音频白名单 {sorted(_ALLOWED_BGM_EXTENSIONS)} 中，已拒绝"
            )
        allowed_roots = self._allowed_bgm_roots(project)
        if not any(resolved.is_relative_to(root) for root in allowed_roots):
            raise ForbiddenError(f"{field_name} 路径越出允许目录边界，已拒绝访问")
        if require_exists and not resolved.is_file():
            raise ValueError(f"BGM 音频文件不存在：{resolved.name}")
        return str(resolved)

    def _validate_bgm_config_paths(
        self,
        project: Project,
        bgm_cfg: dict[str, Any],
        *,
        require_exists: bool = False,
    ) -> dict[str, Any]:
        validated = copy.deepcopy(bgm_cfg)
        if validated.get("bgm_path") is not None:
            validated["bgm_path"] = self._validate_bgm_audio_path(
                project,
                validated.get("bgm_path"),
                field_name="bgm_path",
                require_exists=require_exists,
            )
        raw_segs = validated.get("bgm_segments")
        if isinstance(raw_segs, list):
            new_segs: list[dict[str, Any]] = []
            for idx, seg in enumerate(raw_segs):
                if not isinstance(seg, dict):
                    raise ValueError(f"bgm_segments[{idx}] 必须为对象 (dict)")
                seg_copy = copy.deepcopy(seg)
                tpath = seg_copy.get("track_path")
                if tpath is not None:
                    seg_copy["track_path"] = self._validate_bgm_audio_path(
                        project,
                        tpath,
                        field_name=f"bgm_segments[{idx}].track_path",
                        require_exists=require_exists,
                    )
                new_segs.append(seg_copy)
            validated["bgm_segments"] = new_segs
        return validated

    @staticmethod
    def _compute_bgm_confirm_and_assets(
        bgm_cfg: dict[str, Any],
        project_dir: Path | None = None,
    ) -> tuple[str, dict[str, str]]:
        """委托共享单一真理源 `style_pack.compute_bgm_confirm_sha256`，保证与 orchestrator 100% 同源一致。"""
        return compute_bgm_confirm_sha256(bgm_cfg, project_dir)

    @staticmethod
    def _compute_bgm_asset_hashes(
        bgm_cfg: dict[str, Any],
        project_dir: Path | None = None,
    ) -> dict[str, str]:
        _, hashes = compute_bgm_confirm_sha256(bgm_cfg, project_dir)
        return hashes

    @classmethod
    def _compute_bgm_confirm_sha256(
        cls,
        bgm_cfg: dict[str, Any],
        asset_hashes: dict[str, str] | None = None,
        *,
        project_dir: Path | None = None,
    ) -> str:
        if asset_hashes is None:
            digest, _ = compute_bgm_confirm_sha256(bgm_cfg, project_dir)
            return digest
        return canonical_sha256(
            {
                "bgm_config": bgm_cfg,
                "assets": asset_hashes,
            },
            strip_volatile=True,
        )

    @contextmanager
    def _cut_state_lock(self, state_path: Path):
        """跨进程 + 进程内互斥锁，保护同 Cut 状态文件的重读-比对-原子写事务（兼容无 fcntl 平台）。"""
        state_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = state_path.parent / f".{state_path.name}.lock"
        with self._lock:
            if fcntl is not None:
                with open(lock_path, "a+", encoding="utf-8") as lock_fh:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
                    try:
                        yield
                    finally:
                        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            elif msvcrt is not None:
                with open(lock_path, "a+b") as lock_fh:
                    lock_fh.seek(0)
                    msvcrt.locking(lock_fh.fileno(), msvcrt.LK_LOCK, 1)
                    try:
                        yield
                    finally:
                        lock_fh.seek(0)
                        msvcrt.locking(lock_fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                yield

    @staticmethod
    def _default_bgm_config(effective_audio: dict[str, Any] | None = None) -> dict[str, Any]:
        audio = effective_audio if isinstance(effective_audio, dict) else {}
        bgm_mode = str(audio.get("bgm_mode") or "single")
        if bgm_mode not in _VALID_BGM_MODES:
            bgm_mode = "single"
        gain_mode = str(audio.get("gain_mode") or "static")
        if gain_mode not in _VALID_GAIN_MODES:
            gain_mode = "static"
        no_bgm = bgm_mode == "none"
        return {
            "bgm_mode": bgm_mode,
            "gain_mode": gain_mode,
            "bgm_volume_db": -18.0,
            "bgm_path": None,
            "bgm_segments": [],
            "dry_windows": [],
            "no_bgm": no_bgm,
        }

    @staticmethod
    def _normalize_bgm_config(
        raw: Any,
        *,
        base: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        merged = copy.deepcopy(base) if isinstance(base, dict) else StudioApplication._default_bgm_config()
        if not isinstance(raw, dict):
            if merged.get("no_bgm") or merged.get("bgm_mode") == "none":
                merged["no_bgm"] = True
                merged["bgm_mode"] = "none"
                merged["bgm_path"] = None
                merged["bgm_segments"] = []
            return merged

        if "no_bgm" in raw:
            merged["no_bgm"] = bool(raw["no_bgm"])
        if "bgm_mode" in raw and raw["bgm_mode"] is not None:
            mode = str(raw["bgm_mode"]).strip().lower()
            if mode not in _VALID_BGM_MODES:
                raise ValueError(f"非法 bgm_mode: {mode!r}，允许 {sorted(_VALID_BGM_MODES)}")
            merged["bgm_mode"] = mode
            if "no_bgm" not in raw:
                merged["no_bgm"] = mode == "none"
        if merged["no_bgm"]:
            merged["bgm_mode"] = "none"
        elif merged.get("bgm_mode") == "none":
            merged["bgm_mode"] = "single"

        if "gain_mode" in raw and raw["gain_mode"] is not None:
            gm = str(raw["gain_mode"]).strip().lower()
            if gm not in _VALID_GAIN_MODES:
                raise ValueError(f"非法 gain_mode: {gm!r}，允许 {sorted(_VALID_GAIN_MODES)}")
            merged["gain_mode"] = gm

        if "bgm_volume_db" in raw and raw["bgm_volume_db"] is not None:
            try:
                vol = float(raw["bgm_volume_db"])
            except (TypeError, ValueError) as exc:
                raise ValueError("bgm_volume_db 必须为数值") from exc
            if not math.isfinite(vol) or not (-48.0 <= vol <= 0.0):
                raise ValueError("bgm_volume_db 必须在 [-48.0, 0.0] dB 范围内")
            merged["bgm_volume_db"] = round(vol, 2)

        if "bgm_path" in raw:
            val = raw["bgm_path"]
            merged["bgm_path"] = str(val).strip() if isinstance(val, str) and val.strip() else None

        if "bgm_segments" in raw:
            segs = raw["bgm_segments"]
            if not isinstance(segs, list):
                raise ValueError("bgm_segments 必须为数组")
            merged["bgm_segments"] = copy.deepcopy(segs)

        if "dry_windows" in raw:
            wins = raw["dry_windows"]
            if not isinstance(wins, list):
                raise ValueError("dry_windows 必须为数组")
            merged["dry_windows"] = copy.deepcopy(wins)

        # 关乐状态严格归零曲目，防止旧路径或段位回退复活
        if merged.get("no_bgm") or merged.get("bgm_mode") == "none":
            merged["no_bgm"] = True
            merged["bgm_mode"] = "none"
            merged["bgm_path"] = None
            merged["bgm_segments"] = []

        return merged

    @staticmethod
    def _compute_style_state_sha256(persisted: dict[str, Any]) -> str:
        core = {
            "scene": persisted.get("scene"),
            "pack_id": persisted.get("pack_id"),
            "brand_id": persisted.get("brand_id"),
            "tweaks": persisted.get("tweaks") or {},
            "bgm_overrides": persisted.get("bgm_overrides") or {},
            "bgm_config": persisted.get("bgm_config") or {},
            "bgm_asset_hashes": persisted.get("bgm_asset_hashes") or {},
            "bgm_confirm_sha256": persisted.get("bgm_confirm_sha256"),
        }
        return canonical_sha256(core, strip_volatile=True)

    @staticmethod
    def _read_copy_confirmation(project: Project, *, cut: str = "default") -> dict[str, Any]:
        polish_dir = project.cut_dir(cut) / "polish"
        compiled_spec_path = polish_dir / "polish_spec.compiled.json"
        sheet_path = polish_dir / "画面文字编订.md"
        check = verify_copy_confirmation(
            compiled_spec_path,
            sheet_path if sheet_path.is_file() else None,
        )
        return {
            "status": str(check.get("status") or "pending"),
            "ok": bool(check.get("ok", False)),
            "copy_confirm_sha256": check.get("copy_sheet_sha256") if check.get("ok") else None,
            "confirmed_at": check.get("confirmed_at"),
            "reason": check.get("reason"),
            "copy_sheet_exists": sheet_path.is_file(),
        }

    def _build_style_state_response(
        self,
        project: Project,
        persisted: dict[str, Any],
        *,
        cut: str = "default",
    ) -> dict[str, Any]:
        scene = str(persisted.get("scene") or "solo-talking-head")
        if scene not in SCENE_FORMATS:
            scene = "solo-talking-head"
        pack_id = str(persisted.get("pack_id") or SCENE_FORMATS[scene]["default_pack_id"])
        brand_id = str(persisted.get("brand_id") or "default")
        tweaks = persisted.get("tweaks") if isinstance(persisted.get("tweaks"), dict) else {}

        brand_profile = None
        if brand_id and brand_id != "default":
            try:
                brand_profile = load_brand_profile(brand_id)
            except Exception:  # noqa: BLE001
                brand_profile = None

        picture_locked = False
        multicam_plan_path = project.cut_dir(cut) / "multicam_plan.json"
        if multicam_plan_path.is_file():
            try:
                mc_data = read_json(multicam_plan_path)
                if isinstance(mc_data, dict):
                    picture_locked = bool(mc_data.get("picture_locked", False))
            except (OSError, ValueError, json.JSONDecodeError):
                pass

        try:
            effective_plan = resolve_effective_plan(
                scene=scene,
                pack_id=pack_id,
                brand_profile=brand_profile,
                tweaks=tweaks,
                picture_locked=picture_locked,
            )
        except StylePackNotFoundError:
            pack_id = SCENE_FORMATS[scene]["default_pack_id"]
            effective_plan = resolve_effective_plan(
                scene=scene,
                pack_id=pack_id,
                brand_profile=brand_profile,
                tweaks=tweaks,
                picture_locked=picture_locked,
            )

        # 优先使用显式 bgm_overrides 合入 effective_plan.audio，避免默认快照覆盖微调
        raw_overrides = persisted.get("bgm_overrides")
        if isinstance(raw_overrides, dict):
            bgm_overrides = copy.deepcopy(raw_overrides)
            bgm_config = self._normalize_bgm_config(
                bgm_overrides,
                base=self._default_bgm_config(effective_plan.get("audio")),
            )
        else:
            bgm_overrides = {}
            bgm_config = self._normalize_bgm_config(
                persisted.get("bgm_config"),
                base=self._default_bgm_config(effective_plan.get("audio")),
            )

        current_bgm_sha, asset_hashes = self._compute_bgm_confirm_and_assets(bgm_config, project.cut_dir(cut))
        bgm_confirm_sha256 = persisted.get("bgm_confirm_sha256")
        bgm_confirmed = bool(bgm_confirm_sha256 and bgm_confirm_sha256 == current_bgm_sha)

        copy_info = self._read_copy_confirmation(project, cut=cut)
        normalized_persisted = {
            "schema": _POLISH_STYLE_STATE_SCHEMA,
            "scene": scene,
            "pack_id": pack_id,
            "brand_id": brand_id,
            "tweaks": copy.deepcopy(tweaks),
            "bgm_overrides": bgm_overrides,
            "bgm_config": bgm_config,
            "bgm_asset_hashes": asset_hashes,
            "bgm_confirm_sha256": bgm_confirm_sha256,
            "bgm_confirmed": bgm_confirmed,
            "no_bgm": bool(bgm_config.get("no_bgm", False)),
            "bgm_confirmed_at": persisted.get("bgm_confirmed_at"),
            "updated_at": persisted.get("updated_at"),
        }
        state_sha256 = self._compute_style_state_sha256(normalized_persisted)

        return {
            "ok": True,
            "schema": _POLISH_STYLE_STATE_SCHEMA,
            "cut": cut,
            "scene": scene,
            "pack_id": pack_id,
            "brand_id": brand_id,
            "tweaks": normalized_persisted["tweaks"],
            "bgm_overrides": bgm_overrides,
            "bgm_config": bgm_config,
            "bgm_asset_hashes": asset_hashes,
            "no_bgm": bool(bgm_config.get("no_bgm", False)),
            "effective_plan": effective_plan,
            "copy_confirm_sha256": copy_info["copy_confirm_sha256"],
            "copy_confirmed": copy_info["ok"],
            "copy_confirmation": copy_info,
            "bgm_confirm_sha256": bgm_confirm_sha256,
            "bgm_confirmed": bgm_confirmed,
            "bgm_confirmed_at": persisted.get("bgm_confirmed_at"),
            "bgm_config_sha256": current_bgm_sha,
            "state_sha256": state_sha256,
            "updated_at": persisted.get("updated_at"),
        }

    def _load_raw_polish_style_state(self, project: Project, *, cut: str = "default") -> dict[str, Any]:
        state_path = self._polish_style_state_path(project, cut=cut)
        if state_path.is_file():
            try:
                raw = read_json(state_path)
                if isinstance(raw, dict):
                    return raw
            except (OSError, ValueError, json.JSONDecodeError):
                pass
        is_mc = project.has_multicam_artifacts()
        return {
            "schema": _POLISH_STYLE_STATE_SCHEMA,
            "scene": "multi-person-interview" if is_mc else "solo-talking-head",
            "pack_id": "signature-interview-v1" if is_mc else DEFAULT_STYLE_PACK_ID,
            "brand_id": "default",
            "tweaks": {},
            "bgm_overrides": {},
            "bgm_config": self._default_bgm_config(),
            "bgm_asset_hashes": {},
            "bgm_confirm_sha256": None,
            "bgm_confirmed": False,
            "no_bgm": False,
            "bgm_confirmed_at": None,
            "updated_at": None,
        }

    def get_polish_style_state(self, project: Project, *, cut: str = "default") -> dict[str, Any]:
        with self._lock:
            raw = self._load_raw_polish_style_state(project, cut=cut)
        return self._build_style_state_response(project, raw, cut=cut)

    def update_polish_style_state(
        self,
        project: Project,
        payload: dict[str, Any],
        *,
        cut: str = "default",
    ) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("请求体必须为 JSON 对象")

        state_path = self._polish_style_state_path(project, cut=cut)
        with self._cut_state_lock(state_path):
            current_raw = self._load_raw_polish_style_state(project, cut=cut)
            current_resp = self._build_style_state_response(project, current_raw, cut=cut)

            base_sha = payload.get("base_sha256")
            if not isinstance(base_sha, str) or not base_sha.strip():
                raise PreconditionRequiredError(
                    "缺少 base_sha256 版本号，请先刷新最新状态后再保存",
                    payload={
                        "code": "MISSING_BASE_SHA256",
                        "current_sha256": current_resp["state_sha256"],
                        "latest_state": current_resp,
                    },
                )
            if base_sha.strip() != current_resp["state_sha256"]:
                raise ConflictError(
                    "风格与音乐配置已被其他操作修改，请刷新最新状态后再保存",
                    payload={
                        "code": "STYLE_STATE_CONFLICT",
                        "current_sha256": current_resp["state_sha256"],
                        "latest_state": current_resp,
                    },
                )

            next_scene = current_resp["scene"]
            if "scene" in payload and payload["scene"] is not None:
                cand_scene = str(payload["scene"]).strip()
                if cand_scene not in SCENE_FORMATS:
                    raise ValueError(f"未知 scene: {cand_scene!r}，允许 {sorted(SCENE_FORMATS)}")
                next_scene = cand_scene

            next_pack_id = current_resp["pack_id"]
            if "pack_id" in payload and payload["pack_id"] is not None:
                next_pack_id = str(payload["pack_id"]).strip()
                if not next_pack_id:
                    raise ValueError("pack_id 不能为空")

            next_brand_id = current_resp["brand_id"]
            if "brand_id" in payload and payload["brand_id"] is not None:
                next_brand_id = self._validate_safe_brand_id(str(payload["brand_id"]))

            next_tweaks = copy.deepcopy(current_resp["tweaks"])
            tweaks_changed = False
            if "tweaks" in payload:
                if payload["tweaks"] is None:
                    next_tweaks = {}
                elif isinstance(payload["tweaks"], dict):
                    next_tweaks = copy.deepcopy(payload["tweaks"])
                else:
                    raise ValueError("tweaks 必须为对象 (dict)")
                tweaks_changed = next_tweaks != current_resp["tweaks"]

            # 先校验 pack_id 与 tweaks 合法性（含密钥防火墙）
            try:
                effective_plan = resolve_effective_plan(
                    scene=next_scene,
                    pack_id=next_pack_id,
                    tweaks=next_tweaks,
                )
            except StylePackError as exc:
                raise ValueError(str(exc)) from exc

            # 仅持久化显式 bgm_overrides，防止默认快照覆盖 tweaks 音频微调
            next_overrides = copy.deepcopy(current_resp.get("bgm_overrides") or {})
            if tweaks_changed and "bgm_config" not in payload:
                # 音频微调变化时，移除与新微调冲突的旧模式覆盖，让 effective_plan.audio 立即生效
                prev_audio_tweak = (current_resp.get("tweaks") or {}).get("audio")
                new_audio_tweak = next_tweaks.get("audio")
                if prev_audio_tweak != new_audio_tweak:
                    for key in ("gain_mode", "bgm_mode", "no_bgm"):
                        next_overrides.pop(key, None)
                    if str((effective_plan.get("audio") or {}).get("bgm_mode") or "") == "none":
                        next_overrides.pop("bgm_path", None)
                        next_overrides.pop("bgm_segments", None)
            elif (
                next_pack_id != current_resp["pack_id"]
                and "bgm_config" not in payload
                and not current_raw.get("bgm_confirm_sha256")
            ):
                for key in ("gain_mode", "bgm_mode", "no_bgm"):
                    next_overrides.pop(key, None)

            if "bgm_config" in payload and payload["bgm_config"] is not None:
                if not isinstance(payload["bgm_config"], dict):
                    raise ValueError("bgm_config 必须为对象 (dict)")
                validated_patch = self._validate_bgm_config_paths(
                    project,
                    payload["bgm_config"],
                    require_exists=False,
                )
                for key, val in validated_patch.items():
                    next_overrides[key] = copy.deepcopy(val)
                # 显式关闭无音乐时同步移除旧的曲目；重新启用音乐时清除残留的 bgm_mode=none
                if validated_patch.get("no_bgm") is True or validated_patch.get("bgm_mode") == "none":
                    next_overrides["no_bgm"] = True
                    next_overrides["bgm_mode"] = "none"
                    next_overrides["bgm_path"] = None
                    next_overrides["bgm_segments"] = []
                elif (
                    validated_patch.get("no_bgm") is False
                    or (validated_patch.get("bgm_mode") in {"single", "segmented"})
                ):
                    next_overrides["no_bgm"] = False
                    if next_overrides.get("bgm_mode") == "none":
                        has_segs = isinstance(next_overrides.get("bgm_segments"), list) and bool(next_overrides["bgm_segments"])
                        next_overrides["bgm_mode"] = "segmented" if has_segs else "single"

            next_bgm_config = self._normalize_bgm_config(
                next_overrides,
                base=self._default_bgm_config(effective_plan.get("audio")),
            )
            next_bgm_config = self._validate_bgm_config_paths(project, next_bgm_config, require_exists=False)
            current_bgm_sha, asset_hashes = self._compute_bgm_confirm_and_assets(next_bgm_config, project.cut_dir(cut))
            prev_confirm_sha = current_raw.get("bgm_confirm_sha256")

            # 严禁清空或触碰 Gate 2 文案确认文件（polish_spec.compiled.json / 画面文字编订.md）
            persisted: dict[str, Any] = {
                "schema": _POLISH_STYLE_STATE_SCHEMA,
                "scene": next_scene,
                "pack_id": next_pack_id,
                "brand_id": next_brand_id,
                "tweaks": next_tweaks,
                "bgm_overrides": next_overrides,
                "bgm_config": next_bgm_config,
                "bgm_asset_hashes": asset_hashes,
                "bgm_confirm_sha256": prev_confirm_sha,
                "bgm_confirmed": bool(prev_confirm_sha and prev_confirm_sha == current_bgm_sha),
                "no_bgm": bool(next_bgm_config.get("no_bgm", False)),
                "bgm_confirmed_at": current_raw.get("bgm_confirmed_at"),
                "updated_at": _utc_now_iso(),
            }
            atomic_write_json(state_path, persisted)
            return self._build_style_state_response(project, persisted, cut=cut)

    def confirm_polish_bgm(
        self,
        project: Project,
        payload: dict[str, Any],
        *,
        cut: str = "default",
    ) -> dict[str, Any]:
        """独立锁定 BGM 确认哈希（含素材内容 SHA-256，支持 no_bgm=True），绝不触碰 Gate 2 文案确认哈希。"""
        if not isinstance(payload, dict):
            raise ValueError("请求体必须为 JSON 对象")

        state_path = self._polish_style_state_path(project, cut=cut)
        with self._cut_state_lock(state_path):
            current_raw = self._load_raw_polish_style_state(project, cut=cut)
            current_resp = self._build_style_state_response(project, current_raw, cut=cut)

            base_sha = payload.get("base_sha256")
            if not isinstance(base_sha, str) or not base_sha.strip():
                raise PreconditionRequiredError(
                    "缺少 base_sha256 版本号，请先刷新最新状态后再锁定音乐",
                    payload={
                        "code": "MISSING_BASE_SHA256",
                        "current_sha256": current_resp["state_sha256"],
                        "latest_state": current_resp,
                    },
                )
            if base_sha.strip() != current_resp["state_sha256"]:
                raise ConflictError(
                    "风格与音乐配置已被其他操作修改，请刷新最新状态后再锁定音乐",
                    payload={
                        "code": "STYLE_STATE_CONFLICT",
                        "current_sha256": current_resp["state_sha256"],
                        "latest_state": current_resp,
                    },
                )

            bgm_patch: dict[str, Any] = {}
            if isinstance(payload.get("bgm_config"), dict):
                bgm_patch.update(payload["bgm_config"])
            for direct_key in (
                "no_bgm",
                "bgm_mode",
                "gain_mode",
                "bgm_volume_db",
                "bgm_path",
                "bgm_segments",
                "dry_windows",
            ):
                if direct_key in payload:
                    bgm_patch[direct_key] = payload[direct_key]

            next_overrides = copy.deepcopy(current_resp.get("bgm_overrides") or {})
            if bgm_patch:
                validated_patch = self._validate_bgm_config_paths(project, bgm_patch, require_exists=False)
                for key, val in validated_patch.items():
                    next_overrides[key] = copy.deepcopy(val)
                if validated_patch.get("no_bgm") is True or validated_patch.get("bgm_mode") == "none":
                    next_overrides["no_bgm"] = True
                    next_overrides["bgm_mode"] = "none"
                    next_overrides["bgm_path"] = None
                    next_overrides["bgm_segments"] = []
                elif (
                    validated_patch.get("no_bgm") is False
                    or (validated_patch.get("bgm_mode") in {"single", "segmented"})
                ):
                    next_overrides["no_bgm"] = False
                    if next_overrides.get("bgm_mode") == "none":
                        has_segs = isinstance(next_overrides.get("bgm_segments"), list) and bool(next_overrides["bgm_segments"])
                        next_overrides["bgm_mode"] = "segmented" if has_segs else "single"

            next_bgm_config = self._normalize_bgm_config(
                next_overrides,
                base=self._default_bgm_config((current_resp.get("effective_plan") or {}).get("audio")),
            )
            next_bgm_config = self._validate_bgm_config_paths(
                project,
                next_bgm_config,
                require_exists=not next_bgm_config.get("no_bgm", False),
            )
            bgm_sha, asset_hashes = self._compute_bgm_confirm_and_assets(next_bgm_config, project.cut_dir(cut))
            now_iso = _utc_now_iso()

            persisted: dict[str, Any] = {
                "schema": _POLISH_STYLE_STATE_SCHEMA,
                "scene": current_resp["scene"],
                "pack_id": current_resp["pack_id"],
                "brand_id": current_resp["brand_id"],
                "tweaks": copy.deepcopy(current_resp["tweaks"]),
                "bgm_overrides": next_overrides,
                "bgm_config": next_bgm_config,
                "bgm_asset_hashes": asset_hashes,
                "bgm_confirm_sha256": bgm_sha,
                "bgm_confirmed": True,
                "no_bgm": bool(next_bgm_config.get("no_bgm", False)),
                "bgm_confirmed_at": now_iso,
                "updated_at": now_iso,
            }
            atomic_write_json(state_path, persisted)
            return self._build_style_state_response(project, persisted, cut=cut)

    def _resolve_speech_audio_for_preview(self, project: Project, *, cut: str = "default") -> Path:
        cut_dir = project.cut_dir(cut)
        handoff_path = cut_dir / "handoff.json"
        if handoff_path.is_file():
            try:
                handoff = read_json(handoff_path)
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                raise ValueError(f"handoff.json 无法读取，拒绝回退至原始底片试听: {exc}") from exc
            if not isinstance(handoff, dict):
                raise ValueError("handoff.json 格式非法，拒绝回退至原始底片试听")

            edited = handoff.get("edited") if isinstance(handoff.get("edited"), dict) else {}
            expected_sha = str(
                edited.get("sha256")
                or (handoff.get("fingerprints") or {}).get("edited_video_sha256")
                or ""
            ).strip()
            project_root = project.dir.resolve()

            # 1. 严格优先规范 handoff.edited.video_rel_path / audio_rel_path（与 orchestrator 一致）
            for rel_key in ("video_rel_path", "audio_rel_path"):
                raw_rel = edited.get(rel_key)
                if isinstance(raw_rel, str) and raw_rel.strip():
                    cand_path = Path(raw_rel.strip()).expanduser()
                    if not cand_path.is_absolute():
                        cand_path = (cut_dir / cand_path).resolve(strict=False)
                    else:
                        cand_path = cand_path.resolve(strict=False)
                    if not cand_path.is_relative_to(project_root):
                        raise ForbiddenError("handoff.json 引用的精剪媒体路径越出项目目录，已拒绝")
                    if cand_path.is_file():
                        if rel_key == "video_rel_path" and expected_sha:
                            actual_sha = file_sha256(cand_path)
                            if actual_sha != expected_sha:
                                raise ValueError(
                                    f"handoff 精剪媒体 SHA-256 校验失败（期望 {expected_sha[:12]}，实际 {actual_sha[:12]}），拒绝回退原片"
                                )
                        return cand_path

            # 2. 兼容旧版 artifacts 字段（同样限制在项目目录内）
            artifacts = handoff.get("artifacts") if isinstance(handoff.get("artifacts"), dict) else {}
            for key in ("edited_audio", "edited_video", "audio_path", "video_path"):
                cand_val = artifacts.get(key) or handoff.get(key)
                if isinstance(cand_val, str) and cand_val.strip():
                    cand_path = Path(cand_val.strip()).expanduser()
                    if not cand_path.is_absolute():
                        cand_path = (cut_dir / cand_path).resolve(strict=False)
                    else:
                        cand_path = cand_path.resolve(strict=False)
                    if cand_path.is_relative_to(project_root) and cand_path.is_file():
                        return cand_path

            # 存在 handoff.json 时严禁回退至未脱敏原片或 analysis_16k.wav
            raise ValueError("handoff.json 引用的精剪/脱敏媒体缺失，拒绝回退至未脱敏原始底片试听")

        exports_dir = project.cut_exports_dir(cut)
        if exports_dir.is_dir():
            for ext in ("*.wav", "*.m4a", "*.mp4", "*.mov"):
                matches = sorted(exports_dir.glob(ext), key=lambda p: p.stat().st_mtime, reverse=True)
                if matches:
                    return matches[0]

        analysis_wav = project.dir / "analysis_16k.wav"
        if analysis_wav.is_file():
            return analysis_wav

        if project.source_path and project.source_path.is_file():
            return project.source_path

        raise ValueError("未找到可用于试听的人声或源媒体文件，请先导入媒体或完成导出")

    def preview_polish_bgm_5s(
        self,
        project: Project,
        payload: dict[str, Any],
        *,
        cut: str = "default",
    ) -> dict[str, Any]:
        """经由 plugin_runner 调用 sfx_engine --action preview-5s 生成 5 秒带人声混听音频。"""
        if not isinstance(payload, dict):
            raise ValueError("请求体必须为 JSON 对象")

        current_state = self.get_polish_style_state(project, cut=cut)
        bgm_cfg = current_state["bgm_config"]
        effective_audio = (current_state.get("effective_plan") or {}).get("audio") or {}

        try:
            start_ms = max(0, int(payload.get("start_ms", 0)))
        except (TypeError, ValueError) as exc:
            raise ValueError("start_ms 必须为非负整数") from exc

        try:
            duration_ms = int(payload.get("duration_ms", 5000))
        except (TypeError, ValueError) as exc:
            raise ValueError("duration_ms 必须为整数") from exc
        duration_ms = max(1000, min(15000, duration_ms))

        gain_mode = str(payload.get("gain_mode") or bgm_cfg.get("gain_mode") or "static").strip().lower()
        if gain_mode not in _VALID_GAIN_MODES:
            raise ValueError(f"非法 gain_mode: {gain_mode!r}，允许 {sorted(_VALID_GAIN_MODES)}")

        try:
            bgm_volume_db = float(payload.get("bgm_volume_db", bgm_cfg.get("bgm_volume_db", -18.0)))
        except (TypeError, ValueError) as exc:
            raise ValueError("bgm_volume_db 必须为数值") from exc
        if not math.isfinite(bgm_volume_db) or not (-48.0 <= bgm_volume_db <= 0.0):
            raise ValueError("bgm_volume_db 必须在 [-48.0, 0.0] dB 范围内")

        no_bgm = bool(payload.get("no_bgm", bgm_cfg.get("no_bgm", False)))
        bgm_mode = str(payload.get("bgm_mode") or bgm_cfg.get("bgm_mode") or ("none" if no_bgm else "single")).strip().lower()
        if bgm_mode not in _VALID_BGM_MODES:
            raise ValueError(f"非法 bgm_mode: {bgm_mode!r}，允许 {sorted(_VALID_BGM_MODES)}")
        if bgm_mode == "none":
            no_bgm = True

        # 先做 P0-01 路径白名单强校验（在启动任何插件或 ffprobe/FFmpeg 之前拦截 403）
        raw_segments = payload.get("bgm_segments") if "bgm_segments" in payload else bgm_cfg.get("bgm_segments")
        validated_segments: list[dict[str, Any]] = []
        bgm_path_str: str | None = None

        if not no_bgm:
            if isinstance(raw_segments, list) and raw_segments:
                for idx, seg in enumerate(raw_segments):
                    if not isinstance(seg, dict):
                        raise ValueError(f"bgm_segments[{idx}] 必须为对象 (dict)")
                    seg_copy = copy.deepcopy(seg)
                    seg_path = self._validate_bgm_audio_path(
                        project,
                        seg_copy.get("track_path"),
                        field_name=f"bgm_segments[{idx}].track_path",
                        require_exists=True,
                    )
                    if seg_path is None:
                        raise ValueError(f"bgm_segments[{idx}].track_path 不能为空")
                    seg_copy["track_path"] = seg_path
                    validated_segments.append(seg_copy)

                # 按 [start_ms, start_ms + duration_ms) 选取命中的当前段作为向下兼容 bgm_path
                win_end = start_ms + duration_ms
                active_seg: dict[str, Any] | None = None
                for seg in validated_segments:
                    s0 = max(0, int(seg.get("start_ms", 0)))
                    s1 = int(seg["end_ms"]) if seg.get("end_ms") is not None else None
                    if s0 <= start_ms and (s1 is None or start_ms < s1):
                        active_seg = seg
                        break
                if active_seg is None:
                    for seg in validated_segments:
                        s0 = max(0, int(seg.get("start_ms", 0)))
                        s1 = int(seg["end_ms"]) if seg.get("end_ms") is not None else None
                        if s0 < win_end and (s1 is None or s1 > start_ms):
                            active_seg = seg
                            break
                if active_seg is not None:
                    bgm_path_str = active_seg["track_path"]
                    if "bgm_volume_db" not in payload:
                        for vk in ("volume_db", "base_volume_db", "gain_db"):
                            if isinstance(active_seg.get(vk), (int, float)) and not isinstance(active_seg.get(vk), bool):
                                bgm_volume_db = float(active_seg[vk])
                                break
            else:
                raw_bgm = payload.get("bgm_path") if "bgm_path" in payload else bgm_cfg.get("bgm_path")
                bgm_path_str = self._validate_bgm_audio_path(
                    project,
                    raw_bgm,
                    field_name="bgm_path",
                    require_exists=True,
                )

        speech_audio = self._resolve_speech_audio_for_preview(project, cut=cut)

        dry_windows = payload.get("dry_windows")
        if dry_windows is None:
            dry_windows = bgm_cfg.get("dry_windows") or []

        preview_dir = self._polish_bgm_preview_dir(project, cut=cut)
        preview_dir.mkdir(parents=True, exist_ok=True)
        receipts_dir = project.cut_dir(cut) / "polish" / "_bgm_preview_receipts"
        receipts_dir.mkdir(parents=True, exist_ok=True)
        token = uuid.uuid4().hex[:10]
        filename = f"preview_5s_{token}.m4a"
        out_audio_path = preview_dir / filename
        receipt_path = receipts_dir / f"preview_5s_{token}.receipt.json"
        work_dir = receipts_dir / f"_work_{token}"

        plugin_payload: dict[str, Any] = {
            "speech_audio": str(speech_audio),
            "bgm_path": bgm_path_str,
            "bgm_segments": validated_segments if validated_segments else None,
            "no_bgm": no_bgm,
            "bgm_mode": "none" if no_bgm else bgm_mode,
            "start_ms": start_ms,
            "duration_ms": duration_ms,
            "gain_mode": gain_mode,
            "bgm_volume_db": bgm_volume_db,
            "dry_windows": dry_windows,
            "target_lufs": float(effective_audio.get("target_lufs", -16.0)),
            "true_peak_dbtp": float(effective_audio.get("true_peak_dbtp", -1.0)),
            "outro_fade_sec": float(effective_audio.get("outro_fade_sec", 1.2)),
            "output_path": str(out_audio_path),
            "work_dir": str(work_dir),
        }

        plugin_res = run_plugin(
            "sfx_engine",
            ["--action", "preview-5s"],
            input_payload=plugin_payload,
            output_path=receipt_path,
            repo_root=_REPO_ROOT,
        )
        shutil.rmtree(work_dir, ignore_errors=True)
        if not plugin_res.ok or not out_audio_path.is_file():
            err_msg = (
                plugin_res.error.get("message")
                if isinstance(plugin_res.error, dict) and plugin_res.error.get("message")
                else "5 秒人声混听生成失败"
            )
            raise RuntimeError(f"sfx_engine preview-5s 失败: {err_msg}")

        out_data = plugin_res.output_data or {}
        audio_url = f"/api/projects/{project.id}/polish/bgm-preview/{filename}?cut={cut}"
        return {
            "ok": True,
            "filename": filename,
            "audio_url": audio_url,
            "start_ms": start_ms,
            "duration_ms": duration_ms,
            "gain_mode": gain_mode,
            "bgm_volume_db": bgm_volume_db,
            "no_bgm": no_bgm,
            "bgm_filename": Path(bgm_path_str).name if bgm_path_str else None,
            "measured_lufs": out_data.get("measured_lufs"),
            "measured_tp_dbtp": out_data.get("measured_tp_dbtp"),
        }

    def get_polish_status(self, project: Project, *, cut: str = "default") -> dict[str, Any]:
        resolved = project.resolve_cut(cut)
        status_path = resolved.polish_dir / "studio_polish_status.json"
        style_state = self.get_polish_style_state(project, cut=resolved.cut_name)
        return read_polish_status(
            project,
            cut=resolved.cut_name,
            status_path=status_path,
            style_state=style_state,
            resolved_cut=resolved,
        )

    def start_polish_handoff(
        self,
        project: Project,
        payload: dict[str, Any],
        *,
        cut: str = "default",
    ) -> dict[str, Any]:
        return start_polish_handoff_job(
            project,
            payload,
            cut=cut,
            repo_root=_REPO_ROOT,
            state_lock=self._lock,
            polish_threads=self._polish_threads,
            polish_active=self._polish_active,
            get_style_state_fn=lambda proj, cname: self.get_polish_style_state(proj, cut=cname),
            get_polish_status_fn=lambda proj, cname: self.get_polish_status(proj, cut=cname),
            validate_brand_id_fn=self._validate_safe_brand_id,
            redact_error_fn=_redact_known_secrets,
            conflict_error_cls=ConflictError,
            orchestrator_cls=PolishOrchestrator,
            plan_broll_fn=plan_broll,
        )

    # ---------- AI ----------
    def start_ai(self, project: Project, payload: dict[str, Any], *, cut: str = "default") -> dict[str, Any]:
        project.read_edl(cut)
        mode = str(payload.get("mode") or "koubo_tighten")
        if mode in RETIRED_AI_MODES:
            raise GoneError(f"{mode} 已并入 AI 出剪辑方案")
        if mode not in AI_MODES:
            raise ValueError(f"未知 AI 模式：{mode}")
        if not self.selector.available():
            raise ValueError("缺少 LLM API Key，无法运行 AI 选段")
        if not project.transcript_ready():
            raise ValueError("字幕尚未就绪")
        with self._lock:
            thread = self._ai_threads.get(f"{project.id}:{cut}:{mode}")
            if thread and thread.is_alive():
                raise ValueError("该模式的 AI 任务已在运行")
        brief = str(payload.get("brief") or "")
        target_duration = str(payload.get("target_duration") or "")
        self._set_ai_state(project, mode, {"status": "running", "started_at": time.strftime("%H:%M:%S")})

        def _run() -> None:
            try:
                transcript = load_transcript(project.transcript_path)
                suggestion = self.selector.suggest(transcript, mode, brief=brief, target_duration=target_duration)
                path = save_suggestion(project.ai_dir, suggestion)
                self._set_ai_state(
                    project,
                    mode,
                    {
                        "status": "done",
                        "file": str(path),
                        "warnings": suggestion.warnings,
                        "completed_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    },
                )
            except Exception as exc:  # noqa: BLE001 - AI 线程异常落回 state 供前端展示。
                logger.exception("ai %s/%s failed", project.id, mode)
                self._set_ai_state(project, mode, {"status": "error", "error": _redact_known_secrets(str(exc))})

        thread = threading.Thread(target=_run, daemon=True, name=f"ai-{project.id}-{cut}-{mode}")
        with self._lock:
            self._ai_threads[f"{project.id}:{cut}:{mode}"] = thread
        thread.start()
        return {"ok": True, "mode": mode, "status": "running"}

    def ai_suggestion(self, project: Project, mode: str, *, cut: str = "default") -> dict[str, Any]:
        project.read_edl(cut)
        if mode == FILLER_SWEEP_MODE:
            return self.filler_sweep_report(project, cut=cut)
        if mode in RETIRED_AI_MODES:
            raise GoneError(f"{mode} 已并入 AI 出剪辑方案")
        entry = (project.read_state().get("ai") or {}).get(mode) or {}
        if entry.get("status") != "done" or not entry.get("file"):
            return {"mode": mode, "status": entry.get("status", "idle"), "error": entry.get("error")}
        payload = read_json(Path(entry["file"]))
        payload["status"] = "done"
        return payload

    def _auto_ai(self, project: Project) -> None:
        """ASR 完成后自动跑一次口播精剪；成功且用户尚未手动选择时，作为默认勾选。"""
        if not self.selector.available():
            raise RuntimeError("缺少 LLM API Key")
        transcript = load_transcript(project.transcript_path)
        suggestion = self.selector.suggest(transcript, "koubo_tighten")
        path = save_suggestion(project.ai_dir, suggestion)
        self._set_ai_state(
            project,
            "koubo_tighten",
            {"status": "done", "file": str(path), "warnings": suggestion.warnings, "auto": True},
        )
        if not project.read_edl("default"):
            keeps = set(suggestion.payload.get("keep_segment_ids") or [])
            reasons = {item["segment_id"]: item for item in suggestion.payload.get("decisions") or []}
            rows = [
                {"id": segment.id, "checked": segment.id in keeps, "text": segment.text}
                for segment in transcript.segments
            ]
            auto_edl: dict[str, Any] = {
                "rows": rows,
                "source": "auto_ai",
                "reasons_available": bool(reasons),
            }
            current_sha = self._transcript_sha256(project)
            if current_sha:
                auto_edl["transcript_sha256"] = current_sha
            project.write_edl("default", auto_edl)

    # ---------- 内部 ----------
    def _filler_sweep_rows(
        self,
        project: Project,
        *,
        cut: str,
    ) -> list[dict[str, Any]]:
        transcript = load_transcript(project.transcript_path)
        editor = build_editor_state(
            transcript,
            transcript_path=str(project.transcript_path),
            source_video=self._source_str(project),
        )
        rows = editor["rows"]
        self._apply_saved_selection(project, rows, cut=cut)
        return [
            row
            for row in rows
            if row.get("checked")
            and row.get("has_word_timestamps")
            and row.get("tokens")
        ]

    def _parse_filler_sweep(
        self,
        raw: Any,
        rows: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], int]:
        if not isinstance(raw, dict) or not isinstance(raw.get("cuts"), list):
            raise ValueError("AI 气口复核返回值必须包含 cuts 数组")

        rows_by_id = {str(row["id"]): row for row in rows}
        occupied_parts_by_id = {
            segment_id: self._filler_sweep_occupied_parts(row)
            for segment_id, row in rows_by_id.items()
        }
        base_occupied_by_id = {
            segment_id: trim_occ | cuts_occ
            for segment_id, (trim_occ, cuts_occ) in occupied_parts_by_id.items()
        }
        occupied_by_id = {
            segment_id: set(occupied)
            for segment_id, occupied in base_occupied_by_id.items()
        }
        coverage_by_id: dict[str, set[int]] = {
            segment_id: set()
            for segment_id in rows_by_id
        }
        blocked_segment_ids: set[str] = set()
        suggestions: list[dict[str, Any]] = []
        dropped = 0

        for item in raw["cuts"]:
            if not isinstance(item, dict):
                dropped += 1
                continue
            segment_id = str(item.get("segment_id") or "")
            row = rows_by_id.get(segment_id)
            if row is None or segment_id in blocked_segment_ids:
                dropped += 1
                continue
            span_text = item.get("span_text")
            if not isinstance(span_text, str) or not span_text:
                dropped += 1
                continue

            tokens = row["tokens"]
            matched = sanitize_cut(
                tokens,
                span_text,
                occupied=occupied_by_id[segment_id],
            )
            if matched is None:
                dropped += 1
                continue
            start_token, end_token = matched
            if start_token == 0 and end_token == len(tokens) - 1:
                dropped += 1
                continue

            token_indexes = set(range(start_token, end_token + 1))
            occupied_by_id[segment_id].update(token_indexes)
            coverage_by_id[segment_id].update(token_indexes)
            suggestions.append(
                {
                    "segment_id": segment_id,
                    "start_token": start_token,
                    "end_token": end_token,
                    "kind": "ai",
                    "text": join_tokens(tokens[start_token : end_token + 1]),
                }
            )
            if len(coverage_by_id[segment_id]) * 2 <= len(tokens):
                continue

            removed_count = sum(
                1
                for suggestion in suggestions
                if suggestion["segment_id"] == segment_id
            )
            suggestions = [
                suggestion
                for suggestion in suggestions
                if suggestion["segment_id"] != segment_id
            ]
            dropped += removed_count
            blocked_segment_ids.add(segment_id)

        if suggestions:
            grouped_by_seg: dict[str, list[dict[str, Any]]] = {}
            seg_order: list[str] = []
            for suggestion in suggestions:
                sid = str(suggestion["segment_id"])
                if sid not in grouped_by_seg:
                    grouped_by_seg[sid] = []
                    seg_order.append(sid)
                grouped_by_seg[sid].append(suggestion)

            final_suggestions: list[dict[str, Any]] = []
            for sid in seg_order:
                row = rows_by_id[sid]
                tokens = row["tokens"]
                trim_occ, cuts_occ = occupied_parts_by_id[sid]
                base_occupied = base_occupied_by_id[sid]
                resolved_spans = _resolve_post_cut_duplicates(tokens, grouped_by_seg[sid])
                seg_suggestions: list[dict[str, Any]] = []
                seg_occupied: set[int] = set(base_occupied)
                seg_coverage: set[int] = set()
                for span in resolved_spans:
                    if not isinstance(span, dict):
                        dropped += 1
                        continue
                    try:
                        st = int(span["start_token"])
                        en = int(span["end_token"])
                    except (KeyError, TypeError, ValueError):
                        dropped += 1
                        continue
                    if st > en:
                        st, en = en, st
                    if st < 0 or en >= len(tokens):
                        dropped += 1
                        continue
                    if st == 0 and en == len(tokens) - 1:
                        dropped += 1
                        continue
                    span_indexes = set(range(st, en + 1))
                    # 扩张后严禁侵入既有 trim/cuts 或与同句其他建议重叠
                    if span_indexes & seg_occupied:
                        dropped += 1
                        continue
                    seg_occupied.update(span_indexes)
                    seg_coverage.update(span_indexes)
                    seg_suggestions.append(
                        {
                            "segment_id": sid,
                            "start_token": st,
                            "end_token": en,
                            "kind": "ai",
                            "text": join_tokens(tokens[st : en + 1]),
                        }
                    )
                if not seg_suggestions:
                    continue
                active_token_count = len(tokens) - len(trim_occ)
                total_active_cuts = seg_coverage | (cuts_occ - trim_occ)
                # 扩张后重验总删词覆盖率 <= 50% 守卫，并严禁删光全部幸存词
                if (
                    len(seg_coverage) * 2 > len(tokens)
                    or (active_token_count > 0 and len(total_active_cuts) * 2 > active_token_count)
                    or len(seg_occupied) >= len(tokens)
                ):
                    dropped += len(seg_suggestions)
                    continue
                final_suggestions.extend(seg_suggestions)
            suggestions = final_suggestions

        return suggestions, dropped

    @staticmethod
    def _filler_sweep_occupied_parts(row: dict[str, Any]) -> tuple[set[int], set[int]]:
        token_count = len(row.get("tokens") or [])
        trim_occupied: set[int] = set()
        cuts_occupied: set[int] = set()
        if token_count <= 0:
            return trim_occupied, cuts_occupied

        trim = row.get("trim")
        if isinstance(trim, dict):
            try:
                trim_start = int(trim.get("start_token", 0))
                trim_end = int(trim.get("end_token", token_count - 1))
            except (TypeError, ValueError):
                trim_start, trim_end = 0, token_count - 1
            trim_start = max(0, trim_start)
            trim_end = min(token_count - 1, trim_end)
            if trim_start <= trim_end:
                trim_occupied.update(range(0, trim_start))
                trim_occupied.update(range(trim_end + 1, token_count))

        for cut in row.get("cuts") or []:
            if not isinstance(cut, dict):
                continue
            try:
                start = int(cut.get("start_token"))
                end = int(cut.get("end_token"))
            except (TypeError, ValueError):
                continue
            if start > end:
                start, end = end, start
            start = max(0, min(token_count - 1, start))
            end = max(0, min(token_count - 1, end))
            cuts_occupied.update(range(start, end + 1))
        return trim_occupied, cuts_occupied

    @staticmethod
    def _filler_sweep_occupied_tokens(row: dict[str, Any]) -> set[int]:
        trim_occ, cuts_occ = StudioApplication._filler_sweep_occupied_parts(row)
        return trim_occ | cuts_occ

    def _corrections_path(self) -> Path:
        return self.workspace.root / "_settings" / "corrections.json"

    def _quality_rows(self, project: Project, *, cut: str = "default") -> list[dict[str, Any]]:
        """以 transcript 的时间/token 为底，叠加 selection 的当前文字。"""
        if not project.transcript_path.is_file():
            raise ValueError("字幕尚未就绪")
        transcript = read_json(project.transcript_path)
        segments = transcript.get("segments")
        if not isinstance(segments, list):
            raise ValueError("transcript.json 的 segments 必须是数组")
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

    def _reference_path(self, project: Project) -> Path | None:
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

    @staticmethod
    def _reference_target(project: Project, filename: str) -> Path:
        safe_name = Path(filename).name
        suffix = Path(safe_name).suffix
        if not safe_name or suffix.lower() not in {".srt", ".vtt"}:
            raise ValueError("参考字幕只支持 SRT/VTT")
        return project.dir / f"reference{suffix}"

    def _known_quality_terms(self) -> list[str]:
        try:
            vocabulary = self.vocabulary()
        except (ValueError, VocabularyError) as exc:
            logger.warning("quality AI: vocabulary unavailable: %s", exc)
            return []
        return [
            str(item["text"])
            for item in vocabulary.get("items") or []
            if isinstance(item, dict) and item.get("text")
        ]

    def _correction_rows(
        self,
        project: Project,
        *,
        cut: str = "default",
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        selection = project.read_edl(cut)
        if selection:
            if not isinstance(selection, dict):
                raise ValueError("EDL 必须是 JSON 对象")
            rows = selection.get("rows")
            if not isinstance(rows, list):
                raise ValueError("EDL 的 rows 必须是数组")
            return rows, selection

        rows = self.editor_state(project, cut=cut)["rows"]
        return rows, {"rows": rows}

    def _ai_overview(self, project: Project) -> dict[str, Any]:
        state = project.read_state().get("ai") or {}
        overview: dict[str, Any] = {"available": self.selector.available(), "modes": {}}
        for mode in [*AI_MODES, FILLER_SWEEP_MODE]:
            entry = dict(state.get(mode) or {})
            entry.pop("file", None)
            overview["modes"][mode] = entry or {"status": "idle"}
        return overview

    @staticmethod
    def _build_token_text_spans(
        tokens: list[Any],
        *,
        skip_indices: set[int] | None = None,
    ) -> tuple[str, list[tuple[int, int, int, str]]]:
        spans: list[tuple[int, int, int, str]] = []
        joined_parts: list[str] = []
        joined_len = 0
        prev_non_empty = ""
        skipped = skip_indices or set()
        for idx, tok in enumerate(tokens):
            if idx in skipped or not isinstance(tok, dict):
                continue
            t = str(tok.get("text") or "")
            if (
                t
                and prev_non_empty
                and prev_non_empty[-1].isascii()
                and prev_non_empty[-1].isalnum()
                and t[0].isascii()
                and t[0].isalnum()
            ):
                joined_parts.append(" ")
                joined_len += 1
            start = joined_len
            joined_parts.append(t)
            joined_len += len(t)
            spans.append((idx, start, joined_len, t))
            if t:
                prev_non_empty = t
        return "".join(joined_parts), spans

    @staticmethod
    def _pick_insert_anchor(
        spans: list[tuple[int, int, int, str]],
        pos: int,
    ) -> tuple[int, int, int, str]:
        for sp in spans:
            if sp[1] < pos < sp[2]:
                return sp
        for sp in spans:
            if sp[1] == pos and sp[2] > sp[1]:
                return sp
        for sp in reversed(spans):
            if sp[2] == pos and sp[2] > sp[1]:
                return sp
        for sp in spans:
            if sp[1] >= pos and sp[2] > sp[1]:
                return sp
        for sp in reversed(spans):
            if sp[2] <= pos and sp[2] > sp[1]:
                return sp
        return spans[0] if pos <= 0 else spans[-1]

    @staticmethod
    def _sync_row_tokens_with_text(row: dict[str, Any], next_text: str) -> None:
        """用 SequenceMatcher 按操作块局部将句级改字投影回 row['tokens']，保住中间词与已删词槽位。"""
        tokens = row.get("tokens")
        if not isinstance(tokens, list) or not tokens:
            return
        target = str(next_text or "")
        struck = StudioApplication._filler_sweep_occupied_tokens(row)
        joined_all, all_spans = StudioApplication._build_token_text_spans(tokens)
        if not all_spans:
            return

        if struck:
            joined_kept, kept_spans = StudioApplication._build_token_text_spans(
                tokens,
                skip_indices=struck,
            )
            if (
                joined_kept == target
                or "".join(joined_kept.split()) == "".join(target.split())
                or joined_all == target
                or "".join(joined_all.split()) == "".join(target.split())
            ):
                return
            if not kept_spans:
                return
            sm_kept = SequenceMatcher(None, joined_kept, target, autojunk=False)
            sm_all = SequenceMatcher(None, joined_all, target, autojunk=False)
            use_all = False
            all_opcodes: list[tuple[str, int, int, int, int]] = []
            if sm_all.ratio() > sm_kept.ratio():
                all_opcodes = sm_all.get_opcodes()
                kept_opcodes = sm_kept.get_opcodes()
                struck_spans = [sp for sp in all_spans if sp[0] in struck]
                touches_struck = False
                for tag, i1, i2, _j1, _j2 in all_opcodes:
                    if tag == "equal":
                        continue
                    if tag == "insert":
                        anchor = StudioApplication._pick_insert_anchor(all_spans, i1)
                        if anchor[0] in struck:
                            touches_struck = True
                            break
                    elif any(sp[2] > i1 and sp[1] < i2 for sp in struck_spans):
                        touches_struck = True
                        break
                if not touches_struck:
                    all_deleted_kept = sum(
                        1
                        for tag, i1, i2, _j1, _j2 in all_opcodes
                        if tag == "delete"
                        for sp in all_spans
                        if sp[0] not in struck and sp[2] > sp[1] and sp[1] >= i1 and sp[2] <= i2
                    )
                    kept_deleted_kept = sum(
                        1
                        for tag, i1, i2, _j1, _j2 in kept_opcodes
                        if tag == "delete"
                        for sp in kept_spans
                        if sp[2] > sp[1] and sp[1] >= i1 and sp[2] <= i2
                    )
                    if all_deleted_kept <= kept_deleted_kept:
                        use_all = True
            if use_all:
                joined, active_spans, opcodes = joined_all, all_spans, all_opcodes
            else:
                joined, active_spans, opcodes = joined_kept, kept_spans, sm_kept.get_opcodes()
        else:
            if joined_all == target or "".join(joined_all.split()) == "".join(target.split()):
                return
            joined = joined_all
            active_spans = all_spans
            opcodes = SequenceMatcher(None, joined, target, autojunk=False).get_opcodes()

        pieces: dict[int, list[str]] = {sp[0]: [] for sp in active_spans}
        for tag, i1, i2, j1, j2 in opcodes:
            if tag == "equal":
                for tok_idx, s_start, s_end, _t in active_spans:
                    if s_end <= i1 or s_start >= i2:
                        continue
                    ov_start = max(i1, s_start)
                    ov_end = min(i2, s_end)
                    if ov_end > ov_start:
                        pieces[tok_idx].append(joined[ov_start:ov_end])
            elif tag == "delete":
                continue
            elif tag == "insert":
                new_chunk = target[j1:j2]
                if not new_chunk:
                    continue
                anchor = StudioApplication._pick_insert_anchor(active_spans, i1)
                pieces[anchor[0]].append(new_chunk)
            elif tag == "replace":
                new_chunk = target[j1:j2]
                affected = [sp for sp in active_spans if sp[2] > i1 and sp[1] < i2]
                if not affected:
                    if new_chunk:
                        anchor = StudioApplication._pick_insert_anchor(active_spans, i1)
                        pieces[anchor[0]].append(new_chunk)
                    continue
                if i2 - i1 == len(new_chunk):
                    can_map_one_to_one = True
                    cursor = i1
                    for _tok_idx, s_start, s_end, _t in affected:
                        ov_start = max(i1, s_start)
                        ov_end = min(i2, s_end)
                        if ov_start > cursor and new_chunk[cursor - i1 : ov_start - i1].strip():
                            can_map_one_to_one = False
                            break
                        cursor = max(cursor, ov_end)
                    if can_map_one_to_one and cursor < i2:
                        if new_chunk[cursor - i1 : i2 - i1].strip():
                            can_map_one_to_one = False
                    if can_map_one_to_one:
                        for tok_idx, s_start, s_end, _t in affected:
                            ov_start = max(i1, s_start)
                            ov_end = min(i2, s_end)
                            if ov_end > ov_start:
                                pieces[tok_idx].append(new_chunk[ov_start - i1 : ov_end - i1])
                        continue
                # 局部不等长替换：仅作用于本 opcode 覆盖的 token，避免置空两处改动之间的中间 token
                pieces[affected[0][0]].append(new_chunk)

        for tok_idx, parts in pieces.items():
            tokens[tok_idx]["text"] = "".join(parts)

    def _apply_saved_selection(
        self,
        project: Project,
        rows: list[dict[str, Any]],
        *,
        cut: str = "default",
    ) -> dict[str, Any]:
        saved_edl = project.read_edl(cut)
        decisions = self._koubo_decisions(project)
        current_sha = self._transcript_sha256(project)
        edl_sha = saved_edl.get("transcript_sha256") if isinstance(saved_edl, dict) else None
        if (
            saved_edl
            and current_sha
            and isinstance(edl_sha, str)
            and edl_sha
            and edl_sha != current_sha
        ):
            # 转写指纹已变化，重建干净 EDL，避免旧分句文本/词级索引错套新字幕。
            rebuilt: dict[str, Any] = {
                "rows": [
                    {"id": row["id"], "checked": True, "text": row["text"]}
                    for row in rows
                ],
                "order": [],
                "transcript_sha256": current_sha,
                "transcript_reset": True,
                "reset_reason": "transcript_sha256_mismatch",
            }
            for meta_key in ("label", "brief", "pacing", "gap_compact"):
                if meta_key in saved_edl:
                    rebuilt[meta_key] = saved_edl[meta_key]
            project.write_edl(cut, rebuilt)
            clip_plan_path = project.cut_clip_plan_path(cut)
            if clip_plan_path.is_file():
                clip_plan_path.unlink(missing_ok=True)
            for row in rows:
                row["checked"] = True
            saved_edl = rebuilt
        elif saved_edl:
            saved = {str(row.get("id")): row for row in (saved_edl.get("rows") or [])}
            ordered_ids = set(saved_edl.get("order") or [])
            for row in rows:
                update = saved.get(row["id"])
                if update is not None:
                    row["checked"] = (
                        row["id"] in ordered_ids
                        if ordered_ids
                        else bool(update.get("checked", row["checked"]))
                    )
                    row["text"] = str(update.get("text", row["text"]))
                    if update.get("trim"):
                        row["trim"] = copy.deepcopy(update["trim"])
                    if update.get("nudge"):
                        row["nudge"] = copy.deepcopy(update["nudge"])
                    if "cuts" in update:
                        row["cuts"] = copy.deepcopy(update["cuts"])
                    self._sync_row_tokens_with_text(row, row["text"])
                    role = update.get("role")
                    if role in EDL_ROLES:
                        row["role"] = role
                    if isinstance(update.get("locked"), bool):
                        row["locked"] = update["locked"]
        for row in rows:
            decision = decisions.get(row["id"])
            if decision:
                row["ai_keep"] = decision.get("keep")
                row["ai_reason"] = decision.get("reason")
                row["ai_labels"] = decision.get("labels") or []
        return saved_edl

    def _topic_slicing_topic(self, project: Project, topic_id: str) -> dict[str, Any]:
        suggestions = sorted(
            (path for path in project.ai_dir.glob("topic_slicing-*.json") if path.is_file()),
            key=lambda path: path.stat().st_mtime_ns,
            reverse=True,
        )
        if not suggestions:
            raise ValueError("没有可用的 topic_slicing 建议")
        payload = read_json(suggestions[0])
        for topic in payload.get("topics") or []:
            if isinstance(topic, dict) and str(topic.get("topic_id") or "") == topic_id:
                return topic
        raise ValueError(f"topic_slicing 建议中不存在主题：{topic_id}")

    def _koubo_decisions(self, project: Project) -> dict[str, dict[str, Any]]:
        entry = (project.read_state().get("ai") or {}).get("koubo_tighten") or {}
        if entry.get("status") != "done" or not entry.get("file"):
            return {}
        try:
            payload = read_json(Path(entry["file"]))
        except (OSError, json.JSONDecodeError):
            return {}
        return {str(item.get("segment_id")): item for item in payload.get("decisions") or []}

    def _set_ai_state(self, project: Project, mode: str, entry: dict[str, Any]) -> None:
        state = project.read_state()
        ai_state = state.get("ai") or {}
        ai_state[mode] = entry
        if entry.get("status") == "done" and state.get("ai_warning"):
            # 之前自动 AI 失败留下的警告在任一 AI 运行成功后即失效，随手清掉，
            # 否则编辑器每次加载都会复播旧错误。
            project.update_state(ai=ai_state, ai_warning=None)
        else:
            project.update_state(ai=ai_state)

    def _source_str(self, project: Project) -> str | None:
        source = project.source_path
        return str(source) if source else None

    def _transcript_with_source(self, project: Project, *, cut: str = "default"):
        if project.transcript_path.is_file() and is_within_root(project.transcript_path, self.workspace.root):
            transcript = load_transcript(project.transcript_path)
        else:
            transcript, _ = self._load_transcript_for_project(project, cut=cut)
            if not transcript.segments:
                raise ValueError("项目缺少可用转写数据（transcript.json 与 handoff.json 均缺失），无法保存或导出")
        source = self._source_str(project)
        if source:
            transcript = type(transcript)(
                source_video=source,
                duration_ms=transcript.duration_ms,
                selected_segment_ids=transcript.selected_segment_ids,
                segments=transcript.segments,
            )
        return transcript

    def _frames(self, project: Project, strategy: str) -> list[AudioFrame]:
        if strategy not in FRAME_STRATEGIES:
            return []
        return self._frames_for(project)

    def _frames_for(self, project: Project) -> list[AudioFrame]:
        cached = self._frames_cache.get(project.id)
        if cached is not None:
            return cached
        wav = project.analysis_wav_path
        if not wav.exists():
            raise ValueError("分析音频缺失，请先重跑流水线")
        frames = load_rms_frames(wav, frame_ms=10)
        self._frames_cache[project.id] = frames
        return frames

    def rms_slice(
        self,
        project: Project,
        start_ms: int,
        end_ms: int,
        *,
        cut: str = "default",
    ) -> dict[str, Any]:
        """给微调面板的波形条：区间内 10ms 步长的归一化 RMS。"""
        project.read_edl(cut)
        if end_ms <= start_ms:
            raise ValueError("end_ms 必须大于 start_ms")
        if end_ms - start_ms > 120_000:
            raise ValueError("波形区间过长（上限 120s）")
        frames = [
            frame for frame in self._frames_for(project)
            if frame.start_ms >= start_ms - 10 and frame.start_ms < end_ms
        ]
        amplitudes = [10 ** (frame.rms_db / 20) for frame in frames]
        peak = max(amplitudes, default=0.0) or 1.0
        return {
            "start_ms": frames[0].start_ms if frames else start_ms,
            "end_ms": end_ms,
            "step_ms": 10,
            "values": [round(value / peak, 4) for value in amplitudes],
        }

    def _try_frames_for(self, project: Project) -> list[AudioFrame] | None:
        if not project.analysis_wav_path.is_file():
            return None
        try:
            return self._frames_for(project)
        except (OSError, ValueError):
            return None

    def _annotate_rows_cutability(
        self,
        project: Project,
        rows: list[dict[str, Any]],
        *,
        transcript: Transcript | None = None,
    ) -> dict[str, int]:
        frames = self._try_frames_for(project)
        if not frames or not rows:
            return {"audio_cut": 0, "subtitle_only": 0, "forced": 0}
        segs_by_id = {seg.id: seg for seg in transcript.segments} if transcript is not None else {}
        targets: list[dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, dict) or not row.get("cuts"):
                continue
            if row.get("tokens"):
                targets.append(row)
            elif segs_by_id:
                seg = segs_by_id.get(str(row.get("id") or ""))
                if seg is not None and seg.valid_tokens:
                    targets.append(
                        {
                            "id": row.get("id"),
                            "cuts": row["cuts"],
                            "tokens": [
                                {"text": tok.text, "start_ms": tok.start_ms, "end_ms": tok.end_ms}
                                for tok in seg.valid_tokens
                            ],
                        }
                    )
        if not targets:
            return {"audio_cut": 0, "subtitle_only": 0, "forced": 0}
        return _annotate_row_cuts_cutability(
            targets,
            frames,
            min_duration_ms=120,
            min_valley_contrast_db=12.0,
        )

    def audition_slice(
        self,
        project: Project,
        payload: dict[str, Any],
        *,
        cut: str = "default",
    ) -> tuple[bytes, dict[str, Any]]:
        """Stage 2 服务端无缝音频预听：单遍 FFmpeg atrim + 10ms qsin 等功率淡化 + 轻量磁盘缓存。"""
        saved_edl = project.read_edl(cut)

        # 1. 严格沿用 _route_media_source 同款源媒体安全校验
        source = project.source_path
        if not source:
            raise NotFoundError("源媒体不存在")
        try:
            resolved_source = source.expanduser().resolve(strict=False)
        except OSError as exc:
            raise ForbiddenError("源媒体路径解析失败，已拒绝访问") from exc
        if resolved_source.suffix.lower() not in _ALLOWED_SOURCE_MEDIA_EXTENSIONS:
            raise ForbiddenError("源媒体后缀不在安全音视频白名单内，已拒绝读取")
        if not self._is_authorized_source_media(project, resolved_source):
            raise ForbiddenError("源媒体路径越出授权目录边界，已拒绝读取")
        if not resolved_source.is_file():
            raise NotFoundError("源媒体不存在")

        # 2. 参数解析与越界校验
        raw_start = payload.get("start_ms")
        raw_end = payload.get("end_ms")
        if isinstance(raw_start, bool) or not isinstance(raw_start, (int, float)):
            raise ValueError("start_ms 必须是整数毫秒")
        if isinstance(raw_end, bool) or not isinstance(raw_end, (int, float)):
            raise ValueError("end_ms 必须是整数毫秒")
        start_f = float(raw_start)
        end_f = float(raw_end)
        if not math.isfinite(start_f):
            raise ValueError("start_ms 必须是有限数字")
        if not math.isfinite(end_f):
            raise ValueError("end_ms 必须是有限数字")
        start_ms = int(round(start_f))
        end_ms = int(round(end_f))
        if start_ms < 0:
            raise ValueError("start_ms 不能为负数")
        if end_ms <= start_ms:
            raise ValueError("end_ms 必须大于 start_ms")

        raw_pad = payload.get("pad_ms", 0)
        if raw_pad is None:
            raw_pad = 0
        if isinstance(raw_pad, bool) or not isinstance(raw_pad, (int, float)):
            raise ValueError("pad_ms 必须是数字")
        pad_f = float(raw_pad)
        if not math.isfinite(pad_f):
            raise ValueError("pad_ms 必须是有限数字")
        pad_ms = int(round(pad_f))
        if pad_ms < 0 or pad_ms > _AUDITION_MAX_PAD_MS:
            raise ValueError(f"pad_ms 必须在 0–{_AUDITION_MAX_PAD_MS}ms 之间")

        mode = str(payload.get("mode") or "edited").strip().lower()
        if mode not in {"edited", "original"}:
            raise ValueError("mode 必须是 edited 或 original")

        rows_in = payload.get("rows")
        if rows_in is not None and not isinstance(rows_in, list):
            raise ValueError("rows 必须是数组")
        order_in = payload.get("order")
        if order_in is not None and not isinstance(order_in, list):
            raise ValueError("order 必须是数组")

        win_start_ms = max(0, start_ms - pad_ms)
        win_end_ms = end_ms + pad_ms
        if win_end_ms - win_start_ms > _AUDITION_MAX_WINDOW_MS:
            raise ValueError(f"预听窗口过长（上限 {_AUDITION_MAX_WINDOW_MS // 1000}s）")

        media_duration_ms = self._resolve_media_duration_ms(project, resolved_source)
        if media_duration_ms is not None and media_duration_ms > 0:
            if start_ms >= media_duration_ms:
                raise ValueError("start_ms 超出源媒体总时长")
            win_end_ms = min(win_end_ms, media_duration_ms)
            if win_end_ms <= win_start_ms:
                raise ValueError("有效预听区间为空")

        # 3. 计算落在 [win_start_ms, win_end_ms] 内的有效音频切片区间
        if mode == "original":
            clipped_ranges = [(win_start_ms, win_end_ms)]
        else:
            plan_ranges = self._resolve_audition_edited_ranges(
                project,
                cut=cut,
                saved_edl=saved_edl,
                live_rows=rows_in,
                live_order=order_in,
                requested_strategy=payload.get("strategy"),
            )
            clipped_ranges = _clip_ranges_to_window(plan_ranges, win_start_ms, win_end_ms)
            if not clipped_ranges:
                raise ValueError("预听窗口内没有有效保留音频片段")

        if len(clipped_ranges) > _AUDITION_MAX_SEGMENTS:
            raise ValueError(
                f"预听窗口内切片段数过多（{len(clipped_ranges)} 段，上限 {_AUDITION_MAX_SEGMENTS} 段），请缩小预听范围"
            )
        total_synth_ms = sum(e - s for s, e in clipped_ranges)
        if total_synth_ms > _AUDITION_MAX_TOTAL_DURATION_MS:
            raise ValueError(
                f"预听合成总时长过长（{total_synth_ms}ms，上限 {_AUDITION_MAX_TOTAL_DURATION_MS}ms），请缩小预听范围"
            )

        # 4. 按 (source_mtime, ranges_hash) 命中项目级轻量磁盘缓存（加锁 + 防 symlink + 先读后驱逐）
        cache_dir = project.dir / ".audition_cache"
        source_stat = resolved_source.stat()
        cache_key = canonical_sha256(
            {
                "v": 2,
                "source": str(resolved_source),
                "mtime_ns": source_stat.st_mtime_ns,
                "size": source_stat.st_size,
                "ranges": [[s, e] for s, e in clipped_ranges],
            }
        )[:24]
        cache_wav = cache_dir / f"{cache_key}.wav"
        cache_meta = cache_dir / f"{cache_key}.json"
        cache_lock = _audition_cache_lock(cache_dir)

        with cache_lock:
            cached = _try_read_audition_cache(
                project.dir,
                cache_dir,
                cache_wav,
                cache_meta,
                win_start_ms=win_start_ms,
            )
            if cached is not None:
                return cached

        with _audition_key_lock(cache_dir, cache_key):
            with cache_lock:
                cached = _try_read_audition_cache(
                    project.dir,
                    cache_dir,
                    cache_wav,
                    cache_meta,
                    win_start_ms=win_start_ms,
                )
                if cached is not None:
                    return cached
                _validate_audition_cache_dir(project.dir, cache_dir, create=True)

            staged_wav = cache_dir / f".{cache_key}.{uuid.uuid4().hex[:8]}.stage.wav"
            try:
                duration_ms, segments_map = _synthesize_audition_wav(
                    resolved_source,
                    clipped_ranges,
                    staged_wav,
                    work_dir=cache_dir,
                )
                wav_bytes = staged_wav.read_bytes()
                if len(wav_bytes) <= 44:
                    raise RuntimeError("预听音频切片合成结果为空，已拒绝写入缓存")
                with cache_lock:
                    _validate_audition_cache_dir(project.dir, cache_dir, create=True)
                    if cache_wav.is_symlink() or cache_meta.is_symlink():
                        raise ForbiddenError("预听缓存文件禁止为符号链接")
                    os.replace(staged_wav, cache_wav)
                    atomic_write_json(
                        cache_meta,
                        {
                            "duration_ms": duration_ms,
                            "segments": segments_map,
                            "ranges": [[s, e] for s, e in clipped_ranges],
                        },
                    )
                    # wav_bytes 已提前读入内存，驱逐旧缓存不会导致当前请求竞态 500
                    _prune_audition_cache(cache_dir, keep_stems={cache_key})
            finally:
                try:
                    staged_wav.unlink(missing_ok=True)
                except OSError:
                    pass
            return wav_bytes, {
                "start_ms": win_start_ms,
                "duration_ms": duration_ms,
                "segments": segments_map,
                "cache": "miss",
            }

    def _resolve_media_duration_ms(self, project: Project, resolved_source: Path) -> int | None:
        state_dur = project.read_state().get("duration_ms")
        if (
            isinstance(state_dur, (int, float))
            and not isinstance(state_dur, bool)
            and math.isfinite(float(state_dur))
            and state_dur > 0
        ):
            return int(round(float(state_dur)))
        try:
            probed = ffprobe_duration_ms(resolved_source)
            if probed and probed > 0:
                return int(probed)
        except Exception:  # noqa: BLE001
            pass
        return None

    def _resolve_audition_edited_ranges(
        self,
        project: Project,
        *,
        cut: str,
        saved_edl: dict[str, Any],
        live_rows: list[Any] | None,
        live_order: list[Any] | None,
        requested_strategy: Any = None,
    ) -> list[dict[str, Any]]:
        saved_plan = self._current_clip_plan(project, cut=cut)
        has_live_state = (live_rows is not None and len(live_rows) > 0) or (live_order is not None)
        if not has_live_state and isinstance(saved_plan, dict) and isinstance(saved_plan.get("ranges"), list):
            return list(saved_plan["ranges"])

        transcript = self._transcript_with_source(project, cut=cut)
        edl: dict[str, Any] = copy.deepcopy(saved_edl) if isinstance(saved_edl, dict) else {}
        if live_rows is not None and len(live_rows) > 0:
            edl["rows"] = _full_editor_rows(transcript, live_rows)
        elif not isinstance(edl.get("rows"), list) or not edl["rows"]:
            edl["rows"] = [
                {"id": seg.id, "checked": True, "text": seg.text}
                for seg in transcript.segments
            ]
        if live_order is not None:
            edl["order"] = [str(seg_id) for seg_id in live_order]
        elif live_rows is not None and len(live_rows) > 0:
            # 实时编辑态（planBody）未传 order 即表示当前为原序模式，避免混用旧 saved_edl.order
            edl["order"] = []
        elif "order" not in edl:
            edl["order"] = []

        self._annotate_rows_cutability(project, edl["rows"], transcript=transcript)

        strategy = ""
        if isinstance(requested_strategy, str) and requested_strategy in STUDIO_STRATEGIES:
            strategy = requested_strategy
        elif isinstance(saved_plan, dict) and str(saved_plan.get("strategy") or "") in STUDIO_STRATEGIES:
            strategy = str(saved_plan["strategy"])
        else:
            strategy = STUDIO_STRATEGIES[0] if project.analysis_wav_path.is_file() else "token_padding"
        if strategy in FRAME_STRATEGIES and not project.analysis_wav_path.is_file():
            strategy = "token_padding"
        if strategy == "vad_snap" and not project.vad_path.is_file():
            strategy = "token_padding"

        _edited, live_plan = build_plan_from_selection(
            transcript,
            edl,
            strategy=strategy,
            frames=self._frames(project, strategy),
            vad=self._vad(project, strategy),
        )
        apply_manual_nudges(live_plan, _nudges_from_rows(edl["rows"]))
        return list(live_plan.get("ranges") or [])

    def _vad(self, project: Project, strategy: str):
        if strategy != "vad_snap":
            return None
        if not project.vad_path.exists():
            raise ValueError("VAD 数据缺失，请先重跑流水线")
        return load_vad(project.vad_path)


_VALID_CUT_MODES: frozenset[str] = frozenset({"audio_cut", "subtitle_only", "force_audio_cut"})
_AUDITION_MAX_WINDOW_MS = 30_000
_AUDITION_MAX_PAD_MS = 5_000
_AUDITION_MAX_SEGMENTS = 64
_AUDITION_MAX_TOTAL_DURATION_MS = 35_000
_AUDITION_XFADE_MS = 10
_AUDITION_SHORT_SEGMENT_MS = 30
_AUDITION_CACHE_LIMIT = 64
_AUDITION_FFMPEG_MAX_CONCURRENCY = 4
_AUDITION_FFMPEG_SEMAPHORE = threading.BoundedSemaphore(_AUDITION_FFMPEG_MAX_CONCURRENCY)
_AUDITION_CACHE_LOCKS_GUARD = threading.Lock()
_AUDITION_CACHE_LOCKS: dict[str, threading.Lock] = {}
_AUDITION_KEY_LOCKS_GUARD = threading.Lock()
_AUDITION_KEY_LOCKS: dict[str, list[Any]] = {}


def _audition_cache_lock(cache_dir: Path) -> threading.Lock:
    key = str(cache_dir.parent.resolve(strict=False) / cache_dir.name)
    with _AUDITION_CACHE_LOCKS_GUARD:
        lock = _AUDITION_CACHE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _AUDITION_CACHE_LOCKS[key] = lock
        return lock


@contextmanager
def _audition_key_lock(cache_dir: Path, cache_key: str):
    key = f"{cache_dir.parent.resolve(strict=False) / cache_dir.name}::{cache_key}"
    with _AUDITION_KEY_LOCKS_GUARD:
        entry = _AUDITION_KEY_LOCKS.get(key)
        if entry is None:
            entry = [threading.Lock(), 0]
            _AUDITION_KEY_LOCKS[key] = entry
        entry[1] += 1
        lock: threading.Lock = entry[0]
    try:
        with lock:
            yield
    finally:
        with _AUDITION_KEY_LOCKS_GUARD:
            cur = _AUDITION_KEY_LOCKS.get(key)
            if cur is not None:
                cur[1] -= 1
                if cur[1] <= 0:
                    _AUDITION_KEY_LOCKS.pop(key, None)


def _validate_audition_cache_dir(
    project_dir: Path,
    cache_dir: Path,
    *,
    create: bool = False,
) -> Path:
    if cache_dir.is_symlink():
        raise ForbiddenError("预听缓存目录禁止为符号链接")
    proj_root = project_dir.resolve(strict=False)
    if cache_dir.exists():
        if not cache_dir.is_dir():
            raise ForbiddenError("预听缓存路径异常，已拒绝访问")
        resolved = cache_dir.resolve(strict=False)
        if not resolved.is_relative_to(proj_root) or resolved == proj_root:
            raise ForbiddenError("预听缓存目录越出项目边界，已拒绝访问")
        return cache_dir
    if create:
        if not is_within_root(cache_dir.parent, proj_root):
            raise ForbiddenError("预听缓存目录越出项目边界，已拒绝访问")
        cache_dir.mkdir(parents=True, exist_ok=True)
        if cache_dir.is_symlink() or not cache_dir.is_dir():
            raise ForbiddenError("预听缓存目录禁止为符号链接")
        resolved = cache_dir.resolve(strict=False)
        if not resolved.is_relative_to(proj_root) or resolved == proj_root:
            raise ForbiddenError("预听缓存目录越出项目边界，已拒绝访问")
    return cache_dir


def _try_read_audition_cache(
    project_dir: Path,
    cache_dir: Path,
    cache_wav: Path,
    cache_meta: Path,
    *,
    win_start_ms: int,
) -> tuple[bytes, dict[str, Any]] | None:
    _validate_audition_cache_dir(project_dir, cache_dir, create=False)
    if not cache_dir.exists():
        return None
    if cache_wav.is_symlink() or cache_meta.is_symlink():
        raise ForbiddenError("预听缓存文件禁止为符号链接")
    if not (cache_wav.is_file() and cache_meta.is_file()):
        return None
    try:
        meta = read_json(cache_meta)
        if (
            isinstance(meta, dict)
            and isinstance(meta.get("duration_ms"), int)
            and meta["duration_ms"] > 0
            and isinstance(meta.get("segments"), list)
        ):
            wav_bytes = cache_wav.read_bytes()
            if len(wav_bytes) > 44:
                return wav_bytes, {
                    "start_ms": win_start_ms,
                    "duration_ms": int(meta["duration_ms"]),
                    "segments": meta["segments"],
                    "cache": "hit",
                }
    except (OSError, ValueError, json.JSONDecodeError):
        return None
    return None


def _annotate_row_cuts_cutability(
    rows: list[dict[str, Any]],
    frames: list[AudioFrame] | None,
    *,
    min_duration_ms: int = 120,
    min_valley_contrast_db: float = 12.0,
) -> dict[str, int]:
    """延迟调用 Layer 1 可切性门控；合流前使用同签名纯标准库 RMS 兜底。"""
    if not rows or not frames:
        return {"audio_cut": 0, "subtitle_only": 0, "forced": 0}
    try:
        from ..cutability import annotate_row_cuts_cutability  # type: ignore[import-not-found]
    except ImportError:
        return _fallback_annotate_row_cuts_cutability(
            rows,
            frames,
            min_duration_ms=min_duration_ms,
            min_valley_contrast_db=min_valley_contrast_db,
        )
    return annotate_row_cuts_cutability(
        rows,
        frames,
        min_duration_ms=min_duration_ms,
        min_valley_contrast_db=min_valley_contrast_db,
    )


def _fallback_annotate_row_cuts_cutability(
    rows: list[dict[str, Any]],
    frames: list[AudioFrame],
    *,
    min_duration_ms: int = 120,
    min_valley_contrast_db: float = 12.0,
    search_window_ms: int = 60,
) -> dict[str, int]:
    """纯标准库声学可切性兜底实现（与 cutability.annotate_row_cuts_cutability 同签名同语义）。"""
    stats = {"audio_cut": 0, "subtitle_only": 0, "forced": 0}
    if not frames:
        return stats
    dbs = sorted(frame.rms_db for frame in frames)
    p10_db = dbs[int(0.10 * (len(dbs) - 1))]
    floor_thresh_db = p10_db + 8.0

    def _window_dbs(start_ms: int, end_ms: int) -> list[float]:
        lo = min(start_ms, end_ms)
        hi = max(start_ms, end_ms)
        return [
            frame.rms_db
            for frame in frames
            if frame.end_ms > lo and frame.start_ms < hi
        ]

    for row in rows:
        if not isinstance(row, dict):
            continue
        cuts = row.get("cuts")
        tokens = row.get("tokens")
        if not isinstance(cuts, list) or not cuts or not isinstance(tokens, list) or not tokens:
            continue
        tok_count = len(tokens)
        for span in cuts:
            if not isinstance(span, dict):
                continue
            try:
                st = int(span.get("start_token"))
                en = int(span.get("end_token"))
            except (TypeError, ValueError):
                continue
            if st > en:
                st, en = en, st
            st = max(0, min(tok_count - 1, st))
            en = max(0, min(tok_count - 1, en))
            first_tok = tokens[st]
            last_tok = tokens[en]
            if not isinstance(first_tok, dict) or not isinstance(last_tok, dict):
                continue
            try:
                tok_start_ms = int(first_tok["start_ms"])
                tok_end_ms = int(last_tok["end_ms"])
            except (KeyError, TypeError, ValueError):
                continue
            duration_ms = max(0, tok_end_ms - tok_start_ms)
            prev_end_ms = int(tokens[st - 1]["end_ms"]) if st > 0 and isinstance(tokens[st - 1], dict) and "end_ms" in tokens[st - 1] else None
            next_start_ms = int(tokens[en + 1]["start_ms"]) if en + 1 < tok_count and isinstance(tokens[en + 1], dict) and "start_ms" in tokens[en + 1] else None

            tok_dbs = _window_dbs(tok_start_ms, max(tok_start_ms + 10, tok_end_ms))
            token_peak_db = max(tok_dbs) if tok_dbs else p10_db

            left_bound_lo = (min(prev_end_ms, tok_start_ms) if prev_end_ms is not None else tok_start_ms) - search_window_ms
            left_bound_hi = tok_start_ms + search_window_ms
            left_win = _window_dbs(left_bound_lo, left_bound_hi)
            left_min_db = min(left_win) if left_win else p10_db
            left_ref_dbs = _window_dbs(tok_start_ms - 150, tok_end_ms)
            left_peak_db = max(left_ref_dbs) if left_ref_dbs else token_peak_db
            left_contrast = max(0.0, left_peak_db - left_min_db)
            left_ok = (
                prev_end_ms is None
                or left_contrast >= min_valley_contrast_db
                or left_min_db <= floor_thresh_db
            )

            right_bound_lo = tok_end_ms - search_window_ms
            right_bound_hi = (max(next_start_ms, tok_end_ms) if next_start_ms is not None else tok_end_ms) + search_window_ms
            right_win = _window_dbs(right_bound_lo, right_bound_hi)
            right_min_db = min(right_win) if right_win else p10_db
            right_ref_dbs = _window_dbs(tok_start_ms, tok_end_ms + 150)
            right_peak_db = max(right_ref_dbs) if right_ref_dbs else token_peak_db
            right_contrast = max(0.0, right_peak_db - right_min_db)
            right_ok = (
                next_start_ms is None
                or right_contrast >= min_valley_contrast_db
                or right_min_db <= floor_thresh_db
            )

            if prev_end_ms is None and next_start_ms is not None:
                contrast = right_contrast
            elif next_start_ms is None and prev_end_ms is not None:
                contrast = left_contrast
            else:
                contrast = min(left_contrast, right_contrast)
            contrast_rounded = round(float(contrast), 1)

            if span.get("mode") == "force_audio_cut":
                span["mode"] = "force_audio_cut"
                span["valley_contrast_db"] = contrast_rounded
                span["cutability_reason"] = "user_forced"
                stats["forced"] += 1
            elif (
                span.get("mode") == "subtitle_only"
                and span.get("cutability_reason") == "user_subtitle_only"
            ):
                span["mode"] = "subtitle_only"
                span["valley_contrast_db"] = contrast_rounded
                span["cutability_reason"] = "user_subtitle_only"
                stats["subtitle_only"] += 1
            elif duration_ms < min_duration_ms:
                span["mode"] = "subtitle_only"
                span["valley_contrast_db"] = contrast_rounded
                span["cutability_reason"] = "too_short"
                stats["subtitle_only"] += 1
            elif left_ok and right_ok:
                span["mode"] = "audio_cut"
                span["valley_contrast_db"] = contrast_rounded
                span["cutability_reason"] = "clear_valley"
                stats["audio_cut"] += 1
            else:
                span["mode"] = "subtitle_only"
                span["valley_contrast_db"] = contrast_rounded
                span["cutability_reason"] = "coarticulated_no_valley"
                stats["subtitle_only"] += 1
    return stats


def _resolve_post_cut_duplicates(
    tokens: list[Any],
    spans: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """延迟调用 filler_detect.resolve_post_cut_duplicates，消灭删中间词撞成叠词的 Bug。"""
    if not tokens or not spans:
        return list(spans or [])
    try:
        from .filler_detect import resolve_post_cut_duplicates  # type: ignore[attr-defined]
    except ImportError:
        return _fallback_resolve_post_cut_duplicates(tokens, spans)
    return list(resolve_post_cut_duplicates(tokens, spans))


def _norm_token_for_dup(token: Any) -> str:
    raw = token.get("text", "") if isinstance(token, dict) else getattr(token, "text", str(token))
    text = str(raw or "").strip()
    return "".join(
        ch for ch in text
        if not ch.isspace() and not unicodedata.category(ch).startswith("P")
    ).lower()


def _fallback_resolve_post_cut_duplicates(
    tokens: list[Any],
    spans: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """合流前同语义兜底：删完 [i..j] 若左右幸存词（单词或连续双词）重合，向左吸收假启动副本。"""
    n = len(tokens)
    if n == 0 or not spans:
        return []
    norms = [_norm_token_for_dup(tok) for tok in tokens]
    items: list[dict[str, Any]] = []
    for sp in spans:
        if not isinstance(sp, dict):
            continue
        try:
            st = int(sp["start_token"])
            en = int(sp["end_token"])
        except (KeyError, TypeError, ValueError):
            continue
        if st > en:
            st, en = en, st
        st = max(0, min(n - 1, st))
        en = max(0, min(n - 1, en))
        entry = copy.deepcopy(sp)
        entry["start_token"] = st
        entry["end_token"] = en
        items.append(entry)
    if not items:
        return []

    def _merge(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
        ordered = sorted(entries, key=lambda item: (item["start_token"], item["end_token"]))
        merged: list[dict[str, Any]] = []
        for entry in ordered:
            if not merged or entry["start_token"] > merged[-1]["end_token"] + 1:
                merged.append(entry)
            else:
                merged[-1]["end_token"] = max(merged[-1]["end_token"], entry["end_token"])
        return merged

    merged = _merge(items)
    for _ in range(n + 1):
        changed = False
        removed = {
            idx
            for entry in merged
            for idx in range(entry["start_token"], entry["end_token"] + 1)
        }
        for entry in merged:
            st = entry["start_token"]
            en = entry["end_token"]
            # 先查连续双词假启动：A B + [cut] + A B -> 向左吸收 A B
            if (
                st >= 2
                and en + 2 < n
                and (st - 2) not in removed
                and (st - 1) not in removed
                and (en + 1) not in removed
                and (en + 2) not in removed
                and norms[st - 2]
                and norms[st - 1]
                and norms[st - 2] == norms[en + 1]
                and norms[st - 1] == norms[en + 2]
            ):
                entry["start_token"] = st - 2
                changed = True
                break
            # 再查单词撞叠词：A + [cut] + A -> 向左吸收前一个 A
            if (
                st >= 1
                and en + 1 < n
                and (st - 1) not in removed
                and (en + 1) not in removed
                and norms[st - 1]
                and norms[st - 1] == norms[en + 1]
            ):
                entry["start_token"] = st - 1
                changed = True
                break
        if not changed:
            break
        merged = _merge(merged)

    for entry in merged:
        st = entry["start_token"]
        en = entry["end_token"]
        entry["text"] = join_tokens(tokens[st : en + 1])
    return merged


def _clip_ranges_to_window(
    ranges: list[dict[str, Any]],
    win_start_ms: int,
    win_end_ms: int,
) -> list[tuple[int, int]]:
    clipped: list[tuple[int, int]] = []
    for item in ranges:
        if not isinstance(item, dict):
            continue
        try:
            r_start_f = float(item["start_ms"])
            r_end_f = float(item["end_ms"])
            if not (math.isfinite(r_start_f) and math.isfinite(r_end_f)):
                continue
            r_start = int(round(r_start_f))
            r_end = int(round(r_end_f))
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        s = max(r_start, win_start_ms)
        e = min(r_end, win_end_ms)
        if e > s:
            clipped.append((s, e))
    merged: list[tuple[int, int]] = []
    for s, e in clipped:
        if merged and merged[-1][0] <= s <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    return [(s, e) for s, e in merged if e - s >= 1]


def _build_audition_filtergraph(
    clipped_ranges: list[tuple[int, int]],
    *,
    use_first_pts_zero: bool,
) -> tuple[str, list[list[int]], int]:
    """构造单遍 FFmpeg 音频预听滤镜图：fltp 浮点域 10ms qsin acrossfade + 轻保护限幅，超短段 (<30ms) 降级 afade+concat。"""
    if not clipped_ranges:
        raise ValueError("clipped_ranges 不能为空")
    if len(clipped_ranges) > _AUDITION_MAX_SEGMENTS:
        raise ValueError(
            f"预听窗口内切片段数过多（{len(clipped_ranges)} 段，上限 {_AUDITION_MAX_SEGMENTS} 段），请缩小预听范围"
        )
    total_src_ms = sum(e - s for s, e in clipped_ranges)
    if total_src_ms > _AUDITION_MAX_TOTAL_DURATION_MS:
        raise ValueError(
            f"预听合成总时长过长（{total_src_ms}ms，上限 {_AUDITION_MAX_TOTAL_DURATION_MS}ms），请缩小预听范围"
        )
    ares = "aresample=48000:async=1:first_pts=0" if use_first_pts_zero else "aresample=48000:async=1"
    pre = (
        f"{ares},"
        "aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo,"
        "apad=pad_dur=0.050"
    )
    post_limit = "alimiter=limit=0.98:attack=1:release=10:level=false:latency=true"

    if len(clipped_ranges) == 1:
        s0, e0 = clipped_ranges[0]
        dur0 = e0 - s0
        graph = (
            f"[0:a]{pre},"
            f"atrim=start={s0 / 1000.0:.6f}:end={e0 / 1000.0:.6f},"
            f"asetpts=PTS-STARTPTS,"
            f"{post_limit}[out]"
        )
        return graph, [[s0, e0, 0, dur0]], dur0

    count = len(clipped_ranges)
    split_labels = "".join(f"[s{i}]" for i in range(count))
    parts: list[str] = [f"[0:a]{pre},asplit={count}{split_labels}"]

    durs: list[int] = []
    for idx, (s_ms, e_ms) in enumerate(clipped_ranges):
        dur_ms = e_ms - s_ms
        durs.append(dur_ms)
        chain = [
            f"[s{idx}]atrim=start={s_ms / 1000.0:.6f}:end={e_ms / 1000.0:.6f}",
            "asetpts=PTS-STARTPTS",
        ]
        if dur_ms < _AUDITION_SHORT_SEGMENT_MS:
            dur_s = dur_ms / 1000.0
            fade_s = min(0.005, dur_s / 3.0)
            if fade_s > 1e-5:
                fade_out_st = max(0.0, dur_s - fade_s)
                chain.append(f"afade=t=in:d={fade_s:.6f}:curve=qsin")
                chain.append(f"afade=t=out:st={fade_out_st:.6f}:d={fade_s:.6f}:curve=qsin")
        parts.append(",".join(chain) + f"[a{idx}]")

    cur_label = "a0"
    cur_dur_ms = durs[0]
    prev_seg_dur = durs[0]
    segments_map: list[list[int]] = [[clipped_ranges[0][0], clipped_ranges[0][1], 0, durs[0]]]

    for idx in range(1, count):
        s_ms, e_ms = clipped_ranges[idx]
        d_ms = durs[idx]
        nxt_label = "preout" if idx == count - 1 else f"m{idx}"
        if (
            cur_dur_ms >= _AUDITION_SHORT_SEGMENT_MS
            and prev_seg_dur >= _AUDITION_SHORT_SEGMENT_MS
            and d_ms >= _AUDITION_SHORT_SEGMENT_MS
        ):
            parts.append(
                f"[{cur_label}][a{idx}]acrossfade=d={_AUDITION_XFADE_MS / 1000.0:.3f}:c1=qsin:c2=qsin[{nxt_label}]"
            )
            out_start = cur_dur_ms - _AUDITION_XFADE_MS
        else:
            parts.append(f"[{cur_label}][a{idx}]concat=n=2:v=0:a=1[{nxt_label}]")
            out_start = cur_dur_ms
        out_end = out_start + d_ms
        segments_map.append([s_ms, e_ms, out_start, out_end])
        cur_dur_ms = out_end
        prev_seg_dur = d_ms
        cur_label = nxt_label

    parts.append(f"[{cur_label}]{post_limit}[out]")
    return ";".join(parts), segments_map, cur_dur_ms


def _synthesize_audition_wav(
    source_path: Path,
    clipped_ranges: list[tuple[int, int]],
    output_wav: Path,
    *,
    work_dir: Path,
    timeout_seconds: int = 30,
) -> tuple[int, list[list[int]]]:
    if work_dir.is_symlink() or output_wav.is_symlink():
        raise ForbiddenError("预听缓存路径禁止为符号链接")
    ffmpeg = resolve_media_tool("ffmpeg")
    min_src_ms = min(s for s, _ in clipped_ranges)
    use_fast_seek = min_src_ms > 2000
    graph_text, segments_map, _expected_ms = _build_audition_filtergraph(
        clipped_ranges,
        use_first_pts_zero=not use_fast_seek,
    )

    work_dir.mkdir(parents=True, exist_ok=True)
    output_wav.parent.mkdir(parents=True, exist_ok=True)
    nonce = uuid.uuid4().hex[:8]
    tmp_wav = output_wav.with_name(f".{output_wav.stem}.{nonce}.part.wav")
    script_path: Path | None = None

    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-y"]
    if use_fast_seek:
        seek_s = max(0.0, (min_src_ms - 1000) / 1000.0)
        # -start_at_zero 统一非零起始 PTS 容器（如 .ts/.m2ts）到相对零点坐标系
        cmd.extend(["-ss", f"{seek_s:.3f}", "-copyts", "-start_at_zero"])
    cmd.extend(["-i", str(source_path)])

    if len(graph_text) > 6000:
        script_path = work_dir / f".audition-{nonce}.ffgraph"
        script_path.write_text(graph_text, encoding="utf-8")
        cmd.extend([filter_complex_script_flag(ffmpeg), str(script_path)])
    else:
        cmd.extend(["-filter_complex", graph_text])

    cmd.extend(
        [
            "-map",
            "[out]",
            "-vn",
            "-ar",
            "48000",
            "-ac",
            "2",
            "-c:a",
            "pcm_s16le",
            str(tmp_wav),
        ]
    )

    try:
        with _AUDITION_FFMPEG_SEMAPHORE:
            proc = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=timeout_seconds,
            )
        if proc.returncode != 0 or not tmp_wav.is_file():
            tail = "\n".join((proc.stderr or "").strip().splitlines()[-8:])
            if "matches no streams" in tail or "does not contain any stream" in tail:
                raise ValueError("源媒体缺少音频轨，无法生成预听切片")
            raise RuntimeError(f"预听音频切片合成失败（exit {proc.returncode}）：{tail}")
        with wave.open(str(tmp_wav), "rb") as wf:
            nframes = wf.getnframes()
            framerate = wf.getframerate() or 48000
            actual_duration_ms = int(round(nframes * 1000.0 / framerate))
        if nframes <= 0 or actual_duration_ms <= 0:
            raise RuntimeError("预听音频切片合成结果为空（0 帧），已拒绝写入缓存")
        os.replace(tmp_wav, output_wav)
    finally:
        if tmp_wav.exists():
            try:
                tmp_wav.unlink()
            except OSError:
                pass
        if script_path is not None and script_path.exists():
            try:
                script_path.unlink()
            except OSError:
                pass

    return actual_duration_ms, segments_map


def _prune_audition_cache(
    cache_dir: Path,
    *,
    max_entries: int = _AUDITION_CACHE_LIMIT,
    keep_stems: set[str] | frozenset[str] = frozenset(),
    stale_temp_age_seconds: float = 60.0,
) -> None:
    if cache_dir.is_symlink() or not cache_dir.is_dir():
        return
    now = time.time()
    try:
        # 1. 清理残留临时文件（.part.wav / .stage.wav / .ffgraph），仅删超龄文件避免误伤并发合成中产物
        for entry in list(cache_dir.iterdir()):
            if entry.is_symlink() or not entry.is_file():
                continue
            name = entry.name
            if name.startswith(".") and (
                name.endswith(".part.wav")
                or name.endswith(".stage.wav")
                or name.endswith(".ffgraph")
            ):
                try:
                    age = now - entry.stat().st_mtime
                    if age >= stale_temp_age_seconds:
                        entry.unlink(missing_ok=True)
                except OSError:
                    pass

        # 2. 按 mtime 驱逐超量 WAV 及配对 JSON（跳过受保护的当前键与 symlink）
        wavs = sorted(
            (
                p
                for p in cache_dir.glob("*.wav")
                if not p.is_symlink() and p.is_file() and not p.name.startswith(".")
            ),
            key=lambda p: p.stat().st_mtime_ns,
            reverse=True,
        )
        if len(wavs) > max_entries:
            keep = max(16, max_entries - 16) if max_entries > 16 else max(0, max_entries)
            for stale in wavs[keep:]:
                if stale.stem in keep_stems:
                    continue
                stale.unlink(missing_ok=True)
                meta_path = stale.with_suffix(".json")
                if not meta_path.is_symlink():
                    meta_path.unlink(missing_ok=True)

        # 3. 清理缺少配对 WAV 的孤儿 JSON 元数据
        for meta in list(cache_dir.glob("*.json")):
            if meta.is_symlink() or not meta.is_file() or meta.name.startswith("."):
                continue
            if meta.stem in keep_stems:
                continue
            pair_wav = meta.with_suffix(".wav")
            if not pair_wav.is_file() or pair_wav.is_symlink():
                meta.unlink(missing_ok=True)
    except OSError:
        pass


def _format_studio_cuts(raw_cuts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    formatted: list[dict[str, Any]] = []
    for idx, c in enumerate(raw_cuts):
        if not isinstance(c, dict):
            continue
        timeline_ms = int(c.get("at_ms", c.get("timeline_ms", 0)) or 0)
        src_out = int(c.get("source_out_ms", 0) or 0)
        src_in = int(c.get("source_in_ms", 0) or 0)
        raw_kind = str(c.get("kind") or "sentence_cut")
        formatted.append(
            {
                **c,
                "cut_index": int(c.get("cut_index", idx)),
                "timeline_ms": timeline_ms,
                "source_out_ms": src_out,
                "source_in_ms": src_in,
                "gap_removed_ms": max(0, src_in - src_out),
                "prev_segment_id": c.get("left_segment_id"),
                "next_segment_id": c.get("right_segment_id"),
                "kind": raw_kind,
                "seam_fade_ms": int(c.get("splice_fade_ms", c.get("seam_fade_ms", 6)) or 6),
            }
        )
    return formatted


def _safe_probe_media(path: Path | None):
    if path is None or not path.is_file():
        return None
    try:
        return probe_media(path)
    except Exception:  # noqa: BLE001 - 单测桩文件或无媒体流时优雅回退
        return None


def _studio_apply_speed(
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
        cmd.extend(["-pix_fmt", "yuv420p", "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709"])
    else:
        cmd.append("-vn")
    if has_audio and include_audio:
        if af:
            cmd.extend(["-af", af])
        cmd.extend(["-c:a", "aac", "-b:a", "256k", "-ar", "48000", "-ac", "2"])
    else:
        cmd.append("-an")
    cmd.extend(["-movflags", "+faststart", str(output_video)])
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout_seconds)
    if proc.returncode != 0 or not output_video.is_file():
        tail = "\n".join((proc.stderr or "").strip().splitlines()[-10:])
        raise RuntimeError(f"保音高微加速转码失败（speed={speed}, exit {proc.returncode}）：{tail}")


def _studio_encode_pcm_aac(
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
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout_seconds)
    if proc.returncode != 0 or not output_m4a.is_file():
        tail = "\n".join((proc.stderr or "").strip().splitlines()[-10:])
        raise RuntimeError(f"48kHz PCM 拼轨 AAC 编码失败（exit {proc.returncode}）：{tail}")


def _studio_mux_av(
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
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout_seconds)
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


def _resolve_studio_export_video(
    project: Project,
    cut: str,
    handoff: dict[str, Any] | None,
    explicit_video: Any = None,
) -> Path:
    if explicit_video:
        p = Path(str(explicit_video)).expanduser().resolve()
        if p.is_file():
            return p
        raise ValueError(f"指定视频不存在：{p}")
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
    # 严禁跨 Cut 兜底错读其他 Cut 的成片：仅当旧版 state["export"].video 确实位于本 Cut 目录内才允许回退
    legacy_exp = state.get("export") if isinstance(state.get("export"), dict) else {}
    legacy_video = legacy_exp.get("video")
    if legacy_video:
        cand = Path(str(legacy_video)).expanduser().resolve()
        cut_root = project.cut_dir(cut).resolve()
        if cand.is_file() and cand.is_relative_to(cut_root):
            return cand
    raise ValueError(f"Cut {cut} 尚无可回检的导出成片，请先执行导出")


def _normalize_qa_response(raw: dict[str, Any]) -> dict[str, Any]:
    decode_block = raw.get("decode") if isinstance(raw.get("decode"), dict) else {}
    tech_block = raw.get("technical") if isinstance(raw.get("technical"), dict) else {}
    loud_block = tech_block.get("loudness") if isinstance(tech_block.get("loudness"), dict) else {}
    seam_block = raw.get("seam_asr") if isinstance(raw.get("seam_asr"), dict) else {}

    suspects: list[dict[str, Any]] = []
    for d in seam_block.get("defects") or []:
        if not isinstance(d, dict):
            continue
        nudge = d.get("suggest_nudge") if isinstance(d.get("suggest_nudge"), dict) else None
        ui_nudge: dict[str, Any] | None = None
        if nudge:
            if "end_ms" in nudge:
                ui_nudge = {"edge": "out", "delta_ms": int(nudge["end_ms"]), "segment_id": nudge.get("segment_id")}
            elif "start_ms" in nudge:
                ui_nudge = {"edge": "in", "delta_ms": int(nudge["start_ms"]), "segment_id": nudge.get("segment_id")}
        suspects.append(
            {
                "cut_index": int(d.get("cut_index", 0)),
                "timeline_ms": int(d.get("at_ms", 0)),
                "severity": d.get("severity", "warn"),
                "kind": d.get("kind", "dropped_chars"),
                "prev_segment_id": d.get("left_segment_id"),
                "next_segment_id": d.get("right_segment_id"),
                "expected": d.get("expected_fragment", ""),
                "heard": d.get("heard_fragment", ""),
                "suggest_nudge": ui_nudge,
            }
        )

    measured_lufs = tech_block.get("measured_lufs")
    if measured_lufs is None:
        measured_lufs = loud_block.get("integrated_lufs")
    if measured_lufs is None:
        measured_lufs = raw.get("measured_lufs")

    measured_tp = tech_block.get("measured_true_peak_dbtp")
    if measured_tp is None:
        measured_tp = loud_block.get("true_peak_dbtp")
    if measured_tp is None:
        measured_tp = raw.get("measured_true_peak_dbtp")

    decode_ok = raw.get("decode_ok")
    if decode_ok is None:
        decode_ok = decode_block.get("decode_ok")

    return {
        "status": str(raw.get("status") or "pending"),
        "mode": raw.get("mode"),
        "checked_at": raw.get("checked_at"),
        "decode_ok": decode_ok,
        "corrupt_frames": int(raw.get("corrupt_frames", decode_block.get("corrupt_frames", 0)) or 0),
        "measured_lufs": measured_lufs,
        "measured_true_peak_dbtp": measured_tp,
        "loudness_ok": raw.get("loudness_ok", tech_block.get("loudness_ok")),
        "av_sync_ok": raw.get("av_sync_ok", tech_block.get("av_sync_ok")),
        "seam_asr_checked": int(seam_block.get("windows_checked", raw.get("seam_asr_checked", 0)) or 0),
        "seam_suspect_cuts": suspects,
        "warnings": list(raw.get("warnings") or []),
    }


def _merge_retake_edl(
    transcript,
    base_edl: dict[str, Any] | None,
    aligned_edl: dict[str, Any],
    *,
    mode: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """合并重读择优结果到 EDL：保留共享 segment_id 的词级 trim/cuts，并同步清理 order 中的落选句。"""

    existing = dict(base_edl) if isinstance(base_edl, dict) else {}
    existing_rows = {
        str(r.get("id")): dict(r)
        for r in (existing.get("rows") or [])
        if isinstance(r, dict) and r.get("id") is not None
    }
    aligned_rows = {
        str(r.get("id")): dict(r)
        for r in (aligned_edl.get("rows") or [])
        if isinstance(r, dict) and r.get("id") is not None
    }

    merged_rows: list[dict[str, Any]] = []
    word_changes: list[dict[str, Any]] = []
    dropped_ids: set[str] = set()
    kept_ids: set[str] = set()

    for seg in transcript.segments:
        prev = existing_rows.get(seg.id, {})
        ar = aligned_rows.get(seg.id, {})
        checked = bool(ar.get("checked", prev.get("checked", True)))
        row: dict[str, Any] = {
            "id": seg.id,
            "checked": checked,
            "text": str(prev.get("text", seg.text)),
        }
        if prev.get("nudge"):
            row["nudge"] = copy.deepcopy(prev["nudge"])
        role = prev.get("role")
        if role in EDL_ROLES:
            row["role"] = role
        if isinstance(prev.get("locked"), bool):
            row["locked"] = prev["locked"]

        if checked:
            kept_ids.add(seg.id)
            if "trim" in ar:
                row["trim"] = copy.deepcopy(ar["trim"])
            elif mode == "scriptless" and prev.get("trim"):
                row["trim"] = copy.deepcopy(prev["trim"])
            if "cuts" in ar:
                row["cuts"] = copy.deepcopy(ar["cuts"])
            elif mode == "scriptless" and "cuts" in prev:
                row["cuts"] = copy.deepcopy(prev["cuts"])
            if "trim" in ar or "cuts" in ar:
                change: dict[str, Any] = {"segment_id": seg.id, "checked": True}
                if "trim" in row:
                    change["trim"] = copy.deepcopy(row["trim"])
                if "cuts" in row:
                    change["cuts"] = copy.deepcopy(row["cuts"])
                word_changes.append(change)
        else:
            dropped_ids.add(seg.id)
            word_changes.append({"segment_id": seg.id, "checked": False})
        merged_rows.append(row)

    aligned_order = aligned_edl.get("order")
    if isinstance(aligned_order, list) and aligned_order:
        new_order = [str(sid) for sid in aligned_order if str(sid) in kept_ids]
    else:
        prev_order = existing.get("order")
        if isinstance(prev_order, list) and prev_order:
            new_order = [str(sid) for sid in prev_order if str(sid) not in dropped_ids]
        else:
            new_order = []

    merged = dict(existing)
    merged["rows"] = merged_rows
    merged["order"] = new_order
    if isinstance(aligned_edl.get("decisions"), dict):
        merged["decisions"] = copy.deepcopy(aligned_edl["decisions"])
    return merged, word_changes


def _build_retake_clusters_for_ui(
    transcript,
    report: dict[str, Any],
    *,
    script_lines_map: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    segs_by_id = {seg.id: seg for seg in transcript.segments}
    clusters: list[dict[str, Any]] = []

    if report.get("mode") == "script":
        all_kept_seg_ids = {
            str(sid)
            for m in (report.get("matches") or [])
            if isinstance(m, dict)
            for sid in (m.get("segment_ids") or [])
        }
        for idx, match in enumerate(report.get("matches") or [], start=1):
            if not isinstance(match, dict):
                continue
            discarded = list(match.get("discarded_takes") or [])
            sel_ids = [str(sid) for sid in (match.get("segment_ids") or [])]
            if not sel_ids and not discarded:
                continue
            takes: list[dict[str, Any]] = []
            dropped_only_ids: list[str] = []
            shared_ids: list[str] = []
            for dt in discarded:
                if not isinstance(dt, dict):
                    continue
                dt_sids = [str(sid) for sid in (dt.get("segment_ids") or [])]
                for sid in dt_sids:
                    if sid in all_kept_seg_ids:
                        if sid not in shared_ids:
                            shared_ids.append(sid)
                    elif sid not in dropped_only_ids:
                        dropped_only_ids.append(sid)
                takes.append(
                    {
                        "segment_ids": dt_sids,
                        "shared_segment_ids": [sid for sid in dt_sids if sid in all_kept_seg_ids],
                        "word_level": any(sid in all_kept_seg_ids for sid in dt_sids),
                        "start_ms": dt.get("start_ms"),
                        "end_ms": dt.get("end_ms"),
                        "score": float(dt.get("score", 0.0)),
                        "heard_text": str(dt.get("heard_text") or ""),
                        "selected": False,
                    }
                )
            if sel_ids:
                takes.append(
                    {
                        "segment_ids": sel_ids,
                        "token_spans": dict(match.get("token_spans") or {}),
                        "start_ms": match.get("start_ms"),
                        "end_ms": match.get("end_ms"),
                        "score": float(match.get("score", 0.0)),
                        "heard_text": str(match.get("heard_text") or ""),
                        "selected": True,
                    }
                )
            takes.sort(key=lambda t: int(t.get("start_ms") or 0))
            line_id = str(match.get("line_id") or f"line_{idx:03d}")
            clusters.append(
                {
                    "cluster_id": f"rt_{idx:02d}",
                    "line_id": line_id,
                    "script_line": (script_lines_map or {}).get(line_id),
                    "status": match.get("status", "ok"),
                    "kept_segment_id": sel_ids[-1] if sel_ids else None,
                    "dropped_segment_ids": dropped_only_ids,
                    "shared_segment_ids": shared_ids,
                    "word_level": bool(shared_ids),
                    "similarity": float(match.get("score", 0.0)),
                    "takes": takes,
                }
            )
        return clusters

    for idx, cl in enumerate(report.get("clusters") or [], start=1):
        if not isinstance(cl, dict):
            continue
        kept_id = str(cl.get("kept_segment_id") or "")
        dropped_ids = [str(x) for x in cl.get("dropped_segment_ids") or []]
        sim = float(cl.get("similarity", 0.0))
        takes = []
        for did in dropped_ids:
            seg = segs_by_id.get(did)
            takes.append(
                {
                    "segment_ids": [did],
                    "start_ms": seg.start_ms if seg else 0,
                    "end_ms": seg.end_ms if seg else 0,
                    "score": round(sim, 4),
                    "heard_text": seg.text if seg else "",
                    "selected": False,
                }
            )
        kept_seg = segs_by_id.get(kept_id)
        takes.append(
            {
                "segment_ids": [kept_id] if kept_id else [],
                "start_ms": kept_seg.start_ms if kept_seg else 0,
                "end_ms": kept_seg.end_ms if kept_seg else 0,
                "score": 1.0,
                "heard_text": kept_seg.text if kept_seg else "",
                "selected": True,
            }
        )
        takes.sort(key=lambda t: int(t.get("start_ms") or 0))
        clusters.append(
            {
                "cluster_id": f"rt_{idx:02d}",
                "script_line": None,
                "kind": cl.get("kind", "full_reread"),
                "similarity": round(sim, 4),
                "kept_segment_id": kept_id,
                "dropped_segment_ids": dropped_ids,
                "shared_segment_ids": [],
                "word_level": False,
                "reason": cl.get("reason", ""),
                "takes": takes,
            }
        )
    return clusters


def _build_token_range(
    cut_ref: dict[str, Any],
    rows_by_id: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    seg_id = cut_ref.get("segment_id")
    cut_index = cut_ref.get("cut_index")
    token_range: dict[str, Any] = {
        "segment_id": seg_id,
        "cut_index": cut_index,
    }
    start_tok = cut_ref.get("start", cut_ref.get("start_token"))
    end_tok = cut_ref.get("end", cut_ref.get("end_token"))
    if (
        (start_tok is None or end_tok is None)
        and isinstance(seg_id, str)
        and isinstance(cut_index, int)
        and not isinstance(cut_index, bool)
    ):
        row = rows_by_id.get(seg_id)
        cuts = row.get("cuts") if isinstance(row, dict) and isinstance(row.get("cuts"), list) else []
        if 0 <= cut_index < len(cuts) and isinstance(cuts[cut_index], dict):
            start_tok = cuts[cut_index].get("start_token")
            end_tok = cuts[cut_index].get("end_token")
    if isinstance(start_tok, int) and not isinstance(start_tok, bool):
        token_range["start"] = start_tok
    if isinstance(end_tok, int) and not isinstance(end_tok, bool):
        token_range["end"] = end_tok
    return token_range


def _enrich_semantic_items_token_ranges(
    raw_items: list[Any],
    *,
    edl_rows: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    rows_by_id = {
        str(r.get("id")): r
        for r in (edl_rows or [])
        if isinstance(r, dict) and r.get("id") is not None
    }
    enriched: list[dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        copy_item = copy.deepcopy(item)
        restore_cuts = list(copy_item.get("restore_token_cuts") or [])
        tr = copy_item.get("token_range")
        if isinstance(tr, dict):
            merged_tr = _build_token_range(tr, rows_by_id)
            copy_item["token_range"] = merged_tr
        elif restore_cuts and isinstance(restore_cuts[0], dict):
            copy_item["token_range"] = _build_token_range(restore_cuts[0], rows_by_id)
        enriched.append(copy_item)
    return enriched


def _resolve_current_token_cuts(
    item: dict[str, Any],
    edl_rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """根据当前 EDL 实时解析待撤销的句内裁切索引（防止同句多次捞回后 cut_index 位移错删）。"""

    rows_by_id = {
        str(r.get("id")): r
        for r in (edl_rows or [])
        if isinstance(r, dict) and r.get("id") is not None
    }
    raw_cuts = list(item.get("restore_token_cuts") or [])
    tr = item.get("token_range") if isinstance(item.get("token_range"), dict) else None
    if not raw_cuts and tr and tr.get("segment_id") is not None:
        raw_cuts = [tr]

    resolved: list[dict[str, Any]] = []
    for ref in raw_cuts:
        if not isinstance(ref, dict):
            continue
        seg_id = ref.get("segment_id")
        if not isinstance(seg_id, str):
            continue
        row = rows_by_id.get(seg_id)
        row_cuts = row.get("cuts") if isinstance(row, dict) and isinstance(row.get("cuts"), list) else []
        target_start = ref.get("start", ref.get("start_token"))
        target_end = ref.get("end", ref.get("end_token"))
        if target_start is None and tr and tr.get("segment_id") == seg_id:
            target_start = tr.get("start")
            target_end = tr.get("end")
        orig_idx = ref.get("cut_index")
        matched_idx: int | None = None
        if (
            isinstance(target_start, int)
            and not isinstance(target_start, bool)
            and isinstance(target_end, int)
            and not isinstance(target_end, bool)
        ):
            for idx, cut_obj in enumerate(row_cuts):
                if (
                    isinstance(cut_obj, dict)
                    and cut_obj.get("start_token") == target_start
                    and cut_obj.get("end_token") == target_end
                ):
                    matched_idx = idx
                    break
        if matched_idx is None and isinstance(orig_idx, int) and not isinstance(orig_idx, bool):
            if 0 <= orig_idx < len(row_cuts):
                matched_idx = orig_idx
        if matched_idx is not None:
            resolved.append({"segment_id": seg_id, "cut_index": matched_idx})
    return resolved


def _normalize_semantic_issues_for_ui(
    issues: list[Any],
    *,
    edl_rows: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    rows_by_id = {
        str(r.get("id")): r
        for r in (edl_rows or [])
        if isinstance(r, dict) and r.get("id") is not None
    }
    items: list[dict[str, Any]] = []
    for idx, raw in enumerate(issues or [], start=1):
        if not isinstance(raw, dict):
            continue
        kind = str(raw.get("kind") or raw.get("risk_type") or "reference")
        restore_ids = [str(x) for x in raw.get("restore_segment_ids") or []]
        evidence_ids = [str(x) for x in raw.get("evidence_segment_ids") or []]
        restore_cuts = [
            _build_token_range(rc, rows_by_id)
            for rc in (raw.get("restore_token_cuts") or [])
            if isinstance(rc, dict)
        ]
        token_range = dict(restore_cuts[0]) if restore_cuts else None
        orig_m = str(raw.get("original_meaning") or "").strip()
        edit_m = str(raw.get("edited_meaning") or "").strip()
        default_reason = f"原意「{orig_m}」→ 剪后「{edit_m}」" if (orig_m and edit_m) else (orig_m or edit_m)
        items.append(
            {
                "id": str(raw.get("id") or f"sr_{idx:02d}"),
                "kind": kind,
                "risk_type": kind,
                "risk_label": _SEMANTIC_RISK_LABELS.get(kind, kind),
                "severity": str(raw.get("severity") or ("high" if kind in {"negation", "subject", "condition"} else "medium")),
                "segment_ids": restore_ids or evidence_ids,
                "evidence_segment_ids": evidence_ids,
                "restore_segment_ids": restore_ids,
                "restore_token_cuts": restore_cuts,
                "token_range": token_range,
                "original_meaning": orig_m,
                "edited_meaning": edit_m,
                "reason": str(raw.get("summary") or raw.get("reason") or default_reason),
                "status": str(raw.get("status") or "open"),
            }
        )
    return items


def _nudges_from_rows(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    nudges: dict[str, dict[str, Any]] = {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        nudge = row.get("nudge")
        if isinstance(nudge, dict) and (nudge.get("start_ms") or nudge.get("end_ms")):
            nudges[str(row.get("id"))] = nudge
    return nudges


def _file_revision(path: Path) -> int | None:
    try:
        return path.stat().st_mtime_ns
    except FileNotFoundError:
        return None


def _order_from_groups(groups: Any) -> list[str]:
    if not isinstance(groups, list):
        raise ValueError("groups 必须是数组")
    return [
        str(segment_id)
        for group in groups
        if isinstance(group, dict)
        for segment_id in (group.get("segment_ids") or [])
    ]


def _editor_rows_from_transcript(transcript) -> list[dict[str, Any]]:
    return [
        {"id": segment.id, "checked": False, "text": segment.text}
        for segment in transcript.segments
    ]


def _full_editor_rows(
    transcript,
    rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """选择文件总是全量落原句，避免局部 payload 让未提交行丢失。"""
    updates = {
        str(row.get("id")): dict(row)
        for row in rows
        if isinstance(row, dict) and row.get("id") is not None
    }
    normalized = []
    for segment in transcript.segments:
        update = updates.get(segment.id, {})
        row: dict[str, Any] = {
            "id": segment.id,
            "checked": bool(update.get("checked", False)),
            "text": str(update.get("text", segment.text)),
        }
        for field in ("cuts", "trim", "nudge"):
            if field in update:
                row[field] = copy.deepcopy(update[field])
        role = update.get("role")
        if role in EDL_ROLES:
            row["role"] = role
        locked = update.get("locked")
        if isinstance(locked, bool):
            row["locked"] = locked
        normalized.append(row)
    return normalized


def _decode_path_parts(raw_path: str) -> list[str]:
    """URL path → 各段解码后的列表。

    浏览器会把中文项目 ID 百分号编码；http.server 又把原始字节按 latin-1 解码。
    两种来源都还原成真实 UTF-8 字符串，否则中文文件名的项目全部 404。
    """
    try:
        raw_path = raw_path.encode("iso-8859-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        pass
    return [unquote(part) for part in raw_path.split("/") if part]


def _validated_api_key(value: Any) -> str:
    if not isinstance(value, str) or not value or any(char.isspace() for char in value):
        raise ValueError("API Key 不能为空且不能包含空白字符")
    return value


def _redacted_network_error(exc: BaseException, secret: str) -> str:
    raw = str(exc).replace(secret, "[REDACTED]")[:160]
    return f"请求失败：{raw}" if raw else "请求失败，请检查网络连接"


def _redact_known_secrets(message: str) -> str:
    """兜底脱敏：任意错误文本里出现当前生效的 API key 值时替换为掩码。

    覆盖所有异常出口（HTTP 错误响应、后台任务 error 落库），
    无需猜测异常来源——只匹配已知密钥值本身。
    """
    if not message:
        return message
    store = EnvStore()
    secrets = set()
    for key_name in ("DASHSCOPE_API_KEY",):
        value, _ = store.effective(key_name)
        if value and len(value) >= 8:
            secrets.add(value)
    llm_key, _, _ = resolve_llm_api_key(store)
    if llm_key and len(llm_key) >= 8:
        secrets.add(llm_key)
    for secret in secrets:
        message = message.replace(secret, mask_api_key(secret))
    return message


ROUTES: dict[tuple[str, str], str] = {
    ("GET", "/"): "_route_index",
    ("GET", "/index.html"): "_route_index",
    ("GET", "/static/{asset}"): "_route_static",
    ("GET", "/favicon.ico"): "_route_favicon",
    ("GET", "/api/version"): "_route_version",
    ("GET", "/api/config"): "_route_config",
    ("GET", "/api/plan-intents"): "_route_plan_intents",
    ("GET", "/api/diagnostics"): "_route_diagnostics",
    ("POST", "/api/feedback/submit"): "_route_feedback_submit",
    ("GET", "/api/settings"): "_route_settings",
    ("GET", "/api/settings/asr"): "_route_settings_asr",
    ("PUT", "/api/settings/asr"): "_route_save_settings_asr",
    ("GET", "/api/brands"): "_route_brands",
    ("GET", "/api/style-packs"): "_route_style_packs",
    ("GET", "/api/subtitle-polish-diff"): "_route_subtitle_polish_diff",
    ("GET", "/api/settings/corrections"): "_route_corrections",
    ("PUT", "/api/settings/corrections"): "_route_save_corrections",
    ("PUT", "/api/settings/apikey"): "_route_save_api_key",
    ("POST", "/api/settings/apikey/test"): "_route_test_api_key",
    ("GET", "/api/settings/vocabulary"): "_route_vocabulary",
    ("PUT", "/api/settings/vocabulary"): "_route_save_vocabulary",
    ("GET", "/api/prompts/{mode}"): "_route_prompt",
    ("PUT", "/api/prompts/{mode}"): "_route_save_prompt",
    ("DELETE", "/api/prompts/{mode}"): "_route_reset_prompt",
    ("GET", "/api/projects"): "_route_projects",
    ("POST", "/api/projects/import-path"): "_route_import_path",
    ("POST", "/api/projects/upload"): "_route_upload",
    ("GET", "/api/projects/{id}"): "_route_project",
    ("GET", "/api/projects/{id}/gates"): "_route_project_gates",
    ("GET", "/api/projects/{id}/cuts"): "_route_cuts",
    ("POST", "/api/projects/{id}/cuts"): "_route_cuts",
    ("POST", "/api/projects/{id}/cuts/from-script"): "_route_cut_from_script",
    ("GET", "/api/projects/{id}/cuts/{name}/compose-report"): "_route_compose_report",
    ("DELETE", "/api/projects/{id}/cuts/{name}"): "_route_cut",
    ("GET", "/api/projects/{id}/editor"): "_route_editor",
    ("GET", "/api/projects/{id}/editor/{rest...}"): "_route_editor",
    ("GET", "/api/projects/{id}/state"): "_route_editor",
    ("GET", "/api/projects/{id}/intents"): "_route_project_plan_intents",
    ("GET", "/api/projects/{id}/rms"): "_route_rms",
    ("GET", "/api/projects/{id}/rms/{rest...}"): "_route_rms",
    ("GET", "/api/projects/{id}/ai/{mode}"): "_route_ai_suggestion",
    ("GET", "/api/projects/{id}/content-map"): "_route_content_map",
    ("PUT", "/api/projects/{id}/content-map"): "_route_save_content_map",
    ("POST", "/api/projects/{id}/content-map/analyze"): "_route_content_map_analyze",
    ("POST", "/api/projects/{id}/content-map/topics/{tid}/create-cut"): "_route_content_map_create_cut",
    ("GET", "/api/projects/{id}/quotes"): "_route_quotes",
    ("POST", "/api/projects/{id}/quotes/analyze"): "_route_quotes_analyze",
    ("POST", "/api/projects/{id}/quotes/{qid}/accept"): "_route_quote_accept",
    ("POST", "/api/projects/{id}/quotes/{qid}/reject"): "_route_quote_reject",
    ("GET", "/api/projects/{id}/budget"): "_route_budget",
    ("POST", "/api/projects/{id}/budget/fit"): "_route_budget_fit",
    ("PUT", "/api/projects/{id}/brief"): "_route_brief",
    ("GET", "/api/projects/{id}/export-checklist"): "_route_export_checklist",
    ("GET", "/api/projects/{id}/quality/corrections-preview"): "_route_corrections_preview",
    ("GET", "/api/projects/{id}/quality/report"): "_route_quality_report",
    ("GET", "/api/projects/{id}/filler-sweep/report"): "_route_filler_sweep_report",
    ("GET", "/api/projects/{id}/reference"): "_route_reference",
    ("GET", "/api/projects/{id}/speakers"): "_route_speakers",
    ("PUT", "/api/projects/{id}/speakers"): "_route_save_speakers",
    ("GET", "/api/projects/{id}/retake-report"): "_route_retake_report",
    ("GET", "/api/projects/{id}/semantic-review"): "_route_semantic_review",
    ("GET", "/api/projects/{id}/qa"): "_route_qa",
    ("GET", "/api/projects/{id}/polish/status"): "_route_polish_status",
    ("GET", "/api/projects/{id}/polish/style-state"): "_route_polish_style_state",
    ("GET", "/api/projects/{id}/polish/subtitle-polish-diff"): "_route_project_subtitle_polish_diff",
    ("GET", "/api/projects/{id}/polish/bgm-preview/{filename...}"): "_route_polish_bgm_preview_file",
    ("GET", "/api/projects/{id}/{rest...}"): "_route_unknown_project_get",
    ("POST", "/api/projects/{id}/ai/suggest"): "_route_ai_suggest",
    ("POST", "/api/projects/{id}/plans/generate"): "_route_plans_generate",
    ("POST", "/api/projects/{id}/quality/apply-corrections"): "_route_apply_corrections",
    ("POST", "/api/projects/{id}/quality/undo/{change_id}"): "_route_undo_changeset",
    ("POST", "/api/projects/{id}/quality/analyze"): "_route_quality_analyze",
    ("POST", "/api/projects/{id}/quality/issues/{issue_id}"): "_route_quality_issue",
    ("POST", "/api/projects/{id}/filler-sweep/analyze"): "_route_filler_sweep_analyze",
    ("POST", "/api/projects/{id}/reference"): "_route_reference",
    ("POST", "/api/projects/{id}/retranscribe"): "_route_retranscribe",
    ("POST", "/api/projects/{id}/retake-align"): "_route_retake_align",
    ("POST", "/api/projects/{id}/semantic-review"): "_route_semantic_review_run",
    ("POST", "/api/projects/{id}/semantic-review/items/{item_id}"): "_route_semantic_review_item",
    ("POST", "/api/projects/{id}/qa"): "_route_qa_run",
    ("POST", "/api/projects/{id}/qa/run"): "_route_qa_run",
    ("POST", "/api/projects/{id}/polish/handoff"): "_route_polish_handoff",
    ("POST", "/api/projects/{id}/polish/style-state"): "_route_polish_style_state_update",
    ("POST", "/api/projects/{id}/polish/bgm-preview-5s"): "_route_polish_bgm_preview_5s",
    ("POST", "/api/projects/{id}/polish/bgm-confirm"): "_route_polish_bgm_confirm",
    ("POST", "/api/projects/{id}/audition-slice"): "_route_audition_slice",
    ("POST", "/api/projects/{id}/{action}/suggest"): "_route_ai_suggest",
    ("POST", "/api/projects/{id}/{action}"): "_route_project_action",
    ("GET", "/media/{id}/source"): "_route_media_source",
    ("GET", "/media/{id}/source/{rest...}"): "_route_media_source",
    ("GET", "/media/{id}/exports/{filename}"): "_route_media_export",
    ("GET", "/media/{id}/polish/{cut}/{rest...}"): "_route_media_polish",
    ("GET", "/media/{id}/{rest...}"): "_route_unknown_media_get",
}


def _match_route(pattern: str, raw_path: str) -> dict[str, str] | None:
    if "{" not in pattern:
        return {} if raw_path == pattern else None
    pattern_parts = [part for part in pattern.split("/") if part]
    path_parts = _decode_path_parts(raw_path)
    params: dict[str, str] = {}
    path_index = 0
    for pattern_part in pattern_parts:
        if pattern_part.startswith("{") and pattern_part.endswith("...}"):
            if path_index >= len(path_parts):
                return None
            params[pattern_part[1:-4]] = "/".join(path_parts[path_index:])
            path_index = len(path_parts)
            break
        if path_index >= len(path_parts):
            return None
        if pattern_part.startswith("{") and pattern_part.endswith("}"):
            params[pattern_part[1:-1]] = path_parts[path_index]
        elif pattern_part != path_parts[path_index]:
            return None
        path_index += 1
    return params if path_index == len(path_parts) else None


def _resolve_route(method: str, raw_path: str) -> tuple[str, dict[str, str]] | None:
    for (route_method, pattern), handler_name in ROUTES.items():
        if route_method != method:
            continue
        params = _match_route(pattern, raw_path)
        if params is not None:
            return handler_name, params
    return None


def _handler_factory(app: StudioApplication):
    class StudioHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:  # noqa: N802 - http.server 约定。
            self._dispatch("GET")

        def do_POST(self) -> None:  # noqa: N802 - http.server 约定。
            self._dispatch("POST")

        def do_PUT(self) -> None:  # noqa: N802 - http.server 约定。
            self._dispatch("PUT")

        def do_DELETE(self) -> None:  # noqa: N802 - http.server 约定。
            self._dispatch("DELETE")

        def _verify_request_boundary(self, parsed) -> None:
            """P0 服务边界守卫：配置令牌时强校验身份；无令牌时仅允许直接回环访问，阻断反向代理与跨站/DNS重绑定。"""
            raw_token = getattr(app, "auth_token", None)
            token_expected = raw_token.strip() if isinstance(raw_token, str) and raw_token.strip() else None
            if token_expected:
                candidates: list[str] = []
                auth_header = (self.headers.get("Authorization") or "").strip()
                if auth_header.lower().startswith("bearer "):
                    candidates.append(auth_header[7:].strip())
                custom_hdr = (self.headers.get("X-TalkCut-Token") or "").strip()
                if custom_hdr:
                    candidates.append(custom_hdr)
                query_tokens = parse_qs(parsed.query).get("token") or []
                for qt in query_tokens:
                    if isinstance(qt, str) and qt.strip():
                        candidates.append(qt.strip())
                cookie_header = self.headers.get("Cookie") or ""
                if cookie_header:
                    jar = SimpleCookie()
                    try:
                        jar.load(cookie_header)
                    except Exception:  # noqa: BLE001
                        jar = SimpleCookie()
                    morsel = jar.get("talkcut_studio_token")
                    if morsel and morsel.value:
                        candidates.append(morsel.value.strip())
                if not any(hmac.compare_digest(c, token_expected) for c in candidates):
                    raise UnauthorizedError("未授权访问：缺少或无效的 Studio 访问令牌")
                return

            client_ip = self.client_address[0] if self.client_address else ""
            if not _is_loopback_host(client_ip):
                raise ForbiddenError("未配置访问令牌时拒绝非回环客户端访问 Studio")
            for hdr_name in _PROXY_FORWARD_HEADERS:
                if self.headers.get(hdr_name) is not None:
                    raise ForbiddenError(
                        "检测到反向代理转发头；未配置访问令牌（--auth-token / TALKCUT_STUDIO_TOKEN）时拒绝通过代理访问"
                    )
            host_header = self.headers.get("Host")
            if host_header is not None and not _is_loopback_host(_extract_host_hostname(host_header)):
                raise ForbiddenError("非法 Host 头：未配置访问令牌时仅允许回环地址访问 Studio")
            origin_header = (self.headers.get("Origin") or "").strip()
            if origin_header:
                origin_host = urlparse(origin_header).hostname
                if not _is_loopback_host(origin_host):
                    raise ForbiddenError("拒绝非回环 Origin 跨站访问本地 Studio")

        def _dispatch(self, method: str) -> None:
            parsed = urlparse(self.path)
            try:
                self._verify_request_boundary(parsed)
                resolved = _resolve_route(method, parsed.path)
                if resolved is None:
                    return self._send_error_json(404, "not found")
                handler_name, params = resolved
                handler = getattr(self, handler_name)
                handler(parsed, params)
            except UnauthorizedError as exc:
                self._send_error_json(401, str(exc))
            except ForbiddenError as exc:
                self._send_error_json(403, str(exc))
            except NotFoundError as exc:
                self._send_error_json(404, str(exc))
            except PreconditionRequiredError as exc:
                if getattr(exc, "payload", None):
                    self._send_json(
                        {"ok": False, "error": _redact_known_secrets(str(exc)), **exc.payload},
                        status=428,
                    )
                else:
                    self._send_error_json(428, str(exc))
            except ConflictError as exc:
                if getattr(exc, "payload", None):
                    self._send_json(
                        {"ok": False, "error": _redact_known_secrets(str(exc)), **exc.payload},
                        status=409,
                    )
                else:
                    self._send_error_json(409, str(exc))
            except GoneError as exc:
                self._send_error_json(410, str(exc))
            except PayloadTooLargeError as exc:
                self.close_connection = True
                self._send_error_json(413, str(exc))
            except ValueError as exc:
                self._send_error_json(400, str(exc))
            except Exception as exc:  # noqa: BLE001 - 本地工具返回可读错误。
                logger.exception("%s %s failed", method, self.path)
                self._send_error_json(500, str(exc))

        # ---------- 路由 handlers ----------
        def _route_index(self, _parsed, _params: dict[str, str]) -> None:
            self._send_file(STATIC_DIR / "index.html")

        def _route_static(self, _parsed, params: dict[str, str]) -> None:
            self._send_file(STATIC_DIR / Path(params["asset"]).name)

        def _route_favicon(self, _parsed, _params: dict[str, str]) -> None:
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _route_version(self, _parsed, _params: dict[str, str]) -> None:
            self._send_json(get_version_info())

        def _route_config(self, _parsed, _params: dict[str, str]) -> None:
            self._send_json({"feedback_url": app.feedback_url})

        def _route_plan_intents(self, _parsed, _params: dict[str, str]) -> None:
            self._send_json(app.plan_intents())

        def _route_diagnostics(self, _parsed, _params: dict[str, str]) -> None:
            self._send_json(app.diagnostics(service_port=int(self.server.server_address[1])))

        def _route_feedback_submit(self, _parsed, _params: dict[str, str]) -> None:
            self._send_json(
                app.submit_feedback(
                    self._read_json_body(),
                    service_port=int(self.server.server_address[1]),
                )
            )

        def _route_settings(self, _parsed, _params: dict[str, str]) -> None:
            self._send_json(app.settings())

        def _route_settings_asr(self, _parsed, _params: dict[str, str]) -> None:
            self._send_json(app.settings_asr())

        def _route_save_settings_asr(self, _parsed, _params: dict[str, str]) -> None:
            self._send_json(app.save_settings_asr(self._read_json_body()))

        def _route_brands(self, _parsed, _params: dict[str, str]) -> None:
            self._send_json(app.list_brand_presets())

        def _route_style_packs(self, _parsed, _params: dict[str, str]) -> None:
            self._send_json(app.list_style_packs())

        def _route_subtitle_polish_diff(self, parsed, _params: dict[str, str]) -> None:
            qs = parse_qs(parsed.query)
            raw_pid = str((qs.get("project") or qs.get("project_id") or [""])[0]).strip()
            project = self._project(raw_pid) if raw_pid else None
            self._send_json(app.get_subtitle_polish_diff(project, cut=self._cut(parsed)))

        def _route_corrections(self, _parsed, _params: dict[str, str]) -> None:
            self._send_json(app.corrections())

        def _route_save_corrections(self, _parsed, _params: dict[str, str]) -> None:
            self._send_json(app.save_corrections(self._read_json_body()))

        def _route_save_api_key(self, _parsed, _params: dict[str, str]) -> None:
            self._send_json(app.save_api_key(self._read_json_body()))

        def _route_test_api_key(self, _parsed, _params: dict[str, str]) -> None:
            self._send_json(app.test_api_key(self._read_json_body()))

        def _route_vocabulary(self, _parsed, _params: dict[str, str]) -> None:
            self._send_json(app.vocabulary())

        def _route_save_vocabulary(self, _parsed, _params: dict[str, str]) -> None:
            self._send_json(app.save_vocabulary(self._read_json_body()))

        def _route_prompt(self, _parsed, params: dict[str, str]) -> None:
            self._send_json(app.prompt(params["mode"]))

        def _route_save_prompt(self, _parsed, params: dict[str, str]) -> None:
            self._send_json(app.save_prompt(params["mode"], self._read_json_body()))

        def _route_reset_prompt(self, _parsed, params: dict[str, str]) -> None:
            app.reset_prompt(params["mode"])
            self._send_json({"ok": True})

        def _route_projects(self, _parsed, _params: dict[str, str]) -> None:
            self._send_json({"projects": app.workspace.list_projects(include_fallback=True)})

        def _route_import_path(self, _parsed, _params: dict[str, str]) -> None:
            body = self._read_json_body()
            self._send_json(
                app.import_path(
                    str(body.get("path") or ""),
                    body.get("name"),
                    enforce_allowed_roots=True,
                )
            )

        def _route_upload(self, parsed, _params: dict[str, str]) -> None:
            query = parse_qs(parsed.query)
            filename = (query.get("filename") or [""])[0]
            length = int(self.headers.get("Content-Length", "0") or 0)
            self._send_json(app.import_upload(filename, self.rfile, length))

        def _route_project(self, parsed, params: dict[str, str]) -> None:
            query = parse_qs(parsed.query)
            cut = str(query["cut"][0]) if query.get("cut") else None
            self._send_json(app.project_detail(self._project(params["id"]), cut=cut))

        def _route_project_gates(self, parsed, params: dict[str, str]) -> None:
            query = parse_qs(parsed.query)
            cut = str(query["cut"][0]) if query.get("cut") else None
            self._send_json(app.get_project_gates(self._project(params["id"]), cut=cut))

        def _route_editor(self, parsed, params: dict[str, str]) -> None:
            self._send_json(app.editor_state(self._project(params["id"]), cut=self._cut(parsed)))

        def _route_project_plan_intents(self, _parsed, params: dict[str, str]) -> None:
            self._project(params["id"])
            self._send_json(app.plan_intents())

        def _route_audition_slice(self, parsed, params: dict[str, str]) -> None:
            project = self._project(params["id"])
            wav_bytes, meta = app.audition_slice(
                project,
                self._read_json_body(),
                cut=self._cut(parsed),
            )
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(len(wav_bytes)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Audition-Start-Ms", str(meta["start_ms"]))
            self.send_header("X-Audition-Duration-Ms", str(meta["duration_ms"]))
            self.send_header(
                "X-Audition-Segments",
                json.dumps(meta["segments"], separators=(",", ":")),
            )
            self.send_header("X-Audition-Cache", str(meta.get("cache") or "miss"))
            self.send_header(
                "Access-Control-Expose-Headers",
                "X-Audition-Start-Ms, X-Audition-Duration-Ms, X-Audition-Segments, X-Audition-Cache",
            )
            self.end_headers()
            self.wfile.write(wav_bytes)

        def _route_rms(self, parsed, params: dict[str, str]) -> None:
            query = parse_qs(parsed.query)
            start_ms = int((query.get("start_ms") or ["0"])[0])
            end_ms = int((query.get("end_ms") or ["0"])[0])
            self._send_json(app.rms_slice(self._project(params["id"]), start_ms, end_ms, cut=self._cut(parsed)))

        def _route_ai_suggestion(self, parsed, params: dict[str, str]) -> None:
            self._send_json(app.ai_suggestion(self._project(params["id"]), params["mode"], cut=self._cut(parsed)))

        def _route_content_map(self, _parsed, params: dict[str, str]) -> None:
            self._send_json(app.get_content_map(self._project(params["id"])))

        def _route_save_content_map(self, _parsed, params: dict[str, str]) -> None:
            self._send_json(
                app.save_content_map(
                    self._project(params["id"]),
                    self._read_json_body(),
                )
            )

        def _route_content_map_analyze(self, _parsed, params: dict[str, str]) -> None:
            self._read_json_body()
            self._send_json(
                app.start_content_map_analysis(self._project(params["id"]))
            )

        def _route_content_map_create_cut(self, _parsed, params: dict[str, str]) -> None:
            self._send_json(
                app.create_cut_from_content_topic(
                    self._project(params["id"]),
                    params["tid"],
                    self._read_json_body(),
                )
            )

        def _route_quotes(self, _parsed, params: dict[str, str]) -> None:
            self._send_json(app.get_quote_candidates(self._project(params["id"])))

        def _route_quotes_analyze(self, _parsed, params: dict[str, str]) -> None:
            self._send_json(
                app.start_quote_analysis(
                    self._project(params["id"]),
                    self._read_json_body(),
                )
            )

        def _route_quote_accept(self, _parsed, params: dict[str, str]) -> None:
            self._send_json(
                app.accept_quote_candidate(
                    self._project(params["id"]),
                    params["qid"],
                    self._read_json_body(),
                )
            )

        def _route_quote_reject(self, _parsed, params: dict[str, str]) -> None:
            self._read_json_body()
            self._send_json(
                app.reject_quote_candidate(
                    self._project(params["id"]),
                    params["qid"],
                )
            )

        def _route_budget(self, parsed, params: dict[str, str]) -> None:
            self._send_json(
                app.duration_budget(
                    self._project(params["id"]),
                    cut=self._cut(parsed),
                )
            )

        def _route_budget_fit(self, parsed, params: dict[str, str]) -> None:
            self._send_json(
                app.fit_duration_budget(
                    self._project(params["id"]),
                    self._read_json_body(),
                    cut=self._cut(parsed),
                )
            )

        def _route_brief(self, parsed, params: dict[str, str]) -> None:
            self._send_json(
                app.save_brief(
                    self._project(params["id"]),
                    self._read_json_body(),
                    cut=self._cut(parsed),
                )
            )

        def _route_export_checklist(self, parsed, params: dict[str, str]) -> None:
            self._send_json(
                app.export_checklist(
                    self._project(params["id"]),
                    cut=self._cut(parsed),
                )
            )

        def _route_corrections_preview(self, parsed, params: dict[str, str]) -> None:
            self._send_json(app.corrections_preview(self._project(params["id"]), cut=self._cut(parsed)))

        def _route_quality_report(self, parsed, params: dict[str, str]) -> None:
            self._send_json(app.quality_report(self._project(params["id"]), cut=self._cut(parsed)))

        def _route_filler_sweep_report(self, parsed, params: dict[str, str]) -> None:
            self._send_json(
                app.filler_sweep_report(
                    self._project(params["id"]),
                    cut=self._cut(parsed),
                )
            )

        def _route_cuts(self, _parsed, params: dict[str, str]) -> None:
            project = self._project(params["id"])
            if self.command == "GET":
                self._send_json(app.list_cuts(project))
                return
            self._send_json(app.create_cut(project, self._read_json_body()))

        def _route_cut(self, _parsed, params: dict[str, str]) -> None:
            self._send_json(app.delete_cut(self._project(params["id"]), params["name"]))

        def _route_cut_from_script(self, _parsed, params: dict[str, str]) -> None:
            self._send_json(
                app.create_cut_from_script(
                    self._project(params["id"]),
                    self._read_json_body(),
                )
            )

        def _route_compose_report(self, _parsed, params: dict[str, str]) -> None:
            self._send_json(
                app.compose_report(self._project(params["id"]), params["name"])
            )

        def _route_reference(self, parsed, params: dict[str, str]) -> None:
            project = self._project(params["id"])
            if self.command == "GET":
                self._send_json(app.reference_info(project, cut=self._cut(parsed)))
                return
            query = parse_qs(parsed.query)
            filename = (query.get("filename") or [""])[0]
            if filename:
                length = int(self.headers.get("Content-Length", "0") or 0)
                self._send_json(
                    app.save_reference_upload(
                        project,
                        filename,
                        self.rfile,
                        length,
                        cut=self._cut(parsed),
                    )
                )
                return
            body = self._read_json_body()
            self._send_json(app.save_reference_path(project, body.get("path"), cut=self._cut(parsed)))

        def _route_unknown_project_get(self, _parsed, params: dict[str, str]) -> None:
            self._project(params["id"])
            self._send_error_json(404, "not found")

        def _route_ai_suggest(self, parsed, params: dict[str, str]) -> None:
            project = self._project(params["id"])
            self._send_json(app.start_ai(project, self._read_json_body(), cut=self._cut(parsed)))

        def _route_plans_generate(self, _parsed, params: dict[str, str]) -> None:
            self._send_json(
                app.start_plan_generation(
                    self._project(params["id"]),
                    self._read_json_body(),
                )
            )

        def _route_apply_corrections(self, parsed, params: dict[str, str]) -> None:
            self._read_json_body()
            project = self._project(params["id"])
            self._send_json(app.apply_dictionary_corrections(project, cut=self._cut(parsed)))

        def _route_undo_changeset(self, parsed, params: dict[str, str]) -> None:
            self._read_json_body()
            project = self._project(params["id"])
            self._send_json(app.undo_dictionary_changeset(project, params["change_id"], cut=self._cut(parsed)))

        def _route_quality_analyze(self, parsed, params: dict[str, str]) -> None:
            self._send_json(
                app.analyze_quality(
                    self._project(params["id"]),
                    self._read_json_body(),
                    cut=self._cut(parsed),
                )
            )

        def _route_filler_sweep_analyze(self, parsed, params: dict[str, str]) -> None:
            self._read_json_body()
            self._send_json(
                app.start_filler_sweep(
                    self._project(params["id"]),
                    cut=self._cut(parsed),
                )
            )

        def _route_quality_issue(self, parsed, params: dict[str, str]) -> None:
            try:
                report = app.update_quality_issue(
                    self._project(params["id"]),
                    params["issue_id"],
                    self._read_json_body(),
                    cut=self._cut(parsed),
                )
            except KeyError:
                self._send_error_json(404, "quality issue not found")
                return
            self._send_json(report)

        def _route_retranscribe(self, _parsed, params: dict[str, str]) -> None:
            body = self._read_json_body()
            self._send_json(app.retranscribe(self._project(params["id"]), body))

        def _route_speakers(self, _parsed, params: dict[str, str]) -> None:
            self._send_json(app.project_speakers(self._project(params["id"])))

        def _route_save_speakers(self, _parsed, params: dict[str, str]) -> None:
            self._send_json(app.save_project_speakers(self._project(params["id"]), self._read_json_body()))

        def _route_retake_align(self, parsed, params: dict[str, str]) -> None:
            self._send_json(
                app.run_retake_align(
                    self._project(params["id"]),
                    self._read_json_body(),
                    cut=self._cut(parsed),
                )
            )

        def _route_retake_report(self, parsed, params: dict[str, str]) -> None:
            self._send_json(app.retake_report(self._project(params["id"]), cut=self._cut(parsed)))

        def _route_semantic_review(self, parsed, params: dict[str, str]) -> None:
            self._send_json(app.get_semantic_review(self._project(params["id"]), cut=self._cut(parsed)))

        def _route_semantic_review_run(self, parsed, params: dict[str, str]) -> None:
            self._send_json(
                app.start_semantic_review(
                    self._project(params["id"]),
                    self._read_json_body(),
                    cut=self._cut(parsed),
                )
            )

        def _route_semantic_review_item(self, parsed, params: dict[str, str]) -> None:
            self._send_json(
                app.resolve_semantic_item(
                    self._project(params["id"]),
                    params["item_id"],
                    self._read_json_body(),
                    cut=self._cut(parsed),
                )
            )

        def _route_qa(self, parsed, params: dict[str, str]) -> None:
            self._send_json(app.get_qa_report(self._project(params["id"]), cut=self._cut(parsed)))

        def _route_qa_run(self, parsed, params: dict[str, str]) -> None:
            self._send_json(
                app.run_qa(
                    self._project(params["id"]),
                    self._read_json_body(),
                    cut=self._cut(parsed),
                )
            )

        def _route_polish_handoff(self, parsed, params: dict[str, str]) -> None:
            self._send_json(
                app.start_polish_handoff(
                    self._project(params["id"]),
                    self._read_json_body(),
                    cut=self._cut(parsed),
                )
            )

        def _route_polish_status(self, parsed, params: dict[str, str]) -> None:
            self._send_json(app.get_polish_status(self._project(params["id"]), cut=self._cut(parsed)))

        def _route_polish_style_state(self, parsed, params: dict[str, str]) -> None:
            self._send_json(app.get_polish_style_state(self._project(params["id"]), cut=self._cut(parsed)))

        def _route_project_subtitle_polish_diff(self, parsed, params: dict[str, str]) -> None:
            self._send_json(app.get_subtitle_polish_diff(self._project(params["id"]), cut=self._cut(parsed)))

        def _route_polish_style_state_update(self, parsed, params: dict[str, str]) -> None:
            self._send_json(
                app.update_polish_style_state(
                    self._project(params["id"]),
                    self._read_json_body(),
                    cut=self._cut(parsed),
                )
            )

        def _route_polish_bgm_preview_5s(self, parsed, params: dict[str, str]) -> None:
            self._send_json(
                app.preview_polish_bgm_5s(
                    self._project(params["id"]),
                    self._read_json_body(),
                    cut=self._cut(parsed),
                )
            )

        def _route_polish_bgm_preview_file(self, parsed, params: dict[str, str]) -> None:
            project = self._project(params["id"])
            cut = self._cut(parsed)
            raw_name = params.get("filename") or ""
            # 严格拦截目录穿越（含 URL 编码后的 ..、斜杠、反斜杠、空字节等）
            if (
                not raw_name
                or ".." in raw_name
                or "/" in raw_name
                or "\\" in raw_name
                or "\x00" in raw_name
                or raw_name in {".", ".."}
            ):
                return self._send_error_json(403, "非法路径访问")
            preview_root = app._polish_bgm_preview_dir(project, cut=cut).resolve()
            target = (preview_root / raw_name).resolve()
            try:
                target.relative_to(preview_root)
            except ValueError:
                return self._send_error_json(403, "非法路径访问")
            if target.parent != preview_root:
                return self._send_error_json(403, "非法路径访问")
            if target.suffix.lower() not in _PREVIEW_AUDIO_EXTENSIONS:
                return self._send_error_json(403, "仅允许访问试听音频产物")
            if not target.is_file():
                return self._send_error_json(404, "试听音频不存在")
            _serve_file_with_range(self, target)

        def _route_polish_bgm_confirm(self, parsed, params: dict[str, str]) -> None:
            self._send_json(
                app.confirm_polish_bgm(
                    self._project(params["id"]),
                    self._read_json_body(),
                    cut=self._cut(parsed),
                )
            )

        def _route_project_action(self, parsed, params: dict[str, str]) -> None:
            project = self._project(params["id"])
            action = params["action"]
            if action == "retry":
                return self._send_json(app.retry(project))
            body = self._read_json_body()
            if action == "plan":
                return self._send_json(app.save_plan(project, body, cut=self._cut(parsed)))
            if action == "export":
                return self._send_json(app.start_export(project, body, cut=self._cut(parsed)))
            self._send_error_json(404, "not found")

        def _route_media_source(self, _parsed, params: dict[str, str]) -> None:
            project = self._project(params["id"])
            source = project.source_path
            if not source:
                return self._send_error_json(404, "源媒体不存在")
            try:
                resolved = source.expanduser().resolve(strict=False)
            except OSError:
                return self._send_error_json(403, "源媒体路径解析失败，已拒绝访问")
            if resolved.suffix.lower() not in _ALLOWED_SOURCE_MEDIA_EXTENSIONS:
                return self._send_error_json(403, "源媒体后缀不在安全音视频白名单内，已拒绝读取")
            if not app._is_authorized_source_media(project, resolved):
                return self._send_error_json(403, "源媒体路径越出授权目录边界，已拒绝读取")
            if not resolved.is_file():
                return self._send_error_json(404, "源媒体不存在")
            _serve_file_with_range(self, resolved)

        def _route_media_export(self, parsed, params: dict[str, str]) -> None:
            project = self._project(params["id"])
            target = project.cut_exports_dir(self._cut(parsed)) / Path(params["filename"]).name
            if not target.exists():
                return self._send_error_json(404, "导出文件不存在")
            _serve_file_with_range(self, target, as_download=True)

        def _route_media_polish(self, _parsed, params: dict[str, str]) -> None:
            project = self._project(params["id"])
            try:
                resolved = project.resolve_cut(params["cut"])
            except PermissionError as exc:
                raise ForbiddenError(str(exc)) from exc
            polish_root = resolved.polish_dir.resolve()
            if not is_within_root(polish_root, project.dir):
                return self._send_error_json(403, "非法路径访问")
            rel_rest = params.get("rest") or ""
            target = (polish_root / rel_rest).resolve()
            try:
                target.relative_to(polish_root)
            except ValueError:
                return self._send_error_json(403, "非法路径访问")
            if not target.is_file():
                return self._send_error_json(404, "Polish 产物不存在")
            _serve_file_with_range(self, target)

        def _route_unknown_media_get(self, _parsed, params: dict[str, str]) -> None:
            self._project(params["id"])
            self._send_error_json(404, "not found")

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - 基类签名。
            return

        def _project(self, project_id: str) -> Project:
            # P1-01：在查缓存或触碰文件系统前严格校验 project_id 为单个合法路径分量，防越出工作区根
            if (
                not isinstance(project_id, str)
                or not project_id
                or project_id in {".", ".."}
                or "/" in project_id
                or "\\" in project_id
                or "\x00" in project_id
                or Path(project_id).name != project_id
            ):
                raise ForbiddenError("非法项目 ID")
            ws_root = app.workspace.root.resolve()
            cand_dir = (ws_root / project_id).resolve(strict=False)
            if cand_dir.parent != ws_root or not cand_dir.is_relative_to(ws_root):
                raise ForbiddenError("非法项目路径访问")
            project = app.workspace.get(project_id, allow_fallback=True)
            if project is None:
                raise NotFoundError(f"项目不存在：{project_id}")
            if project.dir.resolve().parent != ws_root:
                raise ForbiddenError("非法项目路径访问")
            return project

        @staticmethod
        def _cut(parsed) -> str:
            return str((parse_qs(parsed.query).get("cut") or ["default"])[0])

        def _read_json_body(self, *, max_bytes: int = _MAX_JSON_BODY_BYTES) -> dict[str, Any]:
            raw_len = self.headers.get("Content-Length", "0")
            try:
                length = int(raw_len or 0)
            except ValueError as exc:
                raise ValueError("无效的 Content-Length 请求头") from exc
            if length < 0:
                raise ValueError("无效的 Content-Length 请求头")
            if length == 0:
                return {}
            if length > max_bytes:
                raise PayloadTooLargeError(
                    f"JSON 请求体过大（{length} 字节，上限 {max_bytes} 字节）"
                )
            raw_bytes = self.rfile.read(length)
            if len(raw_bytes) > max_bytes:
                raise PayloadTooLargeError(
                    f"JSON 请求体过大（{len(raw_bytes)} 字节，上限 {max_bytes} 字节）"
                )
            payload = json.loads(raw_bytes.decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("JSON body 必须是 object")
            return payload

        def _send_file(self, path: Path) -> None:
            if not path.is_file():
                return self._send_error_json(404, f"文件不存在：{path.name}")
            body = path.read_bytes()
            content_type = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
            self.send_response(200)
            self.send_header("Content-Type", f"{content_type}; charset=utf-8" if content_type.startswith("text/") else content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, payload: dict[str, Any], status: int = 200) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_error_json(self, status: int, message: str) -> None:
            self._send_json({"ok": False, "error": _redact_known_secrets(message)}, status=status)

    return StudioHandler


def _serve_file_with_range(handler: BaseHTTPRequestHandler, path: Path, *, as_download: bool = False) -> None:
    size = path.stat().st_size
    range_header = handler.headers.get("Range", "")
    start = 0
    end = size - 1
    status = 200
    if range_header.startswith("bytes="):
        status = 206
        range_value = range_header.removeprefix("bytes=").split(",", 1)[0]
        raw_start, _, raw_end = range_value.partition("-")
        if raw_start:
            start = int(raw_start)
        if raw_end:
            end = int(raw_end)
        end = min(end, size - 1)
        start = min(max(0, start), end)
    length = end - start + 1
    content_type = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
    handler.send_response(status)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Accept-Ranges", "bytes")
    handler.send_header("Content-Length", str(length))
    if as_download:
        handler.send_header("Content-Disposition", f'attachment; filename="{path.name}"')
    if status == 206:
        handler.send_header("Content-Range", f"bytes {start}-{end}/{size}")
    handler.end_headers()
    with path.open("rb") as file_obj:
        file_obj.seek(start)
        remaining = length
        while remaining > 0:
            chunk = file_obj.read(min(1024 * 256, remaining))
            if not chunk:
                break
            try:
                handler.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                return
            remaining -= len(chunk)


def bind_server(app: StudioApplication, *, host: str, port: int) -> tuple[ThreadingHTTPServer, int]:
    raw_token = getattr(app, "auth_token", None)
    has_auth_token = isinstance(raw_token, str) and bool(raw_token.strip())
    if not _is_loopback_host(host) and not has_auth_token:
        raise ValueError(
            "安全护栏：非回环地址监听（如 0.0.0.0）必须先配置访问令牌（--auth-token 或环境变量 TALKCUT_STUDIO_TOKEN），"
            "拒绝匿名暴露本机 Studio 服务"
        )
    handler = _handler_factory(app)
    if port == 0:
        server = ThreadingHTTPServer((host, 0), handler)
        return server, int(server.server_address[1])
    last_error: OSError | None = None
    for candidate in range(port, port + 20):
        try:
            return ThreadingHTTPServer((host, candidate), handler), candidate
        except OSError as exc:
            last_error = exc
    raise OSError(f"could not bind to {host}:{port}-{port + 19}") from last_error


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="studio_web", description="Paper Edit Studio 本地服务")
    parser.add_argument("--workspace", default="workspace", help="项目工作区目录")
    parser.add_argument("--prompts-dir", default=str(DEFAULT_PROMPTS_DIR))
    parser.add_argument("--asr-script", default=None, help="改用旧版 OSS bash 脚本 ASR（覆盖默认 video2md 二进制）")
    parser.add_argument("--asr-binary", default=None, help="覆盖 video2md 的 mp4-md 二进制路径（默认用仓库 bin/ 下的 vendored 版本）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--auth-token", default=None, help="可选：访问令牌（监听非回环地址时必填，亦可用 TALKCUT_STUDIO_TOKEN）")
    parser.add_argument("--no-auto-ai", action="store_true", help="ASR 后不自动跑口播精剪")
    parser.add_argument("--feedback-url", default=None, help="「反馈问题」入口地址（默认取 STUDIO_FEEDBACK_URL，空字符串隐藏入口）")
    parser.add_argument("--open", action="store_true", help="启动后自动打开浏览器")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    if args.asr_script:
        asr_runner = ShellAsrRunner(Path(args.asr_script))
    elif args.asr_binary:
        asr_runner = Video2mdAsrRunner(args.asr_binary)
    else:
        asr_runner = default_asr_runner()
    app = StudioApplication(
        Workspace(args.workspace),
        prompts_dir=Path(args.prompts_dir),
        asr_runner=asr_runner,
        auto_ai=not args.no_auto_ai,
        feedback_url=args.feedback_url,
        auth_token=args.auth_token,
    )
    server, actual_port = bind_server(app, host=args.host, port=args.port)
    url = f"http://{args.host}:{actual_port}/"
    print(url, flush=True)
    if args.open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
