"""Sprint 1 Wave 3 双风格端到端实证测试（真实 FFmpeg + visual_ass + sfx_engine）。

验证核心能力（拒绝假绿）：
1. 执行断层 #1 彻底消除：`orchestrator.py` 无残留硬编码 `sidechaincompress`，全栈音频终混唯一收口至 `sfx_engine --action mix`；
2. 双风格实拍对照（同一段测试视频分别跑 `--style dense-knowledge-v2` 与 `--style ceibs-cinema-restraint`）：
   - 视觉对比：`ceibs` 顶留白区 `alpha == 0`、无进度条、`title_enable_from_ms > 0` 且 FFmpeg 挂 `enable='gte(t,...)'` 并在真实成片帧上开场无顶标/正文起显；`dense-knowledge-v2` 有顶黑压暗与章节进度条；
   - 声学对比：`ceibs` 无侧链抽吸且实测真峰 `TP <= -1.0 dBTP`；`dense-knowledge-v2` 经 `sfx_engine` 侧链避让且实测发声段压低；
3. `-c:v copy` 音频快路径：仅更换 BGM 或仅修改 `polish_style_state.json` 中 `gain_mode`/`dry_windows` 重跑 `render`，验证 100% 命中 `-c:v copy` 且视频码流 MD5 逐字节一致（零视频重编码）；
4. 9:16 横版空镜 `broll_letterbox_y_bottom=0.600` 模糊自填充居中视窗（`gblur` + 下沿锁死 `y=1152`）；
5. `--preview-window 3` 极速预演（输出约 3 秒 `preview.mp4` 且不覆盖全长 `final.mp4`）与 CLI `--style`/`--scene`/`--preview-window` 透传；
6. `picture_locked=True` 多机位护栏在 `--style dense-knowledge-v2` 下依然严守零二次裁切与零跳切缩放。
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

from cutpoint_lab import cli
from cutpoint_lab.brand_profile import default_brand_profile, save_brand_profile
from cutpoint_lab.contracts import (
    SCHEMA_BROLL_PLAN,
    SCHEMA_HANDOFF,
    SCHEMA_POLISH_MANIFEST,
    SCHEMA_SFX_PLAN_V2,
    atomic_write_json,
    file_sha256,
    read_json,
    validate_contract,
)
from cutpoint_lab.polish.copy_sheet import (
    COPY_STATUS_CONFIRMED,
    COPY_STATUS_PENDING,
    apply_copy_sheet,
)
from cutpoint_lab.polish.orchestrator import (
    PolishError,
    PolishOrchestrator,
    compute_bgm_confirm_sha256,
    probe_media_info,
)


REPO_ROOT = Path(__file__).resolve().parents[1]
VISUAL_ASS_DIR = REPO_ROOT / "plugins" / "visual_ass"
ORCHESTRATOR_PATH = REPO_ROOT / "src" / "cutpoint_lab" / "polish" / "orchestrator.py"


def _has_media_toolchain() -> bool:
    return bool(shutil.which("ffmpeg") and shutil.which("ffprobe") and shutil.which("uv"))


def _make_speech_and_video(
    video_path: Path,
    *,
    duration_s: float = 6.0,
    width: int = 640,
    height: int = 360,
    fps: int = 24,
) -> None:
    """生成带真实“发声-长停顿(2.3s)-发声”人声包络的 6 秒测试视频（纯蓝底便于帧像素比对）。"""

    # 0.0-2.5s 发声 (440Hz -16dB)，2.5-4.8s 静音空窗 (2.3s >= 2000ms)，4.8-6.0s 发声
    audio_expr = (
        "aevalsrc=exprs="
        "if(lt(t\\,2.5)+gte(t\\,4.8)\\,0.16*sin(2*PI*440*t)\\,0)"
        f":s=48000:c=stereo:d={duration_s:.3f}"
    )
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-v",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"color=c=#102040:s={width}x{height}:r={fps}:d={duration_s:.3f}",
        "-f",
        "lavfi",
        "-i",
        audio_expr,
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        str(video_path),
    ]
    proc = subprocess.run(cmd, check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"生成测试口播视频失败: {proc.stderr}")


def _make_tone_bgm_wav(path: Path, *, freq_hz: float = 3500.0, duration_s: float = 4.0, gain_db: float = -8.0) -> None:
    """生成指定高频特征正弦 BGM，便于用带通滤波器精确量化侧链避让与换曲生效。"""

    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-v",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency={freq_hz:.1f}:sample_rate=48000:duration={duration_s:.3f}",
        "-af",
        f"volume={gain_db:.1f}dB",
        "-ac",
        "2",
        "-c:a",
        "pcm_s16le",
        str(path),
    ]
    proc = subprocess.run(cmd, check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"生成测试 BGM 失败: {proc.stderr}")


def _make_landscape_broll_video(path: Path, *, duration_s: float = 3.0, width: int = 640, height: int = 360) -> None:
    """生成 16:9 横屏绿色测试空镜。"""

    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-v",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=size={width}x{height}:rate=24:duration={duration_s:.3f}",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        "-an",
        str(path),
    ]
    proc = subprocess.run(cmd, check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"生成横屏空镜失败: {proc.stderr}")


def _measure_band_rms_db(media_path: Path, *, start_s: float, end_s: float, center_hz: float) -> float:
    """用 FFmpeg bandpass + astats 测量指定时间窗与频段的真实 RMS 能量 (dBFS)。"""

    af = (
        f"atrim=start={start_s:.3f}:end={end_s:.3f},asetpts=PTS-STARTPTS,"
        f"bandpass=f={center_hz:.1f}:width_type=h:w=300,"
        "astats=metadata=0:reset=0"
    )
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", str(media_path), "-vn", "-af", af, "-f", "null", "-"],
        capture_output=True,
        text=True,
        check=True,
    )
    matches = re.findall(r"RMS level dB:\s*(-?\d+(?:\.\d+)?|-inf)", proc.stderr)
    if not matches:
        raise AssertionError(f"无法解析 RMS level dB: {proc.stderr[-500:]}")
    raw = matches[-1]
    return -120.0 if raw == "-inf" else float(raw)


def _measure_true_peak_dbtp(media_path: Path) -> float:
    proc = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-nostats",
            "-i",
            str(media_path),
            "-vn",
            "-af",
            "ebur128=peak=true",
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    matches = re.findall(r"\bPeak:\s*(-?\d+(?:\.\d+)?)\s*dBFS", proc.stderr)
    if not matches:
        raise AssertionError(f"无法解析 ebur128 True Peak: {proc.stderr[-500:]}")
    return float(matches[-1])


def _video_stream_md5(mp4_path: Path) -> str:
    """提取 MP4 压缩视频流（-c:v copy）的逐字节 MD5，用于严格验证零视频重编码。"""

    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-v", "error", "-i", str(mp4_path), "-map", "0:v:0", "-c:v", "copy", "-f", "md5", "-"],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _sample_frame_region_mean_luma(mp4_path: Path, *, t_s: float, x: int, y: int, w: int, h: int) -> float:
    """提取视频某时刻指定矩形区域的灰度像素均值（零 PIL，纯 FFmpeg rawvideo gray）。"""

    proc = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-v",
            "error",
            "-ss",
            f"{t_s:.3f}",
            "-i",
            str(mp4_path),
            "-frames:v",
            "1",
            "-vf",
            f"format=gray,crop={w}:{h}:{x}:{y}",
            "-f",
            "rawvideo",
            "pipe:1",
        ],
        capture_output=True,
        check=True,
    )
    data = proc.stdout
    if not data:
        raise AssertionError(f"未能读取视频帧像素: {mp4_path} @ t={t_s}")
    return sum(data) / len(data)


def _inspect_png_alpha_via_visual_ass_venv(png_path: Path) -> dict[str, int]:
    """通过 plugins/visual_ass 隔离环境中的真实 Pillow 核验底图顶区 alpha，严守 Layer 1 零 PIL 红线。"""

    script = (
        "import json, sys; from PIL import Image; "
        "img = Image.open(sys.argv[1]).convert('RGBA'); "
        "w, h = img.size; a = img.getchannel('A'); "
        "top = a.crop((0, 0, w, 150)); "
        "title_band = a.crop((0, 220, w, 420)); "
        "print(json.dumps({"
        "'w': w, 'h': h, "
        "'top_min_a': top.getextrema()[0], "
        "'top_max_a': top.getextrema()[1], "
        "'title_max_a': title_band.getextrema()[1]"
        "}))"
    )
    proc = subprocess.run(
        ["uv", "run", "--project", str(VISUAL_ASS_DIR), "--no-dev", "python", "-c", script, str(png_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"Pillow alpha 检测失败: {proc.stderr}")
    return json.loads(proc.stdout.strip())


def _create_handoff_project(
    root: Path,
    *,
    video_src: Path,
    duration_ms: int = 6000,
    width: int = 640,
    height: int = 360,
    picture_locked: bool = False,
    cuts_ms: list[int] | None = None,
) -> Path:
    exports_dir = root / "exports"
    exports_dir.mkdir(parents=True, exist_ok=True)
    vid_path = exports_dir / "edited.mp4"
    shutil.copy2(video_src, vid_path)
    vid_sha = file_sha256(vid_path)

    srt_path = exports_dir / "edited.srt"
    srt_path.write_text(
        "1\n00:00:00,000 --> 00:00:01,900\n开场引子先留白\n\n"
        "2\n00:00:02,000 --> 00:00:05,800\n正文段落起显常驻标题\n",
        encoding="utf-8",
    )
    cuts_list = [{"timeline_ms": ms, "kind": "sentence_cut", "jump_cut_eligible": True} for ms in (cuts_ms or [])]
    handoff: dict[str, Any] = {
        "schema_version": SCHEMA_HANDOFF,
        "mode": "from_talkcut",
        "project_id": f"dual-style-{root.name}",
        "cut_name": "default",
        "source": {"path": str(vid_path), "duration_ms": duration_ms, "width": width, "height": height, "fps": 24.0},
        "edited": {
            "video_rel_path": "exports/edited.mp4",
            "srt_rel_path": "exports/edited.srt",
            "sha256": vid_sha,
            "duration_ms": duration_ms,
            "width": width,
            "height": height,
            "fps": 24.0,
        },
        "audio": {"sample_rate": 48000, "channels": 2, "measured_lufs": -16.0},
        "pacing": {"speed": 1.0},
        "theme": {"title": "双风格真实对比主标题", "subtitle": "真实端到端实证"},
        "speakers": [{"speaker_id": "spk_0", "label": "主讲", "total_ms": duration_ms, "ratio": 1.0}],
        "chapters": [
            {"chapter_id": "ch_01", "index": 1, "short_title": "引子", "start_ms": 0, "end_ms": 2000},
            {"chapter_id": "ch_02", "index": 2, "short_title": "正文", "start_ms": 2000, "end_ms": duration_ms},
        ],
        "quotes": [],
        "segments": [
            {"id": "seg_0001", "start_ms": 0, "end_ms": 1900, "text": "开场引子先留白"},
            {"id": "seg_0002", "start_ms": 2000, "end_ms": 5800, "text": "正文段落起显常驻标题"},
        ],
        "source_spans": [
            {"span_index": 0, "source_start_ms": 0, "source_end_ms": duration_ms, "out_start_ms": 0, "out_end_ms": duration_ms, "speed": 1.0}
        ],
        "cuts_ms": list(cuts_ms or []),
        "cuts": cuts_list,
        "qc": {
            "machine_qc": {"status": "pass"},
            "semantic_review": {"status": "pass", "issues_found": 0},
            "copy_confirmation": {"status": "pending"},
            "human_review": {"status": "pending"},
        },
    }
    if picture_locked:
        handoff["x_multicam"] = {"picture_locked": True, "shot_count": 3}
    assert validate_contract(handoff, SCHEMA_HANDOFF) == []
    return atomic_write_json(root / "handoff.json", handoff)


def _confirm_gate2_copy(orch: PolishOrchestrator, handoff_path: Path, *, style: str | None = None, scene: str | None = None) -> dict[str, Any]:
    init_res = orch.init_project(handoff_path, aspect="9:16", framing="center", style=style, scene=scene)
    sheet_path = Path(init_res["copy_sheet_path"])
    sheet_txt = sheet_path.read_text(encoding="utf-8").replace(COPY_STATUS_PENDING, COPY_STATUS_CONFIRMED)
    sheet_path.write_text(sheet_txt, encoding="utf-8")
    apply_copy_sheet(init_res["polish_spec_path"], sheet_path, approval="Wave 3 双风格自动化实证锁版")
    return init_res


class PolishV3DualStyleTests(unittest.TestCase):
    """Wave 3 主编排双风格端到端、音频收口、快路径与预演实证测试。"""

    def test_orchestrator_has_zero_hardcoded_sidechaincompress(self) -> None:
        source_text = ORCHESTRATOR_PATH.read_text(encoding="utf-8")
        self.assertNotIn("sidechaincompress", source_text)

    @unittest.skipUnless(_has_media_toolchain(), "需要本机 ffmpeg、ffprobe 与 uv")
    def test_dual_style_visual_acoustic_fastpath_letterbox_and_preview_e2e(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-polish-v3-dual-") as tmp:
            root = Path(tmp)
            shared_video = root / "speech_6s.mp4"
            bgm_a = root / "bgm_a_3500hz.wav"
            bgm_b = root / "bgm_b_2200hz.wav"
            broll_16x9 = root / "broll_landscape.mp4"

            _make_speech_and_video(shared_video, duration_s=6.0)
            _make_tone_bgm_wav(bgm_a, freq_hz=3500.0, duration_s=4.0, gain_db=-8.0)
            _make_tone_bgm_wav(bgm_b, freq_hz=2200.0, duration_s=4.0, gain_db=-8.0)
            _make_landscape_broll_video(broll_16x9, duration_s=3.0)

            orch = PolishOrchestrator(repo_root=REPO_ROOT)

            # ==================== 1. dense-knowledge-v2 ====================
            dense_dir = root / "proj_dense"
            dense_handoff = _create_handoff_project(dense_dir, video_src=shared_video, cuts_ms=[2500, 4500])
            _confirm_gate2_copy(orch, dense_handoff, style="dense-knowledge-v2", scene="solo-talking-head")

            dense_res = orch.render(
                dense_handoff,
                aspect="9:16",
                framing="center",
                style="dense-knowledge-v2",
                scene="solo-talking-head",
                bgm_path=bgm_a,
                encoder="libx264",
                skip_cover=True,
                skip_review_board=True,
            )
            self.assertTrue(dense_res["ok"])
            dense_manifest = dense_res["manifest"]
            self.assertEqual(validate_contract(dense_manifest, SCHEMA_POLISH_MANIFEST), [])
            self.assertEqual(dense_manifest["pipeline_config"]["style_pack"], "dense-knowledge-v2")
            self.assertEqual(dense_manifest["pipeline_config"]["audio_mix_engine"], "sfx_engine")
            self.assertEqual(dense_manifest["pipeline_config"]["gain_mode"], "sidechain")
            self.assertTrue(dense_manifest["pipeline_config"]["scrim_enabled"])
            self.assertTrue(dense_manifest["pipeline_config"]["progress_bar_enabled"])
            self.assertEqual(dense_manifest["pipeline_config"]["title_enable_from_ms"], 0)
            self.assertTrue(dense_res["filter_summary"]["jump_cut_applied"])
            self.assertTrue(dense_res["filter_summary"]["master_audio_used"])

            dense_fc = Path(dense_res["filter_complex_path"]).read_text(encoding="utf-8")
            self.assertNotIn("sidechaincompress", dense_fc)
            self.assertNotIn("enable='gte(t,", dense_fc)

            dense_bg = dense_dir / "polish" / dense_manifest["outputs"]["backdrop_png"]["rel_path"]
            dense_px = _inspect_png_alpha_via_visual_ass_venv(dense_bg)
            self.assertGreater(dense_px["top_min_a"], 0, f"dense-knowledge-v2 顶部应有渐变压暗: {dense_px}")
            self.assertGreater(dense_px["top_max_a"], 0)

            dense_ass = dense_dir / "polish" / dense_manifest["outputs"]["subtitles"]["ass_rel_path"]
            self.assertIn("Dialogue: 1,", dense_ass.read_text(encoding="utf-8"))

            dense_mp4 = dense_dir / "polish" / dense_manifest["outputs"]["final_video"]["rel_path"]
            self.assertTrue(dense_manifest["qc"]["machine_qc"]["decode_ok"])
            self.assertTrue(dense_manifest["qc"]["machine_qc"]["color_bt709_ok"])
            self.assertLessEqual(_measure_true_peak_dbtp(dense_mp4), -1.0)

            # ==================== 2. ceibs-cinema-restraint (+ 16:9 letterbox_blur 空镜) ====================
            ceibs_dir = root / "proj_ceibs"
            ceibs_handoff = _create_handoff_project(ceibs_dir, video_src=shared_video, cuts_ms=[2500, 4500])
            _confirm_gate2_copy(orch, ceibs_handoff, style="ceibs-cinema-restraint", scene="multi-person-interview")

            broll_plan_path = atomic_write_json(
                ceibs_dir / "broll" / "broll_plan.json",
                {
                    "schema_version": SCHEMA_BROLL_PLAN,
                    "project_id": "dual-style-proj_ceibs",
                    "cut_name": "default",
                    "handoff_sha256": file_sha256(ceibs_handoff),
                    "status": "locked",
                    "assets_ready": True,
                    "slots": [
                        {
                            "slot_id": "br_letterbox_01",
                            "enabled": True,
                            "start_ms": 3800,
                            "end_ms": 5000,
                            "mode": "cover",
                            "local_path": str(broll_16x9),
                            "fade_ms": 120,
                            "mute_audio": True,
                        }
                    ],
                },
            )

            ceibs_res = orch.render(
                ceibs_handoff,
                aspect="9:16",
                framing="center",
                style="ceibs-cinema-restraint",
                scene="multi-person-interview",
                broll_plan_path=broll_plan_path,
                bgm_path=bgm_a,
                encoder="libx264",
                skip_cover=True,
                skip_review_board=True,
            )
            self.assertTrue(ceibs_res["ok"])
            ceibs_manifest = ceibs_res["manifest"]
            self.assertEqual(validate_contract(ceibs_manifest, SCHEMA_POLISH_MANIFEST), [])
            self.assertEqual(ceibs_manifest["pipeline_config"]["style_pack"], "ceibs-cinema-restraint")
            self.assertEqual(ceibs_manifest["pipeline_config"]["audio_mix_engine"], "sfx_engine")
            self.assertEqual(ceibs_manifest["pipeline_config"]["gain_mode"], "macro_swell")
            self.assertFalse(ceibs_manifest["pipeline_config"]["scrim_enabled"])
            self.assertFalse(ceibs_manifest["pipeline_config"]["progress_bar_enabled"])
            self.assertEqual(ceibs_manifest["pipeline_config"]["title_enable_from_ms"], 2000)
            self.assertAlmostEqual(ceibs_manifest["pipeline_config"]["broll_letterbox_y_bottom"], 0.6, places=3)
            self.assertFalse(ceibs_res["filter_summary"]["jump_cut_applied"])
            self.assertEqual(ceibs_res["filter_summary"]["broll_letterbox_applied"], 1)
            self.assertEqual(ceibs_res["filter_summary"]["broll_letterbox_y_bottom_px"], 1152)

            ceibs_fc = Path(ceibs_res["filter_complex_path"]).read_text(encoding="utf-8")
            self.assertNotIn("sidechaincompress", ceibs_fc)
            self.assertIn("enable='gte(t,2.000)'", ceibs_fc)
            self.assertIn("gblur=", ceibs_fc)
            self.assertIn("overlay=x=(W-w)/2:y=1152-h", ceibs_fc)

            # 视觉像素实测：ceibs 静态底图顶留白区 alpha == 0，标题区存在文字像素，ASS 无进度条
            ceibs_bg = ceibs_dir / "polish" / ceibs_manifest["outputs"]["backdrop_png"]["rel_path"]
            ceibs_px = _inspect_png_alpha_via_visual_ass_venv(ceibs_bg)
            self.assertEqual(ceibs_px["top_max_a"], 0, f"ceibs 顶部非字区 alpha 必须严格为 0: {ceibs_px}")
            self.assertGreater(ceibs_px["title_max_a"], 0, f"ceibs 标题区应绘制正文顶标: {ceibs_px}")

            ceibs_ass = ceibs_dir / "polish" / ceibs_manifest["outputs"]["subtitles"]["ass_rel_path"]
            self.assertNotIn("Dialogue: 1,", ceibs_ass.read_text(encoding="utf-8"))

            ceibs_mp4 = ceibs_dir / "polish" / ceibs_manifest["outputs"]["final_video"]["rel_path"]
            self.assertTrue(ceibs_manifest["qc"]["machine_qc"]["decode_ok"])
            self.assertTrue(ceibs_manifest["qc"]["machine_qc"]["color_bt709_ok"])

            # 真实成片像素对比：t=0.8s (开场段) 标题区无白字，t=3.0s (正文段 >= 2.5s) 顶标起显亮度显著升高
            opening_luma = _sample_frame_region_mean_luma(ceibs_mp4, t_s=0.8, x=100, y=260, w=760, h=140)
            body_luma = _sample_frame_region_mean_luma(ceibs_mp4, t_s=3.0, x=100, y=260, w=760, h=140)
            self.assertGreater(
                body_luma - opening_luma,
                3.0,
                f"ceibs 顶标应在正文起显 (t>=2.5s): opening_luma={opening_luma:.2f}, body_luma={body_luma:.2f}",
            )

            # ==================== 3. 声学对比：sfx_engine 统一路径，ceibs 无侧链抽吸且 TP <= -1.0 dBTP ====================
            ceibs_tp = _measure_true_peak_dbtp(ceibs_mp4)
            self.assertLessEqual(ceibs_tp, -1.0, f"ceibs 真峰值超标: {ceibs_tp:.2f} dBTP")

            dense_bgm_speech = _measure_band_rms_db(dense_mp4, start_s=0.8, end_s=2.0, center_hz=3500.0)
            dense_bgm_gap = _measure_band_rms_db(dense_mp4, start_s=3.1, end_s=4.3, center_hz=3500.0)
            ceibs_bgm_speech = _measure_band_rms_db(ceibs_mp4, start_s=0.8, end_s=2.0, center_hz=3500.0)
            ceibs_bgm_gap = _measure_band_rms_db(ceibs_mp4, start_s=3.1, end_s=4.3, center_hz=3500.0)

            # dense-knowledge-v2 (sidechain) 发声段明显压低 BGM，而 ceibs (macro_swell) 发声段不被侧链抽吸
            self.assertGreater(
                dense_bgm_gap - dense_bgm_speech,
                3.0,
                f"dense sidechain 应在发声段明显避让: speech={dense_bgm_speech:.2f}, gap={dense_bgm_gap:.2f}",
            )
            self.assertGreater(
                ceibs_bgm_speech,
                dense_bgm_speech + 2.5,
                f"ceibs 发声段不应被侧链抽吸压低: ceibs={ceibs_bgm_speech:.2f}, dense={dense_bgm_speech:.2f}",
            )
            self.assertGreater(
                ceibs_bgm_gap,
                ceibs_bgm_speech + 1.0,
                f"ceibs macro_swell 应在 2.3s 长静音窗温和推乐: speech={ceibs_bgm_speech:.2f}, gap={ceibs_bgm_gap:.2f}",
            )

            # ==================== 4. -c:v copy 音频快路径实证（只换 BGM，零视频重编码） ====================
            md5_before_bgm_swap = _video_stream_md5(ceibs_mp4)
            remux_res = orch.render(
                ceibs_handoff,
                aspect="9:16",
                framing="center",
                style="ceibs-cinema-restraint",
                scene="multi-person-interview",
                broll_plan_path=broll_plan_path,
                bgm_path=bgm_b,
                encoder="libx264",
                skip_cover=True,
                skip_review_board=True,
            )
            self.assertTrue(remux_res["ok"])
            self.assertTrue(remux_res["manifest"]["pipeline_config"]["audio_only_remux_used"])
            self.assertIn("final_video_track", remux_res["manifest"]["execution"]["cache_hits"])
            self.assertIn("final_audio_remux", remux_res["manifest"]["execution"]["cache_misses"])
            self.assertIn("copy", remux_res["ffmpeg_command"])
            self.assertEqual(
                _video_stream_md5(ceibs_mp4),
                md5_before_bgm_swap,
                "仅换 BGM 必须命中 -c:v copy，视频码流 MD5 必须逐字节一致",
            )
            # 确认音频确实替换为了 2200Hz 的 bgm_b
            new_2200 = _measure_band_rms_db(ceibs_mp4, start_s=0.8, end_s=2.0, center_hz=2200.0)
            old_3500 = _measure_band_rms_db(ceibs_mp4, start_s=0.8, end_s=2.0, center_hz=3500.0)
            self.assertGreater(new_2200, old_3500 + 10.0)

            # 再通过 polish_style_state.json 仅改 gain_mode + dry_windows，同样 100% 命中 -c:v copy 快路径
            updated_bgm_cfg = {
                "bgm_path": str(bgm_b),
                "gain_mode": "static",
                "bgm_volume_db": -18.0,
                "dry_windows": [{"start_ms": 2800, "end_ms": 4400, "fade_ms": 150}],
                "no_bgm": False,
            }
            atomic_write_json(
                ceibs_dir / "polish_style_state.json",
                {
                    "scene": "multi-person-interview",
                    "pack_id": "ceibs-cinema-restraint",
                    "tweaks": {},
                    "bgm_config": updated_bgm_cfg,
                    "bgm_confirm_sha256": compute_bgm_confirm_sha256(updated_bgm_cfg, ceibs_dir)[0],
                },
            )
            state_remux_res = orch.render(
                ceibs_handoff,
                aspect="9:16",
                framing="center",
                broll_plan_path=broll_plan_path,
                encoder="libx264",
                skip_cover=True,
                skip_review_board=True,
            )
            self.assertTrue(state_remux_res["ok"])
            self.assertEqual(state_remux_res["manifest"]["pipeline_config"]["gain_mode"], "static")
            self.assertTrue(state_remux_res["manifest"]["pipeline_config"]["audio_only_remux_used"])
            self.assertEqual(_video_stream_md5(ceibs_mp4), md5_before_bgm_swap)
            # 验证 dry_window [2.8s, 4.4s] 内（避开 3.8s broll_in 拟音点，测 [2.95s, 3.55s]）2200Hz BGM 被彻底静音
            dry_2200 = _measure_band_rms_db(ceibs_mp4, start_s=2.95, end_s=3.55, center_hz=2200.0)
            wet_2200 = _measure_band_rms_db(ceibs_mp4, start_s=0.8, end_s=2.0, center_hz=2200.0)
            self.assertLess(dry_2200, wet_2200 - 25.0, f"dry_window 应彻底静音 BGM: dry={dry_2200:.2f}, wet={wet_2200:.2f}")

            # ==================== 5. --preview-window 3 极速预演（via CLI） ====================
            full_dur_before = probe_media_info(ceibs_mp4)["duration_ms"]
            buf_out = io.StringIO()
            buf_err = io.StringIO()
            with redirect_stdout(buf_out), redirect_stderr(buf_err):
                rc = cli.main(
                    [
                        "polish",
                        "render",
                        str(ceibs_handoff),
                        "--style",
                        "ceibs-cinema-restraint",
                        "--scene",
                        "multi-person-interview",
                        "--preview-window",
                        "3",
                        "--framing",
                        "center",
                        "--encoder",
                        "libx264",
                        "--no-cover",
                        "--skip-review-board",
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0, msg=f"CLI preview render failed: stdout={buf_out.getvalue()} stderr={buf_err.getvalue()}")
            cli_payload = json.loads(buf_out.getvalue())
            self.assertTrue(cli_payload["ok"])
            res_item = cli_payload["results"][0]
            self.assertEqual(res_item["style_pack"], "ceibs-cinema-restraint")
            self.assertEqual(res_item["scene"], "multi-person-interview")
            preview_mp4 = Path(res_item["outputs"]["final_video"])
            self.assertEqual(preview_mp4.name, "preview.mp4")
            self.assertTrue(preview_mp4.is_file())
            prev_dur_ms = probe_media_info(preview_mp4)["duration_ms"]
            self.assertGreaterEqual(prev_dur_ms, 2500)
            self.assertLessEqual(prev_dur_ms, 3500)
            # 预演绝不覆盖完整 6s final.mp4
            self.assertEqual(probe_media_info(ceibs_mp4)["duration_ms"], full_dur_before)

    @unittest.skipUnless(_has_media_toolchain(), "需要本机 ffmpeg、ffprobe 与 uv")
    def test_picture_locked_guardrail_overrides_dense_jump_cut_zoom(self) -> None:
        """物理多机位 picture_locked=True 时，即便指定 dense-knowledge-v2 也严守零二次裁切与零跳切缩放。"""

        with tempfile.TemporaryDirectory(prefix="test-polish-v3-locked-") as tmp:
            root = Path(tmp)
            src_vid = root / "locked_4s.mp4"
            _make_speech_and_video(src_vid, duration_s=4.0)
            handoff = _create_handoff_project(
                root / "proj_locked",
                video_src=src_vid,
                duration_ms=4000,
                picture_locked=True,
                cuts_ms=[1500, 2800],
            )
            orch = PolishOrchestrator(repo_root=REPO_ROOT)
            res = orch.render(
                handoff,
                aspect="9:16",
                framing="auto",
                style="dense-knowledge-v2",
                visual_only=True,
                allow_unconfirmed_copy=True,
                dry_run=True,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["manifest"]["pipeline_config"]["framing_tier"], "center")
            self.assertFalse(res["filter_summary"]["jump_cut_applied"])
            self.assertIn("picture_locked_zero_zoom", res["effective_plan"]["guardrails_applied"])
            self.assertFalse(res["effective_plan"]["camera"]["jump_cut_zoom"])
            self.assertEqual(res["effective_plan"]["camera"]["zoom_scale"], 1.0)

    @unittest.skipUnless(_has_media_toolchain(), "需要本机 ffmpeg、ffprobe 与 uv")
    def test_cli_polish_init_style_and_scene_persisted(self) -> None:
        """校验 `pe polish init --style ... --scene ... --json` 透传并持久化三维风格选择。"""

        with tempfile.TemporaryDirectory(prefix="test-polish-v3-cli-init-") as tmp:
            root = Path(tmp)
            src_vid = root / "init_3s.mp4"
            _make_speech_and_video(src_vid, duration_s=3.0)
            handoff = _create_handoff_project(root / "proj_init", video_src=src_vid, duration_ms=3000)

            buf_out = io.StringIO()
            buf_err = io.StringIO()
            with redirect_stdout(buf_out), redirect_stderr(buf_err):
                rc = cli.main(
                    [
                        "polish",
                        "init",
                        str(handoff),
                        "--style",
                        "supplier-talking-head-v1",
                        "--scene",
                        "solo-talking-head",
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0, msg=f"stdout={buf_out.getvalue()} stderr={buf_err.getvalue()}")
            payload = json.loads(buf_out.getvalue())
            self.assertTrue(payload["ok"])
            item = payload["results"][0]
            self.assertEqual(item["style_pack"], "supplier-talking-head-v1")
            self.assertEqual(item["scene"], "solo-talking-head")
            self.assertTrue(item["effective_plan_sha256"])
            spec_data = json.loads(Path(item["polish_spec_path"]).read_text(encoding="utf-8"))
            self.assertEqual(spec_data["style_pack"], "supplier-talking-head-v1")
            self.assertEqual(spec_data["scene"], "solo-talking-head")

    @unittest.skipUnless(_has_media_toolchain(), "需要本机 ffmpeg、ffprobe 与 uv")
    def test_p1_03_05_music_lock_brand_precedence_and_tweaks_bgm_none(self) -> None:
        """P1-03 + P1-05: 音乐锁正式渲染门禁（缺锁/旧锁/同路径换曲拦死，确认/预演/force放行）、品牌优先级与干声覆写。"""
        with tempfile.TemporaryDirectory(prefix="test-polish-v3-p103-05-") as tmp:
            root = Path(tmp)
            src_vid = root / "clip_3s.mp4"
            _make_speech_and_video(src_vid, duration_s=3.0)
            bgm = root / "bgm.wav"
            _make_tone_bgm_wav(bgm, freq_hz=3500.0, duration_s=3.0, gain_db=-10.0)
            proj_dir = root / "proj"
            handoff = _create_handoff_project(proj_dir, video_src=src_vid, duration_ms=3000)

            brands_dir = root / "brands"
            custom_brand = default_brand_profile("my-studio-brand")
            save_brand_profile(custom_brand, brands_dir=brands_dir, confirm=True)

            orch = PolishOrchestrator(repo_root=REPO_ROOT)
            init_res = orch.init_project(handoff, aspect="9:16", framing="center", brands_dir=brands_dir)
            sheet = Path(init_res["copy_sheet_path"])
            sheet.write_text(sheet.read_text(encoding="utf-8").replace(COPY_STATUS_PENDING, COPY_STATUS_CONFIRMED), encoding="utf-8")
            apply_copy_sheet(init_res["polish_spec_path"], sheet, approval="确认锁版")

            # 1) P1-03: 存在 polish_style_state.json 且缺少 bgm_confirm_sha256 -> 正式渲染必须拦截
            bgm_cfg = {"bgm_path": str(bgm), "gain_mode": "static", "bgm_volume_db": -16.0, "no_bgm": False}
            state_path = proj_dir / "polish_style_state.json"
            atomic_write_json(
                state_path,
                {
                    "scene": "solo-talking-head",
                    "pack_id": "ceibs-cinema-restraint",
                    "brand_id": "my-studio-brand",
                    "tweaks": {},
                    "bgm_config": bgm_cfg,
                },
            )
            with self.assertRaises(PolishError) as ctx_unconfirmed:
                orch.render(handoff, aspect="9:16", framing="center", brands_dir=brands_dir, encoder="libx264", skip_cover=True, skip_review_board=True)
            self.assertIn("Gate 2 音乐", str(ctx_unconfirmed.exception))

            # --preview-window 预演允许绕过音乐锁
            prev_res = orch.render(
                handoff, aspect="9:16", framing="center", brands_dir=brands_dir,
                preview_window=1.5, encoder="libx264", skip_cover=True, skip_review_board=True,
            )
            self.assertTrue(prev_res["ok"])

            # 确认 bgm_confirm_sha256 后正式渲染放行，且 P1-05 选用状态中保存的 brand_id
            confirm_sha, _ = compute_bgm_confirm_sha256(bgm_cfg, proj_dir)
            atomic_write_json(
                state_path,
                {
                    "scene": "solo-talking-head",
                    "pack_id": "ceibs-cinema-restraint",
                    "brand_id": "my-studio-brand",
                    "tweaks": {},
                    "bgm_config": bgm_cfg,
                    "bgm_confirm_sha256": confirm_sha,
                },
            )
            ok_res = orch.render(
                handoff, aspect="9:16", framing="center", brands_dir=brands_dir,
                encoder="libx264", skip_cover=True, skip_review_board=True,
            )
            self.assertTrue(ok_res["ok"])
            self.assertEqual(ok_res["manifest"]["inputs"]["brand_id"], "my-studio-brand")

            # 同路径替换音频文件字节 -> 原 bgm_confirm_sha256 立即失效并阻断正式渲染
            _make_tone_bgm_wav(bgm, freq_hz=1800.0, duration_s=3.0, gain_db=-10.0)
            with self.assertRaises(PolishError) as ctx_replaced:
                orch.render(handoff, aspect="9:16", framing="center", brands_dir=brands_dir, encoder="libx264", skip_cover=True, skip_review_board=True)
            self.assertIn("Gate 2 音乐", str(ctx_replaced.exception))

            # allow_unconfirmed_bgm=True 放行
            bypass_res = orch.render(
                handoff, aspect="9:16", framing="center", brands_dir=brands_dir,
                allow_unconfirmed_bgm=True, encoder="libx264", skip_cover=True, skip_review_board=True, dry_run=True,
            )
            self.assertTrue(bypass_res["ok"])

            # 2) P1-05: tweaks 设 bgm_mode="none" 时，即便 bgm_config 残留旧 bgm_path 也必须归零无曲
            atomic_write_json(
                state_path,
                {
                    "scene": "solo-talking-head",
                    "pack_id": "ceibs-cinema-restraint",
                    "brand_id": "my-studio-brand",
                    "tweaks": {"audio": {"bgm_mode": "none"}},
                    "bgm_config": bgm_cfg,
                },
            )
            none_res = orch.render(
                handoff, aspect="9:16", framing="center", brands_dir=brands_dir,
                allow_unconfirmed_bgm=True, encoder="libx264", skip_cover=True, skip_review_board=True,
            )
            self.assertTrue(none_res["ok"])
            self.assertEqual(none_res["audio_mix"]["bgm_segment_count"], 0)
            final_mp4 = proj_dir / "polish" / "final.mp4"
            # 在 2.55..2.95s 静音空窗实测 1800Hz，验证残留旧 bgm_path 被 tweaks.bgm_mode=none 彻底归零
            self.assertLess(_measure_band_rms_db(final_mp4, start_s=2.55, end_s=2.95, center_hz=1800.0), -75.0)

    @unittest.skipUnless(_has_media_toolchain(), "需要本机 ffmpeg、ffprobe 与 uv")
    def test_p1_06_08_style_switch_sfx_refresh_sfx_off_bgm_and_qc_fail_guard(self) -> None:
        """P1-06 + P1-08: 切风格刷新自动音效保留人工事件、--sfx off 保留多段 BGM、默认有声走母带及 QC 失败护栏。"""
        with tempfile.TemporaryDirectory(prefix="test-polish-v3-p106-08-") as tmp:
            root = Path(tmp)
            src_vid = root / "clip_4s.mp4"
            _make_speech_and_video(src_vid, duration_s=4.0)
            bgm_a = root / "bgm_a.wav"
            bgm_b = root / "bgm_b.wav"
            _make_tone_bgm_wav(bgm_a, freq_hz=1500.0, duration_s=2.0, gain_db=-10.0)
            _make_tone_bgm_wav(bgm_b, freq_hz=3500.0, duration_s=2.0, gain_db=-10.0)

            proj_dir = root / "proj"
            handoff = _create_handoff_project(proj_dir, video_src=src_vid, duration_ms=4000, cuts_ms=[1000, 2500])
            orch = PolishOrchestrator(repo_root=REPO_ROOT)

            # 1) P1-08: 无显式风格与 BGM 的普通有声出口也必须走 sfx_engine 统一母带与真峰验证
            plain_res = orch.render(
                handoff, aspect="9:16", framing="center",
                allow_unconfirmed_copy=True, encoder="libx264", skip_cover=True, skip_review_board=True,
            )
            self.assertTrue(plain_res["ok"])
            self.assertEqual(plain_res["manifest"]["pipeline_config"]["audio_mix_engine"], "sfx_engine")
            final_mp4 = proj_dir / "polish" / "final.mp4"
            self.assertLessEqual(_measure_true_peak_dbtp(final_mp4), -1.0)
            good_final_sha = file_sha256(final_mp4)

            # 模拟机器质检真峰值超限 -> 严禁覆盖既有 final.mp4 且直接抛 PolishError
            def _bad_qc(*args: Any, **kwargs: Any) -> dict[str, Any]:
                return {
                    "status": "fail",
                    "checked_at": "2026-11-30T00:00:00Z",
                    "decode_ok": True,
                    "audio_lufs_ok": True,
                    "true_peak_ok": False,
                    "audio_measurement_failed": False,
                    "audio_qc_status": "fail",
                    "is_silence": False,
                    "color_bt709_ok": True,
                    "measured_lufs": -14.0,
                    "measured_true_peak_dbtp": 0.4,
                    "video_info": {"has_audio": True, "duration_ms": 4000, "width": 1080, "height": 1920, "fps": 24.0, "bitrate_kbps": 1000, "file_size_bytes": 1000, "codec": "h264", "color_space": "bt709"},
                    "warnings": ["真峰值 0.40 dBTP 超过 -1.0 dBTP 护栏"],
                }

            with mock.patch("cutpoint_lab.polish.orchestrator.run_machine_qc", side_effect=_bad_qc):
                with self.assertRaises(PolishError) as ctx_qc:
                    orch.render(
                        handoff, aspect="9:16", framing="center",
                        allow_unconfirmed_copy=True, encoder="libx264", skip_cover=True, skip_review_board=True, force=True,
                    )
            self.assertIn("机器质检硬拦截", str(ctx_qc.exception))
            self.assertEqual(file_sha256(final_mp4), good_final_sha, "QC 失败绝不得覆写原有合格成片")

            # 2) P1-06: dense 生成自动音效（含正片花字音效）-> 追加 manual 事件 -> 切 ceibs 后自动事件按新风格刷新且 manual 存活
            ov_path = atomic_write_json(
                root / "overlay_spec.json",
                {
                    "schema_version": "talkcut.overlay_spec/v1",
                    "project_id": "dual-style-proj",
                    "cut_name": "default",
                    "canvas": {"width": 1080, "height": 1920, "fps": 24.0, "duration_ms": 4000},
                    "backend": {"preferred": "auto"},
                    "events": [
                        {"event_id": "ov_body_slam", "kind": "slam", "start_ms": 2600, "end_ms": 3400, "section": "body"},
                    ],
                },
            )
            res_dense = orch.render(
                handoff, aspect="9:16", framing="center", style="dense-knowledge-v2",
                overlay_spec_path=ov_path,
                allow_unconfirmed_copy=True, dry_run=True,
            )
            self.assertTrue(res_dense["ok"])
            sfx_path = proj_dir / "polish" / "sfx_plan.json"
            self.assertTrue(sfx_path.is_file())
            dense_plan = read_json(sfx_path)
            dense_refs = [ev.get("trigger_ref_id") for ev in (dense_plan.get("events") or [])]
            self.assertIn("ov_body_slam", dense_refs, "dense-knowledge-v2 必须为正片 overlay 生成花字音效")

            manual_ev = {
                "sfx_id": "manual_keep_01",
                "origin": "manual",
                "enabled": True,
                "play_at_ms": 1800,
                "trigger_source": "manual",
                "asset": {"local_path": str(bgm_a)},
                "envelope": {"gain_db": -16.0},
            }
            dense_plan["events"] = list(dense_plan["events"]) + [manual_ev]
            atomic_write_json(sfx_path, dense_plan)

            res_ceibs = orch.render(
                handoff, aspect="9:16", framing="center", style="ceibs-cinema-restraint",
                overlay_spec_path=ov_path,
                allow_unconfirmed_copy=True, dry_run=True,
            )
            self.assertTrue(res_ceibs["ok"])
            ceibs_plan = read_json(sfx_path)
            ceibs_ids = [ev.get("sfx_id") for ev in (ceibs_plan.get("events") or [])]
            ceibs_refs = [ev.get("trigger_ref_id") for ev in (ceibs_plan.get("events") or [])]
            self.assertIn("manual_keep_01", ceibs_ids, "切风格刷新自动 SFX 时必须保留 manual 事件")
            self.assertNotIn("ov_body_slam", ceibs_refs, "切至 ceibs 必须刷新旧 sfx_plan 并清除正片花字音效")
            # ceibs 内置 section_overrides.opening.pacing.transition="short_blur" 必须生效落入滤镜图
            self.assertIn("gblur=", Path(res_ceibs["filter_complex_path"]).read_text(encoding="utf-8"))

            # 3) P1-06: --sfx off 仅跳过本轮 SFX 渲染，绝不清空/覆写磁盘正式 sfx_plan.json 中的 manual 事件或写入假缓存指纹
            res_sfx_off_formal = orch.render(
                handoff, aspect="9:16", framing="center", style="dense-knowledge-v2",
                overlay_spec_path=ov_path, disable_sfx=True,
                allow_unconfirmed_copy=True, dry_run=True,
            )
            self.assertTrue(res_sfx_off_formal["ok"])
            self.assertEqual(res_sfx_off_formal["audio_mix"]["sfx_events_count"], 0)
            disk_after_off = read_json(sfx_path)
            disk_ids_after_off = [ev.get("sfx_id") for ev in (disk_after_off.get("events") or [])]
            self.assertIn("manual_keep_01", disk_ids_after_off, "--sfx off 严禁覆写清空正式 sfx_plan.json 中的 manual 事件")

            # 再次恢复开启 SFX：必须按 dense 刷新出自动事件且依然保留 manual_keep_01（证明 --sfx off 未登记假缓存指纹）
            res_sfx_on_again = orch.render(
                handoff, aspect="9:16", framing="center", style="dense-knowledge-v2",
                overlay_spec_path=ov_path, disable_sfx=False,
                allow_unconfirmed_copy=True, dry_run=True,
            )
            self.assertTrue(res_sfx_on_again["ok"])
            restored_plan = read_json(sfx_path)
            restored_ids = [ev.get("sfx_id") for ev in (restored_plan.get("events") or [])]
            restored_refs = [ev.get("trigger_ref_id") for ev in (restored_plan.get("events") or [])]
            self.assertIn("manual_keep_01", restored_ids, "恢复开启 SFX 后 manual 事件必须仍在")
            self.assertIn("ov_body_slam", restored_refs, "恢复开启 SFX 后自动事件必须正常刷新，不得被 --sfx off 的假缓存阻断")

            # 4) P1-06: 显式传入多段 sfx_plan + --sfx off 清空本轮音效事件但保留多段 bgm_segments
            multi_sfx = {
                "schema_version": SCHEMA_SFX_PLAN_V2,
                "gain_mode": "static",
                "bgm_segments": [
                    {"segment_id": "m1", "start_ms": 0, "end_ms": 2000, "track_path": str(bgm_a), "volume_db": -16.0, "fade_in_ms": 100, "fade_out_ms": 100},
                    {"segment_id": "m2", "start_ms": 2000, "end_ms": 4000, "track_path": str(bgm_b), "volume_db": -16.0, "fade_in_ms": 100, "fade_out_ms": 100},
                ],
                "dry_windows": [],
                "events": [manual_ev],
            }
            multi_path = atomic_write_json(root / "multi_sfx.json", multi_sfx)
            res_sfx_off = orch.render(
                handoff, aspect="9:16", framing="center",
                sfx_plan_path=multi_path, disable_sfx=True,
                allow_unconfirmed_copy=True, dry_run=True,
            )
            self.assertTrue(res_sfx_off["ok"])
            self.assertEqual(res_sfx_off["audio_mix"]["bgm_segment_count"], 2)
            self.assertEqual(res_sfx_off["audio_mix"]["sfx_events_count"], 0)

    @unittest.skipUnless(_has_media_toolchain(), "需要本机 ffmpeg、ffprobe 与 uv")
    def test_p1_11_12_in_place_broll_invalidates_video_sig_and_preview_isolation(self) -> None:
        """P1-11 + P1-12: 同名原地替换 B-roll 强制重编禁用 -c:v copy；非 center+NLE 预演零污染正式计划与产物。"""
        with tempfile.TemporaryDirectory(prefix="test-polish-v3-p111-12-") as tmp:
            root = Path(tmp)
            src_vid = root / "clip_4s.mp4"
            _make_speech_and_video(src_vid, duration_s=4.0)
            bgm_a = root / "bgm_a.wav"
            bgm_b = root / "bgm_b.wav"
            _make_tone_bgm_wav(bgm_a, freq_hz=3200.0, duration_s=4.0, gain_db=-12.0)
            _make_tone_bgm_wav(bgm_b, freq_hz=2000.0, duration_s=4.0, gain_db=-12.0)

            proj_dir = root / "proj"
            handoff = _create_handoff_project(proj_dir, video_src=src_vid, duration_ms=4000)
            broll_file = root / "shared_broll.mp4"
            _make_landscape_broll_video(broll_file, duration_s=2.0, width=640, height=360)
            broll_plan = atomic_write_json(
                root / "broll_plan.json",
                {
                    "schema_version": SCHEMA_BROLL_PLAN,
                    "project_id": "test-p111",
                    "cut_name": "default",
                    "handoff_sha256": file_sha256(handoff),
                    "status": "locked",
                    "assets_ready": True,
                    "slots": [
                        {
                            "slot_id": "br_01",
                            "enabled": True,
                            "start_ms": 1000,
                            "end_ms": 2500,
                            "mode": "cover",
                            "local_path": str(broll_file),
                            "fade_ms": 100,
                            "mute_audio": True,
                        }
                    ],
                },
            )
            orch = PolishOrchestrator(repo_root=REPO_ROOT)

            with mock.patch.dict(os.environ, {"CUTPOINT_PLUGIN_PYTHON_NLE_EXPORT": sys.executable}):
                formal_res = orch.render(
                    handoff,
                    aspect="9:16",
                    framing="light-director",
                    style="ceibs-cinema-restraint",
                    broll_plan_path=broll_plan,
                    bgm_path=bgm_a,
                    export_nle_formats=("fcpxml",),
                    allow_unconfirmed_copy=True,
                    encoder="libx264",
                    skip_cover=True,
                    skip_review_board=True,
                )
            self.assertTrue(formal_res["ok"])
            final_mp4 = proj_dir / "polish" / "final.mp4"
            md5_before = _video_stream_md5(final_mp4)

            formal_cam = proj_dir / "polish" / "camera_plan.json"
            formal_sfx = proj_dir / "polish" / "sfx_plan.json"
            formal_manifest = proj_dir / "polish" / "polish_manifest.json"
            formal_nle_files = sorted((proj_dir / "polish" / "nle").rglob("*"))
            formal_snapshots = {
                p: file_sha256(p) for p in [formal_cam, formal_sfx, formal_manifest, *formal_nle_files] if p.is_file()
            }

            # 1) P1-12: 非 center 预演 + NLE 导出，绝不改写任何正式计划/manifest/nle 文件
            with mock.patch.dict(os.environ, {"CUTPOINT_PLUGIN_PYTHON_NLE_EXPORT": sys.executable}):
                prev_res = orch.render(
                    handoff,
                    aspect="9:16",
                    framing="light-director",
                    style="ceibs-cinema-restraint",
                    preview_window=2.0,
                    broll_plan_path=broll_plan,
                    bgm_path=bgm_a,
                    export_nle_formats=("fcpxml",),
                    allow_unconfirmed_copy=True,
                    encoder="libx264",
                    skip_cover=True,
                    skip_review_board=True,
                )
            self.assertTrue(prev_res["ok"])
            self.assertTrue((proj_dir / "polish" / "work" / "preview" / "camera_plan_preview.json").is_file())
            for p, old_sha in formal_snapshots.items():
                self.assertEqual(file_sha256(p), old_sha, f"短窗预演污染了正式产物: {p}")

            # 2) P1-11: 原地覆盖同名 broll_file 字节（改纯红画面）+ 换 BGM -> 必须穿透 -c:v copy 重新编码视频
            subprocess.run(
                [
                    "ffmpeg", "-hide_banner", "-v", "error", "-y",
                    "-f", "lavfi", "-i", "color=c=#FF1010:s=640x360:r=24:d=2.0",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-an",
                    str(broll_file),
                ],
                check=True,
                capture_output=True,
            )
            reencode_res = orch.render(
                handoff,
                aspect="9:16",
                framing="light-director",
                style="ceibs-cinema-restraint",
                broll_plan_path=broll_plan,
                bgm_path=bgm_b,
                allow_unconfirmed_copy=True,
                encoder="libx264",
                skip_cover=True,
                skip_review_board=True,
            )
            self.assertTrue(reencode_res["ok"])
            self.assertFalse(
                reencode_res["manifest"]["pipeline_config"]["audio_only_remux_used"],
                "原地替换 B-roll 素材后必须失效视频签名并重新编码，严禁误走 -c:v copy",
            )
            self.assertNotEqual(_video_stream_md5(final_mp4), md5_before)

    @unittest.skipUnless(_has_media_toolchain(), "需要本机 ffmpeg、ffprobe 与 uv")
    def test_p1_13_14_15_split_title_static_broll_safe_abort_and_guardrails(self) -> None:
        """P1-13 + P1-14 + P1-15: 拆层正文标题、静态 PNG 空镜持续帧、安全区硬中止(exit 3)及锁画跨比例/产品演示护栏。"""
        with tempfile.TemporaryDirectory(prefix="test-polish-v3-p113-15-") as tmp:
            root = Path(tmp)
            # 1) P1-13: scrim_enabled=True + title_appear_section="body" + 静态纯亮绿 PNG 空镜
            src_vid = root / "clip_4s.mp4"
            _make_speech_and_video(src_vid, duration_s=4.0)
            static_png = root / "screenshot_broll.png"
            subprocess.run(
                [
                    "ffmpeg", "-hide_banner", "-v", "error", "-y",
                    "-f", "lavfi", "-i", "color=c=#20FF20:s=640x360:d=0.1",
                    "-frames:v", "1", str(static_png),
                ],
                check=True,
                capture_output=True,
            )
            proj_dir = root / "proj_113"
            handoff = _create_handoff_project(proj_dir, video_src=src_vid, duration_ms=4000)
            broll_plan = atomic_write_json(
                root / "static_broll.json",
                {
                    "schema_version": SCHEMA_BROLL_PLAN,
                    "project_id": "test-p113",
                    "cut_name": "default",
                    "handoff_sha256": file_sha256(handoff),
                    "status": "locked",
                    "assets_ready": True,
                    "slots": [
                        {
                            "slot_id": "br_img",
                            "enabled": True,
                            "start_ms": 600,
                            "end_ms": 2200,
                            "mode": "cover",
                            "local_path": str(static_png),
                            "fade_ms": 150,
                            "mute_audio": True,
                        }
                    ],
                },
            )
            orch = PolishOrchestrator(repo_root=REPO_ROOT)
            res_113 = orch.render(
                handoff,
                aspect="9:16",
                framing="center",
                style="dense-knowledge-v2",
                tweaks={"visual": {"scrim_enabled": True, "title_appear_section": "body"}},
                broll_plan_path=broll_plan,
                allow_unconfirmed_copy=True,
                encoder="libx264",
                skip_cover=True,
                skip_review_board=True,
            )
            self.assertTrue(res_113["ok"])
            fc_113 = Path(res_113["filter_complex_path"]).read_text(encoding="utf-8")
            self.assertIn("[v_title]", fc_113, "scrim 与正文起显标题并存时必须拆分独立定时标题层")
            self.assertIn("-loop", res_113["ffmpeg_command"], "静态 PNG 空镜必须带 -loop 1 以填满整个槽位时段")
            mp4_113 = proj_dir / "polish" / "final.mp4"
            # t=0.4s 开场无标题文字，t=2.8s 正文标题亮起；t=1.5s 静态亮绿 PNG 空镜在居中画面区清晰持续显示
            title_open_luma = _sample_frame_region_mean_luma(mp4_113, t_s=0.4, x=120, y=260, w=680, h=120)
            title_body_luma = _sample_frame_region_mean_luma(mp4_113, t_s=2.8, x=120, y=260, w=680, h=120)
            broll_mid_luma = _sample_frame_region_mean_luma(mp4_113, t_s=1.5, x=240, y=820, w=400, h=200)
            bg_after_luma = _sample_frame_region_mean_luma(mp4_113, t_s=3.2, x=240, y=820, w=400, h=200)
            self.assertGreater(title_body_luma, title_open_luma + 3.0, f"正文标题应仅在正文亮起: open={title_open_luma:.2f}, body={title_body_luma:.2f}")
            self.assertGreater(broll_mid_luma, bg_after_luma + 50.0, f"静态 PNG 空镜在 t=1.5s 必须持续可见: broll={broll_mid_luma:.2f}, bg={bg_after_luma:.2f}")

            # 2) P1-14: visual_ass 返回 SAFE_AREA_VIOLATION 时编排器必须硬中止 (exit_code=3) 绝不降级继续
            brands_dir = root / "brands_strict"
            bad_brand = default_brand_profile("strict-bad")
            bad_brand["safe_zones"]["9x16"]["subtitle_y_px"] = 1860
            bad_brand["safe_zones"]["9x16"]["safe_area_policy"] = "strict"
            save_brand_profile(bad_brand, brands_dir=brands_dir, confirm=True)
            with self.assertRaises(PolishError) as ctx_safe:
                orch.render(
                    handoff,
                    aspect="9:16",
                    framing="center",
                    brand="strict-bad",
                    brands_dir=brands_dir,
                    tweaks={"visual": {"safe_area_policy": "strict"}},
                    allow_unconfirmed_copy=True,
                    dry_run=True,
                )
            self.assertEqual(ctx_safe.exception.exit_code, 3)

            # 3) P1-15: 锁画 9:16 跨画幅导出 16:9 保持原比例不拉伸 + product-demo 显式 light-director 仍禁人脸裁切
            portrait_vid = root / "portrait_locked.mp4"
            _make_speech_and_video(portrait_vid, duration_s=3.0, width=360, height=640)
            locked_h = _create_handoff_project(
                root / "proj_locked_916",
                video_src=portrait_vid,
                duration_ms=3000,
                width=360,
                height=640,
                picture_locked=True,
            )
            res_cross = orch.render(
                locked_h,
                aspect="16:9",
                framing="auto",
                allow_unconfirmed_copy=True,
                visual_only=True,
                dry_run=True,
            )
            self.assertTrue(res_cross["ok"])
            fc_cross = Path(res_cross["filter_complex_path"]).read_text(encoding="utf-8")
            self.assertIn("force_original_aspect_ratio=decrease", fc_cross, "锁画跨画幅必须等比缩放留边，严禁拉伸变形")
            self.assertIn("pad=1920:1080", fc_cross)

            prod_h = _create_handoff_project(root / "proj_prod", video_src=src_vid, duration_ms=4000, cuts_ms=[1500, 2800])
            res_prod = orch.render(
                prod_h,
                aspect="9:16",
                framing="light-director",  # 显式要求 light-director，仍须被 product-demo 护栏拦截
                scene="product-demo",
                style="dense-knowledge-v2",
                allow_unconfirmed_copy=True,
                visual_only=True,
                dry_run=True,
            )
            self.assertTrue(res_prod["ok"])
            self.assertEqual(res_prod["manifest"]["pipeline_config"]["framing_tier"], "center")
            self.assertFalse(res_prod["filter_summary"]["jump_cut_applied"])


if __name__ == "__main__":
    unittest.main()
