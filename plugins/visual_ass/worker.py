from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

# 允许以脚本方式直接运行（uv run --project plugins/visual_ass python worker.py）
_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

from ass_builder import (  # noqa: E402
    ChapterLabelOverflowError,
    build_ass,
    parse_srt_segments,
    prepare_fontsdir_symlink,
)
from palette import resolve_palette  # noqa: E402
from plate import (  # noqa: E402
    SafeAreaViolationError,
    TitleOverflowError,
    find_system_font,
    render_plate,
)


PLUGIN_NAME = "visual_ass"
PLUGIN_VERSION = "1.1.0"

EXIT_OK = 0
EXIT_BAD_ARGS = 2
EXIT_MISSING_DEP = 10
EXIT_RUNTIME_ERROR = 20


def _emit_progress(pct: int, stage: str, msg: str) -> None:
    event = {
        "event": "progress",
        "pct": max(0, min(100, int(pct))),
        "stage": stage,
        "msg": msg,
    }
    print(json.dumps(event, ensure_ascii=False), flush=True)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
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


def _check_pillow() -> tuple[bool, str | None]:
    try:
        import PIL  # noqa: F401

        return True, getattr(PIL, "__version__", "unknown")
    except ImportError:
        return False, None


def _unwrap_request(raw: dict[str, Any], cli_action: str | None) -> tuple[str, dict[str, Any]]:
    if raw.get("schema_version") == "talkcut.plugin_req/v1":
        action = cli_action or str(raw.get("action") or "render_track_a")
        params = raw.get("params")
        if not isinstance(params, dict):
            raise ValueError("plugin_req/v1 的 params 必须为对象 (dict)")
        return action, params
    action = cli_action or str(raw.get("action") or "render_track_a")
    params = raw.get("params") if isinstance(raw.get("params"), dict) else raw
    return action, params


def _extract_segments(params: dict[str, Any]) -> list[dict[str, Any]]:
    if isinstance(params.get("segments"), list):
        return list(params["segments"])
    handoff = params.get("handoff")
    if isinstance(handoff, dict) and isinstance(handoff.get("segments"), list):
        return list(handoff["segments"])
    srt_path = params.get("srt_path")
    if isinstance(srt_path, str) and srt_path.strip():
        return parse_srt_segments(Path(srt_path).read_text(encoding="utf-8"))
    srt_text = params.get("srt_text")
    if isinstance(srt_text, str) and srt_text.strip():
        return parse_srt_segments(srt_text)
    return []


def _extract_chapters(params: dict[str, Any]) -> list[dict[str, Any]]:
    if isinstance(params.get("chapters"), list):
        return list(params["chapters"])
    handoff = params.get("handoff")
    if isinstance(handoff, dict) and isinstance(handoff.get("chapters"), list):
        return list(handoff["chapters"])
    return []


def _pick_first(key: str, *sources: Any, default: Any = None) -> Any:
    for src in sources:
        if isinstance(src, dict) and key in src and src[key] is not None:
            return src[key]
    return default


def _merge_dicts(*sources: Any) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for src in sources:
        if isinstance(src, dict):
            for k, v in src.items():
                if v is not None:
                    merged[k] = v
    return merged


def _extract_visual_options(params: dict[str, Any]) -> dict[str, Any]:
    """统一提取 v3 + Sprint 2 视觉与排版开关（优先级：params 顶层 > spec > style_visual > effective_plan + sections > 旧版默认）。"""

    spec = params.get("spec") if isinstance(params.get("spec"), dict) else {}
    style_visual = params.get("style_visual") if isinstance(params.get("style_visual"), dict) else {}
    effective_plan = params.get("effective_plan") if isinstance(params.get("effective_plan"), dict) else {}
    plan_visual = effective_plan.get("visual") if isinstance(effective_plan.get("visual"), dict) else {}
    plan_typo = effective_plan.get("typography") if isinstance(effective_plan.get("typography"), dict) else {}
    plan_broll = effective_plan.get("broll") if isinstance(effective_plan.get("broll"), dict) else {}
    plan_overlay = effective_plan.get("overlay") if isinstance(effective_plan.get("overlay"), dict) else {}
    sections = (
        params.get("sections")
        if isinstance(params.get("sections"), dict)
        else (effective_plan.get("sections") if isinstance(effective_plan.get("sections"), dict) else {})
    )

    typography = _merge_dicts(
        plan_typo,
        plan_visual.get("typography"),
        style_visual.get("typography"),
        spec.get("typography"),
        params.get("typography"),
    )
    if isinstance(params.get("uniform_subtitle_lock"), bool):
        typography["uniform_subtitle_lock"] = params["uniform_subtitle_lock"]
    font_sizes = _merge_dicts(
        effective_plan.get("font_sizes"),
        plan_visual.get("font_sizes"),
        style_visual.get("font_sizes"),
        spec.get("font_sizes"),
        params.get("font_sizes"),
    )

    scrim_raw = _pick_first("scrim_enabled", params, spec, style_visual, plan_visual, default=True)
    progress_raw = _pick_first("progress_bar_enabled", params, spec, style_visual, plan_visual, default=None)
    progress_bar_style = _pick_first("progress_bar_style", params, spec, style_visual, plan_visual, default=None)
    progress_appear_section = str(
        _pick_first(
            "progress_bar_appear_section",
            params,
            spec,
            style_visual,
            plan_visual,
            default="opening",
        )
    )
    explicit_tas = params.get("title_appear_section")
    title_section = str(
        _pick_first("title_appear_section", params, spec, style_visual, plan_visual, default="opening")
    )
    body_start_raw = _pick_first("body_start_ms", params, spec, style_visual, plan_visual, effective_plan, default=None)
    body_start_ms = None if body_start_raw is None else int(body_start_raw)
    title_enable_raw = _pick_first("title_enable_from_ms", params, spec, style_visual, plan_visual, default=None)
    title_enable_from_ms = None if title_enable_raw is None else int(title_enable_raw)
    title_delay_raw = _pick_first("title_delay_s", params, spec, style_visual, plan_visual, default=None)
    title_delay_s = (
        float(title_delay_raw)
        if title_delay_raw is not None and not isinstance(title_delay_raw, bool)
        else None
    )
    title_hold_raw = _pick_first("title_hold_s", params, spec, style_visual, plan_visual, default=None)
    title_hold_s = (
        float(title_hold_raw)
        if title_hold_raw is not None and not isinstance(title_hold_raw, bool)
        else None
    )
    title_style = _pick_first("title_style", params, spec, style_visual, plan_visual, default=None)
    title_disable_from_ms: int | None = None

    # 消费 effective_plan["sections"]（opening / body）对标题显隐的段落覆盖（P1-06）
    if explicit_tas is None and isinstance(sections, dict) and sections:
        open_vis_cfg = (sections.get("opening") or {}).get("visual") if isinstance(sections.get("opening"), dict) else {}
        body_vis_cfg = (sections.get("body") or {}).get("visual") if isinstance(sections.get("body"), dict) else {}
        open_vis = open_vis_cfg.get("title_visible") if isinstance(open_vis_cfg, dict) else None
        body_vis = body_vis_cfg.get("title_visible") if isinstance(body_vis_cfg, dict) else None
        if isinstance(open_vis, bool) or isinstance(body_vis, bool):
            eff_open = bool(open_vis) if isinstance(open_vis, bool) else (title_section == "opening")
            eff_body = bool(body_vis) if isinstance(body_vis, bool) else (title_section in ("opening", "body"))
            if not eff_open and not eff_body:
                title_section = "never"
            elif not eff_open and eff_body:
                title_section = "body"
            elif eff_open and not eff_body:
                title_section = "opening"
                if body_start_ms is not None and body_start_ms > 0:
                    title_disable_from_ms = body_start_ms
            else:
                title_section = "opening"

    # 若显式指定 suppress_static_title_plate 则直接尊重；否则当 Track B 开场毛玻璃标题卡开启时自动抑制静态常驻顶标，防止重影
    suppress_raw = _pick_first("suppress_static_title_plate", params, spec, style_visual, plan_visual, default=None)
    if isinstance(suppress_raw, bool):
        suppress_static_title_plate = suppress_raw
    else:
        auto_rules = plan_overlay.get("auto_overlay_rules") if isinstance(plan_overlay.get("auto_overlay_rules"), dict) else {}
        frosted_rule = auto_rules.get("opening_frosted_title") if isinstance(auto_rules.get("opening_frosted_title"), dict) else {}
        suppress_static_title_plate = bool(
            plan_overlay.get("auto_overlay_enabled") is True and frosted_rule.get("enabled") is True
        )

    subtitle_backdrop = str(
        _pick_first("subtitle_backdrop", params, spec, style_visual, plan_visual, default="none")
    )
    keyword_highlight_raw = _pick_first(
        "keyword_highlight_enabled",
        params,
        spec,
        typography,
        style_visual,
        plan_visual,
        default=None,
    )
    keyword_highlight_enabled = (
        bool(keyword_highlight_raw) if isinstance(keyword_highlight_raw, bool) else None
    )
    keyword_highlight_color = _pick_first(
        "keyword_highlight_color",
        params,
        spec,
        typography,
        style_visual,
        plan_visual,
        default=None,
    )
    secondary_accent_color = _pick_first(
        "secondary_accent_color",
        params,
        spec,
        typography,
        style_visual,
        plan_visual,
        default=None,
    )
    subtitle_fade_ms = _pick_first(
        "subtitle_fade_ms",
        params,
        spec,
        typography,
        style_visual,
        plan_visual,
        default=None,
    )
    font_family_subtitle = _pick_first(
        "font_family_subtitle",
        params,
        typography,
        style_visual,
        plan_visual,
        default=None,
    )
    safe_area_9_16 = _pick_first("safe_area_9_16", params, spec, style_visual, plan_visual, default=None)
    safe_area_policy = str(
        _pick_first("safe_area_policy", params, spec, style_visual, plan_visual, default="clamp")
    )
    allow_multiline_titles = bool(
        _pick_first("allow_multiline_titles", params, spec, style_visual, plan_visual, default=False)
    )
    explicit_coords = _pick_first("explicit_coords", params, spec, style_visual, default=None)
    broll_y_raw = _pick_first(
        "broll_letterbox_y_bottom",
        params,
        spec,
        style_visual,
        plan_broll,
        plan_visual,
        default=0.6,
    )

    return {
        "scrim_enabled": bool(scrim_raw),
        "progress_bar_enabled": None if progress_raw is None else bool(progress_raw),
        "progress_bar_style": str(progress_bar_style) if progress_bar_style else None,
        "progress_bar_appear_section": progress_appear_section,
        "title_appear_section": title_section,
        "body_start_ms": body_start_ms,
        "title_enable_from_ms": title_enable_from_ms,
        "title_delay_s": title_delay_s,
        "title_hold_s": title_hold_s,
        "title_style": str(title_style) if title_style else None,
        "title_disable_from_ms": title_disable_from_ms,
        "suppress_static_title_plate": suppress_static_title_plate,
        "subtitle_backdrop": subtitle_backdrop,
        "typography": typography or None,
        "font_sizes": font_sizes or None,
        "keyword_highlight_enabled": keyword_highlight_enabled,
        "keyword_highlight_color": str(keyword_highlight_color) if keyword_highlight_color else None,
        "secondary_accent_color": str(secondary_accent_color) if secondary_accent_color else None,
        "subtitle_fade_ms": subtitle_fade_ms,
        "font_family_subtitle": str(font_family_subtitle) if font_family_subtitle else None,
        "safe_area_9_16": safe_area_9_16 if isinstance(safe_area_9_16, dict) else None,
        "safe_area_policy": safe_area_policy,
        "allow_multiline_titles": allow_multiline_titles,
        "explicit_coords": explicit_coords if isinstance(explicit_coords, dict) else None,
        "broll_letterbox_y_bottom": round(float(broll_y_raw), 4),
    }


def _handle_action(action: str, params: dict[str, Any], workdir: Path) -> tuple[dict[str, Any], list[str]]:
    warnings: list[str] = []

    if action == "probe":
        pil_ok, pil_ver = _check_pillow()
        font_path = find_system_font(params.get("font_path"))
        return (
            {
                "pillow_available": pil_ok,
                "pillow_version": pil_ver,
                "ffmpeg_available": shutil.which("ffmpeg") is not None,
                "ffprobe_available": shutil.which("ffprobe") is not None,
                "system_font": str(font_path) if font_path else None,
            },
            warnings,
        )

    if action == "palette":
        _emit_progress(20, "palette", "正在解析配色与自动取色")
        res = resolve_palette(
            brand_profile=params.get("brand_profile"),
            cli_accent=params.get("accent"),
            brand_override=params.get("brand_override"),
            image=params.get("image_path"),
            video_path=params.get("video_path"),
            theme_fallback=str(params.get("theme_fallback") or "dark_gold"),
            min_contrast=float(params.get("min_contrast", 4.5)),
        )
        _emit_progress(100, "palette", "配色解析完成")
        return {"palette": res}, warnings

    if action == "plate":
        pil_ok, _ = _check_pillow()
        if not pil_ok:
            raise ImportError("Pillow 未安装，无法生成 Track A 底图 PNG")
        _emit_progress(15, "plate", "开始生成 Pillow 静态底图")
        vopts = _extract_visual_options(params)
        out_png = Path(params.get("output_png") or (workdir / "overlay.png"))
        pal = params.get("palette") or resolve_palette(
            brand_profile=params.get("brand_profile"),
            cli_accent=params.get("accent"),
            brand_override=params.get("brand_override"),
            image=params.get("image_path"),
            video_path=params.get("video_path"),
        )
        plate_res = render_plate(
            out_png,
            layout_mode=str(params.get("layout_mode") or "wide_in_vertical"),
            safe_zone_preset=params.get("safe_zone_preset"),
            palette=pal,
            brand_profile=params.get("brand_profile"),
            typography=vopts["typography"],
            font_sizes=vopts["font_sizes"],
            title=params.get("title"),
            subtitle=params.get("subtitle"),
            descriptor=params.get("descriptor"),
            footer=params.get("footer"),
            chapter_count=int(params.get("chapter_count", len(_extract_chapters(params)))),
            font_path=params.get("font_path"),
            force_show_titles=bool(params.get("force_show_titles", False)),
            scrim_enabled=vopts["scrim_enabled"],
            progress_bar_enabled=vopts["progress_bar_enabled"],
            progress_bar_style=vopts["progress_bar_style"],
            progress_bar_appear_section=vopts["progress_bar_appear_section"],
            title_appear_section=vopts["title_appear_section"],
            body_start_ms=vopts["body_start_ms"],
            title_delay_s=vopts["title_delay_s"],
            title_hold_s=vopts["title_hold_s"],
            title_disable_from_ms=vopts["title_disable_from_ms"],
            title_style=vopts["title_style"],
            suppress_static_title_plate=vopts["suppress_static_title_plate"],
            title_output_path=params.get("output_title_png"),
            safe_area_9_16=vopts["safe_area_9_16"],
            safe_area_policy=vopts["safe_area_policy"],
            allow_multiline_titles=vopts["allow_multiline_titles"],
            explicit_coords=vopts["explicit_coords"],
        )
        warnings.extend(plate_res.get("warnings", []))
        _emit_progress(100, "plate", "底图生成完成")
        return (
            {
                "palette": pal,
                "plate": plate_res,
                "title_enable_from_ms": plate_res["title_enable_from_ms"],
                "title_disable_from_ms": plate_res.get("title_disable_from_ms"),
                "static_title_plate_suppressed": plate_res.get("static_title_plate_suppressed", False),
                "split_title_layer": bool(plate_res.get("split_title_layer", False)),
                "title_plate_path": plate_res.get("title_plate_path"),
                "scrim_enabled": plate_res["scrim_enabled"],
                "progress_bar_enabled": plate_res["progress_bar_enabled"],
                "progress_bar_appear_section": plate_res["progress_bar_appear_section"],
                "progress_enable_from_ms": plate_res.get("progress_enable_from_ms"),
                "title_appear_section": plate_res["title_appear_section"],
                "subtitle_backdrop": vopts["subtitle_backdrop"],
                "safe_area_clamped": plate_res["safe_area_clamped"],
                "broll_letterbox_y_bottom": vopts["broll_letterbox_y_bottom"],
            },
            warnings,
        )

    if action == "ass":
        _emit_progress(15, "ass", "开始构建动态 ASS 字幕与章节条")
        vopts = _extract_visual_options(params)
        out_ass = Path(params.get("output_ass") or (workdir / "captions.ass"))
        pal = params.get("palette") or resolve_palette(
            brand_profile=params.get("brand_profile"),
            cli_accent=params.get("accent"),
            brand_override=params.get("brand_override"),
        )
        segments = _extract_segments(params)
        chapters = _extract_chapters(params)
        handoff = params.get("handoff") if isinstance(params.get("handoff"), dict) else {}
        duration_ms = params.get("duration_ms") or handoff.get("edited", {}).get("duration_ms")
        eff_font_family = params.get("font_family") or vopts["font_family_subtitle"]
        ass_res = build_ass(
            out_ass,
            segments=segments,
            chapters=chapters,
            duration_ms=duration_ms,
            tail_hold_ms=int(params.get("tail_hold_ms", 0)),
            layout_mode=str(params.get("layout_mode") or "wide_in_vertical"),
            safe_zone_preset=params.get("safe_zone_preset"),
            palette=pal,
            brand_profile=params.get("brand_profile"),
            typography=vopts["typography"],
            font_sizes=vopts["font_sizes"],
            highlights=params.get("highlights") or (),
            highlight_terms=params.get("highlight_terms") or (),
            suppress_ranges=params.get("suppress_ranges") or (),
            font_path=params.get("font_path"),
            font_family=eff_font_family,
            progress_bar_enabled=vopts["progress_bar_enabled"],
            progress_bar_style=vopts["progress_bar_style"],
            progress_bar_appear_section=vopts["progress_bar_appear_section"],
            body_start_ms=vopts["body_start_ms"],
            title_enable_from_ms=vopts["title_enable_from_ms"],
            scrim_enabled=vopts["scrim_enabled"],
            subtitle_backdrop=vopts["subtitle_backdrop"],
            keyword_highlight_enabled=vopts["keyword_highlight_enabled"],
            keyword_highlight_color=vopts["keyword_highlight_color"],
            secondary_accent_color=vopts["secondary_accent_color"],
            subtitle_fade_ms=vopts["subtitle_fade_ms"],
            safe_area_9_16=vopts["safe_area_9_16"],
            safe_area_policy=vopts["safe_area_policy"],
        )
        warnings.extend(ass_res.get("warnings", []))
        fonts_meta = prepare_fontsdir_symlink(
            params.get("font_path"),
            out_ass.parent,
            font_family=ass_res.get("font_family") or eff_font_family,
        )
        _emit_progress(100, "ass", "ASS 构建完成")
        delay_ms = (
            max(0, int(round(float(vopts["title_delay_s"]) * 1000.0)))
            if vopts.get("title_delay_s") is not None and float(vopts["title_delay_s"]) > 0
            else 0
        )
        title_enable_from_ms = (
            None
            if vopts["title_appear_section"] == "never"
            else (
                max(0, int(vopts["body_start_ms"] or 0)) + delay_ms
                if vopts["title_appear_section"] == "body"
                else 0
            )
        )
        return (
            {
                "palette": pal,
                "ass": ass_res,
                "fonts": fonts_meta,
                "title_enable_from_ms": title_enable_from_ms,
                "scrim_enabled": vopts["scrim_enabled"],
                "progress_bar_enabled": ass_res["progress_bar_enabled"],
                "progress_bar_appear_section": ass_res["progress_bar_appear_section"],
                "progress_bar_start_ms": ass_res["progress_bar_start_ms"],
                "title_appear_section": vopts["title_appear_section"],
                "subtitle_backdrop": ass_res["subtitle_backdrop"],
                "safe_area_clamped": ass_res["safe_area_clamped"],
                "broll_letterbox_y_bottom": vopts["broll_letterbox_y_bottom"],
            },
            warnings,
        )

    if action == "render_track_a":
        pil_ok, _ = _check_pillow()
        if not pil_ok:
            raise ImportError("Pillow 未安装，无法执行 Track A 渲染")

        _emit_progress(10, "palette", "正在解析品牌与画面配色")
        vopts = _extract_visual_options(params)
        pal = params.get("palette") or resolve_palette(
            brand_profile=params.get("brand_profile"),
            cli_accent=params.get("accent"),
            brand_override=params.get("brand_override"),
            image=params.get("image_path"),
            video_path=params.get("video_path"),
            theme_fallback=str(params.get("theme_fallback") or "dark_gold"),
        )

        segments = _extract_segments(params)
        chapters = _extract_chapters(params)
        handoff = params.get("handoff") if isinstance(params.get("handoff"), dict) else {}
        theme = handoff.get("theme") if isinstance(handoff.get("theme"), dict) else {}
        duration_ms = params.get("duration_ms") or handoff.get("edited", {}).get("duration_ms")

        layout_mode = str(params.get("layout_mode") or "wide_in_vertical")
        safe_zone_preset = params.get("safe_zone_preset")
        eff_font_family = params.get("font_family") or vopts["font_family_subtitle"]

        _emit_progress(40, "plate", "正在生成 Pillow 静态底图 overlay.png")
        out_png = Path(params.get("output_png") or (workdir / "overlay.png"))
        plate_res = render_plate(
            out_png,
            layout_mode=layout_mode,
            safe_zone_preset=safe_zone_preset,
            palette=pal,
            brand_profile=params.get("brand_profile"),
            typography=vopts["typography"],
            font_sizes=vopts["font_sizes"],
            title=params.get("title") if params.get("title") is not None else theme.get("title"),
            subtitle=params.get("subtitle") if params.get("subtitle") is not None else theme.get("subtitle"),
            descriptor=params.get("descriptor"),
            footer=params.get("footer"),
            chapter_count=len(chapters),
            font_path=params.get("font_path"),
            force_show_titles=bool(params.get("force_show_titles", False)),
            scrim_enabled=vopts["scrim_enabled"],
            progress_bar_enabled=vopts["progress_bar_enabled"],
            progress_bar_style=vopts["progress_bar_style"],
            progress_bar_appear_section=vopts["progress_bar_appear_section"],
            title_appear_section=vopts["title_appear_section"],
            body_start_ms=vopts["body_start_ms"],
            title_delay_s=vopts["title_delay_s"],
            title_hold_s=vopts["title_hold_s"],
            title_disable_from_ms=vopts["title_disable_from_ms"],
            title_style=vopts["title_style"],
            suppress_static_title_plate=vopts["suppress_static_title_plate"],
            title_output_path=params.get("output_title_png"),
            safe_area_9_16=vopts["safe_area_9_16"],
            safe_area_policy=vopts["safe_area_policy"],
            allow_multiline_titles=vopts["allow_multiline_titles"],
            explicit_coords=vopts["explicit_coords"],
        )
        warnings.extend(plate_res.get("warnings", []))

        _emit_progress(75, "ass", "正在生成动态 ASS 章节进度条与双行字幕")
        out_ass = Path(params.get("output_ass") or (workdir / "captions.ass"))
        ass_res = build_ass(
            out_ass,
            segments=segments,
            chapters=chapters,
            duration_ms=duration_ms,
            tail_hold_ms=int(params.get("tail_hold_ms", 0)),
            layout_mode=layout_mode,
            safe_zone_preset=safe_zone_preset,
            palette=pal,
            brand_profile=params.get("brand_profile"),
            typography=vopts["typography"],
            font_sizes=vopts["font_sizes"],
            highlights=params.get("highlights") or (),
            highlight_terms=params.get("highlight_terms") or (),
            suppress_ranges=params.get("suppress_ranges") or (),
            font_path=params.get("font_path"),
            font_family=eff_font_family,
            progress_bar_enabled=vopts["progress_bar_enabled"],
            progress_bar_style=vopts["progress_bar_style"],
            progress_bar_appear_section=vopts["progress_bar_appear_section"],
            body_start_ms=vopts["body_start_ms"],
            title_enable_from_ms=plate_res.get("title_enable_from_ms") or vopts["title_enable_from_ms"],
            scrim_enabled=vopts["scrim_enabled"],
            plate_has_progress_backing=bool(plate_res.get("progress_backing_strip")),
            subtitle_backdrop=vopts["subtitle_backdrop"],
            keyword_highlight_enabled=vopts["keyword_highlight_enabled"],
            keyword_highlight_color=vopts["keyword_highlight_color"],
            secondary_accent_color=vopts["secondary_accent_color"],
            subtitle_fade_ms=vopts["subtitle_fade_ms"],
            safe_area_9_16=vopts["safe_area_9_16"],
            safe_area_policy=vopts["safe_area_policy"],
        )
        warnings.extend(ass_res.get("warnings", []))
        fonts_meta = prepare_fontsdir_symlink(
            params.get("font_path"),
            out_ass.parent,
            font_family=ass_res.get("font_family") or eff_font_family,
        )

        _emit_progress(100, "done", "Track A 视觉轻包装产出完成")
        return (
            {
                "palette": pal,
                "plate": plate_res,
                "ass": ass_res,
                "fonts": fonts_meta,
                "title_enable_from_ms": plate_res["title_enable_from_ms"],
                "title_disable_from_ms": plate_res.get("title_disable_from_ms"),
                "static_title_plate_suppressed": plate_res.get("static_title_plate_suppressed", False),
                "split_title_layer": bool(plate_res.get("split_title_layer", False)),
                "title_plate_path": plate_res.get("title_plate_path"),
                "scrim_enabled": plate_res["scrim_enabled"],
                "progress_bar_enabled": plate_res["progress_bar_enabled"],
                "progress_bar_appear_section": ass_res["progress_bar_appear_section"],
                "progress_bar_start_ms": ass_res["progress_bar_start_ms"],
                "title_appear_section": plate_res["title_appear_section"],
                "subtitle_backdrop": ass_res["subtitle_backdrop"],
                "safe_area_clamped": bool(plate_res["safe_area_clamped"] or ass_res["safe_area_clamped"]),
                "broll_letterbox_y_bottom": vopts["broll_letterbox_y_bottom"],
            },
            warnings,
        )

    raise ValueError(f"未知 action: {action!r}（支持: probe, palette, plate, ass, render_track_a）")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TalkCut Track A (visual_ass) 插件子进程入口")
    parser.add_argument("--action", default=None, help="执行动作: probe|palette|plate|ass|render_track_a")
    parser.add_argument("--in", dest="in_path", default=None, help="输入任务 JSON 文件路径")
    parser.add_argument("--out", dest="out_path", default=None, help="输出结果 JSON 文件路径")
    parser.add_argument("--workdir", default=None, help="工作目录路径")
    parser.add_argument("--log-level", default="info", help="日志级别")
    args = parser.parse_args(argv)

    t0 = time.monotonic()
    action = args.action or "render_track_a"
    workdir = Path(args.workdir).expanduser().resolve() if args.workdir else Path.cwd()

    exit_code = EXIT_OK
    ok = True
    data: dict[str, Any] | None = None
    warnings: list[str] = []
    error: dict[str, Any] | None = None

    try:
        raw_req: dict[str, Any] = {}
        if args.in_path:
            raw_req = json.loads(Path(args.in_path).read_text(encoding="utf-8"))
            if not isinstance(raw_req, dict):
                raise ValueError("--in JSON 根节点必须为对象 (dict)")
            if not args.workdir and isinstance(raw_req.get("workdir"), str):
                workdir = Path(raw_req["workdir"]).expanduser().resolve()

        action, params = _unwrap_request(raw_req, args.action)
        data, warnings = _handle_action(action, params, workdir)
    except ImportError as exc:
        ok = False
        exit_code = EXIT_MISSING_DEP
        error = {
            "code": "MISSING_DEPENDENCY",
            "message": str(exc),
            "retryable": False,
            "hint": "请通过 uv run --project plugins/visual_ass 运行以自动加载 Pillow 隔离环境",
        }
    except (TitleOverflowError, ChapterLabelOverflowError, SafeAreaViolationError) as exc:
        ok = False
        exit_code = EXIT_BAD_ARGS
        error = {
            "code": getattr(exc, "code", "LAYOUT_OVERFLOW"),
            "message": str(exc),
            "retryable": False,
        }
    except (ValueError, KeyError, json.JSONDecodeError) as exc:
        ok = False
        exit_code = EXIT_BAD_ARGS
        error = {
            "code": "BAD_ARGS",
            "message": str(exc),
            "retryable": False,
        }
    except Exception as exc:
        ok = False
        exit_code = EXIT_RUNTIME_ERROR
        error = {
            "code": "RUNTIME_ERROR",
            "message": str(exc),
            "retryable": False,
        }
        print(f"[visual_ass] runtime error: {exc}", file=sys.stderr, flush=True)

    duration_ms = int((time.monotonic() - t0) * 1000)
    envelope: dict[str, Any] = {
        "schema_version": "talkcut.plugin_res/v1",
        "ok": ok,
        "plugin": PLUGIN_NAME,
        "plugin_version": PLUGIN_VERSION,
        "action": action,
        "exit_code": exit_code,
        "duration_ms": duration_ms,
        "data": data,
        "warnings": warnings,
        "metrics": {},
        "error": error,
    }

    if args.out_path:
        _atomic_write_json(Path(args.out_path), envelope)
    else:
        print(json.dumps(envelope, ensure_ascii=False), flush=True)

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
