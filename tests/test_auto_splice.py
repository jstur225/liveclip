from copy import deepcopy

import numpy as np
import pytest

from pipeline import auto_splice as sp
from pipeline import cut_audio as ca
from pipeline import render
from pipeline.core.utils import read_json, write_json


def words(text):
    return [(c, 100 + 160 * i, 235 + 160 * i) for i, c in enumerate(text)]


def test_equivalent_sounds_preserve_tones_and_never_change_text():
    for expected, heard in (("卖课", "麦克"), ("钵", "波"), ("+", "加"), ("yun", "运")):
        assert sp._equivalent({"expected": expected, "heard": heard})
    assert not sp._equivalent({"expected": "卖", "heard": "买"})
    assert not sp._equivalent({"expected": "课", "heard": "出"})
    assert sp._spoken_number("再准备三零零万") == "再准备三百万"
    assert sp._spoken_number("号码三零零") == "号码三零零"


def test_repeated_take_requires_exact_approved_phonemes():
    raw = words("你想把克麦克卖出卖出名头那不行")
    assert list(sp._repeat_splits(raw, "你想把卖课卖出名头那不行", 3)) == [(3, 4, 6, 8)]
    assert not list(sp._repeat_splits(raw, "你想把卖课卖到名头那不行", 3))
    assert not list(sp._repeat_splits(raw, "你想把卖课卖出名头那不行", 1))


def test_preview_uses_actual_kept_samples_without_speed_or_time_drift():
    audio = np.ones(16000, dtype=np.float32)
    spans = sp._ranges(0, 1000, [{"startMs": 205, "endMs": 700}])
    preview, joins = sp._audio(audio, 0, spans)
    assert len(preview) == 505 * 16 and joins == {205: (205, 700)}
    assert preview[0] == preview[205 * 16] == 0
    assert preview[205 * 16 - 1] < .02
    assert audio.min() == 1


def test_no_silence_or_fake_audio_on_incomplete_input():
    with pytest.raises(ca.CutAudioError):
        sp._audio(np.zeros(80), 0, [(0, 300)])


def test_original_waveform_check_is_not_permission_to_keep_the_wrong_take():
    x = np.random.default_rng(18).normal(size=3000)
    assert sp._correlation(x, np.pad(x, (70, 60))) > .99
    assert sp._correlation(x, np.pad(-x, (70, 60))) < .5
    issue = {"expected": "课", "heard": "出", "context": "你想把卖课卖出名头",
             "contextOffset": 4, "kind": "possible-truncation"}
    assert sp._source_token(issue, words("卖出卖出名头"), 0, 1700) is None
    assert sp._source_token({**issue, "expected": "给", "heard": "跟",
                             "context": "我给你们讲", "contextOffset": 1},
                            words("我给你们讲"), 0, 1800)[0] == "给"


def test_context_recheck_preserves_hard_blocks_and_finds_fillers(monkeypatch):
    issue = {"expected": "", "heard": "嗯", "context": "这个人住一起", "outputMs": 800,
             "kind": "possible-residual", "part": "body", "blocking": False}
    wave = np.zeros(32000, dtype="f")
    timing = {"timeline": [{"kind": "body", "outputStartMs": 0, "outputEndMs": 2000}]}
    monkeypatch.setattr(sp, "_snippet", lambda *args: "这个人嗯住一起")
    result = sp.verify({"issues": [issue]}, wave, timing)
    assert result["blocking"] and result["issues"][0]["decision"] == "persistent"
    monkeypatch.setattr(sp, "_snippet", lambda *args: "这个人住一起")
    result = sp.verify({"issues": [issue]}, wave, timing)
    assert not result["blocking"] and len(result["findings"]) == 1
    assert sp.verify({"issues": [dict(issue, blocking=True)]}, wave, timing)["blocking"]


def test_refinement_rejects_candidate_that_fails_second_context(monkeypatch):
    cut = {"startMs": 900, "endMs": 1200}
    item = {"cleanup": {"removeSourceRangesMs": [cut]}, "approvedSubtitles": []}
    before = deepcopy(item)
    issue = {"kind": "possible-residual", "context": "前边后面", "expected": ""}
    monkeypatch.setattr(sp, "_fit", lambda w, t, target, window: (int(window == sp.WINDOWS[1]), ""))
    result = sp._audition(item, (0, 2400), np.zeros(38400), 0, cut, issue, [(1, ""), (1, "")], False)
    assert not result["accepted"] and result["tried"] > 0 and item == before


@pytest.mark.parametrize("passed", [False, True])
@pytest.mark.parametrize("receipt", [False, True])
def test_retry_commits_only_verified_output(monkeypatch, tmp_path, passed, receipt):
    item = {"index": -2, "title": "验证", "cleanup": {"autoSplice": {"encodedRetry": ["trial"]}}}
    check = {"issues": ["residual"], "blocking": True}
    path = tmp_path / "-2_验证.mp4"
    path.write_bytes(b"first")
    old = {"index": -2, "editPlan": {"timeline": ["old"]}, "captions": []}
    write_json(tmp_path / "edit-plans.json", [old])
    if receipt:
        write_json(tmp_path / "D-2.json", {"media": {}, "planFingerprint": "base"})
    def encode(video, source, plan, output):
        path2 = type(path)(output)
        (path2 / path.name).write_bytes(b"repaired")
        write_json(path2 / "edit-plans.json", [{**old, "editPlan": {"timeline": ["new"]},
                                                "subtitleIntegrityAudit": {"status": "passed"}}])
    monkeypatch.setattr(sp, "retry_cut", lambda *a: item)
    monkeypatch.setattr(render, "render_clip", encode)
    monkeypatch.setattr(render, "_probe_rendered_output", lambda p: {})
    monkeypatch.setattr(ca, "check_output", lambda *a, **kw: {"issues": [], "blocking": not passed})
    result = render._retry_encoded_audio(item, path, {}, check, "video", "source", tmp_path,
                                         tmp_path if receipt else None)
    assert result["retry"]["accepted"] is passed
    assert path.read_bytes() == (b"repaired" if passed else b"first")
    if receipt and passed:
        new = read_json(tmp_path / "D-2.json")
        assert new["planFingerprint"] == "base" and new["media"]["cutTiming"]["timeline"] == ["new"]
        assert new["sha256"] == render._file_sha256(path)
    elif not receipt:
        assert read_json(tmp_path / "edit-plans.json")[0]["editPlan"]["timeline"] == [
            "new" if passed else "old"]



def test_ambiguous_alignment_retries_original_audio(monkeypatch):
    source = [{"start_time": 5000, "end_time": 9000, "text": "甲乙啊丙丁"}]
    item = {"index": 1, "startUtteranceIndex": 0, "endUtteranceIndex": 0, "approvedSubtitles": [
        {"utteranceIndex": 0, "text": "甲乙丙丁", "sourceStartMs": 5000, "sourceEndMs": 9000}],
        "cleanup": {"removeSourceRangesMs": [{"startMs": 6500, "endMs": 6800,
                     "utteranceIndex": 0, "sourceText": "啊", "sourceCharRange": [2, 2]}]}}
    calls = []

    def get_window(start):
        calls.append(start)
        tokens = [(c, a + 6000, b + 6000) for c, a, b in words("甲乙啊丙丁")]
        return np.zeros(8 * 16000), [] if len(calls) == 1 else tokens

    ca.refine_item(item, source, get_window)
    edge = item["cleanup"]["acousticAudit"]["edits"][0]["boundaryRefinement"]["edges"]["startMs"]
    assert edge["recoveredWindowMs"] == calls[1] != calls[0]


def test_outer_edge_needs_support_and_respects_adjacent_word(monkeypatch):
    rows = [{"start_time": 0, "end_time": 610, "text": "情绪价值"},
            {"start_time": 750, "end_time": 1300, "text": "你不要"}]
    tokens = words("情绪价值你不要")
    monkeypatch.setattr(ca, "recognize", lambda wave, t: tokens)
    assert 635 < sp._outer(np.zeros(32000), 0, rows, 0, 610, True) <= tokens[4][1]
    monkeypatch.setattr(ca, "recognize", lambda wave, t: [])
    assert sp._outer(np.zeros(32000), 0, rows, 0, 610, True) == 610


def test_declared_short_keep_does_not_prevent_recovering_other_onset():
    cut = {"startMs": 200, "endMs": 1500}
    options = list(sp._variants(cut, 171, 3000, np.zeros(64000), 0, False))
    assert any(a == 200 and b < 1500 for [(a, b)] in options)
    assert all(a == 200 or a - 171 >= 65 for [(a, b)] in options)
