from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from cutpoint_lab.brand_profile import default_brand_profile
from cutpoint_lab.contracts import SCHEMA_CAMERA_PLAN, validate_contract
from cutpoint_lab.plugin_runner import PluginExitCode, run_plugin
from cutpoint_lab.polish.light_director import (
    LightDirectorPolicy,
    build_camera_filtergraph,
    build_center_camera_plan,
    compute_side_crop_rects,
    correlate_speakers_to_sides,
    detect_framing_recommendation,
    fuse_visual_and_diarization,
    generate_light_director_plan,
    locate_mouth_rois_from_grid_energy,
    normalize_activity_curve,
    run_light_director_fsm,
    validate_camera_plan,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
CAMERA_CV_DIR = REPO_ROOT / "plugins" / "camera_cv"
if str(CAMERA_CV_DIR) not in sys.path:
    sys.path.insert(0, str(CAMERA_CV_DIR))

import light_asd_director  # noqa: E402
import yunet_tracker  # noqa: E402


class LightDirectorAndCameraCvTests(unittest.TestCase):
    def test_interview_auto_detection_decision_matrix(self) -> None:
        brand = default_brand_profile("test")
        two_speakers = [
            {"speaker_id": "spk_0", "label": "Michael", "total_ms": 40000, "ratio": 0.40},
            {"speaker_id": "spk_1", "label": "嘉宾", "total_ms": 60000, "ratio": 0.60},
            {"speaker_id": "spk_noise", "label": "背景杂音", "total_ms": 1200, "ratio": 0.01},
        ]

        # 1. 横转竖 + >=2 有效说话人 + interview_auto_camera=False -> 输出确认提示
        brand["camera"]["interview_auto_camera"] = False
        rec = detect_framing_recommendation((1920, 1080), two_speakers, "9:16", brand)
        self.assertTrue(rec["needs_confirmation"])
        self.assertFalse(rec["auto_activated"])
        self.assertEqual(rec["recommended_tier"], "light-director")
        self.assertIsNotNone(rec["interview_camera_prompt"])
        self.assertEqual(len(rec["active_speakers"]), 2)
        self.assertEqual(len(rec["interview_camera_prompt"]["options"]), 3)

        # 2. interview_auto_camera=True -> 自动激活 interview_default_tier
        brand["camera"]["interview_auto_camera"] = True
        brand["camera"]["interview_default_tier"] = "light-director"
        rec_auto = detect_framing_recommendation((1920, 1080), two_speakers, "9:16", brand)
        self.assertTrue(rec_auto["auto_activated"])
        self.assertFalse(rec_auto["needs_confirmation"])
        self.assertEqual(rec_auto["selected_tier"], "light-director")

        # 3. >=3 有效说话人 -> 附带 heavy-director 升级提示
        three_speakers = [
            {"speaker_id": "spk_0", "label": "A", "total_ms": 30000, "ratio": 0.34},
            {"speaker_id": "spk_1", "label": "B", "total_ms": 30000, "ratio": 0.33},
            {"speaker_id": "spk_2", "label": "C", "total_ms": 30000, "ratio": 0.33},
        ]
        rec_3p = detect_framing_recommendation((1920, 1080), three_speakers, "9:16", brand)
        self.assertEqual(rec_3p["recommended_tier"], "heavy-director")
        self.assertIsNotNone(rec_3p["upgrade_hint"])

        # 4. 单人或源片本为竖屏 -> 保持 Tier 0 center
        rec_solo = detect_framing_recommendation((1920, 1080), [two_speakers[0]], "9:16", brand)
        self.assertEqual(rec_solo["selected_tier"], "center")
        self.assertFalse(rec_solo["needs_confirmation"])

        rec_portrait = detect_framing_recommendation((1080, 1920), two_speakers, "9:16", brand)
        self.assertEqual(rec_portrait["selected_tier"], "center")

        # 5. 显式参数无条件服从
        rec_explicit = detect_framing_recommendation(
            (1920, 1080), two_speakers, "9:16", brand, requested_framing="center"
        )
        self.assertEqual(rec_explicit["selected_tier"], "center")
        self.assertFalse(rec_explicit["needs_confirmation"])

    def test_tier0_center_plan_and_filtergraph(self) -> None:
        plan = build_center_camera_plan((1920, 1080), 15000, target_aspect="9:16", fps=30.0)
        self.assertEqual(validate_contract(plan, SCHEMA_CAMERA_PLAN), [])
        self.assertEqual(plan["tier"], "center")
        self.assertEqual(len(plan["shots"]), 1)
        self.assertEqual(plan["shots"][0]["render_style"], "letterbox_center")

        fg = build_camera_filtergraph(plan)
        self.assertEqual(fg["mode"], "single_shot")
        self.assertFalse(fg["has_focus_shots"])
        self.assertIn("pad=1080:1920", fg["filters"][0])

    def test_light_director_fsm_hysteresis_both_active_silent_breather_and_cut_snap(self) -> None:
        # 构造 32 秒 @ 10Hz = 320 帧合成活动曲线：
        # 0..24s: 左侧持续讲话（测试开场 0.8s 全景 + 20s 连续特写强制 2s 全景呼吸）
        # 24..26.5s: 双侧同时开口 >= 0.85（测试保守退回 WIDE + 写 review_ranges）
        # 26.5..29.5s: 右侧持续讲话（切向 RIGHT，并测试硬切点吸附）
        # 29.5..32.0s: 双侧静默 <= 0.15（测试静默退回 WIDE）
        n = 320
        sl = [0.0] * n
        sr = [0.0] * n
        for i in range(0, 240):
            sl[i] = 1.0
            sr[i] = 0.05
        # 在第 5.0s~5.3s 注入 0.3s 短插话干扰（不应打断左特写）
        for i in range(50, 53):
            sl[i] = 0.1
            sr[i] = 1.0
        for i in range(240, 265):
            sl[i] = 1.1
            sr[i] = 1.1
        for i in range(265, 295):
            sl[i] = 0.05
            sr[i] = 1.0
        for i in range(295, 320):
            sl[i] = 0.02
            sr[i] = 0.03

        l_roi, r_roi = locate_mouth_rois_from_grid_energy(
            [[0, 1, 0, 0], [0, 5, 2, 0], [0, 1, 0, 0], [0, 0, 0, 0]],
            [[0, 0, 1, 0], [0, 2, 6, 0], [0, 0, 1, 0], [0, 0, 0, 0]],
            (1920, 1080),
        )
        crop_l, crop_r = compute_side_crop_rects((1920, 1080), l_roi, r_roi, (1080, 1920))
        # 左右特写绝不越过中线 x=960
        self.assertLessEqual(crop_l[0] + crop_l[2], 960)
        self.assertGreaterEqual(crop_r[0], 960)

        shots, review_ranges = run_light_director_fsm(
            sl,
            sr,
            duration_ms=32000,
            source_size=(1920, 1080),
            crop_left=crop_l,
            crop_right=crop_r,
            cuts_ms=[1200, 26950],
            speaker_side_map={"spk_0": "left", "spk_1": "right"},
            policy=LightDirectorPolicy(),
        )

        plan = {
            "schema_version": SCHEMA_CAMERA_PLAN,
            "tier": "light-director",
            "source_size": [1920, 1080],
            "target_size": [1080, 1920],
            "duration_ms": 32000,
            "shots": shots,
            "review_ranges": review_ranges,
        }
        self.assertEqual(validate_camera_plan(plan), [])

        # 开场必须先 WIDE 建立空间
        self.assertEqual(shots[0]["mode"], "wide")
        self.assertEqual(shots[0]["shot_reason"], "establish_context")
        # 存在 20s 触发的全景呼吸镜头
        reasons = [s["shot_reason"] for s in shots]
        self.assertIn("conversation_context", reasons)
        # 存在双侧同时活跃退回全景与 review_ranges 记录
        self.assertIn("both_active_wide", reasons)
        self.assertTrue(any(rr["reason"] == "ambiguous_activity" for rr in review_ranges))
        # 验证最短聚焦镜头 >= 2.2s（扣掉 ±250ms 吸附容差）
        for sh in shots:
            if sh["mode"] == "focus":
                self.assertGreaterEqual(sh["end_ms"] - sh["start_ms"], 1950)

    def test_speaker_correlation_and_fusion(self) -> None:
        # 0..10s spk_0 左边动；10..20s spk_1 右边动
        z_l = [1.0] * 100 + [0.05] * 100
        z_r = [0.05] * 100 + [1.0] * 100
        speakers = [
            {"speaker_id": "spk_0", "total_ms": 10000, "turns": [{"start_ms": 0, "end_ms": 10000}]},
            {"speaker_id": "spk_1", "total_ms": 10000, "turns": [{"start_ms": 10000, "end_ms": 20000}]},
        ]
        mapping = correlate_speakers_to_sides(z_l, z_r, speakers)
        self.assertEqual(mapping, {"spk_0": "left", "spk_1": "right"})

        fl, fr = fuse_visual_and_diarization(z_l, z_r, speakers, mapping)
        self.assertGreater(fl[50], fr[50])
        self.assertGreater(fr[150], fl[150])

        # 归一化曲线清洗验证
        raw = [1.0] * 30 + [12.0] * 30 + [1.0] * 30
        norm = normalize_activity_curve(raw)
        self.assertLess(norm[5], 0.2)
        self.assertGreater(norm[45], 0.8)

    def test_camera_plan_validation_and_over_60_shots_expression_mode(self) -> None:
        # 构造 65 段镜头测试自动切换逐帧表达式模式（防 split=N OOM / ARG_MAX）
        shots = []
        for i in range(65):
            shots.append(
                {
                    "id": f"shot_{i + 1:04d}",
                    "start_ms": i * 1000,
                    "end_ms": (i + 1) * 1000,
                    "mode": "wide" if i % 2 == 0 else "focus",
                    "crop_rect": [0, 0, 1920, 1080] if i % 2 == 0 else [120, 0, 608, 1080],
                    "render_style": "letterbox_center" if i % 2 == 0 else "fill_portrait",
                    "shot_reason": "test",
                }
            )
        plan = {
            "schema_version": SCHEMA_CAMERA_PLAN,
            "tier": "light-director",
            "source_size": [1920, 1080],
            "target_size": [1080, 1920],
            "duration_ms": 65000,
            "shots": shots,
        }
        self.assertEqual(validate_camera_plan(plan), [])
        fg = build_camera_filtergraph(plan)
        self.assertEqual(fg["mode"], "frame_expression")
        self.assertIn("eval=frame", fg["filters"][0])

        # 奇数坐标与越界拦截
        bad_plan = {
            "schema_version": SCHEMA_CAMERA_PLAN,
            "tier": "light-director",
            "source_size": [1920, 1080],
            "target_size": [1080, 1920],
            "duration_ms": 2000,
            "shots": [
                {"id": "s1", "start_ms": 0, "end_ms": 2000, "mode": "focus", "crop_rect": [11, 0, 608, 1080]},
            ],
        }
        errs = validate_camera_plan(bad_plan)
        self.assertTrue(any("偶数" in e for e in errs))

    @unittest.skipUnless(shutil.which("ffmpeg"), "需要本机 ffmpeg")
    def test_real_ffmpeg_light_director_end_to_end(self) -> None:
        """合成 4s 真实双侧闪烁视频，验证纯 FFmpeg tblend 嘴部活动曲线与 camera_plan 生成。"""

        with tempfile.TemporaryDirectory() as tmp:
            vid = Path(tmp) / "interview.mp4"
            # 0..2s 左侧变化 + 2..4s 右侧变化
            cmd = [
                "ffmpeg",
                "-hide_banner",
                "-v",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "color=c=0x111111:s=640x360:r=15:d=4",
                "-vf",
                "geq=lum='if(lt(T,2)*lt(X,300),128+100*sin(T*25),if(gte(T,2)*gt(X,340),128+100*sin(T*25),30))':cb=128:cr=128",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-pix_fmt",
                "yuv420p",
                str(vid),
            ]
            proc = subprocess.run(cmd, check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)

            plan = generate_light_director_plan(
                vid,
                (640, 360),
                4000,
                target_aspect="9:16",
                fps=15.0,
            )
            self.assertEqual(validate_camera_plan(plan), [])
            self.assertEqual(plan["tier"], "light-director")
            self.assertGreaterEqual(len(plan["shots"]), 1)

    def test_camera_cv_tracker_collision_crop_and_asd_director_fsm(self) -> None:
        # 1. EMA 跨 layout_epoch 绝不插值
        b0 = yunet_tracker.FaceBox(100, 100, 120, 140, score=0.95, track_id=1, time_ms=0, layout_epoch=1)
        b1 = yunet_tracker.FaceBox(900, 120, 120, 140, score=0.95, track_id=1, time_ms=500, layout_epoch=2)
        smoothed = yunet_tracker.smooth_face_track_ema([b0, b1], alpha=0.35)
        self.assertEqual(smoothed[1].x, 900.0)

        # 2. 单人走动死区 (< 4% W 不动) 与限速
        centers = yunet_tracker.stabilize_solo_pan_centers([(0, 500.0), (500, 520.0), (1500, 950.0)], frame_width=1000)
        self.assertEqual(centers[1][1], 500.0)  # 2% < 4% 死区不动
        self.assertLessEqual(centers[2][1] - 500.0, 125.0)  # <= 12% W/s

        # 3. 防碰撞单人裁切：两人分居左右安全可裁，紧挨重叠则返回 None
        safe_crop = light_asd_director.compute_collision_safe_crop(
            {"x": 260, "y": 240, "w": 160, "h": 200},
            [{"x": 1460, "y": 240, "w": 160, "h": 200, "coverage": 0.9}],
            (1920, 1080),
            (1080, 1920),
        )
        self.assertIsNotNone(safe_crop)
        assert safe_crop is not None
        self.assertLess(safe_crop[0] + safe_crop[2], 1460)

        unsafe_crop = light_asd_director.compute_collision_safe_crop(
            {"x": 500, "y": 240, "w": 160, "h": 200},
            [{"x": 540, "y": 240, "w": 160, "h": 200, "coverage": 0.95}],
            (1920, 1080),
            (1080, 1920),
        )
        self.assertIsNone(unsafe_crop)

        # 4. 重导播 FSM：0.8s 先全景 + 20s 呼吸 + 画外音/重叠说话退全景 + 短插话不切特写
        windows = [
            # 0..25s spk_0 清晰开口
            {
                "start_ms": 0,
                "end_ms": 25000,
                "audio_speaker_id": "spk_0",
                "layout_state": "stable",
                "layout_key": "split_2",
                "face_tracks": [
                    {"track_id": 1, "speaker_id": "spk_0", "coverage": 0.95, "asd_score": 2.4, "box": {"x": 260, "y": 240, "w": 160, "h": 200}},
                    {"track_id": 2, "speaker_id": "spk_1", "coverage": 0.95, "asd_score": -0.5, "box": {"x": 1460, "y": 240, "w": 160, "h": 200}},
                ],
            },
            # 25..26s 短插话 (< 1.4s)
            {
                "start_ms": 25000,
                "end_ms": 26000,
                "audio_speaker_id": "spk_1",
                "layout_state": "stable",
                "layout_key": "split_2",
                "face_tracks": [
                    {"track_id": 1, "speaker_id": "spk_0", "coverage": 0.95, "asd_score": -0.3, "box": {"x": 260, "y": 240, "w": 160, "h": 200}},
                    {"track_id": 2, "speaker_id": "spk_1", "coverage": 0.95, "asd_score": 2.1, "box": {"x": 1460, "y": 240, "w": 160, "h": 200}},
                ],
            },
            # 26..29s 重叠说话（分差 < 1.0）
            {
                "start_ms": 26000,
                "end_ms": 29000,
                "audio_speaker_id": "spk_1",
                "layout_state": "stable",
                "layout_key": "split_2",
                "face_tracks": [
                    {"track_id": 1, "speaker_id": "spk_0", "coverage": 0.95, "asd_score": 1.6, "box": {"x": 260, "y": 240, "w": 160, "h": 200}},
                    {"track_id": 2, "speaker_id": "spk_1", "coverage": 0.95, "asd_score": 1.9, "box": {"x": 1460, "y": 240, "w": 160, "h": 200}},
                ],
            },
            # 29..32s 画外音（最高分 < 0.8）
            {
                "start_ms": 29000,
                "end_ms": 32000,
                "audio_speaker_id": "spk_2",
                "layout_state": "stable",
                "layout_key": "split_2",
                "face_tracks": [
                    {"track_id": 1, "speaker_id": "spk_0", "coverage": 0.95, "asd_score": 0.1, "box": {"x": 260, "y": 240, "w": 160, "h": 200}},
                ],
            },
        ]
        plan = light_asd_director.build_heavy_director_plan(
            windows,
            source_size=(1920, 1080),
            target_size=(1080, 1920),
            duration_ms=32000,
        )
        self.assertEqual(validate_contract(plan, SCHEMA_CAMERA_PLAN), [])
        reasons = [s["shot_reason"] for s in plan["shots"]]
        self.assertIn("establish_context", reasons)
        self.assertIn("conversation_context", reasons)
        self.assertIn("brief_interjection_context", reasons)
        self.assertIn("ambiguous_activity", reasons)
        self.assertIn("no_audible_face", reasons)
        review_reasons = {r["reason"] for r in plan["review_ranges"]}
        self.assertIn("ambiguous_activity", review_reasons)
        self.assertIn("no_audible_face", review_reasons)

    def test_camera_cv_worker_returns_exit_code_10_on_missing_deps(self) -> None:
        """缺模型/CV 依赖时 worker 必须干净返回退出码 10，绝不崩溃。"""

        with tempfile.TemporaryDirectory() as tmp:
            out_json = Path(tmp) / "res.json"
            with mock.patch.dict(os.environ, {"CUTPOINT_PLUGIN_PYTHON_CAMERA_CV": sys.executable}):
                res = run_plugin(
                    "camera_cv",
                    ["--action", "direct"],
                    input_payload={
                        "action": "direct",
                        "params": {
                            "video_path": str(Path(tmp) / "missing.mp4"),
                            "source_size": [1920, 1080],
                            "target_size": [1080, 1920],
                            "duration_ms": 5000,
                            "require_models": True,
                        },
                    },
                    output_path=out_json,
                    repo_root=REPO_ROOT,
                    check=False,
                )
            self.assertFalse(res.ok)
            self.assertEqual(res.exit_code, int(PluginExitCode.MISSING_DEP))
            self.assertEqual(res.exit_category, PluginExitCode.MISSING_DEP)
            self.assertIsNotNone(res.output_data)
            self.assertEqual(res.output_data["error"]["fallback_tier"], "light-director")


if __name__ == "__main__":
    unittest.main()
