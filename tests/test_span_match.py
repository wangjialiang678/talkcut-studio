from __future__ import annotations

import unittest

try:
    from cutpoint_lab.studio.span_match import match_span
except ImportError:
    match_span = None

try:
    from cutpoint_lab.studio.span_match import sanitize_cut
except ImportError:
    sanitize_cut = None


class SpanMatchTests(unittest.TestCase):
    def _match(self, tokens, span_text, occupied=None):
        self.assertIsNotNone(match_span, "span_match 模块尚未实现")
        assert match_span is not None
        return match_span(tokens, span_text, occupied)

    def test_matches_pure_chinese_token(self):
        tokens = [{"text": "我们"}, {"text": "就是"}, {"text": "这样"}]

        self.assertEqual(self._match(tokens, "就是"), (1, 1))

    def test_matches_mixed_chinese_and_ascii_with_inserted_space(self):
        tokens = [{"text": "用"}, {"text": "Open"}, {"text": "AI"}, {"text": "做视频"}]

        self.assertEqual(self._match(tokens, "Open AI"), (1, 2))

    def test_keeps_adjacent_digits_unspaced(self):
        tokens = [
            {"text": "约"},
            {"text": "1"},
            {"text": "7"},
            {"text": "0"},
            {"text": "0"},
            {"text": "字"},
        ]

        self.assertEqual(self._match(tokens, "1700"), (1, 4))

    def test_matches_across_punctuation_boundaries(self):
        tokens = [{"text": "你好"}, {"text": "，"}, {"text": "就是"}, {"text": "。"}]

        self.assertEqual(self._match(tokens, "，就是。"), (1, 3))

    def test_returns_none_when_span_is_absent(self):
        tokens = [{"text": "这句"}, {"text": "没有"}, {"text": "目标"}]

        self.assertIsNone(self._match(tokens, "不存在"))

    def test_skips_occupied_first_occurrence(self):
        tokens = [{"text": "嗯"}, {"text": "，"}, {"text": "嗯"}]

        self.assertEqual(self._match(tokens, "嗯", occupied={0}), (2, 2))

    def test_partial_character_match_spans_token_boundary(self):
        tokens = [{"text": "怎么"}, {"text": "说呢"}, {"text": "，继续"}]

        self.assertEqual(self._match(tokens, "么说"), (0, 1))


class SanitizeCutTests(unittest.TestCase):
    def _sanitize(self, tokens, span_text, occupied=None):
        self.assertIsNotNone(sanitize_cut, "sanitize_cut 尚未实现")
        assert sanitize_cut is not None
        return sanitize_cut(tokens, span_text, occupied)

    def test_contracts_repeated_phrase_to_keep_last_copy(self):
        tokens = [{"text": "极其"}, {"text": "极其"}]

        self.assertEqual(self._sanitize(tokens, "极其极其"), (0, 0))

    def test_rejects_two_repetitions_inside_one_token(self):
        self.assertIsNone(
            self._sanitize([{"text": "极其极其"}], "极其极其")
        )

    def test_rejects_minimal_copy_inside_repeated_token(self):
        self.assertIsNone(
            self._sanitize([{"text": "极其极其"}], "极其")
        )

    def test_rejects_three_repetitions_inside_one_token(self):
        self.assertIsNone(
            self._sanitize([{"text": "那那那"}], "那那那")
        )

    def test_rejects_minimal_span_that_splits_a_token(self):
        tokens = [{"text": "极其极"}, {"text": "其"}]

        self.assertIsNone(self._sanitize(tokens, "极其极其"))

    def test_accepts_protocol_minimal_copy_on_full_token_boundary(self):
        tokens = [{"text": "极其"}, {"text": "极其"}, {"text": "庞大"}]

        self.assertEqual(self._sanitize(tokens, "极其"), (0, 0))

    def test_contracts_repeat_across_partial_token_boundary(self):
        tokens = [{"text": "最"}, {"text": "最好的"}]

        self.assertEqual(self._sanitize(tokens, "最最"), (0, 0))

    def test_contracts_three_copies_to_keep_third_copy(self):
        tokens = [
            {"text": "那"},
            {"text": "那"},
            {"text": "那"},
            {"text": "期"},
        ]

        self.assertEqual(self._sanitize(tokens, "那那那"), (0, 1))

    def test_rejects_legal_single_character_reduplication(self):
        tokens = [{"text": "往"}, {"text": "往"}]

        self.assertIsNone(self._sanitize(tokens, "往往"))

    def test_rejects_legal_reduplication_when_ai_returns_minimal_span(self):
        tokens = [{"text": "往"}, {"text": "往"}, {"text": "前走"}]

        self.assertIsNone(self._sanitize(tokens, "往"))

    def test_rejects_legal_reduplication_across_coarse_token_boundary(self):
        tokens = [{"text": "往"}, {"text": "往前走"}]

        self.assertIsNone(self._sanitize(tokens, "往"))

    def test_rejects_repeated_digit(self):
        tokens = [{"text": "0"}, {"text": "0"}]

        self.assertIsNone(self._sanitize(tokens, "00"))

    def test_contracts_whitelisted_single_character_stutter(self):
        tokens = [
            {"text": "我"},
            {"text": "我"},
            {"text": "我"},
            {"text": "要"},
        ]

        self.assertEqual(self._sanitize(tokens, "我我我"), (0, 1))

    def test_contracts_ascii_repetition_with_join_tokens_space(self):
        tokens = [
            {"text": "Open"},
            {"text": "AI"},
            {"text": "Open"},
            {"text": "AI"},
            {"text": "项目"},
        ]

        self.assertEqual(self._sanitize(tokens, "Open AI Open AI"), (0, 1))

    def test_rejects_survivor_next_to_occupied_copy(self):
        tokens = [{"text": "极其"}, {"text": "极其"}]

        self.assertIsNone(self._sanitize(tokens, "极其", occupied={0}))

    def test_allows_first_copy_when_adjacent_copy_is_not_occupied(self):
        tokens = [{"text": "极其"}, {"text": "极其"}]

        self.assertEqual(self._sanitize(tokens, "极其"), (0, 0))

    def test_survivor_guard_skips_punctuation_only_tokens(self):
        tokens = [{"text": "极其"}, {"text": "，"}, {"text": "极其"}]

        self.assertIsNone(self._sanitize(tokens, "极其", occupied={0}))

    def test_non_repeat_matches_like_match_span(self):
        tokens = [{"text": "这个"}, {"text": "就是说"}, {"text": "，继续"}]

        self.assertEqual(
            self._sanitize(tokens, "就是说"),
            self._match_directly(tokens, "就是说"),
        )

    def _match_directly(self, tokens, span_text, occupied=None):
        self.assertIsNotNone(match_span, "match_span 模块尚未实现")
        assert match_span is not None
        return match_span(tokens, span_text, occupied)


if __name__ == "__main__":
    unittest.main()
