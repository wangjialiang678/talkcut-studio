from __future__ import annotations

from contextlib import nullcontext
import importlib.util
import json
import re
import shutil
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from cutpoint_lab.brand_profile import (
    assert_no_secrets,
    default_brand_profile,
    load_brand_profile,
    save_brand_profile,
)
from cutpoint_lab.contracts import (
    SCHEMA_BRAND_PROFILE,
    SCHEMA_POLISH_MANIFEST,
    atomic_write_json,
    file_sha256,
    validate_contract,
)
from cutpoint_lab.cover_brief import (
    DEFAULT_COVER_TEMPLATE,
    build_cover_brief_candidates,
    load_cover_selection,
    load_template_sample_data_uris,
    parse_cover_brief_markdown,
    render_cover_brief_markdown,
    save_cover_selection,
)
from cutpoint_lab.models import Transcript, TranscriptSegment
from cutpoint_lab.paper_edit.review_html import render_review_html
from cutpoint_lab.plugin_runner import PluginExitCode, PluginResult, run_plugin
from cutpoint_lab.polish.copy_sheet import (
    COPY_STATUS_CONFIRMED,
    apply_copy_sheet,
    generate_copy_sheet_markdown,
)
from cutpoint_lab.polish.light_director import build_center_camera_plan
from cutpoint_lab.polish.orchestrator import (
    PolishError,
    PolishInputContext,
    PolishOrchestrator,
    _build_cover_spec_from_copy,
    _resolve_body_start_ms,
    _resolve_subtitle_size,
    prepend_cover_first_frame,
    resolve_cover_aspects,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _read_png_dimensions(png_path: Path) -> tuple[int, int]:
    header = png_path.read_bytes()[:24]
    if header[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError(f"非法 PNG 文件: {png_path}")
    return struct.unpack(">II", header[16:24])


def _extract_embedded_review_data(html_doc: str) -> dict:
    m = re.search(r'<script id="review-data" type="application/json">(.*?)</script>', html_doc, re.DOTALL)
    assert m is not None, "缺少 review-data JSON 载荷"
    return json.loads(m.group(1))


def _load_cover_templates_module():
    path = REPO_ROOT / "plugins" / "cover_engine" / "templates.py"
    spec = importlib.util.spec_from_file_location("talkcut_test_cover_templates", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class CoverTemplatesAndBriefTests(unittest.TestCase):
    def test_cover_brief_candidates_markdown_roundtrip_and_samples(self) -> None:
        segments = [
            {"id": "s1", "text": "我现在在交大超级交子孵化器，我们 AI Builder School 第四课 AI For Good 现场。"},
            {"id": "s2", "text": "AI 这么强，到底该解决什么问题？用 AI 做公益也能做成创业。"},
        ]
        brief = build_cover_brief_candidates(segments, project_title="AI for Good")
        self.assertEqual(brief["template"], DEFAULT_COVER_TEMPLATE)
        self.assertGreaterEqual(len(brief["main_title_options"]), 2)
        self.assertGreaterEqual(len(brief["scene_title_options"]), 2)
        self.assertIn("交大超级交子孵化器", brief["scene_title"])
        self.assertIn("AI Builder School", brief["scene_title"])
        self.assertIn("第四课 AI For Good", brief["scene_title"])
        self.assertIn("\n", brief["scene_title"])

        sample_uris = load_template_sample_data_uris(REPO_ROOT)
        self.assertIn("scene-dual-blue", sample_uris)
        self.assertIn("poster-cutout-blue", sample_uris)
        self.assertTrue(sample_uris["scene-dual-blue"].startswith("data:image/svg+xml;base64,"))

        with tempfile.TemporaryDirectory() as tmp:
            cut_dir = Path(tmp) / "cut_a"
            saved = save_cover_selection(
                cut_dir,
                {
                    "template": "poster-cutout-blue",
                    "headline": "AI 这么强",
                    "subhead": "到底该解决什么问题",
                    "scene_title": "AI 创新实验室 · Builder School\n第四课 专题实战",
                    "embed_first_frame": True,
                },
                brief=brief,
                repo_root=REPO_ROOT,
                confirmed=True,
            )
            md_text = Path(saved["cover_brief_md"]).read_text(encoding="utf-8")
            self.assertIn("`poster-cutout-blue`", md_text)
            self.assertIn("AI 创新实验室 · Builder School<br>第四课 专题实战", md_text)
            self.assertIn("样图预览", md_text)

            parsed = parse_cover_brief_markdown(md_text)
            self.assertEqual(parsed["template"], "poster-cutout-blue")
            self.assertEqual(parsed["headline"], "AI 这么强")
            self.assertEqual(parsed["subhead"], "到底该解决什么问题")
            self.assertEqual(parsed["scene_title"], "AI 创新实验室 · Builder School\n第四课 专题实战")
            self.assertTrue(parsed["embed_first_frame"])

            loaded = load_cover_selection(cut_dir)
            assert loaded is not None
            self.assertEqual(loaded["template"], "poster-cutout-blue")
            self.assertEqual(loaded["scene_title"], "AI 创新实验室 · Builder School\n第四课 专题实战")

    def test_resolve_cover_aspects_portrait_landscape_and_explicit(self) -> None:
        # 竖屏 9:16 / 9x16：默认仅出竖版封面，绝不浪费时间出横版 43/169
        self.assertEqual(resolve_cover_aspects("9:16", embed_first_frame=True), ["34", "916"])
        self.assertEqual(resolve_cover_aspects("9x16", embed_first_frame=True), ["34", "916"])
        self.assertEqual(resolve_cover_aspects("9:16", embed_first_frame=False), ["34"])
        self.assertEqual(resolve_cover_aspects("9x16", embed_first_frame=False), ["34"])
        self.assertEqual(resolve_cover_aspects("9x16", embed_first_frame=True, explicit_aspects="auto"), ["34", "916"])

        # 横屏 16:9 / 16x9：默认仅出横版封面，绝不出竖版 34/916
        self.assertEqual(resolve_cover_aspects("16:9", embed_first_frame=True), ["169", "43"])
        self.assertEqual(resolve_cover_aspects("16x9", embed_first_frame=False), ["169", "43"])
        self.assertEqual(resolve_cover_aspects("16x9", embed_first_frame=False, explicit_aspects="auto"), ["169", "43"])

        # 显式列表与 all
        self.assertEqual(
            resolve_cover_aspects("9:16", embed_first_frame=False, explicit_aspects="all"),
            ["34", "916", "43", "169"],
        )
        self.assertEqual(
            resolve_cover_aspects("9:16", embed_first_frame=True, explicit_aspects="34,43,169"),
            ["34", "43", "169"],
        )
        self.assertEqual(
            resolve_cover_aspects("16:9", embed_first_frame=False, explicit_aspects=["3:4", "16:9", "34"]),
            ["34", "169"],
        )

        with self.assertRaises(PolishError):
            resolve_cover_aspects("9:16", embed_first_frame=True, explicit_aspects="1x1")

    def test_brand_profile_config_compat_cover_section_and_subtitle_size_aliases(self) -> None:
        default_bp = default_brand_profile()
        self.assertEqual(validate_contract(default_bp, SCHEMA_BRAND_PROFILE), [])
        assert_no_secrets(default_bp)
        self.assertEqual(default_bp["cover"]["default_template"], "scene-dual-blue")
        self.assertTrue(default_bp["cover"]["embed_first_frame"])
        self.assertEqual(
            default_bp["cover"]["palette"],
            {
                "accent": "#4CE0FF",
                "text_primary": "#FFFFFF",
                "stroke": "#040912",
                "bg_dark": "#070F1D",
            },
        )
        self.assertEqual(default_bp["cover"]["default_scene_prefix"], "")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            brands_dir = root / "brands"
            cfg_path = root / "config.json"

            save_brand_profile(
                {
                    "display_name": "同事频道",
                    "identity": {"host_name": "林工", "channel_name": "工程周刊"},
                    "typography": {"subtitle_size_9_16": 68, "subtitle_size_16_9": 52},
                    "cover": {
                        "default_template": "poster-cutout-blue",
                        "embed_first_frame": False,
                        "palette": {"accent": "#FF8A00"},
                        "default_scene_prefix": "工程周刊 · 专栏",
                    },
                },
                brand_name="colleague-a",
                confirm=True,
                brands_dir=brands_dir,
            )
            save_brand_profile(
                {"display_name": "活跃频道"},
                brand_name="active-b",
                confirm=True,
                brands_dir=brands_dir,
            )

            # 仅写 default_brand 时正确生效
            atomic_write_json(cfg_path, {"default_brand": "colleague-a"})
            loaded_default = load_brand_profile(brands_dir=brands_dir, config_path=cfg_path)
            self.assertEqual(loaded_default["brand_id"], "colleague-a")
            self.assertEqual(loaded_default["typography"]["subtitle_size_9_16"], 68)
            self.assertEqual(loaded_default["typography"]["subtitle_size_9x16"], 68)
            self.assertEqual(loaded_default["typography"]["subtitle_size_16_9"], 52)
            self.assertEqual(loaded_default["typography"]["subtitle_size_16x9"], 52)
            self.assertEqual(loaded_default["cover"]["palette"]["accent"], "#FF8A00")
            self.assertEqual(loaded_default["cover"]["palette"]["text_primary"], "#FFFFFF")

            # active_brand 与 default_brand 共存时优先 active_brand
            atomic_write_json(cfg_path, {"default_brand": "colleague-a", "active_brand": "active-b"})
            loaded_active = load_brand_profile(brands_dir=brands_dir, config_path=cfg_path)
            self.assertEqual(loaded_active["brand_id"], "active-b")

        # orchestrator 字号解析兼容 subtitle_size_9x16 与 subtitle_size_9_16
        self.assertEqual(
            _resolve_subtitle_size({}, {"subtitle_size_9x16": 66}, is_portrait=True),
            66,
        )
        self.assertEqual(
            _resolve_subtitle_size({"subtitle_size_9_16": 70}, {"subtitle_size_9x16": 54}, is_portrait=True),
            70,
        )
        self.assertEqual(
            _resolve_subtitle_size({}, {"subtitle_size_16x9": 50}, is_portrait=False),
            50,
        )

    def test_cover_brief_generic_extraction_brand_profile_and_neutral_fallback(self) -> None:
        # 通用识别全新活动/学院/峰会，不依赖硬编码机构
        segments_event = [
            {"id": "s1", "text": "今天在清华经管学院，参加 Global AI Summit 第3期 商业落地现场。"},
            {"id": "s2", "text": "做产品先找真痛点，不要拿着锤子找钉子。"},
        ]
        brief_event = build_cover_brief_candidates(segments_event, project_title="产品增长")
        self.assertIn("清华经管学院", brief_event["scene_title"])
        self.assertIn("Global AI Summit", brief_event["scene_title"])
        self.assertIn("第3期 商业落地", brief_event["scene_title"])

        # 无品牌、普通口播：必须走中性兜底（零个人姓名污染）
        segments_plain = [{"id": "s1", "text": "今天聊聊团队怎么把交付节奏稳定下来。"}]
        brief_neutral = build_cover_brief_candidates(segments_plain, project_title="VID_20261203_100000")
        self.assertIn("现场分享", brief_neutral["scene_title"])
        self.assertIn("口播实录", brief_neutral["scene_title"])

        # 传入同事自定义 brand_profile：承接品牌前缀、默认模板与首帧偏好
        custom_bp = default_brand_profile("team-studio")
        custom_bp["identity"]["host_name"] = "陈老师"
        custom_bp["identity"]["channel_name"] = "架构实战派"
        custom_bp["cover"]["default_template"] = "poster-cutout-blue"
        custom_bp["cover"]["embed_first_frame"] = False
        custom_bp["cover"]["default_scene_prefix"] = "架构实战派 · 公开课"
        brief_brand = build_cover_brief_candidates(
            segments_plain,
            project_title="高并发复盘",
            brand_profile=custom_bp,
        )
        self.assertEqual(brief_brand["template"], "poster-cutout-blue")
        self.assertFalse(brief_brand["embed_first_frame"])
        self.assertEqual(brief_brand["scene_title"], "架构实战派 · 公开课\n高并发复盘")

    def test_cover_brief_and_review_html_source_orientation_landscape_vs_portrait(self) -> None:
        segments = [{"id": "s1", "text": "这是一段口播演示，讨论系统稳定性。"}]

        # 1) 横屏原片：cover_brief.md 给出输出画幅确认并往返落盘 target_aspect
        brief_land = build_cover_brief_candidates(
            segments,
            project_title="稳定性实战",
            source_orientation="landscape",
        )
        self.assertEqual(brief_land["source_orientation"], "landscape")
        self.assertTrue(brief_land["needs_aspect_confirmation"])
        self.assertEqual(brief_land["target_aspect"], "16:9")

        md_land = render_cover_brief_markdown(brief_land, repo_root=REPO_ROOT)
        self.assertIn("cover.target_aspect", md_land)
        self.assertIn("保持横屏", md_land)
        self.assertIn("导播改竖屏", md_land)

        parsed_land = parse_cover_brief_markdown(md_land.replace("| `16:9` |", "| `9:16` |"))
        self.assertEqual(parsed_land["target_aspect"], "9:16")

        with tempfile.TemporaryDirectory() as tmp:
            cut_dir = Path(tmp) / "cut_land"
            saved = save_cover_selection(
                cut_dir,
                {
                    "template": "scene-dual-blue",
                    "headline": "系统稳定性",
                    "subhead": "核心拆解",
                    "scene_title": "现场分享",
                    "embed_first_frame": True,
                    "source_orientation": "landscape",
                    "target_aspect": "16:9",
                },
                brief=brief_land,
                repo_root=REPO_ROOT,
            )
            loaded = load_cover_selection(cut_dir)
            assert loaded is not None
            self.assertEqual(loaded["target_aspect"], "16:9")
            self.assertEqual(loaded["source_orientation"], "landscape")
            self.assertIn("cover.target_aspect", Path(saved["cover_brief_md"]).read_text(encoding="utf-8"))

        # 2) 竖屏原片：自动锁定 9:16，不输出冗余画幅选择
        brief_port = build_cover_brief_candidates(
            segments,
            project_title="稳定性实战",
            source_orientation="portrait",
        )
        self.assertEqual(brief_port["source_orientation"], "portrait")
        self.assertFalse(brief_port["needs_aspect_confirmation"])
        self.assertEqual(brief_port["target_aspect"], "9:16")
        md_port = render_cover_brief_markdown(brief_port, repo_root=REPO_ROOT)
        self.assertNotIn("cover.target_aspect", md_port)

        # 3) Gate 1 review.html 渲染横/竖屏差异 + 内联 JS 语法校验
        transcript = Transcript(
            source_video="demo.mp4",
            duration_ms=4000,
            selected_segment_ids=["s1"],
            segments=[TranscriptSegment(id="s1", start_ms=0, end_ms=4000, text="这是一段口播演示。", tokens=[])],
        )
        html_land = render_review_html(transcript, [{"id": "s1", "checked": True}], cover_brief=brief_land)
        data_land = _extract_embedded_review_data(html_land)
        self.assertEqual(data_land["cover_brief"]["source_orientation"], "landscape")
        self.assertTrue(data_land["cover_brief"]["needs_aspect_confirmation"])
        self.assertEqual(data_land["cover_brief"]["target_aspect"], "16:9")
        self.assertIn('id="cover-aspect-group"', html_land)
        self.assertIn("保持横屏 16:9", html_land)
        self.assertIn("导播改竖屏 9:16", html_land)

        html_port = render_review_html(transcript, [{"id": "s1", "checked": True}], cover_brief=brief_port)
        data_port = _extract_embedded_review_data(html_port)
        self.assertEqual(data_port["cover_brief"]["source_orientation"], "portrait")
        self.assertFalse(data_port["cover_brief"]["needs_aspect_confirmation"])
        self.assertEqual(data_port["cover_brief"]["target_aspect"], "9:16")

    def test_gate1_review_html_embeds_cover_brief_panel(self) -> None:
        transcript = Transcript(
            source_video="demo.mp4",
            duration_ms=5000,
            selected_segment_ids=["s1"],
            segments=[
                TranscriptSegment(
                    id="s1",
                    start_ms=0,
                    end_ms=5000,
                    text="交大超级交子孵化器第四课 AI For Good",
                    tokens=[],
                )
            ],
        )
        brief = build_cover_brief_candidates(transcript.segments, project_title="AI for Good")
        brief["sample_data_uris"] = load_template_sample_data_uris(REPO_ROOT)

        html_with = render_review_html(transcript, [{"id": "s1", "checked": True}], cover_brief=brief)
        self.assertIn('id="cover-panel"', html_with)
        self.assertIn('id="cover-scene-title"', html_with)
        self.assertIn("cover_selection", html_with)
        self.assertIn("scene-dual-blue", html_with)
        self.assertIn("poster-cutout-blue", html_with)

        # 未传 cover_brief 时保持向后兼容
        html_without = render_review_html(transcript, [{"id": "s1", "checked": True}])
        self.assertIn('"cover_brief":null', html_without)

    def test_cover_templates_palette_precedence(self) -> None:
        tpl_mod = _load_cover_templates_module()
        # 1) 默认蓝白基线
        p_def = tpl_mod._resolve_palette({}, None)
        self.assertEqual(p_def["accent"], (76, 224, 255))
        self.assertEqual(p_def["bg_dark"], (7, 15, 29))

        # 2) brand_profile.cover.palette 零代码换配色（不受 brand_profile.palette 字幕金影响）
        brand = default_brand_profile("orange-brand")
        brand["palette"]["accent"] = "#E5A84B"
        brand["cover"]["palette"] = {
            "accent": "#FF6B35",
            "text_primary": "#FFFDF7",
            "stroke": "#120A07",
            "bg_dark": "#1A0F0A",
        }
        p_brand = tpl_mod._resolve_palette({}, brand)
        self.assertEqual(p_brand["accent"], (255, 107, 53))
        self.assertEqual(p_brand["bg_dark"], (26, 15, 10))
        self.assertNotEqual(p_brand["accent_soft"], tpl_mod.DEFAULT_BLUE_WHITE_PALETTE["accent_soft"])

        # 3) cover_spec.palette 优先级最高
        p_spec = tpl_mod._resolve_palette({"palette": {"accent": "#22C55E"}}, brand)
        self.assertEqual(p_spec["accent"], (34, 197, 94))
        self.assertEqual(p_spec["bg_dark"], (26, 15, 10))

    def test_build_cover_spec_preserves_gate2_explicit_blank_over_gate1(self) -> None:
        brand = default_brand_profile("test")
        gate1_sel = {
            "template": "scene-dual-blue",
            "headline": "旧主标",
            "subhead": "Gate1旧副标",
            "scene_title": "Gate1旧场景\n第二行",
            "embed_first_frame": True,
        }
        # Gate 2 显式留空 "" 或 [留空] 时，绝不回填 Gate 1 旧值
        spec_blank = _build_cover_spec_from_copy(
            {"headline": "新主标", "subhead": "", "scene_title": ""},
            compiled_spec={"title": "新主标", "subtitle": "不应回填"},
            theme={"title": "主题", "subtitle": "主题副标"},
            brand_profile=brand,
            project_id="demo",
            cover_selection=gate1_sel,
        )
        self.assertEqual(spec_blank["headline"], "新主标")
        self.assertEqual(spec_blank["subhead"], "")
        self.assertEqual(spec_blank["scene_title"], "")
        self.assertEqual(spec_blank["small_lines"], [])

        # key 缺失时才正常回退 Gate 1
        spec_inherit = _build_cover_spec_from_copy(
            {"headline": "新主标"},
            compiled_spec={"title": "新主标"},
            theme={"title": "主题"},
            brand_profile=brand,
            project_id="demo",
            cover_selection=gate1_sel,
        )
        self.assertEqual(spec_inherit["subhead"], "Gate1旧副标")
        self.assertEqual(spec_inherit["scene_title"], "Gate1旧场景\n第二行")

    def test_resolve_body_start_ms_priority_and_chronological_chapters(self) -> None:
        # 1) 显式 body_start_ms（含 0）优先级高于 reorder 证据
        handoff_reorder = {"cuts": [{"kind": "reorder", "timeline_ms": 11_000}]}
        self.assertEqual(
            _resolve_body_start_ms(
                120_000,
                [{"title": "开场", "start_ms": 0, "end_ms": 11_000}, {"title": "正文", "start_ms": 11_000, "end_ms": 120_000}],
                [],
                handoff=handoff_reorder,
                style_state={"body_start_ms": 0},
            ),
            0,
        )

        # 2) 普通顺叙分章（含易误触「序」字的标题如「排序算法」「程序架构」）不误判冷开场，返回 0
        for ch1_title in ("背景现状", "核心问题", "排序算法", "程序架构", "工作顺序"):
            self.assertEqual(
                _resolve_body_start_ms(
                    120_000,
                    [
                        {"title": ch1_title, "start_ms": 0, "end_ms": 20_000},
                        {"title": "实战落地", "start_ms": 20_000, "end_ms": 120_000},
                    ],
                    [],
                ),
                0,
                msg=f"普通顺叙首章 {ch1_title!r} 不应触发冷开场延迟",
            )

        # 3) 明确标注序言/引言/opening 的首章仍按原逻辑返回第 2 章起点
        for ch1_title in ("序", "序言", "引言", "引子", "开场金句", "Opening Hook"):
            self.assertEqual(
                _resolve_body_start_ms(
                    120_000,
                    [
                        {"title": ch1_title, "start_ms": 0, "end_ms": 12_000},
                        {"title": "正文", "start_ms": 12_000, "end_ms": 120_000},
                    ],
                    [],
                ),
                12_000,
            )

    def test_render_libass_missing_and_first_frame_matching_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            polish_dir = root / "polish"
            polish_dir.mkdir(parents=True, exist_ok=True)
            handoff_path = root / "handoff.json"
            video_path = root / "edited.mp4"
            video_path.write_bytes(b"source-video-bytes")
            final_video_path = polish_dir / "final.mp4"
            final_video_path.write_bytes(b"rendered-final-v1")
            backdrop_png = polish_dir / "work" / "backdrop.png"
            ass_path = polish_dir / "work" / "styled.ass"
            backdrop_png.parent.mkdir(parents=True, exist_ok=True)
            backdrop_png.write_bytes(b"png")
            ass_path.write_text("[Script Info]\n", encoding="utf-8")

            handoff = {
                "schema_version": "talkcut.handoff/v1",
                "mode": "from_talkcut",
                "project_id": "guard-demo",
                "cut_name": "default",
                "source": {"path": "src.mp4", "duration_ms": 10000, "width": 1080, "height": 1920, "fps": 30.0},
                "edited": {"video_rel_path": "edited.mp4", "duration_ms": 10000, "width": 1080, "height": 1920, "fps": 30.0},
                "theme": {"title": "稳定性实践", "subtitle": ""},
                "speakers": [{"speaker_id": "spk_0", "label": "主讲", "total_ms": 10000, "ratio": 1.0}],
                "chapters": [{"chapter_id": "ch_01", "index": 1, "title": "正文", "start_ms": 0, "end_ms": 10000}],
                "quotes": [],
                "segments": [{"id": "s1", "start_ms": 0, "end_ms": 4000, "text": "核心内容"}],
                "source_spans": [],
                "cuts": [],
                "cuts_ms": [],
                "qc": {},
            }
            atomic_write_json(handoff_path, handoff)
            atomic_write_json(
                polish_dir / "polish_spec.json",
                {
                    "clip_id": "default",
                    "project_id": "guard-demo",
                    "cut_name": "default",
                    "style_pack": "dense-knowledge-v2",
                    "title": "稳定性实践",
                    "subtitle": "",
                    "descriptor": "",
                    "footer": "",
                    "chapters": handoff["chapters"],
                    "cover": {"headline": "稳定性实践", "subhead": "", "scene_title": "", "embed_first_frame": True},
                    "font_sizes": {"title": 62, "caption": 62},
                },
            )
            cam_plan = build_center_camera_plan((1080, 1920), 10000, target_aspect="9:16")
            cam_plan_path = atomic_write_json(polish_dir / "camera_plan.json", cam_plan)

            ctx = PolishInputContext(
                mode="from_handoff",
                project_id="guard-demo",
                cut_name="default",
                project_dir=root,
                polish_dir=polish_dir,
                handoff_path=handoff_path,
                handoff_sha256="a" * 64,
                video_path=video_path,
                video_sha256="b" * 64,
                srt_path=None,
                srt_sha256=None,
                width=1080,
                height=1920,
                fps=30.0,
                duration_ms=10000,
                has_audio=False,
                speed=1.0,
                source_video_path=None,
                source_spans=[],
                cuts=[],
                cuts_ms=[],
                chapters=list(handoff["chapters"]),
                quotes=[],
                speakers=list(handoff["speakers"]),
                segments=list(handoff["segments"]),
                theme=dict(handoff["theme"]),
                upstream_qc={},
                handoff=handoff,
            )
            sidecars = {
                "brand_profile": default_brand_profile("guard-demo"),
                "overlay_spec": {},
                "overlay_spec_path": None,
                "camera_plan": cam_plan,
                "camera_plan_path": cam_plan_path,
                "broll_plan": None,
                "broll_plan_path": None,
                "multicam_plan": None,
                "sfx_plan": None,
                "sfx_plan_path": None,
                "bgm_path": None,
                "bgm_explicit": False,
                "style_state": None,
                "style_state_path": None,
                "skipped_reasons": {},
                "warnings": [],
            }

            def _fake_qc(target: Path, **_kw):
                return {
                    "status": "pass",
                    "checked_at": "2026-12-03T00:00:00Z",
                    "decode_ok": True,
                    "audio_lufs_ok": True,
                    "true_peak_ok": True,
                    "audio_measurement_failed": False,
                    "audio_qc_status": "no_audio",
                    "is_silence": False,
                    "color_bt709_ok": True,
                    "measured_lufs": None,
                    "measured_true_peak_dbtp": None,
                    "video_info": {
                        "has_audio": False,
                        "duration_ms": 10000,
                        "width": 1080,
                        "height": 1920,
                        "fps": 30.0,
                        "bitrate_kbps": 1200,
                        "file_size_bytes": target.stat().st_size,
                        "codec": "h264",
                        "color_space": "bt709",
                    },
                    "warnings": [],
                }

            # 场景 A：缺失 libass + 首帧缺少同方向 916 母版（仅返回 34 与 169）→ 拦截假绿且绝不混图压首帧
            cov34 = polish_dir / "covers" / "cover_34.png"
            cov169 = polish_dir / "covers" / "cover_169.png"
            cov34.parent.mkdir(parents=True, exist_ok=True)
            cov34.write_bytes(b"png34")
            cov169.write_bytes(b"png169")
            captured_aspects: list[list[str]] = []

            def _plugin_missing_916(plugin_name, _args, *, input_payload, output_path, **_kw):
                if plugin_name == "cover_engine":
                    captured_aspects.append(list(input_payload.get("aspects") or []))
                    return PluginResult(
                        ok=True,
                        plugin_name="cover_engine",
                        exit_code=0,
                        exit_category=PluginExitCode.OK,
                        duration_ms=1,
                        output_path=output_path,
                        output_data={
                            "data": {
                                "covers": {
                                    "34": {"cover_path": str(cov34)},
                                    "169": {"cover_path": str(cov169)},
                                }
                            }
                        },
                    )
                return None

            orch = PolishOrchestrator(repo_root=REPO_ROOT)
            with (
                mock.patch("cutpoint_lab.polish.orchestrator.load_polish_input_context", return_value=(ctx, sidecars)),
                mock.patch("cutpoint_lab.polish.orchestrator.cut_write_lock", side_effect=lambda *_a, **_k: nullcontext(None)),
                mock.patch("cutpoint_lab.polish.orchestrator._ffmpeg_supports_filter", return_value=False),
                mock.patch("cutpoint_lab.polish.orchestrator.run_machine_qc", side_effect=_fake_qc) as qc_mock_a,
                mock.patch("cutpoint_lab.polish.orchestrator.prepend_cover_first_frame") as prepend_mock_a,
                mock.patch.object(orch, "_is_stage_cache_hit", side_effect=lambda _s, st, _sig, _f: st in {"visual_ass", "final_composite"}),
                mock.patch.object(orch, "_try_run_plugin", side_effect=_plugin_missing_916),
            ):
                res_a = orch.render(
                    handoff_path,
                    aspect="9:16",
                    framing="center",
                    style="dense-knowledge-v2",
                    encoder="libx264",
                    skip_cover=False,
                    cover_first_frame=True,
                    skip_review_board=True,
                    allow_unconfirmed_copy=True,
                    allow_unconfirmed_bgm=True,
                    disable_sfx=True,
                    disable_track_b=True,
                )
                prepend_mock_a.assert_not_called()
                qc_mock_a.assert_called_once()

            self.assertEqual(captured_aspects, [["34", "916"]])
            manifest_a = res_a["manifest"]
            self.assertEqual(validate_contract(manifest_a, SCHEMA_POLISH_MANIFEST), [])
            self.assertFalse(manifest_a["qc"]["delivery_checklist"]["subtitles_burned"])
            self.assertEqual(manifest_a["qc"]["machine_qc"]["status"], "fail")
            self.assertFalse(manifest_a["qc"]["delivery_checklist"]["cover_first_frame_ok"])

            # 场景 B：有 libass + 匹配 916 母版 → 压制首帧并二次跑 run_machine_qc 刷新 final_video SHA
            cov916 = polish_dir / "covers" / "cover_916.png"
            cov916.write_bytes(b"png916")

            def _plugin_with_916(plugin_name, _args, *, input_payload, output_path, **_kw):
                if plugin_name == "cover_engine":
                    return PluginResult(
                        ok=True,
                        plugin_name="cover_engine",
                        exit_code=0,
                        exit_category=PluginExitCode.OK,
                        duration_ms=1,
                        output_path=output_path,
                        output_data={
                            "data": {
                                "covers": {
                                    "34": {"cover_path": str(cov34)},
                                    "916": {"cover_path": str(cov916)},
                                }
                            }
                        },
                    )
                return None

            def _fake_prepend(vpath: Path, cover_path: Path, **_kw):
                self.assertEqual(cover_path, cov916)
                vpath.write_bytes(b"rendered-final-with-first-frame-v2")
                return {
                    "embedded": True,
                    "duration_s": 0.10,
                    "sha256": file_sha256(vpath),
                    "file_size_bytes": vpath.stat().st_size,
                }

            with (
                mock.patch("cutpoint_lab.polish.orchestrator.load_polish_input_context", return_value=(ctx, sidecars)),
                mock.patch("cutpoint_lab.polish.orchestrator.cut_write_lock", side_effect=lambda *_a, **_k: nullcontext(None)),
                mock.patch("cutpoint_lab.polish.orchestrator._ffmpeg_supports_filter", return_value=True),
                mock.patch("cutpoint_lab.polish.orchestrator.run_machine_qc", side_effect=_fake_qc) as qc_mock_b,
                mock.patch("cutpoint_lab.polish.orchestrator.prepend_cover_first_frame", side_effect=_fake_prepend) as prepend_mock_b,
                mock.patch.object(orch, "_is_stage_cache_hit", side_effect=lambda _s, st, _sig, _f: st in {"visual_ass", "final_composite"}),
                mock.patch.object(orch, "_try_run_plugin", side_effect=_plugin_with_916),
            ):
                res_b = orch.render(
                    handoff_path,
                    aspect="9:16",
                    framing="center",
                    style="dense-knowledge-v2",
                    encoder="libx264",
                    skip_cover=False,
                    cover_first_frame=True,
                    skip_review_board=True,
                    allow_unconfirmed_copy=True,
                    allow_unconfirmed_bgm=True,
                    disable_sfx=True,
                    disable_track_b=True,
                )
                prepend_mock_b.assert_called_once()
                self.assertEqual(qc_mock_b.call_count, 2, "首帧压制后必须立即补跑一次 run_machine_qc")

            manifest_b = res_b["manifest"]
            self.assertTrue(manifest_b["qc"]["delivery_checklist"]["subtitles_burned"])
            self.assertTrue(manifest_b["qc"]["delivery_checklist"]["cover_first_frame_ok"])
            self.assertEqual(manifest_b["qc"]["machine_qc"]["status"], "pass")
            self.assertEqual(
                manifest_b["outputs"]["final_video"]["sha256"],
                file_sha256(final_video_path),
            )
            self.assertTrue(manifest_b["outputs"]["final_video"]["cover_first_frame_embedded"])

    def test_copy_sheet_roundtrips_cover_template_and_multiline_scene_title(self) -> None:
        spec = {
            "project_id": "demo",
            "cut_name": "ai-plan",
            "title": "AI for Good",
            "subtitle": "专题实录第四课",
            "chapters": [{"title": "开场", "start_ms": 0, "end_ms": 10000}],
            "cover": {
                "template": "scene-dual-blue",
                "headline": "AI 这么强",
                "subhead": "到底该解决什么问题",
                "scene_title": "AI 创新实验室 · Builder School\n第四课 专题实战",
                "badge": "",
            },
            "palette": {"accent_color": "#4CE0FF", "reason": "蓝白品牌色"},
            "font_sizes": {"title": 62, "subtitle": 54, "caption": 62},
        }
        md = generate_copy_sheet_markdown(spec, status=COPY_STATUS_CONFIRMED)
        self.assertIn("cover.template", md)
        self.assertIn("cover.scene_title", md)
        self.assertIn("AI 创新实验室 · Builder School<br>第四课 专题实战", md)

        with tempfile.TemporaryDirectory() as tmp:
            spec_p = Path(tmp) / "polish_spec.json"
            sheet_p = Path(tmp) / "画面文字编订.md"
            spec_p.write_text(json.dumps(spec, ensure_ascii=False, indent=2), encoding="utf-8")
            sheet_p.write_text(md, encoding="utf-8")
            applied = apply_copy_sheet(spec_p, sheet_p, approval="用户确认")
            self.assertTrue(applied["ok"], msg=f"copy_sheet 应用失败: {applied}")
            compiled = json.loads(Path(applied["compiled_path"]).read_text(encoding="utf-8"))
            cov = compiled["cover"]
            self.assertEqual(cov["template"], "scene-dual-blue")
            self.assertEqual(cov["scene_title"], "AI 创新实验室 · Builder School\n第四课 专题实战")

            # Gate 2 显式填 [留空] 应编译为空字符串 ""
            md_blank = md.replace("到底该解决什么问题", "[留空]").replace(
                "AI 创新实验室 · Builder School<br>第四课 专题实战", "[留空]"
            )
            sheet_p.write_text(md_blank, encoding="utf-8")
            applied_blank = apply_copy_sheet(spec_p, sheet_p, approval="清空副标与场景")
            compiled_blank = json.loads(Path(applied_blank["compiled_path"]).read_text(encoding="utf-8"))
            self.assertEqual(compiled_blank["cover"]["subhead"], "")
            self.assertEqual(compiled_blank["cover"]["scene_title"], "")

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("uv"), "需要 ffmpeg 与 uv 运行隔离 cover_engine 插件")
    def test_dual_cover_templates_and_first_frame_prepend(self) -> None:
        ffmpeg = shutil.which("ffmpeg")
        assert ffmpeg is not None
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            src_png = tmp_dir / "portrait_src.png"
            cutout_png = tmp_dir / "cutout.png"
            video_mp4 = tmp_dir / "clip.mp4"

            subprocess.run(
                [ffmpeg, "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=720x1280:duration=0.1", "-frames:v", "1", str(src_png)],
                check=True,
                capture_output=True,
            )
            subprocess.run(
                [ffmpeg, "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=0x4CE0FF@0.9:s=480x720:d=0.1", "-frames:v", "1", "-pix_fmt", "rgba", str(cutout_png)],
                check=True,
                capture_output=True,
            )

            # 1) 默认模板 scene-dual-blue（含 9:16 无黑边首帧母版 + 两行场景标题 + brand_profile 自定义配色）
            out_a = tmp_dir / "out_a"
            custom_brand = default_brand_profile("custom-accent")
            custom_brand["cover"]["palette"]["accent"] = "#FF8A00"
            res_a = run_plugin(
                "cover_engine",
                [],
                input_payload={
                    "action": "render_covers",
                    "source_image_path": str(src_png),
                    "out_dir": str(out_a),
                    "aspects": ["34", "916", "169"],
                    "brand_profile": custom_brand,
                    "cover_spec": {
                        "template": "scene-dual-blue",
                        "scene_title": "AI 创新实验室 · Builder School\n第四课 专题实战",
                        "accent_lines": ["AI 这么强"],
                        "small_lines": ["到底该解决什么问题"],
                    },
                },
                output_path=tmp_dir / "res_a.json",
                repo_root=REPO_ROOT,
            )
            self.assertTrue(res_a.ok, msg=f"scene-dual-blue 失败: {res_a.error}\n{res_a.stderr}")
            assert res_a.output_data is not None
            self.assertEqual(res_a.output_data["mode"], "template:scene-dual-blue")
            self.assertEqual(_read_png_dimensions(Path(res_a.output_data["covers"]["34"]["cover_path"])), (1080, 1440))
            self.assertEqual(_read_png_dimensions(Path(res_a.output_data["covers"]["916"]["cover_path"])), (1080, 1920))
            self.assertEqual(_read_png_dimensions(Path(res_a.output_data["covers"]["169"]["cover_path"])), (1920, 1080))

            # 2) 备选模板 poster-cutout-blue（抠图海报）
            out_e = tmp_dir / "out_e"
            res_e = run_plugin(
                "cover_engine",
                [],
                input_payload={
                    "action": "render_covers",
                    "source_image_path": str(src_png),
                    "cutout_image_path": str(cutout_png),
                    "out_dir": str(out_e),
                    "aspects": ["34", "169"],
                    "brand_profile": custom_brand,
                    "cover_spec": {
                        "template": "poster-cutout-blue",
                        "scene_title": "AI 创新实验室 · Builder School\n第四课 专题实战",
                        "small_lines": ["AI 时代最关键", "比解法更重要"],
                        "accent_lines": ["选对问题"],
                        "evidence_image_path": str(src_png),
                    },
                },
                output_path=tmp_dir / "res_e.json",
                repo_root=REPO_ROOT,
            )
            self.assertTrue(res_e.ok, msg=f"poster-cutout-blue 失败: {res_e.error}\n{res_e.stderr}")
            assert res_e.output_data is not None
            self.assertEqual(res_e.output_data["mode"], "template:poster-cutout-blue")
            self.assertEqual(_read_png_dimensions(Path(res_e.output_data["covers"]["34"]["cover_path"])), (1080, 1440))
            self.assertEqual(_read_png_dimensions(Path(res_e.output_data["covers"]["169"]["cover_path"])), (1920, 1080))

            # 3) 首帧压制：将 9:16 封面压入 0.8s 竖屏测试视频第 1 帧并验证无解码错误
            subprocess.run(
                [
                    ffmpeg, "-y", "-v", "error",
                    "-f", "lavfi", "-i", "color=c=black:s=540x960:r=25:d=0.8",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=0.8",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                    str(video_mp4),
                ],
                check=True,
                capture_output=True,
            )
            ff_res = prepend_cover_first_frame(
                video_mp4,
                Path(res_a.output_data["covers"]["916"]["cover_path"]),
                duration_s=0.12,
                encoder="libx264",
                ffmpeg_bin=ffmpeg,
            )
            self.assertTrue(ff_res["embedded"])
            subprocess.run([ffmpeg, "-v", "error", "-xerror", "-i", str(video_mp4), "-f", "null", "-"], check=True)


if __name__ == "__main__":
    unittest.main()
