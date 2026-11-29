"""重读择优（retake_align）、死气压实（gap_compact）、文本规范化（text_norm）与独立语义反审（semantic_review）测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from cutpoint_lab.features import AudioFrame
from cutpoint_lab.models import Transcript, TranscriptSegment, TranscriptToken
from cutpoint_lab.paper_edit.gap_compact import GapCompactConfig, compact_plan_gaps, find_longest_quiet_gap
from cutpoint_lab.paper_edit.retake_align import (
    align_retakes_with_script,
    detect_scriptless_retakes,
    write_retake_report,
)
from cutpoint_lab.paper_edit.state import build_plan_from_selection
from cutpoint_lab.quality.corrections import undo_changeset
from cutpoint_lab.quality.semantic_review import (
    SemanticReviewPolicy,
    apply_semantic_restores,
    build_semantic_review_payload,
    run_semantic_review,
    validate_review_response,
)
from cutpoint_lab.quality.text_norm import canonical_qa_text, cn_numbers_to_digits


def _seg(
    seg_id: str,
    text: str,
    start_ms: int,
    end_ms: int,
    *,
    speaker_id: str | None = None,
    words: list[str] | None = None,
) -> TranscriptSegment:
    chunks = words if words is not None else [text[i : i + 2] for i in range(0, len(text), 2)]
    n = max(1, len(chunks))
    dur = max(n * 10, end_ms - start_ms)
    tokens = []
    for idx, ch in enumerate(chunks):
        ts = start_ms + int(dur * idx / n)
        te = start_ms + int(dur * (idx + 1) / n)
        tokens.append(TranscriptToken(text=ch, start_ms=ts, end_ms=max(ts + 1, te), confidence=0.95))
    return TranscriptSegment(
        id=seg_id,
        start_ms=start_ms,
        end_ms=max(start_ms + 1, end_ms),
        text=text,
        tokens=tokens,
        speaker_id=speaker_id,
    )


class TextNormTests(unittest.TestCase):
    def test_cn_numbers_and_homophones_and_punctuation(self) -> None:
        self.assertEqual(cn_numbers_to_digits("二十五"), "25")
        self.assertEqual(cn_numbers_to_digits("一百零五"), "105")
        self.assertEqual(cn_numbers_to_digits("二〇二六"), "2026")
        self.assertEqual(cn_numbers_to_digits("两"), "2")
        self.assertEqual(cn_numbers_to_digits("一百五"), "150")
        self.assertEqual(cn_numbers_to_digits("一万两千"), "12000")

        a = canonical_qa_text("「她」做得很不错，在二〇二六年有二十五个案例！")
        b = canonical_qa_text("他作的很不错误".replace("错误", "错") + "再2026年有25个案例")
        self.assertEqual(a, b)
        self.assertEqual(canonical_qa_text("『它』和哪里像既定目标"), canonical_qa_text("他和那里象即定目标"))


class RetakeAlignTests(unittest.TestCase):
    def test_script_retake_dp_prefers_later_complete_take_and_writes_valid_edl(self) -> None:
        segments = [
            _seg("sentence_0001", "今天我们分享三个实用技巧。", 0, 2000),
            # 同一句重念第二遍更顺
            _seg("sentence_0002", "今天我们分享三个实用技巧。", 2500, 4600),
            # 第二句第一遍卡壳，第二遍完整，第三遍只念半句放弃
            _seg("sentence_0003", "第一个技巧是先把问题拆清楚。", 5000, 7200),
            _seg("sentence_0004", "第一个技巧是先把问题拆清楚。", 7500, 9800),
            _seg("sentence_0005", "第一个技巧", 10000, 10800),
            # 第三句完整
            _seg("sentence_0006", "最后一步记得做自动化回检。", 11500, 13800),
        ]
        tr = Transcript(
            segments=segments,
            selected_segment_ids=[s.id for s in segments],
            source_video="demo.mp4",
            duration_ms=14000,
        )
        script = """
        # 提词脚本
        - 今天我们分享三个实用技巧。
        - 第一个技巧是先把问题拆清楚。
        - 这一句作者彻底漏念完全没录过。
        - 最后一步记得做自动化回检。
        """
        result = align_retakes_with_script(tr, script, min_score=0.60, later_bonus=0.06)
        report = result["report"]
        matches = {m["line_id"]: m for m in report["matches"]}

        # 第 1 行偏好靠后的完整重读 sentence_0002
        self.assertEqual(matches["line_001"]["status"], "ok")
        self.assertEqual(matches["line_001"]["segment_ids"], ["sentence_0002"])
        self.assertGreaterEqual(len(matches["line_001"]["discarded_takes"]), 1)

        # 第 2 行选第 2 遍完整句 sentence_0004，不被残缺第 3 遍压过
        self.assertEqual(matches["line_002"]["status"], "ok")
        self.assertEqual(matches["line_002"]["segment_ids"], ["sentence_0004"])

        # 第 3 行漏念标 missing 并进入 review_needed
        self.assertEqual(matches["line_003"]["status"], "missing")
        self.assertTrue(any(item["line_id"] == "line_003" for item in report["review_needed"]))

        # 第 4 行命中 sentence_0006
        self.assertEqual(matches["line_004"]["segment_ids"], ["sentence_0006"])

        # 产出的 EDL 可直接送入 build_plan_from_selection
        edited, plan = build_plan_from_selection(tr, result["edl"], strategy="token_padding")
        self.assertEqual(len(plan["ranges"]), 3)
        self.assertEqual(result["edl"]["order"], ["sentence_0002", "sentence_0004", "sentence_0006"])

        with tempfile.TemporaryDirectory() as tmp:
            rp = write_retake_report(report, Path(tmp) / "retake_report.json")
            self.assertTrue(rp.is_file())

    def test_scriptless_retake_clusters_and_protects_parallelism_and_cross_speaker(self) -> None:
        segments = [
            # 起句重来 + 整句重念传递闭包成簇 -> 仅留 sentence_0003
            _seg("sentence_0001", "呃今天我们来聊", 0, 1200, speaker_id="0"),
            _seg("sentence_0002", "今天我们来聊聊三个实战技巧。", 1500, 3500, speaker_id="0"),
            _seg("sentence_0003", "今天我们来聊聊三个实战技巧！", 3800, 5800, speaker_id="0"),
            # 刻意排比句（序号不同）绝不误删
            _seg("sentence_0004", "第一点是保持文件契约稳定。", 6200, 8200, speaker_id="0"),
            _seg("sentence_0005", "第二点是保持文件契约清晰。", 8500, 10500, speaker_id="0"),
            # 不同说话人复述确认绝不误删
            _seg("sentence_0006", "这套方案真的零依赖吗？", 11000, 13000, speaker_id="1"),
            _seg("sentence_0007", "这套方案真的零依赖。", 13200, 15200, speaker_id="0"),
        ]
        tr = Transcript(segments=segments, selected_segment_ids=[s.id for s in segments], duration_ms=16000)

        res = detect_scriptless_retakes(tr)
        self.assertEqual(len(res["clusters"]), 1)
        cluster = res["clusters"][0]
        self.assertEqual(cluster.kept_segment_id, "sentence_0003")
        self.assertEqual(cluster.dropped_segment_ids, ["sentence_0001", "sentence_0002"])

        rows_by_id = {r["id"]: r for r in res["edl"]["rows"]}
        self.assertFalse(rows_by_id["sentence_0001"]["checked"])
        self.assertFalse(rows_by_id["sentence_0002"]["checked"])
        self.assertTrue(rows_by_id["sentence_0003"]["checked"])
        self.assertTrue(rows_by_id["sentence_0004"]["checked"])
        self.assertTrue(rows_by_id["sentence_0005"]["checked"])
        self.assertTrue(rows_by_id["sentence_0006"]["checked"])
        self.assertTrue(rows_by_id["sentence_0007"]["checked"])


class GapCompactTests(unittest.TestCase):
    def _build_frames(self, total_ms: int, speech_spans: list[tuple[int, int]], *, floor_db: float = -55.0, speech_db: float = -18.0, breath_spans: list[tuple[int, int]] | None = None) -> list[AudioFrame]:
        frames: list[AudioFrame] = []
        for t in range(0, total_ms, 10):
            db = floor_db
            for s, e in speech_spans:
                if s <= t < e:
                    db = speech_db
                    break
            if db == floor_db and breath_spans:
                for s, e in breath_spans:
                    if s <= t < e:
                        db = -35.0  # 柔和吸气爬坡（在 [-38, silence_th+5] 区间）
                        break
            frames.append(AudioFrame(start_ms=t, end_ms=t + 10, rms_db=db))
        return frames

    def test_gap_compact_inter_and_intra_sentence_with_breath_guard(self) -> None:
        # 区间 0: [0, 3500] 含 600ms 句内停顿 [1200, 1800] (带吸气爬坡) + 150ms 正常气口 [2500, 2650] + 尾部 400ms 静音 [3100, 3500]
        # 区间 1: [3500, 6000] 头部 400ms 静音 [3500, 3900]（与区间 0 合并构成 800ms 句间静音）
        frames = self._build_frames(
            6000,
            speech_spans=[(0, 1200), (1800, 2500), (2650, 3100), (3900, 5900)],
            breath_spans=[(1720, 1800)],
        )
        plan = {
            "strategy": "hybrid_valley",
            "ranges": [
                {"start_ms": 0, "end_ms": 3500, "original_start_ms": 0, "original_end_ms": 3500, "source_segment_ids": ["s1"], "adjustment_reason": "hybrid", "confidence": 0.9},
                {"start_ms": 3500, "end_ms": 6000, "original_start_ms": 3500, "original_end_ms": 6000, "source_segment_ids": ["s2"], "adjustment_reason": "hybrid", "confidence": 0.9},
            ],
        }
        longest = find_longest_quiet_gap(frames, 0, 3500, -48.0)
        self.assertIsNotNone(longest)

        new_plan, stats = compact_plan_gaps(plan, frames, config=GapCompactConfig(max_inter_gap_ms=280, max_intra_gap_ms=180))
        self.assertIsNone(stats["skipped_reason"])
        self.assertGreaterEqual(stats["intra_gaps_compacted"], 1)
        self.assertGreaterEqual(stats["inter_gaps_compacted"], 1)
        self.assertGreater(stats["total_saved_ms"], 600)
        # 应拆成 3 段：原段0被句内600ms压实拆2段（150ms气口零改动）+ 原段1被句间压实收紧
        self.assertEqual(len(new_plan["ranges"]), 3)
        r0, r1, r2 = new_plan["ranges"]
        self.assertEqual(r1["adjustment_reason"], "gap_compact_intra")
        self.assertGreaterEqual(stats["breath_protections"], 1)
        # 句内纯静音 [1200, 1720] 残留 <= 180ms，且 [1720, 1800] 吸气爬坡垫被完整保留在 r1 内
        intra_silent_remaining = (r0["end_ms"] - 1200) + (1720 - r1["start_ms"])
        self.assertLessEqual(intra_silent_remaining, 180)
        self.assertLessEqual(r1["start_ms"], 1720)
        # 句间残留静音 <= 280ms（3100 到 r1.end_ms + r2.start_ms 到 3900）
        inter_remaining = (r1["end_ms"] - 3100) + (3900 - r2["start_ms"])
        self.assertLessEqual(inter_remaining, 280)

    def test_gap_compact_skips_low_dynamic_range_and_validates_min_gap(self) -> None:
        flat_frames = [AudioFrame(start_ms=t, end_ms=t + 10, rms_db=-24.0) for t in range(0, 3000, 10)]
        plan = {"strategy": "token", "ranges": [{"start_ms": 0, "end_ms": 3000, "source_segment_ids": ["s1"]}]}
        out_plan, stats = compact_plan_gaps(plan, flat_frames)
        self.assertEqual(stats["skipped_reason"], "low_dynamic_range")
        self.assertEqual(out_plan["ranges"], plan["ranges"])

        with self.assertRaises(ValueError):
            compact_plan_gaps(plan, flat_frames, config=GapCompactConfig(max_inter_gap_ms=40))


class SemanticReviewTests(unittest.TestCase):
    def _sample_transcript_and_selection(self) -> tuple[Transcript, dict]:
        segs = [
            _seg("sentence_0001", "他敢大胆表达，", 0, 2000),
            _seg("sentence_0002", "而我们家长却", 2000, 4000),
            _seg("sentence_0003", "还在维持旧认知。", 4000, 6000, words=["还在", "维持", "旧", "认知。"]),
            _seg("sentence_0004", "所以沟通才困难。", 6000, 8000),
        ]
        tr = Transcript(segments=segs, selected_segment_ids=[s.id for s in segs], duration_ms=8000)
        sel = {
            "rows": [
                {"id": "sentence_0001", "checked": True},
                {"id": "sentence_0002", "checked": False},
                {"id": "sentence_0003", "checked": True, "cuts": [{"start_token": 2, "end_token": 2}]},
                {"id": "sentence_0004", "checked": True},
            ]
        }
        return tr, sel

    def test_payload_and_validator_hard_guardrails(self) -> None:
        tr, sel = self._sample_transcript_and_selection()
        payload = build_semantic_review_payload(tr, sel)
        self.assertEqual(len(payload["gaps"]), 1)
        self.assertEqual(payload["gaps"][0]["omitted_ids"], ["sentence_0002"])
        self.assertEqual(len(payload["token_cuts"]), 1)
        self.assertEqual(payload["restorable_ids"], ["sentence_0002"])

        # 1. 禁止改写字段
        cleaned, errs = validate_review_response(
            {"verdict": "pass", "issues": [], "new_text": "改写内容"},
            payload,
        )
        self.assertIsNone(cleaned)
        self.assertTrue(any("零改字" in e for e in errs))

        # 2. 禁止幻觉 ID 与已选 ID
        cleaned, errs = validate_review_response(
            {
                "verdict": "repair",
                "issues": [
                    {
                        "kind": "subject",
                        "evidence_segment_ids": ["sentence_0001", "sentence_0003"],
                        "original_meaning": "家长维持旧认知",
                        "edited_meaning": "孩子维持旧认知",
                        "restore_segment_ids": ["sentence_9999", "sentence_0001"],
                        "restore_token_cuts": [],
                    }
                ],
            },
            payload,
        )
        self.assertIsNone(cleaned)
        self.assertGreaterEqual(len(errs), 2)

        # 3. pass 伴随 issues 拒收
        cleaned, errs = validate_review_response(
            {
                "verdict": "pass",
                "issues": [
                    {
                        "kind": "subject",
                        "evidence_segment_ids": ["sentence_0001"],
                        "original_meaning": "a",
                        "edited_meaning": "b",
                        "restore_segment_ids": [],
                        "restore_token_cuts": [],
                    }
                ],
            },
            payload,
        )
        self.assertIsNone(cleaned)
        self.assertTrue(any("pass" in e for e in errs))

    def test_auto_apply_restores_minimal_ids_and_supports_undo_and_format_retry(self) -> None:
        tr, sel = self._sample_transcript_and_selection()
        calls = {"n": 0}

        def fake_llm(_sys: str, _user: str) -> dict:
            calls["n"] += 1
            if calls["n"] == 1:
                # 首次返回无效幻觉 ID，验证自动格式重试
                return {
                    "verdict": "repair",
                    "issues": [
                        {
                            "kind": "subject",
                            "evidence_segment_ids": ["sentence_0001", "sentence_0002"],
                            "original_meaning": "家长维持旧认知",
                            "edited_meaning": "孩子维持旧认知",
                            "restore_segment_ids": ["sentence_9999"],
                            "restore_token_cuts": [],
                        }
                    ],
                }
            if calls["n"] == 2:
                return {
                    "verdict": "repair",
                    "issues": [
                        {
                            "kind": "subject",
                            "evidence_segment_ids": ["sentence_0001", "sentence_0002", "sentence_0003"],
                            "original_meaning": "家长维持旧认知",
                            "edited_meaning": "孩子维持旧认知",
                            "restore_segment_ids": ["sentence_0002"],
                            "restore_token_cuts": [{"segment_id": "sentence_0003", "cut_index": 0}],
                        }
                    ],
                }
            return {"verdict": "pass", "issues": []}

        res = run_semantic_review(
            tr,
            sel,
            chat_json_fn=fake_llm,
            assemble_prompt_fn=lambda: "你是独立语义反审员",
            auto_apply=True,
        )
        self.assertEqual(res["verdict"], "pass")
        self.assertEqual(res["auto_restored_ids"], ["sentence_0002"])
        self.assertEqual(len(res["changesets"]), 1)

        updated_rows = {r["id"]: r for r in res["selection"]["rows"]}
        self.assertTrue(updated_rows["sentence_0002"]["checked"])
        self.assertEqual(updated_rows["sentence_0003"]["cuts"], [])

        # 可通过原生 undo_changeset 完整还原
        reverted_rows, undo_info = undo_changeset(res["selection"]["rows"], res["changesets"][0])
        self.assertEqual(undo_info["reverted"], 2)
        reverted_map = {r["id"]: r for r in reverted_rows}
        self.assertFalse(reverted_map["sentence_0002"]["checked"])
        self.assertEqual(reverted_map["sentence_0003"]["cuts"], [{"start_token": 2, "end_token": 2}])

    def test_budget_fuse_reordered_ambiguous_downgrade_and_no_edits_shortcircuit(self) -> None:
        # 1. 捞回超额熔断降级 manual
        many_segs = [_seg(f"sentence_{i:04d}", f"第{i}句内容", i * 5000, (i + 1) * 5000) for i in range(1, 16)]
        tr = Transcript(segments=many_segs, selected_segment_ids=[s.id for s in many_segs], duration_ms=80000)
        sel = {
            "rows": [
                {"id": s.id, "checked": s.id in {"sentence_0001", "sentence_0015"}}
                for s in many_segs
            ]
        }
        over_issues = [
            {
                "kind": "context" if False else "reference",
                "evidence_segment_ids": ["sentence_0001", "sentence_0015"],
                "original_meaning": "a",
                "edited_meaning": "b",
                "restore_segment_ids": [f"sentence_{i:04d}" for i in range(2, 15)],
                "restore_token_cuts": [],
            }
        ]
        updated, cs, manual_reason = apply_semantic_restores(
            tr,
            sel,
            over_issues,
            policy=SemanticReviewPolicy(max_restore_ids=12, max_restore_seconds=30.0),
        )
        self.assertIsNone(cs)
        self.assertIsNotNone(manual_reason)
        self.assertEqual(updated, sel)

        # 2. 重排后邻句不紧邻，无法唯一确定插回位置 -> 降级 manual
        reordered_sel = {
            "order": ["sentence_0005", "sentence_0001", "sentence_0003"],
            "rows": [{"id": s.id, "checked": s.id in {"sentence_0001", "sentence_0003", "sentence_0005"}} for s in many_segs[:6]],
        }
        ambig_issues = [
            {
                "kind": "causation",
                "evidence_segment_ids": ["sentence_0003", "sentence_0005"],
                "original_meaning": "a",
                "edited_meaning": "b",
                "restore_segment_ids": ["sentence_0004"],
                "restore_token_cuts": [],
            }
        ]
        _, cs2, manual_reason2 = apply_semantic_restores(
            Transcript(segments=many_segs[:6], selected_segment_ids=[s.id for s in many_segs[:6]], duration_ms=35000),
            reordered_sel,
            ambig_issues,
            policy=SemanticReviewPolicy(),
        )
        self.assertIsNone(cs2)
        self.assertIn("重排", manual_reason2 or "")

        # 3. 零删减直接短路零 LLM 调用
        all_kept = {"rows": [{"id": s.id, "checked": True} for s in many_segs[:3]]}
        llm_called = False

        def fail_if_called(_s: str, _u: str) -> dict:
            nonlocal llm_called
            llm_called = True
            return {}

        res = run_semantic_review(
            Transcript(segments=many_segs[:3], selected_segment_ids=[s.id for s in many_segs[:3]], duration_ms=20000),
            all_kept,
            chat_json_fn=fail_if_called,
            assemble_prompt_fn=lambda: "sys",
        )
        self.assertEqual(res["verdict"], "pass")
        self.assertEqual(res["skipped_reason"], "no_edits")
        self.assertFalse(llm_called)


if __name__ == "__main__":
    unittest.main()
