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
from cutpoint_lab.contracts import (
    SCHEMA_BROLL_PLAN,
    SCHEMA_CAMERA_PLAN,
    SCHEMA_HANDOFF,
    SCHEMA_POLISH_MANIFEST,
    SCHEMA_SFX_PLAN,
    atomic_write_json,
    file_sha256,
    read_json,
    validate_contract,
)
from cutpoint_lab.polish.copy_sheet import COPY_STATUS_CONFIRMED, COPY_STATUS_PENDING, apply_copy_sheet
from cutpoint_lab.polish.light_director import build_center_camera_plan
from cutpoint_lab.polish.orchestrator import (
    PolishError,
    PolishOrchestrator,
    _escape_ffmpeg_filter_path,
    _sanitize_ffmpeg_hex_color,
    build_single_pass_filtergraph,
    load_polish_input_context,
    parse_and_validate_srt,
    run_machine_qc,
)


REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_test_video(path: Path, *, duration_s: float = 2.0, width: int = 640, height: int = 360) -> None:
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-v",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=size={width}x{height}:rate=24:duration={duration_s}",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=440:sample_rate=48000:duration={duration_s}",
        "-af",
        "volume=-16dB",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        str(path),
    ]
    proc = subprocess.run(cmd, check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"合成测试视频失败: {proc.stderr}")


def _make_test_wav(path: Path, *, duration_s: float = 0.3) -> None:
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-v",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=880:sample_rate=48000:duration={duration_s}",
        "-ac",
        "2",
        str(path),
    ]
    proc = subprocess.run(cmd, check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"合成测试音频失败: {proc.stderr}")


class PolishOrchestratorTests(unittest.TestCase):
    def test_srt_strict_validation_blocks_overlap_and_ass_control_chars(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            good = root / "good.srt"
            good.write_text(
                "1\n00:00:00,000 --> 00:00:02,000\n第一句正常字幕\n\n2\n00:00:02,100 --> 00:00:04,000\n第二句正常字幕\n",
                encoding="utf-8",
            )
            segs = parse_and_validate_srt(good, duration_ms=5000)
            self.assertEqual(len(segs), 2)

            overlap = root / "overlap.srt"
            overlap.write_text(
                "1\n00:00:00,000 --> 00:00:02,500\nA\n\n2\n00:00:02,000 --> 00:00:04,000\nB\n",
                encoding="utf-8",
            )
            with self.assertRaises(PolishError) as ctx_ov:
                parse_and_validate_srt(overlap)
            self.assertIn("重叠", str(ctx_ov.exception))

            bad_ass = root / "bad_ass.srt"
            bad_ass.write_text(
                "1\n00:00:00,000 --> 00:00:02,000\n禁止{\\c&H00FF00&}控制符\n",
                encoding="utf-8",
            )
            with self.assertRaises(PolishError) as ctx_ass:
                parse_and_validate_srt(bad_ass)
            self.assertIn("ASS 控制字符", str(ctx_ass.exception))

    def test_single_pass_filtergraph_z_order_audio_guardrails_and_broll_lock_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            video = root / "edited.mp4"
            video.write_bytes(b"fake-video")
            broll_asset = root / "broll_01.mp4"
            broll_asset.write_bytes(b"fake-broll")
            backdrop = root / "overlay.png"
            backdrop.write_bytes(b"fake-png")
            ass_file = root / "captions.ass"
            ass_file.write_text("[Script Info]\n", encoding="utf-8")
            ov_mov = root / "win_01.mov"
            ov_mov.write_bytes(b"fake-mov")
            bgm = root / "bgm.mp3"
            bgm.write_bytes(b"fake-bgm")
            sfx_wav = root / "whoosh.wav"
            sfx_wav.write_bytes(b"fake-wav")

            brand = default_brand_profile("test")
            cam_center = build_center_camera_plan((1920, 1080), 10000, target_aspect="9:16")

            # 1. 未锁定的 broll_plan 必须零开销跳过
            unlocked_broll = {
                "schema_version": SCHEMA_BROLL_PLAN,
                "project_id": "p1",
                "cut_name": "default",
                "status": "draft",
                "assets_ready": True,
                "slots": [
                    {
                        "slot_id": "br_01",
                        "enabled": True,
                        "start_ms": 2000,
                        "end_ms": 5000,
                        "mode": "cover",
                        "local_path": str(broll_asset),
                        "mute_audio": True,
                    }
                ],
            }
            fg_skip = build_single_pass_filtergraph(
                video_path=video,
                duration_ms=10000,
                camera_plan=cam_center,
                brand_profile=brand,
                broll_plan=unlocked_broll,
                has_voice_audio=True,
            )
            self.assertEqual(fg_skip["broll_slots_applied"], 0)
            self.assertEqual(len(fg_skip["inputs"]), 1)

            # 2. 全功能单遍滤镜图：Z-Order + tpad 在 ass 之前 + 统一外接 sfx_engine 终混母带（零内联 sidechaincompress）
            locked_broll = {**unlocked_broll, "status": "locked", "assets_ready": True}
            master_audio = root / "master_audio.m4a"
            master_audio.write_bytes(b"fake-master-audio")
            sfx_plan = {
                "schema_version": SCHEMA_SFX_PLAN,
                "project_id": "p1",
                "cut_name": "default",
                "enabled": True,
                "master_limits": {"max_true_peak_dbtp": -3.0},
                "bgm": {"enabled": True, "base_volume_db": -20.0, "fade_in_ms": 800, "fade_out_ms": 1200},
                "events": [
                    {
                        "sfx_id": "sfx_01",
                        "enabled": True,
                        "play_at_ms": 3000,
                        "trigger_source": "overlay_event",
                        "asset": {"local_path": str(sfx_wav)},
                        "envelope": {"gain_db": -10.0},
                    }
                ],
            }
            fg_full = build_single_pass_filtergraph(
                video_path=video,
                duration_ms=10000,
                camera_plan=cam_center,
                brand_profile=brand,
                cuts_ms=[4000, 7500],
                jump_cut_zoom=True,
                broll_plan=locked_broll,
                project_dir=root,
                backdrop_png=backdrop,
                ass_path=ass_file,
                overlay_windows=[{"window_id": "win_01", "start_ms": 2000, "end_ms": 4000, "path": str(ov_mov)}],
                sfx_plan=sfx_plan,
                bgm_path=bgm,
                master_audio_path=master_audio,
                has_voice_audio=True,
                tail_pad_s=0.5,
            )
            fc = fg_full["filter_complex_text"]
            self.assertTrue(fg_full["jump_cut_applied"])
            self.assertEqual(fg_full["broll_slots_applied"], 1)
            self.assertEqual(fg_full["overlay_windows_applied"], 1)
            self.assertTrue(fg_full["bgm_applied"])
            self.assertEqual(fg_full["sfx_events_applied"], 1)

            # Z-order 严格递增校验
            idx_cam = fc.index("[v_cam]")
            idx_jc = fc.index("[v_jc]")
            idx_br = fc.index("[v_br0]")
            idx_tpad = fc.index("tpad=stop_mode=clone")
            idx_bg = fc.index("[v_bg]")
            idx_ass = fc.index("ass=filename=")
            idx_ov = fc.index("[v_ov0]")
            self.assertTrue(idx_cam < idx_jc < idx_br < idx_tpad < idx_bg < idx_ass < idx_ov)

            # 统一音频母带接入校验：零内联 sidechaincompress，直接映射 sfx_engine 终混母带输入
            self.assertNotIn("sidechaincompress", fc)
            self.assertTrue(fg_full["master_audio_used"])
            self.assertTrue(fg_full["audio_mixed"])
            self.assertEqual(fg_full["audio_map"], f"{len(fg_full['inputs']) - 1}:a:0")
            self.assertEqual(fg_full["inputs"][-1], ["-i", str(master_audio)])

            # 3. 导播含 focus 特写镜头时必须自动禁用跳切推近
            focus_cam = {
                "schema_version": SCHEMA_CAMERA_PLAN,
                "tier": "light-director",
                "source_size": [1920, 1080],
                "target_size": [1080, 1920],
                "duration_ms": 10000,
                "shots": [
                    {"id": "shot_0001", "start_ms": 0, "end_ms": 2000, "mode": "wide", "crop_rect": [0, 0, 1920, 1080]},
                    {"id": "shot_0002", "start_ms": 2000, "end_ms": 10000, "mode": "focus", "crop_rect": [120, 0, 608, 1080]},
                ],
            }
            fg_focus = build_single_pass_filtergraph(
                video_path=video,
                duration_ms=10000,
                camera_plan=focus_cam,
                brand_profile=brand,
                cuts_ms=[4000, 7500],
                jump_cut_zoom=True,
                has_voice_audio=False,
            )
            self.assertFalse(fg_focus["jump_cut_applied"])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要本机 ffmpeg/ffprobe")
    def test_handoff_tamper_detection_heavy_fallback_and_real_single_pass_render(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            exports_dir = root / "exports"
            exports_dir.mkdir(parents=True)
            vid_path = exports_dir / "edited.mp4"
            _make_test_video(vid_path, duration_s=2.0, width=640, height=360)
            vid_sha = file_sha256(vid_path)

            srt_path = exports_dir / "edited.srt"
            srt_path.write_text("1\n00:00:00,000 --> 00:00:01,800\n单遍合成冒烟测试\n", encoding="utf-8")

            handoff = {
                "schema_version": SCHEMA_HANDOFF,
                "mode": "from_talkcut",
                "project_id": "20261130-smoke",
                "cut_name": "default",
                "source": {"path": str(vid_path), "duration_ms": 2000, "width": 640, "height": 360, "fps": 24.0},
                "edited": {
                    "video_rel_path": "exports/edited.mp4",
                    "srt_rel_path": "exports/edited.srt",
                    "sha256": vid_sha,
                    "duration_ms": 2000,
                    "width": 640,
                    "height": 360,
                    "fps": 24.0,
                },
                "audio": {"sample_rate": 48000, "channels": 2, "measured_lufs": -16.0},
                "pacing": {"speed": 1.0},
                "theme": {"title": "单遍合成测试", "subtitle": "真实 FFmpeg"},
                "speakers": [
                    {"speaker_id": "spk_0", "label": "A", "total_ms": 1000, "ratio": 0.5, "turns": [{"start_ms": 0, "end_ms": 1000}]},
                    {"speaker_id": "spk_1", "label": "B", "total_ms": 1000, "ratio": 0.5, "turns": [{"start_ms": 1000, "end_ms": 2000}]},
                ],
                "chapters": [{"chapter_id": "ch_01", "index": 1, "short_title": "开场", "start_ms": 0, "end_ms": 2000}],
                "quotes": [],
                "segments": [{"id": "seg_0001", "start_ms": 0, "end_ms": 1800, "text": "单遍合成冒烟测试"}],
                "source_spans": [
                    {"span_index": 0, "source_start_ms": 0, "source_end_ms": 2000, "out_start_ms": 0, "out_end_ms": 2000, "speed": 1.0}
                ],
                "cuts_ms": [],
                "cuts": [],
                "qc": {
                    "machine_qc": {"status": "pass"},
                    "semantic_review": {"status": "pass", "issues_found": 0},
                    "copy_confirmation": {"status": "pending"},
                    "human_review": {"status": "pending"},
                },
            }
            self.assertEqual(validate_contract(handoff, SCHEMA_HANDOFF), [])
            handoff_path = atomic_write_json(root / "handoff.json", handoff)

            # 1. 篡改 SHA-256 必须拦截
            bad_handoff = {**handoff, "edited": {**handoff["edited"], "sha256": "0" * 64}}
            bad_hpath = atomic_write_json(root / "bad_handoff_dir" / "handoff.json", bad_handoff)
            (root / "bad_handoff_dir" / "exports").mkdir(parents=True)
            shutil.copy2(vid_path, root / "bad_handoff_dir" / "exports" / "edited.mp4")
            with self.assertRaises(PolishError) as ctx_tamper:
                load_polish_input_context(bad_hpath)
            self.assertIn("SHA-256 校验失败", str(ctx_tamper.exception))

            # 2. 正常初始化 + Gate 2 未确认阻断渲染
            orch = PolishOrchestrator(repo_root=REPO_ROOT)
            init_res = orch.init_project(handoff_path, aspect="9:16", framing="auto")
            self.assertTrue(init_res["ok"])

            with self.assertRaises(PolishError) as ctx_gate2:
                orch.render(handoff_path, aspect="9:16", encoder="libx264")
            self.assertIn("Gate 2 文案尚未锁版", str(ctx_gate2.exception))

            # 3. 锁版 Gate 2 文案表
            sheet_path = Path(init_res["copy_sheet_path"])
            sheet_txt = sheet_path.read_text(encoding="utf-8").replace(COPY_STATUS_PENDING, COPY_STATUS_CONFIRMED)
            sheet_path.write_text(sheet_txt, encoding="utf-8")
            apply_copy_sheet(init_res["polish_spec_path"], sheet_path, approval="单元测试确认锁版")

            # 4. 测试 heavy-director 缺依赖（exit 10）自动回退 Tier 1 light-director 并完成真实单遍合成
            with mock.patch.dict(os.environ, {"CUTPOINT_PLUGIN_PYTHON_CAMERA_CV": sys.executable}):
                render_res = orch.render(
                    handoff_path,
                    aspect="9:16",
                    framing="heavy-director",
                    encoder="libx264",
                    skip_cover=True,
                )

            self.assertTrue(render_res["ok"])
            manifest = render_res["manifest"]
            self.assertEqual(validate_contract(manifest, SCHEMA_POLISH_MANIFEST), [])
            self.assertEqual(manifest["pipeline_config"]["framing_tier"], "light-director")
            self.assertTrue(any("回退 Tier 1 light-director" in w for w in render_res["warnings"]))
            self.assertTrue(Path(render_res["filter_complex_path"]).is_file())
            self.assertEqual(manifest["outputs"]["final_video"]["width"], 1080)
            self.assertEqual(manifest["outputs"]["final_video"]["height"], 1920)
            self.assertTrue(manifest["qc"]["machine_qc"]["decode_ok"])
            self.assertTrue(manifest["qc"]["machine_qc"]["color_bt709_ok"])
            self.assertEqual(manifest["qc"]["human_review"]["status"], "pending")
            self.assertEqual(manifest["qc"]["copy_confirmation"]["status"], "confirmed")

            # 5. 二次运行命中缓存，绝不重编码
            render_res2 = orch.render(
                handoff_path,
                aspect="9:16",
                framing="light-director",
                encoder="libx264",
                skip_cover=True,
            )
            self.assertIn("final_composite", render_res2["manifest"]["execution"]["cache_hits"])

            # 6. 模式 2：外部独立 MP4 + --visual-only
            ext_mp4 = root / "standalone.mp4"
            shutil.copy2(vid_path, ext_mp4)
            ctx_ext, _ = load_polish_input_context(ext_mp4, visual_only=True)
            self.assertEqual(ctx_ext.mode, "standalone_video")
            self.assertIsNone(ctx_ext.srt_path)

            # 7. 真实 FFmpeg 单遍含 BGM 侧链压低 + SFX + 锁定 B-roll + 同步 NLE 导出验证
            bgm_wav = root / "bgm.wav"
            sfx_wav = root / "whoosh.wav"
            broll_vid = root / "broll_clip.mp4"
            _make_test_wav(bgm_wav, duration_s=1.0)
            _make_test_wav(sfx_wav, duration_s=0.25)
            _make_test_video(broll_vid, duration_s=1.0, width=640, height=360)

            broll_plan_path = atomic_write_json(
                root / "broll" / "broll_plan.json",
                {
                    "schema_version": SCHEMA_BROLL_PLAN,
                    "project_id": "20261130-smoke",
                    "cut_name": "default",
                    "handoff_sha256": file_sha256(handoff_path),
                    "status": "locked",
                    "assets_ready": True,
                    "slots": [
                        {
                            "slot_id": "br_01",
                            "enabled": True,
                            "start_ms": 500,
                            "end_ms": 1300,
                            "mode": "overlay",
                            "local_path": str(broll_vid),
                            "fade_ms": 150,
                            "mute_audio": True,
                        }
                    ],
                },
            )
            sfx_plan_path = atomic_write_json(
                root / "polish" / "sfx_plan.json",
                {
                    "schema_version": SCHEMA_SFX_PLAN,
                    "project_id": "20261130-smoke",
                    "cut_name": "default",
                    "enabled": True,
                    "master_limits": {"max_true_peak_dbtp": -3.0},
                    "bgm": {"enabled": True, "track_path": str(bgm_wav), "base_volume_db": -22.0, "fade_in_ms": 200, "fade_out_ms": 300},
                    "events": [
                        {
                            "sfx_id": "sfx_01",
                            "enabled": True,
                            "play_at_ms": 500,
                            "trigger_source": "broll_in",
                            "asset": {"local_path": str(sfx_wav)},
                            "envelope": {"gain_db": -14.0, "raw_duration_ms": 250, "trim_start_ms": 0, "trim_end_ms": 250},
                        }
                    ],
                },
            )
            with mock.patch.dict(os.environ, {"CUTPOINT_PLUGIN_PYTHON_NLE_EXPORT": sys.executable}):
                full_res = orch.render(
                    handoff_path,
                    aspect="9:16",
                    framing="center",
                    broll_plan_path=broll_plan_path,
                    sfx_plan_path=sfx_plan_path,
                    bgm_path=bgm_wav,
                    encoder="libx264",
                    skip_cover=True,
                    export_nle_formats=("fcpxml", "jianying"),
                    force=True,
                )
            self.assertTrue(full_res["ok"])
            self.assertEqual(validate_contract(full_res["manifest"], SCHEMA_POLISH_MANIFEST), [])
            self.assertTrue(full_res["filter_summary"]["bgm_applied"])
            self.assertEqual(full_res["filter_summary"]["sfx_events_applied"], 1)
            self.assertEqual(full_res["filter_summary"]["broll_slots_applied"], 1)
            self.assertTrue(full_res["manifest"]["qc"]["machine_qc"]["decode_ok"])
            self.assertEqual(len(full_res["manifest"]["outputs"]["nle_exports"]), 2)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要本机 ffmpeg/ffprobe")
    def test_p1_08_run_machine_qc_silence_and_ebur128_failure_hard_status(self) -> None:
        """P1-08: 纯静音返回 verified_silence + null 读数；ebur128 测量失败严禁假绿 True。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            silent_mp4 = root / "silent.mp4"
            subprocess.run(
                [
                    "ffmpeg", "-hide_banner", "-v", "error", "-y",
                    "-f", "lavfi", "-i", "color=c=black:s=640x360:r=24:d=1.5",
                    "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo:d=1.5",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                    "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709",
                    "-c:a", "aac", "-b:a", "128k", str(silent_mp4),
                ],
                check=True,
                capture_output=True,
            )
            qc_sil = run_machine_qc(silent_mp4, expected_size=(640, 360))
            self.assertTrue(qc_sil["decode_ok"])
            self.assertTrue(qc_sil["is_silence"])
            self.assertEqual(qc_sil["audio_qc_status"], "verified_silence")
            self.assertIsNone(qc_sil["measured_lufs"])
            self.assertIsNone(qc_sil["measured_true_peak_dbtp"])
            self.assertTrue(qc_sil["true_peak_ok"])
            self.assertFalse(qc_sil["audio_measurement_failed"])
            self.assertNotEqual(qc_sil["status"], "fail")

            # 模拟有声视频 ebur128 失败：必须返回 fail 且 true_peak_ok=False / audio_measurement_failed=True
            voiced_mp4 = root / "voiced.mp4"
            _make_test_video(voiced_mp4, duration_s=1.5, width=640, height=360)
            orig_run = subprocess.run

            def _fake_run(cmd, *args, **kwargs):
                if isinstance(cmd, list) and any("ebur128" in str(a) for a in cmd):
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="ebur128 crash")
                return orig_run(cmd, *args, **kwargs)

            with mock.patch("cutpoint_lab.polish.orchestrator.subprocess.run", side_effect=_fake_run):
                qc_fail = run_machine_qc(voiced_mp4, expected_size=(640, 360))
            self.assertEqual(qc_fail["status"], "fail")
            self.assertTrue(qc_fail["audio_measurement_failed"])
            self.assertFalse(qc_fail["true_peak_ok"])
            self.assertFalse(qc_fail["audio_lufs_ok"])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要本机 ffmpeg/ffprobe")
    def test_p1_12_formal_camera_plan_validation_rejects_mismatched_duration_or_size(self) -> None:
        """P1-12: 正式 sidecar camera_plan.json 时长或目标画幅失配时必须拒用并重生成。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vid_path = root / "clip_2s.mp4"
            _make_test_video(vid_path, duration_s=2.0, width=640, height=360)
            polish_dir = root / "polish"
            polish_dir.mkdir(parents=True)
            # 故意写一份短窗 500ms 遗留 camera_plan.json（与 2000ms 原片失配）
            stale_plan = build_center_camera_plan((640, 360), 500, target_aspect="9:16")
            atomic_write_json(polish_dir / "camera_plan.json", stale_plan)

            orch = PolishOrchestrator(repo_root=REPO_ROOT)
            res = orch.render(
                vid_path,
                aspect="9:16",
                framing="center",
                workdir=root,
                visual_only=True,
                allow_unconfirmed_copy=True,
                dry_run=True,
            )
            self.assertTrue(res["ok"])
            reloaded = read_json(polish_dir / "camera_plan.json")
            self.assertGreaterEqual(int(reloaded["duration_ms"]), 1800)
            self.assertTrue(any("camera_plan.json" in w and "不匹配" in w for w in res["warnings"]))

    def test_p2_03_ffmpeg_filter_path_escaping_and_hex_color_sanitization(self) -> None:
        """P2-03: FFmpeg 单引号路径特殊字符安全转义与非法十六进制色值拦截。"""
        escaped = _escape_ffmpeg_filter_path(r"/tmp/dir:1/sub'name/a.ass")
        self.assertIn("\\:", escaped)
        self.assertIn("'\\''", escaped)
        self.assertEqual(_sanitize_ffmpeg_hex_color("#a1b2c3"), "#A1B2C3")
        self.assertEqual(_sanitize_ffmpeg_hex_color("#FFFFFF:x=10"), "#0E0D0C")
        self.assertEqual(_sanitize_ffmpeg_hex_color("#12345"), "#0E0D0C")


if __name__ == "__main__":
    unittest.main()
