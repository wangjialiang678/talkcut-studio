import io
import json
import logging
import os
import tempfile
import threading
import time
import unittest
import urllib.request
import wave
from pathlib import Path
from urllib.parse import quote
from unittest.mock import patch

from cutpoint_lab.io import read_json, write_json
from cutpoint_lab.models import Transcript, TranscriptSegment, TranscriptToken
from cutpoint_lab.studio.ai_selector import AiSelector
from cutpoint_lab.studio.config import EnvStore
from cutpoint_lab.studio.diagnostics import (
    DIAGNOSTIC_LOGS,
    build_diagnostics,
    diagnostics_extra_json,
    selected_diagnostics,
)
from cutpoint_lab.studio.pipeline import PipelineManager
from cutpoint_lab.studio.plans import apply_manual_nudges, build_ordered_plan, silence_gaps
from cutpoint_lab.studio.server import StudioApplication, bind_server
from cutpoint_lab.studio.workspace import Workspace

PROMPTS_DIR = Path(__file__).resolve().parents[1] / "prompts"


def _write_wav(path: Path, seconds: float = 1.0) -> None:
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        frame_count = int(16000 * seconds)
        handle.writeframes(b"\x00\x40" * frame_count)


def _transcript_payload(source: str) -> dict:
    return {
        "source_video": source,
        "duration_ms": 1000,
        "selected_segment_ids": ["sentence_0001", "sentence_0002"],
        "segments": [
            {
                "id": "sentence_0001",
                "start_ms": 0,
                "end_ms": 400,
                "text": "第一句",
                "tokens": [{"text": "第一句", "start_ms": 10, "end_ms": 350}],
            },
            {
                "id": "sentence_0002",
                "start_ms": 600,
                "end_ms": 950,
                "text": "第二句",
                "tokens": [{"text": "第二句", "start_ms": 620, "end_ms": 900}],
            },
        ],
    }


class FakeAsrRunner:
    def transcribe(self, media_path: Path, run_root: Path, *, source_video: str):
        return {
            "transcript": _transcript_payload(source_video),
            "vad": {"duration_ms": 1000, "speech_intervals": [], "source": "fake"},
        }


class FakeSelectorClient:
    def available(self) -> bool:
        return True

    def chat_json(self, system, user, **_kwargs):
        return {
            "summary": "测试",
            "drop": [
                {"id": "sentence_0002", "reason": "口水"},
            ],
        }


def _make_app(root: Path, *, auto_ai: bool = False) -> StudioApplication:
    return StudioApplication(
        Workspace(root / "ws"),
        prompts_dir=PROMPTS_DIR,
        asr_runner=FakeAsrRunner(),
        selector=AiSelector(PROMPTS_DIR, client=FakeSelectorClient()),
        auto_ai=auto_ai,
    )


def _wait_stage(project, stages: set[str], timeout_s: float = 20.0) -> str:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        stage = project.read_state().get("stage")
        if stage in stages:
            return stage
        time.sleep(0.05)
    raise AssertionError(f"等待阶段超时：{project.read_state()}")


class WorkspaceTests(unittest.TestCase):
    def test_create_and_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Workspace(Path(tmp) / "ws")
            project = workspace.create_project("测试视频", source_path=Path("/tmp/a.mp4"), imported_via="path")
            self.assertEqual(project.read_state()["stage"], "imported")
            listed = workspace.list_projects()
            self.assertEqual(len(listed), 1)
            self.assertEqual(listed[0]["name"], "测试视频")
            self.assertIs(workspace.get(project.id), project)


class PipelineTests(unittest.TestCase):
    def test_pipeline_reaches_ready_with_fake_asr(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            media = root / "input.wav"
            _write_wav(media)
            workspace = Workspace(root / "ws")
            project = workspace.create_project("样片", source_path=media, imported_via="path")
            pipeline = PipelineManager(FakeAsrRunner())
            pipeline.start(project)
            stage = _wait_stage(project, {"ready", "error"})
            self.assertEqual(stage, "ready", project.read_state().get("error"))
            self.assertTrue(project.transcript_path.exists())
            self.assertTrue(project.analysis_wav_path.exists())
            self.assertEqual(project.read_state()["asr"]["segment_count"], 2)

    def test_pipeline_error_recorded(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = Workspace(root / "ws")
            project = workspace.create_project("坏源", source_path=root / "missing.mp4", imported_via="path")
            pipeline = PipelineManager(FakeAsrRunner())
            pipeline.start(project)
            stage = _wait_stage(project, {"error"})
            self.assertEqual(stage, "error")
            self.assertIn("不存在", project.read_state()["error"])


class PlansTests(unittest.TestCase):
    def _transcript(self) -> Transcript:
        segments = [
            TranscriptSegment(
                id="s1", start_ms=0, end_ms=1000, text="一",
                tokens=[TranscriptToken(text="一", start_ms=50, end_ms=900)],
            ),
            TranscriptSegment(
                id="s2", start_ms=2000, end_ms=3000, text="二",
                tokens=[TranscriptToken(text="二", start_ms=2050, end_ms=2900)],
            ),
            TranscriptSegment(
                id="s3", start_ms=5000, end_ms=6000, text="三",
                tokens=[TranscriptToken(text="三", start_ms=5050, end_ms=5900)],
            ),
        ]
        return Transcript(source_video="a.mp4", duration_ms=7000, selected_segment_ids=["s1", "s2", "s3"], segments=segments)

    def test_silence_gaps(self):
        gaps = silence_gaps(self._transcript())
        self.assertEqual([gap["gap_ms"] for gap in gaps], [1000, 2000])
        self.assertEqual(gaps[0]["after_segment_id"], "s1")

    def test_ordered_plan_preserves_group_order_and_allows_repeat(self):
        plan = build_ordered_plan(
            self._transcript(),
            [
                {"purpose": "hook", "segment_ids": ["s3"]},
                {"purpose": "body", "segment_ids": ["s1", "s2"]},
                {"purpose": "echo", "segment_ids": ["s3"]},
            ],
            strategy="token_padding",
        )
        self.assertTrue(plan["ordered"])
        purposes = [item["group_purpose"] for item in plan["ranges"]]
        self.assertEqual(purposes[0], "hook")
        self.assertEqual(purposes[-1], "echo")
        self.assertGreater(plan["ranges"][0]["start_ms"], plan["ranges"][1]["end_ms"] - 1)

    def test_ordered_plan_rejects_unknown_ids(self):
        with self.assertRaises(ValueError):
            build_ordered_plan(self._transcript(), [{"purpose": "hook", "segment_ids": ["nope"]}])

    def test_manual_nudges_shift_range_edges_and_clamp(self):
        plan = {
            "ranges": [
                {"start_ms": 1000, "end_ms": 3000, "source_segment_ids": ["s1", "s2"], "adjustment_reason": "token_padding"},
                {"start_ms": 5000, "end_ms": 5200, "source_segment_ids": ["s3"]},
            ]
        }
        apply_manual_nudges(
            plan,
            {
                "s1": {"start_ms": -120},          # range1 首段：start 左移
                "s2": {"end_ms": 80},              # range1 末段：end 右移
                "s3": {"start_ms": 500, "end_ms": -500},  # 会把片段挤没 → clamp 最小时长
            },
        )
        first, second = plan["ranges"]
        self.assertEqual(first["start_ms"], 880)
        self.assertEqual(first["end_ms"], 3080)
        self.assertEqual(first["adjustment_reason"], "token_padding+manual")
        self.assertEqual(second["start_ms"], 5500)
        self.assertEqual(second["end_ms"], 5500 + 80)
        self.assertEqual(second["adjustment_reason"], "manual")

    def test_manual_nudge_ignored_for_mid_range_segment(self):
        plan = {"ranges": [{"start_ms": 1000, "end_ms": 3000, "source_segment_ids": ["s1", "s2", "s3"]}]}
        apply_manual_nudges(plan, {"s2": {"start_ms": -200, "end_ms": 200}})
        self.assertEqual(plan["ranges"][0]["start_ms"], 1000)
        self.assertEqual(plan["ranges"][0]["end_ms"], 3000)


class StudioApplicationTests(unittest.TestCase):
    def test_editor_injects_suggested_cuts_and_restores_saved_cuts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            media = root / "input.wav"
            _write_wav(media)
            app = _make_app(root)
            state = app.import_path(str(media), "样片")
            project = app.workspace.get(state["id"])
            _wait_stage(project, {"ready"})
            write_json(
                project.transcript_path,
                {
                    "source_video": str(media),
                    "duration_ms": 1000,
                    "selected_segment_ids": ["sentence_0001"],
                    "segments": [
                        {
                            "id": "sentence_0001",
                            "start_ms": 0,
                            "end_ms": 500,
                            "text": "嗯开始",
                            "tokens": [
                                {"text": "嗯", "start_ms": 20, "end_ms": 100},
                                {"text": "开始", "start_ms": 150, "end_ms": 450},
                            ],
                        },
                        {
                            "id": "sentence_0002",
                            "start_ms": 600,
                            "end_ms": 900,
                            "text": "无词时间",
                            "tokens": [],
                        },
                    ],
                },
            )

            editor = app.editor_state(project)
            self.assertEqual(editor["rows"][0]["suggested_cuts"][0]["kind"], "filler")
            self.assertEqual(editor["rows"][1]["suggested_cuts"], [])

            rows = [
                {
                    "id": "sentence_0001",
                    "checked": True,
                    "text": "开始",
                    "cuts": [{"start_token": 0, "end_token": 0}],
                },
                {"id": "sentence_0002", "checked": False, "text": "无词时间"},
            ]
            app.save_plan(project, {"rows": rows, "strategy": "token_padding"})
            restored = app.editor_state(project)
            restored_cuts = restored["rows"][0]["cuts"]
            self.assertEqual(len(restored_cuts), 1)
            self.assertEqual(restored_cuts[0]["start_token"], 0)
            self.assertEqual(restored_cuts[0]["end_token"], 0)
            self.assertIn(
                restored_cuts[0].get("mode"),
                {"audio_cut", "subtitle_only", "force_audio_cut"},
            )

    def test_selection_persists_a_full_row_set_for_partial_payloads(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            media = root / "input.wav"
            _write_wav(media)
            app = _make_app(root)
            state = app.import_path(str(media), "样片")
            project = app.workspace.get(state["id"])
            _wait_stage(project, {"ready"})

            app.save_plan(
                project,
                {
                    "rows": [
                        {"id": "sentence_0001", "checked": True, "text": "第一句"}
                    ],
                    "strategy": "token_padding",
                },
            )

            selection = read_json(project.cut_dir("default") / "edl.json")
            self.assertEqual(
                [row["id"] for row in selection["rows"]],
                ["sentence_0001", "sentence_0002"],
            )
            self.assertFalse(selection["rows"][1]["checked"])

    def test_import_editor_plan_ai_flow(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            media = root / "input.wav"
            _write_wav(media)
            app = _make_app(root)
            state = app.import_path(str(media), "样片")
            project = app.workspace.get(state["id"])
            _wait_stage(project, {"ready"})

            editor = app.editor_state(project)
            self.assertEqual(len(editor["rows"]), 2)
            self.assertTrue(editor["strategies"])
            self.assertEqual(editor["rows"][0]["tokens"][0]["text"], "第一句")

            rows = [{"id": row["id"], "checked": True, "text": row["text"]} for row in editor["rows"]]
            plan_result = app.save_plan(project, {"rows": rows, "strategy": "token_padding"})
            self.assertTrue(plan_result["plan"]["ranges"])
            self.assertTrue((project.cut_dir("default") / "edl.json").exists())

            # 重复打开/保存同一份方案必须复用产物，不重做音频分析。
            with patch("cutpoint_lab.studio.server.build_plan_from_selection") as builder:
                cached = app.save_plan(project, {"rows": rows, "strategy": "token_padding"})
            builder.assert_not_called()
            self.assertIs(cached.get("cached"), True)
            self.assertEqual(cached["plan"], plan_result["plan"])
            self.assertEqual(app.editor_state(project)["plan"], plan_result["plan"])

            # 带 nudge 的保存：range 边缘按手动偏移移动，并回读进编辑器状态。
            rows_nudged = [dict(row) for row in rows]
            rows_nudged[0]["nudge"] = {"start_ms": -60}
            nudged = app.save_plan(project, {"rows": rows_nudged, "strategy": "token_padding"})
            base_start = plan_result["plan"]["ranges"][0]["start_ms"]
            self.assertEqual(nudged["plan"]["ranges"][0]["start_ms"], max(0, base_start - 60))
            self.assertIn("manual", nudged["plan"]["ranges"][0]["adjustment_reason"])
            editor_after = app.editor_state(project)
            self.assertEqual(editor_after["rows"][0].get("nudge"), {"start_ms": -60})

            ordered = app.save_plan(
                project,
                {
                    "rows": rows,
                    "strategy": "token_padding",
                    "groups": [
                        {"purpose": "hook", "segment_ids": ["sentence_0002"]},
                        {"purpose": "body", "segment_ids": ["sentence_0001"]},
                    ],
                },
            )
            self.assertTrue(ordered["plan"]["ordered"])
            self.assertEqual(ordered["plan"]["ranges"][0]["group_purpose"], "hook")

            app.start_ai(project, {"mode": "koubo_tighten"})
            deadline = time.time() + 10
            while time.time() < deadline:
                suggestion = app.ai_suggestion(project, "koubo_tighten")
                if suggestion.get("status") == "done":
                    break
                time.sleep(0.05)
            self.assertEqual(suggestion["status"], "done")
            self.assertIn("sentence_0001", suggestion["keep_segment_ids"])

    def test_auto_ai_writes_default_selection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            media = root / "input.wav"
            _write_wav(media)
            app = _make_app(root, auto_ai=True)
            state = app.import_path(str(media), "样片")
            project = app.workspace.get(state["id"])
            _wait_stage(project, {"ready"})
            selection = read_json(project.cut_dir("default") / "edl.json")
            checked = {row["id"]: row["checked"] for row in selection["rows"]}
            self.assertTrue(checked["sentence_0001"])
            self.assertFalse(checked["sentence_0002"])
            editor = app.editor_state(project)
            row2 = next(row for row in editor["rows"] if row["id"] == "sentence_0002")
            self.assertFalse(row2["checked"])
            self.assertEqual(row2["ai_keep"], False)

    def test_import_upload_streams_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = _make_app(root)

            class _NoopPipeline:
                def start(self, project):
                    return None

                def is_running(self, project):
                    return False

            app.pipeline = _NoopPipeline()
            body = b"fake-video-bytes" * 100
            state = app.import_upload("我的 视频.mp4", io.BytesIO(body), len(body))
            saved = Path(state["source"]["path"])
            self.assertTrue(saved.exists())
            self.assertEqual(saved.read_bytes(), body)
            self.assertEqual(saved.name, "我的 视频.mp4")

    def test_import_path_rejects_missing_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = _make_app(Path(tmp))
            with self.assertRaises(ValueError):
                app.import_path(str(Path(tmp) / "nope.mp4"), None)


class HttpRoutingTests(unittest.TestCase):
    """回归：中文文件名 → 项目 ID 含中文 → 浏览器会百分号编码 URL，路由必须解码。"""

    def test_cjk_project_id_resolves_via_http(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = _make_app(root)
            media = root / "中文名测试视频.wav"
            _write_wav(media)
            state = app.import_path(str(media), None)
            project = app.workspace.get(state["id"])
            _wait_stage(project, {"ready", "error"})

            server, port = bind_server(app, host="127.0.0.1", port=0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                url = f"http://127.0.0.1:{port}/api/projects/{quote(state['id'])}"
                with urllib.request.urlopen(url, timeout=5) as response:
                    payload = json.loads(response.read().decode("utf-8"))
                self.assertEqual(payload.get("id"), state["id"])
                self.assertEqual(payload.get("stage"), "ready")
            finally:
                server.shutdown()
                server.server_close()


class FeedbackConfigTests(unittest.TestCase):
    """反馈入口 URL：构造参数 > STUDIO_FEEDBACK_URL 环境变量 > 内置默认；空字符串=隐藏入口。"""

    def test_api_config_returns_configured_feedback_url(self):
        import os
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=False):
            os.environ.pop("STUDIO_FEEDBACK_URL", None)
            app = _make_app(Path(tmp))
            app.feedback_url = "https://example.test/report"
            server, port = bind_server(app, host="127.0.0.1", port=0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/config", timeout=5) as response:
                    payload = json.loads(response.read().decode("utf-8"))
                self.assertEqual(payload, {"feedback_url": "https://example.test/report"})
            finally:
                server.shutdown()
                server.server_close()

    def test_feedback_url_resolution_order(self):
        from cutpoint_lab.studio.server import DEFAULT_FEEDBACK_URL

        self.assertEqual(DEFAULT_FEEDBACK_URL, "", "公开仓库默认不得硬编码内部反馈域名")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("STUDIO_FEEDBACK_URL", None)
                os.environ.pop("FEEDBACK_URL", None)
                self.assertEqual(_make_app(root).feedback_url, "")
            with patch.dict(os.environ, {"FEEDBACK_URL": "http://localhost:8124/report"}, clear=False):
                os.environ.pop("STUDIO_FEEDBACK_URL", None)
                self.assertEqual(_make_app(root).feedback_url, "http://localhost:8124/report")
            with patch.dict(os.environ, {"STUDIO_FEEDBACK_URL": "http://localhost:8123/report"}):
                self.assertEqual(_make_app(root).feedback_url, "http://localhost:8123/report")
                app = StudioApplication(
                    Workspace(root / "ws2"),
                    prompts_dir=PROMPTS_DIR,
                    asr_runner=FakeAsrRunner(),
                    feedback_url="https://override.test/report",
                )
                self.assertEqual(app.feedback_url, "https://override.test/report")
            with patch.dict(os.environ, {"STUDIO_FEEDBACK_URL": ""}):
                self.assertEqual(_make_app(root).feedback_url, "", "空字符串应保留（隐藏入口），不得回落默认值")

    def test_diagnostics_are_structured_and_never_include_log_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            DIAGNOSTIC_LOGS.clear()
            logging.getLogger("studio.test").warning(
                "字幕正文回显：这是不能上传的原始异常 message",
                extra={"diagnostic_code": "llm_invalid_output", "http_status": 502},
            )
            payload = build_diagnostics(
                started_at=time.time(),
                env_store=EnvStore(Path(tmp) / ".env"),
                api_vault_path=Path(tmp) / "vault.env",
            )
            serialized = json.dumps(payload, ensure_ascii=False)
            self.assertNotIn("字幕正文回显", serialized)
            self.assertNotIn("message", payload["recent_errors"][-1])
            self.assertEqual(payload["recent_errors"][-1]["code"], "llm_invalid_output")
            self.assertEqual(payload["recent_errors"][-1]["http_status"], 502)

    def test_diagnostics_configured_uses_dotenv_without_returning_secret(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=False):
            for key in ("DASHSCOPE_API_KEY", "STUDIO_LLM_API_KEY", "DASHSCOPE_LLM_API_KEY"):
                os.environ.pop(key, None)
            env_path = Path(tmp) / ".env"
            env_path.write_text("DASHSCOPE_API_KEY=dotenv-secret-value\n", encoding="utf-8")
            payload = build_diagnostics(
                started_at=time.time(),
                env_store=EnvStore(env_path),
                api_vault_path=Path(tmp) / "vault.env",
            )
            self.assertTrue(payload["configuration"]["configured"]["dashscope"])
            self.assertTrue(payload["configuration"]["configured"]["llm"])
            self.assertNotIn("dotenv-secret-value", json.dumps(payload, ensure_ascii=False))

    def test_none_is_default_selection_and_empty_list_is_no_diagnostics(self):
        snapshot = {
            "schema": "paper-edit-diagnostics/v1",
            "generated_at": "2026-07-24T00:00:00Z",
            "product": {"version": "1.0"},
            "system": {"os": "Darwin"},
            "privacy": {"excluded": []},
        }
        self.assertIn("product", selected_diagnostics(snapshot, None))
        self.assertIn("system", selected_diagnostics(snapshot, ["system"]))
        self.assertNotIn("product", selected_diagnostics(snapshot, ["system"]))
        self.assertEqual(selected_diagnostics(snapshot, []), {})

    def test_diagnostics_json_remains_valid_after_field_limits(self):
        snapshot = {
            "schema": "paper-edit-diagnostics/v1",
            "generated_at": "2026-07-24T00:00:00Z",
            "product": {"version": "v" * 1000},
            "recent_errors": [{"code": "c" * 1000, "component": "m" * 1000}],
            "privacy": {"excluded": []},
        }
        encoded = diagnostics_extra_json(snapshot)
        selected = json.loads(encoded)
        self.assertLessEqual(len(selected["product"]["version"]), 160)
        self.assertLessEqual(len(selected["recent_errors"][0]["code"]), 80)
        self.assertLessEqual(len(selected["recent_errors"][0]["component"]), 80)

    def test_feedback_submit_uses_frozen_snapshot_and_filters_ticket_url(self):
        calls = []

        def transport(url, payload):
            calls.append((url, payload))
            return {
                "ok": True,
                "ticketId": "t-test",
                "ticketUrl": "javascript:alert(1)",
            }

        with tempfile.TemporaryDirectory() as tmp:
            app = StudioApplication(
                Workspace(Path(tmp) / "ws"),
                prompts_dir=PROMPTS_DIR,
                asr_runner=FakeAsrRunner(),
                selector=AiSelector(PROMPTS_DIR, client=FakeSelectorClient()),
                auto_ai=False,
                feedback_url="https://feedback.test/report",
                feedback_transport=transport,
            )
            snapshot = app.diagnostics(service_port=8765)
            with patch.object(app, "diagnostics", side_effect=AssertionError("must not recollect")):
                result = app.submit_feedback(
                    {
                        "type": "bug",
                        "title": "导出失败",
                        "body": "点击导出后报错",
                        "diagnostic_snapshot": snapshot,
                        "diagnostic_sections": None,
                    },
                    service_port=9999,
                )
            outgoing = calls[0][1]
            uploaded = json.loads(outgoing["extra"]["diagnostics"])
            self.assertEqual(uploaded["service"]["port"], 8765)
            self.assertIn("product", uploaded)
            self.assertNotIn("ticketUrl", result)
            self.assertEqual(result["ticketId"], "t-test")

    def test_feedback_submit_empty_selection_sends_no_diagnostics(self):
        calls = []

        def transport(_url, payload):
            calls.append(payload)
            return {"ok": True, "ticketId": "t-empty"}

        with tempfile.TemporaryDirectory() as tmp:
            app = StudioApplication(
                Workspace(Path(tmp) / "ws"),
                prompts_dir=PROMPTS_DIR,
                asr_runner=FakeAsrRunner(),
                selector=AiSelector(PROMPTS_DIR, client=FakeSelectorClient()),
                auto_ai=False,
                feedback_url="https://feedback.test/report",
                feedback_transport=transport,
            )
            app.submit_feedback(
                {
                    "title": "不附带诊断",
                    "diagnostic_snapshot": app.diagnostics(service_port=8765),
                    "diagnostic_sections": [],
                }
            )
            self.assertEqual(calls[0]["appVersion"], "")
            self.assertEqual(calls[0]["os"], "")
            self.assertEqual(calls[0]["logs"], "")
            self.assertEqual(json.loads(calls[0]["extra"]["diagnostics"]), {})

    def test_feedback_submit_partial_selection_only_uploads_selected_section(self):
        calls = []

        def transport(url, payload):
            calls.append((url, payload))
            return {"ok": True, "ticketId": "t-partial", "ticketUrl": "https://feedback.test/t/t-partial"}

        with tempfile.TemporaryDirectory() as tmp:
            app = StudioApplication(
                Workspace(Path(tmp) / "ws"),
                prompts_dir=PROMPTS_DIR,
                asr_runner=FakeAsrRunner(),
                selector=AiSelector(PROMPTS_DIR, client=FakeSelectorClient()),
                auto_ai=False,
                feedback_url="https://feedback.test/report",
                feedback_transport=transport,
            )
            result = app.submit_feedback(
                {
                    "title": "只传产品信息",
                    "diagnostic_snapshot": app.diagnostics(),
                    "diagnostic_sections": ["product"],
                }
            )
            self.assertEqual(calls[0][0], "https://feedback.test/api/report")
            uploaded = json.loads(calls[0][1]["extra"]["diagnostics"])
            self.assertIn("product", uploaded)
            self.assertNotIn("system", uploaded)
            self.assertEqual(result["ticketUrl"], "https://feedback.test/t/t-partial")

    def test_feedback_submit_failure_is_reported_without_network(self):
        def transport(_url, _payload):
            raise ValueError("反馈系统拒绝提交")

        with tempfile.TemporaryDirectory() as tmp:
            app = StudioApplication(
                Workspace(Path(tmp) / "ws"),
                prompts_dir=PROMPTS_DIR,
                asr_runner=FakeAsrRunner(),
                selector=AiSelector(PROMPTS_DIR, client=FakeSelectorClient()),
                auto_ai=False,
                feedback_url="https://feedback.test/report",
                feedback_transport=transport,
            )
            with self.assertRaisesRegex(ValueError, "拒绝提交"):
                app.submit_feedback(
                    {
                        "title": "提交失败",
                        "diagnostic_snapshot": app.diagnostics(),
                        "diagnostic_sections": None,
                    }
                )

    def test_feedback_routes_coexist_with_plan_intents(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = _make_app(Path(tmp))
            server, port = bind_server(app, host="127.0.0.1", port=0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/diagnostics", timeout=5) as response:
                    diagnostics = json.loads(response.read().decode("utf-8"))
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/plan-intents", timeout=5) as response:
                    plan_intents = json.loads(response.read().decode("utf-8"))
                self.assertEqual(diagnostics["schema"], "paper-edit-diagnostics/v1")
                self.assertIn("intents", plan_intents)
            finally:
                server.shutdown()
                server.server_close()

    def test_feedback_ui_uses_current_rail_and_frozen_snapshot(self):
        static_dir = Path(__file__).resolve().parents[1] / "src" / "cutpoint_lab" / "studio" / "static"
        index = (static_dir / "index.html").read_text(encoding="utf-8")
        main = (static_dir / "main.js").read_text(encoding="utf-8")
        feedback = (static_dir / "feedback.js").read_text(encoding="utf-8")
        self.assertIn('button class="rail-btn" id="feedbackLink"', index)
        self.assertIn('dialog class="feedback-dialog" id="feedbackDialog"', index)
        self.assertNotIn('class="feedback-link"', index)
        self.assertIn('import "./feedback.js";', main)
        self.assertIn("diagnostic_snapshot", feedback)
        self.assertIn("preventDefault", feedback)
        self.assertIn('"/api/diagnostics"', feedback)


class DefaultPortTests(unittest.TestCase):
    def test_default_port_is_zero_not_8765(self):
        import contextlib
        from unittest.mock import MagicMock, patch

        from cutpoint_lab.studio import server as server_module

        captured_port = []

        def spy_bind(app, *, host, port):
            captured_port.append(port)
            raise SystemExit(0)

        with patch.object(server_module, "bind_server", side_effect=spy_bind), \
             patch.object(server_module, "StudioApplication", return_value=MagicMock()), \
             patch.object(server_module, "default_asr_runner", return_value=MagicMock()), \
             patch.object(server_module, "Workspace", return_value=MagicMock()):
            with self.assertRaises(SystemExit):
                server_module.main([])
        self.assertEqual(captured_port[0], 0, "default port must be 0 (OS auto-assign), not 8765")

        buf = io.StringIO()
        with contextlib.suppress(SystemExit), contextlib.redirect_stdout(buf):
            server_module.main(["--help"])
        self.assertNotIn("8765", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
