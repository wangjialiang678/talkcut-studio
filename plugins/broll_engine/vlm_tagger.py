from __future__ import annotations

import base64
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
import re
from typing import Any
import urllib.error
import urllib.request


DASHSCOPE_CHAT_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
DEFAULT_CLOUD_VLM_MODEL = "qwen-vl-plus"
DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434/api/chat"
DEFAULT_OLLAMA_VLM_MODEL = "qwen2.5vl:7b"
DEFAULT_MLX_VLM_MODEL = "mlx-community/Qwen2.5-VL-7B-Instruct-4bit"

VALID_SHOT_TYPES: frozenset[str] = frozenset({"closeup", "medium", "wide", "aerial", "screen", "macro"})
VALID_CAMERA_MOTIONS: frozenset[str] = frozenset({"static", "pan", "tilt", "dolly", "handheld", "drone"})
VALID_COLOR_TONES: frozenset[str] = frozenset({"warm", "cool", "neutral", "cool_dark", "warm_dark", "bright"})
VALID_MOODS: frozenset[str] = frozenset(
    {"calm", "energetic", "tech", "cinematic", "corporate", "warm_life", "dramatic", "minimal"}
)

TAGGING_SYSTEM_PROMPT = (
    "你是专业影视空镜素材编目员。输入是一张 3×1 横拼精灵图（代表 15%/50%/85% 三个时刻）。"
    "请严格输出单个合法 JSON 对象（不要任何 Markdown 解释文字），包含以下字段：\n"
    "desc_zh, desc_en, tags_zh (数组), tags_en (数组), shot_type (closeup|medium|wide|aerial|screen|macro), "
    "camera_motion (static|pan|tilt|dolly|handheld|drone), has_frontal_face (bool), face_count (int), "
    "has_text_or_watermark (bool), dominant_colors (hex 数组), "
    "color_tone (warm|cool|neutral|cool_dark|warm_dark|bright), "
    "mood (calm|energetic|tech|cinematic|corporate|warm_life|dramatic|minimal 子集), quality_score (1.0..5.0)。"
)

SCORING_SYSTEM_PROMPT = (
    "你是严谨的口播空镜质检审片员。根据口播语义与候选缩略图，严格输出单个合法 JSON 对象：\n"
    "relevance (1..5), cleanliness (1..5), face_safety (1..5), tone_harmony (1..5), "
    "has_watermark_or_text (bool), has_frontal_face (bool), brief_reason_zh (不超过30字中文评语)。"
)

HttpPostFn = Callable[[str, dict[str, str], dict[str, Any], float], tuple[int, dict[str, Any]]]


def default_http_post_json(
    url: str,
    headers: dict[str, str],
    body: dict[str, Any],
    timeout_s: float = 45.0,
) -> tuple[int, dict[str, Any]]:
    """纯 stdlib urllib POST JSON（零外部重依赖）。"""

    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req_headers = {"Content-Type": "application/json", "User-Agent": "TalkCut-BrollVLM/1.0", **headers}
    req = urllib.request.Request(url, data=data, headers=req_headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return int(resp.status), json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        try:
            parsed = json.loads(raw) if raw.strip() else {"error": raw}
        except json.JSONDecodeError:
            parsed = {"error": raw}
        return int(exc.code), parsed


def extract_json_object(raw_text: str) -> dict[str, Any]:
    """容错解析 VLM 输出（自动剥离 ```json 代码块与前后冗余文本）。"""

    text = str(raw_text or "").strip()
    if not text:
        raise ValueError("VLM 返回空内容")
    fence = re.search(r"```(?:json)?\s*\n?(.*?)\n?```", text, re.DOTALL | re.IGNORECASE)
    if fence:
        text = fence.group(1).strip()
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        parsed = json.loads(text[start : end + 1])
        if isinstance(parsed, dict):
            return parsed
    raise ValueError(f"无法从 VLM 输出解析 JSON 对象: {text[:120]!r}")


def _encode_image_b64(image_path: str | Path) -> tuple[str, str]:
    p = Path(image_path)
    raw = p.read_bytes()
    ext = p.suffix.lower()
    mime = "image/png" if ext == ".png" else "image/webp" if ext == ".webp" else "image/jpeg"
    return mime, base64.b64encode(raw).decode("ascii")


def normalize_tag_result(raw: Mapping[str, Any], *, tag_status: str) -> dict[str, Any]:
    shot = str(raw.get("shot_type") or "medium").strip().lower()
    if shot not in VALID_SHOT_TYPES:
        shot = "medium"
    motion = str(raw.get("camera_motion") or "static").strip().lower()
    if motion not in VALID_CAMERA_MOTIONS:
        motion = "static"
    tone = str(raw.get("color_tone") or "neutral").strip().lower()
    if tone not in VALID_COLOR_TONES:
        tone = "neutral"
    moods = [str(m).strip().lower() for m in (raw.get("mood") or []) if str(m).strip().lower() in VALID_MOODS]
    if not moods:
        moods = ["calm"]
    try:
        q = max(1.0, min(5.0, float(raw.get("quality_score", 3.5))))
    except (TypeError, ValueError):
        q = 3.5

    return {
        "desc_zh": str(raw.get("desc_zh") or "").strip(),
        "desc_en": str(raw.get("desc_en") or "").strip(),
        "tags_zh": [str(t).strip() for t in (raw.get("tags_zh") or []) if str(t).strip()],
        "tags_en": [str(t).strip().lower() for t in (raw.get("tags_en") or []) if str(t).strip()],
        "shot_type": shot,
        "camera_motion": motion,
        "has_frontal_face": bool(raw.get("has_frontal_face", False)),
        "face_count": max(0, int(raw.get("face_count") or 0)),
        "has_text_or_watermark": bool(raw.get("has_text_or_watermark", False)),
        "dominant_colors": [str(c).strip() for c in (raw.get("dominant_colors") or []) if str(c).strip()][:5],
        "color_tone": tone,
        "mood": moods,
        "quality_score": round(q, 2),
        "tag_status": tag_status,
    }


def _heuristic_tags_from_path(image_path: str | Path) -> dict[str, Any]:
    p = Path(image_path)
    stem = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", p.stem)
    parts = [tok for tok in re.split(r"[\s_\-/\\.,]+", stem) if tok]
    tags_zh = [t for t in parts if re.search(r"[\u4e00-\u9fff]", t)]
    tags_en = [t.lower() for t in parts if re.fullmatch(r"[a-zA-Z]{2,}", t)]
    return normalize_tag_result(
        {
            "desc_zh": " ".join(tags_zh) or "本地空镜素材",
            "desc_en": " ".join(tags_en) or "local broll clip",
            "tags_zh": tags_zh,
            "tags_en": tags_en,
            "quality_score": 3.5,
        },
        tag_status="heuristic",
    )


class DualModeVlmClient:
    """双模 VLM 引擎：云端 DashScope Qwen-VL（默认） + 离线 MLX-VLM / Ollama / None 零上传降级。"""

    def __init__(
        self,
        *,
        mode: str = "cloud",
        model: str | None = None,
        api_key: str | None = None,
        ollama_url: str | None = None,
        http_post: HttpPostFn | None = None,
        mlx_runner: Callable[[Path, str, str, str], str] | None = None,
    ) -> None:
        self.mode = str(mode or "cloud").strip().lower()
        if self.mode not in {"cloud", "mlx", "ollama", "none"}:
            raise ValueError(f"不支持的 VLM 模式: {mode!r}，可选 cloud|mlx|ollama|none")
        self.model = model
        self.api_key = (api_key or os.environ.get("DASHSCOPE_API_KEY") or "").strip()
        self.ollama_url = (ollama_url or os.environ.get("OLLAMA_VLM_URL") or DEFAULT_OLLAMA_URL).strip()
        self.http_post = http_post or default_http_post_json
        self.mlx_runner = mlx_runner

    def _call_vlm_text(self, image_path: Path, system_prompt: str, user_prompt: str) -> tuple[str, str]:
        if self.mode == "cloud":
            if not self.api_key:
                raise RuntimeError("缺少 DASHSCOPE_API_KEY，无法调用云端 Qwen-VL（可切换 --local-vlm mlx|ollama|none）")
            mime, b64 = _encode_image_b64(image_path)
            payload = {
                "model": self.model or DEFAULT_CLOUD_VLM_MODEL,
                "temperature": 0.1,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {
                        "role": "user",
                        "content": [
                            {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
                            {"type": "text", "text": user_prompt},
                        ],
                    },
                ],
            }
            status, resp = self.http_post(
                DASHSCOPE_CHAT_URL,
                {"Authorization": f"Bearer {self.api_key}"},
                payload,
                45.0,
            )
            if status != 200:
                raise RuntimeError(f"DashScope VLM 返回 HTTP {status}: {resp}")
            content = resp["choices"][0]["message"]["content"]
            if isinstance(content, list):
                content = "".join(str(p.get("text") or "") for p in content if isinstance(p, Mapping))
            return str(content), "vlm_cloud"

        if self.mode == "ollama":
            _, b64 = _encode_image_b64(image_path)
            payload = {
                "model": self.model or os.environ.get("OLLAMA_VLM_MODEL") or DEFAULT_OLLAMA_VLM_MODEL,
                "stream": False,
                "format": "json",
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt, "images": [b64]},
                ],
            }
            status, resp = self.http_post(self.ollama_url, {}, payload, 90.0)
            if status != 200:
                raise RuntimeError(f"Ollama VLM 返回 HTTP {status}: {resp}")
            content = ((resp.get("message") or {}).get("content")) if isinstance(resp, Mapping) else ""
            return str(content or ""), "vlm_local"

        if self.mode == "mlx":
            os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
            model_name = self.model or DEFAULT_MLX_VLM_MODEL
            if self.mlx_runner is not None:
                return self.mlx_runner(image_path, model_name, system_prompt, user_prompt), "vlm_local"
            try:
                from mlx_vlm import generate, load  # type: ignore[import-not-found]
            except ImportError as exc:
                raise RuntimeError(
                    "未安装 mlx-vlm，请运行 `uv run --project plugins/broll_engine --extra local-vlm ...` 或切换 --local-vlm ollama|none"
                ) from exc
            mlx_model, processor = load(model_name)
            prompt = f"{system_prompt}\n\n{user_prompt}"
            output = generate(mlx_model, processor, prompt, image=[str(image_path)], max_tokens=512, verbose=False)
            return str(output), "vlm_local"

        raise RuntimeError("VLM 模式为 none")

    def tag_strip_image(self, image_path: str | Path, *, orientation: str = "portrait") -> dict[str, Any]:
        """对 3×1 精灵图执行结构化打标（绝不上传原视频）。"""

        p = Path(image_path)
        if self.mode == "none" or not p.is_file():
            return _heuristic_tags_from_path(p)
        raw_text, tag_status = self._call_vlm_text(
            p,
            TAGGING_SYSTEM_PROMPT,
            f"请分析这张 {orientation} 空镜 3 帧拼图并按要求输出严格 JSON。",
        )
        parsed = extract_json_object(raw_text)
        return normalize_tag_result(parsed, tag_status=tag_status)

    def score_candidate_thumbnail(
        self,
        image_path: str | Path,
        *,
        spoken_text: str,
        trigger_word: str,
        color_tone: str = "neutral",
    ) -> dict[str, Any]:
        """对单条在线素材缩略图执行四维质量打分。"""

        p = Path(image_path)
        user_prompt = (
            f"口播原句：「{spoken_text}」\n触发词：「{trigger_word}」\n"
            f"目标基调：{color_tone}\n"
            "请评估这张候选缩略图的相关度、画面干净度（无水印/无字幕字）、无抢镜正脸、色调协调度，严格输出 JSON。"
        )
        raw_text, _ = self._call_vlm_text(p, SCORING_SYSTEM_PROMPT, user_prompt)
        parsed = extract_json_object(raw_text)
        return sanitize_quality_score(parsed)


# ============ 四维质量复审硬淘汰门禁 ============


def sanitize_quality_score(raw: Mapping[str, Any]) -> dict[str, Any]:
    def _num(key: str, default: float = 3.5) -> float:
        try:
            return round(max(0.0, min(5.0, float(raw.get(key, default)))), 2)
        except (TypeError, ValueError):
            return default

    relevance = _num("relevance", 3.5)
    cleanliness = _num("cleanliness", 4.0)
    face_safety = _num("face_safety", 4.0)
    tone_harmony = _num("tone_harmony", 4.0)
    has_wm = bool(raw.get("has_watermark_or_text", False))
    has_face = bool(raw.get("has_frontal_face", False))
    weighted = round(0.45 * relevance + 0.25 * cleanliness + 0.15 * face_safety + 0.15 * tone_harmony, 3)

    return {
        "relevance": relevance,
        "cleanliness": cleanliness,
        "face_safety": face_safety,
        "tone_harmony": tone_harmony,
        "has_watermark_or_text": has_wm,
        "has_frontal_face": has_face,
        "watermark_free": not has_wm,
        "no_competing_face": not has_face,
        "color_harmony": tone_harmony,
        "total": weighted,
        "brief_reason_zh": str(raw.get("brief_reason_zh") or "").strip()[:40],
    }


def evaluate_candidate_gate(
    scores: Mapping[str, Any],
    *,
    allow_frontal_face: bool = False,
) -> tuple[bool, str | None, float]:
    """执行 §3.3 硬淘汰门禁：
    1) 水印/文字一票否决；
    2) 抢镜正脸（未显式允许）扣至 0 分淘汰；
    3) relevance < 3.0 跑题淘汰；
    4) 加权总分 < 3.2 淘汰。
    """

    if bool(scores.get("has_watermark_or_text")):
        return False, "watermark_or_text", 0.0
    if bool(scores.get("has_frontal_face")) and not allow_frontal_face:
        return False, "competing_frontal_face", 0.0
    rel = float(scores.get("relevance") or 0.0)
    if rel < 3.0:
        return False, "off_topic", float(scores.get("total") or 0.0)
    weighted = round(
        0.45 * rel
        + 0.25 * float(scores.get("cleanliness") or 0.0)
        + 0.15 * float(scores.get("face_safety") or 0.0)
        + 0.15 * float(scores.get("tone_harmony") or 0.0),
        3,
    )
    if weighted < 3.2:
        return False, "low_weighted_score", weighted
    return True, None, weighted


def review_and_filter_candidates(
    candidates: Sequence[Mapping[str, Any]],
    *,
    spoken_text: str,
    trigger_word: str,
    allow_frontal_face: bool = False,
    color_tone: str = "neutral",
    vlm_client: DualModeVlmClient | None = None,
    scorer_fn: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
    max_candidates: int = 6,
    concurrency: int = 4,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """并发复审最多 6 条候选缩略图并淘汰水印/抢镜正脸/跑题项；无 VLM 时降级标 vlm_verified=False。"""

    pool_cands = [dict(c) for c in candidates[:max_candidates]]
    if not pool_cands:
        return [], []

    can_run_vlm = scorer_fn is not None or (
        vlm_client is not None
        and vlm_client.mode != "none"
        and (vlm_client.mode != "cloud" or bool(vlm_client.api_key))
    )

    if not can_run_vlm:
        for c in pool_cands:
            c["vlm_verified"] = False
            c.setdefault(
                "vlm_scores",
                {
                    "relevance": 3.5,
                    "cleanliness": 3.5,
                    "face_safety": 3.5,
                    "tone_harmony": 3.5,
                    "watermark_free": True,
                    "no_competing_face": True,
                    "total": 3.5,
                    "brief_reason_zh": "未经 VLM 复审，请人工目检",
                },
            )
        return pool_cands, []

    def _eval_one(cand: dict[str, Any]) -> tuple[dict[str, Any], bool, str | None]:
        if scorer_fn is not None:
            raw_s = scorer_fn(cand)
            scores = sanitize_quality_score(raw_s)
        else:
            assert vlm_client is not None
            thumb = cand.get("preview_thumb_rel_path")
            if not thumb or not Path(str(thumb)).is_file():
                cand["vlm_verified"] = False
                return cand, True, None
            scores = vlm_client.score_candidate_thumbnail(
                str(thumb),
                spoken_text=spoken_text,
                trigger_word=trigger_word,
                color_tone=color_tone,
            )

        passed, reason, weighted = evaluate_candidate_gate(scores, allow_frontal_face=allow_frontal_face)
        scores["total"] = weighted
        cand["vlm_scores"] = scores
        cand["vlm_verified"] = True
        cand["score"] = round(weighted * 20.0, 2)
        if not passed:
            cand["rejected_reason"] = reason
        return cand, passed, reason

    kept: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []

    with ThreadPoolExecutor(max_workers=max(1, min(concurrency, len(pool_cands)))) as pool:
        futs = [pool.submit(_eval_one, c) for c in pool_cands]
        for fut in as_completed(futs):
            cand, passed, _ = fut.result()
            if passed:
                kept.append(cand)
            else:
                rejected.append(cand)

    kept.sort(key=lambda c: (-float((c.get("vlm_scores") or {}).get("total") or 0.0), str(c.get("candidate_id") or "")))
    return kept, rejected


__all__ = [
    "DASHSCOPE_CHAT_URL",
    "DEFAULT_CLOUD_VLM_MODEL",
    "DEFAULT_MLX_VLM_MODEL",
    "DEFAULT_OLLAMA_URL",
    "DEFAULT_OLLAMA_VLM_MODEL",
    "DualModeVlmClient",
    "default_http_post_json",
    "evaluate_candidate_gate",
    "extract_json_object",
    "normalize_tag_result",
    "review_and_filter_candidates",
    "sanitize_quality_score",
]
