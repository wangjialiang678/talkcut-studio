from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from cutpoint_lab.asr_cache import CachingAsrRunner
from cutpoint_lab.dashscope import convert_dashscope_transcript
from cutpoint_lab.studio.asr_runner import (
    DEFAULT_ASR_MODEL,
    Qwen3AsrRunner,
    Video2mdAsrRunner,
    default_asr_runner,
)


class _FakeHttpResponse:
    def __init__(self, body: bytes):
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeHttpResponse:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None


class Qwen3AsrRunnerTests(unittest.TestCase):
    def test_group_a_qwen_audio_3_1_full_flow_with_vocab_diarization_confidence_and_speaker(self) -> None:
        calls: list[dict[str, Any]] = []
        poll_count = 0

        def fake_transport(req, timeout=None):
            nonlocal poll_count
            url = req.full_url
            headers = {k.lower(): v for k, v in req.header_items()}
            calls.append(
                {
                    "url": url,
                    "method": req.get_method(),
                    "headers": headers,
                    "data": req.data,
                }
            )
            if "/uploads?" in url:
                return _FakeHttpResponse(
                    json.dumps(
                        {
                            "data": {
                                "policy": "cG9saWN5",
                                "signature": "sig123",
                                "oss_access_key_id": "LTAI-test",
                                "upload_dir": "dashscope-instant/u1/2026-11-29/abc",
                                "upload_host": "https://dashscope-file-mgr.oss-cn-beijing.aliyuncs.com",
                                "x_oss_object_acl": "private",
                                "x_oss_forbid_overwrite": True,
                            }
                        }
                    ).encode("utf-8")
                )
            if "dashscope-file-mgr.oss-cn-beijing.aliyuncs.com" in url:
                return _FakeHttpResponse(b"")
            if "/services/audio/asr/transcription" in url:
                return _FakeHttpResponse(
                    json.dumps({"output": {"task_id": "task-qa31-001", "task_status": "PENDING"}}).encode("utf-8")
                )
            if "/tasks/task-qa31-001" in url:
                poll_count += 1
                if poll_count == 1:
                    return _FakeHttpResponse(
                        json.dumps({"output": {"task_id": "task-qa31-001", "task_status": "RUNNING"}}).encode("utf-8")
                    )
                return _FakeHttpResponse(
                    json.dumps(
                        {
                            "output": {
                                "task_id": "task-qa31-001",
                                "task_status": "SUCCEEDED",
                                "results": [
                                    {
                                        "subtask_status": "SUCCEEDED",
                                        "transcription_url": "https://result.example/qa31.json",
                                    }
                                ],
                            }
                        }
                    ).encode("utf-8")
                )
            if url == "https://result.example/qa31.json":
                return _FakeHttpResponse(
                    json.dumps(
                        {
                            "properties": {"original_duration_in_milliseconds": 1440},
                            "transcripts": [
                                {
                                    "channel_id": 0,
                                    "text": "欢迎使用阿里云。",
                                    "sentences": [
                                        {
                                            "sentence_id": 0,
                                            "speaker_id": 0,
                                            "begin_time": 0,
                                            "end_time": 1440,
                                            "text": "欢迎使用阿里云。",
                                            "words": [
                                                {
                                                    "begin_time": 0,
                                                    "end_time": 320,
                                                    "text": "欢迎",
                                                    "punctuation": "",
                                                    "confidence": 0.98,
                                                },
                                                {
                                                    "begin_time": 320,
                                                    "end_time": 640,
                                                    "text": "使用",
                                                    "punctuation": "",
                                                    "confidence": 0.85,
                                                },
                                                {
                                                    "begin_time": 640,
                                                    "end_time": 1440,
                                                    "text": "阿里云",
                                                    "punctuation": "。",
                                                    "confidence": 0.99,
                                                },
                                            ],
                                        }
                                    ],
                                }
                            ],
                        }
                    ).encode("utf-8")
                )
            raise AssertionError(f"unexpected URL: {url}")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            media = root / "demo.mp4"
            media.write_bytes(b"fake-mp4")
            env_file = root / ".env"
            env_file.write_text(
                "DASHSCOPE_API_KEY=sk-test-secret\nASR_BASE_VOCABULARY_ID=vocab-pes-123\n",
                encoding="utf-8",
            )

            def fake_extract(src: Path, dst: Path) -> Path:
                dst.write_bytes(b"fake-m4a-audio")
                return dst

            runner = Qwen3AsrRunner(
                env_file=env_file,
                poll_interval_seconds=0.0,
                transport=fake_transport,
                audio_extractor=fake_extract,
                sleep_fn=lambda _: None,
            )
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("DASHSCOPE_API_KEY", None)
                os.environ.pop("ASR_BASE_VOCABULARY_ID", None)
                os.environ.pop("ASR_DIARIZATION", None)
                converted = runner.transcribe(media, root / "asr", source_video=str(media))

            # 1. 验证 A 组提交请求格式：file_urls 数组 + diarization_enabled=True + vocabulary_id
            submit = next(c for c in calls if "/services/audio/asr/transcription" in c["url"])
            self.assertEqual(submit["headers"].get("x-dashscope-async"), "enable")
            self.assertEqual(submit["headers"].get("x-dashscope-ossresourceresolve"), "enable")
            submit_body = json.loads(submit["data"].decode("utf-8"))
            self.assertEqual(submit_body["model"], "qwen-audio-3.1-asr-flash-filetrans")
            self.assertEqual(submit_body["model"], DEFAULT_ASR_MODEL)
            self.assertEqual(
                submit_body["input"],
                {"file_urls": ["oss://dashscope-instant/u1/2026-11-29/abc/audio.m4a"]},
            )
            self.assertEqual(
                submit_body["parameters"],
                {
                    "channel_id": [0],
                    "diarization_enabled": True,
                    "vocabulary_id": "vocab-pes-123",
                },
            )

            # 2. 验证转换结果：透传词级 confidence 与句级 speaker_id，并落盘 dashscope-asr-transcript.json
            transcript = converted["transcript"]
            self.assertEqual(transcript["duration_ms"], 1440)
            seg = transcript["segments"][0]
            self.assertEqual(seg["speaker_id"], "0")
            tokens = seg["tokens"]
            self.assertEqual([t["text"] for t in tokens], ["欢迎", "使用", "阿里云。"])
            self.assertEqual([t["confidence"] for t in tokens], [0.98, 0.85, 0.99])
            self.assertTrue((root / "asr" / "dashscope-asr-transcript.json").exists())

    def test_group_a_diarization_disabled_by_env_or_arg(self) -> None:
        submitted_payloads: list[dict[str, Any]] = []

        def fake_transport(req, timeout=None):
            if "/services/audio/asr/transcription" in req.full_url:
                submitted_payloads.append(json.loads(req.data.decode("utf-8")))
                return _FakeHttpResponse(json.dumps({"output": {"task_id": "task-d"}}).encode("utf-8"))
            raise AssertionError(f"unexpected URL: {req.full_url}")

        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text("DASHSCOPE_API_KEY=sk-test\n", encoding="utf-8")

            runner_env = Qwen3AsrRunner(env_file=env_file, transport=fake_transport)
            with patch.dict(os.environ, {"ASR_DIARIZATION": "false"}, clear=False):
                os.environ.pop("ASR_BASE_VOCABULARY_ID", None)
                runner_env._submit_task("oss://bucket/a.m4a", "sk-test")

            runner_arg = Qwen3AsrRunner(
                env_file=env_file,
                diarization_enabled=False,
                transport=fake_transport,
            )
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("ASR_DIARIZATION", None)
                os.environ.pop("ASR_BASE_VOCABULARY_ID", None)
                runner_arg._submit_task("oss://bucket/b.m4a", "sk-test")

        self.assertFalse(submitted_payloads[0]["parameters"]["diarization_enabled"])
        self.assertNotIn("vocabulary_id", submitted_payloads[0]["parameters"])
        self.assertFalse(submitted_payloads[1]["parameters"]["diarization_enabled"])

    def test_group_b_qwen3_asr_fallback_compatibility(self) -> None:
        calls: list[dict[str, Any]] = []
        poll_count = 0

        def fake_transport(req, timeout=None):
            nonlocal poll_count
            url = req.full_url
            headers = {k.lower(): v for k, v in req.header_items()}
            calls.append(
                {
                    "url": url,
                    "method": req.get_method(),
                    "headers": headers,
                    "data": req.data,
                }
            )
            if "/uploads?" in url:
                return _FakeHttpResponse(
                    json.dumps(
                        {
                            "data": {
                                "policy": "cG9saWN5",
                                "signature": "sig123",
                                "oss_access_key_id": "LTAI-test",
                                "upload_dir": "dashscope-instant/u1/2026-11-29/abc",
                                "upload_host": "https://dashscope-file-mgr.oss-cn-beijing.aliyuncs.com",
                                "x_oss_object_acl": "private",
                                "x_oss_forbid_overwrite": True,
                            }
                        }
                    ).encode("utf-8")
                )
            if "dashscope-file-mgr.oss-cn-beijing.aliyuncs.com" in url:
                return _FakeHttpResponse(b"")
            if "/services/audio/asr/transcription" in url:
                return _FakeHttpResponse(
                    json.dumps({"output": {"task_id": "task-qwen3-001", "task_status": "PENDING"}}).encode("utf-8")
                )
            if "/tasks/task-qwen3-001" in url:
                poll_count += 1
                if poll_count == 1:
                    return _FakeHttpResponse(
                        json.dumps({"output": {"task_id": "task-qwen3-001", "task_status": "RUNNING"}}).encode("utf-8")
                    )
                return _FakeHttpResponse(
                    json.dumps(
                        {
                            "output": {
                                "task_id": "task-qwen3-001",
                                "task_status": "SUCCEEDED",
                                "result": {"transcription_url": "https://result.example/qwen3.json"},
                            }
                        }
                    ).encode("utf-8")
                )
            if url == "https://result.example/qwen3.json":
                return _FakeHttpResponse(
                    json.dumps(
                        {
                            "audio_info": {"format": "m4a", "sample_rate": 16000},
                            "transcripts": [
                                {
                                    "channel_id": 0,
                                    "text": "欢迎使用阿里云。",
                                    "sentences": [
                                        {
                                            "sentence_id": 0,
                                            "begin_time": 0,
                                            "end_time": 1440,
                                            "text": "欢迎使用阿里云。",
                                            "words": [
                                                {"begin_time": 0, "end_time": 160, "text": "欢", "punctuation": ""},
                                                {"begin_time": 160, "end_time": 320, "text": "迎", "punctuation": ""},
                                                # 零时长单字不应被丢弃
                                                {"begin_time": 320, "end_time": 320, "text": "使", "punctuation": ""},
                                                {"begin_time": 1120, "end_time": 1440, "text": "云", "punctuation": "。"},
                                            ],
                                        }
                                    ],
                                }
                            ],
                        }
                    ).encode("utf-8")
                )
            raise AssertionError(f"unexpected URL: {url}")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            media = root / "demo.mp4"
            media.write_bytes(b"fake-mp4")
            env_file = root / ".env"
            env_file.write_text("DASHSCOPE_API_KEY=sk-test-secret\n", encoding="utf-8")

            def fake_extract(src: Path, dst: Path) -> Path:
                dst.write_bytes(b"fake-m4a-audio")
                return dst

            runner = Qwen3AsrRunner(
                model="qwen3-asr-flash-filetrans",
                env_file=env_file,
                poll_interval_seconds=0.0,
                transport=fake_transport,
                audio_extractor=fake_extract,
                sleep_fn=lambda _: None,
            )
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("DASHSCOPE_API_KEY", None)
                converted = runner.transcribe(media, root / "asr", source_video=str(media))

            # 1. 验证 B 组提交请求格式：单对象 file_url + 必需请求头 + enable_words=True
            submit = next(c for c in calls if "/services/audio/asr/transcription" in c["url"])
            self.assertEqual(submit["headers"].get("x-dashscope-async"), "enable")
            self.assertEqual(submit["headers"].get("x-dashscope-ossresourceresolve"), "enable")
            submit_body = json.loads(submit["data"].decode("utf-8"))
            self.assertEqual(submit_body["model"], "qwen3-asr-flash-filetrans")
            self.assertEqual(
                submit_body["input"],
                {"file_url": "oss://dashscope-instant/u1/2026-11-29/abc/audio.m4a"},
            )
            self.assertTrue(submit_body["parameters"]["enable_words"])
            self.assertTrue(submit_body["parameters"]["enable_itn"])

            # 2. 验证转换结果：保留零时长单字，并回退 duration_ms=1440
            transcript = converted["transcript"]
            self.assertEqual(transcript["duration_ms"], 1440)
            tokens = transcript["segments"][0]["tokens"]
            self.assertEqual([t["text"] for t in tokens], ["欢", "迎", "使", "云。"])
            self.assertEqual((tokens[2]["start_ms"], tokens[2]["end_ms"]), (320, 321))
            self.assertTrue((root / "asr" / "dashscope-asr-transcript.json").exists())

    def test_default_asr_runner_switches_with_env_model(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text("", encoding="utf-8")
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("ASR_MODEL", None)
                runner = default_asr_runner(env_file=env_file)
                self.assertIsInstance(runner, Qwen3AsrRunner)
                self.assertEqual(runner.model, DEFAULT_ASR_MODEL)

            with patch.dict(os.environ, {"ASR_MODEL": "fun-asr"}, clear=False):
                with patch("cutpoint_lab.studio.asr_runner.resolve_mp4md_binary", return_value=Path("/tmp/mp4-md")):
                    fallback = default_asr_runner(env_file=env_file)
                    self.assertIsInstance(fallback, Video2mdAsrRunner)

    def test_cache_namespace_isolates_qwen3_from_legacy_fun_asr_cache(self) -> None:
        class _DummyRunner:
            def __init__(self, label: str, namespace: str | None = None):
                self.label = label
                self.cache_namespace = namespace
                self.calls = 0

            def transcribe(self, media_path: Path, run_root: Path, *, source_video: str):
                self.calls += 1
                return convert_dashscope_transcript(
                    {
                        "transcripts": [
                            {
                                "sentences": [
                                    {
                                        "sentence_id": 1,
                                        "begin_time": 0,
                                        "end_time": 500,
                                        "text": self.label,
                                        "words": [{"begin_time": 0, "end_time": 500, "text": self.label}],
                                    }
                                ]
                            }
                        ]
                    },
                    source_video=source_video,
                )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            media = root / "clip.wav"
            media.write_bytes(b"same-audio-bytes")
            cache_dir = root / "cache"

            legacy = CachingAsrRunner(_DummyRunner("fun-asr-text", namespace=None), cache_dir)
            qwen3 = CachingAsrRunner(_DummyRunner("qwen3-text", namespace=DEFAULT_ASR_MODEL), cache_dir)

            r1 = legacy.transcribe(media, root / "r1", source_video=str(media))
            r2 = qwen3.transcribe(media, root / "r2", source_video=str(media))
            r3 = qwen3.transcribe(media, root / "r3", source_video=str(media))

            self.assertEqual(r1["transcript"]["segments"][0]["text"], "fun-asr-text")
            self.assertEqual(r2["transcript"]["segments"][0]["text"], "qwen3-text")
            self.assertEqual(r3["cache"], "hit")
            self.assertEqual(qwen3.inner.calls, 1)


if __name__ == "__main__":
    unittest.main()
