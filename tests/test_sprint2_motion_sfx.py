from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from cutpoint_lab.contracts import SCHEMA_OVERLAY_SPEC, SCHEMA_SFX_PLAN_V2, validate_contract
from cutpoint_lab.style_pack import resolve_effective_plan


REPO_ROOT = Path(__file__).resolve().parents[1]
OVERLAY_DIR = REPO_ROOT / "plugins" / "overlay_bridge"
SFX_DIR = REPO_ROOT / "plugins" / "sfx_engine"


def _load_mod(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


for _d in (OVERLAY_DIR, SFX_DIR):
    if str(_d) not in sys.path:
        sys.path.insert(0, str(_d))

auto_spec_mod = _load_mod("auto_spec", OVERLAY_DIR / "auto_spec.py")
spec_mod = _load_mod("spec_compiler", OVERLAY_DIR / "spec_compiler.py")
rk_mod = _load_mod("rk_adapter", OVERLAY_DIR / "rk_adapter.py")
hf_mod = _load_mod("hyperframes_adapter", OVERLAY_DIR / "hyperframes_adapter.py")
qc_mod = _load_mod("visual_qc", OVERLAY_DIR / "visual_qc.py")
worker_mod = _load_mod("overlay_bridge_worker", OVERLAY_DIR / "worker.py")
sfx_planner_mod = _load_mod("sfx_planner_s2", SFX_DIR / "planner.py")


def _sample_interview_handoff() -> dict[str, Any]:
    """构造 3 分钟（180s）双人深度访谈 handoff，覆盖冷开场 + 3 幕正文 + 2 位出镜人物。"""

    return {
        "schema_version": "talkcut.handoff/v1",
        "mode": "from_talkcut",
        "project_id": "20261130-interview-flagship",
        "cut_name": "default",
        "source": {"path": "raw.mp4", "duration_ms": 200000, "width": 1920, "height": 1080, "fps": 30.0},
        "edited": {
            "video_rel_path": "exports/edited.mp4",
            "duration_ms": 180000,
            "width": 1080,
            "height": 1920,
            "fps": 30.0,
        },
        "speakers": [
            {"speaker_id": "guest", "name": "刘擎", "en_name": "Qing Liu", "title": "华东师范大学教授", "org": "政治学系"},
            {"speaker_id": "host", "name": "Joan", "title": "主持人", "org": "Joan姐会客厅"},
        ],
        "chapters": [
            {"id": "ch_open", "start_ms": 0, "end_ms": 18000, "title": "冷开场金句"},
            {"id": "ch_1", "start_ms": 18000, "end_ms": 72000, "title": "第一幕：为什么独立更难了"},
            {"id": "ch_2", "start_ms": 72000, "end_ms": 128000, "title": "第二幕：亲密关系的底层逻辑"},
            {"id": "ch_3", "start_ms": 128000, "end_ms": 180000, "title": "第三幕：人不一定要爱情，但要有爱"},
        ],
        "quotes": [
            {"start_ms": 2200, "end_ms": 4800, "text": "人不一定要爱情，但要有爱"},
            {"start_ms": 9600, "end_ms": 12400, "text": "优秀女性的孤独是时代课题"},
            {"start_ms": 42000, "end_ms": 44500, "short_text": "底层逻辑变了", "text": "亲密关系的底层逻辑已经彻底变了"},
            {"start_ms": 96000, "end_ms": 98500, "short_text": "真正的护城河", "text": "真诚共情才是关系里真正的护城河"},
            {"start_ms": 150000, "end_ms": 152500, "short_text": "不要怕脆弱", "text": "不要怕暴露脆弱，爱才会真正发生"},
        ],
        "segments": [
            {"id": "s1", "start_ms": 1000, "end_ms": 5000, "speaker": "guest", "text": "其实人不一定要爱情，但人一定要有爱。"},
            {"id": "s2", "start_ms": 8500, "end_ms": 13500, "speaker": "host", "text": "很多优秀女性觉得越独立越难遇到同频的人。"},
            {"id": "s3", "start_ms": 18200, "end_ms": 26000, "speaker": "host", "text": "欢迎刘擎老师做客会客厅，今天我们聊聊现代亲密关系。"},
            {"id": "s4", "start_ms": 27000, "end_ms": 36000, "speaker": "guest", "text": "谢谢Joan，我觉得这个问题背后其实是代际结构变化。"},
            {"id": "s5", "start_ms": 41500, "end_ms": 49000, "speaker": "guest", "text": "因为婚姻的底层逻辑变了，不再只是经济合伙。"},
            {"id": "s6", "start_ms": 73000, "end_ms": 84000, "speaker": "guest", "text": "当我们进入第二幕，最重要的其实是心理边界的建立。"},
            {"id": "s7", "start_ms": 95500, "end_ms": 105000, "speaker": "guest", "text": "真诚共情才是关系里真正的护城河。"},
            {"id": "s8", "start_ms": 129000, "end_ms": 141000, "speaker": "host", "text": "那对于当下还在犹豫的年轻人，您最想送他们哪句话？"},
            {"id": "s9", "start_ms": 149500, "end_ms": 162000, "speaker": "guest", "text": "不要怕暴露脆弱，真正的爱是在不完美里长出来的。"},
        ],
        "cuts": [
            {"cut_index": 0, "timeline_ms": 8000, "kind": "sentence_cut", "section": "opening"},
            {"cut_index": 1, "timeline_ms": 72000, "kind": "sentence_cut", "section": "body"},
            {"cut_index": 2, "timeline_ms": 110000, "kind": "sentence_cut", "section": "body"},
        ],
        "cuts_ms": [8000, 72000, 110000],
        "qc": {
            "machine_qc": {"status": "pass"},
            "semantic_review": {"status": "pass"},
            "copy_confirmation": {"status": "confirmed"},
            "human_review": {"status": "pending"},
        },
    }


def _flagship_effective_plan() -> dict[str, Any]:
    return {
        "schema": "talkcut.effective_plan/v1",
        "pack_id": "signature-interview-v1",
        "pacing": {
            "hook_first_enabled": True,
            "cold_open_max_s": 20.0,
            "pause_retention": "reflective",
        },
        "typography": {
            "font_family_title": "Songti SC",
            "font_family_subtitle": "PingFang SC",
            "keyword_highlight_color": "#F5C451",
            "secondary_accent_color": "#24CDFB",
            "word_karaoke_enabled": False,
        },
        "overlay": {
            "auto_overlay_enabled": True,
            "forbidden_overlay_types": ["wordKaraoke"],
            "auto_overlay_rules": {
                "opening_frosted_title": {
                    "enabled": True,
                    "frosted_backdrop": True,
                    "appear_section": "body",
                    "delay_s": 0.4,
                    "duration_s": 4.8,
                    "blur_sigma": 18,
                    "tint_rgba": "rgba(18,22,30,0.42)",
                },
                "lower_third": {
                    "enabled": True,
                    "frosted_backdrop": True,
                    "y_ratio": 0.56,
                    "duration_s": 5.5,
                    "max_per_speaker": 1,
                },
                "opening_hook_pop": {
                    "enabled": True,
                    "event_type": "popIn",
                    "accent_color": "#24CDFB",
                    "max_count": 2,
                },
                "body_keypoint_slam": {
                    "enabled": True,
                    "event_type": "slam",
                    "accent_color": "#F5C451",
                    "min_gap_s": 45,
                    "max_count": 3,
                },
            },
        },
        "audio": {
            "gain_mode": "macro_swell",
            "bgm_mode": "segmented",
            "dry_windows_enabled": True,
            "outro_fade_sec": 1.2,
            "overlay_sfx_enabled": True,
            "transition_whoosh_scope": "opening_and_chapter",
            "sfx_event_map": {
                "opening_hook": "whoosh_soft",
                "frosted_title": "whoosh_soft",
                "chapter_start": "chapter_chime",
                "slam": "stamp_thud",
                "popIn": "pop_soft",
                "lowerThird": "pop_soft",
            },
        },
    }


class Sprint2AutoSpecAndFrostedRegionsTests(unittest.TestCase):
    def test_auto_plan_916_and_169_contract_qc_frosted_regions_and_guardrails(self) -> None:
        handoff = _sample_interview_handoff()
        plan = _flagship_effective_plan()
        # 显式开启旧式开场钩子，覆盖兼容路径；统一字幕默认关闭该叠层。
        plan["overlay"]["opening_captions_enabled"] = True
        copy_sheet = {
            "title": "现代亲密关系的破局之道",
            "subtitle": "刘擎 × Joan 深度对话",
            "badge": "中欧 · 会客厅",
        }
        # 故意把一条空镜压在 42s 附近，验证 slam 自动避让空镜
        broll_plan = {
            "status": "locked",
            "assets_ready": True,
            "slots": [
                {"slot_id": "br_conflict", "enabled": True, "start_ms": 41000, "end_ms": 45000, "mode": "cover"}
            ],
        }

        for aspect, expected_size in (("9:16", (1080, 1920)), ("16:9", (1920, 1080))):
            spec = auto_spec_mod.auto_plan_overlay_spec(
                handoff,
                effective_plan=plan,
                aspect=aspect,
                copy_sheet=copy_sheet,
                broll_plan=broll_plan,
            )
            # 1. 强校验 Layer 1 contracts.py 与 spec_compiler 均 100% 通过
            self.assertEqual(validate_contract(spec, SCHEMA_OVERLAY_SPEC), [])
            self.assertEqual(spec_mod.validate_overlay_spec(spec), [])
            self.assertEqual((spec["canvas"]["width"], spec["canvas"]["height"]), expected_size)

            # 2. 硬守卫：绝不产出被 forbidden_overlay_types 禁用的 wordKaraoke
            kinds = [e["kind"] for e in spec["events"]]
            self.assertNotIn("wordKaraoke", kinds)

            # 3. 校验毛玻璃标题卡（body_start_ms=18000 + 400ms = 18400ms，持续 4800ms）
            title_evs = [
                e for e in spec["events"]
                if e["kind"] in ("chapterCard", "frostedTitleCard") and e["payload"].get("frosted_backdrop")
            ]
            self.assertEqual(len(title_evs), 1)
            tev = title_evs[0]
            self.assertEqual(tev["start_ms"], 18400)
            self.assertEqual(tev["end_ms"], 18400 + 4800)
            self.assertEqual(tev["payload"]["title"], "现代亲密关系的破局之道")
            self.assertEqual(tev["payload"]["badge"], "中欧 · 会客厅")

            # 4. 校验人物抬头名牌（2 位主要人物，各 1 次，停留 5.5s，且与标题卡无重叠）
            lt_evs = [e for e in spec["events"] if e["kind"] == "lowerThird"]
            self.assertEqual(len(lt_evs), 2)
            for ltev in lt_evs:
                self.assertEqual(ltev["end_ms"] - ltev["start_ms"], 5500)
                self.assertTrue(ltev["payload"]["frosted_backdrop"])
                self.assertGreaterEqual(ltev["start_ms"], tev["end_ms"])
                if aspect == "9:16":
                    # 9:16 名牌落在安全区，且与统一字幕基线 y=1620 保持清晰间距。
                    x1 = ltev["position"]["x"]
                    x2 = x1 + ltev["size"]["width"]
                    self.assertGreaterEqual(x1 / 1080.0, 0.05)
                    self.assertLessEqual(x2 / 1080.0, 0.85)
                    lt_y = ltev["position"]["y"]
                    lt_h = ltev["size"]["height"]
                    self.assertGreaterEqual(lt_y, 1280)
                    self.assertLessEqual(lt_y, 1310)
                    self.assertGreaterEqual(1620 - (lt_y + lt_h), 40)

            # 5. 显式兼容开场钩子：双色粗衬线 popIn（主色 #FFFFFF + 核心词 #2EC9F3，1–2 个，≤14 字）
            pop_evs = [e for e in spec["events"] if e["kind"] == "popIn"]
            self.assertGreaterEqual(len(pop_evs), 1)
            self.assertLessEqual(len(pop_evs), 2)
            for pev in pop_evs:
                self.assertLess(pev["end_ms"], 18000)
                self.assertEqual(pev["style"]["color"], "#FFFFFF")
                self.assertEqual(pev["style"]["accent_color"], "#2EC9F3")
                self.assertTrue(pev.get("suppress_ass"))
                self.assertLessEqual(len(pev["payload"]["text"]), 14)

            # 6. 校验正文 slam 重击盖章（2–3 处，间距 >= 45s，严格避开 41s..45s 空镜与 lowerThird）
            slam_evs = [e for e in spec["events"] if e["kind"] == "slam"]
            self.assertGreaterEqual(len(slam_evs), 2)
            self.assertLessEqual(len(slam_evs), 3)
            for s1, s2 in zip(slam_evs, slam_evs[1:]):
                self.assertGreaterEqual(s2["start_ms"] - s1["start_ms"], 45000)
            for sev in slam_evs:
                self.assertGreaterEqual(sev["start_ms"], 18000)
                # 不与 41000..45000 空镜重叠
                self.assertFalse(sev["start_ms"] < 45000 and sev["end_ms"] > 41000)
                for ltev in lt_evs:
                    self.assertFalse(sev["start_ms"] < ltev["end_ms"] and sev["end_ms"] > ltev["start_ms"])

            # 7. 校验 frosted_regions 结构完整、像素偶数对齐且与前景精确重合
            regions = spec["frosted_regions"]
            self.assertEqual(len(regions), 3)  # 1 标题卡 + 2 人物名牌
            required_keys = {
                "id", "x", "y", "w", "h", "radius", "blur_sigma",
                "tint_hex", "tint_alpha", "start_ms", "end_ms", "fade_in_ms", "fade_out_ms",
            }
            for reg in regions:
                self.assertTrue(required_keys.issubset(reg.keys()))
                self.assertEqual(reg["x"] % 2, 0)
                self.assertEqual(reg["y"] % 2, 0)
                self.assertEqual(reg["w"] % 2, 0)
                self.assertEqual(reg["h"] % 2, 0)
                self.assertGreater(reg["w"], 0)
                self.assertGreater(reg["h"], 0)
                self.assertLessEqual(reg["x"] + reg["w"], expected_size[0])
                self.assertLessEqual(reg["y"] + reg["h"], expected_size[1])
                self.assertGreater(reg["end_ms"], reg["start_ms"])
                self.assertEqual(reg["tint_hex"], "#12161E")

            # 8. Visual QC 零报错、零越界、零时间轴冲突
            qc_res = qc_mod.run_visual_qc(spec)
            self.assertEqual(qc_res["status"], "pass", msg=json.dumps(qc_res, ensure_ascii=False))
            self.assertTrue(qc_res["summary"]["auto_approve_allowed"])

    def test_forbidden_overlay_types_blocks_requested_kinds_and_disabled_auto_overlay(self) -> None:
        handoff = _sample_interview_handoff()
        plan = _flagship_effective_plan()
        plan["overlay"]["forbidden_overlay_types"] = ["wordKaraoke", "slam", "popIn"]
        spec = auto_spec_mod.auto_plan_overlay_spec(handoff, effective_plan=plan, aspect="9:16")
        kinds = {e["kind"] for e in spec["events"]}
        self.assertNotIn("wordKaraoke", kinds)
        self.assertNotIn("slam", kinds)
        self.assertNotIn("popIn", kinds)
        self.assertIn("lowerThird", kinds)

        plan_off = _flagship_effective_plan()
        plan_off["overlay"]["auto_overlay_enabled"] = False
        spec_off = auto_spec_mod.auto_plan_overlay_spec(handoff, effective_plan=plan_off, aspect="9:16")
        self.assertEqual(spec_off["events"], [])
        self.assertEqual(spec_off["frosted_regions"], [])
        self.assertEqual(validate_contract(spec_off, SCHEMA_OVERLAY_SPEC), [])

    def test_worker_auto_plan_and_compile_expose_frosted_regions(self) -> None:
        handoff = _sample_interview_handoff()
        plan = _flagship_effective_plan()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            req_p = root / "req.json"
            out_p = root / "out.json"
            spec_disk = root / "overlay_spec.json"
            req_p.write_text(
                json.dumps(
                    {
                        "schema_version": "talkcut.plugin_req/v1",
                        "action": "auto_plan",
                        "params": {
                            "handoff": handoff,
                            "effective_plan": plan,
                            "aspect": "9:16",
                            "out_spec_path": str(spec_disk),
                        },
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            rc = worker_mod.main(["--action", "auto-plan", "--in", str(req_p), "--out", str(out_p), "--workdir", tmp])
            self.assertEqual(rc, 0)
            res = json.loads(out_p.read_text(encoding="utf-8"))
            self.assertTrue(res["ok"])
            self.assertTrue(spec_disk.is_file())
            data = res["data"]
            self.assertGreaterEqual(len(data["frosted_regions"]), 2)
            self.assertEqual(validate_contract(data["overlay_spec"], SCHEMA_OVERLAY_SPEC), [])


class Sprint2DualChannelRenderAndFallbackTests(unittest.TestCase):
    def _tiny_4card_spec(self, *, width: int = 1080, height: int = 1920, duration_ms: int = 2000) -> dict[str, Any]:
        is_p = height >= width
        return {
            "schema_version": "talkcut.overlay_spec/v1",
            "project_id": "s2-render-smoke",
            "cut_name": "default",
            "canvas": {
                "width": width,
                "height": height,
                "fps": 24.0,
                "duration_ms": duration_ms,
                "aspect_ratio": "9x16" if is_p else "16x9",
            },
            "backend": {"preferred": "auto", "codec": "prores_4444", "pad_ms": 0},
            "theme_tokens": {
                "primary": "#F5C451",
                "accent": "#24CDFB",
                "text_primary": "#F9F6F0",
                "title_font_family": "Songti SC",
            },
            "events": [
                {
                    "event_id": "ev_ftc",
                    "kind": "frostedTitleCard",
                    "start_ms": 0,
                    "end_ms": duration_ms,
                    "position": {"x": 72 if is_p else 112, "y": 216 if is_p else 108, "anchor": "topLeft"},
                    "size": {"width": 820, "height": 228 if is_p else 204},
                    "payload": {
                        "badge": "深度对话",
                        "title": "AI 时代人的护城河",
                        "subtitle": "刘擎 × Joan",
                        "frosted_backdrop": True,
                    },
                },
                {
                    "event_id": "ev_lt",
                    "kind": "lowerThird",
                    "start_ms": 0,
                    "end_ms": duration_ms,
                    "position": {"x": 68 if is_p else 112, "y": 1076 if is_p else 734, "anchor": "topLeft"},
                    "size": {"width": 660 if is_p else 620, "height": 152 if is_p else 144},
                    "payload": {"name": "刘擎", "title": "教授", "frosted_backdrop": True, "side": "left"},
                },
                {
                    "event_id": "ev_pop",
                    "kind": "popIn",
                    "start_ms": 0,
                    "end_ms": duration_ms // 2,
                    "position": {"x": 490 if is_p else 960, "y": 1340 if is_p else 540, "anchor": "center"},
                    "style": {"color": "#24CDFB", "font_size": 68 if is_p else 60},
                    "payload": {"text": "人不一定要爱情，但要有爱"},
                },
                {
                    "event_id": "ev_slam",
                    "kind": "slam",
                    "start_ms": duration_ms // 2,
                    "end_ms": duration_ms,
                    "position": {"x": 490 if is_p else 960, "y": 1440 if is_p else 540, "anchor": "center"},
                    "style": {"color": "#F5C451", "font_size": 104 if is_p else 92},
                    "payload": {"text": "底层逻辑", "subtext": "工程闭环"},
                },
            ],
        }

    def test_rk_cli_spec_compiles_all_4_hero_cards_with_valid_schema(self) -> None:
        spec = self._tiny_4card_spec(width=1920, height=1080)
        compiled = spec_mod.compile_overlay_spec(spec, backend_name="rk")
        self.assertEqual(len(compiled["frosted_regions"]), 2)
        cli_spec, unsupported = rk_mod.compile_window_to_rk_cli_spec(
            compiled["render_windows"][0],
            compiled["spec"]["canvas"],
            compiled["spec"]["theme_tokens"],
        )
        self.assertEqual(unsupported, [])
        self.assertIsInstance(cli_spec["theme"]["font"], dict)
        self.assertGreaterEqual(len(cli_spec["layers"]), 6)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要 ffmpeg 与 ffprobe")
    def test_pillow_fallback_and_rk_timeout_graceful_degradation_produce_real_alpha_mov(self) -> None:
        spec = self._tiny_4card_spec(width=640, height=360, duration_ms=1000)
        # 调小坐标匹配 640x360 测试画布
        spec["events"][0]["position"] = {"x": 20, "y": 20, "anchor": "topLeft"}
        spec["events"][0]["size"] = {"width": 400, "height": 120}
        spec["events"][1]["position"] = {"x": 20, "y": 210, "anchor": "topLeft"}
        spec["events"][1]["size"] = {"width": 340, "height": 100}
        spec["events"][2]["position"] = {"x": 320, "y": 180, "anchor": "center"}
        spec["events"][3]["position"] = {"x": 320, "y": 180, "anchor": "center"}
        compiled = spec_mod.compile_overlay_spec(spec, backend_name="hyperframes")

        with tempfile.TemporaryDirectory(prefix="s2-fallback-") as tmp:
            root = Path(tmp)
            # 1. 无 Chrome 时 HyperFrames 自动降级 Pillow PNG -> ProRes 4444 .mov
            if hf_mod._pillow_available():
                hf_no_chrome = hf_mod.HyperFramesAdapter(chrome_bin="", hyperframes_cmd=[], allow_pillow_fallback=True)
                clips = hf_no_chrome.render_windows(
                    compiled["render_windows"],
                    compiled["spec"]["canvas"],
                    compiled["spec"]["theme_tokens"],
                    root / "pillow_out",
                )
                self.assertEqual(len(clips), 1)
                self.assertEqual(clips[0]["render_engine"], "pillow_fallback")
                probe = hf_mod.probe_alpha_non_empty(clips[0]["path"], sample_sec=0.6)
                self.assertTrue(probe["ok"], msg=str(probe))
                self.assertEqual(probe["codec_name"], "prores")
                self.assertIn("yuva", probe["pix_fmt"])
                self.assertTrue(probe["non_empty_alpha"])
            elif shutil.which("uv") is not None:
                # Layer 1 根环境无 Pillow，借 plugins/overlay_bridge 隔离环境真跑 Pillow 降级路径
                spec_p = root / "pillow_spec.json"
                spec_p.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
                py_code = (
                    f"import json, sys; sys.path.insert(0, {str(OVERLAY_DIR)!r}); "
                    "import spec_compiler, hyperframes_adapter; "
                    f"sp = json.loads(open({str(spec_p)!r}, encoding='utf-8').read()); "
                    "comp = spec_compiler.compile_overlay_spec(sp, backend_name='hyperframes'); "
                    "hf = hyperframes_adapter.HyperFramesAdapter(chrome_bin='', hyperframes_cmd=[], allow_pillow_fallback=True); "
                    f"clips = hf.render_windows(comp['render_windows'], comp['spec']['canvas'], comp['spec']['theme_tokens'], {str(root / 'pillow_out')!r}); "
                    "probe = hyperframes_adapter.probe_alpha_non_empty(clips[0]['path'], sample_sec=0.6); "
                    "print(json.dumps({'engine': clips[0]['render_engine'], 'probe': probe}))"
                )
                env = dict(os.environ)
                env["UV_PROJECT_ENVIRONMENT"] = str(root / "ov_venv")
                proc = subprocess.run(
                    ["uv", "run", "--project", str(OVERLAY_DIR), "--no-dev", "python", "-c", py_code],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=True,
                )
                res_obj = json.loads(proc.stdout.strip().splitlines()[-1])
                self.assertEqual(res_obj["engine"], "pillow_fallback")
                self.assertTrue(res_obj["probe"]["ok"], msg=str(res_obj))
                self.assertEqual(res_obj["probe"]["codec_name"], "prores")
                self.assertTrue(res_obj["probe"]["non_empty_alpha"])

            # 2. 模拟 rk 超时 -> RkAdapter 自动平滑降级到 HyperFrames/Pillow，绝不出空片
            fake_rk = rk_mod.RkAdapter(rk_cmd=["/bin/echo"])
            fb_clips: list[dict[str, Any]] = []
            if hf_mod.HyperFramesAdapter().is_available()[0]:
                with mock.patch.object(
                    rk_mod.subprocess,
                    "run",
                    side_effect=subprocess.TimeoutExpired(cmd=["rk", "overlay"], timeout=1.0),
                ):
                    fb_clips = fake_rk.render_windows(
                        compiled["render_windows"],
                        compiled["spec"]["canvas"],
                        compiled["spec"]["theme_tokens"],
                        root / "rk_fb_out",
                        allow_fallback=True,
                    )
                self.assertEqual(len(fb_clips), 1)
                self.assertIn("fallback", fb_clips[0]["backend"])
                self.assertTrue(fb_clips[0]["fallback_reason"])
                self.assertTrue(Path(fb_clips[0]["path"]).is_file())
                probe_fb = hf_mod.probe_alpha_non_empty(fb_clips[0]["path"], sample_sec=0.6)
                self.assertTrue(probe_fb["ok"], msg=str(probe_fb))
                self.assertEqual(probe_fb["codec_name"], "prores")
                self.assertIn("yuva", probe_fb["pix_fmt"])

    @unittest.skipUnless(
        rk_mod.find_rk_binary()[0] is not None and shutil.which("ffprobe") is not None,
        "需要本机 rk 与 ffprobe 执行 2 秒实渲冒烟",
    )
    def test_real_2s_rk_transparent_mov_and_worker_render_action(self) -> None:
        spec = self._tiny_4card_spec(width=1080, height=1920, duration_ms=2000)
        with tempfile.TemporaryDirectory(prefix="s2-rk-2s-") as tmp:
            root = Path(tmp)
            req_p = root / "render_req.json"
            out_p = root / "render_out.json"
            req_p.write_text(
                json.dumps(
                    {
                        "schema_version": "talkcut.plugin_req/v1",
                        "action": "render",
                        "params": {
                            "overlay_spec": spec,
                            "backend": "rk",
                            "skip_qc": True,
                            "out_dir": str(root / "overlays"),
                        },
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            rc = worker_mod.main(["--action", "render", "--in", str(req_p), "--out", str(out_p), "--workdir", tmp])
            self.assertEqual(rc, 0)
            envelope = json.loads(out_p.read_text(encoding="utf-8"))
            self.assertTrue(envelope["ok"], msg=str(envelope))
            data = envelope["data"]
            self.assertEqual(len(data["frosted_regions"]), 2)
            self.assertEqual(len(data["clips"]), 1)
            mov_path = Path(data["clips"][0]["path"])
            self.assertTrue(mov_path.is_file())
            self.assertEqual(data["render_windows"][0]["path"], str(mov_path))

            probe = hf_mod.probe_alpha_non_empty(mov_path, sample_sec=1.2)
            self.assertTrue(probe["ok"], msg=str(probe))
            self.assertEqual(probe["codec_name"], "prores")
            self.assertIn(probe["pix_fmt"], {"yuva444p10le", "yuva444p12le"})
            if probe.get("alpha_min") is not None:
                self.assertEqual(probe["alpha_min"], 0)
                self.assertGreater(probe["alpha_max"], 200)


class Sprint2SfxPlannerLinkageTests(unittest.TestCase):
    def test_opening_and_chapter_scope_and_sfx_event_map_natural_linkage(self) -> None:
        handoff = _sample_interview_handoff()
        plan_cfg = _flagship_effective_plan()
        # 此用例覆盖开场钩子与 SFX 的兼容联动，显式选择旧式开场叠层。
        plan_cfg["overlay"]["opening_captions_enabled"] = True
        overlay_spec = auto_spec_mod.auto_plan_overlay_spec(
            handoff,
            effective_plan=plan_cfg,
            aspect="9:16",
            copy_sheet={"title": "亲密关系破局", "subtitle": "刘擎 × Joan"},
        )
        # 额外补充正文 popIn + 章节转场 + 非章节正文转场，完整验证 opening_and_chapter 语义
        overlay_spec["events"].extend(
            [
                {
                    "event_id": "ov_open_trans",
                    "kind": "transition",
                    "renderer_track": "ffmpeg_native",
                    "section": "opening",
                    "start_ms": 6200,
                    "end_ms": 6500,
                    "payload": {"type": "flash_white"},
                },
                {
                    "event_id": "ov_body_pop_extra",
                    "kind": "popIn",
                    "renderer_track": "overlay_alpha",
                    "section": "body",
                    "start_ms": 58000,
                    "end_ms": 60000,
                    "payload": {"text": "正文强调句"},
                },
                {
                    "event_id": "ov_body_non_ch_trans",
                    "kind": "transition",
                    "renderer_track": "ffmpeg_native",
                    "section": "body",
                    "start_ms": 85000,
                    "end_ms": 85300,
                    "payload": {"type": "zoom_cut"},
                },
            ]
        )

        sfx_plan = sfx_planner_mod.build_sfx_plan(
            handoff,
            overlay_spec=overlay_spec,
            effective_plan=plan_cfg,
            opening_end_ms=18000,
            density="standard",
        )
        self.assertEqual(sfx_plan["schema_version"], SCHEMA_SFX_PLAN_V2)
        self.assertEqual(validate_contract(sfx_plan, SCHEMA_SFX_PLAN_V2), [])
        self.assertEqual(sfx_plan["style_audio_applied"]["transition_whoosh_scope"], "opening_and_chapter")

        ev_by_ref = {e["trigger_ref_id"]: e for e in sfx_plan["events"]}

        # 1. 开场钩子 popIn -> whoosh_soft
        self.assertIn("ov_hook_pop_01", ev_by_ref)
        self.assertEqual(ev_by_ref["ov_hook_pop_01"]["category"], "whoosh_soft")

        # 2. 毛玻璃开场标题卡 -> whoosh_soft
        self.assertIn("ov_frosted_title_01", ev_by_ref)
        self.assertEqual(ev_by_ref["ov_frosted_title_01"]["category"], "whoosh_soft")

        # 3. 人物名牌 lowerThird -> pop_soft（Sprint 4 轻巧清晰：基础 -16.5dB，若命中人声 VAD 再退 3dB 至 -19.5dB）
        self.assertIn("ov_lt_01", ev_by_ref)
        self.assertEqual(ev_by_ref["ov_lt_01"]["category"], "pop_soft")
        self.assertLessEqual(ev_by_ref["ov_lt_01"]["envelope"]["gain_db"], -16.5)

        # 4. 正文 slam -> stamp_thud @ -9.0dB + 叠层 impact_sub @ -11.0dB（不因人声被 VAD 退让）
        slam_primary_refs = [
            ref for ref in ev_by_ref if ref.startswith("ov_slam_") and not ref.endswith("__sub")
        ]
        slam_sub_refs = [
            ref for ref in ev_by_ref if ref.startswith("ov_slam_") and ref.endswith("__sub")
        ]
        self.assertGreaterEqual(len(slam_primary_refs), 2)
        self.assertEqual(len(slam_sub_refs), len(slam_primary_refs))
        for sref in slam_primary_refs:
            self.assertEqual(ev_by_ref[sref]["category"], "stamp_thud")
            self.assertFalse(ev_by_ref[sref]["vad_ducked"])
            self.assertAlmostEqual(ev_by_ref[sref]["envelope"]["gain_db"], -9.0, places=2)
        for sub_ref in slam_sub_refs:
            self.assertEqual(ev_by_ref[sub_ref]["category"], "impact_sub")
            self.assertFalse(ev_by_ref[sub_ref]["vad_ducked"])
            self.assertAlmostEqual(ev_by_ref[sub_ref]["envelope"]["gain_db"], -11.0, places=2)

        # 5. 正文普通 popIn -> pop_soft
        self.assertIn("ov_body_pop_extra", ev_by_ref)
        self.assertEqual(ev_by_ref["ov_body_pop_extra"]["category"], "pop_soft")

        # 6. 正文章节切换（72s / 128s）触发 chapter_chime（柔和 -18dB 或 VAD 退让）
        self.assertIn("ch_2", ev_by_ref)
        self.assertEqual(ev_by_ref["ch_2"]["category"], "chapter_chime")
        self.assertIn("ch_3", ev_by_ref)
        self.assertEqual(ev_by_ref["ch_3"]["category"], "chapter_chime")

        # 7. opening_and_chapter：开场转场保留，正文非章节随机转场静默
        self.assertIn("ov_open_trans", ev_by_ref)
        self.assertNotIn("ov_body_non_ch_trans", ev_by_ref)

        # 8. 所有绑定资产均为真实存在的内置 CC0 WAV
        for ev in sfx_plan["events"]:
            self.assertTrue(Path(ev["asset"]["local_path"]).is_file())
            self.assertEqual(ev["asset"]["license"], "CC0-1.0")

    def test_ceibs_cinema_restraint_zero_regression(self) -> None:
        handoff = _sample_interview_handoff()
        ceibs = resolve_effective_plan(scene="multi-person-interview", pack_id="ceibs-cinema-restraint")
        overlay_spec = auto_spec_mod.auto_plan_overlay_spec(handoff, aspect="9:16")
        overlay_spec["events"].append(
            {
                "event_id": "ov_open_trans",
                "kind": "transition",
                "renderer_track": "ffmpeg_native",
                "section": "opening",
                "start_ms": 6200,
                "end_ms": 6500,
                "payload": {"type": "flash_white"},
            }
        )
        sfx_plan = sfx_planner_mod.build_sfx_plan(
            handoff,
            overlay_spec=overlay_spec,
            effective_plan=ceibs,
            opening_end_ms=18000,
            density="standard",
        )
        self.assertEqual(validate_contract(sfx_plan, SCHEMA_SFX_PLAN_V2), [])
        refs = [e["trigger_ref_id"] for e in sfx_plan["events"]]
        # ceibs-cinema-restraint: overlay_sfx_enabled=False, transition_whoosh_scope=opening_only
        self.assertEqual(refs, ["ov_open_trans"])


if __name__ == "__main__":
    unittest.main()
