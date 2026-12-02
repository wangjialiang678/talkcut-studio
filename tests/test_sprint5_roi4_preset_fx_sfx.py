"""Sprint 5 Wave 1 ROI #4 回归测试：
1. A9 声明式 emphasis_presets 严格校验（null/<=0、未定义引用、event_kind 与执行器对齐）；
2. A8 插件侧：显式 params["multicam_plan"]、禁止相机名子串瞎猜、防开场叠卡（>=150ms 间隙）、720×1280 自适应缩放与 Visual QC 通过；
3. A7 插件侧：S4 lowerThird 的 title/org/en_name/badge 同步渲染，不被残留旧 title_lines 遮盖；
4. P2 SFX 峰点对齐（round(stop_ms * 0.78) / impact_offset_ms，误差 <= 33ms）与旧版 v1 开场普通 popIn 隔离。
"""

from __future__ import annotations

import copy
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from cutpoint_lab.contracts import SCHEMA_OVERLAY_SPEC, SCHEMA_SFX_PLAN, SCHEMA_SFX_PLAN_V2, validate_contract
from cutpoint_lab.style_pack import (
    StylePackValidationError,
    load_style_pack,
    resolve_effective_plan,
    validate_style_pack,
)


def _load_module(mod_name: str, rel_path: str) -> Any:
    path = ROOT / rel_path
    plugin_dir = str(path.parent)
    if plugin_dir not in sys.path:
        sys.path.insert(0, plugin_dir)
    spec = importlib.util.spec_from_file_location(mod_name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


AUTO_SPEC = _load_module("s5_roi4_auto_spec", "plugins/overlay_bridge/auto_spec.py")
SPEC_COMPILER = _load_module("s5_roi4_spec_compiler", "plugins/overlay_bridge/spec_compiler.py")
HF_ADAPTER = _load_module("s5_roi4_hf_adapter", "plugins/overlay_bridge/hyperframes_adapter.py")
OV_WORKER = _load_module("s5_roi4_ov_worker", "plugins/overlay_bridge/worker.py")
VISUAL_QC = _load_module("s5_roi4_visual_qc", "plugins/overlay_bridge/visual_qc.py")
SFX_PLANNER = _load_module("s5_roi4_sfx_planner", "plugins/sfx_engine/planner.py")


def _base_interview_handoff(*, width: int = 1080, height: int = 1920, body_start_ms: int = 17600) -> dict[str, Any]:
    return {
        "schema_version": "talkcut.handoff/v1",
        "project_id": "s5-roi4-demo",
        "cut_name": "roi4_test",
        "source": {"width": width, "height": height, "fps": 30.0, "duration_ms": 120000},
        "edited": {"width": width, "height": height, "fps": 30.0, "duration_ms": 120000},
        "theme": {"title": "AI 时代核心能力", "subtitle": "访谈精华"},
        "speakers": [
            {
                "speaker_id": "0",
                "name": "王佳梁",
                "en_name": "MICHAEL WANG",
                "role": "guest",
                "title": "前纽交所上市公司 CEO · 超脑 AI 孵化器创始人",
            },
            {
                "speaker_id": "1",
                "name": "大树",
                "en_name": "DASHU",
                "role": "host",
                "title": "资深科技访谈主持人 · 播客主理人",
            },
        ],
        "chapters": [
            {"chapter_id": "ch_00", "index": 0, "short_title": "开场悬念", "start_ms": 0, "end_ms": body_start_ms},
            {"chapter_id": "ch_01", "index": 1, "short_title": "核心重构", "start_ms": body_start_ms, "end_ms": 70000},
            {"chapter_id": "ch_02", "index": 2, "short_title": "长期壁垒", "start_ms": 70000, "end_ms": 120000},
        ],
        "segments": [
            {"start_ms": 400, "end_ms": 3500, "speaker_id": "0", "text": "23年初两条预言现在全应验了"},
            {"start_ms": 4200, "end_ms": 6900, "speaker_id": "0", "text": "23年初我的第一个判断，孩子不用读大学了"},
            {"start_ms": body_start_ms, "end_ms": body_start_ms + 3600, "speaker_id": "0", "text": "当时很多人觉得我是在危言耸听"},
            {"start_ms": body_start_ms + 3800, "end_ms": body_start_ms + 11000, "speaker_id": "1", "text": "这个判断在家长圈引发了巨大震动"},
            {"start_ms": 72000, "end_ms": 79000, "speaker_id": "0", "text": "传统应试体系正在全面失灵"},
        ],
    }


class TestSprint5Roi4PresetFxSfx(unittest.TestCase):
    # ------------------------------------------------------------------
    # 1. A9: emphasis_presets 严格校验与执行器对齐
    # ------------------------------------------------------------------
    def test_a9_style_pack_rejects_null_or_nonpositive_duration_s_with_field_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pack = load_style_pack("signature-interview-v1", user_packs_dir=Path(tmp))

            # 1) 显式 duration_s: null 必须在校验与载入阶段即报错
            bad_null = copy.deepcopy(pack)
            bad_null["pack_id"] = "bad-null-duration"
            bad_null["defaults"]["overlay"]["emphasis_presets"]["gold-seal-slam"]["duration_s"] = None
            errs = validate_style_pack(bad_null)
            self.assertTrue(
                any("defaults.overlay.emphasis_presets.gold-seal-slam.duration_s" in e for e in errs),
                msg=f"未报到具体字段路径: {errs}",
            )

            # 2) duration_s <= 0 必须报错
            bad_zero = copy.deepcopy(pack)
            bad_zero["pack_id"] = "bad-zero-duration"
            bad_zero["defaults"]["overlay"]["emphasis_presets"]["gold-seal-slam"]["duration_s"] = 0
            errs_zero = validate_style_pack(bad_zero)
            self.assertTrue(
                any("defaults.overlay.emphasis_presets.gold-seal-slam.duration_s" in e for e in errs_zero),
                msg=f"duration_s=0 未报具体字段路径: {errs_zero}",
            )

            # 3) 写入用户目录后 load_style_pack 必须抛出 StylePackValidationError
            bad_path = Path(tmp) / "bad-null-duration" / "style_pack.json"
            bad_path.parent.mkdir(parents=True, exist_ok=True)
            bad_path.write_text(json.dumps(bad_null, ensure_ascii=False), encoding="utf-8")
            with self.assertRaises(StylePackValidationError) as ctx:
                load_style_pack("bad-null-duration", user_packs_dir=Path(tmp))
            self.assertIn("duration_s", str(ctx.exception))

            # 4) 执行器 auto_plan_overlay_spec 同样硬拦截（绝不发生 float(None) 崩溃）
            plan = resolve_effective_plan(
                scene="multi-person-interview",
                pack_id="signature-interview-v1",
                user_packs_dir=Path(tmp),
            )
            plan["overlay"]["opening_captions_enabled"] = True
            plan["overlay"]["emphasis_presets"]["gold-seal-slam"]["duration_s"] = None
            with self.assertRaises(ValueError) as run_ctx:
                AUTO_SPEC.auto_plan_overlay_spec(_base_interview_handoff(), effective_plan=plan, aspect="9:16")
            self.assertIn("duration_s", str(run_ctx.exception))

    def test_a9_rejects_undefined_preset_id_and_unimplemented_event_kind(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pack = load_style_pack("signature-interview-v1", user_packs_dir=Path(tmp))

            # 1) opening_hook_presets 引用拼错的未定义 preset ID
            bad_ref = copy.deepcopy(pack)
            bad_ref["pack_id"] = "bad-preset-ref"
            bad_ref["defaults"]["overlay"]["opening_hook_presets"] = ["liuqin-hook-burst", "gold-seal-typo"]
            errs_ref = validate_style_pack(bad_ref)
            self.assertTrue(
                any("defaults.overlay.opening_hook_presets[1]" in e and "gold-seal-typo" in e for e in errs_ref),
                msg=f"未拦截未定义 preset ID: {errs_ref}",
            )

            # 2) auto_overlay_rules 引用未定义 preset ID
            bad_rule_ref = copy.deepcopy(pack)
            bad_rule_ref["pack_id"] = "bad-rule-ref"
            bad_rule_ref["defaults"]["overlay"]["auto_overlay_rules"]["body_keypoint_slam"]["preset"] = "ghost-slam"
            errs_rule = validate_style_pack(bad_rule_ref)
            self.assertTrue(
                any("defaults.overlay.auto_overlay_rules.body_keypoint_slam.preset" in e and "ghost-slam" in e for e in errs_rule),
                msg=f"未拦截规则中未定义 preset ID: {errs_rule}",
            )

            # 3) event_kind: stamp 未被执行器实现，必须在风格包校验即拒绝
            bad_kind = copy.deepcopy(pack)
            bad_kind["pack_id"] = "bad-event-kind"
            bad_kind["defaults"]["overlay"]["emphasis_presets"]["gold-seal-slam"]["event_kind"] = "stamp"
            errs_kind = validate_style_pack(bad_kind)
            self.assertTrue(
                any("defaults.overlay.emphasis_presets.gold-seal-slam.event_kind" in e for e in errs_kind),
                msg=f"未拦截非法 event_kind=stamp: {errs_kind}",
            )

            # 4) auto_spec 执行器对未定义 preset ID 与非法 event_kind 均显式抛错，绝不静默回退
            plan_bad_ref = resolve_effective_plan(
                scene="multi-person-interview",
                pack_id="signature-interview-v1",
                user_packs_dir=Path(tmp),
            )
            plan_bad_ref["overlay"]["opening_captions_enabled"] = True
            plan_bad_ref["overlay"]["opening_hook_presets"] = ["liuqin-hook-burst", "gold-seal-typo"]
            with self.assertRaises(ValueError) as ctx_ref:
                AUTO_SPEC.auto_plan_overlay_spec(_base_interview_handoff(), effective_plan=plan_bad_ref, aspect="9:16")
            self.assertIn("gold-seal-typo", str(ctx_ref.exception))

            plan_bad_kind = resolve_effective_plan(
                scene="multi-person-interview",
                pack_id="signature-interview-v1",
                user_packs_dir=Path(tmp),
            )
            plan_bad_kind["overlay"]["opening_captions_enabled"] = True
            plan_bad_kind["overlay"]["emphasis_presets"]["gold-seal-slam"]["event_kind"] = "stamp"
            with self.assertRaises(ValueError) as ctx_kind:
                AUTO_SPEC.auto_plan_overlay_spec(_base_interview_handoff(), effective_plan=plan_bad_kind, aspect="9:16")
            self.assertIn("stamp", str(ctx_kind.exception))

    def test_a9_rejects_mismatched_rule_preset_event_kind_codex_counterexample(self) -> None:
        """复现 Codex 终审 A9 反例：body_keypoint_slam.preset 设为 popIn preset 或 opening_hook_pop.preset 设为 slam preset。"""
        with tempfile.TemporaryDirectory() as tmp:
            pack = load_style_pack("signature-interview-v1", user_packs_dir=Path(tmp))

            # 1) Codex 原反例：body_keypoint_slam.preset 设为内置 liuqin-hook-burst (event_kind="popIn")
            bad_body = copy.deepcopy(pack)
            bad_body["pack_id"] = "bad-body-pop-preset"
            bad_body["defaults"]["overlay"]["auto_overlay_rules"]["body_keypoint_slam"]["preset"] = "liuqin-hook-burst"
            errs_body = validate_style_pack(bad_body)
            self.assertTrue(
                any(
                    "defaults.overlay.auto_overlay_rules.body_keypoint_slam.preset" in e
                    and "liuqin-hook-burst" in e
                    and "popIn" in e
                    and "slam" in e
                    for e in errs_body
                ),
                msg=f"未拦截 body_keypoint_slam 引用 popIn preset: {errs_body}",
            )

            # 写入用户目录后 load_style_pack 必须抛出 StylePackValidationError
            bad_path = Path(tmp) / "bad-body-pop-preset" / "style_pack.json"
            bad_path.parent.mkdir(parents=True, exist_ok=True)
            bad_path.write_text(json.dumps(bad_body, ensure_ascii=False), encoding="utf-8")
            with self.assertRaises(StylePackValidationError) as load_ctx:
                load_style_pack("bad-body-pop-preset", user_packs_dir=Path(tmp))
            self.assertIn("body_keypoint_slam.preset", str(load_ctx.exception))

            # 2) opening_hook_pop (event_type="popIn") 引用 gold-seal-slam (event_kind="slam") 同样在校验期拦截
            bad_open = copy.deepcopy(pack)
            bad_open["pack_id"] = "bad-open-slam-preset"
            bad_open["defaults"]["overlay"]["auto_overlay_rules"]["opening_hook_pop"]["preset"] = "gold-seal-slam"
            errs_open = validate_style_pack(bad_open)
            self.assertTrue(
                any(
                    "defaults.overlay.auto_overlay_rules.opening_hook_pop.preset" in e
                    and "gold-seal-slam" in e
                    and "slam" in e
                    and "popIn" in e
                    for e in errs_open
                ),
                msg=f"未拦截 opening_hook_pop 引用 slam preset: {errs_open}",
            )

            # 3) body_keypoint_slam.event_type 改为 popIn 同样被槽位语义拦截
            bad_slot = copy.deepcopy(pack)
            bad_slot["pack_id"] = "bad-body-slot-type"
            bad_slot["defaults"]["overlay"]["auto_overlay_rules"]["body_keypoint_slam"]["event_type"] = "popIn"
            bad_slot["defaults"]["overlay"]["auto_overlay_rules"]["body_keypoint_slam"]["preset"] = "liuqin-hook-burst"
            errs_slot = validate_style_pack(bad_slot)
            self.assertTrue(
                any("defaults.overlay.auto_overlay_rules.body_keypoint_slam.event_type" in e for e in errs_slot),
                msg=f"未拦截 body_keypoint_slam 非法 event_type: {errs_slot}",
            )

            # 4) 执行器 auto_plan_overlay_spec 同样硬拦截（绝不把 popIn preset 塞进硬编码 slam 事件）
            plan_body = resolve_effective_plan(
                scene="multi-person-interview",
                pack_id="signature-interview-v1",
                user_packs_dir=Path(tmp),
            )
            plan_body["overlay"]["opening_captions_enabled"] = True
            plan_body["overlay"]["auto_overlay_rules"]["body_keypoint_slam"]["preset"] = "liuqin-hook-burst"
            with self.assertRaises(ValueError) as ctx_body:
                AUTO_SPEC.auto_plan_overlay_spec(_base_interview_handoff(), effective_plan=plan_body, aspect="9:16")
            self.assertIn("body_keypoint_slam.preset", str(ctx_body.exception))
            self.assertIn("liuqin-hook-burst", str(ctx_body.exception))

            plan_open = resolve_effective_plan(
                scene="multi-person-interview",
                pack_id="signature-interview-v1",
                user_packs_dir=Path(tmp),
            )
            plan_open["overlay"]["opening_captions_enabled"] = True
            plan_open["overlay"]["auto_overlay_rules"]["opening_hook_pop"]["preset"] = "gold-seal-slam"
            with self.assertRaises(ValueError) as ctx_open:
                AUTO_SPEC.auto_plan_overlay_spec(_base_interview_handoff(), effective_plan=plan_open, aspect="9:16")
            self.assertIn("opening_hook_pop.preset", str(ctx_open.exception))
            self.assertIn("gold-seal-slam", str(ctx_open.exception))

    # ------------------------------------------------------------------
    # 2. A8: 首镜 S4 人物约束、防开场叠卡、720p 自适应宽度
    # ------------------------------------------------------------------
    def test_a8_worker_consumes_explicit_multicam_plan_and_forbids_substring_guessing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan = resolve_effective_plan(
                scene="multi-person-interview",
                pack_id="signature-interview-v1",
                user_packs_dir=root / "empty",
            )
            handoff = _base_interview_handoff(body_start_ms=17600)
            # 1) 缺少 speaker_camera_map 且无显式 angle_role / speaker_id 时，
            #    即使相机名包含 "0" ("cam_01") 或 "host"/"guest" 子串，也绝不能靠子串瞎猜人物归属！
            ambiguous_mc = {
                "schema_version": "talkcut.multicam_plan/v1",
                "shots": [
                    {"shot_id": "sh_1", "start_ms": 17600, "end_ms": 26000, "camera_id": "cam_guest_01", "active_speaker_id": "0"},
                    {"shot_id": "sh_2", "start_ms": 26000, "end_ms": 36000, "camera_id": "cam_host_02", "active_speaker_id": "1"},
                ],
            }
            res_ambig, _ = OV_WORKER._handle_action(
                "auto_plan",
                {
                    "handoff": handoff,
                    "effective_plan": plan,
                    "aspect": "9:16",
                    "body_start_ms": 17600,
                    "multicam_plan": ambiguous_mc,
                },
                workdir=root,
            )
            lt_ambig = [e for e in res_ambig["overlay_spec"]["events"] if e["kind"] == "lowerThird"]
            self.assertEqual(lt_ambig, [], f"缺少显式映射时绝不允许靠相机名子串瞎猜挂 S4: {lt_ambig}")

            # 2) 显式提供 angle_role 或 speaker_camera_map 时，params["multicam_plan"] 优先于 handoff 旧计划并精准绑定
            handoff_with_stale = copy.deepcopy(handoff)
            handoff_with_stale["multicam_plan"] = ambiguous_mc
            explicit_mc = {
                "schema_version": "talkcut.multicam_plan/v1",
                "cameras": [
                    {"camera_id": "cam_a", "angle_role": "guest"},
                    {"camera_id": "cam_b", "angle_role": "host"},
                ],
                "shots": [
                    {"shot_id": "sh_1", "start_ms": 17600, "end_ms": 24000, "camera_id": "cam_a", "active_speaker_id": "0"},
                    {"shot_id": "sh_2", "start_ms": 24000, "end_ms": 32000, "camera_id": "cam_b", "active_speaker_id": "1"},
                ],
            }
            res_ok, _ = OV_WORKER._handle_action(
                "auto_plan",
                {
                    "handoff": handoff_with_stale,
                    "effective_plan": plan,
                    "aspect": "9:16",
                    "body_start_ms": 17600,
                    "multicam_plan": explicit_mc,
                },
                workdir=root,
            )
            lt_ok = {e["payload"]["name"]: e for e in res_ok["overlay_spec"]["events"] if e["kind"] == "lowerThird"}
            self.assertEqual(set(lt_ok.keys()), {"王佳梁", "大树"})
            self.assertEqual(lt_ok["王佳梁"]["payload"]["camera_id"], "cam_a")
            self.assertEqual(lt_ok["大树"]["payload"]["camera_id"], "cam_b")

    def test_a8_opening_slam_never_overlaps_body_first_shot_s4_counterexample(self) -> None:
        """复现 Codex 终审 A8 反例：正文从 7000ms 起，开场 slam 试图从 6800ms 或 5200ms 压入正文与 S4 [7250, 9750] 重叠。"""
        with tempfile.TemporaryDirectory() as tmp:
            plan = resolve_effective_plan(
                scene="multi-person-interview",
                pack_id="signature-interview-v1",
                user_packs_dir=Path(tmp),
            )
        plan["overlay"]["opening_captions_enabled"] = True
        handoff = _base_interview_handoff(body_start_ms=7000)
        mc = {
            "schema_version": "talkcut.multicam_plan/v1",
            "speaker_camera_map": {"0": "cam_guest", "1": "cam_host"},
            "shots": [
                {"shot_id": "sh_0", "start_ms": 0, "end_ms": 7000, "camera_id": "cam_guest", "active_speaker_id": "0"},
                {"shot_id": "sh_1", "start_ms": 7000, "end_ms": 12000, "camera_id": "cam_guest", "active_speaker_id": "0"},
                {"shot_id": "sh_2", "start_ms": 12000, "end_ms": 20000, "camera_id": "cam_host", "active_speaker_id": "1"},
            ],
        }

        # 反例 A：第 2 句开场卡 start_ms=6800 距离 body_start_ms=7000 仅 200ms -> 不得强行压入正文
        copy_late = {
            "opening_hooks": [
                {"text": "23年初两条预言", "start_ms": 600, "end_ms": 3000},
                {"text": "孩子不用读大学了", "start_ms": 6800, "end_ms": 7700},
            ]
        }
        spec_late = AUTO_SPEC.auto_plan_overlay_spec(
            handoff,
            effective_plan=plan,
            aspect="9:16",
            copy_sheet=copy_late,
            body_start_ms=7000,
            multicam_plan=mc,
        )
        open_evs_a = [e for e in spec_late["events"] if e.get("section") == "opening"]
        lt_evs_a = [e for e in spec_late["events"] if e["kind"] == "lowerThird"]
        self.assertGreaterEqual(len(lt_evs_a), 1)
        for oev in open_evs_a:
            self.assertLessEqual(oev["end_ms"], 7000 - 150, f"开场卡压入正文边界: {oev}")
            for ltev in lt_evs_a:
                self.assertGreaterEqual(ltev["start_ms"] - oev["end_ms"], 150)

        # 反例 B：第 2 句开场 slam 从 5000ms 起，期望停留 2.4s 到 7400ms -> 必须截停在 <= 6850ms，与 S4 留 >=150ms 间隙
        copy_clamp = {
            "opening_hooks": [
                {"text": "23年初两条预言", "start_ms": 600, "end_ms": 2800},
                {"text": "孩子不用读大学了", "start_ms": 5000, "end_ms": 7400},
            ]
        }
        spec_clamp = AUTO_SPEC.auto_plan_overlay_spec(
            handoff,
            effective_plan=plan,
            aspect="9:16",
            copy_sheet=copy_clamp,
            body_start_ms=7000,
            multicam_plan=mc,
        )
        open_slams = [e for e in spec_clamp["events"] if e.get("section") == "opening" and e["kind"] == "slam"]
        lt_evs_b = [e for e in spec_clamp["events"] if e["kind"] == "lowerThird"]
        self.assertEqual(len(open_slams), 1)
        self.assertLessEqual(open_slams[0]["end_ms"], 7000 - 150)
        for ltev in lt_evs_b:
            self.assertGreaterEqual(
                ltev["start_ms"] - open_slams[0]["end_ms"],
                150,
                f"S4 起始 {ltev['start_ms']} 与开场 slam 结束 {open_slams[0]['end_ms']} 安全间隙不足 150ms",
            )
        qc = VISUAL_QC.run_visual_qc(spec_clamp)
        self.assertEqual(qc["status"], "pass", msg=json.dumps(qc, ensure_ascii=False))

    def test_a8_720p_portrait_and_landscape_adaptive_s4_passes_visual_qc(self) -> None:
        """720×1280 与 1280×720 画幅下，S4 胸口真毛玻璃名牌按比例缩放、严守 x_max<=0.85 且 Visual QC 0 FAIL。"""
        with tempfile.TemporaryDirectory() as tmp:
            plan = resolve_effective_plan(
                scene="multi-person-interview",
                pack_id="signature-interview-v1",
                user_packs_dir=Path(tmp),
            )
        mc = {
            "schema_version": "talkcut.multicam_plan/v1",
            "speaker_camera_map": {"0": "cam_guest", "1": "cam_host"},
            "shots": [
                {"shot_id": "sh_1", "start_ms": 17600, "end_ms": 25000, "camera_id": "cam_guest", "active_speaker_id": "0"},
                {"shot_id": "sh_2", "start_ms": 25000, "end_ms": 34000, "camera_id": "cam_host", "active_speaker_id": "1"},
            ],
        }

        # 720×1280 竖屏（aspect="source"）
        hf_720p = _base_interview_handoff(width=720, height=1280, body_start_ms=17600)
        spec_720 = AUTO_SPEC.auto_plan_overlay_spec(
            hf_720p,
            effective_plan=plan,
            aspect="source",
            body_start_ms=17600,
            multicam_plan=mc,
        )
        self.assertEqual(validate_contract(spec_720, SCHEMA_OVERLAY_SPEC), [])
        self.assertEqual(spec_720["canvas"]["width"], 720)
        self.assertEqual(spec_720["canvas"]["height"], 1280)

        lt_720 = [e for e in spec_720["events"] if e["kind"] == "lowerThird"]
        self.assertEqual(len(lt_720), 2)
        for ev in lt_720:
            x1 = ev["position"]["x"]
            w = ev["size"]["width"]
            x2 = x1 + w
            self.assertLess(w, 720, "720p 下严禁硬编码 w=852")
            self.assertGreaterEqual(x1 / 720.0, 0.05)
            self.assertLessEqual(x2 / 720.0, 0.85, f"720p S4 越出 0.85 安全区: x1={x1}, w={w}, x2={x2}")
            reg = ev.get("frosted_region")
            self.assertIsNotNone(reg)
            self.assertLessEqual(reg["x"] + reg["w"], 720)
            self.assertEqual(reg["x"] % 2, 0)
            self.assertEqual(reg["w"] % 2, 0)

        qc_720 = VISUAL_QC.run_visual_qc(spec_720)
        self.assertEqual(qc_720["status"], "pass", msg=json.dumps(qc_720, ensure_ascii=False))

        # 1280×720 横屏
        hf_land = _base_interview_handoff(width=1280, height=720, body_start_ms=17600)
        spec_land = AUTO_SPEC.auto_plan_overlay_spec(
            hf_land,
            effective_plan=plan,
            aspect="source",
            body_start_ms=17600,
            multicam_plan=mc,
        )
        lt_land = [e for e in spec_land["events"] if e["kind"] == "lowerThird"]
        self.assertEqual(len(lt_land), 2)
        for ev in lt_land:
            self.assertLess(ev["size"]["width"], 760)
            self.assertLessEqual(ev["position"]["x"] + ev["size"]["width"], 1280)
        qc_land = VISUAL_QC.run_visual_qc(spec_land)
        self.assertEqual(qc_land["status"], "pass", msg=json.dumps(qc_land, ensure_ascii=False))

    # ------------------------------------------------------------------
    # 3. A7 插件侧：S4 title_lines / en_name / badge 同步
    # ------------------------------------------------------------------
    def test_a7_s4_title_org_en_name_badge_override_stale_title_lines(self) -> None:
        raw_spec = {
            "schema_version": SCHEMA_OVERLAY_SPEC,
            "project_id": "s5-a7-sync",
            "cut_name": "default",
            "canvas": {"width": 1080, "height": 1920, "fps": 30.0, "duration_ms": 30000},
            "backend": {"preferred": "hyperframes"},
            "events": [
                {
                    "event_id": "ov_lt_01",
                    "kind": "lowerThird",
                    "start_ms": 2000,
                    "end_ms": 7500,
                    "payload": {
                        "name": "王佳梁",
                        "en_name": "MICHAEL WANG UPDATED",
                        "badge": "联合创始人",
                        "title": "新职务 · 首席架构师",
                        "org": "超脑研究院",
                        "title_lines": ["旧职务 CEO", "旧机构名称"],
                        "frosted_backdrop": True,
                        "craft_style": "s4_glass",
                    },
                }
            ],
        }

        # 1) spec_compiler 规范化即同步 title_lines 与 role_badge / en_name
        compiled = SPEC_COMPILER.compile_overlay_spec(raw_spec, backend_name="hyperframes")
        ev = compiled["spec"]["events"][0]
        self.assertEqual(ev["payload"]["title_lines"], ["新职务 · 首席架构师", "超脑研究院"])
        self.assertEqual(ev["payload"]["en_name"], "MICHAEL WANG UPDATED")
        self.assertEqual(ev["payload"]["role_badge"], "联合创始人")

        # 2) 即使绕过 spec_compiler 直接送入 hyperframes_adapter，HTML 中也不得再优先使用旧 title_lines
        direct_win = {
            "window_id": "win_direct",
            "start_ms": 1900,
            "end_ms": 7600,
            "duration_ms": 5700,
            "local_events": [
                {
                    **raw_spec["events"][0],
                    "start_ms": 100,
                    "end_ms": 5600,
                }
            ],
        }
        html = HF_ADAPTER.compile_window_to_html(direct_win, raw_spec["canvas"], {})
        self.assertIn("derivedLines", html)
        self.assertIn("新职务 · 首席架构师", html)
        self.assertIn("超脑研究院", html)
        self.assertIn("MICHAEL WANG UPDATED", html)
        self.assertIn("联合创始人", html)

        # 3) 显式锁定自定义分行（title_lines_locked=True）时保留自定义 title_lines
        locked_spec = copy.deepcopy(raw_spec)
        locked_spec["events"][0]["payload"]["title_lines_locked"] = True
        compiled_locked = SPEC_COMPILER.compile_overlay_spec(locked_spec, backend_name="hyperframes")
        self.assertEqual(
            compiled_locked["spec"]["events"][0]["payload"]["title_lines"],
            ["旧职务 CEO", "旧机构名称"],
        )

    # ------------------------------------------------------------------
    # 4. P2: SFX 峰点对齐与旧 v1 隔离
    # ------------------------------------------------------------------
    def test_p2_gold_seal_slam_sfx_peak_aligns_with_visual_impact_within_one_frame(self) -> None:
        handoff = _base_interview_handoff(body_start_ms=10000)
        ov_spec = {
            "schema_version": SCHEMA_OVERLAY_SPEC,
            "project_id": "s5-p2-peak",
            "cut_name": "default",
            "canvas": {"width": 1080, "height": 1920, "fps": 30.0, "duration_ms": 60000},
            "backend": {"preferred": "hyperframes"},
            "events": [
                {
                    "event_id": "ov_slam_default_170",
                    "kind": "slam",
                    "section": "body",
                    "start_ms": 15000,
                    "end_ms": 17400,
                    "payload": {"text": "默认节奏", "emphasis_preset": "gold-seal-slam", "stop_ms": 170},
                },
                {
                    "event_id": "ov_slam_custom_400",
                    "kind": "slam",
                    "section": "body",
                    "start_ms": 25000,
                    "end_ms": 27400,
                    "payload": {"text": "自定义节奏", "emphasis_preset": "gold-seal-slam", "stop_ms": 400},
                },
                {
                    "event_id": "ov_slam_explicit_imp",
                    "kind": "slam",
                    "section": "body",
                    "start_ms": 35000,
                    "end_ms": 37400,
                    "payload": {
                        "text": "显式击点",
                        "emphasis_preset": "gold-seal-slam",
                        "stop_ms": 400,
                        "impact_offset_ms": 260,
                    },
                },
            ],
        }
        sfx_plan = SFX_PLANNER.build_sfx_plan(
            handoff,
            overlay_spec=ov_spec,
            density="standard",
            schema_version=SCHEMA_SFX_PLAN_V2,
        )
        self.assertEqual(validate_contract(sfx_plan, SCHEMA_SFX_PLAN_V2), [])
        by_ref = {str(e["trigger_ref_id"]): e for e in sfx_plan["events"]}

        expected_cases = [
            ("ov_slam_default_170", 15000, round(170 * 0.78)),
            ("ov_slam_custom_400", 25000, round(400 * 0.78)),
            ("ov_slam_explicit_imp", 35000, 260),
        ]
        for ref_id, ev_start, exp_impact_offset in expected_cases:
            visual_hit_ms = ev_start + exp_impact_offset
            for layer_ref in (ref_id, f"{ref_id}__sub"):
                self.assertIn(layer_ref, by_ref)
                ev = by_ref[layer_ref]
                audio_peak_ms = int(ev["play_at_ms"]) + int(ev["envelope"]["t_hit_ms"])
                self.assertLessEqual(
                    abs(audio_peak_ms - visual_hit_ms),
                    33,
                    f"{layer_ref} 音峰 {audio_peak_ms}ms 与视觉落点 {visual_hit_ms}ms 误差超 1 帧 (33ms)",
                )

    def test_p2_legacy_v1_opening_popin_not_upgraded_to_dual_layer_or_vad_exempt(self) -> None:
        handoff = {
            "schema_version": "talkcut.handoff/v1",
            "project_id": "s5-p2-v1",
            "cut_name": "default",
            "edited": {"width": 1080, "height": 1920, "fps": 30.0, "duration_ms": 30000},
            "segments": [
                {"start_ms": 0, "end_ms": 12000, "text": "整段持续密集人声发言"},
            ],
            "chapters": [{"id": "ch_0", "start_ms": 0, "end_ms": 15000, "title": "开场"}],
        }
        ov_spec = {
            "schema_version": SCHEMA_OVERLAY_SPEC,
            "project_id": "s5-p2-v1",
            "cut_name": "default",
            "canvas": {"width": 1080, "height": 1920, "fps": 30.0, "duration_ms": 30000},
            "backend": {"preferred": "hyperframes"},
            "events": [
                # 普通旧版开场 popIn：仅带 section="opening"，无旗舰 preset / role / craft_style / impact_sfx
                {
                    "event_id": "ov_legacy_open_pop",
                    "kind": "popIn",
                    "section": "opening",
                    "start_ms": 2000,
                    "end_ms": 4000,
                    "payload": {"text": "普通开场弹字"},
                },
                # 显式旗舰 preset 的开场 popIn：应正常走双层 + vad_exempt
                {
                    "event_id": "ov_flagship_open_pop",
                    "kind": "popIn",
                    "section": "opening",
                    "start_ms": 7000,
                    "end_ms": 9000,
                    "payload": {"text": "旗舰开场大花字", "emphasis_preset": "liuqin-hook-burst"},
                },
            ],
        }
        sfx_plan = SFX_PLANNER.build_sfx_plan(
            handoff,
            overlay_spec=ov_spec,
            density="standard",
        )
        self.assertEqual(validate_contract(sfx_plan, SCHEMA_SFX_PLAN), [])
        by_ref = {str(e["trigger_ref_id"]): e for e in sfx_plan["events"]}

        # 旧版普通开场 popIn：单层 pop_bright，无 __sub 辅音，vad_exempt=False 且在人声段被 VAD 压低 3dB
        self.assertIn("ov_legacy_open_pop", by_ref)
        self.assertNotIn("ov_legacy_open_pop__sub", by_ref)
        leg = by_ref["ov_legacy_open_pop"]
        self.assertEqual(leg["category"], "pop_bright")
        self.assertFalse(leg["vad_exempt"])
        self.assertTrue(leg["vad_ducked"])
        self.assertAlmostEqual(leg["envelope"]["gain_db"], -21.0, places=2)

        # 旗舰 liuqin-hook-burst：双层 whoosh_fast + impact_sub，均 vad_exempt=True
        self.assertIn("ov_flagship_open_pop", by_ref)
        self.assertIn("ov_flagship_open_pop__sub", by_ref)
        self.assertEqual(by_ref["ov_flagship_open_pop"]["category"], "whoosh_fast")
        self.assertTrue(by_ref["ov_flagship_open_pop"]["vad_exempt"])
        self.assertFalse(by_ref["ov_flagship_open_pop"]["vad_ducked"])
        self.assertEqual(by_ref["ov_flagship_open_pop__sub"]["category"], "impact_sub")
        self.assertTrue(by_ref["ov_flagship_open_pop__sub"]["vad_exempt"])


if __name__ == "__main__":
    unittest.main()
