from __future__ import annotations

from pathlib import Path
import re
import tempfile
import unittest

from cutpoint_lab.brand_profile import default_brand_profile
from cutpoint_lab.contracts import (
    SCHEMA_POLISH_MANIFEST,
    SCHEMA_REVIEW_DECISIONS,
    atomic_write_json,
    file_sha256,
    read_json,
    validate_contract,
)
from cutpoint_lab.polish.copy_sheet import (
    COPY_STATUS_CONFIRMED,
    COPY_STATUS_PENDING,
    CopySheetError,
    apply_copy_sheet,
    escape_md_cell,
    export_copy_sheet,
    parse_copy_sheet,
    unescape_md_cell,
    verify_copy_confirmation,
)
from cutpoint_lab.polish.review_dashboard import (
    build_review_dashboard,
    import_review_decisions,
    render_dashboard_html,
)


def _sample_polish_spec() -> dict:
    return {
        "clip_id": "clip_01",
        "project_id": "20261129-demo",
        "cut_name": "default",
        "title": "为什么 Agent 卡在 Demo | 实战",
        "subtitle": "第一行\n第二行 & <测试>",
        "descriptor": "工程复盘",
        "footer": "超脑 AI",
        "chapters": [
            {"chapter_id": "ch_01", "index": 1, "short_title": "生产断层", "start_ms": 0, "end_ms": 60000},
            {"chapter_id": "ch_02", "index": 2, "short_title": "四层隔离", "start_ms": 60000, "end_ms": 180000},
        ],
        "highlight_keywords": ["护城河", "只重跑最后一步"],
        "cover": {
            "headline": "为什么 Agent 卡在 Demo",
            "subhead": "三道工程分水岭",
            "badge": "超脑实战",
        },
        "palette": {
            "accent_color": "#E5A84B",
            "reason": "暖琥珀高对比",
        },
        "font_sizes": {"title": 62, "caption": 54},
    }


def _sample_overlay_spec() -> dict:
    return {
        "schema_version": "talkcut.overlay_spec/v1",
        "project_id": "20261129-demo",
        "cut_name": "default",
        "canvas": {"width": 1080, "height": 1920, "fps": 30.0, "duration_ms": 180000},
        "backend": {"preferred": "auto"},
        "events": [
            {
                "event_id": "ov_slam_01",
                "kind": "slam",
                "start_ms": 10000,
                "end_ms": 12000,
                "payload": {"text": "只重跑最后一步", "subtext": "增量缓存"},
            },
            {
                "event_id": "ov_lt_01",
                "kind": "lowerThird",
                "start_ms": 2000,
                "end_ms": 6000,
                "payload": {"name": "张伟", "title": "系统架构师", "org": "超脑"},
            },
        ],
    }


def _sample_polish_manifest(project_id: str = "20261129-demo", cut_name: str = "default") -> dict:
    return {
        "schema_version": SCHEMA_POLISH_MANIFEST,
        "created_at": "2026-11-30T01:00:00+08:00",
        "updated_at": "2026-11-30T01:00:00+08:00",
        "project_id": project_id,
        "cut_name": cut_name,
        "mode": "from_handoff",
        "inputs": {"edited_video_sha256": "abc123"},
        "pipeline_config": {"framing_tier": "light-director"},
        "outputs": {"final_video": {"rel_path": "final.mp4", "sha256": "deadbeef1234"}},
        "qc": {
            "machine_qc": {"status": "pass", "decode_ok": True},
            "semantic_review": {"status": "pass", "issues_found": 0},
            "copy_confirmation": {"status": "confirmed", "copy_sheet_sha256": "112233"},
            "human_review": {"status": "pending", "notes": ""},
        },
    }


class CopySheetAndDashboardTests(unittest.TestCase):
    def test_cell_escape_and_unescape_roundtrip(self) -> None:
        raw = "A | B < C & D > E\n第二行 | 管道"
        encoded = escape_md_cell(raw)
        self.assertNotIn("\n", encoded)
        self.assertIn("&#124;", encoded)
        self.assertIn("<br>", encoded)
        self.assertEqual(unescape_md_cell(encoded), raw)

    def test_copy_sheet_full_roundtrip_overlay_sync_and_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec_path = atomic_write_json(root / "polish_spec.json", _sample_polish_spec())
            ov_path = atomic_write_json(root / "overlay_spec.json", _sample_overlay_spec())
            srt_path = root / "edited.srt"
            srt_path.write_text("1\n00:00:00,000 --> 00:00:02,000\n你好世界\n", encoding="utf-8")
            sheet_path = root / "画面文字编订.md"

            exp = export_copy_sheet(
                read_json(spec_path),
                sheet_path,
                overlay_spec=read_json(ov_path),
                srt_rel_path="edited.srt",
            )
            self.assertEqual(exp["status"], COPY_STATUS_PENDING)

            # 1. 未改 user-confirmed 时拦截
            with self.assertRaises(CopySheetError) as ctx_unconfirmed:
                apply_copy_sheet(spec_path, sheet_path, approval="用户说可以", overlay_spec_path=ov_path)
            self.assertIn("尚未锁版", str(ctx_unconfirmed.exception))

            # 2. --accept-default 但无 --approval 必须拦截
            with self.assertRaises(CopySheetError):
                apply_copy_sheet(spec_path, sheet_path, approval="", accept_default=True, overlay_spec_path=ov_path)

            # 3. 修改文案、使用 [留空] 省略底部角标、修改动效人名与强调色，并锁版为 user-confirmed
            md = sheet_path.read_text(encoding="utf-8")
            md = md.replace(f"copy-status: {COPY_STATUS_PENDING}", f"copy-status: {COPY_STATUS_CONFIRMED}")
            md = md.replace("| `footer` | 底部角标（可填 [留空] 省略） | 超脑 AI |", "| `footer` | 底部角标（可填 [留空] 省略） | [留空] |")
            md = md.replace("张伟", "李明")
            md = md.replace("#E5A84B", "#D4AF37")
            sheet_path.write_text(md, encoding="utf-8")

            brand = default_brand_profile("test")
            res = apply_copy_sheet(
                spec_path,
                sheet_path,
                approval="飞书确认：文案无误可以出片",
                overlay_spec_path=ov_path,
                srt_path=srt_path,
                brand_profile=brand,
            )
            self.assertTrue(res["ok"])
            self.assertTrue(res["overlay_synced"])
            self.assertEqual(res["copy_confirmation"], "confirmed")

            # 原始草稿绝不被覆盖
            orig = read_json(spec_path)
            self.assertEqual(orig["footer"], "超脑 AI")

            # 编译版写入完整修改与校验指纹
            compiled = read_json(res["compiled_path"])
            self.assertEqual(compiled["footer"], "")
            self.assertEqual(compiled["footer_policy"], "explicitly_omitted")
            self.assertEqual(compiled["palette"]["accent_color"], "#D4AF37")
            self.assertEqual(compiled["copy_approval"]["evidence"], "飞书确认：文案无误可以出片")
            self.assertEqual(compiled["title"], "为什么 Agent 卡在 Demo | 实战")
            self.assertEqual(compiled["subtitle"], "第一行\n第二行 & <测试>")

            # overlay_spec.json 同步更新人名条
            synced_ov = read_json(ov_path)
            lt_event = next(e for e in synced_ov["events"] if e["event_id"] == "ov_lt_01")
            self.assertEqual(lt_event["payload"]["name"], "李明")

            # verify_copy_confirmation 放行
            chk = verify_copy_confirmation(res["compiled_path"], sheet_path)
            self.assertTrue(chk["ok"])
            self.assertEqual(chk["status"], "confirmed")

            # 4. 锁版后篡改 sheet 触发 stale 拦截
            sheet_path.write_text(md + "\n<!-- tampered -->\n", encoding="utf-8")
            chk_stale = verify_copy_confirmation(res["compiled_path"], sheet_path)
            self.assertFalse(chk_stale["ok"])
            self.assertEqual(chk_stale["status"], "stale")

    def test_copy_sheet_rejects_drift_empty_title_bad_color_and_long_slam(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec = _sample_polish_spec()
            ov = _sample_overlay_spec()
            spec_path = atomic_write_json(root / "polish_spec.json", spec)
            ov_path = atomic_write_json(root / "overlay_spec.json", ov)
            sheet_path = root / "画面文字编订.md"
            export_copy_sheet(spec, sheet_path, overlay_spec=ov)

            # 校验非法内容（空标题、非法颜色、超 8 字 slam）
            bad_md = sheet_path.read_text(encoding="utf-8")
            bad_md = bad_md.replace(COPY_STATUS_PENDING, COPY_STATUS_CONFIRMED)
            bad_md = bad_md.replace("为什么 Agent 卡在 Demo &#124; 实战", "")
            bad_md = bad_md.replace("#E5A84B", "not-a-hex")
            bad_md = bad_md.replace("只重跑最后一步", "这是一段明显超过八个字的冲击大字")
            sheet_path.write_text(bad_md, encoding="utf-8")

            with self.assertRaises(CopySheetError) as ctx_bad:
                apply_copy_sheet(spec_path, sheet_path, approval="ok", overlay_spec_path=ov_path)
            joined = "\n".join(ctx_bad.exception.errors)
            self.assertIn("title", joined)
            self.assertIn("#RRGGBB", joined)
            self.assertIn("超过上限 8", joined)

            # 校验 base-sha256 漂移拦截
            spec["title"] = "上游已被改写"
            atomic_write_json(spec_path, spec)
            with self.assertRaises(CopySheetError) as ctx_drift:
                apply_copy_sheet(spec_path, sheet_path, approval="ok", overlay_spec_path=ov_path)
            self.assertIn("base-sha256 漂移", str(ctx_drift.exception))

    def test_review_dashboard_zero_cdn_four_state_isolation_and_decision_import(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 构造故意尝试传 human_review=approved 的脏输入，验证看板铁律强制重置为 pending
            clips_in = [
                {
                    "clip_id": "01_demo_gap",
                    "project_id": "20261129-demo",
                    "cut_name": "default",
                    "theme": "Demo 到生产",
                    "title": "为什么卡在 Demo 阶段",
                    "duration_ms": 45000,
                    "framing_tier": "light-director",
                    "final_video_sha256": "deadbeef1234",
                    "chapters": [
                        {"index": 1, "short_title": "生产断层", "start_ms": 0, "end_ms": 20000},
                        {"index": 2, "short_title": "四层隔离", "start_ms": 20000, "end_ms": 45000},
                    ],
                    "segments": [
                        {"id": "s1", "start_ms": 0, "end_ms": 4000, "text": "真正的护城河是只重跑最后一步"},
                    ],
                    "highlight_keywords": ["护城河", "只重跑最后一步"],
                    "camera_plan": {
                        "tier": "light-director",
                        "shots": [
                            {"id": "shot_1", "start_ms": 0, "end_ms": 20000, "mode": "wide", "shot_reason": "establish_context"},
                            {"id": "shot_2", "start_ms": 20000, "end_ms": 45000, "mode": "focus", "speaker_id": "spk_0", "shot_reason": "audio_visual_match"},
                        ],
                        "review_ranges": [
                            {"start_ms": 15000, "end_ms": 17000, "reason": "ambiguous_activity", "fallback_mode": "wide"}
                        ],
                    },
                    "broll_plan": {
                        "status": "locked",
                        "assets_ready": True,
                        "slots": [{"slot_id": "br_01", "enabled": True, "start_ms": 8000, "end_ms": 12000, "mode": "overlay"}],
                    },
                    "qc": {
                        "machine_qc": {"status": "pass", "decode_ok": True},
                        "semantic_review": {"status": "pass"},
                        "copy_confirmation": {"status": "confirmed"},
                        "human_review": {"status": "approved"},  # 无人类导入凭证，必须被硬拦截重置为 pending!
                    },
                }
            ]

            res = build_review_dashboard(clips_in, root / "review_out", batch_title="超脑批次验收")
            self.assertTrue(res["ok"])
            index_html = Path(res["index_html"]).read_text(encoding="utf-8")
            manifest = read_json(res["manifest_json"])

            # 1. 零外部 CDN / 零外链 HTTP(S) 硬门禁（排除标准 SVG XML 命名空间声明）
            external_urls = [
                u for u in re.findall(r"https?://[^\s\"'<>]+", index_html) if u != "http://www.w3.org/2000/svg"
            ]
            self.assertEqual(external_urls, [])
            # 2. 必须内联 studio-tokens.css 与 SVG Sprite
            self.assertIn('data-source="studio-tokens"', index_html)
            self.assertIn('id="icon-sun"', index_html)
            self.assertIn('data-theme="dark"', index_html)
            self.assertIn("talkcut.review_decisions/v1", index_html)
            self.assertIn("safezone-svg", index_html)
            self.assertIn("data-aspect=\"3x4\"", index_html)
            self.assertIn("data-aspect=\"4x3\"", index_html)
            self.assertIn("data-aspect=\"16x9\"", index_html)

            # 3. 四态硬隔离：human_review 绝不被脚本预勾
            clip_qc = manifest["clips"][0]["qc"]
            self.assertEqual(clip_qc["machine_qc"]["status"], "pass")
            self.assertEqual(clip_qc["human_review"]["status"], "pending")
            self.assertFalse(any(clip_qc["human_review"]["checklist"].values()))

            # 4. review_decisions.json 校验与幂等回写 polish_manifest.json（附真实磁盘 final.mp4 以通过 Gate 3 真文件 SHA 校验）
            real_final = root / "final.mp4"
            real_final.write_bytes(b"rendered-final-mp4-demo-bytes")
            real_final_sha = file_sha256(real_final)
            sample_pm = _sample_polish_manifest()
            sample_pm["outputs"]["final_video"]["sha256"] = real_final_sha
            pm_path = atomic_write_json(root / "polish_manifest.json", sample_pm)
            decisions_payload = {
                "schema_version": SCHEMA_REVIEW_DECISIONS,
                "manifest_sha256": res["manifest_sha256"],
                "exported_at": "2026-11-30T01:30:00+08:00",
                "reviewer": "michael",
                "summary": {"total": 1, "approved": 1, "changes_requested": 0, "pending": 0},
                "decisions": [
                    {
                        "clip_id": "01_demo_gap",
                        "project_id": "20261129-demo",
                        "cut_name": "default",
                        "final_video_sha256": real_final_sha,
                        "human_review": "approved",
                        "checklist": {
                            "visual_clean": True,
                            "audio_clean": True,
                            "camera_natural": True,
                            "copy_accurate": True,
                        },
                        "notes": "[00:12] 整体节奏自然",
                        "reviewed_at": "2026-11-30T01:28:00+08:00",
                    }
                ],
            }
            self.assertEqual(validate_contract(decisions_payload, SCHEMA_REVIEW_DECISIONS), [])
            dec_path = atomic_write_json(root / "review_decisions.json", decisions_payload)

            imp1 = import_review_decisions(dec_path, pm_path)
            imp2 = import_review_decisions(dec_path, pm_path)  # 幂等复写
            self.assertEqual(imp1["updated_count"], 1)
            self.assertEqual(imp2["updated_count"], 1)

            updated_pm = read_json(pm_path)
            self.assertEqual(validate_contract(updated_pm, SCHEMA_POLISH_MANIFEST), [])
            self.assertEqual(updated_pm["qc"]["human_review"]["status"], "approved")
            self.assertEqual(updated_pm["qc"]["human_review"]["reviewer"], "michael")
            self.assertEqual(updated_pm["qc"]["machine_qc"]["status"], "pass")
            self.assertEqual(updated_pm["qc"]["copy_confirmation"]["status"], "confirmed")


if __name__ == "__main__":
    unittest.main()
