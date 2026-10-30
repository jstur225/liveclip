# -*- coding: utf-8 -*-
import unittest

from pipeline.core.chinese import (
    is_simplified_or_protected,
    normalize_utterances_simplified,
    to_simplified,
    to_simplified_preserving_terms,
)
from pipeline.core.utils import is_punct


class SimplifiedChineseTests(unittest.TestCase):
    def test_converts_traditional_text_to_simplified(self):
        self.assertEqual(
            to_simplified("這是一段繁體字幕，裡面有網絡。"),
            "这是一段繁体字幕，里面有网络。",
        )

    def test_keeps_text_words_and_timestamps_aligned(self):
        original = "這是繁體字幕。"
        content = [ch for ch in original if not is_punct(ch)]
        utterances = [{
            "start_time": 1000,
            "end_time": 8000,
            "text": original,
            "words": [
                {"text": ch, "start_time": 1000 + i * 1000, "end_time": 2000 + i * 1000}
                for i, ch in enumerate(content)
            ],
        }]
        original_times = [
            (word["start_time"], word["end_time"])
            for word in utterances[0]["words"]
        ]

        stats = normalize_utterances_simplified(utterances)

        self.assertEqual(utterances[0]["text"], "这是繁体字幕。")
        self.assertEqual(
            "".join(word["text"] for word in utterances[0]["words"]),
            "这是繁体字幕",
        )
        self.assertEqual(
            [(word["start_time"], word["end_time"]) for word in utterances[0]["words"]],
            original_times,
        )
        self.assertEqual(stats, {"changedUtterances": 1, "rebuiltWordTimelines": 0})

    def test_simplified_input_is_idempotent(self):
        utterances = [{"start_time": 0, "end_time": 1000, "text": "已经是简体。", "words": []}]
        stats = normalize_utterances_simplified(utterances)
        self.assertEqual(utterances[0]["text"], "已经是简体。")
        self.assertEqual(stats["changedUtterances"], 0)

    def test_preserves_approved_traditional_brand_only(self):
        self.assertEqual(
            to_simplified_preserving_terms("這是心礦的品牌內容"),
            "这是心礦的品牌内容",
        )
        self.assertTrue(is_simplified_or_protected("这是心礦的品牌内容"))
        self.assertEqual(
            to_simplified_preserving_terms("這是心中有礦的品牌內容"),
            "这是心中有礦的品牌内容",
        )
        self.assertTrue(is_simplified_or_protected("这是心中有礦的品牌内容"))
        self.assertFalse(is_simplified_or_protected("這是其他繁體內容"))


if __name__ == "__main__":
    unittest.main()
