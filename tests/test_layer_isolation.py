from __future__ import annotations

import ast
from pathlib import Path
import re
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
DESIGN_DOCS_ROOT = REPO_ROOT / "docs" / "design"

# Layer 1 严禁引入的重依赖包名集合（顶层与函数内延迟导入均不允许）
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


def _collect_imported_roots(py_file: Path) -> list[tuple[int, str]]:
    """使用 AST 静态遍历文件内所有顶层与嵌套作用域 import，返回 (行号, 根包名)。"""

    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.append((node.lineno, alias.name.split(".")[0]))
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                found.append((node.lineno, node.module.split(".")[0]))
    return found


class LayerIsolationAndFoundationTests(unittest.TestCase):
    def test_layer1_has_no_forbidden_heavy_imports(self) -> None:
        py_files = sorted(LAYER1_ROOT.rglob("*.py"))
        self.assertGreater(len(py_files), 0)

        violations: list[str] = []
        for py_file in py_files:
            rel = py_file.relative_to(REPO_ROOT).as_posix()
            for lineno, mod in _collect_imported_roots(py_file):
                if mod in FORBIDDEN_LAYER1_MODULES:
                    violations.append(f"{rel}:{lineno} 禁止导入重依赖模块 {mod!r}")

        self.assertEqual(violations, [], msg="Layer 1 隔离红线违规:\n" + "\n".join(violations))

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
