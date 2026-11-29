from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from cutpoint_lab.broll.library import BrollLibrary
from cutpoint_lab.broll.pipeline import fetch_broll, lock_broll, plan_broll
from cutpoint_lab.broll.placement import (
    assign_sfx_cues,
    compute_crop_loss,
    compute_placement,
    get_safe_zones_norm,
    merge_broll_sfx_plan,
    rect_intersection_area,
    rect_iou,
    resolve_face_safe_box,
)
from cutpoint_lab.broll.planner import (
    BrollPlanError,
    contains_blacklisted_abstract_term,
    load_external_video_srt_input,
    load_handoff_input,
    plan_broll_slots,
    translate_visual_queries,
)
from cutpoint_lab.contracts import (
    SCHEMA_BROLL_PLAN,
    SCHEMA_HANDOFF,
    SCHEMA_OVERLAY_SPEC,
    SCHEMA_SFX_PLAN,
    atomic_write_json,
    read_json,
    validate_contract,
)


def _synth_video(dest: Path, *, width: int = 360, height: int = 640, duration_s: float = 2.5, color: str = "navy") -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
    subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c={color}:s={width}x{height}:d={duration_s}:r=25",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-an",
            str(dest),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    return dest


def _sample_handoff_payload() -> dict:
    return {
        "schema_version": SCHEMA_HANDOFF,
        "mode": "from_talkcut",
        "project_id": "20261130_broll_test",
        "cut_name": "default",
        "source": {"path": "raw.mp4", "duration_ms": 95000, "width": 1080, "height": 1920, "fps": 30.0},
        "edited": {"video_rel_path": "edited.mp4", "duration_ms": 65000, "width": 1080, "height": 1920, "fps": 30.0},
        "segments": [
            {
                "id": "seg_0001",
                "start_ms": 0,
                "end_ms": 3400,
                "text": "开场先说一句我们在电脑上敲代码",
                "tokens": [
                    {"text": "开场", "start_ms": 0, "end_ms": 500},
                    {"text": "敲代码", "start_ms": 1200, "end_ms": 2000},
                ],
            },
            {
                "id": "seg_0002",
                "start_ms": 8000,
                "end_ms": 14000,
                "text": "我们直接用本地模型在电脑上敲代码跑通了整条链路",
                "tokens": [
                    {"text": "我们", "start_ms": 8000, "end_ms": 8400},
                    {"text": "敲代码", "start_ms": 9800, "end_ms": 10400},
                    {"text": "跑通", "start_ms": 10500, "end_ms": 11200},
                ],
            },
            {
                "id": "seg_0003",
                "start_ms": 22000,
                "end_ms": 28000,
                "text": "你看 https://github.com/example/qwen3-asr 仓库里的实测误差只有 33.1ms",
                "tokens": [
                    {"text": "你看", "start_ms": 22000, "end_ms": 22400},
                    {"text": "https://github.com/example/qwen3-asr", "start_ms": 22600, "end_ms": 23800},
                    {"text": "仓库", "start_ms": 23900, "end_ms": 24400},
                ],
            },
            {
                "id": "seg_0004",
                "start_ms": 36000,
                "end_ms": 42000,
                "text": "整套飞轮分成三步：先打标、再审图、最后沉淀复用",
                "tokens": [
                    {"text": "整套飞轮", "start_ms": 36000, "end_ms": 36800},
                    {"text": "三步", "start_ms": 37100, "end_ms": 37600},
                ],
            },
            {
                "id": "seg_0005",
                "start_ms": 49000,
                "end_ms": 55000,
                "text": "深夜加班走出地铁抬头看城市夜景",
                "tokens": [
                    {"text": "深夜", "start_ms": 49000, "end_ms": 49600},
                    {"text": "城市夜景", "start_ms": 50200, "end_ms": 51000},
                ],
            },
            {
                "id": "seg_0006",
                "start_ms": 61200,
                "end_ms": 64800,
                "text": "结尾评论区留言你最想试哪一步敲代码",
                "tokens": [
                    {"text": "敲代码", "start_ms": 62000, "end_ms": 62800},
                ],
            },
        ],
        "cuts_ms": [9950, 14100, 41200],
        "cuts": [
            {"cut_index": 0, "timeline_ms": 9950, "kind": "sentence_cut"},
            {"cut_index": 1, "timeline_ms": 14100, "kind": "sentence_cut"},
            {"cut_index": 2, "timeline_ms": 41200, "kind": "sentence_cut"},
        ],
        "qc": {
            "machine_qc": {"status": "pass"},
            "semantic_review": {"status": "pass"},
            "copy_confirmation": {"status": "pending"},
            "human_review": {"status": "pending"},
        },
    }


class BrollPlannerAndPlacementTests(unittest.TestCase):
    def test_planner_hard_guardrails_cut_snap_and_four_source_routing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 准备本地私房库：放一条高置信「敲代码」竖屏素材，但不放「城市夜景」（让它走 stock）
            lib = BrollLibrary(root / "lib")
            raw_dir = root / "local_media"
            _synth_video(raw_dir / "coding_hands.mp4", width=360, height=640, duration_s=4.5, color="navy")
            lib.scan(
                raw_dir,
                mount_id="personal_raw",
                tagger=lambda _s, _m, _p: {
                    "desc_zh": "暗调工作室敲代码笔记本特写",
                    "desc_en": "developer typing code on glowing laptop dark studio",
                    "tags_zh": ["敲代码", "电脑", "本地模型"],
                    "tags_en": ["coding", "laptop", "typing", "developer"],
                    "quality_score": 4.9,
                    "tag_status": "vlm_cloud",
                },
                concurrency=1,
            )

            handoff_file = root / "proj" / "handoff.json"
            atomic_write_json(handoff_file, _sample_handoff_payload())
            timeline = load_handoff_input(handoff_file)

            def mock_stock_fetcher(queries: list[str], orientation: str, _dur: int) -> list[dict]:
                # 确认传入的英文查询已过抽象黑名单
                for q in queries:
                    self.assertFalse(contains_blacklisted_abstract_term(q))
                return [
                    {
                        "candidate_id": "cand_pexels_city_1",
                        "provider": "pexels",
                        "media_type": "video",
                        "remote_id": "city_1",
                        "remote_url": "https://www.pexels.com/video/city_1/",
                        "download_url": "https://cdn.example/city_1.mp4",
                        "width": 1080 if orientation == "portrait" else 1920,
                        "height": 1920 if orientation == "portrait" else 1080,
                        "duration_ms": 7000,
                        "vlm_verified": True,
                        "vlm_scores": {"relevance": 4.7, "cleanliness": 5.0, "face_safety": 5.0, "tone_harmony": 4.6, "total": 4.8},
                        "license": {"name": "Pexels License", "author": "Demo"},
                    }
                ]

            plan, graphic_spec = plan_broll_slots(
                timeline,
                library=lib,
                density="balanced",
                style="talking_head",
                stock_fetcher=mock_stock_fetcher,
            )

            # 契约双校验
            self.assertEqual(validate_contract(plan, SCHEMA_BROLL_PLAN), [])
            self.assertEqual(validate_contract(graphic_spec, SCHEMA_OVERLAY_SPEC), [])

            slots = plan["slots"]
            self.assertGreaterEqual(len(slots), 4)

            kinds = [s["source_kind"] for s in slots]
            self.assertIn("local", kinds)
            self.assertIn("proof", kinds)
            self.assertIn("graphic", kinds)
            self.assertIn("stock", kinds)

            # 1. 开场 3.5s 与收尾 4s 保护：无任何槽位落在开场 <3500ms 或收尾 >61000ms
            for s in slots:
                self.assertGreaterEqual(s["start_ms"], 3500)
                self.assertLessEqual(s["end_ms"], 65000 - 4000)
                # 2. 绝不抢拍铁律
                self.assertGreaterEqual(s["start_ms"], s["anchor"]["trigger_word_start_ms"])
                # 3. 单段时长硬限 [2000, 6000]
                dur = s["end_ms"] - s["start_ms"]
                self.assertGreaterEqual(dur, 2000)
                self.assertLessEqual(dur, 6000)
                # 4. 强制静音
                self.assertTrue(s["mute_audio"])
                # 5. 淡入淡出 150-250ms
                self.assertGreaterEqual(s["fade_ms"], 150)
                self.assertLessEqual(s["fade_ms"], 250)

            # 6. 切点入点吸附（seg_0002 触发词 9800ms，切点 9950ms 距其 150ms <= 250ms，应吸附至 9950ms）
            local_slot = next(s for s in slots if s["source_kind"] == "local")
            self.assertEqual(local_slot["start_ms"], 9950)
            # 切点防双闪（出点 9950+4000=13950 距切点 14100 仅 150ms < 300ms，应延展吸附至 14100ms）
            self.assertEqual(local_slot["end_ms"], 14100)

            # 7. 相邻冷却间隔 >= 7000ms (balanced)
            for prev, nxt in zip(slots, slots[1:]):
                self.assertGreaterEqual(nxt["start_ms"] - prev["end_ms"], 7000)

            # 8. graphic 槽位产出同构 broll_graphic_overlays.json
            self.assertEqual(len(graphic_spec["events"]), 1)
            self.assertEqual(graphic_spec["events"][0]["origin"], "video-broll")

    def test_abstract_word_blacklist_interception(self) -> None:
        self.assertTrue(contains_blacklisted_abstract_term("AI empowerment synergy strategy"))
        self.assertTrue(contains_blacklisted_abstract_term("glowing ai brain digital matrix"))
        queries = translate_visual_queries(
            "AI 赋能内容创作效率提升",
            "敲代码",
            custom_queries=["ai brain empowerment synergy", "efficiency", "business success paradigm"],
        )
        self.assertEqual(len(queries), 3)
        for q in queries:
            self.assertFalse(contains_blacklisted_abstract_term(q))
            self.assertGreaterEqual(len(q.split()), 2)

    def test_external_mp4_srt_interpolation_and_missing_srt_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vid = _synth_video(root / "external.mp4", width=360, height=640, duration_s=20.0, color="black")

            with self.assertRaises(BrollPlanError) as ctx:
                load_external_video_srt_input(vid, None)
            self.assertEqual(ctx.exception.exit_code, 2)

            srt = root / "external.srt"
            srt.write_text(
                "1\n00:00:06,000 --> 00:00:11,000\n今天演示怎么用本地模型敲代码\n\n",
                encoding="utf-8",
            )
            tl = load_external_video_srt_input(vid, srt)
            self.assertEqual(tl.timing_precision, "srt_estimated")

            plan, _ = plan_broll_slots(tl, offline=True)
            self.assertEqual(len(plan["slots"]), 1)
            slot = plan["slots"][0]
            # 触发词在句末，估算起拍点必严格 > 6000 + 120ms，且 start_ms >= trigger_word_start_ms
            self.assertGreater(slot["anchor"]["trigger_word_start_ms"], 6120)
            self.assertGreaterEqual(slot["start_ms"], slot["anchor"]["trigger_word_start_ms"])

    def test_overlay_face_avoidance_zero_iou_across_positions_and_fallback(self) -> None:
        # 遍历偏左 / 偏右 / 居中 / 偏上 / 偏下的人脸盒，9:16 和 16:9 均须满足 IoU_face == 0 且零碰撞字幕/UI 禁区
        test_faces = [
            (0.08, 0.20, 0.34, 0.28),  # 偏左
            (0.50, 0.20, 0.34, 0.28),  # 偏右
            (0.22, 0.19, 0.56, 0.30),  # 默认居中
            (0.20, 0.10, 0.56, 0.26),  # 偏上
            (0.22, 0.45, 0.54, 0.28),  # 偏下
        ]
        for canvas_w, canvas_h in ((1080, 1920), (1920, 1080)):
            zones = get_safe_zones_norm(canvas_w, canvas_h)
            forbidden = [zones["subtitle_zone"], *zones["platform_ui_zones"]]
            for fbox in test_faces:
                with self.subTest(canvas=(canvas_w, canvas_h), face=fbox):
                    res = compute_placement(
                        "overlay",
                        canvas_width=canvas_w,
                        canvas_height=canvas_h,
                        asset_width=1080,
                        asset_height=720,
                        face_box_override=fbox,
                    )
                    self.assertEqual(res["mode"], "overlay")
                    self.assertEqual(res["face_iou"], 0.0)
                    r = res["rect_norm"]
                    rect_tuple = (r["x"], r["y"], r["w"], r["h"])
                    self.assertEqual(rect_iou(rect_tuple, fbox), 0.0)
                    for z in forbidden:
                        self.assertEqual(rect_intersection_area(rect_tuple, z), 0.0)

        # 超近景大头特写塞满全屏：overlay 无解时优雅降级为 split
        giant_face = (0.02, 0.06, 0.96, 0.84)
        degraded = compute_placement(
            "overlay",
            canvas_width=1080,
            canvas_height=1920,
            asset_width=1080,
            asset_height=1080,
            face_box_override=giant_face,
        )
        self.assertEqual(degraded["mode"], "split")
        self.assertEqual(degraded["placement_adjusted_reason"], "face_collision_avoided")
        self.assertEqual(degraded["face_iou"], 0.0)

    def test_cover_crop_warning_split_modes_and_camera_plan_face_resolution(self) -> None:
        # 横屏 16:9 素材塞 9:16 cover 裁切损失 > 35% -> 标黄预警 + blur_pillarbox
        cover_res = compute_placement(
            "cover",
            canvas_width=1080,
            canvas_height=1920,
            asset_width=1920,
            asset_height=1080,
        )
        self.assertGreater(cover_res["crop_loss"], 0.35)
        self.assertTrue(cover_res["crop_warning"])
        self.assertEqual(cover_res["fit_fallback"], "blur_pillarbox")
        self.assertEqual(cover_res["aspect_fit"], "blur_pillarbox")
        self.assertAlmostEqual(compute_crop_loss(1920, 1080, 1080, 1920), 1.0 - (9 / 16) / (16 / 9), places=3)

        # 16:9 split -> 左右分屏 split_lr (58% / 42%)
        split_lr = compute_placement("split", canvas_width=1920, canvas_height=1080, asset_width=1280, asset_height=720)
        self.assertEqual(split_lr["split_config"]["layout"], "split_lr")
        self.assertEqual(split_lr["split_config"]["broll_width_px"] + split_lr["split_config"]["presenter_width_px"], 1920)

        # camera_plan 优先于 brand_profile
        cam_plan = {
            "source_size": [1920, 1080],
            "shots": [{"start_ms": 0, "end_ms": 10000, "mode": "focus", "face_box_norm": [0.10, 0.20, 0.20, 0.20]}],
        }
        fb = resolve_face_safe_box(2000, 5000, camera_plan=cam_plan)
        self.assertLess(fb[0] + fb[2], 0.45)

    def test_sfx_cooldown_and_idempotent_merge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sfx_path = Path(tmp) / "sfx_plan.json"
            slots = [
                {"slot_id": "br_001", "enabled": True, "start_ms": 5000, "mode": "cover", "source_kind": "local"},
                {"slot_id": "br_002", "enabled": True, "start_ms": 11000, "mode": "overlay", "source_kind": "graphic"},  # 间隔 6s < 10s，冷却跳过
                {"slot_id": "br_003", "enabled": True, "start_ms": 20000, "mode": "split", "source_kind": "proof"},
            ]
            assign_sfx_cues(slots, enabled=True, min_cooldown_ms=10000)
            self.assertIsNotNone(slots[0]["sfx_cue"])
            self.assertIsNone(slots[1]["sfx_cue"])
            self.assertIsNotNone(slots[2]["sfx_cue"])

            broll_plan = {
                "project_id": "proj_sfx",
                "cut_name": "default",
                "handoff_sha256": "abc123",
                "slots": slots,
            }
            # 预先写入一条非 video-broll 音效，验证合并保留它且重复合并幂等不叠加
            atomic_write_json(
                sfx_path,
                {
                    "schema_version": SCHEMA_SFX_PLAN,
                    "project_id": "proj_sfx",
                    "cut_name": "default",
                    "enabled": True,
                    "master_limits": {"target_lufs": -16.0},
                    "bgm": {"enabled": False},
                    "events": [
                        {"sfx_id": "sfx_manual_1", "origin": "manual", "play_at_ms": 1000, "trigger_source": "manual"}
                    ],
                },
            )
            m1 = merge_broll_sfx_plan(sfx_path, broll_plan)
            m2 = merge_broll_sfx_plan(sfx_path, broll_plan)
            self.assertEqual(len(m1["events"]), 3)
            self.assertEqual(len(m2["events"]), 3)
            self.assertEqual(validate_contract(m2, SCHEMA_SFX_PLAN), [])

    def test_full_offline_pipeline_without_any_api_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib_dir = root / "lib"
            lib = BrollLibrary(lib_dir)
            raw = root / "raw"
            _synth_video(raw / "coding.mp4", width=360, height=640, duration_s=3.5, color="navy")
            lib.scan(raw, mount_id="personal_raw", tagger=None, concurrency=1)

            handoff_file = root / "proj" / "handoff.json"
            atomic_write_json(handoff_file, _sample_handoff_payload())

            # 清空全部外部 API Key 环境变量验证零报错离线降级闭环
            clean_env = {
                k: v
                for k, v in os.environ.items()
                if k not in {"PEXELS_API_KEY", "PIXABAY_API_KEY", "COVERR_API_KEY", "UNSPLASH_ACCESS_KEY", "DASHSCOPE_API_KEY"}
            }
            with mock.patch.dict(os.environ, clean_env, clear=True):
                res = plan_broll(
                    handoff_path=handoff_file,
                    library_dir=lib_dir,
                    project_dir=root / "proj",
                    offline=True,
                )
            self.assertTrue(res["ok"])
            self.assertTrue(res["offline_degraded"])
            plan_path = Path(res["plan_path"])
            self.assertTrue(plan_path.is_file())

            # 跳过 proof 槽位以纯离线跑通 lock -> fetch
            draft = read_json(plan_path)
            for s in draft["slots"]:
                if s["source_kind"] == "proof":
                    s["enabled"] = False
            atomic_write_json(plan_path, draft)

            lock_res = lock_broll(plan_path, accept_top1_unsafe=True)
            self.assertEqual(lock_res["status"], "locked")

            fetch_res = fetch_broll(plan_path, library_dir=lib_dir)
            self.assertTrue(fetch_res["ok"])
            self.assertTrue(fetch_res["assets_ready"])
            self.assertEqual(fetch_res["status"], "locked")
            self.assertEqual(validate_contract(fetch_res["plan"], SCHEMA_BROLL_PLAN), [])


if __name__ == "__main__":
    unittest.main()
