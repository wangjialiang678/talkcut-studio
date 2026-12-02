from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

from cutpoint_lab.brand_profile import default_brand_profile
from cutpoint_lab.plugin_runner import PluginExitCode, run_plugin


REPO_ROOT = Path(__file__).resolve().parents[1]
VISUAL_ASS_DIR = REPO_ROOT / "plugins" / "visual_ass"


def _load_plugin_module(module_name: str, file_path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(module_name, file_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


# 隔离加载插件模块，确保不污染 Layer 1 命名空间
if str(VISUAL_ASS_DIR) not in sys.path:
    sys.path.insert(0, str(VISUAL_ASS_DIR))

palette_mod = _load_plugin_module("visual_ass_palette", VISUAL_ASS_DIR / "palette.py")
plate_mod = _load_plugin_module("visual_ass_plate", VISUAL_ASS_DIR / "plate.py")
ass_mod = _load_plugin_module("visual_ass_builder", VISUAL_ASS_DIR / "ass_builder.py")


def _has_pillow() -> bool:
    try:
        import PIL  # noqa: F401

        return True
    except ImportError:
        return False


def _has_uv() -> bool:
    return shutil.which("uv") is not None


class VisualAssPureLogicTests(unittest.TestCase):
    """零第三方依赖的 Track A 核心算法单测（可在 Layer 1 极速运行）。"""

    def test_wcag_contrast_auto_lift_and_darken(self) -> None:
        # 暗底上的低对比深蓝色必须自动抬亮至 >= 4.5:1
        dark_bg = (14, 13, 12)
        low_blue = (35, 55, 110)
        self.assertLess(palette_mod.contrast_ratio(low_blue, dark_bg), 4.5)
        lifted_rgb, lifted_cr, adjusted = palette_mod.ensure_wcag_aa(low_blue, dark_bg, min_contrast=4.5)
        self.assertTrue(adjusted)
        self.assertGreaterEqual(lifted_cr, 4.5)
        self.assertGreaterEqual(palette_mod.contrast_ratio(lifted_rgb, dark_bg), 4.5)

        # 浅底上的亮黄色必须自动压暗至 >= 4.5:1
        light_bg = (248, 246, 240)
        bright_yellow = (245, 225, 90)
        self.assertLess(palette_mod.contrast_ratio(bright_yellow, light_bg), 4.5)
        darkened_rgb, darkened_cr, adjusted2 = palette_mod.ensure_wcag_aa(bright_yellow, light_bg, min_contrast=4.5)
        self.assertTrue(adjusted2)
        self.assertGreaterEqual(darkened_cr, 4.5)
        self.assertLess(sum(darkened_rgb), sum(bright_yellow))

    def test_skin_tone_cone_and_palette_priority_chain(self) -> None:
        # 典型亚洲/通用肤色落在降权锥区，青蓝色则不在
        self.assertTrue(palette_mod.is_skin_tone_hsv(0.06, 0.36, 0.78))
        self.assertFalse(palette_mod.is_skin_tone_hsv(0.55, 0.75, 0.85))
        self.assertAlmostEqual(palette_mod.circular_hue_distance(0.98, 0.02), 0.04, places=4)

        bp = default_brand_profile("superbrain-org")
        bp["palette"]["mode"] = "fixed"
        bp["palette"]["accent"] = "#59E0FF"

        # Priority 2: brand fixed
        res_fixed = palette_mod.resolve_palette(brand_profile=bp)
        self.assertEqual(res_fixed["source"], "brand_fixed")
        self.assertEqual(res_fixed["accent"], "#59E0FF")
        self.assertGreaterEqual(res_fixed["wcag_contrast"], 4.5)

        # Priority 1: CLI --accent 覆盖 brand fixed
        res_cli = palette_mod.resolve_palette(brand_profile=bp, cli_accent="#FF7A45")
        self.assertEqual(res_cli["source"], "cli_accent")
        self.assertEqual(res_cli["accent"], "#FF7A45")

        # Priority 4: 无画面且 auto_from_frame 时落入内置兜底主题
        bp_auto = default_brand_profile("default")
        bp_auto["palette"]["mode"] = "auto_from_frame"
        res_fb = palette_mod.resolve_palette(brand_profile=bp_auto, theme_fallback="tech_indigo")
        self.assertTrue(res_fb["source"].startswith("builtin_fallback:"))
        self.assertGreaterEqual(res_fb["wcag_contrast"], 4.5)

    def test_layout_safe_zones_and_1px_gradient_strip(self) -> None:
        for mode, exp_size in (
            ("wide_in_vertical", (1080, 1920)),
            ("portrait_full", (1080, 1920)),
            ("archive_clean", (1080, 1920)),
            ("landscape_169", (1920, 1080)),
        ):
            layout = plate_mod.resolve_layout(mode)
            self.assertEqual((layout.width, layout.height), exp_size)
            if mode in {"wide_in_vertical", "portrait_full"}:
                # 双行字幕以 x=540 居中，并在左右各留 72px 安全边距。
                self.assertEqual(layout.caption_x, 540)
                self.assertEqual(layout.caption_x + layout.caption_max_w // 2, layout.width - 72)
                self.assertLess(layout.caption_y, 1630)

        # 校验 1×H RGBA 渐变条带中间完全透明、顶部/底部达到设定 alpha
        wide = plate_mod.resolve_layout("wide_in_vertical")
        strip = plate_mod.build_gradient_strip_rgba(
            wide.height,
            top_rgb=(14, 13, 12),
            bottom_rgb=(28, 26, 24),
            fade=wide.fade,
        )
        self.assertEqual(len(strip), wide.height * 4)
        self.assertEqual(strip[10 * 4 + 3], 255)  # 顶部实底
        self.assertEqual(strip[900 * 4 + 3], 0)   # 中部主视频窗口完全透明
        self.assertEqual(strip[1600 * 4 + 3], 255)  # 底部实底

    def test_caption_dual_line_wrap_kinsoku_latin_atomicity_and_long_cue_split(self) -> None:
        measurer = ass_mod.TextMeasurer()

        # 中英数字混排：绝不能在 GPT-5.4 或 210.5% 内部折行，且不得违反避头/避尾标点规则
        sample = "GPT-5.4 模型发布，性能提升 210.5%！（实测完全零丢帧）"
        split_idx, scale_pct = ass_mod.find_best_split(sample, measurer, font_size=52, max_width=780)
        self.assertIsNotNone(split_idx)
        assert split_idx is not None
        line1 = sample[:split_idx]
        line2 = sample[split_idx:]
        self.assertNotIn(line2[0], ass_mod.HEAD_FORBIDDEN)
        self.assertNotIn(line1[-1], ass_mod.TAIL_FORBIDDEN)
        # GPT-5.4 与 210.5% 必须各自完整落在同一行
        self.assertTrue(("GPT-5.4" in line1) ^ ("GPT-5.4" in line2))
        self.assertTrue(("210.5%" in line1) ^ ("210.5%" in line2))
        self.assertLessEqual(measurer.measure(line1.rstrip(), 52) * (scale_pct / 100.0), 780.5)
        self.assertLessEqual(measurer.measure(line2.lstrip(), 52) * (scale_pct / 100.0), 780.5)

        # 超长 cue 带词级 tokens[] 自动拆分为时间严格连续（end == start）的双 cue
        long_cue = {
            "id": "seg_long",
            "start_ms": 1000,
            "end_ms": 6000,
            "text": "我们今天彻底拆解为什么百分之九十的演示级智能体在真实业务场景里都会卡在最后一公里，以及如何用四层架构与增量缓存彻底解决。",
            "tokens": [
                {"text": "我们今天彻底拆解", "start_ms": 1000, "end_ms": 1800},
                {"text": "为什么百分之九十的演示级智能体", "start_ms": 1800, "end_ms": 2800},
                {"text": "在真实业务场景里都会卡在最后一公里，", "start_ms": 2800, "end_ms": 3900},
                {"text": "以及如何用四层架构", "start_ms": 4050, "end_ms": 4900},
                {"text": "与增量缓存彻底解决。", "start_ms": 4900, "end_ms": 6000},
            ],
        }
        warns: list[str] = []
        split_cues = ass_mod.split_long_cue(long_cue, measurer, 52, 780, warns)
        self.assertGreaterEqual(len(split_cues), 2)
        for a, b in zip(split_cues, split_cues[1:]):
            self.assertEqual(a["end_ms"], b["start_ms"])
        self.assertNotIn("WARN: caption_auto_split_no_tokens", warns)

        # 无词级 tokens[] 的超长外部 SRT cue 拆分子句并记录告警
        no_tok_cue = {**long_cue, "tokens": []}
        warns2: list[str] = []
        split_no_tok = ass_mod.split_long_cue(no_tok_cue, measurer, 52, 780, warns2)
        self.assertGreaterEqual(len(split_no_tok), 2)
        self.assertIn("WARN: caption_auto_split_no_tokens", warns2)

    def test_cross_newline_highlights_ass_chapters_1_to_6_and_suppress_ranges(self) -> None:
        # 跨 \N 高亮关键词必须拆分为两段精准闭合，不串色
        base_ass = ass_mod.hex_to_ass_bgr("#FFFFFF")
        hl_ass = ass_mod.hex_to_ass_bgr("#F5C542")
        self.assertEqual(hl_ass, "&H42C5F5&")  # 校验 BGR 反序！

        text = "用增量缓存彻底解决重复渲染"
        rendered, matched = ass_mod.inject_highlights_across_newline(
            text,
            split_idx=4,  # 刚好把 "增量缓存" 从中间切断 -> "增量" \N "缓存"
            terms=[("增量缓存", hl_ass)],
            base_ass_color=base_ass,
        )
        self.assertEqual(matched, ["增量缓存"])
        self.assertIn("\\N", rendered)
        self.assertEqual(rendered.count(f"\\c{hl_ass}\\fscx106\\fscy106"), 2)
        self.assertEqual(rendered.count(f"\\c{base_ass}\\fscx100\\fscy100"), 2)

        # 校验 1 章、3 章、6 章动态金色进度条 + ASS 控制符清洗 + Track B suppress_ranges 挖空
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            segments = [
                {"id": "s1", "start_ms": 0, "end_ms": 2000, "text": "第一句含危险字符 {\\b1} 必须被清洗"},
                {"id": "s2", "start_ms": 2000, "end_ms": 5000, "text": "第二句会被 Track B 挖空避免双字幕重影"},
                {
                    "id": "s3",
                    "start_ms": 5000,
                    "end_ms": 9000,
                    "text": "第三句前半段保留，后半段挖空",
                    "tokens": [
                        {"text": "第三句前半段保留，", "start_ms": 5000, "end_ms": 7000},
                        {"text": "后半段挖空", "start_ms": 7000, "end_ms": 9000},
                    ],
                },
                {"id": "s4", "start_ms": 9000, "end_ms": 12000, "text": "第四句展示四层架构与 10x 提速"},
            ]

            for ch_count in (1, 3, 6):
                step = 12000 // ch_count
                chapters = [
                    {
                        "chapter_id": f"ch_{i + 1:02d}",
                        "short_title": f"章{i + 1}",
                        "start_ms": i * step,
                        "end_ms": (i + 1) * step if i < ch_count - 1 else 12000,
                    }
                    for i in range(ch_count)
                ]
                out_ass = tmp_dir / f"caps_{ch_count}.ass"
                res = ass_mod.build_ass(
                    out_ass,
                    segments=segments,
                    chapters=chapters,
                    duration_ms=12000,
                    tail_hold_ms=800,
                    layout_mode="wide_in_vertical",
                    highlights=[{"segment_id": "s4", "terms": ["10x"]}],
                    suppress_ranges=[(2000, 5000), (7000, 9000)],
                )
                self.assertEqual(res["chapter_count"], ch_count)
                self.assertEqual(res["suppressed_count"], 2)
                self.assertEqual(res["caption_count"], 3)  # s1 + s3前半 + s4（s2 完全挖空）

                ass_text = out_ass.read_text(encoding="utf-8")
                self.assertIn("PlayResX: 1080", ass_text)
                self.assertIn("PlayResY: 1920", ass_text)
                self.assertIn("\\p1\\bord0\\shad0", ass_text)
                self.assertIn("\\t(0,", ass_text)
                self.assertIn("\\clip(", ass_text)
                # 确认 s2 未渲染，s3 仅保留前半段，s1 危险 ASS 符号已被清洗
                self.assertNotIn("第二句会被 Track B 挖空", ass_text)
                self.assertIn("第三句前半段保留", ass_text)
                self.assertNotIn("后半段挖空", ass_text)
                self.assertNotIn("{\\b1} 必须被清洗", ass_text)
                self.assertIn("（/b1） 必须被清洗", ass_text)

            # 7 章必须拒绝
            too_many = [{"short_title": f"章{i}", "start_ms": i * 1000, "end_ms": (i + 1) * 1000} for i in range(7)]
            with self.assertRaises(ValueError):
                ass_mod.build_ass(tmp_dir / "bad.ass", segments=segments, chapters=too_many)

    def test_highlight_density_cap(self) -> None:
        # 10 句全命中关键词（100% > 50%），门禁必须裁剪至 <= 40%
        segs = [
            {"id": f"s{i}", "start_ms": i * 1000, "end_ms": (i + 1) * 1000, "text": f"第{i}句核心架构提升 {i * 10}%"}
            for i in range(1, 11)
        ]
        with tempfile.TemporaryDirectory() as tmp:
            res = ass_mod.build_ass(
                Path(tmp) / "dense.ass",
                segments=segs,
                highlight_terms=["核心架构"],
                duration_ms=10000,
            )
            self.assertLessEqual(res["highlight_ratio"], 0.40)
            self.assertGreater(res["density_trimmed"], 0)


class VisualAssPillowAndPluginIntegrationTests(unittest.TestCase):
    """通过 plugin_runner + uv 隔离环境跑通真实 Pillow 底图生成、自动取色与 ASS 真测宽。"""

    @unittest.skipUnless(_has_uv(), "需要 uv 以在独立插件环境运行 Pillow 集成测试")
    def test_visual_ass_worker_end_to_end_with_pillow_and_ndjson(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-visual-ass-e2e-") as tmp:
            work = Path(tmp)
            cache_root = work / "cache"
            out_json = work / "result.json"

            # 先用 uv 隔离环境中的 Pillow 构造一张「高肤色占比 + 少量高饱和青色强调」合成图验证肤色降权取色
            sample_img = work / "skin_and_cyan.png"
            make_img_code = (
                "from PIL import Image, ImageDraw; "
                "img = Image.new('RGB', (400, 240), (205, 162, 134)); "  # 82% 肤色区
                "d = ImageDraw.Draw(img); "
                "d.rectangle([0, 0, 120, 240], fill=(0, 210, 235)); "    # 30% 青色服装/灯光道具
                f"img.save({str(sample_img)!r})"
            )
            env = dict(os.environ)
            env["UV_PROJECT_ENVIRONMENT"] = str(cache_root / "venvs" / "visual_ass-test")
            proc_img = subprocess.run(
                ["uv", "run", "--project", str(VISUAL_ASS_DIR), "--no-dev", "python", "-c", make_img_code],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_img.returncode, 0, msg=proc_img.stderr)
            self.assertTrue(sample_img.is_file())

            brand = default_brand_profile("superbrain-org")
            brand["palette"]["mode"] = "auto_from_frame"
            brand["watermark"] = {
                "enabled": True,
                "logo_path": None,
                "text": "超脑 AI",
                "corner": "tr",
                "opacity": 0.75,
                "scale_ratio": 0.08,
                "margin_px": 40,
            }

            req_payload = {
                "schema_version": "talkcut.plugin_req/v1",
                "action": "render_track_a",
                "workdir": str(work),
                "params": {
                    "layout_mode": "wide_in_vertical",
                    "safe_zone_preset": "universal_cn",
                    "brand_profile": brand,
                    "image_path": str(sample_img),
                    "title": "四层架构为何快十倍",
                    "subtitle": "超脑实战复盘",
                    "descriptor": "2026 开源工程专题",
                    "duration_ms": 9000,
                    "tail_hold_ms": 500,
                    "chapters": [
                        {"chapter_id": "c1", "short_title": "架构痛点", "start_ms": 0, "end_ms": 3000},
                        {"chapter_id": "c2", "short_title": "契约隔离", "start_ms": 3000, "end_ms": 6000},
                        {"chapter_id": "c3", "short_title": "增量缓存", "start_ms": 6000, "end_ms": 9000},
                    ],
                    "segments": [
                        {
                            "id": "seg_1",
                            "start_ms": 0,
                            "end_ms": 3000,
                            "text": "GPT-5.4 上线后，工程效率提升了 210.5%！",
                        },
                        {
                            "id": "seg_2",
                            "start_ms": 3000,
                            "end_ms": 6000,
                            "text": "这一句将被 Track B 字幕特效挖空。",
                        },
                        {
                            "id": "seg_3",
                            "start_ms": 6000,
                            "end_ms": 9000,
                            "text": "单遍渲染加上增量缓存，返工只要三秒钟。",
                        },
                    ],
                    "highlights": [{"segment_id": "seg_1", "terms": ["210.5%"]}],
                    "suppress_ranges": [[3000, 6000]],
                    "output_png": str(work / "overlay.png"),
                    "output_ass": str(work / "captions.ass"),
                },
            }

            progress_seen: list[dict[str, Any]] = []
            res = run_plugin(
                "visual_ass",
                ["--action", "render_track_a", "--workdir", str(work)],
                input_payload=req_payload,
                output_path=out_json,
                on_progress=progress_seen.append,
                repo_root=REPO_ROOT,
                cache_root=cache_root,
            )
            self.assertTrue(res.ok, msg=f"stderr={res.stderr} error={res.error}")
            self.assertEqual(res.exit_code, int(PluginExitCode.OK))
            self.assertGreaterEqual(len(progress_seen), 3)
            self.assertEqual(progress_seen[-1]["pct"], 100)

            assert res.output_data is not None
            data = res.output_data["data"]
            self.assertEqual(data["palette"]["source"], "auto_from_frame")
            self.assertGreaterEqual(data["palette"]["wcag_contrast"], 4.5)
            # 验证候选色均满足 WCAG AA 且非肤色青色成功进入候选（未被大面积肤色淹没）
            cands = data["palette"]["candidates"]
            self.assertGreaterEqual(len(cands), 1)
            self.assertFalse(cands[0]["is_skin_tone"])
            for c in cands:
                self.assertGreaterEqual(c["wcag_contrast"], 4.5)

            # 验证真实 Pillow 底图 PNG 与像素级 ImageFont.getlength 测宽
            self.assertTrue((work / "overlay.png").is_file())
            self.assertTrue((work / "captions.ass").is_file())
            self.assertEqual(data["plate"]["width"], 1080)
            self.assertEqual(data["plate"]["height"], 1920)
            self.assertEqual(len(data["plate"]["progress_segments"]), 3)
            self.assertIn(data["ass"]["measurer_backend"], {"pil_truetype", "pil_default"})
            self.assertEqual(data["ass"]["caption_count"], 2)
            self.assertEqual(data["ass"]["suppressed_count"], 1)

            # 同时测试 16:9 横屏底图 & 标题超宽拦截（TITLE_EXCEEDS_SAFE_WIDTH -> exit_code=2）
            bad_req = {
                "schema_version": "talkcut.plugin_req/v1",
                "action": "plate",
                "workdir": str(work),
                "params": {
                    "layout_mode": "wide_in_vertical",
                    "title": "这是一段极其冗长且绝对不可能在单行安全区内放下的超级无敌长标题文案用于触发溢出校验拦截",
                    "output_png": str(work / "overflow.png"),
                },
            }
            res_overflow = run_plugin(
                "visual_ass",
                ["--action", "plate", "--workdir", str(work)],
                input_payload=bad_req,
                output_path=work / "overflow_res.json",
                repo_root=REPO_ROOT,
                cache_root=cache_root,
            )
            self.assertFalse(res_overflow.ok)
            self.assertEqual(res_overflow.exit_code, int(PluginExitCode.BAD_ARGS))
            assert res_overflow.error is not None
            self.assertEqual(res_overflow.error["code"], "TITLE_EXCEEDS_SAFE_WIDTH")

            # 测试 16:9 landscape_169 底图生成成功
            land_req = {
                "schema_version": "talkcut.plugin_req/v1",
                "action": "plate",
                "workdir": str(work),
                "params": {
                    "layout_mode": "landscape_169",
                    "chapter_count": 4,
                    "output_png": str(work / "landscape.png"),
                },
            }
            res_land = run_plugin(
                "visual_ass",
                ["--action", "plate", "--workdir", str(work)],
                input_payload=land_req,
                output_path=work / "land_res.json",
                repo_root=REPO_ROOT,
                cache_root=cache_root,
            )
            self.assertTrue(res_land.ok, msg=res_land.stderr)
            assert res_land.output_data is not None
            self.assertEqual(res_land.output_data["data"]["plate"]["width"], 1920)
            self.assertEqual(res_land.output_data["data"]["plate"]["height"], 1080)

            # 若本机存在 ffmpeg 且具备 ass 滤镜，验证 overlay.png + captions.ass 真实单遍烧录零报错
            ffmpeg = shutil.which("ffmpeg")
            if ffmpeg:
                filters_out = subprocess.run([ffmpeg, "-hide_banner", "-filters"], capture_output=True, text=True, check=False).stdout
                if " ass " in filters_out:
                    out_mp4 = work / "track_a_smoke.mp4"
                    burn_cmd = [
                        ffmpeg,
                        "-y",
                        "-v",
                        "error",
                        "-xerror",
                        "-f",
                        "lavfi",
                        "-i",
                        "color=c=#1b2434:s=1080x1920:r=15:d=1.0",
                        "-i",
                        "overlay.png",
                        "-filter_complex",
                        "[0:v][1:v]overlay=0:0,ass=filename=captions.ass:fontsdir=fonts,format=yuv420p[v]",
                        "-map",
                        "[v]",
                        "-c:v",
                        "libx264",
                        "-preset",
                        "ultrafast",
                        str(out_mp4),
                    ]
                    burn_proc = subprocess.run(burn_cmd, cwd=str(work), capture_output=True, text=True, check=False)
                    self.assertEqual(burn_proc.returncode, 0, msg=burn_proc.stderr)
                    self.assertTrue(out_mp4.is_file() and out_mp4.stat().st_size > 1024)


if __name__ == "__main__":
    unittest.main()
