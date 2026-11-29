from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import IntEnum
from pathlib import Path
from typing import Any

from .contracts import atomic_write_json, file_sha256, read_json


DEFAULT_CACHE_ROOT = Path.home() / ".talkcut" / "cache"
DEFAULT_VAULT_PATH = Path.home() / ".claude" / "api-vault.env"

# 仅允许安全的基础系统变量透传给插件子进程，阻断无关密钥/凭据意外泄漏
_SAFE_BASE_ENV_KEYS: frozenset[str] = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TMPDIR",
        "TEMP",
        "TMP",
        "TZ",
        "TERM",
        "SYSTEMROOT",
        "COMSPEC",
        "USERPROFILE",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
        "XDG_CACHE_HOME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "TALKCUT_MIRROR",
        "TALKCUT_CACHE_DIR",
        "TALKCUT_MODEL_SOURCE",
        "HF_ENDPOINT",
        "HF_HOME",
        "MODELSCOPE_CACHE",
        "UV_INDEX_URL",
        "UV_PYTHON_INSTALL_MIRROR",
        "PLAYWRIGHT_DOWNLOAD_HOST",
        "npm_config_registry",
    }
)

# 国内镜像默认环境变量（仅当用户未显式设置且 TALKCUT_MIRROR != "direct" 时补齐）
_DEFAULT_CN_MIRROR_ENV: dict[str, str] = {
    "HF_ENDPOINT": "https://hf-mirror.com",
    "UV_INDEX_URL": "https://pypi.tuna.tsinghua.edu.cn/simple",
    "PLAYWRIGHT_DOWNLOAD_HOST": "https://npmmirror.com/mirrors/playwright/",
    "TALKCUT_MODEL_SOURCE": "modelscope",
}


class PluginExitCode(IntEnum):
    """插件子进程标准化退出码，用于驱动 Layer 1 自动降级、重试与错误归类。"""

    OK = 0
    BAD_ARGS = 2
    MISSING_DEP = 10
    MISSING_CRED = 11
    NET_ERROR = 12
    GATE_BLOCKED = 13
    RUNTIME_ERROR = 20
    TIMEOUT = 124


def classify_exit_code(code: int) -> PluginExitCode:
    """将原始进程退出码归类到标准 PluginExitCode 枚举。"""

    try:
        return PluginExitCode(code)
    except ValueError:
        return PluginExitCode.RUNTIME_ERROR


@dataclass
class PluginResult:
    """插件子进程执行结果信封。"""

    ok: bool
    plugin_name: str
    exit_code: int
    exit_category: PluginExitCode
    duration_ms: int
    output_path: Path | None = None
    output_data: dict[str, Any] | None = None
    progress_events: list[dict[str, Any]] = field(default_factory=list)
    stdout_lines: list[str] = field(default_factory=list)
    stderr: str = ""
    command: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error: dict[str, Any] | None = None

    def raise_for_status(self) -> PluginResult:
        """若执行失败则抛出结构化 PluginError。"""

        if not self.ok:
            msg = (
                self.error.get("message")
                if isinstance(self.error, dict) and self.error.get("message")
                else f"插件 {self.plugin_name} 执行失败 (exit_code={self.exit_code}, {self.exit_category.name})"
            )
            stderr_tail = "\n".join(self.stderr.splitlines()[-20:])
            raise PluginError(
                msg,
                plugin_name=self.plugin_name,
                exit_code=self.exit_code,
                exit_category=self.exit_category,
                stderr_tail=stderr_tail,
                result=self,
            )
        return self


class PluginError(RuntimeError):
    """插件调度或执行异常（错误信息与 stderr 尾部均强制脱敏，绝不回显密钥）。"""

    def __init__(
        self,
        message: str,
        *,
        plugin_name: str,
        exit_code: int = int(PluginExitCode.RUNTIME_ERROR),
        exit_category: PluginExitCode | None = None,
        stderr_tail: str = "",
        result: PluginResult | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.plugin_name = plugin_name
        self.exit_code = exit_code
        self.exit_category = exit_category or classify_exit_code(exit_code)
        self.stderr_tail = stderr_tail
        self.result = result


# ============ 内部辅助：路径、锁文件哈希、白名单密钥与脱敏 ============


def _resolve_repo_root(repo_root: str | Path | None) -> Path:
    if repo_root is not None:
        return Path(repo_root).expanduser().resolve()
    env_home = os.environ.get("TALKCUT_HOME")
    if env_home:
        candidate = Path(env_home).expanduser().resolve()
        if candidate.is_dir():
            return candidate
    return Path(__file__).resolve().parents[2]


def _resolve_cache_root(cache_root: str | Path | None) -> Path:
    if cache_root is not None:
        return Path(cache_root).expanduser()
    env_dir = os.environ.get("TALKCUT_CACHE_DIR")
    if env_dir:
        return Path(env_dir).expanduser()
    return DEFAULT_CACHE_ROOT


def _override_env_var_name(plugin_name: str) -> str:
    normalized = plugin_name.upper().replace("-", "_")
    return f"CUTPOINT_PLUGIN_PYTHON_{normalized}"


def compute_plugin_lock_sha8(plugin_dir: Path) -> str:
    """计算插件依赖锁文件的前 8 位 SHA-256，用于外置隔离 venv 命名。"""

    for filename in ("uv.lock", "pyproject.toml", "plugin.toml"):
        candidate = plugin_dir / filename
        if candidate.is_file():
            return file_sha256(candidate)[:8]
    return "nolock"


def _load_plugin_manifest(plugin_dir: Path) -> dict[str, Any]:
    toml_path = plugin_dir / "plugin.toml"
    if not toml_path.is_file():
        return {}
    try:
        return tomllib.loads(toml_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def _parse_env_file_subset(path: Path, keys: set[str]) -> dict[str, str]:
    """按需内存解析 .env / api-vault.env 中白名单指定的键，绝不写环境变量或打印明文。"""

    if not keys or not path.is_file():
        return {}
    found: dict[str, str] = {}
    try:
        raw_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {}

    for line in raw_lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[len("export ") :].strip()
        if "=" not in stripped:
            continue
        k, v = stripped.split("=", 1)
        k = k.strip()
        if k not in keys:
            continue
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in {"'", '"'}:
            v = v[1:-1]
        if v:
            found[k] = v
    return found


def _redact_secrets(text: str, secret_values: Sequence[str]) -> str:
    if not text or not secret_values:
        return text
    sanitized = text
    # 按长度降序替换，防止短串先切碎长串
    for secret in sorted({v for v in secret_values if v and len(v) >= 4}, key=len, reverse=True):
        sanitized = sanitized.replace(secret, "[REDACTED]")
    return sanitized


def _has_flag(args: Sequence[str], flag: str) -> bool:
    prefix = f"{flag}="
    return any(arg == flag or arg.startswith(prefix) for arg in args)


def _extract_flag_value(args: Sequence[str], flag: str) -> str | None:
    prefix = f"{flag}="
    for idx, arg in enumerate(args):
        if arg == flag and idx + 1 < len(args):
            return args[idx + 1]
        if arg.startswith(prefix):
            return arg[len(prefix) :]
    return None


def _build_child_env(
    *,
    plugin_name: str,
    plugin_dir: Path,
    cache_root: Path,
    secret_keys: Sequence[str],
    env_extra: Mapping[str, str] | None,
    repo_root: Path,
    vault_path: Path,
    using_uv: bool,
) -> tuple[dict[str, str], list[str]]:
    """构造最小权限隔离的子进程环境，并返回需要脱敏的密钥值列表。"""

    child_env: dict[str, str] = {}
    for key in _SAFE_BASE_ENV_KEYS:
        val = os.environ.get(key)
        if val is not None:
            child_env[key] = val

    # 强制实时无缓冲 UTF-8 输出，保证 NDJSON 进度逐行到达
    child_env["PYTHONUNBUFFERED"] = "1"
    child_env["PYTHONUTF8"] = "1"

    # 国内镜像默认配置（尊重显式配置与 TALKCUT_MIRROR=direct）
    mirror_mode = (
        (env_extra.get("TALKCUT_MIRROR") if env_extra else None)
        or child_env.get("TALKCUT_MIRROR")
        or "auto"
    ).strip().lower()
    if mirror_mode != "direct":
        for mkey, mval in _DEFAULT_CN_MIRROR_ENV.items():
            if not child_env.get(mkey):
                child_env[mkey] = mval
    child_env.setdefault("HF_HOME", str(cache_root / "models" / "hf"))
    child_env.setdefault("MODELSCOPE_CACHE", str(cache_root / "models" / "modelscope"))

    # uv 外置隔离虚拟环境，保持 plugins/<name>/ 目录只读干净
    if using_uv:
        lock_sha8 = compute_plugin_lock_sha8(plugin_dir)
        venv_dir = cache_root / "venvs" / f"{plugin_name}-{lock_sha8}"
        child_env.setdefault("UV_PROJECT_ENVIRONMENT", str(venv_dir))
        child_env.setdefault("UV_CACHE_DIR", str(cache_root / "uv"))

    # 调用方显式附加环境变量（优先级高于镜像默认值）
    if env_extra:
        for k, v in env_extra.items():
            if v is not None:
                child_env[str(k)] = str(v)

    # 白名单密钥注入：env_extra → 宿主 os.environ → 项目 .env → api-vault.env
    requested_keys = [str(k).strip() for k in secret_keys if str(k).strip()]
    secret_values: list[str] = []
    missing_for_file: set[str] = set()

    for key in requested_keys:
        if env_extra and key in env_extra and env_extra[key]:
            val = str(env_extra[key])
            child_env[key] = val
            secret_values.append(val)
        elif os.environ.get(key):
            val = os.environ[key]
            child_env[key] = val
            secret_values.append(val)
        else:
            missing_for_file.add(key)

    if missing_for_file:
        dotenv_vals = _parse_env_file_subset(repo_root / ".env", missing_for_file)
        for key, val in dotenv_vals.items():
            child_env[key] = val
            secret_values.append(val)
            missing_for_file.discard(key)

    if missing_for_file:
        vault_vals = _parse_env_file_subset(vault_path, missing_for_file)
        for key, val in vault_vals.items():
            child_env[key] = val
            secret_values.append(val)
            missing_for_file.discard(key)

    return child_env, secret_values


def _resolve_python_target_args(
    plugin_dir: Path,
    command_args: Sequence[str],
    manifest: Mapping[str, Any],
) -> list[str]:
    args_list = [str(a) for a in command_args]
    if args_list:
        first = args_list[0]
        if first in {"-m", "-c"}:
            return args_list
        if first.endswith(".py"):
            candidate = Path(first)
            if not candidate.is_absolute() and (plugin_dir / candidate).is_file():
                return [str(plugin_dir / candidate), *args_list[1:]]
            return args_list

    # 自动定位入口脚本（优先 plugin.toml 指定，其次 worker.py / main.py）
    plugin_meta = manifest.get("plugin") if isinstance(manifest.get("plugin"), Mapping) else {}
    configured_entry = plugin_meta.get("entry")
    candidates: list[str] = []
    if isinstance(configured_entry, str) and configured_entry.strip():
        candidates.append(configured_entry.strip())
    candidates.extend(["worker.py", "main.py"])

    for entry in candidates:
        entry_path = plugin_dir / entry
        if entry_path.is_file():
            return [str(entry_path), *args_list]

    return args_list


def _terminate_process_tree(proc: subprocess.Popen[str]) -> None:
    """向子进程所在独立进程组发送 SIGTERM，宽限后发送 SIGKILL 防止僵尸进程。"""

    if proc.poll() is not None:
        return
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGTERM)
        else:
            proc.terminate()
    except OSError:
        try:
            proc.terminate()
        except OSError:
            pass

    try:
        proc.wait(timeout=1.5)
        return
    except subprocess.TimeoutExpired:
        pass

    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        pass


def build_plugin_command(
    plugin_name: str,
    command_args: Sequence[str],
    *,
    repo_root: str | Path | None = None,
    cache_root: str | Path | None = None,
) -> tuple[list[str], dict[str, str], bool]:
    """构造插件执行命令与外置 uv 隔离变量（返回 `(cmd, uv_env_hints, using_uv)`）。"""

    if not plugin_name or "/" in plugin_name or "\\" in plugin_name or ".." in plugin_name:
        raise PluginError(
            f"非法插件名称: {plugin_name!r}",
            plugin_name=str(plugin_name),
            exit_code=int(PluginExitCode.BAD_ARGS),
            exit_category=PluginExitCode.BAD_ARGS,
        )

    root = _resolve_repo_root(repo_root)
    plugin_dir = root / "plugins" / plugin_name
    if not plugin_dir.is_dir():
        raise PluginError(
            f"未找到插件目录: {plugin_dir}",
            plugin_name=plugin_name,
            exit_code=int(PluginExitCode.MISSING_DEP),
            exit_category=PluginExitCode.MISSING_DEP,
        )

    manifest = _load_plugin_manifest(plugin_dir)
    py_args = _resolve_python_target_args(plugin_dir, command_args, manifest)

    override_var = _override_env_var_name(plugin_name)
    override_python = os.environ.get(override_var)
    if override_python:
        return [override_python, *py_args], {}, False

    uv_bin = shutil.which("uv") or "uv"
    resolved_cache = _resolve_cache_root(cache_root)
    lock_sha8 = compute_plugin_lock_sha8(plugin_dir)
    uv_env = {
        "UV_PROJECT_ENVIRONMENT": str(resolved_cache / "venvs" / f"{plugin_name}-{lock_sha8}"),
        "UV_CACHE_DIR": str(resolved_cache / "uv"),
    }
    cmd = [uv_bin, "run", "--project", str(plugin_dir), "--no-dev"]
    if (plugin_dir / "uv.lock").is_file():
        cmd.append("--frozen")
    cmd.extend(["python", *py_args])
    return cmd, uv_env, True


def run_plugin(
    plugin_name: str,
    command_args: Sequence[str],
    *,
    input_payload: Any | None = None,
    input_path: str | Path | None = None,
    output_path: str | Path | None = None,
    secret_keys: Sequence[str] = (),
    timeout_sec: float = 600,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    env_extra: Mapping[str, str] | None = None,
    repo_root: str | Path | None = None,
    check: bool = False,
    vault_path: str | Path | None = None,
    cache_root: str | Path | None = None,
) -> PluginResult:
    """以隔离进程协议调度 Layer 2 插件：
    - 支持 CUTPOINT_PLUGIN_PYTHON_<UPPER_NAME> 显式覆盖或 `uv run --project` 外置 venv；
    - 最小权限白名单密钥注入（os.environ → .env → api-vault.env）+ 国内镜像默认变量；
    - 实时消费 stdout NDJSON 进度行触发 on_progress，捕获脱敏 stderr，并解析校验 --out JSON。
    """

    root = _resolve_repo_root(repo_root)
    resolved_cache = _resolve_cache_root(cache_root)
    resolved_vault = Path(vault_path).expanduser() if vault_path is not None else DEFAULT_VAULT_PATH

    base_cmd, _uv_hints, using_uv = build_plugin_command(
        plugin_name,
        command_args,
        repo_root=root,
        cache_root=resolved_cache,
    )
    plugin_dir = root / "plugins" / plugin_name

    if using_uv and shutil.which(base_cmd[0]) is None:
        raise PluginError(
            f"运行插件 {plugin_name} 需要 uv，但在 PATH 中未找到 uv（可安装 uv 或设置 {_override_env_var_name(plugin_name)}）",
            plugin_name=plugin_name,
            exit_code=int(PluginExitCode.MISSING_DEP),
            exit_category=PluginExitCode.MISSING_DEP,
        )

    child_env, secret_values = _build_child_env(
        plugin_name=plugin_name,
        plugin_dir=plugin_dir,
        cache_root=resolved_cache,
        secret_keys=secret_keys,
        env_extra=env_extra,
        repo_root=root,
        vault_path=resolved_vault,
        using_uv=using_uv,
    )

    progress_events: list[dict[str, Any]] = []
    stdout_lines: list[str] = []
    stderr_chunks: list[str] = []
    start_ts = time.monotonic()

    with tempfile.TemporaryDirectory(prefix=f"talkcut-plugin-{plugin_name}-") as tmp_dir:
        tmp_root = Path(tmp_dir)
        cmd = list(base_cmd)

        # 处理 --in 输入文件
        effective_in: Path | None = None
        if input_path is not None:
            effective_in = Path(input_path).expanduser()
            if input_payload is not None:
                atomic_write_json(effective_in, input_payload)
        elif input_payload is not None:
            effective_in = tmp_root / "request.json"
            atomic_write_json(effective_in, input_payload)

        if effective_in is not None and not _has_flag(cmd, "--in"):
            cmd.extend(["--in", str(effective_in)])

        # 处理 --out 输出文件
        effective_out: Path | None = None
        out_expected = False
        if output_path is not None:
            effective_out = Path(output_path).expanduser()
            effective_out.parent.mkdir(parents=True, exist_ok=True)
            out_expected = True
            if not _has_flag(cmd, "--out"):
                cmd.extend(["--out", str(effective_out)])
        else:
            existing_out = _extract_flag_value(cmd, "--out")
            if existing_out:
                effective_out = Path(existing_out).expanduser()
                out_expected = True

        # 启动隔离进程组
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=child_env,
                cwd=str(plugin_dir),
                start_new_session=(os.name == "posix"),
            )
        except OSError as exc:
            raise PluginError(
                f"无法启动插件 {plugin_name}: {exc}",
                plugin_name=plugin_name,
                exit_code=int(PluginExitCode.MISSING_DEP),
                exit_category=PluginExitCode.MISSING_DEP,
            ) from exc

        def _consume_stdout() -> None:
            assert proc.stdout is not None
            try:
                for raw_line in proc.stdout:
                    line = raw_line.rstrip("\r\n")
                    if not line:
                        continue
                    parsed: Any = None
                    if line.startswith("{") and line.endswith("}"):
                        try:
                            parsed = json.loads(line)
                        except json.JSONDecodeError:
                            parsed = None
                    if isinstance(parsed, dict) and (
                        parsed.get("event") == "progress"
                        or "pct" in parsed
                        or "progress" in parsed
                    ):
                        progress_events.append(parsed)
                        if on_progress is not None:
                            on_progress(parsed)
                    else:
                        stdout_lines.append(_redact_secrets(line, secret_values))
            finally:
                try:
                    proc.stdout.close()
                except OSError:
                    pass

        def _consume_stderr() -> None:
            assert proc.stderr is not None
            try:
                for raw_line in proc.stderr:
                    stderr_chunks.append(raw_line)
            finally:
                try:
                    proc.stderr.close()
                except OSError:
                    pass

        t_out = threading.Thread(target=_consume_stdout, daemon=True)
        t_err = threading.Thread(target=_consume_stderr, daemon=True)
        t_out.start()
        t_err.start()

        timed_out = False
        try:
            raw_exit = proc.wait(timeout=timeout_sec)
        except subprocess.TimeoutExpired:
            timed_out = True
            _terminate_process_tree(proc)
            raw_exit = int(PluginExitCode.TIMEOUT)
        finally:
            t_out.join(timeout=2.0)
            t_err.join(timeout=2.0)
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None and not pipe.closed:
                    try:
                        pipe.close()
                    except OSError:
                        pass

        duration_ms = int((time.monotonic() - start_ts) * 1000)
        stderr_clean = _redact_secrets("".join(stderr_chunks), secret_values)

        output_data: dict[str, Any] | None = None
        warnings: list[str] = []
        error_obj: dict[str, Any] | None = None
        exit_code = raw_exit
        exit_category = classify_exit_code(exit_code)

        if timed_out:
            error_obj = {
                "code": "PLUGIN_TIMEOUT",
                "message": f"插件 {plugin_name} 执行超过 {timeout_sec}s 已强杀终止",
                "retryable": True,
            }
        elif effective_out is not None and effective_out.is_file():
            try:
                loaded = read_json(effective_out)
                if not isinstance(loaded, dict):
                    raise ValueError("--out JSON 根节点必须为对象 (dict)")
                output_data = loaded
                raw_warnings = loaded.get("warnings")
                if isinstance(raw_warnings, list):
                    warnings = [str(w) for w in raw_warnings]
                if isinstance(loaded.get("error"), dict):
                    error_obj = loaded["error"]
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                if exit_code == int(PluginExitCode.OK):
                    exit_code = int(PluginExitCode.RUNTIME_ERROR)
                    exit_category = PluginExitCode.RUNTIME_ERROR
                error_obj = {
                    "code": "INVALID_OUTPUT_JSON",
                    "message": f"插件 {plugin_name} 的 --out 文件解析失败: {exc}",
                    "retryable": False,
                }
        elif out_expected and exit_code == int(PluginExitCode.OK):
            exit_code = int(PluginExitCode.RUNTIME_ERROR)
            exit_category = PluginExitCode.RUNTIME_ERROR
            error_obj = {
                "code": "MISSING_OUTPUT_FILE",
                "message": f"插件 {plugin_name} 返回退出码 0，但未生成预期的 --out 文件: {effective_out}",
                "retryable": False,
            }

        envelope_ok = True
        if isinstance(output_data, dict) and isinstance(output_data.get("ok"), bool):
            envelope_ok = output_data["ok"]

        ok = (not timed_out) and (exit_code == int(PluginExitCode.OK)) and envelope_ok and (error_obj is None)
        if not ok and error_obj is None:
            tail = "\n".join(stderr_clean.splitlines()[-10:])
            error_obj = {
                "code": exit_category.name,
                "message": f"插件 {plugin_name} 非零退出 (exit_code={exit_code}, {exit_category.name})"
                + (f": {tail}" if tail else ""),
                "retryable": exit_category in {PluginExitCode.NET_ERROR, PluginExitCode.TIMEOUT},
            }

        result = PluginResult(
            ok=ok,
            plugin_name=plugin_name,
            exit_code=exit_code,
            exit_category=exit_category,
            duration_ms=duration_ms,
            output_path=effective_out,
            output_data=output_data,
            progress_events=progress_events,
            stdout_lines=stdout_lines,
            stderr=stderr_clean,
            command=cmd,
            warnings=warnings,
            error=error_obj,
        )

    if check:
        result.raise_for_status()
    return result


class PluginRunner:
    """面向对象便捷封装，供长生命周期编排器复用仓库根路径与缓存目录。"""

    def __init__(
        self,
        repo_root: str | Path | None = None,
        *,
        cache_root: str | Path | None = None,
        vault_path: str | Path | None = None,
    ) -> None:
        self.repo_root = _resolve_repo_root(repo_root)
        self.cache_root = _resolve_cache_root(cache_root)
        self.vault_path = Path(vault_path).expanduser() if vault_path is not None else DEFAULT_VAULT_PATH

    def run(
        self,
        plugin_name: str,
        command_args: Sequence[str],
        *,
        input_payload: Any | None = None,
        input_path: str | Path | None = None,
        output_path: str | Path | None = None,
        secret_keys: Sequence[str] = (),
        timeout_sec: float = 600,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
        env_extra: Mapping[str, str] | None = None,
        check: bool = False,
    ) -> PluginResult:
        return run_plugin(
            plugin_name,
            command_args,
            input_payload=input_payload,
            input_path=input_path,
            output_path=output_path,
            secret_keys=secret_keys,
            timeout_sec=timeout_sec,
            on_progress=on_progress,
            env_extra=env_extra,
            repo_root=self.repo_root,
            check=check,
            vault_path=self.vault_path,
            cache_root=self.cache_root,
        )


__all__ = [
    "DEFAULT_CACHE_ROOT",
    "DEFAULT_VAULT_PATH",
    "PluginError",
    "PluginExitCode",
    "PluginResult",
    "PluginRunner",
    "build_plugin_command",
    "classify_exit_code",
    "compute_plugin_lock_sha8",
    "run_plugin",
]
