from __future__ import annotations

from bisect import bisect_left
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
import re
from pathlib import Path
from typing import Any

from ..brand_profile import default_brand_profile, load_brand_profile
from ..contracts import (
    SCHEMA_BROLL_PLAN,
    SCHEMA_OVERLAY_SPEC,
    atomic_write_json,
    canonical_sha256,
    file_sha256,
    read_json,
    validate_contract,
)
from .library import BrollLibrary, classify_orientation, probe_media_file
from .placement import (
    DEFAULT_FADE_MS,
    assign_sfx_cues,
    compute_placement,
)


# ============ 常量与优先级定义 ============

DENSITY_MIN_GAP_MS: dict[str, int] = {
    "sparse": 10_000,
    "balanced": 7_000,
    "dense": 4_500,
    "rich": 1_800,
}

SOURCE_PRIORITY: dict[str, int] = {
    "proof": 4,
    "graphic": 3,
    "local": 2,
    "stock": 1,
}

DEFAULT_PROTECT_HOOK_MS = 3_500
DEFAULT_PROTECT_OUTRO_MS = 4_000
MIN_SLOT_DURATION_MS = 2_000
MAX_SLOT_DURATION_MS = 6_000
RICH_TARGET_MIN_SLOT_MS = 4_500
RICH_MIN_SLOT_MS = 4_000
RICH_MAX_SLOT_MS = 12_000
SOURCE_COOLDOWN_MS = 45_000
CLOSEUP_COOLDOWN_MS = 60_000
RICH_RUN_TARGET_MS = 18_000
RICH_RUN_MAX_MS = 25_000
RICH_BREATH_MS = 3_000
RICH_COVERAGE_CAP = 0.55
AUTO_MIN_LOCAL_ASSETS = 3
AUTO_MIN_LOCAL_DURATION_MS = 60_000
CUT_ENTRY_SNAP_MS = 250
CUT_EXIT_GUARD_MS = 300
CUT_EXIT_SHRINK_MARGIN_MS = 350
SRT_DELAY_BUFFER_MS = 120

LOCAL_HIGH_SCORE_THRESHOLD = 72.0
LOCAL_MID_SCORE_THRESHOLD = 55.0
LOCAL_OFFLINE_MIN_SCORE = 45.0

AVOID_OVERLAY_KINDS: frozenset[str] = frozenset({"chapterCard", "slam", "qaCard"})

# §3.1 抽象商业黑话/违和词黑名单（禁止直接送往外网图库）
ABSTRACT_WORD_BLACKLIST: tuple[str, ...] = (
    "empowerment",
    "synergy",
    "efficiency",
    "strategy",
    "innovation",
    "solution",
    "transformation",
    "ecosystem",
    "paradigm",
    "methodology",
    "abstract concept",
    "ai brain",
    "digital matrix",
    "business success",
)

_BLACKLIST_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(term) for term in sorted(ABSTRACT_WORD_BLACKLIST, key=len, reverse=True)) + r")\b",
    re.IGNORECASE,
)

# 内置离线中文概念 -> 具象英文视觉动作词三元组 (primary_action, detail_closeup, ambient_fallback)
ZH_EN_VISUAL_LEXICON: tuple[tuple[tuple[str, ...], tuple[str, str, str]], ...] = (
    (
        ("敲代码", "写代码", "编程", "程序员", "代码", "开发", "调试", "终端", "bug", "部署"),
        (
            "developer typing code on glowing laptop dark studio",
            "close up hands typing mechanical keyboard screen light",
            "modern dark desk setup dual monitor night workspace",
        ),
    ),
    (
        ("模型", "AI", "人工智能", "大模型", "算力", "本地模型", "推理", "训练", "Agent", "智能体"),
        (
            "engineer working on laptop terminal dark tech office",
            "close up hands on laptop trackpad glowing code screen",
            "minimal dark computer workstation warm desk lamp night",
        ),
    ),
    (
        ("会议", "讨论", "团队", "协作", "头脑风暴", "沟通", "开会", "创业", "孵化器"),
        (
            "small team discussing notes around modern office table",
            "close up hands pointing whiteboard sticky notes marker",
            "warm sunlit coworking studio glass wall minimalist interior",
        ),
    ),
    (
        ("剪辑", "视频", "拍摄", "镜头", "相机", "录音", "口播", "播客", "灯光"),
        (
            "filmmaker adjusting studio camera lens soft warm lighting",
            "close up hands editing video timeline monitor dark desk",
            "modern video studio microphone boom arm warm tungsten light",
        ),
    ),
    (
        ("城市", "夜景", "航拍", "街头", "通勤", "地铁", "加班", "深夜"),
        (
            "aerial night city skyline glowing streets moving traffic",
            "close up rain drops city window neon bokeh night",
            "cinematic urban architecture twilight warm street lights",
        ),
    ),
    (
        ("咖啡", "工作台", "桌面", "办公", "笔记", "阅读", "写作", "书"),
        (
            "person pouring coffee beside open laptop wooden desk",
            "close up hand writing notebook fountain pen morning light",
            "cozy minimal home office warm sunlight desk plant",
        ),
    ),
    (
        ("服务器", "机房", "数据", "硬件", "芯片", "电脑", "Mac", "显卡"),
        (
            "technician inspecting server rack blinking lights dark room",
            "close up circuit board metallic microchip studio macro",
            "clean modern hardware workbench aluminum laptop desk",
        ),
    ),
    (
        ("客户", "产品", "手机", "演示", "用户", "下单", "体验", "App"),
        (
            "person scrolling smartphone screen cafe table natural light",
            "close up fingers tapping mobile app interface glass screen",
            "modern retail studio warm interior depth of field",
        ),
    ),
    (
        ("教育", "课程", "学习", "讲台", "演讲", "课堂", "训练营"),
        (
            "speaker gesturing workshop room attentive audience warm light",
            "close up student taking notes notebook beside laptop",
            "bright modern seminar room wooden desks minimalist design",
        ),
    ),
)

_URL_RE = re.compile(r"https?://[^\s<>\"'）)】，。；！？]+")
_PROOF_KEYWORDS = (
    "github",
    "arxiv",
    "huggingface",
    "官网",
    "文档",
    "开源仓库",
    "仓库",
    "论文",
    "benchmark",
    "实测日志",
    "命令行",
    "终端输出",
    "pytest",
    "网页",
    "页面",
)
_GRAPHIC_KEYWORDS = (
    "三步",
    "四步",
    "五步",
    "第一步",
    "步骤",
    "流程",
    "公式",
    "架构",
    "框架",
    "对比",
    "指标",
    "飞轮",
    "闭环",
    "原则",
    "法则",
    "增长",
    "降低",
    "提升",
    "成本",
    "效率",
)
_METRIC_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(%|倍|ms|毫秒|秒|小时|万|亿|x|X)")
_SRT_TIME_RE = re.compile(
    r"(\d{2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2})[,.](\d{3})"
)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_PUNCT_RE = re.compile(r"[\s，。！？、；：,.!?;:\"'“”‘’()（）\[\]【】—…·\-]+")
_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")


class BrollPlanError(ValueError):
    """空镜规划参数或输入契约错误（携带 CLI 规范退出码）。"""

    def __init__(self, message: str, *, exit_code: int = 2) -> None:
        super().__init__(message)
        self.exit_code = exit_code


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


# ============ 双入口输入归一化（handoff.json 或外部 MP4 + SRT） ============


@dataclass
class NormalizedTimeline:
    """规划器统一消费的时间轴输入（兼容 talkcut handoff.json 与外部 MP4+SRT）。"""

    project_id: str
    cut_name: str
    handoff_sha256: str
    timing_precision: str  # "word_exact" | "srt_estimated"
    width: int
    height: int
    fps: float
    duration_ms: int
    orientation: str
    segments: list[dict[str, Any]]
    cuts_ms: list[int] = field(default_factory=list)
    chapters: list[dict[str, Any]] = field(default_factory=list)
    quotes: list[dict[str, Any]] = field(default_factory=list)
    video_path: str | None = None
    project_dir: Path | None = None
    camera_plan: dict[str, Any] | None = None
    overlay_spec: dict[str, Any] | None = None
    brand_profile: dict[str, Any] | None = None


def parse_srt_text(srt_text: str) -> list[dict[str, Any]]:
    """解析标准 SRT 字幕文本为规范 segment 列表。"""

    blocks = re.split(r"\r?\n\s*\r?\n", srt_text.strip())
    segments: list[dict[str, Any]] = []
    idx = 0
    for block in blocks:
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if not lines:
            continue
        time_idx = None
        m = None
        for i, line in enumerate(lines[:2]):
            m = _SRT_TIME_RE.search(line)
            if m:
                time_idx = i
                break
        if m is None or time_idx is None:
            continue
        h1, m1, s1, ms1, h2, m2, s2, ms2 = (int(g) for g in m.groups())
        start_ms = ((h1 * 60 + m1) * 60 + s1) * 1000 + ms1
        end_ms = ((h2 * 60 + m2) * 60 + s2) * 1000 + ms2
        if end_ms <= start_ms:
            continue
        raw_text = " ".join(lines[time_idx + 1 :])
        clean_text = _HTML_TAG_RE.sub("", raw_text).strip()
        if not clean_text:
            continue
        idx += 1
        segments.append(
            {
                "id": f"srt_{idx:04d}",
                "start_ms": start_ms,
                "end_ms": end_ms,
                "text": clean_text,
                "tokens": [],
            }
        )
    return segments


def _estimate_srt_word_timing(
    sentence: str,
    trigger_word: str,
    seg_start_ms: int,
    seg_end_ms: int,
    *,
    delay_buffer_ms: int = SRT_DELAY_BUFFER_MS,
) -> tuple[int, int]:
    """SRT 无词级时间戳的权重线性插值 + 保守延后缓冲（中文 1.0，英文词 1.5，标点 0.0）。"""

    pos = sentence.lower().find(trigger_word.lower())
    if pos < 0:
        return min(seg_end_ms, seg_start_ms + delay_buffer_ms), seg_end_ms

    def _weighted_units(substr: str) -> float:
        total = 0.0
        i = 0
        n = len(substr)
        while i < n:
            ch = substr[i]
            if _CJK_CHAR_RE.match(ch):
                total += 1.0
                i += 1
            elif ch.isalnum():
                j = i
                while j < n and substr[j].isalnum() and not _CJK_CHAR_RE.match(substr[j]):
                    j += 1
                total += 1.5
                i = j
            else:
                i += 1
        return total

    total_w = max(1.0, _weighted_units(sentence))
    before_w = _weighted_units(sentence[:pos])
    word_w = max(0.5, _weighted_units(sentence[pos : pos + len(trigger_word)]))

    dur = max(1, seg_end_ms - seg_start_ms)
    est_start = seg_start_ms + int(round(dur * (before_w / total_w))) + delay_buffer_ms
    est_end = seg_start_ms + int(round(dur * (min(total_w, before_w + word_w) / total_w))) + delay_buffer_ms
    est_start = max(seg_start_ms, min(seg_end_ms, est_start))
    est_end = max(est_start + 100, min(seg_end_ms + delay_buffer_ms, est_end))
    return est_start, est_end


def _find_exact_word_timing(
    segment: Mapping[str, Any],
    trigger_word: str,
    *,
    timing_precision: str,
) -> tuple[int, int] | None:
    """定位触发词在原句中的精确毫秒起止（word_exact 走 tokens[]，srt_estimated 走权重插值+120ms）。"""

    text = str(segment.get("text") or "")
    seg_start = int(segment.get("start_ms") or 0)
    seg_end = int(segment.get("end_ms") or seg_start)
    if not text or not trigger_word:
        return None

    low_text = text.lower()
    low_trig = trigger_word.strip().lower()
    if not low_trig or low_trig not in low_text:
        return None

    tokens = segment.get("tokens")
    if timing_precision == "word_exact" and isinstance(tokens, Sequence) and len(tokens) > 0:
        # 构造归一化无空白字符序列映射到每个 token，精确匹配跨词短语
        clean_target = re.sub(r"\s+", "", low_trig)
        assembled = ""
        char_to_tok: list[int] = []
        for idx, tok in enumerate(tokens):
            if not isinstance(tok, Mapping):
                continue
            t_txt = re.sub(r"\s+", "", str(tok.get("text") or "").lower())
            if not t_txt:
                continue
            assembled += t_txt
            char_to_tok.extend([idx] * len(t_txt))
        match_pos = assembled.find(clean_target)
        if match_pos >= 0 and match_pos < len(char_to_tok):
            first_tok = tokens[char_to_tok[match_pos]]
            last_idx = min(len(char_to_tok) - 1, match_pos + len(clean_target) - 1)
            last_tok = tokens[char_to_tok[last_idx]]
            t_start = int(first_tok.get("start_ms", seg_start))
            t_end = int(last_tok.get("end_ms", max(t_start + 150, seg_end)))
            return max(seg_start, t_start), max(t_start + 1, t_end)

    return _estimate_srt_word_timing(text, trigger_word, seg_start, seg_end)


def load_handoff_input(
    handoff_path: str | Path,
    *,
    brand_profile: Mapping[str, Any] | None = None,
) -> NormalizedTimeline:
    """模式 A：读取 talkcut 产出的 handoff.json，并自动探测同目录 brand/camera/overlay 契约。"""

    hp = Path(handoff_path).expanduser().resolve()
    if not hp.is_file():
        raise BrollPlanError(f"handoff.json 不存在: {hp}", exit_code=2)
    data = read_json(hp)
    if not isinstance(data, Mapping):
        raise BrollPlanError(f"handoff.json 格式非法: {hp}", exit_code=2)

    edited = data.get("edited") if isinstance(data.get("edited"), Mapping) else {}
    source = data.get("source") if isinstance(data.get("source"), Mapping) else {}
    video_meta = data.get("video") if isinstance(data.get("video"), Mapping) else {}

    width = int(edited.get("width") or video_meta.get("width") or source.get("width") or 1080)
    height = int(edited.get("height") or video_meta.get("height") or source.get("height") or 1920)
    fps = float(edited.get("fps") or video_meta.get("fps") or source.get("fps") or 30.0)
    duration_ms = int(edited.get("duration_ms") or video_meta.get("duration_ms") or source.get("duration_ms") or 0)

    segments = [dict(s) for s in (data.get("segments") or []) if isinstance(s, Mapping)]
    if duration_ms <= 0 and segments:
        duration_ms = max(int(s.get("end_ms") or 0) for s in segments)

    has_tokens = any(isinstance(s.get("tokens"), list) and len(s["tokens"]) > 0 for s in segments)
    timing_precision = "word_exact" if has_tokens else "srt_estimated"

    cuts_ms: list[int] = []
    if isinstance(data.get("cuts_ms"), list):
        cuts_ms = sorted(int(c) for c in data["cuts_ms"] if isinstance(c, (int, float)))
    elif isinstance(data.get("cuts"), list):
        cuts_ms = sorted(
            int(c["timeline_ms"])
            for c in data["cuts"]
            if isinstance(c, Mapping) and isinstance(c.get("timeline_ms"), (int, float))
        )

    proj_dir = hp.parent
    video_rel = edited.get("video_rel_path")
    video_path = str((proj_dir / video_rel).resolve()) if isinstance(video_rel, str) and (proj_dir / video_rel).is_file() else None

    camera_plan = None
    for cand in (proj_dir / "camera_plan.json", proj_dir / "polish" / "camera_plan.json"):
        if cand.is_file():
            try:
                camera_plan = read_json(cand)
                break
            except (OSError, ValueError):
                pass

    overlay_spec = None
    for cand in (proj_dir / "overlay_spec.json", proj_dir / "polish" / "overlay_spec.json"):
        if cand.is_file():
            try:
                overlay_spec = read_json(cand)
                break
            except (OSError, ValueError):
                pass

    resolved_brand = dict(brand_profile) if isinstance(brand_profile, Mapping) else load_brand_profile(project_dir=proj_dir)

    return NormalizedTimeline(
        project_id=str(data.get("project_id") or proj_dir.name),
        cut_name=str(data.get("cut_name") or "default"),
        handoff_sha256=file_sha256(hp),
        timing_precision=timing_precision,
        width=width,
        height=height,
        fps=fps,
        duration_ms=duration_ms,
        orientation=classify_orientation(width, height),
        segments=segments,
        cuts_ms=cuts_ms,
        chapters=list(data.get("chapters") or []),
        quotes=list(data.get("quotes") or []),
        video_path=video_path,
        project_dir=proj_dir,
        camera_plan=camera_plan,
        overlay_spec=overlay_spec,
        brand_profile=resolved_brand,
    )


def load_external_video_srt_input(
    video_path: str | Path,
    srt_path: str | Path | None,
    *,
    project_id: str | None = None,
    project_dir: str | Path | None = None,
    brand_profile: Mapping[str, Any] | None = None,
    prober: Callable[[Path], Any] | None = None,
) -> NormalizedTimeline:
    """模式 B：独立外部 MP4 + SRT 入口，自动 ffprobe 探测并走 SRT 插值对齐。"""

    if srt_path is None:
        raise BrollPlanError(
            "独立外部视频模式缺少 --srt 字幕文件：请先运行 `pe transcribe <video>` 或通过 --srt 指定字幕文件。",
            exit_code=2,
        )
    vp = Path(video_path).expanduser().resolve()
    sp = Path(srt_path).expanduser().resolve()
    if not vp.is_file():
        raise BrollPlanError(f"输入视频不存在: {vp}", exit_code=2)
    if not sp.is_file():
        raise BrollPlanError(f"输入 SRT 字幕不存在: {sp}", exit_code=2)

    segments = parse_srt_text(sp.read_text(encoding="utf-8", errors="replace"))
    if not segments:
        raise BrollPlanError(f"SRT 字幕为空或无法解析: {sp}", exit_code=2)

    meta = (prober or probe_media_file)(vp)
    duration_ms = max(int(meta.duration_ms or 0), max(int(s["end_ms"]) for s in segments))
    pdir = Path(project_dir).expanduser().resolve() if project_dir else vp.parent / f"{vp.stem}.talkcut"
    resolved_brand = dict(brand_profile) if isinstance(brand_profile, Mapping) else load_brand_profile(project_dir=pdir if pdir.is_dir() else None)

    return NormalizedTimeline(
        project_id=project_id or vp.stem,
        cut_name="default",
        handoff_sha256=file_sha256(sp),
        timing_precision="srt_estimated",
        width=int(meta.width),
        height=int(meta.height),
        fps=float(meta.fps or 30.0),
        duration_ms=duration_ms,
        orientation=meta.orientation,
        segments=segments,
        cuts_ms=[],
        video_path=str(vp),
        project_dir=pdir,
        brand_profile=resolved_brand,
    )


# ============ 中文概念 -> 具体英文视觉动作词 + 抽象词黑名单拦截 ============


def contains_blacklisted_abstract_term(query: str) -> bool:
    return bool(_BLACKLIST_RE.search(str(query or "")))


def clean_visual_query(query: str, *, fallback: str) -> str:
    """拦截并清洗黑名单抽象商业词及过短查询（确保 >= 2 个具体英文视觉词）。"""

    cleaned = _BLACKLIST_RE.sub(" ", str(query or ""))
    words = [w for w in re.findall(r"[a-zA-Z0-9]+", cleaned.lower()) if len(w) >= 2]
    if len(words) < 2 or contains_blacklisted_abstract_term(" ".join(words)):
        return fallback
    return " ".join(words[:8])


def translate_visual_queries(
    spoken_text: str,
    trigger_word: str,
    *,
    color_tone: str | None = None,
    custom_queries: Sequence[str] | None = None,
) -> list[str]:
    """将中文口播句段转译为 3 组具体动作导向的英文检索词，强制过黑名单校验。"""

    combined = f"{trigger_word} {spoken_text}".lower()
    matched_triplet: tuple[str, str, str] | None = None
    for zh_keys, triplet in ZH_EN_VISUAL_LEXICON:
        if any(k.lower() in combined for k in zh_keys):
            matched_triplet = triplet
            break

    if matched_triplet is None:
        tone_hint = "dark studio" if (color_tone and "dark" in color_tone) else "warm natural light"
        matched_triplet = (
            f"person working laptop modern desk {tone_hint}",
            "close up hands keyboard coffee cup wooden desk",
            f"minimal creative workspace {tone_hint} shallow focus",
        )

    if custom_queries:
        cleaned_list = [
            clean_visual_query(q, fallback=matched_triplet[min(i, 2)])
            for i, q in enumerate(custom_queries[:3])
        ]
        while len(cleaned_list) < 3:
            cleaned_list.append(matched_triplet[len(cleaned_list)])
        return cleaned_list

    return [
        clean_visual_query(matched_triplet[0], fallback=matched_triplet[0]),
        clean_visual_query(matched_triplet[1], fallback=matched_triplet[1]),
        clean_visual_query(matched_triplet[2], fallback=matched_triplet[2]),
    ]


# ============ 四源分流与启发式槽位候选提取 ============


def _classify_segment_intent(segment: Mapping[str, Any]) -> dict[str, Any] | None:
    """无 LLM 时基于语义规则识别口播句的空镜类型（proof > graphic > concrete）。"""

    text = str(segment.get("text") or "").strip()
    if len(text) < 4:
        return None
    low = text.lower()

    # 1. Proof：显式 URL 或明确网页/GitHub/论文/终端实证关键词
    url_match = _URL_RE.search(text)
    if url_match:
        url = url_match.group(0)
        return {
            "source_kind": "proof",
            "trigger_word": url if url in text else _first_matching_keyword(text, _PROOF_KEYWORDS) or url[:24],
            "proof_target": {
                "url": url,
                "mode": "url-shot",
                "selector": None,
                "highlight_text": None,
                "scroll_record": False,
                "scroll_duration_ms": 4000,
                "theme": "dark",
            },
            "zh_concept": f"网页实证截图 {url}",
        }

    for kw in _PROOF_KEYWORDS:
        if kw in low:
            idx = low.find(kw)
            exact_kw = text[idx : idx + len(kw)]
            is_term = kw in {"实测日志", "命令行", "终端输出", "pytest"}
            return {
                "source_kind": "proof",
                "trigger_word": exact_kw,
                "proof_target": {
                    "url": None,
                    "mode": "term-card" if is_term else "url-shot",
                    "selector": None,
                    "highlight_text": None,
                    "scroll_record": False,
                    "scroll_duration_ms": 4000,
                    "theme": "dark",
                },
                "zh_concept": f"真实例证：{exact_kw}",
            }

    # 2. Graphic：步骤清单 / 数值指标对比 / 抽象架构公式（绝不硬搜蓝光大脑）
    metric_match = _METRIC_RE.search(text)
    graphic_kw = _first_matching_keyword(text, _GRAPHIC_KEYWORDS)
    if metric_match or graphic_kw:
        trig = graphic_kw or (metric_match.group(0) if metric_match else text[:4])
        graphic_kind, rk_type, template, payload = _build_graphic_payload(text, metric_match)
        return {
            "source_kind": "graphic",
            "trigger_word": trig,
            "zh_concept": text[:28],
            "graphic_spec": {
                "kind": graphic_kind,
                "rk_layer_type": rk_type,
                "template": template,
                "payload": payload,
            },
        }

    # 3. 具象实景动作（匹配视觉词表）
    for zh_keys, _ in ZH_EN_VISUAL_LEXICON:
        for kw in zh_keys:
            if kw.lower() in low:
                idx = low.find(kw.lower())
                exact_kw = text[idx : idx + len(kw)]
                return {
                    "source_kind": "concrete",
                    "trigger_word": exact_kw,
                    "zh_concept": text[:28],
                }

    return None


def _first_matching_keyword(text: str, keywords: Sequence[str]) -> str | None:
    low = text.lower()
    for kw in keywords:
        idx = low.find(kw.lower())
        if idx >= 0:
            return text[idx : idx + len(kw)]
    return None


def _build_graphic_payload(
    text: str,
    metric_match: re.Match[str] | None = None,
) -> tuple[str, str, str, dict[str, Any]]:
    """把抽象口播句结构化映射为 talkcut.overlay_spec/v1 合法 kind + rk 图层类型。"""

    if any(k in text for k in ("三步", "四步", "五步", "第一步", "步骤", "流程", "飞轮")):
        # 拆解冒号/顿号/逗号后的步骤项
        body = text.split("：", 1)[-1].split(":", 1)[-1]
        parts = [p.strip() for p in re.split(r"[、，,;；→]+", body) if len(p.strip()) >= 2]
        items = [{"label": f"0{i}", "text": p[:24]} for i, p in enumerate(parts[:4], start=1)]
        if not items:
            items = [{"label": "01", "text": text[:24]}]
        return (
            "graphicCard",
            "bulletList",
            "flow_steps",
            {
                "template": "flow_steps",
                "title": text[:16],
                "items": items,
                "marker": "number",
                "stagger": 0.25,
                "footnote": None,
            },
        )

    if any(k in text for k in ("公式", "=", "等于")):
        return (
            "equation",
            "equation",
            "architecture",
            {
                "steps": [{"left": text[:12], "operator": "=", "right": text[12:28] or "核心机制", "reveal_at_ms": 0}],
                "result": text[:28],
            },
        )

    if metric_match is not None:
        num = float(metric_match.group(1))
        unit = metric_match.group(2)
        return (
            "dataCounter",
            "counter",
            "metric_callout",
            {
                "from_value": 0.0,
                "to_value": num,
                "decimals": 1 if "." in metric_match.group(1) else 0,
                "prefix": "",
                "suffix": unit,
                "label": text[:18],
            },
        )

    return (
        "graphicCard",
        "card",
        "quote_card",
        {
            "template": "quote_card",
            "title": text[:16],
            "items": [{"text": text[:44]}],
            "footnote": None,
        },
    )


# ============ 确定性时间护栏引擎（防抢拍 / 保护区 / 切点防双闪 / 冷却 / 覆盖率） ============


def _extract_blocked_overlay_windows(overlay_spec: Mapping[str, Any] | None) -> list[tuple[int, int]]:
    windows: list[tuple[int, int]] = []
    if not isinstance(overlay_spec, Mapping):
        return windows
    for ev in overlay_spec.get("events") or []:
        if not isinstance(ev, Mapping):
            continue
        if str(ev.get("kind") or "") in AVOID_OVERLAY_KINDS and ev.get("origin") != "video-broll":
            s0 = int(ev.get("start_ms") or 0)
            s1 = int(ev.get("end_ms") or 0)
            if s1 > s0:
                windows.append((s0, s1))
    return sorted(windows)


def _apply_cut_guardrails(
    start_ms: int,
    end_ms: int,
    trigger_start_ms: int,
    cuts_ms: Sequence[int],
    outro_limit_ms: int,
    *,
    min_duration_ms: int = MIN_SLOT_DURATION_MS,
    max_duration_ms: int = MAX_SLOT_DURATION_MS,
) -> tuple[int, int] | None:
    """应用 §2.2 跨切点防闪烁缓冲：
    - 规则 A（入点藏跳切）：0 <= c - trigger_start_ms <= 250 时吸附 start_ms = c；
    - 规则 B（出点防双闪）：abs(c - end_ms) < 300 时，优先吸附到切点，越界则收缩至 c - 350。
    """

    s = max(start_ms, trigger_start_ms)
    e = end_ms

    # 规则 A：入点吸附
    for c in cuts_ms:
        if 0 <= (c - trigger_start_ms) <= CUT_ENTRY_SNAP_MS and c >= trigger_start_ms:
            s = max(s, c)
            break

    # 确保最短时长
    if e - s < min_duration_ms:
        e = min(outro_limit_ms, s + min_duration_ms)
    if e - s > max_duration_ms:
        e = s + max_duration_ms
    if e > outro_limit_ms:
        e = outro_limit_ms
    if e - s < min_duration_ms:
        return None

    # 规则 B：出点防双闪
    for c in cuts_ms:
        if c <= s:
            continue
        dist = abs(c - e)
        if 0 < dist < CUT_EXIT_GUARD_MS:
            if min_duration_ms <= (c - s) <= max_duration_ms and c <= outro_limit_ms:
                e = c
            else:
                shrunk = c - CUT_EXIT_SHRINK_MARGIN_MS
                if shrunk - s >= min_duration_ms:
                    e = shrunk
                else:
                    return None
            break

    # 最终二次校验防抢拍 + 时长硬限
    if s < trigger_start_ms or not min_duration_ms <= e - s <= max_duration_ms or e > outro_limit_ms:
        return None
    return s, e


def _apply_overlay_avoidance(
    start_ms: int,
    end_ms: int,
    trigger_start_ms: int,
    blocked_windows: Sequence[tuple[int, int]],
) -> tuple[int, int] | None:
    s, e = start_ms, end_ms
    for b0, b1 in blocked_windows:
        if e <= b0 or s >= b1:
            continue
        # 优先在阻塞窗口前截断
        if b0 - s >= MIN_SLOT_DURATION_MS:
            e = b0
        elif e - b1 >= MIN_SLOT_DURATION_MS and b1 >= trigger_start_ms:
            s = b1
        else:
            return None
    if s < trigger_start_ms or (e - s) < MIN_SLOT_DURATION_MS:
        return None
    return s, e


def build_graphic_overlays_spec(
    slots: Sequence[Mapping[str, Any]],
    *,
    project_id: str,
    cut_name: str,
    handoff_sha256: str,
    canvas: Mapping[str, Any],
    brand_profile: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """为所有 graphic 槽位生成 100% 通过 talkcut.overlay_spec/v1 校验的 broll_graphic_overlays.json。"""

    profile = brand_profile if isinstance(brand_profile, Mapping) else default_brand_profile("default")
    palette = profile.get("palette") if isinstance(profile.get("palette"), Mapping) else {}
    typography = profile.get("typography") if isinstance(profile.get("typography"), Mapping) else {}
    width = int(canvas.get("width") or 1080)
    height = int(canvas.get("height") or 1920)
    fps = float(canvas.get("fps") or 30.0)
    duration_ms = max(1, int(canvas.get("duration_ms") or 1000))
    aspect_ratio = "9x16" if height > width else "16x9"
    safe_zone = (profile.get("safe_zones") or {}).get(aspect_ratio) or {}

    events: list[dict[str, Any]] = []
    rk_layers: list[dict[str, Any]] = []
    for slot in slots:
        if not slot.get("enabled", True) or slot.get("source_kind") != "graphic":
            continue
        slot_id = str(slot["slot_id"])
        event_id = f"broll_graphic_{slot_id}"
        start_ms = int(slot["start_ms"])
        end_ms = int(slot["end_ms"])
        gspec = slot.get("_graphic_spec") or {}
        kind = str(gspec.get("kind") or "graphicCard")
        if kind not in {"graphicCard", "dataCounter", "equation"}:
            kind = "graphicCard"
        rk_type = str(gspec.get("rk_layer_type") or "card")
        payload = dict(gspec.get("payload") or {"template": "quote_card", "title": slot_id, "items": [], "footnote": None})

        rect_px = ((slot.get("placement") or {}).get("rect_px")) or {"x": 64, "y": 200, "w": width - 128, "h": 420}
        events.append(
            {
                "event_id": event_id,
                "kind": kind,
                "origin": "video-broll",
                "renderer_track": "overlay_alpha",
                "start_ms": start_ms,
                "end_ms": end_ms,
                "z_index": 25,
                "position": {
                    "x": int(rect_px.get("x", 64)),
                    "y": int(rect_px.get("y", 200)),
                    "anchor": "topLeft",
                    "safe_zone_clamped": True,
                },
                "size": {
                    "width": int(rect_px.get("w", 900)),
                    "height": int(rect_px.get("h", 400)),
                },
                "motion": {
                    "in_preset": "scale_fade",
                    "out_preset": "fade",
                    "in_ms": 180,
                    "out_ms": 180,
                    "easing": "easeOutCubic",
                    "spring_config": None,
                },
                "style": {
                    "font_size": 40,
                    "color": str(palette.get("text_primary") or "#F2ECE3"),
                    "accent_color": str(palette.get("accent") or "#E5A84B"),
                    "weight": 700,
                    "stroke_width": 0,
                    "stroke_color": "#000000",
                    "bg_color": str(palette.get("bg_dark") or "#0E0D0C"),
                    "radius": 24,
                    "shadow": "0 12px 32px rgba(0,0,0,0.45)",
                },
                "payload": payload,
                "preview_png_rel_path": f"broll_assets/{slot_id}_graphic_preview.png",
                "sfx_cue_hint": {"sfx_category": "pop_clean", "offset_ms": 0, "gain_db": -20.0},
                "visual_qc": {
                    "still_time_ms": start_ms + (end_ms - start_ms) // 2,
                    "still_png_rel_path": None,
                    "status": "pending",
                    "notes": "",
                },
            }
        )
        rk_layers.append(
            {
                "id": event_id,
                "type": rk_type,
                "start": round(start_ms / 1000.0, 3),
                "duration": round((end_ms - start_ms) / 1000.0, 3),
                "position": rect_px,
                "props": payload,
            }
        )

    now = _utc_now_iso()
    spec: dict[str, Any] = {
        "schema_version": SCHEMA_OVERLAY_SPEC,
        "created_at": now,
        "updated_at": now,
        "project_id": project_id,
        "cut_name": cut_name,
        "handoff_sha256": handoff_sha256,
        "canvas": {
            "width": width,
            "height": height,
            "fps": fps,
            "duration_ms": duration_ms,
            "aspect_ratio": aspect_ratio,
        },
        "backend": {
            "preferred": str(((profile.get("engines") or {}).get("overlay_backend")) or "auto"),
            "resolved": None,
            "render_mode": "sparse_windows",
            "merge_window_gap_ms": 1500,
            "codec": "prores_4444",
            "pixel_format": "yuva444p10le",
            "container": "mov",
        },
        "theme_tokens": {
            "primary": str(palette.get("primary") or "#D4AF37"),
            "accent": str(palette.get("accent") or "#E5A84B"),
            "text_primary": str(palette.get("text_primary") or "#F2ECE3"),
            "bg_dark": str(palette.get("bg_dark") or "#0E0D0C"),
            "font_family": list(typography.get("font_fallback_chain") or ["PingFang SC", "sans-serif"]),
            "safe_zone": dict(safe_zone),
        },
        "events": events,
        "layers": rk_layers,
    }
    errs = validate_contract(spec, SCHEMA_OVERLAY_SPEC)
    if errs:
        raise ValueError(f"生成的 broll_graphic_overlays.json 契约校验失败: {'; '.join(errs)}")
    return spec


def merge_graphic_overlays_into_spec(
    overlay_spec_path: str | Path,
    graphic_spec: Mapping[str, Any],
) -> dict[str, Any]:
    """按 origin='video-broll' 幂等将图解卡片合并写入项目 overlay_spec.json。"""

    target = Path(overlay_spec_path)
    if target.is_file():
        existing = read_json(target)
        if not isinstance(existing, dict):
            existing = dict(graphic_spec)
    else:
        existing = dict(graphic_spec)
        existing["events"] = []

    kept = [
        ev
        for ev in (existing.get("events") or [])
        if isinstance(ev, dict) and ev.get("origin") != "video-broll"
    ]
    incoming = [dict(ev) for ev in (graphic_spec.get("events") or []) if isinstance(ev, Mapping)]
    existing["events"] = sorted(kept + incoming, key=lambda e: int(e.get("start_ms", 0)))
    existing["schema_version"] = SCHEMA_OVERLAY_SPEC
    existing["updated_at"] = _utc_now_iso()

    errs = validate_contract(existing, SCHEMA_OVERLAY_SPEC)
    if errs:
        raise ValueError(f"合并 overlay_spec.json 契约校验失败: {'; '.join(errs)}")
    atomic_write_json(target, existing)
    return existing


# ============ 主规划函数：plan_broll_slots ============


def _local_hit_to_candidate(hit: Mapping[str, Any], idx: int) -> dict[str, Any]:
    return {
        "candidate_id": f"cand_local_{hit['sha256'][:8]}_{idx}",
        "provider": str(hit.get("source_type") or "local_personal"),
        "mount_id": hit.get("mount_id"),
        "media_type": str(hit.get("media_type") or "video"),
        "remote_id": None,
        "remote_url": None,
        "local_path": hit.get("local_path"),
        "sha256": hit.get("sha256"),
        "preview_thumb_rel_path": hit.get("thumb_strip_path") or hit.get("thumb_strip_rel"),
        "preview_clip_rel_path": hit.get("local_path") if hit.get("media_type") == "video" else None,
        "local_lib_asset_id": f"lib_{hit['sha256'][:12]}",
        "width": int(hit.get("width") or 1080),
        "height": int(hit.get("height") or 1920),
        "duration_ms": int(hit.get("duration_ms") or 0),
        "shot_type": hit.get("shot_type"),
        "fps": hit.get("fps"),
        "score": float(hit.get("score") or 0.0),
        "crop_loss": float(hit.get("crop_loss") or 0.0),
        "vlm_scores": {
            "relevance": round(min(5.0, max(1.0, float(hit.get("score") or 70.0) / 20.0)), 2),
            "cleanliness": 5.0,
            "face_safety": 5.0,
            "tone_harmony": 4.5,
            "watermark_free": True,
            "no_competing_face": True,
            "color_harmony": 4.5,
            "total": round(min(5.0, max(1.0, float(hit.get("quality_score") or 4.0))), 2),
            "brief_reason_zh": str(hit.get("desc_zh") or "本地私房库高置信命中"),
        },
        "vlm_verified": hit.get("tag_status") in {"vlm_cloud", "vlm_local"},
        "license": {
            "name": "Local Library",
            "attribution_required": False,
            "author": None,
            "source_url": None,
        },
    }


SEGMENT_CANDIDATE_FIELDS = (
    "segment_id", "segment_start_ms", "segment_end_ms", "scene_type", "reusable_as_distinct_shot",
)


def _local_candidates(hits: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    for hit in hits:
        segments = hit.get("segments") or []
        if not segments:
            candidates.append(_local_hit_to_candidate(hit, len(candidates) + 1))
            continue
        matches = [segment for segment in segments if segment["query_matches"]]
        for segment in matches or segments[:1]:
            candidate = _local_hit_to_candidate(hit, len(candidates) + 1)
            candidate.update(
                segment_id=segment["segment_id"], segment_start_ms=segment["start_ms"],
                segment_end_ms=segment["end_ms"], scene_type=segment["scene_type"],
                reusable_as_distinct_shot=bool(matches and segment["reusable_as_distinct_shot"]),
            )
            candidate["vlm_scores"]["brief_reason_zh"] = segment["visual_summary_zh"]
            candidate["vlm_verified"] = True
            candidates.append(candidate)
    return candidates


def _has_rich_local_inventory(library: BrollLibrary, orientation: str) -> bool:
    # 按索引中的原生素材 SHA 聚合，排除离线挂载和同一文件的重复路径。
    online_mounts = library.online_mount_ids()
    if not online_mounts:
        return False
    placeholders = ",".join("?" for _ in online_mounts)
    with library._connect() as conn:
        count, duration = conn.execute(
            f"""
            SELECT COUNT(*), COALESCE(SUM(a.duration_ms), 0)
            FROM assets a
            WHERE a.orientation = ? AND a.media_type = 'video' AND a.duration_ms > 0
                AND a.source_type IN ('local_personal', 'local_team')
                AND EXISTS (
                    SELECT 1 FROM asset_paths ap
                    WHERE ap.sha256 = a.sha256 AND ap.mount_id IN ({placeholders})
                )
            """,
            (orientation, *online_mounts),
        ).fetchone()
    return count >= AUTO_MIN_LOCAL_ASSETS and duration >= AUTO_MIN_LOCAL_DURATION_MS


def candidate_source_key(candidate: Mapping[str, Any]) -> tuple[str, ...] | None:
    if sha := candidate.get("sha256"):
        return ("sha256", str(sha))
    if remote_id := candidate.get("remote_id"):
        return ("remote", str(candidate.get("provider") or "stock"), str(remote_id))
    if url := candidate.get("download_url") or candidate.get("remote_url"):
        return ("url", str(url))
    if path := candidate.get("local_path"):
        return ("path", str(path))
    return None


def can_place_source(
    candidate: Mapping[str, Any], start: int, end: int,
    prior_uses: Sequence[tuple[int, int, Mapping[str, Any]]],
) -> bool:
    def reusable(clip: Mapping[str, Any]) -> bool:
        return (clip.get("scene_type") == "multi_scene_progression"
                and clip.get("reusable_as_distinct_shot") is True and bool(clip.get("segment_id")))

    for previous_start, previous_end, previous in prior_uses:
        if (not reusable(candidate) or not reusable(previous)
                or candidate["segment_id"] == previous["segment_id"]):
            return False
        cooldown = CLOSEUP_COOLDOWN_MS if any(
            clip.get("shot_type") in {"closeup", "screen"} for clip in (candidate, previous)
        ) else SOURCE_COOLDOWN_MS
        if max(start - previous_end, previous_start - end) < cooldown:
            return False
    return True


def _candidate_source_span(candidate: Mapping[str, Any], *, bound_whole_video: bool) -> int | None:
    if candidate.get("segment_id"):
        return candidate["segment_end_ms"] - candidate["segment_start_ms"]
    if bound_whole_video and candidate["media_type"] == "video":
        return candidate["duration_ms"]
    return None


def _schedule_proposals(
    proposals: Sequence[dict[str, Any]],
    *,
    cuts_ms: Sequence[int],
    blocked_overlays: Sequence[tuple[int, int]],
    outro_limit_ms: int,
    min_gap_ms: int,
    coverage_budget_ms: int,
    rich: bool = True,
) -> list[dict[str, Any]]:
    kept: list[dict[str, Any]] = []
    uses: dict[tuple[str, ...], list[tuple[int, int, Mapping[str, Any]]]] = {}
    for item in proposals:
        # 按来源优先级排入槽位，已排的高优先级槽位固定不动。
        item_start = item["start_ms"]
        index = bisect_left(kept, item_start, key=lambda slot: slot["start_ms"])
        start = item_start
        run_ms = 0
        end_limit = outro_limit_ms
        if not rich:
            if (index and kept[index - 1]["end_ms"] + min_gap_ms > start
                    or index < len(kept) and item["end_ms"] + min_gap_ms > kept[index]["start_ms"]):
                continue
            max_duration = min(item["duration_ms"], coverage_budget_ms)
        elif index:
            previous_end = kept[index - 1]["end_ms"]
            start = max(start, previous_end + min_gap_ms)
            edge = start
            for previous in reversed(kept[:index]):
                if edge - previous["end_ms"] >= RICH_BREATH_MS:
                    break
                run_ms += previous["duration_ms"]
                edge = previous["start_ms"]
            if run_ms >= RICH_RUN_TARGET_MS:
                start = previous_end + RICH_BREATH_MS
                run_ms = 0
        if rich and start - item_start > RICH_BREATH_MS:
            # 只在原锚点附近顺延，避免把空镜拖到另一段讲述里。
            continue

        if rich and index < len(kept):
            # 已排的后续段落前留出呼吸间隔，避免从左侧接成长串。
            end_limit = min(end_limit, kept[index]["start_ms"] - max(min_gap_ms, RICH_BREATH_MS))
        if rich:
            for blocked_start, blocked_end in blocked_overlays:
                if start < blocked_end:
                    end_limit = min(end_limit, blocked_start)
                    break
            max_duration = min(RICH_MAX_SLOT_MS, RICH_RUN_MAX_MS - run_ms, coverage_budget_ms, end_limit - start)
        min_duration = RICH_MIN_SLOT_MS if rich else MIN_SLOT_DURATION_MS
        if max_duration < min_duration:
            continue

        media_slot = item["source_kind"] in {"local", "stock"}
        rich_local = rich and item["source_kind"] == "local"
        choices = item["candidates"] if media_slot else [None]
        for candidate in choices or [None]:
            desired = item["duration_ms"]
            duration_limit = max_duration
            key = None
            if candidate is not None:
                key = candidate_source_key(candidate)
                if item["source_kind"] == "local" and candidate["score"] < LOCAL_OFFLINE_MIN_SCORE:
                    continue
                span = _candidate_source_span(candidate, bound_whole_video=rich_local)
                if span is not None:
                    duration_limit = min(duration_limit, span)
                    if rich:
                        # 已分段素材（~10s 子段）本身即是单镜窗口，直接持镜至子段可用时长，不再除以 3 压成 4.5s
                        target_span = span if candidate.get("segment_id") else span // 3
                        desired = max(desired, RICH_TARGET_MIN_SLOT_MS, target_span)
            if duration_limit < min_duration or (not rich and desired > coverage_budget_ms):
                continue
            adjusted = (start, item["end_ms"])
            if rich or desired > duration_limit:
                adjusted = _apply_cut_guardrails(
                    start, start + min(desired, duration_limit), item["trigger_word_start_ms"], cuts_ms,
                    end_limit, min_duration_ms=min_duration, max_duration_ms=duration_limit,
                )
            if adjusted is None:
                continue
            slot_start, slot_end = adjusted
            if key is not None and not can_place_source(candidate, slot_start, slot_end, uses.get(key, ())):
                continue
            duration = slot_end - slot_start
            item.update(start_ms=slot_start, end_ms=slot_end, duration_ms=duration)
            if candidate is not None:
                if rich_local or candidate.get("segment_id"):
                    offset = candidate.get("segment_start_ms", 0)
                    candidate.update(trim_start_ms=offset, trim_end_ms=offset + duration)
                item["candidates"] = [candidate, *(c for c in choices if c is not candidate)]
                if key is not None:
                    uses.setdefault(key, []).append((slot_start, slot_end, candidate))
            kept.insert(index, item)
            coverage_budget_ms -= duration
            break

    # Gate B 换片沿用槽位裁切点，只提供该时间窗可用且尚未占用的备选。
    for item in kept:
        if item["source_kind"] not in {"local", "stock"} or not item["candidates"]:
            continue
        chosen, *alternates = item["candidates"]
        offset = chosen.get("segment_start_ms", 0)
        rich_local = rich and item["source_kind"] == "local"
        item["candidates"] = [chosen]
        for alternate in alternates:
            if alternate.get("segment_start_ms", 0) != offset:
                continue
            span = _candidate_source_span(alternate, bound_whole_video=rich_local)
            if span is not None and item["duration_ms"] > span:
                continue
            key = candidate_source_key(alternate)
            if key is not None:
                if not can_place_source(alternate, item["start_ms"], item["end_ms"], uses.get(key, ())):
                    continue
                uses.setdefault(key, []).append((item["start_ms"], item["end_ms"], alternate))
            if rich_local or alternate.get("segment_id"):
                alternate.update(trim_start_ms=offset, trim_end_ms=offset + item["duration_ms"])
            item["candidates"].append(alternate)
            if len(item["candidates"]) == 3:
                break
    return kept


def plan_broll_slots(
    timeline: NormalizedTimeline,
    *,
    library: BrollLibrary | None = None,
    density: str = "balanced",
    style: str = "talking_head",
    allowed_sources: Sequence[str] | None = None,
    offline: bool = False,
    brief_slots: Sequence[Mapping[str, Any]] | None = None,
    stock_fetcher: Callable[[list[str], str, int], list[dict[str, Any]]] | None = None,
    vlm_scorer: Callable[[list[dict[str, Any]], dict[str, Any]], list[dict[str, Any]]] | None = None,
    protect_hook_ms: int = DEFAULT_PROTECT_HOOK_MS,
    protect_outro_ms: int = DEFAULT_PROTECT_OUTRO_MS,
    min_gap_ms: int | None = None,
    enable_sfx: bool = True,
    context_summary: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """端到端确定性空镜规划：四源智能分流 + 全部硬时间护栏 + 铺放计算 + 图解契约生成。"""

    if density != "auto" and density not in DENSITY_MIN_GAP_MS:
        raise BrollPlanError(f"非法 density: {density!r}，可选 {sorted((*DENSITY_MIN_GAP_MS, 'auto'))}", exit_code=2)
    if style not in {"talking_head", "tutorial"}:
        raise BrollPlanError(f"非法 style: {style!r}，可选 talking_head | tutorial", exit_code=2)

    enabled_sources = {
        "local" if source == "local_lib" else source
        for source in (allowed_sources or ("proof", "graphic", "local", "stock"))
    }
    if offline:
        enabled_sources.discard("stock")
    if density == "auto":
        density = "rich" if (
            library is not None and "local" in enabled_sources
            and _has_rich_local_inventory(library, timeline.orientation)
        ) else "balanced"
    rich = density == "rich"
    effective_gap = int(min_gap_ms) if min_gap_ms is not None else DENSITY_MIN_GAP_MS[density]
    coverage_cap = 0.60 if style == "tutorial" else 0.40
    min_slot_ms = MIN_SLOT_DURATION_MS
    max_slot_ms = MAX_SLOT_DURATION_MS
    if rich:
        effective_gap = max(effective_gap, DENSITY_MIN_GAP_MS["rich"])
        coverage_cap = RICH_COVERAGE_CAP
        min_slot_ms, max_slot_ms = RICH_MIN_SLOT_MS, RICH_MAX_SLOT_MS
        protect_hook_ms = max(protect_hook_ms, DEFAULT_PROTECT_HOOK_MS)
        protect_outro_ms = max(protect_outro_ms, DEFAULT_PROTECT_OUTRO_MS)

    outro_limit_ms = max(0, timeline.duration_ms - protect_outro_ms)
    blocked_overlays = _extract_blocked_overlay_windows(timeline.overlay_spec)
    seg_by_id = {str(s.get("id")): s for s in timeline.segments}
    brand = timeline.brand_profile or default_brand_profile("default")
    color_tone = "cool_dark" if str(((brand.get("palette") or {}).get("bg_dark")) or "#0E").startswith(("#0", "#1")) else "neutral"

    # 1) 收集初始候选提案（支持外部 brief_slots 或内置启发式自动提取）
    raw_proposals: list[dict[str, Any]] = []
    if brief_slots is not None:
        for item in brief_slots:
            if isinstance(item, Mapping):
                raw_proposals.append(dict(item))
    else:
        for seg in timeline.segments:
            intent = _classify_segment_intent(seg)
            if intent is not None:
                raw_proposals.append(
                    {
                        "segment_id": seg["id"],
                        "spoken_text": seg["text"],
                        **intent,
                    }
                )

    # 2) 逐槽执行：触发词锚定 -> 硬护栏裁剪 -> 四源分流
    validated_proposals: list[dict[str, Any]] = []
    routed_single_use_shas: set[str] = set()
    warnings: list[str] = []
    seen_warning_keys: set[tuple[str, str]] = set()
    offline_degraded: bool = bool(offline)

    for prop in raw_proposals:
        seg = seg_by_id.get(str(prop.get("segment_id") or ""))
        if seg is None:
            # 允许仅凭 spoken_text 或时间戳匹配最近段
            req_start = int(prop.get("start_ms") or 0)
            for candidate_seg in timeline.segments:
                if int(candidate_seg.get("start_ms", 0)) <= req_start <= int(candidate_seg.get("end_ms", 0)):
                    seg = candidate_seg
                    break
        if seg is None:
            continue

        seg_text = str(seg.get("text") or "")
        seg_start = int(seg.get("start_ms") or 0)
        seg_end = int(seg.get("end_ms") or seg_start)
        trigger_word = str(prop.get("trigger_word") or "").strip()

        timing = _find_exact_word_timing(seg, trigger_word, timing_precision=timeline.timing_precision)
        if timing is None:
            # 触发词在原句找不到精确匹配 -> 降级尝试句内实体关键词，仍无则拒绝该槽位
            fallback_kw = _first_matching_keyword(seg_text, _PROOF_KEYWORDS + _GRAPHIC_KEYWORDS)
            if fallback_kw:
                trigger_word = fallback_kw
                timing = _find_exact_word_timing(seg, trigger_word, timing_precision=timeline.timing_precision)
        if timing is None:
            continue

        trig_start_ms, trig_end_ms = timing
        requested_start = int(prop.get("start_ms") if prop.get("start_ms") is not None else trig_start_ms)
        # 绝不抢拍铁律：start_ms >= trig_start_ms
        slot_start = max(requested_start, trig_start_ms, seg_start)
        if rich:
            slot_start = max(slot_start, protect_hook_ms)

        if prop.get("duration_ms") is not None:
            desired_dur = int(prop["duration_ms"])
        elif prop.get("end_ms") is not None:
            desired_dur = int(prop["end_ms"]) - slot_start
        else:
            desired_dur = max(MIN_SLOT_DURATION_MS, min(4200, seg_end - slot_start))
        desired_dur = max(RICH_TARGET_MIN_SLOT_MS if rich else min_slot_ms, min(max_slot_ms, desired_dur))
        slot_end = slot_start + desired_dur

        # 切点吸附与防双闪
        adjusted = _apply_cut_guardrails(
            slot_start,
            slot_end,
            trig_start_ms,
            timeline.cuts_ms,
            outro_limit_ms,
            min_duration_ms=min_slot_ms,
            max_duration_ms=max_slot_ms,
        )
        if adjusted is None:
            continue
        slot_start, slot_end = adjusted

        # 已有重动效避让
        avoided = _apply_overlay_avoidance(slot_start, slot_end, trig_start_ms, blocked_overlays)
        if avoided is None:
            continue
        slot_start, slot_end = avoided
        slot_dur = slot_end - slot_start
        if not min_slot_ms <= slot_dur <= max_slot_ms:
            continue

        # 确定源类型（proof > graphic > local > stock）与默认铺放模式
        raw_kind = str(prop.get("source_kind") or "concrete").strip().lower()
        requested_mode = prop.get("mode")

        # 开场钩子保护前置拦截：[0, 3500ms] 在 talking_head 下禁止切 cover 或实拍空镜遮人，避免提前消耗本地/外网候选
        if slot_start < protect_hook_ms and style == "talking_head":
            if requested_mode == "cover" or raw_kind in {"concrete", "local", "stock"}:
                continue

        candidates: list[dict[str, Any]] = []
        en_queries: list[str] = []
        proof_target = prop.get("proof_target")
        graphic_spec = prop.get("graphic_spec")
        source_kind = raw_kind

        if raw_kind == "proof" and "proof" in enabled_sources:
            source_kind = "proof"
            default_mode = "split" if timeline.orientation == "portrait" else "overlay"
            mode = requested_mode if requested_mode in {"cover", "overlay", "split"} else default_mode
            pt = dict(proof_target or {"url": None, "mode": "url-shot", "theme": "dark"})
            proof_target = pt
            candidates.append(
                {
                    "candidate_id": f"cand_proof_{len(validated_proposals) + 1:02d}",
                    "provider": "proof_capture",
                    "media_type": "video" if pt.get("scroll_record") or pt.get("mode") == "url-scroll" else "image",
                    "remote_id": None,
                    "remote_url": pt.get("url"),
                    "preview_thumb_rel_path": None,
                    "preview_clip_rel_path": None,
                    "local_lib_asset_id": None,
                    "width": 1600,
                    "height": 1000,
                    "duration_ms": int(pt.get("scroll_duration_ms") or slot_dur),
                    "fps": 30.0 if pt.get("scroll_record") else None,
                    "score": 95.0,
                    "vlm_scores": {
                        "relevance": 5.0,
                        "cleanliness": 5.0,
                        "face_safety": 5.0,
                        "tone_harmony": 4.8,
                        "watermark_free": True,
                        "no_competing_face": True,
                        "color_harmony": 4.8,
                        "total": 4.95,
                        "brief_reason_zh": "Playwright 真实网页/终端取证例证",
                    },
                    "vlm_verified": True,
                    "license": {
                        "name": "self_capture",
                        "attribution_required": False,
                        "author": None,
                        "source_url": pt.get("url"),
                    },
                    "capture_spec": pt,
                }
            )
        elif raw_kind == "graphic" and "graphic" in enabled_sources:
            source_kind = "graphic"
            mode = requested_mode if requested_mode in {"overlay", "split", "cover"} else "overlay"
            if not graphic_spec:
                gkind, rk_t, tmpl, payload = _build_graphic_payload(seg_text, _METRIC_RE.search(seg_text))
                graphic_spec = {"kind": gkind, "rk_layer_type": rk_t, "template": tmpl, "payload": payload}
            candidates.append(
                {
                    "candidate_id": f"cand_graphic_{len(validated_proposals) + 1:02d}",
                    "provider": "graphic_overlay",
                    "media_type": "overlay_ref",
                    "remote_id": None,
                    "remote_url": None,
                    "preview_thumb_rel_path": None,
                    "preview_clip_rel_path": None,
                    "local_lib_asset_id": None,
                    "width": timeline.width,
                    "height": int(timeline.height * 0.32),
                    "duration_ms": slot_dur,
                    "fps": timeline.fps,
                    "score": 90.0,
                    "vlm_scores": {
                        "relevance": 4.8,
                        "cleanliness": 5.0,
                        "face_safety": 5.0,
                        "tone_harmony": 5.0,
                        "watermark_free": True,
                        "no_competing_face": True,
                        "color_harmony": 5.0,
                        "total": 4.9,
                        "brief_reason_zh": f"抽象概念图解卡片 ({graphic_spec['rk_layer_type']})",
                    },
                    "vlm_verified": True,
                    "license": {"name": "generated_graphic", "attribution_required": False, "author": None, "source_url": None},
                }
            )
        else:
            # 具象场景：先查本地私房库，高分直出零外网；未高分命中再走 stock；无 stock 优雅降级
            mode = requested_mode if requested_mode in {"cover", "overlay", "split"} else "cover"
            en_queries = translate_visual_queries(
                seg_text,
                trigger_word,
                color_tone=color_tone,
                custom_queries=prop.get("en_visual_queries"),
            )

            local_hits: list[dict[str, Any]] = []
            if library is not None and "local" in enabled_sources:
                local_query = f"{trigger_word} {prop.get('zh_concept') or seg_text} {en_queries[0]}"
                search_options = {
                    "orientation": timeline.orientation,
                    "mode": mode,
                    "min_duration_ms": min_slot_ms if rich else slot_dur,
                    # 富素材重排按本次计划的子窗去重，允许重新规划已取材的同一项目。
                    "project_id": None if rich else timeline.project_id,
                    "limit": 15 if rich else 5,
                }
                if context_summary:
                    search_options["context_summary"] = context_summary
                local_hits = library.search(
                    local_query,
                    allow_frontal_face=bool(prop.get("allow_frontal_face", False)),
                    allow_text=bool(prop.get("allow_text", False)),
                    **search_options,
                )
                local_hits = [hit for hit in local_hits if hit["sha256"] not in routed_single_use_shas]
                # 用户自拍本地私房库常见活动现场人物与产品屏幕 UI：若无纯空景命中，放开纪实/UI 过滤（仅限本地库，网络图库仍严拦水印/抢镜正脸）
                if not local_hits or (rich and not (prop.get("allow_frontal_face") and prop.get("allow_text"))):
                    raw_doc_local = library.search(
                        local_query,
                        allow_frontal_face=True,
                        allow_text=True,
                        **search_options,
                    )
                    seen_shas = routed_single_use_shas | {h["sha256"] for h in local_hits}
                    local_hits.extend(h for h in raw_doc_local if h["sha256"] not in seen_shas)
                if rich:
                    local_hits = [h for h in local_hits if h.get("media_type") == "image" or h["duration_ms"] >= min_slot_ms]

            top_local_score = float(local_hits[0]["score"]) if local_hits else 0.0

            if local_hits and top_local_score >= LOCAL_HIGH_SCORE_THRESHOLD:
                source_kind = "local"
                candidates = _local_candidates(local_hits)
            else:
                # 本地未高分命中：保留中分本地候选进池
                if local_hits and top_local_score >= LOCAL_MID_SCORE_THRESHOLD:
                    candidates.extend(_local_candidates(local_hits[:2])[:2])

                stock_cands: list[dict[str, Any]] = []
                if "stock" in enabled_sources and stock_fetcher is not None:
                    fetched_raw: list[dict[str, Any]] = []
                    try:
                        fetched_raw = list(stock_fetcher(en_queries, timeline.orientation, slot_dur) or [])
                    except Exception as exc:
                        offline_degraded = True
                        err_detail = str(exc).strip() or exc.__class__.__name__
                        warn_key = ("stock_fetcher", err_detail)
                        if warn_key not in seen_warning_keys:
                            seen_warning_keys.add(warn_key)
                            warnings.append(
                                f"外网空镜检索失败（触发词「{trigger_word or seg['id']}」），已降级：{err_detail}"
                            )
                        fetched_raw = []

                    if vlm_scorer is not None and fetched_raw:
                        try:
                            scored = vlm_scorer(
                                fetched_raw[:6],
                                {
                                    "spoken_text": seg_text,
                                    "trigger_word": trigger_word,
                                    "allow_frontal_face": bool(prop.get("allow_frontal_face", False)),
                                    "color_tone": color_tone,
                                },
                            )
                            fetched_raw = list(scored) if scored is not None else fetched_raw[:6]
                        except Exception as exc:
                            err_detail = str(exc).strip() or exc.__class__.__name__
                            warn_key = ("vlm_scorer", err_detail)
                            if warn_key not in seen_warning_keys:
                                seen_warning_keys.add(warn_key)
                                warnings.append(
                                    f"空镜 VLM 复审失败（触发词「{trigger_word or seg['id']}」），保留原始候选：{err_detail}"
                                )
                    stock_cands = list(fetched_raw[:3])

                if stock_cands:
                    source_kind = "stock"
                    candidates = (([] if rich else candidates) + stock_cands)[:3]
                elif local_hits and top_local_score >= LOCAL_OFFLINE_MIN_SCORE:
                    source_kind = "local"
                    candidates = _local_candidates(local_hits)
                elif "stock" in enabled_sources and raw_kind == "stock":
                    source_kind = "stock"
                elif "graphic" in enabled_sources:
                    # 离线降级：本地库无合适素材且无外网 Stock Key → 转为图解卡
                    source_kind = "graphic"
                    mode = "overlay"
                    gkind, rk_t, tmpl, payload = _build_graphic_payload(seg_text, _METRIC_RE.search(seg_text))
                    graphic_spec = {"kind": gkind, "rk_layer_type": rk_t, "template": tmpl, "payload": payload}
                    candidates = [
                        {
                            "candidate_id": f"cand_graphic_fb_{len(validated_proposals) + 1:02d}",
                            "provider": "graphic_overlay",
                            "media_type": "overlay_ref",
                            "remote_id": None,
                            "remote_url": None,
                            "preview_thumb_rel_path": None,
                            "preview_clip_rel_path": None,
                            "local_lib_asset_id": None,
                            "width": timeline.width,
                            "height": int(timeline.height * 0.32),
                            "duration_ms": slot_dur,
                            "fps": timeline.fps,
                            "score": 78.0,
                            "vlm_scores": {
                                "relevance": 4.2,
                                "cleanliness": 5.0,
                                "face_safety": 5.0,
                                "tone_harmony": 4.8,
                                "watermark_free": True,
                                "no_competing_face": True,
                                "color_harmony": 4.8,
                                "total": 4.6,
                                "brief_reason_zh": "离线降级：本地未命中，自动转为图解卡片",
                            },
                            "vlm_verified": True,
                            "license": {"name": "generated_graphic", "attribution_required": False, "author": None, "source_url": None},
                        }
                    ]
                else:
                    continue

        # 开场钩子保护：[0, 3500ms] 在 talking_head 下禁止 cover 全屏遮脸
        if slot_start < protect_hook_ms:
            if style == "talking_head" and mode == "cover":
                continue
            if style == "talking_head" and source_kind in {"local", "stock"}:
                continue

        # 常规密度沿用本地单次分流，让后续槽位有机会走 Stock；最终仍在实际落点复核。
        if not rich and source_kind == "local" and candidates:
            first = candidates[0]
            if first.get("scene_type") != "multi_scene_progression" or not first.get("reusable_as_distinct_shot"):
                routed_single_use_shas.add(first["sha256"])

        validated_proposals.append(
            {
                "segment_id": str(seg["id"]),
                "spoken_text": seg_text,
                "trigger_word": trigger_word,
                "trigger_word_start_ms": trig_start_ms,
                "trigger_word_end_ms": trig_end_ms,
                "start_ms": slot_start,
                "end_ms": slot_end,
                "duration_ms": slot_dur,
                "source_kind": source_kind,
                "priority": SOURCE_PRIORITY.get(source_kind, 1),
                "mode": mode,
                "zh_concept": str(prop.get("zh_concept") or seg_text[:28]),
                "en_visual_queries": en_queries,
                "proof_target": proof_target,
                "_graphic_spec": graphic_spec,
                "candidates": candidates,
                "allow_frontal_face": bool(prop.get("allow_frontal_face", False)),
            }
        )

    # 3) 按来源优先级解决时间冲突，再按整片预算限制覆盖率。
    validated_proposals.sort(key=lambda p: (-p["priority"], p["start_ms"]))
    max_total_ms = int(timeline.duration_ms * coverage_cap)
    kept_proposals = _schedule_proposals(
        validated_proposals,
        cuts_ms=timeline.cuts_ms,
        blocked_overlays=blocked_overlays,
        outro_limit_ms=outro_limit_ms,
        min_gap_ms=effective_gap,
        coverage_budget_ms=max_total_ms,
        rich=rich,
    )

    # 5) 计算每个槽位的铺放几何 + 过渡 + 强制静音 + SFX 冷却绑定
    final_slots: list[dict[str, Any]] = []
    for idx, item in enumerate(kept_proposals, start=1):
        slot_id = f"br_{idx:03d}"
        top_cand = item["candidates"][0] if item["candidates"] else None
        asset_w = int(top_cand.get("width") or timeline.width) if top_cand else timeline.width
        asset_h = int(top_cand.get("height") or timeline.height) if top_cand else timeline.height
        media_type = str(top_cand.get("media_type") or "video") if top_cand else "video"

        placement = compute_placement(
            item["mode"],
            canvas_width=timeline.width,
            canvas_height=timeline.height,
            asset_width=asset_w,
            asset_height=asset_h,
            media_type=media_type,
            source_kind=item["source_kind"],
            slot_start_ms=item["start_ms"],
            slot_end_ms=item["end_ms"],
            camera_plan=timeline.camera_plan,
            brand_profile=brand,
            fade_ms=DEFAULT_FADE_MS,
        )
        effective_mode = placement["mode"]
        transition = placement.pop("transition")
        placement.pop("mute_audio", None)

        selected_id = top_cand["candidate_id"] if top_cand else None
        trim_start_ms = int((top_cand or {}).get("segment_start_ms", 0))
        trim_end_ms = trim_start_ms + item["duration_ms"]
        selected_block: dict[str, Any] | None = None
        if top_cand is not None:
            selected_block = {
                "candidate_id": selected_id,
                "provider": top_cand.get("provider"),
                "media_type": media_type,
                "local_path": top_cand.get("local_path"),
                "sha256": top_cand.get("sha256"),
                "width": asset_w,
                "height": asset_h,
                "source_duration_ms": int(top_cand.get("duration_ms") or item["duration_ms"]),
                "trim_start_ms": trim_start_ms,
                "trim_end_ms": trim_end_ms,
                "archived_to_local_lib": item["source_kind"] == "local",
                "local_lib_asset_id": top_cand.get("local_lib_asset_id"),
                "overlay_spec_event_id": f"broll_graphic_{slot_id}" if item["source_kind"] == "graphic" else None,
                "preview_png_rel_path": f"broll_assets/{slot_id}_graphic_preview.png" if item["source_kind"] == "graphic" else None,
                "motion": placement.get("ken_burns") or {"type": "none"},
                "attribution": top_cand.get("license"),
                **{key: top_cand[key] for key in (*SEGMENT_CANDIDATE_FIELDS, "shot_type") if key in top_cand},
            }

        slot_obj: dict[str, Any] = {
            "slot_id": slot_id,
            "enabled": True,
            "status": "ready" if top_cand is not None else "pending",
            "blocked_reason": None,
            "start_ms": item["start_ms"],
            "end_ms": item["end_ms"],
            "duration_ms": item["duration_ms"],
            "mode": effective_mode,
            "source_kind": item["source_kind"],
            "local_path": top_cand.get("local_path") if top_cand else None,
            "sha256": top_cand.get("sha256") if top_cand else None,
            "fade_ms": int(transition.get("in_ms", DEFAULT_FADE_MS)),
            "mute_audio": True,
            "anchor": {
                "segment_id": item["segment_id"],
                "sentence_text": item["spoken_text"],
                "trigger_word": item["trigger_word"],
                "trigger_word_start_ms": item["trigger_word_start_ms"],
                "trigger_word_end_ms": item["trigger_word_end_ms"],
            },
            "placement": placement,
            "transition": transition,
            "audio": {"mute_audio": True},
            "sfx_cue": None,
            "search_query": {
                "zh_concept": item["zh_concept"],
                "en_visual_queries": item["en_visual_queries"],
                "proof_target": item["proof_target"],
                "graphic_event_id": f"broll_graphic_{slot_id}" if item["source_kind"] == "graphic" else None,
            },
            "candidates": item["candidates"],
            "selected_candidate_id": selected_id,
            "selected": selected_block,
            "_graphic_spec": item.get("_graphic_spec"),
        }
        if item["source_kind"] == "local" or trim_start_ms:
            slot_obj["trim_start_ms"] = trim_start_ms
            slot_obj["trim_end_ms"] = trim_end_ms
        final_slots.append(slot_obj)

    assign_sfx_cues(final_slots, enabled=enable_sfx)

    canvas = {
        "width": timeline.width,
        "height": timeline.height,
        "fps": timeline.fps,
        "orientation": timeline.orientation,
        "duration_ms": timeline.duration_ms,
    }
    graphic_spec = build_graphic_overlays_spec(
        final_slots,
        project_id=timeline.project_id,
        cut_name=timeline.cut_name,
        handoff_sha256=timeline.handoff_sha256,
        canvas=canvas,
        brand_profile=brand,
    )

    # 清理内部临时键 _graphic_spec（已落入 graphic_spec）
    for slot in final_slots:
        slot.pop("_graphic_spec", None)

    now = _utc_now_iso()
    plan: dict[str, Any] = {
        "schema_version": SCHEMA_BROLL_PLAN,
        "created_at": now,
        "updated_at": now,
        "project_id": timeline.project_id,
        "cut_name": timeline.cut_name,
        "handoff_sha256": timeline.handoff_sha256,
        "brand_profile_name": str(brand.get("brand_id") or "default"),
        "status": "draft",
        "assets_ready": False,
        "locked_at": None,
        "fetched_at": None,
        "contact_sheet_rel_path": "broll_contact_sheet.html",
        "timing_precision": timeline.timing_precision,
        "canvas": canvas,
        "constraints": {
            "density": density,
            "min_interval_ms": effective_gap,
            "min_duration_ms": min_slot_ms,
            "max_duration_ms": max_slot_ms,
            "protect_hook_ms": protect_hook_ms,
            "protect_outro_ms": protect_outro_ms,
            "seam_buffer_ms": CUT_ENTRY_SNAP_MS,
            "strict_no_early_entry": True,
            "mute_source_audio": True,
            "avoid_front_face": True,
            "coverage_cap": coverage_cap,
        },
        "review": {
            "contact_sheet_path": "broll_contact_sheet.html",
            "human_review": "pending",
            "locked_at": None,
        },
        "slots": final_slots,
        "attribution_credits": [],
        "offline_degraded": offline_degraded,
        "warnings": warnings,
    }
    plan["plan_hash"] = canonical_sha256(plan["slots"], strip_volatile=True)

    errs = validate_contract(plan, SCHEMA_BROLL_PLAN)
    if errs:
        raise BrollPlanError(f"生成的 broll_plan.json 未通过契约校验: {'; '.join(errs)}", exit_code=2)

    return plan, graphic_spec


__all__ = [
    "ABSTRACT_WORD_BLACKLIST",
    "BrollPlanError",
    "CUT_ENTRY_SNAP_MS",
    "CUT_EXIT_GUARD_MS",
    "DENSITY_MIN_GAP_MS",
    "MAX_SLOT_DURATION_MS",
    "MIN_SLOT_DURATION_MS",
    "NormalizedTimeline",
    "SOURCE_PRIORITY",
    "SRT_DELAY_BUFFER_MS",
    "ZH_EN_VISUAL_LEXICON",
    "build_graphic_overlays_spec",
    "clean_visual_query",
    "contains_blacklisted_abstract_term",
    "load_external_video_srt_input",
    "load_handoff_input",
    "merge_graphic_overlays_into_spec",
    "parse_srt_text",
    "plan_broll_slots",
    "translate_visual_queries",
]
