"""物理多机位 CLI 跨模块全链路端到端测试（真实 FFmpeg + 隔离 nle_export 插件 + 零 mock 核心引擎）。"""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock
import xml.etree.ElementTree as ET

from cutpoint_lab import cli, engine, multicam
from cutpoint_lab.brand_profile import default_brand_profile, save_brand_profile
from cutpoint_lab.contracts import SCHEMA_HANDOFF, SCHEMA_MULTICAM_PLAN, SCHEMA_MULTICAM_SYNC, validate_contract
from cutpoint_lab.multicam.synth import CONTAMINATION_FREQS_HZ, measure_tone_energy_ratio
from cutpoint_lab.polish.light_director import detect_framing_recommendation
from cutpoint_lab.polish.orchestrator import PolishOrchestrator


def _run_cli_json(argv: list[str]) -> tuple[int, dict, str]:
    """在当前进程内运行 `cli.main(argv)`，强制校验 stdout 仅为单个合法 JSON 对象。"""

    buf_out = io.StringIO()
    buf_err = io.StringIO()
    with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
        rc = cli.main(argv)
    stdout_text = buf_out.getvalue().strip()
    stderr_text = buf_err.getvalue()
    assert stdout_text, f"stdout 为空（rc={rc}, stderr={stderr_text}）"
    payload = json.loads(stdout_text)
    assert isinstance(payload, dict), f"stdout 不是 JSON 对象：{stdout_text[:200]}"
    return rc, payload, stderr_text


class MulticamFacadeAndGuardTests(unittest.TestCase):
    def test_multicam_and_engine_facade_exports(self) -> None:
        required_mc_symbols = (
            "SyncAnchor",
            "AudioTrackInput",
            "CameraAngleInput",
            "sync_multicam_sources",
            "ActivitySegment",
            "extract_speaker_activity",
            "PrivacyGateError",
            "scan_redaction_candidates",
            "update_redaction_zone",
            "assert_publish_privacy_safe",
            "MulticamDirectorPolicy",
            "build_multicam_plan",
            "apply_shot_override",
            "ColorMatchConfig",
            "build_camera_color_filters",
            "MulticamPrivacyBlockError",
            "MulticamRenderError",
            "render_multicam_video",
            "render_multicam_review_html",
            "generate_synthetic_multicam_fixture",
            "measure_tone_energy_ratio",
        )
        for name in required_mc_symbols:
            self.assertTrue(hasattr(multicam, name), f"multicam 缺少导出: {name}")
            self.assertIn(name, multicam.__all__)
            self.assertTrue(hasattr(engine, name), f"engine 缺少导出: {name}")
            self.assertIn(name, engine.__all__)

        self.assertIn("multicam", engine.__all__)
        self.assertIn("SCHEMA_MULTICAM_SYNC", engine.__all__)
        self.assertIn("SCHEMA_MULTICAM_PLAN", engine.__all__)
        self.assertEqual(engine.SCHEMA_MULTICAM_SYNC, SCHEMA_MULTICAM_SYNC)
        self.assertEqual(engine.SCHEMA_MULTICAM_PLAN, SCHEMA_MULTICAM_PLAN)

    def test_picture_locked_guard_in_detect_framing_recommendation(self) -> None:
        brand = default_brand_profile("mc_test")
        brand["camera"]["interview_auto_camera"] = True
        two_speakers = [
            {"speaker_id": "host", "label": "Host", "total_ms": 40000, "ratio": 0.45},
            {"speaker_id": "guest", "label": "Guest", "total_ms": 50000, "ratio": 0.55},
        ]
        locked_handoff = {
            "edited": {"width": 1920, "height": 1080},
            "speakers": two_speakers,
            "x_multicam": {"picture_locked": True, "shot_count": 6},
        }

        # 1. 首参直传 handoff 字典
        rec_direct = detect_framing_recommendation(locked_handoff, target_aspect="9:16", brand_profile=brand)
        self.assertFalse(rec_direct["recommend"])
        self.assertEqual(rec_direct["recommended_tier"], "center")
        self.assertEqual(rec_direct["selected_tier"], "center")
        self.assertFalse(rec_direct["auto_activated"])
        self.assertFalse(rec_direct["needs_confirmation"])
        self.assertTrue(rec_direct["picture_locked"])
        self.assertIn("picture_locked", rec_direct["reason"])
        self.assertIn("跳过单机位虚拟裁切", rec_direct["reason"])

        # 2. 传统签名 + handoff= 关键字参数
        rec_kw = detect_framing_recommendation(
            (1920, 1080),
            two_speakers,
            "9:16",
            brand,
            handoff=locked_handoff,
        )
        self.assertFalse(rec_kw["recommend"])
        self.assertEqual(rec_kw["recommended_tier"], "center")
        self.assertEqual(rec_kw["selected_tier"], "center")
        self.assertIn("picture_locked", rec_kw["reason"])

    def test_schema_validation_error_returns_exit_code_4(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad_plan = Path(tmp) / "bad_plan.json"
            bad_plan.write_text(json.dumps({"schema_version": SCHEMA_MULTICAM_PLAN, "shots": []}), encoding="utf-8")
            rc, payload, _ = _run_cli_json(["multicam", "review", str(bad_plan), "--json"])
            self.assertEqual(rc, 4)
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["results"][0]["exit_code"], 4)

    def test_multicam_plan_contract_rejects_confirmed_review_and_piece_camera_mismatch(self) -> None:
        base_plan = {
            "schema_version": SCHEMA_MULTICAM_PLAN,
            "project_id": "mc_contract_check",
            "cut_name": "main",
            "sync_manifest_sha256": "a" * 64,
            "fps_num": 25,
            "fps_den": 1,
            "output_duration_ms": 4000,
            "target_size": [1920, 1080],
            "package_mode": "trusted-edit",
            "redaction_zones": [
                {
                    "zone_id": "red_01",
                    "session_start_ms": 1000,
                    "session_end_ms": 2000,
                    "status": "confirmed",
                    "action": "mute",
                    "forbid_reaction_reuse": True,
                }
            ],
            "shots": [
                {
                    "shot_id": "shot_0001",
                    "camera_id": "cam_a",
                    "output_start_ms": 0,
                    "output_end_ms": 4000,
                    "sync_mode": "locked",
                    "cut_type": "speaker",
                    "locked_by_human": False,
                    "pieces": [
                        {
                            "clip_id": "cam_a_01",
                            "camera_id": "cam_a",
                            "media_path": "/tmp/cam_a.mp4",
                            "output_start_ms": 0,
                            "output_end_ms": 4000,
                            "source_start_ms": 0,
                            "source_end_ms": 4000,
                            "session_start_ms": 0,
                            "session_end_ms": 4000,
                        }
                    ],
                }
            ],
        }
        self.assertEqual(validate_contract(base_plan, SCHEMA_MULTICAM_PLAN), [])

        # 1) confirmed + review 必须被契约强校验拒绝
        bad_redaction = json.loads(json.dumps(base_plan))
        bad_redaction["redaction_zones"][0]["status"] = "confirmed"
        bad_redaction["redaction_zones"][0]["action"] = "review"
        errs_red = validate_contract(bad_redaction, SCHEMA_MULTICAM_PLAN)
        self.assertTrue(
            any("confirmed 红区必须指定可执行动作" in e for e in errs_red),
            f"未拦截 confirmed+review：{errs_red}",
        )

        # 2) piece.camera_id != shot.camera_id 必须被契约强校验拒绝
        bad_cam = json.loads(json.dumps(base_plan))
        bad_cam["shots"][0]["pieces"][0]["camera_id"] = "cam_b"
        errs_cam = validate_contract(bad_cam, SCHEMA_MULTICAM_PLAN)
        self.assertTrue(
            any("piece.camera_id 与所属 shot.camera_id 不一致" in e for e in errs_cam),
            f"未拦截 piece/shot camera_id 不一致：{errs_cam}",
        )

        # 3) 全机位无覆盖黑屏占位 __gap_black__ / __black__ 必须平滑通过契约校验
        gap_plan = json.loads(json.dumps(base_plan))
        gap_plan["shots"][0]["pieces"][0]["clip_id"] = "__gap_black__"
        gap_plan["shots"][0]["pieces"][0]["media_path"] = "__black__"
        self.assertEqual(validate_contract(gap_plan, SCHEMA_MULTICAM_PLAN), [])


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要本机 ffmpeg/ffprobe")
class MulticamCliEndToEndTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp_ctx = tempfile.TemporaryDirectory(prefix="talkcut_mc_cli_e2e_")
        cls.root = Path(cls._tmp_ctx.name)
        cls.fixture_dir = cls.root / "synth_fixture"

        # 通过 `pe multicam synth` 生成 20s 确定性 3 机位合成测试套件
        rc, payload, stderr = _run_cli_json(
            [
                "multicam",
                "synth",
                "--out-dir",
                str(cls.fixture_dir),
                "--duration",
                "20",
                "--fps",
                "25",
                "--size",
                "640x360",
                "--seed",
                "42",
                "--json",
            ]
        )
        if rc != 0 or not payload.get("ok"):
            raise RuntimeError(f"pe multicam synth 失败: rc={rc}, payload={payload}, stderr={stderr}")
        cls.truth = json.loads((cls.fixture_dir / "truth.json").read_text(encoding="utf-8"))

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp_ctx.cleanup()

    def test_full_multicam_cli_pipeline_e2e(self) -> None:
        work = self.root / "pipeline_e2e"
        work.mkdir(parents=True, exist_ok=True)
        ws_dir = work / "workspace"

        cam_a = self.truth["cameras"]["cam_a"]["clips"][0]["path"]
        cam_b = self.truth["cameras"]["cam_b"]["clips"][0]["path"]
        cam_c = self.truth["cameras"]["cam_c"]["clips"][0]["path"]
        mic_host = self.truth["audio"]["mic_host"]
        mic_guest = self.truth["audio"]["mic_guest"]

        # 确认原始机位视频确实带有 4200Hz 相机污染指纹（作为防泄漏对照基线）
        raw_cam_a_4200 = measure_tone_energy_ratio(cam_a, CONTAMINATION_FREQS_HZ["cam_a"])
        self.assertGreater(raw_cam_a_4200, 0.015, f"cam_a 原始污染基线过低: {raw_cam_a_4200}")

        # 1) pe multicam sync
        sync_json = work / "multicam_sync.json"
        rc, sync_out, _ = _run_cli_json(
            [
                "multicam",
                "sync",
                "--cam",
                f"cam_a:host={cam_a}",
                "--cam",
                f"cam_b:guest={cam_b}",
                "--cam",
                f"cam_c:wide={cam_c}",
                "--audio-iso",
                f"host={mic_host}",
                "--audio-iso",
                f"guest={mic_guest}",
                "--project",
                "ep_cli_e2e",
                "--out",
                str(sync_json),
                "--workspace",
                str(ws_dir),
                "--json",
            ]
        )
        self.assertEqual(rc, 0, msg=sync_out)
        self.assertTrue(sync_out["ok"])
        self.assertTrue(sync_json.is_file())
        sync_data = json.loads(sync_json.read_text(encoding="utf-8"))
        self.assertEqual(validate_contract(sync_data, SCHEMA_MULTICAM_SYNC), [])
        self.assertEqual(sync_data["topology"], "iso_mics")

        # 校验同步偏移误差全部 <= 15ms
        offsets_truth = self.truth["offsets_ms"]
        for angle in sync_data["angles"]:
            cid = angle["camera_id"]
            measured_ms = angle["clips"][0]["offset_us"] / 1000.0
            err_ms = abs(measured_ms - float(offsets_truth[cid]))
            self.assertLessEqual(
                err_ms,
                15.0,
                f"机位 {cid} 同步偏移超限：实测 {measured_ms:.2f}ms vs 真值 {offsets_truth[cid]}ms",
            )
            self.assertTrue(angle["clips"][0]["reliable"])

        # 2) 构造含 Paper Edit 同说话人内部跳切缝 + 章节/金句的 handoff，以及含口头敏感红区提示词的 transcript
        # 在 20s 合成夹具中，turn_2(guest solo) 为 5000..10000ms；切掉 [7600, 8300] 制造同说话人跳切缝
        paper_handoff_path = work / "paper_handoff.json"
        paper_handoff = {
            "source_spans": [
                {"source_start_ms": 0, "source_end_ms": 7600, "out_start_ms": 0, "out_end_ms": 7600, "speed": 1.0},
                {"source_start_ms": 8300, "source_end_ms": 20000, "out_start_ms": 7600, "out_end_ms": 19300, "speed": 1.0},
            ],
            "chapters": [
                {"chapter_id": "ch_01", "title": "开场讨论", "start_ms": 0, "end_ms": 7600},
                {"chapter_id": "ch_02", "title": "核心观点", "start_ms": 7600, "end_ms": 19300},
            ],
            "quotes": [
                {"quote_id": "q_01", "text": "物理多机位母带必须绝对锁死", "start_ms": 4800, "end_ms": 7000},
            ],
        }
        paper_handoff_path.write_text(json.dumps(paper_handoff, ensure_ascii=False, indent=2), encoding="utf-8")

        transcript_path = work / "transcript.json"
        transcript_data = {
            "duration_ms": 20000,
            "segments": [
                {"id": "s1", "start_ms": 0, "end_ms": 4800, "speaker_id": "host", "text": "欢迎来到播客现场，今天聊多机位自动化。"},
                {"id": "s2", "start_ms": 5000, "end_ms": 7500, "speaker_id": "guest", "text": "物理多机位母带必须绝对锁死，绝不混入相机脏音。"},
                {"id": "s3", "start_ms": 8400, "end_ms": 9900, "speaker_id": "guest", "text": "跳切缝也会自动用全景机位无痕遮罩。"},
                {"id": "s4", "start_ms": 12800, "end_ms": 15200, "speaker_id": "host", "text": "刚才提到的客户真名这段帮我打码消音，别播出去。"},
                {"id": "s5", "start_ms": 16500, "end_ms": 19500, "speaker_id": "guest", "text": "好的，最后直接导出多格式非编工程包。"},
            ],
        }
        transcript_path.write_text(json.dumps(transcript_data, ensure_ascii=False, indent=2), encoding="utf-8")

        # 3) pe multicam plan
        plan_json = work / "multicam_plan.json"
        rc, plan_out, _ = _run_cli_json(
            [
                "multicam",
                "plan",
                str(sync_json),
                "--handoff",
                str(paper_handoff_path),
                "--transcript",
                str(transcript_path),
                "--cut",
                "main",
                "--out",
                str(plan_json),
                "--workspace",
                str(ws_dir),
                "--json",
            ]
        )
        self.assertEqual(rc, 0, msg=plan_out)
        self.assertTrue(plan_out["ok"])
        plan_data = json.loads(plan_json.read_text(encoding="utf-8"))
        self.assertEqual(validate_contract(plan_data, SCHEMA_MULTICAM_PLAN), [])

        # 验证 Paper Edit 内部跳切被自动遮罩（jumpcut_wide 或 jumpcut_reaction）
        splices = plan_data.get("splices") or []
        self.assertGreaterEqual(len(splices), 1)
        self.assertTrue(
            any(sp.get("hidden_by") in {"jumpcut_wide", "jumpcut_reaction"} for sp in splices),
            f"Paper Edit 跳切未被遮罩：{splices}",
        )
        self.assertTrue(
            any(sh.get("cut_type") in {"jumpcut_wide", "jumpcut_reaction"} for sh in plan_data["shots"]),
            "镜头表中缺少跳切遮罩镜头",
        )

        # 验证自动检出 pending 敏感红区
        self.assertGreaterEqual(len(plan_data["redaction_zones"]), 1)
        zone_id = plan_data["redaction_zones"][0]["zone_id"]
        self.assertEqual(plan_data["redaction_zones"][0]["status"], "pending")

        # 4) pe multicam privacy --list
        rc, priv_list_out, _ = _run_cli_json(["multicam", "privacy", str(plan_json), "--list", "--json"])
        self.assertEqual(rc, 0, msg=priv_list_out)
        self.assertTrue(priv_list_out["ok"])
        self.assertGreaterEqual(priv_list_out["results"][0]["pending_count"], 1)

        # 5) 隐私硬门禁拦截校验：publish 渲染 & sanitized NLE 导出均必须返回 exit code 3
        blocked_mp4 = work / "blocked_publish.mp4"
        rc_block, block_out, _ = _run_cli_json(
            [
                "multicam",
                "render",
                str(plan_json),
                "--out",
                str(blocked_mp4),
                "--purpose",
                "publish",
                "--encoder",
                "libx264",
                "--json",
            ]
        )
        self.assertEqual(rc_block, 3, msg=block_out)
        self.assertFalse(block_out["ok"])
        self.assertFalse(blocked_mp4.exists())

        rc_nle_block, nle_block_out, _ = _run_cli_json(
            [
                "multicam",
                "export-nle",
                str(plan_json),
                "--package-mode",
                "sanitized",
                "--out-dir",
                str(work / "blocked_nle"),
                "--json",
            ]
        )
        self.assertEqual(rc_nle_block, 3, msg=nle_block_out)
        self.assertFalse(nle_block_out["ok"])

        # 6) 人工裁决确认红区 -> pe multicam privacy --zone ... --status confirmed --action mute
        rc, priv_upd_out, _ = _run_cli_json(
            [
                "multicam",
                "privacy",
                str(plan_json),
                "--zone",
                zone_id,
                "--status",
                "confirmed",
                "--action",
                "mute",
                "--json",
            ]
        )
        self.assertEqual(rc, 0, msg=priv_upd_out)
        self.assertEqual(priv_upd_out["results"][0]["pending_count"], 0)

        # 诚实脱敏门禁：即便红区已 confirmed+mute，引用未脱敏原片的非破坏 NLE 导出在 sanitized 模式下仍必须以 exit 3 拒绝！
        with mock.patch.dict(os.environ, {"CUTPOINT_PLUGIN_PYTHON_NLE_EXPORT": sys.executable}):
            rc_honest_block, honest_block_out, _ = _run_cli_json(
                [
                    "multicam",
                    "export-nle",
                    str(plan_json),
                    "--package-mode",
                    "sanitized",
                    "--out-dir",
                    str(work / "blocked_nle_confirmed_raw"),
                    "--json",
                ]
            )
        self.assertEqual(rc_honest_block, 3, msg=honest_block_out)
        self.assertFalse(honest_block_out["ok"])
        self.assertIn("未脱敏原片", str(honest_block_out["results"][0].get("error") or ""))

        # 7) 人工锁镜覆盖 -> pe multicam override (测试自动解析 sync_manifest_path)
        plan_before_ov = json.loads(plan_json.read_text(encoding="utf-8"))
        target_shot = plan_before_ov["shots"][0]
        override_cam = "cam_a" if target_shot["camera_id"] != "cam_a" else "cam_c"
        rc, ov_out, _ = _run_cli_json(
            [
                "multicam",
                "override",
                str(plan_json),
                "--shot",
                target_shot["shot_id"],
                "--cam",
                override_cam,
                "--expect-edit-sha",
                plan_before_ov["edit_sha256"],
                "--json",
            ]
        )
        self.assertEqual(rc, 0, msg=ov_out)
        self.assertTrue(ov_out["ok"])
        plan_after_ov = json.loads(plan_json.read_text(encoding="utf-8"))
        self.assertEqual(plan_after_ov["shots"][0]["camera_id"], override_cam)
        self.assertTrue(plan_after_ov["shots"][0]["locked_by_human"])
        self.assertEqual(plan_after_ov["revision"], 2)

        # 8) 离线审看 HTML -> pe multicam review
        review_html = work / "multicam_review.html"
        rc, rev_out, _ = _run_cli_json(
            ["multicam", "review", str(plan_json), "--out", str(review_html), "--json"]
        )
        self.assertEqual(rc, 0, msg=rev_out)
        self.assertTrue(rev_out["ok"])
        self.assertTrue(review_html.is_file())
        html_text = review_html.read_text(encoding="utf-8")
        self.assertIn("multicam-plan-data", html_text)
        self.assertNotIn("https://", html_text)

        # 9) 正式发布渲染 -> pe multicam render（含 SRT 与兼容 handoff.json）
        final_mp4 = work / "final_multicam.mp4"
        final_srt = work / "final_multicam.srt"
        compat_handoff = work / "handoff.json"
        rc, ren_out, _ = _run_cli_json(
            [
                "multicam",
                "render",
                str(plan_json),
                "--out",
                str(final_mp4),
                "--srt",
                str(final_srt),
                "--handoff-out",
                str(compat_handoff),
                "--transcript",
                str(transcript_path),
                "--purpose",
                "publish",
                "--encoder",
                "libx264",
                "--jobs",
                "2",
                "--cache-dir",
                str(work / "cache"),
                "--json",
            ]
        )
        self.assertEqual(rc, 0, msg=ren_out)
        self.assertTrue(ren_out["ok"])
        self.assertTrue(final_mp4.is_file())
        self.assertTrue(final_srt.is_file())
        self.assertTrue(compat_handoff.is_file())

        # 校验 Goertzel 相机污染指纹在成片音频中全部清零（< 0.005）
        for cam_id, freq_hz in CONTAMINATION_FREQS_HZ.items():
            ratio = measure_tone_energy_ratio(final_mp4, freq_hz)
            self.assertLess(
                ratio,
                0.005,
                f"成片音频泄漏相机 {cam_id} 污染音 {freq_hz}Hz（能量占比 {ratio:.5f}）",
            )

        # 校验渲染产出的 compat handoff.json 通过 SCHEMA_HANDOFF 校验且触发 picture_locked 保护
        handoff_emitted = json.loads(compat_handoff.read_text(encoding="utf-8"))
        self.assertEqual(validate_contract(handoff_emitted, SCHEMA_HANDOFF), [])
        self.assertTrue(handoff_emitted["x_multicam"]["picture_locked"])
        rec = detect_framing_recommendation(handoff_emitted)
        self.assertFalse(rec["recommend"])
        self.assertEqual(rec["recommended_tier"], "center")
        self.assertEqual(rec["selected_tier"], "center")
        self.assertIn("picture_locked", rec["reason"])

        # 10) 多格式 NLE 导出（--format all --layout stacked --include-sync-map）
        nle_out_dir = work / "nle_all"
        with mock.patch.dict(os.environ, {"CUTPOINT_PLUGIN_PYTHON_NLE_EXPORT": sys.executable}):
            rc, nle_out, _ = _run_cli_json(
                [
                    "multicam",
                    "export-nle",
                    str(plan_json),
                    "--handoff",
                    str(paper_handoff_path),
                    "--format",
                    "all",
                    "--layout",
                    "stacked",
                    "--include-sync-map",
                    "--out-dir",
                    str(nle_out_dir),
                    "--json",
                ]
            )
        self.assertEqual(rc, 0, msg=nle_out)
        self.assertTrue(nle_out["ok"])

        # 验证全部 NLE 产物落盘并严格解析合法
        otio_data = json.loads((nle_out_dir / "project.otio").read_text(encoding="utf-8"))
        self.assertEqual(otio_data["OTIO_SCHEMA"], "Timeline.1")

        fcpxml_root = ET.parse(nle_out_dir / "project.fcpxml").getroot()
        self.assertEqual(fcpxml_root.tag, "fcpxml")

        xmeml_root = ET.parse(nle_out_dir / "project.xml").getroot()
        self.assertEqual(xmeml_root.tag, "xmeml")
        self.assertEqual(xmeml_root.attrib.get("version"), "5")

        self.assertTrue((nle_out_dir / "project.edl").read_text(encoding="utf-8").strip())

        jy_draft = json.loads((nle_out_dir / "jianying_draft" / "draft_content.json").read_text(encoding="utf-8"))
        self.assertIn("tracks", jy_draft)

        # 验证 SYNC_MAP 序列全部存在
        for sm_file in ("sync_map.otio", "sync_map.fcpxml", "sync_map.xml", "sync_map.edl"):
            self.assertTrue((nle_out_dir / sm_file).is_file(), f"缺少 SYNC_MAP 文件: {sm_file}")
        self.assertTrue((nle_out_dir / "sync_map_jianying_draft" / "draft_content.json").is_file())

        # 验证 compatibility_report.json
        compat_report = json.loads((nle_out_dir / "compatibility_report.json").read_text(encoding="utf-8"))
        self.assertEqual(compat_report["mode"], "multicam")
        self.assertEqual(compat_report["layout"], "stacked")
        self.assertTrue(compat_report["include_sync_map"])
        self.assertEqual(
            set(compat_report["formats"].keys()),
            {"otio", "fcpxml", "xmeml", "edl", "jianying_draft"},
        )

    def test_oneshot_multicam_run_cli_e2e(self) -> None:
        oneshot = self.root / "oneshot_e2e"
        work_dir = oneshot / "work"
        out_mp4 = oneshot / "ready_final.mp4"

        cam_a = self.truth["cameras"]["cam_a"]["clips"][0]["path"]
        cam_b = self.truth["cameras"]["cam_b"]["clips"][0]["path"]
        cam_c = self.truth["cameras"]["cam_c"]["clips"][0]["path"]
        mic_host = self.truth["audio"]["mic_host"]
        mic_guest = self.truth["audio"]["mic_guest"]

        with mock.patch.dict(os.environ, {"CUTPOINT_PLUGIN_PYTHON_NLE_EXPORT": sys.executable}):
            rc, run_out, _ = _run_cli_json(
                [
                    "multicam",
                    "run",
                    "--cam",
                    f"host={cam_a}",
                    "--cam",
                    f"guest={cam_b}",
                    "--cam",
                    f"wide={cam_c}",
                    "--audio-iso",
                    f"host={mic_host}",
                    "--audio-iso",
                    f"guest={mic_guest}",
                    "--project",
                    "oneshot_mc",
                    "--out",
                    str(out_mp4),
                    "--work-dir",
                    str(work_dir),
                    "--encoder",
                    "libx264",
                    "--jobs",
                    "2",
                    "--review-html",
                    "--export-nle",
                    "otio,xmeml,jianying",
                    "--json",
                ]
            )

        self.assertEqual(rc, 0, msg=run_out)
        self.assertTrue(run_out["ok"])
        item = run_out["results"][0]
        outputs = item["outputs"]

        self.assertTrue(out_mp4.is_file())
        self.assertTrue(Path(outputs["multicam_sync"]).is_file())
        self.assertTrue(Path(outputs["multicam_plan"]).is_file())
        self.assertTrue(Path(outputs["review_html"]).is_file())
        self.assertTrue(Path(outputs["handoff"]).is_file())
        self.assertTrue(Path(outputs["compatibility_report"]).is_file())

        nle_dir = Path(outputs["nle_out_dir"])
        self.assertTrue((nle_dir / "project.otio").is_file())
        self.assertTrue((nle_dir / "project.xml").is_file())
        self.assertTrue((nle_dir / "jianying_draft" / "draft_content.json").is_file())

        # 一键成片同样严格零相机脏音污染且标记 picture_locked=True
        for cam_id, freq_hz in CONTAMINATION_FREQS_HZ.items():
            self.assertLess(measure_tone_energy_ratio(out_mp4, freq_hz), 0.005, f"oneshot 泄漏 {cam_id}")
        handoff_obj = json.loads(Path(outputs["handoff"]).read_text(encoding="utf-8"))
        self.assertTrue(handoff_obj["x_multicam"]["picture_locked"])

    def test_manifest_sync_preserve_locks_and_edit_sha_guard(self) -> None:
        sub = self.root / "manifest_and_locks"
        sub.mkdir(parents=True, exist_ok=True)
        cam_a = self.truth["cameras"]["cam_a"]["clips"][0]["path"]
        cam_b = self.truth["cameras"]["cam_b"]["clips"][0]["path"]
        cam_c = self.truth["cameras"]["cam_c"]["clips"][0]["path"]
        master_mix = self.truth["audio"]["master_mix"]

        session_manifest = sub / "session.json"
        session_manifest.write_text(
            json.dumps(
                {
                    "project_id": "manifest_mc",
                    "angles": [
                        {"camera_id": "cam_a", "role": "host", "clip_paths": [cam_a]},
                        {"camera_id": "cam_b", "role": "guest", "clip_paths": [cam_b]},
                        {"camera_id": "cam_c", "role": "wide", "clip_paths": [cam_c]},
                    ],
                    "master_audio": master_mix,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

        sync_out_path = sub / "multicam_sync.json"
        rc, sync_res, _ = _run_cli_json(
            [
                "multicam",
                "sync",
                "--manifest",
                str(session_manifest),
                "--out",
                str(sync_out_path),
                "--json",
            ]
        )
        self.assertEqual(rc, 0, msg=sync_res)
        self.assertEqual(sync_res["results"][0]["topology"], "mixed_audio")

        plan_path = sub / "multicam_plan.json"
        rc, plan_res, _ = _run_cli_json(
            ["multicam", "plan", str(sync_out_path), "--out", str(plan_path), "--json"]
        )
        self.assertEqual(rc, 0, msg=plan_res)

        # cam_b 晚开机 1200ms，尝试在 [200, 1000) 强制切 cam_b 必须被机位可用性护栏拒绝
        rc_nocov, nocov_res, _ = _run_cli_json(
            [
                "multicam",
                "lock",
                str(plan_path),
                "--from-ms",
                "200",
                "--to-ms",
                "1000",
                "--cam",
                "cam_b",
                "--json",
            ]
        )
        self.assertEqual(rc_nocov, 1)
        self.assertFalse(nocov_res["ok"])

        # 用 lock 别名锁定有完整素材覆盖的区间 [2000, 5000) 为 cam_b
        rc, lock_res, _ = _run_cli_json(
            [
                "multicam",
                "lock",
                str(plan_path),
                "--from-ms",
                "2000",
                "--to-ms",
                "5000",
                "--cam",
                "cam_b",
                "--json",
            ]
        )
        self.assertEqual(rc, 0, msg=lock_res)
        self.assertTrue(lock_res["ok"])

        # 错误的 --expect-edit-sha 必须报错拦截
        rc_bad_sha, bad_sha_res, _ = _run_cli_json(
            [
                "multicam",
                "override",
                str(plan_path),
                "--from-ms",
                "2000",
                "--to-ms",
                "5000",
                "--cam",
                "cam_a",
                "--expect-edit-sha",
                "deadbeef0000",
                "--json",
            ]
        )
        self.assertEqual(rc_bad_sha, 1)
        self.assertFalse(bad_sha_res["ok"])

        # 带 --preserve-locks 重生成计划必须保留人工锁定区间
        rc_replan, replan_res, _ = _run_cli_json(
            [
                "multicam",
                "plan",
                str(sync_out_path),
                "--preserve-locks",
                "--out",
                str(plan_path),
                "--json",
            ]
        )
        self.assertEqual(rc_replan, 0, msg=replan_res)
        replan_data = json.loads(plan_path.read_text(encoding="utf-8"))
        self.assertTrue(
            any(
                sh["camera_id"] == "cam_b"
                and sh["locked_by_human"]
                and sh["output_start_ms"] <= 2000
                and sh["output_end_ms"] >= 5000
                for sh in replan_data["shots"]
            ),
            f"--preserve-locks 未保留人工锁镜：{replan_data['shots']}",
        )

    def test_override_from_file_recompiles_pieces_and_honors_plan_revision(self) -> None:
        sub = self.root / "override_from_file"
        sub.mkdir(parents=True, exist_ok=True)
        cam_a = self.truth["cameras"]["cam_a"]["clips"][0]["path"]
        cam_b = self.truth["cameras"]["cam_b"]["clips"][0]["path"]
        cam_c = self.truth["cameras"]["cam_c"]["clips"][0]["path"]
        mic_host = self.truth["audio"]["mic_host"]
        mic_guest = self.truth["audio"]["mic_guest"]

        sync_path = sub / "multicam_sync.json"
        rc, sync_out, _ = _run_cli_json(
            [
                "multicam",
                "sync",
                "--cam",
                f"cam_a:host={cam_a}",
                "--cam",
                f"cam_b:guest={cam_b}",
                "--cam",
                f"cam_c:wide={cam_c}",
                "--audio-iso",
                f"host={mic_host}",
                "--audio-iso",
                f"guest={mic_guest}",
                "--project",
                "ov_file_mc",
                "--out",
                str(sync_path),
                "--json",
            ]
        )
        self.assertEqual(rc, 0, msg=sync_out)
        sync_data = json.loads(sync_path.read_text(encoding="utf-8"))
        clip_ids_by_cam = {
            a["camera_id"]: {c["clip_id"] for c in a["clips"]}
            for a in sync_data["angles"]
        }

        plan_path = sub / "multicam_plan.json"
        rc, plan_out, _ = _run_cli_json(
            ["multicam", "plan", str(sync_path), "--out", str(plan_path), "--json"]
        )
        self.assertEqual(rc, 0, msg=plan_out)
        plan_before = json.loads(plan_path.read_text(encoding="utf-8"))
        rev_before = int(plan_before.get("plan_revision", plan_before["revision"]))

        # 构造 review_html 导出的 talkcut.multicam_overrides/v1 补丁，覆写两段镜头（改换为不同机位）
        # cam_b 晚开机 1200ms，因此选取 [2000, 5000) -> cam_b 与 [6000, 9000) -> cam_a（均保证有覆盖）
        overrides_path = sub / "multicam_overrides.json"
        overrides_patch = {
            "schema_version": "talkcut.multicam_overrides/v1",
            "project_id": plan_before["project_id"],
            "cut_name": plan_before["cut_name"],
            "base_edit_sha256": plan_before["edit_sha256"],
            "overrides": [
                {
                    "output_start_ms": 2000,
                    "output_end_ms": 5000,
                    "camera_id": "cam_b",
                    "locked_by_human": True,
                },
                {
                    "output_start_ms": 6000,
                    "output_end_ms": 9000,
                    "camera_id": "cam_a",
                    "locked_by_human": True,
                },
            ],
        }
        overrides_path.write_text(json.dumps(overrides_patch, ensure_ascii=False, indent=2), encoding="utf-8")

        # 错误的 --expect-plan-revision 必须拦截
        rc_bad_rev, bad_rev_out, _ = _run_cli_json(
            [
                "multicam",
                "override",
                str(plan_path),
                "--from-file",
                str(overrides_path),
                "--expect-plan-revision",
                str(rev_before + 99),
                "--json",
            ]
        )
        self.assertEqual(rc_bad_rev, 1)
        self.assertFalse(bad_rev_out["ok"])

        # 正确的 --expect-plan-revision + --from-file 必须批量应用并真正重编 pieces[]
        rc_ok, ok_out, _ = _run_cli_json(
            [
                "multicam",
                "override",
                str(plan_path),
                "--from-file",
                str(overrides_path),
                "--expect-plan-revision",
                str(rev_before),
                "--json",
            ]
        )
        self.assertEqual(rc_ok, 0, msg=ok_out)
        self.assertTrue(ok_out["ok"])
        self.assertEqual(ok_out["results"][0]["applied_overrides_count"], 2)

        plan_after = json.loads(plan_path.read_text(encoding="utf-8"))
        self.assertEqual(validate_contract(plan_after, SCHEMA_MULTICAM_PLAN), [])
        self.assertGreater(int(plan_after.get("plan_revision", plan_after["revision"])), rev_before)

        # 验证两段被覆写的镜头不但 camera_id 更新且锁镜，其底层 pieces[].clip_id 也真实重编为对应目标机位的素材！
        shot_b = next(
            sh for sh in plan_after["shots"]
            if sh["output_start_ms"] == 2000 and sh["output_end_ms"] == 5000
        )
        self.assertEqual(shot_b["camera_id"], "cam_b")
        self.assertTrue(shot_b["locked_by_human"])
        self.assertTrue(
            all(p["clip_id"] in clip_ids_by_cam["cam_b"] for p in shot_b["pieces"]),
            f"cam_b 覆写后 pieces 未重编：{shot_b['pieces']}",
        )

        shot_a = next(
            sh for sh in plan_after["shots"]
            if sh["output_start_ms"] == 6000 and sh["output_end_ms"] == 9000
        )
        self.assertEqual(shot_a["camera_id"], "cam_a")
        self.assertTrue(shot_a["locked_by_human"])
        self.assertTrue(
            all(p["clip_id"] in clip_ids_by_cam["cam_a"] for p in shot_a["pieces"]),
            f"cam_a 覆写后 pieces 未重编：{shot_a['pieces']}",
        )

    def test_polish_orchestrator_honors_picture_locked_handoff(self) -> None:
        sub = self.root / "polish_picture_locked"
        sub.mkdir(parents=True, exist_ok=True)
        brands_dir = sub / "brands"
        brands_dir.mkdir(parents=True, exist_ok=True)

        # 配置强制开启 interview_auto_camera=True 的品牌，确保非锁版时会真实激活 light-director
        brand = default_brand_profile("mc-auto-cam")
        brand["camera"]["interview_auto_camera"] = True
        brand["camera"]["interview_default_tier"] = "light-director"
        save_brand_profile(brand, brands_dir=brands_dir, confirm=True)

        src_video = Path(self.truth["cameras"]["cam_a"]["clips"][0]["path"]).resolve()
        two_speakers = [
            {"speaker_id": "host", "label": "Host", "total_ms": 10000, "ratio": 0.5},
            {"speaker_id": "guest", "label": "Guest", "total_ms": 10000, "ratio": 0.5},
        ]

        def _write_handoff_dir(dirname: str, *, picture_locked: bool) -> Path:
            proj_dir = sub / dirname
            proj_dir.mkdir(parents=True, exist_ok=True)
            vid_copy = proj_dir / "edited.mp4"
            shutil.copy2(src_video, vid_copy)
            ho: dict = {
                "schema_version": SCHEMA_HANDOFF,
                "mode": "from_talkcut",
                "project_id": f"proj-{dirname}",
                "cut_name": "main",
                "source": {"path": str(vid_copy), "duration_ms": 20000, "width": 640, "height": 360, "fps": 25.0},
                "edited": {"video_rel_path": "edited.mp4", "duration_ms": 20000, "width": 640, "height": 360, "fps": 25.0},
                "pacing": {"speed": 1.0},
                "speakers": two_speakers,
                "segments": [
                    {"id": "s1", "start_ms": 0, "end_ms": 10000, "speaker_id": "host", "text": "主持人发言"},
                    {"id": "s2", "start_ms": 10000, "end_ms": 20000, "speaker_id": "guest", "text": "嘉宾发言"},
                ],
                "cuts_ms": [],
                "cuts": [],
                "qc": {
                    "machine_qc": {"status": "pass"},
                    "semantic_review": {"status": "pass"},
                    "copy_confirmation": {"status": "pending"},
                    "human_review": {"status": "pending"},
                },
            }
            if picture_locked:
                ho["x_multicam"] = {"picture_locked": True, "shot_count": 4}
            self.assertEqual(validate_contract(ho, SCHEMA_HANDOFF), [])
            ho_path = proj_dir / "handoff.json"
            ho_path.write_text(json.dumps(ho, ensure_ascii=False, indent=2), encoding="utf-8")
            return ho_path

        orch = PolishOrchestrator()

        # 1) 对照组：未设 picture_locked -> PolishOrchestrator.init_project 必须自动激活 light-director
        ho_unlocked = _write_handoff_dir("unlocked", picture_locked=False)
        init_unlocked = orch.init_project(
            ho_unlocked,
            aspect="9:16",
            framing="auto",
            brand="mc-auto-cam",
            brands_dir=brands_dir,
        )
        self.assertTrue(init_unlocked["framing_recommendation"]["auto_activated"])
        self.assertEqual(init_unlocked["framing_recommendation"]["selected_tier"], "light-director")
        self.assertIsNotNone(init_unlocked["camera_plan_path"])

        # 2) 实验组：x_multicam.picture_locked=True -> PolishOrchestrator.init_project 与 pe polish init 均跳过虚拟切镜
        ho_locked = _write_handoff_dir("locked", picture_locked=True)
        init_locked = orch.init_project(
            ho_locked,
            aspect="9:16",
            framing="auto",
            brand="mc-auto-cam",
            brands_dir=brands_dir,
        )
        rec_locked = init_locked["framing_recommendation"]
        self.assertTrue(rec_locked["picture_locked"])
        self.assertFalse(rec_locked["recommend"])
        self.assertFalse(rec_locked["auto_activated"])
        self.assertEqual(rec_locked["selected_tier"], "center")
        self.assertIsNone(init_locked["camera_plan_path"])

        # 3) 通过 `pe polish init --json` CLI 真实路径验证
        cli_locked = _write_handoff_dir("locked_cli", picture_locked=True)
        rc_pi, pi_out, _ = _run_cli_json(
            [
                "polish",
                "init",
                str(cli_locked),
                "--aspect",
                "9:16",
                "--framing",
                "auto",
                "--brand",
                "mc-auto-cam",
                "--brands-dir",
                str(brands_dir),
                "--json",
            ]
        )
        self.assertEqual(rc_pi, 0, msg=pi_out)
        cli_rec = pi_out["results"][0]["framing_recommendation"]
        self.assertTrue(cli_rec["picture_locked"])
        self.assertEqual(cli_rec["selected_tier"], "center")
        self.assertIsNone(pi_out["results"][0]["camera_plan_path"])

        # 4) 验证 PolishOrchestrator.render 同样透传 handoff=ctx.handoff，绝不退回 light-director
        render_res = orch.render(
            ho_locked,
            aspect="9:16",
            framing="auto",
            brand="mc-auto-cam",
            brands_dir=brands_dir,
            visual_only=True,
            allow_unconfirmed_copy=True,
            dry_run=True,
        )
        self.assertEqual(render_res["manifest"]["pipeline_config"]["framing_tier"], "center")
        cam_plan_path = ho_locked.parent / "polish" / render_res["manifest"]["inputs"]["camera_plan_rel_path"]
        cam_plan = json.loads(cam_plan_path.read_text(encoding="utf-8"))
        self.assertEqual(cam_plan["tier"], "center")


if __name__ == "__main__":
    unittest.main()
