from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time


SAMPLE_RATE = 48_000
MODELS = ("deepfilter", "clearervoice", "resemble")
AFFTDN_DELAY = 1_200  # 48 kHz 下 afftdn 的固定算法延迟，需在干湿混音前补偿。
POLISH = (
    "equalizer=f=180:t=q:w=0.9:g=1.5,"
    "equalizer=f=3200:t=q:w=0.9:g=-2,"
    "acompressor=threshold=0.125:ratio=2:attack=15:release=120:knee=4"
)
LIMITER = "alimiter=limit=0.891:attack=5:release=50:level=0:latency=1"
MOSSFORMER = "MossFormer2_SE_48K"


def run(args: list[str | Path], *, timeout: float, cwd: Path | None = None) -> str:
    command = [os.fspath(arg) for arg in args]
    result = subprocess.run(
        command, cwd=cwd, timeout=timeout, capture_output=True, text=True, errors="replace"
    )
    if result.returncode:
        lines = (result.stderr.strip() or result.stdout.strip()).splitlines()
        detail = lines[-1][:500] if lines else "no diagnostics"
        raise RuntimeError(f"{Path(command[0]).name} exit {result.returncode}: {detail}")
    return result.stdout


def ffmpeg(*args: str | Path, timeout: float) -> None:
    run(["ffmpeg", "-nostdin", "-v", "error", "-y", *args], timeout=timeout)


def wav_samples(path: Path, timeout: float) -> int:
    info = json.loads(run([
        "ffprobe", "-v", "error", "-select_streams", "a:0", "-of", "json",
        "-show_entries", "stream=sample_rate,time_base,duration_ts,channels", path,
    ], timeout=timeout))
    audio, = info["streams"]
    samples = int(audio.get("duration_ts", 0))
    if (audio["time_base"] != "1/48000" or int(audio["sample_rate"]) != SAMPLE_RATE
            or audio["channels"] != 1 or samples <= 0):
        raise ValueError("expected non-empty 48 kHz mono WAV")
    return samples


def clearervoice_checkpoints() -> None:
    from huggingface_hub import hf_hub_download

    name_file = "last_best_checkpoint"
    weights = "last_best_checkpoint.pt"
    revision = "eff8c97925c8bec812af707814b3e5d777fd4503"
    checkpoint_dir = Path("checkpoints") / MOSSFORMER
    checkpoint_dir.mkdir(parents=True)
    local = os.environ.get("TALKCUT_CLEARVOICE_MODEL_DIR")
    if local:
        model_dir = Path(local).resolve(strict=True)
        weights_path = (model_dir / weights).resolve(strict=True)
    else:
        weights_path = Path(hf_hub_download(
            f"alibabasglab/{MOSSFORMER}", weights, revision=revision,
        )).resolve()
    (checkpoint_dir / weights).symlink_to(weights_path)
    (checkpoint_dir / name_file).write_text(weights + "\n", encoding="utf-8")


def run_model(mode: str, dry: Path, wet: Path) -> None:
    # 仅模型子进程导入依赖。初始化异常、崩溃和超时都由外层降级。
    os.environ.setdefault("PYTORCH_ENABLE_MPS_FALLBACK", "1")
    if mode in {"deepfilter", "clearervoice"}:
        os.environ.setdefault("TORCH_FORCE_WEIGHTS_ONLY_LOAD", "1")
    import numpy as np
    import soundfile as sf
    import torch

    torch.set_num_threads(min(os.cpu_count() or 1, 4))
    samples, _ = sf.read(dry, dtype="float32")
    with torch.inference_mode():
        if mode == "deepfilter":
            from df.enhance import enhance, init_df

            model_dir = os.environ.get("TALKCUT_DEEPFILTER_MODEL_DIR")
            model, state, _ = init_df(
                model_base_dir=model_dir or None, log_file=None, log_level="ERROR"
            )
            if state.sr() != SAMPLE_RATE:
                raise ValueError("DeepFilterNet3 model must use 48 kHz")
            enhanced = enhance(model, state, torch.from_numpy(samples).unsqueeze(0), pad=True)
            audio = enhanced.squeeze(0).cpu().numpy()
            rate = SAMPLE_RATE
        elif mode == "clearervoice":
            from clearvoice import ClearVoice
            from clearvoice.utils.decode import decode_one_audio

            clearervoice_checkpoints()
            frontend = ClearVoice(task="speech_enhancement", model_names=[MOSSFORMER])
            net, = frontend.models
            # 4 秒窗稳定限制 MPS 内存。补齐最后一个窗的裁边上下文再截回原长度。
            net.args.one_time_decode_length = net.args.decode_window
            window = round(net.args.decode_window * SAMPLE_RATE)
            stride = window * 3 // 4
            target = max(window, len(samples) + (window - stride) // 2)
            target = window + ((target - window + stride - 1) // stride) * stride
            padded = np.pad(samples, (0, target - len(samples)))
            audio = decode_one_audio(net.model, net.device, padded[None, :], net.args)
            audio = audio[:len(samples)]
            rate = SAMPLE_RATE
        elif mode == "resemble":
            from resemble_enhance.enhancer.inference import denoise

            model_dir = os.environ.get("TALKCUT_RESEMBLE_MODEL_DIR")
            options = {"run_dir": Path(model_dir)} if model_dir else {}
            enhanced, rate = denoise(
                torch.from_numpy(samples), SAMPLE_RATE, "cpu", **options
            )
            audio = enhanced.cpu().numpy()
        else:
            raise ValueError(f"unknown model {mode}")
    if audio.ndim != 1 or not audio.size or not np.isfinite(audio).all():
        raise ValueError("model returned empty or non-finite audio")
    sf.write(wet, audio, rate, subtype="FLOAT")


def make_wet(mode: str, dry: Path, wet: Path, samples: int, timeout: float) -> None:
    if mode == "ffmpeg":
        ffmpeg(
            "-i", dry, "-af",
            f"apad=pad_len={AFFTDN_DELAY},highpass=f=80,afftdn=nr=15:nf=-30:tn=1,"
            f"atrim=start_sample={AFFTDN_DELAY},asetpts=N/SR/TB",
            "-c:a", "pcm_f32le", wet, timeout=timeout,
        )
        return

    native_wet = wet.with_name(f"{mode}.wav")
    model_python = sys.executable
    if mode == "resemble":
        model_python = os.environ.get("TALKCUT_RESEMBLE_PYTHON") or model_python
    run(
        [model_python, Path(__file__).resolve(), "--_model", mode, dry, native_wet],
        cwd=dry.parent, timeout=timeout,
    )
    ffmpeg("-i", native_wet, "-ar", str(SAMPLE_RATE), "-c:a", "pcm_f32le", wet, timeout=timeout)
    wet_samples = wav_samples(wet, timeout)
    # 只兼容上、下采样各自取整。其余长度变化必须降级，避免把错位音频混回干声。
    tolerance = 2 if mode == "resemble" else 0
    if abs(wet_samples - samples) > tolerance:
        raise ValueError(f"unaligned model output: {wet_samples} vs {samples} samples")


def render(dry: Path, wet: Path | None, out: Path, mix: float,
           polish: bool, samples: int, timeout: float) -> None:
    args = ["-i", dry]
    filters = ",".join([POLISH, LIMITER] if polish else [LIMITER])
    if wet is not None:
        args.extend([
            "-i", wet, "-filter_complex_threads", "1",
            "-filter_complex",
            f"[0:a][1:a]amix=inputs=2:duration=first:normalize=0:"
            f"weights='{1 - mix:.12g} {mix:.12g}',{filters}[out]",
            "-map", "[out]",
        ])
    else:
        args.extend(["-af", filters])
    ffmpeg(*args, "-c:a", "pcm_s16le", out, timeout=timeout)
    if wav_samples(out, timeout) != samples:
        raise ValueError("output sample count differs from decoded input")


def enhance_file(args: argparse.Namespace, manifest: dict) -> None:
    source = args.input.resolve(strict=True)
    output = args.output.resolve()
    if output == source or (output.exists() and output.samefile(source)):
        raise ValueError("input and output must be different files")
    if output.suffix.lower() != ".wav":
        raise ValueError("--out must have a .wav extension")
    for executable in ("ffmpeg", "ffprobe"):
        if not shutil.which(executable):
            raise FileNotFoundError(f"missing executable: {executable}")
    output.parent.mkdir(parents=True, exist_ok=True)

    # 输出先写在目标文件系统内，通过样本数检查后再原子替换。
    with (
        tempfile.TemporaryDirectory(prefix="talkcut-voice-") as scratch,
        tempfile.TemporaryDirectory(prefix=".talkcut-voice-", dir=output.parent) as stage,
    ):
        scratch_dir = Path(scratch).resolve()
        dry = scratch_dir / "dry.wav"
        wet = scratch_dir / "wet.wav"
        staged = Path(stage) / "output.wav"
        ffmpeg(
            "-i", source, "-map", "0:a:0", "-ac", "1",
            "-af", "aresample=48000:async=1:first_pts=0",
            "-c:a", "pcm_f32le", dry, timeout=300,
        )
        samples = wav_samples(dry, 15)
        timeout = 45 + 2 * samples / SAMPLE_RATE
        if args.mix == 0:
            modes = ("dry",)
        elif args.mode == "auto":
            modes = (*MODELS, "ffmpeg")
        elif args.mode == "ffmpeg":
            modes = ("ffmpeg",)
        else:
            modes = (args.mode, *(mode for mode in MODELS if mode != args.mode), "ffmpeg")

        for mode in modes:
            try:
                if mode != "dry":
                    make_wet(mode, dry, wet, samples, timeout)
                render(dry, None if mode == "dry" else wet, staged, args.mix,
                       args.polish_eq, samples, timeout)
            except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
                if mode in {"dry", "ffmpeg"}:
                    raise
                manifest["fallbacks"].append({"mode": mode, "error": str(exc)})
            else:
                staged.replace(output)
                manifest.update(mode=mode, samples=samples, sample_rate=SAMPLE_RATE)
                return


def mix_ratio(raw: str) -> float:
    value = float(raw)
    if not math.isfinite(value) or not 0 <= value <= 1:
        raise argparse.ArgumentTypeError("mix must be between 0 and 1")
    return value


def main() -> int:
    parser = argparse.ArgumentParser(description="Denoise the first audio track into 48 kHz mono WAV.")
    parser.add_argument("--in", dest="input", type=Path, required=True)
    parser.add_argument("--out", dest="output", type=Path, required=True)
    parser.add_argument("--mode", choices=("auto", *MODELS, "ffmpeg"), default="auto")
    parser.add_argument("--mix", type=mix_ratio, default=0.90)
    parser.add_argument("--polish-eq", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    start = time.perf_counter()
    manifest = {"requested_mode": args.mode, "fallbacks": [], "mix": args.mix,
                "polish_eq": args.polish_eq}
    try:
        enhance_file(args, manifest)
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        manifest.update(status="error", error=str(exc))
    else:
        manifest["status"] = "ok"
    manifest.update(elapsed_seconds=round(time.perf_counter() - start, 6))
    if args.json:
        print(json.dumps(manifest, ensure_ascii=False))
    elif manifest["status"] == "ok":
        print(f"{manifest['mode']}: {manifest['samples']} samples -> {args.output}")
        for item in manifest["fallbacks"]:
            print(f"{item['mode']}: {item['error']}", file=sys.stderr)
    else:
        print(manifest["error"], file=sys.stderr)
    return int(manifest["status"] != "ok")


if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[1] == "--_model":
        run_model(sys.argv[2], Path(sys.argv[3]), Path(sys.argv[4]))
    else:
        raise SystemExit(main())
