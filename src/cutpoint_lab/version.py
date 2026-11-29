from __future__ import annotations

import os
import re
import subprocess
import tomllib
from functools import lru_cache
from importlib import metadata
from pathlib import Path

PACKAGE_NAME = "cutpoint-lab"
DEFAULT_LATEST_URL = (
    "https://github.com/wangjialiang678/paper-edit-studio/commits/main"
)
GIT_TIMEOUT_SECONDS = 1.0
MAX_VERSION_LENGTH = 160
FALLBACK_VERSION = "0.0.0"
PROJECT_ROOT = Path(__file__).resolve().parents[2]
_VERSION_TOKEN = re.compile(r"^[A-Za-z0-9_.:-]+$")


def _package_version(repo_root: Path) -> str:
    override = os.environ.get("STUDIO_BUILD_VERSION", "").strip()
    if override and _VERSION_TOKEN.fullmatch(override):
        return override[:MAX_VERSION_LENGTH]
    try:
        return metadata.version(PACKAGE_NAME)[:MAX_VERSION_LENGTH]
    except metadata.PackageNotFoundError:
        pass
    # 源码目录被裁剪分发时（例如只带 src/ 的 skill 包）不会有 pyproject.toml。
    # `pe --version` 的 argparse 参数是急切求值的，读不到就让所有子命令都起不来，
    # 所以这里必须降级而不是抛异常。
    try:
        with (repo_root / "pyproject.toml").open("rb") as file_obj:
            project = tomllib.load(file_obj)["project"]
        return str(project["version"])[:MAX_VERSION_LENGTH]
    except (OSError, KeyError, TypeError, tomllib.TOMLDecodeError):
        return FALLBACK_VERSION


def _git_info(repo_root: Path) -> tuple[str | None, str | None]:
    if not (repo_root / ".git").exists():
        return None, None
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_root), "show", "-s", "--format=%H%x00%cs", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_SECONDS,
        )
        commit, build_date = result.stdout.strip().split("\x00", maxsplit=1)
    except (OSError, subprocess.SubprocessError, UnicodeError, ValueError):
        return None, None
    return commit[:7], build_date


@lru_cache(maxsize=8)
def _compute(root: Path, override: str, latest_url: str) -> tuple[str, str | None, str | None]:
    """按 (仓库根, 相关环境变量) 缓存——版本信息在进程生命周期内不会变。

    环境变量进 key 而不是在函数里读，是为了让测试能改 env 而不被旧缓存干扰。
    """
    del override, latest_url  # 只参与缓存键，实际取值在调用方完成
    version = _package_version(root)
    commit, build_date = _git_info(root)
    return version, commit, build_date


def get_version_info(*, repo_root: Path | None = None) -> dict[str, str | None]:
    """返回适合公开展示的产品版本信息。

    每次 CLI 启动都会调用（`pe --version` 的 argparse 参数是急切求值的），
    所以这里必须缓存，否则每条命令都要多 fork 一个 git 子进程。
    """

    root = PROJECT_ROOT if repo_root is None else Path(repo_root)
    latest_url = os.environ.get("STUDIO_LATEST_URL", DEFAULT_LATEST_URL).strip()
    version, commit, build_date = _compute(
        root, os.environ.get("STUDIO_BUILD_VERSION", "").strip(), latest_url
    )
    display = f"v{version} ({commit})" if commit else f"v{version}"
    return {
        "version": version,
        "commit": commit,
        "build_date": build_date,
        "display": display,
        "latest_url": latest_url,
    }
