#!/usr/bin/env python3
"""纯标准库 Skill 校验、本机多客户端同步与 SuperMind SkillHub 打包工具。

用法示例：
  python3 scripts/sync_skills.py --validate
  python3 scripts/sync_skills.py --mode link --target ~/.agents/skills
  python3 scripts/sync_skills.py --mode copy --target /tmp/skills-preview
  python3 scripts/sync_skills.py --package-skillhub /tmp/skillhub-dist
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import sys
from typing import Any


REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SKILLS_ROOT = REPO_ROOT / "skills"
DEFAULT_TARGET_DIR = Path.home() / ".agents" / "skills"
DEFAULT_RUNTIME_JSON = Path.home() / ".talkcut" / "runtime.json"

CLIENT_SKILL_DIRS: dict[str, Path] = {
    "agents": Path.home() / ".agents" / "skills",
    "codex": Path.home() / ".codex" / "skills",
    "workbuddy": Path.home() / ".workbuddy" / "skills",
    "claude": Path.home() / ".claude" / "skills",
    "gemini": Path.home() / ".gemini" / "config" / "skills",
}

SKILL_NAMES: tuple[str, ...] = ("talkcut", "video-polish", "video-broll")
MAX_SKILL_MD_LINES = 180
MAX_DESCRIPTION_CHARS = 260

REQUIRED_FRONTMATTER_KEYS: tuple[str, ...] = (
    "name",
    "description",
    "version",
    "platform",
    "category",
    "author",
    "tags",
    "metadata",
)
REQUIRED_METADATA_KEYS: tuple[str, ...] = (
    "display_name",
    "description_zh",
    "why_install",
    "features",
    "cautions",
)

TEXT_SUFFIXES: frozenset[str] = frozenset({".md", ".sh", ".py", ".json", ".toml", ".txt", ".yaml", ".yml"})
IGNORE_NAMES: frozenset[str] = frozenset({"__pycache__", ".DS_Store", ".pytest_cache", ".mypy_cache"})

# 禁止硬编码本机绝对路径
FORBIDDEN_ABS_PATH_RE = re.compile(
    r"(/Users/[A-Za-z0-9._-]+|/Users/|/home/[A-Za-z0-9._-]+/|C:\\Users\\)",
    re.IGNORECASE,
)

# 禁止引用外部 Skill 依赖
FORBIDDEN_EXTERNAL_SKILL_RE = re.compile(
    r"(\blov-[a-z0-9-]+\b|\bffmpeg-skill\b|\boil-cover\b|\bchaobai-interview-skill\b|\bvibe-motion/sound\b)",
    re.IGNORECASE,
)

# 匹配 Markdown 链接 [label](target)，忽略图片或代码围栏外链接
MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")

# 禁止跨 Skill 目录硬耦合引用 scripts/pe.sh
FORBIDDEN_CROSS_SKILL_PE_RE = re.compile(
    r"(<talkcut_skill目录>/scripts/pe\.sh|\.\./talkcut/scripts/pe\.sh)",
    re.IGNORECASE,
)

_CLI_CMD_TREE_CACHE: dict[str, Any] | None = None


def _build_parser_command_tree(parser: argparse.ArgumentParser) -> dict[str, Any]:
    """递归提取 argparse.ArgumentParser 的子命令树与合法选项集合。"""
    node: dict[str, Any] = {"options": set(), "sub": {}}
    for action in parser._actions:
        node["options"].update(action.option_strings)
        if isinstance(action, argparse._SubParsersAction):
            for name, subparser in action.choices.items():
                node["sub"][name] = _build_parser_command_tree(subparser)
    return node


def get_cli_command_tree() -> dict[str, Any]:
    """导入 cutpoint_lab.cli._build_parser 构建真实已注册的 CLI 子命令树。"""
    global _CLI_CMD_TREE_CACHE
    if _CLI_CMD_TREE_CACHE is not None:
        return _CLI_CMD_TREE_CACHE
    src_dir = str(REPO_ROOT / "src")
    if src_dir not in sys.path:
        sys.path.insert(0, src_dir)
    from cutpoint_lab.cli import _build_parser  # noqa: PLC0415

    _CLI_CMD_TREE_CACHE = _build_parser_command_tree(_build_parser())
    return _CLI_CMD_TREE_CACHE


def _validate_single_cli_invocation(
    tokens: list[str],
    tree: dict[str, Any],
    *,
    location: str,
    raw_cmd: str,
) -> list[str]:
    """校验单条 `$PE ...` / `pe ...` 命令的子命令路径与 `--option` 是否在 CLI 中真实注册。"""
    if not tokens:
        return []
    if tokens[0] in ("$PE", "pe"):
        tokens = tokens[1:]
    if not tokens:
        return []
    # 跳过纯模板占位符（例如 `pe <subcmd>`）或纯帮助标志
    if tokens[0].startswith("<") or tokens[0] in ("-h", "--help", "--version"):
        return []

    node = tree
    matched_path: list[str] = []
    idx = 0
    while idx < len(tokens) and node["sub"]:
        tok = tokens[idx]
        if tok.startswith("-"):
            break
        if tok in node["sub"]:
            matched_path.append(tok)
            node = node["sub"][tok]
            idx += 1
        else:
            attempted = " ".join(matched_path + [tok])
            valid = ", ".join(sorted(node["sub"].keys()))
            return [
                f"{location} 存在未注册的幽灵 CLI 子命令 {attempted!r}（合法子命令: {valid}）| 命令: {raw_cmd}"
            ]

    if not matched_path:
        return []

    errors: list[str] = []
    bad_opts: list[str] = []
    for tok in tokens[idx:]:
        clean = tok.lstrip("[").rstrip("]")
        if clean.startswith("--") and clean != "--":
            opt = clean.split("=", 1)[0]
            if opt not in node["options"]:
                bad_opts.append(opt)
    if bad_opts:
        joined = " ".join(matched_path)
        errors.append(
            f"{location} 命令 {joined!r} 包含未注册选项 {bad_opts} | 命令: {raw_cmd}"
        )
    return errors


def validate_cli_commands_in_markdown(
    markdown_text: str,
    *,
    rel_label: str = "SKILL.md",
    cmd_tree: dict[str, Any] | None = None,
) -> list[str]:
    """扫描 Markdown 中 shell 代码块与行内反引号内的 `$PE ...` / `pe ...` 命令并校验真实存在。"""
    tree = cmd_tree if cmd_tree is not None else get_cli_command_tree()
    errors: list[str] = []
    lines = markdown_text.splitlines()

    in_shell_fence = False
    fence_marker = ""
    buf = ""
    buf_lineno = 0

    def _flush_shell_buf() -> None:
        nonlocal buf, buf_lineno
        if not buf:
            return
        cmd_line = re.sub(r"\s+#.*$", "", buf).strip()
        for part in re.split(r"\s*(?:&&|;)\s*", cmd_line):
            part = part.strip()
            if not (part.startswith("$PE ") or part.startswith('"$PE" ') or part.startswith("pe ")):
                continue
            try:
                toks = shlex.split(part)
            except ValueError:
                toks = part.split()
            errors.extend(
                _validate_single_cli_invocation(
                    toks, tree, location=f"{rel_label}:{buf_lineno}", raw_cmd=part
                )
            )
        buf = ""
        buf_lineno = 0

    for lineno, line in enumerate(lines, start=1):
        stripped = line.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            marker = stripped[:3]
            lang = stripped[3:].strip().lower()
            if not in_shell_fence:
                if lang in ("bash", "sh", "shell", "zsh"):
                    in_shell_fence = True
                    fence_marker = marker
            elif stripped.startswith(fence_marker):
                _flush_shell_buf()
                in_shell_fence = False
                fence_marker = ""
            continue

        if in_shell_fence:
            if not stripped or stripped.startswith("#"):
                _flush_shell_buf()
                continue
            if buf:
                buf += " " + stripped
            else:
                buf = stripped
                buf_lineno = lineno
            if buf.endswith("\\"):
                buf = buf[:-1].rstrip()
                continue
            _flush_shell_buf()
        else:
            for match in re.finditer(r'`((?:"\$PE"|\$PE|pe)\s+[^`]+)`', line):
                snippet = match.group(1).strip()
                try:
                    toks = shlex.split(snippet)
                except ValueError:
                    toks = snippet.split()
                errors.extend(
                    _validate_single_cli_invocation(
                        toks, tree, location=f"{rel_label}:{lineno}", raw_cmd=snippet
                    )
                )

    _flush_shell_buf()
    return errors


@dataclass
class SkillCheckResult:
    name: str
    skill_md_lines: int
    frontmatter_version: str | None
    references_count: int
    description_chars: int = 0
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "ok": self.ok,
            "skill_md_lines": self.skill_md_lines,
            "description_chars": self.description_chars,
            "version": self.frontmatter_version,
            "references_count": self.references_count,
            "errors": list(self.errors),
        }


@dataclass
class ValidationReport:
    skills_root: Path
    results: list[SkillCheckResult]
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors and all(r.ok for r in self.results)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "skills_root": str(self.skills_root),
            "skills": [r.to_dict() for r in self.results],
            "errors": list(self.errors),
        }


def _strip_quotes(value: str) -> str:
    s = value.strip()
    if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] == "'" and s[-1] == "'")):
        return s[1:-1]
    return s


def parse_yaml_frontmatter(text: str) -> tuple[dict[str, Any], list[str]]:
    """纯 stdlib 轻量 YAML frontmatter 解析器，支持标量、多行折叠块与一级嵌套映射/列表。"""
    errors: list[str] = []
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, ["缺少开头 YAML frontmatter 分隔符 '---'"]

    end_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return {}, ["YAML frontmatter 缺少闭合分隔符 '---'"]

    fm_lines = lines[1:end_idx]
    data: dict[str, Any] = {}
    current_section: str | None = None
    current_list_key: str | None = None
    current_block_key: str | None = None

    for rel_lineno, raw_line in enumerate(fm_lines, start=2):
        if "\t" in raw_line:
            errors.append(f"frontmatter 第 {rel_lineno} 行包含非法 Tab 缩进")
            continue
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue

        indent = len(raw_line) - len(raw_line.lstrip(" "))

        if current_block_key is not None and indent > 0:
            existing = data.get(current_block_key, "")
            data[current_block_key] = (existing + " " + stripped).strip()
            continue
        current_block_key = None

        if indent == 0:
            current_section = None
            current_list_key = None
            if ":" not in stripped:
                errors.append(f"frontmatter 第 {rel_lineno} 行缺少键值分隔符 ':'")
                continue
            key, rest = stripped.split(":", 1)
            key = key.strip()
            val = rest.strip()
            if not key:
                errors.append(f"frontmatter 第 {rel_lineno} 行键名为空")
                continue
            if val in (">", "|", ">-", "|-"):
                data[key] = ""
                current_block_key = key
            elif val == "":
                data[key] = {}
                current_section = key
            else:
                if (val.startswith('"') and not val.endswith('"')) or (
                    val.startswith("'") and not val.endswith("'")
                ):
                    errors.append(f"frontmatter 第 {rel_lineno} 行引号未闭合")
                data[key] = _strip_quotes(val)
        elif indent == 2:
            if current_section is None or not isinstance(data.get(current_section), dict):
                errors.append(f"frontmatter 第 {rel_lineno} 行出现无归属缩进")
                continue
            if stripped.startswith("- "):
                errors.append(f"frontmatter 第 {rel_lineno} 行列表项缺少父键")
                continue
            if ":" not in stripped:
                errors.append(f"frontmatter 第 {rel_lineno} 行子键缺少 ':'")
                continue
            sub_key, sub_rest = stripped.split(":", 1)
            sub_key = sub_key.strip()
            sub_val = sub_rest.strip()
            section_dict = data[current_section]
            if sub_val == "":
                section_dict[sub_key] = []
                current_list_key = sub_key
            else:
                section_dict[sub_key] = _strip_quotes(sub_val)
                current_list_key = None
        elif indent >= 4:
            if (
                current_section is not None
                and current_list_key is not None
                and isinstance(data.get(current_section), dict)
                and isinstance(data[current_section].get(current_list_key), list)
                and stripped.startswith("- ")
            ):
                data[current_section][current_list_key].append(_strip_quotes(stripped[2:]))
            else:
                errors.append(f"frontmatter 第 {rel_lineno} 行嵌套缩进格式不合法")
        else:
            errors.append(f"frontmatter 第 {rel_lineno} 行缩进异常（应为 0/2/4 空格）")

    return data, errors


def _strip_fenced_code_blocks(markdown_text: str) -> str:
    """移除 fenced code block 内容，避免误把代码示例里的占位符当链接检查。"""
    out_lines: list[str] = []
    in_fence = False
    fence_marker = ""
    for line in markdown_text.splitlines():
        stripped = line.lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            marker = stripped[:3]
            if not in_fence:
                in_fence = True
                fence_marker = marker
            elif stripped.startswith(fence_marker):
                in_fence = False
                fence_marker = ""
            continue
        if not in_fence:
            out_lines.append(line)
    return "\n".join(out_lines)


def _extract_relative_links(markdown_text: str) -> list[str]:
    cleaned = _strip_fenced_code_blocks(markdown_text)
    links: list[str] = []
    for match in MD_LINK_RE.finditer(cleaned):
        raw_target = match.group(1).strip().strip("<>")
        if not raw_target:
            continue
        if raw_target.startswith(("#", "http://", "https://", "mailto:", "file://")):
            continue
        target_no_frag = raw_target.split("#", 1)[0]
        if target_no_frag:
            links.append(target_no_frag)
    return links


def _check_pe_sh_no_hard_key_block(pe_sh_path: Path) -> list[str]:
    errors: list[str] = []
    if not pe_sh_path.is_file():
        return [f"缺少入口包装脚本: {pe_sh_path.name}"]
    if not os.access(pe_sh_path, os.X_OK):
        errors.append(f"脚本缺少可执行权限 (+x): {pe_sh_path}")

    content = pe_sh_path.read_text(encoding="utf-8")
    # 严禁在未设置 DASHSCOPE_API_KEY 的 if 块内直接 exit 1 硬拦
    lines = content.splitlines()
    for idx, line in enumerate(lines):
        if "DASHSCOPE_API_KEY" in line and ("-z" in line) and "if " in line:
            window = "\n".join(lines[idx : min(len(lines), idx + 8)])
            if re.search(r"\bexit\s+[1-9]\d*\b", window):
                errors.append(
                    f"{pe_sh_path.name}:{idx + 1} 检测到缺少 DASHSCOPE_API_KEY 时的硬退出拦截（应允许离线 --asr-mode local/auto）"
                )
    return errors


def validate_single_skill(skill_dir: Path, expected_name: str) -> SkillCheckResult:
    errors: list[str] = []
    skill_md = skill_dir / "SKILL.md"
    if not skill_dir.is_dir():
        return SkillCheckResult(
            name=expected_name,
            skill_md_lines=0,
            frontmatter_version=None,
            references_count=0,
            errors=[f"缺少 Skill 目录: {skill_dir}"],
        )

    if not skill_md.is_file():
        return SkillCheckResult(
            name=expected_name,
            skill_md_lines=0,
            frontmatter_version=None,
            references_count=0,
            errors=[f"缺少 SKILL.md: {skill_md}"],
        )

    md_text = skill_md.read_text(encoding="utf-8")
    line_count = len(md_text.splitlines())
    if line_count > MAX_SKILL_MD_LINES:
        errors.append(f"SKILL.md 行数为 {line_count}，超过上限 {MAX_SKILL_MD_LINES} 行")

    fm, fm_errors = parse_yaml_frontmatter(md_text)
    errors.extend(fm_errors)

    for key in REQUIRED_FRONTMATTER_KEYS:
        if key not in fm or fm[key] in ("", None, {}, []):
            errors.append(f"SKILL.md frontmatter 缺少必填字段: {key}")

    if fm.get("name") and fm["name"] != expected_name:
        errors.append(f"SKILL.md name={fm['name']!r} 与目录名 {expected_name!r} 不一致")

    desc = str(fm.get("description", ""))
    desc_chars = len(desc)
    if desc and not re.search(r"(NOT[：:]|NOT\s+for|不触发)", desc):
        errors.append("SKILL.md description 缺少反触发边界声明（NOT：...）")
    if desc_chars > MAX_DESCRIPTION_CHARS:
        errors.append(
            f"SKILL.md description 长度为 {desc_chars} 字，超过上限 {MAX_DESCRIPTION_CHARS} 字"
        )

    cross_pe_hit = FORBIDDEN_CROSS_SKILL_PE_RE.search(md_text)
    if cross_pe_hit:
        errors.append(
            f"SKILL.md 存在跨 Skill 的 scripts/pe.sh 硬耦合引用: {cross_pe_hit.group(0)!r}（应使用 <本skill目录>/scripts/pe.sh）"
        )

    # 校验 SKILL.md 中所有 $PE / pe 命令均真实注册于 cutpoint_lab.cli
    errors.extend(validate_cli_commands_in_markdown(md_text, rel_label="SKILL.md"))

    meta = fm.get("metadata")
    if isinstance(meta, dict):
        for mkey in REQUIRED_METADATA_KEYS:
            if mkey not in meta or meta[mkey] in ("", None, []):
                errors.append(f"SKILL.md metadata 缺少必填字段: metadata.{mkey}")
    elif "metadata" in fm:
        errors.append("SKILL.md metadata 必须为嵌套字典")

    # 扫描 Skill 目录下所有文本文件：禁止绝对路径 / 禁止外部 Skill 依赖 / 校验相对链接
    refs_dir = skill_dir / "references"
    ref_files = sorted(refs_dir.glob("*.md")) if refs_dir.is_dir() else []
    referenced_in_skill_md: set[Path] = set()

    for path in sorted(skill_dir.rglob("*")):
        if not path.is_file():
            continue
        if any(part in IGNORE_NAMES for part in path.parts):
            continue
        if path.suffix.lower() not in TEXT_SUFFIXES:
            continue
        rel = path.relative_to(skill_dir).as_posix()
        text = path.read_text(encoding="utf-8")

        abs_hit = FORBIDDEN_ABS_PATH_RE.search(text)
        if abs_hit:
            errors.append(f"{rel} 包含禁止的本机绝对路径: {abs_hit.group(0)!r}")

        ext_hit = FORBIDDEN_EXTERNAL_SKILL_RE.search(text)
        if ext_hit:
            errors.append(f"{rel} 包含禁止的外部 Skill 依赖引用: {ext_hit.group(0)!r}")

        if path.suffix.lower() == ".md":
            for link_target in _extract_relative_links(text):
                resolved = (path.parent / link_target).resolve()
                if not resolved.exists():
                    errors.append(f"{rel} 存在死链: {link_target}")
                elif path == skill_md:
                    referenced_in_skill_md.add(resolved)
            if path != skill_md:
                errors.extend(validate_cli_commands_in_markdown(text, rel_label=rel))

    # 校验 references/*.md 全部被 SKILL.md 引用，避免孤儿参考文件
    for ref_file in ref_files:
        if ref_file.resolve() not in referenced_in_skill_md:
            errors.append(f"references/{ref_file.name} 未在 SKILL.md 中引用")

    # 全部 3 个 Skill 均必须配备独立可执行 scripts/pe.sh 且不得硬拦无 DASHSCOPE_API_KEY
    errors.extend(_check_pe_sh_no_hard_key_block(skill_dir / "scripts" / "pe.sh"))

    return SkillCheckResult(
        name=expected_name,
        skill_md_lines=line_count,
        frontmatter_version=str(fm.get("version")) if fm.get("version") is not None else None,
        references_count=len(ref_files),
        description_chars=desc_chars,
        errors=errors,
    )


def validate_skills(skills_root: Path = DEFAULT_SKILLS_ROOT) -> ValidationReport:
    results: list[SkillCheckResult] = []
    top_errors: list[str] = []
    if not skills_root.is_dir():
        top_errors.append(f"skills 根目录不存在: {skills_root}")
        return ValidationReport(skills_root=skills_root, results=[], errors=top_errors)

    for skill_name in SKILL_NAMES:
        results.append(validate_single_skill(skills_root / skill_name, skill_name))

    # 校验三份 scripts/pe.sh 内容完全一致，防止薄壳漂移
    pe_hashes: dict[str, str] = {}
    for skill_name in SKILL_NAMES:
        pe_path = skills_root / skill_name / "scripts" / "pe.sh"
        if pe_path.is_file():
            pe_hashes[skill_name] = _sha256_file(pe_path)
    if len(pe_hashes) == len(SKILL_NAMES) and len(set(pe_hashes.values())) > 1:
        top_errors.append(
            "三套 Skill 的 scripts/pe.sh 内容不一致（必须保持与 skills/talkcut/scripts/pe.sh 完全一致）"
        )

    return ValidationReport(skills_root=skills_root, results=results, errors=top_errors)


def _remove_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def _copy_clean_tree(src: Path, dst: Path) -> list[str]:
    copied: list[str] = []
    _remove_path(dst)
    dst.mkdir(parents=True, exist_ok=True)
    for item in sorted(src.rglob("*")):
        if any(part in IGNORE_NAMES for part in item.relative_to(src).parts):
            continue
        if item.suffix == ".pyc":
            continue
        rel = item.relative_to(src)
        target = dst / rel
        if item.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)
            # 确保 .sh 保持可执行位
            if item.suffix == ".sh":
                mode = target.stat().st_mode
                target.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            copied.append(rel.as_posix())
    return copied


def write_runtime_metadata(
    *,
    repo_root: Path = REPO_ROOT,
    runtime_json_path: Path | None = None,
) -> Path:
    """将当前仓库根目录写入 ~/.talkcut/runtime.json，供跨客户端 pe.sh 解析运行时。"""
    target = (runtime_json_path or DEFAULT_RUNTIME_JSON).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    existing: dict[str, Any] = {}
    if target.is_file():
        try:
            loaded = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except Exception:
            existing = {}
    resolved_repo = repo_root.resolve()
    existing["repo_root"] = str(resolved_repo)
    existing["skills_root"] = str((resolved_repo / "skills").resolve())
    existing["updated_at"] = datetime.now(timezone.utc).isoformat()
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(json.dumps(existing, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(target)
    return target


def resolve_client_targets(clients_spec: str) -> list[tuple[str, Path]]:
    """解析 --clients 参数（逗号分隔或 all）为 [(client_name, target_dir), ...]。"""
    raw_items = [item.strip().lower() for item in clients_spec.split(",") if item.strip()]
    if not raw_items:
        raise ValueError("--clients 不能为空（可选：agents,codex,workbuddy,claude,gemini 或 all）")
    if "all" in raw_items:
        return list(CLIENT_SKILL_DIRS.items())
    resolved: list[tuple[str, Path]] = []
    seen: set[str] = set()
    for name in raw_items:
        if name not in CLIENT_SKILL_DIRS:
            valid = ", ".join(CLIENT_SKILL_DIRS.keys())
            raise ValueError(f"不支持的客户端标识: {name!r}（可选: {valid}, all）")
        if name not in seen:
            seen.add(name)
            resolved.append((name, CLIENT_SKILL_DIRS[name]))
    return resolved


def sync_skills(
    *,
    skills_root: Path = DEFAULT_SKILLS_ROOT,
    target_dir: Path = DEFAULT_TARGET_DIR,
    mode: str = "link",
    write_runtime: bool = True,
    runtime_json_path: Path | None = None,
) -> dict[str, Any]:
    if mode not in ("link", "copy"):
        raise ValueError(f"不支持的同步模式: {mode!r}（仅支持 link 或 copy）")

    target_dir = target_dir.expanduser().resolve()
    target_dir.mkdir(parents=True, exist_ok=True)

    synced: list[dict[str, Any]] = []
    for skill_name in SKILL_NAMES:
        src = (skills_root / skill_name).resolve()
        if not src.is_dir():
            raise FileNotFoundError(f"缺少 Skill 源目录: {src}")
        dst = target_dir / skill_name
        if mode == "link":
            _remove_path(dst)
            dst.symlink_to(src, target_is_directory=True)
            synced.append({"name": skill_name, "mode": "link", "source": str(src), "target": str(dst)})
        else:
            files = _copy_clean_tree(src, dst)
            synced.append(
                {
                    "name": skill_name,
                    "mode": "copy",
                    "source": str(src),
                    "target": str(dst),
                    "files_count": len(files),
                }
            )

    runtime_written: str | None = None
    if write_runtime:
        repo_candidate = skills_root.resolve().parent
        repo_root = repo_candidate if (repo_candidate / "src" / "cutpoint_lab").is_dir() else REPO_ROOT
        runtime_written = str(write_runtime_metadata(repo_root=repo_root, runtime_json_path=runtime_json_path))

    result: dict[str, Any] = {"ok": True, "mode": mode, "target_dir": str(target_dir), "skills": synced}
    if runtime_written is not None:
        result["runtime_json"] = runtime_written
    return result


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def package_skillhub(
    *,
    skills_root: Path = DEFAULT_SKILLS_ROOT,
    out_dir: Path,
) -> dict[str, Any]:
    report = validate_skills(skills_root)
    if not report.ok:
        raise ValueError("Skill 校验未通过，已中止打包:\n" + json.dumps(report.to_dict(), ensure_ascii=False, indent=2))

    out_dir = out_dir.expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    bundle_entries: list[dict[str, Any]] = []
    result_by_name = {r.name: r for r in report.results}

    for skill_name in SKILL_NAMES:
        src = (skills_root / skill_name).resolve()
        dst = out_dir / skill_name
        rel_files = _copy_clean_tree(src, dst)
        file_hashes = {rel: _sha256_file(dst / rel) for rel in rel_files}
        check = result_by_name[skill_name]
        bundle_entries.append(
            {
                "name": skill_name,
                "version": check.frontmatter_version,
                "skill_md_lines": check.skill_md_lines,
                "dir": skill_name,
                "files": file_hashes,
            }
        )

    manifest = {
        "schema_version": "talkcut.skillhub_bundle/v1",
        "skills": bundle_entries,
    }
    manifest_path = out_dir / "skillhub-bundle.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {
        "ok": True,
        "out_dir": str(out_dir),
        "manifest_path": str(manifest_path),
        "skills": [e["name"] for e in bundle_entries],
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="校验、同步并打包 3 个自研薄壳 Skill（talkcut / video-polish / video-broll）"
    )
    parser.add_argument(
        "--skills-root",
        type=Path,
        default=DEFAULT_SKILLS_ROOT,
        help="Skill 源目录（默认 <repo>/skills）",
    )
    parser.add_argument(
        "--validate",
        action="store_true",
        help="校验全部 3 个 Skill 的行数、frontmatter、无绝对路径、无外部依赖与无死链",
    )
    parser.add_argument(
        "--mode",
        choices=("link", "copy"),
        default=None,
        help="将 3 个 Skill 同步到目标目录：link（软链开发态）或 copy（独立拷贝）",
    )
    parser.add_argument(
        "--target",
        type=Path,
        default=DEFAULT_TARGET_DIR,
        help="同步目标目录（默认 ~/.agents/skills；与 --clients 同时指定时优先使用 --clients）",
    )
    parser.add_argument(
        "--clients",
        type=str,
        default=None,
        help="一键同步到多个客户端（逗号分隔：agents,codex,workbuddy,claude,gemini 或 all）",
    )
    parser.add_argument(
        "--package-skillhub",
        type=Path,
        default=None,
        metavar="OUT_DIR",
        help="校验并生成干净可上传 supermind-skillhub 的分发包目录",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="以 JSON 格式输出结果",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if not args.validate and args.mode is None and args.clients is None and args.package_skillhub is None:
        parser.print_help()
        return 2

    effective_mode = args.mode
    if args.clients is not None and effective_mode is None:
        effective_mode = "link"

    payload: dict[str, Any] = {"ok": True}

    if args.validate or effective_mode is not None:
        report = validate_skills(args.skills_root)
        payload["validation"] = report.to_dict()
        if not report.ok:
            payload["ok"] = False
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                for err in report.errors:
                    print(f"[ERROR] {err}", file=sys.stderr)
                for r in report.results:
                    if not r.ok:
                        for err in r.errors:
                            print(f"[ERROR] {r.name}: {err}", file=sys.stderr)
            return 1

    if effective_mode is not None:
        if args.clients is not None:
            try:
                client_targets = resolve_client_targets(args.clients)
            except ValueError as exc:
                payload["ok"] = False
                payload["error"] = str(exc)
                if args.json:
                    print(json.dumps(payload, ensure_ascii=False, indent=2))
                else:
                    print(f"[ERROR] {exc}", file=sys.stderr)
                return 1
            client_results: list[dict[str, Any]] = []
            runtime_json_path: str | None = None
            for idx, (client_name, client_dir) in enumerate(client_targets):
                res = sync_skills(
                    skills_root=args.skills_root,
                    target_dir=client_dir,
                    mode=effective_mode,
                    write_runtime=(idx == 0),
                )
                if "runtime_json" in res:
                    runtime_json_path = res["runtime_json"]
                client_results.append({"client": client_name, **res})
            payload["sync"] = {
                "ok": True,
                "mode": effective_mode,
                "clients": client_results,
                "runtime_json": runtime_json_path,
            }
        else:
            payload["sync"] = sync_skills(
                skills_root=args.skills_root,
                target_dir=args.target,
                mode=effective_mode,
            )

    if args.package_skillhub is not None:
        try:
            payload["package"] = package_skillhub(
                skills_root=args.skills_root,
                out_dir=args.package_skillhub,
            )
        except ValueError as exc:
            payload["ok"] = False
            payload["error"] = str(exc)
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print(f"[ERROR] {exc}", file=sys.stderr)
            return 1

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        if "validation" in payload:
            for s in payload["validation"]["skills"]:
                print(
                    f"[OK] {s['name']}: {s['skill_md_lines']} 行 (<= {MAX_SKILL_MD_LINES}), "
                    f"version={s['version']}, references={s['references_count']}"
                )
        if "sync" in payload:
            sync_info = payload["sync"]
            if "clients" in sync_info:
                for item in sync_info["clients"]:
                    print(
                        f"[OK] [{item['client']}] 已按 {item['mode']} 模式同步 3 个 Skill 至 {item['target_dir']}"
                    )
            else:
                print(f"[OK] 已按 {sync_info['mode']} 模式同步 3 个 Skill 至 {sync_info['target_dir']}")
            if sync_info.get("runtime_json"):
                print(f"[OK] 已写入运行时元数据 {sync_info['runtime_json']}")
        if "package" in payload:
            print(f"[OK] 已生成 SkillHub 分发包至 {payload['package']['out_dir']}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
