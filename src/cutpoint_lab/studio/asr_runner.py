from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

from ..asr_local import LocalEngine, LocalSubprocessAsrRunner
from ..dashscope import convert_dashscope_transcript
from ..io import read_json, write_json
from ..video2md import convert_video2md_transcript
from .config import EnvStore, resolve_secret_key

_REPO_ROOT = Path(__file__).resolve().parents[3]

# 内置转写脚本（vendor 自 audio-asr-suite），随仓库分发；可用 --asr-script 覆盖。
DEFAULT_ASR_SCRIPT = _REPO_ROOT / "scripts" / "transcribe_media_recorded.sh"

# 内置 video2md 二进制（vendor，随仓库分发），按平台命名。
VENDORED_BIN_DIR = _REPO_ROOT / "bin"

DEFAULT_ASR_MODEL = "qwen-audio-3.1-asr-flash-filetrans"
DEFAULT_DASHSCOPE_API_BASE = "https://dashscope.aliyuncs.com/api/v1"

Transport = Callable[..., Any]


class AsrRunner(Protocol):
    def transcribe(self, media_path: Path, run_root: Path, *, source_video: str) -> dict[str, dict[str, Any]]:
        """返回 convert_dashscope_transcript 的 {transcript, vad} 结构。"""
        ...


class ShellAsrRunner:
    """封装 scripts/transcribe_media_recorded.sh：DashScope fun-asr 录音转写（词级时间戳）。

    脚本自行完成 ffmpeg 转 m4a、OSS 上传、任务轮询与产物落盘；
    密钥由脚本 source 仓库根 .env 获得（见 .env.example），这里不做注入。
    """

    def __init__(self, script_path: Path = DEFAULT_ASR_SCRIPT, *, timeout_seconds: int = 5400):
        self.script_path = Path(script_path)
        self.timeout_seconds = timeout_seconds

    def transcribe(self, media_path: Path, run_root: Path, *, source_video: str) -> dict[str, dict[str, Any]]:
        if not self.script_path.exists():
            raise RuntimeError(f"ASR 脚本不存在：{self.script_path}")
        run_root.mkdir(parents=True, exist_ok=True)
        output_md = run_root / f"{media_path.stem}.md"
        command = [
            str(self.script_path),
            "--input",
            str(media_path),
            "--output",
            str(output_md),
            "--output-dir",
            str(run_root),
            "--yes",
        ]
        result = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=self.timeout_seconds,
        )
        if result.returncode != 0:
            tail = "\n".join((result.stderr or "").strip().splitlines()[-8:])
            raise RuntimeError(f"ASR 脚本失败（exit {result.returncode}）：\n{tail}")
        raw = self._latest_raw_transcript(run_root)
        return convert_dashscope_transcript(read_json(raw), source_video=source_video)

    @staticmethod
    def _latest_raw_transcript(run_root: Path) -> Path:
        candidates = sorted(
            run_root.glob("asr-recorded-*/dashscope-transcript.json"),
            key=lambda path: path.stat().st_mtime,
        )
        if not candidates:
            raise RuntimeError(f"ASR 完成但未找到 dashscope-transcript.json：{run_root}")
        return candidates[-1]


def _vendored_binary_name() -> str:
    """按当前平台返回 vendored 二进制文件名（bin/ 下）。"""
    system = sys.platform
    machine = platform.machine().lower()
    if system == "darwin":
        arch = "arm64" if machine in ("arm64", "aarch64") else "amd64"
        return f"mp4-md-darwin-{arch}"
    if system == "win32":
        return "mp4-md-windows-amd64.exe"
    # 其他平台（linux 等）未 vendor，交给 PATH/自定义路径回退。
    arch = "arm64" if machine in ("arm64", "aarch64") else "amd64"
    return f"mp4-md-{system}-{arch}"


def resolve_mp4md_binary(explicit: Path | str | None = None) -> Path:
    """定位 mp4-md 二进制，顺序：显式 → env VIDEO2MD_BIN → vendored bin/ → PATH → ~/.video2md-cli/bin。"""
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit))
    env_bin = os.environ.get("VIDEO2MD_BIN")
    if env_bin:
        candidates.append(Path(env_bin))

    candidates.append(VENDORED_BIN_DIR / _vendored_binary_name())

    exe = "mp4-md.exe" if sys.platform == "win32" else "mp4-md"
    on_path = shutil.which(exe)
    if on_path:
        candidates.append(Path(on_path))
    candidates.append(Path.home() / ".video2md-cli" / "bin" / exe)

    for candidate in candidates:
        if candidate.exists():
            return candidate
    raise RuntimeError(
        "找不到 mp4-md 二进制。请确认仓库 bin/ 下有对应平台的 vendored 二进制，"
        "或设置环境变量 VIDEO2MD_BIN 指向 mp4-md，或用 --asr-binary 指定路径。"
    )


class Video2mdAsrRunner:
    """封装 video2md 的 mp4-md 二进制：DashScope fun-asr，免 OSS（用 DashScope 临时文件空间）。

    只需 DASHSCOPE_API_KEY；mp4-md 自己完成 ffmpeg 抽音轨、上传、任务轮询。
    通过 --emit-json 让 mp4-md 额外落一份结构化词级时间戳 JSON，转换后喂给剪辑流水线。

    凭据来源：仓库根 .env（沿用旧习惯，见 .env.example）叠加当前进程环境；
    显式 env 优先于 .env。
    """

    def __init__(
        self,
        binary_path: Path | str | None = None,
        *,
        env_file: Path | None = None,
        timeout_seconds: int = 5400,
    ):
        self.binary_path = resolve_mp4md_binary(binary_path)
        self.env_file = env_file if env_file is not None else (_REPO_ROOT / ".env")
        self.timeout_seconds = timeout_seconds

    def transcribe(self, media_path: Path, run_root: Path, *, source_video: str) -> dict[str, dict[str, Any]]:
        media_path = Path(media_path)
        run_root = Path(run_root)
        run_root.mkdir(parents=True, exist_ok=True)

        env = self._build_env()
        if not env.get("DASHSCOPE_API_KEY"):
            raise RuntimeError("缺少 DASHSCOPE_API_KEY（在仓库根 .env 或环境变量中设置）")

        command = [
            str(self.binary_path),
            "--out-dir",
            str(run_root),
            "--emit-json",
            "--timestamps",
            "none",
            str(media_path),
        ]
        vocab = env.get("ASR_BASE_VOCABULARY_ID")
        if vocab:
            command[1:1] = ["--vocab", vocab]

        result = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=self.timeout_seconds,
            env=env,
        )
        if result.returncode != 0:
            tail = "\n".join((result.stderr or "").strip().splitlines()[-8:])
            raise RuntimeError(f"mp4-md 失败（exit {result.returncode}）：\n{tail}")

        transcript_json = run_root / f"{media_path.stem}.transcript.json"
        if not transcript_json.exists():
            raise RuntimeError(f"mp4-md 完成但未找到 {transcript_json.name}：{run_root}")
        return convert_video2md_transcript(read_json(transcript_json), source_video=source_video)

    def _build_env(self) -> dict[str, str]:
        env = dict(os.environ)
        # .env 仅补齐未在进程环境里设置的键，显式环境变量优先。
        for key, value in EnvStore(self.env_file).read().items():
            env.setdefault(key, value)
        return env


def _resolve_ffmpeg() -> str:
    found = shutil.which("ffmpeg")
    if found:
        return found
    for fallback in ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"):
        if Path(fallback).exists():
            return fallback
    raise RuntimeError("找不到 ffmpeg，请先安装并确保其在 PATH 中。")


def _redact_secret(text: str, secret: str) -> str:
    if secret and secret in text:
        return text.replace(secret, "***")
    return text


def _build_multipart_body(
    fields: list[tuple[str, str]],
    file_field: str,
    filename: str,
    file_bytes: bytes,
    content_type: str = "audio/mp4",
) -> tuple[bytes, str]:
    boundary = f"----CutpointLab{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for name, value in fields:
        chunks.append(f"--{boundary}\r\n".encode("utf-8"))
        chunks.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8"))
        chunks.append(f"{value}\r\n".encode("utf-8"))
    chunks.append(f"--{boundary}\r\n".encode("utf-8"))
    chunks.append(
        f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n".encode("utf-8")
    )
    chunks.append(file_bytes)
    chunks.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def _extract_transcription_url(payload: dict[str, Any]) -> str | None:
    output = payload.get("output")
    if not isinstance(output, dict):
        return None
    # B 组（qwen3-asr-flash-filetrans）：单对象 output.result.transcription_url
    result = output.get("result")
    if isinstance(result, dict):
        url = result.get("transcription_url")
        if isinstance(url, str) and url.strip():
            return url.strip()
    # A 组回退：嵌套数组 output.results[].transcription_url / output.results[].output.results[]
    stack: list[Any] = [output.get("results")]
    while stack:
        node = stack.pop(0)
        if isinstance(node, list):
            stack.extend(node)
        elif isinstance(node, dict):
            url = node.get("transcription_url")
            if isinstance(url, str) and url.strip():
                return url.strip()
            for key in ("output", "results", "result"):
                if key in node:
                    stack.append(node[key])
    return None


class Qwen3AsrRunner:
    """零第三方依赖的 DashScope 异步录音文件转写（默认 qwen-audio-3.1-asr-flash-filetrans）。

    使用百炼免费临时存储（getPolicy → multipart 上传 → oss://），无需自建 OSS；
    自动按模型族适配请求体：
    - A 组（qwen-audio-3.1/3.0-asr-flash-filetrans）：file_urls 数组、词级时间戳与 confidence、
      说话人分离（diarization_enabled）、云端热词表（vocabulary_id）；
    - B 组（qwen3-asr-*）：file_url 单对象、enable_itn、enable_words=True。
    """

    def __init__(
        self,
        *,
        model: str = DEFAULT_ASR_MODEL,
        env_file: Path | None = None,
        api_base: str = DEFAULT_DASHSCOPE_API_BASE,
        enable_itn: bool = True,
        diarization_enabled: bool = True,
        poll_interval_seconds: float = 2.0,
        timeout_seconds: int = 5400,
        http_timeout_seconds: int = 60,
        transport: Transport | None = None,
        audio_extractor: Callable[[Path, Path], Path] | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        api_vault_path: Path | str | None = None,
    ):
        self.model = model.strip() or DEFAULT_ASR_MODEL
        self.env_file = env_file if env_file is not None else (_REPO_ROOT / ".env")
        self.api_base = api_base.rstrip("/")
        self.enable_itn = enable_itn
        self.diarization_enabled = diarization_enabled
        self.poll_interval_seconds = poll_interval_seconds
        self.timeout_seconds = timeout_seconds
        self.http_timeout_seconds = http_timeout_seconds
        self.transport = urllib.request.urlopen if transport is None else transport
        self.audio_extractor = audio_extractor
        self.sleep_fn = sleep_fn
        self.api_vault_path = Path(api_vault_path).expanduser() if api_vault_path is not None else None
        self.cache_namespace = self.model
        self.display_name = f"DashScope {self.model}"

    def transcribe(self, media_path: Path, run_root: Path, *, source_video: str) -> dict[str, dict[str, Any]]:
        media_path = Path(media_path)
        run_root = Path(run_root)
        run_root.mkdir(parents=True, exist_ok=True)

        env = self._build_env()
        api_key = (env.get("DASHSCOPE_API_KEY") or "").strip()
        if not api_key:
            raise RuntimeError("缺少 DASHSCOPE_API_KEY（在仓库根 .env 或环境变量中设置）")

        audio_path = self._prepare_audio(media_path, run_root)
        oss_url = self._upload_temp_file(audio_path, api_key)
        task_id = self._submit_task(oss_url, api_key, env=env)
        transcription_url = self._poll_task(task_id, api_key)
        raw_transcript = self._download_json(transcription_url, api_key)
        write_json(run_root / "dashscope-asr-transcript.json", raw_transcript)
        return convert_dashscope_transcript(raw_transcript, source_video=source_video)

    def _resolve_diarization(self, env: dict[str, str]) -> bool:
        if not self.diarization_enabled:
            return False
        raw = (env.get("ASR_DIARIZATION") or "").strip().lower()
        if raw in ("0", "false", "no", "off"):
            return False
        return True

    def _build_env(self) -> dict[str, str]:
        env = dict(os.environ)
        env_store = EnvStore(self.env_file)
        for key, value in env_store.read().items():
            env.setdefault(key, value)
        if not (env.get("DASHSCOPE_API_KEY") or "").strip() and self.api_vault_path is not None:
            vault_key = resolve_secret_key(
                "DASHSCOPE_API_KEY",
                env_store=env_store,
                api_vault_path=self.api_vault_path,
            )
            if vault_key:
                env["DASHSCOPE_API_KEY"] = vault_key
        return env

    def _prepare_audio(self, media_path: Path, run_root: Path) -> Path:
        target = run_root / "asr_input.m4a"
        if self.audio_extractor is not None:
            return Path(self.audio_extractor(media_path, target))
        ffmpeg = _resolve_ffmpeg()
        base_command = [
            ffmpeg,
            "-hide_banner",
            "-nostdin",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(media_path),
            "-vn",
        ]
        tail_command = [
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "aac",
            "-aac_coder",
            "fast",
            "-b:a",
            "64k",
            str(target),
        ]
        timeout = min(self.timeout_seconds, 1800)
        # 使用 aresample=async=1:first_pts=0 补齐手机 MP4 常见的 audio_start_s 正偏移，
        # 确保云端 ASR 时间轴与视频 t=0 严格对齐。
        aligned_command = [*base_command, "-af", "aresample=async=1:first_pts=0", *tail_command]
        result = subprocess.run(
            aligned_command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )
        if result.returncode != 0:
            stderr_lower = (result.stderr or "").lower()
            # 仅在滤镜链不受支持/初始化失败时回退无滤镜抽取；无音轨等硬错误直接上抛。
            if any(marker in stderr_lower for marker in ("aresample", "first_pts", "filter")):
                result = subprocess.run(
                    [*base_command, *tail_command],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=timeout,
                )
        if result.returncode != 0 or not target.exists():
            tail = "\n".join((result.stderr or "").strip().splitlines()[-8:])
            raise RuntimeError(f"ffmpeg 提取 ASR 音频失败（exit {result.returncode}）：\n{tail}")
        return target

    def _upload_temp_file(self, audio_path: Path, api_key: str) -> str:
        query = urllib.parse.urlencode({"action": "getPolicy", "model": self.model})
        policy_url = f"{self.api_base}/uploads?{query}"
        policy_resp = self._request_json(
            policy_url,
            headers={"Authorization": f"Bearer {api_key}"},
            api_key=api_key,
            context="获取百炼临时上传凭证",
        )
        data = policy_resp.get("data")
        if not isinstance(data, dict):
            raise RuntimeError(f"百炼临时上传凭证响应异常：{json.dumps(policy_resp, ensure_ascii=False)[:300]}")

        upload_dir = str(data.get("upload_dir") or "").strip("/")
        upload_host = str(data.get("upload_host") or "").strip()
        if not upload_dir or not upload_host:
            raise RuntimeError("百炼临时上传凭证缺少 upload_dir 或 upload_host")

        safe_name = "audio.m4a"
        object_key = f"{upload_dir}/{safe_name}"
        fields = [
            ("OSSAccessKeyId", str(data.get("oss_access_key_id") or "")),
            ("Signature", str(data.get("signature") or "")),
            ("policy", str(data.get("policy") or "")),
            ("x-oss-object-acl", str(data.get("x_oss_object_acl") or "private")),
            ("x-oss-forbid-overwrite", str(data.get("x_oss_forbid_overwrite") or "true").lower()),
            ("key", object_key),
            ("success_action_status", "200"),
        ]
        body, content_type = _build_multipart_body(
            fields,
            file_field="file",
            filename=safe_name,
            file_bytes=audio_path.read_bytes(),
            content_type="audio/mp4",
        )
        req = urllib.request.Request(
            upload_host,
            data=body,
            headers={"Content-Type": content_type},
            method="POST",
        )
        try:
            with self.transport(req, timeout=max(self.http_timeout_seconds, 180)) as resp:
                resp.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
            raise RuntimeError(f"百炼临时存储上传失败（HTTP {exc.code}）：{_redact_secret(detail, api_key)}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RuntimeError(f"百炼临时存储上传网络异常：{_redact_secret(str(exc), api_key)}") from None

        return f"oss://{object_key}"

    def _submit_task(self, oss_url: str, api_key: str, *, env: dict[str, str] | None = None) -> str:
        url = f"{self.api_base}/services/audio/asr/transcription"
        resolved_env = env if env is not None else self._build_env()
        if self.model.startswith("qwen3-asr"):
            payload: dict[str, Any] = {
                "model": self.model,
                "input": {"file_url": oss_url},
                "parameters": {
                    "channel_id": [0],
                    "enable_itn": self.enable_itn,
                    "enable_words": True,
                },
            }
        else:
            parameters: dict[str, Any] = {
                "channel_id": [0],
                "diarization_enabled": self._resolve_diarization(resolved_env),
            }
            vocab = (resolved_env.get("ASR_BASE_VOCABULARY_ID") or "").strip()
            if vocab:
                parameters["vocabulary_id"] = vocab
            payload = {
                "model": self.model,
                "input": {"file_urls": [oss_url]},
                "parameters": parameters,
            }
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "X-DashScope-Async": "enable",
            "X-DashScope-OssResourceResolve": "enable",
        }
        resp = self._request_json(
            url,
            method="POST",
            headers=headers,
            body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            api_key=api_key,
            context=f"提交 {self.model} 异步转写任务",
        )
        output = resp.get("output") if isinstance(resp.get("output"), dict) else {}
        task_id = str(output.get("task_id") or "").strip()
        if not task_id:
            raise RuntimeError(f"{self.model} 提交未返回 task_id：{json.dumps(resp, ensure_ascii=False)[:300]}")
        return task_id

    def _poll_task(self, task_id: str, api_key: str) -> str:
        url = f"{self.api_base}/tasks/{urllib.parse.quote(task_id, safe='')}"
        headers = {"Authorization": f"Bearer {api_key}"}
        deadline = time.monotonic() + self.timeout_seconds
        interval = max(0.0, self.poll_interval_seconds)

        while True:
            resp = self._request_json(
                url,
                headers=headers,
                api_key=api_key,
                context="轮询 Qwen3-ASR 任务状态",
            )
            output = resp.get("output") if isinstance(resp.get("output"), dict) else {}
            status = str(output.get("task_status") or "").upper()
            if status == "SUCCEEDED":
                transcription_url = _extract_transcription_url(resp)
                if not transcription_url:
                    raise RuntimeError(
                        f"Qwen3-ASR 任务成功但缺少 transcription_url：{json.dumps(resp, ensure_ascii=False)[:300]}"
                    )
                return transcription_url
            if status in ("FAILED", "CANCELED"):
                message = output.get("message") or output.get("code") or json.dumps(output, ensure_ascii=False)[:300]
                raise RuntimeError(f"Qwen3-ASR 转写任务失败（{status}）：{message}")
            if time.monotonic() >= deadline:
                raise RuntimeError(f"Qwen3-ASR 转写任务轮询超时（task_id={task_id}，status={status or 'UNKNOWN'}）")
            if interval > 0:
                self.sleep_fn(interval)
                interval = min(interval * 1.25, 5.0)

    def _download_json(self, url: str, api_key: str) -> dict[str, Any]:
        return self._request_json(
            url,
            headers={},
            api_key=api_key,
            context="下载 Qwen3-ASR 转写结果",
        )

    def _request_json(
        self,
        url: str,
        *,
        headers: dict[str, str],
        api_key: str,
        context: str,
        method: str = "GET",
        body: bytes | None = None,
    ) -> dict[str, Any]:
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with self.transport(req, timeout=self.http_timeout_seconds) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:400]
            raise RuntimeError(f"{context}失败（HTTP {exc.code}）：{_redact_secret(detail, api_key)}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RuntimeError(f"{context}网络异常：{_redact_secret(str(exc), api_key)}") from None

        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"{context}返回非合法 JSON：{exc}") from None
        if not isinstance(parsed, dict):
            raise RuntimeError(f"{context}返回结构异常（非对象）")
        return parsed


def _has_dashscope_key(
    env_store: EnvStore,
    env_values: dict[str, str],
    *,
    api_vault_path: Path | str | None = None,
) -> bool:
    if (os.environ.get("DASHSCOPE_API_KEY") or "").strip():
        return True
    if (env_values.get("DASHSCOPE_API_KEY") or "").strip():
        return True
    if api_vault_path is not None:
        key = resolve_secret_key(
            "DASHSCOPE_API_KEY",
            env_store=env_store,
            api_vault_path=Path(api_vault_path).expanduser(),
        )
        return bool(key and key.strip())
    return False


def default_asr_runner(
    binary_path: Path | str | None = None,
    *,
    env_file: Path | None = None,
    model: str | None = None,
    asr_mode: str | None = None,
    local_engine: LocalEngine | str | None = None,
    local_model: str | None = None,
    diarization: bool | None = None,
    vocab: str | Path | None = None,
    corrections_path: Path | None = None,
    api_vault_path: Path | str | None = None,
) -> AsrRunner:
    """按配置返回双模 ASR Runner：
    - 默认 cloud：DashScope qwen-audio-3.1-asr-flash-filetrans（可用 ASR_MODEL=fun-asr 回退）；
    - local：本地离线 LocalSubprocessAsrRunner（Apple Silicon 默认 mlx-qwen3，其它平台 sherpa-paraformer）；
    - auto：有 DASHSCOPE_API_KEY 走 cloud，否则自动回落本地离线 LocalSubprocessAsrRunner。
    """
    if binary_path:
        return Video2mdAsrRunner(binary_path, env_file=env_file)

    resolved_env_file = env_file if env_file is not None else (_REPO_ROOT / ".env")
    env_store = EnvStore(resolved_env_file)
    env_values = env_store.read()

    mode_raw = asr_mode or os.environ.get("ASR_MODE") or env_values.get("ASR_MODE") or "cloud"
    mode = str(mode_raw).strip().lower() or "cloud"
    if mode not in {"cloud", "local", "auto"}:
        raise ValueError(f"未知 ASR 模式：{asr_mode!r}（允许 cloud | local | auto）")

    use_local = mode == "local" or (
        mode == "auto"
        and not _has_dashscope_key(env_store, env_values, api_vault_path=api_vault_path)
    )
    if use_local:
        chosen_engine = (
            str(local_engine).strip()
            if local_engine is not None and str(local_engine).strip()
            else (
                os.environ.get("ASR_LOCAL_ENGINE")
                or env_values.get("ASR_LOCAL_ENGINE")
                or "auto"
            ).strip()
            or "auto"
        )
        chosen_local_model = (
            str(local_model).strip()
            if local_model is not None and str(local_model).strip()
            else (
                os.environ.get("ASR_LOCAL_MODEL")
                or env_values.get("ASR_LOCAL_MODEL")
                or ""
            ).strip()
            or None
        )
        local_diarize = bool(diarization) if diarization is not None else False
        return LocalSubprocessAsrRunner(
            engine=chosen_engine,  # type: ignore[arg-type]
            model=chosen_local_model,
            diarize=local_diarize,
            vocab=vocab,
            corrections_path=corrections_path,
        )

    env_model = os.environ.get("ASR_MODEL") or env_values.get("ASR_MODEL")
    chosen = (model or env_model or DEFAULT_ASR_MODEL).strip()
    if chosen.lower() in ("fun-asr", "video2md", "mp4-md"):
        return Video2mdAsrRunner(None, env_file=resolved_env_file)
    cloud_diarize = True if diarization is None else bool(diarization)
    return Qwen3AsrRunner(
        model=chosen,
        env_file=resolved_env_file,
        diarization_enabled=cloud_diarize,
        api_vault_path=api_vault_path,
    )
