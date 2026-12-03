#!/usr/bin/env bash
# talkcut 统一 CLI 包装器：自动定位单仓/分发运行时 + 可选密钥白名单装载 + 转发 cutpoint_lab
# 注意：绝不因缺少 DASHSCOPE_API_KEY 阻断执行；无 Key 时可直接使用 --asr-mode local / auto 或离线子命令。
set -euo pipefail

resolve_script_dir() {
  local src="${BASH_SOURCE[0]}"
  while [ -L "$src" ]; do
    local dir
    dir="$(cd -P "$(dirname "$src")" && pwd -P)"
    src="$(readlink "$src")"
    [[ "$src" != /* ]] && src="$dir/$src"
  done
  cd -P "$(dirname "$src")" && pwd -P
}

SCRIPT_DIR="$(resolve_script_dir)"
SKILL_DIR="$(cd -P "$SCRIPT_DIR/.." && pwd -P)"

# macOS 优先前置 Homebrew ffmpeg-full（自带 libass / subtitles 滤镜）
if [ -d "/opt/homebrew/opt/ffmpeg-full/bin" ]; then
  case "${PATH:-}" in
    "/opt/homebrew/opt/ffmpeg-full/bin:"*|"/opt/homebrew/opt/ffmpeg-full/bin") ;;
    *) export PATH="/opt/homebrew/opt/ffmpeg-full/bin${PATH:+:$PATH}" ;;
  esac
elif [ -d "/usr/local/opt/ffmpeg-full/bin" ]; then
  case "${PATH:-}" in
    "/usr/local/opt/ffmpeg-full/bin:"*|"/usr/local/opt/ffmpeg-full/bin") ;;
    *) export PATH="/usr/local/opt/ffmpeg-full/bin${PATH:+:$PATH}" ;;
  esac
fi

# 1. 解析运行时根目录（优先级：TALKCUT_HOME -> 仓库父目录 -> ~/.talkcut/runtime.json -> Skill 内嵌/兄弟 assets）
resolve_runtime_root() {
  if [ -n "${TALKCUT_HOME:-}" ] && [ -d "$TALKCUT_HOME/src/cutpoint_lab" ]; then
    printf '%s\n' "$TALKCUT_HOME"
    return 0
  fi

  local repo_candidate
  repo_candidate="$(cd -P "$SKILL_DIR/../.." 2>/dev/null && pwd -P || true)"
  if [ -n "$repo_candidate" ] && [ -d "$repo_candidate/src/cutpoint_lab" ]; then
    printf '%s\n' "$repo_candidate"
    return 0
  fi

  local runtime_json="$HOME/.talkcut/runtime.json"
  if [ -f "$runtime_json" ] && command -v python3 >/dev/null 2>&1; then
    local from_json
    from_json="$(python3 -c '
import json, pathlib, sys
try:
    data = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
    root = str(data.get("repo_root", "")).strip()
    if root and (pathlib.Path(root) / "src" / "cutpoint_lab").is_dir():
        print(root)
except Exception:
    pass
' "$runtime_json" 2>/dev/null || true)"
    if [ -n "$from_json" ]; then
      printf '%s\n' "$from_json"
      return 0
    fi
  fi

  if [ -d "$SKILL_DIR/assets/src/cutpoint_lab" ]; then
    printf '%s\n' "$SKILL_DIR/assets"
    return 0
  fi

  local sibling_talkcut
  sibling_talkcut="$(cd -P "$SKILL_DIR/../talkcut/assets" 2>/dev/null && pwd -P || true)"
  if [ -n "$sibling_talkcut" ] && [ -d "$sibling_talkcut/src/cutpoint_lab" ]; then
    printf '%s\n' "$sibling_talkcut"
    return 0
  fi

  return 1
}

RUNTIME_ROOT="$(resolve_runtime_root || true)"
if [ -z "$RUNTIME_ROOT" ]; then
  echo "✗ 未找到 cutpoint_lab 运行时目录。请设置 TALKCUT_HOME、运行 sync_skills.py 或重新安装 talkcut。" >&2
  exit 1
fi

# 2. 检查基础依赖（ffmpeg；Python 3.11+ 或 uv）
if ! command -v ffmpeg >/dev/null 2>&1; then
  echo "✗ 缺少 ffmpeg：macOS 执行 brew install ffmpeg；Windows 执行 winget install ffmpeg" >&2
  exit 1
fi

# 3. 仅按需从 ~/.claude/api-vault.env 尝试读取 DASHSCOPE_API_KEY（不打印、不阻断）
if [ -z "${DASHSCOPE_API_KEY:-}" ] && [ -f "$HOME/.claude/api-vault.env" ]; then
  _dash_val="$(grep -E '^(export )?DASHSCOPE_API_KEY=' "$HOME/.claude/api-vault.env" 2>/dev/null | tail -1 \
      | sed 's/^export //' | cut -d= -f2- | tr -d '"' | tr -d "'" || true)"
  [ -n "$_dash_val" ] && export DASHSCOPE_API_KEY="$_dash_val"
fi

# 无 Key 时不报错退出，仅在非帮助/诊断子命令时优雅提示本地离线模式
_subcmd="${1:-}"
if [ -z "${DASHSCOPE_API_KEY:-}" ]; then
  case "$_subcmd" in
    ""|-h|--help|--version|doctor|prep|brand|cache|qa|polish|broll|broll-lib)
      ;;
    *)
      echo "ℹ 未检测到 DASHSCOPE_API_KEY：云端 ASR/LLM 不可用时可改用 --asr-mode local 或 --asr-mode auto（零密钥本机离线运行）。" >&2
      ;;
  esac
fi

# 4. 默认工作区注入（用户已显式传 --workspace 或仅查帮助/版本/doctor/brand/prep 时不强行追加）
WS="${TALKCUT_WORKSPACE:-$HOME/talkcut-workspace}"
APPEND_WS=0
case "$_subcmd" in
  ""|-h|--help|--version|doctor|brand)
    APPEND_WS=0
    ;;
  *)
    case " $* " in
      *" --workspace "*|*" -h "*|*" --help "*) APPEND_WS=0 ;;
      *) APPEND_WS=1 ;;
    esac
    ;;
esac

# 5. 优先在具备 pyproject.toml 的单仓内使用 uv run，其次回退 Python 3.11+
run_cutpoint_lab() {
  if [ -z "${TALKCUT_PYTHON:-}" ] && [ -f "$RUNTIME_ROOT/pyproject.toml" ] && command -v uv >/dev/null 2>&1; then
    exec env PYTHONPATH="$RUNTIME_ROOT/src${PYTHONPATH:+:$PYTHONPATH}" \
      uv run --project "$RUNTIME_ROOT" python -m cutpoint_lab "$@"
  fi

  local py="${TALKCUT_PYTHON:-python3}"
  if ! "$py" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
    echo "✗ 需要 Python 3.11+（当前 $("$py" --version 2>&1 || echo 未安装)），或安装 uv：brew install uv" >&2
    exit 1
  fi
  exec env PYTHONPATH="$RUNTIME_ROOT/src${PYTHONPATH:+:$PYTHONPATH}" "$py" -m cutpoint_lab "$@"
}

if [ "$APPEND_WS" -eq 1 ]; then
  run_cutpoint_lab "$@" --workspace "$WS"
else
  run_cutpoint_lab "$@"
fi
