from __future__ import annotations

import ast
from pathlib import Path
import re
import tomllib
import unittest

from cutpoint_lab.studio.theme_assets import (
    STUDIO_TOKENS_CSS_PATH,
    SVG_ICONS,
    inline_tokens_style_tag,
    load_studio_tokens_css,
    load_svg_sprite,
    svg_icon,
)


REPO_ROOT = Path(__file__).resolve().parents[1]
LAYER1_ROOT = REPO_ROOT / "src" / "cutpoint_lab"
PLUGINS_ROOT = REPO_ROOT / "plugins"
PYPROJECT_PATH = REPO_ROOT / "pyproject.toml"
DESIGN_DOCS_ROOT = REPO_ROOT / "docs" / "design"

# Layer 1 严禁引入的重依赖包名集合（顶层、延迟与动态导入均不允许）
FORBIDDEN_LAYER1_MODULES: frozenset[str] = frozenset(
    {
        "torch",
        "torchaudio",
        "torchvision",
        "cv2",
        "PIL",
        "mlx",
        "mlx_qwen3_asr",
        "mlx_vlm",
        "playwright",
        "sherpa_onnx",
        "onnxruntime",
        "opentimelineio",
        "pyJianYingDraft",
        "numpy",
        "scipy",
        "httpx",
    }
)

# 已审计并显式登记的主包 pyproject.toml 依赖白名单（Codex 报告 B 节）
# 任何未登记的第三方主包依赖都会触发隔离门禁失败
# 注：smartcut==1.7 为历史主包可选依赖，暂保留以避免破坏现有 HEVC smartcut 回归，待下个架构周期迁移至 Layer 2 插件。
ALLOWED_MAIN_PACKAGE_DEPS: dict[str, str] = {
    "smartcut": "Layer 1 无损精剪可选后端（src/cutpoint_lab/export/smart_cut.py 延迟导入；待下个架构周期迁移 Layer 2 插件）",
}

# 已审计并显式登记的 Layer 2 插件跨边界 sys.path 例外白名单（Codex 报告 B 节）
# 仅允许插件自身目录（_PLUGIN_DIR / _THIS_DIR）免登记；跨插件或回插 repo src 必须显式登记
ALLOWED_PLUGIN_CROSS_SYS_PATH: dict[str, str] = {
    "plugins/cover_engine/worker.py": "调用相邻 plugins/vision_cutout 执行 macOS Vision 人像抠图",
    "plugins/cover_engine/frame_scorer.py": "调用相邻 plugins/vision_cutout 分析候选封面人像质量",
    "plugins/sfx_engine/planner.py": "独立运行态回插仓库 src 以校验 talkcut.sfx_plan 契约",
    "plugins/sfx_engine/mixer.py": "独立运行态回插仓库 src 以调用 upgrade_sfx_plan_v1_to_v2",
}

_SELF_DIR_VAR_NAMES: frozenset[str] = frozenset({"_PLUGIN_DIR", "_THIS_DIR", "PLUGIN_DIR", "THIS_DIR"})


def _collect_dynamic_import_aliases(tree: ast.AST) -> tuple[set[str], set[str], set[str], dict[str, str]]:
    """收集文件内所有 importlib / builtins 模块别名、import_module / __import__ 函数别名与简单字符串常量绑定。"""
    importlib_mod_aliases: set[str] = {"importlib"}
    builtins_mod_aliases: set[str] = {"builtins"}
    dynamic_fn_aliases: set[str] = {"__import__", "import_module"}
    str_bindings: dict[str, str] = {}

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname or alias.name.split(".")[0]
                if alias.name == "importlib":
                    importlib_mod_aliases.add(bound)
                elif alias.name == "builtins":
                    builtins_mod_aliases.add(bound)
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            if node.module == "importlib":
                for alias in node.names:
                    if alias.name == "import_module":
                        dynamic_fn_aliases.add(alias.asname or alias.name)
            elif node.module == "builtins":
                for alias in node.names:
                    if alias.name == "__import__":
                        dynamic_fn_aliases.add(alias.asname or alias.name)

    def _classify_expr(expr: ast.expr | None) -> str | None:
        if expr is None:
            return None
        if isinstance(expr, ast.Name):
            if expr.id in dynamic_fn_aliases:
                return "dynamic_fn"
            if expr.id in importlib_mod_aliases:
                return "importlib_mod"
            if expr.id in builtins_mod_aliases:
                return "builtins_mod"
            return None
        if isinstance(expr, ast.Attribute):
            owner_kind = _classify_expr(expr.value)
            if expr.attr == "import_module" and owner_kind == "importlib_mod":
                return "dynamic_fn"
            if expr.attr == "__import__" and owner_kind == "builtins_mod":
                return "dynamic_fn"
            return None
        if (
            isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Name)
            and expr.func.id == "getattr"
            and len(expr.args) >= 2
            and isinstance(expr.args[1], ast.Constant)
            and isinstance(expr.args[1].value, str)
        ):
            owner_kind = _classify_expr(expr.args[0])
            attr_name = expr.args[1].value
            if owner_kind == "importlib_mod" and attr_name == "import_module":
                return "dynamic_fn"
            if owner_kind == "builtins_mod" and attr_name == "__import__":
                return "dynamic_fn"
        return None

    # 迭代收敛简单变量赋值别名链（如 import importlib as il; load = il.import_module; f = load）
    assign_nodes = [n for n in ast.walk(tree) if isinstance(n, (ast.Assign, ast.AnnAssign))]
    changed = True
    while changed:
        changed = False
        for node in assign_nodes:
            targets: list[ast.expr] = list(node.targets) if isinstance(node, ast.Assign) else [node.target]
            value = node.value
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                for tgt in targets:
                    if isinstance(tgt, ast.Name) and tgt.id not in str_bindings:
                        str_bindings[tgt.id] = value.value
            kind = _classify_expr(value)
            if kind is None:
                continue
            target_set = (
                dynamic_fn_aliases
                if kind == "dynamic_fn"
                else (importlib_mod_aliases if kind == "importlib_mod" else builtins_mod_aliases)
            )
            for tgt in targets:
                if isinstance(tgt, ast.Name) and tgt.id not in target_set:
                    target_set.add(tgt.id)
                    changed = True

    return importlib_mod_aliases, builtins_mod_aliases, dynamic_fn_aliases, str_bindings


def _extract_dynamic_import_target(
    call: ast.Call,
    *,
    importlib_mod_aliases: set[str] | None = None,
    builtins_mod_aliases: set[str] | None = None,
    dynamic_fn_aliases: set[str] | None = None,
    str_bindings: dict[str, str] | None = None,
) -> str | None:
    """从 importlib.import_module(...) / import_module(...) / __import__(...) 及各类别名调用提取目标根包名。"""
    imp_mods = importlib_mod_aliases if importlib_mod_aliases is not None else {"importlib"}
    bi_mods = builtins_mod_aliases if builtins_mod_aliases is not None else {"builtins"}
    fn_aliases = dynamic_fn_aliases if dynamic_fn_aliases is not None else {"__import__", "import_module"}
    str_map = str_bindings or {}

    func = call.func
    is_dynamic_import = False
    if isinstance(func, ast.Name) and func.id in fn_aliases:
        is_dynamic_import = True
    elif isinstance(func, ast.Attribute) and (
        func.attr in ("import_module", "__import__")
        or (isinstance(func.value, ast.Name) and func.value.id in imp_mods and func.attr == "import_module")
        or (isinstance(func.value, ast.Name) and func.value.id in bi_mods and func.attr == "__import__")
    ):
        is_dynamic_import = True
    elif (
        isinstance(func, ast.Call)
        and isinstance(func.func, ast.Name)
        and func.func.id == "getattr"
        and len(func.args) >= 2
        and isinstance(func.args[1], ast.Constant)
        and func.args[1].value in ("import_module", "__import__")
    ):
        is_dynamic_import = True
    if not is_dynamic_import:
        return None

    target_node: ast.expr | None = None
    if call.args:
        target_node = call.args[0]
    else:
        for kw in call.keywords:
            if kw.arg == "name":
                target_node = kw.value
                break

    raw: str | None = None
    if isinstance(target_node, ast.Constant) and isinstance(target_node.value, str):
        raw = target_node.value.strip()
    elif isinstance(target_node, ast.Name) and target_node.id in str_map:
        raw = str_map[target_node.id].strip()

    if raw and not raw.startswith("."):
        return raw.split(".")[0]
    return None


def _collect_imported_roots_from_source(source: str, *, filename: str = "<memory>") -> list[tuple[int, str, str]]:
    """AST 扫描静态与动态导入（含全量别名跟踪），返回 (行号, 根包名, 方式: static|dynamic)。"""
    tree = ast.parse(source, filename=filename)
    imp_mods, bi_mods, fn_aliases, str_bindings = _collect_dynamic_import_aliases(tree)
    found: list[tuple[int, str, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.append((node.lineno, alias.name.split(".")[0], "static"))
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                found.append((node.lineno, node.module.split(".")[0], "static"))
        elif isinstance(node, ast.Call):
            dyn_root = _extract_dynamic_import_target(
                node,
                importlib_mod_aliases=imp_mods,
                builtins_mod_aliases=bi_mods,
                dynamic_fn_aliases=fn_aliases,
                str_bindings=str_bindings,
            )
            if dyn_root:
                found.append((node.lineno, dyn_root, "dynamic"))
    return found


def _collect_imported_roots(py_file: Path) -> list[tuple[int, str]]:
    """使用 AST 静态+动态遍历文件内所有顶层与嵌套作用域导入，返回 (行号, 根包名)。"""
    return [
        (lineno, mod)
        for lineno, mod, _kind in _collect_imported_roots_from_source(
            py_file.read_text(encoding="utf-8"),
            filename=str(py_file),
        )
    ]


def _is_sys_path_attr(node: ast.expr) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "path"
        and isinstance(node.value, ast.Name)
        and node.value.id == "sys"
    )


def _is_self_plugin_dir_expr(expr: ast.expr) -> bool:
    """判断 sys.path.insert/append 的参数是否仅指向当前插件自身目录。"""
    # 剥离 str(...) 包装
    inner = expr
    if (
        isinstance(inner, ast.Call)
        and isinstance(inner.func, ast.Name)
        and inner.func.id == "str"
        and len(inner.args) == 1
    ):
        inner = inner.args[0]
    if isinstance(inner, ast.Name) and inner.id in _SELF_DIR_VAR_NAMES:
        return True
    return False


def _collect_plugin_cross_sys_path_mutations(source: str, *, filename: str = "<memory>") -> list[int]:
    """检测插件源码中非自身目录的 sys.path 修改（跨插件调用或回插 repo src），返回行号列表。"""
    tree = ast.parse(source, filename=filename)
    lines: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in ("insert", "append", "extend") and _is_sys_path_attr(node.func.value):
                path_arg: ast.expr | None = None
                if node.func.attr == "insert" and len(node.args) >= 2:
                    path_arg = node.args[1]
                elif node.func.attr in ("append", "extend") and node.args:
                    path_arg = node.args[0]
                if path_arg is None or not _is_self_plugin_dir_expr(path_arg):
                    lines.append(node.lineno)
        elif isinstance(node, ast.AugAssign) and _is_sys_path_attr(node.target):
            lines.append(node.lineno)
    return lines


def _normalize_dep_name(req_spec: str) -> str:
    """从 PEP 508 依赖声明中提取归一化包名。"""
    match = re.match(r"^\s*([A-Za-z0-9_.-]+)", req_spec)
    return match.group(1).lower().replace("-", "_") if match else req_spec.strip().lower()


class LayerIsolationAndFoundationTests(unittest.TestCase):
    def test_layer1_has_no_forbidden_heavy_imports(self) -> None:
        py_files = sorted(LAYER1_ROOT.rglob("*.py"))
        self.assertGreater(len(py_files), 0)

        violations: list[str] = []
        for py_file in py_files:
            rel = py_file.relative_to(REPO_ROOT).as_posix()
            for lineno, mod, kind in _collect_imported_roots_from_source(
                py_file.read_text(encoding="utf-8"),
                filename=str(py_file),
            ):
                if mod in FORBIDDEN_LAYER1_MODULES:
                    violations.append(f"{rel}:{lineno} 禁止{kind}导入重依赖模块 {mod!r}")

        self.assertEqual(violations, [], msg="Layer 1 隔离红线违规:\n" + "\n".join(violations))

    def test_dynamic_import_detector_catches_heavy_modules(self) -> None:
        sample = (
            "import importlib\n"
            "from importlib import import_module\n"
            "m1 = importlib.import_module('cv2.dnn')\n"
            "m2 = __import__('torch.nn')\n"
            "m3 = import_module(name='PIL.Image')\n"
            "ok = importlib.import_module('json')\n"
        )
        found = _collect_imported_roots_from_source(sample)
        dynamic_mods = {mod for _ln, mod, kind in found if kind == "dynamic"}
        self.assertTrue({"cv2", "torch", "PIL"}.issubset(dynamic_mods))
        forbidden_hits = dynamic_mods & FORBIDDEN_LAYER1_MODULES
        self.assertEqual(forbidden_hits, {"cv2", "torch", "PIL"})

    def test_dynamic_import_detector_catches_aliased_import_module_and_builtins(self) -> None:
        """Codex 终审反例：from importlib import import_module as load; load('numpy') 与多级别名绑定均必被检出。"""
        sample = (
            "from importlib import import_module as load\n"
            "import importlib as il\n"
            "import builtins as b\n"
            "from builtins import __import__ as bi\n"
            "fn_chain = il.import_module\n"
            "mod_name = 'scipy.signal'\n"
            "a = load('numpy')\n"
            "b1 = il.import_module('numpy.linalg')\n"
            "c = fn_chain(name=mod_name)\n"
            "d = b.__import__('torch.nn')\n"
            "e = bi('PIL.Image')\n"
            "f = getattr(il, 'import_module')('cv2')\n"
            "ok = load('pathlib')\n"
        )
        found = _collect_imported_roots_from_source(sample)
        dynamic_mods = {mod for _ln, mod, kind in found if kind == "dynamic"}
        self.assertEqual(
            dynamic_mods & FORBIDDEN_LAYER1_MODULES,
            {"numpy", "scipy", "torch", "PIL", "cv2"},
            msg=f"动态导入别名漏报: {found}",
        )
        self.assertIn("pathlib", dynamic_mods)

    def test_pyproject_main_dependencies_match_audited_whitelist(self) -> None:
        data = tomllib.loads(PYPROJECT_PATH.read_text(encoding="utf-8"))
        deps = list(data.get("project", {}).get("dependencies", []))
        normalized = {_normalize_dep_name(dep): dep for dep in deps}

        forbidden_lower = {m.lower().replace("-", "_") for m in FORBIDDEN_LAYER1_MODULES}
        heavy_hits = [raw for norm, raw in normalized.items() if norm in forbidden_lower]
        self.assertEqual(heavy_hits, [], msg=f"pyproject.toml 主包禁止引入重依赖: {heavy_hits}")

        unregistered = [raw for norm, raw in normalized.items() if norm not in ALLOWED_MAIN_PACKAGE_DEPS]
        self.assertEqual(
            unregistered,
            [],
            msg=f"pyproject.toml 存在未登记的主包跨层例外依赖: {unregistered}",
        )

    def test_plugins_cross_sys_path_mutations_are_explicitly_whitelisted(self) -> None:
        plugin_files = sorted(PLUGINS_ROOT.rglob("*.py"))
        self.assertGreater(len(plugin_files), 0)

        discovered: dict[str, list[int]] = {}
        for py_file in plugin_files:
            rel = py_file.relative_to(REPO_ROOT).as_posix()
            hits = _collect_plugin_cross_sys_path_mutations(
                py_file.read_text(encoding="utf-8"),
                filename=str(py_file),
            )
            if hits:
                discovered[rel] = hits

        unregistered = {
            rel: lines
            for rel, lines in discovered.items()
            if rel not in ALLOWED_PLUGIN_CROSS_SYS_PATH
        }
        self.assertEqual(
            unregistered,
            {},
            msg=(
                "检测到未在 ALLOWED_PLUGIN_CROSS_SYS_PATH 登记的插件跨边界 sys.path 修改:\n"
                + "\n".join(f"  - {rel}:{lines}" for rel, lines in sorted(unregistered.items()))
            ),
        )

        # 确认白名单条目均真实存在，避免过期白名单漂移
        for rel in ALLOWED_PLUGIN_CROSS_SYS_PATH:
            self.assertTrue((REPO_ROOT / rel).is_file(), msg=f"白名单文件不存在: {rel}")

    def test_studio_tokens_css_and_theme_assets_zero_cdn(self) -> None:
        self.assertTrue(STUDIO_TOKENS_CSS_PATH.is_file())
        css = load_studio_tokens_css()
        # 双主题必须完整存在
        self.assertIn('[data-theme="dark"]', css)
        self.assertIn('[data-theme="light"]', css)
        self.assertIn("--accent: #e5a84b", css)
        self.assertIn("tabular-nums", css)
        self.assertIn("prefers-reduced-motion", css)
        # 零外链 CDN 门禁
        self.assertNotRegex(css, r"https?://")
        self.assertNotIn("@import", css)

        tag = inline_tokens_style_tag()
        self.assertTrue(tag.startswith('<style data-source="studio-tokens">'))
        self.assertTrue(tag.endswith("</style>"))

        # 核心线性 SVG 图标集完备
        required_icons = {
            "scissors",
            "play",
            "pause",
            "skip-prev-seam",
            "skip-next-seam",
            "volume",
            "waveform",
            "sparkles",
            "shield-alert",
            "check-circle",
            "layers",
            "users",
            "sliders",
            "sun",
            "moon",
            "undo",
            "redo",
            "download",
            "send-polish",
            "keyboard",
            "external-link",
            "refresh",
            "folder",
            "search",
            "star",
            "lock",
        }
        self.assertTrue(required_icons.issubset(SVG_ICONS.keys()))
        rendered = svg_icon("scissors", size=18, aria_label="剪辑")
        self.assertIn('width="18"', rendered)
        self.assertIn('stroke-width="1.5"', rendered)
        self.assertIn('aria-label="剪辑"', rendered)

        sprite = load_svg_sprite(["play", "pause"])
        self.assertIn('id="icon-play"', sprite)
        self.assertIn('id="icon-pause"', sprite)

    def test_design_docs_migrated_and_sanitized(self) -> None:
        expected = [
            "INDEX.md",
            "01-contracts-and-platform.md",
            "02-skill-talkcut.md",
            "03-polish-motion-sfx-cover.md",
            "04-polish-orchestrator-camera-qa-nle.md",
            "05-skill-video-broll.md",
            "06-ui-ux-overhaul.md",
        ]
        for filename in expected:
            doc = DESIGN_DOCS_ROOT / filename
            self.assertTrue(doc.is_file(), f"缺少设计文档: {doc}")
            text = doc.read_text(encoding="utf-8")
            self.assertIsNone(
                re.search(r"/Users/michael", text),
                f"设计文档 {filename} 仍包含本机绝对路径 /Users/michael",
            )
            self.assertNotIn("talkcut-handoff/v1", text, f"{filename} 仍残留旧 schema talkcut-handoff/v1")
            self.assertNotIn("broll-plan/v1", text, f"{filename} 仍残留旧 schema broll-plan/v1")


if __name__ == "__main__":
    unittest.main()
