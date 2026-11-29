"""Layer 1 纯标准库本地 ASR 子进程适配器：调度 plugins/asr_local、词级清洗、停顿/标点聚句与热词转换。"""

from __future__ import annotations

import json
import os
import platform
import re
import sys
import threading
import wave
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Literal

from .contracts import atomic_write_json, read_json
from .features import extract_audio
from .models import TranscriptToken
from .paper_edit.state import _join_token_text
from .plugin_runner import PluginError, PluginExitCode, run_plugin
from .quality.corrections import CorrectionSet

LocalEngine = Literal["auto", "mlx-qwen3", "sherpa-paraformer"]
ResolvedLocalEngine = Literal["mlx-qwen3", "sherpa-paraformer"]

DEFAULT_MODELS: dict[ResolvedLocalEngine, str] = {
    "mlx-qwen3": "0.6b-8bit",
    "sherpa-paraformer": "paraformer-zh-2023-09-14-int8",
}

_TERMINAL_PUNCT: frozenset[str] = frozenset({"。", "！", "？", "!", "?", "；", ";", "\n"})
_SOFT_BREAK_PUNCT: frozenset[str] = frozenset({"，", ",", "、", "：", ":"})
_ALL_PUNCT_RE = re.compile(r"[\s\.,!?;:，。！？；：、\"'“”‘’「」『』（）()【】\[\]—\-…]+")
_SLUG_RE = re.compile(r"[^a-z0-9._-]+")
_ENV_OVERRIDE_LOCK = threading.Lock()


def resolve_local_engine(
    engine: LocalEngine = "auto",
    *,
    platform_name: str | None = None,
    machine_name: str | None = None,
) -> ResolvedLocalEngine:
    """按硬件架构解析本地 ASR 引擎；非 Apple Silicon 强选 mlx-qwen3 立即报错。"""

    plat = (platform_name if platform_name is not None else sys.platform).lower()
    mach = (machine_name if machine_name is not None else platform.machine()).lower()
    is_apple_silicon = plat == "darwin" and mach in {"arm64", "aarch64"}

    normalized = (engine or "auto").strip().lower()
    if normalized == "auto":
        return "mlx-qwen3" if is_apple_silicon else "sherpa-paraformer"
    if normalized == "mlx-qwen3":
        if not is_apple_silicon:
            raise RuntimeError(
                f"当前平台（{plat}/{mach}）不支持 mlx-qwen3（仅 macOS Apple Silicon arm64 可用），"
                "请改用 --local-engine sherpa-paraformer 或 --local-engine auto"
            )
        return "mlx-qwen3"
    if normalized == "sherpa-paraformer":
        return "sherpa-paraformer"
    raise ValueError(f"未知本地 ASR 引擎：{engine!r}（允许 auto | mlx-qwen3 | sherpa-paraformer）")


def _slugify_model(model_spec: str) -> str:
    raw = Path(model_spec).name if ("/" in model_spec or "\\" in model_spec) else model_spec
    slug = _SLUG_RE.sub("-", raw.strip().lower()).strip("-")
    return slug or "default"


def resolve_hotwords(
    vocab: str | Path | None,
    *,
    corrections_path: Path | None = None,
) -> list[tuple[str, float]]:
    """解析本地热词列表（支持 .txt/.json 文件或逗号分隔词串），并合并纠错词典中 is_term=True 专名。"""

    merged: dict[str, float] = {}

    def _add(term: str, weight: float = 2.0) -> None:
        cleaned = term.strip()
        if not cleaned:
            return
        w = max(0.5, min(10.0, float(weight)))
        if cleaned not in merged or w > merged[cleaned]:
            merged[cleaned] = w

    if vocab is not None:
        vocab_str = str(vocab).strip()
        vocab_path = Path(vocab_str).expanduser() if vocab_str else None
        if vocab_path is not None and vocab_path.is_file():
            if vocab_path.suffix.lower() == ".json":
                data = read_json(vocab_path)
                items = data.get("hotwords", data) if isinstance(data, dict) else data
                if isinstance(items, list):
                    for entry in items:
                        if isinstance(entry, str):
                            _add(entry, 2.0)
                        elif isinstance(entry, dict) and entry.get("text"):
                            _add(str(entry["text"]), float(entry.get("weight", 2.0)))
            else:
                for raw_line in vocab_path.read_text(encoding="utf-8").splitlines():
                    line = raw_line.strip()
                    if not line or line.startswith("#"):
                        continue
                    parts = line.rsplit(None, 1)
                    if len(parts) == 2:
                        try:
                            _add(parts[0], float(parts[1].lstrip(":")))
                            continue
                        except ValueError:
                            pass
                    _add(line, 2.0)
        elif vocab_str:
            for piece in re.split(r"[,，\n]+", vocab_str):
                _add(piece, 2.0)

    if corrections_path is not None and Path(corrections_path).is_file():
        cset = CorrectionSet.load(corrections_path)
        for pair in cset.pairs:
            if pair.get("is_term") and pair.get("right"):
                _add(str(pair["right"]), 2.5)

    # 按权重降序、再按词条稳定排序
    return sorted(merged.items(), key=lambda kv: (-kv[1], kv[0]))


def write_hotwords_artifacts(
    hotwords: list[tuple[str, float]],
    engine: ResolvedLocalEngine,
    run_root: Path,
) -> dict[str, str]:
    """按本地引擎格式落盘热词文件：mlx-qwen3 写 hotwords.json，sherpa-paraformer 写 hotwords.txt。"""

    if not hotwords:
        return {}
    run_root.mkdir(parents=True, exist_ok=True)
    artifacts: dict[str, str] = {}

    top_terms = [term for term, _ in hotwords[:80]]
    context_str = "以下是普通话与中英混读口播。常见专有名词：" + "、".join(top_terms) + "。"
    json_path = run_root / "hotwords.json"
    atomic_write_json(
        json_path,
        {
            "engine": engine,
            "context": context_str,
            "hotwords": [{"text": t, "weight": w} for t, w in hotwords[:80]],
        },
    )
    artifacts["hotwords_json"] = str(json_path)

    if engine == "sherpa-paraformer":
        txt_path = run_root / "hotwords.txt"
        lines = [f"{term} :{1.0 + (weight - 1.0) * 0.5:.1f}" for term, weight in hotwords]
        txt_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        artifacts["hotwords_txt"] = str(txt_path)

    return artifacts


def _non_punct_char_count(text: str) -> int:
    return len(_ALL_PUNCT_RE.sub("", text))


def _sanitize_words(
    raw_words: list[dict[str, Any]],
    speaker_turns: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """清洗词级时间戳：滤空、强制 end_ms >= start_ms + 1、稳健排序并映射说话人。"""

    cleaned: list[dict[str, Any]] = []
    for raw in raw_words:
        if not isinstance(raw, dict):
            continue
        base_text = str(raw.get("text") or "").strip()
        punct = str(raw.get("punctuation") or "")
        if not base_text:
            continue
        start_ms = max(0, int(round(float(raw.get("start_ms", 0)))))
        end_ms = int(round(float(raw.get("end_ms", start_ms))))
        # 强制对齐 models.py:TranscriptToken.is_valid（end_ms > start_ms）
        if end_ms <= start_ms:
            end_ms = start_ms + 1
        conf = raw.get("confidence")
        confidence = float(conf) if conf is not None else None
        raw_spk = raw.get("speaker_id")
        speaker_id = str(raw_spk) if raw_spk is not None and str(raw_spk).strip() else None

        cleaned.append(
            {
                "base_text": base_text,
                "punctuation": punct,
                "text": base_text + punct,
                "start_ms": start_ms,
                "end_ms": end_ms,
                "confidence": confidence,
                "speaker_id": speaker_id,
            }
        )

    cleaned.sort(key=lambda w: w["start_ms"])

    # 按最大时间重叠给每个词分配 speaker_id
    valid_turns = [
        t
        for t in (speaker_turns or [])
        if isinstance(t, dict) and t.get("speaker_id") is not None
    ]
    if valid_turns:
        for word in cleaned:
            if word["speaker_id"] is not None:
                continue
            ws, we = word["start_ms"], word["end_ms"]
            best_spk: str | None = None
            best_overlap = 0
            for turn in valid_turns:
                ts = int(round(float(turn.get("start_ms", 0))))
                te = int(round(float(turn.get("end_ms", 0))))
                overlap = min(we, te) - max(ws, ts)
                if overlap > best_overlap:
                    best_overlap = overlap
                    best_spk = str(turn["speaker_id"])
            if best_spk is not None:
                word["speaker_id"] = best_spk

    return cleaned


def aggregate_words_to_segments(
    words: list[dict[str, Any]],
    *,
    speaker_turns: list[dict[str, Any]] | None = None,
    pause_split_ms: int = 450,
    min_pause_split_chars: int = 8,
    max_segment_chars: int = 45,
) -> list[dict[str, Any]]:
    """按终结标点、说话人切换、>450ms 停顿与 45 字软上限聚句生成 TranscriptSegment 字典列表。"""

    cleaned = _sanitize_words(words, speaker_turns=speaker_turns)
    if not cleaned:
        return []

    segments: list[dict[str, Any]] = []
    buf: list[dict[str, Any]] = []
    buf_chars = 0
    hard_max_chars = max(65, max_segment_chars + 20)

    def _flush() -> None:
        nonlocal buf, buf_chars
        if not buf:
            return
        seg_idx = len(segments) + 1
        token_objs = [
            TranscriptToken(
                text=item["text"],
                start_ms=item["start_ms"],
                end_ms=item["end_ms"],
                confidence=item["confidence"],
            )
            for item in buf
        ]
        token_dicts: list[dict[str, Any]] = []
        for tok in token_objs:
            td: dict[str, Any] = {
                "text": tok.text,
                "start_ms": tok.start_ms,
                "end_ms": tok.end_ms,
            }
            if tok.confidence is not None:
                td["confidence"] = tok.confidence
            token_dicts.append(td)

        seg_text = _join_token_text(token_objs)
        seg_payload: dict[str, Any] = {
            "id": f"sentence_{seg_idx:04d}",
            "start_ms": token_objs[0].start_ms,
            "end_ms": max(token_objs[-1].end_ms, token_objs[0].start_ms + 1),
            "text": seg_text,
            "tokens": token_dicts,
        }
        speakers = [item["speaker_id"] for item in buf if item["speaker_id"] is not None]
        if speakers:
            # 取句内出现最多的说话人（因切换即分句，通常唯一）
            seg_payload["speaker_id"] = max(set(speakers), key=speakers.count)
        segments.append(seg_payload)
        buf = []
        buf_chars = 0

    total = len(cleaned)
    for idx, cur in enumerate(cleaned):
        buf.append(cur)
        buf_chars += _non_punct_char_count(cur["base_text"])
        nxt = cleaned[idx + 1] if idx + 1 < total else None

        punct = cur["punctuation"]
        last_char = cur["text"].rstrip()[-1] if cur["text"].rstrip() else ""

        # 条件 1：当前词自带终结标点
        if (punct and any(ch in _TERMINAL_PUNCT for ch in punct)) or last_char in _TERMINAL_PUNCT:
            _flush()
            continue

        if nxt is None:
            _flush()
            continue

        # 条件 2：说话人切换强制分句
        cur_spk = cur["speaker_id"]
        nxt_spk = nxt["speaker_id"]
        if cur_spk is not None and nxt_spk is not None and cur_spk != nxt_spk:
            _flush()
            continue

        gap_ms = nxt["start_ms"] - cur["end_ms"]

        # 条件 3：> 450ms 停顿且当前句累计非标点字数 >= 8
        if gap_ms > pause_split_ms and buf_chars >= min_pause_split_chars:
            _flush()
            continue

        # 条件 4：防超长句熔断（>=45 字遇软标点或 >250ms 停顿；>=65 字强制切）
        is_soft_punct = (punct and any(ch in _SOFT_BREAK_PUNCT for ch in punct)) or (
            last_char in _SOFT_BREAK_PUNCT
        )
        if buf_chars >= max_segment_chars and (is_soft_punct or gap_ms > 250):
            _flush()
            continue
        if buf_chars >= hard_max_chars:
            _flush()
            continue

    _flush()
    return segments


def convert_local_transcript(
    raw: dict[str, Any],
    *,
    source_video: str | None = None,
    pause_split_ms: int = 450,
    min_pause_split_chars: int = 8,
    max_segment_chars: int = 45,
) -> dict[str, dict[str, Any]]:
    """将 local-asr-raw/v1 中间契约转为 cutpoint_lab 标准的 {transcript, vad} 结构。"""

    if not isinstance(raw, dict):
        raise ValueError("本地 ASR 输出必须为 JSON 对象")

    # 兼容 plugin_runner 标准信封（data 内含 local-asr-raw/v1）与直接契约字典
    payload = raw.get("data") if isinstance(raw.get("data"), dict) and "words" in raw["data"] else raw
    raw_words = payload.get("words") or []
    speaker_turns = payload.get("speaker_turns") or []

    segments = aggregate_words_to_segments(
        raw_words,
        speaker_turns=speaker_turns,
        pause_split_ms=pause_split_ms,
        min_pause_split_chars=min_pause_split_chars,
        max_segment_chars=max_segment_chars,
    )
    if not segments:
        raise ValueError("本地 ASR 未识别到有效人声")

    selected_ids = [seg["id"] for seg in segments]
    raw_dur = payload.get("duration_ms")
    duration_ms = (
        int(round(float(raw_dur)))
        if raw_dur is not None and float(raw_dur) > 0
        else max(seg["end_ms"] for seg in segments)
    )

    raw_vad = payload.get("vad_intervals") or []
    speech_intervals: list[dict[str, Any]] = []
    for item in raw_vad:
        if not isinstance(item, dict):
            continue
        s = max(0, int(round(float(item.get("start_ms", 0)))))
        e = int(round(float(item.get("end_ms", 0))))
        if e > s:
            entry: dict[str, Any] = {"start_ms": s, "end_ms": e}
            if item.get("confidence") is not None:
                entry["confidence"] = float(item["confidence"])
            speech_intervals.append(entry)

    engine = str(payload.get("engine") or "local")
    vad_source = f"local_{engine}_vad"
    if not speech_intervals:
        vad_source = f"local_{engine}_word_timestamps_proxy"
        for seg in segments:
            for tok in seg["tokens"]:
                entry = {"start_ms": tok["start_ms"], "end_ms": tok["end_ms"]}
                if tok.get("confidence") is not None:
                    entry["confidence"] = tok["confidence"]
                speech_intervals.append(entry)

    return {
        "transcript": {
            "source_video": source_video,
            "duration_ms": duration_ms,
            "selected_segment_ids": selected_ids,
            "segments": segments,
        },
        "vad": {
            "duration_ms": duration_ms,
            "speech_intervals": speech_intervals,
            "source": vad_source,
        },
    }


def _is_16k_mono_pcm16_wav(path: Path) -> bool:
    if not path.is_file() or path.suffix.lower() != ".wav":
        return False
    try:
        with wave.open(str(path), "rb") as wf:
            return wf.getframerate() == 16000 and wf.getnchannels() == 1 and wf.getsampwidth() == 2
    except (OSError, wave.Error):
        return False


@contextmanager
def _scoped_plugin_python_override(python_executable: Path | str | None) -> Iterator[None]:
    """将显式 python_executable 或 ASR_LOCAL_PYTHON 映射到 plugin_runner 识别的覆盖变量。"""

    explicit = str(python_executable) if python_executable else os.environ.get("ASR_LOCAL_PYTHON")
    if not explicit or os.environ.get("CUTPOINT_PLUGIN_PYTHON_ASR_LOCAL"):
        yield
        return

    with _ENV_OVERRIDE_LOCK:
        prev = os.environ.get("CUTPOINT_PLUGIN_PYTHON_ASR_LOCAL")
        os.environ["CUTPOINT_PLUGIN_PYTHON_ASR_LOCAL"] = explicit
        try:
            yield
        finally:
            if prev is None:
                os.environ.pop("CUTPOINT_PLUGIN_PYTHON_ASR_LOCAL", None)
            else:
                os.environ["CUTPOINT_PLUGIN_PYTHON_ASR_LOCAL"] = prev


class LocalSubprocessAsrRunner:
    """Layer 1 纯 stdlib 适配器：通过 plugin_runner 拉起 plugins/asr_local，复用 analysis_16k.wav。"""

    def __init__(
        self,
        *,
        engine: LocalEngine = "auto",
        model: str | None = None,
        diarize: bool = False,
        num_speakers: int | None = None,
        vocab: str | Path | None = None,
        hotwords: list[tuple[str, float]] | None = None,
        corrections_path: Path | None = None,
        language: str = "zh",
        plugin_dir: Path | None = None,
        repo_root: Path | None = None,
        python_executable: Path | str | None = None,
        cache_dir: Path | None = None,
        timeout_seconds: int = 3600,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.requested_engine: LocalEngine = engine
        self._resolved_engine: ResolvedLocalEngine = resolve_local_engine(engine)
        self.model: str = (model or "").strip() or DEFAULT_MODELS[self._resolved_engine]
        self.diarize = bool(diarize)
        self.num_speakers = num_speakers
        self.vocab = vocab
        self.hotwords = list(hotwords) if hotwords is not None else resolve_hotwords(
            vocab,
            corrections_path=corrections_path,
        )
        self.language = (language or "zh").strip() or "zh"
        self.plugin_dir = Path(plugin_dir).expanduser().resolve() if plugin_dir else None
        if repo_root is not None:
            self.repo_root: Path | None = Path(repo_root).expanduser().resolve()
        elif self.plugin_dir is not None and self.plugin_dir.parent.name == "plugins":
            self.repo_root = self.plugin_dir.parents[1]
        else:
            self.repo_root = None
        self.python_executable = python_executable
        self.cache_dir = Path(cache_dir).expanduser() if cache_dir else None
        self.timeout_seconds = timeout_seconds
        self.on_progress = on_progress

    @property
    def resolved_engine(self) -> ResolvedLocalEngine:
        return self._resolved_engine

    @property
    def cache_namespace(self) -> str:
        """生成独立缓存命名空间，防止与云端或其他本地引擎缓存串台。"""

        model_slug = _slugify_model(self.model)
        suffix = "-diarize" if self.diarize else ""
        return f"local-{self._resolved_engine}-{model_slug}{suffix}"

    @property
    def display_name(self) -> str:
        diar = " + CAM++" if self.diarize else ""
        return f"Local {self._resolved_engine} ({self.model}{diar})"

    def _prepare_wav(self, media_path: Path, run_root: Path, analysis_wav: Path | None) -> Path:
        if analysis_wav is not None and Path(analysis_wav).is_file():
            return Path(analysis_wav)
        if _is_16k_mono_pcm16_wav(media_path):
            return media_path
        target = run_root / "analysis_16k.wav"
        extract_audio(media_path, target, timeout_seconds=min(self.timeout_seconds, 600))
        return target

    def _raise_friendly_plugin_error(self, exc_or_result: Any) -> None:
        exit_code = getattr(exc_or_result, "exit_code", int(PluginExitCode.RUNTIME_ERROR))
        stderr_tail = getattr(exc_or_result, "stderr_tail", getattr(exc_or_result, "stderr", ""))
        err_dict = getattr(exc_or_result, "error", None)
        base_msg = (
            err_dict.get("message")
            if isinstance(err_dict, dict) and err_dict.get("message")
            else str(exc_or_result)
        )
        cache_hint = str(self.cache_dir or (Path.home() / ".talkcut" / "cache" / "models"))
        if exit_code == 10:
            raise RuntimeError(
                f"本地 ASR 引擎不可用（exit 10）：{base_msg}。"
                "可切换 --local-engine sherpa-paraformer，或确认 uv / 本地依赖已安装。"
            )
        if exit_code == 11:
            raise RuntimeError(
                f"本地 ASR 模型未就绪或离线缺失（exit 11）：{base_msg}。"
                f"可将模型预置到 {cache_hint}，或检查网络/国内镜像 HF_ENDPOINT=https://hf-mirror.com。"
            )
        if exit_code == 12:
            raise RuntimeError(
                f"本地 ASR 下载或推理失败（exit 12）：{base_msg}"
                + (f"\n{stderr_tail}" if stderr_tail else "")
            )
        raise RuntimeError(f"本地 ASR 子进程失败（exit {exit_code}）：{base_msg}")

    def transcribe(
        self,
        media_path: Path,
        run_root: Path,
        *,
        source_video: str,
        analysis_wav: Path | None = None,
    ) -> dict[str, dict[str, Any]]:
        """执行本地离线词级转写并返回标准 {transcript, vad} 字典。"""

        media_path = Path(media_path)
        run_root = Path(run_root)
        run_root.mkdir(parents=True, exist_ok=True)

        wav_path = self._prepare_wav(media_path, run_root, analysis_wav)
        hotword_artifacts = write_hotwords_artifacts(self.hotwords, self._resolved_engine, run_root)
        out_path = run_root / "local-asr-raw.json"

        request_payload: dict[str, Any] = {
            "schema_version": "talkcut.plugin_req/v1",
            "action": "transcribe",
            "params": {
                "engine": self._resolved_engine,
                "model": self.model,
                "wav": str(wav_path),
                "diarize": self.diarize,
                "num_speakers": self.num_speakers,
                "language": self.language,
                "cache_dir": str(self.cache_dir) if self.cache_dir else None,
                "hotwords_json": hotword_artifacts.get("hotwords_json"),
                "hotwords_txt": hotword_artifacts.get("hotwords_txt"),
            },
        }

        cmd_args = ["--action", "transcribe"]
        env_extra: dict[str, str] = {}
        if self.cache_dir is not None:
            env_extra["TALKCUT_MODEL_CACHE_DIR"] = str(self.cache_dir)

        try:
            with _scoped_plugin_python_override(self.python_executable):
                result = run_plugin(
                    "asr_local",
                    cmd_args,
                    input_payload=request_payload,
                    output_path=out_path,
                    secret_keys=("HF_TOKEN", "MODELSCOPE_API_TOKEN"),
                    timeout_sec=float(self.timeout_seconds),
                    on_progress=self.on_progress,
                    env_extra=env_extra or None,
                    repo_root=self.repo_root,
                    check=False,
                )
        except PluginError as exc:
            self._raise_friendly_plugin_error(exc)
            raise  # pragma: no cover

        if not result.ok or not isinstance(result.output_data, dict):
            self._raise_friendly_plugin_error(result)

        assert result.output_data is not None
        return convert_local_transcript(result.output_data, source_video=source_video)

    def transcribe_batch(
        self,
        wav_paths: list[Path],
        run_root: Path,
        *,
        source_video: str = "",
    ) -> list[dict[str, dict[str, Any]]]:
        """批量转写多个短 WAV 片段（供 export_qa 接缝回检单次拉起、零重复加载模型权重）。"""

        if not wav_paths:
            return []
        run_root = Path(run_root)
        run_root.mkdir(parents=True, exist_ok=True)
        out_path = run_root / "local-asr-batch.json"

        request_payload: dict[str, Any] = {
            "schema_version": "talkcut.plugin_req/v1",
            "action": "transcribe_batch",
            "params": {
                "engine": self._resolved_engine,
                "model": self.model,
                "wav_list": [str(Path(p)) for p in wav_paths],
                "diarize": False,
                "language": self.language,
                "cache_dir": str(self.cache_dir) if self.cache_dir else None,
            },
        }

        try:
            with _scoped_plugin_python_override(self.python_executable):
                result = run_plugin(
                    "asr_local",
                    ["--action", "transcribe_batch"],
                    input_payload=request_payload,
                    output_path=out_path,
                    secret_keys=("HF_TOKEN", "MODELSCOPE_API_TOKEN"),
                    timeout_sec=float(self.timeout_seconds),
                    on_progress=self.on_progress,
                    repo_root=self.repo_root,
                    check=False,
                )
        except PluginError as exc:
            self._raise_friendly_plugin_error(exc)
            raise  # pragma: no cover

        if not result.ok or not isinstance(result.output_data, dict):
            self._raise_friendly_plugin_error(result)

        assert result.output_data is not None
        data = result.output_data.get("data") if isinstance(result.output_data.get("data"), dict) else result.output_data
        items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(items, list) or len(items) != len(wav_paths):
            raise RuntimeError("本地 ASR 批量转写返回条目数量与请求不匹配")

        converted: list[dict[str, dict[str, Any]]] = []
        for item in items:
            if not isinstance(item, dict) or not (item.get("words") or []):
                converted.append(
                    {
                        "transcript": {
                            "source_video": source_video,
                            "duration_ms": int(item.get("duration_ms", 0)) if isinstance(item, dict) else 0,
                            "selected_segment_ids": [],
                            "segments": [],
                        },
                        "vad": {"duration_ms": 0, "speech_intervals": [], "source": "local_batch_empty"},
                    }
                )
            else:
                converted.append(convert_local_transcript(item, source_video=source_video))
        return converted


__all__ = [
    "DEFAULT_MODELS",
    "LocalEngine",
    "LocalSubprocessAsrRunner",
    "ResolvedLocalEngine",
    "aggregate_words_to_segments",
    "convert_local_transcript",
    "resolve_hotwords",
    "resolve_local_engine",
    "write_hotwords_artifacts",
]
