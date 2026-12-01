"""Sprint 5 Wave 2 ROI #3 回归测试：
- A3：微切单遍与分批共享整数帧/对齐采样时钟（25fps 10×101ms 反例、25ms 最小保帧、28/29/48/49 段与 59.94fps）
- A2：全契约可恢复原子提交、4 点失败注入回滚、崩溃恢复与防二次误切幂等
- A5：成片、SRT、multicam_plan（含 source_spans/版本/指纹/稳定 shot_id）、人工锁镜与 NLE 工程同轴
"""

from __future__ import annotations

import array
import contextlib
import importlib.util
import inspect
import io
import json
import math
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import wave
from fractions import Fraction
from pathlib import Path
from typing import Any
from unittest import mock

from cutpoint_lab import cli
from cutpoint_lab.contracts import (
    SCHEMA_CAMERA_PLAN,
    SCHEMA_HANDOFF,
    SCHEMA_MULTICAM_PLAN,
    SCHEMA_MULTICAM_SYNC,
    atomic_write_json,
    canonical_sha256,
    file_sha256,
    read_json,
    validate_contract,
)
from cutpoint_lab.cut_resolver import CUT_LOCK_FILENAME, CutLockTimeoutError
from cutpoint_lab.polish.copy_sheet import export_copy_sheet
from cutpoint_lab.multicam import filler_trim as ft_mod
from cutpoint_lab.multicam.activity import ActivitySegment
from cutpoint_lab.multicam.director import (
    MulticamDirectorPolicy,
    apply_shot_override,
    build_multicam_plan,
)
from cutpoint_lab.multicam.filler_trim import (
    BATCH_VIDEO_KEEP_SEGMENTS,
    MAX_SINGLE_PASS_KEEP_SEGMENTS,
    FillerTrimError,
    TimelineRemapper,
    _commit_staged_artifact,
    _render_batched_trim,
    _render_single_pass_trim,
    build_shared_frame_cut_schedule,
    remap_handoff,
    remap_multicam_plan,
    trim_multicam_fillers,
)
from cutpoint_lab.multicam.synth import generate_synthetic_multicam_fixture
from cutpoint_lab.prep.probe import probe_media, resolve_media_tool

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_canonical_timeline_module():
    mod_path = REPO_ROOT / "plugins" / "nle_export" / "canonical_timeline.py"
    spec = importlib.util.spec_from_file_location("talkcut_nle_canonical_timeline_roi3", mod_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _run_cli_json(argv: list[str]) -> tuple[int, dict[str, Any], str]:
    buf_out = io.StringIO()
    buf_err = io.StringIO()
    with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
        rc = cli.main(argv)
    stdout_text = buf_out.getvalue().strip()
    stderr_text = buf_err.getvalue()
    assert stdout_text, f"stdout 为空（rc={rc}, stderr={stderr_text}）"
    return rc, json.loads(stdout_text), stderr_text


def _synth_cfr_mp4(
    out_mp4: Path,
    *,
    fps_expr: str,
    duration_s: float,
    width: int = 128,
    height: int = 72,
    sample_rate: int = 48000,
) -> Path:
    """用真实 FFmpeg 合成精确有理帧率 + 48kHz 立体声测试短片。"""
    ffmpeg = resolve_media_tool("ffmpeg")
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"testsrc=size={width}x{height}:rate={fps_expr}:duration={duration_s:.4f}",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=440:sample_rate={sample_rate}:duration={duration_s:.4f}",
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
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
        "-ar",
        str(sample_rate),
        "-ac",
        "2",
        str(out_mp4),
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60)
    if proc.returncode != 0 or not out_mp4.is_file():
        raise RuntimeError(f"合成测试视频失败：{proc.stderr}")
    return out_mp4


def _synth_speech_mp4(
    out_mp4: Path,
    *,
    duration_ms: int = 4800,
    speech_bands: list[tuple[int, int, float, float]],
    fps: int = 25,
) -> Path:
    """合成带静音谷底和清晰口癖区间的短测试视频。"""
    sr = 48000
    n_samples = int(round(duration_ms * sr / 1000.0))
    samples = array.array("h", [0] * n_samples)
    for i in range(n_samples):
        samples[i] = int(round(32767.0 * 0.0015 * math.sin(2.0 * math.pi * 120.0 * i / sr)))
    for s_ms, e_ms, freq_hz, amp in speech_bands:
        s_i = max(0, int(round(s_ms * sr / 1000.0)))
        e_i = min(n_samples, int(round(e_ms * sr / 1000.0)))
        edge = max(1, int(round(0.006 * sr)))
        for i in range(s_i, e_i):
            env = 1.0
            if i - s_i < edge:
                env = (i - s_i) / float(edge)
            elif e_i - 1 - i < edge:
                env = (e_i - 1 - i) / float(edge)
            val = samples[i] + int(round(32767.0 * amp * env * math.sin(2.0 * math.pi * freq_hz * i / sr)))
            samples[i] = max(-32767, min(32767, val))

    wav_path = out_mp4.with_suffix(".src.wav")
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        if struct.pack("=h", 1) != struct.pack("<h", 1):
            samples.byteswap()
        wf.writeframes(samples.tobytes())

    ffmpeg = resolve_media_tool("ffmpeg")
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"testsrc=size=160x90:rate={fps}:duration={duration_ms / 1000.0:.3f}",
        "-i",
        str(wav_path),
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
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
        "-ar",
        "48000",
        "-ac",
        "2",
        str(out_mp4),
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60)
    wav_path.unlink(missing_ok=True)
    if proc.returncode != 0 or not out_mp4.is_file():
        raise RuntimeError(f"合成测试视频失败：{proc.stderr}")
    return out_mp4


def _build_complete_cut_fixture(
    cut_dir: Path,
    *,
    duration_ms: int = 4800,
    speech_bands: list[tuple[int, int, float, float]] | None = None,
    segments: list[dict[str, Any]] | None = None,
    srt_text: str | None = None,
    project_id: str = "roi3_atomic_demo",
    cut_name: str = "default",
) -> dict[str, Any]:
    """构建完整可微切的多机位 cut 目录（edited.mp4 + edited.srt + handoff.json + multicam_plan.json + polish/camera_plan.json）。"""
    cut_dir.mkdir(parents=True, exist_ok=True)
    bands = speech_bands or [
        (100, 900, 440.0, 0.45),
        (1100, 1750, 820.0, 0.40),  # 「就是说」
        (1950, 2900, 520.0, 0.45),
        (3100, 3650, 760.0, 0.40),  # 「呃」
        (3850, 4700, 500.0, 0.45),
    ]
    video_path = _synth_speech_mp4(
        cut_dir / "edited.mp4",
        duration_ms=duration_ms,
        speech_bands=bands,
        fps=25,
    )
    orig_probe = probe_media(video_path)
    orig_dur = int(orig_probe.duration_ms)
    orig_vid_sha = file_sha256(video_path)

    segs = segments or [
        {
            "id": "seg_0000",
            "start_ms": 100,
            "end_ms": 4700,
            "text": "大家就是说核心方案呃马上上线。",
            "tokens": [
                {"text": "大家", "start_ms": 100, "end_ms": 900},
                {"text": "就是说", "start_ms": 1100, "end_ms": 1750},
                {"text": "核心方案", "start_ms": 1950, "end_ms": 2900},
                {"text": "呃", "start_ms": 3100, "end_ms": 3650},
                {"text": "马上上线。", "start_ms": 3850, "end_ms": 4700},
            ],
        }
    ]
    srt_path = cut_dir / "edited.srt"
    srt_path.write_text(
        srt_text or "1\n00:00:00,100 --> 00:00:04,700\n大家就是说核心方案呃马上上线。\n\n",
        encoding="utf-8",
    )

    mid = orig_dur // 2
    mc_plan: dict[str, Any] = {
        "schema_version": SCHEMA_MULTICAM_PLAN,
        "project_id": project_id,
        "cut_name": cut_name,
        "sync_manifest_sha256": "a" * 64,
        "revision": 1,
        "plan_revision": 1,
        "plan_version": 1,
        "fps_num": 25,
        "fps_den": 1,
        "output_duration_ms": orig_dur,
        "target_size": [160, 90],
        "package_mode": "trusted-edit",
        "source_spans": [
            {
                "span_index": 0,
                "session_start_ms": 0,
                "session_end_ms": orig_dur,
                "source_start_ms": 0,
                "source_end_ms": orig_dur,
                "out_start_ms": 0,
                "out_end_ms": orig_dur,
                "output_start_ms": 0,
                "output_end_ms": orig_dur,
                "speed": 1.0,
            }
        ],
        "shots": [
            {
                "shot_id": "shot_0001",
                "camera_id": "cam_a",
                "output_start_ms": 0,
                "output_end_ms": mid,
                "sync_mode": "locked",
                "cut_type": "establish",
                "locked_by_human": False,
                "pieces": [
                    {
                        "clip_id": "cam_a_01",
                        "camera_id": "cam_a",
                        "media_path": str(video_path),
                        "output_start_ms": 0,
                        "output_end_ms": mid,
                        "source_start_ms": 0,
                        "source_end_ms": mid,
                        "session_start_ms": 0,
                        "session_end_ms": mid,
                    }
                ],
            },
            {
                "shot_id": "shot_0002",
                "camera_id": "cam_b",
                "output_start_ms": mid,
                "output_end_ms": orig_dur,
                "sync_mode": "locked",
                "cut_type": "speaker",
                "locked_by_human": False,
                "pieces": [
                    {
                        "clip_id": "cam_b_01",
                        "camera_id": "cam_b",
                        "media_path": str(video_path),
                        "output_start_ms": mid,
                        "output_end_ms": orig_dur,
                        "source_start_ms": mid,
                        "source_end_ms": orig_dur,
                        "session_start_ms": mid,
                        "session_end_ms": orig_dur,
                    }
                ],
            },
        ],
        "markers": [{"name": "章节一", "output_start_ms": 0, "duration_ms": 400, "color": "BLUE"}],
    }
    mc_plan["edit_sha256"] = canonical_sha256(
        {"sync_manifest_sha256": mc_plan["sync_manifest_sha256"], "source_spans": mc_plan["source_spans"]}
    )
    mc_plan["plan_sha256"] = ft_mod.compute_plan_sha256(mc_plan)
    mc_plan["plan_fingerprint"] = mc_plan["plan_sha256"]
    assert validate_contract(mc_plan, SCHEMA_MULTICAM_PLAN) == []
    mc_plan_path = cut_dir / "multicam_plan.json"
    atomic_write_json(mc_plan_path, mc_plan)

    polish_dir = cut_dir / "polish"
    polish_dir.mkdir(parents=True, exist_ok=True)
    cam_plan = {
        "schema_version": SCHEMA_CAMERA_PLAN,
        "tier": "light-director",
        "input_video_sha256": orig_vid_sha,
        "source_size": [160, 90],
        "target_size": [90, 160],
        "fps": 25.0,
        "duration_ms": orig_dur,
        "shots": [
            {"id": "shot_0001", "start_ms": 0, "end_ms": mid, "mode": "focus", "crop_rect": [10, 0, 80, 90]},
            {"id": "shot_0002", "start_ms": mid, "end_ms": orig_dur, "mode": "wide", "crop_rect": [40, 0, 80, 90]},
        ],
    }
    assert validate_contract(cam_plan, SCHEMA_CAMERA_PLAN) == []
    cam_plan_path = polish_dir / "camera_plan.json"
    atomic_write_json(cam_plan_path, cam_plan)

    handoff: dict[str, Any] = {
        "schema_version": SCHEMA_HANDOFF,
        "created_at": "2026-12-01T10:00:00+08:00",
        "updated_at": "2026-12-01T10:00:00+08:00",
        "producer": {"tool": "cutpoint_lab", "version": "0.1.0", "command": "test"},
        "mode": "from_talkcut",
        "project_id": project_id,
        "cut_name": cut_name,
        "brand_id": None,
        "x_multicam": {
            "picture_locked": True,
            "multicam_plan_path": str(mc_plan_path),
            "multicam_plan_sha256": mc_plan["plan_sha256"],
            "shot_count": 2,
        },
        "source": {
            "path": str(video_path),
            "duration_ms": orig_dur,
            "width": 160,
            "height": 90,
            "fps": 25.0,
            "fps_num": 25,
            "fps_den": 1,
        },
        "edited": {
            "video_rel_path": video_path.name,
            "srt_rel_path": srt_path.name,
            "sha256": orig_vid_sha,
            "srt_sha256": file_sha256(srt_path),
            "duration_ms": orig_dur,
            "width": 160,
            "height": 90,
            "fps": 25.0,
        },
        "pacing": {"speed": 1.0, "pitch_preserved": True, "final_duration_ms": orig_dur},
        "source_spans": mc_plan["source_spans"],
        "chapters": [
            {
                "chapter_id": "ch_01",
                "index": 1,
                "title": "主章",
                "short_title": "主章",
                "start_ms": 0,
                "end_ms": orig_dur,
                "summary": "",
                "segment_ids": [s["id"] for s in segs],
            }
        ],
        "segments": segs,
        "cuts_ms": [mid],
        "cuts": [{"cut_index": 1, "timeline_ms": mid, "camera_id": "cam_b", "cut_type": "speaker"}],
        "qc": {
            "machine_qc": {"status": "pass"},
            "semantic_review": {"status": "pending"},
            "copy_confirmation": {"status": "pending"},
            "human_review": {"status": "pending"},
        },
        "fingerprints": {
            "source_sha256": orig_vid_sha,
            "edited_video_sha256": orig_vid_sha,
            "edl_sha256": mc_plan["plan_sha256"],
            "transcript_sha256": canonical_sha256({"segments": segs}),
            "handoff_content_sha256": "",
        },
    }
    handoff["fingerprints"]["handoff_content_sha256"] = canonical_sha256(
        {k: v for k, v in handoff.items() if k != "fingerprints"},
        strip_volatile=True,
    )
    assert validate_contract(handoff, SCHEMA_HANDOFF) == []
    handoff_path = cut_dir / "handoff.json"
    atomic_write_json(handoff_path, handoff)

    return {
        "cut_dir": cut_dir,
        "video_path": video_path,
        "srt_path": srt_path,
        "handoff_path": handoff_path,
        "mc_plan_path": mc_plan_path,
        "cam_plan_path": cam_plan_path,
        "report_path": cut_dir / "filler_trim_report.json",
        "orig_shas": {
            "video": orig_vid_sha,
            "srt": file_sha256(srt_path),
            "handoff": file_sha256(handoff_path),
            "multicam_plan": file_sha256(mc_plan_path),
            "camera_plan": file_sha256(cam_plan_path),
        },
        "orig_dur": orig_dur,
    }


class TestA3SharedFrameSampleClock(unittest.TestCase):
    """A3：共享整数帧/对齐采样时钟 + 25fps 10×101ms 反例 + 28/29/48/49 段与 59.94fps 实测。"""

    def test_schedule_eliminates_zero_frame_segments_and_progressive_drift(self) -> None:
        # 1) 25fps 下 25ms 保留段（旧实现可能 0 帧空段）必须量化为 >= 1 物理帧
        sched_25ms = build_shared_frame_cut_schedule(
            [(0, 25), (200, 225), (400, 425)],
            fps_num=25,
            fps_den=1,
            sample_rate=48000,
            total_duration_ms=1000,
        )
        self.assertEqual(len(sched_25ms.segments), 3)
        for seg in sched_25ms.segments:
            self.assertGreaterEqual(seg.frame_count, 1)
            self.assertEqual(seg.audio_sample_count, seg.frame_count * 1920)
        self.assertEqual(sched_25ms.total_out_frames, 3)
        self.assertEqual(sched_25ms.total_duration_ms, 120)

        # 2) 59.94fps (60000/1001) 下 49 段 101ms 保留窗：累计输出采样与累计输出帧误差 < 0.03ms（< 1 sample）
        raw_keeps_49 = [(i * 300, i * 300 + 101) for i in range(49)]
        sched_5994 = build_shared_frame_cut_schedule(
            raw_keeps_49,
            fps_num=60000,
            fps_den=1001,
            sample_rate=48000,
            total_duration_ms=16000,
        )
        self.assertEqual(len(sched_5994.segments), 49)
        self.assertEqual(sum(s.frame_count for s in sched_5994.segments), sched_5994.total_out_frames)
        self.assertEqual(sum(s.audio_sample_count for s in sched_5994.segments), sched_5994.total_out_samples)
        expected_video_s = float(Fraction(sched_5994.total_out_frames, 1) / Fraction(60000, 1001))
        actual_audio_s = sched_5994.total_out_samples / 48000.0
        self.assertLess(abs(expected_video_s - actual_audio_s) * 1000.0, 0.03)

        # 3) TimelineRemapper.from_schedule 与共享切表真实累计导出时长 100% 同轴，杜绝理想 101ms 累加漂移
        remapper = TimelineRemapper.from_schedule(sched_5994)
        self.assertEqual(remapper.total_duration_ms, sched_5994.total_duration_ms)
        ideal_ms_sum = sum(e - s for s, e in raw_keeps_49)  # 4949ms
        self.assertNotEqual(ideal_ms_sum, sched_5994.total_duration_ms)
        # 末段边界映射到真实累计导出末尾
        last_seg = sched_5994.segments[-1]
        self.assertEqual(remapper.map_point(last_seg.src_start_ms), last_seg.out_start_ms)
        self.assertEqual(remapper.map_point(last_seg.src_end_ms), sched_5994.total_duration_ms)

        # 4) 验证分批路径彻底移除了 `-shortest` 粗暴截尾参数
        batched_src = inspect.getsource(_render_batched_trim)
        self.assertNotIn('"-shortest"', batched_src)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要系统 ffmpeg/ffprobe")
    def test_real_ffmpeg_25fps_10x101ms_codex_counterexample_and_25ms_min_frame(self) -> None:
        with tempfile.TemporaryDirectory(prefix="talkcut_roi3_a3_codex_") as tmp:
            root = Path(tmp)
            src = _synth_cfr_mp4(root / "src_25fps.mp4", fps_expr="25", duration_s=4.5)
            src_probe = probe_media(src)
            ffmpeg_bin = resolve_media_tool("ffmpeg")

            # Codex 报告原反例：25fps 下 10 段 101ms 保留窗（旧实现视频 1.200s vs 音频 1.010s 漂移 190ms）
            keeps_10x101 = [(i * 400, i * 400 + 101) for i in range(10)]
            sched = build_shared_frame_cut_schedule(
                keeps_10x101,
                fps_num=25,
                fps_den=1,
                sample_rate=48000,
                total_duration_ms=src_probe.duration_ms,
                source_total_frames=src_probe.nb_frames,
            )
            out_mp4 = root / "out_10x101.mp4"
            res = _render_single_pass_trim(
                src,
                out_mp4,
                schedule=sched,
                src_probe=src_probe,
                crossfade_ms=8.0,
                encoder_name="libx264",
                work_dir=root / "work_10x101",
                ffmpeg_bin=ffmpeg_bin,
                timeout_seconds=120,
            )
            out_probe = probe_media(out_mp4)
            self.assertEqual(out_probe.nb_frames, sched.total_out_frames)
            self.assertEqual(out_probe.nb_frames, 30)  # 10 × 3 帧 = 1.200s
            self.assertEqual(out_probe.video_duration_ms, 1200)
            self.assertEqual(out_probe.audio_duration_ms, 1200)
            self.assertLessEqual(res["av_sync_check"]["av_diff_ms"], sched.frame_duration_ms)
            self.assertEqual(res["av_sync_check"]["av_diff_ms"], 0)

            # 25fps 下含多个 25ms 保留段：全部量化为 >= 1 物理帧，真实 FFmpeg 零丢帧且音画误差 <= 1 帧
            sched_tiny = build_shared_frame_cut_schedule(
                [(0, 25), (200, 225), (400, 800)],
                fps_num=25,
                fps_den=1,
                sample_rate=48000,
                total_duration_ms=src_probe.duration_ms,
                source_total_frames=src_probe.nb_frames,
            )
            self.assertEqual(len(sched_tiny.segments), 3)
            self.assertTrue(all(seg.frame_count >= 1 for seg in sched_tiny.segments))
            out_tiny = root / "out_tiny25ms.mp4"
            res_tiny = _render_single_pass_trim(
                src,
                out_tiny,
                schedule=sched_tiny,
                src_probe=src_probe,
                crossfade_ms=8.0,
                encoder_name="libx264",
                work_dir=root / "work_tiny",
                ffmpeg_bin=ffmpeg_bin,
                timeout_seconds=120,
            )
            tiny_probe = probe_media(out_tiny)
            self.assertEqual(tiny_probe.nb_frames, sched_tiny.total_out_frames)
            self.assertEqual(tiny_probe.nb_frames, 12)
            self.assertEqual(tiny_probe.video_duration_ms, 480)
            self.assertEqual(tiny_probe.audio_duration_ms, 480)
            self.assertEqual(res_tiny["av_sync_check"]["av_diff_ms"], 0)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要系统 ffmpeg/ffprobe")
    def test_real_ffmpeg_28_29_48_49_boundaries_for_25fps_and_5994fps(self) -> None:
        with tempfile.TemporaryDirectory(prefix="talkcut_roi3_a3_bounds_") as tmp:
            root = Path(tmp)
            ffmpeg_bin = resolve_media_tool("ffmpeg")
            src_25 = _synth_cfr_mp4(root / "src_25.mp4", fps_expr="25", duration_s=16.0)
            src_5994 = _synth_cfr_mp4(root / "src_5994.mp4", fps_expr="60000/1001", duration_s=16.0)
            probe_25 = probe_media(src_25)
            probe_5994 = probe_media(src_5994)

            matrix = [
                ("25fps_28", src_25, probe_25, 25, 1, 28, "single_pass"),
                ("25fps_29", src_25, probe_25, 25, 1, 29, "batched_pass"),
                ("25fps_48", src_25, probe_25, 25, 1, 48, "batched_pass"),
                ("25fps_49", src_25, probe_25, 25, 1, 49, "batched_pass"),
                ("5994fps_28", src_5994, probe_5994, 60000, 1001, 28, "single_pass"),
                ("5994fps_29", src_5994, probe_5994, 60000, 1001, 29, "batched_pass"),
                ("5994fps_48", src_5994, probe_5994, 60000, 1001, 48, "batched_pass"),
                ("5994fps_49", src_5994, probe_5994, 60000, 1001, 49, "batched_pass"),
            ]

            for label, src_p, src_pr, fnum, fden, n_segs, expected_mode in matrix:
                with self.subTest(case=label):
                    keeps = [(i * 300, i * 300 + 101) for i in range(n_segs)]
                    sched = build_shared_frame_cut_schedule(
                        keeps,
                        fps_num=fnum,
                        fps_den=fden,
                        sample_rate=48000,
                        total_duration_ms=src_pr.duration_ms,
                        source_total_frames=src_pr.nb_frames,
                    )
                    self.assertEqual(len(sched.segments), n_segs)
                    out_p = root / f"out_{label}.mp4"
                    work_sub = root / f"work_{label}"
                    if len(sched.segments) <= MAX_SINGLE_PASS_KEEP_SEGMENTS:
                        info = _render_single_pass_trim(
                            src_p,
                            out_p,
                            schedule=sched,
                            src_probe=src_pr,
                            crossfade_ms=8.0,
                            encoder_name="libx264",
                            work_dir=work_sub,
                            ffmpeg_bin=ffmpeg_bin,
                            timeout_seconds=180,
                        )
                    else:
                        info = _render_batched_trim(
                            src_p,
                            out_p,
                            schedule=sched,
                            src_probe=src_pr,
                            crossfade_ms=8.0,
                            encoder_name="libx264",
                            work_dir=work_sub,
                            ffmpeg_bin=ffmpeg_bin,
                            timeout_seconds=180,
                        )

                    self.assertEqual(info["mode"], expected_mode)
                    out_pr = probe_media(out_p)
                    frame_ms = sched.frame_duration_ms
                    chk = info["av_sync_check"]
                    self.assertTrue(chk["passed"])
                    self.assertEqual(out_pr.nb_frames, sched.total_out_frames)
                    self.assertLessEqual(chk["av_diff_ms"], frame_ms)
                    self.assertLessEqual(chk["video_vs_expected_ms"], frame_ms)
                    self.assertLessEqual(chk["audio_vs_expected_ms"], frame_ms)

                    # 验证每一批次无接缝帧截断
                    batch_checks = info["batch_frame_checks"]
                    if expected_mode == "batched_pass":
                        expected_batches = math.ceil(n_segs / BATCH_VIDEO_KEEP_SEGMENTS)
                        self.assertEqual(len(batch_checks), expected_batches)
                    self.assertEqual(sum(b["expected_frames"] for b in batch_checks), sched.total_out_frames)
                    for b in batch_checks:
                        self.assertEqual(b["actual_frames"], b["expected_frames"])


class TestA2AtomicCommitRollbackAndIdempotency(unittest.TestCase):
    """A2：全契约 staging 预校验 + 4 点失败注入回滚 + 崩溃自动恢复 + 防二次误切幂等。"""

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要系统 ffmpeg/ffprobe")
    def test_contract_failure_in_staging_never_mutates_original_video(self) -> None:
        with tempfile.TemporaryDirectory(prefix="talkcut_roi3_a2_stage_") as tmp:
            fx = _build_complete_cut_fixture(Path(tmp) / "cut")
            # 破坏 camera_plan.json 契约（缺少必填 shots），验证绝不能先用 os.replace 覆盖原 edited.mp4
            fx["cam_plan_path"].write_text(json.dumps({"schema_version": SCHEMA_CAMERA_PLAN, "shots": []}), encoding="utf-8")
            broken_cam_sha = file_sha256(fx["cam_plan_path"])

            with self.assertRaises(FillerTrimError):
                trim_multicam_fillers(handoff_path=fx["handoff_path"], encoder="libx264")

            # 原视频与全部其他契约 100% 未动，绝不留下新视频 + 旧契约
            self.assertEqual(file_sha256(fx["video_path"]), fx["orig_shas"]["video"])
            self.assertEqual(file_sha256(fx["srt_path"]), fx["orig_shas"]["srt"])
            self.assertEqual(file_sha256(fx["handoff_path"]), fx["orig_shas"]["handoff"])
            self.assertEqual(file_sha256(fx["mc_plan_path"]), fx["orig_shas"]["multicam_plan"])
            self.assertEqual(file_sha256(fx["cam_plan_path"]), broken_cam_sha)
            self.assertFalse(fx["report_path"].exists())

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要系统 ffmpeg/ffprobe")
    def test_four_point_failure_injection_rollback_and_clean_retry(self) -> None:
        # 分别在 video / srt / multicam_plan / camera_plan / report 五处提交点注入失败
        injection_roles = ("video", "srt", "multicam_plan", "camera_plan", "report")
        baseline_final_dur: int | None = None
        baseline_final_text: str | None = None

        for fail_role in injection_roles:
            with self.subTest(fail_role=fail_role):
                with tempfile.TemporaryDirectory(prefix=f"talkcut_roi3_a2_inj_{fail_role}_") as tmp:
                    fx = _build_complete_cut_fixture(Path(tmp) / "cut")
                    real_commit = _commit_staged_artifact

                    def _flaky_commit(role: str, staged_path: Path, target_path: Path) -> None:
                        if role == fail_role:
                            raise OSError(f"injected failure at {role}")
                        real_commit(role, staged_path, target_path)

                    with mock.patch("cutpoint_lab.multicam.filler_trim._commit_staged_artifact", side_effect=_flaky_commit):
                        with self.assertRaises(FillerTrimError) as ctx:
                            trim_multicam_fillers(handoff_path=fx["handoff_path"], encoder="libx264")
                    self.assertIn(fail_role, str(ctx.exception))

                    # 失败后工作目录必须 100% 回到原始基线，绝无「新视频 + 旧契约」半成品
                    self.assertEqual(file_sha256(fx["video_path"]), fx["orig_shas"]["video"])
                    self.assertEqual(file_sha256(fx["srt_path"]), fx["orig_shas"]["srt"])
                    self.assertEqual(file_sha256(fx["handoff_path"]), fx["orig_shas"]["handoff"])
                    self.assertEqual(file_sha256(fx["mc_plan_path"]), fx["orig_shas"]["multicam_plan"])
                    self.assertEqual(file_sha256(fx["cam_plan_path"]), fx["orig_shas"]["camera_plan"])
                    self.assertFalse(fx["report_path"].exists())
                    self.assertFalse((fx["cut_dir"] / ".filler_trim_txn.json").exists())

                    # 成套 .raw 备份涵盖视频与原契约
                    self.assertTrue((fx["cut_dir"] / "edited.raw.mp4").is_file())
                    snap_path = fx["cut_dir"] / ".filler_trim_raw_snapshot" / "snapshot.json"
                    self.assertTrue(snap_path.is_file())
                    snap_data = read_json(snap_path)
                    self.assertEqual(snap_data["source_video_sha256"], fx["orig_shas"]["video"])

                    # 移除故障后重试：必须从完整原始基线一次性得到一致版本，绝不二次误切
                    retry_rep = trim_multicam_fillers(handoff_path=fx["handoff_path"], encoder="libx264")
                    self.assertTrue(retry_rep["applied"])
                    self.assertEqual(retry_rep["trim_applied_source_sha256"], fx["orig_shas"]["video"])
                    self.assertEqual(retry_rep["audio_cut_count"], 2)

                    new_ho = read_json(fx["handoff_path"])
                    new_mc = read_json(fx["mc_plan_path"])
                    new_cam = read_json(fx["cam_plan_path"])
                    new_probe = probe_media(fx["video_path"])

                    self.assertEqual(validate_contract(new_ho, SCHEMA_HANDOFF), [])
                    self.assertEqual(validate_contract(new_mc, SCHEMA_MULTICAM_PLAN), [])
                    self.assertEqual(validate_contract(new_cam, SCHEMA_CAMERA_PLAN), [])
                    self.assertEqual(new_ho["edited"]["duration_ms"], new_probe.duration_ms)
                    self.assertEqual(new_mc["output_duration_ms"], new_probe.duration_ms)
                    self.assertEqual(new_cam["duration_ms"], new_probe.duration_ms)
                    self.assertEqual(new_ho["x_filler_trim"]["trim_applied_source_sha256"], fx["orig_shas"]["video"])

                    seg_text = new_ho["segments"][0]["text"]
                    self.assertIn("大家", seg_text)
                    self.assertIn("核心方案", seg_text)
                    self.assertIn("马上上线", seg_text)
                    self.assertNotIn("就是说", seg_text)
                    self.assertNotIn("呃", seg_text)

                    if baseline_final_dur is None:
                        baseline_final_dur = new_probe.duration_ms
                        baseline_final_text = seg_text
                    else:
                        self.assertEqual(new_probe.duration_ms, baseline_final_dur)
                        self.assertEqual(seg_text, baseline_final_text)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要系统 ffmpeg/ffprobe")
    def test_crash_recovery_from_half_state_and_idempotent_rerun_prevents_double_cut(self) -> None:
        with tempfile.TemporaryDirectory(prefix="talkcut_roi3_a2_crash_") as tmp:
            fx = _build_complete_cut_fixture(Path(tmp) / "cut")

            # 先正常微切一次以拿到合法的已剪视频与完整 .raw 快照
            rep1 = trim_multicam_fillers(handoff_path=fx["handoff_path"], encoder="libx264")
            self.assertTrue(rep1["applied"])
            trimmed_dur = int(rep1["final_duration_ms"])
            trimmed_vid_sha = file_sha256(fx["video_path"])
            trimmed_ho_sha = file_sha256(fx["handoff_path"])

            # 1) 幂等重跑验证：再次原地调用必须安全跳过、绝不二次误切
            rep_idem = trim_multicam_fillers(handoff_path=fx["handoff_path"], encoder="libx264")
            self.assertFalse(rep_idem["applied"])
            self.assertTrue(rep_idem.get("idempotent_skip"))
            self.assertEqual(rep_idem["trim_applied_source_sha256"], fx["orig_shas"]["video"])
            self.assertEqual(file_sha256(fx["video_path"]), trimmed_vid_sha)
            self.assertEqual(file_sha256(fx["handoff_path"]), trimmed_ho_sha)

            # 2) 模拟极端硬崩溃（SIGKILL 留下「新视频 + 旧 handoff/SRT/计划」+ 未清理事务日志）
            snap_data = read_json(fx["cut_dir"] / ".filler_trim_raw_snapshot" / "snapshot.json")
            for entry in snap_data["entries"]:
                if entry["role"] != "video" and entry.get("existed") and entry.get("backup_path"):
                    shutil.copy2(entry["backup_path"], entry["target_path"])
            fx["report_path"].unlink(missing_ok=True)
            # 此时磁盘上是：新视频（trimmed_vid_sha）+ 旧 handoff（orig_shas['handoff']）！
            self.assertEqual(file_sha256(fx["video_path"]), trimmed_vid_sha)
            self.assertEqual(file_sha256(fx["handoff_path"]), fx["orig_shas"]["handoff"])

            # 写入模拟未完成事务日志
            atomic_write_json(
                fx["cut_dir"] / ".filler_trim_txn.json",
                {
                    "schema_version": "talkcut.filler_trim_txn/v1",
                    "status": "committing",
                    "in_place": True,
                    "trim_applied_source_sha256": fx["orig_shas"]["video"],
                    "entries": snap_data["entries"],
                },
            )

            # 重试：必须先从 .raw 快照恢复原始基线，再单次微切，绝不拿旧词时间二次误切新视频！
            rep_rec = trim_multicam_fillers(handoff_path=fx["handoff_path"], encoder="libx264")
            self.assertTrue(rep_rec["applied"])
            self.assertTrue(rep_rec.get("recovered_from_incomplete_txn"))
            self.assertEqual(rep_rec["final_duration_ms"], trimmed_dur)
            self.assertEqual(probe_media(fx["video_path"]).duration_ms, trimmed_dur)
            self.assertFalse((fx["cut_dir"] / ".filler_trim_txn.json").exists())

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要系统 ffmpeg/ffprobe")
    def test_rerender_version_b_rollback_never_reverts_to_stale_version_a(self) -> None:
        """Codex Round 1 A2 反例：保留首轮 A 的 .raw 快照，同一 Cut 重渲得到新片 B，
        微切替换视频后在提交 SRT/handoff 阶段失败，回滚必须 100% 回到一致版本 B（零 A/B 混拼）。"""
        for fail_role in ("srt", "handoff"):
            with self.subTest(fail_role=fail_role):
                with tempfile.TemporaryDirectory(prefix=f"talkcut_roi3_a2_ab_{fail_role}_") as tmp:
                    cut_dir = Path(tmp) / "cut"

                    # 1) 首轮版本 A：完成微切并在目录留下 A 的 edited.raw.mp4 与 .filler_trim_raw_snapshot/
                    fx_a = _build_complete_cut_fixture(cut_dir)
                    rep_a = trim_multicam_fillers(handoff_path=fx_a["handoff_path"], encoder="libx264")
                    self.assertTrue(rep_a["applied"])
                    snap_path = cut_dir / ".filler_trim_raw_snapshot" / "snapshot.json"
                    snap_a = read_json(snap_path)
                    self.assertEqual(snap_a["source_video_sha256"], fx_a["orig_shas"]["video"])
                    self.assertEqual(snap_a["trimmed_video_sha256"], rep_a["trimmed_video_sha256"])

                    # 2) 同一 Cut 重渲得到全新版本 B（不同时长/波形/字幕/handoff/双计划，A 的 .raw 快照仍在磁盘）
                    fx_b = _build_complete_cut_fixture(
                        cut_dir,
                        duration_ms=5200,
                        speech_bands=[
                            (100, 950, 390.0, 0.45),
                            (1200, 1900, 860.0, 0.40),  # 「就是说」
                            (2150, 3200, 540.0, 0.45),
                            (3450, 4050, 740.0, 0.40),  # 「呃」
                            (4300, 5050, 480.0, 0.45),
                        ],
                        segments=[
                            {
                                "id": "seg_0000",
                                "start_ms": 100,
                                "end_ms": 5050,
                                "text": "新版B就是说核心方案呃正式发布。",
                                "tokens": [
                                    {"text": "新版B", "start_ms": 100, "end_ms": 950},
                                    {"text": "就是说", "start_ms": 1200, "end_ms": 1900},
                                    {"text": "核心方案", "start_ms": 2150, "end_ms": 3200},
                                    {"text": "呃", "start_ms": 3450, "end_ms": 4050},
                                    {"text": "正式发布。", "start_ms": 4300, "end_ms": 5050},
                                ],
                            }
                        ],
                        srt_text="1\n00:00:00,100 --> 00:00:05,050\n新版B就是说核心方案呃正式发布。\n\n",
                    )
                    self.assertNotEqual(fx_b["orig_shas"]["video"], fx_a["orig_shas"]["video"])
                    self.assertNotEqual(fx_b["orig_shas"]["srt"], fx_a["orig_shas"]["srt"])
                    self.assertNotEqual(fx_b["orig_shas"]["handoff"], fx_a["orig_shas"]["handoff"])

                    # 3) 对 B 执行原地微切，并在替换视频后注入 fail_role（srt / handoff）提交失败
                    real_commit = _commit_staged_artifact
                    committed_roles: list[str] = []

                    def _flaky_commit(role: str, staged_path: Path, target_path: Path) -> None:
                        if role == fail_role:
                            raise OSError(f"injected failure on B at {role}")
                        real_commit(role, staged_path, target_path)
                        committed_roles.append(role)

                    with mock.patch("cutpoint_lab.multicam.filler_trim._commit_staged_artifact", side_effect=_flaky_commit):
                        with self.assertRaises(FillerTrimError):
                            trim_multicam_fillers(handoff_path=fx_b["handoff_path"], encoder="libx264")
                    self.assertIn("video", committed_roles, "必须先成功替换视频再在下游失败以复现反例")

                    # 4) 回滚后 5 份核心工件必须 100% 保持一致的 B 版本，绝不回滚到旧版 A 或产生 A/B 混拼！
                    self.assertEqual(file_sha256(fx_b["video_path"]), fx_b["orig_shas"]["video"])
                    self.assertEqual(file_sha256(fx_b["srt_path"]), fx_b["orig_shas"]["srt"])
                    self.assertEqual(file_sha256(fx_b["handoff_path"]), fx_b["orig_shas"]["handoff"])
                    self.assertEqual(file_sha256(fx_b["mc_plan_path"]), fx_b["orig_shas"]["multicam_plan"])
                    self.assertEqual(file_sha256(fx_b["cam_plan_path"]), fx_b["orig_shas"]["camera_plan"])
                    self.assertNotEqual(file_sha256(fx_b["video_path"]), fx_a["orig_shas"]["video"])
                    self.assertEqual(file_sha256(cut_dir / "edited.raw.mp4"), fx_b["orig_shas"]["video"])
                    snap_b = read_json(snap_path)
                    self.assertEqual(snap_b["source_video_sha256"], fx_b["orig_shas"]["video"])
                    self.assertFalse((cut_dir / ".filler_trim_txn.json").exists())

                    # 5) 故障解除后重试：基于 B 基线一次性成功提交
                    rep_b = trim_multicam_fillers(handoff_path=fx_b["handoff_path"], encoder="libx264")
                    self.assertTrue(rep_b["applied"])
                    self.assertEqual(rep_b["trim_applied_source_sha256"], fx_b["orig_shas"]["video"])
                    ho_b_after = read_json(fx_b["handoff_path"])
                    self.assertIn("新版B", ho_b_after["segments"][0]["text"])
                    self.assertIn("正式发布", ho_b_after["segments"][0]["text"])
                    self.assertNotIn("就是说", ho_b_after["segments"][0]["text"])
                    self.assertNotIn("呃", ho_b_after["segments"][0]["text"])
                    snap_b_after = read_json(snap_path)
                    self.assertEqual(snap_b_after["trimmed_video_sha256"], rep_b["trimmed_video_sha256"])


class TestA5CoaxialMulticamNleAndShotLocking(unittest.TestCase):
    """A5：multicam_plan 显式路径重映射、source_spans/版本/指纹/稳定 shot_id 刷新、旧锁镜拒绝、以及 run --export-nle 同轴。"""

    def test_remap_multicam_plan_stable_shot_id_source_spans_and_stale_lock_rejection(self) -> None:
        sync_manifest = {
            "schema_version": SCHEMA_MULTICAM_SYNC,
            "project_id": "roi3_a5_lock",
            "topology": "iso_mics",
            "master_clock": {
                "reference_audio_path": "/tmp/master.wav",
                "sample_rate": 48000,
                "fps_num": 25,
                "fps_den": 1,
                "session_duration_ms": 9000,
            },
            "angles": [
                {
                    "camera_id": "cam_a",
                    "role": "host",
                    "clips": [
                        {
                            "clip_id": "cam_a_01",
                            "path": "/tmp/cam_a.mp4",
                            "source_duration_ms": 9000,
                            "offset_us": 0,
                            "session_start_ms": 0,
                            "session_end_ms": 9000,
                            "reliable": True,
                        }
                    ],
                },
                {
                    "camera_id": "cam_b",
                    "role": "guest",
                    "clips": [
                        {
                            "clip_id": "cam_b_01",
                            "path": "/tmp/cam_b.mp4",
                            "source_duration_ms": 9000,
                            "offset_us": 0,
                            "session_start_ms": 0,
                            "session_end_ms": 9000,
                            "reliable": True,
                        }
                    ],
                },
                {
                    "camera_id": "cam_c",
                    "role": "wide",
                    "clips": [
                        {
                            "clip_id": "cam_c_01",
                            "path": "/tmp/cam_c.mp4",
                            "source_duration_ms": 9000,
                            "offset_us": 0,
                            "session_start_ms": 0,
                            "session_end_ms": 9000,
                            "reliable": True,
                        }
                    ],
                },
            ],
            "audio_routing": {
                "camera_audio_policy": "mute_all_camera_tracks",
                "program_tracks": [
                    {"track_id": "host", "role": "host", "path": "/tmp/host.wav", "offset_us": 0, "source_duration_ms": 9000}
                ],
            },
        }
        activity = [
            ActivitySegment(0, 3000, "host", "speaker", 0.95),
            ActivitySegment(3000, 6000, "guest", "speaker", 0.95),
            ActivitySegment(6000, 9000, "host", "speaker", 0.95),
        ]
        plan = build_multicam_plan(
            sync_manifest,
            activity_segments=activity,
            policy=MulticamDirectorPolicy(opening_wide_ms=0, closing_wide_ms=0, min_shot_ms=1000, hard_min_shot_ms=500),
        )
        self.assertEqual(validate_contract(plan, SCHEMA_MULTICAM_PLAN), [])
        self.assertEqual(len(plan["shots"]), 3)
        shot1_id = plan["shots"][0]["shot_id"]
        shot2_id = plan["shots"][1]["shot_id"]
        shot3_id = plan["shots"][2]["shot_id"]
        shot1_end = int(plan["shots"][0]["output_end_ms"])
        old_rev = int(plan["plan_revision"])
        old_ver = int(plan["plan_version"])
        old_edit_sha = plan["edit_sha256"]
        old_plan_sha = plan["plan_sha256"]
        old_plan_fp = plan["plan_fingerprint"]

        # 构造共享切表：彻底裁掉首个镜头 [0, shot1_end)，并从第二镜头内部裁掉 600ms
        cut2_s = shot1_end + 800
        cut2_e = shot1_end + 1400
        sched = build_shared_frame_cut_schedule(
            [(shot1_end, cut2_s), (cut2_e, 9000)],
            fps_num=25,
            fps_den=1,
            sample_rate=48000,
            total_duration_ms=9000,
        )
        remapper = TimelineRemapper.from_schedule(sched)
        remapped = remap_multicam_plan(
            plan,
            remapper,
            actual_duration_ms=sched.total_duration_ms,
            trim_applied_source_sha256="f" * 64,
        )

        # 1) 保留稳定 shot_id：shot_0001 被裁空后，存活的 shot_0002 / shot_0003 绝不静默改号为 shot_0001！
        self.assertEqual([s["shot_id"] for s in remapped["shots"]], [shot2_id, shot3_id])
        self.assertEqual(remapped["x_filler_trim"]["dropped_shot_ids"], [shot1_id])
        self.assertEqual(remapped["x_filler_trim"]["shot_id_map"], {shot2_id: shot2_id, shot3_id: shot3_id})

        # 2) source_spans 同步裁剪且与输出总时长完全一致
        self.assertEqual(remapped["output_duration_ms"], sched.total_duration_ms)
        self.assertEqual(len(remapped["source_spans"]), 2)
        self.assertEqual(remapped["source_spans"][0]["session_start_ms"], shot1_end)
        self.assertEqual(remapped["source_spans"][0]["session_end_ms"], cut2_s)
        self.assertEqual(remapped["source_spans"][0]["output_start_ms"], 0)
        self.assertEqual(remapped["source_spans"][1]["session_start_ms"], cut2_e)
        self.assertEqual(remapped["source_spans"][1]["session_end_ms"], 9000)
        self.assertEqual(remapped["source_spans"][-1]["output_end_ms"], sched.total_duration_ms)

        # 3) 版本号与全部指纹全部刷新，绝不复用旧哈希
        self.assertEqual(remapped["plan_revision"], old_rev + 1)
        self.assertEqual(remapped["plan_version"], old_ver + 1)
        self.assertEqual(remapped["revision"], old_rev + 1)
        self.assertNotEqual(remapped["edit_sha256"], old_edit_sha)
        self.assertNotEqual(remapped["plan_sha256"], old_plan_sha)
        self.assertEqual(remapped["plan_fingerprint"], remapped["plan_sha256"])
        self.assertNotEqual(remapped["plan_fingerprint"], old_plan_fp)

        # 4) director.apply_shot_override 明确拒绝所有携带旧版本/旧指纹或已删 shot_id 的过期锁镜请求
        for stale_kwargs in (
            {"shot_id": shot2_id, "expect_edit_sha": old_edit_sha},
            {"shot_id": shot2_id, "expect_plan_revision": old_rev},
            {"shot_id": shot2_id, "expect_plan_version": old_ver},
            {"shot_id": shot2_id, "expect_plan_sha": old_plan_sha},
            {"shot_id": shot2_id, "expect_plan_fingerprint": old_plan_fp},
            {
                "shot_id": shot1_id,
                "expect_plan_revision": remapped["plan_revision"],
                "expect_plan_fingerprint": remapped["plan_fingerprint"],
            },
        ):
            with self.subTest(stale=stale_kwargs):
                with self.assertRaises(ValueError):
                    apply_shot_override(remapped, sync_manifest, camera_id="cam_c", **stale_kwargs)

        # 5) 携带最新指纹/版本锁定真实存活的 shot2_id 必须精准成功
        locked = apply_shot_override(
            remapped,
            sync_manifest,
            camera_id="cam_c",
            shot_id=shot2_id,
            lock=True,
            expect_edit_sha=remapped["edit_sha256"],
            expect_plan_revision=remapped["plan_revision"],
            expect_plan_version=remapped["plan_version"],
            expect_plan_sha=remapped["plan_sha256"],
            expect_plan_fingerprint=remapped["plan_fingerprint"],
        )
        self.assertEqual(validate_contract(locked, SCHEMA_MULTICAM_PLAN), [])
        self.assertEqual(locked["plan_revision"], remapped["plan_revision"] + 1)
        self.assertEqual(locked["plan_version"], remapped["plan_version"] + 1)
        self.assertEqual(locked["shots"][0]["shot_id"], shot2_id)
        self.assertEqual(locked["shots"][0]["camera_id"], "cam_c")
        self.assertTrue(locked["shots"][0]["locked_by_human"])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要系统 ffmpeg/ffprobe")
    def test_multicam_run_with_trim_fillers_and_export_nle_is_fully_coaxial(self) -> None:
        with tempfile.TemporaryDirectory(prefix="talkcut_roi3_a5_run_nle_") as tmp:
            root = Path(tmp)
            fixture_dir = root / "fixture"
            truth = generate_synthetic_multicam_fixture(
                fixture_dir,
                duration_s=6.0,
                fps=25,
                width=160,
                height=90,
                offsets_ms={"cam_a": 0, "cam_b": 200, "cam_c": -100},
                include_color_shift=False,
                include_camera_contamination=False,
                seed=11,
            )

            # 含明确安全音频口癖（800ms「就是说」）的词级转写
            transcript_path = root / "transcript.json"
            transcript_payload = {
                "duration_ms": 6000,
                "segments": [
                    {
                        "id": "s1",
                        "start_ms": 200,
                        "end_ms": 5700,
                        "speaker_id": "host",
                        "text": "我们就是说直接开始今天的核心主题。",
                        "tokens": [
                            {"text": "我们", "start_ms": 200, "end_ms": 1300},
                            {"text": "就是说", "start_ms": 1500, "end_ms": 2300},
                            {"text": "直接开始", "start_ms": 2500, "end_ms": 4000},
                            {"text": "今天的核心主题。", "start_ms": 4200, "end_ms": 5700},
                        ],
                    }
                ],
            }
            atomic_write_json(transcript_path, transcript_payload)

            # 刻意沿用 multicam run 默认目录分离布局：plan 在 work_dir/，handoff & mp4 在 work_dir/exports/
            work_dir = root / "run_work"
            srt_out = work_dir / "exports" / "multicam_edited.srt"

            with mock.patch.dict(os.environ, {"CUTPOINT_PLUGIN_PYTHON_NLE_EXPORT": sys.executable}):
                rc, payload, stderr_txt = _run_cli_json(
                    [
                        "multicam",
                        "run",
                        "--cam",
                        f"cam_a:host={truth['cameras']['cam_a']['clips'][0]['path']}",
                        "--cam",
                        f"cam_b:guest={truth['cameras']['cam_b']['clips'][0]['path']}",
                        "--cam",
                        f"cam_c:wide={truth['cameras']['cam_c']['clips'][0]['path']}",
                        "--audio-iso",
                        f"host={truth['audio']['mic_host']}",
                        "--audio-iso",
                        f"guest={truth['audio']['mic_guest']}",
                        "--project",
                        "roi3_coaxial",
                        "--transcript",
                        str(transcript_path),
                        "--srt",
                        str(srt_out),
                        "--work-dir",
                        str(work_dir),
                        "--encoder",
                        "libx264",
                        "--jobs",
                        "1",
                        "--review-html",
                        "--export-nle",
                        "otio",
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0, msg=f"payload={payload}, stderr={stderr_txt}")
            self.assertTrue(payload["ok"])
            res = payload["results"][0]
            outputs = res["outputs"]

            # 1) 确认微切生效，且跨目录的 work_dir/multicam_plan.json 被显式传入并同步重映射
            self.assertTrue(res["render"]["filler_trim"]["applied"])
            self.assertGreaterEqual(res["render"]["filler_trim"]["audio_cut_count"], 1)

            plan_path = Path(outputs["multicam_plan"])
            handoff_path = Path(outputs["handoff"])
            video_path = Path(outputs["output_video"])
            self.assertNotEqual(plan_path.parent, handoff_path.parent)

            sync_data = read_json(Path(outputs["multicam_sync"]))
            plan_data = read_json(plan_path)
            handoff_data = read_json(handoff_path)
            vid_probe = probe_media(video_path)
            srt_text = srt_out.read_text(encoding="utf-8")

            self.assertEqual(validate_contract(plan_data, SCHEMA_MULTICAM_PLAN), [])
            self.assertEqual(validate_contract(handoff_data, SCHEMA_HANDOFF), [])
            self.assertTrue(plan_data.get("x_filler_trim", {}).get("applied"))
            self.assertGreaterEqual(int(plan_data["plan_revision"]), 2)
            self.assertEqual(plan_data["plan_version"], plan_data["plan_revision"])
            self.assertEqual(plan_data["plan_fingerprint"], plan_data["plan_sha256"])

            # 2) 成片、SRT、handoff、multicam_plan 完全同轴
            self.assertLess(vid_probe.duration_ms, 5500)  # 已裁掉 ~800ms 口癖
            self.assertEqual(handoff_data["edited"]["duration_ms"], vid_probe.duration_ms)
            self.assertEqual(plan_data["output_duration_ms"], vid_probe.duration_ms)
            self.assertEqual(handoff_data["x_multicam"]["multicam_plan_sha256"], plan_data["plan_sha256"])
            self.assertNotIn("就是说", srt_text)
            self.assertNotIn("就是说", handoff_data["segments"][0]["text"])

            # source_spans 已同步裁剪为多段，且末段输出终点与成片完全一致
            self.assertGreaterEqual(len(plan_data["source_spans"]), 2)
            self.assertEqual(plan_data["source_spans"][-1]["output_end_ms"], vid_probe.duration_ms)
            self.assertGreater(
                plan_data["source_spans"][1]["session_start_ms"],
                plan_data["source_spans"][0]["session_end_ms"] + 400,
                f"source_spans 应跳过被切除的口癖会话区间：{plan_data['source_spans']}",
            )

            # 3) NLE 导出的 project.otio 与 canonical_timeline 必须消费微切后的最新 plan & handoff，严禁使用剪前 6000ms 时轴
            otio_path = Path(outputs["nle_out_dir"]) / "project.otio"
            self.assertTrue(otio_path.is_file())
            otio_obj = read_json(otio_path)
            a1_track = next(
                t for t in otio_obj["tracks"]["children"]
                if t.get("kind") == "Audio" and t.get("children")
            )
            a1_clips = [c for c in a1_track["children"] if c.get("OTIO_SCHEMA") == "Clip.1"]
            self.assertGreaterEqual(len(a1_clips), 2, f"NLE 音轨必须按裁剪后的 source_spans 分段：{a1_clips}")
            otio_audio_frames = sum(float(c["source_range"]["duration"]["value"]) for c in a1_clips)
            self.assertLessEqual(
                abs(otio_audio_frames - float(vid_probe.nb_frames or 0)),
                1.0,
                f"NLE 音轨总帧数 {otio_audio_frames} 与成片帧数 {vid_probe.nb_frames} 不一致（可能误传剪前 plan）",
            )

            # 直接用 canonical_timeline 复核音画/字幕/元数据全同轴
            ct_mod = _load_canonical_timeline_module()
            tl, _ = ct_mod.build_multicam_canonical_timeline(
                sync_data,
                plan_data,
                handoff=handoff_data,
                project_dir=work_dir,
            )
            self.assertEqual(tl.duration_ms, vid_probe.duration_ms)
            self.assertTrue(tl.metadata["multicam"]["filler_trim_applied"])
            self.assertEqual(tl.metadata["multicam"]["plan_fingerprint"], plan_data["plan_fingerprint"])
            self.assertEqual(tl.metadata["multicam"]["plan_version"], plan_data["plan_version"])
            self.assertEqual(len(tl.a1_voice), len(plan_data["source_spans"]))
            self.assertEqual(tl.a1_voice[-1].timeline_end_ms, vid_probe.duration_ms)
            self.assertEqual(len(tl.t1_subtitles), len(handoff_data["segments"]))
            self.assertNotIn("就是说", tl.t1_subtitles[0].text)


def _spawn_lock_holder_process(cut_dir: Path, hold_seconds: float = 4.0) -> tuple[subprocess.Popen[str], Path]:
    """启动真实子进程持有共享 `cut_write_lock(cut_dir)`，并通过就绪标记文件完成同步握手。"""
    ready_file = cut_dir / ".lock_holder_ready"
    code = (
        "import pathlib, sys, time\n"
        "from cutpoint_lab.cut_resolver import cut_write_lock\n"
        "d = pathlib.Path(sys.argv[1])\n"
        "ready = pathlib.Path(sys.argv[2])\n"
        "hold = float(sys.argv[3])\n"
        "with cut_write_lock(d, timeout_s=5.0):\n"
        "    ready.write_text('locked', encoding='utf-8')\n"
        "    time.sleep(hold)\n"
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    proc = subprocess.Popen(
        [sys.executable, "-c", code, str(cut_dir), str(ready_file), str(hold_seconds)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if ready_file.is_file():
            return proc, ready_file
        if proc.poll() is not None:
            out, err = proc.communicate(timeout=1.0)
            raise RuntimeError(f"持锁子进程提前退出 rc={proc.returncode}: out={out!r} err={err!r}")
        time.sleep(0.02)
    proc.terminate()
    proc.wait(timeout=3.0)
    raise TimeoutError("等待子进程获取 cut_write_lock 超时")


def _stop_lock_holder_process(proc: subprocess.Popen[str], ready_file: Path) -> None:
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3.0)
    finally:
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        ready_file.unlink(missing_ok=True)


class TestCutExplicitAndWriteLock(unittest.TestCase):
    """Cut/并发回归：显式 `--cut typo` 拒绝静默回退 `default` + 微切/`polish copy apply` 共享跨进程写锁。"""

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要系统 ffmpeg/ffprobe")
    def test_trim_fillers_explicit_missing_cut_fails_without_fallback_to_default(self) -> None:
        with tempfile.TemporaryDirectory(prefix="talkcut_roi3_cut_typo_") as tmp:
            root = Path(tmp)
            ws_root = root / "workspace"
            proj_dir = ws_root / "demo_proj"
            default_cut = proj_dir / "cuts" / "default"
            fx = _build_complete_cut_fixture(default_cut, project_id="demo_proj", cut_name="default")

            # 1) 传 project_id + 显式 --cut typo：必须直接非零报错，绝不静默回退 default 原地写入
            for label, argv in (
                (
                    "project_id_typo",
                    ["multicam", "trim-fillers", "demo_proj", "--workspace", str(ws_root), "--cut", "typo", "--json"],
                ),
                (
                    "project_dir_typo",
                    ["multicam", "trim-fillers", str(proj_dir), "--cut", "typo", "--json"],
                ),
                (
                    "cut_dir_mismatch_typo",
                    ["multicam", "trim-fillers", str(default_cut), "--cut", "typo", "--json"],
                ),
                (
                    "handoff_file_mismatch_typo",
                    ["multicam", "trim-fillers", str(fx["handoff_path"]), "--cut", "typo", "--json"],
                ),
                (
                    "cut_path_traversal",
                    ["multicam", "trim-fillers", "demo_proj", "--workspace", str(ws_root), "--cut", "../default", "--json"],
                ),
            ):
                with self.subTest(case=label):
                    rc, payload, _stderr = _run_cli_json(argv)
                    self.assertNotEqual(rc, 0, f"{label} 必须非零失败：{payload}")
                    self.assertFalse(payload["ok"])
                    # default 目录 100% 未被触碰
                    self.assertEqual(file_sha256(fx["video_path"]), fx["orig_shas"]["video"])
                    self.assertEqual(file_sha256(fx["handoff_path"]), fx["orig_shas"]["handoff"])
                    self.assertFalse((default_cut / "edited.raw.mp4").exists())
                    self.assertFalse((default_cut / "filler_trim_report.json").exists())

            # 2) 未显式指定 --cut 时仍自动解析 default（dry-run 正常成功）
            rc_auto, payload_auto, _stderr = _run_cli_json(
                ["multicam", "trim-fillers", "demo_proj", "--workspace", str(ws_root), "--dry-run", "--json"]
            )
            self.assertEqual(rc_auto, 0, payload_auto)
            self.assertTrue(payload_auto["ok"])
            self.assertEqual(payload_auto["results"][0]["cut_name"], "default")

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要系统 ffmpeg/ffprobe")
    def test_filler_trim_and_polish_copy_apply_enforce_shared_cut_write_lock(self) -> None:
        with tempfile.TemporaryDirectory(prefix="talkcut_roi3_cut_lock_") as tmp:
            cut_dir = Path(tmp) / "cuts" / "default"
            fx = _build_complete_cut_fixture(cut_dir)

            # 准备 polish copy apply 所需最小工件（polish_spec.json + 画面文字编订.md）
            polish_dir = cut_dir / "polish"
            polish_dir.mkdir(parents=True, exist_ok=True)
            spec_path = polish_dir / "polish_spec.json"
            sheet_path = polish_dir / "画面文字编订.md"
            compiled_path = polish_dir / "polish_spec.compiled.json"
            minimal_spec = {
                "schema_version": "talkcut.polish_spec/v1",
                "project_id": "roi3_atomic_demo",
                "cut_name": "default",
                "title": "默认主标题",
                "subhead": "默认副标题",
                "chapters": [{"index": 1, "title": "主章", "short_title": "主章", "start_ms": 0, "end_ms": fx["orig_dur"]}],
                "cover_copy": {"headline": "默认封面标题", "subhead": "默认封面副题", "badge": "实测"},
                "intro": {"enabled": False},
                "outro": {"enabled": False},
            }
            atomic_write_json(spec_path, minimal_spec)
            export_copy_sheet(minimal_spec, sheet_path, srt_rel_path=str(fx["srt_path"]))

            # 1) 启动真实子进程持有 cut_dir 共享写锁
            proc, ready_file = _spawn_lock_holder_process(cut_dir, hold_seconds=6.0)
            try:
                # 1a) 原地微切必须被共享写锁阻断并抛出 CutLockTimeoutError，且不改动任何文件
                with self.assertRaises(CutLockTimeoutError) as trim_lock_ctx:
                    trim_multicam_fillers(
                        handoff_path=fx["handoff_path"],
                        encoder="libx264",
                        lock_timeout_s=0.15,
                    )
                self.assertIn(CUT_LOCK_FILENAME, str(trim_lock_ctx.exception))
                self.assertEqual(file_sha256(fx["video_path"]), fx["orig_shas"]["video"])
                self.assertEqual(file_sha256(fx["handoff_path"]), fx["orig_shas"]["handoff"])
                self.assertFalse((cut_dir / "edited.raw.mp4").exists())

                # 1b) dry-run 只读预览不受写锁阻塞
                dry_rep = trim_multicam_fillers(handoff_path=fx["handoff_path"], dry_run=True)
                self.assertTrue(dry_rep["dry_run"])
                self.assertFalse(dry_rep["applied"])

                # 1c) pe polish copy apply 同样必须遵守同一把 cut_write_lock，被持锁时非零失败且不落盘 compiled spec
                with mock.patch.object(cli, "_CUT_LOCK_TIMEOUT_S", 0.15):
                    rc_apply_locked, payload_apply_locked, _stderr = _run_cli_json(
                        ["polish", "copy", str(cut_dir), "apply", "--approval", "并发锁测试确认", "--accept-default", "--json"]
                    )
                self.assertNotEqual(rc_apply_locked, 0, payload_apply_locked)
                self.assertFalse(payload_apply_locked["ok"])
                self.assertIn(CUT_LOCK_FILENAME, str(payload_apply_locked["results"][0].get("error") or ""))
                self.assertFalse(compiled_path.exists())
            finally:
                _stop_lock_holder_process(proc, ready_file)

            # 2) 释放共享写锁后，polish copy apply 与原地微切均可正常获取锁并成功完成
            rc_apply_ok, payload_apply_ok, _stderr = _run_cli_json(
                ["polish", "copy", str(cut_dir), "apply", "--approval", "并发锁测试确认", "--accept-default", "--json"]
            )
            self.assertEqual(rc_apply_ok, 0, payload_apply_ok)
            self.assertTrue(payload_apply_ok["ok"])
            self.assertTrue(compiled_path.is_file())

            rep_ok = trim_multicam_fillers(
                handoff_path=fx["handoff_path"],
                encoder="libx264",
                lock_timeout_s=2.0,
            )
            self.assertTrue(rep_ok["applied"])
            self.assertEqual(rep_ok["audio_cut_count"], 2)


if __name__ == "__main__":
    unittest.main()
