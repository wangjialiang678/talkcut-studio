from __future__ import annotations

import unittest

from cutpoint_lab.features import AudioFrame
from cutpoint_lab.models import Transcript, TranscriptSegment, TranscriptToken
from cutpoint_lab.paper_edit.state import build_plan_from_editor_rows
from cutpoint_lab.studio.filler_detect import detect


def _transcript() -> Transcript:
    tokens = [
        TranscriptToken("前文", 500, 800),
        TranscriptToken("结果", 900, 1100),
        TranscriptToken("呃", 1200, 1400),
        TranscriptToken("关注", 1500, 1700),
        TranscriptToken("方向", 1800, 2000),
    ]
    segment = TranscriptSegment("s", 500, 2000, "前文结果呃关注方向", tokens)
    return Transcript([segment], ["s"], duration_ms=2200)


def _build(cut: dict[str, object]) -> tuple[Transcript, dict[str, object]]:
    return build_plan_from_editor_rows(
        _transcript(),
        [{"id": "s", "checked": True, "text": "前文结果关注方向", "cuts": [cut]}],
    )


def _frames(*, connected: bool = False) -> list[AudioFrame]:
    frames = []
    for start in range(0, 1200, 20):
        end = start + 20
        rms = -8.0 if (500 <= start < (960 if connected else 760) or (820 <= start < 1020)) else -50.0
        frames.append(AudioFrame(start, end, rms))
    return frames


class FillerNeighborGuardTests(unittest.TestCase):
    def test_right_neighbor_invasion_is_clamped_and_short_remainder_skips_audio_cut(self) -> None:
        edited, plan = _build(
            {"start_token": 2, "end_token": 2, "snapped_start_ms": 1200, "snapped_end_ms": 1551}
        )
        right = next(segment for segment in edited.segments if segment.id == "s#2")
        self.assertEqual((right.tokens[0].start_ms, right.tokens[0].end_ms), (1500, 1700))
        right_range = next(item for item in plan["ranges"] if "s#2" in item["source_segment_ids"])
        self.assertLessEqual(right_range["start_ms"], 1500)
        self.assertGreaterEqual(right_range["end_ms"], 1700)

        # 夹到保留词起点后只剩 79ms，回退音频切口但仍从字幕移除口癖。
        edited, _ = _build(
            {"start_token": 2, "end_token": 2, "snapped_start_ms": 1421, "snapped_end_ms": 1551}
        )
        self.assertEqual(len(edited.segments), 1)
        self.assertEqual(
            [(token.text, token.start_ms, token.end_ms) for token in edited.segments[0].tokens],
            [("前文", 500, 800), ("结果", 900, 1100), ("呃", 1200, 1400), ("关注", 1500, 1700), ("方向", 1800, 2000)],
        )
        self.assertIn("关注", edited.segments[0].text)
        self.assertNotIn("呃", edited.segments[0].text)

    def test_left_neighbor_invasion_is_clamped_to_kept_word_end(self) -> None:
        edited, plan = _build(
            {"start_token": 2, "end_token": 2, "snapped_start_ms": 949, "snapped_end_ms": 1400}
        )
        left = next(segment for segment in edited.segments if segment.id == "s")
        self.assertEqual((left.tokens[-1].start_ms, left.tokens[-1].end_ms), (900, 1100))
        left_range = next(item for item in plan["ranges"] if "s" in item["source_segment_ids"])
        self.assertGreaterEqual(left_range["end_ms"], 1100)

    def test_force_audio_cut_keeps_manual_snapped_boundary(self) -> None:
        edited, _ = _build(
            {
                "start_token": 2,
                "end_token": 2,
                "mode": "force_audio_cut",
                "snapped_start_ms": 1200,
                "snapped_end_ms": 1551,
            }
        )
        right = next(segment for segment in edited.segments if segment.id == "s#2")
        self.assertEqual((right.tokens[0].start_ms, right.tokens[0].end_ms), (1551, 1700))

    def test_sentence_final_independent_duiba_requires_valleys_and_connected_duiba_is_protected(self) -> None:
        tokens = [
            {"text": "我们", "start_ms": 500, "end_ms": 760},
            {"text": "对吧", "start_ms": 820, "end_ms": 1020},
        ]
        candidate = next(item for item in detect(tokens, detailed=True, frames=_frames()) if item["text"] == "对吧")
        self.assertEqual((candidate["start_token"], candidate["end_token"]), (1, 1))
        self.assertTrue(candidate["safe_audio_cut"])

        connected_tokens = [
            {"text": "我们", "start_ms": 500, "end_ms": 760},
            {"text": "对吧", "start_ms": 760, "end_ms": 960},
        ]
        self.assertFalse(
            any(item["text"] == "对吧" for item in detect(connected_tokens, detailed=True, frames=_frames(connected=True)))
        )


if __name__ == "__main__":
    unittest.main()
