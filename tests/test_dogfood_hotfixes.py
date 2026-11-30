from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from cutpoint_lab.broll.pipeline import _run_broll_plugin_action, plan_broll  # noqa: E402
from cutpoint_lab.broll.planner import (  # noqa: E402
    NormalizedTimeline,
    plan_broll_slots,
)
from cutpoint_lab.cli import (  # noqa: E402
    _resolve_broll_plan_path,
    _resolve_polish_target,
    main as cli_main,
)
from cutpoint_lab.contracts import (  # noqa: E402
    SCHEMA_BROLL_PLAN,
    SCHEMA_HANDOFF,
    SCHEMA_MULTICAM_PLAN,
    SCHEMA_MULTICAM_SYNC,
    atomic_write_json,
    file_sha256,
    validate_contract,
)
from cutpoint_lab.models import Transcript, TranscriptSegment, TranscriptToken  # noqa: E402
from cutpoint_lab.multicam.director import build_multicam_plan  # noqa: E402
from cutpoint_lab.multicam.renderer import (  # noqa: E402
    _build_compat_handoff,
    _join_sanitized_tokens,
    _media_fingerprint,
    _project_and_sanitize_transcript,
    _write_projected_srt,
)
from cutpoint_lab.plugin_runner import PluginExitCode, PluginResult, PluginRunner  # noqa: E402
from cutpoint_lab.polish.orchestrator import (  # noqa: E402
    PolishError,
    PolishOrchestrator,
    load_polish_input_context,
)
from cutpoint_lab.prep.probe import probe_media  # noqa: E402
from cutpoint_lab.studio.workspace import Workspace  # noqa: E402

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


def _synth_mp4(path: Path, *, duration_s: float = 2.0, width: int = 320, height: int = 180) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"color=c=#1e293b:s={width}x{height}:r=25:d={duration_s}",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=440:sample_rate=48000:duration={duration_s}",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-ar",
        "48000",
        "-ac",
        "2",
        "-shortest",
        str(path),
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if proc.returncode != 0 or not path.is_file():
        raise RuntimeError(f"合成测试视频失败: {proc.stderr}")
    return path


def _run_cli_json(argv: list[str]) -> tuple[int, dict, str]:
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    with redirect_stdout(out_buf), redirect_stderr(err_buf):
        rc = cli_main(argv)
    raw = out_buf.getvalue().strip()
    return rc, (json.loads(raw) if raw else {}), err_buf.getvalue()


def _make_minimal_sync_and_plan(root: Path, *, cam_a: Path, cam_b: Path, audio_wav: Path, duration_ms: int = 10000) -> tuple[dict, dict]:
    sync_manifest = {
        "schema_version": SCHEMA_MULTICAM_SYNC,
        "project_id": "dogfood-mc-demo",
        "topology": "camera_only",
        "master_clock": {
            "reference_audio_path": str(audio_wav),
            "sample_rate": 48000,
            "fps_num": 25,
            "fps_den": 1,
            "session_duration_ms": duration_ms,
        },
        "angles": [
            {
                "camera_id": "cam_host",
                "role": "host",
                "priority": 1,
                "clips": [
                    {
                        "clip_id": "cam_host_01",
                        "path": str(cam_a),
                        "source_duration_ms": duration_ms,
                        "offset_us": 0,
                        "drift_ppm": 0.0,
                        "session_start_ms": 0,
                        "session_end_ms": duration_ms,
                        "reliable": True,
                        "confidence": 0.99,
                        "anchors": [],
                    }
                ],
                "coverage_gaps_ms": [],
            },
            {
                "camera_id": "cam_guest",
                "role": "guest",
                "priority": 2,
                "clips": [
                    {
                        "clip_id": "cam_guest_01",
                        "path": str(cam_b),
                        "source_duration_ms": duration_ms,
                        "offset_us": 0,
                        "drift_ppm": 0.0,
                        "session_start_ms": 0,
                        "session_end_ms": duration_ms,
                        "reliable": True,
                        "confidence": 0.99,
                        "anchors": [],
                    }
                ],
                "coverage_gaps_ms": [],
            },
        ],
        "audio_routing": {
            "camera_audio_policy": "camera_only_reference",
            "program_tracks": [
                {
                    "track_id": "cam_host_audio",
                    "path": str(audio_wav),
                    "offset_us": 0,
                    "role": "program",
                }
            ],
        },
        "warnings": [],
    }
    assert validate_contract(sync_manifest, SCHEMA_MULTICAM_SYNC) == []
    return sync_manifest, {}


class DogfoodHotfixRegressionTests(unittest.TestCase):
    """覆盖 81GB 真实双机位全链路实战（#68/#69）撞出的 P0 + P1 + 3 处 P2 防假绿回归测试。"""

    def test_p0_large_edited_mp4_writes_standard_full_sha256_and_passes_polish_init(self) -> None:
        """P0：即便成品 edited.mp4 超过 64MB 抽样门槛，handoff.json 仍写入标准 64 位全量 SHA-256 且 polish init 一次通过。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cam_a = _synth_mp4(root / "cam_a.mp4", duration_s=2.0)
            cam_b = _synth_mp4(root / "cam_b.mp4", duration_s=2.0)
            edited_mp4 = _synth_mp4(root / "cuts" / "default" / "edited.mp4", duration_s=2.0)
            edited_srt = root / "cuts" / "default" / "edited.srt"
            edited_srt.write_text("1\n00:00:00,000 --> 00:00:01,800\n23年年初我们聊过这个判断\n\n", encoding="utf-8")
            handoff_out = root / "cuts" / "default" / "handoff.json"

            sync_manifest, _ = _make_minimal_sync_and_plan(root, cam_a=cam_a, cam_b=cam_b, audio_wav=cam_a, duration_ms=2000)
            plan = build_multicam_plan(sync_manifest, cut_name="default")
            self.assertEqual(validate_contract(plan, SCHEMA_MULTICAM_PLAN), [])

            probe = probe_media(edited_mp4)
            # 先确认若走 _media_fingerprint(threshold_bytes=64) 确实会产出 sampled-v1:，证明测试非假绿
            self.assertTrue(_media_fingerprint(edited_mp4, threshold_bytes=64).startswith("sampled-v1:"))

            # 将大文件门槛压低至 64B 模拟 >64MB 真实多机位成片与源素材
            with mock.patch("cutpoint_lab.multicam.renderer._MEDIA_FINGERPRINT_THRESHOLD_BYTES", 64):
                # 兼容默认参数已绑定场景：同时把 _media_fingerprint 的默认 threshold 设为 64
                with mock.patch(
                    "cutpoint_lab.multicam.renderer._media_fingerprint",
                    side_effect=lambda p: _media_fingerprint(p, threshold_bytes=64, sample_bytes=128),
                ):
                    payload = _build_compat_handoff(
                        sync_manifest=sync_manifest,
                        multicam_plan=plan,
                        output_video=edited_mp4,
                        output_srt=edited_srt,
                        handoff_out=handoff_out,
                        final_probe=probe,
                        source_spans=[
                            {
                                "span_index": 0,
                                "session_start_ms": 0,
                                "session_end_ms": 2000,
                                "output_start_ms": 0,
                                "output_end_ms": 2000,
                                "speed": 1.0,
                            }
                        ],
                        audio_master_pcm_sha256="0" * 64,
                        audio_master_result=None,
                        package_mode="trusted-edit",
                        purpose="preview",
                        transcript=None,
                        projected_segments=None,
                        redaction_zones=[],
                        active_redaction_zones=[],
                    )

            expected_full_sha = file_sha256(edited_mp4)
            expected_srt_sha = file_sha256(edited_srt)

            # 1. 成品 edited.mp4 与 edited.srt 必须为标准 64 位全量 SHA-256（绝不能带 sampled-v1:）
            self.assertRegex(payload["edited"]["sha256"], _HEX64_RE)
            self.assertEqual(payload["edited"]["sha256"], expected_full_sha)
            self.assertEqual(payload["fingerprints"]["edited_video_sha256"], expected_full_sha)
            self.assertEqual(payload["edited"]["srt_sha256"], expected_srt_sha)
            # 2. 多 GB 源机位素材仍保留 _media_fingerprint 快路径
            self.assertTrue(str(payload["source"]["sha256"]).startswith("sampled-v1:"))

            # 3. 下游 video-polish init 严格校验 100% 通过
            orch = PolishOrchestrator(repo_root=REPO_ROOT)
            init_res = orch.init_project(
                handoff_out,
                aspect="16:9",
                style="ceibs-cinema-restraint",
                scene="multi-person-interview",
            )
            self.assertTrue(init_res["ok"])
            self.assertEqual(init_res["warnings"], [])
            self.assertTrue(Path(init_res["copy_sheet_path"]).is_file())

    def test_p0_polish_legacy_sampled_v1_compat_and_tamper_rejection(self) -> None:
        """P0 兼容层：polish 能校验未篡改遗留 sampled-v1: handoff 并升级为全量 SHA-256，但篡改或损坏文件必须拦截。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            edited_mp4 = _synth_mp4(root / "edited.mp4", duration_s=1.5)
            legacy_fp = _media_fingerprint(edited_mp4, threshold_bytes=1)
            self.assertTrue(legacy_fp.startswith("sampled-v1:"))
            full_sha = file_sha256(edited_mp4)

            handoff_path = root / "handoff.json"
            handoff_payload = {
                "schema_version": SCHEMA_HANDOFF,
                "mode": "from_talkcut",
                "project_id": "legacy-sampled-proj",
                "cut_name": "default",
                "source": {"path": str(edited_mp4), "duration_ms": 1500, "width": 320, "height": 180, "fps": 25.0},
                "edited": {
                    "video_rel_path": "edited.mp4",
                    "srt_rel_path": None,
                    "sha256": legacy_fp,
                    "duration_ms": 1500,
                    "width": 320,
                    "height": 180,
                    "fps": 25.0,
                },
                "segments": [{"id": "seg_0001", "start_ms": 0, "end_ms": 1500, "text": "测试句子"}],
                "cuts": [],
                "cuts_ms": [],
                "qc": {
                    "machine_qc": {"status": "pass"},
                    "semantic_review": {"status": "pending"},
                    "copy_confirmation": {"status": "pending"},
                    "human_review": {"status": "pending"},
                },
                "fingerprints": {"edited_video_sha256": legacy_fp},
            }
            self.assertEqual(validate_contract(handoff_payload, SCHEMA_HANDOFF), [])
            atomic_write_json(handoff_path, handoff_payload)

            # 1. 未篡改遗留 sampled-v1: 校验通过，内存上下文升级为标准 64 位 SHA-256 并附告警
            ctx, sidecars = load_polish_input_context(handoff_path)
            self.assertEqual(ctx.video_sha256, full_sha)
            self.assertTrue(any("sampled-v1" in w for w in sidecars.get("warnings") or []))

            # 2. 格式非法的 sampled-v1: 必须硬拦截
            bad_fp_handoff = dict(handoff_payload)
            bad_fp_handoff["edited"] = {**handoff_payload["edited"], "sha256": "sampled-v1:broken"}
            bad_path = root / "handoff-bad.json"
            atomic_write_json(bad_path, bad_fp_handoff)
            with self.assertRaises(PolishError) as bad_ctx:
                load_polish_input_context(bad_path)
            self.assertIn("sampled-v1", str(bad_ctx.exception))

            # 3. 篡改视频文件后，遗留 sampled-v1: 校验必须硬拦截
            with edited_mp4.open("ab") as fh:
                fh.write(b"TAMPERED")
            with self.assertRaises(PolishError) as tamper_ctx:
                load_polish_input_context(handoff_path)
            self.assertIn("sampled-v1", str(tamper_ctx.exception))

    def test_p1_broll_engine_real_uv_run_import_and_plugin_runner_doctor(self) -> None:
        """P1：真实 uv run 导入 plugins/broll_engine 全部顶层模块不报 flat-layout 错误，且 PluginRunner 拿到完整 output_data。"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            env = dict(os.environ)
            env["UV_PROJECT_ENVIRONMENT"] = str(tmp_root / "broll-venv")
            env["UV_CACHE_DIR"] = str(Path.home() / ".talkcut" / "cache" / "uv")

            proc = subprocess.run(
                [
                    "uv",
                    "run",
                    "--project",
                    str(REPO_ROOT / "plugins" / "broll_engine"),
                    "--no-dev",
                    "python",
                    "-c",
                    "import worker, proof_capture, vlm_tagger, stock_providers; print('OK')",
                ],
                cwd=str(REPO_ROOT),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=120,
            )
            self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
            self.assertIn("OK", proc.stdout)
            self.assertNotIn("Multiple top-level modules discovered in a flat-layout", proc.stderr)

            # 真实走 PluginRunner + _run_broll_plugin_action（验证 --out 通道回传 output_data）
            runner = PluginRunner(repo_root=REPO_ROOT, cache_root=tmp_root / "cache")
            res = _run_broll_plugin_action(runner, "doctor", {}, timeout_sec=120)
            self.assertTrue(res.ok, msg=f"error={res.error}\nstderr={res.stderr}")
            self.assertEqual(res.exit_code, 0)
            self.assertIsInstance(res.output_data, dict)
            self.assertTrue(res.output_data.get("ok"))
            self.assertIn("keys_configured", res.output_data)

    def test_p1_broll_planner_and_pipeline_surface_plugin_errors_and_mark_offline_degraded(self) -> None:
        """P1：planner.py 与 pipeline.py 遇插件失败绝不静默吞异常，必须写出可读 warnings 且 offline_degraded=True。"""
        timeline = NormalizedTimeline(
            project_id="dogfood-broll-err",
            cut_name="default",
            handoff_sha256="a" * 64,
            timing_precision="word_exact",
            width=1920,
            height=1080,
            fps=30.0,
            duration_ms=30000,
            orientation="landscape",
            segments=[
                {
                    "id": "seg_0001",
                    "start_ms": 5000,
                    "end_ms": 11000,
                    "text": "硅谷的工程师在咖啡馆里敲代码调试系统。",
                    "tokens": [
                        {"text": "硅谷", "start_ms": 5000, "end_ms": 5400},
                        {"text": "的", "start_ms": 5400, "end_ms": 5500},
                        {"text": "工程师", "start_ms": 5500, "end_ms": 6000},
                        {"text": "在", "start_ms": 6000, "end_ms": 6100},
                        {"text": "咖啡馆", "start_ms": 6100, "end_ms": 6700},
                        {"text": "里", "start_ms": 6700, "end_ms": 6800},
                        {"text": "敲代码", "start_ms": 6800, "end_ms": 7400},
                        {"text": "调试", "start_ms": 7400, "end_ms": 7900},
                        {"text": "系统", "start_ms": 7900, "end_ms": 8400},
                    ],
                }
            ],
            cuts_ms=[],
        )

        # 1. planner.py 直接测试：stock_fetcher 抛出异常 -> warnings 非空 & offline_degraded=True
        def broken_stock_fetcher(_q: list[str], _o: str, _d: int) -> list[dict]:
            raise RuntimeError("Multiple top-level modules discovered in a flat-layout: ['worker', 'stock_providers']")

        plan, _graphic = plan_broll_slots(
            timeline,
            stock_fetcher=broken_stock_fetcher,
            offline=False,
        )
        self.assertEqual(validate_contract(plan, SCHEMA_BROLL_PLAN), [])
        self.assertTrue(plan["offline_degraded"])
        self.assertGreaterEqual(len(plan["warnings"]), 1)
        self.assertIn("Multiple top-level modules", plan["warnings"][0])

        # 2. vlm_scorer 异常 -> 保留已抓到的 stock 候选且写入 warnings
        def ok_stock_fetcher(_q: list[str], _o: str, _d: int) -> list[dict]:
            return [
                {
                    "candidate_id": "cand_pexels_1",
                    "provider": "pexels",
                    "media_type": "video",
                    "remote_id": "1",
                    "remote_url": "https://www.pexels.com/video/1/",
                    "download_url": "https://cdn.example/1.mp4",
                    "width": 1920,
                    "height": 1080,
                    "duration_ms": 5000,
                    "vlm_verified": False,
                    "license": {"name": "Pexels", "attribution_required": False},
                }
            ]

        def broken_vlm_scorer(_cands: list[dict], _ctx: dict) -> list[dict]:
            raise RuntimeError("DashScope VLM 503 overloaded")

        plan_vlm_err, _ = plan_broll_slots(
            timeline,
            stock_fetcher=ok_stock_fetcher,
            vlm_scorer=broken_vlm_scorer,
            offline=False,
        )
        self.assertFalse(plan_vlm_err["offline_degraded"])
        self.assertTrue(any(s["source_kind"] == "stock" for s in plan_vlm_err["slots"]))
        self.assertTrue(any("DashScope VLM 503" in w for w in plan_vlm_err["warnings"]))

        # 3. pipeline.py 端到端测试：PluginRunner.run 返回 ok=False -> plan_broll 上报 warnings 且 offline_degraded=True
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vid = _synth_mp4(root / "edited.mp4", duration_s=1.5)
            hpath = root / "handoff.json"
            atomic_write_json(
                hpath,
                {
                    "schema_version": SCHEMA_HANDOFF,
                    "mode": "from_talkcut",
                    "project_id": "dogfood-broll-pipe",
                    "cut_name": "default",
                    "source": {"path": str(vid), "duration_ms": 30000, "width": 1920, "height": 1080, "fps": 30.0},
                    "edited": {
                        "video_rel_path": "edited.mp4",
                        "sha256": file_sha256(vid),
                        "duration_ms": 30000,
                        "width": 1920,
                        "height": 1080,
                        "fps": 30.0,
                    },
                    "segments": timeline.segments,
                    "cuts": [],
                    "cuts_ms": [],
                    "qc": {
                        "machine_qc": {"status": "pass"},
                        "semantic_review": {"status": "pending"},
                        "copy_confirmation": {"status": "pending"},
                        "human_review": {"status": "pending"},
                    },
                },
            )
            fake_fail = PluginResult(
                ok=False,
                plugin_name="broll_engine",
                exit_code=1,
                exit_category=PluginExitCode.RUNTIME_ERROR,
                duration_ms=12,
                stderr="setuptools.build_meta.build_editable failed: Multiple top-level modules discovered in a flat-layout",
                error={"code": "RUNTIME_ERROR", "message": "Multiple top-level modules discovered in a flat-layout"},
            )
            with mock.patch("cutpoint_lab.broll.pipeline._has_any_secret_key", side_effect=lambda keys, **_: "PEXELS_API_KEY" in keys):
                with mock.patch("cutpoint_lab.broll.pipeline.PluginRunner.run", return_value=fake_fail):
                    res = plan_broll(
                        handoff_path=hpath,
                        library_dir=root / "lib",
                        repo_root=REPO_ROOT,
                    )
            self.assertTrue(res["ok"])
            self.assertTrue(res["offline_degraded"])
            self.assertGreaterEqual(len(res["warnings"]), 1)
            self.assertTrue(any("Multiple top-level modules" in w for w in res["warnings"]))
            saved_plan = json.loads(Path(res["plan_path"]).read_text(encoding="utf-8"))
            self.assertTrue(saved_plan["offline_degraded"])
            self.assertGreaterEqual(len(saved_plan["warnings"]), 1)

    def test_p2_project_id_lookup_without_state_json_for_broll_and_polish(self) -> None:
        """P2-1：无 state.json 的多机位项目只要 cuts/default/handoff.json 存在，broll 与 polish 可直接按 <project_id> 命中。"""
        with tempfile.TemporaryDirectory() as tmp:
            ws_root = Path(tmp) / "workspace"
            proj_id = "dashu-interview-3min"
            cut_dir = ws_root / proj_id / "cuts" / "default"
            cut_dir.mkdir(parents=True, exist_ok=True)
            self.assertFalse((ws_root / proj_id / "state.json").exists())

            vid = _synth_mp4(cut_dir / "edited.mp4", duration_s=1.5)
            srt = cut_dir / "edited.srt"
            srt.write_text("1\n00:00:00,000 --> 00:00:01,500\n硅谷工程师在敲代码\n\n", encoding="utf-8")
            handoff_path = cut_dir / "handoff.json"
            atomic_write_json(
                handoff_path,
                {
                    "schema_version": SCHEMA_HANDOFF,
                    "mode": "from_talkcut",
                    "project_id": proj_id,
                    "cut_name": "default",
                    "source": {"path": str(vid), "duration_ms": 15000, "width": 1920, "height": 1080, "fps": 25.0},
                    "edited": {
                        "video_rel_path": "edited.mp4",
                        "srt_rel_path": "edited.srt",
                        "sha256": file_sha256(vid),
                        "duration_ms": 15000,
                        "width": 1920,
                        "height": 1080,
                        "fps": 25.0,
                    },
                    "segments": [
                        {
                            "id": "seg_0001",
                            "start_ms": 5000,
                            "end_ms": 9500,
                            "text": "硅谷工程师在咖啡馆里敲代码调试",
                            "tokens": [
                                {"text": "硅谷", "start_ms": 5000, "end_ms": 5400},
                                {"text": "工程师", "start_ms": 5400, "end_ms": 6000},
                                {"text": "在", "start_ms": 6000, "end_ms": 6100},
                                {"text": "咖啡馆", "start_ms": 6100, "end_ms": 6600},
                                {"text": "里", "start_ms": 6600, "end_ms": 6700},
                                {"text": "敲代码", "start_ms": 6700, "end_ms": 7400},
                                {"text": "调试", "start_ms": 7400, "end_ms": 8000},
                            ],
                        }
                    ],
                    "chapters": [
                        {"chapter_id": "ch_01", "index": 1, "title": "AI时代预言", "start_ms": 0, "end_ms": 15000}
                    ],
                    "cuts": [],
                    "cuts_ms": [],
                    "qc": {
                        "machine_qc": {"status": "pass"},
                        "semantic_review": {"status": "pending"},
                        "copy_confirmation": {"status": "pending"},
                        "human_review": {"status": "pending"},
                    },
                },
            )

            ws = Workspace(ws_root)
            self.assertIsNone(ws.get(proj_id))  # 确认无 state.json

            # 1. 解析器直测 + 路径穿越防线
            self.assertEqual(_resolve_polish_target(proj_id, ws, "default"), handoff_path.resolve())
            with self.assertRaises(ValueError):
                _resolve_polish_target("../escape", ws, "default")

            # 2. pe polish init <project_id> 端到端命中
            rc_pol, out_pol, _ = _run_cli_json(
                [
                    "polish",
                    "init",
                    proj_id,
                    "--workspace",
                    str(ws_root),
                    "--aspect",
                    "16:9",
                    "--style",
                    "ceibs-cinema-restraint",
                    "--scene",
                    "multi-person-interview",
                    "--json",
                ]
            )
            self.assertEqual(rc_pol, 0, msg=out_pol)
            self.assertTrue(out_pol["ok"])
            self.assertEqual(out_pol["results"][0]["project_id"], proj_id)
            self.assertTrue(Path(out_pol["results"][0]["outputs"]["copy_sheet"]).is_file())

            # 3. pe broll plan / review / lock <project_id> 端到端命中
            lib_dir = Path(tmp) / "broll_lib"
            rc_bp, out_bp, _ = _run_cli_json(
                [
                    "broll",
                    "plan",
                    proj_id,
                    "--workspace",
                    str(ws_root),
                    "--library-dir",
                    str(lib_dir),
                    "--offline",
                    "--json",
                ]
            )
            self.assertEqual(rc_bp, 0, msg=out_bp)
            self.assertTrue(out_bp["ok"])
            expected_plan = (cut_dir / "broll_plan.json").resolve()
            self.assertEqual(Path(out_bp["results"][0]["outputs"]["broll_plan"]).resolve(), expected_plan)
            self.assertEqual(_resolve_broll_plan_path(proj_id, ws, "default"), expected_plan)

            rc_br, out_br, _ = _run_cli_json(
                ["broll", "review", proj_id, "--workspace", str(ws_root), "--library-dir", str(lib_dir), "--json"]
            )
            self.assertEqual(rc_br, 0, msg=out_br)
            self.assertTrue(out_br["ok"])

            rc_bl, out_bl, _ = _run_cli_json(
                ["broll", "lock", proj_id, "--workspace", str(ws_root), "--accept-top1-unsafe", "--json"]
            )
            self.assertEqual(rc_bl, 0, msg=out_bl)
            self.assertTrue(out_bl["ok"])

    def test_p2_multicam_chapters_passthrough_and_time_remap(self) -> None:
        """P2-2：pe multicam plan --handoff -> render --handoff-out 透传并重映射/保留 chapters，不再清空为 []。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cam_a = _synth_mp4(root / "cam_a.mp4", duration_s=1.5)
            cam_b = _synth_mp4(root / "cam_b.mp4", duration_s=1.5)
            edited_mp4 = _synth_mp4(root / "edited.mp4", duration_s=1.5)

            sync_manifest, _ = _make_minimal_sync_and_plan(root, cam_a=cam_a, cam_b=cam_b, audio_wav=cam_a, duration_ms=30000)

            # 场景 A：标准 Paper Edit 输出坐标 chapters + 场景 B：原始 session 坐标 chapters 与被剪除章节
            paper_handoff = {
                "source_spans": [
                    {"source_start_ms": 10000, "source_end_ms": 15000, "out_start_ms": 0, "out_end_ms": 5000, "speed": 1.0},
                    {"source_start_ms": 20000, "source_end_ms": 26000, "out_start_ms": 5000, "out_end_ms": 11000, "speed": 1.0},
                ],
                "chapters": [
                    {"chapter_id": "ch_01", "title": "冷开场两条预言", "start_ms": 0, "end_ms": 5000, "summary": "两年前给朋友的建议"},
                    {"chapter_id": "ch_02", "title": "硅谷码农实证", "session_start_ms": 20000, "session_end_ms": 26000, "summary": "斯坦福与CMU现状"},
                    {"chapter_id": "ch_cut", "title": "被剪除废话", "session_start_ms": 16000, "session_end_ms": 19000},
                ],
            }
            plan = build_multicam_plan(sync_manifest, handoff=paper_handoff, cut_name="default")
            self.assertEqual(validate_contract(plan, SCHEMA_MULTICAM_PLAN), [])
            self.assertEqual(len(plan["chapters"]), 2)
            self.assertEqual([c["title"] for c in plan["chapters"]], ["冷开场两条预言", "硅谷码农实证"])
            self.assertEqual((plan["chapters"][0]["start_ms"], plan["chapters"][0]["end_ms"]), (0, 5000))
            self.assertEqual((plan["chapters"][1]["start_ms"], plan["chapters"][1]["end_ms"]), (5000, 11000))

            probe = replace(probe_media(edited_mp4), duration_ms=11000, width=1920, height=1080)
            handoff_out = root / "out_handoff.json"
            built = _build_compat_handoff(
                sync_manifest=sync_manifest,
                multicam_plan=plan,
                output_video=edited_mp4,
                output_srt=None,
                handoff_out=handoff_out,
                final_probe=probe,
                source_spans=plan["source_spans"],
                audio_master_pcm_sha256="1" * 64,
                audio_master_result=None,
                package_mode="trusted-edit",
                purpose="preview",
                transcript=None,
                projected_segments=None,
                redaction_zones=[],
                active_redaction_zones=[],
            )
            self.assertEqual(validate_contract(built, SCHEMA_HANDOFF), [])
            self.assertEqual(len(built["chapters"]), 2)
            self.assertEqual(built["chapters"][0]["chapter_id"], "ch_01")
            self.assertEqual(built["chapters"][0]["title"], "冷开场两条预言")
            self.assertEqual((built["chapters"][0]["start_ms"], built["chapters"][0]["end_ms"]), (0, 5000))
            self.assertEqual(built["chapters"][1]["chapter_id"], "ch_02")
            self.assertEqual(built["chapters"][1]["title"], "硅谷码农实证")
            self.assertEqual((built["chapters"][1]["start_ms"], built["chapters"][1]["end_ms"]), (5000, 11000))

            # 场景 C：旧版 multicam_plan 缺 chapters 键但有 BLUE chapter markers 时仍可兜底还原
            legacy_plan = {k: v for k, v in plan.items() if k != "chapters"}
            legacy_out = root / "legacy_out_handoff.json"
            built_legacy = _build_compat_handoff(
                sync_manifest=sync_manifest,
                multicam_plan=legacy_plan,
                output_video=edited_mp4,
                output_srt=None,
                handoff_out=legacy_out,
                final_probe=probe,
                source_spans=plan["source_spans"],
                audio_master_pcm_sha256="1" * 64,
                audio_master_result=None,
                package_mode="trusted-edit",
                purpose="preview",
                transcript=None,
                projected_segments=None,
                redaction_zones=[],
                active_redaction_zones=[],
            )
            self.assertEqual(len(built_legacy["chapters"]), 2)
            self.assertEqual([c["title"] for c in built_legacy["chapters"]], ["冷开场两条预言", "硅谷码农实证"])

    def test_p2_srt_join_tokens_no_space_between_ascii_digits(self) -> None:
        """P2-3：ASR 拆分的连续 ASCII 数字拼接不插空格（"2"+"3"+"年" -> "23年"），英文词间空格保持正常。"""
        # 1. 单元测试 _join_sanitized_tokens 边界场景
        self.assertEqual(
            _join_sanitized_tokens([{"text": "2"}, {"text": "3"}, {"text": "年"}, {"text": "年初"}]),
            "23年年初",
        )
        self.assertEqual(
            _join_sanitized_tokens([{"text": "2"}, {"text": "0"}, {"text": "2"}, {"text": "4"}, {"text": "年"}]),
            "2024年",
        )
        self.assertEqual(
            _join_sanitized_tokens([{"text": "3"}, {"text": "."}, {"text": "5"}, {"text": "%"}]),
            "3.5%",
        )
        self.assertEqual(
            _join_sanitized_tokens([{"text": "Claude"}, {"text": "Code"}, {"text": "在"}, {"text": "2"}, {"text": "3"}, {"text": "年"}]),
            "Claude Code在23年",
        )
        self.assertEqual(
            _join_sanitized_tokens([{"text": "Hello,"}, {"text": "world"}, {"text": "!"}, {"text": "Next"}]),
            "Hello, world! Next",
        )

        # 2. 端到端词级切分投影 + SRT 落盘验证
        transcript = Transcript(
            segments=[
                TranscriptSegment(
                    id="seg_1",
                    start_ms=0,
                    end_ms=4000,
                    text="嗯23年年初Claude Code还没这么火",
                    tokens=[
                        TranscriptToken(text="嗯", start_ms=0, end_ms=500),
                        TranscriptToken(text="2", start_ms=600, end_ms=800),
                        TranscriptToken(text="3", start_ms=800, end_ms=1000),
                        TranscriptToken(text="年", start_ms=1000, end_ms=1300),
                        TranscriptToken(text="年初", start_ms=1300, end_ms=1800),
                        TranscriptToken(text="Claude", start_ms=1800, end_ms=2300),
                        TranscriptToken(text="Code", start_ms=2300, end_ms=2800),
                        TranscriptToken(text="还没", start_ms=2800, end_ms=3300),
                        TranscriptToken(text="这么火", start_ms=3300, end_ms=4000),
                    ],
                )
            ],
            selected_segment_ids=["seg_1"],
            duration_ms=4000,
        )
        # Paper Edit 从 550ms 开始切掉口癖 "嗯"，触发 was_word_sliced -> _join_sanitized_tokens
        spans = [
            {
                "span_index": 0,
                "session_start_ms": 550,
                "session_end_ms": 4000,
                "output_start_ms": 0,
                "output_end_ms": 3450,
                "speed": 1.0,
            }
        ]
        projected = _project_and_sanitize_transcript(transcript, spans, [])
        self.assertEqual(len(projected), 1)
        self.assertEqual(projected[0]["text"], "23年年初Claude Code还没这么火")

        with tempfile.TemporaryDirectory() as tmp:
            srt_path = Path(tmp) / "edited.srt"
            _write_projected_srt(projected, srt_path)
            srt_content = srt_path.read_text(encoding="utf-8")
            self.assertIn("23年年初Claude Code还没这么火", srt_content)
            self.assertNotIn("2 3年", srt_content)


if __name__ == "__main__":
    unittest.main()
