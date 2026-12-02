from __future__ import annotations

import unittest

from cutpoint_lab.models import Transcript, TranscriptSegment
from cutpoint_lab.planning.pipeline import (
    _build_edl,
    _select_topic,
)
from cutpoint_lab.quality.semantic_review import run_semantic_review


def _ai_for_good_segments() -> list[dict[str, object]]:
    """用长短句混合的访谈时长分布模拟一段 AI for Good 口播。"""
    durations_s = [12, 18, 25, 30, 40, 45, 22, 32, 38, 38]
    segments: list[dict[str, object]] = []
    cursor_ms = 0
    for index, duration_s in enumerate(durations_s, start=1):
        end_ms = cursor_ms + duration_s * 1000
        segments.append(
            {
                "id": f"sentence_{index:04d}",
                "start_ms": cursor_ms,
                "end_ms": end_ms,
                "text": f"AI 教育项目第 {index} 个具体事实与案例。",
            }
        )
        cursor_ms = end_ms
    return segments


def _request(
    *,
    tightness: str = "standard",
    duration_min_s: int = 90,
    duration_max_s: int = 300,
) -> dict[str, object]:
    return {
        "intent": ["cut_fillers", "hook_first"],
        "intent_extra": "保留 AI 教育的具体案例和数据",
        "duration_min_s": duration_min_s,
        "duration_max_s": duration_max_s,
        "split_topics": False,
        "tightness": tightness,
    }


def _semantic_transcript(durations_s: list[int]) -> Transcript:
    segments: list[TranscriptSegment] = []
    cursor_ms = 0
    for index, duration_s in enumerate(durations_s, start=1):
        end_ms = cursor_ms + duration_s * 1000
        segments.append(
            TranscriptSegment(
                id=f"sentence_{index:04d}",
                start_ms=cursor_ms,
                end_ms=end_ms,
                text=f"第 {index} 句内容。",
                tokens=[],
            )
        )
        cursor_ms = end_ms
    return Transcript(
        segments=segments,
        selected_segment_ids=[segment.id for segment in segments],
        source_video="ai-for-good.mp4",
        duration_ms=cursor_ms,
    )


def _repair_issue(
    restore_ids: list[str], *, last_segment_id: str = "sentence_0010"
) -> dict[str, object]:
    return {
        "kind": "subject",
        "evidence_segment_ids": ["sentence_0001", last_segment_id],
        "original_meaning": "演讲者明确说明项目如何帮助学校",
        "edited_meaning": "删减后主体关系缺失",
        "restore_segment_ids": restore_ids,
        "restore_token_cuts": [],
    }


class TightSelectionTests(unittest.TestCase):
    def test_hook_is_not_repeated_by_default_and_can_be_repeated_explicitly(self):
        segments = _ai_for_good_segments()
        best = {"segment_id": "sentence_0004"}

        default_edl = _build_edl(
            segments,
            {"drop": []},
            best=best,
            label="AI 教育案例",
            request=_request(duration_min_s=300, duration_max_s=400),
        )
        self.assertEqual(
            default_edl["order"],
            [
                "sentence_0004",
                "sentence_0001",
                "sentence_0002",
                "sentence_0003",
                "sentence_0005",
                "sentence_0006",
                "sentence_0007",
                "sentence_0008",
                "sentence_0009",
                "sentence_0010",
            ],
        )
        self.assertEqual(len(default_edl["order"]), len(set(default_edl["order"])))

        repeated_edl = _build_edl(
            segments,
            {"drop": []},
            best=best,
            label="AI 教育案例",
            request=_request(duration_min_s=300, duration_max_s=400),
            repeat_hook=True,
        )
        self.assertEqual(repeated_edl["order"].count("sentence_0004"), 2)

        no_hook_edl = _build_edl(
            segments,
            {"drop": []},
            best=best,
            label="AI 教育案例",
            request={**_request(duration_min_s=300, duration_max_s=400), "intent": []},
        )
        self.assertEqual(no_hook_edl["order"], [segment["id"] for segment in segments])

    def test_tight_prompt_includes_real_sentence_durations_and_selection_rules(self):
        segments = _ai_for_good_segments()
        captured: dict[str, str] = {}

        def capture(system: str, user: str) -> dict[str, object]:
            captured["system"] = system
            captured["user"] = user
            return {"drop": []}

        _select_topic(
            {"id": "whole", "name": "AI 教育"},
            segments,
            request=_request(tightness="tight"),
            chat_json_fn=capture,
            assemble_prompt_fn=lambda _mode: "{{USER_BRIEF}} {{TARGET_DURATION}}",
            tightness="tight",
        )

        self.assertIn("[sentence_0001 | 12.000s]", captured["user"])
        self.assertIn("[sentence_0006 | 45.000s]", captured["user"])
        self.assertIn("tight", captured["system"])
        self.assertIn("同义论点", captured["system"])

    def test_tight_edl_applies_real_duration_ceiling_and_records_trimming(self):
        segments = _ai_for_good_segments()
        edl = _build_edl(
            segments,
            {
                "drop": [],
                "trim_first": [
                    "sentence_0005",
                    "sentence_0010",
                    "sentence_0009",
                ],
            },
            best={"segment_id": "sentence_0006"},
            label="AI 教育案例",
            request=_request(tightness="tight"),
            tightness="tight",
        )

        durations = {
            str(segment["id"]): int(segment["end_ms"]) - int(segment["start_ms"])
            for segment in segments
        }
        source_ms = sum(durations.values())
        selected_ms = sum(durations[item] for item in edl["order"])
        allowed_ms = min(source_ms * 0.62, 300_000)
        self.assertLessEqual(selected_ms, allowed_ms)
        budget = edl["brief"]["budget"]
        self.assertEqual(budget["limit_ms"], 186_000)
        self.assertEqual(budget["before_ms"], source_ms)
        self.assertEqual(budget["after_ms"], selected_ms)
        self.assertEqual(
            budget["trimmed_ids"],
            ["sentence_0005", "sentence_0010", "sentence_0009"],
        )

        absolute_cap_edl = _build_edl(
            segments,
            {"drop": [], "trim_first": ["sentence_0010", "sentence_0009"]},
            best={"segment_id": "sentence_0006"},
            label="AI 教育案例",
            request=_request(tightness="tight", duration_max_s=120),
            tightness="tight",
        )
        self.assertEqual(absolute_cap_edl["brief"]["budget"]["limit_ms"], 120_000)
        self.assertLessEqual(absolute_cap_edl["brief"]["budget"]["after_ms"], 120_000)

    def test_default_semantic_restore_limits_are_two_segments_and_twelve_seconds(self):
        transcript = _semantic_transcript([3, 3, 3, 3, 3])
        selection = {
            "rows": [
                {
                    "id": segment.id,
                    "checked": segment.id in {"sentence_0001", "sentence_0005"},
                }
                for segment in transcript.segments
            ]
        }

        result = run_semantic_review(
            transcript,
            selection,
            chat_json_fn=lambda _system, _user: {
                "verdict": "repair",
                "issues": [
                    _repair_issue(
                        ["sentence_0002", "sentence_0003", "sentence_0004"],
                        last_segment_id="sentence_0005",
                    )
                ],
            },
            assemble_prompt_fn=lambda: "独立语义反审",
            auto_apply=True,
        )

        self.assertEqual(result["verdict"], "manual")
        self.assertEqual(result["auto_restored_ids"], [])
        self.assertEqual(result["selection"], selection)
        self.assertIn("句数超限", result["reason"])
        self.assertEqual(
            result["issues"][0]["restore_segment_ids"],
            ["sentence_0002", "sentence_0003", "sentence_0004"],
        )

        longer_transcript = _semantic_transcript([7, 7, 7, 7])
        longer_selection = {
            "rows": [
                {
                    "id": segment.id,
                    "checked": segment.id in {"sentence_0001", "sentence_0004"},
                }
                for segment in longer_transcript.segments
            ]
        }
        long_result = run_semantic_review(
            longer_transcript,
            longer_selection,
            chat_json_fn=lambda _system, _user: {
                "verdict": "repair",
                "issues": [
                    _repair_issue(
                        ["sentence_0002", "sentence_0003"],
                        last_segment_id="sentence_0004",
                    )
                ],
            },
            assemble_prompt_fn=lambda: "独立语义反审",
            auto_apply=True,
        )
        self.assertEqual(long_result["verdict"], "manual")
        self.assertEqual(long_result["auto_restored_ids"], [])
        self.assertIn("总时长超限", long_result["reason"])

    def test_total_restore_budget_keeps_over_budget_suggestion_for_manual_review(self):
        transcript = _semantic_transcript([5, 5, 5, 5, 5, 5])
        selection = {
            "rows": [
                {
                    "id": segment.id,
                    "checked": segment.id in {"sentence_0001", "sentence_0006"},
                }
                for segment in transcript.segments
            ]
        }
        calls = 0

        def review(_system: str, _user: str) -> dict[str, object]:
            nonlocal calls
            calls += 1
            if calls == 1:
                return {
                    "verdict": "repair",
                    "issues": [
                        _repair_issue(
                            ["sentence_0002", "sentence_0003"],
                            last_segment_id="sentence_0006",
                        )
                    ],
                }
            return {
                "verdict": "repair",
                "issues": [
                    _repair_issue(["sentence_0004"], last_segment_id="sentence_0006")
                ],
            }

        result = run_semantic_review(
            transcript,
            selection,
            chat_json_fn=review,
            assemble_prompt_fn=lambda: "独立语义反审",
            auto_apply=True,
            max_total_seconds=24.0,
        )

        self.assertEqual(result["verdict"], "manual")
        self.assertEqual(result["auto_restored_ids"], ["sentence_0002", "sentence_0003"])
        self.assertEqual(result["issues"][0]["restore_segment_ids"], ["sentence_0004"])
        self.assertIn("max_total_seconds", result["reason"])
        self.assertEqual(calls, 2)


if __name__ == "__main__":
    unittest.main()
