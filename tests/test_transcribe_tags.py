import sys

import pytest

from pipeline.core.asr_surface import (
    AsrSurfaceQualityError,
    analyze_asr_surface,
    normalize_surface_text,
    normalize_utterance_surface,
    require_clean_asr_surface,
)
from pipeline.core.utils import is_punct, run_cmd
from pipeline.transcribe import (
    _extract_tagged_segments,
    _extract_tags,
    _resolve_modelscope_snapshot,
    _source_fingerprint,
    build_semantic_source,
    require_transcribable_stage,
    validate_job_source,
    validate_transcript_duration,
)


def test_model_resolution_is_local_only(tmp_path, monkeypatch):
    monkeypatch.setenv("MODELSCOPE_CACHE", str(tmp_path / "empty-cache"))
    monkeypatch.delenv("SENSEVOICE_MODEL_DIR", raising=False)

    with pytest.raises(SystemExit, match="拒绝联网解析或下载"):
        _resolve_modelscope_snapshot("iic/SenseVoiceSmall", "SENSEVOICE_MODEL_DIR")


def test_explicit_model_directory_must_be_complete(tmp_path, monkeypatch):
    model = tmp_path / "model"
    model.mkdir()
    (model / "config.yaml").write_text("model: test\n", encoding="utf-8")
    monkeypatch.setenv("SENSEVOICE_MODEL_DIR", str(model))

    with pytest.raises(SystemExit, match="不是完整模型目录"):
        _resolve_modelscope_snapshot("iic/SenseVoiceSmall", "SENSEVOICE_MODEL_DIR")

    (model / "model.pt").write_bytes(b"pinned")
    assert _resolve_modelscope_snapshot(
        "iic/SenseVoiceSmall", "SENSEVOICE_MODEL_DIR") == str(model.resolve())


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


def test_suspicious_internal_full_stop_is_reported_without_blocking_topic_selection():
    broken = [_utterance("即便是公开。课，")]
    report = require_clean_asr_surface(broken)

    assert report["passed"] is True
    assert report["punctuationReviewRequired"] is True
    assert report["readyForTopicSelection"] is True
    assert report["suspiciousInternalStops"][0]["shortFragments"] == ["课"]


def test_short_complete_sentence_is_not_misclassified_as_internal_break():
    clean = [_utterance("紧得多。")]
    report = analyze_asr_surface(clean)
    assert report["readyForTopicSelection"] is True


@pytest.mark.parametrize("text", [
    "谢谢 xx。好的，AI 要不要用啊？",
    "谢谢xx。好，",
    "感谢xx。好的，继续讲下一点。",
])
def test_short_anonymous_thanks_before_topic_transition_passes(text):
    report = require_clean_asr_surface([_utterance(text)])
    assert report["suspiciousInternalStops"] == []


@pytest.mark.parametrize(("text", "fragment"), [
    ("谢谢xx。的帮助让我受益。", "谢谢xx"),
    ("谢谢xx。好的朋友都在场。", "谢谢xx"),
    ("谢谢xx。好的，即便是公开。课，", "课"),
])
def test_anonymous_thanks_does_not_hide_internal_breaks(text, fragment):
    report = require_clean_asr_surface([_utterance(text)])
    assert report["suspiciousInternalStops"][0]["shortFragments"] == [fragment]


def test_existing_job_rejects_a_different_video(tmp_path):
    expected = tmp_path / "expected.mp4"
    requested = tmp_path / "requested.mp4"
    expected.write_bytes(b"expected-media")
    requested.write_bytes(b"requested-media")
    manifest = {
        "sourcePath": str(expected),
        "orchestration": {"sourceFingerprint": _source_fingerprint(expected)},
    }

    with pytest.raises(SystemExit, match="转录源与批次绑定不一致"):
        validate_job_source(manifest, requested)


def test_existing_job_rejects_changed_source_bytes(tmp_path):
    source = tmp_path / "source.mp4"
    source.write_bytes(b"original-media")
    manifest = {
        "sourcePath": str(source),
        "orchestration": {"sourceFingerprint": _source_fingerprint(source)},
    }
    source.write_bytes(b"changed-media")

    with pytest.raises(SystemExit, match="源素材指纹与批次登记不一致"):
        validate_job_source(manifest, source)


def test_transcript_duration_blocks_full_source_mismatch():
    utterances = [{"end_time": 137_100}]

    with pytest.raises(SystemExit, match="覆盖率"):
        validate_transcript_duration(utterances, 600_005)


def test_transcript_duration_blocks_timestamps_past_media_end():
    utterances = [{"end_time": 598_300}]

    with pytest.raises(SystemExit, match="超过素材时长"):
        validate_transcript_duration(
            utterances, 537_149, targeted=True, allow_mismatch=True)


def test_duration_override_is_recorded_as_warning():
    report = validate_transcript_duration(
        [{"end_time": 137_100}], 600_005, allow_mismatch=True)

    assert report["status"] == "warning"
    assert report["coverageRatio"] == pytest.approx(0.228498, abs=1e-6)


def test_semantic_source_records_verified_input_provenance():
    provenance = {
        "path": "D:/media/source.mp4",
        "kind": "file",
        "sizeBytes": 123,
        "sha256": "abc",
        "mediaDurationMs": 10_000,
    }
    validation = {
        "status": "ok", "mediaDurationMs": 10_000,
        "transcriptEndMs": 9_900, "coverageRatio": 0.99,
        "targeted": False, "reasons": [],
    }

    payload = build_semantic_source(
        [], source_provenance=provenance,
        duration_validation=validation)

    assert payload["result"]["sourceProvenance"] == provenance
    assert payload["result"]["durationValidation"] == validation


def test_transcribe_refuses_to_overwrite_advanced_batch():
    with pytest.raises(SystemExit, match="拒绝覆盖既有转录产物"):
        require_transcribable_stage({"stage": "awaiting_selection"})


def test_run_cmd_capture_error_includes_stderr():
    with pytest.raises(RuntimeError, match="full-ffmpeg-style-error"):
        run_cmd([
            sys.executable, "-c",
            "import sys; print('full-ffmpeg-style-error', file=sys.stderr); sys.exit(2)",
        ], capture=True)
