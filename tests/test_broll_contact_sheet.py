from __future__ import annotations

import http.client
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
import urllib.error
import urllib.request
from urllib.parse import urlparse

from cutpoint_lab.broll.contact_sheet import (
    BrollContactSheetServer,
    MAX_HTTP_BODY_BYTES,
    render_contact_sheet_html,
)
from cutpoint_lab.broll.pipeline import BrollGateError, fetch_broll
from cutpoint_lab.contracts import SCHEMA_BROLL_PLAN, atomic_write_json, read_json, validate_contract


def _make_sample_jpg(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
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
            "color=c=steelblue:s=480x160:d=0.1",
            "-frames:v",
            "1",
            str(path),
        ],
        check=True,
        capture_output=True,
        timeout=20,
    )
    return path


def _make_sample_mp4(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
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
            "color=c=darkgreen:s=360x640:d=2.2:r=25",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-an",
            str(path),
        ],
        check=True,
        capture_output=True,
        timeout=20,
    )
    return path


def _sample_draft_plan(thumb_path: Path, clip_path: Path) -> dict:
    return {
        "schema_version": SCHEMA_BROLL_PLAN,
        "project_id": "proj_cs_test",
        "cut_name": "default",
        "handoff_sha256": "abc123",
        "status": "draft",
        "assets_ready": False,
        "timing_precision": "word_exact",
        "canvas": {"width": 1080, "height": 1920, "fps": 30.0, "orientation": "portrait", "duration_ms": 40000},
        "constraints": {"min_interval_ms": 6000, "min_duration_ms": 2000, "max_duration_ms": 6000, "coverage_cap": 0.4},
        "slots": [
            {
                "slot_id": "br_001",
                "enabled": True,
                "status": "ready",
                "start_ms": 10000,
                "end_ms": 13500,
                "duration_ms": 3500,
                "mode": "cover",
                "source_kind": "local",
                "mute_audio": True,
                "fade_ms": 180,
                "anchor": {
                    "segment_id": "seg_001",
                    "sentence_text": "我们直接用本地模型敲代码跑通整条链路",
                    "trigger_word": "敲代码",
                    "trigger_word_start_ms": 10000,
                    "trigger_word_end_ms": 10600,
                },
                "placement": {
                    "mode": "cover",
                    "rect_norm": {"x": 0.0, "y": 0.0, "w": 1.0, "h": 1.0},
                    "face_safe_box_norm": [0.22, 0.19, 0.56, 0.30],
                    "face_iou": 0.0,
                },
                "search_query": {"zh_concept": "敲代码", "en_visual_queries": ["hands typing laptop dark studio"]},
                "candidates": [
                    {
                        "candidate_id": "cand_local_1",
                        "provider": "local_personal",
                        "media_type": "video",
                        "local_path": str(clip_path),
                        "preview_thumb_rel_path": str(thumb_path),
                        "preview_clip_rel_path": str(clip_path),
                        "width": 1080,
                        "height": 1920,
                        "duration_ms": 4000,
                        "vlm_verified": True,
                        "vlm_scores": {"relevance": 4.8, "cleanliness": 5.0, "face_safety": 5.0, "tone_harmony": 4.6, "brief_reason_zh": "暗调敲代码特写"},
                    },
                    {
                        "candidate_id": "cand_hotlink_guard",
                        "provider": "pixabay",
                        "media_type": "video",
                        "preview_thumb_rel_path": "https://cdn.pixabay.com/should-never-appear-in-html.jpg",
                        "width": 1080,
                        "height": 1920,
                        "duration_ms": 5000,
                        "vlm_verified": False,
                        "vlm_scores": {"relevance": 4.0},
                    },
                ],
                "selected_candidate_id": "cand_local_1",
            },
            {
                "slot_id": "br_002",
                "enabled": True,
                "status": "blocked_by_gate",
                "blocked_reason": "检测到 Cloudflare Turnstile 验证墙，已按合规红线中止",
                "start_ms": 22000,
                "end_ms": 25500,
                "duration_ms": 3500,
                "mode": "split",
                "source_kind": "proof",
                "mute_audio": True,
                "fade_ms": 180,
                "anchor": {
                    "segment_id": "seg_002",
                    "sentence_text": "打开官网页面查看基准测试",
                    "trigger_word": "官网页面",
                    "trigger_word_start_ms": 22000,
                    "trigger_word_end_ms": 22500,
                },
                "placement": {"mode": "split", "rect_norm": {"x": 0.0, "y": 0.08, "w": 1.0, "h": 0.44}, "face_iou": 0.0},
                "candidates": [],
                "selected_candidate_id": None,
            },
        ],
    }


class BrollContactSheetTests(unittest.TestCase):
    def test_offline_html_zero_cdn_zero_hotlink_and_base64_inlined(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            thumb = _make_sample_jpg(root / "strip.jpg")
            clip = _make_sample_mp4(root / "clip.mp4")
            plan = _sample_draft_plan(thumb, clip)

            page = render_contact_sheet_html(plan, serve_mode=False, base_dir=root)
            # 内联单一真相源 studio-tokens.css 与 SVG 图标集
            self.assertIn('data-source="studio-tokens"', page)
            self.assertIn("--accent: #e5a84b", page)
            self.assertIn('id="icon-film"', page)
            self.assertIn('id="icon-lock"', page)
            # 零外部 CDN / 零盗链图片 URL
            self.assertNotIn("cdn.pixabay.com", page)
            self.assertIsNone(re.search(r"<img[^>]+src=['\"]https?://", page, re.IGNORECASE))
            self.assertIsNone(re.search(r"<link[^>]+href=['\"]https?://", page, re.IGNORECASE))
            # 本地缩略图已内联为 Base64 JPEG，且 blocked_by_gate 数据完整内嵌
            self.assertIn("data:image/jpeg;base64,", page)
            self.assertIn("blocked_by_gate", page)

    def test_serve_endpoints_security_range_research_upload_and_confirm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            thumb = _make_sample_jpg(root / "strip.jpg")
            clip = _make_sample_mp4(root / "clip.mp4")
            extra_img = _make_sample_jpg(root / "manual_shot.jpg")
            plan = _sample_draft_plan(thumb, clip)
            plan_path = root / "broll_plan.json"
            atomic_write_json(plan_path, plan)

            def fake_research(slot_id: str, query: str, _providers: list[str] | None) -> list[dict]:
                return [
                    {
                        "candidate_id": f"cand_res_{slot_id}",
                        "provider": "pexels",
                        "media_type": "video",
                        "preview_thumb_rel_path": str(thumb),
                        "width": 1080,
                        "height": 1920,
                        "duration_ms": 5000,
                        "vlm_verified": True,
                        "vlm_scores": {"relevance": 4.9, "cleanliness": 5.0, "face_safety": 5.0, "tone_harmony": 4.9, "brief_reason_zh": f"重搜命中 {query}"},
                    }
                ]

            server = BrollContactSheetServer(
                plan,
                plan_path,
                base_dir=root,
                media_source_path=clip,
                research_handler=fake_research,
            )
            server.start()
            try:
                # 1. GET / 返回联机 HTML 并含注册好的白名单 thumb / preview token
                with urllib.request.urlopen(server.url, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    body = resp.read().decode("utf-8")
                self.assertIn('"serve_mode":true', body)

                thumb_match = re.search(r"/media/thumb/(th_[a-f0-9]+)", body)
                preview_match = re.search(r"/media/preview/((?:pv|src)_[a-f0-9]+)", body)
                self.assertIsNotNone(thumb_match)
                self.assertIsNotNone(preview_match)
                assert thumb_match is not None and preview_match is not None

                # 2. GET /media/thumb/<token> 返回 200 JPEG
                with urllib.request.urlopen(f"{server.url.rstrip('/')}{thumb_match.group(0)}", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertGreater(len(resp.read()), 100)

                # 3. GET /media/preview/<token> 支持 HTTP 206 Partial Content Range 请求
                range_req = urllib.request.Request(
                    f"{server.url.rstrip('/')}{preview_match.group(0)}",
                    headers={"Range": "bytes=0-63"},
                )
                with urllib.request.urlopen(range_req, timeout=5) as resp:
                    self.assertEqual(resp.status, 206)
                    self.assertTrue(resp.headers.get("Content-Range", "").startswith("bytes 0-63/"))
                    self.assertEqual(len(resp.read()), 64)

                # 4. 路径穿越攻击严格返回 403
                parsed = urlparse(server.url)
                conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
                conn.request("GET", "/media/thumb/%2e%2e/%2e%2e/etc/passwd")
                trav_resp = conn.getresponse()
                trav_resp.read()
                self.assertIn(trav_resp.status, (403, 404))
                conn.close()

                # 5. 超 10MB 请求返回 413
                conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
                conn.putrequest("POST", "/confirm")
                conn.putheader("Content-Type", "application/json")
                conn.putheader("Content-Length", str(MAX_HTTP_BODY_BYTES + 1024))
                conn.endheaders()
                big_resp = conn.getresponse()
                big_resp.read()
                self.assertEqual(big_resp.status, 413)
                conn.close()

                # 6. POST /api/research 实时重搜
                req_res = urllib.request.Request(
                    f"{server.url.rstrip('/')}/api/research",
                    data=json.dumps({"slot_id": "br_001", "query": "hands keyboard dark"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req_res, timeout=5) as resp:
                    rdata = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(rdata["ok"])
                self.assertEqual(rdata["candidates"][0]["candidate_id"], "cand_res_br_001")
                self.assertTrue(rdata["candidates"][0]["thumb_src"].startswith("/media/thumb/"))

                # 7. POST /api/upload-local 挂载本地截图
                req_up = urllib.request.Request(
                    f"{server.url.rstrip('/')}/api/upload-local",
                    data=json.dumps({"slot_id": "br_002", "local_path": str(extra_img)}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req_up, timeout=5) as resp:
                    udata = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(udata["ok"])
                self.assertEqual(udata["candidate"]["media_type"], "image")

                # 8. POST /confirm 篡改抢拍 start_ms < trigger_word_start_ms 被后端 400 硬拦截
                bad_confirm = {
                    "slots": [
                        {"slot_id": "br_001", "enabled": True, "start_ms": 9500, "end_ms": 13000, "mode": "cover"},
                    ]
                }
                req_bad = urllib.request.Request(
                    f"{server.url.rstrip('/')}/confirm",
                    data=json.dumps(bad_confirm).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req_bad, timeout=5)
                self.assertEqual(ctx.exception.code, 400)

                # 9. 合法 POST /confirm 原子写回 status="locked" 并通过 SCHEMA_BROLL_PLAN 校验
                good_confirm = {
                    "slots": [
                        {"slot_id": "br_001", "enabled": True, "start_ms": 10200, "end_ms": 13600, "mode": "overlay"},
                        {"slot_id": "br_002", "enabled": False},
                    ]
                }
                req_ok = urllib.request.Request(
                    f"{server.url.rstrip('/')}/confirm",
                    data=json.dumps(good_confirm).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req_ok, timeout=5) as resp:
                    cdata = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(cdata["ok"])
                self.assertEqual(cdata["status"], "locked")
                self.assertTrue(server.wait_for_confirmation(timeout_sec=3.0))

                saved = read_json(plan_path)
                self.assertEqual(saved["status"], "locked")
                self.assertEqual(saved["slots"][0]["start_ms"], 10200)
                self.assertFalse(saved["slots"][1]["enabled"])
                self.assertEqual(validate_contract(saved, SCHEMA_BROLL_PLAN), [])
            finally:
                server.close()

    def test_fetch_broll_rejects_unlocked_plan_with_exit_code_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            thumb = _make_sample_jpg(root / "t.jpg")
            clip = _make_sample_mp4(root / "c.mp4")
            plan_path = root / "broll_plan.json"
            atomic_write_json(plan_path, _sample_draft_plan(thumb, clip))

            with self.assertRaises(BrollGateError) as ctx:
                fetch_broll(plan_path, library_dir=root / "lib")
            self.assertEqual(ctx.exception.exit_code, 2)


if __name__ == "__main__":
    unittest.main()
