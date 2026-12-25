from copy import deepcopy

import numpy as np
import pytest

from pipeline import cut_audio as ca
from pipeline import render
from pipeline.core.chinese import normalize_utterances_simplified
from pipeline.core.utils import read_json, write_json


def _words(text):
    return [(c, 100 + i * 200, 250 + i * 200) for i, c in enumerate(text)]


def test_normalization_keeps_multichar_anchors_and_original_asr():
    words = [{"text": "這", "start_time": 35, "end_time": 80},
             {"text": "12", "start_time": 110, "end_time": 610},
             {"text": "，", "start_time": 610, "end_time": 610},
             {"text": "個", "start_time": 930, "end_time": 1100}]
    row = {"text": "這12個", "words": deepcopy(words), "start_time": 0, "end_time": 1800}
    assert normalize_utterances_simplified([row])["rebuiltWordTimelines"] == 0
    assert row["originalAsrWords"] == words
    assert row["words"][1] == words[1]
    assert row["words"][-1]["start_time"] == 930
    assert row["words"][-1]["text"] == "个"


def test_split_matches_second_occurrence_and_refuses_unsupported_guess():
    words = _words("前面能理解吗能理解吗客户")
    assert ca._match("前面能理解吗", "能理解吗客户", words, 1000, False)[1] == words[6][1]
    with pytest.raises(ca.CutAudioError):
        ca._match("其他", "内容", words, 1200, False)


@pytest.mark.parametrize("left,right,expected", [
    ("你", "好", 60), ("说完了。", "后面", 130),
    ("说完了。", "但是", 160), ("你", "一定要听", 200)])
def test_pause_depends_on_context(left, right, expected):
    assert ca.pause_target(left, right)[1] == expected


def test_fine_cut_handles_inline_and_whole_without_touching_source():
    u = [{"text": "甲乙啊丙丁", "start_time": 0, "end_time": 1000},
         {"text": "戊己", "start_time": 1000, "end_time": 1400},
         {"text": "庚辛壬", "start_time": 1400, "end_time": 2000}]
    source = [{"index": 1, "startUtteranceIndex": 0, "endUtteranceIndex": 2,
               "approvedSubtitles": [{"utteranceIndex": 0, "sourceStartMs": 0,
                   "sourceEndMs": 1000, "text": "甲乙丙丁",
                   "sourceSpans": [{"startMs": 0, "endMs": 375}, {"startMs": 600, "endMs": 1000}]},
                   {"utteranceIndex": 2, "text": "庚辛壬", "sourceStartMs": 1400, "sourceEndMs": 2000}],
               "cleanup": {"removeSourceRangesMs": [
                   {"utteranceIndex": 0, "startMs": 375, "endMs": 600,
                    "sourceText": "啊", "sourceCharRange": [2, 2]}],
                   "removeUtteranceRanges": [{"startUtteranceIndex": 1, "endUtteranceIndex": 1}]}}]
    original = deepcopy(source)
    p = render.apply_render_policy(source, acoustic=True)[0]
    ca.refine_item(p, u, lambda t: (np.zeros(48000), _words("甲乙啊丙丁戊己庚辛壬")))
    assert source == original
    assert p["cleanup"]["removeUtteranceRanges"] == []
    first, second = p["cleanup"]["acousticAudit"]["edits"]
    assert 450 <= first["startMs"] <= 500
    assert 650 <= first["endMs"] <= 700
    assert second["sourceText"] == "戊己"
    assert p["approvedSubtitles"][0]["sourceSpans"][1]["startMs"] == first["endMs"]
    assert p["approvedSubtitles"][0]["text"] == "甲乙丙丁"


@pytest.mark.parametrize("level,protected,bridged", [(0, [], True), (0.1, [], False),
    (0, [{"startMs": 110, "endMs": 130}], False)])
def test_tiny_island_requires_quiet_and_no_protection(level, protected, bridged):
    cuts = [{"startMs": 0, "endMs": 100}, {"startMs": 135, "endMs": 230}]
    merged, events = ca._islands(cuts, [], protected, lambda t: (np.full(8000, level), []))
    assert events[0]["bridged"] is bridged
    assert len(merged) == (1 if bridged else 2)


def test_vad_margin_is_accounted_and_never_creates_a_new_cut():
    p = {"index": 1, "approvedSubtitles": [
        {"text": "结束。", "sourceStartMs": 0, "sourceEndMs": 1000, "utteranceIndex": 0},
        {"text": "但是", "sourceStartMs": 3000, "sourceEndMs": 4000, "utteranceIndex": 1}]}
    activity = {"noSpeechRanges": [{"startMs": 1000, "endMs": 3000, "reason": "静音"}]}
    item = render.apply_render_policy([p], speech_activity=activity, acoustic=True)[0]
    ca.refine_item(item, [], None)
    audit = item["cleanup"]["noSpeechReconciliation"]
    assert audit["keptPauseMs"] == 160
    assert audit["appliedDeletionMs"] == 1840
    assert audit["unexplainedMs"] == 0


def test_whole_source_bypasses_model_and_all_edits():
    item = {"wholeSourceRange": {"startMs": 0, "endMs": 5000}}
    before = deepcopy(item)
    ca.refine_plan([item], {}, None)
    assert item == before


def test_postcheck_identifies_residual_omission_and_uncertain_syllable():
    assert ca.compare_output("甲乙丙丁", _words("甲乙啊丙丁"), {500: "啊"})[0]["kind"] == "possible-residual"
    missing = ca.compare_output("甲乙丙一二三四丁戊己", _words("甲乙丙丁戊己"), {700: ""})
    assert missing[0]["blocking"] and missing[0]["kind"] == "possible-omission"
    assert not ca.compare_output("甲乙丙丁", _words("甲乙丙丁"), {700: ""})
    assert not ca.compare_output("甲乙丙丁", _words("甲乙丙钉"), {700: ""})[0]["blocking"]


def test_workflow_uses_receipt_timing_and_blocks_on_failed_recognition(tmp_path, monkeypatch):
    write_json(tmp_path / "D-2.json", {"media": {"cutTiming": {"timeline": ["actual"]}}})
    item = {"index": -2, "cleanup": {"acousticAudit": {}}, "title": "测试"}
    def fail(clip, path, timing, *, video=None):
        assert timing["timeline"] == ["actual"]
        raise ca.CutAudioError("识别失败")
    monkeypatch.setattr(ca, "check_output", fail)
    report = {"missing": []}
    render.audit_render_audio([item], {-2: "media"}, tmp_path, tmp_path, report)
    assert report["missing"][0]["index"] == -2
    assert read_json(tmp_path / "cut-audio-review.json")[0]["blocking"]



def test_retimed_deletion_uses_final_utterance_and_keeps_short_retained_character():
    from pipeline.subtitle_reader import _merge_time_ranges

    rows = [{"text": "甲乙", "start_time": 0, "end_time": 200,
             "words": [{"text": "甲乙", "start_time": 0, "end_time": 200}]},
            {"text": "丙丁", "start_time": 200, "end_time": 400,
             "words": [{"text": "丙丁", "start_time": 200, "end_time": 400}]}]
    cut = {"startMs": 100, "endMs": 300, "utteranceIndex": 0, "globalSourceCharRange": [1, 2]}
    assert ca._context(rows, cut, True) == ("甲乙丙", "丁")
    ranges = [dict(cut, sourceText="乙丙"),
              dict(cut, startMs=320, endMs=380, globalSourceCharRange=[4, 4], sourceText="戊")]
    assert len(_merge_time_ranges(ranges)) == 2
