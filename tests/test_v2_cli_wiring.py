from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from cutpoint_lab import cli, engine
from cutpoint_lab.asr_cache import CachingAsrRunner, backfill_cache_entry, sha256_file
from cutpoint_lab.asr_local import LocalSubprocessAsrRunner
from cutpoint_lab.contracts import SCHEMA_HANDOFF, validate_contract
from cutpoint_lab.io import read_json, write_json
from cutpoint_lab.studio.asr_runner import (
    DEFAULT_ASR_MODEL,
    Qwen3AsrRunner,
    Video2mdAsrRunner,
    default_asr_runner,
)
from cutpoint_lab.studio.workspace import Workspace


def _run_cli(argv: list[str]) -> tuple[int, dict[str, Any], str]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        code = cli.main(argv)
    raw_out = stdout.getvalue().strip()
    payload = json.loads(raw_out) if raw_out else {}
    return code, payload, stderr.getvalue()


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
        f"color=c=0x1c2536:s=320x180:r=25:d={duration_s}",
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


def _make_sample_transcript(source_video: str) -> dict[str, Any]:
    return {
        "source_video": source_video,
        "duration_ms": 2400,
        "selected_segment_ids": ["sentence_0001", "sentence_0002", "sentence_0003"],
        "segments": [
            {
                "id": "sentence_0001",
                "speaker_id": "0",
                "start_ms": 0,
                "end_ms": 700,
                "text": "今天我们聊一个核心问题。",
                "tokens": [
                    {"text": "今天", "start_ms": 0, "end_ms": 200, "confidence": 0.98},
                    {"text": "我们聊一个", "start_ms": 200, "end_ms": 480, "confidence": 0.96},
                    {"text": "核心问题。", "start_ms": 480, "end_ms": 700, "confidence": 0.97},
                ],
            },
            {
                "id": "sentence_0002",
                "speaker_id": "0",
                "start_ms": 800,
                "end_ms": 1500,
                "text": "但前提是不能盲目交给模型。",
                "tokens": [
                    {"text": "但前提是", "start_ms": 800, "end_ms": 1050, "confidence": 0.95},
                    {"text": "不能盲目", "start_ms": 1050, "end_ms": 1280, "confidence": 0.96},
                    {"text": "交给模型。", "start_ms": 1280, "end_ms": 1500, "confidence": 0.97},
                ],
            },
            {
                "id": "sentence_0003",
                "speaker_id": "0",
                "start_ms": 1600,
                "end_ms": 2300,
                "text": "必须保留人类最终拍板权。",
                "tokens": [
                    {"text": "必须保留", "start_ms": 1600, "end_ms": 1850, "confidence": 0.97},
                    {"text": "人类最终", "start_ms": 1850, "end_ms": 2080, "confidence": 0.96},
                    {"text": "拍板权。", "start_ms": 2080, "end_ms": 2300, "confidence": 0.99},
                ],
            },
        ],
    }


def _make_sample_vad() -> dict[str, Any]:
    return {
        "duration_ms": 2400,
        "speech_intervals": [
            {"start_ms": 0, "end_ms": 700, "confidence": 0.98},
            {"start_ms": 800, "end_ms": 1500, "confidence": 0.97},
            {"start_ms": 1600, "end_ms": 2300, "confidence": 0.98},
        ],
        "source": "test",
    }


class AsrCacheNamespaceBackfillTests(unittest.TestCase):
    def test_backfill_cache_entry_isolates_cloud_and_local_namespaces(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            media = root / "clip.mp4"
            media.write_bytes(b"same-video-bytes-for-ns-isolation")
            digest = sha256_file(media)
            cache_dir = root / "cache"

            t_cloud = root / "cloud_t.json"
            t_local = root / "local_t.json"
            vad_p = root / "vad.json"
            write_json(t_cloud, {"source_video": "clip.mp4", "selected_segment_ids": ["s1"], "segments": [{"id": "s1", "text": "云端"}]})
            write_json(t_local, {"source_video": "clip.mp4", "selected_segment_ids": ["s1"], "segments": [{"id": "s1", "text": "本地"}]})
            write_json(vad_p, _make_sample_vad())

            res_cloud = backfill_cache_entry(media, t_cloud, vad_p, cache_dir, namespace="qwen-audio-3.1-asr-flash-filetrans")
            res_local = backfill_cache_entry(media, t_local, vad_p, cache_dir, namespace="local-mlx-qwen3-0.6b-8bit")
            res_root = backfill_cache_entry(media, t_cloud, vad_p, cache_dir)
            res_dup = backfill_cache_entry(media, t_local, vad_p, cache_dir, namespace="local-mlx-qwen3-0.6b-8bit")

            self.assertTrue(res_cloud["created"])
            self.assertTrue(res_local["created"])
            self.assertTrue(res_root["created"])
            self.assertFalse(res_dup["created"])
            self.assertEqual(res_cloud["namespace"], "qwen-audio-3.1-asr-flash-filetrans")
            self.assertEqual(res_local["namespace"], "local-mlx-qwen3-0.6b-8bit")
            self.assertIsNone(res_root["namespace"])
            self.assertEqual(
                read_json(cache_dir / "qwen-audio-3.1-asr-flash-filetrans" / digest / "transcript.json")["segments"][0]["text"],
                "云端",
            )
            self.assertEqual(
                read_json(cache_dir / "local-mlx-qwen3-0.6b-8bit" / digest / "transcript.json")["segments"][0]["text"],
                "本地",
            )
            self.assertTrue((cache_dir / digest / "transcript.json").is_file())

            with self.assertRaises(ValueError):
                backfill_cache_entry(media, t_cloud, vad_p, cache_dir, namespace="../escape")

    def test_caching_asr_runner_forwards_analysis_wav_when_supported(self) -> None:
        received: dict[str, Any] = {}

        class _LocalLikeRunner:
            cache_namespace = "local-sherpa-paraformer-test"
            display_name = "Local Test"

            def transcribe(self, media_path: Path, run_root: Path, *, source_video: str, analysis_wav: Path | None = None):
                received["analysis_wav"] = analysis_wav
                return {"transcript": _make_sample_transcript(source_video), "vad": _make_sample_vad()}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            media = root / "in.mp4"
            media.write_bytes(b"video-bytes")
            wav = root / "analysis_16k.wav"
            wav.write_bytes(b"RIFF-fake-wav")
            runner = CachingAsrRunner(_LocalLikeRunner(), root / "cache")
            self.assertEqual(runner.cache_namespace, "local-sherpa-paraformer-test")
            runner.transcribe(media, root / "run", source_video=str(media), analysis_wav=wav)
            self.assertEqual(received["analysis_wav"], wav)


class DefaultAsrRunnerDualModeTests(unittest.TestCase):
    def test_dual_mode_routing_cloud_local_auto_and_fun_asr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text("", encoding="utf-8")

            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("ASR_MODE", None)
                os.environ.pop("ASR_MODEL", None)
                os.environ.pop("DASHSCOPE_API_KEY", None)

                # 默认 cloud
                r_default = default_asr_runner(env_file=env_file)
                self.assertIsInstance(r_default, Qwen3AsrRunner)
                self.assertEqual(r_default.model, DEFAULT_ASR_MODEL)

                # 显式 local
                r_local = default_asr_runner(
                    env_file=env_file,
                    asr_mode="local",
                    local_engine="sherpa-paraformer",
                    local_model="paraformer-tiny",
                    diarization=True,
                )
                self.assertIsInstance(r_local, LocalSubprocessAsrRunner)
                self.assertEqual(r_local.resolved_engine, "sherpa-paraformer")
                self.assertEqual(r_local.cache_namespace, "local-sherpa-paraformer-paraformer-tiny-diarize")

                # auto 无 key 自动切本地
                r_auto_no_key = default_asr_runner(
                    env_file=env_file,
                    asr_mode="auto",
                    local_engine="sherpa-paraformer",
                )
                self.assertIsInstance(r_auto_no_key, LocalSubprocessAsrRunner)

            # auto 有 key 走云端
            with patch.dict(os.environ, {"DASHSCOPE_API_KEY": "sk-unit-test-only"}, clear=False):
                os.environ.pop("ASR_MODEL", None)
                r_auto_key = default_asr_runner(env_file=env_file, asr_mode="auto")
                self.assertIsInstance(r_auto_key, Qwen3AsrRunner)

            # fun-asr 向后兼容
            with patch.dict(os.environ, {"ASR_MODEL": "fun-asr"}, clear=False):
                with patch("cutpoint_lab.studio.asr_runner.resolve_mp4md_binary", return_value=Path("/tmp/mp4-md")):
                    r_fun = default_asr_runner(env_file=env_file)
                    self.assertIsInstance(r_fun, Video2mdAsrRunner)

            with self.assertRaises(ValueError):
                default_asr_runner(env_file=env_file, asr_mode="invalid-mode")


class EngineFacadeExportsTests(unittest.TestCase):
    def test_engine_exports_all_wave1_modules_and_key_apis(self) -> None:
        required_modules = (
            "prep",
            "asr_local",
            "retake_align",
            "gap_compact",
            "semantic_review",
            "audio_master",
            "pacing",
            "handoff",
            "export_qa",
            "brand_profile",
            "polish",
            "broll",
            "contracts",
            "plugin_runner",
        )
        for name in required_modules:
            self.assertTrue(hasattr(engine, name), f"engine missing module {name}")
            self.assertIn(name, engine.__all__)


class CliV2SubcommandsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._shared_tmp = tempfile.TemporaryDirectory()
        cls.sample_video = _make_demo_mp4(Path(cls._shared_tmp.name) / "demo.mp4", duration_s=2.4)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._shared_tmp.cleanup()

    def _create_ready_project(self, ws_dir: Path, *, transcript: dict[str, Any] | None = None) -> tuple[Workspace, Any]:
        ws = Workspace(ws_dir)
        project = ws.create_project("demo", source_path=self.sample_video, imported_via="cli")
        tr = transcript or _make_sample_transcript(str(self.sample_video))
        write_json(project.transcript_path, tr)
        write_json(project.vad_path, _make_sample_vad())
        engine.extract_audio(self.sample_video, project.analysis_wav_path)
        project.write_edl(
            "default",
            {
                "rows": [
                    {"id": seg["id"], "checked": True, "text": seg["text"]}
                    for seg in tr["segments"]
                ],
                "order": [],
            },
        )
        return ws, project

    def test_prep_probe_extract_remux_and_compress(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            code, data, _ = _run_cli(["prep", str(self.sample_video), "--probe-only", "--json"])
            self.assertEqual(code, 0)
            self.assertTrue(data["ok"])
            self.assertEqual(data["results"][0]["probe"]["width"], 320)

            wav_out = root / "out.wav"
            code, data, _ = _run_cli(
                ["prep", str(self.sample_video), "--extract-audio", "--format", "wav", "--ar", "16000", "--mono", "--out", str(wav_out), "--json"]
            )
            self.assertEqual(code, 0)
            self.assertTrue(wav_out.is_file())

            mov_out = root / "out.mov"
            code, data, _ = _run_cli(
                ["prep", str(self.sample_video), "--remux", "--to", "mov", "--out", str(mov_out), "--json"]
            )
            self.assertEqual(code, 0)
            self.assertTrue(mov_out.is_file())

            cmp_out = root / "cmp.mp4"
            code, data, _ = _run_cli(
                ["prep", str(self.sample_video), "--compress", "--crf", "30", "--encoder", "libx264", "--out", str(cmp_out), "--json"]
            )
            self.assertEqual(code, 0)
            self.assertTrue(cmp_out.is_file())

    def test_transcribe_v2_flags_forward_to_asr_runner_and_record_namespace(self) -> None:
        captured: dict[str, Any] = {}

        class _FakeLocalRunner:
            cache_namespace = "local-sherpa-paraformer-demo-diarize"
            model = "demo"
            resolved_engine = "sherpa-paraformer"
            diarize = True

            def transcribe(self, media_path: Path, run_root: Path, *, source_video: str, analysis_wav: Path | None = None):
                captured["analysis_wav"] = analysis_wav
                return {"transcript": _make_sample_transcript(source_video), "vad": _make_sample_vad()}

        def _fake_default_asr(**kwargs):
            captured["runner_kwargs"] = kwargs
            return _FakeLocalRunner()

        with tempfile.TemporaryDirectory() as tmp:
            ws_dir = Path(tmp) / "ws"
            cache_dir = Path(tmp) / "cache"
            with patch("cutpoint_lab.cli.default_asr_runner", side_effect=_fake_default_asr), patch.dict(
                os.environ, {"TRANSCRIPT_CACHE_DIR": str(cache_dir)}
            ):
                code, data, _ = _run_cli(
                    [
                        "transcribe",
                        str(self.sample_video),
                        "--asr-mode",
                        "local",
                        "--local-engine",
                        "sherpa-paraformer",
                        "--local-model",
                        "demo",
                        "--diarize",
                        "--auto-prep",
                        "--workspace",
                        str(ws_dir),
                        "--json",
                    ]
                )
            self.assertEqual(code, 0)
            self.assertTrue(data["ok"])
            self.assertEqual(captured["runner_kwargs"]["asr_mode"], "local")
            self.assertEqual(captured["runner_kwargs"]["local_engine"], "sherpa-paraformer")
            self.assertEqual(captured["runner_kwargs"]["local_model"], "demo")
            self.assertIs(captured["runner_kwargs"]["diarization"], True)
            self.assertIsNotNone(captured["analysis_wav"])
            pid = data["results"][0]["project_id"]
            state = Workspace(ws_dir).get(pid).read_state()
            self.assertEqual(state["asr"]["cache_namespace"], "local-sherpa-paraformer-demo-diarize")

    def test_retake_align_scriptless_and_script_modes_with_apply(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws_dir = root / "ws"
            reread_tr = {
                "source_video": str(self.sample_video),
                "duration_ms": 2400,
                "selected_segment_ids": ["s1", "s2", "s3"],
                "segments": [
                    {
                        "id": "s1",
                        "speaker_id": "0",
                        "start_ms": 0,
                        "end_ms": 700,
                        "text": "今天我们聊一个核心问题。",
                        "tokens": [{"text": "今天我们聊一个核心问题。", "start_ms": 0, "end_ms": 700}],
                    },
                    {
                        "id": "s2",
                        "speaker_id": "0",
                        "start_ms": 800,
                        "end_ms": 1500,
                        "text": "今天我们聊一个核心问题。",
                        "tokens": [{"text": "今天我们聊一个核心问题。", "start_ms": 800, "end_ms": 1500}],
                    },
                    {
                        "id": "s3",
                        "speaker_id": "0",
                        "start_ms": 1600,
                        "end_ms": 2300,
                        "text": "最后给一个实战建议。",
                        "tokens": [{"text": "最后给一个实战建议。", "start_ms": 1600, "end_ms": 2300}],
                    },
                ],
            }
            _, project = self._create_ready_project(ws_dir, transcript=reread_tr)

            # 无脚本重复检测 + --apply
            code, data, _ = _run_cli(
                ["retake-align", project.id, "--apply", "--workspace", str(ws_dir), "--json"]
            )
            self.assertEqual(code, 0)
            rep = data["results"][0]["report"]
            self.assertEqual(rep["mode"], "scriptless")
            self.assertEqual(rep["dropped_count"], 1)
            edl = project.read_edl("default")
            checked_map = {r["id"]: r["checked"] for r in edl["rows"]}
            self.assertFalse(checked_map["s1"])
            self.assertTrue(checked_map["s2"])
            self.assertTrue(checked_map["s3"])

            # 有脚本模式
            script_file = root / "script.md"
            script_file.write_text("今天我们聊一个核心问题。\n最后给一个实战建议。\n", encoding="utf-8")
            code, data, _ = _run_cli(
                ["retake-align", project.id, "--script", str(script_file), "--apply", "--workspace", str(ws_dir), "--json"]
            )
            self.assertEqual(code, 0)
            self.assertEqual(data["results"][0]["report"]["mode"], "script")
            self.assertEqual(data["results"][0]["report"]["matched_count"], 2)

    def test_semantic_review_short_circuit_and_auto_apply_zero_rewrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws_dir = Path(tmp) / "ws"
            _, project = self._create_ready_project(ws_dir)

            # 1. 无删减零费用短路（不需要 LLM Key）
            code, data, _ = _run_cli(["semantic-review", project.id, "--workspace", str(ws_dir), "--json"])
            self.assertEqual(code, 0)
            self.assertEqual(data["results"][0]["verdict"], "pass")
            self.assertEqual(data["results"][0]["skipped_reason"], "no_edits")

            # 2. 删掉关键限定句 sentence_0002，模拟反审员最小捞回且绝不改字
            edl = project.read_edl("default")
            edl["rows"][1]["checked"] = False
            project.write_edl("default", edl)
            original_text_s2 = edl["rows"][1]["text"]

            call_count = 0

            def fake_chat(_sys: str, _user: str) -> dict[str, Any]:
                nonlocal call_count
                call_count += 1
                if call_count == 1:
                    return {
                        "verdict": "repair",
                        "issues": [
                            {
                                "kind": "negation",
                                "original_meaning": "不能盲目交给模型，必须保留人类拍板权",
                                "edited_meaning": "缺失否定前提，原意出现断层",
                                "evidence_segment_ids": ["sentence_0001", "sentence_0002"],
                                "restore_segment_ids": ["sentence_0002"],
                                "restore_token_cuts": [],
                            }
                        ],
                    }
                return {"verdict": "pass", "issues": []}

            with patch(
                "cutpoint_lab.cli._semantic_review_ai",
                return_value=(fake_chat, lambda: "prompt", "qwen-max"),
            ):
                code, data, _ = _run_cli(
                    ["semantic-review", project.id, "--auto-apply", "--workspace", str(ws_dir), "--json"]
                )

            self.assertEqual(code, 0)
            res = data["results"][0]
            self.assertEqual(res["verdict"], "pass")
            self.assertEqual(res["auto_restored_ids"], ["sentence_0002"])
            self.assertTrue(len(res["changeset_ids"]) >= 1)
            new_edl = project.read_edl("default")
            self.assertTrue(new_edl["rows"][1]["checked"])
            self.assertEqual(new_edl["rows"][1]["text"], original_text_s2)

    def test_export_v2_with_speed_gap_pcm_normalize_qa_and_handoff_plus_qa_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws_dir = Path(tmp) / "ws"
            _, project = self._create_ready_project(ws_dir)

            code, data, _ = _run_cli(
                [
                    "export",
                    project.id,
                    "--strategy",
                    "token_padding",
                    "--speed",
                    "1.15",
                    "--max-gap",
                    "250",
                    "--max-intra-gap",
                    "180",
                    "--normalize",
                    "--pcm-crossfade",
                    "6",
                    "--qa",
                    "fast",
                    "--brand",
                    "default",
                    "--workspace",
                    str(ws_dir),
                    "--json",
                ]
            )
            self.assertEqual(code, 0, msg=f"export failed: {data}")
            self.assertTrue(data["ok"])
            outs = data["results"][0]["outputs"]
            self.assertTrue(Path(outs["video"]).is_file())
            self.assertTrue(Path(outs["srt"]).is_file())
            self.assertTrue(Path(outs["handoff"]).is_file())
            self.assertTrue(Path(outs["qa_report"]).is_file())
            handoff_data = read_json(outs["handoff"])
            self.assertEqual(validate_contract(handoff_data, SCHEMA_HANDOFF), [])
            self.assertAlmostEqual(handoff_data["pacing"]["speed"], 1.15, places=2)
            self.assertEqual(handoff_data["brand_id"], "default")
            self.assertIn(handoff_data["qc"]["machine_qc"]["status"], {"pass", "warn"})

            # 独立运行 pe qa --mode fast
            code_qa, data_qa, _ = _run_cli(
                ["qa", project.id, "--mode", "fast", "--workspace", str(ws_dir), "--json"]
            )
            self.assertEqual(code_qa, 0)
            self.assertTrue(data_qa["results"][0]["qa"]["decode_ok"])

            # 非法加速倍率（> 1.5）被拦截
            code_bad, data_bad, _ = _run_cli(
                ["export", project.id, "--speed", "1.8", "--workspace", str(ws_dir), "--json"]
            )
            self.assertNotEqual(code_bad, 0)
            self.assertFalse(data_bad["ok"])

    def test_brand_cli_confirm_gate_and_secret_firewall(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            brands_dir = Path(tmp) / "brands"
            # list 含内置 default
            code, data, _ = _run_cli(["brand", "list", "--brands-dir", str(brands_dir), "--json"])
            self.assertEqual(code, 0)
            self.assertTrue(any(b["brand_id"] == "default" for b in data["results"][0]["brands"]))

            # init 无 --confirm 被拒
            code_no, data_no, _ = _run_cli(["brand", "init", "studio-x", "--brands-dir", str(brands_dir), "--json"])
            self.assertNotEqual(code_no, 0)
            self.assertFalse(data_no["ok"])

            # init 带 --confirm 成功
            code_ok, data_ok, _ = _run_cli(
                ["brand", "init", "studio-x", "--display-name", "测试品牌", "--confirm", "--brands-dir", str(brands_dir), "--json"]
            )
            self.assertEqual(code_ok, 0)
            self.assertTrue(Path(data_ok["results"][0]["outputs"]["brand_file"]).is_file())

            # set 修改非敏感字段
            code_set, data_set, _ = _run_cli(
                ["brand", "set", "palette.accent", "#112233", "--name", "studio-x", "--confirm", "--brands-dir", str(brands_dir), "--json"]
            )
            self.assertEqual(code_set, 0)
            self.assertEqual(data_set["results"][0]["brand"]["palette"]["accent"], "#112233")

            # set 注入疑似密钥被双层防火墙硬拒绝
            code_sec, data_sec, _ = _run_cli(
                ["brand", "set", "identity.tagline", "sk-leaksecret12345678", "--name", "studio-x", "--confirm", "--brands-dir", str(brands_dir), "--json"]
            )
            self.assertNotEqual(code_sec, 0)
            self.assertNotIn("sk-leaksecret12345678", json.dumps(data_sec))

    def test_doctor_json_and_init_never_leaks_api_key(self) -> None:
        secret = "sk-doctor-must-never-echo-999999"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env_patch = {
                "DASHSCOPE_API_KEY": secret,
                "TALKCUT_BRANDS_DIR": str(root / "brands"),
                "TALKCUT_BROLL_LIB": str(root / "broll-lib"),
                "TALKCUT_MODEL_CACHE_DIR": str(root / "models"),
            }
            with patch.dict(os.environ, env_patch, clear=False):
                code, data, stderr = _run_cli(["doctor", "--init", "--json"])
            self.assertEqual(code, 0)
            self.assertTrue(data["ok"])
            checks = data["results"][0]["checks"]
            for key in ("python", "ffmpeg", "uv", "dashscope_api_key", "local_asr", "chrome_playwright", "swift_vision", "rk", "skills_sync"):
                self.assertIn(key, checks)
            self.assertTrue(checks["dashscope_api_key"]["present"])
            self.assertEqual(checks["skills_sync"]["total"], 3)
            self.assertNotIn(secret, json.dumps(data))
            self.assertNotIn(secret, stderr)
            self.assertTrue((root / "brands" / "default.json").is_file())
            self.assertTrue((root / "broll-lib" / "library.db").is_file())

    def test_polish_and_broll_and_broll_lib_cli_wiring(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws_dir = root / "ws"
            lib_dir = root / "broll-lib"
            scan_dir = root / "clips"
            scan_dir.mkdir(parents=True)
            clip_copy = scan_dir / "coding_desk_coffee.mp4"
            shutil.copy2(self.sample_video, clip_copy)

            # 1. broll-lib init / scan / search / stats / sync-sidecar
            code, data, _ = _run_cli(["broll-lib", "scan", str(scan_dir), "--library-dir", str(lib_dir), "--vlm", "none", "--json"])
            self.assertEqual(code, 0)
            self.assertEqual(data["results"][0]["summary"]["newly_indexed"], 1)

            code, data, _ = _run_cli(["broll-lib", "search", "coding", "--library-dir", str(lib_dir), "--json"])
            self.assertEqual(code, 0)
            self.assertGreaterEqual(data["results"][0]["count"], 1)

            code, data, _ = _run_cli(["broll-lib", "stats", "--library-dir", str(lib_dir), "--json"])
            self.assertEqual(code, 0)
            self.assertEqual(data["results"][0]["total_assets"], 1)

            code, data, _ = _run_cli(["broll-lib", "sync-sidecar", "--export-manifest", "--library-dir", str(lib_dir), "--json"])
            self.assertEqual(code, 0)
            self.assertTrue(data["ok"])

            # 2. 导出一个带 handoff.json 的项目
            _, project = self._create_ready_project(ws_dir)
            code, _, _ = _run_cli(["export", project.id, "--strategy", "token_padding", "--qa", "none", "--workspace", str(ws_dir), "--json"])
            self.assertEqual(code, 0)

            # 3. broll plan / review / 未锁 fetch 闸门 exit=2 / lock / fetch
            code, plan_res, _ = _run_cli(
                ["broll", "plan", project.id, "--offline", "--library-dir", str(lib_dir), "--workspace", str(ws_dir), "--json"]
            )
            self.assertEqual(code, 0, msg=f"broll plan failed: {plan_res}")
            plan_path = plan_res["results"][0]["outputs"]["broll_plan"]
            self.assertTrue(Path(plan_path).is_file())

            code, rev_res, _ = _run_cli(
                ["broll", "review", project.id, "--library-dir", str(lib_dir), "--workspace", str(ws_dir), "--json"]
            )
            self.assertEqual(code, 0)
            self.assertTrue(Path(rev_res["results"][0]["outputs"]["contact_sheet"]).is_file())

            # 未锁定直接 fetch 必须以 exit code 2 硬阻断
            code_gate, gate_res, _ = _run_cli(
                ["broll", "fetch", project.id, "--library-dir", str(lib_dir), "--workspace", str(ws_dir), "--json"]
            )
            self.assertEqual(code_gate, 2)
            self.assertFalse(gate_res["ok"])

            # lock 后 fetch 通过
            code_lock, _, _ = _run_cli(
                ["broll", "lock", project.id, "--accept-top1-unsafe", "--workspace", str(ws_dir), "--json"]
            )
            self.assertEqual(code_lock, 0)
            code_fetch, fetch_res, _ = _run_cli(
                ["broll", "fetch", project.id, "--library-dir", str(lib_dir), "--workspace", str(ws_dir), "--json"]
            )
            self.assertEqual(code_fetch, 0, msg=f"broll fetch failed: {fetch_res}")

            # 4. polish init / copy-sheet / camera / render --dry-run / dashboard
            code_pi, pi_res, _ = _run_cli(
                ["polish", "init", project.id, "--framing", "center", "--workspace", str(ws_dir), "--json"]
            )
            self.assertEqual(code_pi, 0, msg=f"polish init failed: {pi_res}")
            sheet_path = Path(pi_res["results"][0]["outputs"]["copy_sheet"])
            self.assertTrue(sheet_path.is_file())

            code_ca, ca_res, _ = _run_cli(
                [
                    "polish",
                    "copy-sheet",
                    project.id,
                    "--apply",
                    "--accept-default",
                    "--approval",
                    "集成测试确认",
                    "--workspace",
                    str(ws_dir),
                    "--json",
                ]
            )
            self.assertEqual(code_ca, 0, msg=f"copy-sheet apply failed: {ca_res}")

            code_cam, cam_res, _ = _run_cli(
                ["polish", "camera", project.id, "--framing", "center", "--workspace", str(ws_dir), "--json"]
            )
            self.assertEqual(code_cam, 0)
            self.assertTrue(Path(cam_res["results"][0]["outputs"]["camera_plan"]).is_file())

            code_ren, ren_res, _ = _run_cli(
                [
                    "polish",
                    "render",
                    project.id,
                    "--framing",
                    "center",
                    "--overlay-backend",
                    "rk",
                    "--no-cover",
                    "--dry-run",
                    "--workspace",
                    str(ws_dir),
                    "--json",
                ]
            )
            self.assertEqual(code_ren, 0, msg=f"polish render dry-run failed: {ren_res}")
            manifest_path = Path(ren_res["results"][0]["outputs"]["manifest"])
            self.assertTrue(manifest_path.is_file())

            code_dash, dash_res, _ = _run_cli(
                ["polish", "dashboard", project.id, "--workspace", str(ws_dir), "--json"]
            )
            self.assertEqual(code_dash, 0, msg=f"polish dashboard failed: {dash_res}")
            self.assertTrue(Path(dash_res["results"][0]["outputs"]["index_html"]).is_file())

            # 5. polish dashboard --import-decisions 回写人类验收决策
            decisions_file = root / "review_decisions.json"
            write_json(
                decisions_file,
                {
                    "schema_version": "talkcut.review_decisions/v1",
                    "manifest_sha256": dash_res["results"][0]["manifest_sha256"],
                    "reviewer": "qa-human",
                    "reviewed_at": "2026-11-30T02:00:00+08:00",
                    "decisions": [
                        {
                            "clip_id": "default",
                            "project_id": project.id,
                            "cut_name": "default",
                            "human_review": "approved",
                            "checklist": {
                                "visual_clean": True,
                                "audio_clean": True,
                                "camera_natural": True,
                                "copy_accurate": True,
                            },
                            "notes": "画面声音均通过",
                            "reviewed_at": "2026-11-30T02:00:00+08:00",
                        }
                    ],
                },
            )
            code_imp, imp_res, _ = _run_cli(
                [
                    "polish",
                    "dashboard",
                    project.id,
                    "--import-decisions",
                    str(decisions_file),
                    "--workspace",
                    str(ws_dir),
                    "--json",
                ]
            )
            self.assertEqual(code_imp, 0, msg=f"import-decisions failed: {imp_res}")
            self.assertEqual(imp_res["results"][0]["updated_count"], 1)
            self.assertEqual(read_json(manifest_path)["qc"]["human_review"]["status"], "approved")

            # 6. polish nle 接线校验（mock export_nle）
            with patch.object(
                cli.PolishOrchestrator,
                "export_nle",
                return_value={"ok": True, "exports": [{"format": "fcpxml", "path": str(root / "out.fcpxml")}]},
            ) as mock_nle:
                code_nle, nle_res, _ = _run_cli(
                    ["polish", "nle", project.id, "--format", "fcpxml,jianying", "--workspace", str(ws_dir), "--json"]
                )
            self.assertEqual(code_nle, 0, msg=f"polish nle failed: {nle_res}")
            self.assertEqual(mock_nle.call_args.kwargs["formats"], ["fcpxml", "jianying"])


class ReviewConfirmationServerV2Tests(unittest.TestCase):
    def test_media_source_range_206_and_open_studio_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wav_file = root / "analysis_16k.wav"
            wav_bytes = b"RIFF" + bytes(range(256))
            wav_file.write_bytes(wav_bytes)
            saved_edls: list[dict[str, Any]] = []

            server = cli._ReviewConfirmationServer(
                "<html><body>review</body></html>",
                saved_edls.append,
                media_path=wav_file,
                open_studio_handler=lambda payload: {
                    "ok": True,
                    "handoff": "studio",
                    "studio_command": "pe studio demo --open",
                },
            )
            server.start()
            try:
                base = server.url.rstrip("/")
                # 1. GET /media/source full 200
                with urllib.request.urlopen(f"{base}/media/source", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.headers.get("Accept-Ranges"), "bytes")
                    self.assertEqual(resp.read(), wav_bytes)

                # 2. GET /media/source HTTP 206 Range
                req_range = urllib.request.Request(
                    f"{base}/media/source",
                    headers={"Range": "bytes=10-49"},
                )
                with urllib.request.urlopen(req_range, timeout=5) as resp:
                    self.assertEqual(resp.status, 206)
                    self.assertEqual(resp.headers.get("Content-Range"), f"bytes 10-49/{len(wav_bytes)}")
                    self.assertEqual(resp.read(), wav_bytes[10:50])

                # 3. 越界 Range 返回 416
                req_oob = urllib.request.Request(
                    f"{base}/media/source",
                    headers={"Range": "bytes=99999-100010"},
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req_oob, timeout=5)
                self.assertEqual(ctx.exception.code, 416)

                # 4. POST /open-studio 保存红线调整并触发确认退出
                edl_body = json.dumps({"rows": [{"id": "s1", "checked": True, "text": "hello"}]}).encode("utf-8")
                req_open = urllib.request.Request(
                    f"{base}/open-studio",
                    data=edl_body,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req_open, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    body = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(body["ok"])
                    self.assertEqual(body["handoff"], "studio")

                self.assertTrue(server.confirmed.wait(timeout=3))
                self.assertTrue(server.handoff_to_studio)
                self.assertEqual(len(saved_edls), 1)
                self.assertEqual(saved_edls[0]["rows"][0]["id"], "s1")
            finally:
                server.close()


if __name__ == "__main__":
    unittest.main()
