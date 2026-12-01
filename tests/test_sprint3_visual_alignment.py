"""Sprint 3 视觉像素级 1:1 复刻修复包 A 定向快测。

覆盖全部 5 项硬核修复：
1. 顶部朝白金色章节进度条全宽对称 + 醒目清晰 + 冷开场进度归零；
2. 顶标 1:1 复刻（无框暖白粗衬线双行顶标 + 右对齐细副标 + 进正片延迟 0.6s + 副标履历净化）；
3. 字幕 1:1 复刻（居中对称 MarginL/R=72 + 纯白 88px/70px 粗体 + 冷开场 Track B suppress_ranges 让位）；
4. 字幕精校器跨字抢改重复清理 + 合法词白名单零误伤；
5. 9:16 切镜闪跳/左移双根因治理（同机位三脚架中位数锁 + 59.94fps 真实视频帧边界 PTS 吸附）。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any
import unittest

from cutpoint_lab.brand_profile import default_brand_profile
from cutpoint_lab.contracts import SCHEMA_STYLE_PACK, validate_contract
from cutpoint_lab.plugin_runner import run_plugin
from cutpoint_lab.polish.orchestrator import (
    PolishInputContext,
    _extract_track_b_suppress_ranges,
    _looks_like_personal_bio,
    _resolve_editorial_top_subtitle,
    build_single_pass_filtergraph,
    snap_camera_plan_cuts_to_frames,
    stabilize_camera_plan_tripod_lock,
)
from cutpoint_lab.polish.subtitle_polisher import polish_subtitles
from cutpoint_lab.style_pack import resolve_effective_plan

REPO_ROOT = Path(__file__).resolve().parents[1]
VISUAL_ASS_DIR = REPO_ROOT / "plugins" / "visual_ass"
if str(VISUAL_ASS_DIR) not in sys.path:
    sys.path.insert(0, str(VISUAL_ASS_DIR))

from ass_builder import build_ass, normalize_visible_chapters_for_progress_bar  # noqa: E402
from plate import compute_progress_backing_strip_box, resolve_layout  # noqa: E402


def _has_uv() -> bool:
    return shutil.which("uv") is not None


def _inspect_png_with_plugin_pillow(
    png_path: Path,
    *,
    cache_root: Path,
    inspect_script: str,
) -> dict[str, Any]:
    env = dict(os.environ)
    env["UV_PROJECT_ENVIRONMENT"] = str(cache_root / "venvs" / "visual_ass-sprint3-test")
    proc = subprocess.run(
        [
            "uv",
            "run",
            "--project",
            str(VISUAL_ASS_DIR),
            "--no-dev",
            "python",
            "-c",
            inspect_script,
            str(png_path),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"Pillow 像素校验失败: stderr={proc.stderr}\nstdout={proc.stdout}")
    return json.loads(proc.stdout.strip())


class Sprint3VisualAlignmentTests(unittest.TestCase):
    """Sprint 3 视觉对齐与镜头稳定 9 项回归用例（纯 unittest，零 pytest 运行时依赖）。"""

    def setUp(self) -> None:
        self._tmp_dir = tempfile.TemporaryDirectory(prefix="talkcut_sprint3_visual_")
        self.tmp_path = Path(self._tmp_dir.name)

    def tearDown(self) -> None:
        self._tmp_dir.cleanup()

    # ============ 1. 顶部朝白金色章节进度条全宽对称 + 冷开场归零 ============

    def test_sprint3_progress_bar_portrait_full_width_symmetric_not_chopped_by_right_dock(self) -> None:
        """9:16 顶部区域严禁受 x_max=0.85 砍宽：必须全宽居中 x=40..1040 (w=1000, center=540)、高 76px、亮金 8px、40px 清晰标签。"""

        tmp_path = self.tmp_path
        plan = resolve_effective_plan(
            scene="multi-person-interview",
            pack_id="signature-interview-v1",
            brand_profile=default_brand_profile(),
        )
        safe_area = plan["visual"]["safe_area_9_16"]
        self.assertAlmostEqual(safe_area["x_max"], 0.85, places=6)

        layout = resolve_layout("portrait_full", safe_area_9_16=safe_area)
        self.assertEqual(layout.nav_x_left, 40)
        self.assertEqual(layout.nav_x_right, 1040)
        self.assertEqual(layout.nav_x_right - layout.nav_x_left, 1000)
        self.assertAlmostEqual((layout.nav_x_left + layout.nav_x_right) / 2.0, 540.0, places=6)
        self.assertEqual(layout.nav_bar_h, 8)

        bx0, by0, bx1, by1 = compute_progress_backing_strip_box(layout)
        strip_w = bx1 - bx0
        strip_h = by1 - by0
        self.assertLessEqual(bx0, 40)
        self.assertGreaterEqual(bx1, 1040)
        self.assertAlmostEqual((bx0 + bx1) / 2.0, 540.0, places=6)
        self.assertGreaterEqual(strip_w, 1000)
        self.assertEqual(strip_h, 76)

        # 16:9 同步保持全宽对称
        layout_169 = resolve_layout("landscape_169")
        self.assertAlmostEqual((layout_169.nav_x_left + layout_169.nav_x_right) / 2.0, 960.0, places=6)
        self.assertGreaterEqual(layout_169.nav_x_right - layout_169.nav_x_left, 1700)

        # ASS 构建校验：40px 标签 + 亮金 #F5C451 (&H0051C4F5) + 深灰 0.62 衬底 (\1a&H61&)
        ass_path = tmp_path / "portrait.ass"
        chapters = [
            {"title": "学业路径", "short_title": "学业路径", "start_ms": 0, "end_ms": 20000},
            {"title": "AI时代教育", "short_title": "AI时代", "start_ms": 20000, "end_ms": 40000},
            {"title": "选择与自由", "short_title": "选择自由", "start_ms": 40000, "end_ms": 60000},
        ]
        segments = [
            {"start_ms": 1000, "end_ms": 4000, "text": "孩子未来的核心竞争力是什么"},
            {"start_ms": 21000, "end_ms": 25000, "text": "AI时代学历还重要吗"},
        ]
        res = build_ass(
            ass_path,
            segments=segments,
            layout_mode="portrait_full",
            chapters=chapters,
            duration_ms=60000,
            typography=plan["typography"],
            scrim_enabled=False,
            progress_bar_enabled=True,
            progress_bar_style="chaobai_gold",
            progress_bar_appear_section="opening",
            safe_area_9_16=safe_area,
        )
        ass_text = ass_path.read_text(encoding="utf-8")
        self.assertTrue(res["progress_bar_enabled"])
        # Layer 0 深灰半透明衬底 alpha≈0.62 (\1a&H61&) 全宽对称居中，背景条高 76px
        self.assertIn(r"\1a&H61&", ass_text)
        self.assertIn(f"\\pos({bx0},{by0})", ass_text)
        self.assertIn(f"m 0 0 l {strip_w} 0 {strip_w} 76 0 76", ass_text)
        # 亮金 #F5C451 -> BGR &H51C4F5&，激活章 100% 不透明 (\1a&H00&)
        self.assertIn("&H51C4F5&", ass_text)
        self.assertIn("Style: Nav,", ass_text)
        self.assertIn(",40,", next(ln for ln in ass_text.splitlines() if ln.startswith("Style: Nav,")))
        self.assertIn(r"\1a&H00&", ass_text)

        # 超长章节名（6 个章节 + 较长标题）自动微缩绝不抛溢出异常且不裁断
        long_chapters = [
            {"title": f"深度探讨主题第{i}章", "short_title": f"深度主题{i}号", "start_ms": i * 10000, "end_ms": (i + 1) * 10000}
            for i in range(6)
        ]
        ass_long = tmp_path / "portrait_long.ass"
        res_long = build_ass(
            ass_long,
            segments=segments,
            layout_mode="portrait_full",
            chapters=long_chapters,
            duration_ms=60000,
            typography=plan["typography"],
            progress_bar_enabled=True,
            progress_bar_style="chaobai_gold",
            safe_area_9_16=safe_area,
        )
        self.assertGreater(res_long["nav_event_count"], 0)
        long_text = ass_long.read_text(encoding="utf-8")
        self.assertIn("深度主题0号", long_text)

    def test_sprint3_progress_bar_cold_open_starts_at_zero_not_full(self) -> None:
        """进正片时第 1 格进度条永远从 0% 平滑推进，彻底修复冷开场被当成第 1 章导致一出现就满格的 Bug。"""

        tmp_path = self.tmp_path
        # 场景 A：冷开场被单独切为第 1 章（end_ms == body_start_ms）
        chapters_with_cold = [
            {"title": "冷开场金句", "short_title": "开场引子", "start_ms": 0, "end_ms": 10000},
            {"title": "学历与能力", "short_title": "学历能力", "start_ms": 10000, "end_ms": 30000},
            {"title": "AI时代转向", "short_title": "AI转向", "start_ms": 30000, "end_ms": 60000},
        ]
        visible_a, dropped_a = normalize_visible_chapters_for_progress_bar(
            chapters_with_cold,
            appear_section="body",
            body_start_ms=10000,
            duration_ms=60000,
        )
        self.assertEqual(dropped_a, 1)
        self.assertEqual(len(visible_a), 2)
        self.assertEqual([c["short_title"] for c in visible_a], ["学历能力", "AI转向"])
        self.assertEqual(visible_a[0]["start_ms"], 10000)
        self.assertEqual(visible_a[0]["end_ms"], 30000)

        ass_a = tmp_path / "cold_open_a.ass"
        build_ass(
            ass_a,
            segments=[{"start_ms": 12000, "end_ms": 15000, "text": "进入正片第一句"}],
            layout_mode="portrait_full",
            chapters=chapters_with_cold,
            duration_ms=60000,
            progress_bar_enabled=True,
            progress_bar_style="chaobai_gold",
            progress_bar_appear_section="body",
            body_start_ms=10000,
        )
        text_a = ass_a.read_text(encoding="utf-8")
        self.assertNotIn("开场引子", text_a)
        self.assertIn("学历能力", text_a)
        # 首格在 0:00:10.00 刚出现时通过 \clip(40,y,40,y2)\t(0,20000,\clip(40,y,536,y2)) 从精确 0% 平滑推进到 100%
        first_clip = re.search(
            r"Dialogue: 2,0:00:10\.00,0:00:30\.00,Nav,.*?\\clip\((\d+),(\d+),(\d+),(\d+)\)\\t\(0,20000,\\clip\((\d+),(\d+),(\d+),(\d+)\)\)",
            text_a,
        )
        self.assertIsNotNone(first_clip, "应生成第 1 格从 0:00:10.00 起平滑推进的 \\clip 动画")
        assert first_clip is not None
        init_x0, init_x1 = int(first_clip.group(1)), int(first_clip.group(3))
        end_x0, end_x1 = int(first_clip.group(5)), int(first_clip.group(7))
        self.assertEqual(init_x1, init_x0, f"进正片首刻第 1 格必须从 0% 起步（init_px=0），实际 {init_x1 - init_x0}px")
        self.assertGreaterEqual(end_x1 - end_x0, 480, f"第 1 格结束时应推进至满格，实际宽度 {end_x1 - end_x0}px")

        # 场景 B：第 1 章跨越冷开场与正片（0..30000ms），body_start_ms=10000 -> 钳位起点对齐 10000ms
        chapters_overlap = [
            {"title": "第一章节", "short_title": "第一章节", "start_ms": 0, "end_ms": 30000},
            {"title": "第二章节", "short_title": "第二章节", "start_ms": 30000, "end_ms": 60000},
        ]
        visible_b, dropped_b = normalize_visible_chapters_for_progress_bar(
            chapters_overlap,
            appear_section="body",
            body_start_ms=10000,
            duration_ms=60000,
        )
        self.assertEqual(dropped_b, 0)
        self.assertEqual(len(visible_b), 2)
        self.assertEqual(visible_b[0]["start_ms"], 10000)

    # ============ 2. 顶标 1:1 复刻 + signature-interview-v1 契约同步 ============

    def test_sprint3_signature_interview_style_pack_contract_and_settings(self) -> None:
        """校验 signature-interview-v1.json 满足契约且所有 Sprint 3 视觉/镜头/动效/音效参数精确就位。"""

        pack_path = REPO_ROOT / "src" / "cutpoint_lab" / "style_packs_builtin" / "signature-interview-v1.json"
        raw = json.loads(pack_path.read_text(encoding="utf-8"))
        self.assertEqual(validate_contract(raw, SCHEMA_STYLE_PACK), [])

        plan = resolve_effective_plan(
            scene="multi-person-interview",
            pack_id="signature-interview-v1",
            brand_profile=default_brand_profile(),
        )
        self.assertIs(plan["overlay"]["auto_overlay_rules"]["opening_frosted_title"]["enabled"], False)
        self.assertEqual(plan["overlay"]["backend"], "hyperframes")
        self.assertEqual(plan["visual"]["title_appear_section"], "body")
        self.assertAlmostEqual(plan["visual"]["title_delay_s"], 0.6, places=6)
        self.assertIsNone(plan["visual"]["title_hold_s"])
        self.assertEqual(plan["visual"]["title_style"], "editorial_frameless")
        self.assertEqual(plan["visual"]["progress_bar_style"], "chaobai_gold")
        self.assertEqual(plan["visual"]["progress_bar_appear_section"], "body")
        self.assertEqual(plan["typography"]["subtitle_size_9_16"], 88)
        self.assertEqual(plan["typography"]["subtitle_size_16_9"], 70)
        self.assertEqual(plan["typography"]["subtitle_color"], "#FFFFFF")
        self.assertEqual(plan["typography"]["title_size_9_16"], 74)
        self.assertEqual(plan["typography"]["title_size_16_9"], 62)
        self.assertEqual(plan["typography"]["subhead_size_9_16"], 36)
        self.assertEqual(plan["typography"]["subhead_size_16_9"], 30)
        self.assertIs(plan["camera"]["tripod_lock"], True)
        self.assertEqual(plan["audio"]["transition_whoosh_scope"], "opening_only")
        self.assertEqual(plan["audio"]["sfx_event_map"]["slam"], "stamp_thud")
        self.assertEqual(plan["audio"]["sfx_event_map"]["stamp"], "impact_sub")

    @unittest.skipUnless(_has_uv(), "需要 uv 在 visual_ass 隔离环境执行真实 Pillow 像素验收")
    def test_sprint3_frameless_editorial_top_title_portrait_and_landscape(self) -> None:
        """经由 visual_ass worker 验证 9:16 & 16:9 无框暖白粗衬线双行顶标 + 右对齐细副标 + 0.6s 进正片延迟 + 零毛玻璃黑框。"""

        tmp_path = self.tmp_path
        plan = resolve_effective_plan(
            scene="multi-person-interview",
            pack_id="signature-interview-v1",
            brand_profile=default_brand_profile(),
        )
        work = tmp_path / "work"
        work.mkdir(parents=True, exist_ok=True)
        cache_root = tmp_path / "cache"

        # 1) 9:16 portrait_full：进正片 12000ms + 0.6s 延迟 = 12600ms，无框双行粗衬线 + 右对齐细副标
        out_bg_916 = work / "bg_916.png"
        out_title_916 = work / "title_916.png"
        res_916 = run_plugin(
            "visual_ass",
            ["--action", "plate", "--workdir", str(work)],
            input_payload={
                "schema_version": "talkcut.plugin_req/v1",
                "action": "plate",
                "workdir": str(work),
                "params": {
                    "layout_mode": "portrait_full",
                    "brand_profile": default_brand_profile(),
                    "effective_plan": plan,
                    "title": "AI时代到底该不该让孩子拼命刷题读名校",
                    "subtitle": "大树深度访谈 × 王佳梁",
                    "chapter_count": 3,
                    "force_show_titles": True,
                    "body_start_ms": 12000,
                    "output_png": str(out_bg_916),
                    "output_title_png": str(out_title_916),
                },
            },
            output_path=work / "plate_916_res.json",
            repo_root=REPO_ROOT,
            cache_root=cache_root,
        )
        self.assertTrue(res_916.ok, f"visual_ass plate 9:16 失败: stderr={res_916.stderr} error={res_916.error}")
        self.assertIsNotNone(res_916.output_data)
        assert res_916.output_data is not None
        data_916 = res_916.output_data["data"]
        plate_916 = data_916["plate"]

        self.assertEqual(data_916["title_enable_from_ms"], 12600)  # 12000 + 600ms 延迟
        self.assertIsNone(data_916["title_disable_from_ms"])
        self.assertIs(data_916["static_title_plate_suppressed"], False)
        self.assertEqual(plate_916["title_style"], "editorial_frameless")
        active_title_png = out_title_916 if data_916["split_title_layer"] else out_bg_916
        self.assertTrue(active_title_png.is_file())

        # 顶标与顶部进度条衬底保持 >= 24px 呼吸间距（衬底底边 124px），且底边绝不压人脸
        drawn = plate_916["drawn_texts"]
        self.assertEqual(drawn["title"]["style"], "editorial_frameless")
        self.assertEqual(len(drawn["title"]["lines"]), 2)
        self.assertGreaterEqual(drawn["title"]["bbox"][1], 140)
        self.assertLessEqual(drawn["title"]["bbox"][3], 340)
        self.assertEqual(drawn["subtitle"]["align"], "right")
        self.assertLessEqual(drawn["subtitle"]["font_size"], 36)

        # 真实 Pillow 像素验收：无框透明底（四角 alpha==0，零毛玻璃黑框）+ 暖白粗衬线文字像素 (#F9F9F8)
        px_title = _inspect_png_with_plugin_pillow(
            active_title_png,
            cache_root=cache_root,
            inspect_script=(
                "import json, sys; from PIL import Image; "
                "im = Image.open(sys.argv[1]).convert('RGBA'); "
                "bbox = im.getbbox(); "
                "tl_a = im.getpixel((42, 150))[3]; "
                "tr_a = im.getpixel((1038, 150))[3]; "
                "ww = 0\n"
                "for y in range(bbox[1], bbox[3], 2):\n"
                "  for x in range(bbox[0], bbox[2], 2):\n"
                "    r, g, b, a = im.getpixel((x, y))\n"
                "    if a >= 220 and r >= 240 and g >= 240 and b >= 235: ww += 1\n"
                "print(json.dumps({'bbox': bbox, 'tl_a': tl_a, 'tr_a': tr_a, 'warm_white': ww}))"
            ),
        )
        self.assertEqual(px_title["tl_a"], 0, "无框顶标禁止出现毛玻璃黑框左上角")
        self.assertEqual(px_title["tr_a"], 0, "无框顶标禁止出现毛玻璃黑框右上角")
        # 含 7px 柔和投影光晕后依然严格低于进度条衬底底边 (y=124)，且底边绝不压人脸
        self.assertGreaterEqual(px_title["bbox"][1], 130)
        self.assertLessEqual(px_title["bbox"][3], 390)
        self.assertGreater(px_title["warm_white"], 400, "应渲染清晰的暖白粗衬线顶标文字")

        # 验证开启 opening 进度条时自动拆层：bg 仅含进度衬条（alpha≈0.62、高 76px），title_png 独立承接延迟 0.6s 的无框顶标
        out_bg_split = work / "bg_916_split.png"
        out_title_split = work / "title_916_split.png"
        res_split = run_plugin(
            "visual_ass",
            ["--action", "plate", "--workdir", str(work)],
            input_payload={
                "schema_version": "talkcut.plugin_req/v1",
                "action": "plate",
                "workdir": str(work),
                "params": {
                    "layout_mode": "portrait_full",
                    "brand_profile": default_brand_profile(),
                    "effective_plan": plan,
                    "progress_bar_appear_section": "opening",
                    "title": "AI时代到底该不该让孩子拼命刷题读名校",
                    "subtitle": "大树深度访谈 × 王佳梁",
                    "chapter_count": 3,
                    "force_show_titles": True,
                    "body_start_ms": 12000,
                    "output_png": str(out_bg_split),
                    "output_title_png": str(out_title_split),
                },
            },
            output_path=work / "plate_916_split_res.json",
            repo_root=REPO_ROOT,
            cache_root=cache_root,
        )
        self.assertTrue(res_split.ok, f"visual_ass plate split 失败: stderr={res_split.stderr}")
        self.assertIsNotNone(res_split.output_data)
        assert res_split.output_data is not None
        split_data = res_split.output_data["data"]
        self.assertIs(split_data["split_title_layer"], True)
        self.assertEqual(split_data["title_enable_from_ms"], 12600)
        self.assertTrue(out_title_split.is_file())
        strip_rect = split_data["plate"]["progress_backing_strip"]
        self.assertEqual(strip_rect[3], 76)
        self.assertAlmostEqual(strip_rect[0] + strip_rect[2] / 2.0, 540.0, places=6)
        px_split_bg = _inspect_png_with_plugin_pillow(
            out_bg_split,
            cache_root=cache_root,
            inspect_script=(
                "import json, sys; from PIL import Image; "
                "im = Image.open(sys.argv[1]).convert('RGBA'); "
                "strip_a = im.getpixel((540, 62))[3]; "
                "title_zone_max_a = im.crop((60, 148, 1020, 340)).getchannel('A').getextrema()[1]; "
                "print(json.dumps({'strip_a': strip_a, 'title_zone_max_a': title_zone_max_a}))"
            ),
        )
        self.assertGreaterEqual(px_split_bg["strip_a"], 148)  # alpha ≈ 0.62 (158/255)
        self.assertLessEqual(px_split_bg["strip_a"], 168)
        self.assertEqual(px_split_bg["title_zone_max_a"], 0, "常驻底图顶标区在冷开场必须 100% 透明")

        # 2) 16:9 landscape_169 同步验证
        out_bg_169 = work / "bg_169.png"
        out_title_169 = work / "title_169.png"
        res_169 = run_plugin(
            "visual_ass",
            ["--action", "plate", "--workdir", str(work)],
            input_payload={
                "schema_version": "talkcut.plugin_req/v1",
                "action": "plate",
                "workdir": str(work),
                "params": {
                    "layout_mode": "landscape_169",
                    "brand_profile": default_brand_profile(),
                    "effective_plan": plan,
                    "title": "AI时代到底该不该让孩子读名校",
                    "subtitle": "大树深度访谈 × 王佳梁",
                    "chapter_count": 3,
                    "force_show_titles": True,
                    "body_start_ms": 8000,
                    "output_png": str(out_bg_169),
                    "output_title_png": str(out_title_169),
                },
            },
            output_path=work / "plate_169_res.json",
            repo_root=REPO_ROOT,
            cache_root=cache_root,
        )
        self.assertTrue(res_169.ok, f"visual_ass plate 16:9 失败: stderr={res_169.stderr}")
        self.assertIsNotNone(res_169.output_data)
        assert res_169.output_data is not None
        data_169 = res_169.output_data["data"]
        self.assertEqual(data_169["title_enable_from_ms"], 8600)
        self.assertLessEqual(data_169["plate"]["drawn_texts"]["title"]["font_size"], 62)
        self.assertLessEqual(data_169["plate"]["drawn_texts"]["subtitle"]["font_size"], 30)

    def test_sprint3_editorial_top_subtitle_strips_personal_bio(self) -> None:
        """顶标副标严禁塞入嘉宾履历，自动净化为节目联名（如「大树深度访谈 × 王佳梁」）。"""

        tmp_path = self.tmp_path
        self.assertTrue(_looks_like_personal_bio("触宝科技联合创始人 / 超脑孵化器发起人，20年连续创业老兵"))
        self.assertFalse(_looks_like_personal_bio("大树深度访谈 × 王佳梁"))

        dummy_ctx = PolishInputContext(
            project_id="dashu_demo",
            cut_name="main",
            mode="project",
            project_dir=tmp_path,
            polish_dir=tmp_path / "polish",
            video_path=tmp_path / "edited.mp4",
            video_sha256="0" * 64,
            srt_path=None,
            srt_sha256=None,
            handoff_path=None,
            handoff_sha256=None,
            handoff={},
            width=1920,
            height=1080,
            fps=59.94,
            duration_ms=60000,
            has_audio=True,
            visual_only=False,
            speed=1.0,
            segments=[],
            chapters=[],
            quotes=[],
            speakers=[{"label": "大树", "role": "host"}, {"label": "王佳梁", "role": "guest"}],
            theme={"title": "AI时代学什么"},
            cuts=[],
            cuts_ms=[],
            upstream_qc={},
            source_video_path=None,
            source_spans=[],
        )
        brand = default_brand_profile()
        brand["identity"] = {"channel_name": "大树深度访谈"}

        cleaned = _resolve_editorial_top_subtitle(
            "触宝科技联合创始人 / 超脑孵化器发起人",
            compiled_spec={},
            ctx=dummy_ctx,
            brand_profile=brand,
        )
        self.assertEqual(cleaned, "大树深度访谈 × 王佳梁")

        kept = _resolve_editorial_top_subtitle(
            "大树深度访谈 × 王佳梁",
            compiled_spec={},
            ctx=dummy_ctx,
            brand_profile=brand,
        )
        self.assertEqual(kept, "大树深度访谈 × 王佳梁")

    # ============ 3. 字幕 1:1 复刻 + 冷开场防双字幕打架 ============

    def test_sprint3_subtitle_symmetric_pure_white_88px_and_suppress_ranges(self) -> None:
        """9:16 字幕对称留白 MarginL=72/MarginR=72（绝不偏左）、纯白 #FFFFFF、88px/70px、细描边 3.2 + 柔阴影 2.2，且冷开场让位 Track B。"""

        tmp_path = self.tmp_path
        plan = resolve_effective_plan(
            scene="multi-person-interview",
            pack_id="signature-interview-v1",
            brand_profile=default_brand_profile(),
        )
        segments = [
            {"start_ms": 1200, "end_ms": 3800, "text": "这就是冷开场大金句"},
            {"start_ms": 5000, "end_ms": 8200, "text": "AI时代孩子更需要独立思考能力"},
        ]
        overlay_spec = {
            "schema_version": "talkcut.overlay_spec/v1",
            "events": [
                {"event_id": "ev_hook_1", "kind": "editorialHook", "start_ms": 1000, "end_ms": 4000},
                {"event_id": "ev_lt_1", "kind": "lowerThird", "start_ms": 12000, "end_ms": 17000},
            ],
        }
        suppress_ranges = _extract_track_b_suppress_ranges(
            overlay_spec,
            dry_run=True,
            has_valid_windows=True,
        )
        self.assertEqual(suppress_ranges, [{"start_ms": 1000, "end_ms": 4000}])

        ass_916 = tmp_path / "sub_916.ass"
        res_916 = build_ass(
            ass_916,
            segments=segments,
            layout_mode="portrait_full",
            duration_ms=20000,
            typography=plan["typography"],
            highlight_terms=["独立思考"],
            safe_area_9_16=plan["visual"]["safe_area_9_16"],
            suppress_ranges=suppress_ranges,
        )
        text_916 = ass_916.read_text(encoding="utf-8")
        self.assertEqual(res_916["caption_x"], 540)
        self.assertGreaterEqual(res_916["caption_y"], 1382)
        self.assertLessEqual(res_916["caption_y"], 1498)
        self.assertEqual(res_916["caption_font_size"], 88)
        self.assertEqual(res_916["suppressed_count"], 1)

        # Style: Cap 检查纯白 &H00FFFFFF、88px、Outline=3.2、Shadow=2.2、对称 MarginL=72 / MarginR=72
        cap_line = next(ln for ln in text_916.splitlines() if ln.startswith("Style: Cap,"))
        fields = cap_line.split(",")
        self.assertEqual(int(fields[2]), 88)
        self.assertEqual(fields[3], "&H00FFFFFF")
        self.assertAlmostEqual(float(fields[16]), 3.2, places=6)
        self.assertAlmostEqual(float(fields[17]), 2.2, places=6)
        self.assertEqual(int(fields[19]), 72)  # MarginL
        self.assertEqual(int(fields[20]), 72)  # MarginR
        # 关键词亮金 #F5C451 (&H51C4F5&) 且切回纯白 (&HFFFFFF&)
        self.assertIn(r"\c&H51C4F5&", text_916)
        self.assertIn(r"\c&HFFFFFF&", text_916)
        # 冷开场 1200..3800ms 已被 Track B suppress_ranges 自动静默，仅剩正片句
        self.assertNotIn("这就是冷开场大金句", text_916)
        self.assertIn("独立思考", text_916)

        # 16:9 字号 70px + 纯白
        ass_169 = tmp_path / "sub_169.ass"
        res_169 = build_ass(
            ass_169,
            segments=segments[1:],
            layout_mode="landscape_169",
            duration_ms=20000,
            typography=plan["typography"],
        )
        self.assertEqual(res_169["caption_font_size"], 70)
        self.assertIn("&H00FFFFFF", ass_169.read_text(encoding="utf-8"))

    # ============ 4. 字幕精校器补漏跨字抢改重复 ============

    def test_sprint3_subtitle_polisher_cross_char_repair_stutters_and_whitelist(self) -> None:
        """精准清理跨字短距抢改重复，同时零误伤合法中文词（各国国民/中国国家/我们/去过）。"""

        raw_segments = [
            {"id": "s1", "start_ms": 0, "end_ms": 2000, "text": "我当时我对孩子说过这句话"},
            {"id": "s2", "start_ms": 2500, "end_ms": 4500, "text": "还不如去技校去学技术"},
            {"id": "s3", "start_ms": 5000, "end_ms": 7000, "text": "我觉得赚钱的就是就像搭积木"},
            {"id": "s4", "start_ms": 7500, "end_ms": 9500, "text": "就是就像你刚才提到的"},
            {"id": "s5", "start_ms": 10000, "end_ms": 12000, "text": "我其实我一直很认同"},
            # 白名单：必须原样保留
            {"id": "w1", "start_ms": 12500, "end_ms": 14500, "text": "各国国民和中国国家队都关注"},
            {"id": "w2", "start_ms": 15000, "end_ms": 17000, "text": "我们当时我们的想法很简单"},
            {"id": "w3", "start_ms": 17500, "end_ms": 19500, "text": "我去北京去过三次了"},
        ]
        res = polish_subtitles(raw_segments)
        visible = [seg for seg in res["polished_segments"] if not seg.get("hidden")]
        texts = [seg["text"].replace("\n", "") for seg in visible]
        joined = " | ".join(texts)

        self.assertIn("我当时对孩子说过这句话", joined)
        self.assertNotIn("我当时我对孩子", joined)
        self.assertIn("去技校学技术", joined)
        self.assertNotIn("去技校去学技术", joined)
        self.assertIn("我觉得赚钱的就像搭积木", joined)
        self.assertNotIn("就是就像", joined)
        self.assertIn("就像你刚才提到的", joined)
        self.assertIn("我其实一直很认同", joined)

        # 合法词 100% 完好
        self.assertIn("各国国民", joined)
        self.assertIn("中国国家队", joined)
        self.assertIn("我们当时我们的想法", joined)
        self.assertIn("去北京去过三次", joined)

    # ============ 5. 9:16 切镜闪跳/左移双根因治理（三脚架中位数锁 + 59.94fps PTS 吸附） ============

    def test_sprint3_camera_tripod_lock_stabilizes_same_camera_crop_x(self) -> None:
        """同机位多段取中位数 crop_x 锁死，彻底消除单机位内部左右抖动，同时保留不同机位切换。"""

        camera_plan: dict[str, Any] = {
            "schema_version": "talkcut.camera_plan/v1",
            "source_size": [1920, 1080],
            "target_size": [1080, 1920],
            "fps": 59.94,
            "duration_ms": 15000,
            "tier": "light-director",
            "shots": [
                {"start_ms": 0, "end_ms": 3000, "mode": "focus", "camera_id": "cam_guest", "crop_rect": [960, 0, 608, 1080]},
                {"start_ms": 3000, "end_ms": 6000, "mode": "focus", "camera_id": "cam_host", "crop_rect": [220, 0, 608, 1080]},
                {"start_ms": 6000, "end_ms": 9000, "mode": "focus", "camera_id": "cam_guest", "crop_rect": [996, 0, 608, 1080]},
                {"start_ms": 9000, "end_ms": 12000, "mode": "focus", "camera_id": "cam_host", "crop_rect": [238, 0, 608, 1080]},
                {"start_ms": 12000, "end_ms": 15000, "mode": "focus", "camera_id": "cam_guest", "crop_rect": [972, 0, 608, 1080]},
            ],
        }

        locked, stats = stabilize_camera_plan_tripod_lock(camera_plan, tripod_lock=True)
        self.assertIs(stats["applied"], True)
        self.assertEqual(stats["groups_locked"], 2)
        self.assertGreaterEqual(stats["shots_adjusted"], 3)

        # cam_guest: median(960, 996, 972) = 972；全部 3 段必须严格锁在 972
        guest_xs = [s["crop_rect"][0] for s in locked["shots"] if s["camera_id"] == "cam_guest"]
        self.assertEqual(guest_xs, [972, 972, 972])

        # cam_host: median(220, 238) = 229 -> even_round = 228 or 230；两段完全一致
        host_xs = [s["crop_rect"][0] for s in locked["shots"] if s["camera_id"] == "cam_host"]
        self.assertEqual(len(set(host_xs)), 1)
        self.assertEqual(host_xs[0] % 2, 0)
        self.assertLessEqual(abs(host_xs[0] - 229), 1)

    @unittest.skipIf(shutil.which("ffmpeg") is None, "缺少 ffmpeg，跳过 59.94fps 真实视频 PTS 吸附验证")
    def test_sprint3_camera_frame_pts_snap_eliminates_5994fps_flash_jump(self) -> None:
        """合成真实 59.94006fps 含硬切点视频，验证窄窗 PTS 吸附误差 < 2ms、耗时 < 1s 且滤镜图零错裁闪跳。"""

        tmp_path = self.tmp_path
        vid = tmp_path / "cut_5994.mp4"
        # 前 120 帧（0..2.002s）左侧亮红+右侧深蓝；后 120 帧（2.002..4.004s）左侧深绿+右侧亮黄 -> 在第 120 帧处形成明确硬切点
        fc_gen = (
            "color=c=0xCC2222:s=960x1080:r=60000/1001:d=2.002[a1];"
            "color=c=0x112266:s=960x1080:r=60000/1001:d=2.002[a2];"
            "[a1][a2]hstack=inputs=2,trim=end_frame=120,setpts=PTS-STARTPTS[seg1];"
            "color=c=0x115522:s=960x1080:r=60000/1001:d=2.002[b1];"
            "color=c=0xEECC22:s=960x1080:r=60000/1001:d=2.002[b2];"
            "[b1][b2]hstack=inputs=2,trim=end_frame=120,setpts=PTS-STARTPTS[seg2];"
            "[seg1][seg2]concat=n=2:v=1:a=0[v]"
        )
        proc = subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-hide_banner",
                "-v",
                "error",
                "-filter_complex",
                fc_gen,
                "-map",
                "[v]",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-pix_fmt",
                "yuv420p",
                str(vid),
            ],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, f"合成 59.94fps 测试视频失败: {proc.stderr}")

        # 故意把 camera_plan 切点写偏 +48ms（2050ms vs 真实第 120 帧 pts=2002.0ms），模拟真实 1–3 帧错切闪跳
        camera_plan: dict[str, Any] = {
            "schema_version": "talkcut.camera_plan/v1",
            "source_size": [1920, 1080],
            "target_size": [1080, 1920],
            "fps": 60000.0 / 1001.0,
            "duration_ms": 4004,
            "tier": "light-director",
            "shots": [
                {"start_ms": 0, "end_ms": 2050, "mode": "focus", "camera_id": "cam_L", "crop_rect": [100, 0, 608, 1080]},
                {"start_ms": 2050, "end_ms": 4004, "mode": "focus", "camera_id": "cam_R", "crop_rect": [1100, 0, 608, 1080]},
            ],
        }

        t0 = time.monotonic()
        snapped_plan, snap_stats = snap_camera_plan_cuts_to_frames(camera_plan, vid)
        elapsed_s = time.monotonic() - t0

        self.assertLess(elapsed_s, 1.0, f"窄窗 PTS 吸附耗时过长: {elapsed_s:.3f}s")
        self.assertIs(snap_stats["applied"], True)
        self.assertEqual(snap_stats["cuts_snapped"], 1)
        snapped_ms = snapped_plan["shots"][1]["start_ms"]
        self.assertEqual(snapped_plan["shots"][0]["end_ms"], snapped_ms)
        # 真实第 120 帧 PTS = 120 * 1001 / 60000 = 2002.0ms，吸附误差必须 < 2ms 且落在 (1985.3ms, 2002.0ms) 严格边界内
        self.assertLess(abs(snapped_ms - 2002.0), 2.0)
        self.assertEqual(snapped_ms, 2001)

        # 经由 build_single_pass_filtergraph 实际编排并回执 camera_frame_snap / camera_tripod_lock
        fg = build_single_pass_filtergraph(
            video_path=vid,
            duration_ms=4004,
            camera_plan=camera_plan,
            brand_profile=default_brand_profile(),
            fps=60000.0 / 1001.0,
            tripod_lock=True,
            snap_cuts_to_frames=True,
            has_voice_audio=False,
        )
        self.assertIs(fg["camera_frame_snap"]["applied"], True)
        self.assertIn("trim=start=0.000000:end=2.001000", fg["filter_complex_text"])
        self.assertIn("trim=start=2.001000:end=4.004000", fg["filter_complex_text"])


if __name__ == "__main__":
    unittest.main()
