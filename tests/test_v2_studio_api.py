from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any
from unittest.mock import patch

from cutpoint_lab.contracts import SCHEMA_HANDOFF, validate_contract
from cutpoint_lab.features import extract_audio
from cutpoint_lab.io import read_json, write_json
from cutpoint_lab.studio import server as server_module
from cutpoint_lab.studio.config import EnvStore
from cutpoint_lab.studio.server import StudioApplication, bind_server
from cutpoint_lab.studio.workspace import Workspace


def _make_demo_mp4(path: Path, duration_s: float = 2.4) -> Path:
    ffmpeg = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"color=c=0x16202e:s=320x180:r=25:d={duration_s}",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=440:sample_rate=48000:duration={duration_s}",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-color_primaries",
        "bt709",
        "-color_trc",
        "bt709",
        "-colorspace",
        "bt709",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-ar",
        "48000",
        "-ac",
        "2",
        "-shortest",
        str(path),
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return path


def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=15) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def _http_error(
    url: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    try:
        _http_json(url, method=method, payload=payload)
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))
    raise AssertionError(f"Expected HTTP error for {method} {url}")


class _FakeAsrRunner:
    def __init__(self, *, namespace: str = "fake-cloud", model: str = "qwen-audio-3.1-asr-flash-filetrans"):
        self.cache_namespace = namespace
        self.model = model
        self.calls = 0

    def transcribe(self, media_path: Path, run_root: Path, *, source_video: str, analysis_wav: Path | None = None):
        del media_path, run_root, analysis_wav
        self.calls += 1
        return {
            "transcript": {
                "source_video": source_video,
                "duration_ms": 2400,
                "selected_segment_ids": ["s1", "s2", "s3", "s4"],
                "segments": [
                    {
                        "id": "s1",
                        "speaker_id": "0",
                        "start_ms": 0,
                        "end_ms": 500,
                        "text": "今天我们聊一个关键问题。",
                        "tokens": [{"text": "今天我们聊一个关键问题。", "start_ms": 0, "end_ms": 500}],
                    },
                    {
                        "id": "s2",
                        "speaker_id": "0",
                        "start_ms": 600,
                        "end_ms": 1100,
                        "text": "今天我们聊一个关键问题。",
                        "tokens": [{"text": "今天我们聊一个关键问题。", "start_ms": 600, "end_ms": 1100}],
                    },
                    {
                        "id": "s3",
                        "speaker_id": "1",
                        "start_ms": 1200,
                        "end_ms": 1750,
                        "text": "但前提是绝对不能放弃人类审核。",
                        "tokens": [{"text": "但前提是绝对不能放弃人类审核。", "start_ms": 1200, "end_ms": 1750}],
                    },
                    {
                        "id": "s4",
                        "speaker_id": "0",
                        "start_ms": 1850,
                        "end_ms": 2350,
                        "text": "这样上线才真正稳妥。",
                        "tokens": [{"text": "这样上线才真正稳妥。", "start_ms": 1850, "end_ms": 2350}],
                    },
                ],
            },
            "vad": {
                "duration_ms": 2400,
                "speech_intervals": [
                    {"start_ms": 0, "end_ms": 500, "confidence": 0.99},
                    {"start_ms": 600, "end_ms": 1100, "confidence": 0.99},
                    {"start_ms": 1200, "end_ms": 1750, "confidence": 0.99},
                    {"start_ms": 1850, "end_ms": 2350, "confidence": 0.99},
                ],
                "source": "fake",
            },
        }


class _FakeLlm:
    def __init__(self, responses: list[dict[str, Any]]):
        self._responses = list(responses)
        self.calls: list[tuple[str, str]] = []
        self.config = type("Cfg", (), {"model": "qwen-max"})()

    def available(self) -> bool:
        return True

    def chat_json(self, system: str, user: str) -> dict[str, Any]:
        self.calls.append((system, user))
        if self._responses:
            return self._responses.pop(0)
        return {"verdict": "pass", "issues": []}


class _UnavailableSelector:
    def __init__(self, llm: Any = None):
        self.client = llm or _FakeLlm([])

    def available(self) -> bool:
        return False


class StudioV2ApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._shared_tmp = tempfile.TemporaryDirectory()
        cls.sample_video = _make_demo_mp4(Path(cls._shared_tmp.name) / "studio_demo.mp4", duration_s=2.4)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._shared_tmp.cleanup()

    def _start_server(self, root: Path, *, llm: Any = None, asr_runner: Any = None):
        ws = Workspace(root / "workspace")
        env_file = root / ".env"
        env_file.write_text("", encoding="utf-8")
        app = StudioApplication(
            ws,
            asr_runner=asr_runner or _FakeAsrRunner(),
            selector=_UnavailableSelector(llm),
            auto_ai=False,
            feedback_url="",
            env_store=EnvStore(env_file),
            api_vault_path=root / "nonexistent-vault.env",
        )
        srv, port = bind_server(app, host="127.0.0.1", port=0)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        return app, srv, thread, f"http://127.0.0.1:{port}"

    def _seed_project(self, ws: Workspace):
        project = ws.create_project("v2-demo", source_path=self.sample_video, imported_via="path")
        payload = _FakeAsrRunner().transcribe(self.sample_video, project.asr_dir, source_video=str(self.sample_video))
        write_json(project.transcript_path, payload["transcript"])
        write_json(project.vad_path, payload["vad"])
        extract_audio(self.sample_video, project.analysis_wav_path)
        project.write_edl(
            "default",
            {
                "rows": [
                    {"id": seg["id"], "checked": True, "text": seg["text"]}
                    for seg in payload["transcript"]["segments"]
                ],
                "order": [],
            },
        )
        project.update_state(
            asr={
                "mode": "cloud",
                "engine": "dashscope-qwen3-asr",
                "model": "qwen-audio-3.1-asr-flash-filetrans",
                "cache_namespace": "qwen-audio-3.1-asr-flash-filetrans",
                "diarize": True,
                "segment_count": 4,
            }
        )
        project.set_stage("ready", "就绪")
        return project

    def test_1_settings_asr_get_put_and_no_secret_leak(self) -> None:
        secret = "sk-studio-secret-must-never-echo-777"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app, srv, thread, base = self._start_server(root)
            try:
                with patch.dict(os.environ, {"DASHSCOPE_API_KEY": secret}, clear=False):
                    status, data = _http_json(f"{base}/api/settings/asr")
                    self.assertEqual(status, 200)
                    self.assertTrue(data["ok"])
                    self.assertEqual(data["config"]["mode"], "cloud")
                    self.assertTrue(data["capabilities"]["cloud_key_ready"])
                    self.assertIn("mlx_qwen3_available", data["capabilities"])
                    self.assertIn("sherpa_paraformer_available", data["capabilities"])
                    self.assertNotIn(secret, json.dumps(data))

                # PUT 保存本地/auto 配置
                status, saved = _http_json(
                    f"{base}/api/settings/asr",
                    method="PUT",
                    payload={
                        "mode": "auto",
                        "local_engine": "sherpa-paraformer",
                        "local_model": "paraformer-zh-2023-09-14-int8",
                        "diarize": False,
                        "local_hotwords": [{"text": "超脑", "weight": 4.0}],
                    },
                )
                self.assertEqual(status, 200)
                self.assertEqual(saved["config"]["mode"], "auto")
                self.assertEqual(saved["config"]["local_engine"], "sherpa-paraformer")
                self.assertFalse(saved["config"]["diarize"])

                # 再次 GET 持久化一致
                _, reloaded = _http_json(f"{base}/api/settings/asr")
                self.assertEqual(reloaded["config"]["mode"], "auto")
                self.assertEqual(reloaded["config"]["local_hotwords"][0]["text"], "超脑")

                # 非法 mode 返回 400
                code, _ = _http_error(f"{base}/api/settings/asr", method="PUT", payload={"mode": "bogus"})
                self.assertEqual(code, 400)
            finally:
                srv.shutdown()
                srv.server_close()
                thread.join(timeout=3)

    def test_2_retranscribe_with_local_override_and_speakers_and_retake_align(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app, srv, thread, base = self._start_server(root)
            try:
                project = self._seed_project(app.workspace)
                pid = urllib.parse.quote(project.id)

                # 1. POST /retranscribe 带本地覆盖参数
                fake_local = _FakeAsrRunner(
                    namespace="local-sherpa-paraformer-tiny-diarize",
                    model="tiny",
                )
                captured_kwargs: dict[str, Any] = {}

                def fake_default_asr(**kwargs):
                    captured_kwargs.update(kwargs)
                    return fake_local

                with patch.object(server_module, "default_asr_runner", side_effect=fake_default_asr):
                    status, r_data = _http_json(
                        f"{base}/api/projects/{pid}/retranscribe",
                        method="POST",
                        payload={
                            "asr_mode": "local",
                            "local_engine": "sherpa-paraformer",
                            "local_model": "tiny",
                            "diarize": True,
                        },
                    )
                    self.assertEqual(status, 200)
                    self.assertTrue(r_data["ok"])
                    self.assertEqual(captured_kwargs["asr_mode"], "local")
                    self.assertEqual(captured_kwargs["local_engine"], "sherpa-paraformer")
                    self.assertEqual(r_data["asr"]["cache_namespace"], "local-sherpa-paraformer-tiny-diarize")

                    # 等待后台流水线跑完
                    for _ in range(80):
                        _, detail = _http_json(f"{base}/api/projects/{pid}")
                        if not detail.get("pipeline_running") and detail.get("stage") in {"ready", "error"}:
                            break
                        time.sleep(0.05)
                    self.assertEqual(detail["stage"], "ready")
                    self.assertEqual(detail["asr"]["cache_namespace"], "local-sherpa-paraformer-tiny-diarize")
                    self.assertEqual(fake_local.calls, 1)

                # 2. GET/PUT /speakers
                status, spk_get = _http_json(f"{base}/api/projects/{pid}/speakers")
                self.assertEqual(status, 200)
                ids = [s["speaker_id"] for s in spk_get["speakers"]]
                self.assertEqual(ids, ["spk_0", "spk_1"])

                status, spk_put = _http_json(
                    f"{base}/api/projects/{pid}/speakers",
                    method="PUT",
                    payload={
                        "speakers": [
                            {"speaker_id": "spk_0", "label": "Michael", "role": "host"},
                            {"speaker_id": "spk_1", "label": "访谈嘉宾", "role": "guest"},
                        ]
                    },
                )
                self.assertEqual(status, 200)
                labels = {s["speaker_id"]: s["label"] for s in spk_put["speakers"]}
                self.assertEqual(labels, {"spk_0": "Michael", "spk_1": "访谈嘉宾"})

                # 3. POST /retake-align & GET /retake-report
                status, rt_data = _http_json(
                    f"{base}/api/projects/{pid}/retake-align?cut=default",
                    method="POST",
                    payload={"script": None},
                )
                self.assertEqual(status, 200)
                self.assertEqual(rt_data["mode"], "scriptless")
                self.assertEqual(len(rt_data["clusters"]), 1)
                self.assertEqual(rt_data["clusters"][0]["kept_segment_id"], "s2")
                self.assertEqual(len(rt_data["clusters"][0]["takes"]), 2)

                status, rt_get = _http_json(f"{base}/api/projects/{pid}/retake-report?cut=default")
                self.assertEqual(status, 200)
                self.assertEqual(len(rt_get["clusters"]), 1)

                # 有脚本模式 + 新建 target_cut
                status, rt_script = _http_json(
                    f"{base}/api/projects/{pid}/retake-align?cut=default",
                    method="POST",
                    payload={
                        "script": "今天我们聊一个关键问题。\n这样上线才真正稳妥。\n",
                        "target_cut": "retake-script",
                    },
                )
                self.assertEqual(status, 200)
                self.assertEqual(rt_script["mode"], "script")
                self.assertEqual(rt_script["cut"], "retake-script")
                self.assertTrue(project.cut_edl_path("retake-script").is_file())
            finally:
                srv.shutdown()
                srv.server_close()
                thread.join(timeout=3)

    def test_3_semantic_review_and_item_restore_without_rewriting_text(self) -> None:
        llm = _FakeLlm(
            [
                {
                    "verdict": "repair",
                    "issues": [
                        {
                            "kind": "negation",
                            "original_meaning": "前提是绝对不能放弃人类审核，这样上线才稳妥",
                            "edited_meaning": "删除前提否定句 s3 后直接跳到上线稳妥",
                            "evidence_segment_ids": ["s2", "s3"],
                            "restore_segment_ids": ["s3"],
                            "restore_token_cuts": [],
                        },
                        {
                            "kind": "reference",
                            "original_meaning": "s1 作为引入句铺垫背景",
                            "edited_meaning": "缺失开场引入上下文",
                            "evidence_segment_ids": ["s1", "s2"],
                            "restore_segment_ids": ["s1"],
                            "restore_token_cuts": [],
                        },
                    ],
                }
            ]
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app, srv, thread, base = self._start_server(root, llm=llm)
            try:
                project = self._seed_project(app.workspace)
                pid = urllib.parse.quote(project.id)

                # 先删除 s1 和 s3
                edl = project.read_edl("default")
                for row in edl["rows"]:
                    if row["id"] in {"s1", "s3"}:
                        row["checked"] = False
                orig_s3_text = next(r["text"] for r in edl["rows"] if r["id"] == "s3")
                project.write_edl("default", edl)

                # 触发语义反审（sync=True 便于确定性断言）
                status, sr = _http_json(
                    f"{base}/api/projects/{pid}/semantic-review?cut=default",
                    method="POST",
                    payload={"sync": True},
                )
                self.assertEqual(status, 200)
                self.assertEqual(sr["status"], "done")
                self.assertEqual(len(sr["items"]), 2)
                self.assertEqual(sr["items"][0]["id"], "sr_01")
                self.assertEqual(sr["items"][0]["risk_label"], "否定反转")

                # GET 读取报告
                status, sr_get = _http_json(f"{base}/api/projects/{pid}/semantic-review?cut=default")
                self.assertEqual(status, 200)
                self.assertEqual(len(sr_get["items"]), 2)

                # POST /items/sr_01 接受捞回（零改字硬护栏）
                status, restored = _http_json(
                    f"{base}/api/projects/{pid}/semantic-review/items/sr_01?cut=default",
                    method="POST",
                    payload={"action": "restore"},
                )
                self.assertEqual(status, 200)
                self.assertEqual(restored["item"]["status"], "restored")
                self.assertTrue(restored["changeset_id"])
                edl_after = project.read_edl("default")
                s3_row = next(r for r in edl_after["rows"] if r["id"] == "s3")
                self.assertTrue(s3_row["checked"])
                self.assertEqual(s3_row["text"], orig_s3_text)

                # POST /items/sr_02 忽略
                status, dismissed = _http_json(
                    f"{base}/api/projects/{pid}/semantic-review/items/sr_02?cut=default",
                    method="POST",
                    payload={"action": "dismiss"},
                )
                self.assertEqual(status, 200)
                self.assertEqual(dismissed["item"]["status"], "dismissed")
            finally:
                srv.shutdown()
                srv.server_close()
                thread.join(timeout=3)

    def test_4_plan_export_qa_brands_polish_handoff_and_extended_editor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app, srv, thread, base = self._start_server(root)
            try:
                project = self._seed_project(app.workspace)
                pid = urllib.parse.quote(project.id)
                edl = project.read_edl("default")

                # 1. POST /plan 扩展 pacing.speed & gap_compact + 返回 cuts[]
                status, plan_resp = _http_json(
                    f"{base}/api/projects/{pid}/plan?cut=default",
                    method="POST",
                    payload={
                        "strategy": "token_padding",
                        "rows": edl["rows"],
                        "pacing": {"speed": 1.2},
                        "gap_compact": {"enabled": True, "max_inter_gap_ms": 260, "max_intra_gap_ms": 160},
                    },
                )
                self.assertEqual(status, 200)
                self.assertIn("cuts", plan_resp["plan"])
                self.assertAlmostEqual(plan_resp["plan"]["pacing"]["speed"], 1.2, places=2)
                self.assertLess(
                    plan_resp["plan"]["pacing"]["final_duration_ms"],
                    plan_resp["plan"]["pacing"]["pre_speed_duration_ms"],
                )

                # 2. POST /export 非法 speed 立即 400
                code_bad, _ = _http_error(
                    f"{base}/api/projects/{pid}/export?cut=default",
                    method="POST",
                    payload={"speed": 2.0},
                )
                self.assertEqual(code_bad, 400)

                # 3. POST /export 合法 v2 参数，等待导出完成并校验 handoff.json + QA
                status, exp_resp = _http_json(
                    f"{base}/api/projects/{pid}/export?cut=default",
                    method="POST",
                    payload={
                        "strategy": "token_padding",
                        "rows": edl["rows"],
                        "speed": 1.15,
                        "max_inter_gap_ms": 260,
                        "max_intra_gap_ms": 160,
                        "normalize_lufs": -16.0,
                        "run_qa": True,
                        "brand_id": "default",
                    },
                )
                self.assertEqual(status, 200)
                self.assertEqual(exp_resp["status"], "running")
                self.assertTrue(exp_resp["job_id"].startswith("exp_"))

                detail: dict[str, Any] = {}
                for _ in range(160):
                    _, detail = _http_json(f"{base}/api/projects/{pid}")
                    exp_state = detail.get("export") or {}
                    if exp_state.get("status") in {"done", "error"}:
                        break
                    time.sleep(0.1)
                self.assertEqual(detail["export"]["status"], "done", msg=f"export failed: {detail.get('export')}")
                handoff_path = Path(detail["export"]["handoff_path"])
                self.assertTrue(handoff_path.is_file())
                handoff = read_json(handoff_path)
                self.assertEqual(validate_contract(handoff, SCHEMA_HANDOFF), [])
                self.assertEqual(handoff["brand_id"], "default")
                self.assertAlmostEqual(handoff["pacing"]["speed"], 1.15, places=2)
                self.assertTrue(detail["export"]["qa"]["decode_ok"])

                # 4. GET /qa, POST /qa, POST /qa/run
                status, qa_get = _http_json(f"{base}/api/projects/{pid}/qa?cut=default")
                self.assertEqual(status, 200)
                self.assertTrue(qa_get["decode_ok"])

                status, qa_post = _http_json(
                    f"{base}/api/projects/{pid}/qa?cut=default",
                    method="POST",
                    payload={"mode": "fast"},
                )
                self.assertEqual(status, 200)
                self.assertTrue(qa_post["ok"])
                self.assertTrue(qa_post["decode_ok"])

                status, qa_run = _http_json(
                    f"{base}/api/projects/{pid}/qa/run?cut=default",
                    method="POST",
                    payload={"mode": "fast"},
                )
                self.assertEqual(status, 200)
                self.assertTrue(qa_run["ok"])

                # 5. GET /api/brands
                status, brands_resp = _http_json(f"{base}/api/brands")
                self.assertEqual(status, 200)
                self.assertTrue(any(b["id"] == "default" for b in brands_resp["brands"]))

                # 6. POST /polish/handoff & GET /polish/status
                status, pol_resp = _http_json(
                    f"{base}/api/projects/{pid}/polish/handoff?cut=default",
                    method="POST",
                    payload={
                        "aspect": "9:16",
                        "brand_id": "default",
                        "framing": "center",
                        "with_broll": False,
                        "stop_at": "copy_gate",
                    },
                )
                self.assertEqual(status, 200)
                self.assertTrue(pol_resp["ok"])
                self.assertEqual(pol_resp["status"], "waiting_copy_gate")
                self.assertTrue(Path(pol_resp["copy_sheet_path"]).is_file())

                status, pol_stat = _http_json(f"{base}/api/projects/{pid}/polish/status?cut=default")
                self.assertEqual(status, 200)
                self.assertEqual(pol_stat["status"], "waiting_copy_gate")
                self.assertTrue(pol_stat["handoff_ready"])

                # 验证 /media/{id}/polish/{cut}/... 伺服与防目录穿越
                with urllib.request.urlopen(f"{base}/media/{pid}/polish/default/polish_spec.json", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn("project_id", resp.read().decode("utf-8"))
                code_trav, _ = _http_error(f"{base}/media/{pid}/polish/default/..%2F..%2Fstate.json")
                self.assertIn(code_trav, {403, 404})

                # 7. GET /editor 含全部 v2 扩展字段
                status, editor = _http_json(f"{base}/api/projects/{pid}/editor?cut=default")
                self.assertEqual(status, 200)
                for key in ("speakers", "retake_clusters", "semantic_review", "qa_summary", "brands"):
                    self.assertIn(key, editor)
                self.assertIn("asr", editor["project"])
                self.assertEqual(len(editor["speakers"]), 2)
                self.assertTrue(editor["qa_summary"]["decode_ok"])
            finally:
                srv.shutdown()
                srv.server_close()
                thread.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
