"""多机位色彩匹配、分段并行 FFmpeg 渲染、离线审看 HTML 与独立真值合成夹具端到端测试（零 FFmpeg Mock）。"""

from __future__ import annotations

import array
import copy
import json
import math
import re
import shutil
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

from cutpoint_lab.contracts import (
    SCHEMA_HANDOFF,
    SCHEMA_MULTICAM_PLAN,
    SCHEMA_MULTICAM_SYNC,
    canonical_sha256,
    file_sha256,
    read_json,
    validate_contract,
)
from cutpoint_lab.models import Transcript, TranscriptSegment, TranscriptToken
from cutpoint_lab.multicam.color import (
    ColorMatchConfig,
    build_camera_color_filters,
    measure_camera_signalstats,
)
from cutpoint_lab.multicam.renderer import (
    MulticamPrivacyBlockError,
    MulticamRenderError,
    _coerce_transcript,
    _group_audio_extraction_windows,
    _media_fingerprint,
    _project_and_sanitize_transcript,
    render_multicam_video,
)
from cutpoint_lab.multicam.review_html import render_multicam_review_html
from cutpoint_lab.multicam.synth import (
    CONTAMINATION_FREQS_HZ,
    generate_synthetic_multicam_fixture,
    measure_tone_energy_ratio,
)
from cutpoint_lab.multicam.timebase import clamp_source_window, session_to_source_ms
from cutpoint_lab.prep.probe import probe_media, resolve_media_tool


def _build_sync_manifest_from_truth(truth: dict[str, Any], *, project_id: str = "demo_podcast") -> dict[str, Any]:
    """根据 `truth.json` 构造通过 `SCHEMA_MULTICAM_SYNC` 强校验的同步清单。"""

    angles: list[dict[str, Any]] = []
    for cam_id in ("cam_a", "cam_b", "cam_c"):
        cam = truth["cameras"][cam_id]
        clips: list[dict[str, Any]] = []
        for clip in cam["clips"]:
            clips.append(
                {
                    "clip_id": clip["clip_id"],
                    "path": clip["path"],
                    "source_duration_ms": int(clip["source_duration_ms"]),
                    "offset_us": int(clip["offset_us"]),
                    "session_start_ms": int(clip["session_start_ms"]),
                    "session_end_ms": int(clip["session_end_ms"]),
                    "reliable": True,
                    "anchors": [
                        {
                            "session_ms": max(0, int(clip["session_start_ms"]) + 500),
                            "source_ms": max(0, 500 if int(clip["session_start_ms"]) >= 0 else abs(int(clip["session_start_ms"])) + 500),
                            "offset_us": int(clip["offset_us"]),
                            "reliable": True,
                        }
                    ],
                }
            )
        angles.append(
            {
                "camera_id": cam_id,
                "role": cam["role"],
                "clips": clips,
            }
        )

    sync_manifest: dict[str, Any] = {
        "schema_version": SCHEMA_MULTICAM_SYNC,
        "project_id": project_id,
        "topology": "iso_mics",
        "master_clock": {
            "reference_audio_path": truth["audio"]["master_mix"],
            "sample_rate": int(truth["sample_rate"]),
            "fps_num": int(truth["fps"]),
            "fps_den": 1,
            "session_duration_ms": int(truth["duration_ms"]),
        },
        "angles": angles,
        "audio_routing": {
            "camera_audio_policy": "mute_all_camera_tracks",
            "program_tracks": [
                {
                    "track_id": "mic_host",
                    "path": truth["audio"]["mic_host"],
                    "offset_us": 0,
                    "role": "host",
                },
                {
                    "track_id": "mic_guest",
                    "path": truth["audio"]["mic_guest"],
                    "offset_us": 0,
                    "role": "guest",
                },
            ],
        },
    }
    return sync_manifest


def _make_piece_for_camera(
    sync_manifest: dict[str, Any],
    camera_id: str,
    *,
    output_start_ms: int,
    output_end_ms: int,
    session_start_ms: int,
    session_end_ms: int,
) -> dict[str, Any]:
    """将 session 区间精确映射为目标机位的物理片段源坐标。"""

    angle = next(a for a in sync_manifest["angles"] if a["camera_id"] == camera_id)
    clip = angle["clips"][0]
    raw_src_s, _ = session_to_source_ms(clip, session_start_ms)
    dur_ms = max(1, session_end_ms - session_start_ms)
    src_s, src_e = clamp_source_window(raw_src_s, dur_ms, int(clip["source_duration_ms"]))
    return {
        "clip_id": clip["clip_id"],
        "media_path": clip["path"],
        "output_start_ms": int(output_start_ms),
        "output_end_ms": int(output_end_ms),
        "source_start_ms": int(src_s),
        "source_end_ms": int(src_e),
        "session_start_ms": int(session_start_ms),
        "session_end_ms": int(session_end_ms),
    }


def _build_plan_from_sync(
    sync_manifest: dict[str, Any],
    *,
    shot_specs: list[tuple[str, int, int, str, str]],
    redaction_zones: list[dict[str, Any]] | None = None,
    package_mode: str = "trusted-edit",
    cut_name: str = "main",
) -> dict[str, Any]:
    """根据 `(camera_id, start_ms, end_ms, cut_type, reason)` 列表构造合法 `multicam_plan`。"""

    sync_sha = canonical_sha256(sync_manifest, strip_volatile=True)
    shots: list[dict[str, Any]] = []
    for idx, (cam_id, s_ms, e_ms, cut_type, reason) in enumerate(shot_specs):
        piece = _make_piece_for_camera(
            sync_manifest,
            cam_id,
            output_start_ms=s_ms,
            output_end_ms=e_ms,
            session_start_ms=s_ms,
            session_end_ms=e_ms,
        )
        shots.append(
            {
                "shot_id": f"shot_{idx:03d}",
                "camera_id": cam_id,
                "output_start_ms": s_ms,
                "output_end_ms": e_ms,
                "sync_mode": "locked",
                "cut_type": cut_type,
                "locked_by_human": idx == 0,
                "reason_text": reason,
                "pieces": [piece],
            }
        )

    plan: dict[str, Any] = {
        "schema_version": SCHEMA_MULTICAM_PLAN,
        "project_id": sync_manifest["project_id"],
        "cut_name": cut_name,
        "sync_manifest_sha256": sync_sha,
        "fps_num": int(sync_manifest["master_clock"]["fps_num"]),
        "fps_den": int(sync_manifest["master_clock"]["fps_den"]),
        "output_duration_ms": int(shot_specs[-1][2]),
        "target_size": [320, 180],
        "package_mode": package_mode,
        "source_spans": [{"start_ms": 0, "end_ms": int(shot_specs[-1][2])}],
        "redaction_zones": redaction_zones or [],
        "shots": shots,
        "markers": [
            {
                "name": "开场定场",
                "output_start_ms": 0,
                "duration_ms": 500,
                "color": "BLUE",
            }
        ],
    }
    return plan


def _write_warm_cube_lut(path: Path) -> Path:
    """生成一个合法的 2×2×2 轻量暖色 `.cube` 3D LUT 文件。"""

    lines = [
        'TITLE "TalkCut Test Warm LUT"',
        "LUT_3D_SIZE 2",
        "DOMAIN_MIN 0.0 0.0 0.0",
        "DOMAIN_MAX 1.0 1.0 1.0",
        # (R, G, B) 按 R 变化最快、B 最慢顺序排列
        "0.0000 0.0000 0.0000",
        "1.0000 0.0200 0.0000",
        "0.0200 1.0000 0.0000",
        "1.0000 1.0000 0.0000",
        "0.0000 0.0000 0.9400",
        "1.0000 0.0200 0.9400",
        "0.0200 1.0000 0.9400",
        "1.0000 1.0000 0.9600",
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _measure_window_rms(media_path: Path, start_s: float, duration_s: float) -> float:
    """用纯 FFmpeg 提取指定时间窗 16kHz 单声道 PCM 并计算归一化 RMS 振幅。"""

    ffmpeg = resolve_media_tool("ffmpeg")
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-ss",
        f"{start_s:.3f}",
        "-t",
        f"{duration_s:.3f}",
        "-i",
        str(media_path),
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-f",
        "s16le",
        "pipe:1",
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.decode("utf-8", errors="replace"))
    arr = array.array("h")
    arr.frombytes(proc.stdout)
    if struct.pack("=h", 1) != struct.pack("<h", 1):
        arr.byteswap()
    if not arr:
        return 0.0
    mean_sq = sum((s / 32768.0) ** 2 for s in arr) / float(len(arr))
    return math.sqrt(mean_sq)


def _extract_rgb_frame(media_path: Path, timestamp_s: float) -> bytes:
    """用纯 FFmpeg 提取指定时间戳的单帧原始 RGB24 字节流。"""

    ffmpeg = resolve_media_tool("ffmpeg")
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-ss",
        f"{timestamp_s:.3f}",
        "-i",
        str(media_path),
        "-frames:v",
        "1",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "pipe:1",
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
    if proc.returncode != 0 or not proc.stdout:
        raise RuntimeError(proc.stderr.decode("utf-8", errors="replace"))
    return proc.stdout


def _mean_abs_pixel_diff(frame_a: bytes, frame_b: bytes) -> float:
    assert len(frame_a) == len(frame_b) and len(frame_a) > 0
    return sum(abs(x - y) for x, y in zip(frame_a, frame_b)) / float(len(frame_a))


def _parse_srt_cues_ms(srt_text: str) -> list[tuple[int, int, str]]:
    """解析 SRT 文本为 `(start_ms, end_ms, text)` 列表。"""

    tc_re = re.compile(
        r"(\d{2}):(\d{2}):(\d{2}),(\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2}),(\d{3})"
    )
    cues: list[tuple[int, int, str]] = []
    blocks = re.split(r"\r?\n\r?\n+", srt_text.strip())
    for block in blocks:
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if len(lines) < 3:
            continue
        m = tc_re.search(lines[1])
        if not m:
            continue
        h1, m1, s1, ms1, h2, m2, s2, ms2 = (int(g) for g in m.groups())
        start_ms = ((h1 * 60 + m1) * 60 + s1) * 1000 + ms1
        end_ms = ((h2 * 60 + m2) * 60 + s2) * 1000 + ms2
        cues.append((start_ms, end_ms, "\n".join(lines[2:])))
    return cues


class MulticamRenderE2ETests(unittest.TestCase):
    _tmp_ctx: tempfile.TemporaryDirectory[str]
    _root: Path
    _truth: dict[str, Any]
    _sync_manifest: dict[str, Any]
    _base_shots: list[tuple[str, int, int, str, str]]

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp_ctx = tempfile.TemporaryDirectory(prefix="talkcut_mc_e2e_")
        cls._root = Path(cls._tmp_ctx.name)
        cls._truth = generate_synthetic_multicam_fixture(
            cls._root / "fixture",
            duration_s=8.0,
            fps=25,
            width=320,
            height=180,
            offsets_ms={"cam_a": 0, "cam_b": 600, "cam_c": -400},
            include_color_shift=True,
            include_camera_contamination=True,
            seed=42,
        )
        cls._sync_manifest = _build_sync_manifest_from_truth(cls._truth)
        cls._base_shots = [
            ("cam_c", 0, 1500, "establish", "开场全景建立空间关系"),
            ("cam_a", 1500, 3200, "speaker", "主持人主讲切近景"),
            ("cam_b", 3200, 5000, "speaker", "嘉宾接话切反打"),
            ("cam_c", 5000, 6500, "jumpcut_wide", "精剪跳切切全景遮罩"),
            ("cam_a", 6500, 8000, "closing_wide", "收尾回到主持人"),
        ]

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp_ctx.cleanup()

    def test_01_synth_fixture_oracle_and_split_gap(self) -> None:
        truth_path = Path(self._truth["truth_path"])
        self.assertTrue(truth_path.is_file())
        self.assertEqual(len(self._truth["speaker_turns"]), 5)

        # 验证三路相机原片确实携带各自的污染指纹（4200 / 4600 / 5000 Hz）
        for cam_id, freq_hz in CONTAMINATION_FREQS_HZ.items():
            clip_path = Path(self._truth["cameras"][cam_id]["clips"][0]["path"])
            ratio = measure_tone_energy_ratio(clip_path, freq_hz)
            self.assertGreater(
                ratio,
                0.02,
                f"合成机位 {cam_id} 应显著包含 {freq_hz}Hz 脏音指纹，实测占比={ratio:.5f}",
            )

        # 验证独立主麦与干净母带完全不包含任何相机污染频率
        for audio_key in ("mic_host", "mic_guest", "master_mix"):
            wav_path = Path(self._truth["audio"][audio_key])
            for freq_hz in CONTAMINATION_FREQS_HZ.values():
                ratio = measure_tone_energy_ratio(wav_path, freq_hz)
                self.assertLess(
                    ratio,
                    0.005,
                    f"干净音频 {audio_key} 不应含 {freq_hz}Hz 脏音，实测占比={ratio:.5f}",
                )

        # 验证 include_split_gap=True 生成真实的双分卷与 2s 断档
        gap_truth = generate_synthetic_multicam_fixture(
            self._root / "fixture_gap",
            duration_s=8.0,
            fps=25,
            width=160,
            height=90,
            offsets_ms={"cam_a": 0, "cam_b": 400, "cam_c": -300},
            include_split_gap=True,
            include_camera_contamination=False,
            seed=99,
        )
        cam_b_clips = gap_truth["cameras"]["cam_b"]["clips"]
        self.assertEqual(len(cam_b_clips), 2)
        self.assertTrue(Path(cam_b_clips[0]["path"]).is_file())
        self.assertTrue(Path(cam_b_clips[1]["path"]).is_file())
        self.assertEqual(len(gap_truth["gaps"]), 1)
        self.assertAlmostEqual(gap_truth["gaps"][0]["duration_ms"], 2000, delta=50)

    def test_02_render_e2e_zero_contamination_and_duration(self) -> None:
        self.assertEqual(validate_contract(self._sync_manifest, SCHEMA_MULTICAM_SYNC), [])
        plan = _build_plan_from_sync(self._sync_manifest, shot_specs=self._base_shots)
        self.assertEqual(validate_contract(plan, SCHEMA_MULTICAM_PLAN), [])

        out_mp4 = self._root / "out_basic.mp4"
        cache_dir = self._root / "cache_basic"
        result = render_multicam_video(
            self._sync_manifest,
            plan,
            out_mp4,
            encoder="libx264",
            jobs=2,
            cache_dir=cache_dir,
        )

        self.assertTrue(out_mp4.is_file())
        self.assertEqual(result["piece_count"], 5)
        self.assertEqual(result["cache_hits"], 0)
        self.assertEqual(result["cache_misses"], 5)
        self.assertEqual(result["encoder_used"], "libx264")
        self.assertTrue(result["audio_master_pcm_sha256"])

        probe = probe_media(out_mp4)
        self.assertTrue(probe.has_video)
        self.assertTrue(probe.has_audio)
        self.assertEqual((probe.width, probe.height), (320, 180))
        self.assertLessEqual(abs(probe.duration_ms - 8000), 150)

        # Codex Oracle：成片音频中 4200 / 4600 / 5000 Hz 相机污染指纹必须彻底消失
        for cam_id, freq_hz in CONTAMINATION_FREQS_HZ.items():
            ratio = measure_tone_energy_ratio(out_mp4, freq_hz)
            self.assertLess(
                ratio,
                0.005,
                f"成片音频检测到 {cam_id} ({freq_hz}Hz) 相机脏音泄漏！占比={ratio:.5f}",
            )

    def test_03_camera_swap_reuses_cache_and_master_audio_bit_identical(self) -> None:
        cache_dir = self._root / "cache_reuse"
        plan1 = _build_plan_from_sync(self._sync_manifest, shot_specs=self._base_shots)
        res1 = render_multicam_video(
            self._sync_manifest,
            plan1,
            self._root / "out_run1.mp4",
            encoder="libx264",
            jobs=2,
            cache_dir=cache_dir,
        )
        self.assertEqual(res1["cache_hits"], 0)
        self.assertEqual(res1["cache_misses"], 5)

        # 改切 2 个镜头的机位，其余 3 个镜头保持不变
        swapped_shots = list(self._base_shots)
        swapped_shots[1] = ("cam_b", 1500, 3200, "manual_override", "人工改为嘉宾反应")
        swapped_shots[4] = ("cam_c", 6500, 8000, "manual_override", "人工改为全景收尾")
        plan2 = _build_plan_from_sync(self._sync_manifest, shot_specs=swapped_shots)
        self.assertEqual(validate_contract(plan2, SCHEMA_MULTICAM_PLAN), [])

        res2 = render_multicam_video(
            self._sync_manifest,
            plan2,
            self._root / "out_run2.mp4",
            encoder="libx264",
            jobs=2,
            cache_dir=cache_dir,
        )

        self.assertEqual(res2["cache_hits"], 3)
        self.assertEqual(res2["cache_misses"], 2)
        self.assertEqual(
            res1["audio_master_pcm_sha256"],
            res2["audio_master_pcm_sha256"],
            "换机位重渲后锁死母带 PCM SHA-256 必须比特级完全一致！",
        )

    def test_04_color_modes_off_lut_match_and_black_frame_safety(self) -> None:
        # 1) off 模式：零开销跳过
        off_report = build_camera_color_filters(self._sync_manifest, ColorMatchConfig(mode="off"))
        for cam_id in ("cam_a", "cam_b", "cam_c"):
            self.assertEqual(off_report[cam_id]["status"], "skipped")
            self.assertEqual(off_report[cam_id]["vf"], "")

        # 2) lut 模式：加载自定义 .cube 并计算哈希
        roi_stats = measure_camera_signalstats(
            self._truth["cameras"]["cam_a"]["clips"][0]["path"],
            roi=(16, 16, 120, 80),
        )
        self.assertGreater(roi_stats["valid_samples"], 0)
        self.assertIsNotNone(roi_stats["yavg"])

        cube_path = _write_warm_cube_lut(self._root / "warm_test.cube")
        lut_report = build_camera_color_filters(
            self._sync_manifest,
            ColorMatchConfig(mode="lut", camera_luts={"cam_b": str(cube_path)}),
        )
        self.assertEqual(lut_report["cam_b"]["status"], "applied")
        self.assertIn("lut3d=file='", lut_report["cam_b"]["vf"])
        self.assertIsNotNone(lut_report["cam_b"]["lut_sha256"])
        self.assertEqual(lut_report["cam_a"]["status"], "skipped")

        # 3) match 模式：色偏合成素材上输出受肤色安全钳位保护的 eq + colorbalance，且真渲染通过
        match_cfg = ColorMatchConfig(
            mode="match",
            reference_camera_id="cam_a",
            camera_luts={"cam_b": str(cube_path)},
        )
        match_report = build_camera_color_filters(self._sync_manifest, match_cfg)
        for cam_id in ("cam_b", "cam_c"):
            entry = match_report[cam_id]
            self.assertEqual(entry["status"], "applied")
            params = entry["params"]
            self.assertGreaterEqual(params["brightness"], -0.12)
            self.assertLessEqual(params["brightness"], 0.12)
            self.assertGreaterEqual(params["contrast"], 0.88)
            self.assertLessEqual(params["contrast"], 1.15)
            self.assertGreaterEqual(params["rs"], -0.08)
            self.assertLessEqual(params["rs"], 0.08)
            self.assertGreaterEqual(params["bs"], -0.08)
            self.assertLessEqual(params["bs"], 0.08)
            self.assertTrue("eq=" in entry["vf"] or "colorbalance=" in entry["vf"])

        plan = _build_plan_from_sync(self._sync_manifest, shot_specs=self._base_shots)
        colored_mp4 = self._root / "out_colored.mp4"
        res = render_multicam_video(
            self._sync_manifest,
            plan,
            colored_mp4,
            color_config=match_cfg,
            encoder="libx264",
            jobs=2,
        )
        self.assertTrue(colored_mp4.is_file())
        self.assertEqual(res["color_report"]["cam_b"]["status"], "applied")
        self.assertTrue(probe_media(colored_mp4).has_video)

        # 4) 纯黑素材安全保护：valid_samples == 0 -> status="insufficient_reference" 且 vf == ""
        black_mp4 = self._root / "pure_black.mp4"
        ffmpeg = resolve_media_tool("ffmpeg")
        subprocess.run(
            [
                ffmpeg,
                "-hide_banner",
                "-nostdin",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "color=c=black:s=160x90:r=25:d=1.0",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-pix_fmt",
                "yuv420p",
                str(black_mp4),
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        black_stats = measure_camera_signalstats(black_mp4)
        self.assertEqual(black_stats["valid_samples"], 0)

        black_sync = copy.deepcopy(self._sync_manifest)
        black_sync["angles"][1]["clips"][0]["path"] = str(black_mp4)
        black_report = build_camera_color_filters(
            black_sync,
            ColorMatchConfig(mode="match", reference_camera_id="cam_a"),
        )
        self.assertEqual(black_report["cam_b"]["status"], "insufficient_reference")
        self.assertEqual(black_report["cam_b"]["vf"], "")

    def test_05_privacy_gate_and_confirmed_sanitized_redaction(self) -> None:
        # 1) 未裁决 pending 脱敏区在 publish 与 sanitized 模式下必须硬拦截（exit_code == 3）
        pending_zones = [
            {
                "zone_id": "rz_pending_1",
                "session_start_ms": 2000,
                "session_end_ms": 4000,
                "status": "pending",
                "action": "mute",
                "forbid_reaction_reuse": True,
                "reason": "疑似提及未公开手机号",
            }
        ]
        pending_plan = _build_plan_from_sync(
            self._sync_manifest,
            shot_specs=self._base_shots,
            redaction_zones=pending_zones,
            package_mode="trusted-edit",
        )
        self.assertEqual(validate_contract(pending_plan, SCHEMA_MULTICAM_PLAN), [])

        with self.assertRaises(MulticamPrivacyBlockError) as cm_pub:
            render_multicam_video(
                self._sync_manifest,
                pending_plan,
                self._root / "blocked_pub.mp4",
                purpose="publish",
                encoder="libx264",
            )
        self.assertEqual(cm_pub.exception.exit_code, 3)

        with self.assertRaises(MulticamPrivacyBlockError) as cm_san:
            render_multicam_video(
                self._sync_manifest,
                pending_plan,
                self._root / "blocked_san.mp4",
                purpose="preview",
                package_mode="sanitized",
                encoder="libx264",
            )
        self.assertEqual(cm_san.exception.exit_code, 3)

        # 2) 已确认 mute + mask 脱敏区在 sanitized + publish 下正常出片且目标窗口彻底静音
        confirmed_zones = [
            {
                "zone_id": "rz_mute_1",
                "session_start_ms": 1800,
                "session_end_ms": 4200,
                "status": "confirmed",
                "action": "mute",
                "forbid_reaction_reuse": True,
                "reason": "确认静音商业机密",
            },
            {
                "zone_id": "rz_mask_1",
                "session_start_ms": 1800,
                "session_end_ms": 4200,
                "status": "confirmed",
                "action": "mask",
                "forbid_reaction_reuse": True,
                "reason": "确认画面模糊",
            },
        ]
        sanitized_plan = _build_plan_from_sync(
            self._sync_manifest,
            shot_specs=self._base_shots,
            redaction_zones=confirmed_zones,
            package_mode="sanitized",
        )
        self.assertEqual(validate_contract(sanitized_plan, SCHEMA_MULTICAM_PLAN), [])

        sanitized_mp4 = self._root / "out_sanitized.mp4"
        res = render_multicam_video(
            self._sync_manifest,
            sanitized_plan,
            sanitized_mp4,
            purpose="publish",
            package_mode="sanitized",
            encoder="libx264",
            jobs=2,
        )
        self.assertTrue(sanitized_mp4.is_file())
        self.assertGreater(res["duration_ms"], 7000)

        # 核验被静音区间（2.1s–3.9s）RMS 近似为 0，而未静音区间（5.2s–6.8s）保留正常语音能量
        muted_rms = _measure_window_rms(sanitized_mp4, 2.1, 1.8)
        normal_rms = _measure_window_rms(sanitized_mp4, 5.2, 1.6)
        self.assertLess(muted_rms, 0.005, f"脱敏静音窗口应近乎静音，实测 RMS={muted_rms:.5f}")
        self.assertGreater(normal_rms, 0.03, f"非脱敏窗口应保持清晰语音，实测 RMS={normal_rms:.5f}")

    def test_06_compatible_handoff_and_retimed_srt(self) -> None:
        plan = _build_plan_from_sync(self._sync_manifest, shot_specs=self._base_shots)
        transcript = Transcript(
            segments=[
                TranscriptSegment(id="seg_0", start_ms=200, end_ms=2800, text="欢迎来到多机位播客测试。"),
                TranscriptSegment(id="seg_1", start_ms=3300, end_ms=7600, text="我们今天聊聊音画锁死与无损交付。"),
            ],
            selected_segment_ids=["seg_0", "seg_1"],
            duration_ms=8000,
        )

        out_dir = self._root / "handoff_delivery"
        out_mp4 = out_dir / "edited.mp4"
        out_srt = out_dir / "edited.srt"
        handoff_path = out_dir / "handoff.json"

        res = render_multicam_video(
            self._sync_manifest,
            plan,
            out_mp4,
            output_srt=out_srt,
            handoff_out=handoff_path,
            transcript=transcript,
            encoder="libx264",
            jobs=2,
        )

        self.assertEqual(res["output_srt"], str(out_srt))
        self.assertEqual(res["handoff_path"], str(handoff_path))
        self.assertTrue(out_srt.is_file())
        srt_text = out_srt.read_text(encoding="utf-8")
        self.assertIn("欢迎来到多机位播客测试。", srt_text)
        self.assertIn("我们今天聊聊音画锁死与无损交付。", srt_text)

        handoff = read_json(handoff_path)
        self.assertEqual(validate_contract(handoff, SCHEMA_HANDOFF), [])
        self.assertEqual(handoff["provenance_mode"], "flattened_compat")
        self.assertIs(handoff["picture_locked"], True)
        self.assertIs(handoff["x_multicam"]["picture_locked"], True)
        self.assertEqual(handoff["x_multicam"]["package_mode"], "trusted-edit")
        self.assertEqual(handoff["x_multicam"]["sync_manifest_sha256"], plan["sync_manifest_sha256"])
        self.assertTrue(handoff["x_multicam"]["multicam_plan_sha256"])

    def test_07_review_html_zero_cdn_and_controls(self) -> None:
        plan = _build_plan_from_sync(
            self._sync_manifest,
            shot_specs=self._base_shots,
            redaction_zones=[
                {
                    "zone_id": "rz_html_1",
                    "session_start_ms": 3300,
                    "session_end_ms": 4800,
                    "status": "pending",
                    "action": "mute",
                    "forbid_reaction_reuse": True,
                    "reason": "待审敏感人名",
                }
            ],
        )
        html_path = self._root / "multicam_review.html"
        rendered = render_multicam_review_html(plan, out_path=html_path, title="测试多机位审看台")

        self.assertTrue(html_path.is_file())
        self.assertEqual(html_path.read_text(encoding="utf-8"), rendered)
        self.assertIn('<style data-source="studio-tokens">', rendered)
        self.assertIn("测试多机位审看台", rendered)

        # 零外链 CDN 硬校验（剔除标准内联 SVG 命名空间 URI 后不得存在任何 http/https URL）
        scrubbed = rendered.replace("http://www.w3.org/2000/svg", "")
        self.assertIsNone(re.search(r"https?://", scrubbed), "离线审看 HTML 不得包含任何外部 CDN 或网络链接")
        self.assertNotIn("@import", rendered)

        # 必备交互元素与审看模块校验
        self.assertIn('data-action="set-cam"', rendered)
        self.assertIn('data-action="toggle-lock"', rendered)
        self.assertIn('data-filter="jumpcut"', rendered)
        self.assertIn('data-filter="redaction"', rendered)
        self.assertIn('data-filter="locked"', rendered)
        self.assertIn("talkcut.multicam_overrides/v1", rendered)
        self.assertIn("overrides.json", rendered)
        self.assertIn("pe multicam override --from-file overrides.json", rendered)
        self.assertNotIn('a.download = "multicam_plan.json"', rendered)
        self.assertIn("rz_html_1", rendered)
        self.assertIn("待审敏感人名", rendered)
        self.assertIn("shot_003", rendered)
        self.assertIn("jumpcut_wide", rendered)

    def test_08_iso_track_positive_and_negative_offsets(self) -> None:
        offset_sync = copy.deepcopy(self._sync_manifest)
        offset_sync["audio_routing"]["program_tracks"][0]["offset_us"] = 200_000
        offset_sync["audio_routing"]["program_tracks"][1]["offset_us"] = -150_000
        self.assertEqual(validate_contract(offset_sync, SCHEMA_MULTICAM_SYNC), [])

        plan = _build_plan_from_sync(offset_sync, shot_specs=self._base_shots[:2])
        self.assertEqual(validate_contract(plan, SCHEMA_MULTICAM_PLAN), [])
        out_mp4 = self._root / "out_iso_offsets.mp4"
        res = render_multicam_video(
            offset_sync,
            plan,
            out_mp4,
            encoder="libx264",
            jobs=2,
        )
        self.assertTrue(out_mp4.is_file())
        probe = probe_media(out_mp4)
        self.assertTrue(probe.has_video and probe.has_audio)
        self.assertLessEqual(abs(probe.duration_ms - 3200), 150)
        self.assertTrue(res["audio_master_pcm_sha256"])

    def test_09_nonzero_source_start_local_boxblur_pixel_verified(self) -> None:
        """P0 #4 真实像素回归测试：source_start_ms=3000 片段的局部 [500,1500) mask 必须真模糊，区间外保持原样。"""

        ffmpeg = resolve_media_tool("ffmpeg")
        box_dir = self._root / "p0_4_blur"
        box_dir.mkdir(parents=True, exist_ok=True)
        pattern_mp4 = box_dir / "pattern_cam.mp4"
        tone_wav = box_dir / "master_tone.wav"

        # 构造 8s 锐利高对比色块测试视频（黑底亮白/红高反差几何图形，模糊前后像素差极大）
        subprocess.run(
            [
                ffmpeg,
                "-hide_banner",
                "-nostdin",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "color=c=black:s=320x180:r=25:d=8.0",
                "-vf",
                (
                    "drawbox=x=80:y=30:w=160:h=120:color=white:t=fill,"
                    "drawbox=x=120:y=55:w=80:h=70:color=red:t=fill"
                ),
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-g",
                "50",
                "-pix_fmt",
                "yuv420p",
                str(pattern_mp4),
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        subprocess.run(
            [
                ffmpeg,
                "-hide_banner",
                "-nostdin",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:sample_rate=48000:duration=8.0",
                "-ac",
                "2",
                "-c:a",
                "pcm_s16le",
                str(tone_wav),
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        sync = {
            "schema_version": SCHEMA_MULTICAM_SYNC,
            "project_id": "blur_clock_test",
            "topology": "iso_mics",
            "master_clock": {
                "reference_audio_path": str(tone_wav),
                "sample_rate": 48000,
                "fps_num": 25,
                "fps_den": 1,
                "session_duration_ms": 8000,
            },
            "angles": [
                {
                    "camera_id": "cam_a",
                    "role": "host",
                    "clips": [
                        {
                            "clip_id": "clip_pattern_a",
                            "path": str(pattern_mp4),
                            "source_duration_ms": 8000,
                            "offset_us": 0,
                            "session_start_ms": 0,
                            "session_end_ms": 8000,
                            "reliable": True,
                        }
                    ],
                }
            ],
            "audio_routing": {
                "camera_audio_policy": "mute_all_camera_tracks",
                "program_tracks": [
                    {
                        "track_id": "mic_main",
                        "path": str(tone_wav),
                        "offset_us": 0,
                        "role": "host",
                    }
                ],
            },
        }
        self.assertEqual(validate_contract(sync, SCHEMA_MULTICAM_SYNC), [])
        sync_sha = canonical_sha256(sync, strip_volatile=True)

        def _make_blur_plan(with_mask: bool) -> dict[str, Any]:
            zones: list[dict[str, Any]] = []
            if with_mask:
                # 片段位于 session [3000, 6000) -> 局部 [500, 1500) 即 session [3500, 4500)
                zones.append(
                    {
                        "zone_id": "rz_local_mask",
                        "session_start_ms": 3500,
                        "session_end_ms": 4500,
                        "status": "confirmed",
                        "action": "mask",
                        "forbid_reaction_reuse": True,
                        "reason": "局部画面打码",
                    }
                )
            return {
                "schema_version": SCHEMA_MULTICAM_PLAN,
                "project_id": "blur_clock_test",
                "cut_name": "main",
                "sync_manifest_sha256": sync_sha,
                "fps_num": 25,
                "fps_den": 1,
                "output_duration_ms": 3000,
                "target_size": [320, 180],
                "package_mode": "sanitized" if with_mask else "trusted-edit",
                "source_spans": [
                    {
                        "session_start_ms": 3000,
                        "session_end_ms": 6000,
                        "output_start_ms": 0,
                        "output_end_ms": 3000,
                        "speed": 1.0,
                    }
                ],
                "redaction_zones": zones,
                "shots": [
                    {
                        "shot_id": "shot_001",
                        "camera_id": "cam_a",
                        "output_start_ms": 0,
                        "output_end_ms": 3000,
                        "sync_mode": "locked",
                        "cut_type": "speaker",
                        "locked_by_human": False,
                        "reason_text": "非零起点测试片段",
                        "pieces": [
                            {
                                "clip_id": "clip_pattern_a",
                                "media_path": str(pattern_mp4),
                                "output_start_ms": 0,
                                "output_end_ms": 3000,
                                "source_start_ms": 3000,
                                "source_end_ms": 6000,
                                "session_start_ms": 3000,
                                "session_end_ms": 6000,
                            }
                        ],
                    }
                ],
            }

        clean_mp4 = box_dir / "out_clean.mp4"
        masked_mp4 = box_dir / "out_masked.mp4"
        render_multicam_video(sync, _make_blur_plan(False), clean_mp4, encoder="libx264", jobs=1)
        render_multicam_video(
            sync,
            _make_blur_plan(True),
            masked_mp4,
            purpose="publish",
            package_mode="sanitized",
            encoder="libx264",
            jobs=1,
        )

        # t=1.0s 严格落于局部 [0.5, 1.5] 红区内 -> 必须真实发生像素模糊（显著差异）
        clean_in = _extract_rgb_frame(clean_mp4, 1.0)
        masked_in = _extract_rgb_frame(masked_mp4, 1.0)
        mad_in = _mean_abs_pixel_diff(clean_in, masked_in)
        self.assertGreater(
            mad_in,
            15.0,
            f"t=1.0s 处于局部打码窗 [0.5,1.5] 内，但像素均值差仅 {mad_in:.2f}（疑似 boxblur 时钟未归零！）",
        )

        # t=2.5s 处于打码窗外 -> 像素应几乎完全一致
        clean_out = _extract_rgb_frame(clean_mp4, 2.5)
        masked_out = _extract_rgb_frame(masked_mp4, 2.5)
        mad_out = _mean_abs_pixel_diff(clean_out, masked_out)
        self.assertLess(
            mad_out,
            2.5,
            f"t=2.5s 处于局部打码窗外，像素均值差应近乎 0，实测 {mad_out:.2f}",
        )

    def test_10_gap_black_preview_and_publish_block(self) -> None:
        """P0 #6 回归测试：全机位黑场缺口在 publish 必须报错拦截，在 preview 合成纯黑视频。"""

        plan = _build_plan_from_sync(self._sync_manifest, shot_specs=self._base_shots[:3])
        # 将中间镜头 [1500, 3200) 替换为显式全机位缺口黑场片
        gap_shot = plan["shots"][1]
        gap_shot["pieces"] = [
            {
                "clip_id": "__gap_black__",
                "media_path": "__black__",
                "is_gap_black": True,
                "output_start_ms": 1500,
                "output_end_ms": 3200,
                "source_start_ms": 0,
                "source_end_ms": 1700,
                "session_start_ms": 1500,
                "session_end_ms": 3200,
            }
        ]
        self.assertEqual(validate_contract(plan, SCHEMA_MULTICAM_PLAN), [])

        with self.assertRaises(MulticamRenderError) as cm_pub:
            render_multicam_video(
                self._sync_manifest,
                plan,
                self._root / "gap_blocked_publish.mp4",
                purpose="publish",
                encoder="libx264",
            )
        self.assertIn("缺口", str(cm_pub.exception))

        preview_mp4 = self._root / "gap_preview.mp4"
        res = render_multicam_video(
            self._sync_manifest,
            plan,
            preview_mp4,
            purpose="preview",
            encoder="libx264",
            jobs=2,
        )
        self.assertTrue(preview_mp4.is_file())
        probe = probe_media(preview_mp4)
        self.assertLessEqual(abs(probe.duration_ms - 5000), 180)
        self.assertEqual(res["piece_count"], 3)

        # 验证缺口中点 t=2.35s 画面确为纯黑
        gap_frame = _extract_rgb_frame(preview_mp4, 2.35)
        mean_luma = sum(gap_frame) / float(len(gap_frame))
        self.assertLess(mean_luma, 5.0, f"preview 缺口中点应为纯黑画面，实测均值={mean_luma:.2f}")

    def test_11_speed_audio_tail_burst_video_duration_and_srt_retime(self) -> None:
        """P1 #1 真实倍速回归测试：6s 源片段 @1.5x -> 4.0s，尾部 5.0-5.8s 语音能量落在 ~3.33-3.87s，SRT 终点 <= 4.1s。"""

        ffmpeg = resolve_media_tool("ffmpeg")
        spd_dir = self._root / "p1_1_speed"
        spd_dir.mkdir(parents=True, exist_ok=True)
        src_mp4 = spd_dir / "cam_speed.mp4"
        src_wav = spd_dir / "tail_burst.wav"

        subprocess.run(
            [
                ffmpeg,
                "-hide_banner",
                "-nostdin",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "testsrc=size=320x180:rate=25:duration=6.0",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-pix_fmt",
                "yuv420p",
                str(src_mp4),
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        # 6s 音频：0-5.0s 极低静音，5.0-5.8s 高能 800Hz 脉冲（若 1.0x 被截断于 4.0s 则该脉冲将彻底消失！）
        subprocess.run(
            [
                ffmpeg,
                "-hide_banner",
                "-nostdin",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "anullsrc=r=48000:cl=stereo:d=5.0",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=800:sample_rate=48000:duration=0.8",
                "-f",
                "lavfi",
                "-i",
                "anullsrc=r=48000:cl=stereo:d=0.2",
                "-filter_complex",
                "[1:a]aformat=channel_layouts=stereo,volume=0.8[b];[0:a][b][2:a]concat=n=3:v=0:a=1[out]",
                "-map",
                "[out]",
                "-ar",
                "48000",
                "-ac",
                "2",
                "-c:a",
                "pcm_s16le",
                str(src_wav),
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        sync = {
            "schema_version": SCHEMA_MULTICAM_SYNC,
            "project_id": "speed_retime_test",
            "topology": "iso_mics",
            "master_clock": {
                "reference_audio_path": str(src_wav),
                "sample_rate": 48000,
                "fps_num": 25,
                "fps_den": 1,
                "session_duration_ms": 6000,
            },
            "angles": [
                {
                    "camera_id": "cam_a",
                    "role": "host",
                    "clips": [
                        {
                            "clip_id": "clip_spd_a",
                            "path": str(src_mp4),
                            "source_duration_ms": 6000,
                            "offset_us": 0,
                            "session_start_ms": 0,
                            "session_end_ms": 6000,
                            "reliable": True,
                        }
                    ],
                }
            ],
            "audio_routing": {
                "camera_audio_policy": "mute_all_camera_tracks",
                "program_tracks": [
                    {
                        "track_id": "mic_host",
                        "path": str(src_wav),
                        "offset_us": 0,
                        "role": "host",
                    }
                ],
            },
        }
        sync_sha = canonical_sha256(sync, strip_volatile=True)
        plan = {
            "schema_version": SCHEMA_MULTICAM_PLAN,
            "project_id": "speed_retime_test",
            "cut_name": "fast_cut",
            "sync_manifest_sha256": sync_sha,
            "fps_num": 25,
            "fps_den": 1,
            "output_duration_ms": 4000,
            "target_size": [320, 180],
            "package_mode": "trusted-edit",
            "source_spans": [
                {
                    "span_index": 0,
                    "session_start_ms": 0,
                    "session_end_ms": 6000,
                    "source_start_ms": 0,
                    "source_end_ms": 6000,
                    "out_start_ms": 0,
                    "out_end_ms": 4000,
                    "output_start_ms": 0,
                    "output_end_ms": 4000,
                    "speed": 1.5,
                }
            ],
            "redaction_zones": [],
            "shots": [
                {
                    "shot_id": "shot_spd_001",
                    "camera_id": "cam_a",
                    "output_start_ms": 0,
                    "output_end_ms": 4000,
                    "sync_mode": "locked",
                    "cut_type": "speaker",
                    "locked_by_human": False,
                    "reason_text": "1.5x 倍速口播",
                    "pieces": [
                        {
                            "clip_id": "clip_spd_a",
                            "media_path": str(src_mp4),
                            "output_start_ms": 0,
                            "output_end_ms": 4000,
                            "source_start_ms": 0,
                            "source_end_ms": 6000,
                            "session_start_ms": 0,
                            "session_end_ms": 6000,
                        }
                    ],
                }
            ],
        }
        self.assertEqual(validate_contract(plan, SCHEMA_MULTICAM_PLAN), [])

        transcript = Transcript(
            segments=[
                TranscriptSegment(id="seg_0", start_ms=0, end_ms=3000, text="前半段正常口播内容。"),
                TranscriptSegment(id="seg_1", start_ms=3000, end_ms=6000, text="后半段尾部关键结论。"),
            ],
            selected_segment_ids=["seg_0", "seg_1"],
            duration_ms=6000,
        )

        out_mp4 = spd_dir / "out_1_5x.mp4"
        out_srt = spd_dir / "out_1_5x.srt"
        out_handoff = spd_dir / "handoff_1_5x.json"
        render_multicam_video(
            sync,
            plan,
            out_mp4,
            output_srt=out_srt,
            handoff_out=out_handoff,
            transcript=transcript,
            encoder="libx264",
            jobs=1,
        )

        probe = probe_media(out_mp4)
        self.assertTrue(probe.has_video and probe.has_audio)
        self.assertLessEqual(abs(probe.duration_ms - 4000), 180, f"1.5x 输出时长应为 ~4.0s，实测 {probe.duration_ms}ms")

        # 源 5.0–5.8s 经 1.5x 压缩后必须准确落在输出 ~3.33–3.87s，前段 0.5–2.5s 保持静音
        early_rms = _measure_window_rms(out_mp4, 0.5, 2.0)
        tail_rms = _measure_window_rms(out_mp4, 3.38, 0.45)
        self.assertLess(early_rms, 0.01, f"前段静音窗 RMS 应接近 0，实测 {early_rms:.5f}")
        self.assertGreater(
            tail_rms,
            0.05,
            f"尾部 5.0-5.8s 语音经 1.5x 压缩后应在 3.38-3.83s 出现高能量，实测 RMS={tail_rms:.5f}（疑似被 1.0x 截断！）",
        )

        # 验证 SRT 与 handoff.json 字幕时间轴均已按 1.5x 精确重定时到 <= 4.1s
        cues = _parse_srt_cues_ms(out_srt.read_text(encoding="utf-8"))
        self.assertEqual(len(cues), 2)
        self.assertLessEqual(cues[-1][1], 4100, f"1.5x SRT 终点应 <= 4100ms，实测 {cues[-1][1]}ms")
        self.assertAlmostEqual(cues[0][1], 2000, delta=40)
        self.assertAlmostEqual(cues[1][1], 4000, delta=40)

        handoff = read_json(out_handoff)
        self.assertEqual(validate_contract(handoff, SCHEMA_HANDOFF), [])
        self.assertEqual(len(handoff["segments"]), 2)
        self.assertLessEqual(handoff["segments"][-1]["end_ms"], 4100)
        self.assertAlmostEqual(handoff["pacing"]["speed"], 1.5, places=3)

    def test_12_srt_and_handoff_text_token_and_excerpt_redaction(self) -> None:
        """P0 #2 回归测试：confirmed+mute / omit / sanitized 下 SRT 与 handoff.json 严禁泄漏敏感词与 excerpt。"""

        zones = [
            {
                "zone_id": "rz_mute_kw",
                "session_start_ms": 2400,
                "session_end_ms": 3400,
                "status": "confirmed",
                "action": "mute",
                "forbid_reaction_reuse": True,
                "excerpt": "原始敏感摘录_SECRET_EXCERPT_13800138000",
                "reason": "静音手机号",
            },
            {
                "zone_id": "rz_omit_kw",
                "session_start_ms": 5000,
                "session_end_ms": 6400,
                "status": "confirmed",
                "action": "omit",
                "forbid_reaction_reuse": True,
                "excerpt": "原始省略摘录_OMIT_CLIENT_XYZ",
                "reason": "彻底省略未公开客户名",
            },
        ]
        plan = _build_plan_from_sync(
            self._sync_manifest,
            shot_specs=self._base_shots,
            redaction_zones=zones,
            package_mode="sanitized",
        )
        transcript = Transcript(
            segments=[
                TranscriptSegment(id="seg_clean", start_ms=100, end_ms=1400, text="欢迎收看本期访谈节目。"),
                TranscriptSegment(
                    id="seg_tok",
                    start_ms=1800,
                    end_ms=4200,
                    text="联系人号码13800138000请记录",
                    tokens=[
                        TranscriptToken(text="联系人", start_ms=1800, end_ms=2300),
                        TranscriptToken(text="13800138000", start_ms=2500, end_ms=3300),
                        TranscriptToken(text="请记录", start_ms=3500, end_ms=4200),
                    ],
                ),
                TranscriptSegment(id="seg_omit", start_ms=5100, end_ms=6300, text="这家未公开客户叫OMIT_CLIENT_XYZ。"),
            ],
            selected_segment_ids=["seg_clean", "seg_tok", "seg_omit"],
            duration_ms=8000,
        )

        out_dir = self._root / "p0_2_redact"
        out_mp4 = out_dir / "sanitized.mp4"
        out_srt = out_dir / "sanitized.srt"
        out_handoff = out_dir / "handoff.json"
        render_multicam_video(
            self._sync_manifest,
            plan,
            out_mp4,
            output_srt=out_srt,
            handoff_out=out_handoff,
            transcript=transcript,
            purpose="publish",
            package_mode="sanitized",
            encoder="libx264",
            jobs=2,
        )

        srt_text = out_srt.read_text(encoding="utf-8")
        handoff_text = out_handoff.read_text(encoding="utf-8")
        handoff = json.loads(handoff_text)
        self.assertEqual(validate_contract(handoff, SCHEMA_HANDOFF), [])

        for secret in ("13800138000", "OMIT_CLIENT_XYZ", "SECRET_EXCERPT"):
            self.assertNotIn(secret, srt_text, f"SRT 泄漏敏感词：{secret}")
            self.assertNotIn(secret, handoff_text, f"handoff.json 泄漏敏感词：{secret}")

        self.assertIn("欢迎收看本期访谈节目。", srt_text)
        self.assertIn("[已脱敏]", srt_text)
        self.assertEqual(len(handoff["segments"]), 2)
        self.assertEqual(handoff["segments"][0]["text"], "欢迎收看本期访谈节目。")
        self.assertIn("[已脱敏]", handoff["segments"][1]["text"])
        self.assertTrue(
            any(tok["text"] == "[已脱敏]" for tok in handoff["segments"][1].get("tokens", []))
        )
        for z in handoff.get("redaction_zones") or []:
            self.assertNotIn("excerpt", z)
        for z in handoff["x_multicam"].get("redaction_zones") or []:
            self.assertNotIn("excerpt", z)

    def test_13_confirmed_review_redaction_blocks_publish_and_sanitized(self) -> None:
        """P0 #3 回归测试：confirmed + action='review' 必须以 exit_code=3 硬拦截 publish 与 sanitized。"""

        zones = [
            {
                "zone_id": "rz_conf_rev",
                "session_start_ms": 2000,
                "session_end_ms": 3500,
                "status": "confirmed",
                "action": "review",
                "forbid_reaction_reuse": True,
                "reason": "已确认敏感但未选择处置动作",
            }
        ]
        plan = _build_plan_from_sync(
            self._sync_manifest,
            shot_specs=self._base_shots,
            redaction_zones=zones,
            package_mode="trusted-edit",
        )

        with self.assertRaises(MulticamPrivacyBlockError) as cm_pub:
            render_multicam_video(
                self._sync_manifest,
                plan,
                self._root / "blocked_conf_rev_pub.mp4",
                purpose="publish",
                encoder="libx264",
            )
        self.assertEqual(cm_pub.exception.exit_code, 3)

        with self.assertRaises(MulticamPrivacyBlockError) as cm_san:
            render_multicam_video(
                self._sync_manifest,
                plan,
                self._root / "blocked_conf_rev_san.mp4",
                purpose="preview",
                package_mode="sanitized",
                encoder="libx264",
            )
        self.assertEqual(cm_san.exception.exit_code, 3)

    def test_14_piece_camera_mismatch_rejected_and_review_html_overrides_v1(self) -> None:
        """P1 #6 回归测试：篡改 shot.camera_id 与 piece.clip_id 不一致必须立即抛 ValueError；review_html 导出 overrides/v1。"""

        tampered = _build_plan_from_sync(self._sync_manifest, shot_specs=self._base_shots)
        # shots[1] 原为 cam_a（piece.clip_id 属于 cam_a），篡改 shot.camera_id="cam_b" 但保留旧 pieces
        self.assertEqual(tampered["shots"][1]["camera_id"], "cam_a")
        tampered["shots"][1]["camera_id"] = "cam_b"

        with self.assertRaises(ValueError) as cm:
            render_multicam_video(
                self._sync_manifest,
                tampered,
                self._root / "tampered_should_fail.mp4",
                encoder="libx264",
            )
        self.assertIn("不一致", str(cm.exception))

        # 校验 review_html 导出 talkcut.multicam_overrides/v1 补丁元数据且内联 JS 语法合法
        valid_plan = _build_plan_from_sync(self._sync_manifest, shot_specs=self._base_shots)
        rendered = render_multicam_review_html(valid_plan)
        self.assertIn("talkcut.multicam_overrides/v1", rendered)
        self.assertIn("base_plan_sha256", rendered)
        self.assertIn("multicam-meta-data", rendered)
        meta_match = re.search(
            r'<script id="multicam-meta-data" type="application/json">(.*?)</script>',
            rendered,
            re.DOTALL,
        )
        self.assertIsNotNone(meta_match)
        meta_obj = json.loads(meta_match.group(1))
        self.assertEqual(meta_obj["schema_version"], "talkcut.multicam_overrides/v1")
        self.assertEqual(meta_obj["project_id"], valid_plan["project_id"])
        self.assertEqual(meta_obj["cut_name"], valid_plan["cut_name"])
        self.assertEqual(meta_obj["base_plan_sha256"], canonical_sha256(valid_plan, strip_volatile=True))

        # 若本机装有 node，则对内联 JS 做真实语法校验 + 模拟点击执行 buildOverridesPayload() 校验契约
        node_bin = shutil.which("node")
        if node_bin:
            js_match = re.search(r"<script>\s*(.*?)\s*</script>", rendered, re.DOTALL)
            self.assertIsNotNone(js_match)
            js_code = js_match.group(1)
            js_file = self._root / "review_inline_check.js"
            js_file.write_text(js_code, encoding="utf-8")
            proc = subprocess.run(
                [node_bin, "--check", str(js_file)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, msg=f"review_html 内联 JS 语法错误：{proc.stderr}")

            # 轻量无浏览器 DOM 沙盒执行：模拟点击 shot_001 切换为 cam_b，验证导出 overrides.json 结构
            cams_match = re.search(
                r'<script id="multicam-cameras-data" type="application/json">(.*?)</script>',
                rendered,
                re.DOTALL,
            )
            plan_match = re.search(
                r'<script id="multicam-plan-data" type="application/json">(.*?)</script>',
                rendered,
                re.DOTALL,
            )
            self.assertIsNotNone(cams_match)
            self.assertIsNotNone(plan_match)
            harness = (
                "const window = globalThis;\n"
                "let clickHandler = null;\n"
                "const elems = {\n"
                f"  'multicam-plan-data': {{ textContent: {json.dumps(plan_match.group(1))} }},\n"
                f"  'multicam-cameras-data': {{ textContent: {json.dumps(cams_match.group(1))} }},\n"
                f"  'multicam-meta-data': {{ textContent: {json.dumps(meta_match.group(1))} }},\n"
                "};\n"
                "const document = {\n"
                "  documentElement: { getAttribute: () => 'dark', setAttribute: () => {} },\n"
                "  getElementById: (id) => elems[id] || null,\n"
                "  querySelector: () => null,\n"
                "  querySelectorAll: () => [],\n"
                "  createElement: () => ({ style: {}, setAttribute: () => {}, appendChild: () => {}, click: () => {} }),\n"
                "  body: { appendChild: () => {}, removeChild: () => {} },\n"
                "  addEventListener: (ev, fn) => { if (ev === 'click') clickHandler = fn; },\n"
                "};\n"
                f"{js_code}\n"
                "const fakeBtn = {\n"
                "  id: '',\n"
                "  classList: { contains: () => false },\n"
                "  closest: () => fakeBtn,\n"
                "  getAttribute: (k) => ({ 'data-action': 'set-cam', 'data-shot-idx': '1', 'data-cam': 'cam_b' }[k] || null),\n"
                "};\n"
                "clickHandler({ target: fakeBtn });\n"
                "process.stdout.write(JSON.stringify(window.__talkcutBuildOverridesPayload()));\n"
            )
            exec_proc = subprocess.run(
                [node_bin, "-e", harness],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            self.assertEqual(exec_proc.returncode, 0, msg=f"review_html JS 执行失败：{exec_proc.stderr}")
            patch_out = json.loads(exec_proc.stdout)
            self.assertEqual(patch_out["schema_version"], "talkcut.multicam_overrides/v1")
            self.assertEqual(patch_out["base_plan_sha256"], canonical_sha256(valid_plan, strip_volatile=True))
            self.assertNotIn("shots", patch_out)
            by_id = {ov["shot_id"]: ov for ov in patch_out["overrides"]}
            self.assertIn("shot_001", by_id)
            self.assertEqual(by_id["shot_001"]["camera_id"], "cam_b")
            self.assertTrue(by_id["shot_001"]["locked_by_human"])
            self.assertEqual(by_id["shot_001"]["output_start_ms"], 1500)
            self.assertEqual(by_id["shot_001"]["output_end_ms"], 3200)
            self.assertNotIn("pieces", by_id["shot_001"])

    def test_15_mixed_per_span_speeds_and_sped_up_local_boxblur(self) -> None:
        """P1 #1 + P0 #4 复合回归测试：多段异速（1.5x + 1.0x）母带拼轨、SRT 投影与变速片段局部打码时钟对齐。"""

        ffmpeg = resolve_media_tool("ffmpeg")
        mix_dir = self._root / "p1_mixed_speed"
        mix_dir.mkdir(parents=True, exist_ok=True)
        src_mp4 = mix_dir / "pattern_mix.mp4"
        src_wav = mix_dir / "bursts_mix.wav"

        subprocess.run(
            [
                ffmpeg,
                "-hide_banner",
                "-nostdin",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "color=c=black:s=320x180:r=25:d=8.0",
                "-vf",
                "drawbox=x=90:y=30:w=140:h=120:color=white:t=fill",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-g",
                "50",
                "-pix_fmt",
                "yuv420p",
                str(src_mp4),
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        # 8s 音频：0-2.1s 静音，2.1-2.8s 脉冲A（在 Span0 [0,3s) @1.5x -> 应落在 1.40-1.87s），
        # 2.8-6.2s 静音，6.2-6.8s 脉冲B（在 Span1 [5s,7s) @1.0x -> 应落在 3.20-3.80s）
        subprocess.run(
            [
                ffmpeg,
                "-hide_banner",
                "-nostdin",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "anullsrc=r=48000:cl=stereo:d=2.1",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=700:sample_rate=48000:duration=0.7",
                "-f",
                "lavfi",
                "-i",
                "anullsrc=r=48000:cl=stereo:d=3.4",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=900:sample_rate=48000:duration=0.6",
                "-f",
                "lavfi",
                "-i",
                "anullsrc=r=48000:cl=stereo:d=1.2",
                "-filter_complex",
                (
                    "[1:a]aformat=channel_layouts=stereo,volume=0.8[b1];"
                    "[3:a]aformat=channel_layouts=stereo,volume=0.8[b2];"
                    "[0:a][b1][2:a][b2][4:a]concat=n=5:v=0:a=1[out]"
                ),
                "-map",
                "[out]",
                "-ar",
                "48000",
                "-ac",
                "2",
                "-c:a",
                "pcm_s16le",
                str(src_wav),
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        sync = {
            "schema_version": SCHEMA_MULTICAM_SYNC,
            "project_id": "mixed_speed_test",
            "topology": "iso_mics",
            "master_clock": {
                "reference_audio_path": str(src_wav),
                "sample_rate": 48000,
                "fps_num": 25,
                "fps_den": 1,
                "session_duration_ms": 8000,
            },
            "angles": [
                {
                    "camera_id": "cam_a",
                    "role": "host",
                    "clips": [
                        {
                            "clip_id": "clip_mix_a",
                            "path": str(src_mp4),
                            "source_duration_ms": 8000,
                            "offset_us": 0,
                            "session_start_ms": 0,
                            "session_end_ms": 8000,
                            "reliable": True,
                        }
                    ],
                }
            ],
            "audio_routing": {
                "camera_audio_policy": "mute_all_camera_tracks",
                "program_tracks": [
                    {
                        "track_id": "mic_host",
                        "path": str(src_wav),
                        "offset_us": 0,
                        "role": "host",
                    }
                ],
            },
        }
        sync_sha = canonical_sha256(sync, strip_volatile=True)

        def _make_mixed_plan(with_mask: bool) -> dict[str, Any]:
            # Span 0: session [0, 3000) @1.5x -> output [0, 2000)
            # Span 1: session [5000, 7000) @1.0x -> output [2000, 4000)
            # 局部打码在 Span 0 的 session [750, 1500) -> 输出时间 [0.5s, 1.0s]
            zones: list[dict[str, Any]] = []
            if with_mask:
                zones.append(
                    {
                        "zone_id": "rz_spd_mask",
                        "session_start_ms": 750,
                        "session_end_ms": 1500,
                        "status": "confirmed",
                        "action": "mask",
                        "forbid_reaction_reuse": True,
                        "reason": "加速片段局部打码",
                    }
                )
            return {
                "schema_version": SCHEMA_MULTICAM_PLAN,
                "project_id": "mixed_speed_test",
                "cut_name": "mixed",
                "sync_manifest_sha256": sync_sha,
                "fps_num": 25,
                "fps_den": 1,
                "output_duration_ms": 4000,
                "target_size": [320, 180],
                "package_mode": "sanitized" if with_mask else "trusted-edit",
                "source_spans": [
                    {
                        "span_index": 0,
                        "session_start_ms": 0,
                        "session_end_ms": 3000,
                        "output_start_ms": 0,
                        "output_end_ms": 2000,
                        "speed": 1.5,
                    },
                    {
                        "span_index": 1,
                        "session_start_ms": 5000,
                        "session_end_ms": 7000,
                        "output_start_ms": 2000,
                        "output_end_ms": 4000,
                        "speed": 1.0,
                    },
                ],
                "redaction_zones": zones,
                "shots": [
                    {
                        "shot_id": "shot_m0",
                        "camera_id": "cam_a",
                        "output_start_ms": 0,
                        "output_end_ms": 2000,
                        "sync_mode": "locked",
                        "cut_type": "speaker",
                        "locked_by_human": False,
                        "reason_text": "1.5x 段",
                        "pieces": [
                            {
                                "clip_id": "clip_mix_a",
                                "media_path": str(src_mp4),
                                "output_start_ms": 0,
                                "output_end_ms": 2000,
                                "source_start_ms": 0,
                                "source_end_ms": 3000,
                                "session_start_ms": 0,
                                "session_end_ms": 3000,
                            }
                        ],
                    },
                    {
                        "shot_id": "shot_m1",
                        "camera_id": "cam_a",
                        "output_start_ms": 2000,
                        "output_end_ms": 4000,
                        "sync_mode": "locked",
                        "cut_type": "speaker",
                        "locked_by_human": False,
                        "reason_text": "1.0x 段",
                        "pieces": [
                            {
                                "clip_id": "clip_mix_a",
                                "media_path": str(src_mp4),
                                "output_start_ms": 2000,
                                "output_end_ms": 4000,
                                "source_start_ms": 5000,
                                "source_end_ms": 7000,
                                "session_start_ms": 5000,
                                "session_end_ms": 7000,
                            }
                        ],
                    },
                ],
            }

        transcript = Transcript(
            segments=[
                TranscriptSegment(id="m_s0", start_ms=0, end_ms=3000, text="第一段加速发言。"),
                TranscriptSegment(id="m_s1", start_ms=5000, end_ms=7000, text="第二段原速总结。"),
            ],
            selected_segment_ids=["m_s0", "m_s1"],
            duration_ms=8000,
        )

        clean_mp4 = mix_dir / "mixed_clean.mp4"
        masked_mp4 = mix_dir / "mixed_masked.mp4"
        out_srt = mix_dir / "mixed.srt"
        render_multicam_video(
            sync,
            _make_mixed_plan(False),
            clean_mp4,
            output_srt=out_srt,
            transcript=transcript,
            encoder="libx264",
            jobs=2,
        )
        render_multicam_video(
            sync,
            _make_mixed_plan(True),
            masked_mp4,
            purpose="publish",
            package_mode="sanitized",
            encoder="libx264",
            jobs=2,
        )

        # 验证两段脉冲能量分别落在输出 ~1.45-1.85s 与 ~3.25-3.75s，且中间静音窗接近 0
        self.assertGreater(_measure_window_rms(clean_mp4, 1.45, 0.35), 0.05)
        self.assertLess(_measure_window_rms(clean_mp4, 2.2, 0.7), 0.01)
        self.assertGreater(_measure_window_rms(clean_mp4, 3.25, 0.45), 0.05)

        # 验证变速片段内局部打码：t=0.75s 模糊，t=1.5s 未模糊
        mad_blur = _mean_abs_pixel_diff(_extract_rgb_frame(clean_mp4, 0.75), _extract_rgb_frame(masked_mp4, 0.75))
        mad_keep = _mean_abs_pixel_diff(_extract_rgb_frame(clean_mp4, 1.50), _extract_rgb_frame(masked_mp4, 1.50))
        self.assertGreater(mad_blur, 15.0, f"1.5x 片段内 t=0.75s 应被模糊，实测 MAD={mad_blur:.2f}")
        self.assertLess(mad_keep, 2.5, f"1.5x 片段外 t=1.50s 不应模糊，实测 MAD={mad_keep:.2f}")

        # 验证混速 SRT 投影：第一段 [0, 2000]，第二段 [2000, 4000]
        cues = _parse_srt_cues_ms(out_srt.read_text(encoding="utf-8"))
        self.assertEqual(len(cues), 2)
        self.assertAlmostEqual(cues[0][1], 2000, delta=40)
        self.assertAlmostEqual(cues[1][0], 2000, delta=40)
        self.assertAlmostEqual(cues[1][1], 4000, delta=40)

    def test_16_ten_bit_hevc_color_match_and_insufficient_reference_warning(self) -> None:
        """P0 回归测试：10-bit HEVC (yuv420p10le) 色彩匹配必须成功输出 8-bit 统计与非空滤镜；纯黑降级必须显式告警。"""

        ffmpeg = resolve_media_tool("ffmpeg")
        c10_dir = self._root / "p0_10bit_color"
        c10_dir.mkdir(parents=True, exist_ok=True)
        cam_ref_mp4 = c10_dir / "cam_ref_10bit.mp4"
        cam_warm_mp4 = c10_dir / "cam_warm_10bit.mp4"
        cam_black_mp4 = c10_dir / "cam_black_10bit.mp4"
        thumb_jpg = c10_dir / "thumb.jpg"
        tone_wav = c10_dir / "master_tone.wav"

        # 构造模拟 DJI 缩略图（mjpeg）以验证 -map 0:v:0 不受附加图片流干扰
        subprocess.run(
            [
                ffmpeg,
                "-hide_banner",
                "-nostdin",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "color=c=black:s=160x90:d=0.1",
                "-frames:v",
                "1",
                str(thumb_jpg),
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        # 参考机位（较暗偏冷 10-bit HEVC）与目标机位（较亮偏暖 10-bit HEVC + attached mjpeg 缩略图流）
        subprocess.run(
            [
                ffmpeg,
                "-hide_banner",
                "-nostdin",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "color=c=0x586878:s=320x180:r=25:d=2.0",
                "-c:v",
                "libx265",
                "-preset",
                "ultrafast",
                "-pix_fmt",
                "yuv420p10le",
                "-color_range",
                "tv",
                str(cam_ref_mp4),
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        subprocess.run(
            [
                ffmpeg,
                "-hide_banner",
                "-nostdin",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "color=c=0xc8a47c:s=320x180:r=25:d=2.0",
                "-i",
                str(thumb_jpg),
                "-map",
                "0:v:0",
                "-map",
                "1:v:0",
                "-c:v:0",
                "libx265",
                "-preset",
                "ultrafast",
                "-pix_fmt",
                "yuv420p10le",
                "-color_range",
                "tv",
                "-c:v:1",
                "copy",
                "-disposition:v:1",
                "attached_pic",
                str(cam_warm_mp4),
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        subprocess.run(
            [
                ffmpeg,
                "-hide_banner",
                "-nostdin",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "color=c=black:s=160x90:r=25:d=2.0",
                "-c:v",
                "libx265",
                "-preset",
                "ultrafast",
                "-pix_fmt",
                "yuv420p10le",
                "-color_range",
                "tv",
                str(cam_black_mp4),
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        subprocess.run(
            [
                ffmpeg,
                "-hide_banner",
                "-nostdin",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:sample_rate=48000:duration=2.0",
                "-ac",
                "2",
                "-c:a",
                "pcm_s16le",
                str(tone_wav),
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        self.assertEqual(probe_media(cam_warm_mp4).pix_fmt, "yuv420p10le")
        stats_ref = measure_camera_signalstats(cam_ref_mp4)
        stats_warm = measure_camera_signalstats(cam_warm_mp4)
        self.assertGreater(stats_ref["valid_samples"], 0)
        self.assertGreater(stats_warm["valid_samples"], 0)
        self.assertLessEqual(stats_warm["yavg"], 242.0)
        self.assertGreaterEqual(stats_warm["yavg"], 12.0)

        sync_10bit = {
            "schema_version": SCHEMA_MULTICAM_SYNC,
            "project_id": "dji_10bit_match",
            "topology": "iso_mics",
            "master_clock": {
                "reference_audio_path": str(tone_wav),
                "sample_rate": 48000,
                "fps_num": 25,
                "fps_den": 1,
                "session_duration_ms": 2000,
            },
            "angles": [
                {
                    "camera_id": "cam_ref",
                    "role": "host",
                    "clips": [
                        {
                            "clip_id": "clip_ref",
                            "path": str(cam_ref_mp4),
                            "source_duration_ms": 2000,
                            "offset_us": 0,
                            "session_start_ms": 0,
                            "session_end_ms": 2000,
                            "reliable": True,
                        }
                    ],
                },
                {
                    "camera_id": "cam_warm",
                    "role": "guest",
                    "clips": [
                        {
                            "clip_id": "clip_warm",
                            "path": str(cam_warm_mp4),
                            "source_duration_ms": 2000,
                            "offset_us": 0,
                            "session_start_ms": 0,
                            "session_end_ms": 2000,
                            "reliable": True,
                        }
                    ],
                },
            ],
            "audio_routing": {
                "camera_audio_policy": "mute_all_camera_tracks",
                "program_tracks": [
                    {"track_id": "mic_main", "path": str(tone_wav), "offset_us": 0, "role": "host"}
                ],
            },
        }
        plan_10bit = _build_plan_from_sync(
            sync_10bit,
            shot_specs=[
                ("cam_ref", 0, 1000, "speaker", "参考机位"),
                ("cam_warm", 1000, 2000, "speaker", "偏暖10bit目标机位"),
            ],
        )

        out_10bit = c10_dir / "out_10bit_matched.mp4"
        res = render_multicam_video(
            sync_10bit,
            plan_10bit,
            out_10bit,
            color_config=ColorMatchConfig(mode="match", reference_camera_id="cam_ref"),
            encoder="libx264",
            jobs=2,
        )
        self.assertEqual(res["color_report"]["cam_warm"]["status"], "applied")
        self.assertTrue(res["color_report"]["cam_warm"]["vf"])
        self.assertEqual(res["color_report"]["warnings"], [])
        out_probe = probe_media(out_10bit)
        self.assertTrue(out_probe.has_video and out_probe.has_audio)
        self.assertEqual(out_probe.pix_fmt, "yuv420p")

        # 验证 insufficient_reference（纯黑机位）绝不静默，color_report 与顶层 warnings 均显式告警
        black_sync = copy.deepcopy(sync_10bit)
        black_sync["angles"][1]["clips"][0]["path"] = str(cam_black_mp4)
        black_plan = _build_plan_from_sync(
            black_sync,
            shot_specs=[
                ("cam_ref", 0, 1000, "speaker", "参考机位"),
                ("cam_warm", 1000, 2000, "speaker", "黑场机位"),
            ],
        )
        out_black = c10_dir / "out_black_warn.mp4"
        res_warn = render_multicam_video(
            black_sync,
            black_plan,
            out_black,
            color_config=ColorMatchConfig(mode="match", reference_camera_id="cam_ref"),
            encoder="libx264",
            jobs=1,
        )
        self.assertEqual(res_warn["color_report"]["cam_warm"]["status"], "insufficient_reference")
        self.assertEqual(res_warn["color_report"]["cam_warm"]["vf"], "")
        self.assertTrue(res_warn["color_report"]["warnings"])
        self.assertTrue(
            any("cam_warm" in w and "insufficient_reference" in w for w in res_warn["color_report"]["warnings"])
        )
        self.assertTrue(
            any("cam_warm" in w and "insufficient_reference" in w for w in res_warn["warnings"]),
            f"色彩匹配降级告警必须透传至顶层 warnings，实测：{res_warn['warnings']}",
        )

    def test_17_media_fingerprint_and_windowed_audio_extraction_cleanup(self) -> None:
        """P1 回归测试：大文件头中尾抽样指纹确定性与敏感性 + 按需窗口音频提取（零 scratch WAV 残留）。"""

        fp_dir = self._root / "p1_fp_window_audio"
        fp_dir.mkdir(parents=True, exist_ok=True)

        # 1) _media_fingerprint：小文件精确 sha256，大文件 sampled-v1 确定性且对头/中/尾内容及大小敏感
        small_file = fp_dir / "small.bin"
        small_file.write_bytes(b"small-payload-123456")
        self.assertEqual(
            _media_fingerprint(small_file, threshold_bytes=1024, sample_bytes=128),
            file_sha256(small_file),
        )

        big_file = fp_dir / "big.bin"
        buf = bytearray(b"A" * 4096)
        big_file.write_bytes(buf)
        fp1 = _media_fingerprint(big_file, threshold_bytes=1024, sample_bytes=128)
        fp2 = _media_fingerprint(big_file, threshold_bytes=1024, sample_bytes=128)
        self.assertTrue(fp1.startswith("sampled-v1:4096:"))
        self.assertEqual(fp1, fp2)

        for pos in (10, 2048, 4080):
            mutated = bytearray(buf)
            mutated[pos] = ord("Z")
            big_file.write_bytes(mutated)
            fp_mut = _media_fingerprint(big_file, threshold_bytes=1024, sample_bytes=128)
            self.assertNotEqual(fp1, fp_mut, f"修改位置 {pos} 必须改变抽样指纹")

        big_file.write_bytes(buf + b"EXTRA")
        fp_resized = _media_fingerprint(big_file, threshold_bytes=1024, sample_bytes=128)
        self.assertTrue(fp_resized.startswith("sampled-v1:4101:"))
        self.assertNotEqual(fp1, fp_resized)

        # 2) 按需窗口音频提取（两段间距 > 30s 拆分为 2 个紧凑提取窗）+ 脱敏静音 + 零 scratch WAV 残留
        ffmpeg = resolve_media_tool("ffmpeg")
        long_mp4 = fp_dir / "long_65s.mp4"
        long_wav = fp_dir / "long_65s.wav"
        late_wav = fp_dir / "late_track.wav"

        subprocess.run(
            [
                ffmpeg,
                "-hide_banner",
                "-nostdin",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "color=c=0x406080:s=160x90:r=25:d=65.0",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-g",
                "25",
                "-pix_fmt",
                "yuv420p",
                str(long_mp4),
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        # 65s 音轨：2.0-2.8s 脉冲A（Span 0 [1500, 3500) -> 输出 0.5-1.3s），
        # 60.6-62.8s 脉冲B（Span 1 [60500, 63000) -> 输出 2.1-4.3s；其中 61.3-62.2s 被脱敏静音 -> 输出 2.8-3.7s 静音）
        subprocess.run(
            [
                ffmpeg,
                "-hide_banner",
                "-nostdin",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "anullsrc=r=48000:cl=stereo:d=2.0",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=650:sample_rate=48000:duration=0.8",
                "-f",
                "lavfi",
                "-i",
                "anullsrc=r=48000:cl=stereo:d=57.8",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=900:sample_rate=48000:duration=2.2",
                "-f",
                "lavfi",
                "-i",
                "anullsrc=r=48000:cl=stereo:d=2.2",
                "-filter_complex",
                (
                    "[1:a]aformat=channel_layouts=stereo,volume=0.8[b1];"
                    "[3:a]aformat=channel_layouts=stereo,volume=0.8[b2];"
                    "[0:a][b1][2:a][b2][4:a]concat=n=5:v=0:a=1[out]"
                ),
                "-map",
                "[out]",
                "-ar",
                "48000",
                "-ac",
                "2",
                "-c:a",
                "pcm_s16le",
                str(long_wav),
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        # 晚开机伴音轨（offset_us=+60_000_000，在 Span 0 窗口内尚未开机，验证晚开机补静音路径）
        subprocess.run(
            [
                ffmpeg,
                "-hide_banner",
                "-nostdin",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "anullsrc=r=48000:cl=stereo:d=5.0",
                "-ar",
                "48000",
                "-ac",
                "2",
                "-c:a",
                "pcm_s16le",
                str(late_wav),
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        spans = [
            {
                "span_index": 0,
                "session_start_ms": 1500,
                "session_end_ms": 3500,
                "output_start_ms": 0,
                "output_end_ms": 2000,
                "speed": 1.0,
            },
            {
                "span_index": 1,
                "session_start_ms": 60500,
                "session_end_ms": 63000,
                "output_start_ms": 2000,
                "output_end_ms": 4500,
                "speed": 1.0,
            },
        ]
        windows = _group_audio_extraction_windows(spans)
        self.assertEqual(len(windows), 2)
        self.assertEqual(windows[0], (0, 5000))
        self.assertEqual(windows[1], (59000, 64500))

        sync_long = {
            "schema_version": SCHEMA_MULTICAM_SYNC,
            "project_id": "windowed_audio_test",
            "topology": "iso_mics",
            "master_clock": {
                "reference_audio_path": str(long_wav),
                "sample_rate": 48000,
                "fps_num": 25,
                "fps_den": 1,
                "session_duration_ms": 65000,
            },
            "angles": [
                {
                    "camera_id": "cam_a",
                    "role": "host",
                    "clips": [
                        {
                            "clip_id": "clip_long_a",
                            "path": str(long_mp4),
                            "source_duration_ms": 65000,
                            "offset_us": 0,
                            "session_start_ms": 0,
                            "session_end_ms": 65000,
                            "reliable": True,
                        }
                    ],
                }
            ],
            "audio_routing": {
                "camera_audio_policy": "mute_all_camera_tracks",
                "program_tracks": [
                    {"track_id": "mic_host", "path": str(long_wav), "offset_us": 0, "role": "host"},
                    {"track_id": "mic_late", "path": str(late_wav), "offset_us": 60_000_000, "role": "guest"},
                ],
            },
        }
        plan_long = {
            "schema_version": SCHEMA_MULTICAM_PLAN,
            "project_id": "windowed_audio_test",
            "cut_name": "windowed",
            "sync_manifest_sha256": canonical_sha256(sync_long, strip_volatile=True),
            "fps_num": 25,
            "fps_den": 1,
            "output_duration_ms": 4500,
            "target_size": [160, 90],
            "package_mode": "sanitized",
            "source_spans": spans,
            "redaction_zones": [
                {
                    "zone_id": "rz_win_mute",
                    "session_start_ms": 61300,
                    "session_end_ms": 62200,
                    "status": "confirmed",
                    "action": "mute",
                    "forbid_reaction_reuse": True,
                    "reason": "窗口内脱敏静音",
                }
            ],
            "shots": [
                {
                    "shot_id": "shot_w0",
                    "camera_id": "cam_a",
                    "output_start_ms": 0,
                    "output_end_ms": 2000,
                    "sync_mode": "locked",
                    "cut_type": "speaker",
                    "locked_by_human": False,
                    "pieces": [
                        {
                            "clip_id": "clip_long_a",
                            "media_path": str(long_mp4),
                            "output_start_ms": 0,
                            "output_end_ms": 2000,
                            "source_start_ms": 1500,
                            "source_end_ms": 3500,
                            "session_start_ms": 1500,
                            "session_end_ms": 3500,
                        }
                    ],
                },
                {
                    "shot_id": "shot_w1",
                    "camera_id": "cam_a",
                    "output_start_ms": 2000,
                    "output_end_ms": 4500,
                    "sync_mode": "locked",
                    "cut_type": "speaker",
                    "locked_by_human": False,
                    "pieces": [
                        {
                            "clip_id": "clip_long_a",
                            "media_path": str(long_mp4),
                            "output_start_ms": 2000,
                            "output_end_ms": 4500,
                            "source_start_ms": 60500,
                            "source_end_ms": 63000,
                            "session_start_ms": 60500,
                            "session_end_ms": 63000,
                        }
                    ],
                },
            ],
        }
        self.assertEqual(validate_contract(plan_long, SCHEMA_MULTICAM_PLAN), [])

        explicit_work = fp_dir / "work_dir"
        out_mp4 = fp_dir / "out_windowed.mp4"
        render_multicam_video(
            sync_long,
            plan_long,
            out_mp4,
            purpose="publish",
            package_mode="sanitized",
            encoder="libx264",
            jobs=2,
            work_dir=explicit_work,
        )

        # 验证 work_dir/audio 下无任何残留未压缩临时 WAV（包括 session_master.wav）
        audio_dir = explicit_work / "audio"
        leftover_wavs = list(audio_dir.glob("*.wav")) if audio_dir.exists() else []
        self.assertEqual(leftover_wavs, [], f"渲染完成后 work_dir/audio 不得残留临时 WAV：{leftover_wavs}")

        probe = probe_media(out_mp4)
        self.assertTrue(probe.has_video and probe.has_audio)
        self.assertLessEqual(abs(probe.duration_ms - 4500), 180)
        # Span 0 脉冲 [0.6, 1.2s] 有声；Span 1 脉冲前段 [2.2, 2.7s] 有声；红区 [2.95, 3.55s] 静音；红区后段 [3.85, 4.2s] 有声
        self.assertGreater(_measure_window_rms(out_mp4, 0.6, 0.6), 0.03)
        self.assertGreater(_measure_window_rms(out_mp4, 2.2, 0.5), 0.03)
        self.assertLess(_measure_window_rms(out_mp4, 2.95, 0.6), 0.005)
        self.assertGreater(_measure_window_rms(out_mp4, 3.85, 0.35), 0.03)

    def test_18_srt_paper_edit_sliver_elimination_and_word_level_slicing(self) -> None:
        """P2 回归测试：Paper Edit 边界 30ms 碎块必须剔除，词级切片仅保留落入 span 内的词，并保留短整句与脱敏掩码。"""

        raw_transcript = {
            "duration_ms": 10000,
            "segments": [
                {
                    # 整句落在 Span 0 [0, 3000) 内的极短句（80ms < 120ms），未被裁剪 -> 必须保留
                    "id": "seg_short_full",
                    "start_ms": 400,
                    "end_ms": 480,
                    "text": "对。",
                },
                {
                    # 含秒级 words 的跨界句：前两词在 Span 0 内，末词仅 30ms 擦边 -> 仅保留前两词并收紧终点
                    "id": "seg_words_sliced",
                    "start": 1.0,
                    "end": 3.8,
                    "text": "Hello world dropped",
                    "words": [
                        {"word": "Hello", "start": 1.0, "end": 1.6},
                        {"word": "world", "start": 1.7, "end": 2.4},
                        {"word": "dropped", "start": 2.97, "end": 3.8},
                    ],
                },
                {
                    # 无词级时间戳，在 Span 0 尾部仅擦边 30ms ([2970, 3000]) -> 边界碎块必须丢弃
                    "id": "seg_sliver_tail",
                    "start_ms": 2970,
                    "end_ms": 4600,
                    "text": "这句尾部擦边30毫秒不该出现",
                },
                {
                    # 无词级时间戳，在 Span 1 [5000, 8000) 头部仅擦边 40ms ([5000, 5040]) -> 边界碎块必须丢弃
                    "id": "seg_sliver_head",
                    "start_ms": 3800,
                    "end_ms": 5040,
                    "text": "这句头部擦边40毫秒不该出现",
                },
                {
                    # 有词级 start_ms/end_ms，仅单字 30ms 擦进 Span 1 -> 无存活词必须丢弃
                    "id": "seg_words_sliver_only",
                    "start_ms": 4200,
                    "end_ms": 5030,
                    "text": "彻底被切掉",
                    "words": [
                        {"text": "彻底", "start_ms": 4200, "end_ms": 4600},
                        {"text": "被切掉", "start_ms": 4650, "end_ms": 5030},
                    ],
                },
                {
                    # Span 1 内正常含词级脱敏句
                    "id": "seg_redacted",
                    "start_ms": 5500,
                    "end_ms": 7500,
                    "text": "内部代号SECRET99请保密",
                    "words": [
                        {"text": "内部代号", "start_ms": 5500, "end_ms": 6100},
                        {"text": "SECRET99", "start_ms": 6200, "end_ms": 6800},
                        {"text": "请保密", "start_ms": 6900, "end_ms": 7500},
                    ],
                },
            ],
        }
        spans = [
            {
                "span_index": 0,
                "session_start_ms": 0,
                "session_end_ms": 3000,
                "output_start_ms": 0,
                "output_end_ms": 3000,
                "speed": 1.0,
            },
            {
                "span_index": 1,
                "session_start_ms": 5000,
                "session_end_ms": 8000,
                "output_start_ms": 3000,
                "output_end_ms": 6000,
                "speed": 1.0,
            },
        ]
        active_zones = [
            {
                "zone_id": "rz_secret",
                "session_start_ms": 6150,
                "session_end_ms": 6850,
                "status": "confirmed",
                "action": "mute",
            }
        ]

        coerced = _coerce_transcript(raw_transcript)
        self.assertIsNotNone(coerced)
        projected = _project_and_sanitize_transcript(coerced, spans, active_zones)

        by_src_id = {seg["source_segment_id"]: seg for seg in projected}
        self.assertEqual(
            set(by_src_id.keys()),
            {"seg_short_full", "seg_words_sliced", "seg_redacted"},
            f"边界碎块应被全部剔除，实际保留：{list(by_src_id.keys())}",
        )
        # 短整句完整保留
        self.assertEqual(by_src_id["seg_short_full"]["text"], "对。")
        self.assertEqual((by_src_id["seg_short_full"]["start_ms"], by_src_id["seg_short_full"]["end_ms"]), (400, 480))
        # 词级切片仅保留 in-span 词，并夹紧起止时间
        self.assertEqual(by_src_id["seg_words_sliced"]["text"], "Hello world")
        self.assertEqual((by_src_id["seg_words_sliced"]["start_ms"], by_src_id["seg_words_sliced"]["end_ms"]), (1000, 2400))
        self.assertEqual([t["text"] for t in by_src_id["seg_words_sliced"]["tokens"]], ["Hello", "world"])
        # 隐私脱敏掩码完整生效
        self.assertNotIn("SECRET99", by_src_id["seg_redacted"]["text"])
        self.assertEqual(by_src_id["seg_redacted"]["text"], "内部代号[已脱敏]请保密")
        self.assertEqual((by_src_id["seg_redacted"]["start_ms"], by_src_id["seg_redacted"]["end_ms"]), (3500, 5500))

        # 端到端渲染写出 .srt，核验最终文件不含任何边界碎块且保留词级切片与脱敏文本
        pe_dir = self._root / "p2_srt_sliver"
        pe_plan = {
            "schema_version": SCHEMA_MULTICAM_PLAN,
            "project_id": self._sync_manifest["project_id"],
            "cut_name": "sliver_check",
            "sync_manifest_sha256": canonical_sha256(self._sync_manifest, strip_volatile=True),
            "fps_num": int(self._sync_manifest["master_clock"]["fps_num"]),
            "fps_den": int(self._sync_manifest["master_clock"]["fps_den"]),
            "output_duration_ms": 6000,
            "target_size": [320, 180],
            "package_mode": "sanitized",
            "source_spans": spans,
            "redaction_zones": [
                {
                    "zone_id": "rz_secret",
                    "session_start_ms": 6150,
                    "session_end_ms": 6850,
                    "status": "confirmed",
                    "action": "mute",
                    "forbid_reaction_reuse": True,
                    "reason": "脱敏内部代号",
                }
            ],
            "shots": [
                {
                    "shot_id": "shot_pe_0",
                    "camera_id": "cam_a",
                    "output_start_ms": 0,
                    "output_end_ms": 3000,
                    "sync_mode": "locked",
                    "cut_type": "speaker",
                    "locked_by_human": False,
                    "pieces": [
                        _make_piece_for_camera(
                            self._sync_manifest,
                            "cam_a",
                            output_start_ms=0,
                            output_end_ms=3000,
                            session_start_ms=0,
                            session_end_ms=3000,
                        )
                    ],
                },
                {
                    "shot_id": "shot_pe_1",
                    "camera_id": "cam_b",
                    "output_start_ms": 3000,
                    "output_end_ms": 6000,
                    "sync_mode": "locked",
                    "cut_type": "speaker",
                    "locked_by_human": False,
                    "pieces": [
                        _make_piece_for_camera(
                            self._sync_manifest,
                            "cam_b",
                            output_start_ms=3000,
                            output_end_ms=6000,
                            session_start_ms=5000,
                            session_end_ms=8000,
                        )
                    ],
                },
            ],
        }
        out_srt = pe_dir / "paper_edit.srt"
        render_multicam_video(
            self._sync_manifest,
            pe_plan,
            pe_dir / "paper_edit.mp4",
            output_srt=out_srt,
            transcript=raw_transcript,
            purpose="publish",
            package_mode="sanitized",
            encoder="libx264",
            jobs=2,
        )
        srt_text = out_srt.read_text(encoding="utf-8")
        cues = _parse_srt_cues_ms(srt_text)
        self.assertEqual(len(cues), 3)
        self.assertEqual([c[2] for c in cues], ["对。", "Hello world", "内部代号[已脱敏]请保密"])
        self.assertNotIn("擦边", srt_text)
        self.assertNotIn("dropped", srt_text)
        self.assertNotIn("SECRET99", srt_text)


if __name__ == "__main__":
    unittest.main()
