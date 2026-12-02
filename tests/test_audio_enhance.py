from __future__ import annotations

import ast
import hashlib
import json
import math
import os
from pathlib import Path
import random
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import wave


REPO_ROOT = Path(__file__).resolve().parents[1]
LAYER1_ROOT = REPO_ROOT / "src" / "cutpoint_lab"
WORKER_PATH = REPO_ROOT / "plugins" / "audio_enhance" / "worker.py"
BENCH_TMP_ROOT = Path(
    os.environ.get("TALKCUT_AUDIO_ENHANCE_TEST_TMPDIR")
    or os.environ.get("TMPDIR")
    or "/tmp/voice_enhance_bench/tests-write"
)
SAMPLE_RATE = 48_000
FORBIDDEN_LAYER1_MODULES = frozenset(
    {
        "torch",
        "torchaudio",
        "torchvision",
        "df",
        "soundfile",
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


def _import_roots(tree: ast.AST) -> set[str]:
    """收集静态导入和常见别名形式的字面量动态导入根包名。"""
    roots: set[str] = set()
    importlib_aliases = {"importlib"}
    builtins_aliases = {"builtins"}
    dynamic_aliases = {"import_module", "__import__"}

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                roots.add(root)
                if alias.name == "importlib":
                    importlib_aliases.add(alias.asname or "importlib")
                elif alias.name == "builtins":
                    builtins_aliases.add(alias.asname or "builtins")
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots.add(node.module.split(".", 1)[0])
            if node.module == "importlib":
                for alias in node.names:
                    if alias.name == "import_module":
                        dynamic_aliases.add(alias.asname or alias.name)
            elif node.module == "builtins":
                for alias in node.names:
                    if alias.name == "__import__":
                        dynamic_aliases.add(alias.asname or alias.name)

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        is_dynamic = isinstance(node.func, ast.Name) and node.func.id in dynamic_aliases
        if isinstance(node.func, ast.Attribute):
            owner = node.func.value
            is_dynamic = (
                node.func.attr == "import_module"
                and isinstance(owner, ast.Name)
                and owner.id in importlib_aliases
            ) or (
                node.func.attr == "__import__"
                and isinstance(owner, ast.Name)
                and owner.id in builtins_aliases
            )
        if not is_dynamic:
            continue

        target = node.args[0] if node.args else next(
            (keyword.value for keyword in node.keywords if keyword.arg == "name"),
            None,
        )
        if isinstance(target, ast.Constant) and isinstance(target.value, str):
            roots.add(target.value.strip().lstrip(".").split(".", 1)[0])

    return roots


def _write_noisy_test_wav(path: Path, sample_count: int = SAMPLE_RATE + 1) -> None:
    """写入稳定噪声底和谐波人声段，样本数默认故意不对齐整秒。"""
    generator = random.Random(148_021)
    audio: list[int] = []
    noise_only_samples = sample_count // 4
    for index in range(sample_count):
        time_seconds = index / SAMPLE_RATE
        noise = generator.uniform(-0.035, 0.035)
        voice = 0.0
        if index >= noise_only_samples:
            voice = 0.18 * math.sin(2 * math.pi * 190 * time_seconds)
            voice += 0.07 * math.sin(2 * math.pi * 380 * time_seconds)
        value = max(-1.0, min(1.0, voice + noise))
        audio.append(round(value * 32_767))

    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(SAMPLE_RATE)
        writer.writeframes(struct.pack(f"<{len(audio)}h", *audio))


def _write_impulse_test_wav(path: Path, sample_count: int = SAMPLE_RATE * 3) -> int:
    """写入留足滤镜预热时间的单脉冲，返回脉冲样本位置。"""
    impulse_index = SAMPLE_RATE * 3 // 2
    audio = [0] * sample_count
    audio[impulse_index] = 24_000
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(SAMPLE_RATE)
        writer.writeframes(struct.pack(f"<{len(audio)}h", *audio))
    return impulse_index


def _write_noise_assessment_wav(path: Path, *, noise_amplitude: float) -> None:
    """写入 0.5 秒底噪及 1.5 秒人声，供 10ms RMS 分位数评估。"""
    generator = random.Random(19_837)
    sample_count = SAMPLE_RATE * 2
    speech_start = SAMPLE_RATE // 4
    samples: list[int] = []
    for index in range(sample_count):
        seconds = index / SAMPLE_RATE
        noise = generator.uniform(-noise_amplitude, noise_amplitude)
        voice = 0.0
        if index >= speech_start:
            voice = 0.20 * math.sin(2 * math.pi * 217 * seconds)
        samples.append(round(max(-1.0, min(1.0, voice + noise)) * 32_767))

    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(SAMPLE_RATE)
        writer.writeframes(struct.pack(f"<{len(samples)}h", *samples))


def _read_mono_pcm(path: Path) -> tuple[int, list[float]]:
    with wave.open(str(path), "rb") as reader:
        if reader.getnchannels() != 1:
            raise AssertionError(f"预期单声道 WAV，实际为 {reader.getnchannels()} 声道")
        sample_rate = reader.getframerate()
        width = reader.getsampwidth()
        raw = reader.readframes(reader.getnframes())

    if width == 1:
        values = [((sample[0] - 128) / 128.0) for sample in raw]
    elif width == 2:
        integers = struct.unpack(f"<{len(raw) // 2}h", raw)
        values = [value / 32_768.0 for value in integers]
    elif width == 3:
        values = [
            int.from_bytes(raw[offset : offset + 3], "little", signed=True) / 8_388_608.0
            for offset in range(0, len(raw), 3)
        ]
    elif width == 4:
        integers = struct.unpack(f"<{len(raw) // 4}i", raw)
        values = [value / 2_147_483_648.0 for value in integers]
    else:
        raise AssertionError(f"不支持检查 {width} 字节 PCM")
    return sample_rate, values


def _rms(samples: list[float]) -> float:
    return math.sqrt(sum(sample * sample for sample in samples) / max(1, len(samples)))


def _first_audible_ms(media_path: Path, ffmpeg: str, *, threshold_db: float = -45.0) -> int:
    """补齐容器 t=0 后找出首个超过阈值的 10ms PCM 窗口。"""
    with tempfile.TemporaryDirectory(prefix="audible-onset-") as tmp:
        wav_path = Path(tmp) / "aligned.wav"
        subprocess.run(
            [
                ffmpeg,
                "-nostdin",
                "-v",
                "error",
                "-i",
                str(media_path),
                "-map",
                "0:a:0",
                "-af",
                "aresample=async=1:first_pts=0",
                "-ac",
                "1",
                "-ar",
                "16000",
                "-c:a",
                "pcm_s16le",
                str(wav_path),
            ],
            check=True,
            capture_output=True,
            timeout=30,
        )
        sample_rate, samples = _read_mono_pcm(wav_path)

    frame_samples = sample_rate // 100
    threshold = 10 ** (threshold_db / 20)
    for offset in range(0, len(samples), frame_samples):
        frame = samples[offset : offset + frame_samples]
        if frame and _rms(frame) >= threshold:
            return round(offset * 1000 / sample_rate)
    raise AssertionError(f"{media_path} 未检测到超过 {threshold_db} dBFS 的音频")


class AudioEnhancePluginTests(unittest.TestCase):
    def test_layer1_stays_free_of_heavy_static_and_dynamic_imports(self) -> None:
        py_files = sorted(LAYER1_ROOT.rglob("*.py"))
        self.assertTrue(py_files, "Layer 1 源码目录应存在 Python 文件")

        violations: list[str] = []
        for path in py_files:
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            except SyntaxError as exc:
                self.fail(f"Layer 1 AST 解析失败 {path.relative_to(REPO_ROOT)}:{exc.lineno}")
            forbidden = _import_roots(tree) & FORBIDDEN_LAYER1_MODULES
            violations.extend(
                f"{path.relative_to(REPO_ROOT)} 引入禁止依赖 {module}"
                for module in sorted(forbidden)
            )

        self.assertEqual(violations, [], "Layer 1 零重依赖门禁失败:\n" + "\n".join(violations))

    def test_noise_assessment_reports_percentiles_and_recommends_only_when_needed(self) -> None:
        sys.path.insert(0, str(REPO_ROOT / "src"))
        from cutpoint_lab.audio_enhance import assess_ambient_noise

        BENCH_TMP_ROOT.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="assessment-", dir=BENCH_TMP_ROOT) as tmp:
            noisy_path = Path(tmp) / "noisy.wav"
            clean_path = Path(tmp) / "clean.wav"
            _write_noise_assessment_wav(noisy_path, noise_amplitude=0.05)
            _write_noise_assessment_wav(clean_path, noise_amplitude=0.003)

            noisy = assess_ambient_noise(noisy_path)
            clean = assess_ambient_noise(clean_path)

        self.assertTrue(noisy["noisy"])
        self.assertEqual(noisy["recommended_mode"], "deepfilter")
        self.assertGreater(noisy["p10_db"], -38.0)
        self.assertLess(noisy["snr_proxy_db"], 24.0)
        self.assertIsInstance(noisy["reason"], str)
        self.assertTrue(noisy["reason"].strip())
        self.assertFalse(clean["noisy"])
        self.assertEqual(clean["recommended_mode"], "off")
        self.assertLessEqual(clean["p10_db"], -38.0)
        self.assertGreaterEqual(clean["snr_proxy_db"], 24.0)
        self.assertIsInstance(clean["p90_db"], (int, float))

    def test_audio_enhance_off_and_clean_auto_are_no_op(self) -> None:
        sys.path.insert(0, str(REPO_ROOT / "src"))
        from cutpoint_lab.audio_enhance import enhance_media_audio

        with tempfile.TemporaryDirectory(prefix="no-op-") as tmp:
            source = Path(tmp) / "source.wav"
            output = Path(tmp) / "output.wav"
            source.write_bytes(b"source audio fixture")

            off = enhance_media_audio(source, output, mode="off")
            self.assertEqual(off["status"], "skipped")
            self.assertFalse(output.exists())

            with mock.patch(
                "cutpoint_lab.audio_enhance.assess_ambient_noise",
                return_value={
                    "p10_db": -52.0,
                    "p90_db": -16.0,
                    "snr_proxy_db": 36.0,
                    "noisy": False,
                    "recommended_mode": "off",
                    "reason": "录音环境较干净，无需降噪。",
                },
            ) as assessment:
                automatic = enhance_media_audio(source, output, mode="auto")

        self.assertEqual(automatic["status"], "skipped")
        self.assertEqual(automatic["skipped_reason"], "clean_audio")
        self.assertFalse(output.exists())
        assessment.assert_called_once_with(source.resolve(), timeout_seconds=300)

    def test_cli_exposes_standalone_enhancement_and_optional_export_denoise(self) -> None:
        sys.path.insert(0, str(REPO_ROOT / "src"))
        from cutpoint_lab.cli import _build_parser

        parser = _build_parser()
        standalone = parser.parse_args(
            [
                "enhance-audio",
                "input.mp4",
                "--out",
                "output.mp4",
                "--mode",
                "clearervoice",
                "--mix",
                "0.75",
                "--no-polish-eq",
                "--json",
            ]
        )
        self.assertEqual(standalone.command, "enhance-audio")
        self.assertEqual(standalone.mode, "clearervoice")
        self.assertEqual(standalone.mix, 0.75)
        self.assertFalse(standalone.polish_eq)

        probe = parser.parse_args(["enhance-audio", "input.mp4", "--probe-only", "--json"])
        self.assertTrue(probe.probe_only)
        self.assertIsNone(probe.out)

        default_export = parser.parse_args(["export", "project", "--json"])
        configured_export = parser.parse_args(
            ["export", "project", "--denoise", "auto", "--denoise-mix", "0.72", "--json"]
        )
        self.assertEqual(default_export.denoise, "off")
        self.assertAlmostEqual(default_export.denoise_mix, 0.90)
        self.assertEqual(configured_export.denoise, "auto")
        self.assertAlmostEqual(configured_export.denoise_mix, 0.72)

    def test_layer1_audio_bridge_uses_only_stdlib_and_existing_core_modules(self) -> None:
        bridge_path = LAYER1_ROOT / "audio_enhance.py"
        self.assertTrue(bridge_path.is_file(), "Layer 1 音频增强桥接模块应存在")
        source = bridge_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(bridge_path))
        first_statement = tree.body[0]
        self.assertIsInstance(first_statement, ast.ImportFrom)
        self.assertEqual(first_statement.module, "__future__")
        self.assertEqual([alias.name for alias in first_statement.names], ["annotations"])
        forbidden = _import_roots(tree) & FORBIDDEN_LAYER1_MODULES
        self.assertEqual(forbidden, set(), f"桥接模块引入 Layer 2 重依赖: {sorted(forbidden)}")
        self.assertIn("from .features import", source)

    def test_run_export_keeps_handoff_hash_current_and_leaves_default_off(self) -> None:
        if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
            self.skipTest("该导出集成测试需要 ffmpeg 和 ffprobe")

        sys.path.insert(0, str(REPO_ROOT / "src"))
        from cutpoint_lab.cli import run_export
        from cutpoint_lab.io import read_json, write_json
        from cutpoint_lab.studio.workspace import Workspace

        with tempfile.TemporaryDirectory(prefix="export-denoise-") as tmp:
            root = Path(tmp)
            source = root / "source.mp4"
            subprocess.run(
                [
                    shutil.which("ffmpeg") or "ffmpeg",
                    "-nostdin",
                    "-v",
                    "error",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=size=160x120:rate=25:duration=2",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440:sample_rate=48000:duration=2",
                    "-c:v",
                    "mpeg4",
                    "-q:v",
                    "5",
                    "-c:a",
                    "aac",
                    "-ar",
                    "48000",
                    "-shortest",
                    str(source),
                ],
                check=True,
                capture_output=True,
                timeout=30,
            )

            workspace = Workspace(root / "workspace")

            def ready_project(name: str):
                project = workspace.create_project(name, source_path=source, imported_via="test")
                write_json(
                    project.transcript_path,
                    {
                        "source_video": str(source),
                        "duration_ms": 2_000,
                        "selected_segment_ids": ["sentence_0001"],
                        "segments": [
                            {
                                "id": "sentence_0001",
                                "start_ms": 0,
                                "end_ms": 2_000,
                                "text": "测试口播。",
                                "tokens": [
                                    {"text": "测试口播。", "start_ms": 0, "end_ms": 2_000}
                                ],
                            }
                        ],
                    },
                )
                project.write_edl(
                    "default",
                    {
                        "rows": [{"id": "sentence_0001", "checked": True, "text": "测试口播。"}],
                        "order": [],
                    },
                )
                return project

            default_project = ready_project("default-off")
            with mock.patch(
                "cutpoint_lab.cli.enhance_export_audio",
                side_effect=AssertionError("默认导出不应启动降噪插件"),
            ) as enhancer:
                default_result = run_export(default_project, strategy="token_padding")
            enhancer.assert_not_called()
            default_video = Path(default_result["outputs"]["video"])
            default_handoff = read_json(Path(default_result["outputs"]["handoff"]))
            self.assertEqual(
                default_handoff["fingerprints"]["edited_video_sha256"],
                hashlib.sha256(default_video.read_bytes()).hexdigest(),
            )
            self.assertNotIn("denoise", default_result["outputs"])

            denoised_project = ready_project("with-denoise")
            denoised_result = run_export(
                denoised_project,
                strategy="token_padding",
                denoise="ffmpeg",
            )
            denoised_video = Path(denoised_result["outputs"]["video"])
            denoised_handoff = read_json(Path(denoised_result["outputs"]["handoff"]))
            self.assertEqual(denoised_result["outputs"]["denoise"]["status"], "ok")
            self.assertEqual(
                denoised_handoff["fingerprints"]["edited_video_sha256"],
                hashlib.sha256(denoised_video.read_bytes()).hexdigest(),
            )

    def test_noisy_auto_uses_only_configured_lightweight_fallbacks(self) -> None:
        self.assertTrue(WORKER_PATH.is_file(), f"worker 文件不存在: {WORKER_PATH}")
        BENCH_TMP_ROOT.mkdir(parents=True, exist_ok=True)
        sys.path.insert(0, str(REPO_ROOT / "src"))
        from cutpoint_lab.audio_enhance import enhance_media_audio

        with tempfile.TemporaryDirectory(prefix="auto-fallback-", dir=BENCH_TMP_ROOT) as tmp:
            root = Path(tmp)
            source = root / "noisy.wav"
            output = root / "enhanced.wav"
            blockers = root / "blocked_modules"
            blockers.mkdir()
            for module in ("numpy", "soundfile", "torch"):
                (blockers / f"{module}.py").write_text(
                    "raise ImportError('heavy dependency blocked by test fixture')\n",
                    encoding="utf-8",
                )

            _write_noise_assessment_wav(source, noise_amplitude=0.05)
            wrapper = root / "python-no-site-packages"
            wrapper.write_text(
                "#!/bin/sh\n"
                f"PYTHONPATH={shlex.quote(str(blockers))} exec "
                f"{shlex.quote(sys.executable)} -S \"$@\"\n",
                encoding="utf-8",
            )
            wrapper.chmod(0o755)

            with mock.patch.dict(
                os.environ,
                {"CUTPOINT_PLUGIN_PYTHON_AUDIO_ENHANCE": str(wrapper)},
            ):
                result = enhance_media_audio(source, output, mode="auto", timeout_seconds=90)
                self.assertTrue(output.is_file())

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["requested_mode"], "auto")
        self.assertTrue(result["assessment"]["noisy"])
        self.assertEqual(result["mode"], "ffmpeg")
        self.assertEqual(
            [item["mode"] for item in result["fallbacks"]],
            ["deepfilter", "clearervoice"],
        )

    def test_exported_mp4_reuses_video_packets_and_keeps_audio_clock_aligned(self) -> None:
        ffmpeg = shutil.which("ffmpeg")
        ffprobe = shutil.which("ffprobe")
        self.assertTrue(ffmpeg, "该媒体集成测试需要 ffmpeg")
        self.assertTrue(ffprobe, "该媒体集成测试需要 ffprobe")
        sys.path.insert(0, str(REPO_ROOT / "src"))
        from cutpoint_lab.audio_enhance import enhance_media_audio

        with tempfile.TemporaryDirectory(prefix="mp4-mux-") as tmp:
            source = Path(tmp) / "source.mp4"
            output = Path(tmp) / "enhanced.mp4"
            subprocess.run(
                [
                    ffmpeg,
                    "-nostdin",
                    "-v",
                    "error",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=size=160x120:rate=25:duration=2",
                    "-itsoffset",
                    "0.144",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440:sample_rate=48000:duration=2",
                    "-c:v",
                    "mpeg4",
                    "-q:v",
                    "5",
                    "-c:a",
                    "aac",
                    "-ar",
                    "48000",
                    str(source),
                ],
                check=True,
                capture_output=True,
                timeout=30,
            )

            original_runner = sys.modules["cutpoint_lab.audio_enhance"]._run_command
            with mock.patch(
                "cutpoint_lab.audio_enhance._run_command", wraps=original_runner
            ) as run_command:
                result = enhance_media_audio(source, output, mode="ffmpeg", timeout_seconds=90)
            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["mode"], "ffmpeg")
            self.assertTrue(output.is_file())
            self.assertNotEqual(
                hashlib.sha256(source.read_bytes()).digest(),
                hashlib.sha256(output.read_bytes()).digest(),
            )
            remux_command = run_command.call_args_list[-1].args[0]
            self.assertEqual(
                remux_command[remux_command.index("-b:a") + 1],
                "256k",
                "MP4 重封装应将降噪音轨编码为 256 kb/s AAC",
            )

            def probe(path: Path) -> dict[str, object]:
                completed = subprocess.run(
                    [
                        ffprobe,
                        "-v",
                        "error",
                        "-show_streams",
                        "-show_packets",
                        "-show_data_hash",
                        "sha256",
                        "-of",
                        "json",
                        str(path),
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                return json.loads(completed.stdout)

            source_probe = probe(source)
            output_probe = probe(output)

            def streams_and_video_hashes(payload: dict[str, object]) -> tuple[list[dict[str, object]], list[str]]:
                streams = payload.get("streams")
                packets = payload.get("packets")
                self.assertIsInstance(streams, list)
                self.assertIsInstance(packets, list)
                stream_list = [item for item in streams if isinstance(item, dict)]
                video_index = next(item["index"] for item in stream_list if item.get("codec_type") == "video")
                audio = next(item for item in stream_list if item.get("codec_type") == "audio")
                self.assertEqual(audio.get("codec_name"), "aac")
                self.assertEqual(audio.get("sample_rate"), "48000")
                video_hashes = [
                    str(packet.get("data_hash"))
                    for packet in packets
                    if isinstance(packet, dict)
                    and packet.get("stream_index") == video_index
                    and packet.get("data_hash")
                ]
                return stream_list, video_hashes

            source_streams, source_video_hashes = streams_and_video_hashes(source_probe)
            output_streams, output_video_hashes = streams_and_video_hashes(output_probe)
            self.assertEqual(source_video_hashes, output_video_hashes, "MP4 视频包必须原样复用")
            source_video = next(stream for stream in source_streams if stream.get("codec_type") == "video")
            output_video = next(stream for stream in output_streams if stream.get("codec_type") == "video")
            source_audio = next(stream for stream in source_streams if stream.get("codec_type") == "audio")
            output_audio = next(stream for stream in output_streams if stream.get("codec_type") == "audio")
            for stream in (source_video, output_video, source_audio, output_audio):
                self.assertTrue(math.isfinite(float(stream["start_time"])))
            source_offset = float(source_audio["start_time"]) - float(source_video["start_time"])
            self.assertGreater(source_offset, 0.12, "测试输入应包含约 144ms 正音轨偏移")
            self.assertAlmostEqual(float(output_audio["start_time"]), 0.0, delta=0.02)
            source_audible_ms = _first_audible_ms(source, ffmpeg)
            output_audible_ms = _first_audible_ms(output, ffmpeg)
            self.assertLessEqual(
                abs(output_audible_ms - source_audible_ms),
                20,
                "输出首个有效声音相对画面起点应与原片相差不超过 20ms",
            )
            self.assertGreaterEqual(source_audible_ms, 120)
            self.assertLessEqual(source_audible_ms, 170)

    def test_ffmpeg_cli_reduces_noise_and_preserves_wav_contract(self) -> None:
        self.assertTrue(WORKER_PATH.is_file(), f"worker 文件不存在: {WORKER_PATH}")
        BENCH_TMP_ROOT.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="case-", dir=BENCH_TMP_ROOT) as tmp:
            work_dir = Path(tmp)
            input_path = work_dir / "input.wav"
            output_path = work_dir / "output.wav"
            _write_noisy_test_wav(input_path)

            process = subprocess.run(
                [
                    sys.executable,
                    str(WORKER_PATH),
                    "--in",
                    str(input_path),
                    "--out",
                    str(output_path),
                    "--mode",
                    "ffmpeg",
                    "--mix",
                    "0.90",
                    "--polish-eq",
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )
            self.assertEqual(
                process.returncode,
                0,
                msg=f"worker 失败，stderr={process.stderr!r}, stdout={process.stdout!r}",
            )
            try:
                manifest = json.loads(process.stdout)
            except json.JSONDecodeError as exc:
                self.fail(f"--json stdout 必须是单个 JSON 对象: {exc}; stdout={process.stdout!r}")

            self.assertEqual(manifest.get("status"), "ok")
            self.assertEqual(manifest.get("mode"), "ffmpeg")
            self.assertEqual(manifest.get("requested_mode"), "ffmpeg")
            self.assertEqual(manifest.get("sample_rate"), SAMPLE_RATE)
            self.assertEqual(manifest.get("samples"), SAMPLE_RATE + 1)
            self.assertIsInstance(manifest.get("fallbacks"), list)
            self.assertTrue(output_path.is_file(), "成功的调用应写出目标 WAV")

            source_rate, source = _read_mono_pcm(input_path)
            output_rate, output = _read_mono_pcm(output_path)
            self.assertEqual(source_rate, SAMPLE_RATE)
            self.assertEqual(output_rate, SAMPLE_RATE)
            self.assertEqual(len(output), len(source), "处理后样本数必须与输入完全一致")
            self.assertLess(max(abs(sample) for sample in output), 1.0, "输出不得包含满幅削波样本")

            noise_only_end = len(source) // 4
            measurement = slice(SAMPLE_RATE // 20, noise_only_end - SAMPLE_RATE // 40)
            input_noise_rms = _rms(source[measurement])
            output_noise_rms = _rms(output[measurement])
            self.assertGreater(input_noise_rms, 0.0)
            reduction_db = 20 * math.log10(max(output_noise_rms, 1e-12) / input_noise_rms)
            self.assertLess(
                reduction_db,
                -1.0,
                f"静音噪声段至少应下降 1 dB，实际变化 {reduction_db:.2f} dB",
            )

    def test_ffmpeg_afftdn_compensation_keeps_impulse_peak_aligned(self) -> None:
        BENCH_TMP_ROOT.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="impulse-", dir=BENCH_TMP_ROOT) as tmp:
            work_dir = Path(tmp)
            input_path = work_dir / "impulse.wav"
            output_path = work_dir / "enhanced.wav"
            expected_index = _write_impulse_test_wav(input_path)
            process = subprocess.run(
                [
                    sys.executable,
                    str(WORKER_PATH),
                    "--in",
                    str(input_path),
                    "--out",
                    str(output_path),
                    "--mode",
                    "ffmpeg",
                    "--mix",
                    "1.0",
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )
            self.assertEqual(process.returncode, 0, process.stderr or process.stdout)
            manifest = json.loads(process.stdout)
            self.assertEqual(manifest.get("status"), "ok")
            _, output = _read_mono_pcm(output_path)
            actual_index = max(range(len(output)), key=lambda index: abs(output[index]))
            self.assertLessEqual(
                abs(actual_index - expected_index),
                2,
                f"afftdn 补偿后峰值样本应保持对齐，期望 {expected_index}，实际 {actual_index}",
            )

    def test_python_without_site_packages_falls_back_in_model_order(self) -> None:
        BENCH_TMP_ROOT.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="fallback-", dir=BENCH_TMP_ROOT) as tmp:
            work_dir = Path(tmp)
            input_path = work_dir / "input.wav"
            output_path = work_dir / "output.wav"
            _write_noisy_test_wav(input_path, sample_count=SAMPLE_RATE // 2 + 1)
            process = subprocess.run(
                [
                    sys.executable,
                    "-S",
                    str(WORKER_PATH),
                    "--in",
                    str(input_path),
                    "--out",
                    str(output_path),
                    "--mode",
                    "deepfilter",
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=90,
            )
            self.assertEqual(
                process.returncode,
                0,
                msg=f"无 site-packages 时应降级成功: {process.stderr!r}, {process.stdout!r}",
            )
            manifest = json.loads(process.stdout)
            self.assertEqual(manifest.get("status"), "ok")
            self.assertEqual(manifest.get("requested_mode"), "deepfilter")
            self.assertEqual(manifest.get("mode"), "ffmpeg")
            fallbacks = manifest.get("fallbacks")
            self.assertIsInstance(fallbacks, list)
            self.assertEqual(
                [item.get("mode") for item in fallbacks],
                ["deepfilter", "clearervoice", "resemble"],
            )
            self.assertTrue(all(item.get("error") for item in fallbacks))
            self.assertTrue(output_path.is_file())


if __name__ == "__main__":
    unittest.main()
