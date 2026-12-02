from __future__ import annotations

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
from cutpoint_lab.style_pack import resolve_effective_plan


REPO_ROOT = Path(__file__).resolve().parents[1]
VISUAL_ASS_DIR = REPO_ROOT / "plugins" / "visual_ass"

if str(VISUAL_ASS_DIR) not in sys.path:
    sys.path.insert(0, str(VISUAL_ASS_DIR))

import ass_builder as ass_mod  # noqa: E402
import plate as plate_mod  # noqa: E402


def _has_uv() -> bool:
    return shutil.which("uv") is not None


def _inspect_png_with_plugin_pillow(
    png_path: Path,
    *,
    cache_root: Path,
    inspect_script: str,
) -> dict[str, Any]:
    """在 visual_ass 插件隔离环境中运行真实 Pillow 像素级检测，返回 JSON 指标。"""

    env = dict(os.environ)
    env["UV_PROJECT_ENVIRONMENT"] = str(cache_root / "venvs" / "visual_ass-v3-test")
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
        raise AssertionError(f"Pillow 像素检测子进程失败: stderr={proc.stderr}\nstdout={proc.stdout}")
    return json.loads(proc.stdout.strip())


class VisualAssV3AssAndLayoutTests(unittest.TestCase):
    """v3 ASS 字幕衬底（none/soft_plate/pill）与 9:16 安全区纯逻辑验收。"""

    def test_subtitle_backdrop_three_modes_produce_distinct_ass_styles(self) -> None:
        segments = [
            {"id": "s1", "start_ms": 0, "end_ms": 2500, "text": "亮色衬衫背景上字幕依然清晰可读。"},
            {"id": "s2", "start_ms": 2500, "end_ms": 5000, "text": "三种衬底模式各自对应清晰 ASS 样式。"},
        ]

        cap_lines: dict[str, str] = {}
        with tempfile.TemporaryDirectory(prefix="test-ass-backdrop-") as tmp:
            tmp_dir = Path(tmp)
            for mode in ("none", "soft_plate", "pill"):
                out_ass = tmp_dir / f"caps_{mode}.ass"
                res = ass_mod.build_ass(
                    out_ass,
                    segments=segments,
                    duration_ms=5000,
                    layout_mode="portrait_full",
                    subtitle_backdrop=mode,
                )
                self.assertEqual(res["subtitle_backdrop"], mode)
                content = out_ass.read_text(encoding="utf-8")
                self.assertIn(f"; subtitle_backdrop: {mode}", content)
                cap_line = next(ln for ln in content.splitlines() if ln.startswith("Style: Cap,"))
                cap_lines[mode] = cap_line

            # 校验三种模式的 Style: Cap 样式行互不相同，且 BorderStyle / Outline / Shadow 符合契约
            self.assertEqual(len(set(cap_lines.values())), 3)

            # Format 字段索引: 15=BorderStyle, 16=Outline, 17=Shadow, 5=OutlineColour
            none_fields = cap_lines["none"].split(",")
            soft_fields = cap_lines["soft_plate"].split(",")
            pill_fields = cap_lines["pill"].split(",")

            self.assertEqual(none_fields[15], "1")  # 无底框细描边
            self.assertEqual(soft_fields[15], "3")  # 半透明暗衬底
            self.assertEqual(pill_fields[15], "3")  # 胶囊高亮框

            self.assertEqual(soft_fields[5], "&H59101214")
            self.assertEqual(soft_fields[16], "10.0")
            self.assertEqual(soft_fields[17], "0.0")

            self.assertEqual(pill_fields[5], "&H260D1117")
            self.assertEqual(pill_fields[16], "14.0")
            self.assertEqual(pill_fields[17], "2.0")

            # 非法模式必须报错
            with self.assertRaises(ValueError):
                ass_mod.build_ass(
                    tmp_dir / "bad.ass",
                    segments=segments,
                    subtitle_backdrop="neon_glow",
                )

    def test_vertical_9_16_subtitle_safe_anchor_and_margins(self) -> None:
        segments = [{"id": "s1", "start_ms": 0, "end_ms": 2000, "text": "竖屏字幕默认锚点安全对齐。"}]
        with tempfile.TemporaryDirectory(prefix="test-ass-safe-") as tmp:
            out_ass = Path(tmp) / "caps.ass"
            res = ass_mod.build_ass(
                out_ass,
                segments=segments,
                chapters=[{"short_title": "开场", "start_ms": 0, "end_ms": 2000}],
                duration_ms=2000,
                layout_mode="portrait_full",
                progress_bar_enabled=False,
            )
            # 统一字幕固定在底部基线 y=1620，底部边距为 300px。
            self.assertEqual(res["caption_y"], 1620)
            self.assertAlmostEqual(res["caption_y_ratio"], 1620 / 1920, places=3)
            # progress_bar_enabled=False 禁用导航事件
            self.assertFalse(res["progress_bar_enabled"])
            self.assertEqual(res["nav_event_count"], 0)

            content = out_ass.read_text(encoding="utf-8")
            cap_fields = next(ln for ln in content.splitlines() if ln.startswith("Style: Cap,")).split(",")
            # 统一字幕规范左右各留 72px 边距。
            self.assertEqual(int(cap_fields[19]), 72)
            self.assertEqual(int(cap_fields[20]), 72)
            self.assertEqual(int(cap_fields[-2]), 300)

            # 若 brand_profile 传入跌破 y_max=0.78 的 subtitle_y_px，默认 clamp 并记录 warning
            bp = default_brand_profile("default")
            bp["safe_zones"]["9x16"]["subtitle_y_px"] = 1760
            res_clamped = ass_mod.build_ass(
                Path(tmp) / "clamped.ass",
                segments=segments,
                layout_mode="portrait_full",
                brand_profile=bp,
                uniform_subtitle_lock=False,
            )
            self.assertTrue(res_clamped["safe_area_clamped"])
            self.assertLessEqual(res_clamped["caption_y"], int(0.78 * 1920))
            self.assertTrue(any("safe_area_clamped" in w for w in res_clamped["warnings"]))

            # strict 策略下直接抛 SafeAreaViolationError
            with self.assertRaises(plate_mod.SafeAreaViolationError):
                ass_mod.build_ass(
                    Path(tmp) / "strict.ass",
                    segments=segments,
                    layout_mode="portrait_full",
                    brand_profile=bp,
                    safe_area_policy="strict",
                    uniform_subtitle_lock=False,
                )


class VisualAssV3PillowPixelTests(unittest.TestCase):
    """真实 Pillow 像素级验收测试：透明顶黑解绑 + 9:16 右侧互动栏零侵入 + worker 端到端契约。"""

    @unittest.skipUnless(_has_uv(), "需要 uv 以在 visual_ass 隔离环境运行真实 Pillow 像素验收")
    def test_scrim_disabled_has_zero_top_alpha_and_title_appear_sections(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-visual-ass-v3-scrim-") as tmp:
            work = Path(tmp)
            cache_root = work / "cache"

            # 1) scrim_enabled=False, progress_bar_enabled=False, 有顶标（中欧/书房极简组合）
            png_clean = work / "overlay_no_scrim.png"
            res_clean = run_plugin(
                "visual_ass",
                ["--action", "plate", "--workdir", str(work)],
                input_payload={
                    "schema_version": "talkcut.plugin_req/v1",
                    "action": "plate",
                    "workdir": str(work),
                    "params": {
                        "layout_mode": "wide_in_vertical",
                        "title": "中欧极简书房顶标",
                        "chapter_count": 3,
                        "scrim_enabled": False,
                        "progress_bar_enabled": False,
                        "title_appear_section": "opening",
                        "output_png": str(png_clean),
                    },
                },
                output_path=work / "clean_res.json",
                repo_root=REPO_ROOT,
                cache_root=cache_root,
            )
            self.assertTrue(res_clean.ok, msg=f"stderr={res_clean.stderr} error={res_clean.error}")
            assert res_clean.output_data is not None
            clean_data = res_clean.output_data["data"]
            self.assertFalse(clean_data["scrim_enabled"])
            self.assertFalse(clean_data["progress_bar_enabled"])
            self.assertEqual(clean_data["title_enable_from_ms"], 0)
            self.assertEqual(clean_data["plate"]["progress_segments"], [])
            self.assertIn("title", clean_data["plate"]["drawn_texts"])

            # 2) 对比 scrim_enabled=True
            png_scrim = work / "overlay_with_scrim.png"
            res_scrim = run_plugin(
                "visual_ass",
                ["--action", "plate", "--workdir", str(work)],
                input_payload={
                    "schema_version": "talkcut.plugin_req/v1",
                    "action": "plate",
                    "workdir": str(work),
                    "params": {
                        "layout_mode": "wide_in_vertical",
                        "title": "高密口播带顶黑",
                        "chapter_count": 3,
                        "scrim_enabled": True,
                        "progress_bar_enabled": True,
                        "output_png": str(png_scrim),
                    },
                },
                output_path=work / "scrim_res.json",
                repo_root=REPO_ROOT,
                cache_root=cache_root,
            )
            self.assertTrue(res_scrim.ok, msg=f"stderr={res_scrim.stderr} error={res_scrim.error}")
            assert res_scrim.output_data is not None
            self.assertTrue(res_scrim.output_data["data"]["scrim_enabled"])
            self.assertEqual(len(res_scrim.output_data["data"]["plate"]["progress_segments"]), 3)

            # 3) title_appear_section="never" + scrim_enabled=False -> 全画布透明
            png_never = work / "overlay_never.png"
            res_never = run_plugin(
                "visual_ass",
                ["--action", "plate", "--workdir", str(work)],
                input_payload={
                    "schema_version": "talkcut.plugin_req/v1",
                    "action": "plate",
                    "workdir": str(work),
                    "params": {
                        "layout_mode": "wide_in_vertical",
                        "title": "不应被绘制的标题",
                        "subtitle": "不应被绘制的副标题",
                        "scrim_enabled": False,
                        "progress_bar_enabled": False,
                        "title_appear_section": "never",
                        "output_png": str(png_never),
                    },
                },
                output_path=work / "never_res.json",
                repo_root=REPO_ROOT,
                cache_root=cache_root,
            )
            self.assertTrue(res_never.ok, msg=f"stderr={res_never.stderr} error={res_never.error}")
            assert res_never.output_data is not None
            self.assertIsNone(res_never.output_data["data"]["title_enable_from_ms"])
            self.assertEqual(res_never.output_data["data"]["plate"]["drawn_texts"], {})

            # 真实 Pillow 像素检测
            pixel_script = (
                "import json, sys; from PIL import Image; "
                "img = Image.open(sys.argv[1]).convert('RGBA'); "
                "w, h = img.size; "
                "alpha = img.getchannel('A'); "
                "top_crop = alpha.crop((0, 0, w, 150)); "
                "title_crop = alpha.crop((0, 260, w, 380)); "
                "print(json.dumps({"
                "'top_min_a': top_crop.getextrema()[0], "
                "'top_max_a': top_crop.getextrema()[1], "
                "'title_max_a': title_crop.getextrema()[1], "
                "'full_max_a': alpha.getextrema()[1]"
                "}))"
            )
            clean_px = _inspect_png_with_plugin_pillow(png_clean, cache_root=cache_root, inspect_script=pixel_script)
            scrim_px = _inspect_png_with_plugin_pillow(png_scrim, cache_root=cache_root, inspect_script=pixel_script)
            never_px = _inspect_png_with_plugin_pillow(png_never, cache_root=cache_root, inspect_script=pixel_script)

            # scrim_enabled=False 顶部留白区 100% 透明 (alpha == 0)，但标题区确实绘制了文字
            self.assertEqual(clean_px["top_max_a"], 0)
            self.assertGreater(clean_px["title_max_a"], 0)
            # scrim_enabled=True 顶部留白区有顶黑渐变 (alpha > 0)
            self.assertGreater(scrim_px["top_min_a"], 0)
            self.assertGreater(scrim_px["top_max_a"], 0)
            # title_appear_section="never" + scrim_enabled=False 全画布透明
            self.assertEqual(never_px["full_max_a"], 0)

    @unittest.skipUnless(_has_uv(), "需要 uv 以在 visual_ass 隔离环境运行真实 Pillow 像素验收")
    def test_safe_area_9_16_zero_intrusion_into_right_rail_and_explicit_coord_enforcement(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-visual-ass-v3-safearea-") as tmp:
            work = Path(tmp)
            cache_root = work / "cache"
            png_long = work / "overlay_long_sub.png"

            brand = default_brand_profile("superbrain-org")
            brand["watermark"] = {
                "enabled": True,
                "logo_path": None,
                "text": "超脑视频号",
                "corner": "tr",
                "opacity": 0.8,
                "scale_ratio": 0.08,
                "margin_px": 24,
            }

            long_subtitle = (
                "这是一段刻意构造的超长九比十六竖屏副标题用于验证在零点八五右侧安全边界硬锁下自动换行与字号自适应绝不侵入右侧互动按钮栏"
            )
            res = run_plugin(
                "visual_ass",
                ["--action", "plate", "--workdir", str(work)],
                input_payload={
                    "schema_version": "talkcut.plugin_req/v1",
                    "action": "plate",
                    "workdir": str(work),
                    "params": {
                        "layout_mode": "wide_in_vertical",
                        "brand_profile": brand,
                        "title": "安全区硬锁实测标题",
                        "subtitle": long_subtitle,
                        "scrim_enabled": False,
                        "progress_bar_enabled": False,
                        "safe_area_9_16": {
                            "x_min": 0.05,
                            "x_max": 0.85,
                            "y_min": 0.08,
                            "y_max": 0.78,
                        },
                        "output_png": str(png_long),
                    },
                },
                output_path=work / "long_res.json",
                repo_root=REPO_ROOT,
                cache_root=cache_root,
            )
            self.assertTrue(res.ok, msg=f"stderr={res.stderr} error={res.error}")
            assert res.output_data is not None
            plate_info = res.output_data["data"]["plate"]
            self.assertIn("subtitle", plate_info["drawn_texts"])
            self.assertGreaterEqual(len(plate_info["drawn_texts"]["subtitle"]["lines"]), 2)

            # 真实 Pillow 扫描右侧 x > 0.85 * W 区域全部像素：非透明像素占比必须严格为 0
            right_rail_script = (
                "import json, sys; from PIL import Image; "
                "img = Image.open(sys.argv[1]).convert('RGBA'); "
                "w, h = img.size; "
                "x_cut = int(w * 0.85) + 1; "
                "rail = img.getchannel('A').crop((x_cut, 0, w, h)); "
                "data = rail.tobytes(); "
                "nonzero = sum(1 for px in data if px > 0); "
                "total = len(data); "
                "print(json.dumps({"
                "'x_cut': x_cut, 'nonzero': nonzero, 'total': total, "
                "'ratio': nonzero / max(1, total), 'max_a': rail.getextrema()[1]"
                "}))"
            )
            rail_px = _inspect_png_with_plugin_pillow(png_long, cache_root=cache_root, inspect_script=right_rail_script)
            self.assertEqual(rail_px["nonzero"], 0, msg=f"右侧互动栏 x>{rail_px['x_cut']} 发现越界像素: {rail_px}")
            self.assertEqual(rail_px["ratio"], 0.0)
            self.assertEqual(rail_px["max_a"], 0)

            # 显式传入越界坐标：clamp 策略钳制并告警，像素仍零侵入右侧栏
            png_clamped = work / "overlay_clamped.png"
            res_clamped = run_plugin(
                "visual_ass",
                ["--action", "plate", "--workdir", str(work)],
                input_payload={
                    "schema_version": "talkcut.plugin_req/v1",
                    "action": "plate",
                    "workdir": str(work),
                    "params": {
                        "layout_mode": "wide_in_vertical",
                        "title": "显式越界坐标测试",
                        "scrim_enabled": False,
                        "progress_bar_enabled": False,
                        "safe_area_9_16": {"x_min": 0.05, "x_max": 0.85, "y_min": 0.08, "y_max": 0.78},
                        "safe_area_policy": "clamp",
                        "explicit_coords": {"title": {"x": 1030, "y": 1820}},
                        "output_png": str(png_clamped),
                    },
                },
                output_path=work / "clamped_res.json",
                repo_root=REPO_ROOT,
                cache_root=cache_root,
            )
            self.assertTrue(res_clamped.ok, msg=f"stderr={res_clamped.stderr} error={res_clamped.error}")
            assert res_clamped.output_data is not None
            self.assertTrue(res_clamped.output_data["data"]["safe_area_clamped"])
            self.assertTrue(any("safe_area_clamped" in w for w in res_clamped.output_data["warnings"]))
            rail_clamped_px = _inspect_png_with_plugin_pillow(
                png_clamped, cache_root=cache_root, inspect_script=right_rail_script
            )
            self.assertEqual(rail_clamped_px["nonzero"], 0)

            # strict 策略拦截越界绝对坐标
            res_strict = run_plugin(
                "visual_ass",
                ["--action", "plate", "--workdir", str(work)],
                input_payload={
                    "schema_version": "talkcut.plugin_req/v1",
                    "action": "plate",
                    "workdir": str(work),
                    "params": {
                        "layout_mode": "wide_in_vertical",
                        "title": "显式越界拦截",
                        "scrim_enabled": False,
                        "safe_area_9_16": {"x_min": 0.05, "x_max": 0.85, "y_min": 0.08, "y_max": 0.78},
                        "safe_area_policy": "strict",
                        "explicit_coords": {"title": {"x": 1030, "y": 300}},
                        "output_png": str(work / "strict_fail.png"),
                    },
                },
                output_path=work / "strict_res.json",
                repo_root=REPO_ROOT,
                cache_root=cache_root,
            )
            self.assertFalse(res_strict.ok)
            self.assertEqual(res_strict.exit_code, int(PluginExitCode.BAD_ARGS))
            assert res_strict.error is not None
            self.assertEqual(res_strict.error["code"], "SAFE_AREA_VIOLATION")

    @unittest.skipUnless(_has_uv(), "需要 uv 以在 visual_ass 隔离环境运行端到端 worker 验收")
    def test_worker_end_to_end_consumes_effective_plan_and_emits_v3_receipt(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-visual-ass-v3-worker-") as tmp:
            work = Path(tmp)
            cache_root = work / "cache"

            # 1) ceibs-cinema-restraint: 无顶黑、无进度条、title_appear_section="body"、broll_letterbox_y_bottom=0.6
            ceibs_plan = resolve_effective_plan(
                scene="multi-person-interview",
                pack_id="ceibs-cinema-restraint",
            )
            res_ceibs = run_plugin(
                "visual_ass",
                ["--action", "render_track_a", "--workdir", str(work)],
                input_payload={
                    "schema_version": "talkcut.plugin_req/v1",
                    "action": "render_track_a",
                    "workdir": str(work),
                    "params": {
                        "layout_mode": "portrait_full",
                        "effective_plan": ceibs_plan,
                        "body_start_ms": 6800,
                        "title": "深度对话：组织演化",
                        "duration_ms": 15000,
                        "chapters": [
                            {"short_title": "引子", "start_ms": 0, "end_ms": 6800},
                            {"short_title": "正文", "start_ms": 6800, "end_ms": 15000},
                        ],
                        "segments": [
                            {"id": "s1", "start_ms": 0, "end_ms": 3500, "text": "开场先不放常驻顶标。"},
                            {"id": "s2", "start_ms": 6800, "end_ms": 11000, "text": "正文起显标题并保持克制无衬底字幕。"},
                        ],
                        "output_png": str(work / "ceibs_overlay.png"),
                        "output_ass": str(work / "ceibs_captions.ass"),
                    },
                },
                output_path=work / "ceibs_res.json",
                repo_root=REPO_ROOT,
                cache_root=cache_root,
            )
            self.assertTrue(res_ceibs.ok, msg=f"stderr={res_ceibs.stderr} error={res_ceibs.error}")
            assert res_ceibs.output_data is not None
            ceibs_data = res_ceibs.output_data["data"]
            self.assertEqual(ceibs_data["title_enable_from_ms"], 6800)
            self.assertFalse(ceibs_data["scrim_enabled"])
            self.assertFalse(ceibs_data["progress_bar_enabled"])
            self.assertEqual(ceibs_data["title_appear_section"], "body")
            self.assertEqual(ceibs_data["subtitle_backdrop"], "none")
            self.assertAlmostEqual(ceibs_data["broll_letterbox_y_bottom"], 0.6, places=3)
            self.assertIn("title", ceibs_data["plate"]["drawn_texts"])
            self.assertEqual(ceibs_data["ass"]["nav_event_count"], 0)

            # 2) supplier-talking-head-v1: 无顶黑、无进度条、soft_plate 柔光衬底、broll_letterbox_y_bottom=0.62
            supplier_plan = resolve_effective_plan(
                scene="solo-talking-head",
                pack_id="supplier-talking-head-v1",
            )
            res_sup = run_plugin(
                "visual_ass",
                ["--action", "render_track_a", "--workdir", str(work)],
                input_payload={
                    "schema_version": "talkcut.plugin_req/v1",
                    "action": "render_track_a",
                    "workdir": str(work),
                    "params": {
                        "layout_mode": "wide_in_vertical",
                        "effective_plan": supplier_plan,
                        "title": "单人口播进阶风格",
                        "duration_ms": 8000,
                        "segments": [
                            {"id": "s1", "start_ms": 0, "end_ms": 4000, "text": "浅色衬衫场景自动启用柔和暗衬底。"},
                        ],
                        "output_png": str(work / "sup_overlay.png"),
                        "output_ass": str(work / "sup_captions.ass"),
                    },
                },
                output_path=work / "sup_res.json",
                repo_root=REPO_ROOT,
                cache_root=cache_root,
            )
            self.assertTrue(res_sup.ok, msg=f"stderr={res_sup.stderr} error={res_sup.error}")
            assert res_sup.output_data is not None
            sup_data = res_sup.output_data["data"]
            self.assertEqual(sup_data["title_enable_from_ms"], 0)
            self.assertFalse(sup_data["scrim_enabled"])
            self.assertFalse(sup_data["progress_bar_enabled"])
            self.assertEqual(sup_data["subtitle_backdrop"], "soft_plate")
            self.assertAlmostEqual(sup_data["broll_letterbox_y_bottom"], 0.62, places=3)
            sup_ass_text = (work / "sup_captions.ass").read_text(encoding="utf-8")
            self.assertIn("&H59101214", sup_ass_text)
            self.assertIn(",3,10.0,0.0,2,", sup_ass_text)

    @unittest.skipUnless(_has_uv(), "需要 uv 以在 visual_ass 隔离环境运行端到端像素验收")
    def test_p1_06_13_14_sections_split_title_layer_and_full_bbox_safe_area(self) -> None:
        """P1-06 / P1-13 / P1-14: 段落标题开关、常驻底图/定时标题拆层、全块 bbox 安全区与 ASS 底盒边界。"""
        with tempfile.TemporaryDirectory(prefix="test-visual-ass-v3-hardening-") as tmp:
            work = Path(tmp)
            cache_root = work / "cache"

            # 1) P1-06: sections.opening.visual.title_visible=True, body=False -> title_disable_from_ms == body_start_ms
            eff = resolve_effective_plan(scene="solo-talking-head", pack_id="dense-knowledge-v2")
            eff["sections"] = {
                "opening": {"visual": {"title_visible": True}},
                "body": {"visual": {"title_visible": False}},
            }
            res_sec = run_plugin(
                "visual_ass",
                ["--action", "render_track_a", "--workdir", str(work)],
                input_payload={
                    "schema_version": "talkcut.plugin_req/v1",
                    "action": "render_track_a",
                    "workdir": str(work),
                    "params": {
                        "layout_mode": "wide_in_vertical",
                        "effective_plan": eff,
                        "body_start_ms": 3200,
                        "title": "仅开场可见标题",
                        "duration_ms": 8000,
                        "segments": [{"id": "s1", "start_ms": 0, "end_ms": 3000, "text": "测试段落标题显隐"}],
                        "output_png": str(work / "sec_backdrop.png"),
                        "output_title_png": str(work / "sec_title.png"),
                        "output_ass": str(work / "sec_caps.ass"),
                    },
                },
                output_path=work / "sec_res.json",
                repo_root=REPO_ROOT,
                cache_root=cache_root,
            )
            self.assertTrue(res_sec.ok, msg=f"stderr={res_sec.stderr} error={res_sec.error}")
            assert res_sec.output_data is not None
            sdata = res_sec.output_data["data"]
            self.assertEqual(sdata["title_enable_from_ms"], 0)
            self.assertEqual(sdata["title_disable_from_ms"], 3200)
            # P1-13: scrim_enabled=True + 定时标题 -> 强制拆分为常驻底图 + 独立标题层
            self.assertTrue(sdata["split_title_layer"])
            self.assertTrue(Path(sdata["title_plate_path"]).is_file())

            pixel_script = (
                "import json, sys; from PIL import Image; "
                "img = Image.open(sys.argv[1]).convert('RGBA'); "
                "w, h = img.size; a = img.getchannel('A'); "
                "top = a.crop((0, 0, w, 120)); "
                "mid_title = a.crop((0, 260, w, 390)); "
                "print(json.dumps({"
                "'top_max_a': top.getextrema()[1], "
                "'title_max_a': mid_title.getextrema()[1]"
                "}))"
            )
            bg_px = _inspect_png_with_plugin_pillow(work / "sec_backdrop.png", cache_root=cache_root, inspect_script=pixel_script)
            ti_px = _inspect_png_with_plugin_pillow(work / "sec_title.png", cache_root=cache_root, inspect_script=pixel_script)
            # 常驻底图顶部有顶黑 scrim，独立标题层顶部严格无 scrim (alpha == 0) 且标题区有像素
            self.assertGreater(bg_px["top_max_a"], 0)
            self.assertEqual(ti_px["top_max_a"], 0)
            self.assertGreater(ti_px["title_max_a"], 0)

            # 2) P1-14a: 两行标题锚点紧贴 y_max=0.78*1920 -> strict 报错，clamp 整体上移后 y>y_max 零像素
            y_max_px = int(0.78 * 1920)
            two_line_title = "这是一段必定折成两行的竖屏长标题验证底边不越界"
            res_y_strict = run_plugin(
                "visual_ass",
                ["--action", "plate", "--workdir", str(work)],
                input_payload={
                    "schema_version": "talkcut.plugin_req/v1",
                    "action": "plate",
                    "workdir": str(work),
                    "params": {
                        "layout_mode": "wide_in_vertical",
                        "title": two_line_title,
                        "scrim_enabled": False,
                        "progress_bar_enabled": False,
                        "safe_area_9_16": {"x_min": 0.05, "x_max": 0.85, "y_min": 0.08, "y_max": 0.78},
                        "safe_area_policy": "strict",
                        "explicit_coords": {"title": {"x": 80, "y": y_max_px}},
                        "output_png": str(work / "ymax_strict.png"),
                    },
                },
                output_path=work / "ymax_strict.json",
                repo_root=REPO_ROOT,
                cache_root=cache_root,
            )
            self.assertFalse(res_y_strict.ok)
            assert res_y_strict.error is not None
            self.assertEqual(res_y_strict.error["code"], "SAFE_AREA_VIOLATION")

            png_y_clamp = work / "ymax_clamp.png"
            res_y_clamp = run_plugin(
                "visual_ass",
                ["--action", "plate", "--workdir", str(work)],
                input_payload={
                    "schema_version": "talkcut.plugin_req/v1",
                    "action": "plate",
                    "workdir": str(work),
                    "params": {
                        "layout_mode": "wide_in_vertical",
                        "title": two_line_title,
                        "scrim_enabled": False,
                        "progress_bar_enabled": False,
                        "safe_area_9_16": {"x_min": 0.05, "x_max": 0.85, "y_min": 0.08, "y_max": 0.78},
                        "safe_area_policy": "clamp",
                        "explicit_coords": {"title": {"x": 80, "y": y_max_px}},
                        "output_png": str(png_y_clamp),
                    },
                },
                output_path=work / "ymax_clamp.json",
                repo_root=REPO_ROOT,
                cache_root=cache_root,
            )
            self.assertTrue(res_y_clamp.ok, msg=f"stderr={res_y_clamp.stderr} error={res_y_clamp.error}")
            below_ymax_script = (
                "import json, sys; from PIL import Image; "
                "img = Image.open(sys.argv[1]).convert('RGBA'); "
                "w, h = img.size; y_cut = int(0.78 * h) + 1; "
                "below = img.getchannel('A').crop((0, y_cut, w, h)); "
                "print(json.dumps({'nonzero': sum(1 for px in below.tobytes() if px > 0)}))"
            )
            below_px = _inspect_png_with_plugin_pillow(png_y_clamp, cache_root=cache_root, inspect_script=below_ymax_script)
            self.assertEqual(below_px["nonzero"], 0, "两行标题经整块 bbox 钳制后 y>y_max 必须零像素")

            # 3) P1-14b: 放宽自定义安全区与平台硬边界求交（x_max=0.99 仍须锁在 0.85）；窄安全区 (<64px) 结构化报错
            png_intersect = work / "intersect.png"
            res_inter = run_plugin(
                "visual_ass",
                ["--action", "plate", "--workdir", str(work)],
                input_payload={
                    "schema_version": "talkcut.plugin_req/v1",
                    "action": "plate",
                    "workdir": str(work),
                    "params": {
                        "layout_mode": "wide_in_vertical",
                        "title": "放宽安全区必须与平台硬边界求交绝不越过零点八五",
                        "scrim_enabled": False,
                        "progress_bar_enabled": False,
                        "safe_area_9_16": {"x_min": 0.0, "x_max": 0.99, "y_min": 0.0, "y_max": 0.99},
                        "output_png": str(png_intersect),
                    },
                },
                output_path=work / "inter.json",
                repo_root=REPO_ROOT,
                cache_root=cache_root,
            )
            self.assertTrue(res_inter.ok, msg=f"stderr={res_inter.stderr} error={res_inter.error}")
            right_rail_script = (
                "import json, sys; from PIL import Image; "
                "img = Image.open(sys.argv[1]).convert('RGBA'); "
                "w, h = img.size; x_cut = int(w * 0.85) + 1; "
                "rail = img.getchannel('A').crop((x_cut, 0, w, h)); "
                "print(json.dumps({'nonzero': sum(1 for px in rail.tobytes() if px > 0)}))"
            )
            inter_px = _inspect_png_with_plugin_pillow(png_intersect, cache_root=cache_root, inspect_script=right_rail_script)
            self.assertEqual(inter_px["nonzero"], 0, "自定义安全区放宽至 0.99 仍须与平台硬边界 0.85 求交")

            res_narrow = run_plugin(
                "visual_ass",
                ["--action", "plate", "--workdir", str(work)],
                input_payload={
                    "schema_version": "talkcut.plugin_req/v1",
                    "action": "plate",
                    "workdir": str(work),
                    "params": {
                        "layout_mode": "wide_in_vertical",
                        "title": "窄安全区无法容纳",
                        "scrim_enabled": False,
                        "progress_bar_enabled": False,
                        "safe_area_9_16": {"x_min": 0.45, "x_max": 0.48, "y_min": 0.20, "y_max": 0.60},
                        "output_png": str(work / "narrow.png"),
                    },
                },
                output_path=work / "narrow.json",
                repo_root=REPO_ROOT,
                cache_root=cache_root,
            )
            self.assertFalse(res_narrow.ok)
            assert res_narrow.error is not None
            self.assertIn(res_narrow.error["code"], ("SAFE_AREA_VIOLATION", "TITLE_EXCEEDS_SAFE_WIDTH"))

            # 4) P1-14c: ASS pill 底盒 (pad_y_bottom=16) 在 subtitle_y_px=y_max 时 clamp 扣除底盒，strict 直接拦截
            bp_edge = default_brand_profile("default")
            bp_edge["safe_zones"]["9x16"]["subtitle_y_px"] = y_max_px
            res_ass_clamp = ass_mod.build_ass(
                work / "pill_clamp.ass",
                segments=[{"id": "s1", "start_ms": 0, "end_ms": 2000, "text": "底盒安全区检测"}],
                layout_mode="portrait_full",
                brand_profile=bp_edge,
                subtitle_backdrop="pill",
                safe_area_policy="clamp",
                uniform_subtitle_lock=False,
            )
            self.assertLessEqual(res_ass_clamp["caption_y"], y_max_px - 16)
            self.assertTrue(res_ass_clamp["safe_area_clamped"])
            with self.assertRaises(plate_mod.SafeAreaViolationError):
                ass_mod.build_ass(
                    work / "pill_strict.ass",
                    segments=[{"id": "s1", "start_ms": 0, "end_ms": 2000, "text": "底盒严格拦截"}],
                    layout_mode="portrait_full",
                    brand_profile=bp_edge,
                    subtitle_backdrop="pill",
                    safe_area_policy="strict",
                    uniform_subtitle_lock=False,
                )


if __name__ == "__main__":
    unittest.main()
