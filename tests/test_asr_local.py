"""双模本地 ASR（asr_local.py + plugins/asr_local/）单元与子进程协议测试。"""

from __future__ import annotations

import array
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
import wave
from pathlib import Path
from unittest import mock

from cutpoint_lab.asr_local import (
    LocalSubprocessAsrRunner,
    aggregate_words_to_segments,
    convert_local_transcript,
    resolve_hotwords,
    resolve_local_engine,
    write_hotwords_artifacts,
)
from cutpoint_lab.io import load_transcript
from cutpoint_lab.plugin_runner import PluginExitCode, run_plugin
from cutpoint_lab.quality.corrections import CorrectionSet

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_dummy_wav(path: Path, *, duration_s: float = 0.5, sr: int = 16000) -> Path:
    n = int(sr * duration_s)
    samples = array.array("h", [1000 if (i // 20) % 2 == 0 else -1000 for i in range(n)])
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(samples.tobytes())
    return path


class AsrLocalCoreTests(unittest.TestCase):
    def test_engine_resolution_by_platform(self) -> None:
        self.assertEqual(
            resolve_local_engine("auto", platform_name="darwin", machine_name="arm64"),
            "mlx-qwen3",
        )
        self.assertEqual(
            resolve_local_engine("auto", platform_name="darwin", machine_name="x86_64"),
            "sherpa-paraformer",
        )
        self.assertEqual(
            resolve_local_engine("auto", platform_name="linux", machine_name="x86_64"),
            "sherpa-paraformer",
        )
        # 非 Apple Silicon 强选 mlx-qwen3 立即报错
        with self.assertRaisesRegex(RuntimeError, "sherpa-paraformer"):
            resolve_local_engine("mlx-qwen3", platform_name="linux", machine_name="x86_64")

    def test_convert_local_transcript_sanitizes_zero_len_tokens_and_aggregates_segments(self) -> None:
        raw = {
            "schema_version": "local-asr-raw/v1",
            "engine": "mlx-qwen3",
            "model": "0.6b-8bit",
            "language": "zh",
            "duration_ms": 12000,
            "vad_intervals": [{"start_ms": 100, "end_ms": 11500, "confidence": 0.96}],
            "speaker_turns": [
                {"speaker_id": "0", "start_ms": 0, "end_ms": 4000},
                {"speaker_id": "1", "start_ms": 4000, "end_ms": 12000},
            ],
            "words": [
                # 1. 终结标点断句 + end_ms == start_ms 自动补 +1ms
                {"text": "大家", "start_ms": 100, "end_ms": 100, "confidence": 0.94, "punctuation": ""},
                {"text": "好", "start_ms": 200, "end_ms": 450, "confidence": 0.96, "punctuation": "。"},
                {"text": "   ", "start_ms": 460, "end_ms": 500, "punctuation": ""},  # 空词过滤
                # 2. <8 字遇到 >450ms 停顿不拆，直到说话人切换强制分句
                {"text": "我们", "start_ms": 600, "end_ms": 900, "punctuation": ""},
                {"text": "今天", "start_ms": 1500, "end_ms": 1900, "punctuation": ""},
                {"text": "聊", "start_ms": 2000, "end_ms": 2300, "punctuation": ""},
                {"text": "AI", "start_ms": 2350, "end_ms": 2600, "punctuation": ""},
                {"text": "Agent", "start_ms": 2650, "end_ms": 3000, "punctuation": ""},
                # 说话人切换到 speaker 1，强制分句；随后累计 >=8 字遇 >450ms 停顿切分
                {"text": "其实", "start_ms": 4100, "end_ms": 4300, "punctuation": ""},
                {"text": "这个", "start_ms": 4300, "end_ms": 4500, "punctuation": ""},
                {"text": "架构", "start_ms": 4500, "end_ms": 4800, "punctuation": ""},
                {"text": "最核心", "start_ms": 4800, "end_ms": 5200, "punctuation": ""},
                {"text": "的问题", "start_ms": 5200, "end_ms": 5500, "punctuation": ""},
                {"text": "在这里", "start_ms": 6200, "end_ms": 6600, "punctuation": "！"},
            ],
        }
        converted = convert_local_transcript(raw, source_video="demo.mp4")
        tr = load_transcript(converted["transcript"])
        self.assertEqual(len(tr.segments), 4)
        self.assertEqual(tr.segments[0].id, "sentence_0001")
        self.assertEqual(tr.segments[0].text, "大家好。")
        # 零时长单字自动补齐 end_ms = start_ms + 1，全部通过 is_valid
        self.assertEqual(tr.segments[0].tokens[0].end_ms, 101)
        self.assertTrue(all(t.is_valid for seg in tr.segments for t in seg.tokens))

        # 英文相邻词间自动补空格，且说话人切换精确分句
        self.assertEqual(tr.segments[1].text, "我们今天聊AI Agent")
        self.assertEqual(tr.segments[1].speaker_id, "0")
        self.assertEqual(tr.segments[2].speaker_id, "1")
        self.assertEqual(tr.segments[2].text, "其实这个架构最核心的问题")
        self.assertEqual(tr.segments[3].text, "在这里！")

        # 无标点长流靠 45 字软上限 + 逗号/硬上限 65 字兜底防巨句
        long_words = [
            {"text": "测试词组", "start_ms": i * 200, "end_ms": i * 200 + 180, "punctuation": "，" if i == 12 else ""}
            for i in range(25)
        ]
        long_segs = aggregate_words_to_segments(long_words, max_segment_chars=45)
        self.assertGreaterEqual(len(long_segs), 2)

        # 空词列表抛明确异常
        with self.assertRaisesRegex(ValueError, "未识别到有效人声"):
            convert_local_transcript({"words": []})

    def test_hotwords_resolution_and_engine_artifact_generation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vocab_txt = root / "vocab.txt"
            vocab_txt.write_text("# comment\n超脑孵化器 3.0\nAntigravity\n", encoding="utf-8")
            corr_path = root / "corrections.json"
            cset = CorrectionSet()
            cset.add_pair("千问", "Qwen3", is_term=True)
            cset.add_pair("那个", "那", is_term=False)
            cset.save(corr_path)

            hw = resolve_hotwords(vocab_txt, corrections_path=corr_path)
            terms = [t for t, _ in hw]
            self.assertIn("超脑孵化器", terms)
            self.assertIn("Antigravity", terms)
            self.assertIn("Qwen3", terms)
            self.assertNotIn("那", terms)

            arts_para = write_hotwords_artifacts(hw, "sherpa-paraformer", root / "run_para")
            self.assertTrue(Path(arts_para["hotwords_json"]).is_file())
            self.assertTrue(Path(arts_para["hotwords_txt"]).is_file())
            txt_content = Path(arts_para["hotwords_txt"]).read_text(encoding="utf-8")
            self.assertIn("超脑孵化器 :2.0", txt_content)

            arts_mlx = write_hotwords_artifacts(hw, "mlx-qwen3", root / "run_mlx")
            hw_json = json.loads(Path(arts_mlx["hotwords_json"]).read_text(encoding="utf-8"))
            self.assertIn("超脑孵化器", hw_json["context"])

    def test_cache_namespace_isolation_and_runner_reuses_analysis_wav_and_hf_mirror(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_repo = root / "repo"
            plug_dir = fake_repo / "plugins" / "asr_local"
            plug_dir.mkdir(parents=True)
            (plug_dir / "plugin.toml").write_text(
                '[plugin]\nname = "asr_local"\nversion = "1.0.0"\nentry = "asr_local_worker.py"\n',
                encoding="utf-8",
            )
            mock_worker = textwrap.dedent(
                """\
                from __future__ import annotations
                import argparse, json, os, sys
                from pathlib import Path
                p = argparse.ArgumentParser()
                p.add_argument("--action", default="transcribe")
                p.add_argument("--in", dest="in_path")
                p.add_argument("--out", dest="out_path")
                args = p.parse_args()
                req = json.loads(Path(args.in_path).read_text(encoding="utf-8"))
                print(json.dumps({"event": "progress", "pct": 50, "stage": "transcribe", "msg": "working"}), flush=True)
                payload = {
                    "schema_version": "talkcut.plugin_res/v1",
                    "ok": True,
                    "plugin": "asr_local",
                    "action": args.action,
                    "exit_code": 0,
                    "data": {
                        "schema_version": "local-asr-raw/v1",
                        "engine": req["params"]["engine"],
                        "model": req["params"]["model"],
                        "duration_ms": 1500,
                        "vad_intervals": [{"start_ms": 100, "end_ms": 1200}],
                        "speaker_turns": [],
                        "words": [
                            {"text": "你好", "start_ms": 100, "end_ms": 500, "punctuation": "，"},
                            {"text": os.environ.get("HF_ENDPOINT", ""), "start_ms": 600, "end_ms": 1100, "punctuation": "。"},
                        ],
                        "echo_wav": req["params"]["wav"],
                    },
                    "warnings": [],
                    "error": None,
                }
                Path(args.out_path).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
                sys.exit(0)
                """
            )
            (plug_dir / "asr_local_worker.py").write_text(mock_worker, encoding="utf-8")

            analysis_wav = _make_dummy_wav(root / "analysis_16k.wav")
            media_mp4 = root / "video.mp4"
            media_mp4.write_bytes(b"not-a-real-mp4")

            progress_events: list[dict] = []
            runner = LocalSubprocessAsrRunner(
                engine="sherpa-paraformer",
                model="paraformer-zh-2023-09-14-int8",
                diarize=True,
                repo_root=fake_repo,
                python_executable=sys.executable,
                on_progress=progress_events.append,
            )
            self.assertEqual(runner.cache_namespace, "local-sherpa-paraformer-paraformer-zh-2023-09-14-int8-diarize")
            runner_no_diar = LocalSubprocessAsrRunner(engine="sherpa-paraformer", diarize=False)
            self.assertNotEqual(runner.cache_namespace, runner_no_diar.cache_namespace)

            clean_env = {k: v for k, v in os.environ.items() if k not in {"HF_ENDPOINT", "TALKCUT_MIRROR", "CUTPOINT_PLUGIN_PYTHON_ASR_LOCAL"}}
            with mock.patch.dict(os.environ, clean_env, clear=True):
                res = runner.transcribe(
                    media_mp4,
                    root / "run",
                    source_video=str(media_mp4),
                    analysis_wav=analysis_wav,
                )

            # 直接复用 analysis_16k.wav，未触发 ffmpeg 解码假 mp4，且自动注入 hf-mirror
            raw_written = json.loads((root / "run" / "local-asr-raw.json").read_text(encoding="utf-8"))
            self.assertEqual(raw_written["data"]["echo_wav"], str(analysis_wav))
            self.assertIn("https://hf-mirror.com", res["transcript"]["segments"][0]["text"])
            self.assertEqual(len(progress_events), 1)
            self.assertEqual(progress_events[0]["pct"], 50)

    def test_real_worker_plugin_protocol_probe_and_exit_codes(self) -> None:
        """真实调度仓库 plugins/asr_local/asr_local_worker.py 验证 --in/--out、NDJSON 与退出码 0/2/10/11 契约。"""

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = dict(os.environ)
            env["CUTPOINT_PLUGIN_PYTHON_ASR_LOCAL"] = sys.executable

            # 1. probe 零重依赖直接成功（exit 0 + NDJSON 进度）
            progress: list[dict] = []
            with mock.patch.dict(os.environ, env, clear=True):
                res = run_plugin(
                    "asr_local",
                    ["--action", "probe"],
                    input_payload={"action": "probe", "params": {"cache_dir": str(root / "cache")}},
                    output_path=root / "probe_out.json",
                    on_progress=progress.append,
                    repo_root=REPO_ROOT,
                )
            self.assertTrue(res.ok)
            self.assertEqual(res.exit_code, int(PluginExitCode.OK))
            self.assertGreaterEqual(len(progress), 1)
            assert res.output_data is not None
            self.assertIn("default_engine", res.output_data["data"])

            # 2. 缺少 wav 参数 -> 退出码 2 (BAD_ARGS)
            with mock.patch.dict(os.environ, env, clear=True):
                bad_res = run_plugin(
                    "asr_local",
                    ["--action", "transcribe"],
                    input_payload={"action": "transcribe", "params": {"engine": "sherpa-paraformer"}},
                    output_path=root / "bad_out.json",
                    repo_root=REPO_ROOT,
                )
            self.assertFalse(bad_res.ok)
            self.assertEqual(bad_res.exit_code, 2)
            self.assertEqual(bad_res.exit_category, PluginExitCode.BAD_ARGS)

            # 3. 缺重依赖或硬件不兼容 -> 退出码 10 (MISSING_DEP)
            dummy_wav = _make_dummy_wav(root / "sample.wav")
            worker_script = REPO_ROOT / "plugins" / "asr_local" / "asr_local_worker.py"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(worker_script),
                    "--action",
                    "transcribe",
                    "--engine",
                    "sherpa-paraformer",
                    "--wav",
                    str(dummy_wav),
                    "--out",
                    str(root / "dep_out.json"),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env={**os.environ, "HF_HUB_OFFLINE": "1", "TALKCUT_OFFLINE": "1"},
            )
            # 在无 sherpa_onnx 的纯净主环境返 10；若已装 sherpa_onnx 则离线缺模型返 11
            self.assertIn(proc.returncode, (10, 11))


if __name__ == "__main__":
    unittest.main()
