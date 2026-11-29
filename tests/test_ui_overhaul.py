from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from cutpoint_lab.io import load_transcript
from cutpoint_lab.paper_edit.review_html import render_review_html
from cutpoint_lab.studio.server import StudioApplication, bind_server
from cutpoint_lab.studio.workspace import Workspace

REPO_ROOT = Path(__file__).resolve().parents[1]
STATIC_DIR = REPO_ROOT / "src" / "cutpoint_lab" / "studio" / "static"

FORBIDDEN_CDN_PATTERNS: tuple[str, ...] = (
    "https://cdn",
    "http://cdn",
    "fonts.googleapis",
    "fonts.gstatic",
    "unpkg.com",
    "jsdelivr.net",
    "cdnjs.cloudflare",
    "esm.sh",
    "@import url(",
)

LEGACY_COARSE_EMOJIS: tuple[str, ...] = (
    "✂️",
    "📁",
    "⚙️",
    "💬",
    "🤖",
    "⬇",
    "⭐",
    "🔎",
    "⏱",
    "🗺",
    "🎬",
    "📝",
    "📄",
    "🗑",
    "🔄",
    "🎉",
    "✅",
    "❌",
    "⏳",
    "🔒",
    "🔊",
    "⬆",
)


def _sample_transcript():
    return load_transcript(
        {
            "source_video": "demo.mp4",
            "duration_ms": 6200,
            "selected_segment_ids": ["sentence_0001", "sentence_0003"],
            "segments": [
                {
                    "id": "sentence_0001",
                    "start_ms": 100,
                    "end_ms": 1800,
                    "text": "其实 AI 最好的用法是决策助手。",
                    "speaker_id": "spk_0",
                    "tokens": [
                        {"text": "其实", "start_ms": 120, "end_ms": 380},
                        {"text": "AI", "start_ms": 420, "end_ms": 600},
                        {"text": "最好的用法是决策助手。", "start_ms": 640, "end_ms": 1760},
                    ],
                },
                {
                    "id": "sentence_0002",
                    "start_ms": 2000,
                    "end_ms": 3900,
                    "text": "但前提是你不能把拍板权交给模型。",
                    "speaker_id": "spk_0",
                    "tokens": [
                        {"text": "但前提是", "start_ms": 2050, "end_ms": 2600},
                        {"text": "你不能把拍板权交给模型。", "start_ms": 2650, "end_ms": 3850},
                    ],
                },
                {
                    "id": "sentence_0003",
                    "start_ms": 4200,
                    "end_ms": 6000,
                    "text": "有了智囊团之后方向会很清晰。",
                    "speaker_id": "spk_1",
                    "tokens": [
                        {"text": "有了智囊团之后", "start_ms": 4250, "end_ms": 5100},
                        {"text": "方向会很清晰。", "start_ms": 5150, "end_ms": 5950},
                    ],
                },
            ],
        }
    )


def _extract_inline_scripts(html_doc: str) -> list[str]:
    scripts: list[str] = []
    for match in re.finditer(r"<script(?P<attrs>[^>]*)>(?P<body>.*?)</script>", html_doc, re.DOTALL | re.IGNORECASE):
        attrs = match.group("attrs") or ""
        if "application/json" in attrs.lower() or "src=" in attrs.lower():
            continue
        body = match.group("body").strip()
        if body:
            scripts.append(body)
    return scripts


def _embedded_review_data(html_doc: str) -> dict:
    match = re.search(
        r'<script id="review-data" type="application/json">(.*?)</script>',
        html_doc,
        re.DOTALL,
    )
    if match is None:
        raise AssertionError("review-data script tag missing")
    return json.loads(match.group(1))


class UiOverhaulQualityTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node runtime required for JS syntax checks")
    def test_all_studio_js_files_pass_node_syntax_check(self) -> None:
        js_files = sorted(STATIC_DIR.glob("*.js"))
        self.assertGreaterEqual(len(js_files), 20)
        for js_file in js_files:
            proc = subprocess.run(
                ["node", "--check", str(js_file)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                proc.returncode,
                0,
                msg=f"{js_file.name} JS 语法错误:\n{proc.stderr}",
            )

    def test_all_studio_relative_es_imports_exist(self) -> None:
        import_re = re.compile(r"""(?:from\s+|import\s+|import\()\s*['"](\./[^'"]+\.js)['"]""")
        named_import_re = re.compile(r"""import\s*\{([^}]+)\}\s*from\s*['"](\./[^'"]+\.js)['"]""", re.DOTALL)
        export_decl_re = re.compile(
            r"""\bexport\s+(?:async\s+)?(?:function|const|let|var|class)\s+([A-Za-z_$][A-Za-z0-9_$]*)"""
        )
        export_brace_re = re.compile(r"""\bexport\s*\{([^}]+)\}""", re.DOTALL)

        exports_by_file: dict[Path, set[str]] = {}
        for js_file in sorted(STATIC_DIR.glob("*.js")):
            src = js_file.read_text(encoding="utf-8")
            names = set(export_decl_re.findall(src))
            for block in export_brace_re.findall(src):
                for part in block.split(","):
                    cleaned = part.strip()
                    if not cleaned:
                        continue
                    alias = cleaned.split(" as ")[-1].strip()
                    if alias:
                        names.add(alias)
            exports_by_file[js_file.resolve()] = names

        for js_file in sorted(STATIC_DIR.glob("*.js")):
            content = js_file.read_text(encoding="utf-8")
            for rel in import_re.findall(content):
                target = (js_file.parent / rel).resolve()
                self.assertTrue(
                    target.is_file(),
                    msg=f"{js_file.name} 引用了不存在的模块 {rel}",
                )
            for block, rel in named_import_re.findall(content):
                target = (js_file.parent / rel).resolve()
                available = exports_by_file.get(target, set())
                for item in block.split(","):
                    cleaned = item.strip()
                    if not cleaned:
                        continue
                    original = cleaned.split(" as ")[0].strip()
                    self.assertIn(
                        original,
                        available,
                        msg=f"{js_file.name} 从 {rel} 导入了未导出的符号 {original!r}",
                    )

    @unittest.skipUnless(shutil.which("node"), "node runtime required for inline script check")
    def test_review_html_inline_script_passes_node_syntax_check(self) -> None:
        transcript = _sample_transcript()
        pages = [
            render_review_html(transcript, [{"id": "sentence_0001", "checked": True}]),
            render_review_html(
                transcript,
                [
                    {"id": "sentence_0001", "checked": True},
                    {"id": "sentence_0002", "checked": False},
                    {"id": "sentence_0003", "checked": True},
                ],
                decisions={"sentence_0002": {"keep": False, "reason": "略长", "labels": ["trim"]}},
                confirm_url="/confirm",
                semantic_items=[
                    {
                        "id": "sr_01",
                        "risk_type": "negation_flip",
                        "risk_label": "否定反转",
                        "severity": "high",
                        "segment_ids": ["sentence_0002"],
                        "reason": "删除了否定前提",
                        "status": "open",
                    }
                ],
                retake_clusters=[
                    {
                        "cluster_id": "rt_01",
                        "kept_segment_id": "sentence_0003",
                        "dropped_segment_ids": ["sentence_0002"],
                        "similarity": 0.9,
                    }
                ],
                media_url="/media/source",
                open_studio_url="/open-studio",
                pacing_speed=1.15,
            ),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            for idx, page in enumerate(pages):
                scripts = _extract_inline_scripts(page)
                self.assertEqual(len(scripts), 1)
                script_file = Path(tmp) / f"review_{idx}.js"
                script_file.write_text(scripts[0], encoding="utf-8")
                proc = subprocess.run(
                    ["node", "--check", str(script_file)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(
                    proc.returncode,
                    0,
                    msg=f"review_html.py 内联脚本语法错误:\n{proc.stderr}",
                )

    def test_zero_external_cdn_urls_in_studio_and_review_html(self) -> None:
        for asset in sorted(STATIC_DIR.iterdir()):
            if asset.suffix not in {".html", ".css", ".js"}:
                continue
            text = asset.read_text(encoding="utf-8")
            lower = text.lower()
            for forbidden in FORBIDDEN_CDN_PATTERNS:
                self.assertNotIn(
                    forbidden,
                    lower,
                    msg=f"{asset.name} 禁止包含外链 CDN 模式 {forbidden!r}",
                )

        review_page = render_review_html(
            _sample_transcript(),
            [],
            media_url="/media/source",
            open_studio_url="/open-studio",
            pacing_speed=1.1,
        )
        self.assertNotIn("https://", review_page)
        for forbidden in FORBIDDEN_CDN_PATTERNS:
            self.assertNotIn(forbidden, review_page.lower())

    def test_zero_legacy_coarse_emojis_in_studio_and_review_html(self) -> None:
        for asset in sorted(STATIC_DIR.iterdir()):
            if asset.suffix not in {".html", ".css", ".js"}:
                continue
            text = asset.read_text(encoding="utf-8")
            hits = [emoji for emoji in LEGACY_COARSE_EMOJIS if emoji in text]
            self.assertEqual(hits, [], msg=f"{asset.name} 仍残留旧版粗糙 Emoji: {hits}")

        review_page = render_review_html(
            _sample_transcript(),
            [],
            confirm_url="/confirm",
            media_url="/media/source",
        )
        hits = [emoji for emoji in LEGACY_COARSE_EMOJIS if emoji in review_page]
        self.assertEqual(hits, [], msg=f"review_html.py 输出仍残留旧版粗糙 Emoji: {hits}")

    def test_css_variable_reference_integrity_and_no_legacy_garish_colors(self) -> None:
        tokens_css = (STATIC_DIR / "studio-tokens.css").read_text(encoding="utf-8")
        style_css = (STATIC_DIR / "style.css").read_text(encoding="utf-8")

        defined = set(re.findall(r"(--[a-zA-Z0-9_-]+)\s*:", tokens_css + "\n" + style_css))
        # 查找所有 var(--name) 引用（排除带 fallback 的 var(--name, ...) 也一并验证主名或兼容动态变量）
        referenced_strict = set(re.findall(r"var\(\s*(--[a-zA-Z0-9_-]+)\s*\)", style_css))
        missing = sorted(referenced_strict - defined)
        self.assertEqual(missing, [], msg=f"style.css 引用了未定义的 CSS 变量: {missing}")

        # 确认旧版刺眼冷蓝/亮草绿已彻底清除
        self.assertNotIn("#3b6cf0", style_css.lower())
        self.assertNotIn("#2ea36c", style_css.lower())

    def test_render_review_html_signature_compatibility_and_v2_features(self) -> None:
        transcript = _sample_transcript()
        # 1. 旧签名 100% 兼容
        legacy_html = render_review_html(
            transcript,
            [{"id": "sentence_0001", "checked": True}],
            {"sentence_0001": {"reason": "开场观点", "labels": ["hook"]}},
            title="旧版兼容标题",
            confirm_url="/confirm",
            order=["sentence_0001"],
        )
        self.assertIn('<style data-source="studio-tokens">', legacy_html)
        self.assertIn('data-theme="dark"', legacy_html)
        self.assertIn("talkcut.theme", legacy_html)
        self.assertIn('id="icon-volume"', legacy_html)
        self.assertIn('id="icon-shield-alert"', legacy_html)
        legacy_data = _embedded_review_data(legacy_html)
        self.assertEqual(legacy_data["confirm_url"], "/confirm")
        self.assertEqual(legacy_data["pacing_speed"], 1.0)
        self.assertIsNone(legacy_data["media_url"])
        self.assertEqual(legacy_data["semantic_items"], [])
        self.assertEqual(legacy_data["retake_clusters"], [])

        # 2. 新签名扩展字段透传与 UI 钩子
        v2_html = render_review_html(
            transcript,
            [
                {"id": "sentence_0001", "checked": True},
                {"id": "sentence_0002", "checked": False},
                {"id": "sentence_0003", "checked": True},
            ],
            semantic_items=[
                {
                    "id": "sr_1",
                    "risk_type": "negation",
                    "segment_ids": ["sentence_0002"],
                    "reason": "删除否定限定导致原意反转",
                }
            ],
            retake_clusters=[
                {
                    "cluster_id": "rt_1",
                    "kept_segment_id": "sentence_0003",
                    "dropped_segment_ids": ["sentence_0002"],
                    "similarity": 0.91,
                }
            ],
            media_url="/media/source",
            open_studio_url="/open-studio",
            pacing_speed=1.25,
        )
        v2_data = _embedded_review_data(v2_html)
        self.assertEqual(v2_data["media_url"], "/media/source")
        self.assertEqual(v2_data["open_studio_url"], "/open-studio")
        self.assertEqual(v2_data["pacing_speed"], 1.25)
        self.assertEqual(len(v2_data["semantic_items"]), 1)
        self.assertEqual(len(v2_data["retake_clusters"]), 1)
        self.assertIn('id="audition-audio"', v2_html)
        self.assertIn('id="open-studio-button"', v2_html)
        self.assertIn('id="theme-toggle"', v2_html)
        self.assertIn('id="semantic-pill"', v2_html)
        self.assertIn("floating-dock", v2_html)

    def test_studio_overhaul_hooks_shortcuts_theme_seam_and_v2_panels(self) -> None:
        index_html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        shortcuts_js = (STATIC_DIR / "shortcuts.js").read_text(encoding="utf-8")
        theme_js = (STATIC_DIR / "theme.js").read_text(encoding="utf-8")
        history_js = (STATIC_DIR / "history.js").read_text(encoding="utf-8")
        trim_js = (STATIC_DIR / "trim.js").read_text(encoding="utf-8")
        rows_js = (STATIC_DIR / "rows.js").read_text(encoding="utf-8")
        asr_js = (STATIC_DIR / "asr_panel.js").read_text(encoding="utf-8")
        exporter_js = (STATIC_DIR / "exporter.js").read_text(encoding="utf-8")

        # 统一设计 Token 与线性 SVG
        self.assertIn('href="/static/studio-tokens.css"', index_html)
        self.assertIn('data-theme="dark"', index_html)
        self.assertIn('stroke-width="1.5"', index_html)

        # 三栏布局、常驻接缝微调器、四联抽屉、主题切换钩子
        for dom_id in (
            "leftNav",
            "semanticBar",
            "rows",
            "rightPane",
            "seamInspector",
            "seamCanvas",
            "inspectorTabs",
            "themeToggleBtn",
            "undoBtn",
            "redoBtn",
            "speedControl",
            "shortcutsModal",
        ):
            self.assertIn(f'id="{dom_id}"', index_html, msg=f"index.html 缺少核心节点 #{dom_id}")

        # 主题持久化与切换
        self.assertIn("talkcut.theme", theme_js)
        self.assertIn('theme === "light"', theme_js)

        # 100 步撤销重做栈
        self.assertIn("UNDO_LIMIT = 100", history_js)

        # 专业快捷键全矩阵
        for key_hook in (
            '"Space"',
            '"KeyJ"',
            '"KeyK"',
            '"KeyL"',
            '"BracketLeft"',
            '"BracketRight"',
            '"KeyX"',
            '"KeyM"',
            '"Comma"',
            '"Period"',
            '"KeyP"',
            "openShortcutsModal",
        ):
            self.assertIn(key_hook, shortcuts_js, msg=f"shortcuts.js 缺少快捷键 {key_hook}")

        # 2x DPR 双段拼接接缝微调器与 ±20ms 主步进
        self.assertIn("devicePixelRatio", trim_js)
        self.assertIn('data-seam-nudge="-20"', index_html)
        self.assertIn('data-seam-nudge="20"', index_html)

        # 划词微菜单与跨词选区
        self.assertIn("selection-pill", rows_js)
        self.assertIn("shiftKey", rows_js)

        # 双模 ASR 与 video-polish 移交
        self.assertIn("qwen-audio-3.1-asr-flash-filetrans", asr_js)
        self.assertIn("mlx-qwen3", asr_js)
        self.assertIn("sherpa-paraformer", asr_js)
        self.assertIn("polish/handoff", exporter_js)
        self.assertIn("video-polish", exporter_js)

    def test_wave35_p1_and_p2_frontend_contract_fixes(self) -> None:
        review_page = render_review_html(
            _sample_transcript(),
            [
                {"id": "sentence_0001", "checked": True},
                {"id": "sentence_0002", "checked": False},
            ],
            media_url="/media/source",
        )
        # 1. review_html 音频按钮+时间戳列不再固定 96px 溢出压字
        self.assertIn("minmax(124px, auto)", review_page)
        self.assertIn("white-space: nowrap;", review_page)
        self.assertNotIn("20px 20px 96px", review_page)

        semantic_js = (STATIC_DIR / "semantic_bar.js").read_text(encoding="utf-8")
        exporter_js = (STATIC_DIR / "exporter.js").read_text(encoding="utf-8")
        asr_js = (STATIC_DIR / "asr_panel.js").read_text(encoding="utf-8")
        rows_js = (STATIC_DIR / "rows.js").read_text(encoding="utf-8")
        trim_js = (STATIC_DIR / "trim.js").read_text(encoding="utf-8")
        editor_js = (STATIC_DIR / "editor.js").read_text(encoding="utf-8")

        # 2. 语义反审：前置 flushPlanNow + error 态显式展示与重试 + 顺序 await + 消费服务端 rows/order/report
        self.assertIn("await flushPlanNow()", semantic_js)
        self.assertIn('report?.status === "error"', semantic_js)
        self.assertIn("重试语义反审", semantic_js)
        self.assertIn("applyServerRowsAndOrder", semantic_js)
        self.assertIn("cut_index", semantic_js)
        # 3. 重读择优：不再直接对共享 segment_id 执行整句 row.checked = false
        self.assertIn("reloadEditorState", semantic_js)
        self.assertNotIn("if (dropSet.has(row.id)) row.checked = false", semantic_js)

        # 4. 导出/QA/Polish：Cut & jobId 隔离 + qa_mode + decode_ok 三态 + message/error
        self.assertIn("stopExportAndPolishPolling", exporter_js)
        self.assertIn("activeExportSession", exporter_js)
        self.assertIn("qa_mode: qaMode", exporter_js)
        self.assertIn("polishState.message", exporter_js)
        self.assertIn("polishState.error", exporter_js)
        self.assertIn("未检", exporter_js)
        self.assertIn("measured_true_peak_dbtp", exporter_js)

        # 5. ASR 重转写保留当前 Cut
        self.assertIn("selectProject(targetProject, targetCut)", asr_js)

        # 6. 说话人规范化匹配 + 快捷加词 create: true + 接缝波形 step_ms 与 waveReqSeq
        self.assertIn("normalizeSpeakerId", rows_js)
        self.assertIn("vocab.exists === false ? { items, create: true }", rows_js)
        self.assertIn("waveReqSeq", trim_js)
        self.assertIn("wave.step_ms", trim_js)

        # 7. 新项目避免盲拉 /content-map 触发 404 噪音
        self.assertIn("has_content_map", editor_js)
        self.assertIn("stopExportAndPolishPolling()", editor_js)

    def test_studio_server_serves_all_redesigned_static_assets(self) -> None:
        class _NoopAsr:
            def transcribe(self, *_args, **_kwargs):
                raise AssertionError("not used")

        with tempfile.TemporaryDirectory() as tmp:
            app = StudioApplication(Workspace(Path(tmp) / "ws"), asr_runner=_NoopAsr(), auto_ai=False)
            server, port = bind_server(app, host="127.0.0.1", port=0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                paths = [
                    "/",
                    "/static/studio-tokens.css",
                    "/static/style.css",
                    "/static/icons.js",
                    "/static/theme.js",
                    "/static/history.js",
                    "/static/shortcuts.js",
                    "/static/nav.js",
                    "/static/semantic_bar.js",
                    "/static/asr_panel.js",
                    "/static/main.js",
                ]
                for path in paths:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as resp:
                        self.assertEqual(resp.status, 200, msg=f"{path} 返回非 200")
                        self.assertGreater(len(resp.read()), 0, msg=f"{path} 内容为空")
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
