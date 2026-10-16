import pytest

from pipeline.core.asr_surface import (
    AsrSurfaceQualityError,
    analyze_asr_surface,
    normalize_surface_text,
    normalize_utterance_surface,
    require_clean_asr_surface,
)
from pipeline.core.utils import is_punct
from pipeline.transcribe import _extract_tagged_segments, _extract_tags


def _utterance(text, start=0):
    chars = [char for char in text if not is_punct(char)]
    return {
        "start_time": start,
        "end_time": start + max(1, len(chars)) * 100,
        "text": text,
        "words": [
            {
                "text": char,
                "start_time": start + index * 100,
                "end_time": start + (index + 1) * 100,
            }
            for index, char in enumerate(chars)
        ],
    }


def test_extract_tags_does_not_inherit_later_events():
    raw = (
        "<|zh|><|NEUTRAL|><|Speech|><|withitn|>第一句"
        "<|zh|><|HAPPY|><|Speech|><|Laughter|><|withitn|>第二句"
    )
    first = _extract_tags(raw)
    assert first["emotion"] == "NEUTRAL"
    assert first["has_laughter"] is False


def test_extract_tagged_segments_keeps_per_sentence_metadata():
    raw = (
        "<|zh|><|NEUTRAL|><|Speech|><|withitn|>第一句 "
        "<|zh|><|HAPPY|><|Speech|><|Laughter|><|withitn|>第二句 "
        "<|zh|><|EMO_UNKNOWN|><|Speech|><|Applause|><|withitn|>第三句"
    )
    segments = _extract_tagged_segments(raw)
    assert [item["text"] for item in segments] == ["第一句", "第二句", "第三句"]
    assert [item["emotion"] for item in segments] == ["NEUTRAL", "HAPPY", "UNKNOWN"]
    assert [item["has_laughter"] for item in segments] == [False, True, False]
    assert [item["has_applause"] for item in segments] == [False, False, True]


@pytest.mark.parametrize(("raw", "expected"), [
    ("。 首先呢跟大家，，", "首先呢跟大家，"),
    ("？我们心礦上好，。", "我们心礦上好。"),
    ("即便是公开。 课，", "即便是公开。课，"),
    ("这句话说完了。 ，所以继续。", "这句话说完了。所以继续。"),
    ("数字1.5不能破坏", "数字1.5不能破坏"),
])
def test_normalize_surface_text_keeps_spoken_characters(raw, expected):
    assert normalize_surface_text(raw) == expected


def test_normalize_utterance_surface_drops_punctuation_only_and_reports_repeats():
    source = [
        _utterance("。 首先呢跟大家，，", 0),
        _utterance("，，", 1000),
        _utterance("我搞风水十几年了。", 1100),
        _utterance("？我搞风水十几年了。。", 3000),
    ]

    normalized, report = normalize_utterance_surface(source)

    assert [row["text"] for row in normalized] == [
        "首先呢跟大家，",
        "我搞风水十几年了。",
        "我搞风水十几年了。",
    ]
    assert report["droppedPunctuationOnly"] == [1]
    assert report["after"]["passed"] is True
    assert report["after"]["repeatReviewRequired"] is True
    assert report["after"]["exactAdjacentRepeats"][0]["text"] == "我搞风水十几年了"
    require_clean_asr_surface(normalized)


def test_dirty_surface_is_a_hard_error_before_topic_selection():
    dirty = [_utterance("，这句不应该直接进入选题，，")]
    report = analyze_asr_surface(dirty)
    assert report["passed"] is False
    with pytest.raises(AsrSurfaceQualityError, match="字幕表面质量未通过"):
        require_clean_asr_surface(dirty)


def test_suspicious_internal_full_stop_requires_review_before_topic_selection():
    broken = [_utterance("即便是公开。课，")]
    report = analyze_asr_surface(broken)

    assert report["passed"] is True
    assert report["punctuationReviewRequired"] is True
    assert report["readyForTopicSelection"] is False
    assert report["suspiciousInternalStops"][0]["shortFragments"] == ["课"]
    with pytest.raises(AsrSurfaceQualityError, match="疑似句中错断 1"):
        require_clean_asr_surface(broken)


def test_short_complete_sentence_is_not_misclassified_as_internal_break():
    clean = [_utterance("紧得多。")]
    report = analyze_asr_surface(clean)
    assert report["readyForTopicSelection"] is True
