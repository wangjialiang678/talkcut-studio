"""Wave 3.5 终审回归测试：覆盖 P0 安全清扫、P1-1..P1-11 后端/CLI 契约与高价值 P2 修复。"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from cutpoint_lab import cli
from cutpoint_lab.broll.pipeline import BrollPlanError, fetch_broll
from cutpoint_lab.contracts import SCHEMA_BROLL_PLAN, SCHEMA_HANDOFF, atomic_write_json, file_sha256, read_json, validate_contract
from cutpoint_lab.export.handoff import relocate_handoff_v1
from cutpoint_lab.models import Transcript, TranscriptSegment, TranscriptToken
from cutpoint_lab.paper_edit.state import apply_editor_rows, build_editor_state, transcript_to_payload
from cutpoint_lab.polish.orchestrator import PolishOrchestrator, load_polish_input_context
from cutpoint_lab.quality.semantic_review import (
    SemanticReviewPolicy,
    run_semantic_review,
    validate_review_response,
)
from cutpoint_lab.studio import server as server_module
from cutpoint_lab.studio.server import (
    DEFAULT_FEEDBACK_URL,
    StudioApplication,
    _normalize_qa_response,
)
from cutpoint_lab.studio.workspace import Project, Workspace

REPO_ROOT = Path(__file__).resolve().parents[1]
PROMPTS_DIR = REPO_ROOT / "prompts"


def _make_sample_mp4(dest: Path, duration_s: float = 3.0) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"color=c=#1c1b18:s=320x240:r=24:d={duration_s}",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=440:sample_rate=48000:duration={duration_s}",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "96k",
        str(dest),
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
    return dest


class _DummyAsrRunner:
    def __init__(self, transcript: dict[str, Any], *, namespace: str = "dummy-asr") -> None:
        self._transcript = transcript
        self.cache_namespace = namespace
        self.display_name = namespace
        self.calls: list[Path] = []

    def transcribe(
        self,
        media_path: Path,
        run_root: Path,
        *,
        source_video: str,
        force: bool = False,
        analysis_wav: Path | None = None,
    ) -> dict[str, Any]:
        del run_root, force, analysis_wav
        self.calls.append(Path(media_path))
        payload = json.loads(json.dumps(self._transcript))
        payload["source_video"] = source_video
        if "selected_segment_ids" not in payload:
            payload["selected_segment_ids"] = [s["id"] for s in payload.get("segments") or [] if isinstance(s, dict) and s.get("id")]
        return {
            "transcript": payload,
            "vad": {"segments": [{"start_ms": 0, "end_ms": int(payload.get("duration_ms") or 3000)}]},
            "cache": "miss",
        }


class _ScriptedLlm:
    def __init__(self, responses: list[Any]) -> None:
        self._responses = list(responses)
        self.calls = 0

    def available(self) -> bool:
        return True

    def chat_json(self, system_prompt: str, user_prompt: str) -> Any:
        del system_prompt, user_prompt
        idx = min(self.calls, len(self._responses) - 1)
        self.calls += 1
        return self._responses[idx]


class _FakeSelector:
    def __init__(self, llm: Any) -> None:
        self.client = llm

    def available(self) -> bool:
        return True


def _seed_studio_project(
    ws: Workspace,
    *,
    video_path: Path,
    segments: list[dict[str, Any]],
    duration_ms: int = 3000,
) -> Project:
    project = ws.create_project("audit-demo", source_path=video_path, imported_via="path")
    transcript = {
        "source_video": str(video_path),
        "duration_ms": duration_ms,
        "selected_segment_ids": [s["id"] for s in segments],
        "segments": segments,
    }
    atomic_write_json(project.transcript_path, transcript)
    atomic_write_json(project.vad_path, {"segments": [{"start_ms": 0, "end_ms": duration_ms}]})
    project.write_edl(
        "default",
        {
            "rows": [{"id": s["id"], "checked": True, "text": s["text"]} for s in segments],
            "order": [],
        },
    )
    project.set_stage("ready", "就绪")
    return project


def _run_cli_capture(argv: list[str]) -> tuple[int, dict[str, Any], str]:
    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
        code = cli.main(argv)
    raw = stdout_buf.getvalue().strip()
    return code, (json.loads(raw) if raw else {}), stderr_buf.getvalue()


class AuditSecurityAndContractFixesTests(unittest.TestCase):
    def test_p0_privacy_and_default_feedback_url(self) -> None:
        self.assertEqual(DEFAULT_FEEDBACK_URL, "")
        self.assertFalse((REPO_ROOT / "docs" / "vibeloop-cloud-ops.md").exists())
        self.assertFalse((REPO_ROOT / "docs" / "meetings").exists())

        with tempfile.TemporaryDirectory() as tmp:
            ws = Workspace(Path(tmp) / "ws")
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("STUDIO_FEEDBACK_URL", None)
                os.environ.pop("FEEDBACK_URL", None)
                app = StudioApplication(ws, prompts_dir=PROMPTS_DIR, asr_runner=_DummyAsrRunner({"segments": []}), auto_ai=False)
                self.assertEqual(app.feedback_url, "")
            with patch.dict(os.environ, {"FEEDBACK_URL": "https://feedback.example.com/report"}, clear=False):
                os.environ.pop("STUDIO_FEEDBACK_URL", None)
                app2 = StudioApplication(ws, prompts_dir=PROMPTS_DIR, asr_runner=_DummyAsrRunner({"segments": []}), auto_ai=False)
                self.assertEqual(app2.feedback_url, "https://feedback.example.com/report")

        # 核验仓库正文路径零 /Users/michael 遗留
        for target in ("docs", "src", "skills", "scripts", "README.md", "AGENTS.md"):
            p = REPO_ROOT / target
            paths = [p] if p.is_file() else [f for f in p.rglob("*") if f.is_file()]
            for f in paths:
                try:
                    text = f.read_text(encoding="utf-8")
                except UnicodeDecodeError:
                    continue
                self.assertNotIn("/Users/michael", text, msg=f"发现未脱敏本机路径: {f}")

    def test_p1_1_semantic_review_atomic_lock_token_range_and_sequential_token_restores(self) -> None:
        segments = [
            {
                "id": "s1",
                "speaker_id": "0",
                "start_ms": 0,
                "end_ms": 1000,
                "text": "前提条件不能省略",
                "tokens": [
                    {"text": "前提", "start_ms": 0, "end_ms": 200},
                    {"text": "条件", "start_ms": 200, "end_ms": 400},
                    {"text": "不能", "start_ms": 400, "end_ms": 700},
                    {"text": "省略", "start_ms": 700, "end_ms": 1000},
                ],
            },
            {
                "id": "s2",
                "speaker_id": "1",
                "start_ms": 1100,
                "end_ms": 2200,
                "text": "我们一定不要跳过人工审核环节",
                "tokens": [
                    {"text": "我们", "start_ms": 1100, "end_ms": 1300},
                    {"text": "一定", "start_ms": 1300, "end_ms": 1500},
                    {"text": "不要", "start_ms": 1500, "end_ms": 1700},
                    {"text": "跳过", "start_ms": 1700, "end_ms": 1900},
                    {"text": "人工审核", "start_ms": 1900, "end_ms": 2200},
                ],
            },
            {
                "id": "s3",
                "speaker_id": "0",
                "start_ms": 2300,
                "end_ms": 3000,
                "text": "否则线上会有风险",
                "tokens": [
                    {"text": "否则", "start_ms": 2300, "end_ms": 2600},
                    {"text": "有风险", "start_ms": 2600, "end_ms": 3000},
                ],
            },
        ]
        llm = _ScriptedLlm(
            [
                {
                    "verdict": "repair",
                    "issues": [
                        {
                            "kind": "negation",
                            "original_meaning": "不要跳过审核",
                            "edited_meaning": "删除了不要与跳过",
                            "evidence_segment_ids": ["s2"],
                            "restore_segment_ids": [],
                            "restore_token_cuts": [{"segment_id": "s2", "cut_index": 0}],
                        },
                        {
                            "kind": "scope",
                            "original_meaning": "不要跳过审核",
                            "edited_meaning": "删除了跳过",
                            "evidence_segment_ids": ["s2"],
                            "restore_segment_ids": [],
                            "restore_token_cuts": [{"segment_id": "s2", "cut_index": 1}],
                        },
                        {
                            "kind": "condition",
                            "original_meaning": "前提条件",
                            "edited_meaning": "删掉了前提句 s1",
                            "evidence_segment_ids": ["s1", "s2"],
                            "restore_segment_ids": ["s1"],
                            "restore_token_cuts": [],
                        },
                        {
                            "kind": "causation",
                            "original_meaning": "否则有风险",
                            "edited_meaning": "删掉了后果句 s3",
                            "evidence_segment_ids": ["s2", "s3"],
                            "restore_segment_ids": ["s3"],
                            "restore_token_cuts": [],
                        },
                    ],
                }
            ]
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dummy_vid = root / "in.mp4"
            dummy_vid.write_bytes(b"fake")
            ws = Workspace(root / "ws")
            app = StudioApplication(
                ws,
                prompts_dir=PROMPTS_DIR,
                asr_runner=_DummyAsrRunner({"segments": segments, "duration_ms": 3000}),
                selector=_FakeSelector(llm),
                auto_ai=False,
            )
            project = _seed_studio_project(ws, video_path=dummy_vid, segments=segments)
            edl = project.read_edl("default")
            edl["rows"][0]["checked"] = False
            edl["rows"][1]["cuts"] = [
                {"start_token": 1, "end_token": 1},
                {"start_token": 2, "end_token": 2},
            ]
            edl["rows"][2]["checked"] = False
            edl["order"] = ["s2"]
            project.write_edl("default", edl)

            review = app.start_semantic_review(project, {"sync": True}, cut="default")
            self.assertEqual(review["status"], "done")
            item0 = review["items"][0]
            item1 = review["items"][1]
            # token_range 必须同时包含 segment_id、cut_index、start、end
            self.assertEqual(item0["token_range"], {"segment_id": "s2", "cut_index": 0, "start": 1, "end": 1})
            self.assertEqual(item1["token_range"], {"segment_id": "s2", "cut_index": 1, "start": 2, "end": 2})

            # 并发触发 4 条 dispose/restore，验证锁内原子读改写不丢状态、不位移错删
            results: dict[str, dict[str, Any]] = {}
            errors: list[Exception] = []

            def _worker(iid: str, act: str) -> None:
                try:
                    results[iid] = app.resolve_semantic_item(project, iid, {"action": act}, cut="default")
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)

            threads = [
                threading.Thread(target=_worker, args=("sr_01", "restore")),
                threading.Thread(target=_worker, args=("sr_02", "restore")),
                threading.Thread(target=_worker, args=("sr_03", "restore")),
                threading.Thread(target=_worker, args=("sr_04", "dismiss")),
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)
            self.assertEqual(errors, [])

            final_report = app.get_semantic_review(project, cut="default")
            statuses = {it["id"]: it["status"] for it in final_report["items"]}
            self.assertEqual(
                statuses,
                {"sr_01": "restored", "sr_02": "restored", "sr_03": "restored", "sr_04": "dismissed"},
            )
            # 响应必须返回最新 UI rows（含 tokens / speaker_id）、order 与 report
            r3 = results["sr_03"]
            self.assertIn("order", r3)
            self.assertIn("s1", r3["order"])
            self.assertTrue(all("tokens" in row and "speaker_id" in row for row in r3["rows"]))
            # s2 的两处词裁切都被精准恢复
            edl_after = project.read_edl("default")
            s2_row = next(r for r in edl_after["rows"] if r["id"] == "s2")
            self.assertEqual(s2_row.get("cuts") or [], [])

    def test_p1_2_retake_align_word_level_and_order_pruning(self) -> None:
        # 场景 A：同一条 segment_id 内包含两遍重念，有脚本择优必须走词级 trim 而不取消整句
        shared_segments = [
            {
                "id": "s1",
                "speaker_id": "0",
                "start_ms": 0,
                "end_ms": 3000,
                "text": "今天我们聊核心 今天我们聊核心架构设计",
                "tokens": [
                    {"text": "今天", "start_ms": 0, "end_ms": 250},
                    {"text": "我们", "start_ms": 250, "end_ms": 500},
                    {"text": "聊", "start_ms": 500, "end_ms": 700},
                    {"text": "核心", "start_ms": 700, "end_ms": 1000},
                    {"text": "今天", "start_ms": 1400, "end_ms": 1700},
                    {"text": "我们", "start_ms": 1700, "end_ms": 2000},
                    {"text": "聊", "start_ms": 2000, "end_ms": 2200},
                    {"text": "核心", "start_ms": 2200, "end_ms": 2500},
                    {"text": "架构设计", "start_ms": 2500, "end_ms": 3000},
                ],
            }
        ]
        # 场景 B：无脚本两句重读 + 已有非空 order
        two_seg = [
            {
                "id": "s1",
                "speaker_id": "0",
                "start_ms": 0,
                "end_ms": 1000,
                "text": "今天我们聊核心架构设计",
                "tokens": [{"text": "今天我们聊核心架构设计", "start_ms": 0, "end_ms": 1000}],
            },
            {
                "id": "s2",
                "speaker_id": "0",
                "start_ms": 1200,
                "end_ms": 2300,
                "text": "今天我们聊核心架构设计。",
                "tokens": [{"text": "今天我们聊核心架构设计。", "start_ms": 1200, "end_ms": 2300}],
            },
            {
                "id": "s3",
                "speaker_id": "0",
                "start_ms": 2400,
                "end_ms": 3200,
                "text": "这是后续结论句。",
                "tokens": [{"text": "这是后续结论句。", "start_ms": 2400, "end_ms": 3200}],
            },
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vid = root / "in.mp4"
            vid.write_bytes(b"fake")
            ws = Workspace(root / "ws")
            app = StudioApplication(
                ws,
                prompts_dir=PROMPTS_DIR,
                asr_runner=_DummyAsrRunner({"segments": shared_segments, "duration_ms": 3000}),
                auto_ai=False,
            )
            p_shared = _seed_studio_project(ws, video_path=vid, segments=shared_segments)
            res_a = app.run_retake_align(
                p_shared,
                {"script": "今天我们聊核心架构设计", "apply": True},
                cut="default",
            )
            self.assertTrue(res_a["applied"])
            s1_row = next(r for r in res_a["rows"] if r["id"] == "s1")
            self.assertTrue(s1_row["checked"], "共享 segment_id 的胜出原话绝不能被整句取消")
            self.assertIsInstance(s1_row.get("trim"), dict)
            self.assertGreater(s1_row["trim"]["start_token"], 0)
            self.assertEqual(res_a["order"], ["s1"])
            # clusters 中 dropped_segment_ids 不得包含胜出句 s1
            if res_a["clusters"]:
                self.assertNotIn("s1", res_a["clusters"][0]["dropped_segment_ids"])

            # 场景 B：验证无脚本模式同步清理 order，防止落选句在 save_plan 时复活
            p_two = _seed_studio_project(ws, video_path=vid, segments=two_seg)
            edl_b = p_two.read_edl("default")
            edl_b["order"] = ["s1", "s2", "s3"]
            p_two.write_edl("default", edl_b)

            res_b = app.run_retake_align(p_two, {"script": None, "apply": True}, cut="default")
            self.assertEqual(res_b["order"], ["s2", "s3"])
            saved_b = p_two.read_edl("default")
            self.assertEqual(saved_b["order"], ["s2", "s3"])
            s1_saved = next(r for r in saved_b["rows"] if r["id"] == "s1")
            self.assertFalse(s1_saved["checked"])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要本机 ffmpeg/ffprobe")
    def test_p1_3_cross_cut_export_and_qa_isolation(self) -> None:
        segments = [
            {
                "id": "s1",
                "speaker_id": "0",
                "start_ms": 0,
                "end_ms": 2500,
                "text": "跨Cut导出与回检隔离测试。",
                "tokens": [{"text": "跨Cut导出与回检隔离测试。", "start_ms": 100, "end_ms": 2400}],
            }
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vid = _make_sample_mp4(root / "src.mp4", duration_s=2.6)
            ws = Workspace(root / "ws")
            app = StudioApplication(
                ws,
                prompts_dir=PROMPTS_DIR,
                asr_runner=_DummyAsrRunner({"segments": segments, "duration_ms": 2600}),
                auto_ai=False,
            )
            project = _seed_studio_project(ws, video_path=vid, segments=segments, duration_ms=2600)
            project.create_cut("clip-b", "子剪辑B", project.read_edl("default"))

            exp_start = app.start_export(project, {"strategy": "token_padding", "run_qa": False}, cut="default")
            self.assertEqual(exp_start["cut"], "default")
            for _ in range(120):
                detail_default = app.project_detail(project, cut="default")
                if (detail_default.get("export") or {}).get("status") in {"done", "error"}:
                    break
                time.sleep(0.05)

            detail_default = app.project_detail(project, cut="default")
            detail_b = app.project_detail(project, cut="clip-b")
            self.assertEqual(detail_default["export"]["status"], "done")
            self.assertIsNone(detail_b["export"], "未导出的 Cut B 不得串读 Cut A 的导出状态")
            self.assertIn("default", detail_b["exports_by_cut"])
            self.assertNotIn("clip-b", detail_b["exports_by_cut"])
            self.assertIsNone(app.editor_state(project, cut="clip-b")["project"]["export"])

            # Cut B 未导出时，Studio QA 与 CLI pe qa 都必须报错，绝不兜底错读 default 的成片
            with self.assertRaisesRegex(ValueError, "clip-b"):
                app.run_qa(project, {"mode": "fast"}, cut="clip-b")

            code, data, _ = _run_cli_capture(
                ["qa", project.id, "--cut", "clip-b", "--workspace", str(ws.root), "--json"]
            )
            self.assertNotEqual(code, 0)
            self.assertFalse(data["ok"])
            self.assertIn("clip-b", data["results"][0]["error"])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要本机 ffmpeg/ffprobe")
    def test_p1_4_edl_rebuilds_when_retranscribe_changes_transcript_fingerprint(self) -> None:
        seg_v1 = [
            {
                "id": "s1",
                "speaker_id": "0",
                "start_ms": 0,
                "end_ms": 2000,
                "text": "旧引擎分句一二三四",
                "tokens": [
                    {"text": "旧引擎", "start_ms": 0, "end_ms": 500},
                    {"text": "分句", "start_ms": 500, "end_ms": 1000},
                    {"text": "一二", "start_ms": 1000, "end_ms": 1500},
                    {"text": "三四", "start_ms": 1500, "end_ms": 2000},
                ],
            }
        ]
        seg_v2 = [
            {
                "id": "s1",
                "speaker_id": "0",
                "start_ms": 0,
                "end_ms": 1100,
                "text": "新引擎第一句",
                "tokens": [
                    {"text": "新引擎", "start_ms": 0, "end_ms": 500},
                    {"text": "第一句", "start_ms": 500, "end_ms": 1100},
                ],
            },
            {
                "id": "s2",
                "speaker_id": "0",
                "start_ms": 1200,
                "end_ms": 2400,
                "text": "新引擎第二句",
                "tokens": [
                    {"text": "新引擎", "start_ms": 1200, "end_ms": 1800},
                    {"text": "第二句", "start_ms": 1800, "end_ms": 2400},
                ],
            },
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vid = _make_sample_mp4(root / "retrans.mp4", duration_s=2.5)
            ws = Workspace(root / "ws")
            runner_v1 = _DummyAsrRunner({"segments": seg_v1, "duration_ms": 2500}, namespace="cloud-v1")
            runner_v2 = _DummyAsrRunner({"segments": seg_v2, "duration_ms": 2500}, namespace="local-v2")
            app = StudioApplication(ws, prompts_dir=PROMPTS_DIR, asr_runner=runner_v1, auto_ai=False)
            project = _seed_studio_project(ws, video_path=vid, segments=seg_v1, duration_ms=2500)
            old_sha = file_sha256(project.transcript_path)

            # 通过 Studio save_plan 保存旧 EDL（绑定转写指纹），带旧文本、旧词级索引与 clip_plan
            app.save_plan(
                project,
                {
                    "strategy": "token_padding",
                    "rows": [
                        {
                            "id": "s1",
                            "checked": True,
                            "text": "人工修改过的旧字幕",
                            "cuts": [{"start_token": 2, "end_token": 3}],
                        }
                    ],
                    "order": ["s1"],
                },
                cut="default",
            )
            old_edl = project.read_edl("default")
            self.assertEqual(old_edl["transcript_sha256"], old_sha)

            with patch.object(server_module, "default_asr_runner", return_value=runner_v2):
                app.retranscribe(project, {"asr_mode": "local", "local_engine": "sherpa-paraformer"})
                for _ in range(120):
                    st = app.project_detail(project)
                    if not st["pipeline_running"] and st["stage"] in {"ready", "error"}:
                        break
                    time.sleep(0.05)
                self.assertEqual(st["stage"], "ready")

            new_sha = file_sha256(project.transcript_path)
            self.assertNotEqual(old_sha, new_sha)
            editor = app.editor_state(project, cut="default")
            self.assertEqual(len(editor["rows"]), 2)
            self.assertEqual(editor["rows"][0]["text"], "新引擎第一句")
            self.assertNotIn("cuts", editor["rows"][0])
            self.assertEqual(editor["order"], [])
            self.assertIsNone(editor["plan"])
            self.assertEqual(project.read_edl("default")["transcript_sha256"], new_sha)

            # 额外防线：若磁盘上的 transcript.json 被直接替换导致指纹失配，editor_state 也自动重建
            seg_v3 = [
                {
                    "id": "s1",
                    "speaker_id": "0",
                    "start_ms": 0,
                    "end_ms": 1500,
                    "text": "第三版离线替换字幕",
                    "tokens": [{"text": "第三版离线替换字幕", "start_ms": 0, "end_ms": 1500}],
                }
            ]
            atomic_write_json(
                project.transcript_path,
                {
                    "source_video": str(vid),
                    "duration_ms": 2500,
                    "selected_segment_ids": ["s1"],
                    "segments": seg_v3,
                },
            )
            ed_v3 = app.editor_state(project, cut="default")
            self.assertEqual(len(ed_v3["rows"]), 1)
            self.assertEqual(ed_v3["rows"][0]["text"], "第三版离线替换字幕")
            self.assertTrue(ed_v3["edl_reset"])
            self.assertEqual(project.read_edl("default")["transcript_sha256"], file_sha256(project.transcript_path))

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要本机 ffmpeg/ffprobe")
    def test_p1_5_polish_handoff_resume_preserves_copy_sheet_and_broll(self) -> None:
        segments = [
            {
                "id": "s1",
                "speaker_id": "0",
                "start_ms": 0,
                "end_ms": 2000,
                "text": "包装续跑防覆写测试。",
                "tokens": [{"text": "包装续跑防覆写测试。", "start_ms": 0, "end_ms": 2000}],
            }
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vid = _make_sample_mp4(root / "pol.mp4", duration_s=2.0)
            ws = Workspace(root / "ws")
            app = StudioApplication(
                ws,
                prompts_dir=PROMPTS_DIR,
                asr_runner=_DummyAsrRunner({"segments": segments, "duration_ms": 2000}),
                auto_ai=False,
            )
            project = _seed_studio_project(ws, video_path=vid, segments=segments, duration_ms=2000)
            # 先产出合法 handoff.json
            cli.run_export(project, strategy="token_padding", qa_mode="none")

            first = app.start_polish_handoff(
                project,
                {"aspect": "9:16", "brand_id": "default", "framing": "center", "stop_at": "copy_gate"},
                cut="default",
            )
            self.assertTrue(first["ok"])
            sheet_path = Path(first["copy_sheet_path"])
            custom_sheet_text = sheet_path.read_text(encoding="utf-8") + "\n<!-- LOCKED_CUSTOM_EDIT -->\n"
            sheet_path.write_text(custom_sheet_text, encoding="utf-8")

            broll_path = project.cut_dir("default") / "broll_plan.json"
            broll_marker = {"schema_version": SCHEMA_BROLL_PLAN, "status": "locked", "custom_marker": "KEEP_ME", "slots": []}
            atomic_write_json(broll_path, broll_marker)

            # 续跑：不传 force_init，不得覆写已编辑文案表和已有空镜计划
            resumed = app.start_polish_handoff(
                project,
                {
                    "aspect": "9:16",
                    "brand_id": "default",
                    "framing": "center",
                    "with_broll": True,
                    "stop_at": "copy_gate",
                },
                cut="default",
            )
            self.assertTrue(resumed["ok"])
            self.assertTrue(resumed["resumed"])
            self.assertIn("LOCKED_CUSTOM_EDIT", sheet_path.read_text(encoding="utf-8"))
            self.assertEqual(read_json(broll_path).get("custom_marker"), "KEEP_ME")

            # 显式传 force_init=True 才允许重新初始化文案表
            forced = app.start_polish_handoff(
                project,
                {
                    "aspect": "9:16",
                    "brand_id": "default",
                    "framing": "center",
                    "force_init": True,
                    "stop_at": "copy_gate",
                },
                cut="default",
            )
            self.assertTrue(forced["ok"])
            self.assertFalse(forced["resumed"])
            self.assertNotIn("LOCKED_CUSTOM_EDIT", sheet_path.read_text(encoding="utf-8"))

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要本机 ffmpeg/ffprobe")
    def test_p1_7_export_qa_mode_and_project_bound_asr_runner(self) -> None:
        segments = [
            {
                "id": "s1",
                "speaker_id": "0",
                "start_ms": 0,
                "end_ms": 2000,
                "text": "项目级本地ASR绑定测试。",
                "tokens": [{"text": "项目级本地ASR绑定测试。", "start_ms": 0, "end_ms": 2000}],
            }
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vid = _make_sample_mp4(root / "qa.mp4", duration_s=2.0)
            ws = Workspace(root / "ws")
            default_runner = _DummyAsrRunner({"segments": segments, "duration_ms": 2000}, namespace="default-cloud")
            override_runner = _DummyAsrRunner({"segments": segments, "duration_ms": 2000}, namespace="project-local")
            app = StudioApplication(ws, prompts_dir=PROMPTS_DIR, asr_runner=default_runner, auto_ai=False)
            project = _seed_studio_project(ws, video_path=vid, segments=segments, duration_ms=2000)

            # 注册项目级 ASR 覆盖
            from cutpoint_lab.asr_cache import CachingAsrRunner

            app._asr_dispatcher.set_project_override(
                project.id,
                CachingAsrRunner(override_runner, app.transcript_cache_dir),
                {"mode": "local", "engine": "sherpa-paraformer"},
            )

            # 1. 验证 start_export 支持显式 qa_mode="full" 并兼容 run_qa=False 优先关闭
            exp_off = app.start_export(
                project,
                {"strategy": "token_padding", "run_qa": False, "qa_mode": "full"},
                cut="default",
            )
            self.assertEqual(exp_off["qa_mode"], "none")
            for _ in range(120):
                if (app.project_detail(project, cut="default").get("export") or {}).get("status") in {"done", "error"}:
                    break
                time.sleep(0.05)

            # 2. 验证 /export 显式传 qa_mode="full" 与 /qa/run 均绑定当前 project.id 的覆盖 ASR runner
            def _fake_run_export_qa(video_path, *, handoff, mode, asr_runner, window_ms=1500, max_seams=60, work_dir=None):
                del video_path, handoff, window_ms, max_seams, work_dir
                self.assertEqual(mode, "full")
                self.assertIsNotNone(asr_runner)
                # 模拟从随机临时目录调用 transcribe，验证仍命中 override_runner 而非 default_runner
                with tempfile.TemporaryDirectory(prefix="talkcut-qa-random-") as qa_tmp:
                    asr_runner.transcribe(vid, Path(qa_tmp) / "seam_0", source_video=str(vid))
                return {
                    "status": "pass",
                    "mode": "full",
                    "checked_at": "2026-11-30T00:00:00+08:00",
                    "decode": {"decode_ok": True, "corrupt_frames": 0},
                    "technical": {"measured_lufs": -16.1, "measured_true_peak_dbtp": -3.2, "loudness_ok": True, "av_sync_ok": True},
                    "seam_asr": {"windows_checked": 1, "defects": []},
                    "warnings": [],
                }

            with patch.object(server_module, "run_export_qa", side_effect=_fake_run_export_qa):
                exp_full = app.start_export(
                    project,
                    {"strategy": "token_padding", "run_qa": True, "qa_mode": "full"},
                    cut="default",
                )
                self.assertEqual(exp_full["qa_mode"], "full")
                for _ in range(120):
                    if (app.project_detail(project, cut="default").get("export") or {}).get("job_id") == exp_full["job_id"] and (
                        app.project_detail(project, cut="default").get("export") or {}
                    ).get("status") in {"done", "error"}:
                        break
                    time.sleep(0.05)
                self.assertEqual(app.project_detail(project, cut="default")["export"]["status"], "done")
                qa_res = app.run_qa(project, {"mode": "full"}, cut="default")
            self.assertTrue(qa_res["ok"])
            self.assertEqual(len(override_runner.calls), 2, "导出全检与手动深检都必须命中当前 project.id 的覆盖 ASR runner")
            self.assertEqual(len(default_runner.calls), 0, "不得绕过项目覆盖落回默认 ASR runner")
            # 同时验证 P2-1 响度指标未被丢弃
            self.assertAlmostEqual(qa_res["measured_lufs"], -16.1, places=1)
            self.assertAlmostEqual(qa_res["measured_true_peak_dbtp"], -3.2, places=1)

    def test_p1_8_semantic_review_non_string_fields_raise_value_error_not_type_error(self) -> None:
        payload = {
            "source": [{"id": "s1", "text": "原句一"}, {"id": "s2", "text": "原句二"}],
            "restorable_ids": ["s1"],
            "restorable_token_cuts": {},
        }
        cleaned1, errs1 = validate_review_response({"verdict": [], "issues": []}, payload)
        self.assertIsNone(cleaned1)
        self.assertTrue(any("verdict" in e for e in errs1))

        cleaned2, errs2 = validate_review_response(
            {
                "verdict": "repair",
                "issues": [
                    {
                        "kind": {"bad": 1},
                        "evidence_segment_ids": ["s1"],
                        "original_meaning": "a",
                        "edited_meaning": "b",
                        "restore_segment_ids": ["s1"],
                    }
                ],
            },
            payload,
        )
        self.assertIsNone(cleaned2)
        self.assertTrue(any("kind" in e for e in errs2))

        transcript = Transcript(
            source_video="demo.mp4",
            duration_ms=2000,
            selected_segment_ids=["s2"],
            segments=[
                TranscriptSegment(id="s1", start_ms=0, end_ms=1000, text="不要跳过检查"),
                TranscriptSegment(id="s2", start_ms=1000, end_ms=2000, text="直接上线"),
            ],
        )
        selection = {"rows": [{"id": "s1", "checked": False}, {"id": "s2", "checked": True}]}
        # 第一次返回不可哈希类型触发重试，第二次返回合法结果成功通过
        llm_retry = _ScriptedLlm([{"verdict": [], "issues": []}, {"verdict": "pass", "issues": []}])
        res = run_semantic_review(
            transcript,
            selection,
            chat_json_fn=llm_retry.chat_json,
            assemble_prompt_fn=lambda: "sys",
            policy=SemanticReviewPolicy(format_retries=1),
        )
        self.assertEqual(res["verdict"], "pass")
        self.assertEqual(llm_retry.calls, 2)

        # 全部重试均为非字符串类型时必须抛 ValueError（绝不抛 TypeError）
        llm_always_bad = _ScriptedLlm([{"verdict": "repair", "issues": [{"kind": []}]}])
        with self.assertRaises(ValueError):
            run_semantic_review(
                transcript,
                selection,
                chat_json_fn=llm_always_bad.chat_json,
                assemble_prompt_fn=lambda: "sys",
                policy=SemanticReviewPolicy(format_retries=1),
            )

    def test_p1_9_broll_fetch_relative_path_missing_slot_id_and_nonzero_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan_dir = root / "cut_dir"
            other_cwd = root / "other_cwd"
            other_cwd.mkdir(parents=True)
            plan_dir.mkdir(parents=True)

            # 1. 缺 slot_id 必须抛 BrollPlanError，绝不抛 KeyError
            bad_plan = plan_dir / "bad_broll.json"
            atomic_write_json(
                bad_plan,
                {
                    "schema_version": SCHEMA_BROLL_PLAN,
                    "project_id": "p1",
                    "cut_name": "default",
                    "status": "locked",
                    "slots": [{"enabled": True, "source_kind": "local", "start_ms": 0, "end_ms": 1000, "mode": "cover"}],
                },
            )
            with self.assertRaises(BrollPlanError):
                fetch_broll(bad_plan, library_dir=root / "lib")

            # 2. 首次 fetch 写回相对路径后，切换 CWD 重跑依然基于 plan_path.parent 成功解析
            asset_file = root / "clip.mp4"
            asset_file.write_bytes(b"fake-mp4-data")
            good_plan = plan_dir / "broll_plan.json"
            atomic_write_json(
                good_plan,
                {
                    "schema_version": SCHEMA_BROLL_PLAN,
                    "project_id": "p1",
                    "cut_name": "default",
                    "status": "locked",
                    "canvas": {"width": 1080, "height": 1920, "fps": 30.0, "duration_ms": 5000},
                    "slots": [
                        {
                            "slot_id": "slot_01",
                            "enabled": True,
                            "source_kind": "local",
                            "start_ms": 500,
                            "end_ms": 2000,
                            "mode": "cover",
                            "mute_audio": True,
                            "selected": {"local_path": str(asset_file)},
                        }
                    ],
                },
            )
            res1 = fetch_broll(good_plan, library_dir=root / "lib", write_sfx=False)
            self.assertTrue(res1["ok"])
            self.assertEqual(res1["failed"], [])
            written_rel = read_json(good_plan)["slots"][0]["local_path"]
            self.assertTrue(written_rel.startswith("broll_assets/"))

            orig_cwd = os.getcwd()
            try:
                os.chdir(other_cwd)
                res2 = fetch_broll(good_plan, library_dir=root / "lib", write_sfx=False)
            finally:
                os.chdir(orig_cwd)
            self.assertTrue(res2["ok"], f"跨 CWD 重跑失败: {res2['failed']}")
            self.assertEqual(res2["failed"], [])

            # 3. 局部素材缺失时 CLI 必须设置 result["error"] 并返回非零退出码
            miss_plan = plan_dir / "miss_broll.json"
            atomic_write_json(
                miss_plan,
                {
                    "schema_version": SCHEMA_BROLL_PLAN,
                    "project_id": "p1",
                    "cut_name": "default",
                    "status": "locked",
                    "canvas": {"width": 1080, "height": 1920, "fps": 30.0, "duration_ms": 5000},
                    "slots": [
                        {
                            "slot_id": "slot_missing",
                            "enabled": True,
                            "source_kind": "local",
                            "start_ms": 500,
                            "end_ms": 2000,
                            "mode": "cover",
                            "mute_audio": True,
                            "selected": {"local_path": "broll_assets/not_exist.mp4"},
                        }
                    ],
                },
            )
            code, data, _ = _run_cli_capture(
                ["broll", "fetch", str(miss_plan), "--library-dir", str(root / "lib"), "--no-sfx", "--json"]
            )
            self.assertNotEqual(code, 0)
            self.assertFalse(data["ok"])
            self.assertIn("slot_missing", data["results"][0]["error"])

    def test_p1_10_pe_run_qa_full_passes_asr_runner_and_loudness_params(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vid = root / "input.mp4"
            vid.write_bytes(b"fake")
            ws_dir = root / "ws"
            fake_asr = _DummyAsrRunner({"segments": [], "duration_ms": 1000})
            captured: dict[str, Any] = {}

            def _fake_run_export(project, **kwargs):
                del project
                captured.update(kwargs)
                return {"outputs": {"video": "v.mp4"}, "warnings": []}

            with (
                patch.object(cli, "_cached_asr_runner", return_value=fake_asr),
                patch.object(cli, "_selector", return_value=_FakeSelector(None)),
                patch.object(cli, "ingest_media", return_value={"outputs": {}, "warnings": []}),
                patch.object(cli, "run_select", return_value={"outputs": {}, "warnings": []}),
                patch.object(cli, "run_export", side_effect=_fake_run_export),
            ):
                code, data, _ = _run_cli_capture(
                    [
                        "run",
                        str(vid),
                        "--qa",
                        "full",
                        "--normalize",
                        "--target-lufs",
                        "-14.0",
                        "--true-peak",
                        "-1.5",
                        "--workspace",
                        str(ws_dir),
                        "--json",
                    ]
                )
            self.assertEqual(code, 0, msg=str(data))
            self.assertIs(captured["qa_asr_runner"], fake_asr)
            self.assertAlmostEqual(captured["target_lufs"], -14.0, places=2)
            self.assertAlmostEqual(captured["true_peak"], -1.5, places=2)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要本机 ffmpeg/ffprobe")
    def test_p1_11_export_out_rewrites_handoff_rel_paths_and_polish_loads_versioned_handoff(self) -> None:
        segments = [
            {
                "id": "s1",
                "speaker_id": "0",
                "start_ms": 0,
                "end_ms": 2000,
                "text": "导出目录重定向测试。",
                "tokens": [{"text": "导出目录重定向测试。", "start_ms": 100, "end_ms": 1900}],
            }
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vid = _make_sample_mp4(root / "src.mp4", duration_s=2.2)
            ws = Workspace(root / "ws")
            project = _seed_studio_project(ws, video_path=vid, segments=segments, duration_ms=2200)
            out_dir = root / "delivery"

            exp = cli.run_export(project, strategy="token_padding", out_dir=out_dir, qa_mode="none")
            copied_handoff = Path(exp["outputs"]["copied_handoff"])
            copied_video = Path(exp["outputs"]["copied_video"])
            copied_srt = Path(exp["outputs"]["copied_srt"])
            self.assertTrue(copied_handoff.is_file())
            self.assertTrue(re.match(r"^handoff-.*\.json$", copied_handoff.name))

            doc = read_json(copied_handoff)
            self.assertEqual(validate_contract(doc, SCHEMA_HANDOFF), [])
            self.assertEqual(doc["edited"]["video_rel_path"], copied_video.name)
            self.assertEqual(doc["edited"]["srt_rel_path"], copied_srt.name)
            self.assertEqual(doc["edited"]["sha256"], file_sha256(copied_video))

            # 下游 PolishOrchestrator 支持直接读取版本化 handoff-*.json 以及所在目录
            ctx_file, _ = load_polish_input_context(copied_handoff)
            self.assertEqual(ctx_file.mode, "from_handoff")
            self.assertEqual(ctx_file.video_path, copied_video.resolve())
            self.assertEqual(ctx_file.srt_path, copied_srt.resolve())

            ctx_dir, _ = load_polish_input_context(out_dir)
            self.assertEqual(ctx_dir.mode, "from_handoff")
            self.assertEqual(ctx_dir.video_path, copied_video.resolve())

            # 单独校验 relocate_handoff_v1 的契约与指纹一致性
            relocated = relocate_handoff_v1(doc, target_dir=out_dir, video_path=copied_video, srt_path=copied_srt)
            self.assertEqual(validate_contract(relocated, SCHEMA_HANDOFF), [])

    def test_p2_qa_loudness_speaker_id_and_cli_edge_cases(self) -> None:
        # 1. _normalize_qa_response 优先读取 technical.measured_lufs / measured_true_peak_dbtp 并兼容 loudness.*
        norm_new = _normalize_qa_response(
            {
                "status": "pass",
                "technical": {"measured_lufs": -15.8, "measured_true_peak_dbtp": -2.9},
            }
        )
        self.assertEqual(norm_new["measured_lufs"], -15.8)
        self.assertEqual(norm_new["measured_true_peak_dbtp"], -2.9)
        self.assertIsNone(norm_new["decode_ok"])

        norm_legacy = _normalize_qa_response(
            {
                "status": "pass",
                "decode": {"decode_ok": True},
                "technical": {"loudness": {"integrated_lufs": -16.2, "true_peak_dbtp": -3.1}},
            }
        )
        self.assertEqual(norm_legacy["measured_lufs"], -16.2)
        self.assertEqual(norm_legacy["measured_true_peak_dbtp"], -3.1)
        self.assertTrue(norm_legacy["decode_ok"])

        # 2. speaker_id 在 paper_edit/state.py（含拆分句内裁切）全链路保留并规范化
        tr = Transcript(
            source_video="demo.mp4",
            duration_ms=2000,
            selected_segment_ids=["s1", "s2"],
            segments=[
                TranscriptSegment(
                    id="s1",
                    start_ms=0,
                    end_ms=1000,
                    text="你好世界朋友",
                    speaker_id="1",
                    tokens=[
                        TranscriptToken(text="你好", start_ms=0, end_ms=300),
                        TranscriptToken(text="世界", start_ms=300, end_ms=600),
                        TranscriptToken(text="朋友", start_ms=600, end_ms=1000),
                    ],
                ),
                TranscriptSegment(
                    id="s2",
                    start_ms=1100,
                    end_ms=2000,
                    text="第二位发言",
                    speaker_id="spk_2",
                    tokens=[TranscriptToken(text="第二位发言", start_ms=1100, end_ms=2000)],
                ),
            ],
        )
        ed_state = build_editor_state(tr)
        self.assertEqual([r["speaker_id"] for r in ed_state["rows"]], ["spk_1", "spk_2"])
        edited = apply_editor_rows(
            tr,
            [
                {"id": "s1", "checked": True, "cuts": [{"start_token": 1, "end_token": 1}]},
                {"id": "s2", "checked": True},
            ],
        )
        # 句内裁切拆成 s1 与 s1#2，均保留原 speaker_id
        self.assertEqual([s.speaker_id for s in edited.segments], ["1", "1", "spk_2"])
        tp = transcript_to_payload(edited)
        self.assertEqual([s["speaker_id"] for s in tp["segments"]], ["1", "1", "spk_2"])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 3. polish nle --camera-plan 读取 camera_plan_path 并传入 camera_plan dict
            cam_file = root / "cam.json"
            cam_payload = {"schema_version": "talkcut.camera_plan/v1", "tier": "center", "shots": []}
            atomic_write_json(cam_file, cam_payload)
            dummy_mp4 = root / "clip.mp4"
            dummy_mp4.write_bytes(b"fake")
            captured_nle: dict[str, Any] = {}

            def _fake_export_nle(self_orch, ctx, **kwargs):
                del self_orch, ctx
                captured_nle.update(kwargs)
                return {"exports": []}

            with (
                patch.object(
                    cli,
                    "load_polish_input_context",
                    return_value=(
                        type("_Ctx", (), {"project_id": "p1", "cut_name": "default", "polish_dir": root / "polish"})(),
                        {"camera_plan_path": cam_file, "broll_plan": None, "overlay_spec": None, "sfx_plan": None, "bgm_path": None},
                    ),
                ),
                patch.object(PolishOrchestrator, "export_nle", new=_fake_export_nle),
            ):
                code, _, _ = _run_cli_capture(
                    ["polish", "nle", str(dummy_mp4), "--camera-plan", str(cam_file), "--json"]
                )
            self.assertEqual(code, 0)
            self.assertEqual(captured_nle["camera_plan"], cam_payload)

            # 4. polish render --overlay-backend 透传 + --dry-run 不误列 final_video
            captured_render: dict[str, Any] = {}

            def _fake_render(self_orch, input_path, **kwargs):
                del self_orch, input_path
                captured_render.update(kwargs)
                return {
                    "ok": True,
                    "manifest_path": str(root / "polish" / "polish_manifest.json"),
                    "filter_complex_path": str(root / "polish" / "filter_complex.txt"),
                    "manifest": {
                        "project_id": "p1",
                        "outputs": {"final_video": {"rel_path": None, "dry_run": True}},
                    },
                    "warnings": [],
                }

            with patch.object(PolishOrchestrator, "render", new=_fake_render):
                code, rdata, _ = _run_cli_capture(
                    ["polish", "render", str(dummy_mp4), "--overlay-backend", "hyperframes", "--dry-run", "--json"]
                )
            self.assertEqual(code, 0)
            self.assertEqual(captured_render["overlay_backend"], "hyperframes")
            self.assertNotIn("final_video", rdata["results"][0]["outputs"])

            # 5. broll review --serve 超时保留退出码 4
            plan_file = root / "broll_plan.json"
            atomic_write_json(plan_file, {"schema_version": SCHEMA_BROLL_PLAN, "status": "draft", "slots": []})
            with patch.object(
                cli,
                "review_broll",
                return_value={
                    "ok": False,
                    "mode": "serve",
                    "confirmed": False,
                    "exit_code": 4,
                    "html_path": str(root / "sheet.html"),
                    "plan_path": str(plan_file),
                },
            ):
                code_timeout, tdata, _ = _run_cli_capture(
                    ["broll", "review", str(plan_file), "--serve", "--timeout", "1", "--json"]
                )
            self.assertEqual(code_timeout, 4)
            self.assertFalse(tdata["ok"])

            # 6. prep --strip-deadzones --dry-run --compress --out 步骤计数准确写入 --out
            out_cmp = root / "explicit_compressed.mp4"
            captured_cmp_out: list[Path] = []

            class _FakeProbe:
                width = 1920
                height = 1080
                fps = 30.0
                duration_ms = 5000
                hdr_kind = "sdr"
                has_audio = True

                def to_dict(self) -> dict[str, Any]:
                    return {"width": 1920, "height": 1080}

            class _FakeDzReport:
                warnings: list[str] = []

                def to_dict(self) -> dict[str, Any]:
                    return {"deadzones": []}

            def _fake_compress(src, dst, **kwargs):
                del src, kwargs
                captured_cmp_out.append(Path(dst))
                return {"output_path": str(dst)}

            with (
                patch.object(cli, "probe_media", return_value=_FakeProbe()),
                patch.object(cli, "detect_deadzones", return_value=_FakeDzReport()),
                patch.object(cli, "compress_video", side_effect=_fake_compress),
            ):
                code_prep, pdata, _ = _run_cli_capture(
                    [
                        "prep",
                        str(dummy_mp4),
                        "--strip-deadzones",
                        "--dry-run",
                        "--compress",
                        "--out",
                        str(out_cmp),
                        "--json",
                    ]
                )
            self.assertEqual(code_prep, 0, msg=str(pdata))
            self.assertEqual(captured_cmp_out, [out_cmp.resolve()])


if __name__ == "__main__":
    unittest.main()
