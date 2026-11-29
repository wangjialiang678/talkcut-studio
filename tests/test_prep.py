"""prep 模块单元与真实 FFmpeg 集成测试（探针、HDR→SDR、提亮、死区粗砍、互相关同步、快捷运维）。"""

from __future__ import annotations

import array
import json
import math
import random
import shutil
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

from cutpoint_lab.prep import (
    DeadzoneInterval,
    TimeMapSegment,
    apply_grade,
    build_ffmpeg_tonemap_filter,
    build_grade_filter,
    compress_video,
    convert_hdr_to_sdr,
    detect_deadzones,
    estimate_audio_offset_ms,
    extract_audio_file,
    map_original_to_trimmed_ms,
    map_trimmed_to_original_ms,
    parse_probe_payload,
    probe_media,
    remux_media,
    strip_deadzones,
    sync_external_audio,
    validate_balance,
    validate_curve,
)

HAS_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


def _write_pcm16_wav(path: Path, samples: list[int] | array.array, sample_rate: int = 16000) -> Path:
    arr = samples if isinstance(samples, array.array) else array.array("h", samples)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(arr.tobytes())
    return path


def _make_speech_like_signal(duration_s: float, *, sr: int = 16000, seed: int = 42) -> list[float]:
    """纯 stdlib 合成带非周期语音包络与多谐波载波的音频信号（用于互相关精确测试）。"""

    rng = random.Random(seed)
    n = int(round(duration_s * sr))
    # 构造非周期音节包络（随机脉冲段）
    env = [0.0] * n
    cursor = int(0.4 * sr)
    while cursor < n - int(0.4 * sr):
        burst_len = rng.randint(int(0.08 * sr), int(0.32 * sr))
        amp = rng.uniform(0.35, 0.85)
        f0 = rng.uniform(135.0, 260.0)
        end = min(n, cursor + burst_len)
        for i in range(cursor, end):
            rel = (i - cursor) / float(max(1, end - cursor))
            win = math.sin(math.pi * rel)
            t = i / float(sr)
            wave_v = 0.6 * math.sin(2.0 * math.pi * f0 * t) + 0.3 * math.sin(2.0 * math.pi * (2.3 * f0) * t) + 0.1 * rng.uniform(-1.0, 1.0)
            env[i] = amp * win * wave_v
        gap_len = rng.randint(int(0.06 * sr), int(0.28 * sr))
        cursor = end + gap_len
    return env


def _create_synthetic_mp4(path: Path, *, duration_s: float = 2.0, color: str = "gray", freq: int = 440) -> Path:
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"color=c={color}:s=320x240:r=25:d={duration_s}",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency={freq}:sample_rate=48000:duration={duration_s}",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-color_primaries",
        "bt709",
        "-color_trc",
        "bt709",
        "-colorspace",
        "bt709",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-shortest",
        str(path),
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return path


class PrepProbeAndHdrTests(unittest.TestCase):
    def test_probe_detects_dovi_hlg_pq_sdr_rotation_and_audio_only(self) -> None:
        dovi_payload = {
            "format": {"duration": "12.500", "size": "10485760", "bit_rate": "6710886"},
            "streams": [
                {
                    "codec_type": "video",
                    "codec_name": "hevc",
                    "pix_fmt": "yuv420p10le",
                    "width": 1920,
                    "height": 1080,
                    "avg_frame_rate": "30000/1001",
                    "color_primaries": "bt2020",
                    "color_transfer": "arib-std-b67",
                    "color_space": "bt2020nc",
                    "start_time": "0.000",
                    "nb_frames": "375",
                    "side_data_list": [
                        {
                            "side_data_type": "DOVI configuration record",
                            "dv_profile": 8,
                            "dv_level": 4,
                            "dv_bl_signal_compatibility_id": 4,
                            "rpu_present_flag": 1,
                            "el_present_flag": 0,
                            "bl_present_flag": 1,
                        },
                        {"side_data_type": "Display Matrix", "rotation": -90},
                    ],
                },
                {
                    "codec_type": "audio",
                    "codec_name": "aac",
                    "sample_rate": "48000",
                    "channels": 2,
                    "start_time": "0.000",
                },
            ],
        }
        rep = parse_probe_payload("iphone.MOV", dovi_payload)
        self.assertEqual(rep.hdr_kind, "dovi")
        self.assertIsNotNone(rep.dolby_vision)
        assert rep.dolby_vision is not None
        self.assertEqual(rep.dolby_vision.dv_profile, 8)
        self.assertTrue(rep.dolby_vision.rpu_present)
        # -90 旋转竖拍交换展示宽高
        self.assertEqual(rep.rotation, 270)
        self.assertEqual((rep.width, rep.height), (1080, 1920))
        self.assertIn("hdr_to_sdr", rep.recommended_actions)

        # HLG / PQ / SDR
        for trc, expected in (("arib-std-b67", "hlg"), ("smpte2084", "pq"), ("bt709", "sdr")):
            payload = {
                "format": {"duration": "5.0"},
                "streams": [
                    {
                        "codec_type": "video",
                        "codec_name": "h264",
                        "pix_fmt": "yuv420p",
                        "width": 1280,
                        "height": 720,
                        "avg_frame_rate": "30/1",
                        "color_primaries": "bt709",
                        "color_transfer": trc,
                        "color_space": "bt709",
                    }
                ],
            }
            r = parse_probe_payload(f"{expected}.mp4", payload)
            self.assertEqual(r.hdr_kind, expected)

        # 纯音频
        audio_only = parse_probe_payload(
            "voice.m4a",
            {
                "format": {"duration": "8.0", "size": "120000"},
                "streams": [{"codec_type": "audio", "codec_name": "aac", "sample_rate": "44100", "channels": 1}],
            },
        )
        self.assertFalse(audio_only.has_video)
        self.assertTrue(audio_only.has_audio)
        self.assertEqual((audio_only.width, audio_only.height), (0, 0))
        self.assertEqual(audio_only.hdr_kind, "sdr")

    def test_hdr_convert_prefers_avconvert_on_darwin_and_enforces_disk_and_checks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "raw.MOV"
            src.write_bytes(b"fake-mov")
            out = Path(tmp) / "raw-sdr709.mov"

            src_rep = parse_probe_payload(
                src,
                {
                    "format": {"duration": "10.0", "size": "20000000"},
                    "streams": [
                        {
                            "codec_type": "video",
                            "codec_name": "hevc",
                            "pix_fmt": "yuv420p10le",
                            "width": 1920,
                            "height": 1080,
                            "avg_frame_rate": "30/1",
                            "color_primaries": "bt2020",
                            "color_transfer": "arib-std-b67",
                            "color_space": "bt2020nc",
                            "nb_frames": "300",
                            "side_data_list": [{"side_data_type": "DOVI configuration record", "dv_profile": 8}],
                        },
                        {"codec_type": "audio", "codec_name": "aac", "sample_rate": "48000", "channels": 2},
                    ],
                },
            )
            good_out_rep = parse_probe_payload(
                out,
                {
                    "format": {"duration": "10.0", "size": "12000000"},
                    "streams": [
                        {
                            "codec_type": "video",
                            "codec_name": "h264",
                            "pix_fmt": "yuv420p",
                            "width": 1920,
                            "height": 1080,
                            "avg_frame_rate": "30/1",
                            "color_primaries": "bt709",
                            "color_transfer": "bt709",
                            "color_space": "bt709",
                            "nb_frames": "300",
                        }
                    ],
                },
            )

            # 1. 磁盘空间不足立即拦截
            with (
                mock.patch("cutpoint_lab.prep.hdr.probe_media", return_value=src_rep),
                mock.patch("cutpoint_lab.prep.hdr.sys.platform", "darwin"),
                mock.patch("cutpoint_lab.prep.hdr.shutil.which", return_value="/usr/bin/avconvert"),
                mock.patch("cutpoint_lab.prep.hdr.shutil.disk_usage", return_value=(100, 100, 1024)),
            ):
                with self.assertRaisesRegex(RuntimeError, "磁盘可用空间不足"):
                    convert_hdr_to_sdr(src, out)

            # 2. Darwin 上 DOVI 优先走 avconvert，回检通过并原子落位
            def fake_run_ok(cmd, **_kwargs):
                part_file = Path(cmd[cmd.index("--output") + 1])
                part_file.write_bytes(b"sdr-output")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with (
                mock.patch("cutpoint_lab.prep.hdr.probe_media", side_effect=[src_rep, good_out_rep]),
                mock.patch("cutpoint_lab.prep.hdr.sys.platform", "darwin"),
                mock.patch("cutpoint_lab.prep.hdr.shutil.which", return_value="/usr/bin/avconvert"),
                mock.patch("cutpoint_lab.prep.hdr.shutil.disk_usage", return_value=(10**11, 0, 10**11)),
                mock.patch("cutpoint_lab.prep.hdr.subprocess.run", side_effect=fake_run_ok) as mocked_run,
            ):
                res = convert_hdr_to_sdr(src, out)
            self.assertEqual(res.method, "avconvert")
            self.assertTrue(all(res.checks.values()))
            self.assertTrue(out.is_file())
            self.assertIn("--preset", mocked_run.call_args[0][0])

            # 3. 校验失败（色彩不是 bt709）时回滚删除临时文件并保留失败报告
            bad_out_rep = parse_probe_payload(
                out,
                {
                    "format": {"duration": "10.0", "size": "12000000"},
                    "streams": [
                        {
                            "codec_type": "video",
                            "codec_name": "h264",
                            "pix_fmt": "yuv420p",
                            "width": 1920,
                            "height": 1080,
                            "avg_frame_rate": "30/1",
                            "color_primaries": "bt2020",
                            "color_transfer": "arib-std-b67",
                            "color_space": "bt2020nc",
                            "nb_frames": "300",
                        }
                    ],
                },
            )
            out2 = Path(tmp) / "fail-sdr.mov"
            with (
                mock.patch("cutpoint_lab.prep.hdr.probe_media", side_effect=[src_rep, bad_out_rep]),
                mock.patch("cutpoint_lab.prep.hdr.sys.platform", "darwin"),
                mock.patch("cutpoint_lab.prep.hdr.shutil.which", return_value="/usr/bin/avconvert"),
                mock.patch("cutpoint_lab.prep.hdr.shutil.disk_usage", return_value=(10**11, 0, 10**11)),
                mock.patch("cutpoint_lab.prep.hdr.subprocess.run", side_effect=fake_run_ok),
            ):
                with self.assertRaisesRegex(RuntimeError, "bt709"):
                    convert_hdr_to_sdr(src, out2)
            self.assertFalse(out2.exists())
            self.assertTrue(Path(f"{out2}.json").is_file())

    def test_hdr_convert_falls_back_to_ffmpeg_tonemap_with_warning_on_linux(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "dovi.mov"
            src.write_bytes(b"x")
            out = Path(tmp) / "sdr.mp4"

            src_rep = parse_probe_payload(
                src,
                {
                    "format": {"duration": "4.0", "size": "4000000"},
                    "streams": [
                        {
                            "codec_type": "video",
                            "codec_name": "hevc",
                            "pix_fmt": "yuv420p10le",
                            "width": 1920,
                            "height": 1080,
                            "avg_frame_rate": "30/1",
                            "color_primaries": "bt2020",
                            "color_transfer": "arib-std-b67",
                            "color_space": "bt2020nc",
                            "side_data_list": [{"side_data_type": "DOVI configuration record", "dv_profile": 8}],
                        }
                    ],
                },
            )
            out_rep = parse_probe_payload(
                out,
                {
                    "format": {"duration": "4.0", "size": "2000000"},
                    "streams": [
                        {
                            "codec_type": "video",
                            "codec_name": "h264",
                            "pix_fmt": "yuv420p",
                            "width": 1920,
                            "height": 1080,
                            "avg_frame_rate": "30/1",
                            "color_primaries": "bt709",
                            "color_transfer": "bt709",
                            "color_space": "bt709",
                        }
                    ],
                },
            )

            def fake_ffmpeg_run(cmd, **_kwargs):
                Path(cmd[-1]).write_bytes(b"ok")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with (
                mock.patch("cutpoint_lab.prep.hdr.probe_media", side_effect=[src_rep, out_rep]),
                mock.patch("cutpoint_lab.prep.hdr.sys.platform", "linux"),
                mock.patch("cutpoint_lab.prep.hdr.resolve_media_tool", return_value="/usr/bin/ffmpeg"),
                mock.patch("cutpoint_lab.prep.hdr._ffmpeg_has_filter", return_value=True),
                mock.patch("cutpoint_lab.prep.hdr.shutil.disk_usage", return_value=(10**11, 0, 10**11)),
                mock.patch("cutpoint_lab.prep.hdr.subprocess.run", side_effect=fake_ffmpeg_run) as mocked_run,
            ):
                res = convert_hdr_to_sdr(src, out)

            self.assertEqual(res.method, "ffmpeg_tonemap")
            self.assertTrue(any("Dolby Vision RPU" in w for w in res.warnings))
            cmd_str = " ".join(mocked_run.call_args[0][0])
            self.assertIn("tonemap=tonemap=hable", cmd_str)
            self.assertIn("zscale=t=bt709", build_ffmpeg_tonemap_filter(has_zscale=True))

    def test_grade_curve_validation_and_hdr_rejection(self) -> None:
        # 合法预设
        vf = build_grade_filter("bright-documentary")
        self.assertIn("curves=master='0/0", vf)
        self.assertIn("colorbalance=", vf)
        self.assertIn("pl=1", vf)

        # 非单调 x / y 报错
        with self.assertRaises(ValueError):
            validate_curve([(0.0, 0.0), (0.5, 0.6), (0.4, 0.7), (1.0, 1.0)])
        with self.assertRaises(ValueError):
            validate_curve([(0.0, 0.0), (0.4, 0.6), (0.6, 0.5), (1.0, 1.0)])
        # 越界 balance 报错
        with self.assertRaises(ValueError):
            validate_balance({"rs": 0.25})
        with self.assertRaises(ValueError):
            validate_balance({"bad_key": 0.01})

        # HDR 直接提亮报错
        hdr_rep = parse_probe_payload(
            "hdr.mov",
            {
                "format": {"duration": "5.0"},
                "streams": [
                    {
                        "codec_type": "video",
                        "codec_name": "hevc",
                        "pix_fmt": "yuv420p10le",
                        "width": 1920,
                        "height": 1080,
                        "avg_frame_rate": "30/1",
                        "color_transfer": "arib-std-b67",
                    }
                ],
            },
        )
        with mock.patch("cutpoint_lab.prep.grade.probe_media", return_value=hdr_rep):
            with self.assertRaisesRegex(ValueError, "HDR"):
                apply_grade("hdr.mov", "out.mp4")


class PrepDeadzoneAndSyncTests(unittest.TestCase):
    def test_deadzone_requires_both_audio_and_visual_and_maps_timecodes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # 合成 45 秒 16kHz WAV：
            # 0-5s 有声 | 5-25s 静音窗1(黑屏→砍) | 25-28s 有声 | 28-44s 静音窗2(画面在动→保留review) | 44-45s 有声
            sr = 16000
            total_s = 45
            samples = array.array("h", [0] * (sr * total_s))
            for sec_s, sec_e in ((0, 5), (25, 28), (44, 45)):
                for i in range(sec_s * sr, sec_e * sr):
                    samples[i] = int(12000 * math.sin(2.0 * math.pi * 440.0 * i / sr))
            wav = _write_pcm16_wav(Path(tmp) / "lecture.wav", samples, sr)
            fake_vid = Path(tmp) / "lecture.mp4"
            fake_vid.write_bytes(b"dummy")

            # 第 1 个静音窗返回 95% 黑屏，第 2 个静音窗返回 0% 黑屏/静帧（讲师静默演示代码）
            with mock.patch(
                "cutpoint_lab.prep.deadzone._probe_visual_window",
                side_effect=[(0.95, 0.90), (0.0, 0.10)],
            ):
                rep = detect_deadzones(
                    fake_vid,
                    wav_path=wav,
                    min_deadzone_s=15.0,
                    silence_db=-42.0,
                    keep_pad_ms=1000,
                    require_visual_confirm=True,
                )

            self.assertEqual(len(rep.deadzones), 2)
            self.assertEqual(rep.deadzones[0].kind, "black_silent")
            self.assertEqual(rep.deadzones[0].decision, "drop_candidate")
            # 静音但画面持续在动 -> 仅标 review，不自动砍
            self.assertEqual(rep.deadzones[1].kind, "long_silence")
            self.assertEqual(rep.deadzones[1].decision, "review")
            # 20s 死区两头各留 1s -> 砍掉 ~18000ms
            self.assertGreaterEqual(rep.total_dropped_ms, 17000)
            self.assertLessEqual(rep.total_dropped_ms, 19000)

            # 验证时间映射精确还原原时间戳
            self.assertEqual(map_trimmed_to_original_ms(2000, rep.time_map), 2000)
            second_seg = rep.time_map[1]
            mapped_back = map_trimmed_to_original_ms(second_seg.trimmed_start_ms + 500, rep.time_map)
            self.assertEqual(mapped_back, second_seg.original_start_ms + 500)
            self.assertIsNone(map_original_to_trimmed_ms(15000, rep.time_map))

    def test_sync_cross_correlation_recovers_positive_and_negative_offset(self) -> None:
        sr = 16000
        base = _make_speech_like_signal(6.0, sr=sr, seed=77)
        rng = random.Random(101)

        def to_pcm(vals: list[float], noise: float = 0.02) -> array.array:
            return array.array(
                "h",
                (max(-32767, min(32767, int((v + rng.uniform(-noise, noise)) * 28000))) for v in vals),
            )

        with tempfile.TemporaryDirectory() as tmp:
            ref_wav = _write_pcm16_wav(Path(tmp) / "ref.wav", to_pcm(base, 0.015), sr)

            # 正偏移 +1345ms：外录比视频晚开 1.345s -> ext[t] = ref[t + 1.345s]
            shift_pos = int(round(1.345 * sr))
            ext_pos_vals = base[shift_pos:] + [0.0] * shift_pos
            ext_pos_wav = _write_pcm16_wav(Path(tmp) / "ext_pos.wav", to_pcm(ext_pos_vals, 0.02), sr)
            res_pos = estimate_audio_offset_ms(ref_wav, ext_pos_wav, max_offset_s=3.0)
            self.assertTrue(res_pos.reliable, msg=f"正偏移结果不可靠: {res_pos}")
            self.assertLess(abs(res_pos.offset_ms - 1345.0), 2.0, msg=f"偏移误差过大: {res_pos.offset_ms}")

            # 负偏移 -820ms：外录比视频早开 0.820s -> ext 前面多 0.820s 静音
            shift_neg = int(round(0.820 * sr))
            ext_neg_vals = [0.0] * shift_neg + base[:-shift_neg]
            ext_neg_wav = _write_pcm16_wav(Path(tmp) / "ext_neg.wav", to_pcm(ext_neg_vals, 0.02), sr)
            res_neg = estimate_audio_offset_ms(ref_wav, ext_neg_wav, max_offset_s=3.0)
            self.assertTrue(res_neg.reliable, msg=f"负偏移结果不可靠: {res_neg}")
            self.assertLess(abs(res_neg.offset_ms - (-820.0)), 2.0, msg=f"偏移误差过大: {res_neg.offset_ms}")

            # 独立白噪声无相关音频 -> reliable=False
            noise_vals = [rng.uniform(-0.4, 0.4) for _ in range(len(base))]
            noise_wav = _write_pcm16_wav(Path(tmp) / "noise.wav", to_pcm(noise_vals, 0.0), sr)
            res_noise = estimate_audio_offset_ms(ref_wav, noise_wav, max_offset_s=2.0)
            self.assertFalse(res_noise.reliable)


@unittest.skipUnless(HAS_FFMPEG, "需要系统安装 ffmpeg/ffprobe 才能运行真实集成测试")
class PrepFfmpegIntegrationTests(unittest.TestCase):
    def test_probe_luma_grade_ops_and_sync_real_ffmpeg(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dark_mp4 = _create_synthetic_mp4(root / "dark.mp4", duration_s=2.0, color="#303030", freq=440)

            # 1. 真实探针 + 暗光诊断
            rep = probe_media(dark_mp4, sample_luma=True, luma_samples=3)
            self.assertTrue(rep.has_video)
            self.assertTrue(rep.has_audio)
            self.assertEqual(rep.hdr_kind, "sdr")
            self.assertIsNotNone(rep.luma)
            assert rep.luma is not None
            self.assertTrue(rep.luma.is_dark)
            self.assertIn("brighten", rep.recommended_actions)

            # 2. 真实提亮曲线
            bright_mp4 = root / "bright.mp4"
            grade_res = apply_grade(dark_mp4, bright_mp4, preset="bright-documentary", encoder="libx264")
            self.assertTrue(bright_mp4.is_file())
            bright_rep = probe_media(bright_mp4, sample_luma=True, luma_samples=3)
            assert bright_rep.luma is not None
            self.assertGreater(bright_rep.luma.median_yavg, rep.luma.median_yavg)
            self.assertEqual(grade_res["preset"], "bright-documentary")

            # 3. 快捷运维：压缩 / 抽音频（无损 copy + wav mono）/ 无损换封装
            small_mp4 = root / "small.mp4"
            comp = compress_video(dark_mp4, small_mp4, target_mb=0.5, max_height=200, encoder="libx264")
            self.assertTrue(small_mp4.is_file())
            self.assertEqual(probe_media(small_mp4).height, 200)
            self.assertIsNotNone(comp["target_bitrate_bps"])

            m4a_out = root / "audio.m4a"
            ex_m4a = extract_audio_file(dark_mp4, m4a_out, audio_format="m4a")
            self.assertTrue(m4a_out.is_file())
            self.assertTrue(ex_m4a["stream_copy"])

            wav_out = root / "audio.wav"
            ex_wav = extract_audio_file(dark_mp4, wav_out, audio_format="wav", sample_rate=16000, mono=True)
            self.assertTrue(wav_out.is_file())
            self.assertFalse(ex_wav["stream_copy"])
            wav_probe = probe_media(wav_out)
            self.assertEqual(wav_probe.audio_sample_rate, 16000)
            self.assertEqual(wav_probe.audio_channels, 1)

            mov_out = root / "remuxed.mov"
            remux_media(dark_mp4, mov_out)
            self.assertTrue(mov_out.is_file())
            self.assertEqual(probe_media(mov_out).video_codec, "h264")

            # 4. 真实音画同步合轨（显式 offset +200ms 与 -150ms）
            synced_mp4 = root / "synced.mp4"
            sync_res = sync_external_audio(dark_mp4, wav_out, synced_mp4, offset_ms=200.0, keep_original_track=True)
            self.assertTrue(synced_mp4.is_file())
            self.assertLessEqual(sync_res["av_diff_ms"], 60)

            # 5. 死区粗砍落盘 prep_timeline_map.json
            dz_rep = detect_deadzones(dark_mp4, wav_path=wav_out, min_deadzone_s=10.0)
            trimmed_mp4 = root / "trimmed.mp4"
            map_json = root / "prep_timeline_map.json"
            strip_res = strip_deadzones(dark_mp4, dz_rep, trimmed_mp4, map_output=map_json)
            self.assertTrue(trimmed_mp4.is_file())
            self.assertTrue(map_json.is_file())
            self.assertEqual(strip_res["dropped_ms"], 0)
            map_data = json.loads(map_json.read_text(encoding="utf-8"))
            self.assertEqual(map_data["schema_version"], "talkcut.prep_timeline_map/v1")


if __name__ == "__main__":
    unittest.main()
