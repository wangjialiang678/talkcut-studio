from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from cutpoint_lab.contracts import SCHEMA_OVERLAY_SPEC, SCHEMA_SFX_PLAN_V2, validate_contract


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


AUTO_SPEC = _load_module("s3_auto_spec", "plugins/overlay_bridge/auto_spec.py")
SPEC_COMPILER = _load_module("s3_spec_compiler", "plugins/overlay_bridge/spec_compiler.py")
HF_ADAPTER = _load_module("s3_hf_adapter", "plugins/overlay_bridge/hyperframes_adapter.py")
OV_WORKER = _load_module("s3_ov_worker", "plugins/overlay_bridge/worker.py")
VISUAL_QC = _load_module("s3_visual_qc", "plugins/overlay_bridge/visual_qc.py")
SFX_PLANNER = _load_module("s3_sfx_planner", "plugins/sfx_engine/planner.py")
COVER_RENDERER = _load_module("s3_cover_renderer", "plugins/cover_engine/cover_renderer.py")


def _sample_3min_interview_handoff() -> dict[str, Any]:
    return {
        "schema_version": "talkcut.handoff/v1",
        "project_id": "dashu-interview-3min",
        "cut_name": "signature_9_16",
        "source": {"width": 1920, "height": 1080, "fps": 24.0, "duration_ms": 180000},
        "edited": {"width": 1920, "height": 1080, "fps": 24.0, "duration_ms": 180000},
        "theme": {
            "title": "AI 时代孩子还用读大学吗",
            "subtitle": "大树对话王佳梁",
        },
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
            {"chapter_id": "ch_00", "index": 0, "short_title": "开场悬念", "start_ms": 0, "end_ms": 14000},
            {"chapter_id": "ch_01", "index": 1, "short_title": "AI重构教育", "start_ms": 14000, "end_ms": 68000},
            {"chapter_id": "ch_02", "index": 2, "short_title": "大学文凭贬值", "start_ms": 68000, "end_ms": 124000},
            {"chapter_id": "ch_03", "index": 3, "short_title": "终身创造力", "start_ms": 124000, "end_ms": 180000},
        ],
        "segments": [
            {"start_ms": 400, "end_ms": 4200, "speaker_id": "0", "text": "2023年初的两条预言现在全都应验了"},
            {"start_ms": 4800, "end_ms": 9600, "speaker_id": "0", "text": "其实未来孩子不用读大学了"},
            {"start_ms": 18000, "end_ms": 26000, "speaker_id": "0", "text": "AI重构一切的速度远超所有人想象"},
            {"start_ms": 34000, "end_ms": 42000, "speaker_id": "0", "text": "核心能力已经被彻底改写了"},
            {"start_ms": 48000, "end_ms": 55000, "speaker_id": "1", "text": "这让很多家长感到非常焦虑"},
            {"start_ms": 74000, "end_ms": 84000, "speaker_id": "0", "text": "名校学历不再是护城河"},
            {"start_ms": 94000, "end_ms": 103000, "speaker_id": "0", "text": "必须把学习方式从背诵转成提问"},
            {"start_ms": 132000, "end_ms": 142000, "speaker_id": "0", "text": "真正稀缺的是独立审美和判断力"},
            {"start_ms": 152000, "end_ms": 162000, "speaker_id": "1", "text": "这也是超脑孵化器一直在做的事"},
        ],
    }


def _sample_multicam_plan() -> dict[str, Any]:
    """包含真实访谈常见的“反打喘息镜头”：shot_0002 中 active_speaker_id='0'(王佳梁在说)，
    但出镜机位 camera_id='cam_host'(画面是大树在倾听)！名牌绝不能张冠李戴。"""
    return {
        "schema_version": "talkcut.multicam_plan/v1",
        "speaker_camera_map": {"0": "cam_guest", "1": "cam_host"},
        "shots": [
            {"shot_id": "shot_0001", "start_ms": 0, "end_ms": 11200, "camera_id": "cam_guest", "active_speaker_id": "0"},
            # 反打镜头：说话人 0（王佳梁），但画面是 cam_host（大树）
            {"shot_id": "shot_0002", "start_ms": 11200, "end_ms": 17600, "camera_id": "cam_host", "active_speaker_id": "0"},
            # 王佳梁长单人镜头（足量容纳 5.5s 名牌 + 300ms 切镜余量）
            {"shot_id": "shot_0003", "start_ms": 17600, "end_ms": 30000, "camera_id": "cam_guest", "active_speaker_id": "0"},
            # 过短的大树镜头（仅 2.0s，不应硬塞名牌）
            {"shot_id": "shot_0004", "start_ms": 30000, "end_ms": 32000, "camera_id": "cam_host", "active_speaker_id": "1"},
            # 再次切回王佳梁
            {"shot_id": "shot_0005", "start_ms": 32000, "end_ms": 46000, "camera_id": "cam_guest", "active_speaker_id": "0"},
            # 大树长单人镜头（46000..56000，足量容纳大树名牌 + 300ms 切镜余量）
            {"shot_id": "shot_0006", "start_ms": 46000, "end_ms": 56000, "camera_id": "cam_host", "active_speaker_id": "1"},
            {"shot_id": "shot_0007", "start_ms": 56000, "end_ms": 180000, "camera_id": "cam_guest", "active_speaker_id": "0"},
        ],
    }


def _sprint3_effective_plan() -> dict[str, Any]:
    return {
        "pack_id": "signature-interview-v1",
        "overlay": {
            "auto_overlay_enabled": True,
            "backend": "hyperframes",
            "forbidden_overlay_types": ["wordKaraoke"],
            "opening_frosted_title": {"enabled": False},
            "opening_hook_pop": {
                "enabled": True,
                "max_count": 1,
                "accent_color": "#2EC9F3",
            },
            "lower_third": {
                "enabled": True,
                "frosted_backdrop": True,
                "duration_s": 5.5,
                "max_per_speaker": 1,
                "y_ratio": 0.60,
            },
            "body_keypoint_slam": {
                "enabled": True,
                "max_count": 3,
                "min_gap_s": 45.0,
                "duration_s": 2.4,
            },
        },
        "audio": {
            "transition_whoosh_scope": "opening_only",
            "sfx_gain_profile": "cinematic_restrained",
            "sfx_global_max_db": -12.0,
        },
    }


class TestSprint3FxCraft(unittest.TestCase):
    # ------------------------------------------------------------------
    # 1. Chrome CDP 直出路由（拒绝 rk 降级成丑纯文本）
    # ------------------------------------------------------------------
    def test_backend_routes_museum_craft_directly_to_hyperframes_chrome_cdp(self) -> None:
        handoff = _sample_3min_interview_handoff()
        spec = AUTO_SPEC.auto_plan_overlay_spec(
            handoff,
            effective_plan=_sprint3_effective_plan(),
            aspect="9:16",
            body_start_ms=14000,
            multicam_plan=_sample_multicam_plan(),
        )
        self.assertEqual(spec["backend"]["preferred"], "hyperframes")
        self.assertTrue(OV_WORKER.spec_requires_museum_craft_html(spec))

        # 即使 params["backend"] == "auto" 且 rk 可用，旗舰动效也必须优先走 HyperFrames Chrome CDP
        fake_hf = mock.MagicMock()
        fake_hf.name = "hyperframes"
        fake_hf.is_available.return_value = (True, "chrome_cdp:/fake/chrome")
        fake_hf.has_browser_renderer.return_value = True

        fake_rk = mock.MagicMock()
        fake_rk.name = "rk"
        fake_rk.is_available.return_value = (True, "rk-cli")

        resolved = OV_WORKER._resolve_preferred_backend(
            None,
            {"backend": "auto"},
            raw_spec=spec,
            effective_plan=_sprint3_effective_plan(),
        )
        self.assertEqual(resolved, "hyperframes")

        adapter, name, warnings = OV_WORKER.resolve_backend(
            "auto",
            rk_adapter=fake_rk,
            hf_adapter=fake_hf,
            spec=spec,
            effective_plan=_sprint3_effective_plan(),
        )
        self.assertIs(adapter, fake_hf)
        self.assertEqual(name, "hyperframes")
        self.assertEqual(warnings, [])

        # 显式强制 --backend rk 时仍尊重显式调用
        adapter_rk, name_rk, _ = OV_WORKER.resolve_backend(
            "rk",
            rk_adapter=fake_rk,
            hf_adapter=fake_hf,
            spec=spec,
            effective_plan=_sprint3_effective_plan(),
        )
        self.assertIs(adapter_rk, fake_rk)
        self.assertEqual(name_rk, "rk")

    def test_backend_fallback_when_chrome_missing(self) -> None:
        spec = AUTO_SPEC.auto_plan_overlay_spec(
            _sample_3min_interview_handoff(),
            effective_plan=_sprint3_effective_plan(),
            aspect="9:16",
            body_start_ms=14000,
        )
        fake_hf = mock.MagicMock()
        fake_hf.name = "hyperframes"
        fake_hf.has_browser_renderer.return_value = False
        fake_hf.is_available.return_value = (True, "pillow_prores4444")

        fake_rk = mock.MagicMock()
        fake_rk.name = "rk"
        fake_rk.is_available.return_value = (True, "rk-cli")

        # 无 Chrome 但有 Pillow 时，auto 平稳降级至 HyperFrames Pillow 并给出 INFO 提示
        adapter, name, warnings = OV_WORKER.resolve_backend(
            "auto",
            rk_adapter=fake_rk,
            hf_adapter=fake_hf,
            spec=spec,
            effective_plan=_sprint3_effective_plan(),
        )
        self.assertIs(adapter, fake_hf)
        self.assertEqual(name, "hyperframes")
        self.assertTrue(any("未检测到 Chrome" in w for w in warnings))

        # 若 HyperFrames 完全不可用，才最后回退 rk
        fake_hf.is_available.return_value = (False, "no_chrome_no_pillow")
        adapter2, name2, warnings2 = OV_WORKER.resolve_backend(
            "auto",
            rk_adapter=fake_rk,
            hf_adapter=fake_hf,
            spec=spec,
            effective_plan=_sprint3_effective_plan(),
        )
        self.assertIs(adapter2, fake_rk)
        self.assertEqual(name2, "rk")
        self.assertTrue(any("rk" in w for w in warnings2))

    # ------------------------------------------------------------------
    # 2. S4 胸口真毛玻璃嘉宾名牌 + 严格多机位出镜绑定（绝不张冠李戴）
    # ------------------------------------------------------------------
    def test_s4_lower_third_geometry_visual_craft_and_strict_multicam_binding(self) -> None:
        handoff = _sample_3min_interview_handoff()
        mc = _sample_multicam_plan()
        shots = mc["shots"]

        for aspect, exp_pos, exp_size, exp_frost_x in (
            ("9:16", (64, 1044), (852, 212), 82),
            ("16:9", (96, 700), (760, 180), 112),
        ):
            spec = AUTO_SPEC.auto_plan_overlay_spec(
                handoff,
                effective_plan=_sprint3_effective_plan(),
                aspect=aspect,
                body_start_ms=14000,
                multicam_plan=mc,
            )
            self.assertEqual(validate_contract(spec, SCHEMA_OVERLAY_SPEC), [])

            lt_evs = [e for e in spec["events"] if e["kind"] == "lowerThird"]
            self.assertEqual(len(lt_evs), 2, f"{aspect} 应为王佳梁和大树各排 1 张胸口名牌")

            by_name = {e["payload"]["name"]: e for e in lt_evs}
            self.assertIn("王佳梁", by_name)
            self.assertIn("大树", by_name)

            # 精确核验绝不张冠李戴：王佳梁仅落在 cam_guest 整段镜头内，大树仅落在 cam_host 整段镜头内，且切镜前留足 >=300ms 余量
            expected_cam = {"王佳梁": "cam_guest", "大树": "cam_host"}
            for spk_name, ev in by_name.items():
                pos = ev["position"]
                sz = ev["size"]
                p = ev["payload"]
                self.assertEqual((pos["x"], pos["y"]), exp_pos)
                self.assertEqual((sz["width"], sz["height"]), exp_size)
                self.assertEqual(p["craft_style"], "s4_glass")
                self.assertEqual(p["radius"], 14)
                self.assertEqual(p["accent_color"], "#E7C86F")
                self.assertEqual(p["border_color"], "rgba(255,255,255,0.24)")
                self.assertTrue(p["frosted_backdrop"])
                self.assertEqual(len(p["title_lines"]), 2)
                self.assertNotIn("AI 时代孩子还用读大学吗", json.dumps(p, ensure_ascii=False))
                self.assertEqual(
                    p["role_badge"],
                    "特邀嘉宾" if spk_name == "王佳梁" else "访谈主持",
                )

                # 必须完全落入单一对应机位镜头，且避开切镜前 300ms
                matched_shot = [
                    sh for sh in shots
                    if sh["camera_id"] == expected_cam[spk_name]
                    and ev["start_ms"] >= sh["start_ms"]
                    and ev["end_ms"] <= sh["end_ms"] - 300
                ]
                self.assertEqual(
                    len(matched_shot),
                    1,
                    f"{spk_name} 名牌 [{ev['start_ms']}..{ev['end_ms']}] 必须严格位于 {expected_cam[spk_name]} 单一镜头内并留足 300ms 余量",
                )
                # 严禁落入 shot_0002（王佳梁在说话但画面是大树的反打镜头！）
                if spk_name == "王佳梁":
                    self.assertFalse(ev["start_ms"] < 17600 and ev["end_ms"] > 11200)

            # 校验 frosted_regions 与 S4 玻璃卡精确对齐（避开左侧 3px 暖金竖杠）
            self.assertEqual(len(spec["frosted_regions"]), 2)
            for reg in spec["frosted_regions"]:
                self.assertEqual(reg["x"], exp_frost_x)
                self.assertEqual(reg["y"], exp_pos[1])
                self.assertEqual(reg["radius"], 14)
                self.assertEqual(reg["x"] % 2, 0)
                self.assertEqual(reg["w"] % 2, 0)

            # Visual QC 必须 100% pass（0 WARN / 0 FAIL）
            qc = VISUAL_QC.run_visual_qc(spec)
            self.assertEqual(qc["status"], "pass", msg=json.dumps(qc, ensure_ascii=False))

    def test_s4_multicam_auto_discovery_via_handoff_x_multicam_path(self) -> None:
        handoff = _sample_3min_interview_handoff()
        mc = _sample_multicam_plan()
        with tempfile.TemporaryDirectory() as tmp:
            mc_path = Path(tmp) / "multicam_plan.json"
            mc_path.write_text(json.dumps(mc, ensure_ascii=False), encoding="utf-8")
            handoff["x_multicam"] = {"multicam_plan_path": str(mc_path)}
            spec = AUTO_SPEC.auto_plan_overlay_spec(
                handoff,
                effective_plan=_sprint3_effective_plan(),
                aspect="9:16",
                body_start_ms=14000,
            )
            by_name = {e["payload"]["name"]: e for e in spec["events"] if e["kind"] == "lowerThird"}
            # 大树名牌通过自动读取 x_multicam.multicam_plan_path 精准落入 shot_0006 (46000..56000)
            self.assertGreaterEqual(by_name["大树"]["start_ms"], 46000)
            self.assertLessEqual(by_name["大树"]["end_ms"], 56000 - 300)

    # ------------------------------------------------------------------
    # 3. S3 倾斜双金框盖章（3 处跨章节分布 + 单行不折孤字）
    # ------------------------------------------------------------------
    def test_s3_double_gold_stamp_chapter_distribution_and_html_craft(self) -> None:
        handoff = _sample_3min_interview_handoff()
        broll_plan = {
            "schema_version": "talkcut.broll_plan/v1",
            "slots": [{"slot_id": "br_01", "start_ms": 40000, "end_ms": 44000, "status": "locked"}],
        }
        spec = AUTO_SPEC.auto_plan_overlay_spec(
            handoff,
            effective_plan=_sprint3_effective_plan(),
            aspect="9:16",
            body_start_ms=14000,
            broll_plan=broll_plan,
            multicam_plan=_sample_multicam_plan(),
        )
        slams = [e for e in spec["events"] if e["kind"] == "slam"]
        self.assertEqual(len(slams), 3, "3 分钟正文 3 章节应产出 3 处 S3 双金框盖章")

        # 验证分布在 3 个不同正文章节，间隔 >= 45s，停留 2.4s，避开空镜与 lowerThird
        body_chapters = [(14000, 68000), (68000, 124000), (124000, 180000)]
        hit_chapters = set()
        lt_evs = [e for e in spec["events"] if e["kind"] == "lowerThird"]
        for idx, sev in enumerate(slams):
            self.assertEqual(sev["end_ms"] - sev["start_ms"], 2400)
            self.assertEqual(sev["position"]["x"], 540)
            self.assertEqual(sev["position"]["y"], 1136)
            p = sev["payload"]
            self.assertEqual(p["craft_style"], "s3_gold_stamp")
            self.assertTrue(p["double_gold_frame"])
            self.assertEqual(p["tilt_deg"], -2.0)
            self.assertEqual(p["start_scale"], 1.72)
            self.assertEqual(p["overshoot_scale"], 0.95)
            self.assertEqual(p["stop_ms"], 170)
            self.assertEqual(sev["style"]["color"], "#F5D67B")
            self.assertLessEqual(len(p["text"]), 8)
            # 避开空镜 [40000, 44000]
            self.assertFalse(sev["start_ms"] < 44000 and sev["end_ms"] > 40000)
            # 避开 lowerThird
            for lt in lt_evs:
                self.assertFalse(sev["start_ms"] < lt["end_ms"] and sev["end_ms"] > lt["start_ms"])
            for ci, (cs, ce) in enumerate(body_chapters):
                if cs <= sev["start_ms"] < ce:
                    hit_chapters.add(ci)
            if idx > 0:
                self.assertGreaterEqual(sev["start_ms"] - slams[idx - 1]["start_ms"], 45000)
        self.assertEqual(len(hit_chapters), 3, "3 处金句盖章应跨 3 个不同正文章节分布")

        # 校验字号按字数自适应单行防折孤字
        self.assertEqual(AUTO_SPEC._calc_slam_font_size("AI重构一切", is_portrait=True), 84)
        self.assertEqual(AUTO_SPEC._calc_slam_font_size("学历不再是护城河", is_portrait=True), 70)
        self.assertLessEqual(AUTO_SPEC._calc_slam_font_size("超级长的一句九字词", is_portrait=True), 60)

        # 校验编译出的 HTML 含双层金框 + 倾斜 + nowrap + 暖金渐变
        compiled = SPEC_COMPILER.compile_overlay_spec(spec)
        slam_win = next(w for w in compiled["render_windows"] if any(e["kind"] == "slam" for e in w["local_events"]))
        html = HF_ADAPTER.compile_window_to_html(slam_win, spec["canvas"], spec["theme_tokens"])
        self.assertIn("white-space:nowrap", html)
        self.assertIn("rgba(231,200,111,0.35)", html)
        self.assertIn("rgba(14,16,22,0.86)", html)
        self.assertIn("#F5D67B", html)

    # ------------------------------------------------------------------
    # 4. 格 1 冷开场双色粗衬线大金句（#FFFFFF + #2EC9F3 + suppress_ranges）
    # ------------------------------------------------------------------
    def test_editorial_hook_two_tone_serif_suppress_ranges_and_keyword_extraction(self) -> None:
        self.assertEqual(AUTO_SPEC.extract_hook_highlight_term("孩子不用读大学了"), "不用读大学")
        self.assertEqual(AUTO_SPEC.extract_hook_highlight_term("2023年初的两条预言"), "2023年初")
        self.assertEqual(AUTO_SPEC.extract_hook_highlight_term("男性也是男权文化的受害者"), "男性")

        spec = AUTO_SPEC.auto_plan_overlay_spec(
            _sample_3min_interview_handoff(),
            effective_plan=_sprint3_effective_plan(),
            aspect="9:16",
            body_start_ms=14000,
            copy_sheet={"hook_phrases": ["孩子不用读大学了"]},
        )
        pops = [e for e in spec["events"] if e["kind"] == "popIn"]
        self.assertEqual(len(pops), 1)
        pev = pops[0]
        self.assertEqual(pev["position"]["x"], 540)
        self.assertEqual(pev["position"]["y"], 1080)
        self.assertTrue(pev["suppress_ass"])
        self.assertEqual(pev["style"]["color"], "#FFFFFF")
        self.assertEqual(pev["style"]["accent_color"], "#2EC9F3")
        self.assertEqual(pev["style"]["stroke_width"], 0.0)
        self.assertEqual(pev["payload"]["craft_style"], "liuqin_hook_burst")
        self.assertEqual(pev["payload"]["emphasis_preset"], "liuqin-hook-burst")
        self.assertEqual(
            pev["payload"]["highlights"],
            [{"text": "不用读大学", "color": "#2EC9F3"}],
        )

        # 编译产物必须将冷开场时间窗写入 suppress_ranges，让普通 ASS 字幕自动让位
        compiled = SPEC_COMPILER.compile_overlay_spec(spec)
        self.assertTrue(
            any(
                r.get("start_ms") == pev["start_ms"] and r.get("end_ms") == pev["end_ms"]
                for r in compiled["suppress_ranges"]
            ),
            msg=f"suppress_ranges 缺少冷开场时间窗: {compiled['suppress_ranges']}",
        )
        self.assertEqual(compiled["spec"]["suppress_ranges"], compiled["suppress_ranges"])

        pop_win = next(w for w in compiled["render_windows"] if any(e["kind"] == "popIn" for e in w["local_events"]))
        html = HF_ADAPTER.compile_window_to_html(pop_win, spec["canvas"], spec["theme_tokens"])
        self.assertIn("splitBalancedTwoLines", html)
        self.assertIn("Songti SC", html)
        self.assertIn("#2EC9F3", html)

    # ------------------------------------------------------------------
    # 5. Cover footer 占位符隐藏 & SFX 动效节拍同步
    # ------------------------------------------------------------------
    def test_cover_renderer_hides_default_brand_and_blank_footer(self) -> None:
        # 显式空 footer / [留空] / 默认品牌配置 一律留空隐藏底栏
        self.assertEqual(COVER_RENDERER._resolve_series_name({"footer": ""}, {"display_name": "默认品牌配置"}), "")
        self.assertEqual(COVER_RENDERER._resolve_series_name({"footer": ""}, {"display_name": "超脑 AI 研习社"}), "")
        self.assertEqual(COVER_RENDERER._resolve_series_name({"footer": "[留空]"}, {"display_name": "超脑实验室"}), "")
        self.assertEqual(COVER_RENDERER._resolve_series_name({"footer": "默认品牌配置"}, {"display_name": "默认品牌配置"}), "")
        self.assertEqual(COVER_RENDERER._resolve_series_name({}, {"display_name": "默认品牌配置"}), "")
        # 未指定 footer 且品牌为真实自定义名称时，才正常显示底栏
        self.assertEqual(COVER_RENDERER._resolve_series_name({}, {"display_name": "超脑 AI 研习社"}), "超脑 AI 研习社")
        self.assertEqual(COVER_RENDERER._resolve_series_name({"footer": "中欧 · 会客厅"}, {"display_name": "默认品牌配置"}), "中欧 · 会客厅")

    def test_sfx_planner_sprint3_rhythm_mapping(self) -> None:
        handoff = _sample_3min_interview_handoff()
        ep = _sprint3_effective_plan()
        ov_spec = AUTO_SPEC.auto_plan_overlay_spec(
            handoff,
            effective_plan=ep,
            aspect="9:16",
            body_start_ms=14000,
            copy_sheet={"hook_phrases": ["孩子不用读大学了"]},
            multicam_plan=_sample_multicam_plan(),
        )
        sfx_plan = SFX_PLANNER.build_sfx_plan(
            handoff,
            overlay_spec=ov_spec,
            effective_plan=ep,
            density="standard",
            schema_version="talkcut.sfx_plan/v2",
        )
        self.assertEqual(validate_contract(sfx_plan, SCHEMA_SFX_PLAN_V2), [])
        events = sfx_plan["events"]
        by_ref = {str(e.get("trigger_ref_id") or ""): e for e in events}

        # 1) 开场钩子 popIn（Sprint 4 liuqin-hook-burst）-> whoosh_fast (-9.5dB) + impact_sub (-11.5dB)，均豁免 VAD
        hook_ev = [
            e for e in events
            if e.get("trigger_source") == "overlay_event"
            and "hook" in str(e.get("trigger_ref_id", ""))
            and not str(e.get("trigger_ref_id", "")).endswith("__sub")
        ]
        hook_sub = [
            e for e in events
            if e.get("trigger_source") == "overlay_event"
            and "hook" in str(e.get("trigger_ref_id", ""))
            and str(e.get("trigger_ref_id", "")).endswith("__sub")
        ]
        self.assertTrue(hook_ev, "开场钩子应配 whoosh_fast 冲击音效")
        self.assertEqual(hook_ev[0]["category"], "whoosh_fast")
        self.assertFalse(hook_ev[0]["vad_ducked"])
        self.assertAlmostEqual(float(hook_ev[0]["envelope"]["gain_db"]), -9.5, delta=0.5)
        self.assertTrue(hook_sub, "开场钩子峰值点应叠加 impact_sub 托底")
        self.assertEqual(hook_sub[0]["category"], "impact_sub")
        self.assertFalse(hook_sub[0]["vad_ducked"])
        self.assertAlmostEqual(float(hook_sub[0]["envelope"]["gain_db"]), -11.5, delta=0.5)

        # 2) 3 处 S3/Sprint 4 gold-seal-slam 双金框盖章 -> stamp_thud @ -9.0dB + impact_sub @ -11.0dB（不受 VAD 压低）
        slam_primary = [
            e for e in events
            if e.get("trigger_source") == "overlay_event"
            and "slam" in str(e.get("trigger_ref_id", ""))
            and not str(e.get("trigger_ref_id", "")).endswith("__sub")
        ]
        slam_sub = [
            e for e in events
            if e.get("trigger_source") == "overlay_event"
            and "slam" in str(e.get("trigger_ref_id", ""))
            and str(e.get("trigger_ref_id", "")).endswith("__sub")
        ]
        self.assertEqual(len(slam_primary), 3, f"3 处金框盖章应各配 1 声 stamp_thud，实际 refs={list(by_ref.keys())}")
        self.assertEqual(len(slam_sub), 3, f"3 处金框盖章应各叠 1 声 impact_sub，实际 refs={list(by_ref.keys())}")
        for se in slam_primary:
            self.assertEqual(se["category"], "stamp_thud")
            self.assertFalse(se["vad_ducked"])
            self.assertAlmostEqual(float(se["envelope"]["gain_db"]), -9.0, delta=0.5)
        for se in slam_sub:
            self.assertEqual(se["category"], "impact_sub")
            self.assertFalse(se["vad_ducked"])
            self.assertAlmostEqual(float(se["envelope"]["gain_db"]), -11.0, delta=0.5)

        # 3) S4 毛玻璃名牌 -> pop_soft @ -16.5dB（若撞 VAD 再退 3dB 至 -19.5dB）
        lt_sfx = [e for e in events if e.get("trigger_source") == "overlay_event" and "lt_" in str(e.get("trigger_ref_id", ""))]
        self.assertGreaterEqual(len(lt_sfx), 1)
        for le in lt_sfx:
            self.assertEqual(le["category"], "pop_soft")
            self.assertLessEqual(float(le["envelope"]["gain_db"]), -16.0)

        # 4) 章节切换 -> chapter_chime @ -13.5dB（若撞 VAD 再退 3dB 至 -16.5dB）
        ch_sfx = [e for e in events if e.get("trigger_source") == "chapter_start"]
        self.assertGreaterEqual(len(ch_sfx), 1)
        for ce in ch_sfx:
            self.assertEqual(ce["category"], "chapter_chime")
            self.assertLessEqual(float(ce["envelope"]["gain_db"]), -13.0)

    # ------------------------------------------------------------------
    # 6. Chrome CDP 实跑 ProRes 4444 Alpha 冒烟验证
    # ------------------------------------------------------------------
    def test_chrome_cdp_prores4444_smoke(self) -> None:
        adapter = HF_ADAPTER.HyperFramesAdapter(allow_pillow_fallback=False)
        if not adapter.has_browser_renderer():
            self.skipTest("当前环境无本机 Chrome/ffmpeg，跳过真机 CDP 渲染冒烟")
        canvas = {"width": 1080, "height": 1920, "fps": 12, "duration_ms": 1000}
        compiled = SPEC_COMPILER.compile_overlay_spec({
            "schema_version": "talkcut.overlay_spec/v1",
            "project_id": "s3-smoke",
            "cut_name": "default",
            "canvas": canvas,
            "theme_tokens": {"primary": "#E7C86F", "accent": "#2EC9F3"},
            "backend": {"preferred": "hyperframes", "codec": "prores_4444"},
            "events": [
                {
                    "event_id": "smoke_stamp",
                    "kind": "slam",
                    "start_ms": 0,
                    "end_ms": 500,
                    "position": {"x": 540, "y": 1240, "anchor": "center"},
                    "size": {"width": 756, "height": 220},
                    "payload": {
                        "craft_style": "s3_gold_stamp",
                        "text": "AI重构一切",
                        "double_gold_frame": True,
                        "tilt_deg": -2.0,
                    },
                    "style": {"color": "#F5D67B", "accent_color": "#E7C86F", "font_size": 84},
                }
            ],
        })
        with tempfile.TemporaryDirectory() as tmp:
            res = adapter.render_windows(
                compiled["render_windows"],
                canvas,
                {"primary": "#E7C86F", "accent": "#2EC9F3"},
                Path(tmp),
                codec="prores_4444",
            )
            self.assertEqual(len(res), 1)
            mov_path = Path(tmp) / f"{compiled['render_windows'][0]['window_id']}.mov"
            self.assertTrue(mov_path.is_file())
            probe = HF_ADAPTER.probe_alpha_non_empty(mov_path, window=compiled["render_windows"][0])
            self.assertTrue(probe["ok"], msg=json.dumps(probe, ensure_ascii=False))
            self.assertEqual(probe["codec_name"], "prores")
            self.assertEqual(probe["alpha_min"], 0)
            self.assertGreater(probe["alpha_max"], 200)


if __name__ == "__main__":
    unittest.main()
