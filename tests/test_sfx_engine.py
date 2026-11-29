from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

from cutpoint_lab.contracts import SCHEMA_SFX_PLAN, validate_contract
from cutpoint_lab.plugin_runner import run_plugin

REPO_ROOT = Path(__file__).resolve().parents[1]
SFX_PLUGIN_DIR = REPO_ROOT / "plugins" / "sfx_engine"
if str(SFX_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(SFX_PLUGIN_DIR))

import freesound  # type: ignore[import-not-found]
import mixer  # type: ignore[import-not-found]
import planner  # type: ignore[import-not-found]
import synth_pack  # type: ignore[import-not-found]


def _sample_handoff() -> dict:
    return {
        "schema_version": "talkcut.handoff/v1",
        "mode": "from_talkcut",
        "project_id": "20261129-sfx-test",
        "cut_name": "default",
        "source": {"path": "raw.mp4", "duration_ms": 20000, "width": 1920, "height": 1080},
        "edited": {"video_rel_path": "exports/edited.mp4", "duration_ms": 18000, "width": 1920, "height": 1080},
        "segments": [
            {"id": "seg_1", "start_ms": 1000, "end_ms": 4000, "text": "第一段连续人声发言内容"},
            {"id": "seg_2", "start_ms": 5000, "end_ms": 9500, "text": "第二段连续人声发言内容"},
            {"id": "seg_3", "start_ms": 11000, "end_ms": 15000, "text": "第三段连续人声发言内容"},
        ],
        "chapters": [
            {"id": "ch_1", "start_ms": 0, "title": "开场"},
            {"id": "ch_2", "start_ms": 10200, "title": "核心方法"},
        ],
        "cuts_ms": [4000, 9500],
        "cuts": [
            {"cut_index": 0, "timeline_ms": 4000, "kind": "sentence_cut"},
            {"cut_index": 1, "timeline_ms": 9500, "kind": "sentence_cut"},
        ],
        "qc": {
            "machine_qc": {"status": "pass"},
            "semantic_review": {"status": "pass"},
            "copy_confirmation": {"status": "confirmed"},
            "human_review": {"status": "pending"},
        },
    }


def _sample_overlay() -> dict:
    return {
        "schema_version": "talkcut.overlay_spec/v1",
        "project_id": "20261129-sfx-test",
        "cut_name": "default",
        "canvas": {"width": 1080, "height": 1920, "fps": 30.0, "duration_ms": 18000},
        "backend": {"preferred": "auto"},
        "events": [
            # 1. slam 落在人声段内（重击不退让）
            {"event_id": "ov_slam_01", "kind": "slam", "start_ms": 2000, "end_ms": 3200},
            # 2. 距 slam 仅 400ms 的 lowerThird 应被 1200ms 冷却规则拦截
            {"event_id": "ov_lt_too_close", "kind": "lowerThird", "start_ms": 2400, "end_ms": 4800},
            # 3. 落在人声活跃段内且冷却充足的 lowerThird 应保留并触发 VAD -3dB 退让
            {"event_id": "ov_lt_speech", "kind": "lowerThird", "start_ms": 6500, "end_ms": 9000},
            # 4. jumpCutZoom 默认静音
            {"event_id": "cm_jump_01", "kind": "jumpCutZoom", "start_ms": 0, "end_ms": 18000},
        ],
    }


def _sample_locked_broll() -> dict:
    return {
        "schema_version": "talkcut.broll_plan/v1",
        "project_id": "20261129-sfx-test",
        "cut_name": "default",
        "status": "locked",
        "assets_ready": True,
        "slots": [
            {
                "slot_id": "br_01",
                "enabled": True,
                "start_ms": 13500,
                "end_ms": 16500,
                "mode": "cover",
                "mute_audio": True,
                "anchor": {"trigger_word": "界面", "trigger_word_start_ms": 13500},
            }
        ],
    }


class SfxEngineTests(unittest.TestCase):
    def test_twelve_core_cc0_wav_assets_valid_and_within_720kb(self) -> None:
        assets_dir = SFX_PLUGIN_DIR / "assets"
        manifest_path = assets_dir / "manifest.json"
        self.assertTrue(manifest_path.is_file(), "缺少 assets/manifest.json")

        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["count"], 12)
        self.assertEqual(set(manifest["assets"].keys()), set(synth_pack.CORE_SFX_IDS))

        total_bytes = 0
        for sfx_id in synth_pack.CORE_SFX_IDS:
            wav_path = assets_dir / f"{sfx_id}.wav"
            self.assertTrue(wav_path.is_file(), f"缺少核心音效文件: {wav_path}")
            size = wav_path.stat().st_size
            self.assertGreater(size, 1000)
            total_bytes += size

            with wave.open(str(wav_path), "rb") as wf:
                self.assertEqual(wf.getframerate(), 48000)
                self.assertEqual(wf.getnchannels(), 2)
                self.assertEqual(wf.getsampwidth(), 2)
                self.assertGreater(wf.getnframes(), 0)

            meta = manifest["assets"][sfx_id]
            self.assertGreaterEqual(meta["t_hit_ms"], 0)
            self.assertLessEqual(meta["t_hit_ms"], meta["duration_ms"])
            self.assertGreaterEqual(meta["effective_tail_ms"], 0)
            self.assertEqual(meta["license"], "CC0-1.0")

        self.assertLessEqual(total_bytes, 720 * 1024, f"12 枚 WAV 总大小 {total_bytes} 超出 720KB 限制")
        self.assertEqual(manifest["total_size_bytes"], total_bytes)
        # 手机外放中频可闻度检查
        self.assertGreaterEqual(manifest["assets"]["stamp_thud"]["mid_energy_ratio"], 0.35)
        self.assertGreaterEqual(manifest["assets"]["impact_sub"]["mid_energy_ratio"], 0.35)

    def test_freesound_offline_graceful_and_tail_decay_meter(self) -> None:
        # 无 API Key 时优雅返回空列表不抛异常
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FREESOUND_API_KEY", None)
            self.assertEqual(freesound.search_freesound_cc0("whoosh"), [])

        # -48dB 尾音衰减测算在真实核心 WAV 上可正常工作
        wav_path = SFX_PLUGIN_DIR / "assets" / "ding_warm.wav"
        metrics = freesound.measure_tail_decay(wav_path, threshold_db=-48.0)
        self.assertGreater(metrics["duration_ms"], 300)
        self.assertGreater(metrics["effective_tail_ms"], 100)
        self.assertEqual(metrics["threshold_db"], -48.0)

    def test_planner_anti_noise_vad_ducking_idempotent_merge_and_contract(self) -> None:
        handoff = _sample_handoff()
        overlay = _sample_overlay()
        broll = _sample_locked_broll()

        plan = planner.build_sfx_plan(
            handoff,
            overlay_spec=overlay,
            broll_plan=broll,
            density="standard",
        )
        # 必须通过 Layer 1 SCHEMA_SFX_PLAN 契约校验
        self.assertEqual(validate_contract(plan, SCHEMA_SFX_PLAN), [])

        events = plan["events"]
        ref_ids = [e["trigger_ref_id"] for e in events]
        # 冷却拦截验证：距 slam 400ms 的 ov_lt_too_close 被剔除
        self.assertIn("ov_slam_01", ref_ids)
        self.assertNotIn("ov_lt_too_close", ref_ids)
        # 跳切默认静音验证
        self.assertFalse(any(e["trigger_source"] == "cut_zoom" for e in events))
        # 锁定 broll_plan 合入验证
        self.assertIn("br_01", ref_ids)

        # 最小冷却 >= 1200ms 验证
        times = sorted(e["trigger_ms"] for e in events)
        for a, b in zip(times, times[1:]):
            self.assertGreaterEqual(b - a, 1200)

        # VAD 人声 -3dB 退让验证：ov_lt_speech 落在 seg_2(5000..9500) 内，默认 -19dB 降至 -22dB
        lt_ev = next(e for e in events if e["trigger_ref_id"] == "ov_lt_speech")
        self.assertTrue(lt_ev["vad_ducked"])
        self.assertAlmostEqual(lt_ev["envelope"]["gain_db"], -22.0, places=2)
        # 重击 stamp_thud 不被 VAD 退让
        slam_ev = next(e for e in events if e["trigger_ref_id"] == "ov_slam_01")
        self.assertFalse(slam_ev["vad_ducked"])
        self.assertAlmostEqual(slam_ev["envelope"]["gain_db"], -12.0, places=2)

        # 按 origin 幂等合并：注入 manual 事件后重算 polish，manual 与 video-broll 均不被覆盖或重复
        plan_with_manual = json.loads(json.dumps(plan))
        plan_with_manual["events"].append(
            {
                "sfx_id": "sfx_manual_99",
                "enabled": True,
                "origin": "manual",
                "trigger_source": "manual",
                "trigger_ref_id": "user_pin_1",
                "trigger_ms": 17000,
                "offset_ms": 0,
                "play_at_ms": 17000,
                "category": "ding_warm",
                "asset": events[0]["asset"],
                "envelope": events[0]["envelope"],
            }
        )
        merged = planner.build_sfx_plan(
            handoff,
            overlay_spec=overlay,
            broll_plan=None,
            existing_plan=plan_with_manual,
            managed_origins={"polish"},
            density="standard",
        )
        self.assertEqual(validate_contract(merged, SCHEMA_SFX_PLAN), [])
        origins = [e["origin"] for e in merged["events"]]
        self.assertIn("manual", origins)
        self.assertIn("video-broll", origins)
        self.assertEqual(origins.count("manual"), 1)
        self.assertEqual(origins.count("video-broll"), 1)

        # 未锁定 broll_plan 必须被忽略
        draft_broll = dict(broll, status="draft")
        plan_no_broll = planner.build_sfx_plan(handoff, overlay_spec=overlay, broll_plan=draft_broll)
        self.assertFalse(any(e["origin"] == "video-broll" for e in plan_no_broll["events"]))

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要 ffmpeg 与 ffprobe")
    def test_real_ffmpeg_mix_with_bgm_loop_sidechain_and_ebur128_gate(self) -> None:
        ffmpeg = shutil.which("ffmpeg")
        assert ffmpeg is not None
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            voice_wav = tmp_dir / "voice.wav"
            bgm_wav = tmp_dir / "bgm_short.wav"
            out_m4a = tmp_dir / "mix.m4a"

            # 1. 合成 7s 模拟人声（故意设置偏响约 -11 LUFS，顺带验证混后自动闭环回退至 <= -15.5 LUFS！）
            subprocess.run(
                [
                    ffmpeg,
                    "-y",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=220:duration=7.0:sample_rate=48000",
                    "-af",
                    "volume=-11dB,aformat=channel_layouts=stereo",
                    "-c:a",
                    "pcm_s16le",
                    str(voice_wav),
                ],
                check=True,
                capture_output=True,
            )
            # 2. 合成 3.2s 短 BGM，触发 2s 等功率 acrossfade 无缝循环
            subprocess.run(
                [
                    ffmpeg,
                    "-y",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=330:duration=3.2:sample_rate=48000",
                    "-af",
                    "volume=-18dB,aformat=channel_layouts=stereo",
                    "-c:a",
                    "pcm_s16le",
                    str(bgm_wav),
                ],
                check=True,
                capture_output=True,
            )

            handoff = _sample_handoff()
            handoff["edited"]["duration_ms"] = 7000
            overlay = _sample_overlay()
            overlay["canvas"]["duration_ms"] = 7000
            plan = planner.build_sfx_plan(
                handoff,
                overlay_spec=overlay,
                density="standard",
                bgm={"enabled": True, "track_path": str(bgm_wav), "loop": True, "target_lufs": -32.0},
            )

            # 通过 plugin_runner 端到端调度 worker.py（校验 --in/--out 与 NDJSON 进度）
            progress_events: list[dict] = []
            env = dict(os.environ)
            env["CUTPOINT_PLUGIN_PYTHON_SFX_ENGINE"] = sys.executable
            with mock.patch.dict(os.environ, env, clear=True):
                res = run_plugin(
                    "sfx_engine",
                    [],
                    input_payload={
                        "action": "mix",
                        "sfx_plan": plan,
                        "voice_path": str(voice_wav),
                        "out_audio_path": str(out_m4a),
                        "work_dir": str(tmp_dir / "work"),
                    },
                    output_path=tmp_dir / "worker_out.json",
                    on_progress=progress_events.append,
                    repo_root=REPO_ROOT,
                )

            self.assertTrue(res.ok, msg=f"sfx_engine worker 失败: {res.error}\n{res.stderr}")
            self.assertGreaterEqual(len(progress_events), 2)
            self.assertTrue(out_m4a.is_file())
            self.assertTrue((tmp_dir / "work" / "sfx_bus.wav").is_file())
            self.assertTrue((tmp_dir / "work" / "bgm_bed.wav").is_file())

            assert res.output_data is not None
            qc = res.output_data["mix"]["post_mix_verification"]
            self.assertTrue(qc["verified"])
            # 混后独立复测硬门禁：<= -15.5 LUFS 且 <= -3.0 dBTP
            recheck = mixer.measure_ebur128(out_m4a)
            self.assertLessEqual(recheck["integrated_lufs"], -15.5)
            self.assertLessEqual(recheck["true_peak_dbtp"], -3.0)


if __name__ == "__main__":
    unittest.main()
