from __future__ import annotations

__doc__ = """Gate 2 渲染前文案锁版表（`画面文字编订.md`）双向生成器、解析器与防篡改校验器。

覆盖：
- 主副标题 / 中间说明 / 底部角标（支持 `[留空]` 显式省略）
- 章节标题与起止时间窗（`MM:SS-MM:SS`，单调递增校验）
- 金句高亮关键词（逗号分隔）
- Track B 动效卡片文案（`overlay.<event_id>.<field>`，含 `slam` 单行字数护栏）
- 三画幅封面文案（`cover.headline` / `cover.subhead` / `cover.badge`）
- 配色 `#RRGGBB` / 选色依据 / 各层字号（`12..120`）
- `base-sha256` 漂移拦截、`copy-status: user-confirmed` 锁版门禁、`--approval` 审批依据硬校验
- 品牌 `copy_policy` 受众可见性防火墙与禁用词审计
- 绝不覆盖原始草稿 `polish_spec.json`，安全编译写入 `polish_spec.compiled.json` 并同步 `overlay_spec.json`
"""

from collections.abc import Mapping, Sequence
import copy
from datetime import datetime, timezone
import hashlib
import html
import os
from pathlib import Path
import re
import shutil
import tempfile
from typing import Any

from ..contracts import atomic_write_json, canonical_sha256, file_sha256, read_json
from .gate2_snapshot import verify_locked_subtitle_diff_integrity


COPY_STATUS_PENDING = "needs-user-review"
COPY_STATUS_CONFIRMED = "user-confirmed"
EXPLICIT_EMPTY_MARKER = "[留空]"
_SUBTITLE_DIFF_START_MARKER = "<!-- subtitle-polish-diff:start -->"
_SUBTITLE_DIFF_END_MARKER = "<!-- subtitle-polish-diff:end -->"
_SUBTITLE_DIFF_HEADING_PREFIX = "展示字幕自动精校对比"

_HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
_BASE_SHA_RE = re.compile(r"<!--\s*base-sha256:\s*([0-9a-fA-F]{16,64})\s*-->")
_STATUS_RE = re.compile(r"<!--\s*copy-status:\s*([a-zA-Z0-9_-]+)\s*-->")
_SUBTITLE_POLISHED_SHA_RE = re.compile(r"<!--\s*subtitle-polished-sha256:\s*([0-9a-fA-F]{16,64})\s*-->")
_SUBTITLE_POLISH_DIFF_SHA_RE = re.compile(r"<!--\s*subtitle-polish-diff-sha256:\s*([0-9a-fA-F]{16,64})\s*-->")
_OVERLAY_COPY_SHA_RE = re.compile(r"<!--\s*overlay-copy-sha256:\s*([0-9a-fA-F]{16,64})\s*-->")
_TIME_WINDOW_RE = re.compile(
    r"^\s*(?:(\d{1,2}):)?(\d{1,2}):(\d{2})\s*[-–—~]\s*(?:(\d{1,2}):)?(\d{1,2}):(\d{2})\s*$"
)
_CHAPTER_KEY_RE = re.compile(r"^chapter\.(\d+)\.(label|time)$")
_OVERLAY_KEY_RE = re.compile(r"^overlay\.([^.]+)\.([a-zA-Z0-9_]+)$")
_FONT_SIZE_KEY_RE = re.compile(r"^font_sizes\.([a-zA-Z0-9_]+)$")
CAMERA_FILENAME_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:VID_\d{6,}(?:_\d{6})?|IMG_\d+|DJI_\d+|MOV_\d+|C\d{4})"
    r"(?:\.(?:mp4|mov|m4v|mxf))?(?![A-Za-z0-9])",
    re.IGNORECASE,
)

# 不同动效 kind 抽取进编订表的文案字段及可选字数上限
_OVERLAY_TEXT_FIELDS: dict[str, tuple[tuple[str, str, int | None], ...]] = {
    "frostedTitleCard": (("title", "开场毛玻璃主标题", 36), ("subtitle", "开场毛玻璃副标题", 48), ("badge", "开场毛玻璃标签", 16)),
    "slam": (("text", "冲击大字", 8), ("lead_in_text", "银白引导句", 16), ("subtext", "冲击副文", 24)),
    "stamp": (("label", "盖章印文", 10), ("text", "盖章印文", 10)),
    "qaCard": (("question", "提问卡问题", 42), ("badge", "提问卡角标", 12)),
    "lowerThird": (
        ("name", "人名条姓名", 16),
        ("en_name", "人名条英文名", 32),
        ("role_badge", "人名条角色角标", 16),
        ("badge", "人名条角标", 16),
        ("title", "人名条职务", 28),
        ("org", "人名条机构", 24),
        ("title_lines", "人名条职务分行", 28),
    ),
    "chapterCard": (("title", "章节卡主标题", 24), ("subtitle", "章节卡副标题", 36), ("badge", "章节卡标签", 16)),
    "dataCounter": (("label", "数据卡说明", 24), ("prefix", "数据前缀", 8), ("suffix", "数据后缀", 8)),
    "graphicCard": (("title", "图解卡标题", 28), ("footnote", "图解卡脚注", 40)),
    "popIn": (("text", "弹出字幕", 36),),
    "highlightPill": (("text", "荧光高亮句", 36), ("target_phrase", "高亮词", 16)),
    "typewriter": (("text", "打字机文案", 36),),
    "equation": (("result", "公式结论", 24),),
}

# 与 overlay_bridge 同构的高能关键词抽取规则（Layer 1 纯 stdlib，用于 Gate 2 改字后自动重算高亮防纯白回归）
_HOOK_HIGHLIGHT_PATTERNS: tuple[re.Pattern[str], ...] = (
    # 1) 强否定/结论短语（如 孩子不用读大学了 -> 不用读大学）
    re.compile(r"不(?:用|要|能|再|必|需要)(?:是)?[\u4e00-\u9fff]{1,3}"),
    # 2) 年份+时间节点（如 23年初、2023年初）
    re.compile(r"\d{2,4}年(?:初|底|中|前|后)?"),
    # 3) 数字+单位（如 90%、10倍、3年前）
    re.compile(r"\d+(?:\.\d+)?[%％倍万亿条个次年天小时月]"),
    # 4) 中文数词+核心名词（如 两条预言、三条铁律）
    re.compile(r"[一两二三四五六七八九十百千万][条个项次种件步大][\u4e00-\u9fff]{1,2}"),
    # 5) 英文/AI+中文核心动词/名词（如 AI重构、AI时代）
    re.compile(r"[A-Za-z]{2,8}[\u4e00-\u9fff]{1,2}"),
    # 6) 高能母题词
    re.compile(
        r"护城河|底层逻辑|分水岭|时代课题|认知升级|核心能力|独立审美|创造力|"
        r"破局|真相|颠覆|重构|跃迁|红利|淘汰|孤独|觉醒|破茧|效率翻倍|算力暴跌"
    ),
)


def extract_hook_highlight_term(text: str) -> str:
    """从重点强调句中提取最具冲击力的 2–5 字核心关键词（绝不整句同色）。"""

    raw = re.sub(r"[\r\n\t]+", "", str(text or "")).strip()
    cleaned = raw.strip("，,。！？!?;；：:、\"'“”‘’()（）[]【】")
    if len(cleaned) < 4:
        return ""

    for pat in _HOOK_HIGHLIGHT_PATTERNS:
        m = pat.search(cleaned)
        if m:
            cand = m.group(0).strip()
            while len(cand) > 3 and cand[-1] in frozenset("的了呢吗啊吧呀"):
                cand = cand[:-1]
            vis_units = sum(0.55 if ch.isascii() else 1.0 for ch in cand)
            if 2 <= len(cand) <= 7 and vis_units <= 5.5 and len(cand) < len(cleaned):
                return cand

    subj = re.match(
        r"^([\u4e00-\u9fffA-Za-z0-9]{2,4}?)(?:也是|就是|不是|才是|已经|正在|真的|其实|的|是|也|都|不)",
        cleaned,
    )
    if subj:
        cand = subj.group(1)
        if 2 <= len(cand) <= 4 and len(cand) < len(cleaned):
            return cand

    # 兜底：取结尾非虚词 2–3 字或句首 2 字，确保 >=4 字文案永不落空
    trimmed_tail = cleaned.rstrip("的了呢吗啊吧呀")
    if len(trimmed_tail) >= 4:
        return trimmed_tail[-2:]
    return cleaned[:2]


def ensure_valid_highlights(
    text: str,
    highlights: Sequence[Any] | None = None,
    accent_color: str = "#2EC9F3",
) -> list[dict[str, str]]:
    """校验并自愈双色高亮词：若 highlights 为空或全部旧词已不在当前 text 中，自动提取 2–5 字核心词重新高亮。"""

    raw_text = str(text or "").strip()
    compact_text = re.sub(r"[\r\n]+", "", raw_text)
    if not compact_text:
        return []

    accent = str(accent_color or "#2EC9F3").strip() or "#2EC9F3"
    valid: list[dict[str, str]] = []
    seen: set[str] = set()

    if isinstance(highlights, Sequence) and not isinstance(highlights, (str, bytes)):
        for item in highlights:
            if isinstance(item, Mapping):
                term = str(item.get("text") or "").strip()
                col = str(item.get("color") or accent).strip() or accent
            else:
                term = str(item or "").strip()
                col = accent
            if not term or term in seen:
                continue
            if (term in raw_text or term in compact_text) and len(term) < len(compact_text):
                valid.append({"text": term, "color": col})
                seen.add(term)

    if valid:
        return valid

    auto_kw = extract_hook_highlight_term(compact_text)
    if auto_kw and (auto_kw in raw_text or auto_kw in compact_text) and len(auto_kw) < len(compact_text):
        return [{"text": auto_kw, "color": accent}]
    return []


class CopySheetError(ValueError):
    """Gate 2 文案编订表校验、解析或锁版失败异常。"""

    def __init__(self, message: str, *, errors: Sequence[str] = ()) -> None:
        super().__init__(message)
        self.errors = list(errors) if errors else [message]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def escape_md_cell(value: Any) -> str:
    """将任意单元格文本安全转义为 Markdown 表格单元格（换行→`<br>`，竖线→`&#124;`）。"""

    text = "" if value is None else str(value)
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    escaped = html.escape(normalized, quote=False)
    escaped = escaped.replace("|", "&#124;")
    escaped = escaped.replace("\n", "<br>")
    return escaped


def unescape_md_cell(cell: str) -> str:
    """将 Markdown 表格单元格还原为原始多行文本。"""

    stripped = cell.strip()
    restored = re.sub(r"<br\s*/?>", "\n", stripped, flags=re.IGNORECASE)
    restored = restored.replace(r"\|", "|")
    return html.unescape(restored)


def format_ms_mmss(ms: int) -> str:
    """将毫秒格式化为 `MM:SS`（超过 1 小时自动扩展为 `HH:MM:SS`）。"""

    total_sec = max(0, int(round(ms / 1000.0)))
    hours, rem = divmod(total_sec, 3600)
    minutes, seconds = divmod(rem, 60)
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
    return f"{minutes:02d}:{seconds:02d}"


def parse_time_window_ms(window_text: str) -> tuple[int, int]:
    """解析 `MM:SS-MM:SS` 或 `HH:MM:SS-HH:MM:SS` 为 `(start_ms, end_ms)`。"""

    match = _TIME_WINDOW_RE.match(window_text or "")
    if not match:
        raise ValueError(f"时间窗格式非法: {window_text!r}（应为 MM:SS-MM:SS）")
    sh, sm, ss, eh, em, es = match.groups()
    start_s = int(sh or 0) * 3600 + int(sm) * 60 + int(ss)
    end_s = int(eh or 0) * 3600 + int(em) * 60 + int(es)
    if end_s <= start_s:
        raise ValueError(f"时间窗起止倒挂: {window_text!r}")
    return start_s * 1000, end_s * 1000


def _atomic_copy_file(src: Path, dst: Path) -> Path:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=dst.parent,
            prefix=f".{dst.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            with src.open("rb") as rfp:
                shutil.copyfileobj(rfp, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, dst)
        tmp_path = None
        return dst
    finally:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def _normalize_title_lines(raw_val: Any) -> list[str]:
    """将 `lowerThird.title_lines` 规范化为最多 2 行的非空字符串列表。"""

    if raw_val is None:
        return []
    if isinstance(raw_val, str):
        parts = [ln.strip() for ln in raw_val.splitlines() if ln.strip()]
        return parts[:2]
    if isinstance(raw_val, Sequence) and not isinstance(raw_val, (str, bytes)):
        parts = [str(item).strip() for item in raw_val if str(item or "").strip()]
        return parts[:2]
    return []


def _normalize_highlights_for_hash(raw_hl: Any) -> list[dict[str, str]]:
    """规范化动效 `highlights` 列表供内容哈希与漂移校验使用。"""

    if not isinstance(raw_hl, Sequence) or isinstance(raw_hl, (str, bytes)):
        return []
    out: list[dict[str, str]] = []
    for item in raw_hl:
        if isinstance(item, Mapping):
            term = str(item.get("text") or "").strip()
            col = str(item.get("color") or "").strip().upper()
            if term:
                out.append({"text": term, "color": col})
        else:
            term = str(item or "").strip()
            if term:
                out.append({"text": term, "color": ""})
    return out


def compute_overlay_copy_sha256(overlay_spec: Mapping[str, Any] | None) -> str | None:
    """计算 Track B 动效可见文案的内容哈希（与画幅坐标解耦，专用于 Gate 2 防文案漂移校验）。"""

    if not isinstance(overlay_spec, Mapping):
        return None
    rows: list[dict[str, Any]] = []
    for ev in overlay_spec.get("events") or []:
        if not isinstance(ev, Mapping):
            continue
        eid = str(ev.get("event_id") or "").strip()
        kind = str(ev.get("kind") or "").strip()
        payload = ev.get("payload")
        if not eid or not isinstance(payload, Mapping):
            continue
        fields: dict[str, Any] = {}
        for field_name, _label, _max_chars in _OVERLAY_TEXT_FIELDS.get(kind, ()):
            raw_v = payload.get(field_name)
            if kind == "lowerThird" and field_name == "title_lines":
                norm_lines = _normalize_title_lines(raw_v)
                if norm_lines:
                    fields["title_lines"] = norm_lines
                continue
            if (raw_v is None or not str(raw_v).strip()) and kind == "slam" and field_name == "lead_in_text":
                raw_v = payload.get("lead_text")
            if raw_v is not None and str(raw_v).strip():
                fields[field_name] = str(raw_v).strip()
        if kind == "lowerThird" and (
            fields
            or bool(payload.get("title_lines_locked") or payload.get("lock_title_lines"))
        ):
            fields["title_lines_locked"] = bool(
                payload.get("title_lines_locked") or payload.get("lock_title_lines")
            )
        if kind == "slam":
            raw_lead_alias = payload.get("lead_text")
            if raw_lead_alias is not None and str(raw_lead_alias).strip():
                alias_clean = str(raw_lead_alias).strip()
                if fields.get("lead_in_text") != alias_clean:
                    fields["lead_text"] = alias_clean
        norm_hl = _normalize_highlights_for_hash(payload.get("highlights"))
        if norm_hl:
            fields["highlights"] = norm_hl
        if fields:
            rows.append({"event_id": eid, "kind": kind, "fields": fields})
    if not rows:
        return None
    rows.sort(key=lambda r: (r["event_id"], r["kind"]))
    return canonical_sha256({"overlay_copy": rows})


def compute_base_spec_sha256(
    polish_spec: Mapping[str, Any],
    overlay_spec: Mapping[str, Any] | None = None,
) -> str:
    """计算用于防上游漂移的 `base-sha256` 基准哈希。"""

    payload: dict[str, Any] = {"polish_spec": polish_spec}
    if overlay_spec is not None:
        payload["overlay_events"] = [
            {
                "event_id": ev.get("event_id"),
                "kind": ev.get("kind"),
                "start_ms": ev.get("start_ms"),
                "end_ms": ev.get("end_ms"),
                "payload": ev.get("payload"),
            }
            for ev in overlay_spec.get("events", [])
            if isinstance(ev, Mapping)
        ]
    return canonical_sha256(payload, strip_volatile=True)


def _normalize_clips_bundle(
    polish_spec: Mapping[str, Any],
) -> tuple[bool, list[dict[str, Any]]]:
    """兼容单条 polish_spec 与批量 `{clips: [...]}` 两种结构。"""

    if isinstance(polish_spec.get("clips"), list):
        clips = [dict(c) for c in polish_spec["clips"] if isinstance(c, Mapping)]
        return True, clips
    return False, [dict(polish_spec)]


def _extract_rows_for_clip(
    clip_spec: Mapping[str, Any],
    overlay_spec: Mapping[str, Any] | None = None,
) -> list[tuple[str, str, str]]:
    """从单条切片规格与动效规格提取有序 `(字段键名, 中文用途, 编订值)` 行列表。"""

    rows: list[tuple[str, str, str]] = []

    # 1. 底图主副标题 / 说明 / 角标
    rows.append(("title", "主标题（必填）", str(clip_spec.get("title") or "")))
    rows.append(("subtitle", "副标题", str(clip_spec.get("subtitle") or "")))
    rows.append(("descriptor", "中间说明", str(clip_spec.get("descriptor") or "")))
    footer_raw = clip_spec.get("footer")
    footer_policy = str(clip_spec.get("footer_policy") or "")
    if footer_policy == "explicitly_omitted" or footer_raw is None or str(footer_raw).strip() == "":
        footer_display = EXPLICIT_EMPTY_MARKER if footer_policy == "explicitly_omitted" else str(footer_raw or "")
    else:
        footer_display = str(footer_raw)
    rows.append(("footer", "底部角标（可填 [留空] 省略）", footer_display))

    # 2. 章节标题与起止时间窗
    chapters = clip_spec.get("chapters") or []
    for idx, ch in enumerate(chapters, start=1):
        if not isinstance(ch, Mapping):
            continue
        label = str(ch.get("short_title") or ch.get("label") or ch.get("title") or "")
        start_ms = int(ch.get("start_ms", 0) or 0)
        end_ms = int(ch.get("end_ms", start_ms + 1000) or (start_ms + 1000))
        rows.append((f"chapter.{idx}.label", f"章节 {idx} 标题", label))
        rows.append((f"chapter.{idx}.time", f"章节 {idx} 时间窗 (MM:SS-MM:SS)", f"{format_ms_mmss(start_ms)}-{format_ms_mmss(end_ms)}"))

    # 3. 金句高亮关键词
    raw_kw = clip_spec.get("highlight_keywords")
    if raw_kw is None:
        # 兼容从 quotes[].highlight_keywords 聚合
        kw_list: list[str] = []
        for q in clip_spec.get("quotes") or []:
            if isinstance(q, Mapping):
                for kw in q.get("highlight_keywords") or q.get("keywords") or []:
                    s = str(kw).strip()
                    if s and s not in kw_list:
                        kw_list.append(s)
        kw_text = ", ".join(kw_list)
    elif isinstance(raw_kw, str):
        kw_text = raw_kw
    else:
        kw_text = ", ".join(str(k).strip() for k in raw_kw if str(k).strip())
    rows.append(("highlights.keywords", "金句高亮词（逗号分隔）", kw_text))

    # 4. Track B 动效卡片文案 overlay.<id>.<field>
    effective_overlay = overlay_spec
    if effective_overlay is None and isinstance(clip_spec.get("overlay_spec"), Mapping):
        effective_overlay = clip_spec["overlay_spec"]
    if isinstance(effective_overlay, Mapping):
        for ev in effective_overlay.get("events") or []:
            if not isinstance(ev, Mapping):
                continue
            eid = str(ev.get("event_id") or "").strip()
            kind = str(ev.get("kind") or "").strip()
            payload = ev.get("payload")
            if not eid or not isinstance(payload, Mapping):
                continue
            field_specs = _OVERLAY_TEXT_FIELDS.get(kind, ())
            for field_name, zh_label, max_chars in field_specs:
                raw_val = payload.get(field_name)
                if kind == "lowerThird" and field_name == "badge":
                    # 若已有同值 role_badge，避免在同一名牌里重复输出两个完全相同的角标行
                    rb_val = str(payload.get("role_badge") or "").strip()
                    if rb_val and str(raw_val or "").strip() == rb_val:
                        continue
                if kind == "lowerThird" and field_name == "title_lines":
                    norm_lines = _normalize_title_lines(raw_val)
                    if norm_lines:
                        limit_note = f"（≤{max_chars}字）" if max_chars else ""
                        rows.append(
                            (
                                f"overlay.{eid}.{field_name}",
                                f"动效 {kind} · {zh_label}{limit_note}",
                                "\n".join(norm_lines),
                            )
                        )
                    continue
                if (raw_val is None or not str(raw_val).strip()) and kind == "slam" and field_name == "lead_in_text":
                    raw_val = payload.get("lead_text")
                if raw_val is not None and str(raw_val).strip():
                    limit_note = f"（≤{max_chars}字）" if max_chars else ""
                    rows.append(
                        (
                            f"overlay.{eid}.{field_name}",
                            f"动效 {kind} · {zh_label}{limit_note}",
                            str(raw_val),
                        )
                    )

    # 5. 封面文案（含风格模板、主副标题与左上角场景标题）
    cover = clip_spec.get("cover") if isinstance(clip_spec.get("cover"), Mapping) else {}
    cover_template = str(cover.get("template") or "scene-dual-blue")
    cover_headline = str(cover.get("headline") or clip_spec.get("title") or "")
    cover_subhead = str(
        (cover.get("subhead") or "")
        if "subhead" in cover
        else (clip_spec.get("subtitle") or "")
    )
    cover_scene_title = str(
        (cover.get("scene_title") or "")
        if "scene_title" in cover
        else (cover.get("badge") or "")
    )
    cover_badge = str(cover.get("badge") or "")
    rows.append(("cover.template", "封面风格模板（scene-dual-blue 默认 / poster-cutout-blue 抠图海报）", cover_template))
    rows.append(("cover.headline", "封面主标题第 1 行（必填，强调色钩子）", cover_headline))
    rows.append(("cover.subhead", "封面主标题第 2 行（主色结论，可填 [留空] 省略）", cover_subhead))
    rows.append(("cover.scene_title", "封面场景标题（左上角背景/活动，支持多行换行，可填 [留空] 省略）", cover_scene_title))
    rows.append(("cover.badge", "封面角标（旧版兼容，留空自动沿用场景标题）", cover_badge))

    # 6. 强调色、选色依据与各层字号
    palette = clip_spec.get("palette") if isinstance(clip_spec.get("palette"), Mapping) else {}
    accent_color = str(palette.get("accent_color") or palette.get("accent") or "#E5A84B")
    palette_reason = str(palette.get("reason") or "品牌默认/自动取色")
    rows.append(("palette.accent_color", "强调色 (#RRGGBB)", accent_color))
    rows.append(("palette.reason", "选色依据", palette_reason))

    font_sizes = clip_spec.get("font_sizes") if isinstance(clip_spec.get("font_sizes"), Mapping) else {}
    if not font_sizes:
        font_sizes = {"title": 62, "subtitle": 54, "caption": 54}
    for fname, fval in font_sizes.items():
        rows.append((f"font_sizes.{fname}", f"字号 · {fname} (12..120)", str(fval)))

    return rows


def generate_copy_sheet_markdown(
    polish_spec: Mapping[str, Any],
    *,
    overlay_spec: Mapping[str, Any] | None = None,
    srt_rel_path: str | None = None,
    status: str = COPY_STATUS_PENDING,
    subtitle_polish_diff_md: str | None = None,
    subtitle_polished_sha256: str | None = None,
    subtitle_polish_diff_sha256: str | None = None,
) -> str:
    """生成 Gate 2 `画面文字编订.md`（纯文本 Markdown，支持单切片或批量多切片，并附带字幕精校与动效文案校验头）。"""

    base_sha = compute_base_spec_sha256(polish_spec, overlay_spec=overlay_spec)
    ov_copy_sha = compute_overlay_copy_sha256(overlay_spec)
    _, clips = _normalize_clips_bundle(polish_spec)

    lines: list[str] = [
        "# 画面文字编订",
        "",
        "这是正式渲染前的文案锁版单。请直接修改最后一列「编订内容」；逐字口述字幕请点击下方 SRT 链接校对。",
        "确认无误后，将下方 `copy-status` 改为 `user-confirmed`，再执行 `pe polish copy apply`。",
        "**沉默不是同意**：未确认前 `pe polish render` 默认拒绝正式出片。严禁删除表格行（可选字段留空或填 `[留空]`）。",
        "",
        f"<!-- base-sha256: {base_sha} -->",
        f"<!-- copy-status: {status} -->",
    ]
    if isinstance(subtitle_polished_sha256, str) and subtitle_polished_sha256.strip():
        lines.append(f"<!-- subtitle-polished-sha256: {subtitle_polished_sha256.strip()} -->")
    if isinstance(subtitle_polish_diff_sha256, str) and subtitle_polish_diff_sha256.strip():
        lines.append(f"<!-- subtitle-polish-diff-sha256: {subtitle_polish_diff_sha256.strip()} -->")
    if isinstance(ov_copy_sha, str) and ov_copy_sha.strip():
        lines.append(f"<!-- overlay-copy-sha256: {ov_copy_sha.strip()} -->")
    lines.append("")

    for idx, clip in enumerate(clips, start=1):
        clip_id = str(clip.get("clip_id") or clip.get("cut_name") or f"clip_{idx:02d}")
        lines.append(f"## {clip_id}")
        lines.append("")
        clip_srt = clip.get("srt_rel_path") or srt_rel_path
        if clip_srt:
            lines.append(f"- 口述字幕 SRT：`{clip_srt}`")
            lines.append("")

        lines.append("| 字段键名 | 用途说明 | 编订内容 |")
        lines.append("|---|---|---|")
        clip_overlay = overlay_spec if len(clips) == 1 else clip.get("overlay_spec")
        for key, label, val in _extract_rows_for_clip(clip, overlay_spec=clip_overlay):
            lines.append(f"| `{key}` | {escape_md_cell(label)} | {escape_md_cell(val)} |")
        lines.append("")

    if isinstance(subtitle_polish_diff_md, str) and subtitle_polish_diff_md.strip():
        lines.append(_SUBTITLE_DIFF_START_MARKER)
        lines.append(subtitle_polish_diff_md.strip())
        lines.append(_SUBTITLE_DIFF_END_MARKER)
        lines.append("")

    return "\n".join(lines)


def export_copy_sheet(
    polish_spec: Mapping[str, Any],
    out_path: str | Path,
    *,
    overlay_spec: Mapping[str, Any] | None = None,
    srt_rel_path: str | None = None,
    subtitle_polish_diff_md: str | None = None,
    subtitle_polished_srt_path: str | Path | None = None,
    subtitle_polished_sha256: str | None = None,
    subtitle_polish_diff_path: str | Path | None = None,
    subtitle_polish_diff_sha256: str | None = None,
    discover_overlay: bool = True,
) -> dict[str, Any]:
    """生成并落盘 `画面文字编订.md`，返回路径、基准哈希与精校字幕/diff/动效文案哈希。"""

    target = Path(out_path)
    warnings: list[str] = []
    inline_overlay = polish_spec.get("overlay_spec")
    if (
        discover_overlay
        and not isinstance(polish_spec.get("clips"), list)
        and not (isinstance(inline_overlay, Mapping) and inline_overlay.get("events"))
        and not (overlay_spec and overlay_spec.get("events"))
    ):
        sibling_spec = target.resolve().with_name("polish_spec.json")
        if sibling_spec.is_file() and read_json(sibling_spec) == polish_spec:
            from .orchestrator import PolishOrchestrator

            draft_overlay, warnings = PolishOrchestrator()._prepare_export_overlay(
                sibling_spec.parent,
                polish_spec,
                subtitle_polish_enabled=bool(subtitle_polish_diff_md),
            )
            if draft_overlay is not None:
                overlay_spec = draft_overlay

    resolved_psrt_sha = subtitle_polished_sha256
    if not resolved_psrt_sha and subtitle_polished_srt_path is not None:
        p_srt = Path(subtitle_polished_srt_path)
        if p_srt.is_file():
            resolved_psrt_sha = file_sha256(p_srt)
    if not resolved_psrt_sha and isinstance(subtitle_polish_diff_md, str) and subtitle_polish_diff_md.strip():
        sibling_psrt = Path(out_path).with_name("subtitle_polished.srt")
        if sibling_psrt.is_file():
            resolved_psrt_sha = file_sha256(sibling_psrt)

    resolved_pdiff_sha = subtitle_polish_diff_sha256
    if not resolved_pdiff_sha and subtitle_polish_diff_path is not None:
        p_diff = Path(subtitle_polish_diff_path)
        if p_diff.is_file():
            resolved_pdiff_sha = file_sha256(p_diff)
    if not resolved_pdiff_sha and (
        (isinstance(subtitle_polish_diff_md, str) and subtitle_polish_diff_md.strip())
        or bool(resolved_psrt_sha)
    ):
        sibling_diff = Path(out_path).with_name("subtitle_polish_diff.json")
        if sibling_diff.is_file():
            resolved_pdiff_sha = file_sha256(sibling_diff)

    md_text = generate_copy_sheet_markdown(
        polish_spec,
        overlay_spec=overlay_spec,
        srt_rel_path=srt_rel_path,
        status=COPY_STATUS_PENDING,
        subtitle_polish_diff_md=subtitle_polish_diff_md,
        subtitle_polished_sha256=resolved_psrt_sha,
        subtitle_polish_diff_sha256=resolved_pdiff_sha,
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(md_text, encoding="utf-8")
    return {
        "path": str(target),
        "base_sha256": compute_base_spec_sha256(polish_spec, overlay_spec=overlay_spec),
        "copy_sheet_sha256": file_sha256(target),
        "subtitle_polished_sha256": resolved_psrt_sha,
        "subtitle_polish_diff_sha256": resolved_pdiff_sha,
        "overlay_copy_sha256": compute_overlay_copy_sha256(overlay_spec),
        "status": COPY_STATUS_PENDING,
        "warnings": warnings,
    }


def _split_md_table_row(line: str) -> list[str]:
    """按未转义的 `|` 切分 Markdown 表格行（保护 `\\|` 与 `&#124;`）。"""

    trimmed = line.strip()
    if trimmed.startswith("|"):
        trimmed = trimmed[1:]
    if trimmed.endswith("|") and not trimmed.endswith(r"\|"):
        trimmed = trimmed[:-1]

    cells: list[str] = []
    buf: list[str] = []
    escaped = False
    for ch in trimmed:
        if escaped:
            buf.append("\\" + ch if ch != "|" else r"\|")
            escaped = False
            continue
        if ch == "\\":
            escaped = True
            continue
        if ch == "|":
            cells.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    if escaped:
        buf.append("\\")
    cells.append("".join(buf))
    return cells


def parse_copy_sheet(markdown_text: str) -> dict[str, Any]:
    """解析 `画面文字编订.md`，提取 `base_sha256`、`copy_status` 与各切片键值表。"""

    sha_match = _BASE_SHA_RE.search(markdown_text)
    status_match = _STATUS_RE.search(markdown_text)
    psrt_sha_match = _SUBTITLE_POLISHED_SHA_RE.search(markdown_text)
    pdiff_sha_match = _SUBTITLE_POLISH_DIFF_SHA_RE.search(markdown_text)
    ov_copy_sha_match = _OVERLAY_COPY_SHA_RE.search(markdown_text)
    base_sha = sha_match.group(1).lower() if sha_match else None
    copy_status = status_match.group(1).strip() if status_match else None
    subtitle_polished_sha = psrt_sha_match.group(1).lower() if psrt_sha_match else None
    subtitle_polish_diff_sha = pdiff_sha_match.group(1).lower() if pdiff_sha_match else None
    overlay_copy_sha = ov_copy_sha_match.group(1).lower() if ov_copy_sha_match else None

    clips: dict[str, dict[str, str]] = {}
    current_clip: str | None = None
    in_table = False
    in_ignored_section = False

    for raw_line in markdown_text.splitlines():
        line = raw_line.strip()
        if line == _SUBTITLE_DIFF_START_MARKER:
            in_ignored_section = True
            in_table = False
            continue
        if line == _SUBTITLE_DIFF_END_MARKER:
            in_ignored_section = False
            in_table = False
            continue
        if line.startswith("## "):
            heading = line[3:].strip()
            if heading.startswith(_SUBTITLE_DIFF_HEADING_PREFIX):
                in_ignored_section = True
                in_table = False
                continue
            in_ignored_section = False
            current_clip = heading
            if current_clip not in clips:
                clips[current_clip] = {}
            in_table = False
            continue
        if in_ignored_section:
            continue

        if not line.startswith("|"):
            in_table = False
            continue

        cells = _split_md_table_row(line)
        if len(cells) < 3:
            continue

        c0 = cells[0].strip()
        # 跳过表头与分隔线
        if c0 in {"字段键名", "key", "field"} or set(c0) <= {"-", ":"}:
            in_table = True
            continue
        if not in_table and all(set(c.strip()) <= {"-", ":"} for c in cells[:3]):
            in_table = True
            continue

        key = c0.strip("`").strip()
        if not key:
            continue
        if current_clip is None:
            current_clip = "default"
            clips.setdefault(current_clip, {})
        value = unescape_md_cell(cells[2])
        clips[current_clip][key] = value

    return {
        "base_sha256": base_sha,
        "copy_status": copy_status,
        "subtitle_polished_sha256": subtitle_polished_sha,
        "subtitle_polish_diff_sha256": subtitle_polish_diff_sha,
        "overlay_copy_sha256": overlay_copy_sha,
        "clips": clips,
        "sheet_sha256": hashlib.sha256(markdown_text.encode("utf-8")).hexdigest(),
    }


def audit_copy_against_brand_policy(
    texts: Mapping[str, str],
    brand_profile: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """按 `brand_profile.copy_policy` 执行受众可见性防火墙与禁用词检查。"""

    policy = (
        brand_profile.get("copy_policy", {})
        if isinstance(brand_profile, Mapping) and isinstance(brand_profile.get("copy_policy"), Mapping)
        else {}
    )
    enforce_firewall = bool(policy.get("enforce_visibility_firewall", True))
    enforce_cold = bool(policy.get("enforce_cold_reader_check", True))

    jargon_list = [str(w).strip() for w in policy.get("internal_jargon_blocklist", []) if str(w).strip()]
    forbidden_list = [str(w).strip() for w in policy.get("forbidden_phrases", []) if str(w).strip()]

    firewall_hits: list[str] = []
    forbidden_hits: list[str] = []

    for field_key, val in texts.items():
        if not val or field_key in {"palette.accent_color", "palette.reason"} or field_key.startswith("font_sizes."):
            continue
        if field_key.endswith(".time"):
            continue
        if enforce_firewall:
            for jargon in jargon_list:
                if jargon.lower() in val.lower():
                    firewall_hits.append(f"{field_key}: 包含内部制作链术语 {jargon!r}")
        if enforce_cold:
            for bad in forbidden_list:
                if bad.lower() in val.lower():
                    forbidden_hits.append(f"{field_key}: 命中品牌禁用词 {bad!r}")

    return {
        "visibility_firewall_pass": len(firewall_hits) == 0,
        "cold_reader_pass": len(forbidden_hits) == 0,
        "warnings": firewall_hits + forbidden_hits,
    }


def _apply_clip_edits(
    clip_spec: Mapping[str, Any],
    edited_fields: Mapping[str, str],
    *,
    expected_keys: Sequence[str],
    overlay_spec: Mapping[str, Any] | None = None,
    clip_label: str = "default",
) -> tuple[dict[str, Any], dict[str, Any] | None, list[str]]:
    """校验并回填单条切片的编订字段，返回 `(compiled_clip, updated_overlay, errors)`。"""

    errors: list[str] = []
    compiled = copy.deepcopy(dict(clip_spec))
    updated_overlay = copy.deepcopy(dict(overlay_spec)) if isinstance(overlay_spec, Mapping) else None

    # 1. 严禁删行导致字段静默丢失
    missing_keys = [k for k in expected_keys if k not in edited_fields]
    if missing_keys:
        errors.append(f"[{clip_label}] 禁止删除表格行，缺失字段: {', '.join(missing_keys)}")
        return compiled, updated_overlay, errors

    # 2. 标题与角标校验
    title = edited_fields.get("title", "").strip()
    if not title:
        errors.append(f"[{clip_label}] title: 主标题不能为空")
    cover_headline = edited_fields.get("cover.headline", "").strip()
    for field, value in (("title", title), ("cover.headline", cover_headline)):
        filename = CAMERA_FILENAME_RE.search(value)
        if filename:
            errors.append(f"[{clip_label}] {field}: 含原始相机文件名 {filename.group()!r}，请改成观众可读的标题")
    compiled["title"] = title
    compiled["subtitle"] = edited_fields.get("subtitle", "").strip()
    compiled["descriptor"] = edited_fields.get("descriptor", "").strip()

    footer_val = edited_fields.get("footer", "").strip()
    if footer_val == EXPLICIT_EMPTY_MARKER:
        compiled["footer"] = ""
        compiled["footer_policy"] = "explicitly_omitted"
    else:
        compiled["footer"] = footer_val
        compiled["footer_policy"] = "explicit" if footer_val else "empty"

    # 3. 章节标题与单调递增时间窗
    chapter_indices: set[int] = set()
    for key in edited_fields:
        m = _CHAPTER_KEY_RE.match(key)
        if m:
            chapter_indices.add(int(m.group(1)))

    if chapter_indices:
        orig_chapters = list(compiled.get("chapters") or [])
        new_chapters: list[dict[str, Any]] = []
        prev_end = -1
        for idx in sorted(chapter_indices):
            ch_label = edited_fields.get(f"chapter.{idx}.label", "").strip()
            ch_time = edited_fields.get(f"chapter.{idx}.time", "").strip()
            if not ch_label:
                errors.append(f"[{clip_label}] chapter.{idx}.label: 章节标题不能为空")
            base_ch = dict(orig_chapters[idx - 1]) if idx - 1 < len(orig_chapters) and isinstance(orig_chapters[idx - 1], Mapping) else {}
            s_ms, e_ms = 0, 0
            try:
                original_start, original_end = base_ch.get("start_ms"), base_ch.get("end_ms")
                if (
                    type(original_start) is int
                    and type(original_end) is int
                    and 0 <= original_start < original_end
                    and ch_time == f"{format_ms_mmss(original_start)}-{format_ms_mmss(original_end)}"
                ):
                    s_ms, e_ms = original_start, original_end
                else:
                    s_ms, e_ms = parse_time_window_ms(ch_time)
                if prev_end >= 0 and s_ms < prev_end:
                    errors.append(
                        f"[{clip_label}] chapter.{idx}.time: 时间窗不单调（起点 {s_ms}ms 小于上一章终点 {prev_end}ms）"
                    )
                prev_end = e_ms
            except ValueError as exc:
                errors.append(f"[{clip_label}] chapter.{idx}.time: {exc}")

            base_ch["index"] = idx
            base_ch["chapter_id"] = str(base_ch.get("chapter_id") or f"ch_{idx:02d}")
            base_ch["label"] = ch_label
            base_ch["short_title"] = ch_label
            base_ch["title"] = base_ch.get("title") or ch_label
            base_ch["start_ms"] = s_ms
            base_ch["end_ms"] = e_ms
            new_chapters.append(base_ch)
        compiled["chapters"] = new_chapters

    # 4. 金句高亮词
    raw_kw = edited_fields.get("highlights.keywords", "")
    # 同时兼容中文逗号、顿号与英文逗号
    split_kw = [tok.strip() for tok in re.split(r"[,，、;；]+", raw_kw) if tok.strip()]
    compiled["highlight_keywords"] = split_kw

    # 5. Track B 动效文案 overlay.<id>.<field>
    orig_overlay_events = (
        copy.deepcopy(updated_overlay.get("events"))
        if isinstance(updated_overlay, Mapping)
        else None
    )
    orig_overlay_copy_sha = compute_overlay_copy_sha256(updated_overlay)
    overlay_events_by_id: dict[str, dict[str, Any]] = {}
    if updated_overlay is not None and isinstance(updated_overlay.get("events"), list):
        for ev in updated_overlay["events"]:
            if isinstance(ev, dict) and ev.get("event_id"):
                overlay_events_by_id[str(ev["event_id"])] = ev

    edits_by_event: dict[str, dict[str, str]] = {}
    for key, val in edited_fields.items():
        m = _OVERLAY_KEY_RE.match(key)
        if not m:
            continue
        eid, field_name = m.group(1), m.group(2)
        cleaned = val.strip()
        if not cleaned:
            errors.append(f"[{clip_label}] {key}: 动效文案不能为空")
            continue
        edits_by_event.setdefault(eid, {})[field_name] = cleaned

    for eid, ev_edits in edits_by_event.items():
        ev = overlay_events_by_id.get(eid)
        if ev is None:
            continue
        kind = str(ev.get("kind") or "")
        payload = ev.setdefault("payload", {})

        # 检查单行字数上限（如 slam <= 8 字）
        for field_name, cleaned in ev_edits.items():
            for fname, _zhl, max_chars in _OVERLAY_TEXT_FIELDS.get(kind, ()):
                if fname == field_name and max_chars is not None:
                    max_line_len = max((len(part.strip()) for part in cleaned.splitlines()), default=0)
                    if max_line_len > max_chars:
                        errors.append(
                            f"[{clip_label}] overlay.{eid}.{field_name}: {kind}.{field_name} 单行长度 {max_line_len} 超过上限 {max_chars} 字"
                        )

        if kind == "lowerThird":
            orig_title = str(payload.get("title") or "").strip()
            orig_org = str(payload.get("org") or "").strip()
            orig_title_lines = _normalize_title_lines(payload.get("title_lines"))
            orig_role_badge = str(payload.get("role_badge") or "").strip()
            orig_badge = str(payload.get("badge") or "").strip()

            for field_name, cleaned in ev_edits.items():
                if field_name == "title_lines":
                    continue
                payload[field_name] = cleaned

            # 同步 role_badge / badge 别名，避免残留旧角标覆盖 Gate 2 修改
            role_badge_changed = "role_badge" in ev_edits and ev_edits["role_badge"] != orig_role_badge
            badge_changed = "badge" in ev_edits and ev_edits["badge"] != orig_badge
            if role_badge_changed and not badge_changed and "badge" in payload:
                payload["badge"] = ev_edits["role_badge"]
            elif badge_changed and not role_badge_changed and "role_badge" in payload:
                payload["role_badge"] = ev_edits["badge"]

            # 冻结跨模块共享契约：改 title/org 时同步重建 title_lines；若用户显式改了 title_lines 则以显式为准并反填
            explicit_lines = _normalize_title_lines(ev_edits["title_lines"]) if "title_lines" in ev_edits else None
            title_lines_changed = explicit_lines is not None and explicit_lines != orig_title_lines
            title_changed = "title" in ev_edits and ev_edits["title"] != orig_title
            org_changed = "org" in ev_edits and ev_edits["org"] != orig_org

            if title_lines_changed and explicit_lines is not None:
                payload["title_lines"] = list(explicit_lines)
                payload["title_lines_locked"] = True
                payload["title"] = explicit_lines[0] if len(explicit_lines) >= 1 else ""
                if len(explicit_lines) >= 2:
                    payload["org"] = explicit_lines[1]
                elif "org" in payload and not org_changed:
                    payload["org"] = ""
            elif title_changed or org_changed:
                new_title = str(payload.get("title") or "").strip()
                new_org = str(payload.get("org") or "").strip()
                payload["title_lines"] = [s for s in (new_title, new_org) if s][:2]
                payload.pop("title_lines_locked", None)
                payload.pop("lock_title_lines", None)
            elif explicit_lines is not None:
                payload["title_lines"] = list(explicit_lines)
        else:
            for field_name, cleaned in ev_edits.items():
                payload[field_name] = cleaned
                if kind == "slam" and field_name in ("lead_in_text", "lead_text"):
                    payload["lead_in_text"] = cleaned
                    payload["lead_text"] = cleaned
                elif kind == "popIn" and field_name == "text":
                    # Gate 2 改字后自动重算并校验 highlights，杜绝残留旧词导致整句纯白无撞色
                    is_emphasis_pop = (
                        payload.get("role") == "opening_hook"
                        or payload.get("craft_style") in {"editorial_hook", "liuqin_hook_burst"}
                        or payload.get("emphasis_preset") == "liuqin-hook-burst"
                        or "highlights" in payload
                    )
                    if is_emphasis_pop:
                        ev_style = ev.get("style") if isinstance(ev.get("style"), Mapping) else {}
                        accent_col = str(
                            payload.get("accent_color")
                            or ev_style.get("accent_color")
                            or "#2EC9F3"
                        )
                        payload["highlights"] = ensure_valid_highlights(
                            cleaned,
                            payload.get("highlights"),
                            accent_color=accent_col,
                        )

    # A6 闭环：改写任何 overlay 文案、高亮、引导句或名牌字段后，必须清除旧 render_windows 缓存路径，杜绝「锁 B 渲 A」
    if updated_overlay is not None:
        overlay_mutated = (
            updated_overlay.get("events") != orig_overlay_events
            or compute_overlay_copy_sha256(updated_overlay) != orig_overlay_copy_sha
        )
        if overlay_mutated:
            updated_overlay.pop("render_windows", None)

    # 6. 封面文案
    cover = dict(compiled.get("cover") or {}) if isinstance(compiled.get("cover"), Mapping) else {}
    if not cover_headline:
        errors.append(f"[{clip_label}] cover.headline: 封面主标题不能为空")
    if "cover.template" in edited_fields:
        tpl_val = edited_fields.get("cover.template", "").strip().lower()
        if tpl_val:
            cover["template"] = tpl_val
    cover["headline"] = cover_headline
    raw_subhead = edited_fields.get("cover.subhead", "").strip()
    cover["subhead"] = "" if raw_subhead == EXPLICIT_EMPTY_MARKER else raw_subhead
    if "cover.scene_title" in edited_fields:
        raw_scene = edited_fields.get("cover.scene_title", "").strip()
        cover["scene_title"] = (
            ""
            if raw_scene == EXPLICIT_EMPTY_MARKER
            else raw_scene.replace("<br/>", "\n").replace("<br />", "\n").replace("<br>", "\n")
        )
    raw_badge = edited_fields.get("cover.badge", "").strip()
    cover["badge"] = "" if raw_badge == EXPLICIT_EMPTY_MARKER else raw_badge
    compiled["cover"] = cover

    # 7. 强调色、选色依据与各层字号
    palette = dict(compiled.get("palette") or {}) if isinstance(compiled.get("palette"), Mapping) else {}
    accent = edited_fields.get("palette.accent_color", "").strip()
    if not _HEX_COLOR_RE.match(accent):
        errors.append(f"[{clip_label}] palette.accent_color: 颜色 {accent!r} 必须严格匹配 #RRGGBB")
    else:
        palette["accent_color"] = accent.upper()
        palette["accent"] = accent.upper()
    palette["reason"] = edited_fields.get("palette.reason", "").strip()
    compiled["palette"] = palette

    font_sizes = dict(compiled.get("font_sizes") or {}) if isinstance(compiled.get("font_sizes"), Mapping) else {}
    for key, val in edited_fields.items():
        m = _FONT_SIZE_KEY_RE.match(key)
        if not m:
            continue
        fname = m.group(1)
        try:
            ival = int(val.strip())
        except ValueError:
            errors.append(f"[{clip_label}] {key}: 字号必须为整数，当前为 {val!r}")
            continue
        if not (12 <= ival <= 120):
            errors.append(f"[{clip_label}] {key}: 字号 {ival} 超出合法区间 [12, 120]")
            continue
        font_sizes[fname] = ival
    compiled["font_sizes"] = font_sizes

    return compiled, updated_overlay, errors


def apply_copy_sheet(
    polish_spec_path: str | Path,
    sheet_path: str | Path,
    *,
    approval: str,
    accept_default: bool = False,
    overlay_spec_path: str | Path | None = None,
    srt_path: str | Path | None = None,
    polished_srt_path: str | Path | None = None,
    polish_diff_path: str | Path | None = None,
    brand_profile: Mapping[str, Any] | None = None,
    compiled_out_path: str | Path | None = None,
) -> dict[str, Any]:
    """执行 Gate 2 锁版回写：校验哈希与确认门禁、冻结精校字幕与动效文案快照、绝不覆写草稿。"""

    approval_clean = (approval or "").strip()
    if not approval_clean:
        raise CopySheetError("缺少用户确认依据（--approval 不能为空；沉默不是同意）")

    spec_file = Path(polish_spec_path)
    sheet_file = Path(sheet_path)
    if not spec_file.is_file():
        raise CopySheetError(f"未找到原始 polish_spec.json: {spec_file}")
    if not sheet_file.is_file():
        raise CopySheetError(f"未找到文案编订表: {sheet_file}")

    raw_spec = read_json(spec_file)
    if not isinstance(raw_spec, Mapping):
        raise CopySheetError("polish_spec.json 根节点必须为 JSON 对象")

    sheet_text = sheet_file.read_text(encoding="utf-8")
    parsed = parse_copy_sheet(sheet_text)

    overlay_file = Path(overlay_spec_path) if overlay_spec_path is not None else None
    raw_overlay: dict[str, Any] | None = None
    if overlay_file is not None and overlay_file.is_file():
        loaded_ov = read_json(overlay_file)
        if isinstance(loaded_ov, dict):
            raw_overlay = loaded_ov
    elif overlay_file is None:
        # 与默认包装入口使用同一旁路文件优先级。
        sibling_ov = spec_file.with_name("overlay_spec.json")
        if not sibling_ov.is_file() and spec_file.parent.name == "polish":
            sibling_ov = spec_file.parent.parent / "overlay_spec.json"
        if sibling_ov.is_file():
            try:
                cand_ov = read_json(sibling_ov)
            except (OSError, ValueError):
                cand_ov = None
            if isinstance(cand_ov, dict):
                sheet_has_overlay_rows = any(
                    k.startswith("overlay.")
                    for fields in parsed["clips"].values()
                    for k in fields
                )
                matches_with_ov = (
                    parsed["base_sha256"] is not None
                    and compute_base_spec_sha256(raw_spec, overlay_spec=cand_ov) == parsed["base_sha256"]
                )
                if sheet_has_overlay_rows or matches_with_ov:
                    overlay_file = sibling_ov
                    raw_overlay = cand_ov

    # 1. 校验 base-sha256 防止上游变更后错套旧表
    expected_base_sha = compute_base_spec_sha256(raw_spec, overlay_spec=raw_overlay)
    if not parsed["base_sha256"]:
        raise CopySheetError("文案编订表缺少 <!-- base-sha256: ... --> 校验头")
    if parsed["base_sha256"] != expected_base_sha:
        raise CopySheetError(
            f"base-sha256 漂移拦截：编订表基于 {parsed['base_sha256'][:12]}，当前 polish_spec 为 {expected_base_sha[:12]}，请重新导出编订表"
        )

    # 1b. 校验精校字幕哈希（若编订表记录了 subtitle-polished-sha256 则拦截导出后的漂移）
    cand_psrt = (
        Path(polished_srt_path)
        if polished_srt_path is not None
        else spec_file.with_name("subtitle_polished.srt")
    )
    if not cand_psrt.is_file():
        cand_psrt = None
    cand_pdiff = (
        Path(polish_diff_path)
        if polish_diff_path is not None
        else spec_file.with_name("subtitle_polish_diff.json")
    )
    if not cand_pdiff.is_file():
        cand_pdiff = None

    if parsed.get("subtitle_polished_sha256"):
        if cand_psrt is None:
            raise CopySheetError(
                "精校字幕漂移拦截：编订表包含 subtitle-polished-sha256 但同目录缺少 subtitle_polished.srt，请重新导出编订表"
            )
        actual_psrt_sha = file_sha256(cand_psrt)
        if actual_psrt_sha != parsed["subtitle_polished_sha256"]:
            raise CopySheetError(
                f"精校字幕漂移拦截：编订表基于 {parsed['subtitle_polished_sha256'][:12]}，"
                f"当前 subtitle_polished.srt 为 {actual_psrt_sha[:12]}，请重新导出编订表"
            )

    if parsed.get("subtitle_polish_diff_sha256"):
        if cand_pdiff is None:
            raise CopySheetError(
                "精校字幕 diff 漂移拦截：编订表包含 subtitle-polish-diff-sha256 但同目录缺少 subtitle_polish_diff.json，请重新导出编订表"
            )
        actual_pdiff_sha = file_sha256(cand_pdiff)
        if actual_pdiff_sha != parsed["subtitle_polish_diff_sha256"]:
            raise CopySheetError(
                f"精校字幕 diff 漂移拦截：编订表基于 {parsed['subtitle_polish_diff_sha256'][:12]}，"
                f"当前 subtitle_polish_diff.json 为 {actual_pdiff_sha[:12]}，请重新导出编订表"
            )

    # 2. 校验 copy-status 门禁（沉默不是同意）
    status = parsed["copy_status"]
    if not accept_default and status != COPY_STATUS_CONFIRMED:
        raise CopySheetError(
            f"文案尚未锁版：当前 copy-status={status!r}，请审阅后改为 {COPY_STATUS_CONFIRMED!r}（或显式传入 accept_default=True 且提供 --approval）"
        )

    is_batch, base_clips = _normalize_clips_bundle(raw_spec)
    all_errors: list[str] = []
    compiled_clips: list[dict[str, Any]] = []
    final_overlay = raw_overlay
    all_audit_texts: dict[str, str] = {}

    for idx, clip in enumerate(base_clips, start=1):
        clip_id = str(clip.get("clip_id") or clip.get("cut_name") or f"clip_{idx:02d}")
        edited_fields = parsed["clips"].get(clip_id)
        if edited_fields is None and len(base_clips) == 1 and len(parsed["clips"]) == 1:
            edited_fields = next(iter(parsed["clips"].values()))
        if edited_fields is None:
            all_errors.append(f"文案编订表缺少切片区块 '## {clip_id}'")
            continue

        clip_overlay = raw_overlay if not is_batch else clip.get("overlay_spec")
        expected_rows = _extract_rows_for_clip(clip, overlay_spec=clip_overlay)
        expected_keys = [k for k, _, _ in expected_rows]

        compiled_clip, updated_clip_ov, clip_errors = _apply_clip_edits(
            clip,
            edited_fields,
            expected_keys=expected_keys,
            overlay_spec=clip_overlay,
            clip_label=clip_id,
        )
        all_errors.extend(clip_errors)
        if is_batch and updated_clip_ov is not None:
            compiled_clip["overlay_spec"] = updated_clip_ov
        elif not is_batch and updated_clip_ov is not None:
            final_overlay = updated_clip_ov

        compiled_clips.append(compiled_clip)
        for k, v in edited_fields.items():
            all_audit_texts[f"{clip_id}.{k}"] = v

    if all_errors:
        raise CopySheetError("文案编订表校验失败:\n- " + "\n- ".join(all_errors), errors=all_errors)

    audit = audit_copy_against_brand_policy(all_audit_texts, brand_profile=brand_profile)
    confirmed_at = _utc_now_iso()
    sheet_sha = file_sha256(sheet_file)
    srt_sha = file_sha256(srt_path) if srt_path is not None and Path(srt_path).is_file() else None

    if is_batch:
        compiled_payload: dict[str, Any] = copy.deepcopy(dict(raw_spec))
        compiled_payload["clips"] = compiled_clips
    else:
        compiled_payload = compiled_clips[0]

    # 严禁覆盖原始 polish_spec.json：输出到 polish_spec.compiled.json
    dest_compiled = (
        Path(compiled_out_path)
        if compiled_out_path is not None
        else spec_file.with_name("polish_spec.compiled.json")
    )
    if dest_compiled.resolve() == spec_file.resolve():
        raise CopySheetError("禁止覆盖原始草稿 polish_spec.json，请输出至独立编译文件 polish_spec.compiled.json")

    # 冻结 Gate 2 锁版快照：精校字幕 + 自动/手工动效规格副本（防止渲染阶段文案漂移）
    locked_srt_dst = dest_compiled.with_name("subtitle_polished.locked.srt")
    locked_diff_dst = dest_compiled.with_name("subtitle_polish_diff.locked.json")
    locked_ov_dst = dest_compiled.with_name("overlay_spec.locked.json")

    locked_psrt_sha: str | None = None
    locked_psrt_rel: str | None = None
    if cand_psrt is not None and cand_psrt.is_file():
        _atomic_copy_file(cand_psrt, locked_srt_dst)
        locked_psrt_sha = file_sha256(locked_srt_dst)
        locked_psrt_rel = locked_srt_dst.name
    elif locked_srt_dst.exists():
        locked_srt_dst.unlink(missing_ok=True)

    locked_pdiff_rel: str | None = None
    locked_pdiff_sha: str | None = None
    if cand_pdiff is not None and cand_pdiff.is_file():
        _atomic_copy_file(cand_pdiff, locked_diff_dst)
        locked_pdiff_rel = locked_diff_dst.name
        locked_pdiff_sha = file_sha256(locked_diff_dst)
    elif locked_diff_dst.exists():
        locked_diff_dst.unlink(missing_ok=True)

    locked_ov_rel: str | None = None
    locked_ov_sha: str | None = None
    locked_ov_copy_sha: str | None = None
    if final_overlay is not None:
        atomic_write_json(locked_ov_dst, final_overlay)
        locked_ov_rel = locked_ov_dst.name
        locked_ov_sha = file_sha256(locked_ov_dst)
        locked_ov_copy_sha = compute_overlay_copy_sha256(final_overlay)
    elif locked_ov_dst.exists():
        locked_ov_dst.unlink(missing_ok=True)

    raw_sp_flag = compiled_payload.get("subtitle_polish_enabled")
    if locked_psrt_sha is not None:
        sp_explicit_state = "enabled"
    elif raw_sp_flag is False:
        sp_explicit_state = "disabled"
    else:
        sp_explicit_state = "unspecified"

    gate2_snapshot: dict[str, Any] = {
        "subtitle_polish_enabled": bool(locked_psrt_sha is not None),
        "subtitle_polish_explicit_state": sp_explicit_state,
        "subtitle_polished_srt_rel_path": locked_psrt_rel,
        "subtitle_polished_sha256": locked_psrt_sha,
        "subtitle_polish_diff_rel_path": locked_pdiff_rel,
        "subtitle_polish_diff_sha256": locked_pdiff_sha,
        "overlay_spec_locked_rel_path": locked_ov_rel,
        "overlay_spec_sha256": locked_ov_sha,
        "overlay_copy_sha256": locked_ov_copy_sha,
        "style_pack": compiled_payload.get("style_pack"),
        "effective_plan_sha256": compiled_payload.get("effective_plan_sha256"),
    }

    compiled_payload["base_spec_sha256"] = expected_base_sha
    compiled_payload["copy_sheet_sha256"] = sheet_sha
    compiled_payload["srt_sha256"] = srt_sha
    compiled_payload["copy_confirmation"] = "confirmed"
    compiled_payload["copy_approval"] = {
        "mode": "accept_default" if accept_default and status != COPY_STATUS_CONFIRMED else "user_confirmed",
        "evidence": approval_clean,
        "confirmed_at": confirmed_at,
    }
    compiled_payload["copy_audit"] = audit
    compiled_payload["gate2_snapshot"] = gate2_snapshot

    atomic_write_json(dest_compiled, compiled_payload)

    if overlay_file is not None and final_overlay is not None:
        atomic_write_json(overlay_file, final_overlay)

    return {
        "ok": True,
        "compiled_path": str(dest_compiled),
        "overlay_synced": bool(overlay_file is not None and final_overlay is not None),
        "copy_sheet_sha256": sheet_sha,
        "base_spec_sha256": expected_base_sha,
        "srt_sha256": srt_sha,
        "subtitle_polished_sha256": locked_psrt_sha,
        "subtitle_polish_diff_sha256": locked_pdiff_sha,
        "overlay_copy_sha256": locked_ov_copy_sha,
        "gate2_snapshot": gate2_snapshot,
        "copy_confirmation": "confirmed",
        "copy_approval": compiled_payload["copy_approval"],
        "copy_audit": audit,
    }


def verify_copy_confirmation(
    compiled_spec_path: str | Path,
    sheet_path: str | Path | None = None,
    *,
    expected_subtitle_polished_sha256: str | None = None,
    expected_subtitle_polish_diff_sha256: str | None = None,
    expected_overlay_copy_sha256: str | None = None,
    check_snapshot_files: bool = True,
) -> dict[str, Any]:
    """供 `pe polish render` 渲染前核验 Gate 2 锁版及冻结快照是否有效（未锁版或被篡改/漂移则阻断）。"""

    cpath = Path(compiled_spec_path)
    if not cpath.is_file():
        return {"status": "pending", "ok": False, "reason": "缺少 polish_spec.compiled.json"}

    try:
        data = read_json(cpath)
    except (OSError, ValueError) as exc:
        return {"status": "stale", "ok": False, "reason": f"编译版文案 JSON 损坏: {exc}"}

    if not isinstance(data, Mapping):
        return {"status": "stale", "ok": False, "reason": "polish_spec.compiled.json 格式非法"}

    if data.get("copy_confirmation") != "confirmed":
        return {"status": "pending", "ok": False, "reason": "copy_confirmation 非 confirmed"}

    approval = data.get("copy_approval")
    if not isinstance(approval, Mapping) or not str(approval.get("evidence") or "").strip():
        return {"status": "pending", "ok": False, "reason": "缺少有效的 copy_approval.evidence"}

    recorded_sha = str(data.get("copy_sheet_sha256") or "")
    if sheet_path is not None and Path(sheet_path).is_file():
        actual_sha = file_sha256(sheet_path)
        if recorded_sha and actual_sha != recorded_sha:
            return {
                "status": "stale",
                "ok": False,
                "reason": "画面文字编订.md 在锁版后被修改，请重新执行 pe polish copy apply",
                "copy_sheet_sha256": actual_sha,
            }

    snapshot = data.get("gate2_snapshot") if isinstance(data.get("gate2_snapshot"), Mapping) else None
    if snapshot is not None and check_snapshot_files:
        locked_srt_rel = snapshot.get("subtitle_polished_srt_rel_path")
        locked_srt_sha = snapshot.get("subtitle_polished_sha256")
        if isinstance(locked_srt_rel, str) and locked_srt_rel.strip() and isinstance(locked_srt_sha, str) and locked_srt_sha.strip():
            locked_srt_file = cpath.parent / locked_srt_rel
            if not locked_srt_file.is_file():
                return {
                    "status": "stale",
                    "ok": False,
                    "reason": f"Gate 2 锁定精校字幕快照缺失 ({locked_srt_rel})，请重新执行 pe polish copy apply",
                    "copy_sheet_sha256": recorded_sha or None,
                }
            if file_sha256(locked_srt_file) != locked_srt_sha:
                return {
                    "status": "stale",
                    "ok": False,
                    "reason": "Gate 2 锁定精校字幕快照在锁版后被篡改，请重新执行 pe polish copy apply",
                    "copy_sheet_sha256": recorded_sha or None,
                }

        diff_ok, diff_reason, _diff_path, _diff_sha = verify_locked_subtitle_diff_integrity(
            cpath.parent,
            snapshot,
        )
        if not diff_ok:
            return {
                "status": "stale",
                "ok": False,
                "reason": diff_reason,
                "copy_sheet_sha256": recorded_sha or None,
            }

        locked_ov_rel = snapshot.get("overlay_spec_locked_rel_path")
        locked_ov_copy_sha = snapshot.get("overlay_copy_sha256")
        if isinstance(locked_ov_rel, str) and locked_ov_rel.strip() and isinstance(locked_ov_copy_sha, str) and locked_ov_copy_sha.strip():
            locked_ov_file = cpath.parent / locked_ov_rel
            if not locked_ov_file.is_file():
                return {
                    "status": "stale",
                    "ok": False,
                    "reason": f"Gate 2 锁定动效文案快照缺失 ({locked_ov_rel})，请重新执行 pe polish copy apply",
                    "copy_sheet_sha256": recorded_sha or None,
                }
            try:
                loaded_locked_ov = read_json(locked_ov_file)
            except (OSError, ValueError):
                loaded_locked_ov = None
            if compute_overlay_copy_sha256(loaded_locked_ov if isinstance(loaded_locked_ov, Mapping) else None) != locked_ov_copy_sha:
                return {
                    "status": "stale",
                    "ok": False,
                    "reason": "Gate 2 锁定动效文案快照在锁版后被篡改，请重新执行 pe polish copy apply",
                    "copy_sheet_sha256": recorded_sha or None,
                }

    if expected_subtitle_polished_sha256 is not None and snapshot is not None:
        locked_srt_sha = snapshot.get("subtitle_polished_sha256")
        if locked_srt_sha != expected_subtitle_polished_sha256:
            return {
                "status": "stale",
                "ok": False,
                "reason": "渲染期精校字幕内容与 Gate 2 锁版快照不一致，请重新导出并确认 画面文字编订.md",
                "copy_sheet_sha256": recorded_sha or None,
            }

    if expected_subtitle_polish_diff_sha256 is not None and snapshot is not None:
        locked_diff_sha = snapshot.get("subtitle_polish_diff_sha256")
        if locked_diff_sha != expected_subtitle_polish_diff_sha256:
            return {
                "status": "stale",
                "ok": False,
                "reason": "渲染期精校字幕 diff 与 Gate 2 锁版快照不一致，请重新导出并确认 画面文字编订.md",
                "copy_sheet_sha256": recorded_sha or None,
            }

    if expected_overlay_copy_sha256 is not None and snapshot is not None:
        locked_ov_copy_sha = snapshot.get("overlay_copy_sha256")
        if locked_ov_copy_sha != expected_overlay_copy_sha256:
            return {
                "status": "stale",
                "ok": False,
                "reason": "渲染期 Track B 动效文案与 Gate 2 锁版快照不一致，请重新导出并确认 画面文字编订.md",
                "copy_sheet_sha256": recorded_sha or None,
            }

    audit = data.get("copy_audit") if isinstance(data.get("copy_audit"), Mapping) else {}
    return {
        "status": "confirmed",
        "ok": True,
        "copy_sheet_sha256": recorded_sha or None,
        "confirmed_at": approval.get("confirmed_at"),
        "evidence": approval.get("evidence"),
        "visibility_firewall_pass": bool(audit.get("visibility_firewall_pass", True)),
        "cold_reader_pass": bool(audit.get("cold_reader_pass", True)),
        "gate2_snapshot": dict(snapshot) if snapshot is not None else None,
    }


__all__ = [
    "COPY_STATUS_CONFIRMED",
    "COPY_STATUS_PENDING",
    "EXPLICIT_EMPTY_MARKER",
    "CopySheetError",
    "apply_copy_sheet",
    "audit_copy_against_brand_policy",
    "compute_base_spec_sha256",
    "compute_overlay_copy_sha256",
    "ensure_valid_highlights",
    "escape_md_cell",
    "export_copy_sheet",
    "extract_hook_highlight_term",
    "format_ms_mmss",
    "generate_copy_sheet_markdown",
    "parse_copy_sheet",
    "parse_time_window_ms",
    "unescape_md_cell",
    "verify_copy_confirmation",
]
