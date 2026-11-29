from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from cutpoint_lab.broll.library import BrollLibrary
from cutpoint_lab.broll.pipeline import fetch_broll
from cutpoint_lab.contracts import SCHEMA_BROLL_PLAN, atomic_write_json, validate_contract
from cutpoint_lab.plugin_runner import run_plugin

# 将 Layer 2 插件目录加入测试路径以直接单测 stock_providers / vlm_tagger / proof_capture
REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "plugins" / "broll_engine"
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

from proof_capture import detect_access_gate, render_terminal_card_html  # noqa: E402
from stock_providers import (  # noqa: E402
    CoverrProvider,
    HttpResponse,
    PexelsProvider,
    PixabayProvider,
    StockSearchCoordinator,
    StockStateStore,
    UnsplashProvider,
)
from vlm_tagger import DualModeVlmClient, evaluate_candidate_gate, review_and_filter_candidates  # noqa: E402


def _synth_video(dest: Path, *, width: int = 360, height: int = 640, duration_s: float = 2.2) -> Path:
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
            f"color=c=navy:s={width}x{height}:d={duration_s}:r=25",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-an",
            str(dest),
        ],
        check=True,
        capture_output=True,
        timeout=20,
    )
    return dest


class BrollStockVlmProofTests(unittest.TestCase):
    def test_pexels_1080p_selection_and_low_quota_fallback_to_pixabay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = StockStateStore(root / "library.db")
            thumb_dir = root / "thumbs"
            calls: list[str] = []

            pexels_payload = {
                "videos": [
                    {
                        "id": 9001,
                        "duration": 8,
                        "url": "https://www.pexels.com/video/9001/",
                        "user": {"name": "Alice", "url": "https://www.pexels.com/@alice"},
                        "video_pictures": [
                            {"picture": "https://img.pexels.mock/1.jpg"},
                            {"picture": "https://img.pexels.mock/2.jpg"},
                            {"picture": "https://img.pexels.mock/3.jpg"},
                        ],
                        "video_files": [
                            {"file_type": "video/mp4", "width": 2160, "height": 3840, "link": "https://cdn/4k.mp4"},
                            {"file_type": "video/mp4", "width": 360, "height": 640, "link": "https://cdn/360p.mp4"},
                            {"file_type": "video/mp4", "width": 1080, "height": 1920, "link": "https://cdn/1080p.mp4"},
                            {"file_type": "video/mp4", "width": 720, "height": 1280, "link": "https://cdn/720p.mp4"},
                        ],
                    }
                ]
            }
            pixabay_payload = {
                "hits": [
                    {
                        "id": 7001,
                        "duration": 9,
                        "user": "Bob",
                        "pageURL": "https://pixabay.com/videos/7001/",
                        "videos": {
                            "large": {"url": "https://cdn.pix/land.mp4", "width": 1920, "height": 1080, "thumbnail": "https://img.pix/land.jpg"}
                        },
                    },
                    {
                        "id": 7002,
                        "duration": 9,
                        "user": "Carol",
                        "pageURL": "https://pixabay.com/videos/7002/",
                        "videos": {
                            "large": {"url": "https://cdn.pix/port.mp4", "width": 1080, "height": 1920, "thumbnail": "https://img.pix/port.jpg"}
                        },
                    },
                ]
            }

            def fake_transport(url: str, _headers: dict[str, str], _timeout: float) -> HttpResponse:
                calls.append(url)
                if "api.pexels.com" in url:
                    return HttpResponse(
                        status=200,
                        headers={"X-Ratelimit-Remaining": "10", "X-Ratelimit-Reset": "9999999999"},
                        body=json.dumps(pexels_payload).encode("utf-8"),
                    )
                if "pixabay.com/api/videos" in url:
                    return HttpResponse(
                        status=200,
                        headers={"X-RateLimit-Remaining": "90"},
                        body=json.dumps(pixabay_payload).encode("utf-8"),
                    )
                return HttpResponse(status=200, headers={}, body=b"\xff\xd8\xffFAKEJPG")

            pexels = PexelsProvider(
                api_key="test-pexels",
                thumb_cache_dir=thumb_dir,
                state_store=store,
                transport=fake_transport,
                sleep_fn=lambda _: None,
            )
            hits = pexels.search("hands typing laptop", orientation="portrait")
            self.assertEqual(len(hits), 1)
            # 严选 1080p，排除 4K 与 <720p
            self.assertEqual(hits[0].download_url, "https://cdn/1080p.mp4")
            self.assertEqual((hits[0].width, hits[0].height), (1080, 1920))
            # 3 帧预览均已下载至本地缓存（绝不存外链 URL）
            self.assertEqual(len(hits[0].preview_frame_paths), 3)
            self.assertTrue(Path(hits[0].preview_thumb_rel_path or "").is_file())
            # X-Ratelimit-Remaining=10 < 15 -> 触发 low_quota
            self.assertTrue(pexels.is_low_quota())

            # Coordinator 下次搜索自动跳过 Pexels，切换 Pixabay
            coord = StockSearchCoordinator(
                thumb_cache_dir=thumb_dir,
                state_store=store,
                pexels_key="test-pexels",
                pixabay_key="test-pixabay",
                transport=fake_transport,
                sleep_fn=lambda _: None,
            )
            calls_before = len([c for c in calls if "api.pexels.com" in c])
            res = coord.search_multi(["hands typing laptop"], orientation="portrait")
            calls_after = len([c for c in calls if "api.pexels.com" in c])
            self.assertEqual(calls_before, calls_after)  # 未再请求 Pexels
            self.assertEqual(len(res), 1)
            self.assertEqual(res[0]["provider"], "pixabay")
            # 客户端严格过滤横屏 7001，仅保留竖屏 7002
            self.assertEqual(res[0]["remote_id"], "7002")

            # Pixabay 24h api_cache 校验：再次同词检索不发 HTTP 请求
            pix_http_before = len([c for c in calls if "pixabay.com/api/videos" in c])
            pix = PixabayProvider(api_key="test-pixabay", thumb_cache_dir=thumb_dir, state_store=store, transport=fake_transport)
            cached_hits = pix.search("hands typing laptop", orientation="portrait")
            pix_http_after = len([c for c in calls if "pixabay.com/api/videos" in c])
            self.assertEqual(len(cached_hits), 1)
            self.assertEqual(pix_http_before, pix_http_after)

    def test_pexels_429_backoff_and_coverr_unsplash_compliance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = StockStateStore(root / "library.db")
            thumb_dir = root / "thumbs"
            sleeps: list[float] = []
            dl_callbacks: list[str] = []

            def fake_transport(url: str, _headers: dict[str, str], _timeout: float) -> HttpResponse:
                if "api.pexels.com" in url:
                    return HttpResponse(status=429, headers={"X-Ratelimit-Reset": "2000000000"}, body=b"{}")
                if "api.coverr.co" in url:
                    return HttpResponse(
                        status=200,
                        headers={},
                        body=json.dumps(
                            {
                                "hits": [
                                    {"id": "c_land", "is_vertical": False, "duration": 6, "urls": {"mp4": "https://cov/land.mp4"}},
                                    {"id": "c_vert", "is_vertical": True, "duration": 6, "urls": {"mp4": "https://cov/vert.mp4"}, "thumbnail": "https://cov/t.jpg"},
                                ]
                            }
                        ).encode("utf-8"),
                    )
                if "api.unsplash.com/search/photos" in url:
                    return HttpResponse(
                        status=200,
                        headers={},
                        body=json.dumps(
                            {
                                "results": [
                                    {
                                        "id": "u_01",
                                        "width": 1080,
                                        "height": 1620,
                                        "urls": {"regular": "https://uns/reg.jpg", "small": "https://uns/sm.jpg"},
                                        "links": {"html": "https://unsplash.com/photos/u_01", "download_location": "https://api.unsplash.com/photos/u_01/download"},
                                        "user": {"name": "UAuthor", "links": {"html": "https://unsplash.com/@u"}},
                                    }
                                ]
                            }
                        ).encode("utf-8"),
                    )
                if "api.unsplash.com/photos/u_01/download" in url:
                    dl_callbacks.append(url)
                    return HttpResponse(status=200, headers={}, body=b'{"url":"ok"}')
                return HttpResponse(status=200, headers={}, body=b"\xff\xd8\xffIMG")

            pexels = PexelsProvider(
                api_key="k",
                thumb_cache_dir=thumb_dir,
                state_store=store,
                transport=fake_transport,
                sleep_fn=sleeps.append,
                now_fn=lambda: 1000,
            )
            self.assertEqual(pexels.search("night city"), [])
            self.assertEqual(sleeps, [2.0, 4.0])
            self.assertTrue(pexels.is_circuit_open())

            coverr = CoverrProvider(api_key="k", thumb_cache_dir=thumb_dir, state_store=store, transport=fake_transport)
            chits = coverr.search("studio", orientation="portrait")
            self.assertEqual([c.remote_id for c in chits], ["c_vert"])

            unsplash = UnsplashProvider(api_key="k", thumb_cache_dir=thumb_dir, state_store=store, transport=fake_transport)
            uhits = unsplash.search("minimal desk", orientation="portrait")
            self.assertEqual(len(uhits), 1)
            self.assertEqual(uhits[0].media_type, "image")
            self.assertEqual(uhits[0].motion["type"], "kenBurns")
            # 检索阶段绝不触发 download_location
            self.assertEqual(dl_callbacks, [])
            # 锁定后正式触发回调
            assert uhits[0].download_location is not None
            self.assertTrue(unsplash.trigger_download(uhits[0].download_location))
            self.assertEqual(len(dl_callbacks), 1)

    def test_vlm_dual_mode_and_four_dim_rejection_gates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "strip.jpg"
            img.write_bytes(b"\xff\xd8\xffDEMO")

            # 1. 云端 DashScope mock
            def fake_post(url: str, _headers: dict, body: dict, _timeout: float) -> tuple[int, dict]:
                if "dashscope" in url:
                    return 200, {
                        "choices": [
                            {
                                "message": {
                                    "content": '```json\n{"desc_zh":"敲代码","desc_en":"typing code","tags_zh":["代码"],"tags_en":["code"],"shot_type":"closeup","camera_motion":"static","has_frontal_face":false,"has_text_or_watermark":false,"color_tone":"cool_dark","mood":["tech"],"quality_score":4.6}\n```'
                                }
                            }
                        ]
                    }
                # Ollama 本地模式 mock
                return 200, {
                    "message": {
                        "content": json.dumps({"desc_zh": "离线打标", "desc_en": "offline clip", "tags_zh": ["离线"], "tags_en": ["offline"], "quality_score": 4.2})
                    }
                }

            cloud_vlm = DualModeVlmClient(mode="cloud", api_key="sk-mock", http_post=fake_post)
            cloud_tags = cloud_vlm.tag_strip_image(img)
            self.assertEqual(cloud_tags["tag_status"], "vlm_cloud")
            self.assertEqual(cloud_tags["shot_type"], "closeup")

            ollama_vlm = DualModeVlmClient(mode="ollama", http_post=fake_post)
            ollama_tags = ollama_vlm.tag_strip_image(img)
            self.assertEqual(ollama_tags["tag_status"], "vlm_local")
            self.assertEqual(ollama_tags["desc_zh"], "离线打标")

            none_vlm = DualModeVlmClient(mode="none")
            none_tags = none_vlm.tag_strip_image(img)
            self.assertEqual(none_tags["tag_status"], "heuristic")

            # 2. 四维硬淘汰门禁：水印一票否决 / 抢镜正脸拦截 / 跑题淘汰 / 高分通过
            cands = [
                {"candidate_id": "c_watermark"},
                {"candidate_id": "c_face"},
                {"candidate_id": "c_offtopic"},
                {"candidate_id": "c_good"},
            ]
            score_map = {
                "c_watermark": {"relevance": 5.0, "cleanliness": 1.0, "face_safety": 5.0, "tone_harmony": 5.0, "has_watermark_or_text": True, "has_frontal_face": False},
                "c_face": {"relevance": 5.0, "cleanliness": 5.0, "face_safety": 1.0, "tone_harmony": 5.0, "has_watermark_or_text": False, "has_frontal_face": True},
                "c_offtopic": {"relevance": 2.1, "cleanliness": 5.0, "face_safety": 5.0, "tone_harmony": 5.0, "has_watermark_or_text": False, "has_frontal_face": False},
                "c_good": {"relevance": 4.8, "cleanliness": 5.0, "face_safety": 5.0, "tone_harmony": 4.5, "has_watermark_or_text": False, "has_frontal_face": False, "brief_reason_zh": "完美契合"},
            }
            kept, rejected = review_and_filter_candidates(
                cands,
                spoken_text="敲代码",
                trigger_word="敲代码",
                allow_frontal_face=False,
                scorer_fn=lambda c: score_map[c["candidate_id"]],
            )
            self.assertEqual([c["candidate_id"] for c in kept], ["c_good"])
            rej_reasons = {c["candidate_id"]: c["rejected_reason"] for c in rejected}
            self.assertEqual(rej_reasons["c_watermark"], "watermark_or_text")
            self.assertEqual(rej_reasons["c_face"], "competing_frontal_face")
            self.assertEqual(rej_reasons["c_offtopic"], "off_topic")

            ok_pass, _, _ = evaluate_candidate_gate(score_map["c_face"], allow_frontal_face=True)
            self.assertTrue(ok_pass)

    def test_proof_capture_hard_compliance_gate_and_term_card_authenticity(self) -> None:
        # HTTP 403 / 429 立即中止
        blocked_403, reason_403 = detect_access_gate(http_status=403)
        self.assertTrue(blocked_403)
        self.assertIn("403", reason_403 or "")

        blocked_429, _ = detect_access_gate(http_status=429)
        self.assertTrue(blocked_429)

        # Turnstile / reCAPTCHA / Verify you are human 立即中止绝不绕过
        for html_snippet in (
            '<div class="cf-turnstile" data-sitekey="abc"></div>',
            '<div class="g-recaptcha"></div>',
            "<title>Just a moment...</title><p>Verify you are human</p>",
        ):
            blocked, _ = detect_access_gate(http_status=200, page_html=html_snippet)
            self.assertTrue(blocked)

        ok_blocked, _ = detect_access_gate(http_status=200, page_title="GitHub Repo", page_html="<main>33.1ms</main>")
        self.assertFalse(ok_blocked)

        # term-card 真实性铁律：不存在的伪造路径直接报错；真实输出文件成功渲染带高亮 HTML
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "fake_missing.txt"
            with self.assertRaises(FileNotFoundError):
                render_terminal_card_html(missing)

            real_log = Path(tmp) / "pytest_real.txt"
            real_log.write_text("PASSED test_ok\nWARNING slow query\nERROR connection refused\n", encoding="utf-8")
            html_card = render_terminal_card_html(
                real_log,
                title="pytest",
                highlight_error="ERROR",
                highlight_warn="WARNING",
                highlight_focus="PASSED",
            )
            self.assertIn("is-error", html_card)
            self.assertIn("is-warn", html_card)
            self.assertIn("is-focus", html_card)

    def test_locked_fetch_triggers_unsplash_callback_flywheel_and_plugin_worker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib_dir = root / "lib"
            sample_mp4 = _synth_video(root / "mock_origin.mp4", width=360, height=640, duration_s=2.4)

            plan_path = root / "proj" / "broll_plan.json"
            locked_plan = {
                "schema_version": SCHEMA_BROLL_PLAN,
                "project_id": "proj_fw",
                "cut_name": "default",
                "handoff_sha256": "h123",
                "status": "locked",
                "assets_ready": False,
                "canvas": {"width": 1080, "height": 1920, "fps": 30.0, "orientation": "portrait", "duration_ms": 30000},
                "slots": [
                    {
                        "slot_id": "br_001",
                        "enabled": True,
                        "start_ms": 8000,
                        "end_ms": 11500,
                        "duration_ms": 3500,
                        "mode": "cover",
                        "source_kind": "stock",
                        "mute_audio": True,
                        "fade_ms": 180,
                        "anchor": {"segment_id": "s1", "sentence_text": "深夜灯光键盘", "trigger_word": "键盘", "trigger_word_start_ms": 8000},
                        "search_query": {"zh_concept": "键盘", "en_visual_queries": ["glowing mechanical keyboard night"]},
                        "sfx_cue": {"sfx_id": "whoosh_soft", "sfx_category": "whoosh_soft", "at_ms": 7940, "offset_ms": -60, "gain_db": -22.0},
                        "candidates": [
                            {
                                "candidate_id": "cand_uns_1",
                                "provider": "unsplash",
                                "media_type": "video",
                                "download_url": "https://mock.stock/clip.mp4",
                                "download_location": "https://api.unsplash.com/photos/u1/download",
                                "width": 360,
                                "height": 640,
                                "vlm_verified": True,
                                "vlm_scores": {"total": 4.7, "brief_reason_zh": "发光机械键盘特写"},
                                "license": {"name": "Unsplash License", "author": "Jane"},
                            }
                        ],
                        "selected_candidate_id": "cand_uns_1",
                        "selected": {
                            "candidate_id": "cand_uns_1",
                            "provider": "unsplash",
                            "media_type": "video",
                            "download_url": "https://mock.stock/clip.mp4",
                            "download_location": "https://api.unsplash.com/photos/u1/download",
                        },
                    }
                ],
            }
            atomic_write_json(plan_path, locked_plan)

            unsplash_hits: list[str] = []

            def mock_dl(_url: str, dest: Path) -> Path:
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(sample_mp4, dest)
                return dest

            res = fetch_broll(
                plan_path,
                library_dir=lib_dir,
                download_fn=mock_dl,
                unsplash_trigger_fn=unsplash_hits.append,
            )
            self.assertTrue(res["ok"])
            self.assertTrue(res["assets_ready"])
            self.assertEqual(unsplash_hits, ["https://api.unsplash.com/photos/u1/download"])
            self.assertEqual(len(res["flywheel_ingested"]), 1)
            self.assertEqual(validate_contract(res["plan"], SCHEMA_BROLL_PLAN), [])

            # 验证已沉淀进本地私房库，下次新项目检索零外网秒命中
            lib = BrollLibrary(lib_dir)
            local_hits = lib.search("机械键盘 keyboard", orientation="portrait", project_id="proj_next")
            self.assertEqual(len(local_hits), 1)

            # 验证 Layer 2 worker.py 经 plugin_runner 子进程协议跑通（NDJSON 进度 + --out）
            progress_events: list[dict] = []
            env = dict(os.environ)
            env["CUTPOINT_PLUGIN_PYTHON_BROLL_ENGINE"] = sys.executable
            out_json = root / "doctor_out.json"
            with mock.patch.dict(os.environ, env, clear=True):
                pres = run_plugin(
                    "broll_engine",
                    ["--action", "doctor"],
                    output_path=out_json,
                    on_progress=progress_events.append,
                    repo_root=REPO_ROOT,
                )
            self.assertTrue(pres.ok)
            self.assertGreaterEqual(len(progress_events), 2)
            assert pres.output_data is not None
            self.assertTrue(pres.output_data["ffmpeg"])


if __name__ == "__main__":
    unittest.main()
