from __future__ import annotations

import platform
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from cutpoint_lab.plugin_runner import run_plugin

REPO_ROOT = Path(__file__).resolve().parents[1]
VISION_PLUGIN_DIR = REPO_ROOT / "plugins" / "vision_cutout"
COVER_PLUGIN_DIR = REPO_ROOT / "plugins" / "cover_engine"

for _p in (VISION_PLUGIN_DIR, COVER_PLUGIN_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import cover_renderer  # type: ignore[import-not-found]
import frame_scorer  # type: ignore[import-not-found]
import runner as vision_runner  # type: ignore[import-not-found]


def _read_png_dimensions(png_path: Path) -> tuple[int, int]:
    """零依赖读取 PNG IHDR 宽高（不引入 PIL 到 Layer 1 测试环境）。"""
    header = png_path.read_bytes()[:24]
    if header[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError(f"非法 PNG 文件: {png_path}")
    width, height = struct.unpack(">II", header[16:24])
    return width, height


class CoverAndCutoutTests(unittest.TestCase):
    def test_vision_cutout_non_macos_and_missing_swiftc_graceful_degradation(self) -> None:
        with mock.patch.object(vision_runner.platform, "system", return_value="Linux"):
            avail, reason = vision_runner.is_vision_available()
            self.assertFalse(avail)
            self.assertEqual(reason, "non_macos")
            res = vision_runner.run_vision_cutout("nonexistent.png")
            self.assertFalse(res["available"])
            self.assertFalse(res["ok"])
            self.assertEqual(res["reason"], "non_macos")

        with (
            mock.patch.object(vision_runner.platform, "system", return_value="Darwin"),
            mock.patch.object(vision_runner.shutil, "which", return_value=None),
        ):
            avail, reason = vision_runner.is_vision_available()
            self.assertFalse(avail)
            self.assertEqual(reason, "swiftc_unavailable")
            res = vision_runner.run_vision_cutout("nonexistent.png")
            self.assertFalse(res["available"])
            self.assertEqual(res["reason"], "swiftc_unavailable")

    @unittest.skipUnless(
        platform.system() == "Darwin" and shutil.which("swiftc"),
        "仅在安装 swiftc 的 macOS 环境验证原生 Swift 编译与缓存",
    )
    def test_vision_cutout_swift_compiles_and_caches_on_macos(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bin1, status1 = vision_runner.ensure_compiled_binary(cache_dir=tmp)
            self.assertIsNotNone(bin1)
            assert bin1 is not None
            self.assertTrue(bin1.is_file())
            self.assertEqual(status1, "compiled")

            bin2, status2 = vision_runner.ensure_compiled_binary(cache_dir=tmp)
            self.assertEqual(bin1, bin2)
            self.assertEqual(status2, "cached")

    def test_frame_scorer_avoids_cuts_margin(self) -> None:
        cuts = [3000, 6000, 9000, 12000]
        timestamps = frame_scorer.sample_candidate_timestamps(15000, cuts_ms=cuts, exclude_margin_ms=400)
        self.assertGreater(len(timestamps), 0)
        for t in timestamps:
            for c in cuts:
                self.assertGreater(abs(t - c), 400, f"候选时刻 {t}ms 侵入切点 {c}ms ±400ms 禁区")
            self.assertGreaterEqual(t, 800)
            self.assertLessEqual(t, 14000)

    def test_cover_layout_anti_face_collision_auto_mirror_and_max_upscale(self) -> None:
        # MAX_UPSCALE = 1.10 防糊脸校验
        pw, ph, scale = cover_renderer.compute_clamped_portrait_size(400, 500, 1000, 1400)
        self.assertLessEqual(scale, cover_renderer.MAX_UPSCALE)
        self.assertEqual((pw, ph), (440, 550))

        # 1. 人脸偏右 (face_cx = 0.72) → 4:3/16:9 文字居左，IoU == 0，底 17% 净空
        face_right = [0.60, 0.18, 0.24, 0.26]
        for aspect in ("43", "169"):
            layout = cover_renderer.solve_cover_layout(aspect, face_right)
            self.assertEqual(layout["text_side"], "left")
            self.assertFalse(layout["mirrored"])
            self.assertEqual(layout["iou"], 0.0)
            self.assertTrue(layout["bottom_clearance_ok"])
            self.assertLessEqual(layout["text_box"][3], 896)
            self.assertLessEqual(layout["series_strip_box"][3], 896)

        # 2. 人脸偏左 (face_cx = 0.24) → 4:3/16:9 自动镜像文字至右侧，IoU == 0，避底 17% 与 16:9 右下角标
        face_left = [0.12, 0.18, 0.24, 0.26]
        for aspect in ("43", "169"):
            layout = cover_renderer.solve_cover_layout(aspect, face_left)
            self.assertEqual(layout["text_side"], "right")
            self.assertTrue(layout["mirrored"])
            self.assertEqual(layout["iou"], 0.0)
            self.assertTrue(layout["bottom_clearance_ok"])
            self.assertLessEqual(layout["text_box"][3], 896)

        # 3. 3:4 竖幅在人脸居上/居中/居下三种位置下均做到 IoU == 0.0
        for face_34 in ([0.35, 0.10, 0.30, 0.22], [0.35, 0.42, 0.30, 0.22], [0.35, 0.65, 0.30, 0.22]):
            layout = cover_renderer.solve_cover_layout("34", face_34)
            self.assertEqual(layout["iou"], 0.0, msg=f"3:4 出现压脸: face={face_34}, layout={layout}")
            self.assertTrue(layout["bottom_clearance_ok"])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("uv"), "需要 ffmpeg 与 uv 运行隔离 cover_engine 插件")
    def test_cover_engine_renders_three_aspects_and_thumbnails_via_plugin_runner(self) -> None:
        ffmpeg = shutil.which("ffmpeg")
        assert ffmpeg is not None
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            src_png = tmp_dir / "source_1080p.png"
            cutout_png = tmp_dir / "cutout_rgba.png"

            # 用 ffmpeg 生成 1920x1080 源图与 600x800 透明人像图（测试进程本身零 Pillow 依赖）
            subprocess.run(
                [
                    ffmpeg,
                    "-y",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=size=1920x1080:duration=0.1",
                    "-frames:v",
                    "1",
                    str(src_png),
                ],
                check=True,
                capture_output=True,
            )
            subprocess.run(
                [
                    ffmpeg,
                    "-y",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=0xD4AF37@0.85:s=600x800:d=0.1",
                    "-frames:v",
                    "1",
                    "-pix_fmt",
                    "rgba",
                    str(cutout_png),
                ],
                check=True,
                capture_output=True,
            )

            # 1) editorial_frame 优雅降级模式（无 cutout，人脸偏左触发自动镜像）
            editorial_dir = tmp_dir / "out_editorial"
            progress_events: list[dict] = []
            res_ed = run_plugin(
                "cover_engine",
                [],
                input_payload={
                    "action": "render_covers",
                    "source_image_path": str(src_png),
                    "out_dir": str(editorial_dir),
                    "face_bbox_norm": [0.14, 0.20, 0.22, 0.26],
                    "cover_spec": {
                        "tag_pill": "实战复盘",
                        "small_lines": ["3 步搭好"],
                        "accent_lines": ["AI 视频剪辑流水线"],
                        "series_name": "超脑 AI 研习社",
                    },
                    "brand_profile": {
                        "display_name": "超脑 AI 研习社",
                        "palette": {"accent": "#F5C542", "text_primary": "#FFFFFF", "bg_dark": "#0B0F1A"},
                    },
                },
                output_path=tmp_dir / "res_editorial.json",
                on_progress=progress_events.append,
                repo_root=REPO_ROOT,
            )
            self.assertTrue(res_ed.ok, msg=f"cover_engine editorial 失败: {res_ed.error}\n{res_ed.stderr}")
            self.assertGreaterEqual(len(progress_events), 2)
            assert res_ed.output_data is not None
            self.assertEqual(res_ed.output_data["mode"], "editorial_frame")
            self.assertFalse(res_ed.output_data["any_face_collision"])
            self.assertTrue(res_ed.output_data["all_bottom_clearance_ok"])

            expected_dims = {
                "34": ((1080, 1440), (270, 360)),
                "43": ((1440, 1080), (360, 270)),
                "169": ((1920, 1080), (480, 270)),
            }
            for aspect, (full_wh, thumb_wh) in expected_dims.items():
                info = res_ed.output_data["covers"][aspect]
                self.assertEqual(_read_png_dimensions(Path(info["cover_path"])), full_wh)
                self.assertEqual(_read_png_dimensions(Path(info["thumb_path"])), thumb_wh)
                self.assertEqual(info["actual_iou"], 0.0)
                self.assertLessEqual(info["upscale_ratio"], cover_renderer.MAX_UPSCALE)
                if aspect in ("43", "169"):
                    self.assertTrue(info["mirrored"])
                    self.assertEqual(info["text_side"], "right")

            # 2) cutout_poster 抠图模式
            cutout_dir = tmp_dir / "out_cutout"
            res_cut = run_plugin(
                "cover_engine",
                [],
                input_payload={
                    "action": "render_covers",
                    "source_image_path": str(src_png),
                    "cutout_image_path": str(cutout_png),
                    "out_dir": str(cutout_dir),
                    "face_bbox_norm": [0.62, 0.20, 0.22, 0.26],
                    "cover_spec": {
                        "small_lines": ["零外部依赖"],
                        "accent_lines": ["自研多画幅封面"],
                    },
                },
                output_path=tmp_dir / "res_cutout.json",
                repo_root=REPO_ROOT,
            )
            self.assertTrue(res_cut.ok, msg=f"cover_engine cutout 失败: {res_cut.error}\n{res_cut.stderr}")
            assert res_cut.output_data is not None
            self.assertEqual(res_cut.output_data["mode"], "cutout_poster")
            self.assertFalse(res_cut.output_data["any_face_collision"])
            for aspect, (full_wh, thumb_wh) in expected_dims.items():
                info = res_cut.output_data["covers"][aspect]
                self.assertEqual(_read_png_dimensions(Path(info["cover_path"])), full_wh)
                self.assertEqual(_read_png_dimensions(Path(info["thumb_path"])), thumb_wh)
                self.assertLessEqual(info["upscale_ratio"], cover_renderer.MAX_UPSCALE)


if __name__ == "__main__":
    unittest.main()
