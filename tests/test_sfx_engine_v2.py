from __future__ import annotations

import array
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import wave
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

from cutpoint_lab.contracts import SCHEMA_SFX_PLAN_V2, validate_contract
from cutpoint_lab.plugin_runner import run_plugin
from cutpoint_lab.style_pack import resolve_effective_plan

REPO_ROOT = Path(__file__).resolve().parents[1]
SFX_PLUGIN_DIR = REPO_ROOT / "plugins" / "sfx_engine"
NLE_PLUGIN_DIR = REPO_ROOT / "plugins" / "nle_export"
for _dir in (SFX_PLUGIN_DIR, NLE_PLUGIN_DIR):
    if str(_dir) not in sys.path:
        sys.path.insert(0, str(_dir))

import canonical_timeline  # type: ignore[import-not-found]
import jianying_exporter  # type: ignore[import-not-found]
import mixer  # type: ignore[import-not-found]
import otio_exporter  # type: ignore[import-not-found]
import planner  # type: ignore[import-not-found]


def _ffmpeg() -> str:
    path = shutil.which("ffmpeg")
    assert path is not None, "ffmpeg 未安装"
    return path


def _synth_tone_wav(out_path: Path, *, freq_hz: float, duration_s: float, volume_db: float = -14.0) -> Path:
    """合成精确电平的正弦波 WAV（FFmpeg sine 默认幅度 0.125 ≈ -18 dBFS，自动补偿 +18 dB）。"""
    gain_db = volume_db + 18.0
    subprocess.run(
        [
            _ffmpeg(),
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={freq_hz}:duration={duration_s:.3f}:sample_rate=48000",
            "-af",
            f"volume={gain_db:.1f}dB,aformat=channel_layouts=stereo",
            "-c:a",
            "pcm_s16le",
            str(out_path),
        ],
        check=True,
        capture_output=True,
    )
    return out_path


def _synth_voice_with_gap_wav(out_path: Path) -> Path:
    """合成 10s 测试人声：0..2.5s 发声(220Hz @ -14dBFS)，2.5..5.5s 连续 3.0s 静音，5.5..10.0s 发声。"""
    subprocess.run(
        [
            _ffmpeg(),
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=220:duration=2.5:sample_rate=48000",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=48000:cl=stereo:d=3.0",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=220:duration=4.5:sample_rate=48000",
            "-filter_complex",
            "[0:a]volume=+4dB,aformat=channel_layouts=stereo[a0];"
            "[1:a]aformat=channel_layouts=stereo[a1];"
            "[2:a]volume=+4dB,aformat=channel_layouts=stereo[a2];"
            "[a0][a1][a2]concat=n=3:v=0:a=1[out]",
            "-map",
            "[out]",
            "-c:a",
            "pcm_s16le",
            str(out_path),
        ],
        check=True,
        capture_output=True,
    )
    return out_path


def _measure_band_rms_db(
    audio_path: Path,
    *,
    start_s: float,
    end_s: float,
    center_hz: float,
    bandwidth_hz: float = 200.0,
) -> float:
    """用真实 FFmpeg 解码时间窗 PCM，再以 Hann 窗精确 DFT 测算目标频点（center_hz）幅度（dBFS）。"""
    del bandwidth_hz
    proc = subprocess.run(
        [
            _ffmpeg(),
            "-v",
            "error",
            "-i",
            str(audio_path),
            "-af",
            f"atrim=start={start_s:.4f}:end={end_s:.4f},asetpts=PTS-STARTPTS,aformat=channel_layouts=mono",
            "-ar",
            "48000",
            "-ac",
            "1",
            "-f",
            "s16le",
            "-",
        ],
        check=True,
        capture_output=True,
    )
    samples = array.array("h")
    samples.frombytes(proc.stdout)
    n = len(samples)
    if n < 64:
        return -120.0

    # Hann 窗单频 DFT：对非目标正弦频段具备 >100 dB 旁瓣抑制，精准隔离人声与 BGM
    omega = 2.0 * math.pi * center_hz / 48000.0
    two_pi_over_n = 2.0 * math.pi / (n - 1)
    re_sum = 0.0
    im_sum = 0.0
    win_sum = 0.0
    for idx, s in enumerate(samples):
        w = 0.5 * (1.0 - math.cos(two_pi_over_n * idx))
        val = (s / 32768.0) * w
        angle = omega * idx
        re_sum += val * math.cos(angle)
        im_sum -= val * math.sin(angle)
        win_sum += w

    # 正弦波峰值幅度 = 2 * |X| / sum(w)，RMS = peak / sqrt(2)
    mag = math.hypot(re_sum, im_sum)
    rms = (2.0 * mag / max(1e-9, win_sum)) / math.sqrt(2.0)
    if rms <= 1e-7:
        return -120.0
    return 20.0 * math.log10(rms)


def _sample_handoff(duration_ms: int = 18000) -> dict:
    return {
        "schema_version": "talkcut.handoff/v1",
        "mode": "from_talkcut",
        "project_id": "20261130-sfx-v2",
        "cut_name": "default",
        "source": {"path": "raw.mp4", "duration_ms": duration_ms, "width": 1920, "height": 1080, "fps": 30.0},
        "edited": {
            "video_rel_path": "exports/edited.mp4",
            "duration_ms": duration_ms,
            "width": 1080,
            "height": 1920,
            "fps": 30.0,
        },
        "segments": [
            {"id": "seg_1", "start_ms": 0, "end_ms": 5000, "text": "开场导语内容"},
            {"id": "seg_2", "start_ms": 5500, "end_ms": 12000, "text": "正片核心论述内容"},
        ],
        "chapters": [
            {"id": "ch_1", "start_ms": 0, "end_ms": 5000, "title": "开场"},
            {"id": "ch_2", "start_ms": 5000, "end_ms": duration_ms, "title": "正片"},
        ],
        "cuts_ms": [2000, 9000],
        "cuts": [
            {"cut_index": 0, "timeline_ms": 2000, "kind": "sentence_cut", "section": "opening"},
            {"cut_index": 1, "timeline_ms": 9000, "kind": "sentence_cut", "section": "body"},
        ],
        "qc": {
            "machine_qc": {"status": "pass"},
            "semantic_review": {"status": "pass"},
            "copy_confirmation": {"status": "confirmed"},
            "human_review": {"status": "pending"},
        },
    }


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要 ffmpeg 与 ffprobe")
class SfxEngineV2AcousticTests(unittest.TestCase):
    def test_static_with_dry_window_and_true_peak_limit(self) -> None:
        """实证：static + dry_window 在干声窗内 BGM 频段能量归零，整片 True Peak <= -1.0 dBTP。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            voice = _synth_tone_wav(root / "voice.wav", freq_hz=220.0, duration_s=8.0, volume_db=-10.0)
            bgm = _synth_tone_wav(root / "bgm.wav", freq_hz=3500.0, duration_s=4.0, volume_db=-12.0)
            out_wav = root / "master_static_dry.wav"

            plan_v2 = {
                "schema": SCHEMA_SFX_PLAN_V2,
                "schema_version": SCHEMA_SFX_PLAN_V2,
                "gain_mode": "static",
                "bgm_segments": [
                    {
                        "segment_id": "bgm_01",
                        "start_ms": 0,
                        "end_ms": 8000,
                        "track_path": str(bgm),
                        "volume_db": -10.0,
                        "fade_in_ms": 200,
                        "fade_out_ms": 200,
                        "loop": True,
                    }
                ],
                "dry_windows": [
                    {"start_ms": 2500, "end_ms": 4500, "fade_ms": 200},
                ],
                "events": [],
                "target_lufs": -16.0,
                "true_peak_dbtp": -1.0,
                "outro_fade_sec": 0.8,
            }
            self.assertEqual(validate_contract(plan_v2, SCHEMA_SFX_PLAN_V2), [])

            res = mixer.mix_audio_master(voice, plan_v2, out_wav, work_dir=root / "work")
            self.assertTrue(res["ok"])
            self.assertEqual(res["gain_mode"], "static")
            self.assertLessEqual(res["measured_tp_dbtp"], -1.0)

            recheck = mixer.measure_ebur128(out_wav)
            self.assertLessEqual(recheck["true_peak_dbtp"], -1.0)

            # 活性 BGM 段 (0.8s..2.0s) vs 干声窗内 (2.6s..4.4s) 的 3500Hz BGM 频段能量
            active_bgm_db = _measure_band_rms_db(out_wav, start_s=0.8, end_s=2.0, center_hz=3500.0)
            dry_bgm_db = _measure_band_rms_db(out_wav, start_s=2.6, end_s=4.4, center_hz=3500.0)
            post_bgm_db = _measure_band_rms_db(out_wav, start_s=5.0, end_s=6.5, center_hz=3500.0)
            # 确认人声 220Hz 在干声窗内依旧正常存在
            dry_voice_db = _measure_band_rms_db(out_wav, start_s=2.6, end_s=4.4, center_hz=220.0)

            self.assertGreater(active_bgm_db, -45.0, "干声窗前应存在明显 BGM 能量")
            self.assertGreater(post_bgm_db, -45.0, "干声窗后 BGM 应平滑恢复")
            self.assertLess(dry_bgm_db, -80.0, f"干声窗内 BGM 频段应彻底归零，实测 {dry_bgm_db:.2f} dBFS")
            self.assertGreater(dry_voice_db, -30.0, "干声窗内人声应完整保留")

    def test_three_gain_modes_static_vs_sidechain_vs_macro_swell(self) -> None:
        """实证：static / sidechain / macro_swell 三档产生可量化的声学差异。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            voice = _synth_voice_with_gap_wav(root / "voice_gap.wav")
            bgm = _synth_tone_wav(root / "bgm.wav", freq_hz=3500.0, duration_s=10.0, volume_db=-14.0)

            def _run_mode(mode: str) -> tuple[Path, dict]:
                out = root / f"mix_{mode}.wav"
                plan = {
                    "schema_version": SCHEMA_SFX_PLAN_V2,
                    "gain_mode": mode,
                    "bgm_segments": [
                        {
                            "segment_id": "bgm_01",
                            "start_ms": 0,
                            "end_ms": 10000,
                            "track_path": str(bgm),
                            "volume_db": -10.0,
                            "fade_in_ms": 150,
                            "fade_out_ms": 150,
                        }
                    ],
                    "dry_windows": [],
                    "events": [],
                    "target_lufs": -16.0,
                    "true_peak_dbtp": -1.0,
                    "outro_fade_sec": 0.5,
                }
                res = mixer.mix_audio_master(voice, plan, out, work_dir=root / f"work_{mode}")
                return out, res

            static_wav, static_res = _run_mode("static")
            sidechain_wav, sidechain_res = _run_mode("sidechain")
            swell_wav, swell_res = _run_mode("macro_swell")

            for res in (static_res, sidechain_res, swell_res):
                self.assertLessEqual(res["measured_tp_dbtp"], -1.0)
            self.assertGreaterEqual(len(swell_res["macro_swell_gaps_ms"]), 1)

            # 测量发声段 [0.8, 2.0] 与 3s 静音空窗中段 [3.4, 4.6] 的 3500Hz BGM 能量
            st_speech = _measure_band_rms_db(static_wav, start_s=0.8, end_s=2.0, center_hz=3500.0)
            st_gap = _measure_band_rms_db(static_wav, start_s=3.4, end_s=4.6, center_hz=3500.0)

            sc_speech = _measure_band_rms_db(sidechain_wav, start_s=0.8, end_s=2.0, center_hz=3500.0)
            sc_gap = _measure_band_rms_db(sidechain_wav, start_s=3.4, end_s=4.6, center_hz=3500.0)

            sw_speech = _measure_band_rms_db(swell_wav, start_s=0.8, end_s=2.0, center_hz=3500.0)
            sw_gap = _measure_band_rms_db(swell_wav, start_s=3.4, end_s=4.6, center_hz=3500.0)

            # 1. static：无侧链抽吸，发声段与静音段 BGM 电平几乎完全一致
            self.assertLess(abs(st_gap - st_speech), 0.6, f"static 应平稳无抽吸: speech={st_speech:.2f}, gap={st_gap:.2f}")

            # 2. sidechain：发声段被明显压低（gap 显著高于 speech，且 speech 低于 static）
            self.assertGreater(sc_gap - sc_speech, 3.0, f"sidechain 应在发声段明显避让: speech={sc_speech:.2f}, gap={sc_gap:.2f}")
            self.assertLess(sc_speech, st_speech - 2.5, "sidechain 发声段 BGM 应明显低于 static")

            # 3. macro_swell：发声段平稳不抽吸（接近 static），长空窗 (>=2000ms) 抬升约 +3.5 dB
            self.assertLess(abs(sw_speech - st_speech), 1.0, "macro_swell 发声段不应出现侧链抽吸压低")
            swell_lift = sw_gap - sw_speech
            self.assertGreaterEqual(swell_lift, 2.5, f"macro_swell 静音空窗应平滑抬升 +3~+4 dB，实测 {swell_lift:.2f} dB")
            self.assertLessEqual(swell_lift, 4.5, f"macro_swell 抬升幅度应克制在 +3~+4 dB，实测 {swell_lift:.2f} dB")

    def test_outro_fade_sec_smooth_decay_and_multi_segment_bgm(self) -> None:
        """实证：outro_fade_sec=1.2 尾端平滑衰减，且两段不同曲目 bgm_segments 精确衔接。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            voice = _synth_tone_wav(root / "voice_quiet.wav", freq_hz=220.0, duration_s=6.0, volume_db=-24.0)
            bgm_a = _synth_tone_wav(root / "bgm_a.wav", freq_hz=1500.0, duration_s=3.0, volume_db=-12.0)
            bgm_b = _synth_tone_wav(root / "bgm_b.wav", freq_hz=4200.0, duration_s=3.0, volume_db=-12.0)
            out_wav = root / "multi_bgm_outro.wav"

            plan = {
                "schema_version": SCHEMA_SFX_PLAN_V2,
                "gain_mode": "static",
                "bgm_segments": [
                    {
                        "segment_id": "act_1",
                        "start_ms": 0,
                        "end_ms": 3000,
                        "track_path": str(bgm_a),
                        "volume_db": -8.0,
                        "fade_in_ms": 100,
                        "fade_out_ms": 100,
                    },
                    {
                        "segment_id": "act_2",
                        "start_ms": 3000,
                        "end_ms": 6000,
                        "track_path": str(bgm_b),
                        "volume_db": -8.0,
                        "fade_in_ms": 100,
                        "fade_out_ms": 0,  # 故意设 0，专测 outro_fade_sec=1.2 防断尾
                    },
                ],
                "dry_windows": [],
                "events": [],
                "target_lufs": -16.0,
                "true_peak_dbtp": -1.0,
                "outro_fade_sec": 1.2,
            }
            res = mixer.mix_audio_master(voice, plan, out_wav, work_dir=root / "work")
            self.assertEqual(res["bgm_segment_count"], 2)
            self.assertLessEqual(res["measured_tp_dbtp"], -1.0)

            # 分幕隔离验证：前半段有 1500Hz 无 4200Hz，后半段有 4200Hz 无 1500Hz
            s1_a = _measure_band_rms_db(out_wav, start_s=0.5, end_s=2.5, center_hz=1500.0)
            s1_b = _measure_band_rms_db(out_wav, start_s=0.5, end_s=2.5, center_hz=4200.0)
            s2_a = _measure_band_rms_db(out_wav, start_s=3.5, end_s=4.5, center_hz=1500.0)
            s2_b = _measure_band_rms_db(out_wav, start_s=3.5, end_s=4.5, center_hz=4200.0)
            self.assertGreater(s1_a - s1_b, 35.0)
            self.assertGreater(s2_b - s2_a, 35.0)

            # outro_fade_sec=1.2 (4.8s -> 6.0s) 平滑衰减验证
            pre_fade = _measure_band_rms_db(out_wav, start_s=3.6, end_s=4.6, center_hz=4200.0)
            mid_fade = _measure_band_rms_db(out_wav, start_s=5.1, end_s=5.5, center_hz=4200.0)
            end_fade = _measure_band_rms_db(out_wav, start_s=5.75, end_s=5.98, center_hz=4200.0)
            self.assertGreater(pre_fade - mid_fade, 3.0, f"淡出中段应明显衰减: pre={pre_fade:.2f}, mid={mid_fade:.2f}")
            self.assertGreater(mid_fade - end_fade, 5.0, f"淡出尾段应继续平滑收敛: mid={mid_fade:.2f}, end={end_fade:.2f}")

    def test_worker_cli_action_mix_and_preview_5s_e2e(self) -> None:
        """实证：worker.py --action mix 与 --action preview-5s 端到端产出真实音频与声学回执。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            voice = _synth_tone_wav(root / "speech.wav", freq_hz=220.0, duration_s=8.0, volume_db=-12.0)
            bgm = _synth_tone_wav(root / "bgm.wav", freq_hz=660.0, duration_s=4.0, volume_db=-16.0)
            mix_out = root / "final_mix.m4a"
            preview_out = root / "preview_5s.m4a"

            plan_v2 = {
                "schema_version": SCHEMA_SFX_PLAN_V2,
                "gain_mode": "static",
                "bgm_segments": [
                    {
                        "segment_id": "bgm_01",
                        "start_ms": 0,
                        "end_ms": 8000,
                        "track_path": str(bgm),
                        "volume_db": -16.0,
                        "fade_in_ms": 200,
                        "fade_out_ms": 400,
                    }
                ],
                "dry_windows": [],
                "events": [],
                "target_lufs": -16.0,
                "true_peak_dbtp": -1.0,
                "outro_fade_sec": 1.2,
            }

            env = dict(os.environ)
            env["CUTPOINT_PLUGIN_PYTHON_SFX_ENGINE"] = sys.executable
            with mock.patch.dict(os.environ, env, clear=True):
                res_mix = run_plugin(
                    "sfx_engine",
                    ["--action", "mix"],
                    input_payload={
                        "sfx_plan": plan_v2,
                        "speech_audio": str(voice),
                        "output_path": str(mix_out),
                        "work_dir": str(root / "mix_work"),
                    },
                    output_path=root / "mix_receipt.json",
                    repo_root=REPO_ROOT,
                )
                self.assertTrue(res_mix.ok, msg=f"mix 失败: {res_mix.error}\n{res_mix.stderr}")
                self.assertTrue(mix_out.is_file())
                assert res_mix.output_data is not None
                self.assertIn("measured_lufs", res_mix.output_data)
                self.assertIn("measured_tp_dbtp", res_mix.output_data)
                self.assertLessEqual(res_mix.output_data["measured_tp_dbtp"], -1.0)

                res_prev = run_plugin(
                    "sfx_engine",
                    ["--action", "preview-5s"],
                    input_payload={
                        "speech_audio": str(voice),
                        "bgm_path": str(bgm),
                        "start_ms": 1500,
                        "duration_ms": 5000,
                        "gain_mode": "static",
                        "bgm_volume_db": -18.0,
                        "output_path": str(preview_out),
                        "work_dir": str(root / "prev_work"),
                    },
                    output_path=root / "preview_receipt.json",
                    repo_root=REPO_ROOT,
                )
                self.assertTrue(res_prev.ok, msg=f"preview-5s 失败: {res_prev.error}\n{res_prev.stderr}")
                self.assertTrue(preview_out.is_file())
                assert res_prev.output_data is not None
                self.assertLessEqual(res_prev.output_data["measured_tp_dbtp"], -1.0)
                prev_dur_ms = mixer.probe_duration_ms(preview_out)
                self.assertGreaterEqual(prev_dur_ms, 4700)
                self.assertLessEqual(prev_dur_ms, 5300)


class SfxPlannerV2AndNleMappingTests(unittest.TestCase):
    def test_planner_style_audio_overlay_sfx_disabled_and_whoosh_opening_only(self) -> None:
        handoff = _sample_handoff()
        overlay = {
            "schema_version": "talkcut.overlay_spec/v1",
            "project_id": "20261130-sfx-v2",
            "cut_name": "default",
            "canvas": {"width": 1080, "height": 1920, "fps": 30.0, "duration_ms": 18000},
            "backend": {"preferred": "auto"},
            "events": [
                {"event_id": "ov_open_trans", "kind": "transition", "start_ms": 1800, "end_ms": 2200, "section": "opening"},
                {"event_id": "ov_hl_01", "kind": "highlightPill", "start_ms": 3600, "end_ms": 4800, "section": "opening"},
                {"event_id": "ov_body_trans", "kind": "transition", "start_ms": 7500, "end_ms": 7900, "section": "body"},
                {"event_id": "ov_pop_01", "kind": "popIn", "start_ms": 10000, "end_ms": 11200, "section": "body"},
            ],
        }

        effective_plan = resolve_effective_plan(
            scene="multi-person-interview",
            pack_id="ceibs-cinema-restraint",
        )
        plan_v2 = planner.build_sfx_plan(
            handoff,
            overlay_spec=overlay,
            effective_plan=effective_plan,
            density="energetic",
        )
        self.assertEqual(plan_v2["schema_version"], SCHEMA_SFX_PLAN_V2)
        self.assertEqual(validate_contract(plan_v2, SCHEMA_SFX_PLAN_V2), [])

        ref_ids = [ev["trigger_ref_id"] for ev in plan_v2["events"]]
        # overlay_sfx_enabled=False -> highlightPill / popIn 均不得挂弹窗音效
        self.assertNotIn("ov_hl_01", ref_ids)
        self.assertNotIn("ov_pop_01", ref_ids)
        # transition_whoosh_scope="opening_only" -> 开场转场保留，正片转场与正片跳切归零
        self.assertIn("ov_open_trans", ref_ids)
        self.assertNotIn("ov_body_trans", ref_ids)
        self.assertNotIn("cut_1", ref_ids)

        # transition_whoosh_scope="none" -> 连开场转场也全部禁用
        plan_none = planner.build_sfx_plan(
            handoff,
            overlay_spec=overlay,
            style_audio={
                "overlay_sfx_enabled": False,
                "transition_whoosh_scope": "none",
                "gain_mode": "static",
            },
            density="energetic",
        )
        self.assertEqual(validate_contract(plan_none, SCHEMA_SFX_PLAN_V2), [])
        none_refs = [ev["trigger_ref_id"] for ev in plan_none["events"]]
        self.assertNotIn("ov_open_trans", none_refs)
        self.assertNotIn("ov_body_trans", none_refs)

    def test_ceibs_cinema_restraint_silences_body_chapter_and_broll_auto_sfx_keeps_manual_and_opening(self) -> None:
        """P2: ceibs-cinema-restraint (overlay_sfx_enabled=False, transition_whoosh_scope=opening_only) 正片静默 chapter_start/broll_in，保留 manual 与开场转场。"""
        handoff = _sample_handoff(duration_ms=25000)
        handoff["chapters"] = [
            {"id": "ch_1", "start_ms": 0, "end_ms": 5000, "title": "开场"},
            {"id": "ch_2", "start_ms": 5000, "end_ms": 15000, "title": "第一幕"},
            {"id": "ch_3", "start_ms": 15000, "end_ms": 25000, "title": "第二幕"},
        ]
        overlay = {
            "schema_version": "talkcut.overlay_spec/v1",
            "project_id": "20261130-sfx-v2",
            "cut_name": "default",
            "canvas": {"width": 1080, "height": 1920, "fps": 30.0, "duration_ms": 25000},
            "backend": {"preferred": "auto"},
            "events": [
                {"event_id": "ov_open_trans", "kind": "transition", "start_ms": 2000, "end_ms": 2400, "section": "opening"},
                {"event_id": "ov_body_trans", "kind": "transition", "start_ms": 10000, "end_ms": 10400, "section": "body"},
            ],
        }
        broll = {
            "status": "locked",
            "assets_ready": True,
            "slots": [
                {"slot_id": "br_open", "enabled": True, "start_ms": 3500, "end_ms": 4600, "mode": "cover"},
                {"slot_id": "br_body_1", "enabled": True, "start_ms": 8000, "end_ms": 10000, "mode": "cover"},
                {"slot_id": "br_body_2", "enabled": True, "start_ms": 18000, "end_ms": 20000, "mode": "overlay"},
            ],
        }
        existing_manual = {
            "events": [
                {
                    "sfx_id": "sfx_manual_01",
                    "enabled": True,
                    "origin": "manual",
                    "trigger_source": "manual",
                    "trigger_ref_id": "manual_12s",
                    "trigger_ms": 12000,
                    "offset_ms": -20,
                    "play_at_ms": 11980,
                    "category": "whoosh_soft",
                    "vad_ducked": False,
                    "asset": {
                        "origin": "builtin_core_cc0",
                        "asset_id": "whoosh_soft",
                        "local_path": "/tmp/whoosh_soft.wav",
                        "sha256": "0" * 64,
                        "license": "CC0-1.0",
                        "attribution": None,
                    },
                    "envelope": {
                        "gain_db": -18.0,
                        "rate": 1.0,
                        "t_hit_ms": 20,
                        "trim_start_ms": 0,
                        "trim_end_ms": 400,
                        "raw_duration_ms": 400,
                        "effective_tail_ms": 380,
                        "fade_in_ms": 0,
                        "fade_out_ms": 35,
                        "pan": 0.0,
                    },
                }
            ]
        }
        effective_plan = resolve_effective_plan(
            scene="multi-person-interview",
            pack_id="ceibs-cinema-restraint",
        )
        plan_v2 = planner.build_sfx_plan(
            handoff,
            overlay_spec=overlay,
            broll_plan=broll,
            existing_plan=existing_manual,
            effective_plan=effective_plan,
            opening_end_ms=5000,
            density="standard",
        )
        self.assertEqual(validate_contract(plan_v2, SCHEMA_SFX_PLAN_V2), [])
        ref_ids = [ev["trigger_ref_id"] for ev in plan_v2["events"]]
        # 正片区间 (>= 5000ms) chapter_start 与 broll_in 自动音效必须归零
        self.assertNotIn("ch_2", ref_ids)
        self.assertNotIn("ch_3", ref_ids)
        self.assertNotIn("br_body_1", ref_ids)
        self.assertNotIn("br_body_2", ref_ids)
        self.assertNotIn("ov_body_trans", ref_ids)
        # 开场转场 Whoosh 与 manual 事件必须保留
        self.assertIn("ov_open_trans", ref_ids)
        self.assertIn("manual_12s", ref_ids)

    def test_nle_export_maps_two_bgm_segments_to_otio_fcpxml_and_jianying(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw_vid = root / "interview.mov"
            raw_vid.write_bytes(b"raw-vid")
            bgm_1 = root / "act1_piano.wav"
            bgm_1.write_bytes(b"bgm-1")
            bgm_2 = root / "act2_strings.wav"
            bgm_2.write_bytes(b"bgm-2")

            handoff = _sample_handoff(duration_ms=12000)
            handoff["source"]["original_path"] = str(raw_vid)
            handoff["source"]["path"] = str(raw_vid)
            handoff["edited"]["video_path"] = str(raw_vid)

            sfx_plan_v2 = {
                "schema_version": SCHEMA_SFX_PLAN_V2,
                "gain_mode": "macro_swell",
                "bgm_segments": [
                    {
                        "segment_id": "bgm_open",
                        "name": "Opening Piano",
                        "start_ms": 0,
                        "end_ms": 5000,
                        "track_path": str(bgm_1),
                        "volume_db": -18.0,
                        "fade_in_ms": 400,
                        "fade_out_ms": 600,
                    },
                    {
                        "segment_id": "bgm_body",
                        "name": "Body Strings",
                        "start_ms": 6000,
                        "end_ms": 12000,
                        "track_path": str(bgm_2),
                        "volume_db": -22.0,
                        "fade_in_ms": 500,
                        "fade_out_ms": 1200,
                    },
                ],
                "dry_windows": [{"start_ms": 5000, "end_ms": 6000, "fade_ms": 200}],
                "events": [],
                "target_lufs": -16.0,
                "true_peak_dbtp": -1.0,
                "outro_fade_sec": 1.2,
            }

            tl = canonical_timeline.build_canonical_timeline(
                handoff,
                sfx_plan=sfx_plan_v2,
                project_dir=root,
            )
            self.assertEqual(tl.track_counts()["bgm"], 2)
            self.assertEqual(tl.a3_bgm[0].timeline_start_ms, 0)
            self.assertEqual(tl.a3_bgm[0].timeline_end_ms, 5000)
            self.assertAlmostEqual(tl.a3_bgm[0].gain_db, -18.0)
            self.assertEqual(tl.a3_bgm[1].timeline_start_ms, 6000)
            self.assertEqual(tl.a3_bgm[1].timeline_end_ms, 12000)
            self.assertAlmostEqual(tl.a3_bgm[1].gain_db, -22.0)

            # 1. OTIO: A3 BGM 轨应包含 2 个 Clip.1 与 1 个中间 Gap.1
            otio_path = root / "project.otio"
            otio_exporter.export_otio(tl, otio_path)
            otio_obj = json.loads(otio_path.read_text(encoding="utf-8"))
            bgm_track = next(t for t in otio_obj["tracks"]["children"] if t["name"] == "A3 BGM")
            bgm_clips = [c for c in bgm_track["children"] if c["OTIO_SCHEMA"] == "Clip.1"]
            bgm_gaps = [c for c in bgm_track["children"] if c["OTIO_SCHEMA"] == "Gap.1"]
            self.assertEqual(len(bgm_clips), 2)
            self.assertEqual(len(bgm_gaps), 1)
            self.assertIn("act1_piano.wav", bgm_clips[0]["media_reference"]["target_url"])
            self.assertIn("act2_strings.wav", bgm_clips[1]["media_reference"]["target_url"])
            self.assertAlmostEqual(bgm_clips[0]["metadata"]["talkcut"]["gain_db"], -18.0)
            self.assertAlmostEqual(bgm_clips[1]["metadata"]["talkcut"]["gain_db"], -22.0)

            # 2. FCPXML: 应挂载 2 个 BGM asset-clip 并保留各自音量
            fcpxml_path = root / "project.fcpxml"
            otio_exporter.export_fcpxml(tl, fcpxml_path)
            xml_root = ET.fromstring(fcpxml_path.read_text(encoding="utf-8"))
            bgm_xml_clips = [
                el for el in xml_root.iter("asset-clip") if el.attrib.get("name") in ("Opening Piano", "Body Strings")
            ]
            self.assertEqual(len(bgm_xml_clips), 2)
            amounts = [el.find("adjust-volume").attrib["amount"] for el in bgm_xml_clips if el.find("adjust-volume") is not None]
            self.assertEqual(amounts, ["-18.0dB", "-22.0dB"])

            # 3. 剪映草稿: A3 BGM 轨应包含 2 个精确微秒片段及对应线性音量
            jy_dir = root / "jianying_draft"
            jy_res = jianying_exporter.export_jianying_draft(tl, jy_dir)
            jy_content = json.loads(Path(jy_res["draft_content_path"]).read_text(encoding="utf-8"))
            jy_bgm_track = next(t for t in jy_content["tracks"] if t["name"] == "A3 BGM")
            self.assertEqual(len(jy_bgm_track["segments"]), 2)
            seg0, seg1 = jy_bgm_track["segments"]
            self.assertEqual(seg0["target_timerange"], {"start": 0, "duration": 5_000_000})
            self.assertEqual(seg1["target_timerange"], {"start": 6_000_000, "duration": 6_000_000})
            self.assertGreater(seg0["volume"], seg1["volume"])

    def test_p1_06_planner_consumes_sections_opening_body_audio_overrides(self) -> None:
        """P1-06: planner 按 opening/body 段落级 audio 覆写独立控制 whoosh 与 overlay 音效。"""
        handoff = _sample_handoff(duration_ms=18000)
        overlay = {
            "schema_version": "talkcut.overlay_spec/v1",
            "project_id": "20261130-sfx-v2",
            "cut_name": "default",
            "canvas": {"width": 1080, "height": 1920, "fps": 30.0, "duration_ms": 18000},
            "backend": {"preferred": "auto"},
            "events": [
                {"event_id": "ov_open_trans", "kind": "transition", "start_ms": 1800, "end_ms": 2200, "section": "opening"},
                {"event_id": "ov_open_pill", "kind": "highlightPill", "start_ms": 3000, "end_ms": 4000, "section": "opening"},
                {"event_id": "ov_body_trans", "kind": "transition", "start_ms": 7500, "end_ms": 7900, "section": "body"},
                {"event_id": "ov_body_pill", "kind": "highlightPill", "start_ms": 10000, "end_ms": 11200, "section": "body"},
            ],
        }
        effective_plan = resolve_effective_plan(
            scene="multi-person-interview",
            pack_id="ceibs-cinema-restraint",
        )
        # 故意反转段落策略：开场禁 whoosh 开花字，正文开 whoosh 禁花字
        effective_plan["sections"] = {
            "opening": {"audio": {"transition_whoosh_enabled": False, "overlay_sfx_enabled": True}},
            "body": {"audio": {"transition_whoosh_enabled": True, "overlay_sfx_enabled": False}},
        }
        plan_v2 = planner.build_sfx_plan(
            handoff,
            overlay_spec=overlay,
            effective_plan=effective_plan,
            opening_end_ms=5000,
            density="energetic",
        )
        ref_ids = [ev["trigger_ref_id"] for ev in plan_v2["events"]]
        self.assertNotIn("ov_open_trans", ref_ids)
        self.assertIn("ov_open_pill", ref_ids)
        self.assertIn("ov_body_trans", ref_ids)
        self.assertNotIn("ov_body_pill", ref_ids)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要 ffmpeg 与 ffprobe")
    def test_p1_16_nle_export_empty_bgm_loop_tiling_and_parallel_overlap_lanes(self) -> None:
        """P1-16: bgm_segments=[] 权威阻断旧曲回生；循环短曲按实测时长平铺；重叠曲段分并行轨且时长精确。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw_vid = root / "interview.mov"
            raw_vid.write_bytes(b"raw-vid")
            short_bgm = _synth_tone_wav(root / "short_2s.wav", freq_hz=880.0, duration_s=2.0, volume_db=-16.0)
            bgm_a = _synth_tone_wav(root / "act1_10s.wav", freq_hz=660.0, duration_s=10.0, volume_db=-16.0)
            bgm_b = _synth_tone_wav(root / "act2_11s.wav", freq_hz=1320.0, duration_s=11.0, volume_db=-16.0)

            handoff = _sample_handoff(duration_ms=20000)
            handoff["source"]["original_path"] = str(raw_vid)
            handoff["source"]["path"] = str(raw_vid)
            handoff["edited"]["video_path"] = str(raw_vid)

            # 1) 显式 bgm_segments=[] + 传入非空 bgm_path -> 必须导出 0 条 BGM 片段（绝不复活品牌曲）
            tl_empty = canonical_timeline.build_canonical_timeline(
                handoff,
                sfx_plan={"schema_version": SCHEMA_SFX_PLAN_V2, "bgm_segments": [], "events": []},
                bgm_path=short_bgm,
                project_dir=root,
            )
            self.assertEqual(tl_empty.a3_bgm, [])

            # 2) 2 秒短曲循环铺 10 秒 -> 拆分为 5 段合法循环片，每段 source_end_ms <= available_duration_ms
            tl_loop = canonical_timeline.build_canonical_timeline(
                handoff,
                sfx_plan={
                    "schema_version": SCHEMA_SFX_PLAN_V2,
                    "bgm_segments": [
                        {
                            "segment_id": "bgm_loop",
                            "start_ms": 0,
                            "end_ms": 10000,
                            "track_path": str(short_bgm),
                            "volume_db": -18.0,
                            "loop": True,
                        }
                    ],
                    "events": [],
                },
                project_dir=root,
            )
            self.assertEqual(len(tl_loop.a3_bgm), 5)
            for idx, clip in enumerate(tl_loop.a3_bgm):
                self.assertEqual(clip.timeline_start_ms, idx * 2000)
                self.assertEqual(clip.timeline_end_ms, (idx + 1) * 2000)
                self.assertLessEqual(clip.source_end_ms, clip.available_duration_ms + 5)

            otio_loop = root / "loop.otio"
            otio_exporter.export_otio(tl_loop, otio_loop)
            otio_loop_obj = json.loads(otio_loop.read_text(encoding="utf-8"))
            loop_track = next(t for t in otio_loop_obj["tracks"]["children"] if t["name"] == "A3 BGM")
            loop_clips = [c for c in loop_track["children"] if c["OTIO_SCHEMA"] == "Clip.1"]
            self.assertEqual(len(loop_clips), 5)
            for c in loop_clips:
                src_dur = c["source_range"]["duration"]["value"]
                avail_dur = c["media_reference"]["available_range"]["duration"]["value"]
                self.assertLessEqual(src_dur, avail_dur)

            # 3) 重叠两段 A [0, 10s) 与 B [9s, 20s) -> 并行 BGM 轨，时间线总长精确 20s，B 精确始于 9s
            tl_ov = canonical_timeline.build_canonical_timeline(
                handoff,
                sfx_plan={
                    "schema_version": SCHEMA_SFX_PLAN_V2,
                    "bgm_segments": [
                        {
                            "segment_id": "act_a",
                            "name": "Act A",
                            "start_ms": 0,
                            "end_ms": 10000,
                            "track_path": str(bgm_a),
                            "volume_db": -18.0,
                            "loop": False,
                        },
                        {
                            "segment_id": "act_b",
                            "name": "Act B",
                            "start_ms": 9000,
                            "end_ms": 20000,
                            "track_path": str(bgm_b),
                            "volume_db": -20.0,
                            "loop": False,
                        },
                    ],
                    "events": [],
                },
                project_dir=root,
            )
            otio_ov = root / "overlap.otio"
            otio_exporter.export_otio(tl_ov, otio_ov)
            otio_ov_obj = json.loads(otio_ov.read_text(encoding="utf-8"))
            bgm_tracks = [t for t in otio_ov_obj["tracks"]["children"] if t["name"].startswith("A3 BGM")]
            self.assertEqual(len(bgm_tracks), 2, "重叠两段 BGM 必须分配到 2 条并行 OTIO 音轨")
            fps = tl_ov.fps
            t1_frames = sum(item["source_range"]["duration"]["value"] for item in bgm_tracks[0]["children"])
            t2_frames = sum(item["source_range"]["duration"]["value"] for item in bgm_tracks[1]["children"])
            self.assertAlmostEqual(t1_frames / fps, 10.0, places=1)
            self.assertAlmostEqual(t2_frames / fps, 20.0, places=1)
            # Track 2 首项必须是 9s Gap，第二项是 11s Act B
            self.assertEqual(bgm_tracks[1]["children"][0]["OTIO_SCHEMA"], "Gap.1")
            self.assertAlmostEqual(bgm_tracks[1]["children"][0]["source_range"]["duration"]["value"] / fps, 9.0, places=1)
            self.assertEqual(bgm_tracks[1]["children"][1]["name"], "Act B")

            # FCPXML 与剪映草稿同样映射到独立并行轨道且 B 起始于 9s
            fcpxml_ov = root / "overlap.fcpxml"
            otio_exporter.export_fcpxml(tl_ov, fcpxml_ov)
            xml_root = ET.fromstring(fcpxml_ov.read_text(encoding="utf-8"))
            act_clips = {el.attrib["name"]: el for el in xml_root.iter("asset-clip") if el.attrib.get("name") in ("Act A", "Act B")}
            self.assertNotEqual(act_clips["Act A"].attrib["lane"], act_clips["Act B"].attrib["lane"])

            jy_res = jianying_exporter.export_jianying_draft(tl_ov, root / "jy_ov")
            jy_obj = json.loads(Path(jy_res["draft_content_path"]).read_text(encoding="utf-8"))
            jy_bgm_tracks = [t for t in jy_obj["tracks"] if t["name"].startswith("A3 BGM")]
            self.assertEqual(len(jy_bgm_tracks), 2)
            self.assertEqual(jy_bgm_tracks[1]["segments"][0]["target_timerange"]["start"], 9_000_000)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要 ffmpeg 与 ffprobe")
class SfxEngineV2HardeningTests(unittest.TestCase):
    """Codex Round 1 P1-02 / P1-07 / P1-08 / P1-09 / P1-10 防假绿实证回归测试。"""

    def test_p1_02_preview_5s_multi_segment_act2_and_no_bgm(self) -> None:
        """P1-02: preview-5s 消费多段 bgm_segments 精确播放第二幕频段，且尊重 no_bgm=True。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            voice = _synth_tone_wav(root / "voice.wav", freq_hz=220.0, duration_s=8.0, volume_db=-16.0)
            bgm_act1 = _synth_tone_wav(root / "act1.wav", freq_hz=1200.0, duration_s=4.0, volume_db=-10.0)
            bgm_act2 = _synth_tone_wav(root / "act2.wav", freq_hz=3800.0, duration_s=4.0, volume_db=-10.0)
            out_act2 = root / "prev_act2.wav"
            out_nobgm = root / "prev_nobgm.wav"
            segs = [
                {"segment_id": "a1", "start_ms": 0, "end_ms": 4000, "track_path": str(bgm_act1), "volume_db": -10.0, "fade_in_ms": 50, "fade_out_ms": 50},
                {"segment_id": "a2", "start_ms": 4000, "end_ms": 8000, "track_path": str(bgm_act2), "volume_db": -10.0, "fade_in_ms": 50, "fade_out_ms": 50},
            ]

            res_act2 = mixer.render_preview_5s(
                voice,
                bgm_path=bgm_act1,  # 故意传旧单曲，验证 bgm_segments 优先且精确切到第二幕
                bgm_segments=segs,
                out_audio_path=out_act2,
                start_ms=4200,
                duration_ms=3000,
                gain_mode="static",
                outro_fade_sec=0.0,
                work_dir=root / "w_act2",
            )
            self.assertTrue(res_act2["ok"])
            f_act1 = _measure_band_rms_db(out_act2, start_s=0.4, end_s=2.4, center_hz=1200.0)
            f_act2 = _measure_band_rms_db(out_act2, start_s=0.4, end_s=2.4, center_hz=3800.0)
            self.assertGreater(f_act2 - f_act1, 30.0, f"第二幕试听必须播放 3800Hz 而非第一幕 1200Hz: act2={f_act2:.2f}, act1={f_act1:.2f}")

            res_nobgm = mixer.render_preview_5s(
                voice,
                bgm_path=bgm_act1,
                bgm_segments=segs,
                no_bgm=True,
                out_audio_path=out_nobgm,
                start_ms=4200,
                duration_ms=2500,
                gain_mode="static",
                work_dir=root / "w_nobgm",
            )
            self.assertTrue(res_nobgm["ok"])
            self.assertLess(_measure_band_rms_db(out_nobgm, start_s=0.3, end_s=2.0, center_hz=3800.0), -75.0)
            self.assertGreater(_measure_band_rms_db(out_nobgm, start_s=0.3, end_s=2.0, center_hz=220.0), -30.0)

            # 回归修复 #3：单曲模式同时传入 bgm_segments=[] 时必须正常混入 bgm_path 而非静音跳过
            out_single_empty_segs = root / "prev_single_empty_segs.wav"
            res_single = mixer.render_preview_5s(
                voice,
                bgm_path=bgm_act2,
                bgm_segments=[],
                no_bgm=False,
                bgm_mode="single",
                bgm_volume_db=-10.0,
                out_audio_path=out_single_empty_segs,
                start_ms=500,
                duration_ms=2500,
                gain_mode="static",
                outro_fade_sec=0.0,
                work_dir=root / "w_single_empty",
            )
            self.assertTrue(res_single["ok"])
            self.assertEqual(res_single["bgm_segment_count"], 1)
            f_single_bgm = _measure_band_rms_db(out_single_empty_segs, start_s=0.5, end_s=2.0, center_hz=3800.0)
            self.assertGreater(
                f_single_bgm,
                -35.0,
                f"单曲 preview-5s 在 bgm_segments=[] 时漏混配乐: 3800Hz={f_single_bgm:.2f} dBFS",
            )

    def test_p1_07_null_nan_validation_and_low_tp_limiter_floor(self) -> None:
        """P1-07: 显式 null 回退默认值，NaN/非法类型直接报错，true_peak_dbtp=-30 突破 alimiter 下限并实测达标。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            voice = _synth_tone_wav(root / "voice.wav", freq_hz=220.0, duration_s=3.0, volume_db=-10.0)
            bgm = _synth_tone_wav(root / "bgm.wav", freq_hz=1800.0, duration_s=3.0, volume_db=-12.0)

            # 1) 显式 null 可选字段在 v2 计划及底层 prepare_bgm_segments_bed 中必须安全兼容
            plan_nulls = {
                "schema_version": SCHEMA_SFX_PLAN_V2,
                "gain_mode": "sidechain",
                "bgm_segments": [
                    {
                        "segment_id": "bgm_01",
                        "start_ms": 0,
                        "end_ms": None,
                        "track_path": str(bgm),
                        "volume_db": None,
                        "target_lufs": None,
                        "fade_in_ms": 200,
                        "fade_out_ms": 200,
                        "loop": None,
                        "offset_ms": None,
                    }
                ],
                "dry_windows": [],
                "events": [],
                "sidechain_ducking": {"threshold_db": None, "ratio": None, "attack_ms": None, "release_ms": None},
                "target_lufs": None,
                "true_peak_dbtp": None,
                "outro_fade_sec": None,
            }
            res_null = mixer.mix_audio_master(voice, plan_nulls, root / "null_ok.wav", work_dir=root / "w_null")
            self.assertTrue(res_null["ok"])
            self.assertLessEqual(res_null["measured_tp_dbtp"], -1.0)
            # 底层 prepare_bgm_segments_bed 也防御性地处理显式 None 淡入淡出字段
            bed_null = mixer.prepare_bgm_segments_bed(
                [{"start_ms": 0, "end_ms": None, "track_path": str(bgm), "fade_in_ms": None, "fade_out_ms": None, "loop": None, "offset_ms": None}],
                3000,
                root / "bed_null.wav",
                work_dir=root / "w_bed_null",
            )
            self.assertIsNotNone(bed_null)

            # 2) NaN / bool / 非法数值必须抛 ValueError
            for bad_patch in (
                {"target_lufs": float("nan")},
                {"true_peak_dbtp": float("inf")},
                {"outro_fade_sec": "not-a-number"},
                {"bgm_segments": [{"start_ms": 0, "end_ms": 2000, "track_path": str(bgm), "fade_in_ms": 0, "fade_out_ms": 0, "volume_db": float("nan")}]},
                {"bgm_segments": [{"start_ms": 0, "end_ms": 2000, "track_path": str(bgm), "fade_in_ms": 0, "fade_out_ms": 0, "loop": "yes"}]},
            ):
                bad_plan = {"schema_version": SCHEMA_SFX_PLAN_V2, "gain_mode": "static", "events": [], **bad_patch}
                with self.assertRaises(ValueError):
                    mixer.mix_audio_master(voice, bad_plan, root / "bad.wav", work_dir=root / "w_bad")

            # 3) 合法低真峰值目标 true_peak_dbtp=-30.0（低于 alimiter 0.0625 ≈ -24.08 dB 下限）必须成功并实测 <= -30 dBTP
            out_low_tp = root / "low_tp.wav"
            res_low = mixer.mix_audio_master(
                voice,
                {
                    "schema_version": SCHEMA_SFX_PLAN_V2,
                    "gain_mode": "static",
                    "bgm_segments": [],
                    "events": [],
                    "target_lufs": -24.0,
                    "true_peak_dbtp": -30.0,
                },
                out_low_tp,
                work_dir=root / "w_low",
            )
            self.assertTrue(res_low["ok"])
            self.assertLessEqual(res_low["measured_tp_dbtp"], -29.9)
            recheck = mixer.measure_ebur128(out_low_tp)
            self.assertIsNotNone(recheck["true_peak_dbtp"])
            self.assertLessEqual(recheck["true_peak_dbtp"], -29.9)

    def test_p1_08_silence_verified_status_and_upward_loudness_correction(self) -> None:
        """P1-08: 纯静音返回 verified_silence 与 null 读数；极轻口播 (-35 dBFS) 向上拉升至目标响度。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            silent_wav = root / "silent.wav"
            subprocess.run(
                [
                    _ffmpeg(), "-y", "-v", "error", "-f", "lavfi",
                    "-i", "anullsrc=r=48000:cl=stereo:d=2.5",
                    "-c:a", "pcm_s16le", str(silent_wav),
                ],
                check=True,
                capture_output=True,
            )
            res_sil = mixer.mix_audio_master(
                silent_wav,
                {"schema_version": SCHEMA_SFX_PLAN_V2, "gain_mode": "static", "bgm_segments": [], "events": []},
                root / "sil_out.wav",
                work_dir=root / "w_sil",
            )
            self.assertTrue(res_sil["ok"])
            self.assertTrue(res_sil["is_silence"])
            self.assertEqual(res_sil["post_mix_verification"]["status"], "verified_silence")
            self.assertIsNone(res_sil["measured_lufs"])
            self.assertIsNone(res_sil["measured_tp_dbtp"])
            self.assertIsNone(res_sil["post_mix_verification"]["measured_lufs"])
            self.assertIsNone(res_sil["post_mix_verification"]["measured_true_peak_dbtp"])

            quiet_voice = _synth_tone_wav(root / "quiet.wav", freq_hz=220.0, duration_s=3.5, volume_db=-35.0)
            out_boosted = root / "boosted.wav"
            res_boost = mixer.mix_audio_master(
                quiet_voice,
                {
                    "schema_version": SCHEMA_SFX_PLAN_V2,
                    "gain_mode": "static",
                    "bgm_segments": [],
                    "events": [],
                    "target_lufs": -16.0,
                    "true_peak_dbtp": -1.0,
                },
                out_boosted,
                work_dir=root / "w_boost",
            )
            self.assertTrue(res_boost["ok"])
            self.assertFalse(res_boost["is_silence"])
            self.assertGreaterEqual(res_boost["measured_lufs"], -18.0)
            self.assertLessEqual(res_boost["measured_lufs"], -14.0)
            self.assertLessEqual(res_boost["measured_tp_dbtp"], -1.0)

    def test_p1_09_overlapping_hot_bgm_float32_no_prelimiter_clipping(self) -> None:
        """P1-09: 两段同相接近满幅 (-1 dBFS) BGM 重叠区全程 float32，限幅前零削平失真。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            silent_voice = root / "sil_voice.wav"
            subprocess.run(
                [
                    _ffmpeg(), "-y", "-v", "error", "-f", "lavfi",
                    "-i", "anullsrc=r=48000:cl=stereo:d=4.0",
                    "-c:a", "pcm_s16le", str(silent_voice),
                ],
                check=True,
                capture_output=True,
            )
            hot_a = _synth_tone_wav(root / "hot_a.wav", freq_hz=1000.0, duration_s=3.0, volume_db=-1.0)
            hot_b = _synth_tone_wav(root / "hot_b.wav", freq_hz=1000.0, duration_s=3.0, volume_db=-1.0)
            out_wav = root / "hot_overlap.wav"
            res = mixer.mix_audio_master(
                silent_voice,
                {
                    "schema_version": SCHEMA_SFX_PLAN_V2,
                    "gain_mode": "static",
                    "bgm_segments": [
                        {"segment_id": "h1", "start_ms": 0, "end_ms": 3000, "track_path": str(hot_a), "volume_db": 0.0, "fade_in_ms": 50, "fade_out_ms": 50},
                        {"segment_id": "h2", "start_ms": 1000, "end_ms": 4000, "track_path": str(hot_b), "volume_db": 0.0, "fade_in_ms": 50, "fade_out_ms": 50},
                    ],
                    "events": [],
                    "target_lufs": -14.0,
                    "true_peak_dbtp": -1.0,
                    "outro_fade_sec": 0.0,
                },
                out_wav,
                work_dir=root / "w_hot",
            )
            self.assertTrue(res["ok"])
            self.assertLessEqual(res["measured_tp_dbtp"], -1.0)
            self.assertEqual(res["post_mix_verification"]["clipped_events"], 0)
            # 重叠区 [1.4s, 2.6s] 基波 1000Hz 远强于 3 次谐波 3000Hz（若发生 16-bit 硬削顶会产生严重奇次谐波）
            fund_db = _measure_band_rms_db(out_wav, start_s=1.4, end_s=2.6, center_hz=1000.0)
            harm3_db = _measure_band_rms_db(out_wav, start_s=1.4, end_s=2.6, center_hz=3000.0)
            self.assertGreater(fund_db - harm3_db, 28.0, f"重叠强音发生限幅前削顶失真: fund={fund_db:.2f}, h3={harm3_db:.2f}")

    def test_p1_10_short_voice_unlimited_loop_nonloop_fade_and_subframe_dry_window(self) -> None:
        """P1-10: 短人声按画面总长续播、超 32 次循环不断乐、非循环淡出贴实尾、10ms 帧内干声窗零漏音。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1) 2.5s 短人声 + 6.0s target_duration_ms：BGM 须持续到 6s 而非 2.5s 截断
            short_voice = _synth_tone_wav(root / "v25.wav", freq_hz=220.0, duration_s=2.5, volume_db=-16.0)
            bgm6 = _synth_tone_wav(root / "bgm6.wav", freq_hz=3500.0, duration_s=6.0, volume_db=-14.0)
            out_6s = root / "out_6s.wav"
            res_6s = mixer.mix_audio_master(
                short_voice,
                {
                    "schema_version": SCHEMA_SFX_PLAN_V2,
                    "gain_mode": "static",
                    "bgm_segments": [{"segment_id": "b1", "start_ms": 0, "end_ms": 6000, "track_path": str(bgm6), "volume_db": -12.0, "fade_in_ms": 50, "fade_out_ms": 50}],
                    "events": [],
                    "outro_fade_sec": 0.0,
                },
                out_6s,
                target_duration_ms=6000,
                work_dir=root / "w_6s",
            )
            self.assertTrue(res_6s["ok"])
            self.assertGreaterEqual(mixer.probe_duration_ms(out_6s), 5800)
            self.assertGreater(_measure_band_rms_db(out_6s, start_s=4.0, end_s=5.2, center_hz=3500.0), -40.0)

            # 2) 1.0s 短曲循环铺 40s（>32 次旧上限）：第 37..39s 仍有连续 BGM 能量
            bgm_1s = _synth_tone_wav(root / "bgm_1s.wav", freq_hz=1600.0, duration_s=1.0, volume_db=-14.0)
            bed_40s, _ = mixer.prepare_bgm_bed(bgm_1s, 40000, root / "bed_40s.wav", loop=True, fade_in_ms=50, fade_out_ms=50)
            self.assertGreater(_measure_band_rms_db(bed_40s, start_s=37.0, end_s=39.0, center_hz=1600.0), -30.0)

            # 3) loop=False 时 2.0s 曲放 5.0s 槽：淡出贴齐 2.0s 实尾而非 5.0s 硬切
            bgm_2s = _synth_tone_wav(root / "bgm_2s.wav", freq_hz=2000.0, duration_s=2.0, volume_db=-12.0)
            bed_noloop, _ = mixer.prepare_bgm_bed(bgm_2s, 5000, root / "bed_noloop.wav", loop=False, fade_in_ms=50, fade_out_ms=600)
            pre_tail = _measure_band_rms_db(bed_noloop, start_s=0.4, end_s=1.1, center_hz=2000.0)
            near_end = _measure_band_rms_db(bed_noloop, start_s=1.75, end_s=1.98, center_hz=2000.0)
            after_end = _measure_band_rms_db(bed_noloop, start_s=2.5, end_s=4.0, center_hz=2000.0)
            self.assertGreater(pre_tail - near_end, 8.0, f"非循环短曲必须在 2.0s 实尾前平滑淡出: pre={pre_tail:.2f}, near={near_end:.2f}")
            self.assertLess(after_end, -90.0)

            # 4) 非帧对齐 10ms 干声窗 [1005ms, 1015ms]（fade_ms=0）：逐样本实测峰值归零，绝不按帧漏音
            sil_3s = root / "sil_3s.wav"
            subprocess.run(
                [_ffmpeg(), "-y", "-v", "error", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo:d=3.0", "-c:a", "pcm_s16le", str(sil_3s)],
                check=True,
                capture_output=True,
            )
            bgm_3s = _synth_tone_wav(root / "bgm_3s.wav", freq_hz=3500.0, duration_s=3.0, volume_db=-10.0)
            out_sub = root / "subframe_dry.wav"
            mixer.mix_audio_master(
                sil_3s,
                {
                    "schema_version": SCHEMA_SFX_PLAN_V2,
                    "gain_mode": "static",
                    "bgm_segments": [{"segment_id": "b", "start_ms": 0, "end_ms": 3000, "track_path": str(bgm_3s), "volume_db": -6.0, "fade_in_ms": 20, "fade_out_ms": 20}],
                    "dry_windows": [{"start_ms": 1005, "end_ms": 1015, "fade_ms": 0}],
                    "events": [],
                    "outro_fade_sec": 0.0,
                },
                out_sub,
                work_dir=root / "w_sub",
            )
            # 直接解码 [1006ms, 1014ms] 逐样本峰值
            with wave.open(str(out_sub), "rb") as wf:
                sr = wf.getframerate()
                ch = wf.getnchannels()
                raw = wf.readframes(wf.getnframes())
            pcm = array.array("h")
            pcm.frombytes(raw)
            s_idx = int(1.006 * sr) * ch
            e_idx = int(1.014 * sr) * ch
            peak_in_win = max(abs(v) for v in pcm[s_idx:e_idx]) / 32768.0
            self.assertLess(peak_in_win, 1e-3, f"10ms 非帧对齐干声窗内发现漏音: peak={peak_in_win:.6f}")



if __name__ == "__main__":
    unittest.main()
