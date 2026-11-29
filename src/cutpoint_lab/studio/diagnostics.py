from __future__ import annotations

import json
import logging
import os
import platform
import re
import shutil
import subprocess
from collections import deque
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path
from typing import Any

from .config import DEFAULT_API_VAULT_PATH, EnvStore, resolve_llm_api_key, resolve_secret_key

SCHEMA = "paper-edit-diagnostics/v1"
MAX_LOG_RECORDS = 100
MAX_FIELD_LENGTH = 80
MAX_METADATA_LENGTH = 160
_TOKEN = re.compile(r"^[A-Za-z0-9_.:-]+$")
_LEVELS = {"warning", "error", "critical"}
_SECTIONS = ("product", "system", "toolchain", "service", "configuration", "recent_errors")

PRIVACY = {
    "fields": [
        "产品版本与 commit",
        "操作系统、Python 与架构",
        "ffmpeg、服务状态与配置是否已设置",
        "错误代码、组件、时间戳与 HTTP 状态等元数据",
    ],
    "retention_hint": "诊断信息只在确认提交反馈时随工单发送，由反馈系统按工单策略保留。",
}


def _privacy() -> dict[str, Any]:
    return {
        "fields": list(PRIVACY["fields"]),
        "retention_hint": PRIVACY["retention_hint"],
    }


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _bounded_text(value: Any, limit: int = MAX_METADATA_LENGTH) -> str:
    if not isinstance(value, str):
        return ""
    return value.replace("\r", " ").replace("\n", " ").strip()[:limit]


def _token(value: Any, fallback: str) -> str:
    text = value.strip() if isinstance(value, str) else ""
    if not text or not _TOKEN.fullmatch(text):
        return fallback
    return text[:MAX_FIELD_LENGTH]


def _package_version() -> str:
    override = os.environ.get("STUDIO_BUILD_VERSION", "").strip()
    if override and _TOKEN.fullmatch(override):
        return override[:MAX_METADATA_LENGTH]
    try:
        return metadata.version("cutpoint-lab")[:MAX_METADATA_LENGTH]
    except metadata.PackageNotFoundError:
        return "0.1.0"


def _git_dir(repo_root: Path) -> Path | None:
    git_path = repo_root / ".git"
    try:
        if git_path.is_dir():
            return git_path
        content = git_path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not content.startswith("gitdir:"):
        return None
    target = Path(content.removeprefix("gitdir:").strip())
    return target if target.is_absolute() else (repo_root / target).resolve()


def _git_commit(repo_root: Path) -> str | None:
    git_dir = _git_dir(repo_root)
    if git_dir is None:
        return None
    try:
        head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if re.fullmatch(r"[0-9a-fA-F]{7,64}", head):
        return head[:12]
    if not head.startswith("ref: "):
        return None
    ref = head.removeprefix("ref: ").strip()
    if not ref or ".." in ref or ref.startswith(("/", "\\")):
        return None
    try:
        value = (git_dir / ref).read_text(encoding="utf-8").strip()
    except OSError:
        try:
            packed = (git_dir / "packed-refs").read_text(encoding="utf-8")
        except OSError:
            return None
        value = ""
        for line in packed.splitlines():
            sha, _, name = line.partition(" ")
            if name == ref:
                value = sha
                break
    return value[:12] if re.fullmatch(r"[0-9a-fA-F]{7,64}", value) else None


def _ffmpeg_version() -> dict[str, Any]:
    executable = shutil.which("ffmpeg")
    if not executable:
        return {"available": False}
    try:
        result = subprocess.run(
            [executable, "-version"],
            capture_output=True,
            check=False,
            text=True,
            timeout=3,
            env={"PATH": os.environ.get("PATH", "")},
        )
    except (OSError, subprocess.SubprocessError):
        return {"available": False}
    first_line = (result.stdout or result.stderr or "").splitlines()
    match = re.search(r"\bffmpeg version\s+([A-Za-z0-9._+-]+)", first_line[0] if first_line else "")
    result_data: dict[str, Any] = {"available": result.returncode == 0}
    if match:
        result_data["version"] = match.group(1)[:MAX_METADATA_LENGTH]
    return result_data


class DiagnosticLogBuffer(logging.Handler):
    """只保留结构化错误元数据，不读取日志正文。"""

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.records: deque[dict[str, Any]] = deque(maxlen=MAX_LOG_RECORDS)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            level = record.levelname.lower()
            if level not in _LEVELS:
                return
            item: dict[str, Any] = {
                "at": datetime.fromtimestamp(record.created, UTC).isoformat().replace("+00:00", "Z"),
                "level": level,
                "code": _token(getattr(record, "diagnostic_code", None), f"unclassified_{level}"),
                "component": _token(record.name, "unknown"),
            }
            http_status = getattr(record, "http_status", None)
            if isinstance(http_status, int) and not isinstance(http_status, bool) and 100 <= http_status <= 599:
                item["http_status"] = http_status
            self.records.append(item)
        except Exception:
            return

    def snapshot(self) -> list[dict[str, Any]]:
        return [dict(record) for record in self.records]

    def clear(self) -> None:
        self.records.clear()


DIAGNOSTIC_LOGS = DiagnosticLogBuffer()
_studio_logger = logging.getLogger("studio")
if DIAGNOSTIC_LOGS not in _studio_logger.handlers:
    _studio_logger.addHandler(DIAGNOSTIC_LOGS)


def _sanitize_record(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    at = _bounded_text(value.get("at"), MAX_METADATA_LENGTH)
    level = value.get("level") if value.get("level") in _LEVELS else "warning"
    item: dict[str, Any] = {
        "at": at,
        "level": level,
        "code": _token(value.get("code"), "unclassified"),
        "component": _token(value.get("component"), "unknown"),
    }
    http_status = value.get("http_status")
    if isinstance(http_status, int) and not isinstance(http_status, bool) and 100 <= http_status <= 599:
        item["http_status"] = http_status
    return item


def _sanitize_snapshot(diagnostics: dict[str, Any]) -> dict[str, Any]:
    snapshot: dict[str, Any] = {
        "schema": _bounded_text(diagnostics.get("schema")) or SCHEMA,
        "generated_at": _bounded_text(diagnostics.get("generated_at")),
    }
    product = diagnostics.get("product")
    if isinstance(product, dict):
        snapshot["product"] = {
            key: _bounded_text(product.get(key))
            for key in ("id", "version", "commit")
            if product.get(key) is not None
        }
    system = diagnostics.get("system")
    if isinstance(system, dict):
        snapshot["system"] = {
            key: _bounded_text(system.get(key), MAX_FIELD_LENGTH)
            for key in ("os", "release", "architecture", "python")
            if system.get(key) is not None
        }
    toolchain = diagnostics.get("toolchain")
    if isinstance(toolchain, dict) and isinstance(toolchain.get("ffmpeg"), dict):
        ffmpeg = toolchain["ffmpeg"]
        clean_ffmpeg: dict[str, Any] = {}
        if isinstance(ffmpeg.get("available"), bool):
            clean_ffmpeg["available"] = ffmpeg["available"]
        if ffmpeg.get("version") is not None:
            clean_ffmpeg["version"] = _bounded_text(ffmpeg.get("version"))
        snapshot["toolchain"] = {"ffmpeg": clean_ffmpeg}
    service = diagnostics.get("service")
    if isinstance(service, dict):
        clean_service: dict[str, Any] = {}
        if isinstance(service.get("healthy"), bool):
            clean_service["healthy"] = service["healthy"]
        if isinstance(service.get("uptime_seconds"), (int, float)) and not isinstance(service.get("uptime_seconds"), bool):
            clean_service["uptime_seconds"] = max(0, min(int(service["uptime_seconds"]), 31_536_000))
        if service.get("port") is None:
            clean_service["port"] = None
        elif isinstance(service.get("port"), int) and 1 <= service["port"] <= 65535:
            clean_service["port"] = service["port"]
        snapshot["service"] = clean_service
    configuration = diagnostics.get("configuration")
    if isinstance(configuration, dict):
        configured = configuration.get("configured")
        if isinstance(configured, dict):
            snapshot["configuration"] = {
                "configured": {
                    key: bool(configured.get(key))
                    for key in ("dashscope", "llm")
                },
                "note": "仅报告是否已配置，不包含配置值。",
            }
    if isinstance(diagnostics.get("recent_errors"), list):
        records = [
            clean
            for raw in diagnostics["recent_errors"][:MAX_LOG_RECORDS]
            if (clean := _sanitize_record(raw)) is not None
        ]
        snapshot["recent_errors"] = records
    snapshot["privacy"] = _privacy()
    return snapshot


def build_diagnostics(
    *,
    started_at: float,
    env_store: EnvStore | None = None,
    api_vault_path: str | Path = DEFAULT_API_VAULT_PATH,
    service_port: int | None = None,
) -> dict[str, Any]:
    repo_root = Path(__file__).resolve().parents[3]
    store = env_store or EnvStore()
    dashscope_key, _ = resolve_secret_key(
        "DASHSCOPE_API_KEY",
        store,
        api_vault_path=api_vault_path,
    )
    llm_key, _, _ = resolve_llm_api_key(store, api_vault_path=api_vault_path)
    now = datetime.now(UTC).timestamp()
    return {
        "schema": SCHEMA,
        "generated_at": _now_iso(),
        "product": {
            "id": "paper-edit-studio",
            "version": _package_version(),
            "commit": _git_commit(repo_root),
        },
        "system": {
            "os": platform.system(),
            "release": platform.release(),
            "architecture": platform.machine(),
            "python": platform.python_version(),
        },
        "toolchain": {"ffmpeg": _ffmpeg_version()},
        "service": {
            "healthy": True,
            "uptime_seconds": max(0, round(now - started_at)),
            "port": service_port,
        },
        "configuration": {
            "configured": {
                "dashscope": bool(dashscope_key),
                "llm": bool(llm_key),
            },
            "note": "仅报告是否已配置，不包含配置值。",
        },
        "recent_errors": DIAGNOSTIC_LOGS.snapshot(),
        "privacy": _privacy(),
    }


def selected_diagnostics(
    diagnostics: dict[str, Any],
    sections: list[str] | None,
) -> dict[str, Any]:
    if sections == []:
        return {}
    snapshot = _sanitize_snapshot(diagnostics)
    selected = set(_SECTIONS if sections is None else sections) & set(_SECTIONS)
    return {
        "schema": snapshot["schema"],
        "generated_at": snapshot["generated_at"],
        **{key: snapshot[key] for key in _SECTIONS if key in selected and key in snapshot},
        "privacy": snapshot["privacy"],
    }


def diagnostics_logs_text(diagnostics: dict[str, Any]) -> str:
    records = diagnostics.get("recent_errors") or []
    return json.dumps(records, ensure_ascii=False, separators=(",", ":")) if records else ""


def diagnostics_extra_json(diagnostics: dict[str, Any]) -> str:
    if not diagnostics:
        return "{}"
    return json.dumps(_sanitize_snapshot(diagnostics), ensure_ascii=False, separators=(",", ":"))
