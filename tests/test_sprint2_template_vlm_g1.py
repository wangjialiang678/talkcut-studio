"""Sprint 2 Wave 1 专属单测：旗舰模板配置 + 百炼 VLM 404 降级 + Gate 1 审片页瘦身。"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from cutpoint_lab.contracts import (
    SCHEMA_OVERLAY_SPEC,
    SCHEMA_STYLE_PACK,
    validate_contract,
)
from cutpoint_lab.multicam.review_html import render_multicam_review_html
from cutpoint_lab.prep.probe import resolve_media_tool
from cutpoint_lab.style_pack import (
    discover_style_packs,
    list_style_packs,
    load_style_pack,
    resolve_effective_plan,
    validate_style_pack,
)

# 将 Layer 2 broll_engine 插件目录加入导入路径以便单测 vlm_tagger
_BROLL_PLUGIN_DIR = Path(__file__).resolve().parents[1] / "plugins" / "broll_engine"
if str(_BROLL_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_BROLL_PLUGIN_DIR))

from vlm_tagger import (  # noqa: E402
    CLOUD_VLM_FALLBACK_CHAIN,
    DASHSCOPE_CHAT_URL,
    DEFAULT_CLOUD_VLM_MODEL,
    DualModeVlmClient,
)


def _make_multicam_plan() -> dict:
    return {
        "schema_version": "talkcut.multicam_plan/v1",
        "project_id": "sprint2-demo",
        "cut_name": "default",
        "edit_sha256": "a" * 64,
        "plan_revision": 1,
        "fps_num": 25,
        "fps_den": 1,
        "output_duration_ms": 4000,
        "target_size": [1920, 1080],
        "package_mode": "trusted-edit",
        "available_cameras": ["cam_guest", "cam_host", "cam_wide"],
        "speaker_camera_map": {"0": "cam_guest", "1": "cam_host"},
        "shots": [
            {
                "shot_id": "shot_000",
                "camera_id": "cam_guest",
                "output_start_ms": 0,
                "output_end_ms": 2000,
                "cut_type": "speaker",
                "sync_mode": "locked",
                "locked_by_human": False,
                "pieces": [],
            },
            {
                "shot_id": "shot_001",
                "camera_id": "cam_host",
                "output_start_ms": 2000,
                "output_end_ms": 4000,
                "cut_type": "speaker",
                "sync_mode": "locked",
                "locked_by_human": False,
                "pieces": [],
            },
        ],
        "redaction_zones": [],
    }


def _make_handoff() -> dict:
    return {
        "schema_version": "talkcut.handoff/v1",
        "project_id": "sprint2-demo",
        "cut_name": "default",
        "edited": {"video_rel_path": "edited.mp4", "duration_ms": 4000},
        "speakers": [],
        "segments": [
            {
                "id": "seg_0000",
                "start_ms": 0,
                "end_ms": 1900,
                "text": "嘉宾第一句核心论述，测试紧凑纸面精剪行。",
                "speaker_id": "0",
            },
            {
                "id": "seg_0001",
                "start_ms": 2100,
                "end_ms": 3900,
                "text": "主持人追问细节，默认不批量抽帧。",
                "speaker_id": "1",
            },
        ],
    }


def _generate_tiny_mp4(dst: Path) -> None:
    ffmpeg = resolve_media_tool("ffmpeg")
    proc = subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc=duration=4.0:size=320x180:rate=10",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(dst),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"生成测试视频失败: {proc.stderr}")


class TestSignatureInterviewStylePack(unittest.TestCase):
    """任务 1：旗舰模板 signature-interview-v1 与 style_pack 8 域透传验证。"""

    def test_signature_interview_v1_schema_and_all_required_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pack = load_style_pack("signature-interview-v1", user_packs_dir=Path(tmp))
            self.assertEqual(validate_style_pack(pack), [])
            self.assertEqual(validate_contract(pack, SCHEMA_STYLE_PACK), [])

            # 顶层展示元数据
            self.assertEqual(
                pack["display_name"],
                "访谈旗舰 · 朝白章节 × 中欧导播 × 毛玻璃盖章",
            )
            meta = pack["preview_meta"]
            self.assertEqual(meta["badge"], "主推旗舰")
            self.assertEqual(meta["accent_hex"], "#24CDFB")
            self.assertEqual(meta["chapter_hex"], "#F5C451")
            self.assertTrue(isinstance(meta["summary_chips"], list) and len(meta["summary_chips"]) >= 3)

            d = pack["defaults"]
            # pacing
            self.assertTrue(d["pacing"]["hook_first_enabled"])
            self.assertAlmostEqual(d["pacing"]["cold_open_max_s"], 20.0)
            self.assertAlmostEqual(d["pacing"]["tail_pad_s"], 1.0)
            self.assertAlmostEqual(d["pacing"]["tail_fade_out_s"], 0.6)

            # visual
            self.assertFalse(d["visual"]["scrim_enabled"])
            self.assertTrue(d["visual"]["progress_bar_enabled"])
            self.assertEqual(d["visual"]["progress_bar_style"], "chaobai_gold")
            self.assertEqual(d["visual"]["progress_bar_appear_section"], "body")
            self.assertEqual(d["visual"]["title_appear_section"], "body")
            self.assertIsNone(d["visual"]["title_hold_s"])
            self.assertEqual(d["visual"]["title_style"], "editorial_frameless")
            self.assertEqual(d["visual"]["subtitle_backdrop"], "none")

            # typography
            typo = d["typography"]
            self.assertEqual(typo["font_family_title"], "Songti SC")
            self.assertEqual(typo["font_family_subtitle"], "Songti SC")
            self.assertEqual(typo["font_weight"], "bold")
            self.assertEqual(typo["title_size_16_9"], 62)
            self.assertEqual(typo["title_size_9_16"], 74)
            self.assertEqual(typo["subtitle_size_16_9"], 70)
            self.assertEqual(typo["subtitle_size_9_16"], 88)
            self.assertTrue(typo["keyword_highlight_enabled"])
            self.assertEqual(typo["keyword_highlight_color"], "#F5C451")
            self.assertEqual(typo["secondary_accent_color"], "#2EC9F3")
            self.assertEqual(typo["subtitle_fade_ms"], 120)
            self.assertTrue(typo["subtitle_polish_enabled"])
            self.assertFalse(typo["word_karaoke_enabled"])

            # camera & broll
            self.assertFalse(d["camera"]["jump_cut_zoom"])
            self.assertEqual(d["camera"]["precut_lead_ms"], [40, 220])
            self.assertTrue(d["camera"]["three_shot_cycle"])
            self.assertEqual(d["broll"]["vertical_framing"], "letterbox_blur")
            self.assertAlmostEqual(d["broll"]["vertical_bottom_y"], 0.6)

            # overlay / motion
            ov = d["overlay"]
            self.assertTrue(ov["auto_overlay_enabled"])
            self.assertIn("wordKaraoke", ov["forbidden_overlay_types"])
            rules = ov["auto_overlay_rules"]
            self.assertFalse(rules["opening_frosted_title"]["enabled"])
            self.assertTrue(rules["opening_frosted_title"]["frosted_backdrop"])
            self.assertEqual(rules["opening_frosted_title"]["appear_section"], "body")
            self.assertAlmostEqual(rules["opening_frosted_title"]["delay_s"], 0.6)
            self.assertAlmostEqual(rules["opening_frosted_title"]["duration_s"], 4.8)
            self.assertEqual(rules["opening_frosted_title"]["blur_sigma"], 18)
            self.assertEqual(rules["lower_third"]["y_ratio"], 0.57)
            self.assertEqual(rules["opening_hook_pop"]["event_type"], "popIn")
            self.assertEqual(rules["opening_hook_pop"]["accent_color"], "#2EC9F3")
            self.assertEqual(rules["body_keypoint_slam"]["event_type"], "slam")
            self.assertEqual(rules["body_keypoint_slam"]["accent_color"], "#F5C451")

            # audio
            au = d["audio"]
            self.assertEqual(au["bgm_mode"], "segmented")
            self.assertEqual(au["ducking_mode"], "macro_swell")
            self.assertEqual(au["gain_mode"], "macro_swell")
            self.assertTrue(au["dry_windows_enabled"])
            self.assertAlmostEqual(au["outro_fade_s"], 1.2)
            self.assertTrue(au["overlay_sfx_enabled"])
            self.assertEqual(au["transition_whoosh_scope"], "opening_only")
            self.assertEqual(au["sfx_event_map"]["slam"], "stamp_thud")
            self.assertEqual(au["sfx_event_map"]["chapter_start"], "chapter_chime")

    def test_list_style_packs_and_resolve_effective_plan_passthrough(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            listed = list_style_packs(user_packs_dir=Path(tmp))
            ids = [p["pack_id"] for p in listed]
            self.assertEqual(ids[0], "signature-interview-v1")
            self.assertEqual(len(ids), 4)

            # 所有 4 个内置包均带 preview_meta 与 typography 且通过 contracts 校验
            discovered = discover_style_packs(user_packs_dir=Path(tmp))
            for pid, p in discovered.items():
                self.assertEqual(validate_contract(p, SCHEMA_STYLE_PACK), [], msg=f"{pid} contracts 校验失败")
                self.assertIn("preview_meta", p, msg=f"{pid} 缺少 preview_meta")
                self.assertIn("typography", p["defaults"], msg=f"{pid} 缺少 defaults.typography")

            plan = resolve_effective_plan(
                scene="multi-person-interview",
                pack_id="signature-interview-v1",
                user_packs_dir=Path(tmp),
            )
            self.assertEqual(plan["display_name"], "访谈旗舰 · 朝白章节 × 中欧导播 × 毛玻璃盖章")
            self.assertEqual(plan["preview_meta"]["badge"], "主推旗舰")
            self.assertEqual(plan["typography"]["font_family_title"], "Songti SC")
            self.assertFalse(plan["typography"]["word_karaoke_enabled"])
            self.assertTrue(plan["overlay"]["auto_overlay_enabled"])
            self.assertIn("wordKaraoke", plan["overlay"]["forbidden_overlay_types"])
            self.assertEqual(plan["motion"]["frosted_backdrop_mode"], "ffmpeg_local_blur")
            self.assertEqual(plan["audio"]["transition_whoosh_scope"], "opening_only")
            # 冷开场隐藏顶标与章节条，正片起显
            self.assertFalse(plan["sections"]["opening"]["visual"]["title_visible"])
            self.assertFalse(plan["sections"]["opening"]["visual"]["progress_bar_visible"])
            self.assertTrue(plan["sections"]["body"]["visual"]["title_visible"])
            self.assertTrue(plan["sections"]["body"]["visual"]["progress_bar_visible"])

    def test_contracts_accepts_frosted_title_card_overlay_kind(self) -> None:
        spec = {
            "schema_version": SCHEMA_OVERLAY_SPEC,
            "project_id": "demo",
            "cut_name": "default",
            "canvas": {"width": 1920, "height": 1080, "fps": 25.0, "duration_ms": 10000},
            "backend": {"preferred": "auto"},
            "events": [
                {
                    "event_id": "ev_frosted_01",
                    "kind": "frostedTitleCard",
                    "start_ms": 400,
                    "end_ms": 5200,
                }
            ],
        }
        self.assertEqual(validate_contract(spec, SCHEMA_OVERLAY_SPEC), [])


class TestBailianVlmTaggerFix(unittest.TestCase):
    """任务 2：百炼 VLM 默认模型、enable_thinking=False、环境变量与 403/404 自动降级链。"""

    def test_default_model_and_enable_thinking_false(self) -> None:
        self.assertEqual(DEFAULT_CLOUD_VLM_MODEL, "qwen3.7-flash")
        self.assertEqual(CLOUD_VLM_FALLBACK_CHAIN, ("qwen3.7-flash", "qwen3.5-flash", "qwen3-vl-plus"))

        seen_calls: list[tuple[str, dict]] = []

        def fake_post(url: str, _headers: dict, body: dict, _timeout: float) -> tuple[int, dict]:
            seen_calls.append((url, body))
            return 200, {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps({"desc_zh": "城市航拍", "desc_en": "city aerial", "quality_score": 4.5})
                        }
                    }
                ]
            }

        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "strip.jpg"
            img.write_bytes(b"\xff\xd8\xffDEMO")
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("DASHSCOPE_VLM_MODEL", None)
                os.environ.pop("DASHSCOPE_BASE_URL", None)
                client = DualModeVlmClient(mode="cloud", api_key="sk-test-only", http_post=fake_post)
                res = client.tag_strip_image(img)

            self.assertEqual(len(seen_calls), 1)
            url, body = seen_calls[0]
            self.assertEqual(url, DASHSCOPE_CHAT_URL)
            self.assertEqual(body["model"], "qwen3.7-flash")
            self.assertIs(body["enable_thinking"], False)
            self.assertEqual(res["tag_status"], "vlm_cloud")
            self.assertNotIn("fallback_model", res)

    def test_env_overrides_base_url_and_vlm_model(self) -> None:
        seen_calls: list[tuple[str, dict]] = []

        def fake_post(url: str, _headers: dict, body: dict, _timeout: float) -> tuple[int, dict]:
            seen_calls.append((url, body))
            return 200, {
                "choices": [{"message": {"content": json.dumps({"desc_zh": "办公室", "desc_en": "office"})}}]
            }

        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "strip.jpg"
            img.write_bytes(b"\xff\xd8\xffDEMO")
            with mock.patch.dict(
                os.environ,
                {
                    "DASHSCOPE_BASE_URL": "https://custom.dashscope.example/compatible-mode/v1/",
                    "DASHSCOPE_VLM_MODEL": "qwen3.5-flash",
                },
            ):
                client = DualModeVlmClient(mode="cloud", api_key="sk-test-only", http_post=fake_post)
                client.tag_strip_image(img)

            self.assertEqual(
                seen_calls[0][0],
                "https://custom.dashscope.example/compatible-mode/v1/chat/completions",
            )
            self.assertEqual(seen_calls[0][1]["model"], "qwen3.5-flash")
            self.assertIs(seen_calls[0][1]["enable_thinking"], False)

    def test_fallback_chain_on_404_and_403_records_audit_field(self) -> None:
        tried_models: list[str] = []

        def fake_post(_url: str, _headers: dict, body: dict, _timeout: float) -> tuple[int, dict]:
            m = body["model"]
            tried_models.append(m)
            if m == "qwen3.7-flash":
                return 404, {"error": {"code": "ModelNotFound"}}
            if m == "qwen3.5-flash":
                return 403, {"error": {"code": "AccessDenied"}}
            return 200, {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "relevance": 4.6,
                                    "cleanliness": 4.8,
                                    "face_safety": 5.0,
                                    "tone_harmony": 4.5,
                                    "has_watermark_or_text": False,
                                    "has_frontal_face": False,
                                    "brief_reason_zh": "回退模型打分成功",
                                }
                            )
                        }
                    }
                ]
            }

        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "thumb.jpg"
            img.write_bytes(b"\xff\xd8\xffDEMO")
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("DASHSCOPE_VLM_MODEL", None)
                client = DualModeVlmClient(mode="cloud", api_key="sk-test-only", http_post=fake_post)
                scored = client.score_candidate_thumbnail(
                    img,
                    spoken_text="我们来看一下城市夜景",
                    trigger_word="城市夜景",
                )

            self.assertEqual(tried_models, ["qwen3.7-flash", "qwen3.5-flash", "qwen3-vl-plus"])
            self.assertEqual(scored["fallback_model"], "qwen3-vl-plus")
            self.assertEqual(client.last_fallback_model, "qwen3-vl-plus")

    def test_explicit_model_does_not_fallback_on_404(self) -> None:
        tried_models: list[str] = []

        def fake_post(_url: str, _headers: dict, body: dict, _timeout: float) -> tuple[int, dict]:
            tried_models.append(body["model"])
            return 404, {"error": "not found"}

        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "strip.jpg"
            img.write_bytes(b"\xff\xd8\xffDEMO")
            client = DualModeVlmClient(
                mode="cloud",
                model="explicit-custom-vl",
                api_key="sk-secret-must-not-leak",
                http_post=fake_post,
            )
            with self.assertRaises(RuntimeError) as ctx:
                client.tag_strip_image(img)
            self.assertEqual(tried_models, ["explicit-custom-vl"])
            self.assertNotIn("sk-secret-must-not-leak", str(ctx.exception))


class TestGate1ReviewHtmlCompactMode(unittest.TestCase):
    """任务 3：Gate 1 多机位审片页瘦身（默认纯文字紧凑、按需截帧折叠）。"""

    def test_default_compact_mode_skips_thumbnail_extraction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan = _make_multicam_plan()
            (root / "handoff.json").write_text(json.dumps(_make_handoff(), ensure_ascii=False), encoding="utf-8")
            _generate_tiny_mp4(root / "edited.mp4")

            out_html = root / "multicam_review.html"
            rendered = render_multicam_review_html(plan, out_path=out_html)

            # 默认绝不批量提取缩略图，主区不渲染截帧按钮或抽屉
            self.assertFalse((root / "review_thumbs").exists())
            self.assertIn('data-compact-mode="1"', rendered)
            self.assertIn('data-has-thumbs="0"', rendered)
            main_html = rendered.split("<main", 1)[1].split("</main>", 1)[0]
            self.assertNotIn("查看该镜截帧", main_html)
            self.assertNotIn('data-action="toggle-thumb"', main_html)
            self.assertNotIn("row-thumb-drawer", main_html)
            # 紧凑行仍含勾选保留、说话人、机位胶囊与完整对白
            self.assertIn("嘉宾第一句核心论述，测试紧凑纸面精剪行。", rendered)
            self.assertIn("主持人追问细节，默认不批量抽帧。", rendered)
            self.assertIn('data-action="set-row-cam"', rendered)
            self.assertIn('data-action="toggle-keep"', rendered)

    def test_with_thumbnails_flag_extracts_and_renders_collapsed_on_demand_drawer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan = _make_multicam_plan()
            (root / "handoff.json").write_text(json.dumps(_make_handoff(), ensure_ascii=False), encoding="utf-8")
            _generate_tiny_mp4(root / "edited.mp4")

            out_html = root / "multicam_review.html"
            rendered = render_multicam_review_html(plan, out_path=out_html, with_thumbnails=True)

            self.assertTrue((root / "review_thumbs" / "seg_001.jpg").is_file())
            self.assertIn('data-has-thumbs="1"', rendered)
            self.assertIn("查看该镜截帧", rendered)
            self.assertIn('class="row-thumb-drawer is-collapsed" id="row-thumb-drawer-0" hidden', rendered)
            self.assertIn('src="review_thumbs/seg_001.jpg"', rendered)

    def test_reuses_existing_thumbnails_without_ffmpeg_and_js_syntax_valid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan = _make_multicam_plan()
            (root / "handoff.json").write_text(json.dumps(_make_handoff(), ensure_ascii=False), encoding="utf-8")
            thumbs_dir = root / "review_thumbs"
            thumbs_dir.mkdir(parents=True, exist_ok=True)
            (thumbs_dir / "seg_001.jpg").write_bytes(b"\xff\xd8\xffEXISTING_THUMB")

            out_html = root / "multicam_review.html"
            rendered = render_multicam_review_html(plan, out_path=out_html)
            self.assertIn('data-has-thumbs="1"', rendered)
            self.assertIn("查看该镜截帧", rendered)
            self.assertIn('src="review_thumbs/seg_001.jpg"', rendered)

            node_bin = shutil.which("node")
            if node_bin:
                js_match = re.search(r"<script>\s*(.*?)\s*</script>", rendered, re.DOTALL)
                self.assertIsNotNone(js_match)
                js_file = root / "check.js"
                js_file.write_text(js_match.group(1), encoding="utf-8")
                chk = subprocess.run([node_bin, "--check", str(js_file)], capture_output=True, text=True)
                self.assertEqual(chk.returncode, 0, msg=f"JS 语法错误: {chk.stderr}")


if __name__ == "__main__":
    unittest.main()
