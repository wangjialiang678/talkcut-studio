"""Sprint 4 支线 B 定向快测：
1. 2 套声明式重点强调动效形态模板（liuqin-hook-burst + gold-seal-slam）与 opening_hook_presets 组合；
2. Gate 2 改字高亮自动重算（copy_sheet + auto_spec + spec_compiler + hyperframes_adapter 四重兜底防纯白）；
3. 王佳梁名牌正片首镜自适应立即亮相（>=2.6s 即弹，严绑单镜头不跨切、不张冠李戴、9:16 零叠字幕）；
4. 刘擎标尺震撼音效（vad_exempt、whoosh_fast -160ms + impact_sub、stamp_thud + impact_sub、真峰值 <= -1.0 dBTP）。
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from cutpoint_lab.contracts import (
    SCHEMA_OVERLAY_SPEC,
    SCHEMA_SFX_PLAN_V2,
    SCHEMA_STYLE_PACK,
    atomic_write_json,
    read_json,
    validate_contract,
)
from cutpoint_lab.polish.copy_sheet import (
    COPY_STATUS_CONFIRMED,
    COPY_STATUS_PENDING,
    apply_copy_sheet,
    ensure_valid_highlights as copy_ensure_valid_highlights,
    export_copy_sheet,
)
from cutpoint_lab.style_pack import (
    BUILTIN_EMPHASIS_PRESETS,
    get_emphasis_presets,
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


AUTO_SPEC = _load_module("s4_auto_spec", "plugins/overlay_bridge/auto_spec.py")
SPEC_COMPILER = _load_module("s4_spec_compiler", "plugins/overlay_bridge/spec_compiler.py")
HF_ADAPTER = _load_module("s4_hf_adapter", "plugins/overlay_bridge/hyperframes_adapter.py")
OV_WORKER = _load_module("s4_ov_worker", "plugins/overlay_bridge/worker.py")
VISUAL_QC = _load_module("s4_visual_qc", "plugins/overlay_bridge/visual_qc.py")
SFX_PLANNER = _load_module("s4_sfx_planner", "plugins/sfx_engine/planner.py")
SFX_MIXER = _load_module("s4_sfx_mixer", "plugins/sfx_engine/mixer.py")


def _wang_dashu_handoff() -> dict[str, Any]:
    return {
        "schema_version": "talkcut.handoff/v1",
        "project_id": "s4-wang-dashu-demo",
        "cut_name": "flagship_9_16",
        "source": {"width": 1920, "height": 1080, "fps": 30.0, "duration_ms": 180000},
        "edited": {"width": 1080, "height": 1920, "fps": 30.0, "duration_ms": 180000},
        "theme": {"title": "AI时代孩子还用读大学吗", "subtitle": "大树对话王佳梁"},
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
            {"chapter_id": "ch_00", "index": 0, "short_title": "开场悬念", "start_ms": 0, "end_ms": 17600},
            {"chapter_id": "ch_01", "index": 1, "short_title": "AI重构教育", "start_ms": 17600, "end_ms": 72000},
            {"chapter_id": "ch_02", "index": 2, "short_title": "大学文凭贬值", "start_ms": 72000, "end_ms": 126000},
            {"chapter_id": "ch_03", "index": 3, "short_title": "终身创造力", "start_ms": 126000, "end_ms": 180000},
        ],
        "segments": [
            {"start_ms": 400, "end_ms": 3800, "speaker_id": "0", "text": "23年初两条预言现在全应验了"},
            {"start_ms": 4400, "end_ms": 9600, "speaker_id": "0", "text": "23年初我的第一个判断，孩子不用读大学了"},
            {"start_ms": 17600, "end_ms": 21200, "speaker_id": "0", "text": "当时很多人觉得我是在危言耸听"},
            {"start_ms": 21400, "end_ms": 29200, "speaker_id": "1", "text": "这个判断在家长圈引发了巨大震动"},
            {"start_ms": 29600, "end_ms": 38000, "speaker_id": "0", "text": "大模型能力进化速度远超常规教育周期"},
            {"start_ms": 38400, "end_ms": 45000, "speaker_id": "0", "text": "AI重构一切的速度远超所有人想象"},
            {"start_ms": 74000, "end_ms": 80000, "speaker_id": "0", "text": "传统应试体系正在全面失灵"},
            {"start_ms": 80500, "end_ms": 88000, "speaker_id": "0", "text": "名校学历不再是护城河"},
            {"start_ms": 130000, "end_ms": 136000, "speaker_id": "0", "text": "面向未来的底层竞争力彻底变了"},
            {"start_ms": 136500, "end_ms": 144000, "speaker_id": "0", "text": "真正稀缺的是独立审美和判断力"},
        ],
    }


def _short_first_shot_multicam_plan() -> dict[str, Any]:
    """复现真实痛点：王佳梁正片第 1 镜 shot#02 仅 17.60–21.32s（总长 3.72s，扣缓冲可用 3.22s < 5.5s），
    紧接着大树 shot#03 21.32–29.40s（8.08s），王佳梁第 2 镜直到 29.40s 才出现。"""
    return {
        "schema_version": "talkcut.multicam_plan/v1",
        "speaker_camera_map": {"0": "cam_guest", "1": "cam_host"},
        "shots": [
            {"shot_id": "shot_00", "start_ms": 0, "end_ms": 11000, "camera_id": "cam_guest", "active_speaker_id": "0"},
            {"shot_id": "shot_01", "start_ms": 11000, "end_ms": 17600, "camera_id": "cam_host", "active_speaker_id": "0"},
            # 王佳梁正片第 1 镜：17.60–21.32s（扣 250ms/250ms 后可用 3.22s >= 2.6s -> 必须首镜立即弹出！）
            {"shot_id": "shot_02", "start_ms": 17600, "end_ms": 21320, "camera_id": "cam_guest", "active_speaker_id": "0"},
            # 大树正片第 1 镜：21.32–29.40s
            {"shot_id": "shot_03", "start_ms": 21320, "end_ms": 29400, "camera_id": "cam_host", "active_speaker_id": "1"},
            # 王佳梁正片第 2 镜：29.40–45.00s（旧逻辑误跳过 shot_02 推迟到这里 29.75s）
            {"shot_id": "shot_04", "start_ms": 29400, "end_ms": 45000, "camera_id": "cam_guest", "active_speaker_id": "0"},
            {"shot_id": "shot_05", "start_ms": 45000, "end_ms": 180000, "camera_id": "cam_guest", "active_speaker_id": "0"},
        ],
    }


class TestSprint4EmphasisPresetsAndLowerThird(unittest.TestCase):
    # ------------------------------------------------------------------
    # 任务 1：2 套声明式 emphasis_presets + opening_hook_presets 组合
    # ------------------------------------------------------------------
    def test_signature_interview_v1_declares_two_emphasis_presets_and_passthrough(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pack = load_style_pack("signature-interview-v1", user_packs_dir=Path(tmp))
            self.assertEqual(validate_style_pack(pack), [])
            self.assertEqual(validate_contract(pack, SCHEMA_STYLE_PACK), [])

            plan = resolve_effective_plan(
                scene="multi-person-interview",
                pack_id="signature-interview-v1",
                user_packs_dir=Path(tmp),
            )
            ov = plan["overlay"]
            self.assertEqual(ov["opening_hook_presets"], ["liuqin-hook-burst", "gold-seal-slam"])
            presets = get_emphasis_presets(plan)
            self.assertIn("liuqin-hook-burst", presets)
            self.assertIn("gold-seal-slam", presets)
            self.assertEqual(set(BUILTIN_EMPHASIS_PRESETS.keys()), {"liuqin-hook-burst", "gold-seal-slam"})

            burst = presets["liuqin-hook-burst"]
            self.assertEqual(burst["event_kind"], "popIn")
            self.assertAlmostEqual(burst["font_scale_ratio"], 1.6)
            self.assertEqual(burst["font_size_9_16"], 144)
            self.assertEqual(burst["font_size_9_16_range"], [136, 152])
            self.assertEqual(burst["font_size_16_9_range"], [104, 118])
            self.assertEqual(burst["y_9_16"], 1080)
            self.assertEqual(burst["y_16_9"], 600)
            self.assertTrue(burst["staggered_diagonal"])
            self.assertEqual(burst["accent_color"], "#2EC9F3")
            self.assertAlmostEqual(burst["start_scale"], 1.35)
            self.assertAlmostEqual(burst["overshoot_scale"], 0.97)
            self.assertEqual(burst["in_ms"], 150)
            self.assertTrue(burst["shimmer_sweep"])
            self.assertTrue(burst["suppress_ass"])

            seal = presets["gold-seal-slam"]
            self.assertEqual(seal["event_kind"], "slam")
            self.assertTrue(seal["double_gold_frame"])
            self.assertAlmostEqual(seal["tilt_deg"], -2.0)
            self.assertAlmostEqual(seal["start_scale"], 1.72)
            self.assertAlmostEqual(seal["overshoot_scale"], 0.95)
            self.assertEqual(seal["stop_ms"], 170)
            self.assertAlmostEqual(seal["duration_s"], 2.4)
            self.assertTrue(seal["lead_in_enabled"])

    def test_auto_plan_applies_opening_combo_presets_and_body_lead_in_text(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plan = resolve_effective_plan(
                scene="multi-person-interview",
                pack_id="signature-interview-v1",
                user_packs_dir=Path(tmp),
            )
        # 此用例验证历史开场重点动效契约，显式开启旧版开场钩子。
        plan["overlay"]["opening_captions_enabled"] = True
        handoff = _wang_dashu_handoff()
        copy_sheet = {
            "opening_hooks": [
                {"text": "23年初两条预言", "start_ms": 600, "end_ms": 3400},
                {"text": "孩子不用读大学了", "lead_in_text": "23年初我的第一个判断", "start_ms": 4800, "end_ms": 7600},
            ]
        }

        for aspect, exp_y, fs_lo, fs_hi in (
            ("9:16", 1080, 136, 152),
            ("16:9", 600, 104, 118),
        ):
            spec = AUTO_SPEC.auto_plan_overlay_spec(
                handoff,
                effective_plan=plan,
                aspect=aspect,
                copy_sheet=copy_sheet,
                body_start_ms=17600,
                multicam_plan=_short_first_shot_multicam_plan(),
            )
            self.assertEqual(validate_contract(spec, SCHEMA_OVERLAY_SPEC), [])
            self.assertTrue(OV_WORKER.spec_requires_museum_craft_html(spec, plan))

            opening_evs = [e for e in spec["events"] if e.get("section") == "opening"]
            self.assertEqual(len(opening_evs), 2, f"{aspect} 开场应按 opening_hook_presets 产出 2 个分层动效")

            # 第 1 句：liuqin-hook-burst
            ev1 = opening_evs[0]
            self.assertEqual(ev1["kind"], "popIn")
            self.assertEqual(ev1["payload"]["emphasis_preset"], "liuqin-hook-burst")
            self.assertEqual(ev1["position"]["y"], exp_y)
            self.assertGreaterEqual(ev1["style"]["font_size"], fs_lo)
            self.assertLessEqual(ev1["style"]["font_size"], fs_hi)
            self.assertEqual(ev1["style"]["stroke_width"], 0)
            self.assertTrue(ev1["payload"]["staggered_diagonal"])
            self.assertTrue(ev1["payload"]["shimmer_sweep"])
            self.assertAlmostEqual(ev1["payload"]["start_scale"], 1.35)
            self.assertAlmostEqual(ev1["payload"]["overshoot_scale"], 0.97)
            self.assertEqual(ev1["payload"]["in_ms"], 150)
            self.assertEqual(ev1["payload"]["highlights"], [{"text": "23年初", "color": "#2EC9F3"}])
            self.assertTrue(ev1["suppress_ass"])

            # 第 2 句：gold-seal-slam + 银白引导句 lead_in_text
            ev2 = opening_evs[1]
            self.assertEqual(ev2["kind"], "slam")
            self.assertEqual(ev2["payload"]["emphasis_preset"], "gold-seal-slam")
            self.assertEqual(ev2["payload"]["text"], "孩子不用读大学了")
            self.assertEqual(ev2["payload"]["lead_in_text"], "23年初我的第一个判断")
            self.assertEqual(ev2["payload"]["lead_text"], "23年初我的第一个判断")
            self.assertTrue(ev2["payload"]["double_gold_frame"])
            self.assertAlmostEqual(ev2["payload"]["tilt_deg"], -2.0)
            self.assertAlmostEqual(ev2["payload"]["start_scale"], 1.72)
            self.assertAlmostEqual(ev2["payload"]["overshoot_scale"], 0.95)
            self.assertEqual(ev2["payload"]["stop_ms"], 170)
            self.assertTrue(ev2["suppress_ass"])

            # 正文 slam 沿用 gold-seal-slam 且能自动从前一小句提取 6–12 字银白引导句
            body_slams = [e for e in spec["events"] if e["kind"] == "slam" and e.get("section") == "body"]
            self.assertGreaterEqual(len(body_slams), 2)
            for bsev in body_slams:
                self.assertEqual(bsev["payload"]["emphasis_preset"], "gold-seal-slam")
                self.assertEqual(bsev["end_ms"] - bsev["start_ms"], 2400)
                self.assertAlmostEqual(bsev["payload"]["start_scale"], 1.72)
                self.assertAlmostEqual(bsev["payload"]["overshoot_scale"], 0.95)
                self.assertEqual(bsev["payload"]["stop_ms"], 170)
            self.assertTrue(
                any(isinstance(b["payload"].get("lead_in_text"), str) and 6 <= len(b["payload"]["lead_in_text"]) <= 12 for b in body_slams),
                msg=f"正文 gold-seal-slam 应能自动从前一小句提取 6-12 字引导句: {[b['payload'] for b in body_slams]}",
            )

            # 编译后 suppress_ranges 必须覆盖开场 liuqin-hook-burst 与 gold-seal-slam
            compiled = SPEC_COMPILER.compile_overlay_spec(spec, backend_name="hyperframes")
            sup = compiled["suppress_ranges"]
            self.assertTrue(any(r["start_ms"] <= ev1["start_ms"] and r["end_ms"] >= ev1["end_ms"] for r in sup))
            self.assertTrue(any(r["start_ms"] <= ev2["start_ms"] and r["end_ms"] >= ev2["end_ms"] for r in sup))

            # HTML 编译包含错位双行、shimmer 与 lead_in_text
            open_win = next(w for w in compiled["render_windows"] if ev1["event_id"] in w["event_ids"])
            html = HF_ADAPTER.compile_window_to_html(open_win, spec["canvas"], spec["theme_tokens"])
            self.assertIn("splitStaggeredHookLines", html)
            self.assertIn("hf-hook-shimmer", html)
            self.assertIn("ensureValidHighlightsJs", html)
            self.assertIn("23年初我的第一个判断", html)

            # Visual QC 0 FAIL / 0 WARN
            qc = VISUAL_QC.run_visual_qc(spec)
            self.assertEqual(qc["status"], "pass", msg=json.dumps(qc, ensure_ascii=False))

    # ------------------------------------------------------------------
    # 任务 2：Gate 2 改字高亮重算（绝不再出现纯白回归）
    # ------------------------------------------------------------------
    def test_ensure_valid_highlights_across_all_three_layers(self) -> None:
        stale = [{"text": "一个判断", "color": "#2EC9F3"}]
        for fn in (
            copy_ensure_valid_highlights,
            AUTO_SPEC.ensure_valid_highlights,
            HF_ADAPTER.ensure_valid_highlights,
        ):
            # 1) 旧词失效 -> 自动重算为「不用读大学」
            self.assertEqual(fn("孩子不用读大学了", stale, "#2EC9F3"), [{"text": "不用读大学", "color": "#2EC9F3"}])
            # 2) 空列表 -> 自动提取核心词
            self.assertEqual(fn("23年初两条预言", [], "#2EC9F3"), [{"text": "23年初", "color": "#2EC9F3"}])
            self.assertEqual(fn("这两条预言全都应验了", None, "#2EC9F3"), [{"text": "两条预言", "color": "#2EC9F3"}])
            self.assertEqual(fn("AI重构教育未来", [], "#2EC9F3"), [{"text": "AI重构", "color": "#2EC9F3"}])
            # 3) 合法旧词 -> 完整保留
            self.assertEqual(
                fn("23年初两条预言", [{"text": "两条预言", "color": "#2EC9F3"}], "#2EC9F3"),
                [{"text": "两条预言", "color": "#2EC9F3"}],
            )

    def test_gate2_copy_sheet_text_edit_recomputes_stale_highlights_and_syncs_lead_in(self) -> None:
        polish_spec = {
            "clip_id": "clip_01",
            "title": "AI 时代孩子还用读大学吗",
            "subtitle": "大树对话王佳梁",
            "descriptor": "深度访谈",
            "footer": "[留空]",
            "chapters": [{"chapter_id": "ch_01", "index": 1, "short_title": "AI重构教育", "start_ms": 0, "end_ms": 60000}],
            "highlight_keywords": ["不用读大学"],
            "cover": {"headline": "AI 时代孩子还用读大学吗", "subhead": "大树对话王佳梁", "badge": ""},
            "palette": {"accent_color": "#2EC9F3", "reason": "电光青蓝高对比"},
            "font_sizes": {"title": 74, "subtitle": 88},
        }
        overlay_spec = {
            "schema_version": SCHEMA_OVERLAY_SPEC,
            "project_id": "s4-gate2-test",
            "cut_name": "default",
            "canvas": {"width": 1080, "height": 1920, "fps": 30.0, "duration_ms": 60000},
            "backend": {"preferred": "hyperframes"},
            "events": [
                {
                    "event_id": "ov_hook_pop_01",
                    "kind": "popIn",
                    "start_ms": 600,
                    "end_ms": 3400,
                    "style": {"color": "#FFFFFF", "accent_color": "#2EC9F3", "font_size": 144, "stroke_width": 0},
                    "payload": {
                        "text": "23年初我的一个判断",
                        "highlights": [{"text": "一个判断", "color": "#2EC9F3"}],
                        "role": "opening_hook",
                        "emphasis_preset": "liuqin-hook-burst",
                        "craft_style": "liuqin_hook_burst",
                        "accent_color": "#2EC9F3",
                    },
                },
                {
                    "event_id": "ov_slam_01",
                    "kind": "slam",
                    "start_ms": 20000,
                    "end_ms": 22400,
                    "payload": {
                        "text": "孩子不用读大学了",
                        "lead_in_text": "23年初我的第一个判断",
                        "lead_text": "23年初我的第一个判断",
                        "emphasis_preset": "gold-seal-slam",
                    },
                },
            ],
        }

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec_p = atomic_write_json(root / "polish_spec.json", polish_spec)
            ov_p = atomic_write_json(root / "overlay_spec.json", overlay_spec)
            sheet_p = root / "画面文字编订.md"

            export_copy_sheet(polish_spec, sheet_p, overlay_spec=overlay_spec)
            md = sheet_p.read_text(encoding="utf-8")
            self.assertIn("overlay.ov_hook_pop_01.text", md)
            self.assertIn("overlay.ov_slam_01.lead_in_text", md)

            # 模拟 Gate 2 人类把开场钩子改成「孩子不用读大学了」并微调银白引导句
            md = md.replace(f"copy-status: {COPY_STATUS_PENDING}", f"copy-status: {COPY_STATUS_CONFIRMED}")
            md = md.replace("| `overlay.ov_hook_pop_01.text` | 动效 popIn · 弹出字幕（≤36字） | 23年初我的一个判断 |",
                            "| `overlay.ov_hook_pop_01.text` | 动效 popIn · 弹出字幕（≤36字） | 孩子不用读大学了 |")
            md = md.replace("23年初我的第一个判断", "两年前我的判断")
            sheet_p.write_text(md, encoding="utf-8")

            res = apply_copy_sheet(spec_p, sheet_p, approval="用户已审定文案", overlay_spec_path=ov_p)
            self.assertTrue(res["ok"])
            self.assertTrue(res["overlay_synced"])

            for check_path in (ov_p, root / "overlay_spec.locked.json"):
                synced = read_json(check_path)
                hook_ev = next(e for e in synced["events"] if e["event_id"] == "ov_hook_pop_01")
                self.assertEqual(hook_ev["payload"]["text"], "孩子不用读大学了")
                # 严禁残留旧词「一个判断」，必须自动重算为「不用读大学」
                self.assertEqual(hook_ev["payload"]["highlights"], [{"text": "不用读大学", "color": "#2EC9F3"}])

                slam_ev = next(e for e in synced["events"] if e["event_id"] == "ov_slam_01")
                self.assertEqual(slam_ev["payload"]["lead_in_text"], "两年前我的判断")
                self.assertEqual(slam_ev["payload"]["lead_text"], "两年前我的判断")

        # 额外验证 spec_compiler 直接编译残留脏 highlights 时也 100% 自愈
        dirty_spec = json.loads(json.dumps(overlay_spec))
        dirty_spec["events"][0]["payload"]["text"] = "孩子不用读大学了"
        dirty_spec["events"][0]["payload"]["highlights"] = [{"text": "一个判断", "color": "#2EC9F3"}]
        compiled = SPEC_COMPILER.compile_overlay_spec(dirty_spec)
        fixed_ev = next(e for e in compiled["spec"]["events"] if e["event_id"] == "ov_hook_pop_01")
        self.assertEqual(fixed_ev["payload"]["highlights"], [{"text": "不用读大学", "color": "#2EC9F3"}])

    # ------------------------------------------------------------------
    # 任务 3：王佳梁名牌首镜自适应立即亮相（17.60–21.32s 立显，彻底解决 29.75s 太晚）
    # ------------------------------------------------------------------
    def test_first_shot_adaptive_lower_third_debuts_wang_immediately_on_shot02(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plan = resolve_effective_plan(
                scene="multi-person-interview",
                pack_id="signature-interview-v1",
                user_packs_dir=Path(tmp),
            )
        # 此用例沿用旧版综合样式计划，显式开启开场钩子以保留原有时间窗行为。
        plan["overlay"]["opening_captions_enabled"] = True
        handoff = _wang_dashu_handoff()
        mc = _short_first_shot_multicam_plan()

        spec = AUTO_SPEC.auto_plan_overlay_spec(
            handoff,
            effective_plan=plan,
            aspect="9:16",
            body_start_ms=17600,
            multicam_plan=mc,
        )
        self.assertEqual(validate_contract(spec, SCHEMA_OVERLAY_SPEC), [])

        lt_evs = [e for e in spec["events"] if e["kind"] == "lowerThird"]
        self.assertEqual(len(lt_evs), 2)
        by_name = {e["payload"]["name"]: e for e in lt_evs}

        # 王佳梁必须在正片第 1 镜 shot_02 (17600..21320) 立即亮相，时长自适应 3.22s，绝不再被推迟到 29.75s！
        wang = by_name["王佳梁"]
        self.assertEqual(wang["payload"]["camera_id"], "cam_guest")
        self.assertEqual(wang["start_ms"], 17850)
        self.assertEqual(wang["end_ms"], 21070)
        self.assertEqual(wang["end_ms"] - wang["start_ms"], 3220)
        self.assertGreaterEqual(wang["start_ms"], 17600 + 250)
        self.assertLessEqual(wang["end_ms"], 21320 - 250)

        # 大树在紧接的 shot_03 (21320..29400) 亮相，晚于王佳梁，100% 人镜一致且单镜不跨切
        dashu = by_name["大树"]
        self.assertEqual(dashu["payload"]["camera_id"], "cam_host")
        self.assertEqual(dashu["start_ms"], 21570)
        self.assertEqual(dashu["end_ms"], 21570 + 5500)
        self.assertLess(wang["start_ms"], dashu["start_ms"])
        self.assertLess(wang["end_ms"], dashu["start_ms"])

        # 9:16 名牌位于 y=1280..1438，与 y=1620 字幕基线保持至少 40px 间隔。
        for ev in (wang, dashu):
            self.assertEqual(ev["position"]["x"], 64)
            self.assertGreaterEqual(ev["position"]["y"], 1280)
            self.assertLessEqual(ev["position"]["y"], 1310)
            self.assertEqual(ev["size"]["width"], 852)
            self.assertEqual(ev["size"]["height"], 158)
            self.assertLessEqual(ev["position"]["y"] + ev["size"]["height"], 1468)

        qc = VISUAL_QC.run_visual_qc(spec)
        self.assertEqual(qc["status"], "pass", msg=json.dumps(qc, ensure_ascii=False))

    # ------------------------------------------------------------------
    # 任务 4：刘擎标尺震撼音效（vad_exempt + 双层冲击 + 真峰值 <= -1.0 dBTP）
    # ------------------------------------------------------------------
    def test_sfx_planner_liuqin_loudness_vad_exempt_and_dual_layer_impacts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plan = resolve_effective_plan(
                scene="multi-person-interview",
                pack_id="signature-interview-v1",
                user_packs_dir=Path(tmp),
            )
        # 此用例验证历史开场钩子对应的音效映射，显式开启旧版开场钩子。
        plan["overlay"]["opening_captions_enabled"] = True
        handoff = _wang_dashu_handoff()
        copy_sheet = {
            "opening_hooks": [
                # 故意落在 seg[0] (400..3800) 密集人声内部，实证 vad_exempt=True 绝不再被 VAD 压 3 dB！
                {"text": "23年初两条预言", "start_ms": 1000, "end_ms": 3400},
                {"text": "孩子不用读大学了", "lead_in_text": "23年初我的第一个判断", "start_ms": 5000, "end_ms": 7600},
            ]
        }
        ov_spec = AUTO_SPEC.auto_plan_overlay_spec(
            handoff,
            effective_plan=plan,
            aspect="9:16",
            copy_sheet=copy_sheet,
            body_start_ms=17600,
            multicam_plan=_short_first_shot_multicam_plan(),
        )
        sfx_plan = SFX_PLANNER.build_sfx_plan(
            handoff,
            overlay_spec=ov_spec,
            effective_plan=plan,
            density="standard",
            schema_version="talkcut.sfx_plan/v2",
        )
        self.assertEqual(validate_contract(sfx_plan, SCHEMA_SFX_PLAN_V2), [])
        by_ref = {str(e["trigger_ref_id"]): e for e in sfx_plan["events"]}

        # 1. 开场 liuqin-hook-burst: whoosh_fast (-160ms, -9.5 dB) + impact_sub (offset 0, -11.5 dB), 均 vad_exempt=True
        self.assertIn("ov_hook_pop_01", by_ref)
        self.assertIn("ov_hook_pop_01__sub", by_ref)
        h_whoosh = by_ref["ov_hook_pop_01"]
        h_sub = by_ref["ov_hook_pop_01__sub"]
        self.assertEqual(h_whoosh["category"], "whoosh_fast")
        self.assertEqual(h_whoosh["offset_ms"], -160)
        self.assertEqual(h_whoosh["play_at_ms"], 1000 - 160)
        self.assertAlmostEqual(h_whoosh["envelope"]["gain_db"], -9.5, places=2)
        self.assertTrue(h_whoosh["vad_exempt"])
        self.assertFalse(h_whoosh["vad_ducked"])

        self.assertEqual(h_sub["category"], "impact_sub")
        self.assertEqual(h_sub["offset_ms"], 0)
        self.assertEqual(h_sub["play_at_ms"], 1000)
        self.assertAlmostEqual(h_sub["envelope"]["gain_db"], -11.5, places=2)
        self.assertTrue(h_sub["vad_exempt"])
        self.assertFalse(h_sub["vad_ducked"])

        # 2. gold-seal-slam (开场第 2 句与正文盖章): stamp_thud (-9.0 dB) + impact_sub (-11.0 dB), 均 vad_exempt=True
        self.assertIn("ov_hook_slam_02", by_ref)
        self.assertIn("ov_hook_slam_02__sub", by_ref)
        for slam_ref in ("ov_hook_slam_02", *[r for r in by_ref if r.startswith("ov_slam_") and not r.endswith("__sub")]):
            thud = by_ref[slam_ref]
            sub = by_ref[f"{slam_ref}__sub"]
            self.assertEqual(thud["category"], "stamp_thud")
            self.assertAlmostEqual(thud["envelope"]["gain_db"], -9.0, places=2)
            self.assertTrue(thud["vad_exempt"])
            self.assertFalse(thud["vad_ducked"])
            self.assertEqual(sub["category"], "impact_sub")
            self.assertAlmostEqual(sub["envelope"]["gain_db"], -11.0, places=2)
            self.assertTrue(sub["vad_exempt"])
            self.assertFalse(sub["vad_ducked"])
            self.assertEqual(thud["play_at_ms"], sub["play_at_ms"])

        # 3. 章节切换 chapter_chime 基础增益提升至 -13.5 dB（落在静音间隙时保持 -13.5 dB，人声段退让至 -16.5 dB）
        ch_evs = [e for e in sfx_plan["events"] if e["trigger_source"] == "chapter_start"]
        self.assertGreaterEqual(len(ch_evs), 2)
        for ce in ch_evs:
            self.assertEqual(ce["category"], "chapter_chime")
            expected_ch_gain = -16.5 if ce["vad_ducked"] else -13.5
            self.assertAlmostEqual(ce["envelope"]["gain_db"], expected_ch_gain, places=2)

        # 4. 胸口 S4 名牌 pop_soft 基础增益 -16.5 dB（人声段退让至 -19.5 dB）
        lt_evs = [e for e in sfx_plan["events"] if str(e["trigger_ref_id"]).startswith("ov_lt_")]
        self.assertGreaterEqual(len(lt_evs), 1)
        for le in lt_evs:
            self.assertEqual(le["category"], "pop_soft")
            expected_lt_gain = -19.5 if le["vad_ducked"] else -16.5
            self.assertAlmostEqual(le["envelope"]["gain_db"], expected_lt_gain, places=2)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要 ffmpeg 与 ffprobe")
    def test_sfx_mix_with_dual_layer_impacts_enforces_true_peak_limit(self) -> None:
        """实测双层震撼音效（whoosh_fast + impact_sub & stamp_thud + impact_sub）经 mixer 终混仍严守 True Peak <= -1.0 dBTP。"""
        ffmpeg = shutil.which("ffmpeg")
        assert ffmpeg is not None
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            voice_wav = root / "voice.wav"
            subprocess.run(
                [
                    ffmpeg, "-y", "-v", "error",
                    "-f", "lavfi", "-i", "sine=frequency=220:duration=8.0:sample_rate=48000",
                    "-af", "volume=-10dB,aformat=channel_layouts=stereo",
                    "-c:a", "pcm_s16le", str(voice_wav),
                ],
                check=True,
                capture_output=True,
            )
            plan = resolve_effective_plan(
                scene="multi-person-interview",
                pack_id="signature-interview-v1",
                user_packs_dir=root / "empty_packs",
            )
            handoff = {
                "schema_version": "talkcut.handoff/v1",
                "project_id": "s4-mix-tp",
                "cut_name": "default",
                "edited": {"duration_ms": 8000, "width": 1080, "height": 1920, "fps": 30.0},
                "segments": [{"start_ms": 0, "end_ms": 7800, "text": "23年初两条预言，孩子不用读大学了"}],
                "chapters": [{"id": "ch_0", "start_ms": 0, "end_ms": 8000, "title": "开场"}],
            }
            ov_spec = {
                "schema_version": SCHEMA_OVERLAY_SPEC,
                "project_id": "s4-mix-tp",
                "cut_name": "default",
                "canvas": {"width": 1080, "height": 1920, "fps": 30.0, "duration_ms": 8000},
                "backend": {"preferred": "hyperframes"},
                "events": [
                    {
                        "event_id": "ov_hook_pop_01",
                        "kind": "popIn",
                        "section": "opening",
                        "start_ms": 1000,
                        "end_ms": 3000,
                        "payload": {"text": "23年初两条预言", "emphasis_preset": "liuqin-hook-burst", "role": "opening_hook"},
                    },
                    {
                        "event_id": "ov_hook_slam_02",
                        "kind": "slam",
                        "section": "opening",
                        "start_ms": 4500,
                        "end_ms": 6900,
                        "payload": {"text": "孩子不用读大学了", "emphasis_preset": "gold-seal-slam", "double_gold_frame": True},
                    },
                ],
            }
            sfx_plan = SFX_PLANNER.build_sfx_plan(
                handoff,
                overlay_spec=ov_spec,
                effective_plan=plan,
                density="standard",
                schema_version="talkcut.sfx_plan/v2",
            )
            self.assertEqual(len(sfx_plan["events"]), 4)  # 2 主音 + 2 impact_sub 辅音
            out_wav = root / "master.wav"
            res = SFX_MIXER.mix_audio_master(voice_wav, sfx_plan, out_wav, work_dir=root / "work")
            self.assertTrue(res["ok"])
            self.assertLessEqual(res["measured_tp_dbtp"], -1.0)
            recheck = SFX_MIXER.measure_ebur128(out_wav)
            self.assertLessEqual(recheck["true_peak_dbtp"], -1.0)

    # ------------------------------------------------------------------
    # 真机 Chrome CDP 样片冒烟验证（2 套形态真实渲染透明 PNG）
    # ------------------------------------------------------------------
    def test_chrome_cdp_renders_both_emphasis_preset_stills_cleanly(self) -> None:
        adapter = HF_ADAPTER.HyperFramesAdapter(allow_pillow_fallback=False)
        if not adapter.has_browser_renderer():
            self.skipTest("当前环境无本机 Chrome/ffmpeg，跳过真机 CDP 样片冒烟")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan = resolve_effective_plan(
                scene="multi-person-interview",
                pack_id="signature-interview-v1",
                user_packs_dir=root / "empty_packs",
            )
            # 此渲染用例验证历史开场重点动效，显式开启旧版开场钩子。
            plan["overlay"]["opening_captions_enabled"] = True
            handoff = _wang_dashu_handoff()
            copy_sheet = {
                "opening_hooks": [
                    {"text": "23年初两条预言", "start_ms": 500, "end_ms": 3200},
                    {"text": "孩子不用读大学了", "lead_in_text": "23年初我的第一个判断", "start_ms": 4800, "end_ms": 7600},
                ]
            }
            spec = AUTO_SPEC.auto_plan_overlay_spec(
                handoff,
                effective_plan=plan,
                aspect="9:16",
                copy_sheet=copy_sheet,
                body_start_ms=17600,
            )
            compiled = SPEC_COMPILER.compile_overlay_spec(spec, backend_name="hyperframes")
            rendered = {}
            for win in compiled["render_windows"]:
                for lev in win["local_events"]:
                    if lev["event_id"] in ("ov_hook_pop_01", "ov_hook_slam_02"):
                        out_png = root / f"{lev['event_id']}.png"
                        adapter.render_still(
                            win,
                            (lev["start_ms"] + 380) / 1000.0,
                            compiled["spec"]["canvas"],
                            compiled["spec"]["theme_tokens"],
                            out_png,
                        )
                        self.assertTrue(out_png.is_file())
                        self.assertGreater(out_png.stat().st_size, 20_000)
                        rendered[lev["event_id"]] = out_png
            self.assertEqual(set(rendered.keys()), {"ov_hook_pop_01", "ov_hook_slam_02"})


if __name__ == "__main__":
    unittest.main()
