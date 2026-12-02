"""Sprint 5 ROI #2 回归测试：Gate 2 锁版/缓存/字幕精校一致 (A6/A7) + Gate 3 成片 SHA 强绑定 + A8 编排器透传与 Visual QC 拦截。"""

from __future__ import annotations

from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from cutpoint_lab.contracts import (
    SCHEMA_HANDOFF,
    SCHEMA_OVERLAY_SPEC,
    SCHEMA_POLISH_MANIFEST,
    SCHEMA_REVIEW_DECISIONS,
    atomic_write_json,
    canonical_sha256,
    file_sha256,
    read_json,
    validate_contract,
)
from cutpoint_lab.cut_resolver import CutLockTimeoutError, cut_write_lock, summarize_cut_gates
from cutpoint_lab.multicam.director import compute_plan_sha256
from cutpoint_lab.plugin_runner import PluginExitCode, PluginResult
from cutpoint_lab.polish.copy_sheet import (
    COPY_STATUS_CONFIRMED,
    COPY_STATUS_PENDING,
    CopySheetError,
    apply_copy_sheet,
    compute_overlay_copy_sha256,
    export_copy_sheet,
    parse_copy_sheet,
    verify_copy_confirmation,
)
from cutpoint_lab.polish.gate2_snapshot import (
    compute_overlay_window_fingerprint,
    discover_effective_multicam_plan,
    verify_overlay_render_windows_cache,
)
from cutpoint_lab.polish.orchestrator import PolishError, PolishOrchestrator
from cutpoint_lab.polish.review_dashboard import build_review_dashboard, import_review_decisions


REPO_ROOT = Path(__file__).resolve().parents[1]


def _ffmpeg_bin() -> str:
    return shutil.which("ffmpeg") or "ffmpeg"


def _make_tiny_video(path: Path, *, duration_s: float = 2.0, width: int = 320, height: int = 568) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        _ffmpeg_bin(),
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"color=c=#182030:s={width}x{height}:r=24:d={duration_s:.2f}",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=440:sample_rate=48000:duration={duration_s:.2f}",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-crf",
        "28",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "96k",
        str(path),
    ]
    proc = subprocess.run(cmd, check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60)
    if proc.returncode != 0 or not path.is_file():
        raise RuntimeError(f"生成测试视频失败: {proc.stderr}")
    return path


def _make_tone_wav(path: Path, *, duration_s: float = 3.0, freq_hz: float = 440.0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        _ffmpeg_bin(),
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency={freq_hz}:sample_rate=48000:duration={duration_s:.2f}",
        "-ac",
        "2",
        "-ar",
        "48000",
        str(path),
    ]
    proc = subprocess.run(cmd, check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30)
    if proc.returncode != 0 or not path.is_file():
        raise RuntimeError(f"生成测试音频失败: {proc.stderr}")
    return path


def _make_alpha_mov(path: Path, *, color_hex: str, width: int = 320, height: int = 568, duration_s: float = 1.0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        _ffmpeg_bin(),
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"color=c=black@0.0:s={width}x{height}:r=24:d={duration_s:.2f},format=rgba,"
        f"drawbox=x=24:y=160:w=220:h=80:color={color_hex}@0.92:t=fill:replace=1",
        "-c:v",
        "prores_ks",
        "-profile:v",
        "4",
        "-pix_fmt",
        "yuva444p10le",
        str(path),
    ]
    proc = subprocess.run(cmd, check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60)
    if proc.returncode != 0 or not path.is_file():
        raise RuntimeError(f"生成透明 ProRes 测试窗失败: {proc.stderr}")
    return path


def _stream_md5(media_path: Path, stream_spec: str) -> str:
    cmd = [
        _ffmpeg_bin(),
        "-hide_banner",
        "-loglevel",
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
    ]
    proc = subprocess.run(cmd, check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30)
    if proc.returncode != 0:
        raise RuntimeError(f"计算流 MD5 失败: {proc.stderr}")
    return proc.stdout.strip()


def _write_test_handoff(
    cut_dir: Path,
    *,
    project_id: str = "roi2_demo",
    cut_name: str = "default",
    duration_ms: int = 2000,
    width: int = 320,
    height: int = 568,
    x_multicam: dict | None = None,
) -> tuple[Path, Path]:
    cut_dir.mkdir(parents=True, exist_ok=True)
    video_path = _make_tiny_video(cut_dir / "edited.mp4", duration_s=duration_ms / 1000.0, width=width, height=height)
    srt_path = cut_dir / "edited.srt"
    srt_path.write_text(
        "1\n00:00:00,000 --> 00:00:01,000\n这个这个其实很重要\n\n"
        "2\n00:00:01,000 --> 00:00:02,000\n对\n",
        encoding="utf-8",
    )
    handoff: dict = {
        "schema_version": SCHEMA_HANDOFF,
        "mode": "from_talkcut",
        "project_id": project_id,
        "cut_name": cut_name,
        "source": {"path": str(video_path), "duration_ms": duration_ms, "width": width, "height": height, "fps": 24.0},
        "edited": {
            "video_rel_path": "edited.mp4",
            "srt_rel_path": "edited.srt",
            "sha256": file_sha256(video_path),
            "duration_ms": duration_ms,
            "width": width,
            "height": height,
            "fps": 24.0,
        },
        "audio": {"has_audio": True, "sample_rate": 48000, "channels": 2},
        "pacing": {"speed": 1.0},
        "segments": [
            {"id": "seg_0001", "start_ms": 0, "end_ms": 1000, "speaker_id": "0", "text": "这个这个其实很重要"},
            {"id": "seg_0002", "start_ms": 1000, "end_ms": 1500, "speaker_id": "1", "text": "对"},
            {"id": "seg_0003", "start_ms": 1500, "end_ms": duration_ms, "speaker_id": "0", "text": "孩子不用读大学了"},
        ],
        "chapters": [
            {"chapter_id": "ch_01", "index": 1, "short_title": "核心判断", "start_ms": 0, "end_ms": duration_ms},
        ],
        "quotes": [{"text": "孩子不用读大学了", "highlight_keywords": ["不用读大学"]}],
        "speakers": [
            {"speaker_id": "0", "name": "王佳梁", "en_name": "JIALIANG WANG", "role_badge": "嘉宾", "title": "超脑创始人", "org": "前科技公司 VP"},
            {"speaker_id": "1", "name": "大树", "role_badge": "主持", "title": "资深主持人", "org": "超脑访谈"},
        ],
        "cuts": [],
        "cuts_ms": [],
        "theme": {"title": "AI 时代判断", "subtitle": "真实访谈洞察"},
        "qc": {
            "machine_qc": {"status": "pass"},
            "semantic_review": {"status": "pass", "issues_found": 0},
            "copy_confirmation": {"status": "pending"},
            "human_review": {"status": "pending"},
        },
    }
    if x_multicam is not None:
        handoff["x_multicam"] = x_multicam
    handoff_path = atomic_write_json(cut_dir / "handoff.json", handoff)
    return handoff_path, video_path


def _sample_polish_spec() -> dict:
    return {
        "clip_id": "default",
        "project_id": "roi2_demo",
        "cut_name": "default",
        "title": "AI 时代判断",
        "subtitle": "真实访谈洞察",
        "descriptor": "",
        "footer": "",
        "footer_policy": "explicitly_omitted",
        "chapters": [{"chapter_id": "ch_01", "index": 1, "short_title": "核心判断", "start_ms": 0, "end_ms": 2000}],
        "highlight_keywords": ["不用读大学"],
        "cover": {"headline": "AI 时代判断", "subhead": "真实访谈洞察", "badge": "超脑"},
        "palette": {"accent_color": "#E5A84B", "reason": "暖琥珀"},
        "font_sizes": {"title": 62, "subtitle": 54, "caption": 54},
    }


def _sample_s4_overlay_spec(*, width: int = 1080, height: int = 1920, duration_ms: int = 2000) -> dict:
    return {
        "schema_version": SCHEMA_OVERLAY_SPEC,
        "project_id": "roi2_demo",
        "cut_name": "default",
        "source": "auto_plan",
        "auto_plan_meta": {
            "style_id": "signature-interview-v1",
            "source": "auto_plan",
            "uniform_subtitle_lock": True,
        },
        "canvas": {"width": width, "height": height, "fps": 24.0, "duration_ms": duration_ms},
        "backend": {"preferred": "hyperframes", "resolved": "hyperframes"},
        "events": [
            {
                "event_id": "ov_hook_01",
                "kind": "popIn",
                "start_ms": 100,
                "end_ms": 900,
                "style": {"accent_color": "#2EC9F3"},
                "payload": {
                    "text": "23年初我的一个判断",
                    "highlights": [{"text": "一个判断", "color": "#2EC9F3"}],
                    "role": "opening_hook",
                    "emphasis_preset": "liuqin-hook-burst",
                    "accent_color": "#2EC9F3",
                },
            },
            {
                "event_id": "ov_lt_01",
                "kind": "lowerThird",
                "start_ms": 1000,
                "end_ms": 1800,
                "payload": {
                    "name": "王佳梁",
                    "en_name": "JIALIANG WANG",
                    "role_badge": "嘉宾",
                    "title": "超脑创始人",
                    "org": "前科技公司 VP",
                    "title_lines": ["超脑创始人", "前科技公司 VP"],
                },
            },
            {
                "event_id": "ov_slam_01",
                "kind": "slam",
                "start_ms": 1100,
                "end_ms": 1700,
                "payload": {
                    "text": "算力暴跌",
                    "lead_in_text": "原始银白引导句",
                    "lead_text": "原始银白引导句",
                    "emphasis_preset": "gold-seal-slam",
                },
            },
        ],
    }


def _sample_manifest(
    *,
    project_id: str = "roi2_demo",
    cut_name: str = "default",
    final_sha: str = "aaaa1111aaaa1111aaaa1111aaaa1111",
) -> dict:
    return {
        "schema_version": SCHEMA_POLISH_MANIFEST,
        "created_at": "2026-12-01T10:00:00+08:00",
        "updated_at": "2026-12-01T10:00:00+08:00",
        "project_id": project_id,
        "cut_name": cut_name,
        "mode": "from_handoff",
        "inputs": {"edited_video_sha256": "src_sha_001"},
        "pipeline_config": {"framing_tier": "center"},
        "outputs": {"final_video": {"rel_path": "final.mp4", "sha256": final_sha}},
        "qc": {
            "machine_qc": {"status": "pass", "decode_ok": True},
            "semantic_review": {"status": "pass", "issues_found": 0},
            "copy_confirmation": {"status": "confirmed", "copy_sheet_sha256": "sheet_sha_001"},
            "human_review": {"status": "pending", "notes": ""},
        },
    }


class TestSprint5ROI2GateConsistency(unittest.TestCase):
    # ------------------------------------------------------------------
    # 1. A7-1：S4 名牌完整字段（en_name/badge/role_badge/title_lines）与同步规则
    # ------------------------------------------------------------------
    def test_a7_lower_third_full_fields_title_lines_sync_and_hash_coverage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec = _sample_polish_spec()
            ov = _sample_s4_overlay_spec()
            # 预设旧缓存 render_windows，验证改字后必须被清除（A6）
            ov["render_windows"] = [
                {
                    "window_id": "win_01",
                    "start_ms": 0,
                    "end_ms": 1900,
                    "event_ids": ["ov_hook_01", "ov_lt_01", "ov_slam_01"],
                    "output_rel_path": "work/overlays/win_01.mov",
                    "render_fingerprint": "stale_fp_a",
                }
            ]
            spec_p = atomic_write_json(root / "polish_spec.json", spec)
            ov_p = atomic_write_json(root / "overlay_spec.json", ov)
            sheet_p = root / "画面文字编订.md"

            export_copy_sheet(spec, sheet_p, overlay_spec=ov)
            md = sheet_p.read_text(encoding="utf-8")
            self.assertIn("overlay.ov_lt_01.en_name", md)
            self.assertIn("overlay.ov_lt_01.role_badge", md)
            self.assertIn("overlay.ov_lt_01.title_lines", md)

            # 1) 修改 title / org / en_name / role_badge，不手改 title_lines -> 必须同步重建 title_lines 并清旧 render_windows
            md_edit = md.replace(f"copy-status: {COPY_STATUS_PENDING}", f"copy-status: {COPY_STATUS_CONFIRMED}")
            md_edit = md_edit.replace(
                "| `overlay.ov_lt_01.title` | 动效 lowerThird · 人名条职务（≤28字） | 超脑创始人 |",
                "| `overlay.ov_lt_01.title` | 动效 lowerThird · 人名条职务（≤28字） | AI 工程架构师 |",
            )
            md_edit = md_edit.replace(
                "| `overlay.ov_lt_01.org` | 动效 lowerThird · 人名条机构（≤24字） | 前科技公司 VP |",
                "| `overlay.ov_lt_01.org` | 动效 lowerThird · 人名条机构（≤24字） | 独立实验室 |",
            )
            md_edit = md_edit.replace("JIALIANG WANG", "MICHAEL WANG")
            md_edit = md_edit.replace("| `overlay.ov_lt_01.role_badge` | 动效 lowerThird · 人名条角色角标（≤16字） | 嘉宾 |",
                                      "| `overlay.ov_lt_01.role_badge` | 动效 lowerThird · 人名条角色角标（≤16字） | 特邀嘉宾 |")
            md_edit = md_edit.replace("23年初我的一个判断", "孩子不用读大学了")
            md_edit = md_edit.replace("原始银白引导句", "新版银白引导句")
            sheet_p.write_text(md_edit, encoding="utf-8")

            res = apply_copy_sheet(spec_p, sheet_p, approval="人工审定版本 B", overlay_spec_path=ov_p)
            self.assertTrue(res["ok"])

            for check_path in (ov_p, root / "overlay_spec.locked.json"):
                synced = read_json(check_path)
                self.assertNotIn("render_windows", synced, "改写任何 overlay 文案后必须清除旧 render_windows 缓存")
                lt = next(e for e in synced["events"] if e["event_id"] == "ov_lt_01")["payload"]
                self.assertEqual(lt["title"], "AI 工程架构师")
                self.assertEqual(lt["org"], "独立实验室")
                self.assertEqual(lt["title_lines"], ["AI 工程架构师", "独立实验室"])
                self.assertEqual(lt["en_name"], "MICHAEL WANG")
                self.assertEqual(lt["role_badge"], "特邀嘉宾")

                hook = next(e for e in synced["events"] if e["event_id"] == "ov_hook_01")["payload"]
                self.assertEqual(hook["highlights"], [{"text": "不用读大学", "color": "#2EC9F3"}])

                slam = next(e for e in synced["events"] if e["event_id"] == "ov_slam_01")["payload"]
                self.assertEqual(slam["lead_in_text"], "新版银白引导句")
                self.assertEqual(slam["lead_text"], "新版银白引导句")

            # 2) 用户显式修改 title_lines 时，以显式为准并反填 title/org
            sheet_p2 = root / "画面文字编订2.md"
            export_copy_sheet(spec, sheet_p2, overlay_spec=read_json(ov_p))
            md2 = sheet_p2.read_text(encoding="utf-8")
            md2 = md2.replace(f"copy-status: {COPY_STATUS_PENDING}", f"copy-status: {COPY_STATUS_CONFIRMED}")
            md2 = md2.replace("AI 工程架构师<br>独立实验室", "自定义第一行<br>自定义第二行")
            sheet_p2.write_text(md2, encoding="utf-8")
            apply_copy_sheet(spec_p, sheet_p2, approval="显式分行确认", overlay_spec_path=ov_p)
            lt2 = next(e for e in read_json(ov_p)["events"] if e["event_id"] == "ov_lt_01")["payload"]
            self.assertEqual(lt2["title_lines"], ["自定义第一行", "自定义第二行"])
            self.assertEqual(lt2["title"], "自定义第一行")
            self.assertEqual(lt2["org"], "自定义第二行")

            # 3) compute_overlay_copy_sha256 覆盖全部 S4 名牌字段（en_name/badge/role_badge/title_lines）与 highlights
            base_ov = _sample_s4_overlay_spec()
            base_sha = compute_overlay_copy_sha256(base_ov)
            for mut_label, mutator in [
                ("en_name", lambda d: d["events"][1]["payload"].__setitem__("en_name", "OTHER NAME")),
                ("role_badge", lambda d: d["events"][1]["payload"].__setitem__("role_badge", "主理人")),
                ("badge", lambda d: d["events"][1]["payload"].__setitem__("badge", "专栏作者")),
                ("title_lines", lambda d: d["events"][1]["payload"].__setitem__("title_lines", ["新第一行", "新第二行"])),
                ("highlights", lambda d: d["events"][0]["payload"].__setitem__("highlights", [{"text": "23年初", "color": "#2EC9F3"}])),
            ]:
                cloned = _sample_s4_overlay_spec()
                mutator(cloned)
                self.assertNotEqual(
                    compute_overlay_copy_sha256(cloned),
                    base_sha,
                    f"修改 {mut_label} 必须改变 compute_overlay_copy_sha256",
                )

    # ------------------------------------------------------------------
    # 2. A6：彻底修复「锁 B 渲 A」+ 强校验 render_fingerprint + 100% 保住 BGM -c:v copy 快路径
    # ------------------------------------------------------------------
    def test_a6_window_fingerprint_prevents_stale_render_and_preserves_bgm_fast_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cut_dir = root / "cuts" / "default"
            handoff_path, _ = _write_test_handoff(cut_dir, duration_ms=2000)
            bgm_a = _make_tone_wav(root / "bgm_a.wav", duration_s=3.0, freq_hz=440.0)
            bgm_b = _make_tone_wav(root / "bgm_b.wav", duration_s=3.0, freq_hz=880.0)

            orch = PolishOrchestrator(repo_root=REPO_ROOT)
            polish_dir = cut_dir / "polish"
            polish_dir.mkdir(parents=True, exist_ok=True)
            spec = _sample_polish_spec()
            ov = _sample_s4_overlay_spec()
            spec_p = atomic_write_json(polish_dir / "polish_spec.json", spec)
            ov_p = atomic_write_json(polish_dir / "overlay_spec.json", ov)
            sheet_p = polish_dir / "画面文字编订.md"

            # Lock A
            export_copy_sheet(spec, sheet_p, overlay_spec=ov)
            sheet_p.write_text(
                sheet_p.read_text(encoding="utf-8").replace(COPY_STATUS_PENDING, COPY_STATUS_CONFIRMED),
                encoding="utf-8",
            )
            apply_copy_sheet(spec_p, sheet_p, approval="锁版 A", overlay_spec_path=ov_p)

            render_calls: list[dict] = []
            orig_try_run = orch._try_run_plugin

            def _mock_plugin(plugin_name: str, command_args, **kwargs):
                payload = kwargs.get("input_payload") or {}
                if plugin_name == "overlay_bridge" and payload.get("action") == "render":
                    ov_in = payload["params"]["overlay_spec"]
                    lt_title = next(e for e in ov_in["events"] if e["event_id"] == "ov_lt_01")["payload"]["title"]
                    render_calls.append({"lt_title": lt_title, "ov_in": ov_in})
                    color_hex = "#11AAFF" if lt_title == "超脑创始人" else "#FF3344"
                    mov_path = Path(payload["params"]["out_dir"]) / "win_01.mov"
                    _make_alpha_mov(mov_path, color_hex=color_hex, width=1080, height=1920)
                    win_out = {
                        "window_id": "win_01",
                        "start_ms": 100,
                        "end_ms": 1800,
                        "event_ids": ["ov_hook_01", "ov_lt_01", "ov_slam_01"],
                        "path": str(mov_path),
                    }
                    return PluginResult(
                        ok=True,
                        plugin_name="overlay_bridge",
                        exit_code=0,
                        exit_category=PluginExitCode.OK,
                        duration_ms=20,
                        output_path=kwargs["output_path"],
                        output_data={
                            "data": {
                                "backend_used": "hyperframes",
                                "render_windows": [win_out],
                                "frosted_regions": [],
                                "suppress_ranges": [],
                                "overlay_spec": ov_in,
                            }
                        },
                    )
                return orig_try_run(plugin_name, command_args, **kwargs)

            with mock.patch.object(orch, "_try_run_plugin", side_effect=_mock_plugin):
                # 1) Render A
                res_a = orch.render(
                    handoff_path,
                    aspect="9:16",
                    framing="center",
                    style="signature-interview-v1",
                    tweaks={"overlay": {"opening_captions_enabled": True}},
                    bgm_path=bgm_a,
                    encoder="libx264",
                    skip_cover=True,
                    skip_review_board=True,
                    disable_subtitle_polish=True,
                    allow_unconfirmed_copy=False,
                    allow_unconfirmed_bgm=True,
                )
                self.assertEqual(len(render_calls), 1)
                self.assertEqual(render_calls[0]["lt_title"], "超脑创始人")
                final_mp4 = polish_dir / "final.mp4"
                vmd5_a = _stream_md5(final_mp4, "0:v:0")
                amd5_a = _stream_md5(final_mp4, "0:a:0")
                final_sha_a = res_a["manifest"]["outputs"]["final_video"]["sha256"]

                persisted_a = read_json(ov_p)
                self.assertIn("render_windows", persisted_a)
                fp_a = persisted_a["render_windows"][0].get("render_fingerprint")
                self.assertTrue(fp_a)
                self.assertNotIn("path", persisted_a["render_windows"][0], "落盘 render_windows 不应写入本机绝对路径")

                # 2) 仅换 BGM B -> 必须命中 overlay_alpha 缓存 + -c:v copy 视频直拷快路径，视频流 MD5 完全不变
                res_bgm_b = orch.render(
                    handoff_path,
                    aspect="9:16",
                    framing="center",
                    style="signature-interview-v1",
                    tweaks={"overlay": {"opening_captions_enabled": True}},
                    bgm_path=bgm_b,
                    encoder="libx264",
                    skip_cover=True,
                    skip_review_board=True,
                    disable_subtitle_polish=True,
                    allow_unconfirmed_copy=False,
                    allow_unconfirmed_bgm=True,
                )
                self.assertEqual(len(render_calls), 1, "仅换 BGM 不得击穿 overlay_alpha 透明片缓存")
                self.assertIn("overlay_alpha", res_bgm_b["manifest"]["execution"]["cache_hits"])
                self.assertTrue(
                    res_bgm_b["manifest"]["pipeline_config"]["audio_only_remux_used"],
                    "仅换 BGM 必须 100% 命中 -c:v copy 视频直拷快路径",
                )
                self.assertEqual(_stream_md5(final_mp4, "0:v:0"), vmd5_a)
                self.assertNotEqual(_stream_md5(final_mp4, "0:a:0"), amd5_a)

                # 3) 二次锁版 B：改职务与引导句 -> copy_sheet.apply 清旧 render_windows
                export_copy_sheet(spec, sheet_p, overlay_spec=read_json(ov_p))
                md_b = sheet_p.read_text(encoding="utf-8")
                md_b = md_b.replace(COPY_STATUS_PENDING, COPY_STATUS_CONFIRMED)
                md_b = md_b.replace(
                    "| `overlay.ov_lt_01.title` | 动效 lowerThird · 人名条职务（≤28字） | 超脑创始人 |",
                    "| `overlay.ov_lt_01.title` | 动效 lowerThird · 人名条职务（≤28字） | 新职务版本B |",
                )
                md_b = md_b.replace("原始银白引导句", "版本B引导句")
                sheet_p.write_text(md_b, encoding="utf-8")
                apply_copy_sheet(spec_p, sheet_p, approval="锁版 B", overlay_spec_path=ov_p)
                ov_after_apply_b = read_json(ov_p)
                self.assertNotIn("render_windows", ov_after_apply_b)

                # 4) 即使有人把旧版 A 的 render_windows（含旧 render_fingerprint）强行塞回 overlay_spec.json，
                #    orchestrator 仍必须因 render_fingerprint 不匹配拒绝复用并重渲版本 B！
                ov_after_apply_b["render_windows"] = persisted_a["render_windows"]
                atomic_write_json(ov_p, ov_after_apply_b)

                res_b = orch.render(
                    handoff_path,
                    aspect="9:16",
                    framing="center",
                    style="signature-interview-v1",
                    tweaks={"overlay": {"opening_captions_enabled": True}},
                    bgm_path=bgm_b,
                    encoder="libx264",
                    skip_cover=True,
                    skip_review_board=True,
                    disable_subtitle_polish=True,
                    allow_unconfirmed_copy=False,
                    allow_unconfirmed_bgm=True,
                )
                self.assertEqual(len(render_calls), 2, "旧 render_fingerprint 必须强制触发重渲版本 B")
                self.assertEqual(render_calls[1]["lt_title"], "新职务版本B")
                self.assertIn("overlay_alpha", res_b["manifest"]["execution"]["cache_misses"])
                self.assertFalse(res_b["manifest"]["pipeline_config"]["audio_only_remux_used"])
                self.assertNotEqual(_stream_md5(final_mp4, "0:v:0"), vmd5_a)
                self.assertNotEqual(res_b["manifest"]["outputs"]["final_video"]["sha256"], final_sha_a)
                fp_b = read_json(ov_p)["render_windows"][0].get("render_fingerprint")
                self.assertNotEqual(fp_b, fp_a)

    def test_a6_window_fingerprint_unit_sensitivity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            polish_dir = Path(tmp) / "polish"
            proj_dir = Path(tmp)
            mov_p = polish_dir / "work" / "overlays" / "win_01.mov"
            mov_p.parent.mkdir(parents=True, exist_ok=True)
            mov_p.write_bytes(b"fake-prores-data")

            ov = _sample_s4_overlay_spec()
            win = {
                "window_id": "win_01",
                "start_ms": 100,
                "end_ms": 1800,
                "event_ids": ["ov_hook_01", "ov_lt_01", "ov_slam_01"],
                "output_rel_path": "work/overlays/win_01.mov",
                "output_file_sha256": file_sha256(mov_p),
            }
            copy_sha = compute_overlay_copy_sha256(ov)
            fp = compute_overlay_window_fingerprint(
                win,
                ov,
                backend="hyperframes",
                style_id="signature-interview-v1",
                target_size=(320, 568),
                fps=24.0,
                overlay_copy_sha256=copy_sha,
            )
            win["render_fingerprint"] = fp

            ok, _reason, resolved = verify_overlay_render_windows_cache(
                ov,
                [win],
                polish_dir=polish_dir,
                project_dir=proj_dir,
                backend="hyperframes",
                style_id="signature-interview-v1",
                target_size=(320, 568),
                fps=24.0,
                overlay_copy_sha256=copy_sha,
            )
            self.assertTrue(ok)
            self.assertEqual(len(resolved), 1)

            # 缺 render_fingerprint 必须拒绝
            win_no_fp = {k: v for k, v in win.items() if k != "render_fingerprint"}
            ok_no_fp, _, _ = verify_overlay_render_windows_cache(
                ov, [win_no_fp], polish_dir=polish_dir, project_dir=proj_dir,
                backend="hyperframes", style_id="signature-interview-v1",
                target_size=(320, 568), fps=24.0, overlay_copy_sha256=copy_sha,
            )
            self.assertFalse(ok_no_fp)

            # 改 style_id / backend / target_size / 时间窗 / 名牌字段 / 高亮任一项，均必须失效
            ok_style, _, _ = verify_overlay_render_windows_cache(
                ov, [win], polish_dir=polish_dir, project_dir=proj_dir,
                backend="hyperframes", style_id="dense-knowledge-v2",
                target_size=(320, 568), fps=24.0, overlay_copy_sha256=copy_sha,
            )
            self.assertFalse(ok_style)

            ok_size, _, _ = verify_overlay_render_windows_cache(
                ov, [win], polish_dir=polish_dir, project_dir=proj_dir,
                backend="hyperframes", style_id="signature-interview-v1",
                target_size=(1080, 1920), fps=24.0, overlay_copy_sha256=copy_sha,
            )
            self.assertFalse(ok_size)

            # 篡改磁盘透明片文件必须被 output_file_sha256 拦截
            mov_p.write_bytes(b"tampered-mov-bytes")
            ok_file, _, _ = verify_overlay_render_windows_cache(
                ov, [win], polish_dir=polish_dir, project_dir=proj_dir,
                backend="hyperframes", style_id="signature-interview-v1",
                target_size=(320, 568), fps=24.0, overlay_copy_sha256=copy_sha,
            )
            self.assertFalse(ok_file)

    # ------------------------------------------------------------------
    # 3. A7-2：Gate 2 快照记录 subtitle_polish_diff_sha256 并拦截外部替换/篡改 diff 文件
    # ------------------------------------------------------------------
    def test_a7_subtitle_polish_diff_sha256_blocks_tampered_diff_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cut_dir = Path(tmp) / "cuts" / "default"
            handoff_path, _ = _write_test_handoff(cut_dir, duration_ms=2000)
            orch = PolishOrchestrator(repo_root=REPO_ROOT)

            init_res = orch.init_project(
                handoff_path,
                aspect="9:16",
                framing="center",
                style="signature-interview-v1",
                scene="multi-person-interview",
            )
            polish_dir = cut_dir / "polish"
            sheet_p = Path(init_res["copy_sheet_path"])
            sheet_text = sheet_p.read_text(encoding="utf-8")
            self.assertIn("<!-- subtitle-polish-diff-sha256:", sheet_text)
            parsed = parse_copy_sheet(sheet_text)
            self.assertTrue(parsed["subtitle_polish_diff_sha256"])

            # 1) 导出后、锁版前篡改 subtitle_polish_diff.json -> apply_copy_sheet 必须拦截
            canonical_diff = polish_dir / "subtitle_polish_diff.json"
            orig_diff_bytes = canonical_diff.read_bytes()
            tampered_doc = read_json(canonical_diff)
            tampered_doc["polished_segments"][0]["text"] = "未经确认的外部替换字幕"
            atomic_write_json(canonical_diff, tampered_doc)
            sheet_p.write_text(sheet_text.replace(COPY_STATUS_PENDING, COPY_STATUS_CONFIRMED), encoding="utf-8")
            with self.assertRaises(CopySheetError) as ctx_pre_apply:
                apply_copy_sheet(init_res["polish_spec_path"], sheet_p, approval="测试锁版")
            self.assertIn("精校字幕 diff 漂移拦截", str(ctx_pre_apply.exception))

            # 恢复正版 diff 并正常锁版
            canonical_diff.write_bytes(orig_diff_bytes)
            apply_res = apply_copy_sheet(init_res["polish_spec_path"], sheet_p, approval="正式锁版确认")
            snap = apply_res["gate2_snapshot"]
            locked_diff = polish_dir / "subtitle_polish_diff.locked.json"
            self.assertTrue(locked_diff.is_file())
            self.assertEqual(snap["subtitle_polish_diff_sha256"], file_sha256(locked_diff))
            self.assertEqual(apply_res["subtitle_polish_diff_sha256"], file_sha256(locked_diff))

            # 2) 锁版后外部替换 polish/subtitle_polish_diff.json（不动 SRT 与 .locked.json）-> 必须拦截渲染！
            atomic_write_json(canonical_diff, tampered_doc)
            chk_canon = verify_copy_confirmation(apply_res["compiled_path"], sheet_p)
            self.assertFalse(chk_canon["ok"])
            self.assertEqual(chk_canon["status"], "stale")
            with self.assertRaises(PolishError) as ctx_canon_tamper:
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
            self.assertIn("subtitle_polish_diff.json", str(ctx_canon_tamper.exception))

            # 3) 恢复 canonical，仅篡改 subtitle_polish_diff.locked.json -> 同样必须拦截！
            canonical_diff.write_bytes(orig_diff_bytes)
            atomic_write_json(locked_diff, tampered_doc)
            chk_locked = verify_copy_confirmation(apply_res["compiled_path"], sheet_p)
            self.assertFalse(chk_locked["ok"])
            with self.assertRaises(PolishError) as ctx_locked_tamper:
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
            self.assertIn("diff", str(ctx_locked_tamper.exception).lower())

            # 4) 模拟篡改 compiled.json 去掉 subtitle_polish_diff_sha256（试图绕过校验消费 diff）-> 必须拒绝！
            locked_diff.write_bytes(orig_diff_bytes)
            compiled_path = Path(apply_res["compiled_path"])
            compiled_doc = read_json(compiled_path)
            compiled_doc["gate2_snapshot"].pop("subtitle_polish_diff_sha256", None)
            atomic_write_json(compiled_path, compiled_doc)
            with self.assertRaises(PolishError) as ctx_missing_sha:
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
            self.assertIn("subtitle_polish_diff_sha256", str(ctx_missing_sha.exception))

    # ------------------------------------------------------------------
    # 4. Gate 3：审批强制绑定成片 SHA，移除宽松 ID 与单决定兜底
    # ------------------------------------------------------------------
    def test_gate3_import_review_decisions_strict_final_video_sha_binding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            final_mp4 = root / "final.mp4"
            final_mp4.write_bytes(b"real-rendered-final-mp4-version-B")
            sha_a = "a" * 64
            sha_b = file_sha256(final_mp4)
            pm_b = atomic_write_json(root / "polish_manifest_b.json", _sample_manifest(final_sha=sha_b))

            def _write_dec(name: str, decisions: list[dict]) -> Path:
                payload = {
                    "schema_version": SCHEMA_REVIEW_DECISIONS,
                    "manifest_sha256": "batch_sha_001",
                    "exported_at": "2026-12-01T11:00:00+08:00",
                    "reviewer": "michael",
                    "decisions": decisions,
                }
                self.assertEqual(validate_contract(payload, SCHEMA_REVIEW_DECISIONS), [])
                return atomic_write_json(root / name, payload)

            # 反例 1：旧成片 A 的审批回执尝试回写到同项目/同 Cut 新成片 B -> 必须报错拒绝，且 B 仍为 pending
            dec_old_a = _write_dec(
                "dec_old_a.json",
                [
                    {
                        "clip_id": "default",
                        "project_id": "roi2_demo",
                        "cut_name": "default",
                        "final_video_sha256": sha_a,
                        "human_review": "approved",
                    }
                ],
            )
            with self.assertRaises(ValueError) as ctx_replay:
                import_review_decisions(dec_old_a, pm_b)
            self.assertIn("SHA 不一致", str(ctx_replay.exception))
            self.assertEqual(read_json(pm_b)["qc"]["human_review"]["status"], "pending")

            # 反例 2：缺失成片 SHA -> 必须报错拒绝
            dec_no_sha = _write_dec(
                "dec_no_sha.json",
                [
                    {
                        "clip_id": "default",
                        "project_id": "roi2_demo",
                        "cut_name": "default",
                        "human_review": "approved",
                    }
                ],
            )
            with self.assertRaises(ValueError) as ctx_no_sha:
                import_review_decisions(dec_no_sha, pm_b)
            self.assertIn("缺少成片视频 SHA", str(ctx_no_sha.exception))
            self.assertEqual(read_json(pm_b)["qc"]["human_review"]["status"], "pending")

            # 反例 3：不同 project_id/cut_name 的单决定不再触发「单决定兜底」-> 必须报错拒绝
            dec_other_clip = _write_dec(
                "dec_other.json",
                [
                    {
                        "clip_id": "other_clip",
                        "project_id": "other_project",
                        "cut_name": "other_cut",
                        "final_video_sha256": sha_a,
                        "human_review": "approved",
                    }
                ],
            )
            with self.assertRaises(ValueError):
                import_review_decisions(dec_other_clip, pm_b)
            self.assertEqual(read_json(pm_b)["qc"]["human_review"]["status"], "pending")

            # 反例 4：不同 project_id 但同 cut_name="default"（旧宽松 ID 匹配漏洞）-> 必须报错拒绝
            dec_same_cut = _write_dec(
                "dec_same_cut.json",
                [
                    {
                        "clip_id": "default",
                        "project_id": "other_project",
                        "cut_name": "default",
                        "final_video_sha256": sha_b,
                        "human_review": "approved",
                    }
                ],
            )
            with self.assertRaises(ValueError):
                import_review_decisions(dec_same_cut, pm_b)
            self.assertEqual(read_json(pm_b)["qc"]["human_review"]["status"], "pending")

            # 反例 5：同记录内 final_video_sha256 与 video_sha256 冲突 -> 必须报错拒绝
            dec_conflict = _write_dec(
                "dec_conflict.json",
                [
                    {
                        "clip_id": "default",
                        "project_id": "roi2_demo",
                        "cut_name": "default",
                        "final_video_sha256": sha_b,
                        "video_sha256": sha_a,
                        "human_review": "approved",
                    }
                ],
            )
            with self.assertRaises(ValueError):
                import_review_decisions(dec_conflict, pm_b)

            # 正例 1：使用 video_sha256 别名且与当前成片 B 一致 -> 正常回写并记录绑定 SHA，不篡改其他三态
            dec_alias_b = _write_dec(
                "dec_alias_b.json",
                [
                    {
                        "clip_id": "default",
                        "project_id": "roi2_demo",
                        "cut_name": "default",
                        "video_sha256": sha_b,
                        "human_review": "approved",
                        "notes": "成片 B 审核通过",
                    }
                ],
            )
            res_ok = import_review_decisions(dec_alias_b, pm_b)
            self.assertTrue(res_ok["ok"])
            self.assertEqual(res_ok["updated_count"], 1)
            pm_updated = read_json(pm_b)
            self.assertEqual(pm_updated["qc"]["human_review"]["status"], "approved")
            self.assertEqual(pm_updated["qc"]["human_review"]["final_video_sha256"], sha_b)
            self.assertEqual(pm_updated["qc"]["machine_qc"]["status"], "pass")
            self.assertEqual(pm_updated["qc"]["copy_confirmation"]["status"], "confirmed")

            # 看板构建时若旧 human_review 绑定的 SHA 与新成片不符，必须自动重置为 pending
            dash_res = build_review_dashboard(
                [
                    {
                        "clip_id": "default",
                        "project_id": "roi2_demo",
                        "cut_name": "default",
                        "title": "新版本成片 C",
                        "final_video_sha256": "c" * 64,
                        "qc": pm_updated["qc"],
                    }
                ],
                root / "dash_c",
            )
            dash_manifest = read_json(dash_res["manifest_json"])
            self.assertEqual(dash_manifest["clips"][0]["qc"]["human_review"]["status"], "pending")

            # 反例 6（Codex R1）：清单与回执都指向 A，但磁盘 final.mp4 已被替换为 B -> 必须算磁盘真文件 SHA 并拒绝！
            disk_mismatch_dir = root / "disk_mismatch"
            disk_mismatch_dir.mkdir(parents=True)
            disk_final = disk_mismatch_dir / "final.mp4"
            disk_final.write_bytes(b"video-A-original")
            real_sha_a = file_sha256(disk_final)
            pm_a = atomic_write_json(
                disk_mismatch_dir / "polish_manifest.json",
                _sample_manifest(final_sha=real_sha_a),
            )
            dec_match_a = _write_dec(
                "dec_match_real_a.json",
                [
                    {
                        "clip_id": "default",
                        "project_id": "roi2_demo",
                        "cut_name": "default",
                        "final_video_sha256": real_sha_a,
                        "human_review": "approved",
                    }
                ],
            )
            # 替换磁盘文件为视频 B（清单与回执仍均指向 A）
            disk_final.write_bytes(b"video-B-replaced-on-disk")
            with self.assertRaises(ValueError) as ctx_disk_sha:
                import_review_decisions(dec_match_a, pm_a)
            self.assertIn("磁盘真实成片文件 SHA-256 与清单不一致", str(ctx_disk_sha.exception))
            self.assertEqual(read_json(pm_a)["qc"]["human_review"]["status"], "pending")

            # 反例 7：磁盘 final.mp4 缺失 -> 必须拒绝导入
            disk_final.unlink()
            with self.assertRaises(ValueError) as ctx_disk_missing:
                import_review_decisions(dec_match_a, pm_a)
            self.assertIn("磁盘成片文件不存在", str(ctx_disk_missing.exception))
            self.assertEqual(read_json(pm_a)["qc"]["human_review"]["status"], "pending")

            # 反例 8：Gate 3 审批导入接入 cut_write_lock，跨进程持锁时必须阻塞超时不覆写清单
            lock_cut_dir = root / "locked_cut"
            lock_polish_dir = lock_cut_dir / "polish"
            lock_polish_dir.mkdir(parents=True)
            locked_final = lock_polish_dir / "final.mp4"
            locked_final.write_bytes(b"video-A-original")
            pm_locked = atomic_write_json(
                lock_polish_dir / "polish_manifest.json",
                _sample_manifest(final_sha=real_sha_a),
            )
            ready_flag = lock_cut_dir / ".gate3_lock_ready"
            holder_script = (
                "import sys, time\n"
                "from pathlib import Path\n"
                "from cutpoint_lab.cut_resolver import cut_write_lock\n"
                "with cut_write_lock(Path(sys.argv[1]), timeout_s=5.0):\n"
                "    Path(sys.argv[2]).write_text('ok', encoding='utf-8')\n"
                "    time.sleep(2.5)\n"
            )
            env = {**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")}
            proc = subprocess.Popen(
                [sys.executable, "-c", holder_script, str(lock_cut_dir), str(ready_flag)],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and not ready_flag.is_file():
                    time.sleep(0.02)
                self.assertTrue(ready_flag.is_file())
                with self.assertRaises(CutLockTimeoutError):
                    import_review_decisions(dec_match_a, pm_locked, lock_timeout_s=0.15)
                self.assertEqual(read_json(pm_locked)["qc"]["human_review"]["status"], "pending")
            finally:
                proc.terminate()
                proc.communicate(timeout=5.0)

    # ------------------------------------------------------------------
    # 5. A8：编排器侧透传 multicam_plan + Visual QC 拦截严禁静默降级 Track A
    # ------------------------------------------------------------------
    def test_a8_orchestrator_passthrough_multicam_plan_and_blocks_visual_qc_silent_downgrade(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cut_dir = root / "cuts" / "default"
            stale_external_mc = atomic_write_json(
                root / "stale_old_dir" / "multicam_plan.json",
                {
                    "schema_version": "talkcut.multicam_plan/v1",
                    "speaker_camera_map": {"0": "cam_stale"},
                    "shots": [{"shot_id": "s0", "start_ms": 0, "end_ms": 2000, "camera_id": "cam_stale"}],
                },
            )
            handoff_path, _ = _write_test_handoff(
                cut_dir,
                duration_ms=8000,
                x_multicam={"picture_locked": True, "multicam_plan_path": str(stale_external_mc)},
            )
            # 补充足够正片时长与分章，使 auto_plan 在 init 阶段生成真实的 Track B 动效事件（含开场/S4 名牌）
            hf_doc = read_json(handoff_path)
            hf_doc["segments"] = [
                {"id": "seg_0001", "start_ms": 0, "end_ms": 2500, "speaker_id": "0", "text": "23年初我做了一个大胆的判断"},
                {"id": "seg_0002", "start_ms": 2500, "end_ms": 5500, "speaker_id": "0", "text": "孩子以后可能真的不用读大学了"},
                {"id": "seg_0003", "start_ms": 5500, "end_ms": 8000, "speaker_id": "1", "text": "这个判断当时很多人都不太相信"},
            ]
            hf_doc["chapters"] = [
                {"chapter_id": "ch_01", "index": 1, "short_title": "开场判断", "start_ms": 0, "end_ms": 3000},
                {"chapter_id": "ch_02", "index": 2, "short_title": "核心推理", "start_ms": 3000, "end_ms": 8000},
            ]
            atomic_write_json(handoff_path, hf_doc)
            # 同目录 multicam_plan.json 优先级高于外部旧路径
            local_mc_data = {
                "schema_version": "talkcut.multicam_plan/v1",
                "output_duration_ms": 8000,
                "speaker_camera_map": {"0": "cam_guest", "1": "cam_host"},
                "shots": [
                    {"shot_id": "shot_01", "output_start_ms": 0, "output_end_ms": 3000, "camera_id": "cam_guest", "active_speaker_id": "0"},
                    {"shot_id": "shot_02", "output_start_ms": 3000, "output_end_ms": 6200, "camera_id": "cam_guest", "active_speaker_id": "0"},
                    {"shot_id": "shot_03", "output_start_ms": 6200, "output_end_ms": 8000, "camera_id": "cam_host", "active_speaker_id": "1"},
                ],
            }
            local_mc_path = atomic_write_json(cut_dir / "multicam_plan.json", local_mc_data)

            loaded_mc, loaded_path, warn = discover_effective_multicam_plan(
                cut_dir, cut_dir / "polish", handoff=read_json(handoff_path), expected_duration_ms=8000
            )
            self.assertIsNone(warn)
            self.assertEqual(loaded_path, local_mc_path)
            self.assertEqual(loaded_mc["speaker_camera_map"]["0"], "cam_guest")

            orch = PolishOrchestrator(repo_root=REPO_ROOT)
            seen_overlay_calls: list[tuple[str, dict]] = []
            orig_try_run = orch._try_run_plugin

            def _spy_and_qc_fail(plugin_name: str, command_args, **kwargs):
                payload = kwargs.get("input_payload") or {}
                if plugin_name == "overlay_bridge":
                    action = str(payload.get("action") or "")
                    seen_overlay_calls.append((action, dict(payload.get("params") or {})))
                    if action == "render":
                        return PluginResult(
                            ok=False,
                            plugin_name="overlay_bridge",
                            exit_code=int(PluginExitCode.GATE_BLOCKED),
                            exit_category=PluginExitCode.GATE_BLOCKED,
                            duration_ms=15,
                            output_path=kwargs["output_path"],
                            error={
                                "code": "VISUAL_QC_BLOCKED",
                                "message": "Visual QC 拦截：1 个动效事件未通过安全区机检",
                            },
                        )
                return orig_try_run(plugin_name, command_args, **kwargs)

            with mock.patch.object(orch, "_try_run_plugin", side_effect=_spy_and_qc_fail):
                # 1) init_project 调 overlay_bridge auto_plan 时必须显式透传 params["multicam_plan"]
                init_res = orch.init_project(
                    handoff_path,
                    aspect="9:16",
                    framing="center",
                    style="signature-interview-v1",
                    scene="multi-person-interview",
                )
                auto_plan_calls = [p for act, p in seen_overlay_calls if act == "auto_plan"]
                self.assertGreaterEqual(len(auto_plan_calls), 1)
                self.assertIn("multicam_plan", auto_plan_calls[0])
                self.assertEqual(auto_plan_calls[0]["multicam_plan"]["speaker_camera_map"], {"0": "cam_guest", "1": "cam_host"})

                # 确认锁版 Gate 2（锁定 Track B 视觉卡片）
                ov_init_doc = read_json(cut_dir / "polish" / "overlay_spec.json")
                self.assertGreaterEqual(len(ov_init_doc.get("events") or []), 1, "init_project 应产出真实 Track B 动效事件")
                sheet_p = Path(init_res["copy_sheet_path"])
                sheet_p.write_text(
                    sheet_p.read_text(encoding="utf-8").replace(COPY_STATUS_PENDING, COPY_STATUS_CONFIRMED),
                    encoding="utf-8",
                )
                apply_ov_res = apply_copy_sheet(init_res["polish_spec_path"], sheet_p, approval="锁版确认 Track B")
                self.assertTrue(apply_ov_res["gate2_snapshot"]["overlay_copy_sha256"])

                # 2) 正式渲染遇 Visual QC 拦截时，严禁静默降级 Track A，必须直接报错阻断（exit_code=3）
                with self.assertRaises(PolishError) as ctx_qc_block:
                    orch.render(
                        handoff_path,
                        aspect="9:16",
                        framing="center",
                        style="signature-interview-v1",
                        scene="multi-person-interview",
                        encoder="libx264",
                        skip_cover=True,
                        skip_review_board=True,
                        allow_unconfirmed_copy=False,
                        allow_unconfirmed_bgm=True,
                    )
                self.assertEqual(ctx_qc_block.exception.exit_code, 3)
                self.assertIn("Visual QC", str(ctx_qc_block.exception))

                # 验证 render 调用也显式透传了 multicam_plan
                ov_render_calls = [p for act, p in seen_overlay_calls if act == "render"]
                self.assertGreaterEqual(len(ov_render_calls), 1)
                self.assertEqual(ov_render_calls[0]["multicam_plan"]["speaker_camera_map"], {"0": "cam_guest", "1": "cam_host"})

                # 3) 显式传入 disable_track_b=True (--no-track-b) 时才允许跳过 Track B 成功渲染
                res_no_b = orch.render(
                    handoff_path,
                    aspect="9:16",
                    framing="center",
                    style="signature-interview-v1",
                    scene="multi-person-interview",
                    disable_track_b=True,
                    allow_unconfirmed_copy=True,
                    allow_unconfirmed_bgm=True,
                    dry_run=True,
                )
                self.assertTrue(res_no_b["ok"])
                self.assertFalse(res_no_b["manifest"]["pipeline_config"]["track_b_enabled"])

    # ------------------------------------------------------------------
    # 6. Round 2 Fix · A6：720px 画布改 position.x (100 -> 950) / size / box / rect / craft_style 必使窗口指纹失效并重触发 QC
    # ------------------------------------------------------------------
    def test_r2_a6_position_size_geometry_fingerprint_and_qc_retrigger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            polish_dir = root / "cuts" / "default" / "polish"
            mov_p = polish_dir / "work" / "overlays" / "win_01.mov"
            mov_p.parent.mkdir(parents=True, exist_ok=True)
            mov_p.write_bytes(b"alpha-win-720p")

            ov = _sample_s4_overlay_spec(width=720, height=1280)
            ov["events"][0]["position"] = {"x": 100, "y": 400, "anchor": "topLeft"}
            ov["events"][0]["size"] = {"width": 320, "height": 120}
            ov["events"][0]["box"] = {"x": 100, "y": 400, "w": 320, "h": 120}
            ov["events"][0]["rect"] = [100, 400, 320, 120]
            ov["events"][0]["craft_style"] = "editorial_hook"
            copy_sha = compute_overlay_copy_sha256(ov)
            win = {
                "window_id": "win_01",
                "start_ms": 100,
                "end_ms": 1800,
                "event_ids": ["ov_hook_01", "ov_lt_01", "ov_slam_01"],
                "output_rel_path": "work/overlays/win_01.mov",
                "output_file_sha256": file_sha256(mov_p),
            }
            base_fp = compute_overlay_window_fingerprint(
                win,
                ov,
                backend="hyperframes",
                style_id="signature-interview-v1",
                target_size=(720, 1280),
                fps=24.0,
                overlay_copy_sha256=copy_sha,
            )
            win["render_fingerprint"] = base_fp

            ok_base, _, _ = verify_overlay_render_windows_cache(
                ov,
                [win],
                polish_dir=polish_dir,
                project_dir=root / "cuts" / "default",
                backend="hyperframes",
                style_id="signature-interview-v1",
                target_size=(720, 1280),
                fps=24.0,
                overlay_copy_sha256=copy_sha,
            )
            self.assertTrue(ok_base)

            # Codex 反例：仅改 position.x: 100 -> 950（720px 画布越界），以及 size / box / rect / craft_style / style / title_lines_locked
            def _clone_ov() -> dict:
                import copy as _copy
                return _copy.deepcopy(ov)

            for mut_label, mutator in [
                ("position.x 100->950", lambda d: d["events"][0]["position"].__setitem__("x", 950)),
                ("size.width", lambda d: d["events"][0]["size"].__setitem__("width", 680)),
                ("box.w", lambda d: d["events"][0]["box"].__setitem__("w", 500)),
                ("rect", lambda d: d["events"][0].__setitem__("rect", [100, 400, 500, 120])),
                ("craft_style", lambda d: d["events"][0].__setitem__("craft_style", "neon_pop")),
                ("style.font_size", lambda d: d["events"][0]["style"].__setitem__("font_size", 96)),
                ("title_lines_locked", lambda d: d["events"][1]["payload"].__setitem__("title_lines_locked", True)),
            ]:
                mutated = _clone_ov()
                mutator(mutated)
                new_fp = compute_overlay_window_fingerprint(
                    win,
                    mutated,
                    backend="hyperframes",
                    style_id="signature-interview-v1",
                    target_size=(720, 1280),
                    fps=24.0,
                    overlay_copy_sha256=copy_sha,
                )
                self.assertNotEqual(new_fp, base_fp, f"修改 {mut_label} 必须改变 render_fingerprint")
                ok_mut, _, _ = verify_overlay_render_windows_cache(
                    mutated,
                    [win],
                    polish_dir=polish_dir,
                    project_dir=root / "cuts" / "default",
                    backend="hyperframes",
                    style_id="signature-interview-v1",
                    target_size=(720, 1280),
                    fps=24.0,
                    overlay_copy_sha256=copy_sha,
                )
                self.assertFalse(ok_mut, f"修改 {mut_label} 必须使旧 render_windows 缓存失效")

            # 端到端编排器验证：首次渲染成功并落盘 render_windows；
            # 改 position.x=950（宽 320 越界）后必须击穿缓存重调 overlay_bridge 并触发 Visual QC 硬拦截
            cut_dir = root / "cuts" / "e2e720"
            handoff_path, _ = _write_test_handoff(cut_dir, duration_ms=2000, width=720, height=1280)
            e2e_polish = cut_dir / "polish"
            e2e_polish.mkdir(parents=True, exist_ok=True)
            spec = _sample_polish_spec()
            ov_e2e = _sample_s4_overlay_spec(width=1080, height=1920)
            ov_e2e["events"][0]["position"] = {"x": 100, "y": 400, "anchor": "topLeft"}
            ov_e2e["events"][0]["size"] = {"width": 320, "height": 120}
            spec_p = atomic_write_json(e2e_polish / "polish_spec.json", spec)
            ov_p = atomic_write_json(e2e_polish / "overlay_spec.json", ov_e2e)
            sheet_p = e2e_polish / "画面文字编订.md"
            export_copy_sheet(spec, sheet_p, overlay_spec=ov_e2e)
            sheet_p.write_text(
                sheet_p.read_text(encoding="utf-8").replace(COPY_STATUS_PENDING, COPY_STATUS_CONFIRMED),
                encoding="utf-8",
            )
            apply_copy_sheet(spec_p, sheet_p, approval="A6 几何坐标锁版", overlay_spec_path=ov_p)

            orch = PolishOrchestrator(repo_root=REPO_ROOT)
            render_xs: list[int] = []
            orig_try_run = orch._try_run_plugin

            def _mock_geom_plugin(plugin_name: str, command_args, **kwargs):
                payload = kwargs.get("input_payload") or {}
                if plugin_name == "overlay_bridge" and payload.get("action") == "render":
                    ov_in = payload["params"]["overlay_spec"]
                    px = int((ov_in["events"][0].get("position") or {}).get("x", 0))
                    pw = int((ov_in["events"][0].get("size") or {}).get("width", 0))
                    render_xs.append(px)
                    if px + pw > 1080:
                        return PluginResult(
                            ok=False,
                            plugin_name="overlay_bridge",
                            exit_code=int(PluginExitCode.GATE_BLOCKED),
                            exit_category=PluginExitCode.GATE_BLOCKED,
                            duration_ms=10,
                            output_path=kwargs["output_path"],
                            error={"code": "SAFE_AREA_VIOLATION", "message": f"Visual QC: position.x={px} 越出安全画布"},
                        )
                    mov_out = Path(payload["params"]["out_dir"]) / "win_01.mov"
                    _make_alpha_mov(mov_out, color_hex="#22AAEE", width=1080, height=1920)
                    return PluginResult(
                        ok=True,
                        plugin_name="overlay_bridge",
                        exit_code=0,
                        exit_category=PluginExitCode.OK,
                        duration_ms=15,
                        output_path=kwargs["output_path"],
                        output_data={
                            "data": {
                                "backend_used": "hyperframes",
                                "render_windows": [
                                    {
                                        "window_id": "win_01",
                                        "start_ms": 100,
                                        "end_ms": 1800,
                                        "event_ids": ["ov_hook_01", "ov_lt_01", "ov_slam_01"],
                                        "path": str(mov_out),
                                    }
                                ],
                                "frosted_regions": [],
                                "suppress_ranges": [],
                                "overlay_spec": ov_in,
                            }
                        },
                    )
                return orig_try_run(plugin_name, command_args, **kwargs)

            with mock.patch.object(orch, "_try_run_plugin", side_effect=_mock_geom_plugin):
                res1 = orch.render(
                    handoff_path,
                    aspect="9:16",
                    framing="center",
                    style="signature-interview-v1",
                    tweaks={"overlay": {"opening_captions_enabled": True}},
                    encoder="libx264",
                    skip_cover=True,
                    skip_review_board=True,
                    disable_subtitle_polish=True,
                    allow_unconfirmed_copy=False,
                    allow_unconfirmed_bgm=True,
                )
                self.assertTrue(res1["ok"])
                self.assertEqual(render_xs, [100])

                # 仅把 overlay_spec.json 里 events[0].position.x 改为 950（保留旧 render_windows 缓存）
                persisted = read_json(ov_p)
                self.assertIn("render_windows", persisted)
                persisted["events"][0]["position"]["x"] = 950
                atomic_write_json(ov_p, persisted)

                with self.assertRaises(PolishError) as ctx_qc:
                    orch.render(
                        handoff_path,
                        aspect="9:16",
                        framing="center",
                        style="signature-interview-v1",
                        tweaks={"overlay": {"opening_captions_enabled": True}},
                        encoder="libx264",
                        skip_cover=True,
                        skip_review_board=True,
                        disable_subtitle_polish=True,
                        allow_unconfirmed_copy=False,
                        allow_unconfirmed_bgm=True,
                    )
                self.assertEqual(ctx_qc.exception.exit_code, 3)
                self.assertEqual(render_xs, [100, 950], "改 position.x 后必须重调插件并走 Visual QC，严禁复用旧缓存")

    # ------------------------------------------------------------------
    # 7. Round 2 Fix · A7：仅切换 lowerThird.title_lines_locked 必变 Gate 2 文案 SHA 与窗口指纹
    # ------------------------------------------------------------------
    def test_r2_a7_title_lines_locked_toggle_changes_copy_and_window_hash(self) -> None:
        ov_absent = _sample_s4_overlay_spec()
        lt_payload = ov_absent["events"][1]["payload"]
        lt_payload["title"] = "职务A"
        lt_payload["org"] = "机构A"
        lt_payload["title_lines"] = ["自定义B1", "自定义B2"]
        lt_payload.pop("title_lines_locked", None)
        lt_payload.pop("lock_title_lines", None)

        import copy as _copy

        ov_false = _copy.deepcopy(ov_absent)
        ov_false["events"][1]["payload"]["title_lines_locked"] = False

        ov_true = _copy.deepcopy(ov_absent)
        ov_true["events"][1]["payload"]["title_lines_locked"] = True

        ov_alias_true = _copy.deepcopy(ov_absent)
        ov_alias_true["events"][1]["payload"]["lock_title_lines"] = True

        sha_absent = compute_overlay_copy_sha256(ov_absent)
        sha_false = compute_overlay_copy_sha256(ov_false)
        sha_true = compute_overlay_copy_sha256(ov_true)
        sha_alias_true = compute_overlay_copy_sha256(ov_alias_true)

        self.assertEqual(sha_absent, sha_false, "缺省与 False 同属未锁定态，规范化后应一致")
        self.assertEqual(sha_true, sha_alias_true, "title_lines_locked=True 与 lock_title_lines=True 规范化后应一致")
        self.assertNotEqual(sha_false, sha_true, "Codex 反例：仅切换 title_lines_locked 必须改变 compute_overlay_copy_sha256")

        win = {"window_id": "win_01", "start_ms": 0, "end_ms": 1900, "event_ids": ["ov_lt_01"]}
        fp_false = compute_overlay_window_fingerprint(
            win, ov_false, backend="hyperframes", style_id="signature-interview-v1",
            target_size=(720, 1280), fps=24.0, overlay_copy_sha256=None,
        )
        fp_true = compute_overlay_window_fingerprint(
            win, ov_true, backend="hyperframes", style_id="signature-interview-v1",
            target_size=(720, 1280), fps=24.0, overlay_copy_sha256=None,
        )
        self.assertNotEqual(fp_false, fp_true, "即使不传 overlay_copy_sha256，切换 title_lines_locked 也必变窗口指纹")

        # 端到端 Gate 2 锁版篡改校验：锁版后仅在 overlay_spec.locked.json 切换 title_lines_locked -> 必被拦截
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec = _sample_polish_spec()
            spec_p = atomic_write_json(root / "polish_spec.json", spec)
            ov_p = atomic_write_json(root / "overlay_spec.json", ov_false)
            sheet_p = root / "画面文字编订.md"
            export_copy_sheet(spec, sheet_p, overlay_spec=ov_false)
            sheet_p.write_text(
                sheet_p.read_text(encoding="utf-8").replace(COPY_STATUS_PENDING, COPY_STATUS_CONFIRMED),
                encoding="utf-8",
            )
            apply_res = apply_copy_sheet(spec_p, sheet_p, approval="A7 锁版测试", overlay_spec_path=ov_p)
            self.assertTrue(apply_res["ok"])
            locked_ov_p = root / "overlay_spec.locked.json"
            tampered_ov = read_json(locked_ov_p)
            tampered_ov["events"][1]["payload"]["title_lines_locked"] = True
            atomic_write_json(locked_ov_p, tampered_ov)
            chk = verify_copy_confirmation(apply_res["compiled_path"], sheet_p)
            self.assertFalse(chk["ok"])
            self.assertEqual(chk["status"], "stale")

    # ------------------------------------------------------------------
    # 8. Round 2 Fix · A8：优先按 x_multicam 计划 SHA 精确匹配 + 收紧无 SHA 时长容差（<=1000ms 且 <=1.5%）
    # ------------------------------------------------------------------
    def test_r2_a8_multicam_plan_sha_priority_and_tight_duration_tolerance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj_dir = root / "cuts" / "multicam"
            polish_dir = proj_dir / "polish"
            proj_dir.mkdir(parents=True)
            polish_dir.mkdir(parents=True)

            old_100s = {
                "schema_version": "talkcut.multicam_plan/v1",
                "project_id": "mc_a8",
                "cut_name": "multicam",
                "sync_manifest_sha256": "sync_001",
                "edit_sha256": "edit_old_100s",
                "plan_revision": 1,
                "output_duration_ms": 100000,
                "speaker_camera_map": {"0": "cam_old"},
                "shots": [{"shot_id": "s1", "output_start_ms": 0, "output_end_ms": 100000, "camera_id": "cam_old"}],
            }
            old_100s["plan_sha256"] = compute_plan_sha256(old_100s)
            old_100s["plan_fingerprint"] = old_100s["plan_sha256"]
            atomic_write_json(proj_dir / "multicam_plan.json", old_100s)

            new_96s = {
                "schema_version": "talkcut.multicam_plan/v1",
                "project_id": "mc_a8",
                "cut_name": "multicam",
                "sync_manifest_sha256": "sync_001",
                "edit_sha256": "edit_new_96s",
                "plan_revision": 2,
                "output_duration_ms": 96000,
                "speaker_camera_map": {"0": "cam_new"},
                "shots": [{"shot_id": "s1", "output_start_ms": 0, "output_end_ms": 96000, "camera_id": "cam_new"}],
            }
            new_96s["plan_sha256"] = compute_plan_sha256(new_96s)
            new_96s["plan_fingerprint"] = new_96s["plan_sha256"]
            new_plan_path = atomic_write_json(root / "latest" / "multicam_plan_96s.json", new_96s)

            # 1) Codex 反例：96s 成片，handoff 同目录留着 100s 旧计划，但 x_multicam 记录了新计划 SHA -> 必须拒绝 100s 旧计划并命中 SHA 匹配的 96s 计划
            handoff_with_sha = {
                "x_multicam": {
                    "multicam_plan_sha256": new_96s["plan_sha256"],
                    "multicam_plan_path": str(new_plan_path),
                }
            }
            picked, picked_path, warn = discover_effective_multicam_plan(
                proj_dir, polish_dir, handoff=handoff_with_sha, expected_duration_ms=96000
            )
            self.assertIsNone(warn)
            self.assertEqual(picked_path, new_plan_path)
            self.assertEqual(picked["speaker_camera_map"]["0"], "cam_new")

            # 2) 同目录放一份时长同为 96000ms（0ms 偏差）但内容/SHA 不同的计划，且无匹配候选 -> 必须全部拒绝
            same_dur_wrong_sha = {
                "schema_version": "talkcut.multicam_plan/v1",
                "project_id": "mc_a8",
                "cut_name": "multicam",
                "sync_manifest_sha256": "sync_001",
                "edit_sha256": "edit_wrong_96s",
                "plan_revision": 9,
                "output_duration_ms": 96000,
                "speaker_camera_map": {"0": "cam_wrong"},
                "shots": [{"shot_id": "s1", "output_start_ms": 0, "output_end_ms": 96000, "camera_id": "cam_wrong"}],
            }
            same_dur_wrong_sha["plan_sha256"] = compute_plan_sha256(same_dur_wrong_sha)
            atomic_write_json(proj_dir / "multicam_plan.json", same_dur_wrong_sha)
            picked_none, path_none, warn_sha = discover_effective_multicam_plan(
                proj_dir,
                polish_dir,
                handoff={"x_multicam": {"plan_fingerprint": new_96s["plan_fingerprint"]}},
                expected_duration_ms=96000,
            )
            self.assertIsNone(picked_none)
            self.assertIsNone(path_none)
            self.assertIn("不匹配", str(warn_sha))

            # 3) 篡改完整导播计划 shots 但保留旧 plan_sha256 -> 必须因实算核心 SHA 不符被拒绝
            tampered_plan = dict(new_96s)
            tampered_plan["shots"] = [
                {"shot_id": "s1", "output_start_ms": 0, "output_end_ms": 96000, "camera_id": "cam_tampered"}
            ]
            atomic_write_json(proj_dir / "multicam_plan.json", tampered_plan)
            picked_tampered, _, _ = discover_effective_multicam_plan(
                proj_dir,
                polish_dir,
                handoff={"x_multicam": {"multicam_plan_sha256": new_96s["plan_sha256"]}},
                expected_duration_ms=96000,
            )
            self.assertIsNone(picked_tampered)

            # 4) renderer 写的 canonical_sha256(plan, strip_volatile=True) 也能精确命中
            atomic_write_json(proj_dir / "multicam_plan.json", new_96s)
            canon_sha = canonical_sha256(new_96s, strip_volatile=True)
            picked_canon, _, warn_canon = discover_effective_multicam_plan(
                proj_dir,
                polish_dir,
                handoff={"x_multicam": {"multicam_plan_sha256": canon_sha}},
                expected_duration_ms=96000,
            )
            self.assertIsNone(warn_canon)
            self.assertIsNotNone(picked_canon)

            # 5) 无计划 SHA 时收紧时钟容差（<=1000ms 且 <=1.5%）：96s 绝不接受 100s 旧计划，60s 绝不接受 61s
            atomic_write_json(proj_dir / "multicam_plan.json", old_100s)
            picked_96_no_sha, _, warn_96 = discover_effective_multicam_plan(
                proj_dir, polish_dir, handoff={"x_multicam": {}}, expected_duration_ms=96000
            )
            self.assertIsNone(picked_96_no_sha, "无 SHA 时 96s 严禁接纳 100s 旧时钟计划")
            self.assertIn("偏差超出阈值", str(warn_96))

            plan_61s = {
                "schema_version": "talkcut.multicam_plan/v1",
                "output_duration_ms": 61000,
                "shots": [{"shot_id": "s1", "output_start_ms": 0, "output_end_ms": 61000, "camera_id": "A"}],
            }
            atomic_write_json(proj_dir / "multicam_plan.json", plan_61s)
            picked_60, _, _ = discover_effective_multicam_plan(
                proj_dir, polish_dir, handoff={}, expected_duration_ms=60000
            )
            self.assertIsNone(picked_60, "60s 时 1.5% 容差为 900ms，1000ms 偏差应拒绝")

            plan_965 = {
                "schema_version": "talkcut.multicam_plan/v1",
                "output_duration_ms": 96500,
                "shots": [{"shot_id": "s1", "output_start_ms": 0, "output_end_ms": 96500, "camera_id": "A"}],
            }
            atomic_write_json(proj_dir / "multicam_plan.json", plan_965)
            picked_965, _, warn_965 = discover_effective_multicam_plan(
                proj_dir, polish_dir, handoff={}, expected_duration_ms=96000
            )
            self.assertIsNone(warn_965)
            self.assertIsNotNone(picked_965)

    # ------------------------------------------------------------------
    # 9. Round 2 Fix · Gate 3 替换顺序：替换 final.mp4 前先使旧清单失效，中途崩溃绝不留「视频 B + 旧清单 A」
    # ------------------------------------------------------------------
    def test_r2_gate3_orchestrator_invalidates_manifest_before_replacing_final_video(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cut_dir = root / "cuts" / "default"
            handoff_path, _ = _write_test_handoff(cut_dir, duration_ms=2000)
            polish_dir = cut_dir / "polish"
            polish_dir.mkdir(parents=True, exist_ok=True)
            spec = _sample_polish_spec()
            spec_p = atomic_write_json(polish_dir / "polish_spec.json", spec)
            sheet_p = polish_dir / "画面文字编订.md"
            export_copy_sheet(spec, sheet_p)
            sheet_p.write_text(
                sheet_p.read_text(encoding="utf-8").replace(COPY_STATUS_PENDING, COPY_STATUS_CONFIRMED),
                encoding="utf-8",
            )
            apply_copy_sheet(spec_p, sheet_p, approval="成片 A 锁版")

            orch = PolishOrchestrator(repo_root=REPO_ROOT)
            res_a = orch.render(
                handoff_path,
                aspect="9:16",
                framing="center",
                encoder="libx264",
                skip_cover=True,
                skip_review_board=False,
                disable_track_b=True,
                disable_subtitle_polish=True,
                allow_unconfirmed_copy=False,
                allow_unconfirmed_bgm=True,
            )
            manifest_p = Path(res_a["manifest_path"])
            final_mp4 = polish_dir / "final.mp4"
            sha_a = res_a["manifest"]["outputs"]["final_video"]["sha256"]
            self.assertEqual(sha_a, file_sha256(final_mp4))

            # 审批通过成片 A
            dec_a = atomic_write_json(
                polish_dir / "review_decisions_a.json",
                {
                    "schema_version": SCHEMA_REVIEW_DECISIONS,
                    "manifest_sha256": "batch_a",
                    "reviewer": "qa",
                    "decisions": [
                        {
                            "clip_id": "default",
                            "project_id": "roi2_demo",
                            "cut_name": "default",
                            "final_video_sha256": sha_a,
                            "human_review": "approved",
                        }
                    ],
                },
            )
            import_review_decisions(dec_a, manifest_p)
            self.assertEqual(read_json(manifest_p)["qc"]["human_review"]["status"], "approved")

            # 二次渲染 B（改标题触发重编码），在 os.replace 瞬间抓取 polish_manifest.json 状态，并在 Stage 9 注入崩溃
            export_copy_sheet(spec, sheet_p)
            md_b = sheet_p.read_text(encoding="utf-8").replace(COPY_STATUS_PENDING, COPY_STATUS_CONFIRMED)
            md_b = md_b.replace("AI 时代判断", "AI 时代判断版本B")
            sheet_p.write_text(md_b, encoding="utf-8")
            apply_copy_sheet(spec_p, sheet_p, approval="成片 B 锁版")

            manifest_at_replace: list[dict] = []
            real_replace = os.replace

            def _spy_replace(src, dst):
                if Path(dst).resolve() == final_mp4.resolve():
                    manifest_at_replace.append(read_json(manifest_p))
                return real_replace(src, dst)

            with (
                mock.patch("cutpoint_lab.polish.orchestrator.os.replace", side_effect=_spy_replace),
                mock.patch(
                    "cutpoint_lab.polish.orchestrator.build_review_dashboard",
                    side_effect=RuntimeError("simulated crash before final manifest write"),
                ),
            ):
                with self.assertRaises(RuntimeError):
                    orch.render(
                        handoff_path,
                        aspect="9:16",
                        framing="center",
                        encoder="libx264",
                        skip_cover=True,
                        skip_review_board=False,
                        disable_track_b=True,
                        disable_subtitle_polish=True,
                        allow_unconfirmed_copy=False,
                        allow_unconfirmed_bgm=True,
                    )

            # 1) 替换磁盘 final.mp4 前一刻，旧清单必须已被置为 pending 且清空旧绑定 SHA
            self.assertEqual(len(manifest_at_replace), 1)
            pre_m = manifest_at_replace[0]
            self.assertEqual(pre_m["qc"]["human_review"]["status"], "pending")
            self.assertIsNone(pre_m["qc"]["human_review"].get("final_video_sha256"))
            self.assertEqual(pre_m["outputs"]["final_video"]["sha256"], "")

            # 2) 中途崩溃后，磁盘已是新视频 B，清单同步指向 B 且 human_review=pending，旧审批 A 绝不可回写通过
            sha_b = file_sha256(final_mp4)
            self.assertNotEqual(sha_b, sha_a)
            post_m = read_json(manifest_p)
            self.assertEqual(post_m["outputs"]["final_video"]["sha256"], sha_b)
            self.assertEqual(post_m["qc"]["human_review"]["status"], "pending")
            self.assertIsNone(post_m["qc"]["human_review"].get("final_video_sha256"))

            with self.assertRaises(ValueError):
                import_review_decisions(dec_a, manifest_p)

            summary = summarize_cut_gates(root, cut="default")
            self.assertNotEqual(summary["gates"]["gate3"]["status"], "approved")


if __name__ == "__main__":
    unittest.main()
