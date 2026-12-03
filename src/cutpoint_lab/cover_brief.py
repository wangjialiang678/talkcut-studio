"""Gate 1 封面确认单（独立 cover_brief.md + Gate 1 HTML 双向同步，零重依赖 stdlib）。

职责边界：
- 维护可扩展封面风格模板目录（默认 `scene-dual-blue` 方案 A 实拍蓝白双行 + 备选 `poster-cutout-blue` 方案 E 抠图海报）；
- 基于转写内容通用识别活动/课程/场域信号，并结合传入 `brand_profile` 生成主标题（双行）与场景标题候选，无品牌时提供中性兜底；
- 支持识别/传入原片方向（`source_orientation: "portrait" | "landscape"`）：
  - 横屏原片在 `cover_brief.md` 与 Gate 1 HTML 封面面板中提供一键「输出画幅确认（16:9 / 9:16）」并写入 `cover_selection.json` (`target_aspect`)；
  - 竖屏原片自动锁定 `9:16`，不冗余打扰；
- 持久化 `cuts/<cut>/cover_selection.json`，供下游 `pe polish init` / Gate 2 `画面文字编订.md` / `pe polish render` 自动承接。
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

DEFAULT_COVER_TEMPLATE = "scene-dual-blue"
ALTERNATE_COVER_TEMPLATE = "poster-cutout-blue"

COVER_TEMPLATE_CATALOG: tuple[dict[str, Any], ...] = (
    {
        "id": "scene-dual-blue",
        "name": "实拍双行（默认 · 方案 A）",
        "short_name": "方案 A · 实拍双行",
        "tagline": "保留现场抓拍真实感 + 左上角多行场景标题 + 底部粗体微斜双行主标题",
        "recommended_for": "日常口播、活动现场、课程实录、观点随拍（支持竖屏 3:4/9:16 与横屏 16:9/4:3）",
        "default": True,
        "sample_rel_path": "assets/cover_templates/scene-dual-blue.svg",
    },
    {
        "id": "poster-cutout-blue",
        "name": "抠图海报（备选 · 方案 E）",
        "short_name": "方案 E · 抠图海报",
        "tagline": "深色聚光底 + 人物原生抠像 + 可选实景案例斜卡 + 顶部实心胶囊 + 微斜大字",
        "recommended_for": "重磅干货大课、背景较杂乱素材、需要强海报感的主讲视频",
        "default": False,
        "sample_rel_path": "assets/cover_templates/poster-cutout-blue.svg",
    },
)

SUPPORTED_COVER_TEMPLATE_IDS: frozenset[str] = frozenset(item["id"] for item in COVER_TEMPLATE_CATALOG)

LANDSCAPE_TARGET_ASPECT_OPTIONS: tuple[dict[str, str], ...] = (
    {
        "value": "16:9",
        "label": "保持横屏 16:9",
        "hint": "正片保持横屏，封面自动仅出横版 16:9 + 4:3",
    },
    {
        "value": "9:16",
        "label": "导播改竖屏 9:16",
        "hint": "正片导播裁切竖屏，封面自动仅出竖版 3:4 + 9:16",
    },
)

_CAMERA_PREFIX_RE = re.compile(r"^(?:(?:vid|img|mov|pxl|dji|c|dsc)[_\-\s]?\d{4,}|\d{8}-\d{6}-)", re.IGNORECASE)
_SPACE_RE = re.compile(r"\s+")
_VENUE_PHRASE_RE = re.compile(
    r"([\u4e00-\u9fffA-Za-z0-9·]{2,18}"
    r"(?:孵化器|学院|大学|峰会|论坛|大会|训练营|工作坊|沙龙|公开课|研习社|实验室|研究院|讲堂|课堂))"
)
_VENUE_PREFIX_STRIP_RE = re.compile(
    r"^(?:大家好|今天|现在|我们|我|目前|此刻|欢迎|来到|受邀|参加|参与|在|位于|走进|做客|这里是|这是|这儿是|就是|正在)+"
)
_PROGRAM_EN_RE = re.compile(
    r"\b([A-Za-z][A-Za-z0-9+\-]*(?:\s+[A-Za-z0-9+\-]+){0,3}\s+"
    r"(?:School|Summit|Forum|Conference|Camp|Lab|Academy|Workshop|Salon|Club|Day|Talks?))\b",
    re.IGNORECASE,
)
_LESSON_TAG_RE = re.compile(r"(第[一二三四五六七八九十百\d]+[课期讲场集章回]|(?:EP|Ep|ep)\s*\d+|Session\s*\d+)")
_TRAILING_EVENT_NOISE_RE = re.compile(r"(?:活动现场|录制现场|分享现场|现场实录|现场|实录|分享|录制|活动|里面|这里|的|中|里)+$")
_PLACEHOLDER_BRAND_VALUES: frozenset[str] = frozenset(
    {
        "",
        "[留空]",
        "留空",
        "none",
        "null",
        "default",
        "default brand",
        "默认品牌",
        "默认品牌配置",
    }
)


def normalize_multiline_text(raw: Any) -> str:
    """将 <br> / \\n 统一规整为干净的 \\n 多行文本。"""
    if raw is None:
        return ""
    text = str(raw).strip()
    if text in ("[留空]", "留空"):
        return ""
    text = text.replace("<br/>", "\n").replace("<br />", "\n").replace("<br>", "\n").replace("\\n", "\n")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return "\n".join(lines)


def normalize_source_orientation(raw: Any) -> str | None:
    """规范化原片方向标签为 `'portrait'` 或 `'landscape'`；无法识别时返回 `None`。"""
    if raw is None:
        return None
    cleaned = str(raw).strip().lower().replace("：", ":").replace("×", "x")
    if cleaned in ("portrait", "vertical", "9:16", "9x16", "916", "3:4", "3x4", "34", "竖屏"):
        return "portrait"
    if cleaned in ("landscape", "horizontal", "16:9", "16x9", "169", "4:3", "4x3", "43", "横屏"):
        return "landscape"
    return None


def normalize_target_aspect(raw: Any, *, source_orientation: str | None = None) -> str:
    """规范化目标输出画幅（`'9:16'` 或 `'16:9'`）；竖屏原片自动锁定 `'9:16'`。"""
    norm_orient = normalize_source_orientation(source_orientation)
    if norm_orient == "portrait":
        return "9:16"
    if raw is not None and str(raw).strip():
        cleaned = str(raw).strip().lower().replace("：", ":").replace("×", "x")
        if cleaned in ("16:9", "16x9", "169", "landscape", "horizontal", "横屏"):
            return "16:9"
        if cleaned in ("9:16", "9x16", "916", "portrait", "vertical", "竖屏"):
            return "9:16"
    return "16:9" if norm_orient == "landscape" else "9:16"


def detect_source_orientation(
    source_video: str | Path | None = None,
    *,
    width: int | None = None,
    height: int | None = None,
    orientation: str | None = None,
    ffprobe_bin: str = "ffprobe",
) -> str | None:
    """检测原片方向（优先显式方向 → 显式宽高 → ffprobe 探测视频流含旋转元数据）。"""
    explicit = normalize_source_orientation(orientation)
    if explicit is not None:
        return explicit

    if isinstance(width, int) and isinstance(height, int) and width > 0 and height > 0:
        return "portrait" if height > width else "landscape"

    if not source_video:
        return None
    path = Path(str(source_video)).expanduser()
    if not path.is_file():
        return None

    probe_bin = shutil.which(ffprobe_bin) or (ffprobe_bin if Path(ffprobe_bin).is_file() else None)
    if not probe_bin:
        return None
    try:
        proc = subprocess.run(
            [
                probe_bin,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height:stream_tags=rotate:stream_side_data=rotation",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=8,
        )
        if proc.returncode != 0 or not proc.stdout:
            return None
        data = json.loads(proc.stdout)
        streams = data.get("streams") or []
        if not streams or not isinstance(streams[0], Mapping):
            return None
        stream = streams[0]
        w = int(stream.get("width") or 0)
        h = int(stream.get("height") or 0)
        if w <= 0 or h <= 0:
            return None
        rotation = 0
        tags = stream.get("tags")
        if isinstance(tags, Mapping) and tags.get("rotate") is not None:
            try:
                rotation = int(float(str(tags["rotate"])))
            except ValueError:
                rotation = 0
        for sd in stream.get("side_data_list") or ():
            if isinstance(sd, Mapping) and sd.get("rotation") is not None:
                try:
                    rotation = int(float(str(sd["rotation"])))
                    break
                except ValueError:
                    pass
        if abs(rotation) % 180 == 90:
            w, h = h, w
        return "portrait" if h > w else "landscape"
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        return None


def _clean_brand_field(raw: Any) -> str:
    if raw is None:
        return ""
    cleaned = str(raw).strip()
    if cleaned.lower() in _PLACEHOLDER_BRAND_VALUES:
        return ""
    return cleaned


def _format_md_cell(text: str) -> str:
    cleaned = normalize_multiline_text(text)
    if not cleaned:
        return "[留空]"
    return cleaned.replace("|", "\\|").replace("\n", "<br>")


def _clean_candidate_line(text: str, max_chars: int) -> str:
    cleaned = _SPACE_RE.sub(" ", text.strip(" ，。！？；：、“”‘’\"'()（）[]【】"))
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[:max_chars].rstrip(" ，。、")


def _extract_venue_phrase(text: str) -> str:
    m = _VENUE_PHRASE_RE.search(text)
    if not m:
        return ""
    raw = m.group(1).strip()
    cleaned = _VENUE_PREFIX_STRIP_RE.sub("", raw).strip(" ·-—:：的在")
    # 剥离后至少保留核心机构名 + 场域词（>=3字）
    return cleaned if len(cleaned) >= 3 else ""


def _extract_lesson_topic(text: str, lesson_end_idx: int) -> str:
    tail = text[lesson_end_idx:]
    seg_m = re.match(r"[\s·:：\-]*([^，。！？；,.!?;]{1,36})", tail)
    if not seg_m:
        return ""
    cand = _SPACE_RE.sub(" ", seg_m.group(1)).strip()
    cand = _TRAILING_EVENT_NOISE_RE.sub("", cand).strip(" ·-—:：的")
    if len(cand) < 2 or len(cand) > 22:
        return ""
    return cand


def _extract_scene_candidates(
    texts: Sequence[str],
    project_title: str = "",
    *,
    brand_profile: Mapping[str, Any] | None = None,
) -> list[dict[str, str]]:
    """通用提炼 1-3 组「场景标题」（左上角活动/地点/栏目背景，支持两行）。

    优先从开场口播通用识别活动/课程/场域关键词，再结合传入 `brand_profile` 生成品牌候选；
    无品牌时使用中性兜底，绝不硬编码任何个人姓名或特定机构。
    """
    joined_head = " ".join(texts[:6])
    options: list[dict[str, str]] = []
    seen: set[str] = set()

    def _add(opt_id: str, value: str, rationale: str) -> None:
        norm = normalize_multiline_text(value)
        if not norm or norm in seen:
            return
        seen.add(norm)
        options.append({"id": opt_id, "text": norm, "rationale": rationale})

    clean_title = project_title.strip()
    usable_title = _clean_candidate_line(clean_title, 18) if (clean_title and not _CAMERA_PREFIX_RE.match(clean_title)) else ""

    # 1) 通用识别开场口播中的场域 / 活动 / 课程信号（零机构硬编码）
    venue = _extract_venue_phrase(joined_head)
    prog_m = _PROGRAM_EN_RE.search(joined_head)
    program = _SPACE_RE.sub(" ", prog_m.group(1)).strip() if prog_m else ""
    lesson_m = _LESSON_TAG_RE.search(joined_head)
    lesson_tag = _SPACE_RE.sub("", lesson_m.group(1)).strip() if lesson_m else ""
    lesson_topic = _extract_lesson_topic(joined_head, lesson_m.end()) if lesson_m else ""

    if venue or program:
        if venue and program:
            if program.lower() in venue.lower():
                line1 = venue
            elif venue.lower() in program.lower():
                line1 = program
            elif len(venue) + len(program) <= 32:
                line1 = f"{venue} · {program}"
            else:
                line1 = venue
        else:
            line1 = venue or program

        if lesson_tag and lesson_topic:
            line2 = f"{lesson_tag} {lesson_topic}"
        elif lesson_tag:
            line2 = f"{lesson_tag} {usable_title}" if (usable_title and lesson_tag not in usable_title) else f"{lesson_tag} 主题分享"
        elif usable_title and usable_title.lower() not in line1.lower():
            line2 = usable_title
        else:
            line2 = "活动现场实录"
        _add("scene_event", f"{line1}\n{line2}", "自动识别开场提及的场域与活动主题（两行）")
    elif lesson_tag:
        line1 = usable_title or "专题课程分享"
        line2 = f"{lesson_tag} {lesson_topic}".strip() if lesson_topic else f"{lesson_tag} 现场实录"
        _add("scene_course", f"{line1}\n{line2}", "自动识别开场提及的课程期次（两行）")

    # 2) 结合传入 brand_profile（cover.default_scene_prefix / identity.channel_name / identity.host_name）
    bp = brand_profile if isinstance(brand_profile, Mapping) else {}
    identity = bp.get("identity") if isinstance(bp.get("identity"), Mapping) else {}
    brand_cover = bp.get("cover") if isinstance(bp.get("cover"), Mapping) else {}

    default_scene_prefix = _clean_brand_field(brand_cover.get("default_scene_prefix"))
    channel_name = _clean_brand_field(identity.get("channel_name"))
    host_name = _clean_brand_field(identity.get("host_name"))
    brand_prefix = default_scene_prefix or channel_name or host_name

    if brand_prefix:
        if usable_title:
            _add("scene_brand_1", f"{brand_prefix}\n{usable_title}", "品牌栏目 + 本期主题")
        else:
            _add("scene_brand_1", f"{brand_prefix}\n现场口播实录", "品牌栏目两行候选（可自由改写）")
        if host_name and host_name != brand_prefix:
            _add("scene_brand_2", f"{host_name} · 现场分享", "主理人精简单行样式")
        else:
            _add("scene_brand_2", f"{brand_prefix} · 现场分享", "精简单行品牌栏目样式")

    # 3) 无品牌或候选不足时：中性兜底（绝不注入个人姓名或机构名）
    if len(options) < 2:
        if usable_title:
            _add("scene_neutral_1", f"现场分享\n{usable_title}", "中性栏目 + 本期主题")
            _add("scene_neutral_2", f"口播实录 · {usable_title}", "精简单行中性样式")
        else:
            _add("scene_neutral_1", "现场分享\n口播实录", "通用中性两行兜底（可自由改写）")
            _add("scene_neutral_2", "观点分享 · 现场实录", "精简单行中性样式")

    return options[:3]


def _extract_main_title_candidates(texts: Sequence[str], project_title: str = "") -> list[dict[str, str]]:
    """从核心口播文本提炼 3 组「主标题」双行候选（line1=强调色钩子 ≤10字，line2=主色答案 ≤14字）。"""
    joined = " ".join(texts)
    options: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _add(opt_id: str, line1: str, line2: str, rationale: str) -> None:
        l1 = _clean_candidate_line(line1, 10)
        l2 = _clean_candidate_line(line2, 14)
        if not l1:
            return
        key = (l1, l2)
        if key in seen:
            return
        seen.add(key)
        options.append({"id": opt_id, "line1": l1, "line2": l2, "rationale": rationale})

    # 针对高辨识度问题/观点句自动生成强点击双行候选
    if "问题" in joined and any(k in joined for k in ("解决", "解法", "AI", "人工智能")):
        _add("title_1", "AI 这么强", "到底该解决什么问题", "强提问钩子，契合开场核心追问")
        _add("title_2", "选对问题", "比技术解法更重要", "高密度金句直给结论，适合 25% 缩略图")
        if any(k in joined for k in ("公益", "创业", "无障碍")):
            _add("title_3", "用 AI 做公益", "也能跑成好创业", "反常识商业视角，拉高好奇点击")

    # 从文稿里的问句或短金句抽取补充候选
    for seg_text in texts[:24]:
        s = seg_text.strip()
        if not s:
            continue
        clauses = [c.strip() for c in re.split(r"[，。！？；,.!?;]+", s) if 4 <= len(c.strip()) <= 16]
        if len(clauses) >= 2 and len(options) < 3:
            _add(f"title_{len(options) + 1}", clauses[0][:9], clauses[1][:12], "提炼自原话高能句")

    clean_title = project_title.strip()
    if clean_title and not _CAMERA_PREFIX_RE.match(clean_title) and len(options) < 3:
        _add(f"title_{len(options) + 1}", clean_title[:9], "核心洞察一镜讲透", "基于当前项目主题生成")

    if not options:
        if any(k in joined for k in ("AI", "人工智能")):
            _add("title_1", "AI 时代最关键", "先把真正的问题找对", "默认兜底双行标题（请在 Gate 1 修改）")
        else:
            _add("title_1", "核心观点复盘", "一镜讲透关键问题", "默认兜底双行标题（请在 Gate 1 修改）")

    return options[:3]


def build_cover_brief_candidates(
    segments: Sequence[Any],
    *,
    project_title: str = "",
    existing_selection: Mapping[str, Any] | None = None,
    custom_samples: Mapping[str, str] | None = None,
    brand_profile: Mapping[str, Any] | None = None,
    source_orientation: str | None = None,
    source_video: str | Path | None = None,
    source_size: tuple[int, int] | None = None,
) -> dict[str, Any]:
    """构建 Gate 1 封面确认结构（供 cover_brief.md 与 review.html 共同消费）。"""
    texts: list[str] = []
    for seg in segments:
        if isinstance(seg, Mapping):
            t = str(seg.get("text") or "").strip()
        else:
            t = str(getattr(seg, "text", "") or "").strip()
        if t:
            texts.append(t)

    main_options = _extract_main_title_candidates(texts, project_title=project_title)
    scene_options = _extract_scene_candidates(
        texts,
        project_title=project_title,
        brand_profile=brand_profile,
    )

    ex = dict(existing_selection) if isinstance(existing_selection, Mapping) else {}
    bp = brand_profile if isinstance(brand_profile, Mapping) else {}
    brand_cover = bp.get("cover") if isinstance(bp.get("cover"), Mapping) else {}

    default_tpl = str(brand_cover.get("default_template") or DEFAULT_COVER_TEMPLATE).strip().lower()
    if default_tpl not in SUPPORTED_COVER_TEMPLATE_IDS:
        default_tpl = DEFAULT_COVER_TEMPLATE
    template = str(ex.get("template") or default_tpl).strip().lower()
    if template not in SUPPORTED_COVER_TEMPLATE_IDS:
        template = default_tpl

    line1 = str(ex.get("main_title_line1") or ex.get("headline") or (main_options[0]["line1"] if main_options else "")).strip()
    line2 = str(ex.get("main_title_line2") or ex.get("subhead") or (main_options[0]["line2"] if main_options else "")).strip()
    scene_title = normalize_multiline_text(
        ex.get("scene_title") if "scene_title" in ex else (scene_options[0]["text"] if scene_options else "")
    )
    default_embed = bool(brand_cover.get("embed_first_frame", True))
    embed_first_frame = bool(ex["embed_first_frame"]) if "embed_first_frame" in ex else default_embed

    size_w = source_size[0] if (source_size and len(source_size) == 2) else None
    size_h = source_size[1] if (source_size and len(source_size) == 2) else None
    detected_orientation = (
        detect_source_orientation(
            source_video,
            width=size_w,
            height=size_h,
            orientation=source_orientation,
        )
        or normalize_source_orientation(ex.get("source_orientation"))
    )
    resolved_orientation = detected_orientation or "portrait"
    target_aspect = normalize_target_aspect(
        ex.get("target_aspect"),
        source_orientation=resolved_orientation,
    )
    needs_aspect_confirmation = resolved_orientation == "landscape"

    # 若已有用户自定义主标题/场景标题，确保排在候选首位方便回显
    if line1 and not any(o["line1"] == line1 and o["line2"] == line2 for o in main_options):
        main_options.insert(0, {"id": "title_custom", "line1": line1, "line2": line2, "rationale": "当前已确认文案"})
    if scene_title and not any(o["text"] == scene_title for o in scene_options):
        scene_options.insert(0, {"id": "scene_custom", "text": scene_title, "rationale": "当前已确认场景标题"})

    return {
        "schema_version": "talkcut.cover_brief/v1",
        "template": template,
        "main_title_line1": line1,
        "main_title_line2": line2,
        "scene_title": scene_title,
        "embed_first_frame": embed_first_frame,
        "source_orientation": resolved_orientation,
        "source_orientation_detected": detected_orientation is not None,
        "target_aspect": target_aspect,
        "needs_aspect_confirmation": needs_aspect_confirmation,
        "target_aspect_options": [dict(item) for item in LANDSCAPE_TARGET_ASPECT_OPTIONS] if needs_aspect_confirmation else [],
        "templates": [dict(item) for item in COVER_TEMPLATE_CATALOG],
        "main_title_options": main_options[:4],
        "scene_title_options": scene_options[:4],
        "custom_samples": dict(custom_samples) if isinstance(custom_samples, Mapping) else {},
    }


def load_template_sample_data_uris(
    repo_root: str | Path,
    *,
    custom_samples: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """加载各封面模板样图 data URI（优先当前项目实拍样图 PNG，其次仓内内置矢量 SVG，确保离线 HTML 可直接展示）。"""
    root = Path(repo_root).resolve()
    out: dict[str, str] = {}
    for item in COVER_TEMPLATE_CATALOG:
        tid = item["id"]
        custom_p = Path(str(custom_samples[tid])) if (custom_samples and tid in custom_samples and custom_samples[tid]) else None
        chosen: Path | None = None
        if custom_p is not None and custom_p.is_file():
            chosen = custom_p
        else:
            fallback = root / item["sample_rel_path"]
            if fallback.is_file():
                chosen = fallback
        if chosen is None:
            continue
        suffix = chosen.suffix.lower()
        mime = "image/svg+xml" if suffix == ".svg" else ("image/jpeg" if suffix in (".jpg", ".jpeg") else "image/png")
        b64 = base64.b64encode(chosen.read_bytes()).decode("ascii")
        out[tid] = f"data:{mime};base64,{b64}"
    return out


def render_cover_brief_markdown(
    brief: Mapping[str, Any],
    *,
    cut_dir: str | Path | None = None,
    repo_root: str | Path | None = None,
    confirmed: bool = False,
) -> str:
    """渲染独立可读可编辑的 `cover_brief.md`（Gate 1 封面主标题 + 场景标题 + 风格模板样图 + 横屏画幅确认单）。"""
    template = str(brief.get("template") or DEFAULT_COVER_TEMPLATE)
    line1 = str(brief.get("main_title_line1") or "").strip()
    line2 = str(brief.get("main_title_line2") or "").strip()
    scene_title = normalize_multiline_text(brief.get("scene_title") or "")
    embed_first = bool(brief.get("embed_first_frame", True))
    source_orientation = normalize_source_orientation(brief.get("source_orientation")) or "portrait"
    is_landscape = source_orientation == "landscape"
    target_aspect = normalize_target_aspect(brief.get("target_aspect"), source_orientation=source_orientation)
    status = "confirmed" if confirmed else "pending"
    custom_samples = brief.get("custom_samples") if isinstance(brief.get("custom_samples"), Mapping) else {}

    def _rel_sample(item: Mapping[str, Any]) -> str | None:
        tid = str(item.get("id") or "")
        target: Path | None = None
        if tid in custom_samples and custom_samples[tid] and Path(str(custom_samples[tid])).is_file():
            target = Path(str(custom_samples[tid])).resolve()
        elif repo_root is not None:
            cand = (Path(repo_root).resolve() / str(item.get("sample_rel_path") or "")).resolve()
            if cand.is_file():
                target = cand
        if target is None:
            return None
        if cut_dir is not None:
            try:
                return Path(os.path.relpath(target, Path(cut_dir).resolve())).as_posix()
            except ValueError:
                return target.as_posix()
        return str(item.get("sample_rel_path") or target.name)

    lines: list[str] = [
        "# Gate 1 封面方案确认单（主标题 · 场景标题 · 风格模板）",
        "",
        "可直接在本文件最后一列修改确认，或在 Gate 1 确认页 HTML 顶部「封面方案确认」面板点选（两边自动双向同步）。",
        "",
        "<!-- cover-brief:v1 -->",
        f"<!-- cover-status: {status} -->",
        f"<!-- source-orientation: {source_orientation} -->",
        "",
        "## 1. 当前锁定配置（可直接编辑最后一列）",
        "",
        "| 字段 | 说明 | 当前选定内容 |",
        "|---|---|---|",
        f"| `cover.template` | 风格模板（`scene-dual-blue` 默认 / `poster-cutout-blue` 备选） | `{template}` |",
        f"| `cover.headline` | 主标题第 1 行（强调色粗体钩子） | {_format_md_cell(line1)} |",
        f"| `cover.subhead` | 主标题第 2 行（主色粗体答案/结论） | {_format_md_cell(line2)} |",
        f"| `cover.scene_title` | 场景标题（左上角活动/地点/栏目背景，用 `<br>` 换行） | {_format_md_cell(scene_title)} |",
        f"| `cover.embed_first_frame` | 是否将定版封面压入成片第 1 帧（`true` / `false`） | `{'true' if embed_first else 'false'}` |",
    ]
    if is_landscape:
        lines.append(
            f"| `cover.target_aspect` | 输出画幅确认（横屏原片：`16:9` 保持横屏 / `9:16` 导播改竖屏） | `{target_aspect}` |"
        )
    lines.append("")

    if is_landscape:
        lines.extend(
            [
                "## 输出画幅确认（检测到横屏原片）",
                "",
                f"- [{'x' if target_aspect == '16:9' else ' '}] **保持横屏 `16:9`**（默认仅出横版封面 `16:9 + 4:3`）",
                f"- [{'x' if target_aspect == '9:16' else ' '}] **导播改竖屏 `9:16`**（默认仅出竖版封面 `3:4 + 9:16`）",
                "",
            ]
        )

    lines.extend(["## 2. 风格模板与样图对照", ""])

    for item in brief.get("templates") or COVER_TEMPLATE_CATALOG:
        tid = str(item.get("id") or "")
        mark = "x" if tid == template else " "
        lines.append(f"- [{mark}] **`{tid}`** — {item.get('name', tid)}")
        lines.append(f"  - 特点：{item.get('tagline', '')}")
        lines.append(f"  - 适用：{item.get('recommended_for', '')}")
        rel_img = _rel_sample(item)
        if rel_img:
            lines.append(f"  - 样图预览：![{tid} 风格样图]({rel_img})")
    lines.append("")

    lines.extend(["## 3. 主标题候选（可选或自行改写）", ""])
    for idx, opt in enumerate(brief.get("main_title_options") or [], start=1):
        l1 = str(opt.get("line1") or "")
        l2 = str(opt.get("line2") or "")
        mark = "x" if (l1 == line1 and l2 == line2) else " "
        rat = str(opt.get("rationale") or "")
        joined = f"{l1} / {l2}" if l2 else l1
        lines.append(f"- [{mark}] **选项 {idx}**：`{joined}`" + (f"（{rat}）" if rat else ""))
    lines.append("")

    lines.extend(["## 4. 场景标题候选（左上角背景/活动说明，支持两行换行）", ""])
    for idx, opt in enumerate(brief.get("scene_title_options") or [], start=1):
        txt = normalize_multiline_text(opt.get("text") or "")
        mark = "x" if txt == scene_title else " "
        rat = str(opt.get("rationale") or "")
        disp = txt.replace("\n", " / ")
        lines.append(f"- [{mark}] **选项 {idx}**：`{disp}`" + (f"（{rat}）" if rat else ""))
    lines.append("")
    return "\n".join(lines)


def parse_cover_brief_markdown(md_text: str) -> dict[str, Any]:
    """从人工编辑过的 `cover_brief.md` 解析回结构化封面选择字典。"""
    fields: dict[str, str] = {}
    for line in md_text.splitlines():
        m = re.match(r"^\|\s*`?(cover\.[a-z_]+)`?\s*\|[^|]*\|\s*(.*?)\s*\|$", line.strip())
        if not m:
            continue
        key = m.group(1).strip()
        val = m.group(2).strip().strip("`")
        fields[key] = val.replace("\\|", "|")

    orient_m = re.search(r"<!--\s*source-orientation:\s*([a-zA-Z0-9:_-]+)\s*-->", md_text)
    parsed_orient = normalize_source_orientation(orient_m.group(1)) if orient_m else None

    out: dict[str, Any] = {}
    if parsed_orient is not None:
        out["source_orientation"] = parsed_orient
    if "cover.template" in fields:
        tpl = fields["cover.template"].strip().lower()
        out["template"] = tpl if tpl in SUPPORTED_COVER_TEMPLATE_IDS else DEFAULT_COVER_TEMPLATE
    if "cover.headline" in fields:
        out["main_title_line1"] = normalize_multiline_text(fields["cover.headline"]).replace("\n", " ")
        out["headline"] = out["main_title_line1"]
    if "cover.subhead" in fields:
        out["main_title_line2"] = normalize_multiline_text(fields["cover.subhead"]).replace("\n", " ")
        out["subhead"] = out["main_title_line2"]
    if "cover.scene_title" in fields:
        out["scene_title"] = normalize_multiline_text(fields["cover.scene_title"])
    if "cover.embed_first_frame" in fields:
        out["embed_first_frame"] = fields["cover.embed_first_frame"].strip().lower() not in ("false", "0", "no", "off")
    if "cover.target_aspect" in fields:
        out["target_aspect"] = normalize_target_aspect(
            fields["cover.target_aspect"],
            source_orientation=parsed_orient,
        )
    elif parsed_orient == "portrait":
        out["target_aspect"] = "9:16"
    return out


def normalize_cover_selection(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    """规整封面选择契约，确保字段名统一且安全。"""
    src = dict(raw) if isinstance(raw, Mapping) else {}
    template = str(src.get("template") or DEFAULT_COVER_TEMPLATE).strip().lower()
    if template not in SUPPORTED_COVER_TEMPLATE_IDS:
        template = DEFAULT_COVER_TEMPLATE
    line1 = str(src.get("main_title_line1") or src.get("headline") or "").strip()
    line2 = str(src.get("main_title_line2") or src.get("subhead") or "").strip()
    scene_title = normalize_multiline_text(src.get("scene_title") or src.get("badge") or "")
    embed_first = bool(src.get("embed_first_frame", True))
    evidence = str(src.get("evidence_image_path") or "").strip() or None
    source_orient = normalize_source_orientation(src.get("source_orientation"))
    out: dict[str, Any] = {
        "schema_version": "talkcut.cover_selection/v1",
        "template": template,
        "headline": line1,
        "subhead": line2,
        "main_title_line1": line1,
        "main_title_line2": line2,
        "scene_title": scene_title,
        "embed_first_frame": embed_first,
    }
    if source_orient is not None:
        out["source_orientation"] = source_orient
        out["target_aspect"] = normalize_target_aspect(src.get("target_aspect"), source_orientation=source_orient)
    elif "target_aspect" in src and str(src.get("target_aspect") or "").strip():
        out["target_aspect"] = normalize_target_aspect(src.get("target_aspect"))
    if evidence:
        out["evidence_image_path"] = evidence
    return out


def load_cover_selection(cut_dir: str | Path) -> dict[str, Any] | None:
    """读取 `cuts/<cut>/cover_selection.json`（若只有手工编辑过的 `cover_brief.md` 也可兜底解析）。"""
    cdir = Path(cut_dir)
    json_path = cdir / "cover_selection.json"
    if json_path.is_file():
        try:
            data = json.loads(json_path.read_text(encoding="utf-8"))
            if isinstance(data, Mapping):
                return normalize_cover_selection(data)
        except Exception:  # noqa: BLE001
            pass
    md_path = cdir / "cover_brief.md"
    if md_path.is_file():
        try:
            parsed = parse_cover_brief_markdown(md_path.read_text(encoding="utf-8"))
            if parsed:
                return normalize_cover_selection(parsed)
        except Exception:  # noqa: BLE001
            pass
    return None


def save_cover_selection(
    cut_dir: str | Path,
    selection: Mapping[str, Any],
    *,
    brief: Mapping[str, Any] | None = None,
    repo_root: str | Path | None = None,
    confirmed: bool = True,
) -> dict[str, Any]:
    """落盘 `cuts/<cut>/cover_selection.json` 并同步刷新 `cuts/<cut>/cover_brief.md`。"""
    cdir = Path(cut_dir)
    cdir.mkdir(parents=True, exist_ok=True)
    raw_sel = dict(selection) if isinstance(selection, Mapping) else {}
    if "source_orientation" not in raw_sel and isinstance(brief, Mapping) and brief.get("source_orientation"):
        raw_sel["source_orientation"] = brief["source_orientation"]
    norm = normalize_cover_selection(raw_sel)
    json_path = cdir / "cover_selection.json"
    json_path.write_text(json.dumps(norm, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    merged_brief: dict[str, Any] = dict(brief) if isinstance(brief, Mapping) else {}
    merged_brief.update(norm)
    merged_brief.setdefault("templates", [dict(item) for item in COVER_TEMPLATE_CATALOG])
    md_path = cdir / "cover_brief.md"
    md_path.write_text(
        render_cover_brief_markdown(merged_brief, cut_dir=cdir, repo_root=repo_root, confirmed=confirmed),
        encoding="utf-8",
    )
    return {
        "selection": norm,
        "cover_selection_json": str(json_path),
        "cover_brief_md": str(md_path),
    }
