from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from cutpoint_lab.brand_profile import default_brand_profile
from cutpoint_lab import cli as cli_module
from cutpoint_lab.contracts import (
    SCHEMA_HANDOFF,
    SCHEMA_MULTICAM_PLAN,
    SCHEMA_MULTICAM_SYNC,
    SCHEMA_POLISH_MANIFEST,
    atomic_write_json,
    file_sha256,
    read_json,
    validate_contract,
)
from cutpoint_lab.polish.copy_sheet import COPY_STATUS_CONFIRMED, COPY_STATUS_PENDING, apply_copy_sheet, parse_copy_sheet
from cutpoint_lab.polish.light_director import build_center_camera_plan
from cutpoint_lab.polish.orchestrator import (
    PolishOrchestrator,
    _build_title_enable_expr,
    build_single_pass_filtergraph,
    run_machine_qc,
)
from cutpoint_lab.studio.server import StudioApplication, bind_server
from cutpoint_lab.studio.workspace import Workspace


REPO_ROOT = Path(__file__).resolve().parents[1]
STATIC_DIR = REPO_ROOT / "src" / "cutpoint_lab" / "studio" / "static"


def _ffmpeg_bin() -> str:
    return shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"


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


def _make_interview_video(
    path: Path,
    *,
    duration_s: float = 9.0,
    width: int = 720,
    height: int = 1280,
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
        f"sine=frequency=320:sample_rate=48000:duration={duration_s}",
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


def _write_sprint2_handoff(
    cut_dir: Path,
    *,
    project_id: str = "demo_sprint2",
    cut_name: str = "default",
    duration_ms: int = 9000,
    width: int = 720,
    height: int = 1280,
) -> tuple[Path, Path]:
    exports_dir = cut_dir / "exports"
    exports_dir.mkdir(parents=True, exist_ok=True)
    edited_video = exports_dir / "edited.mp4"
    _make_interview_video(
        edited_video,
        duration_s=duration_ms / 1000.0,
        width=width,
        height=height,
    )
    edited_srt = exports_dir / "edited.srt"
    edited_srt.write_text(
        "\n".join(
            [
                "1",
                "00:00:00,100 --> 00:00:02,200",
                "其实 AI 时代真正的分水岭在于组织认知的升级。",
                "",
                "2",
                "00:00:02,400 --> 00:00:04,900",
                "我，我觉得这个这个现象背后其实是算力成本暴跌90%。",
                "",
                "3",
                "00:00:05,050 --> 00:00:05,360",
                "嗯。",
                "",
                "4",
                "00:00:05,500 --> 00:00:08,600",
                "所以我们把整个交付流程压缩到了三分之一，效率翻倍。",
                "",
            ]
        ),
        encoding="utf-8",
    )

    vid_sha = file_sha256(edited_video)
    handoff = {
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
        "audio": {"sample_rate": 48000, "channels": 2, "measured_lufs": -16.1},
        "pacing": {"speed": 1.0},
        "theme": {"title": "算力成本重构组织效率", "subtitle": "AI 访谈旗舰样片"},
        "speakers": [
            {
                "speaker_id": "spk_0",
                "label": "嘉宾刘教授",
                "role": "guest",
                "total_ms": 5800,
                "ratio": 0.68,
                "turns": [{"start_ms": 2400, "end_ms": 4900}, {"start_ms": 5500, "end_ms": 8600}],
            },
            {
                "speaker_id": "spk_1",
                "label": "主持人 Joan",
                "role": "host",
                "total_ms": 2600,
                "ratio": 0.32,
                "turns": [{"start_ms": 100, "end_ms": 2200}, {"start_ms": 5050, "end_ms": 5360}],
            },
        ],
        "chapters": [
            {"chapter_id": "ch_01", "index": 1, "short_title": "开场引子", "start_ms": 0, "end_ms": 2300},
            {"chapter_id": "ch_02", "index": 2, "short_title": "算力成本重构", "start_ms": 2300, "end_ms": 5400},
            {"chapter_id": "ch_03", "index": 3, "short_title": "组织效率跃迁", "start_ms": 5400, "end_ms": duration_ms},
        ],
        "quotes": [],
        "source_spans": [
            {"span_index": 0, "source_start_ms": 0, "source_end_ms": duration_ms, "out_start_ms": 0, "out_end_ms": duration_ms, "speed": 1.0}
        ],
        "cuts_ms": [2300, 5400],
        "cuts": [
            {"cut_index": 0, "timeline_ms": 2300, "kind": "chapter"},
            {"cut_index": 1, "timeline_ms": 5400, "kind": "chapter"},
        ],
        "segments": [
            {
                "id": "seg_0001",
                "speaker_id": "spk_1",
                "start_ms": 100,
                "end_ms": 2200,
                "text": "其实 AI 时代真正的分水岭在于组织认知的升级。",
                "words": [
                    {"text": "其实", "start_ms": 100, "end_ms": 380},
                    {"text": "AI", "start_ms": 400, "end_ms": 620},
                    {"text": "时代真正的分水岭在于组织认知的升级。", "start_ms": 640, "end_ms": 2200},
                ],
            },
            {
                "id": "seg_0002",
                "speaker_id": "spk_0",
                "start_ms": 2400,
                "end_ms": 4900,
                "text": "我，我觉得这个这个现象背后其实是算力成本暴跌90%。",
                "words": [
                    {"text": "我，", "start_ms": 2400, "end_ms": 2580},
                    {"text": "我觉得", "start_ms": 2600, "end_ms": 2950},
                    {"text": "这个", "start_ms": 2980, "end_ms": 3180},
                    {"text": "这个", "start_ms": 3200, "end_ms": 3420},
                    {"text": "现象背后其实是算力成本暴跌90%。", "start_ms": 3440, "end_ms": 4900},
                ],
            },
            {
                "id": "seg_0003",
                "speaker_id": "spk_1",
                "start_ms": 5050,
                "end_ms": 5360,
                "text": "嗯。",
                "words": [{"text": "嗯。", "start_ms": 5050, "end_ms": 5360}],
            },
            {
                "id": "seg_0004",
                "speaker_id": "spk_0",
                "start_ms": 5500,
                "end_ms": 8600,
                "text": "所以我们把整个交付流程压缩到了三分之一，效率翻倍。",
                "words": [
                    {"text": "所以我们把整个交付流程压缩到了三分之一，", "start_ms": 5500, "end_ms": 7400},
                    {"text": "效率翻倍。", "start_ms": 7450, "end_ms": 8600},
                ],
            },
        ],
        "qc": {
            "machine_qc": {"status": "pass"},
            "semantic_review": {"status": "pass", "issues_found": 0},
            "copy_confirmation": {"status": "pending"},
            "human_review": {"status": "pending"},
        },
    }
    handoff_path = cut_dir / "handoff.json"
    atomic_write_json(handoff_path, handoff)
    return handoff_path, edited_video


def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"} if data is not None else {}
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def _http_error(
    url: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            body = {"raw": raw}
        return exc.code, body


class Sprint2IntegrationTests(unittest.TestCase):
    def test_01_subtitle_polish_init_copy_sheet_zero_mutation_and_cli_flags(self) -> None:
        # 1. 验证 CLI 已透传 --no-subtitle-polish / --no-track-b
        parser = cli_module._build_parser()
        args_init = parser.parse_args(["polish", "init", "demo", "--no-subtitle-polish"])
        self.assertIs(args_init.subtitle_polish, False)
        args_sheet = parser.parse_args(["polish", "copy-sheet", "demo", "--no-subtitle-polish"])
        self.assertIs(args_sheet.subtitle_polish, False)
        args_render = parser.parse_args(["polish", "render", "demo", "--no-subtitle-polish", "--no-track-b"])
        self.assertIs(args_render.subtitle_polish, False)
        self.assertIs(args_render.track_b, False)

        # 2. 验证 signature-interview-v1 初始化自动生成精校字幕、diff JSON、附入编订表且绝不改原片/handoff
        with tempfile.TemporaryDirectory() as tmp:
            cut_dir = Path(tmp) / "cuts" / "default"
            handoff_path, edited_video = _write_sprint2_handoff(cut_dir)
            handoff_sha_before = file_sha256(handoff_path)
            video_sha_before = file_sha256(edited_video)

            orch = PolishOrchestrator(repo_root=REPO_ROOT)
            init_res = orch.init_project(
                handoff_path,
                aspect="9:16",
                framing="center",
                style="signature-interview-v1",
                scene="multi-person-interview",
            )

            polished_srt = cut_dir / "polish" / "subtitle_polished.srt"
            diff_json_path = cut_dir / "polish" / "subtitle_polish_diff.json"
            sheet_path = Path(init_res["copy_sheet_path"])
            spec_path = Path(init_res["polish_spec_path"])

            self.assertTrue(polished_srt.is_file(), "缺少 polish/subtitle_polished.srt")
            self.assertTrue(diff_json_path.is_file(), "缺少 polish/subtitle_polish_diff.json")
            self.assertEqual(file_sha256(handoff_path), handoff_sha_before, "handoff.json 绝不可被精校层修改")
            self.assertEqual(file_sha256(edited_video), video_sha_before, "edited.mp4 绝不可被精校层修改")

            diff_doc = read_json(diff_json_path)
            stats = diff_doc["stats"]
            self.assertGreaterEqual(int(stats["stutter_fixed"]), 1, "应检测到并清理口吃重复")
            self.assertGreaterEqual(int(stats["backchannel_hidden"]), 1, "应隐去 310ms 闪屏捧哏『嗯。』")

            srt_text = polished_srt.read_text(encoding="utf-8")
            self.assertNotIn("这个这个", srt_text)
            self.assertNotIn("\n嗯。\n", srt_text)

            sheet_text = sheet_path.read_text(encoding="utf-8")
            self.assertIn("展示字幕自动精校对比", sheet_text)
            self.assertIn("subtitle-polish-diff:start", sheet_text)

            # 编订表解析与确认不能被 diff 表格污染 clips
            parsed = parse_copy_sheet(sheet_text)
            self.assertEqual(list(parsed["clips"].keys()), ["default"])
            confirmed_text = sheet_text.replace(COPY_STATUS_PENDING, COPY_STATUS_CONFIRMED, 1)
            sheet_path.write_text(confirmed_text, encoding="utf-8")
            apply_res = apply_copy_sheet(
                spec_path,
                sheet_path,
                approval="Sprint 2 集成测试锁版",
            )
            self.assertEqual(apply_res["copy_confirmation"], "confirmed")

            # 3. 验证 disable_subtitle_polish=True 时跳过字幕精校产物
            cut_dir_off = Path(tmp) / "cuts" / "no_polish"
            handoff_off, _ = _write_sprint2_handoff(cut_dir_off, cut_name="no_polish")
            init_off = orch.init_project(
                handoff_off,
                aspect="9:16",
                framing="center",
                style="signature-interview-v1",
                disable_subtitle_polish=True,
            )
            self.assertIsNone(init_off.get("subtitle_polished_srt_path"))
            self.assertFalse((cut_dir_off / "polish" / "subtitle_polished.srt").exists())
            self.assertFalse((cut_dir_off / "polish" / "subtitle_polish_diff.json").exists())

    def test_02_signature_interview_v1_real_ffmpeg_e2e_frosted_track_b_sfx_tail_and_covers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cut_dir = Path(tmp) / "cuts" / "default"
            handoff_path, edited_video = _write_sprint2_handoff(
                cut_dir,
                project_id="sig_interview_e2e",
                duration_ms=9000,
                width=720,
                height=1280,
            )
            handoff_sha_before = file_sha256(handoff_path)
            video_sha_before = file_sha256(edited_video)

            orch = PolishOrchestrator(repo_root=REPO_ROOT)
            init_res = orch.init_project(
                handoff_path,
                aspect="9:16",
                framing="center",
                style="signature-interview-v1",
                scene="multi-person-interview",
            )
            sheet_path = Path(init_res["copy_sheet_path"])
            spec_path = Path(init_res["polish_spec_path"])
            sheet_text = sheet_path.read_text(encoding="utf-8").replace(
                COPY_STATUS_PENDING,
                COPY_STATUS_CONFIRMED,
                1,
            )
            sheet_path.write_text(sheet_text, encoding="utf-8")
            apply_copy_sheet(
                spec_path,
                sheet_path,
                approval="Sprint 2 端到端测试锁版",
            )

            render_res = orch.render(
                handoff_path,
                aspect="9:16",
                framing="center",
                style="signature-interview-v1",
                scene="multi-person-interview",
                encoder="libx264",
                skip_cover=False,
                allow_unconfirmed_copy=False,
                allow_unconfirmed_bgm=True,
            )

            polish_dir = cut_dir / "polish"
            manifest = render_res["manifest"]
            final_video = polish_dir / manifest["outputs"]["final_video"]["rel_path"]
            self.assertTrue(final_video.is_file(), "final.mp4 未生成")
            self.assertEqual(validate_contract(manifest, SCHEMA_POLISH_MANIFEST), [])
            self.assertEqual(file_sha256(handoff_path), handoff_sha_before)
            self.assertEqual(file_sha256(edited_video), video_sha_before)

            # 1. Track B 自动规划 + 渲染 + 毛玻璃区域
            pcfg = manifest["pipeline_config"]
            overlay_spec_path = polish_dir / "overlay_spec.json"
            self.assertTrue(overlay_spec_path.is_file(), "auto_overlay_enabled 应自动产出 polish/overlay_spec.json")
            self.assertTrue(pcfg.get("track_b_enabled"), "polish_manifest 应记录 track_b_enabled=True")
            self.assertIn(pcfg.get("overlay_backend"), {"rk", "hyperframes"})
            self.assertGreaterEqual(int(pcfg.get("frosted_region_count", 0)), 1, "应包含毛玻璃局部区域")
            self.assertTrue(pcfg.get("subtitle_polish_enabled"))
            self.assertIsInstance(pcfg.get("subtitle_polish_stats"), dict)
            self.assertEqual(
                (manifest.get("outputs") or {}).get("subtitles", {}).get("polished_srt_rel_path"),
                "subtitle_polished.srt",
            )

            # 2. 单遍 FFmpeg filter_complex 校验（真毛玻璃在 Track B .mov 之前 + 片尾 tpad/fade + apad/atrim/afade）
            fg_text = Path(render_res["filter_complex_path"]).read_text(encoding="utf-8")
            self.assertIn("gblur=sigma=", fg_text)
            self.assertIn("drawbox=", fg_text)
            self.assertIn("format=yuva420p", fg_text)
            self.assertIn("tpad=stop_mode=clone:stop_duration=1.000", fg_text)
            self.assertIn("fade=t=out:", fg_text)
            self.assertIn("apad=pad_dur=1.000", fg_text)
            self.assertIn("atrim=0:", fg_text)
            self.assertIn("afade=t=out:", fg_text)
            frost_pos = fg_text.find("gblur=sigma=")
            track_b_pos = fg_text.find("[v_ov0]")
            self.assertGreater(frost_pos, -1)
            self.assertGreater(track_b_pos, frost_pos, "Track B 透明前景叠加必须位于真毛玻璃衬底之后")

            # 3. SFX 与 overlay_spec / sfx_event_map 自然联动（不再静音空计划）
            sfx_plan_path = polish_dir / "sfx_plan.json"
            self.assertTrue(sfx_plan_path.is_file())
            sfx_plan = read_json(sfx_plan_path)
            sfx_events = sfx_plan.get("events") or []
            self.assertGreaterEqual(len(sfx_events), 1, "sfx_engine 应基于 overlay_spec + sfx_event_map 自动生成音效")
            sfx_categories = {str(ev.get("category") or "") for ev in sfx_events}
            self.assertTrue(
                bool(sfx_categories & {"whoosh_soft", "pop_soft", "stamp_thud", "chapter_chime"}),
                f"SFX 事件未命中映射池: {sfx_categories}",
            )

            # 4. 成片时长验证（片尾 +1.0s 气口与淡出生效，杜绝 -9ms 突然切断）
            probed_dur = _ffprobe_duration_s(final_video)
            self.assertGreaterEqual(probed_dur, 9.75, f"片尾自然气口未生效，实际时长仅 {probed_dur:.3f}s")
            qc = run_machine_qc(final_video)
            self.assertTrue(qc["decode_ok"], f"成片机器 QC 解码未通过: {qc}")
            self.assertTrue(qc["true_peak_ok"], f"成片机器 QC 真峰值超限: {qc}")
            self.assertIn(qc["status"], {"pass", "warn"}, f"成片机器 QC 失败: {qc}")

            # 5. cover_engine 智能画幅分流验证：9:16 竖屏默认仅出竖版封面（3:4 + 9:16 首帧母版），绝不浪费时间出横版封面
            covers = (manifest.get("outputs") or {}).get("covers") or []
            self.assertEqual(len(covers), 2, f"9:16 竖屏开首帧默认应仅产出 2 张竖版封面，实际: {covers}")
            cover_aspects = {str(c.get("aspect")) for c in covers}
            self.assertEqual(cover_aspects, {"3:4", "9:16"})
            self.assertTrue((manifest.get("outputs") or {}).get("final_video", {}).get("cover_first_frame_embedded"))
            self.assertTrue((manifest.get("qc") or {}).get("delivery_checklist", {}).get("cover_first_frame_ok"))
            for cov in covers:
                img_file = polish_dir / cov["image_rel_path"]
                self.assertTrue(img_file.is_file(), f"封面文件缺失: {img_file}")
                self.assertGreater(img_file.stat().st_size, 1024)

    def test_03_static_title_plate_exit_enable_between_and_zero_tail_regression(self) -> None:
        self.assertEqual(_build_title_enable_expr(0, 5500), "between(t,0.000,5.500)")
        self.assertEqual(_build_title_enable_expr(2500, 8000), "between(t,2.500,8.000)")
        self.assertEqual(_build_title_enable_expr(2500, None), "gte(t,2.500)")
        self.assertIsNone(_build_title_enable_expr(0, None))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            video = root / "edited.mp4"
            video.write_bytes(b"v")
            backdrop = root / "overlay.png"
            backdrop.write_bytes(b"png")
            cam = build_center_camera_plan((1920, 1080), 10000, target_aspect="9:16")
            brand = default_brand_profile("test")

            fg = build_single_pass_filtergraph(
                video_path=video,
                duration_ms=10000,
                camera_plan=cam,
                brand_profile=brand,
                backdrop_png=backdrop,
                title_enable_from_ms=2500,
                title_disable_from_ms=8000,
                tail_pad_s=0.0,
                tail_fade_out_s=0.0,
            )
            self.assertIn("overlay=0:0:format=auto:eof_action=repeat:enable='between(t,2.500,8.000)'", fg["filter_complex_text"])
            self.assertNotIn("tpad=", fg["filter_complex_text"])
            self.assertNotIn("afade=", fg["filter_complex_text"])
            self.assertFalse(fg["audio_tail_filtered"])

    def test_04_studio_multicam_no_state_json_style_packs_and_subtitle_polish_diff_api(self) -> None:
        class _NoopAsr:
            def transcribe(self, *_args: Any, **_kwargs: Any) -> Any:
                raise AssertionError("not used")

        with tempfile.TemporaryDirectory() as tmp:
            ws_root = Path(tmp) / "workspace"
            project_id = "mc-interview-no-state"
            proj_dir = ws_root / project_id
            cut_dir = proj_dir / "cuts" / "multicam"
            handoff_path, _ = _write_sprint2_handoff(
                cut_dir,
                project_id=project_id,
                cut_name="multicam",
                duration_ms=9000,
            )
            # 构造物理多机位产物，刻意不创建 state.json / transcript.json
            atomic_write_json(
                proj_dir / "multicam_sync.json",
                {
                    "schema_version": SCHEMA_MULTICAM_SYNC,
                    "project_id": project_id,
                    "topology": "two_cam",
                    "angles": [],
                },
            )
            atomic_write_json(
                cut_dir / "multicam_plan.json",
                {
                    "schema_version": SCHEMA_MULTICAM_PLAN,
                    "project_id": project_id,
                    "cut_name": "multicam",
                    "picture_locked": True,
                    "shots": [],
                },
            )
            self.assertFalse((proj_dir / "state.json").exists())
            self.assertFalse((proj_dir / "transcript.json").exists())

            app = StudioApplication(Workspace(ws_root), asr_runner=_NoopAsr(), auto_ai=False)
            server, port = bind_server(app, host="127.0.0.1", port=0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{port}"
            try:
                # 1. 多机位无 state.json 项目可正常列出、读取详情、cuts、editor、style-state
                st, proj_list = _http_json(f"{base}/api/projects")
                self.assertEqual(st, 200)
                ids = [p["id"] for p in proj_list["projects"]]
                self.assertIn(project_id, ids)

                st, proj_detail = _http_json(f"{base}/api/projects/{project_id}")
                self.assertEqual(st, 200)
                self.assertEqual(proj_detail["stage"], "ready")
                self.assertTrue(proj_detail["transcript_ready"])
                self.assertEqual(proj_detail["default_cut"], "multicam")
                self.assertTrue(proj_detail["is_multicam"])

                st, cuts_resp = _http_json(f"{base}/api/projects/{project_id}/cuts")
                self.assertEqual(st, 200)
                self.assertIn("multicam", [c["name"] for c in cuts_resp["cuts"]])

                st, editor_resp = _http_json(f"{base}/api/projects/{project_id}/editor?cut=multicam")
                self.assertEqual(st, 200)
                self.assertEqual(len(editor_resp["rows"]), 4)

                st, style_state = _http_json(f"{base}/api/projects/{project_id}/polish/style-state?cut=multicam")
                self.assertEqual(st, 200)
                self.assertEqual(style_state["scene"], "multi-person-interview")
                self.assertEqual(style_state["pack_id"], "signature-interview-v1")

                # 2. /api/style-packs 排第一为 signature-interview-v1 且含完整 preview_meta
                st, packs_resp = _http_json(f"{base}/api/style-packs")
                self.assertEqual(st, 200)
                packs = packs_resp["style_packs"]
                self.assertGreaterEqual(len(packs), 4)
                first = packs[0]
                self.assertEqual(first["pack_id"], "signature-interview-v1")
                self.assertTrue(first.get("display_name"))
                pm = first.get("preview_meta") or {}
                for key in ("badge", "tagline", "accent_hex", "chapter_hex", "summary_chips"):
                    self.assertIn(key, pm, f"preview_meta 缺少字段 {key}")
                self.assertIsInstance(pm["summary_chips"], list)
                self.assertGreaterEqual(len(pm["summary_chips"]), 3)

                # 3. /api/subtitle-polish-diff 初始化前返回空结构，初始化后返回 diffs + stats
                st, empty_diff = _http_json(f"{base}/api/subtitle-polish-diff?project={project_id}&cut=multicam")
                self.assertEqual(st, 200)
                self.assertFalse(empty_diff["exists"])
                self.assertEqual(empty_diff["diffs"], [])

                orch = PolishOrchestrator(repo_root=REPO_ROOT)
                orch.init_project(
                    handoff_path,
                    aspect="9:16",
                    framing="center",
                    style="signature-interview-v1",
                    scene="multi-person-interview",
                )

                st, full_diff = _http_json(f"{base}/api/subtitle-polish-diff?project={project_id}&cut=multicam")
                self.assertEqual(st, 200)
                self.assertTrue(full_diff["exists"])
                self.assertTrue(full_diff["polished_srt_exists"])
                self.assertGreaterEqual(len(full_diff["diffs"]), 2)
                self.assertGreaterEqual(full_diff["stats"]["stutter_fixed"], 1)
                self.assertGreaterEqual(full_diff["stats"]["backchannel_hidden"], 1)

                st, alt_diff = _http_json(
                    f"{base}/api/projects/{project_id}/polish/subtitle-polish-diff?cut=multicam"
                )
                self.assertEqual(st, 200)
                self.assertEqual(alt_diff["stats"], full_diff["stats"])

                # 4. 安全底线验证：路径穿越 403、缺少 base_sha256 返回 428、过期 base_sha256 返回 409
                err_code, _ = _http_error(f"{base}/api/subtitle-polish-diff?project=../escape&cut=multicam")
                self.assertEqual(err_code, 403)

                err_code, _ = _http_error(
                    f"{base}/api/projects/{project_id}/polish/style-state?cut=multicam",
                    method="POST",
                    payload={"pack_id": "dense-knowledge-v2"},
                )
                self.assertEqual(err_code, 428)

                err_code, _ = _http_error(
                    f"{base}/api/projects/{project_id}/polish/style-state?cut=multicam",
                    method="POST",
                    payload={"pack_id": "dense-knowledge-v2", "base_sha256": "stale-sha"},
                )
                self.assertEqual(err_code, 409)
            finally:
                server.shutdown()
                server.server_close()

        # 5. 前端模板墙缩略图与字幕精校审阅面板钩子
        exporter_js = (STATIC_DIR / "exporter.js").read_text(encoding="utf-8")
        style_css = (STATIC_DIR / "style.css").read_text(encoding="utf-8")
        self.assertIn("renderStylePackThumb", exporter_js)
        self.assertIn("renderSubtitlePolishDiffSection", exporter_js)
        self.assertIn("/api/subtitle-polish-diff", exporter_js)
        self.assertIn("gate2SubPolishDetails", exporter_js)
        self.assertIn("style-pack-thumb", style_css)
        self.assertIn("spt-frosted-card", style_css)
        self.assertIn("spt-chapter-bar", style_css)
        self.assertIn("gate2-subpolish-details", style_css)


if __name__ == "__main__":
    unittest.main()
