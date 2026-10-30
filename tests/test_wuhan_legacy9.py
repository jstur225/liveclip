from pipeline.render import select_sample_plan
from pipeline.subtitle_reader import analyze_inline_edit, compile_approved_plan
from pipeline.transcribe import _merge_cross_token_sentences
from scripts.archive.wuhan_legacy9 import (
    _apply_simplified_override,
    _validate_confirmed_title_refreeze,
    CONFIRMED_TITLE_CHANGE_INDEXES,
    EXPECTED_INDEXES,
    JOB_ID,
    REMOTE_BATCH_FRAGMENT,
    TITLE_LAYOUTS,
)


def _utterance(text, start=1000, *, baseline=None, occurrence=None):
    width = 1000 / len(text)
    item = {
        "start_time": start,
        "end_time": start + 1000,
        "text": text,
        "words": [{
            "text": char,
            "start_time": round(start + index * width),
            "end_time": round(start + (index + 1) * width),
        } for index, char in enumerate(text)],
    }
    if baseline is not None:
        item["legacyBaselineText"] = baseline
    if occurrence is not None:
        item["legacySourceSecond"] = start // 1000
        item["legacyOccurrence"] = occurrence
    return item


def test_one_off_contract_is_fixed_and_not_generic():
    assert REMOTE_BATCH_FRAGMENT == "b20260810_174915_9048"
    assert JOB_ID == "b20260826_wuhan_legacy9"
    assert EXPECTED_INDEXES == (2, 3, 7, 8, 11, 12, 21, 22, 31)
    assert TITLE_LAYOUTS[12] == (
        ["顿悟是渐修的质变，不是凭空而来", "红尘中修行才是最高境界"],
        "红尘中修行",
    )


def test_simplified_override_changes_burn_plan_without_touching_frozen_source():
    frozen_text = "如果找長期的人生伴侣，還是建議大家。"
    approved = [{
        "index": 31,
        "title": "三元至少一個一樣磨合成本低",
        "approvedSubtitles": [{"text": frozen_text}],
    }]

    audit = _apply_simplified_override(approved)

    assert frozen_text == "如果找長期的人生伴侣，還是建議大家。"
    assert approved[0]["title"] == "三元至少一个一样磨合成本低"
    assert approved[0]["approvedSubtitles"][0]["text"] == (
        "如果找长期的人生伴侣，还是建议大家。")
    assert audit["changedSubtitleLines"] == 1
    assert audit["residualConvertibleTraditionalLines"] == 0


def test_confirmed_refreeze_allows_only_expected_colon_removal():
    rows = []
    for index in range(1, 35):
        rows.append({
            "index": index,
            "recordId": f"rec-{index}",
            "batch": "武汉",
            "title": f"D{index}｜标题：下行",
            "coreViewpoint": "",
            "source": "",
            "uRange": "",
            "content": "正文",
            "status": "弃选",
            "account": [],
        })
    current = [dict(row) for row in rows]
    for row in current:
        if row["index"] in CONFIRMED_TITLE_CHANGE_INDEXES:
            separator = "" if row["index"] == 31 else " "
            row["title"] = row["title"].replace("：", separator)

    audit = _validate_confirmed_title_refreeze({"rows": rows}, current)

    assert audit["changedTitleIndexes"] == list(CONFIRMED_TITLE_CHANGE_INDEXES)
    assert audit["otherFieldChanges"] == 0


def test_cross_sentence_spoken_token_merges_without_splitting_real_time():
    sentences = [
        {"text": "有 ending，", "start": 1000, "end": 1720,
         "timestamp": [[1000, 1060], [1240, 1300], [1600, 1720]]},
        {"text": " ending。", "start": 1720, "end": 2400,
         "timestamp": [[1720, 1840], [2200, 2260]]},
    ]
    words = [
        {"text": "有", "start_time": 1240, "end_time": 1300},
        {"text": "endingending", "start_time": 1600, "end_time": 1840},
        {"text": "。", "start_time": 2200, "end_time": 2260},
    ]

    merged, audit = _merge_cross_token_sentences(sentences, words)

    assert len(merged) == 1
    assert merged[0]["start"] == 1000
    assert merged[0]["end"] == 2400
    assert audit == [{
        "boundaryMs": 1720,
        "token": "endingending",
        "tokenStartMs": 1600,
        "tokenEndMs": 1840,
    }]


def test_legacy_correction_does_not_cut_phantom_audio():
    source = _utterance("我觉得智能眼镜", baseline="我觉得智能的眼睛")

    result = analyze_inline_edit(
        source, "我觉得智能眼镜", clip_index=21, utterance_index=0)

    assert result["removals"] == []
    assert result["hasTextCorrection"] is True
    assert result["unmappedLegacyDeletions"][0]["legacyDeletedText"] == "的"


def test_legacy_explicit_prefix_delete_uses_real_word_timing():
    source = _utterance("就是我的想法啊", baseline="就是我的想法啊")

    result = analyze_inline_edit(
        source, "我的想法啊", clip_index=2, utterance_index=0)

    assert len(result["removals"]) == 1
    assert result["removals"][0]["startMs"] == source["start_time"]
    assert result["removals"][0]["legacyDeletedText"] == "就是"


def test_legacy_same_second_deleted_row_uses_text_similarity():
    source = [
        _utterance("完全不同识别", start=1000, baseline="旧稿人工终稿", occurrence=1),
        _utterance("最终人工终稿", start=1500, baseline="第二人工终稿", occurrence=2),
    ]
    plan = [{
        "index": 22,
        "title": "旧标题",
        "titleLines": ["旧标题"],
        "coreViewpoint": "",
        "account": ["商学院商业号"],
        "keywords": [],
        "startUtteranceIndex": 0,
        "endUtteranceIndex": 1,
        "hook": None,
    }]
    rows = [{
        "index": 22,
            "recordId": "rec-22",
            "title": "D22｜人工标题",
            "shortTitle": "人工标题",
            "videoDescription": "人工标题\n#人工终稿",
            "content": "[00:00:01] 最终人工终稿",
        "status": "选中",
        "account": ["商学院商业号"],
        "highlightContent": "运用视频本身前5秒",
    }]

    approved, _report = compile_approved_plan("legacy", rows, plan, source)

    assert approved[0]["approvedSubtitles"][0]["utteranceIndex"] == 1
    assert approved[0]["approvalAudit"]["deletedHeadUtteranceIndexes"] == [0]


def test_legacy_samples_are_exactly_d12_d22_d31():
    plan = [{"index": value} for value in EXPECTED_INDEXES]
    report = {"requiredSampleIndexes": [12, 22, 31]}

    assert [item["index"] for item in select_sample_plan(plan, report)] == [12, 22, 31]
