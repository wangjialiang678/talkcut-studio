"""Layer 2 零 PyTorch 本地词级 ASR 与说话人分离 Worker（遵循 plugin_runner --in/--out + NDJSON + 退出码 0/2/10/11/12 契约）。

支持双引擎：
1. mlx-qwen3（Apple Silicon arm64 主力）：Qwen3-ASR-0.6B/1.7B + Qwen3-ForcedAligner-0.6B + 可选 sherpa-onnx 3D-Speaker CAM++ 分离
2. sherpa-paraformer（通用 CPU 兜底）：paraformer-zh-2023-09-14 (INT8) + silero_vad + ct-transformer 标点恢复 + 可选 CAM++ 分离

严禁反向 import cutpoint_lab，保持 Layer 2 与 Layer 1 完全物理隔离。
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import platform
import shutil
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import wave
from pathlib import Path
from typing import Any

PLUGIN_NAME = "asr_local"
PLUGIN_VERSION = "1.0.0"

# 标准退出码契约
EXIT_OK = 0
EXIT_BAD_ARGS = 2
EXIT_UNSUPPORTED_OR_MISSING_DEP = 10
EXIT_MODEL_OFFLINE_OR_CRED = 11
EXIT_NET_OR_INFERENCE_ERROR = 12

# Apple Silicon MLX Qwen3-ASR 预设映射
MLX_QWEN3_PRESETS: dict[str, dict[str, str]] = {
    "0.6b-8bit": {
        "hf_repo": "mlx-community/Qwen3-ASR-0.6B-8bit",
        "modelscope_repo": "mlx-community/Qwen3-ASR-0.6B-8bit",
        "aligner_repo": "mlx-community/Qwen3-ForcedAligner-0.6B-8bit",
    },
    "0.6b-4bit": {
        "hf_repo": "mlx-community/Qwen3-ASR-0.6B-4bit",
        "modelscope_repo": "mlx-community/Qwen3-ASR-0.6B-4bit",
        "aligner_repo": "mlx-community/Qwen3-ForcedAligner-0.6B-8bit",
    },
    "1.7b-4bit": {
        "hf_repo": "mlx-community/Qwen3-ASR-1.7B-4bit",
        "modelscope_repo": "mlx-community/Qwen3-ASR-1.7B-4bit",
        "aligner_repo": "mlx-community/Qwen3-ForcedAligner-0.6B-8bit",
    },
    "1.7b-8bit": {
        "hf_repo": "mlx-community/Qwen3-ASR-1.7B-8bit",
        "modelscope_repo": "mlx-community/Qwen3-ASR-1.7B-8bit",
        "aligner_repo": "mlx-community/Qwen3-ForcedAligner-0.6B-8bit",
    },
}

# sherpa-onnx 模型包定义（优先 ModelScope / 国内镜像，兜底 GitHub Releases）
SHERPA_MODEL_BUNDLES: dict[str, dict[str, Any]] = {
    "paraformer-zh-2023-09-14-int8": {
        "dir_name": "sherpa-onnx-paraformer-zh-2023-09-14",
        "marker_files": ["model.int8.onnx", "tokens.txt"],
        "urls": [
            "https://www.modelscope.cn/models/csukuangfj/sherpa-onnx-paraformer-zh-2023-09-14/resolve/master/sherpa-onnx-paraformer-zh-2023-09-14.tar.bz2",
            "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-paraformer-zh-2023-09-14.tar.bz2",
        ],
    },
    "silero-vad": {
        "dir_name": "silero-vad",
        "single_file": "silero_vad.onnx",
        "marker_files": ["silero_vad.onnx"],
        "urls": [
            "https://www.modelscope.cn/models/csukuangfj/silero-vad/resolve/master/silero_vad.onnx",
            "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad.onnx",
        ],
    },
    "ct-punc": {
        "dir_name": "sherpa-onnx-punct-ct-transformer-zh-en-vocab272727-2024-04-12",
        "marker_files": ["model.int8.onnx", "tokens.json"],
        "urls": [
            "https://www.modelscope.cn/models/csukuangfj/sherpa-onnx-punct-ct-transformer-zh-en-vocab272727-2024-04-12/resolve/master/sherpa-onnx-punct-ct-transformer-zh-en-vocab272727-2024-04-12.tar.bz2",
            "https://github.com/k2-fsa/sherpa-onnx/releases/download/punctuation-models/sherpa-onnx-punct-ct-transformer-zh-en-vocab272727-2024-04-12.tar.bz2",
        ],
    },
    "pyannote-seg": {
        "dir_name": "sherpa-onnx-pyannote-segmentation-3-0",
        "marker_files": ["model.onnx"],
        "urls": [
            "https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-segmentation-models/sherpa-onnx-pyannote-segmentation-3-0.tar.bz2",
        ],
    },
    "campp-zh": {
        "dir_name": "3dspeaker-campplus-zh",
        "single_file": "3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx",
        "marker_files": ["3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx"],
        "urls": [
            "https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx",
        ],
    },
}


class WorkerError(RuntimeError):
    """带标准退出码的 Worker 异常。"""

    def __init__(self, code: int, error_code: str, message: str, *, hint: str | None = None) -> None:
        super().__init__(message)
        self.exit_code = code
        self.error_code = error_code
        self.message = message
        self.hint = hint


def emit_progress(pct: int, stage: str, msg: str) -> None:
    """向 stdout 发送 plugin_runner 规范的 NDJSON 进度事件。"""

    event = {
        "event": "progress",
        "pct": max(0, min(100, int(pct))),
        "stage": stage,
        "msg": msg,
    }
    print(json.dumps(event, ensure_ascii=False), flush=True)


def log_stderr(msg: str) -> None:
    """诊断日志全部写向 stderr，不污染 stdout NDJSON。"""

    print(f"[asr-local] {msg}", file=sys.stderr, flush=True)


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def is_apple_silicon() -> bool:
    return sys.platform == "darwin" and platform.machine().lower() in {"arm64", "aarch64"}


def resolve_cache_dir(explicit: str | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve()
    env_dir = os.environ.get("TALKCUT_MODEL_CACHE_DIR") or os.environ.get("TALKCUT_CACHE_DIR")
    if env_dir:
        base = Path(env_dir).expanduser()
        return base if base.name == "models" else base / "models"
    return Path.home() / ".talkcut" / "cache" / "models"


def configure_mirror_env() -> dict[str, str]:
    """根据 TALKCUT_MIRROR 注入默认国内镜像（绝不覆盖用户已显式设置的环境变量）。"""

    mirror_mode = (os.environ.get("TALKCUT_MIRROR") or "auto").strip().lower()
    if mirror_mode != "direct":
        os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
        os.environ.setdefault("TALKCUT_MODEL_SOURCE", "modelscope")
    return {
        "TALKCUT_MIRROR": mirror_mode,
        "HF_ENDPOINT": os.environ.get("HF_ENDPOINT", "https://huggingface.co"),
        "TALKCUT_MODEL_SOURCE": os.environ.get("TALKCUT_MODEL_SOURCE", "hf-mirror"),
    }


def _has_module(mod_name: str) -> bool:
    return importlib.util.find_spec(mod_name) is not None


def _read_wav_duration_ms(wav_path: Path) -> int:
    with wave.open(str(wav_path), "rb") as wf:
        sr = wf.getframerate()
        frames = wf.getnframes()
        return int(round(frames * 1000.0 / max(1, sr)))


def _load_wav_float32(wav_path: Path) -> tuple[Any, int]:
    """使用 numpy 读取 16kHz mono float32 波形（仅在推理路径按需导入 numpy）。"""

    try:
        import numpy as np
    except ImportError as exc:
        raise WorkerError(
            EXIT_UNSUPPORTED_OR_MISSING_DEP,
            "MISSING_NUMPY",
            f"缺少 numpy 依赖：{exc}",
        ) from exc

    with wave.open(str(wav_path), "rb") as wf:
        sr = wf.getframerate()
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        raw = wf.readframes(wf.getnframes())
    if sampwidth != 2:
        raise WorkerError(EXIT_BAD_ARGS, "INVALID_WAV", f"仅支持 16-bit PCM WAV，当前 sampwidth={sampwidth}")
    data = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if channels > 1:
        data = data.reshape(-1, channels).mean(axis=1)
    return data, sr


def resolve_hf_or_local_model(
    model_spec: str,
    *,
    cache_dir: Path,
    offline_only: bool = False,
) -> Path:
    """本地目录/已有缓存优先（零网络、避开 SOCKS 代理坑），否则经 ModelScope/HF_ENDPOINT 下载。"""

    direct = Path(model_spec).expanduser()
    if direct.is_dir() and any(direct.iterdir()):
        return direct.resolve()

    slug = model_spec.replace("/", "--")
    local_cached = cache_dir / "hf" / slug
    marker = local_cached / ".complete.sha256"
    if local_cached.is_dir() and (marker.is_file() or (local_cached / "config.json").is_file()):
        return local_cached

    if offline_only or os.environ.get("HF_HUB_OFFLINE") == "1":
        raise WorkerError(
            EXIT_MODEL_OFFLINE_OR_CRED,
            "MODEL_CACHE_MISS",
            f"离线模式下未找到本地模型缓存：{model_spec}（期望目录：{local_cached}）",
            hint=f"请先联网下载模型或预置至 {local_cached}",
        )

    configure_mirror_env()
    local_cached.parent.mkdir(parents=True, exist_ok=True)
    preferred_source = (os.environ.get("TALKCUT_MODEL_SOURCE") or "modelscope").strip().lower()

    # 1. 优先尝试 ModelScope（如安装了 modelscope 且偏好 modelscope）
    if preferred_source == "modelscope" and _has_module("modelscope"):
        try:
            from modelscope.hub.snapshot_download import snapshot_download as ms_download  # type: ignore

            log_stderr(f"从 ModelScope 拉取模型：{model_spec}")
            downloaded = Path(ms_download(model_spec, local_dir=str(local_cached)))
            marker.write_text(hashlib.sha256(model_spec.encode("utf-8")).hexdigest(), encoding="utf-8")
            return downloaded
        except Exception as exc:  # noqa: BLE001
            log_stderr(f"ModelScope 拉取失败，回退 HF_ENDPOINT：{exc}")

    # 2. 使用 huggingface_hub（自动尊重 HF_ENDPOINT=https://hf-mirror.com）
    try:
        from huggingface_hub import snapshot_download  # type: ignore
    except ImportError as exc:
        raise WorkerError(
            EXIT_UNSUPPORTED_OR_MISSING_DEP,
            "MISSING_HF_HUB",
            f"缺少 huggingface-hub，无法下载模型 {model_spec}：{exc}",
        ) from exc

    try:
        log_stderr(f"从 {os.environ.get('HF_ENDPOINT', 'huggingface.co')} 拉取模型：{model_spec}")
        downloaded = Path(
            snapshot_download(
                repo_id=model_spec,
                local_dir=str(local_cached),
                local_dir_use_symlinks=False,
            )
        )
        marker.write_text(hashlib.sha256(model_spec.encode("utf-8")).hexdigest(), encoding="utf-8")
        return downloaded
    except Exception as exc:  # noqa: BLE001
        raise WorkerError(
            EXIT_NET_OR_INFERENCE_ERROR,
            "MODEL_DOWNLOAD_FAILED",
            f"模型 {model_spec} 下载失败：{exc}",
            hint="可检查网络或设置 HF_ENDPOINT=https://hf-mirror.com / TALKCUT_MODEL_SOURCE=modelscope",
        ) from exc


def resolve_sherpa_bundle(bundle_key: str, *, cache_dir: Path) -> Path:
    """下载/定位 sherpa-onnx ONNX 模型包（本地缓存优先 + 国内镜像回退）。"""

    spec = SHERPA_MODEL_BUNDLES[bundle_key]
    target_dir = cache_dir / "sherpa" / spec["dir_name"]
    markers = [target_dir / f for f in spec["marker_files"]]
    if all(m.is_file() for m in markers):
        return target_dir

    if os.environ.get("TALKCUT_OFFLINE") == "1" or os.environ.get("HF_HUB_OFFLINE") == "1":
        raise WorkerError(
            EXIT_MODEL_OFFLINE_OR_CRED,
            "MODEL_CACHE_MISS",
            f"离线模式下缺少 sherpa-onnx 模型 {bundle_key}（期望目录：{target_dir}）",
        )

    custom_mirror = (os.environ.get("TALKCUT_MODEL_MIRROR") or "").rstrip("/")
    urls = list(spec["urls"])
    if custom_mirror:
        filename = urls[-1].rsplit("/", 1)[-1]
        urls.insert(0, f"{custom_mirror}/{filename}")

    target_dir.parent.mkdir(parents=True, exist_ok=True)
    last_err: Exception | None = None
    for url in urls:
        try:
            log_stderr(f"下载 sherpa 模型 {bundle_key}：{url}")
            with tempfile.TemporaryDirectory(prefix="sherpa-dl-", dir=target_dir.parent) as tmp_dir:
                tmp_root = Path(tmp_dir)
                archive_name = url.rsplit("/", 1)[-1]
                dl_file = tmp_root / archive_name
                req = urllib.request.Request(url, headers={"User-Agent": "talkcut-asr-local/1.0"})
                with urllib.request.urlopen(req, timeout=180) as resp, open(dl_file, "wb") as out_f:
                    shutil.copyfileobj(resp, out_f)

                if "single_file" in spec:
                    stage_dir = tmp_root / "staged"
                    stage_dir.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(dl_file), str(stage_dir / spec["single_file"]))
                    if target_dir.exists():
                        shutil.rmtree(target_dir)
                    os.replace(stage_dir, target_dir)
                else:
                    extract_root = tmp_root / "extracted"
                    extract_root.mkdir(parents=True, exist_ok=True)
                    with tarfile.open(dl_file, "r:*") as tf:
                        tf.extractall(extract_root)
                    extracted_sub = extract_root / spec["dir_name"]
                    source_dir = extracted_sub if extracted_sub.is_dir() else extract_root
                    if target_dir.exists():
                        shutil.rmtree(target_dir)
                    os.replace(source_dir, target_dir)

                if all((target_dir / f).is_file() for f in spec["marker_files"]):
                    return target_dir
        except (OSError, urllib.error.URLError, tarfile.TarError) as exc:
            last_err = exc
            log_stderr(f"镜像 {url} 失败，尝试下一源：{exc}")

    raise WorkerError(
        EXIT_NET_OR_INFERENCE_ERROR,
        "SHERPA_MODEL_DOWNLOAD_FAILED",
        f"无法下载 sherpa-onnx 模型 {bundle_key}：{last_err}",
        hint=f"可手动下载并解压到 {target_dir}，或设置 TALKCUT_MODEL_MIRROR",
    )


def run_campp_diarization(
    samples: Any,
    sample_rate: int,
    *,
    cache_dir: Path,
    num_speakers: int | None = None,
) -> list[dict[str, Any]]:
    """使用 sherpa-onnx 3D-Speaker CAM++ ONNX 执行离线说话人分离（零 PyTorch）。"""

    try:
        import sherpa_onnx  # type: ignore
    except ImportError as exc:
        raise WorkerError(
            EXIT_UNSUPPORTED_OR_MISSING_DEP,
            "MISSING_SHERPA_ONNX",
            f"开启说话人分离需要 sherpa-onnx：{exc}",
        ) from exc

    seg_dir = resolve_sherpa_bundle("pyannote-seg", cache_dir=cache_dir)
    emb_dir = resolve_sherpa_bundle("campp-zh", cache_dir=cache_dir)

    seg_cfg = sherpa_onnx.OfflineSpeakerSegmentationModelConfig(
        pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(
            model=str(seg_dir / "model.onnx"),
        )
    )
    emb_cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
        model=str(emb_dir / "3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx"),
    )
    if num_speakers is not None and num_speakers > 0:
        cluster_cfg = sherpa_onnx.FastClusteringConfig(num_clusters=int(num_speakers))
    else:
        cluster_cfg = sherpa_onnx.FastClusteringConfig(num_clusters=-1, threshold=0.55)

    config = sherpa_onnx.OfflineSpeakerDiarizationConfig(
        segmentation=seg_cfg,
        embedding=emb_cfg,
        clustering=cluster_cfg,
        min_duration_on=0.3,
        min_duration_off=0.5,
    )
    sd = sherpa_onnx.OfflineSpeakerDiarization(config)
    raw_segments = sd.process(samples).sort_by_start_time()
    turns: list[dict[str, Any]] = []
    for seg in raw_segments:
        s_ms = max(0, int(round(float(seg.start) * 1000.0)))
        e_ms = max(s_ms + 1, int(round(float(seg.end) * 1000.0)))
        turns.append({"speaker_id": str(seg.speaker), "start_ms": s_ms, "end_ms": e_ms})
    return turns


def run_silero_vad(samples: Any, sample_rate: int, *, cache_dir: Path) -> list[dict[str, Any]]:
    """使用 sherpa-onnx 内置 Silero VAD 切出语音区间。"""

    import sherpa_onnx  # type: ignore

    vad_dir = resolve_sherpa_bundle("silero-vad", cache_dir=cache_dir)
    vad_cfg = sherpa_onnx.VadModelConfig()
    vad_cfg.silero_vad.model = str(vad_dir / "silero_vad.onnx")
    vad_cfg.silero_vad.min_silence_duration = 0.4
    vad_cfg.silero_vad.min_speech_duration = 0.2
    vad_cfg.sample_rate = sample_rate

    vad = sherpa_onnx.VoiceActivityDetector(vad_cfg, buffer_size_in_seconds=60.0)
    window_size = vad_cfg.silero_vad.window_size
    intervals: list[dict[str, Any]] = []
    idx = 0
    total = len(samples)
    while idx + window_size <= total:
        vad.accept_waveform(samples[idx : idx + window_size])
        idx += window_size
        while not vad.empty():
            seg = vad.front
            s_ms = int(round(seg.start * 1000.0 / sample_rate))
            e_ms = int(round((seg.start + len(seg.samples)) * 1000.0 / sample_rate))
            if e_ms > s_ms:
                intervals.append({"start_ms": s_ms, "end_ms": e_ms, "confidence": 0.95})
            vad.pop()
    vad.flush()
    while not vad.empty():
        seg = vad.front
        s_ms = int(round(seg.start * 1000.0 / sample_rate))
        e_ms = int(round((seg.start + len(seg.samples)) * 1000.0 / sample_rate))
        if e_ms > s_ms:
            intervals.append({"start_ms": s_ms, "end_ms": e_ms, "confidence": 0.95})
        vad.pop()
    return intervals


def _merge_vad_to_chunks(
    vad_intervals: list[dict[str, Any]],
    duration_ms: int,
    *,
    max_chunk_ms: int = 240_000,
    pad_ms: int = 300,
) -> list[tuple[int, int]]:
    """把相邻 VAD 语音区间合并为不超过 max_chunk_ms 的静音谷底分片（防长音频 OOM）。"""

    if not vad_intervals:
        chunks: list[tuple[int, int]] = []
        cursor = 0
        while cursor < duration_ms:
            end = min(duration_ms, cursor + max_chunk_ms)
            chunks.append((cursor, end))
            cursor = end
        return chunks or [(0, max(1, duration_ms))]

    chunks = []
    cur_start = max(0, vad_intervals[0]["start_ms"] - pad_ms)
    cur_end = min(duration_ms, vad_intervals[0]["end_ms"] + pad_ms)
    for item in vad_intervals[1:]:
        nxt_start = max(0, item["start_ms"] - pad_ms)
        nxt_end = min(duration_ms, item["end_ms"] + pad_ms)
        if (nxt_end - cur_start) <= max_chunk_ms:
            cur_end = max(cur_end, nxt_end)
        else:
            chunks.append((cur_start, cur_end))
            cur_start, cur_end = nxt_start, nxt_end
    chunks.append((cur_start, cur_end))
    return chunks


def _extract_mlx_words(result: Any, offset_ms: int) -> list[dict[str, Any]]:
    """适配 mlx_qwen3_asr 返回对象的多种词级字段形态。"""

    words: list[dict[str, Any]] = []
    raw_items = None
    if isinstance(result, dict):
        raw_items = result.get("words") or result.get("timestamps") or result.get("segments")
    else:
        for attr in ("words", "timestamps", "segments"):
            val = getattr(result, attr, None)
            if val:
                raw_items = val
                break

    if not raw_items:
        return words

    for item in raw_items:
        if isinstance(item, dict):
            text = str(item.get("text") or item.get("word") or "").strip()
            s_val = item.get("start_ms")
            e_val = item.get("end_ms")
            if s_val is None and item.get("start") is not None:
                s_val = float(item["start"]) * 1000.0
            if e_val is None and item.get("end") is not None:
                e_val = float(item["end"]) * 1000.0
            conf = item.get("confidence")
            punct = str(item.get("punctuation") or "")
        else:
            text = str(getattr(item, "text", getattr(item, "word", "")) or "").strip()
            s_raw = getattr(item, "start_ms", None)
            e_raw = getattr(item, "end_ms", None)
            s_val = float(s_raw) if s_raw is not None else float(getattr(item, "start", 0.0)) * 1000.0
            e_val = float(e_raw) if e_raw is not None else float(getattr(item, "end", 0.0)) * 1000.0
            conf = getattr(item, "confidence", None)
            punct = str(getattr(item, "punctuation", "") or "")

        if not text:
            continue
        s_ms = offset_ms + max(0, int(round(float(s_val or 0.0))))
        e_ms = offset_ms + int(round(float(e_val or 0.0)))
        if e_ms <= s_ms:
            e_ms = s_ms + 1
        words.append(
            {
                "text": text,
                "start_ms": s_ms,
                "end_ms": e_ms,
                "confidence": float(conf) if conf is not None else None,
                "punctuation": punct,
            }
        )
    return words


def transcribe_with_mlx_qwen3(
    wav_path: Path,
    *,
    model_spec: str,
    cache_dir: Path,
    language: str,
    diarize: bool,
    num_speakers: int | None,
    hotwords_json: str | None,
) -> dict[str, Any]:
    """Apple Silicon 主力：Qwen3-ASR-0.6B/1.7B + Qwen3-ForcedAligner-0.6B + 可选 CAM++。"""

    if not is_apple_silicon():
        raise WorkerError(
            EXIT_UNSUPPORTED_OR_MISSING_DEP,
            "UNSUPPORTED_HARDWARE",
            f"mlx-qwen3 仅支持 macOS Apple Silicon (darwin/arm64)，当前为 {sys.platform}/{platform.machine()}",
            hint="请改用 --local-engine sherpa-paraformer",
        )

    try:
        import mlx_qwen3_asr  # type: ignore
    except ImportError as exc:
        raise WorkerError(
            EXIT_UNSUPPORTED_OR_MISSING_DEP,
            "MISSING_MLX_QWEN3_ASR",
            f"未安装 mlx-qwen3-asr：{exc}",
            hint="通过 uv run --project plugins/asr_local 自动安装依赖，或切换 sherpa-paraformer",
        ) from exc

    emit_progress(10, "resolve_model", f"解析 MLX 模型 {model_spec}")
    preset = MLX_QWEN3_PRESETS.get(model_spec.lower())
    asr_repo = preset["hf_repo"] if preset else model_spec
    aligner_repo = preset["aligner_repo"] if preset else MLX_QWEN3_PRESETS["0.6b-8bit"]["aligner_repo"]

    asr_dir = resolve_hf_or_local_model(asr_repo, cache_dir=cache_dir)
    aligner_dir = resolve_hf_or_local_model(aligner_repo, cache_dir=cache_dir)

    context_str = ""
    if hotwords_json and Path(hotwords_json).is_file():
        hw_data = json.loads(Path(hotwords_json).read_text(encoding="utf-8"))
        context_str = str(hw_data.get("context") or "")

    samples, sr = _load_wav_float32(wav_path)
    duration_ms = int(round(len(samples) * 1000.0 / max(1, sr)))

    emit_progress(25, "vad", "检测语音活动并切分安全窗")
    vad_intervals: list[dict[str, Any]] = []
    if _has_module("sherpa_onnx"):
        try:
            vad_intervals = run_silero_vad(samples, sr, cache_dir=cache_dir)
        except Exception as exc:  # noqa: BLE001
            log_stderr(f"Silero VAD 跳过，回退定长分片：{exc}")

    chunks = _merge_vad_to_chunks(vad_intervals, duration_ms, max_chunk_ms=240_000, pad_ms=300)

    emit_progress(40, "load_model", "加载 Qwen3-ASR 与 ForcedAligner 权重")
    try:
        session_cls = getattr(mlx_qwen3_asr, "Session", None)
        session = session_cls(model=str(asr_dir), aligner=str(aligner_dir)) if session_cls else None
    except Exception as exc:  # noqa: BLE001
        raise WorkerError(
            EXIT_NET_OR_INFERENCE_ERROR,
            "MLX_LOAD_FAILED",
            f"加载 mlx-qwen3 模型失败：{exc}",
        ) from exc

    all_words: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="mlx-chunks-") as tmp_dir:
        tmp_root = Path(tmp_dir)
        for idx, (c_start, c_end) in enumerate(chunks):
            pct = 45 + int(40 * idx / max(1, len(chunks)))
            emit_progress(pct, "transcribe", f"转写并强制对齐分片 {idx + 1}/{len(chunks)}")
            s0 = int(round(c_start * sr / 1000.0))
            s1 = min(len(samples), int(round(c_end * sr / 1000.0)))
            chunk_wav = tmp_root / f"chunk_{idx:04d}.wav"
            import numpy as np

            pcm16 = np.clip(samples[s0:s1] * 32767.0, -32768, 32767).astype(np.int16)
            with wave.open(str(chunk_wav), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(sr)
                wf.writeframes(pcm16.tobytes())
            try:
                kwargs: dict[str, Any] = {"return_timestamps": True, "language": language}
                if context_str:
                    kwargs["context"] = context_str
                if session is not None:
                    res = session.transcribe(str(chunk_wav), **kwargs)
                else:
                    res = mlx_qwen3_asr.transcribe(
                        str(chunk_wav),
                        model=str(asr_dir),
                        aligner=str(aligner_dir),
                        **kwargs,
                    )
            except Exception as exc:  # noqa: BLE001
                raise WorkerError(
                    EXIT_NET_OR_INFERENCE_ERROR,
                    "MLX_INFERENCE_FAILED",
                    f"mlx-qwen3 分片 {idx + 1} 推理或对齐失败：{exc}",
                ) from exc
            all_words.extend(_extract_mlx_words(res, c_start))

    speaker_turns: list[dict[str, Any]] = []
    diarizer_model: str | None = None
    if diarize:
        emit_progress(88, "diarize", "执行 sherpa-onnx 3D-Speaker CAM++ 说话人分离")
        speaker_turns = run_campp_diarization(samples, sr, cache_dir=cache_dir, num_speakers=num_speakers)
        diarizer_model = "sherpa-onnx-3dspeaker-campplus"

    emit_progress(100, "done", "本地 MLX 词级转写完成")
    return {
        "schema_version": "local-asr-raw/v1",
        "engine": "mlx-qwen3",
        "model": model_spec,
        "aligner_model": Path(aligner_repo).name,
        "diarizer_model": diarizer_model,
        "language": language,
        "duration_ms": duration_ms,
        "vad_intervals": vad_intervals,
        "speaker_turns": speaker_turns,
        "words": all_words,
    }


def _attach_punctuation_to_words(words: list[dict[str, Any]], punctuated_text: str) -> None:
    """将 CT-Transformer 恢复的标点按字符对齐贴回对应词的 punctuation 字段。"""

    if not words or not punctuated_text:
        return
    punct_chars = set("，。！？；：、,!?;:")
    cursor = 0
    n = len(punctuated_text)
    for word in words:
        wtext = word["text"]
        pos = punctuated_text.find(wtext, cursor)
        if pos < 0:
            continue
        cursor = pos + len(wtext)
        attached = ""
        while cursor < n and punctuated_text[cursor] in punct_chars:
            attached += punctuated_text[cursor]
            cursor += 1
        if attached:
            word["punctuation"] = attached


def transcribe_with_sherpa_paraformer(
    wav_path: Path,
    *,
    model_spec: str,
    cache_dir: Path,
    language: str,
    diarize: bool,
    num_speakers: int | None,
    hotwords_txt: str | None,
) -> dict[str, Any]:
    """通用 CPU 兜底引擎：sherpa-onnx paraformer-zh + silero_vad + ct-punc + 可选 CAM++。"""

    try:
        import sherpa_onnx  # type: ignore
    except ImportError as exc:
        raise WorkerError(
            EXIT_UNSUPPORTED_OR_MISSING_DEP,
            "MISSING_SHERPA_ONNX",
            f"未安装 sherpa-onnx：{exc}",
        ) from exc

    emit_progress(10, "resolve_model", f"准备 sherpa-onnx 模型 {model_spec}")
    asr_dir = (
        Path(model_spec).expanduser().resolve()
        if Path(model_spec).expanduser().is_dir()
        else resolve_sherpa_bundle("paraformer-zh-2023-09-14-int8", cache_dir=cache_dir)
    )
    model_onnx = asr_dir / "model.int8.onnx"
    if not model_onnx.is_file():
        model_onnx = asr_dir / "model.onnx"
    tokens_txt = asr_dir / "tokens.txt"

    samples, sr = _load_wav_float32(wav_path)
    duration_ms = int(round(len(samples) * 1000.0 / max(1, sr)))

    emit_progress(25, "vad", "运行 Silero VAD 切分语音段")
    vad_intervals = run_silero_vad(samples, sr, cache_dir=cache_dir)
    segments_to_run = _merge_vad_to_chunks(vad_intervals, duration_ms, max_chunk_ms=60_000, pad_ms=150)

    emit_progress(40, "load_model", "初始化 Paraformer 识别器与 CT-Transformer 标点模型")
    rec_kwargs: dict[str, Any] = {
        "paraformer": str(model_onnx),
        "tokens": str(tokens_txt),
        "num_threads": max(1, min(4, os.cpu_count() or 2)),
        "sample_rate": sr,
        "decoding_method": "greedy_search",
    }
    if hotwords_txt and Path(hotwords_txt).is_file():
        rec_kwargs["hotwords_file"] = str(hotwords_txt)
        rec_kwargs["hotwords_score"] = 2.0
        rec_kwargs["decoding_method"] = "modified_beam_search"

    recognizer = sherpa_onnx.OfflineRecognizer.from_paraformer(**rec_kwargs)

    punctuator = None
    try:
        punc_dir = resolve_sherpa_bundle("ct-punc", cache_dir=cache_dir)
        punc_cfg = sherpa_onnx.OfflinePunctuationConfig(
            model=sherpa_onnx.OfflinePunctuationModelConfig(
                ct_transformer=str(punc_dir / "model.int8.onnx"),
            )
        )
        punctuator = sherpa_onnx.OfflinePunctuation(punc_cfg)
    except Exception as exc:  # noqa: BLE001
        log_stderr(f"标点恢复模型跳过（将依赖 450ms 停顿聚句）：{exc}")

    all_words: list[dict[str, Any]] = []
    for idx, (seg_start, seg_end) in enumerate(segments_to_run):
        pct = 45 + int(40 * idx / max(1, len(segments_to_run)))
        emit_progress(pct, "transcribe", f"识别语音段 {idx + 1}/{len(segments_to_run)}")
        s0 = int(round(seg_start * sr / 1000.0))
        s1 = min(len(samples), int(round(seg_end * sr / 1000.0)))
        if s1 <= s0:
            continue
        stream = recognizer.create_stream()
        stream.accept_waveform(sr, samples[s0:s1])
        recognizer.decode_stream(stream)
        res = stream.result
        tokens = list(getattr(res, "tokens", []) or [])
        timestamps = list(getattr(res, "timestamps", []) or [])
        seg_words: list[dict[str, Any]] = []
        for t_idx, tok in enumerate(tokens):
            tok_text = str(tok).strip()
            if not tok_text:
                continue
            t_start_s = float(timestamps[t_idx]) if t_idx < len(timestamps) else 0.0
            if t_idx + 1 < len(timestamps):
                t_end_s = float(timestamps[t_idx + 1])
            else:
                t_end_s = max(t_start_s + 0.12, (seg_end - seg_start) / 1000.0)
            w_start = seg_start + max(0, int(round(t_start_s * 1000.0)))
            w_end = seg_start + int(round(t_end_s * 1000.0))
            if w_end <= w_start:
                w_end = w_start + 1
            seg_words.append(
                {
                    "text": tok_text,
                    "start_ms": w_start,
                    "end_ms": min(duration_ms, w_end) if duration_ms > w_start else w_start + 1,
                    "confidence": None,
                    "punctuation": "",
                }
            )
        if punctuator is not None and seg_words:
            raw_joined = "".join(w["text"] for w in seg_words)
            try:
                punctuated = punctuator.add_punctuation(raw_joined)
                _attach_punctuation_to_words(seg_words, punctuated)
            except Exception as exc:  # noqa: BLE001
                log_stderr(f"标点恢复失败已忽略：{exc}")
        all_words.extend(seg_words)

    speaker_turns: list[dict[str, Any]] = []
    diarizer_model: str | None = None
    if diarize:
        emit_progress(88, "diarize", "执行 sherpa-onnx 3D-Speaker CAM++ 说话人分离")
        speaker_turns = run_campp_diarization(samples, sr, cache_dir=cache_dir, num_speakers=num_speakers)
        diarizer_model = "sherpa-onnx-3dspeaker-campplus"

    emit_progress(100, "done", "本地 Sherpa Paraformer 词级转写完成")
    return {
        "schema_version": "local-asr-raw/v1",
        "engine": "sherpa-paraformer",
        "model": model_spec,
        "aligner_model": "paraformer-cif-timestamps",
        "diarizer_model": diarizer_model,
        "language": language,
        "duration_ms": duration_ms,
        "vad_intervals": vad_intervals,
        "speaker_turns": speaker_turns,
        "words": all_words,
    }


def handle_probe(cache_dir: Path) -> dict[str, Any]:
    """零重依赖探针：汇报本机硬件、依赖安装情况、镜像端点与已缓存模型。"""

    mirrors = configure_mirror_env()
    cached_hf = [p.name for p in (cache_dir / "hf").iterdir()] if (cache_dir / "hf").is_dir() else []
    cached_sherpa = [p.name for p in (cache_dir / "sherpa").iterdir()] if (cache_dir / "sherpa").is_dir() else []
    return {
        "platform": sys.platform,
        "machine": platform.machine(),
        "apple_silicon": is_apple_silicon(),
        "default_engine": "mlx-qwen3" if is_apple_silicon() else "sherpa-paraformer",
        "packages": {
            "numpy": _has_module("numpy"),
            "mlx_qwen3_asr": _has_module("mlx_qwen3_asr"),
            "sherpa_onnx": _has_module("sherpa_onnx"),
            "huggingface_hub": _has_module("huggingface_hub"),
            "modelscope": _has_module("modelscope"),
        },
        "mirrors": mirrors,
        "cache_dir": str(cache_dir),
        "cached_models": {
            "hf": sorted(cached_hf),
            "sherpa": sorted(cached_sherpa),
        },
    }


def _run_single_transcribe(params: dict[str, Any], cache_dir: Path) -> dict[str, Any]:
    engine = str(params.get("engine") or ("mlx-qwen3" if is_apple_silicon() else "sherpa-paraformer")).strip().lower()
    wav_raw = params.get("wav")
    if not wav_raw:
        raise WorkerError(EXIT_BAD_ARGS, "MISSING_WAV", "缺少必填参数 wav")
    wav_path = Path(str(wav_raw)).expanduser()
    if not wav_path.is_file():
        raise WorkerError(EXIT_BAD_ARGS, "WAV_NOT_FOUND", f"音频文件不存在：{wav_path}")

    language = str(params.get("language") or "zh")
    diarize = bool(params.get("diarize", False))
    num_speakers = params.get("num_speakers")

    if engine == "mlx-qwen3":
        model_spec = str(params.get("model") or "0.6b-8bit")
        return transcribe_with_mlx_qwen3(
            wav_path,
            model_spec=model_spec,
            cache_dir=cache_dir,
            language=language,
            diarize=diarize,
            num_speakers=int(num_speakers) if num_speakers is not None else None,
            hotwords_json=params.get("hotwords_json"),
        )
    if engine == "sherpa-paraformer":
        model_spec = str(params.get("model") or "paraformer-zh-2023-09-14-int8")
        return transcribe_with_sherpa_paraformer(
            wav_path,
            model_spec=model_spec,
            cache_dir=cache_dir,
            language=language,
            diarize=diarize,
            num_speakers=int(num_speakers) if num_speakers is not None else None,
            hotwords_txt=params.get("hotwords_txt"),
        )
    raise WorkerError(EXIT_BAD_ARGS, "UNKNOWN_ENGINE", f"未知本地 ASR 引擎：{engine!r}")


def main(argv: list[str] | None = None) -> int:
    start_ts = time.monotonic()
    parser = argparse.ArgumentParser(description="TalkCut local zero-PyTorch ASR worker")
    parser.add_argument("--action", default=None, choices=["probe", "transcribe", "transcribe_batch"])
    parser.add_argument("--in", dest="in_path", default=None)
    parser.add_argument("--out", dest="out_path", default=None)
    parser.add_argument("--engine", default=None)
    parser.add_argument("--model", default=None)
    parser.add_argument("--wav", default=None)
    parser.add_argument("--wav-list", default=None)
    parser.add_argument("--diarize", action="store_true")
    parser.add_argument("--num-speakers", type=int, default=None)
    parser.add_argument("--hotwords-json", default=None)
    parser.add_argument("--hotwords-txt", default=None)
    parser.add_argument("--cache-dir", default=None)
    parser.add_argument("--language", default="zh")
    args = parser.parse_args(argv)

    request_data: dict[str, Any] = {}
    if args.in_path:
        try:
            loaded = json.loads(Path(args.in_path).read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                raise ValueError("--in JSON 必须为对象")
            request_data = loaded
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            err_payload = {
                "schema_version": "talkcut.plugin_res/v1",
                "ok": False,
                "plugin": PLUGIN_NAME,
                "plugin_version": PLUGIN_VERSION,
                "action": args.action or "unknown",
                "exit_code": EXIT_BAD_ARGS,
                "duration_ms": int((time.monotonic() - start_ts) * 1000),
                "data": None,
                "warnings": [],
                "error": {"code": "INVALID_REQUEST", "message": str(exc), "retryable": False},
            }
            if args.out_path:
                atomic_write_json(Path(args.out_path), err_payload)
            log_stderr(str(exc))
            return EXIT_BAD_ARGS

    params: dict[str, Any] = dict(request_data.get("params") or {})
    action = args.action or str(request_data.get("action") or "transcribe")
    if args.engine is not None:
        params["engine"] = args.engine
    if args.model is not None:
        params["model"] = args.model
    if args.wav is not None:
        params["wav"] = args.wav
    if args.wav_list is not None:
        params["wav_list"] = [line.strip() for line in Path(args.wav_list).read_text(encoding="utf-8").splitlines() if line.strip()]
    if args.diarize:
        params["diarize"] = True
    if args.num_speakers is not None:
        params["num_speakers"] = args.num_speakers
    if args.hotwords_json is not None:
        params["hotwords_json"] = args.hotwords_json
    if args.hotwords_txt is not None:
        params["hotwords_txt"] = args.hotwords_txt
    if args.cache_dir is not None:
        params["cache_dir"] = args.cache_dir
    if "language" not in params:
        params["language"] = args.language

    cache_dir = resolve_cache_dir(params.get("cache_dir"))

    try:
        configure_mirror_env()
        if action == "probe":
            emit_progress(100, "probe", "探针检查完成")
            data: dict[str, Any] = handle_probe(cache_dir)
        elif action == "transcribe":
            data = _run_single_transcribe(params, cache_dir)
        elif action == "transcribe_batch":
            wav_list = params.get("wav_list")
            if not isinstance(wav_list, list) or not wav_list:
                raise WorkerError(EXIT_BAD_ARGS, "MISSING_WAV_LIST", "transcribe_batch 需要非空 wav_list")
            items: list[dict[str, Any]] = []
            for idx, item_wav in enumerate(wav_list):
                emit_progress(int(100 * idx / len(wav_list)), "batch", f"批量转写 {idx + 1}/{len(wav_list)}")
                sub_params = dict(params)
                sub_params["wav"] = item_wav
                sub_params["diarize"] = False
                items.append(_run_single_transcribe(sub_params, cache_dir))
            emit_progress(100, "done", "批量转写完成")
            data = {"schema_version": "local-asr-batch/v1", "items": items}
        else:
            raise WorkerError(EXIT_BAD_ARGS, "UNKNOWN_ACTION", f"不支持的 action：{action!r}")

        envelope = {
            "schema_version": "talkcut.plugin_res/v1",
            "ok": True,
            "plugin": PLUGIN_NAME,
            "plugin_version": PLUGIN_VERSION,
            "action": action,
            "exit_code": EXIT_OK,
            "duration_ms": int((time.monotonic() - start_ts) * 1000),
            "data": data,
            "warnings": [],
            "error": None,
        }
        if args.out_path:
            atomic_write_json(Path(args.out_path), envelope)
        return EXIT_OK
    except WorkerError as exc:
        envelope = {
            "schema_version": "talkcut.plugin_res/v1",
            "ok": False,
            "plugin": PLUGIN_NAME,
            "plugin_version": PLUGIN_VERSION,
            "action": action,
            "exit_code": exc.exit_code,
            "duration_ms": int((time.monotonic() - start_ts) * 1000),
            "data": None,
            "warnings": [],
            "error": {
                "code": exc.error_code,
                "message": exc.message,
                "retryable": exc.exit_code == EXIT_NET_OR_INFERENCE_ERROR,
                "hint": exc.hint,
            },
        }
        if args.out_path:
            atomic_write_json(Path(args.out_path), envelope)
        log_stderr(exc.message)
        return exc.exit_code
    except Exception as exc:  # noqa: BLE001
        envelope = {
            "schema_version": "talkcut.plugin_res/v1",
            "ok": False,
            "plugin": PLUGIN_NAME,
            "plugin_version": PLUGIN_VERSION,
            "action": action,
            "exit_code": EXIT_NET_OR_INFERENCE_ERROR,
            "duration_ms": int((time.monotonic() - start_ts) * 1000),
            "data": None,
            "warnings": [],
            "error": {
                "code": "WORKER_EXCEPTION",
                "message": str(exc),
                "retryable": False,
            },
        }
        if args.out_path:
            atomic_write_json(Path(args.out_path), envelope)
        log_stderr(f"未预期异常：{exc}")
        return EXIT_NET_OR_INFERENCE_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
