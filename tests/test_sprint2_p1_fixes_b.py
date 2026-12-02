"""Sprint 2 Codex R1 定向 P1 修复包 B + 紧急视觉体验回归测试（防假绿）。

覆盖：
1. P1-05：毛玻璃标题卡 Y 坐标与章节进度条零重叠（9:16 & 16:9）、filter_complex 中 gblur 早于 ass= 且 Track B 晚于 ass=、Track B 缺失/失败时同步跳过毛玻璃并保底静态标题；
2. P1-07：多事件稀疏窗多点 Alpha 探针（不误杀空白中点）、拦截全不透明假 Alpha、VP9 Alpha 显式 `-c:v libvpx-vp9` 解码与入参、HyperFrames fallback 绝不跳过坏缓存；
3. P1-08：`opening_and_chapter` 范围守卫不被 `body.transition_whoosh_enabled=true` 短路、越界触发点先裁剪再配额、`--no-track-b` 不挂关联动效 SFX；
4. P1-01：Gate 2 锁版纳入精校字幕与自动动效文案快照、拦截字幕/词表/风格/篡改漂移；
5. P1-04：`auto_plan` 来源与指纹元数据（换画幅/换风格/短窗预演自动失效重算，手工 overlay_spec 始终优先尊重）；
6. P1-06：`signature-interview-v1` 带片尾气口/淡出时仅换 BGM 仍走 `-c:v copy` 极速复路（视频流 MD5 逐字节一致）；
7. #125：picture_locked + 9:16 显式 `--camera-plan` 保留人脸构图仅关跳切推近、`--cover` 强制抽干净 `edited.mp4` 底片并过滤“默认品牌配置”、`auto_spec` 拒绝半截词/过渡废话且抬高冷开场 `popIn` Y 坐标。
"""

from __future__ import annotations

import copy
import importlib.util
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from cutpoint_lab.brand_profile import default_brand_profile
from cutpoint_lab.contracts import (
    SCHEMA_CAMERA_PLAN,
    SCHEMA_HANDOFF,
    SCHEMA_OVERLAY_SPEC,
    SCHEMA_POLISH_MANIFEST,
    atomic_write_json,
    file_sha256,
    read_json,
    validate_contract,
)
from cutpoint_lab.plugin_runner import PluginExitCode, PluginResult
from cutpoint_lab.polish.copy_sheet import (
    COPY_STATUS_CONFIRMED,
    COPY_STATUS_PENDING,
    apply_copy_sheet,
    compute_overlay_copy_sha256,
    export_copy_sheet,
    parse_copy_sheet,
)
from cutpoint_lab.polish.light_director import build_center_camera_plan
from cutpoint_lab.polish.orchestrator import (
    PolishError,
    PolishOrchestrator,
    _build_cover_spec_from_copy,
    build_single_pass_filtergraph,
    run_machine_qc,
)
from cutpoint_lab.style_pack import resolve_effective_plan


REPO_ROOT = Path(__file__).resolve().parents[1]
OVERLAY_PLUGIN_DIR = REPO_ROOT / "plugins" / "overlay_bridge"
SFX_PLUGIN_DIR = REPO_ROOT / "plugins" / "sfx_engine"


def _load_plugin_module(module_name: str, file_path: Path) -> Any:
    plugin_dir = str(file_path.parent)
    if plugin_dir not in sys.path:
        sys.path.insert(0, plugin_dir)
    spec = importlib.util.spec_from_file_location(module_name, file_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


AUTO_SPEC_MOD = _load_plugin_module("p1b_auto_spec", OVERLAY_PLUGIN_DIR / "auto_spec.py")
HF_ADAPTER_MOD = _load_plugin_module("p1b_hyperframes_adapter", OVERLAY_PLUGIN_DIR / "hyperframes_adapter.py")
SFX_PLANNER_MOD = _load_plugin_module("p1b_sfx_planner", SFX_PLUGIN_DIR / "planner.py")


def _ffmpeg_bin() -> str:
    return shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"


def _make_video(
    path: Path,
    *,
    duration_s: float = 5.0,
    width: int = 720,
    height: int = 1280,
    freq_hz: float = 300.0,
) -> Path:
    cmd = [
        _ffmpeg_bin(),
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=size={width}x{height}:rate=24:duration={duration_s}",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency={freq_hz}:sample_rate=48000:duration={duration_s}",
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
    subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return path


def _make_tone_wav(path: Path, *, duration_s: float = 6.0, freq_hz: float = 440.0) -> Path:
    cmd = [
        _ffmpeg_bin(),
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency={freq_hz}:sample_rate=48000:duration={duration_s}",
        "-af",
        "volume=-18dB",
        "-ac",
        "2",
        "-ar",
        "48000",
        str(path),
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return path


def _stream_md5(media_path: Path, stream_spec: str) -> str:
    proc = subprocess.run(
        [
            _ffmpeg_bin(),
            "-hide_banner",
            "-v",
            "error",
            "-i",
            str(media_path),
            "-map",
            stream_spec,
            "-c",
            "copy",
            "-f",
            "md5",
            "-",
        ],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    return proc.stdout.strip()


def _ffprobe_duration_s(media_path: Path) -> float:
    ffprobe = shutil.which("ffprobe") or "/opt/homebrew/bin/ffprobe"
    proc = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(media_path),
        ],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    return float(proc.stdout.strip())


def _write_test_handoff(
    cut_dir: Path,
    *,
    project_id: str = "p1b_demo",
    cut_name: str = "default",
    duration_ms: int = 8000,
    width: int = 720,
    height: int = 1280,
    picture_locked: bool = False,
) -> tuple[Path, Path]:
    exports_dir = cut_dir / "exports"
    exports_dir.mkdir(parents=True, exist_ok=True)
    edited_video = exports_dir / "edited.mp4"
    _make_video(edited_video, duration_s=duration_ms / 1000.0, width=width, height=height)

    edited_srt = exports_dir / "edited.srt"
    edited_srt.write_text(
        "\n".join(
            [
                "1",
                "00:00:00,100 --> 00:00:02,000",
                "其实 AI 时代真正的分水岭在于组织认知升级。",
                "",
                "2",
                "00:00:02,200 --> 00:00:04,500",
                "我，我觉得这个这个现象背后其实是算力成本暴跌90%。",
                "",
                "3",
                "00:00:04,600 --> 00:00:04,900",
                "嗯。",
                "",
                "4",
                "00:00:05,100 --> 00:00:07,600",
                "所以我们把整个交付流程压缩到了三分之一，效率翻倍。",
                "",
            ]
        ),
        encoding="utf-8",
    )
    vid_sha = file_sha256(edited_video)
    handoff: dict[str, Any] = {
        "schema_version": SCHEMA_HANDOFF,
        "mode": "from_talkcut",
        "project_id": project_id,
        "cut_name": cut_name,
        "source": {
            "path": str(edited_video),
            "duration_ms": duration_ms,
            "width": width,
            "height": height,
            "fps": 24.0,
        },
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
        "theme": {"title": "算力暴跌重塑组织", "subtitle": "深度对谈实战复盘"},
        "speakers": [
            {"speaker_id": "spk_0", "label": "张峰", "title": "创始人", "total_ms": 5000, "ratio": 0.65},
            {"speaker_id": "spk_1", "label": "李林", "title": "主持人", "total_ms": 3000, "ratio": 0.35},
        ],
        "chapters": [
            {"chapter_id": "ch_01", "index": 1, "short_title": "开场钩子", "title": "开场钩子", "start_ms": 0, "end_ms": min(2000, duration_ms // 3)},
            {"chapter_id": "ch_02", "index": 2, "short_title": "算力暴跌", "title": "算力暴跌", "start_ms": min(2000, duration_ms // 3), "end_ms": min(4000, (duration_ms * 2) // 3)},
            {"chapter_id": "ch_03", "index": 3, "short_title": "效率翻倍", "title": "效率翻倍", "start_ms": min(4000, (duration_ms * 2) // 3), "end_ms": duration_ms},
        ],
        "quotes": [
            {"text": "算力成本暴跌90%", "start_ms": 2800, "end_ms": 4200},
            {"text": "交付效率直接翻倍", "start_ms": 5600, "end_ms": 7200},
        ],
        "segments": [
            {"id": "seg_0001", "speaker_id": "spk_0", "start_ms": 100, "end_ms": 2000, "text": "其实 AI 时代真正的分水岭在于组织认知升级。"},
            {"id": "seg_0002", "speaker_id": "spk_0", "start_ms": 2200, "end_ms": 4500, "text": "我，我觉得这个这个现象背后其实是算力成本暴跌90%。"},
            {"id": "seg_0003", "speaker_id": "spk_1", "start_ms": 4600, "end_ms": 4900, "text": "嗯。"},
            {"id": "seg_0004", "speaker_id": "spk_0", "start_ms": 5100, "end_ms": 7600, "text": "所以我们把整个交付流程压缩到了三分之一，效率翻倍。"},
        ],
        "source_spans": [
            {"span_index": 0, "source_start_ms": 0, "source_end_ms": duration_ms, "out_start_ms": 0, "out_end_ms": duration_ms, "speed": 1.0}
        ],
        "cuts_ms": [2200, 5000],
        "cuts": [
            {"timeline_ms": 2200, "cut_type": "chapter"},
            {"timeline_ms": 5000, "cut_type": "chapter"},
        ],
        "qc": {
            "machine_qc": {"status": "pass"},
            "semantic_review": {"status": "pass", "issues_found": 0},
            "copy_confirmation": {"status": "pending"},
            "human_review": {"status": "pending"},
        },
    }
    if picture_locked:
        handoff["picture_locked"] = True
        handoff["x_multicam"] = {"picture_locked": True}
    handoff_path = cut_dir / "handoff.json"
    atomic_write_json(handoff_path, handoff)
    return handoff_path, edited_video


def _confirm_copy_sheet(init_res: dict[str, Any], *, approval: str = "P1B 回归锁版") -> dict[str, Any]:
    sheet_path = Path(init_res["copy_sheet_path"])
    spec_path = Path(init_res["polish_spec_path"])
    sheet_text = sheet_path.read_text(encoding="utf-8").replace(
        COPY_STATUS_PENDING,
        COPY_STATUS_CONFIRMED,
        1,
    )
    sheet_path.write_text(sheet_text, encoding="utf-8")
    return apply_copy_sheet(spec_path, sheet_path, approval=approval)


class Sprint2P1FixesBTests(unittest.TestCase):
    def test_p1_05_frosted_title_clearance_filtergraph_order_and_missing_track_b_guard(self) -> None:
        """P1-05：毛玻璃 Y 坐标与章节进度条零重叠 + gblur 先于 ass= + Track B 缺失/失败跳过空毛玻璃框并保底静态标题。"""

        ep = resolve_effective_plan(pack_id="signature-interview-v1", scene="multi-person-interview")
        brand = default_brand_profile()
        handoff = {
            "project_id": "p1_05_geo",
            "cut_name": "default",
            "edited": {"duration_ms": 16000, "fps": 30.0},
            "theme": {"title": "如何打造高壁垒产品", "subtitle": "真实复盘"},
            "speakers": [{"speaker_id": "spk_0", "label": "陈博", "title": "合伙人"}],
            "chapters": [
                {"chapter_id": "ch_01", "index": 1, "short_title": "破局关键", "start_ms": 0, "end_ms": 8000},
                {"chapter_id": "ch_02", "index": 2, "short_title": "落地方法", "start_ms": 8000, "end_ms": 16000},
            ],
            "segments": [
                {"start_ms": 200, "end_ms": 2600, "speaker_id": "spk_0", "text": "真正的高壁垒来自于结构化复利。"},
                {"start_ms": 4000, "end_ms": 8000, "speaker_id": "spk_0", "text": "核心是把关键流程全部标准化。"},
            ],
        }

        # 1) 9:16 与 16:9 显式开启开场毛玻璃标题卡时，均严守与顶部金色章节条的绝对零重叠与呼吸间距
        ep["overlay"]["auto_overlay_rules"]["opening_frosted_title"]["enabled"] = True
        for aspect, canvas, min_y in (
            ("9:16", {"width": 1080, "height": 1920, "fps": 30.0, "duration_ms": 16000}, 264),
            ("16:9", {"width": 1920, "height": 1080, "fps": 30.0, "duration_ms": 16000}, 136),
        ):
            spec = AUTO_SPEC_MOD.auto_plan_overlay_spec(
                handoff=handoff,
                effective_plan=ep,
                aspect=aspect,
                brand_profile=brand,
                canvas_override=canvas,
                body_start_ms=3000,
                style_id="signature-interview-v1",
            )
            ft_events = [
                e
                for e in spec["events"]
                if e["kind"] == "frostedTitleCard"
                or (e["kind"] == "chapterCard" and bool((e.get("payload") or {}).get("frosted_backdrop")))
            ]
            self.assertEqual(len(ft_events), 1)
            ft_regions = [r for r in spec["frosted_regions"] if r.get("kind") in ("frostedTitleCard", "chapterCard")]
            self.assertEqual(len(ft_regions), 1)
            region = ft_regions[0]
            self.assertGreaterEqual(int(region["y"]), min_y, f"{aspect} 毛玻璃标题卡 y={region['y']} 与顶部章节条重叠")
            self.assertLessEqual(int(region["y"]) + int(region["h"]), int(canvas["height"]))

        # 2) 单遍 filtergraph 顺序：gblur=sigma= 严格早于 ass=filename=，且 Track B [v_ov0] 晚于 ass=filename=
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            vid = _make_video(tdir / "src.mp4", duration_s=4.0, width=720, height=1280)
            bg_png = tdir / "bg.png"
            bg_png.write_bytes(b"fake_png_bytes")
            ass_file = tdir / "styled.ass"
            ass_file.write_text("[Script Info]\nTitle: test\n", encoding="utf-8")
            ov_mov = tdir / "ov_00.mov"
            ov_mov.write_bytes(b"fake_mov_bytes")

            cam = build_center_camera_plan((720, 1280), 4000, target_aspect="9:16", fps=24.0)
            fr = [
                {
                    "region_id": "fr_title",
                    "event_id": "ov_title_01",
                    "x": 56,
                    "y": 264,
                    "w": 968,
                    "h": 228,
                    "start_ms": 0,
                    "end_ms": 2500,
                    "blur_sigma": 16.0,
                    "tint_hex": "#12161E",
                    "tint_alpha": 0.42,
                }
            ]
            fg_ok = build_single_pass_filtergraph(
                video_path=vid,
                duration_ms=4000,
                camera_plan=cam,
                brand_profile=brand,
                fps=24.0,
                backdrop_png=bg_png,
                ass_path=ass_file,
                frosted_regions=fr,
                overlay_windows=[
                    {"window_id": "win_01", "path": str(ov_mov), "start_ms": 0, "end_ms": 2600, "event_ids": ["ov_title_01"]}
                ],
                require_overlay_backing=True,
                has_voice_audio=True,
            )
            fc = fg_ok["filter_complex_text"]
            idx_gblur = fc.find("gblur=sigma=")
            idx_ass = fc.find("ass=filename=")
            idx_ov0 = fc.find("[v_ov0]")
            self.assertGreater(idx_gblur, -1)
            self.assertGreater(idx_ass, idx_gblur, "gblur 局部毛玻璃必须位于 ASS 章节条/字幕之前，绝不可糊掉章节条与字幕")
            self.assertGreater(idx_ov0, idx_ass, "Track B 透明前景叠加必须位于 ASS 与 gblur 之后")
            self.assertEqual(fg_ok["frosted_regions_applied"], 1)

            # 3) 当对应 Track B .mov 缺失时，同步跳过 frosted_regions，绝不烧出空毛玻璃方框
            fg_missing = build_single_pass_filtergraph(
                video_path=vid,
                duration_ms=4000,
                camera_plan=cam,
                brand_profile=brand,
                fps=24.0,
                backdrop_png=bg_png,
                ass_path=ass_file,
                frosted_regions=fr,
                overlay_windows=[
                    {"window_id": "win_01", "path": str(tdir / "missing.mov"), "start_ms": 0, "end_ms": 2600, "event_ids": ["ov_title_01"]}
                ],
                require_overlay_backing=True,
                has_voice_audio=True,
            )
            self.assertEqual(fg_missing["frosted_regions_applied"], 0)
            self.assertNotIn("gblur=sigma=", fg_missing["filter_complex_text"])

        # 4) 端到端故障注入：overlay_bridge render 失败时，frosted_region_count == 0 且自动恢复静态 Track A 标题底板
        with tempfile.TemporaryDirectory() as tmp:
            cut_dir = Path(tmp) / "cuts" / "default"
            handoff_path, _ = _write_test_handoff(cut_dir, duration_ms=5000)
            orch = PolishOrchestrator(repo_root=REPO_ROOT)
            init_res = orch.init_project(handoff_path, aspect="9:16", framing="center", style="signature-interview-v1")
            _confirm_copy_sheet(init_res)

            orig_try_run = orch._try_run_plugin

            def _fail_overlay_render(plugin_name: str, command_args: Any, **kwargs: Any) -> Any:
                payload = kwargs.get("input_payload") or {}
                if plugin_name == "overlay_bridge" and payload.get("action") == "render":
                    return PluginResult(
                        ok=False,
                        plugin_name="overlay_bridge",
                        exit_code=int(PluginExitCode.RUNTIME_ERROR),
                        exit_category=PluginExitCode.RUNTIME_ERROR,
                        duration_ms=10,
                        output_path=kwargs["output_path"],
                        error={"code": "MOCK_FAIL", "message": "模拟 Track B 渲染失败"},
                    )
                return orig_try_run(plugin_name, command_args, **kwargs)

            with mock.patch.object(orch, "_try_run_plugin", side_effect=_fail_overlay_render):
                res = orch.render(
                    handoff_path,
                    aspect="9:16",
                    framing="center",
                    style="signature-interview-v1",
                    encoder="libx264",
                    skip_cover=True,
                    skip_review_board=True,
                    allow_unconfirmed_copy=False,
                    allow_unconfirmed_bgm=True,
                )
            pcfg = res["manifest"]["pipeline_config"]
            self.assertEqual(int(pcfg["frosted_region_count"]), 0, "Track B 渲染失败时严禁保留空毛玻璃方框")
            self.assertFalse(bool(pcfg["static_title_plate_suppressed"]), "Track B 渲染失败时应自动保底静态 Track A 标题")
            fc_fail = Path(res["filter_complex_path"]).read_text(encoding="utf-8")
            self.assertNotIn("fr_patch_0", fc_fail, "Track B 渲染失败时 filtergraph 严禁残留毛玻璃补丁链")
            self.assertNotIn("drawbox=", fc_fail, "Track B 渲染失败时 filtergraph 严禁残留空毛玻璃染色方框")

    def test_p1_07_multi_event_alpha_probe_vp9_decoder_and_hyperframes_fallback_validation(self) -> None:
        """P1-07：多事件稀疏窗多点 Alpha 探针 + 全不透明拦截 + VP9 Alpha 显式 libvpx-vp9 + HyperFrames 不跳过坏文件。"""

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            # 1) 多事件稀疏窗 ProRes 4444：仅 [0.1s,0.5s] 与 [1.7s,2.1s] 有前景，中点 1.1s 为全透明
            sparse_mov = tdir / "sparse_multi.mov"
            subprocess.run(
                [
                    _ffmpeg_bin(),
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=black@0.0:s=320x180:r=20:d=2.2,format=rgba,"
                    "drawbox=x=40:y=40:w=120:h=80:color=white@1.0:t=fill:replace=1:enable='between(t,0.1,0.5)+between(t,1.7,2.1)'",
                    "-c:v",
                    "prores_ks",
                    "-profile:v",
                    "4",
                    "-pix_fmt",
                    "yuva444p10le",
                    str(sparse_mov),
                ],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            probe_sparse = HF_ADAPTER_MOD.probe_alpha_non_empty(
                sparse_mov,
                window={"start_ms": 0, "end_ms": 2200, "event_spans_ms": [[100, 500], [1700, 2100]]},
            )
            self.assertTrue(probe_sparse["ok"], f"多事件稀疏窗应多点抽样通过: {probe_sparse}")
            self.assertGreater(int(probe_sparse["alpha_max"]), 200)
            self.assertLess(int(probe_sparse["alpha_min"]), 16)
            self.assertGreaterEqual(len(probe_sparse["samples"]), 2)

            # 2) 全不透明 255 假 Alpha 必须被拒绝
            opaque_mov = tdir / "solid_opaque.mov"
            subprocess.run(
                [
                    _ffmpeg_bin(),
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=0x112233@1.0:s=320x180:r=20:d=1.0,format=rgba",
                    "-c:v",
                    "prores_ks",
                    "-profile:v",
                    "4",
                    "-pix_fmt",
                    "yuva444p10le",
                    str(opaque_mov),
                ],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            probe_opaque = HF_ADAPTER_MOD.probe_alpha_non_empty(
                opaque_mov,
                window={"start_ms": 0, "end_ms": 1000, "event_spans_ms": [[100, 900]]},
            )
            self.assertFalse(probe_opaque["ok"], f"全不透明 Alpha 必须被拦下: {probe_opaque}")
            self.assertIn("全不透明", str(probe_opaque["reason"]))

            # 3) 真实 VP9 Alpha WebM：探针显式启用 libvpx-vp9 解出真透明通道，filtergraph 输入也带 -c:v libvpx-vp9
            vp9_webm = tdir / "vp9_alpha.webm"
            subprocess.run(
                [
                    _ffmpeg_bin(),
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=black@0.0:s=320x180:r=20:d=1.2,format=rgba,"
                    "drawbox=x=60:y=40:w=160:h=80:color=yellow@1.0:t=fill:replace=1",
                    "-c:v",
                    "libvpx-vp9",
                    "-pix_fmt",
                    "yuva420p",
                    "-auto-alt-ref",
                    "0",
                    "-b:v",
                    "0",
                    "-crf",
                    "32",
                    str(vp9_webm),
                ],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            probe_vp9 = HF_ADAPTER_MOD.probe_alpha_non_empty(
                vp9_webm,
                window={"start_ms": 0, "end_ms": 1200, "event_spans_ms": [[100, 1100]]},
            )
            self.assertTrue(probe_vp9["ok"], f"VP9 Alpha 应通过 libvpx-vp9 探针校验: {probe_vp9}")
            self.assertEqual(probe_vp9["decoder_used"], "libvpx-vp9")
            self.assertEqual(int(probe_vp9["alpha_min"]), 0)
            self.assertGreater(int(probe_vp9["alpha_max"]), 200)

            src_vid = _make_video(tdir / "base.mp4", duration_s=2.0, width=320, height=180)
            cam = build_center_camera_plan((320, 180), 2000, target_aspect="16:9", fps=24.0)
            fg_vp9 = build_single_pass_filtergraph(
                video_path=src_vid,
                duration_ms=2000,
                camera_plan=cam,
                brand_profile=default_brand_profile(),
                fps=24.0,
                overlay_windows=[
                    {"window_id": "w_vp9", "path": str(vp9_webm), "start_ms": 0, "end_ms": 1200, "codec": "vp9_alpha"}
                ],
                has_voice_audio=True,
            )
            self.assertIn(
                ["-c:v", "libvpx-vp9", "-i", str(vp9_webm)],
                fg_vp9["inputs"],
                "orchestrator 接入 vp9_alpha/.webm 时必须显式声明 -c:v libvpx-vp9",
            )

            # 4) HyperFrames 绝不命中全不透明的脏缓存，且 Chrome/Pillow 渲染会覆盖磁盘上已存在的坏旧文件
            out_dir = tdir / "hf_out"
            cache_dir = tdir / "hf_cache"
            out_dir.mkdir(parents=True, exist_ok=True)
            cache_dir.mkdir(parents=True, exist_ok=True)
            spec_compiler_mod = _load_plugin_module("p1b_spec_compiler", OVERLAY_PLUGIN_DIR / "spec_compiler.py")
            overlay_spec = {
                "schema_version": SCHEMA_OVERLAY_SPEC,
                "project_id": "p1_07_hf",
                "cut_name": "default",
                "canvas": {"width": 640, "height": 360, "fps": 12.0, "duration_ms": 1000},
                "backend": {"preferred": "hyperframes"},
                "events": [
                    {
                        "event_id": "ev_pop_1",
                        "kind": "popIn",
                        "start_ms": 100,
                        "end_ms": 900,
                        "position": {"x": "50%", "y": "50%", "anchor": "center"},
                        "payload": {"text": "核心结论", "accent_hex": "#22D3EE"},
                    }
                ],
            }
            compiled = spec_compiler_mod.compile_overlay_spec(overlay_spec, backend_name="hyperframes")
            win0 = compiled["render_windows"][0]
            # 预先在 out_dir 与 cache_dir 埋入全不透明假 Alpha 坏文件，验证绝不误判 cache_hit 或跳过重渲染
            stale_bad_out = out_dir / f"{win0['window_id']}.mov"
            stale_bad_cache = cache_dir / f"{win0['window_sha256']}.mov"
            shutil.copyfile(opaque_mov, stale_bad_out)
            shutil.copyfile(opaque_mov, stale_bad_cache)

            adapter = HF_ADAPTER_MOD.HyperFramesAdapter()
            if adapter.is_available()[0]:
                rendered_clips = adapter.render_windows(
                    compiled["render_windows"],
                    compiled["spec"]["canvas"],
                    compiled["spec"]["theme_tokens"],
                    out_dir,
                    codec="prores_4444",
                    cache_dir=cache_dir,
                )
                self.assertEqual(len(rendered_clips), 1)
                self.assertFalse(rendered_clips[0]["cached"], "全不透明坏缓存绝不可命中")
                probe_fixed = HF_ADAPTER_MOD.probe_alpha_non_empty(rendered_clips[0]["path"], window=win0)
                self.assertTrue(probe_fixed["ok"], f"覆盖后的产物必须含真实透明通道: {probe_fixed}")

    def test_p1_08_whoosh_scope_guard_oob_filter_and_no_track_b_sfx_suppression(self) -> None:
        """P1-08：opening_and_chapter 不被 body.transition_whoosh_enabled 短路 + 越界先裁再配额 + --no-track-b 不挂关联 SFX。"""

        ep = resolve_effective_plan(pack_id="signature-interview-v1", scene="multi-person-interview")
        ep["audio"]["transition_whoosh_scope"] = "opening_and_chapter"
        ep["sections"]["body"]["audio"]["transition_whoosh_scope"] = "opening_and_chapter"
        ep["sections"]["body"]["audio"]["transition_whoosh_enabled"] = True
        self.assertEqual(ep["audio"]["transition_whoosh_scope"], "opening_and_chapter")
        self.assertTrue(ep["sections"]["body"]["audio"]["transition_whoosh_enabled"])

        handoff = {
            "project_id": "p1_08_sfx",
            "cut_name": "default",
            "edited": {"duration_ms": 12000},
            "chapters": [
                {"chapter_id": "ch_01", "index": 1, "short_title": "开场", "start_ms": 0, "end_ms": 6000},
                {"chapter_id": "ch_02", "index": 2, "short_title": "正文转折", "start_ms": 6000, "end_ms": 12000},
            ],
            "cuts": [],
        }
        overlay_spec = {
            "schema_version": SCHEMA_OVERLAY_SPEC,
            "events": [
                {"event_id": "ov_open_tr", "kind": "transition", "start_ms": 1000, "end_ms": 1500},
                {"event_id": "ov_chap_tr", "kind": "transition", "start_ms": 6000, "end_ms": 6500},
                {"event_id": "ov_body_mid_tr", "kind": "transition", "start_ms": 9500, "end_ms": 10000},
                {"event_id": "ov_oob_pop", "kind": "popIn", "start_ms": 12500, "end_ms": 13200},
            ],
        }
        # 1) 验证核心范围守卫函数本身不被 body.transition_whoosh_enabled=True 短路
        self.assertTrue(
            SFX_PLANNER_MOD._is_transition_whoosh_allowed(
                scope="opening_and_chapter",
                trigger_ms=1000,
                opening_end_ms=3000,
                section=None,
                sections=ep["sections"],
                is_chapter_boundary=False,
            )
        )
        self.assertTrue(
            SFX_PLANNER_MOD._is_transition_whoosh_allowed(
                scope="opening_and_chapter",
                trigger_ms=6000,
                opening_end_ms=3000,
                section=None,
                sections=ep["sections"],
                is_chapter_boundary=True,
            )
        )
        self.assertFalse(
            SFX_PLANNER_MOD._is_transition_whoosh_allowed(
                scope="opening_and_chapter",
                trigger_ms=9500,
                opening_end_ms=3000,
                section=None,
                sections=ep["sections"],
                is_chapter_boundary=False,
            ),
            "opening_and_chapter 绝不可被 body.transition_whoosh_enabled=True 短路放行非章节正文 transition",
        )

        # 2) 完整 build_sfx_plan：开场 transition 保留、正文非章节 transition 与越界事件被过滤，且越界事件不抢配额
        plan = SFX_PLANNER_MOD.build_sfx_plan(
            handoff=handoff,
            overlay_spec=overlay_spec,
            effective_plan=ep,
            opening_end_ms=3000,
            density="standard",
        )
        ref_ids = {str(ev.get("trigger_ref_id") or "") for ev in plan["events"]}
        self.assertIn("ov_open_tr", ref_ids, f"开场区 transition 应保留: {plan['events']}")
        self.assertNotIn("ov_body_mid_tr", ref_ids, "opening_and_chapter 下正文非章节 transition 必须拦截，不得被 body 开关短路")
        self.assertNotIn("ov_oob_pop", ref_ids, "超过片长的越界触发点必须先被过滤")
        for ev in plan["events"]:
            self.assertLess(int(ev["play_at_ms"]), 12000)

        # 3) 验证章节边界 transition 进入候选池（非章节正文与越界事件在配额前即被拒绝）
        cands = SFX_PLANNER_MOD._collect_candidates(
            handoff=handoff,
            overlay_spec=overlay_spec,
            broll_plan=None,
            density="standard",
            overlay_sfx_enabled=True,
            transition_whoosh_scope="opening_and_chapter",
            opening_end_ms=3000,
            sections=ep["sections"],
            sfx_event_map=ep["audio"].get("sfx_event_map"),
            duration_ms=12000,
        )
        cand_refs = {str(c.get("trigger_ref_id") or "") for c in cands}
        self.assertIn("ov_open_tr", cand_refs)
        self.assertIn("ov_chap_tr", cand_refs)
        self.assertNotIn("ov_body_mid_tr", cand_refs)
        self.assertNotIn("ov_oob_pop", cand_refs)

        # 端到端验证 --no-track-b (disable_track_b=True) 不向 sfx_engine 传入自动动效，且能清理旧 overlay SFX
        with tempfile.TemporaryDirectory() as tmp:
            cut_dir = Path(tmp) / "cuts" / "default"
            handoff_path, _ = _write_test_handoff(cut_dir, duration_ms=8000)
            handoff_for_sfx = read_json(handoff_path)
            handoff_for_sfx["chapters"][0]["end_ms"] = 3000
            handoff_for_sfx["chapters"][1]["start_ms"] = 3000
            handoff_for_sfx.setdefault("quotes", []).insert(
                0,
                {"text": "组织认知升级", "start_ms": 350, "end_ms": 1650},
            )
            atomic_write_json(handoff_path, handoff_for_sfx)
            orch = PolishOrchestrator(repo_root=REPO_ROOT)

            # 先开启 Track B 跑一次，确认 sfx_plan.json 存在 overlay_event 联动音效
            orch.render(
                handoff_path,
                aspect="9:16",
                framing="center",
                style="signature-interview-v1",
                disable_track_b=False,
                allow_unconfirmed_copy=True,
                allow_unconfirmed_bgm=True,
                dry_run=True,
                tweaks={"overlay": {"opening_captions_enabled": True}},
            )
            sfx_on = read_json(cut_dir / "polish" / "sfx_plan.json")
            self.assertTrue(
                any(str(ev.get("trigger_source") or "") == "overlay_event" for ev in sfx_on.get("events") or []),
                f"开启 Track B 时应存在 overlay_event 联动音效: {sfx_on}",
            )

            # 再以 --no-track-b 重跑，所有 overlay_event 音效必须清空
            res_off = orch.render(
                handoff_path,
                aspect="9:16",
                framing="center",
                style="signature-interview-v1",
                disable_track_b=True,
                allow_unconfirmed_copy=True,
                allow_unconfirmed_bgm=True,
                dry_run=True,
            )
            self.assertFalse(res_off["manifest"]["pipeline_config"]["track_b_enabled"])
            sfx_off = read_json(cut_dir / "polish" / "sfx_plan.json")
            overlay_sfx_after = [
                ev for ev in (sfx_off.get("events") or []) if str(ev.get("trigger_source") or "") == "overlay_event"
            ]
            self.assertEqual(overlay_sfx_after, [], f"--no-track-b 时严禁凭空挂载动效音效: {overlay_sfx_after}")

    def test_p1_01_gate2_snapshot_locks_polished_subtitles_and_overlay_copy_against_drift(self) -> None:
        """P1-01：Gate 2 冻结精校字幕与自动动效文案快照，渲染期拦截风格/词表/开关/篡改漂移。"""

        with tempfile.TemporaryDirectory() as tmp:
            cut_dir = Path(tmp) / "cuts" / "default"
            handoff_path, _ = _write_test_handoff(cut_dir, duration_ms=8000)
            orch = PolishOrchestrator(repo_root=REPO_ROOT)

            # 1) init_project(signature-interview-v1) 必须提前生成 overlay_spec 草案并纳入 画面文字编订.md
            init_res = orch.init_project(
                handoff_path,
                aspect="9:16",
                framing="center",
                style="signature-interview-v1",
                scene="multi-person-interview",
            )
            polish_dir = cut_dir / "polish"
            sheet_text = Path(init_res["copy_sheet_path"]).read_text(encoding="utf-8")
            self.assertIn("<!-- subtitle-polished-sha256:", sheet_text)
            self.assertIn("<!-- overlay-copy-sha256:", sheet_text)
            parsed = parse_copy_sheet(sheet_text)
            ov_keys = [k for k in parsed["clips"]["default"] if k.startswith("overlay.")]
            self.assertGreaterEqual(len(ov_keys), 1, "signature-interview-v1 的 Gate 2 编订表必须包含自动动效文案草案")

            # 2) apply_copy_sheet 冻结锁定快照
            apply_res = _confirm_copy_sheet(init_res)
            snap = apply_res["gate2_snapshot"]
            self.assertTrue(snap["subtitle_polish_enabled"])
            self.assertIsNotNone(snap["subtitle_polished_sha256"])
            self.assertIsNotNone(snap["overlay_copy_sha256"])
            self.assertTrue((polish_dir / "subtitle_polished.locked.srt").is_file())
            self.assertTrue((polish_dir / "overlay_spec.locked.json").is_file())

            # 正常按锁版参数渲染应通过
            ok_res = orch.render(
                handoff_path,
                aspect="9:16",
                framing="center",
                style="signature-interview-v1",
                scene="multi-person-interview",
                allow_unconfirmed_copy=False,
                allow_unconfirmed_bgm=True,
                dry_run=True,
            )
            self.assertTrue(ok_res["ok"])

            # 3) 漂移拦截 A：渲染期关闭字幕精校 (--no-subtitle-polish) 必须被 Gate 2 阻断
            with self.assertRaises(PolishError) as ctx_sub_off:
                orch.render(
                    handoff_path,
                    aspect="9:16",
                    framing="center",
                    style="signature-interview-v1",
                    scene="multi-person-interview",
                    disable_subtitle_polish=True,
                    allow_unconfirmed_copy=False,
                    allow_unconfirmed_bgm=True,
                    dry_run=True,
                )
            self.assertIn("精校字幕文案漂移拦截", str(ctx_sub_off.exception))

            # 4) 漂移拦截 B：锁版后绕过 Gate 2 直接篡改 overlay_spec.json 文案必须被阻断
            ov_path = polish_dir / "overlay_spec.json"
            ov_tampered = read_json(ov_path)
            mutated_any = False
            for ev in ov_tampered["events"]:
                payload = ev.get("payload") or {}
                if ev["kind"] in ("chapterCard", "frostedTitleCard"):
                    payload["title"] = "未审阅篡改标题"
                    mutated_any = True
                elif ev["kind"] == "lowerThird":
                    payload["name"] = "未审阅篡改姓名"
                    mutated_any = True
                elif ev["kind"] in ("popIn", "slam"):
                    payload["text"] = "未审阅篡改金句"
                    mutated_any = True
            self.assertTrue(mutated_any, "应命中自动动效文案事件以便验证篡改拦截")
            atomic_write_json(ov_path, ov_tampered)
            with self.assertRaises(PolishError) as ctx_ov_tamper:
                orch.render(
                    handoff_path,
                    aspect="9:16",
                    framing="center",
                    style="signature-interview-v1",
                    scene="multi-person-interview",
                    allow_unconfirmed_copy=False,
                    allow_unconfirmed_bgm=True,
                    dry_run=True,
                )
            self.assertIn("动效文案漂移拦截", str(ctx_ov_tamper.exception))

            # 5) 漂移拦截 C：在 dense-knowledge-v2（无 Track B 动效）下锁版，再切到 signature-interview-v1 渲染必须被阻断
            cut_dir_2 = Path(tmp) / "cuts" / "dense_to_sig"
            handoff_2, _ = _write_test_handoff(cut_dir_2, cut_name="dense_to_sig", duration_ms=8000)
            init_dense = orch.init_project(handoff_2, aspect="9:16", framing="center", style="dense-knowledge-v2")
            _confirm_copy_sheet(init_dense)
            with self.assertRaises(PolishError) as ctx_style_ov:
                orch.render(
                    handoff_2,
                    aspect="9:16",
                    framing="center",
                    style="signature-interview-v1",
                    allow_unconfirmed_copy=False,
                    allow_unconfirmed_bgm=True,
                    dry_run=True,
                )
            self.assertIn("动效文案漂移拦截", str(ctx_style_ov.exception))

    def test_p1_04_auto_plan_provenance_fingerprint_invalidation_and_manual_preservation(self) -> None:
        """P1-04：auto_plan 写来源与指纹元数据，换画幅/换风格/短窗预演自动失效重算；手工 overlay_spec 始终保留。"""

        with tempfile.TemporaryDirectory() as tmp:
            cut_dir = Path(tmp) / "cuts" / "default"
            handoff_path, _ = _write_test_handoff(cut_dir, duration_ms=8000)
            orch = PolishOrchestrator(repo_root=REPO_ROOT)
            polish_dir = cut_dir / "polish"

            # 1) 首次 9:16 自动编排写入 source="auto_plan" 与 plan_fingerprint
            orch.render(
                handoff_path,
                aspect="9:16",
                framing="center",
                style="signature-interview-v1",
                allow_unconfirmed_copy=True,
                allow_unconfirmed_bgm=True,
                dry_run=True,
            )
            ov_path = polish_dir / "overlay_spec.json"
            ov_916 = read_json(ov_path)
            self.assertEqual(ov_916.get("source"), "auto_plan")
            fp_916 = str(ov_916.get("plan_fingerprint") or "")
            self.assertTrue(len(fp_916) >= 16)
            self.assertEqual([ov_916["canvas"]["width"], ov_916["canvas"]["height"]], [1080, 1920])

            # 2) 换画幅 16:9：旧自动文件必须自动失效重算，不能复用 9:16 坐标
            orch.render(
                handoff_path,
                aspect="16:9",
                framing="center",
                style="signature-interview-v1",
                allow_unconfirmed_copy=True,
                allow_unconfirmed_bgm=True,
                dry_run=True,
            )
            ov_169 = read_json(ov_path)
            self.assertEqual(ov_169.get("source"), "auto_plan")
            self.assertNotEqual(str(ov_169.get("plan_fingerprint")), fp_916)
            self.assertEqual([ov_169["canvas"]["width"], ov_169["canvas"]["height"]], [1920, 1080])

            # 3) 短窗预演 --preview-window：隔离写入 work/preview/overlay_spec_preview.json，不破坏正式 overlay_spec.json
            formal_sha_before_prev = file_sha256(ov_path)
            orch.render(
                handoff_path,
                aspect="16:9",
                framing="center",
                style="signature-interview-v1",
                preview_window=3.5,
                allow_unconfirmed_copy=True,
                allow_unconfirmed_bgm=True,
                dry_run=True,
            )
            prev_ov_path = polish_dir / "work" / "preview" / "overlay_spec_preview.json"
            self.assertTrue(prev_ov_path.is_file())
            prev_ov = read_json(prev_ov_path)
            self.assertEqual(prev_ov.get("source"), "auto_plan")
            self.assertLessEqual(int(prev_ov["canvas"]["duration_ms"]), 3600)
            self.assertEqual(file_sha256(ov_path), formal_sha_before_prev)

            # 4) 切到关闭自动动效的风格 ceibs-cinema-restraint：旧 auto_plan 文件必须被自动忽略
            res_ceibs = orch.render(
                handoff_path,
                aspect="16:9",
                framing="center",
                style="ceibs-cinema-restraint",
                allow_unconfirmed_copy=True,
                allow_unconfirmed_bgm=True,
                dry_run=True,
            )
            self.assertFalse(res_ceibs["manifest"]["pipeline_config"]["track_b_enabled"])
            self.assertEqual(int(res_ceibs["manifest"]["pipeline_config"]["frosted_region_count"]), 0)

            # 5) 手工创建的 overlay_spec.json（无 auto_plan 标记）即使在 ceibs 风格下也必须被尊重，且预演时重映射 frosted_regions 并清旧 render_windows
            manual_spec = {
                "schema_version": SCHEMA_OVERLAY_SPEC,
                "project_id": "p1b_demo",
                "cut_name": "default",
                "canvas": {"width": 1920, "height": 1080, "fps": 24.0, "duration_ms": 8000},
                "backend": {"preferred": "hyperframes", "resolved": "hyperframes"},
                "events": [
                    {
                        "event_id": "manual_card_1",
                        "kind": "frostedTitleCard",
                        "start_ms": 0,
                        "end_ms": 2500,
                        "payload": {"title": "手工定制标题"},
                    },
                    {
                        "event_id": "manual_late_2",
                        "kind": "slam",
                        "start_ms": 6000,
                        "end_ms": 7500,
                        "payload": {"text": "后段重点"},
                    },
                ],
                "frosted_regions": [
                    {"region_id": "m_fr_1", "event_id": "manual_card_1", "x": 100, "y": 160, "w": 600, "h": 200, "start_ms": 0, "end_ms": 2500},
                    {"region_id": "m_fr_2", "event_id": "manual_late_2", "x": 100, "y": 160, "w": 600, "h": 200, "start_ms": 6000, "end_ms": 7500},
                ],
                "render_windows": [
                    {"window_id": "stale_win", "output_rel_path": "work/overlays/stale.mov", "start_ms": 0, "end_ms": 8000}
                ],
            }
            atomic_write_json(ov_path, manual_spec)
            res_manual_ceibs = orch.render(
                handoff_path,
                aspect="16:9",
                framing="center",
                style="ceibs-cinema-restraint",
                allow_unconfirmed_copy=True,
                allow_unconfirmed_bgm=True,
                dry_run=True,
            )
            self.assertTrue(res_manual_ceibs["manifest"]["pipeline_config"]["track_b_enabled"])
            self.assertEqual(int(res_manual_ceibs["manifest"]["pipeline_config"]["frosted_region_count"]), 2)

            # 预演 3.5s：仅保留 manual_card_1 对应的 1 个 frosted_region（丢弃 6000ms 之后的 manual_late_2）
            res_manual_prev = orch.render(
                handoff_path,
                aspect="16:9",
                framing="center",
                style="ceibs-cinema-restraint",
                preview_window=3.5,
                allow_unconfirmed_copy=True,
                allow_unconfirmed_bgm=True,
                dry_run=True,
            )
            self.assertEqual(int(res_manual_prev["manifest"]["pipeline_config"]["frosted_region_count"]), 1)

    def test_p1_06_signature_tail_pad_fade_preserves_cv_copy_audio_only_remux_md5(self) -> None:
        """P1-06：signature-interview-v1 带 tail_pad_s=1.0 / tail_fade_out_s=0.6 时，仅换 BGM 必须命中 -c:v copy 且视频流 MD5 逐字节一致。"""

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            cut_dir = tdir / "cuts" / "default"
            handoff_path, _ = _write_test_handoff(cut_dir, duration_ms=5000, width=540, height=960)
            bgm_a = _make_tone_wav(tdir / "bgm_a.wav", duration_s=7.0, freq_hz=440.0)
            bgm_b = _make_tone_wav(tdir / "bgm_b.wav", duration_s=7.0, freq_hz=880.0)

            orch = PolishOrchestrator(repo_root=REPO_ROOT)
            init_res = orch.init_project(handoff_path, aspect="9:16", framing="center", style="signature-interview-v1")
            _confirm_copy_sheet(init_res)

            # 首轮渲染（带 BGM A + 片尾气口 1.0s + 淡出 0.6s）
            res1 = orch.render(
                handoff_path,
                aspect="9:16",
                framing="center",
                style="signature-interview-v1",
                bgm_path=bgm_a,
                encoder="libx264",
                skip_cover=True,
                skip_review_board=True,
                allow_unconfirmed_copy=False,
                allow_unconfirmed_bgm=True,
            )
            final_mp4 = cut_dir / "polish" / "final.mp4"
            self.assertTrue(final_mp4.is_file())
            self.assertFalse(res1["manifest"]["pipeline_config"]["audio_only_remux_used"])
            self.assertGreaterEqual(_ffprobe_duration_s(final_mp4), 5.75)
            vmd5_1 = _stream_md5(final_mp4, "0:v:0")
            amd5_1 = _stream_md5(final_mp4, "0:a:0")

            # 次轮仅换 BGM B：必须命中 -c:v copy 快路径，零视频重编码，视频流 MD5 完全一致，音频已切为 BGM B 且 QC 通过
            res2 = orch.render(
                handoff_path,
                aspect="9:16",
                framing="center",
                style="signature-interview-v1",
                bgm_path=bgm_b,
                encoder="libx264",
                skip_cover=True,
                skip_review_board=True,
                allow_unconfirmed_copy=False,
                allow_unconfirmed_bgm=True,
            )
            hits2 = (res2["manifest"].get("execution") or {}).get("cache_hits") or []
            self.assertTrue(
                res2["manifest"]["pipeline_config"]["audio_only_remux_used"],
                f"仅换 BGM 必须走 -c:v copy 快路径: cache_hits={hits2}, warnings={res2['warnings']}",
            )
            self.assertIn("-c:v", res2["ffmpeg_command"])
            self.assertIn("copy", res2["ffmpeg_command"])
            self.assertIn("final_video_track", hits2)
            vmd5_2 = _stream_md5(final_mp4, "0:v:0")
            amd5_2 = _stream_md5(final_mp4, "0:a:0")
            self.assertEqual(vmd5_1, vmd5_2, "换 BGM 后视频流必须逐字节不变")
            self.assertNotEqual(amd5_1, amd5_2, "换 BGM 后音频流必须真实切换")
            self.assertGreaterEqual(_ffprobe_duration_s(final_mp4), 5.75)
            qc2 = run_machine_qc(final_mp4)
            self.assertTrue(qc2["decode_ok"], f"音频快路径成片解码 QC 失败: {qc2}")

    def test_125_picture_locked_9x16_camera_plan_clean_cover_and_auto_spec_copy_quality(self) -> None:
        """#125 紧急视觉体验回归：picture_locked+9:16 显式 camera_plan + 干净封面底片/去默认品牌 + auto_spec 文案与 popIn Y 坐标。"""

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            # 1) #125-1: picture_locked=True + 9:16 + 显式 --camera-plan 必须保留人脸裁切构图，仅禁 jump_cut_zoom
            cut_dir = tdir / "cuts" / "mc_916"
            handoff_path, edited_video = _write_test_handoff(
                cut_dir,
                cut_name="mc_916",
                duration_ms=5000,
                width=1920,
                height=1080,
                picture_locked=True,
            )
            explicit_cam_path = tdir / "explicit_916_cam.json"
            explicit_cam = {
                "schema_version": SCHEMA_CAMERA_PLAN,
                "project_id": "p1b_demo",
                "cut_name": "mc_916",
                "tier": "light-director",
                "source_size": [1920, 1080],
                "target_size": [1080, 1920],
                "fps": 24.0,
                "duration_ms": 5000,
                "shots": [
                    {
                        "shot_id": "s1",
                        "start_ms": 0,
                        "end_ms": 2500,
                        "mode": "focus",
                        "crop_rect": [200, 0, 608, 1080],
                    },
                    {
                        "shot_id": "s2",
                        "start_ms": 2500,
                        "end_ms": 5000,
                        "mode": "focus",
                        "crop_rect": [1100, 0, 608, 1080],
                    },
                ],
            }
            atomic_write_json(explicit_cam_path, explicit_cam)

            orch = PolishOrchestrator(repo_root=REPO_ROOT)
            res_mc = orch.render(
                handoff_path,
                aspect="9:16",
                camera_plan_path=explicit_cam_path,
                style="dense-knowledge-v2",
                allow_unconfirmed_copy=True,
                allow_unconfirmed_bgm=True,
                dry_run=True,
            )
            pcfg_mc = res_mc["manifest"]["pipeline_config"]
            self.assertEqual(pcfg_mc["framing_tier"], "light-director", "显式 9:16 camera_plan 绝不可被 picture_locked 强覆写为 center")
            self.assertFalse(bool(pcfg_mc["jump_cut_zoom"]), "picture_locked 仍必须关闭 jump_cut_zoom")
            fc_mc = Path(res_mc["filter_complex_path"]).read_text(encoding="utf-8")
            self.assertIn("crop=608:1080:200:0", fc_mc)
            self.assertIn("crop=608:1080:1100:0", fc_mc)

            # 2) #125-2: cover_engine 必须读取无字幕干净底片 edited.mp4（绝非 final.mp4），且过滤“默认品牌配置”
            brand_default = default_brand_profile()
            brand_default["display_name"] = "默认品牌配置"
            brand_default["identity"] = {"channel_name": "默认品牌配置"}
            cov_spec = _build_cover_spec_from_copy(
                {"headline": "封面大字", "badge": "默认品牌配置"},
                compiled_spec={"title": "封面大字"},
                theme={"title": "封面大字"},
                brand_profile=brand_default,
                project_id="p1b_demo",
            )
            self.assertEqual(cov_spec["badge"], "")
            self.assertEqual(cov_spec["series_name"], "")

            cut_dir_cov = tdir / "cuts" / "cov_clean"
            handoff_cov, edited_cov = _write_test_handoff(cut_dir_cov, cut_name="cov_clean", duration_ms=4000, width=540, height=960)
            captured_cover_payloads: list[dict[str, Any]] = []
            orig_try = orch._try_run_plugin

            def _capture_cover(plugin_name: str, command_args: Any, **kwargs: Any) -> Any:
                if plugin_name == "cover_engine":
                    captured_cover_payloads.append(copy.deepcopy(dict(kwargs.get("input_payload") or {})))
                    return PluginResult(
                        ok=True,
                        plugin_name="cover_engine",
                        exit_code=0,
                        exit_category=PluginExitCode.OK,
                        duration_ms=5,
                        output_path=kwargs["output_path"],
                        output_data={"data": {"covers": {}}},
                    )
                return orig_try(plugin_name, command_args, **kwargs)

            with mock.patch.object(orch, "_try_run_plugin", side_effect=_capture_cover):
                orch.render(
                    handoff_cov,
                    aspect="9:16",
                    framing="center",
                    style="dense-knowledge-v2",
                    encoder="libx264",
                    skip_cover=False,
                    skip_review_board=True,
                    allow_unconfirmed_copy=True,
                    allow_unconfirmed_bgm=True,
                )
            self.assertEqual(len(captured_cover_payloads), 1)
            self.assertEqual(
                Path(captured_cover_payloads[0]["video_path"]).resolve(),
                edited_cov.resolve(),
                "--cover 必须从无字幕干净底片 edited.mp4 抽帧，严禁从烧录后的 final.mp4 抽帧",
            )
            self.assertNotIn("默认品牌配置", str(captured_cover_payloads[0].get("cover_spec") or ""))

        # 3) #125-3: auto_spec 过滤“默认品牌配置”、拒绝半截词/过渡废话、抬高冷开场 popIn Y 坐标
        ep_sig = resolve_effective_plan(pack_id="signature-interview-v1", scene="multi-person-interview")
        dirty_brand = default_brand_profile()
        dirty_brand["display_name"] = "默认品牌配置"
        dirty_brand["identity"] = {"channel_name": "默认品牌配置"}
        dirty_handoff = {
            "project_id": "dirty_copy",
            "cut_name": "default",
            "edited": {"duration_ms": 24000, "fps": 30.0},
            "theme": {"title": "AI 团队实战复盘", "subtitle": "一线踩坑实录"},
            "speakers": [{"speaker_id": "spk_0", "label": "王涛", "title": ""}],
            "chapters": [
                {"chapter_id": "ch_01", "index": 1, "short_title": "开场复盘", "start_ms": 0, "end_ms": 8000},
                {"chapter_id": "ch_02", "index": 2, "short_title": "架构升级", "start_ms": 8000, "end_ms": 16000},
                {"chapter_id": "ch_03", "index": 3, "short_title": "成本减半", "start_ms": 16000, "end_ms": 24000},
            ],
            "segments": [
                {"start_ms": 200, "end_ms": 2500, "speaker_id": "spk_0", "text": "我的第一个反应就觉得必须重构交付体系"},
                {"start_ms": 6000, "end_ms": 9500, "speaker_id": "spk_0", "text": "我记得那个时候是团队完全跑不动"},
                {"start_ms": 12000, "end_ms": 15500, "speaker_id": "spk_0", "text": "然后其实我们发现核心瓶颈在于数据链路"},
                {"start_ms": 18000, "end_ms": 22000, "speaker_id": "spk_0", "text": "最终我们把单次推理成本直接压缩了70%"},
            ],
        }
        copy_sheet_hints = {
            "title": "AI 团队实战复盘",
            "hook_phrases": ["必须重构交付体系"],
            "key_points": ["架构彻底升级", "推理成本降70%"],
        }
        dangling_tails = set("的了就在是从和与把被让给对跟呢吗啊吧呀着过这那也都很更最还又才刚却只")
        for aspect, canvas, (min_pop_y, max_pop_y) in (
            ("9:16", {"width": 1080, "height": 1920, "fps": 30.0, "duration_ms": 24000}, (1190, 1382)),
            ("16:9", {"width": 1920, "height": 1080, "fps": 30.0, "duration_ms": 24000}, (734, 864)),
        ):
            spec = AUTO_SPEC_MOD.auto_plan_overlay_spec(
                handoff=dirty_handoff,
                effective_plan=ep_sig,
                aspect=aspect,
                copy_sheet=copy_sheet_hints,
                brand_profile=dirty_brand,
                canvas_override=canvas,
                body_start_ms=3000,
            )
            for ev in spec["events"]:
                payload = ev.get("payload") or {}
                for v in payload.values():
                    if isinstance(v, str):
                        self.assertNotIn("默认品牌配置", v)
                if ev["kind"] == "frostedTitleCard":
                    self.assertFalse(payload.get("badge"), "默认品牌占位符应被隐藏而非泄露")
                if ev["kind"] == "popIn":
                    pos_y = int((ev.get("position") or {}).get("y") or -1)
                    self.assertGreaterEqual(pos_y, min_pop_y, f"{aspect} 冷开场 popIn y={pos_y} 应落于格 1 中下安全区")
                    self.assertLessEqual(pos_y, max_pop_y, f"{aspect} 冷开场 popIn y={pos_y} 应落于格 1 中下安全区")
                    self.assertTrue(ev.get("suppress_ass"), f"{aspect} 冷开场 popIn 必须声明 suppress_ass 以让普通字幕让位")
                    txt = str(payload.get("text") or "").strip()
                    self.assertTrue(txt)
                    self.assertNotIn(txt[-1], dangling_tails, f"popIn 不可截断在虚词尾部: {txt!r}")
                    self.assertFalse(txt.startswith(("我记得", "然后", "其实", "那个时候")))
                if ev["kind"] == "slam":
                    txt = str(payload.get("text") or "").strip()
                    self.assertTrue(txt)
                    self.assertLessEqual(len(txt), 8)
                    self.assertNotIn(txt[-1], dangling_tails, f"slam 不可截断在虚词尾部: {txt!r}")
                    self.assertFalse(txt.startswith(("我记得", "然后", "其实", "那个时候")))


if __name__ == "__main__":
    unittest.main()
