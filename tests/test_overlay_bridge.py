from __future__ import annotations

import copy
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

from cutpoint_lab.contracts import SCHEMA_OVERLAY_SPEC, validate_contract
from cutpoint_lab.plugin_runner import PluginExitCode, run_plugin


REPO_ROOT = Path(__file__).resolve().parents[1]
OVERLAY_DIR = REPO_ROOT / "plugins" / "overlay_bridge"


def _load_plugin_module(module_name: str, file_path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(module_name, file_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


if str(OVERLAY_DIR) not in sys.path:
    sys.path.insert(0, str(OVERLAY_DIR))

spec_mod = _load_plugin_module("spec_compiler", OVERLAY_DIR / "spec_compiler.py")
fx_mod = _load_plugin_module("ffmpeg_fx", OVERLAY_DIR / "ffmpeg_fx.py")
rk_mod = _load_plugin_module("rk_adapter", OVERLAY_DIR / "rk_adapter.py")
hf_mod = _load_plugin_module("hyperframes_adapter", OVERLAY_DIR / "hyperframes_adapter.py")
qc_mod = _load_plugin_module("visual_qc", OVERLAY_DIR / "visual_qc.py")
worker_mod = _load_plugin_module("overlay_bridge_worker", OVERLAY_DIR / "worker.py")


def _make_full_15_fx_spec() -> dict[str, Any]:
    """构造覆盖全部 14+1 = 15 种特效与 5 种 graphicCard 模板的完整 talkcut.overlay_spec/v1。"""

    return {
        "schema_version": "talkcut.overlay_spec/v1",
        "project_id": "20261130-fx-suite",
        "cut_name": "default",
        "handoff_sha256": "a" * 64,
        "canvas": {
            "width": 1080,
            "height": 1920,
            "fps": 30.0,
            "duration_ms": 60000,
            "aspect_ratio": "9x16",
        },
        "backend": {
            "preferred": "auto",
            "resolved": None,
            "render_mode": "sparse_windows",
            "merge_window_gap_ms": 1500,
            "pad_ms": 100,
            "codec": "prores_4444",
            "pixel_format": "yuva444p10le",
            "container": "mov",
        },
        "theme_tokens": {
            "primary": "#D4AF37",
            "accent": "#F5C542",
            "text_primary": "#FFFFFF",
            "bg_dark": "#0B0F1A",
            "font_family": ["PingFang SC", "Hiragino Sans GB", "sans-serif"],
            "safe_zone": {"top_px": 168, "bottom_px": 290, "left_px": 64, "right_px": 160},
        },
        "events": [
            # 第一组：4 项字幕特效
            {
                "event_id": "ev_pop_01",
                "kind": "popIn",
                "renderer_track": "overlay_alpha",
                "start_ms": 1000,
                "end_ms": 2800,
                "payload": {"text": "真正的护城河是工程闭环", "highlights": [{"text": "工程闭环"}]},
            },
            {
                "event_id": "ev_wk_01",
                "kind": "wordKaraoke",
                "renderer_track": "overlay_alpha",
                "start_ms": 3400,
                "end_ms": 5200,
                "payload": {
                    "style": "pill",
                    "tokens": [
                        {"text": "逐词", "start_ms": 3400, "end_ms": 4000},
                        {"text": "卡拉OK", "start_ms": 4000, "end_ms": 4600, "highlight": True},
                        {"text": "对齐", "start_ms": 4600, "end_ms": 5200},
                    ],
                },
            },
            {
                "event_id": "ev_tw_01",
                "kind": "typewriter",
                "renderer_track": "overlay_alpha",
                "start_ms": 9000,
                "end_ms": 11500,
                "payload": {"text": "零外部 Skill 依赖", "cps": 14, "cursor_style": "bar", "second_line": "Apache-2.0 永久免费"},
            },
            {
                "event_id": "ev_hp_01",
                "kind": "highlightPill",
                "renderer_track": "overlay_alpha",
                "start_ms": 12000,
                "end_ms": 14200,
                "payload": {"text": "只需改一行配置即可切商用后端", "target_phrase": "一行配置"},
            },
            # 第二组：7+1 项冲击与呼出卡片（含 graphicCard）
            {
                "event_id": "ev_slam_01",
                "kind": "slam",
                "renderer_track": "overlay_alpha",
                "start_ms": 18000,
                "end_ms": 19600,
                "payload": {
                    "text": "不要钱",
                    "subtext": "Apache-2.0 永久免费商用",
                    "entrance": "sweep",
                    "orientation": "horizontal",
                    "start_scale": 1.35,
                    "end_scale": 1.0,
                    "stop_ms": 125,
                    "motion_blur_px": 3.0,
                    "gold_sheen": True,
                },
            },
            {
                "event_id": "ev_stamp_01",
                "kind": "stamp",
                "renderer_track": "overlay_alpha",
                "start_ms": 23000,
                "end_ms": 24800,
                "payload": {"text": "硬核验收通过", "tilt_deg": -5},
            },
            {
                "event_id": "ev_eq_01",
                "kind": "equation",
                "renderer_track": "overlay_alpha",
                "start_ms": 27000,
                "end_ms": 30000,
                "payload": {
                    "steps": [
                        {"op": None, "text": "词级字幕", "at_ms": 0},
                        {"op": "+", "text": "增量缓存", "at_ms": 450},
                        {"op": "=", "text": "10倍提速", "at_ms": 950, "hl": True},
                    ]
                },
            },
            {
                "event_id": "ev_qa_01",
                "kind": "qaCard",
                "renderer_track": "overlay_alpha",
                "start_ms": 33000,
                "end_ms": 35500,
                "payload": {"question": "为什么不能直接用 zoompan 做整片口播？", "badge": "核心问题", "en": "Why avoid full-clip zoompan?"},
            },
            {
                "event_id": "ev_lt_01",
                "kind": "lowerThird",
                "renderer_track": "overlay_alpha",
                "start_ms": 38000,
                "end_ms": 41500,
                "payload": {"name": "张伟", "en_name": "Wei Zhang", "title": "系统架构师", "org": "超脑", "side": "left"},
            },
            {
                "event_id": "ev_ch_01",
                "kind": "chapterCard",
                "renderer_track": "overlay_alpha",
                "start_ms": 44000,
                "end_ms": 46000,
                "payload": {"index": 2, "title": "四层隔离与增量缓存", "subtitle": "单遍合成架构", "mode": "overlay"},
            },
            {
                "event_id": "ev_dc_01",
                "kind": "dataCounter",
                "renderer_track": "overlay_alpha",
                "start_ms": 48500,
                "end_ms": 51000,
                "payload": {"mode": "counter", "from": 0, "to": 10.5, "decimals": 1, "suffix": "×", "label": "渲染提速倍率", "ramp_ms": 850},
            },
            {
                "event_id": "ev_dc_02",
                "kind": "dataCounter",
                "renderer_track": "overlay_alpha",
                "start_ms": 51500,
                "end_ms": 53500,
                "payload": {"mode": "delta", "from_text": "210s", "to_text": "28s", "label": "稀疏窗口节省 85%"},
            },
            {
                "event_id": "ev_gc_01",
                "kind": "graphicCard",
                "origin": "video-broll",
                "renderer_track": "overlay_alpha",
                "start_ms": 55500,
                "end_ms": 58500,
                "payload": {
                    "template": "compare_2col",
                    "title": "双后端对比",
                    "items": [
                        {"label": "remotion-kit", "value": "≤3 人免费主力"},
                        {"label": "HyperFrames", "value": "Apache-2.0 永久商用"},
                    ],
                },
            },
            # 第三组：3 项纯 FFmpeg 原生镜头与转场
            {
                "event_id": "ev_jc_01",
                "kind": "jumpCutZoom",
                "renderer_track": "ffmpeg_native",
                "start_ms": 0,
                "end_ms": 60000,
                "payload": {"zoom_normal": 1.14, "zoom_closeup": 1.07, "zoom_no_face": 1.06},
            },
            {
                "event_id": "ev_kb_01",
                "kind": "kenBurns",
                "renderer_track": "ffmpeg_native",
                "start_ms": 15000,
                "end_ms": 17500,
                "payload": {"src": "slide_01.png", "motion": "zoom_in", "zoom_range": [1.0, 1.12]},
            },
            {
                "event_id": "ev_tr_01",
                "kind": "transition",
                "renderer_track": "ffmpeg_native",
                "start_ms": 43900,
                "end_ms": 44167,
                "payload": {"type": "flash_white", "at_ms": 43900, "duration_ms": 267, "peak_opacity": 0.85},
            },
        ],
    }


class OverlayBridgeCompilerAndFxTests(unittest.TestCase):
    """全面校验全部 14+1 特效编译、稀疏窗缓存、FFmpeg 原生滤镜、双后端路由与 Visual QC。"""

    def test_all_15_fx_compile_sparse_windows_sha256_and_ass_suppress(self) -> None:
        spec = _make_full_15_fx_spec()
        # 与 Layer 1 contracts.py 强契约校验 100% 兼容
        self.assertEqual(validate_contract(spec, SCHEMA_OVERLAY_SPEC), [])

        compiled = spec_mod.compile_overlay_spec(spec, backend_name="hyperframes")
        self.assertEqual(compiled["stats"]["total_events"], 16)
        self.assertEqual(compiled["stats"]["alpha_event_count"], 13)
        self.assertEqual(compiled["stats"]["ffmpeg_event_count"], 3)
        self.assertGreater(compiled["stats"]["sparse_savings_ratio"], 0.35)

        windows = compiled["render_windows"]
        # ev_pop_01(1000..2800) 与 ev_wk_01(3400..5200) 间隔 600ms <= 1500ms 必须合并至同一稀疏窗！
        self.assertEqual(windows[0]["event_ids"], ["ev_pop_01", "ev_wk_01"])
        # 检查局部时间戳归零（含 wordKaraoke tokens[]）
        wk_local = windows[0]["local_events"][1]
        self.assertEqual(wk_local["start_ms"], 3400 - windows[0]["start_ms"])
        self.assertEqual(wk_local["payload"]["tokens"][0]["start_ms"], 3400 - windows[0]["start_ms"])

        # 增量缓存精准失效校验：只改 ev_slam_01 的文案，win_01 的 SHA-256 必须纹丝不动，slam 所在窗必须变更！
        slam_win_idx = next(i for i, w in enumerate(windows) if "ev_slam_01" in w["event_ids"])
        spec_mod2 = copy.deepcopy(spec)
        for ev in spec_mod2["events"]:
            if ev["event_id"] == "ev_slam_01":
                ev["payload"]["text"] = "全免费"
        compiled2 = spec_mod.compile_overlay_spec(spec_mod2, backend_name="hyperframes")
        self.assertEqual(compiled["render_windows"][0]["window_sha256"], compiled2["render_windows"][0]["window_sha256"])
        self.assertNotEqual(
            compiled["render_windows"][slam_win_idx]["window_sha256"],
            compiled2["render_windows"][slam_win_idx]["window_sha256"],
        )

        # ASS suppress_ranges 必须精准覆盖 4 个字幕特效 + qaCard，不误杀 slam/lowerThird/chapterCard
        sup_event_ids = {eid for r in compiled["suppress_ranges"] for eid in r["event_ids"]}
        self.assertEqual(sup_event_ids, {"ev_pop_01", "ev_wk_01", "ev_tw_01", "ev_hp_01", "ev_qa_01"})

        # FFmpeg 合成滤镜必须包含 setpts 与 enable='between(t,...)' 防首尾帧泄漏
        fc = compiled["composite_filters"]["filter_complex"]
        self.assertIn("setpts=PTS-STARTPTS+", fc)
        self.assertIn("overlay=0:0:eof_action=pass:shortest=0:enable='between(t,", fc)

    def test_ffmpeg_jump_cut_zoom_skips_gap_compact_and_focus_shots(self) -> None:
        cuts = [
            {"timeline_ms": 2000, "kind": "gap_compact"},          # 必须跳过！
            {"timeline_ms": 4000, "kind": "sentence_cut"},         # 触发 k=1 -> 1.14
            {"timeline_ms": 7000, "kind": "sentence_cut"},         # 触发 k=2 -> 1.00
            {"timeline_ms": 10000, "kind": "reorder"},             # 触发 k=3 -> 落在 focus 段内强制跳过推近！
            {"timeline_ms": 16000, "kind": "sentence_cut"},        # 跨章重置后再次触发 -> 1.14
        ]
        chapters = [
            {"start_ms": 0, "end_ms": 14000},
            {"start_ms": 14000, "end_ms": 20000},
        ]
        camera_plan = {
            "shots": [
                {"start_ms": 0, "end_ms": 9500, "mode": "wide"},
                {"start_ms": 9500, "end_ms": 13500, "mode": "focus"},
                {"start_ms": 13500, "end_ms": 20000, "mode": "wide"},
            ]
        }

        # 常规人脸 (w=0.22 <= 0.35) -> 1.14
        res = fx_mod.compile_jump_cut_zoom(
            duration_ms=20000,
            width=1080,
            height=1920,
            fps=30.0,
            cuts=cuts,
            chapters=chapters,
            camera_plan=camera_plan,
            face_box=[0.39, 0.22, 0.22, 0.20],
        )
        self.assertEqual(res["eligible_cuts_ms"], [4000, 7000, 10000, 16000])
        self.assertEqual(len(res["skipped_cuts"]), 1)
        self.assertEqual(res["skipped_cuts"][0]["kind"], "gap_compact")
        self.assertTrue(res["preserves_frame_count"])
        self.assertNotIn("zoompan", res["filter_complex"])
        self.assertIn("concat=n=", res["filter_complex"])

        # 验证特写区间 [9500, 13500] 强制保持 1.0，绝不二次裁剪人脸
        for seg in res["segments"]:
            mid = (seg["start_ms"] + seg["end_ms"]) // 2
            if 9500 <= mid < 13500:
                self.assertEqual(seg["zoom"], 1.0)
            if 4000 <= mid < 7000:
                self.assertAlmostEqual(seg["zoom"], 1.14, places=3)

        # 特写大脸 (w=0.42 > 0.35) -> 仅推 1.07 防切额头；无脸 -> 1.06
        res_close = fx_mod.compile_jump_cut_zoom(
            duration_ms=10000,
            width=1080,
            height=1920,
            cuts=[{"timeline_ms": 4000, "kind": "sentence_cut"}],
            face_box=[0.28, 0.18, 0.42, 0.35],
        )
        self.assertTrue(any(abs(s["zoom"] - 1.07) < 1e-4 for s in res_close["segments"]))

        res_noface = fx_mod.compile_jump_cut_zoom(
            duration_ms=10000,
            width=1080,
            height=1920,
            cuts=[{"timeline_ms": 4000, "kind": "sentence_cut"}],
            face_box=None,
            drift_ratio=0.025,
        )
        self.assertTrue(any(abs(s["zoom"] - 1.06) < 1e-4 for s in res_noface["segments"]))
        self.assertIn("eval=frame", res_noface["filter_complex"])
        self.assertIn("trunc(", res_noface["filter_complex"])

    def test_ffmpeg_ken_burns_2x_supersample_and_transitions_preserve_frames(self) -> None:
        for motion in ("zoom_in", "zoom_out", "pan_left", "pan_right", "focus_box"):
            kb = fx_mod.compile_ken_burns(src="photo.jpg", duration_s=3.0, width=1080, height=1920, fps=30.0, motion=motion)
            self.assertEqual(kb["supersample_size"], [2160, 3840])
            self.assertIn("scale=2160:3840:force_original_aspect_ratio=increase", kb["filter_complex"])
            self.assertIn("zoompan=", kb["filter_complex"])

        # 三类转场均绝不使用 xfade 缩短总时长
        fw = fx_mod.compile_transition(transition_type="flash_white", width=1080, height=1920, at_ms=2000, duration_ms=267)
        self.assertTrue(fw["preserves_frame_count"])
        self.assertNotIn("xfade", fw["filter_complex"])
        self.assertIn("fade=t=in:", fw["filter_complex"])

        zc = fx_mod.compile_transition(transition_type="zoom_cut", width=1080, height=1920, at_ms=4000, duration_ms=267)
        self.assertTrue(zc["preserves_frame_count"])
        self.assertNotIn("xfade", zc["filter_complex"])

        with tempfile.TemporaryDirectory() as tmp:
            mask_p = Path(tmp) / "pip_mask.png"
            pip = fx_mod.compile_transition(
                transition_type="pip_slide",
                width=1080,
                height=1920,
                start_ms=5000,
                end_ms=9000,
                from_edge="right",
                radius=20,
                mask_output_path=mask_p,
            )
            self.assertTrue(pip["preserves_frame_count"])
            self.assertTrue(mask_p.is_file())
            self.assertTrue(mask_p.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
            self.assertIn("alphamerge", pip["filter_complex"])
            self.assertIn("pow(1-(t-", pip["filter_complex"])

        # 如本机存在 ffmpeg，真跑 1 秒合成测试视频验证 flash_white + jumpCutZoom 总帧数严格守恒！
        ffmpeg = shutil.which("ffmpeg")
        ffprobe = shutil.which("ffprobe")
        if ffmpeg and ffprobe:
            with tempfile.TemporaryDirectory() as tmp:
                base_mp4 = Path(tmp) / "base.mp4"
                out_mp4 = Path(tmp) / "out.mp4"
                subprocess.run(
                    [ffmpeg, "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=navy:s=320x180:r=30:d=1.0", "-pix_fmt", "yuv420p", str(base_mp4)],
                    check=True,
                )
                jc = fx_mod.compile_jump_cut_zoom(
                    duration_ms=1000,
                    width=320,
                    height=180,
                    fps=30.0,
                    cuts=[{"timeline_ms": 500, "kind": "sentence_cut"}],
                    input_label="0:v",
                    output_label="v_jc",
                )
                fw2 = fx_mod.compile_transition(
                    transition_type="flash_white",
                    width=320,
                    height=180,
                    fps=30.0,
                    at_ms=400,
                    duration_ms=200,
                    input_label="v_jc",
                    output_label="v_out",
                )
                combined_fc = jc["filter_complex"] + ";\n" + fw2["filter_complex"]
                subprocess.run(
                    [ffmpeg, "-y", "-v", "error", "-i", str(base_mp4), "-filter_complex", combined_fc, "-map", "[v_out]", "-pix_fmt", "yuv420p", str(out_mp4)],
                    check=True,
                )
                probe_in = subprocess.run(
                    [ffprobe, "-v", "error", "-count_frames", "-select_streams", "v:0", "-show_entries", "stream=nb_read_frames", "-of", "csv=p=0", str(base_mp4)],
                    capture_output=True, text=True, check=True,
                )
                probe_out = subprocess.run(
                    [ffprobe, "-v", "error", "-count_frames", "-select_streams", "v:0", "-show_entries", "stream=nb_read_frames", "-of", "csv=p=0", str(out_mp4)],
                    capture_output=True, text=True, check=True,
                )
                self.assertEqual(int(probe_in.stdout.strip()), int(probe_out.stdout.strip()))

    def test_rk_adapter_and_backend_fallback_routing(self) -> None:
        spec = _make_full_15_fx_spec()
        compiled = spec_mod.compile_overlay_spec(spec, backend_name="rk")
        with tempfile.TemporaryDirectory() as tmp:
            batch = rk_mod.compile_batch_manifest(
                compiled["render_windows"],
                compiled["spec"]["canvas"],
                compiled["spec"]["theme_tokens"],
                Path(tmp) / "overlays",
            )
            self.assertEqual(batch["manifest"]["window_count"], len(compiled["render_windows"]))
            # 验证所有 12 种透明特效均成功映射为 rk layer
            all_layer_types = {
                layer["type"]
                for task in batch["tasks"]
                for layer in task["rk_spec"]["layers"]
            }
            expected_types = {
                "subtitle",
                "wordKaraoke",
                "typewriter",
                "highlightPill",
                "impact",
                "stamp",
                "equation",
                "qaCard",
                "lowerThird",
                "chapter",
                "counter",
                "dataDelta",
                "graphicCard",
            }
            self.assertTrue(expected_types.issubset(all_layer_types), msg=f"缺失 rk layer: {expected_types - all_layer_types}")

        # 模拟本机无 rk：强制 backend="rk" 报 RkUnavailableError (exit_code=10)；backend="auto" 自动回退 hyperframes
        missing_rk = rk_mod.RkAdapter(rk_cmd=[])
        self.assertFalse(missing_rk.is_available()[0])
        with self.assertRaises(rk_mod.RkUnavailableError) as ctx:
            worker_mod.resolve_backend("rk", rk_adapter=missing_rk)
        self.assertEqual(ctx.exception.exit_code, 10)

        fallback_backend, resolved_name, route_warns = worker_mod.resolve_backend("auto", rk_adapter=missing_rk)
        self.assertEqual(resolved_name, "hyperframes")
        self.assertIsInstance(fallback_backend, hf_mod.HyperFramesAdapter)
        self.assertTrue(any("HyperFrames" in w for w in route_warns))

    def test_hyperframes_html_gsap_compilation_all_fx_and_offline_preview(self) -> None:
        # 校验二阶弹簧解析解精度
        self.assertEqual(hf_mod.solve_spring_py(0.0), 0.0)
        self.assertGreater(hf_mod.solve_spring_py(0.18, damping=12, stiffness=240, mass=0.8), 1.0)  # 欠阻尼微回弹
        self.assertAlmostEqual(hf_mod.solve_spring_py(1.5, damping=14, stiffness=220, mass=0.9), 1.0, places=3)

        spec = _make_full_15_fx_spec()
        # 额外补充其余 4 种 graphicCard 模板确保 5 模板全覆盖
        for idx, tpl in enumerate(("flow_steps", "metric_callout", "quote_card", "architecture"), start=2):
            spec["events"].append(
                {
                    "event_id": f"ev_gc_0{idx}",
                    "kind": "graphicCard",
                    "origin": "video-broll",
                    "renderer_track": "overlay_alpha",
                    "start_ms": 58600 + (idx - 2) * 300,
                    "end_ms": 58850 + (idx - 2) * 300,
                    "payload": {"template": tpl, "title": f"模板 {tpl}", "items": [{"title": "项1", "value": "99%"}]},
                }
            )

        compiled = spec_mod.compile_overlay_spec(spec, backend_name="hyperframes")
        for win in compiled["render_windows"]:
            html = hf_mod.compile_window_to_html(win, compiled["spec"]["canvas"], compiled["spec"]["theme_tokens"])
            self.assertIn("background: transparent !important;", html)
            self.assertIn("window.__HF_SEEK__", html)
            self.assertIn(f'data-composition-id="talkcut-{win["window_id"]}"', html)
            # 严禁任何外网 CDN 链接
            self.assertIsNone(re.search(r"https?://", html))
            # 确认 slam 物理核心要素完整内建
            self.assertIn("blur(", html)
            self.assertIn("linearGradient", html)
            self.assertIn("#fff6c8", html)

        # 导出交互自检预览 HTML
        with tempfile.TemporaryDirectory() as tmp:
            preview_path = hf_mod.export_preview_html(compiled["spec"], Path(tmp) / "preview.html")
            self.assertTrue(preview_path.is_file())
            preview_html = preview_path.read_text(encoding="utf-8")
            self.assertIn('id="scrubber"', preview_html)
            self.assertIn('id="safe-overlay"', preview_html)
            self.assertIsNone(re.search(r"https?://", preview_html))

    def test_visual_qc_detects_safe_zone_face_collision_edge_clipping_and_timeline_overlap(self) -> None:
        bad_spec = {
            "schema_version": "talkcut.overlay_spec/v1",
            "project_id": "qc-demo",
            "cut_name": "default",
            "canvas": {"width": 1080, "height": 1920, "fps": 30.0, "duration_ms": 15000, "aspect_ratio": "9x16"},
            "backend": {"preferred": "hyperframes"},
            "events": [
                # 1. 贴边截断 + 掉入底部禁区 (y=1880)
                {
                    "event_id": "ov_clip",
                    "kind": "popIn",
                    "renderer_track": "overlay_alpha",
                    "start_ms": 500,
                    "end_ms": 2000,
                    "position": {"x": 540, "y": 1919, "anchor": "bottomCenter"},
                    "size": {"width": 1078, "height": 140},
                    "payload": {"text": "超宽触边测试"},
                },
                # 2. 撞脸 + 与下方的 stamp 在时间轴上互斥重叠
                {
                    "event_id": "ov_lt_clash",
                    "kind": "lowerThird",
                    "renderer_track": "overlay_alpha",
                    "start_ms": 3000,
                    "end_ms": 6000,
                    "position": {"x": 300, "y": 500, "anchor": "topLeft"},
                    "size": {"width": 460, "height": 180},
                    "payload": {"name": "嘉宾", "title": "架构师"},
                },
                {
                    "event_id": "ov_stamp_clash",
                    "kind": "stamp",
                    "renderer_track": "overlay_alpha",
                    "start_ms": 4000,
                    "end_ms": 5500,
                    "position": {"x": "center", "y": 1100, "anchor": "center"},
                    "payload": {"text": "冲突盖章"},
                },
            ],
        }
        # 人脸框位于 [320, 480, 720, 880]，正与 ov_lt_clash 重叠！
        qc = qc_mod.run_visual_qc(
            bad_spec,
            face_boxes=[320, 480, 720, 880],
            safe_zone_preset="universal_cn",
        )
        self.assertEqual(qc["status"], "fail")
        self.assertFalse(qc["summary"]["auto_approve_allowed"])

        ev_map = {e["event_id"]: e for e in qc["events"]}
        clip_codes = {i["code"] for i in ev_map["ov_clip"]["issues"]}
        self.assertIn("edge_clipping", clip_codes)
        self.assertIn("safe_zone_violation", clip_codes)

        lt_codes = {i["code"] for i in ev_map["ov_lt_clash"]["issues"]}
        self.assertIn("face_collision", lt_codes)

        self.assertTrue(any(c["code"] == "timeline_overlap" for c in qc["timeline_conflicts"]))

        # 确认 worker 在遇 Visual QC FAIL 时以退出码 13 (GATE_BLOCKED) 阻断盲渲
        with tempfile.TemporaryDirectory() as tmp:
            req_p = Path(tmp) / "req.json"
            out_p = Path(tmp) / "out.json"
            req_p.write_text(
                json.dumps({"action": "render_windows", "params": {"overlay_spec": bad_spec, "backend": "hyperframes"}}),
                encoding="utf-8",
            )
            rc = worker_mod.main(["--in", str(req_p), "--out", str(out_p), "--workdir", tmp])
            self.assertEqual(rc, int(PluginExitCode.GATE_BLOCKED))


class OverlayBridgePluginIntegrationTests(unittest.TestCase):
    """通过 plugin_runner + uv 隔离环境跑通 overlay_bridge 完整协议、Pillow 接触表与 HyperFrames Chrome CDP 透明真渲。"""

    @unittest.skipUnless(shutil.which("uv") is not None, "需要 uv 运行插件子进程集成测试")
    def test_overlay_bridge_plugin_runner_compile_qc_and_contact_sheet(self) -> None:
        spec = _make_full_15_fx_spec()
        with tempfile.TemporaryDirectory(prefix="test-overlay-bridge-e2e-") as tmp:
            work = Path(tmp)
            cache_root = work / "cache"
            out_json = work / "compile_out.json"
            progress_events: list[dict[str, Any]] = []

            res = run_plugin(
                "overlay_bridge",
                ["--action", "compile", "--workdir", str(work)],
                input_payload={
                    "schema_version": "talkcut.plugin_req/v1",
                    "action": "compile",
                    "params": {
                        "overlay_spec": spec,
                        "emit_rk_specs": True,
                        "export_preview_html": True,
                        "cuts": [{"timeline_ms": 5000, "kind": "sentence_cut"}],
                    },
                },
                output_path=out_json,
                on_progress=progress_events.append,
                repo_root=REPO_ROOT,
                cache_root=cache_root,
            )
            self.assertTrue(res.ok, msg=f"stderr={res.stderr} error={res.error}")
            self.assertEqual(res.exit_code, int(PluginExitCode.OK))
            self.assertGreaterEqual(len(progress_events), 2)
            assert res.output_data is not None
            data = res.output_data["data"]
            self.assertTrue(Path(data["preview_html_path"]).is_file())
            self.assertTrue(Path(data["rk_batch"]["manifest_path"]).is_file())
            self.assertTrue(data["ffmpeg_fx"]["all_preserve_frame_count"])

            # 用隔离环境中的 Pillow 生成全透明 PNG（触发 empty_alpha FAIL）+ 正常透明 PNG + 接触表
            empty_png = work / "empty.png"
            good_png = work / "good.png"
            mk_png_cmd = [
                "uv", "run", "--project", str(OVERLAY_DIR), "--no-dev", "python", "-c",
                "from PIL import Image, ImageDraw; "
                f"Image.new('RGBA', (1080, 1920), (0,0,0,0)).save({str(empty_png)!r}); "
                "im = Image.new('RGBA', (1080, 1920), (0,0,0,0)); "
                "ImageDraw.Draw(im).rectangle([200, 960, 860, 1180], fill=(248, 188, 20, 255)); "
                f"im.save({str(good_png)!r})",
            ]
            env = dict(os.environ)
            env["UV_PROJECT_ENVIRONMENT"] = str(cache_root / "venvs" / "overlay_bridge-test")
            subprocess.run(mk_png_cmd, env=env, check=True)

            qc_res = run_plugin(
                "overlay_bridge",
                ["--action", "qc", "--workdir", str(work)],
                input_payload={
                    "schema_version": "talkcut.plugin_req/v1",
                    "action": "qc",
                    "params": {
                        "overlay_spec": spec,
                        "still_paths": {"ev_slam_01": str(empty_png), "ev_stamp_01": str(good_png)},
                        "contact_sheet_path": str(work / "qc" / "overlay_contact.jpg"),
                    },
                },
                output_path=work / "qc_out.json",
                repo_root=REPO_ROOT,
                cache_root=cache_root,
            )
            self.assertTrue(qc_res.ok, msg=qc_res.stderr)
            assert qc_res.output_data is not None
            qc_data = qc_res.output_data["data"]["qc"]
            self.assertEqual(qc_data["status"], "fail")
            ev_by_id = {e["event_id"]: e for e in qc_data["events"]}
            self.assertTrue(any(i["code"] == "empty_alpha" for i in ev_by_id["ev_slam_01"]["issues"]))
            self.assertEqual(ev_by_id["ev_stamp_01"]["status"], "pass")
            self.assertTrue((work / "qc" / "overlay_contact.jpg").is_file())

    @unittest.skipUnless(
        hf_mod.find_chrome_binary() is not None and shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None,
        "需要本机 Chrome + FFmpeg 才执行真实透明 Alpha 通道渲染校验",
    )
    def test_hyperframes_real_chrome_cdp_transparent_still_and_prores4444_mov(self) -> None:
        tiny_spec = {
            "schema_version": "talkcut.overlay_spec/v1",
            "project_id": "cdp-smoke",
            "cut_name": "default",
            "canvas": {"width": 360, "height": 640, "fps": 10.0, "duration_ms": 600, "aspect_ratio": "9x16"},
            "backend": {"preferred": "hyperframes", "codec": "prores_4444", "pad_ms": 0},
            "theme_tokens": {
                "primary": "#D4AF37",
                "accent": "#F5C542",
                "text_primary": "#FFFFFF",
                "bg_dark": "#0B0F1A",
                "safe_zone": {"top_px": 40, "bottom_px": 80, "left_px": 20, "right_px": 20},
            },
            "events": [
                {
                    "event_id": "ov_slam_smoke",
                    "kind": "slam",
                    "renderer_track": "overlay_alpha",
                    "start_ms": 0,
                    "end_ms": 600,
                    "position": {"x": "center", "y": 320, "anchor": "center"},
                    "style": {"font_size": 72, "color": "#F8BC14"},
                    "payload": {
                        "text": "不要钱",
                        "entrance": "sweep",
                        "start_scale": 1.35,
                        "end_scale": 1.0,
                        "stop_ms": 125,
                        "motion_blur_px": 3.0,
                        "gold_sheen": True,
                    },
                }
            ],
        }
        compiled = spec_mod.compile_overlay_spec(tiny_spec, backend_name="hyperframes")
        adapter = hf_mod.HyperFramesAdapter()

        with tempfile.TemporaryDirectory(prefix="test-hf-cdp-") as tmp:
            work = Path(tmp)
            still_png = work / "slam_peak.png"
            adapter.render_still(
                compiled["render_windows"][0],
                0.30,
                compiled["spec"]["canvas"],
                compiled["spec"]["theme_tokens"],
                still_png,
            )
            self.assertTrue(still_png.is_file())
            self.assertTrue(still_png.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))

            # 渲染真实透明通道 ProRes 4444 .mov（yuva444p10le），并验证二次调用命中 SHA-256 缓存！
            cache_dir = work / "ov_cache"
            clips1 = adapter.render_windows(
                compiled["render_windows"],
                compiled["spec"]["canvas"],
                compiled["spec"]["theme_tokens"],
                work / "out1",
                codec="prores_4444",
                cache_dir=cache_dir,
            )
            self.assertEqual(len(clips1), 1)
            self.assertFalse(clips1[0]["cached"])
            mov_path = Path(clips1[0]["path"])
            self.assertTrue(mov_path.is_file())

            # ffprobe 验证确为 yuva444p10le 透明 Alpha 编码
            probe = subprocess.run(
                [
                    shutil.which("ffprobe") or "ffprobe",
                    "-v", "error",
                    "-select_streams", "v:0",
                    "-show_entries", "stream=codec_name,pix_fmt,width,height",
                    "-of", "json",
                    str(mov_path),
                ],
                capture_output=True, text=True, check=True,
            )
            stream = json.loads(probe.stdout)["streams"][0]
            self.assertEqual(stream["codec_name"], "prores")
            self.assertIn(stream["pix_fmt"], {"yuva444p10le", "yuva444p12le"})
            self.assertEqual(stream["width"], 360)
            self.assertEqual(stream["height"], 640)

            # 进一步通过隔离 Pillow 确认静帧 PNG 确为「透明背景 + 非空前景」（绝非全透明或全白底）
            if shutil.which("uv") is not None:
                check_alpha = subprocess.run(
                    [
                        "uv", "run", "--project", str(OVERLAY_DIR), "--no-dev", "python", "-c",
                        f"from PIL import Image; im = Image.open({str(still_png)!r}).convert('RGBA'); "
                        "lo, hi = im.getchannel('A').getextrema(); print(lo, hi)",
                    ],
                    env={**os.environ, "UV_PROJECT_ENVIRONMENT": str(work / "uv_venv")},
                    capture_output=True, text=True, check=True,
                )
                a_lo, a_hi = (int(x) for x in check_alpha.stdout.strip().split())
                self.assertEqual(a_lo, 0, msg="HyperFrames 透明底必须存在 alpha=0 像素")
                self.assertGreater(a_hi, 200, msg="HyperFrames 峰值帧 slam 前景必须非空")

            # 第二次相同输入必须秒级命中窗口 SHA-256 缓存
            clips2 = adapter.render_windows(
                compiled["render_windows"],
                compiled["spec"]["canvas"],
                compiled["spec"]["theme_tokens"],
                work / "out2",
                codec="prores_4444",
                cache_dir=cache_dir,
            )
            self.assertTrue(clips2[0]["cached"])
            self.assertEqual(clips2[0]["render_seconds"], 0.0)


if __name__ == "__main__":
    unittest.main()
