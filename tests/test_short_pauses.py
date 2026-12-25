from copy import deepcopy

import numpy as np
import pytest

from pipeline import auto_splice, render, short_pauses as sp


def audio(length=500):
    samples = np.full(16000 * 9, 0.12, dtype=np.float32)
    samples[5000*16:(5000+length)*16] = 0.001
    return samples


def clip():
    return {"approvedSubtitles": [
        {"text": "理解吗？", "sourceStartMs": 4000, "sourceEndMs": 5000},
        {"text": "但是还要看", "sourceStartMs": 5500, "sourceEndMs": 6500}],
        "cleanup": {"removeSourceRangesMs": []}}


def aligned(t):
    return None, [("吗", 4800, 5030), ("但", 5460, 5600)]


@pytest.mark.parametrize("ms,eligible", [(120, False), (290, False), (300, True),
                                          (1000, True), (1010, False)])
def test_bounds_and_offset(ms, eligible):
    assert list(sp.quiet_gaps(audio(ms), 123)) == ([(5123, 5123+ms, 0)] if eligible else [])


@pytest.mark.parametrize("level,ms,allowed", [(.025, 50, True), (.025, 60, False),
                                               (.04, 10, False)])
def test_weak_spike_requires_both_limits(level, ms, allowed):
    wave = audio()
    wave[5200*16:(5200+ms)*16] = level
    assert list(sp.quiet_gaps(wave, 0)) == ([(5000, 5500, ms)] if allowed else [])


def test_two_alignments_and_context_without_mutating_subtitles():
    item = clip()
    rows = deepcopy(item["approvedSubtitles"])
    calls = []
    def get_window(t):
        calls.append(t)
        return aligned(t)
    sp.propose(item, [4000, 6500], audio(), 0, get_window)
    cleanup = item["cleanup"]
    assert len(set(calls)) == 2
    assert item["approvedSubtitles"] == rows
    assert cleanup["shortPauseAudit"]["removedMs"] == 340
    assert cleanup["shortPauseAudit"]["events"][0]["cutMs"] == [5080, 5420]
    assert cleanup["shortPauseAudit"]["events"][0]["pauseType"] == "turn"
    sp.restore(cleanup, (5080, 5420), "preview-reverted")
    assert cleanup["removeSourceRangesMs"] == []
    assert cleanup["shortPauseAudit"]["removedMs"] == 0


def test_stretched_subtitle_uses_spoken_boundary_to_keep_turn():
    item = clip()
    item["approvedSubtitles"][0]["sourceEndMs"] = 5600
    item["approvedSubtitles"][1]["sourceStartMs"] = 5600
    sp.propose(item, [4000, 6500], audio(), 0, aligned)
    event = item["cleanup"]["shortPauseAudit"]["events"][0]
    assert event["pauseType"] == "turn"
    assert event["keptMs"] >= 160


def test_asr_protection_takes_priority_over_target():
    item = clip()
    tokens = [("吗", 4920, 5110), ("但", 5380, 5620)]
    sp.propose(item, [4000, 6500], audio(), 0, lambda t: (None, tokens))
    event = item["cleanup"]["shortPauseAudit"]["events"][0]
    assert event["cutMs"] == [5135, 5355]
    assert event["keptMs"] > event["targetPauseMs"]


def test_too_little_safe_silence_keeps_original():
    item = clip()
    tokens = [("吗", 4920, 5200), ("但", 5300, 5620)]
    sp.propose(item, [4000, 6500], audio(), 0, lambda t: (None, tokens))
    assert item["cleanup"]["shortPauseAudit"]["events"][0]["decision"] == "too-little-gain"
    assert not item["cleanup"]["removeSourceRangesMs"]


@pytest.mark.parametrize("reason", ["near-edit", "hook", "subtitle", "speech-island", "body-edge"])
def test_avoid_protected_intervals_before_recognition(reason):
    item = clip()
    body = [4000, 6500]
    if reason == "near-edit":
        item["cleanup"]["removeSourceRangesMs"].append({"startMs": 5600, "endMs": 5800})
    elif reason == "hook":
        item["hook"] = {"sourceStartMs": 5300, "sourceEndMs": 6000}
    elif reason == "subtitle":
        item["approvedSubtitles"][0]["sourceSpans"] = [{"startMs": 5070, "endMs": 5320}]
    elif reason == "speech-island":
        item["cleanup"]["protectedSpeechIslands"] = [{"startMs": 4930, "endMs": 5650}]
    else:
        body[0] = 4990
    original = deepcopy(item["cleanup"]["removeSourceRangesMs"])
    sp.propose(item, body, audio(), 0, lambda t: pytest.fail("unexpected recognition"))
    assert item["cleanup"]["removeSourceRangesMs"] == original
    assert item["cleanup"]["shortPauseAudit"]["events"][0]["decision"] == reason


@pytest.mark.parametrize("second", [[], [("啊", 4820, 5030), ("但", 5460, 5600)],
                                    [("吗", 4800, 5200), ("但", 5460, 5600)],
                                    [("吗", 4800, 5030), ("嗯", 5150, 5350), ("但", 5460, 5600)]])
def test_uncertain_or_quiet_speech_preserved(second):
    item = clip()
    sp.propose(item, [4000, 6500], audio(), 0, lambda t: aligned(t) if t > 1000 else (None, second))
    assert item["cleanup"]["removeSourceRangesMs"] == []


def test_dbs_default_and_natural_mode_are_mutually_exclusive():
    item = clip()
    activity = {"speechSegments": [{"startMs": 4000, "endMs": 6500}]}
    for acoustic, vad, enabled in [(True, activity, True), (True, None, False),
                                   (False, activity, False)]:
        plan = render.apply_render_policy([item], acoustic=acoustic, speech_activity=vad)
        assert plan[0]["cleanup"]["dbsCompact"] is enabled
        assert not plan[0]["cleanup"]["shortPauseEnabled"]
        natural = deepcopy(item)
        natural["cleanup"]["pauseMode"] = "natural"
        alt = render.apply_render_policy([natural], acoustic=acoustic, speech_activity=vad)
        assert alt[0]["cleanup"]["shortPauseEnabled"] is enabled
        assert not alt[0]["cleanup"]["dbsCompact"]
    whole = {"wholeSourceRange": {"startMs": 0, "endMs": 6500}}
    result = render.apply_render_policy([whole], acoustic=True, speech_activity=activity)
    assert not result[0]["cleanup"]["shortPauseEnabled"]
    assert not result[0]["cleanup"]["dbsCompact"]


def test_interjection_survives_even_when_vad_pads_merge():
    activity = {"speechSegments": [
        {"startMs": 3500, "endMs": 4980}, {"startMs": 5150, "endMs": 5260},
        {"startMs": 5500, "endMs": 6800}]}
    natural = clip()
    natural["cleanup"]["pauseMode"] = "natural"
    item = render.apply_render_policy([natural], acoustic=True, speech_activity=activity)[0]
    assert len(item["cleanup"]["protectedSpeechIslands"]) == 1
    sp.propose(item, [4000, 6500], audio(), 0, aligned)
    assert item["cleanup"]["shortPauseAudit"]["events"][0]["decision"] == "brief-speech"
    assert not item["cleanup"]["removeSourceRangesMs"]


def test_failed_encoded_pause_is_restored_from_source(monkeypatch):
    item = clip()
    sp.propose(item, [4000, 6500], audio(), 0, aligned)
    item["cleanup"]["autoSplice"] = {"bodyMs": [4000, 6500]}
    monkeypatch.setattr(auto_splice.ca, "pcm", lambda *args: audio())
    timing = {"timeline": [
        {"kind": "body", "sourceStartMs": 4000, "sourceEndMs": 5080, "outputStartMs": 0},
        {"kind": "body", "sourceStartMs": 5420, "sourceEndMs": 6500, "outputStartMs": 1080}]}
    check = {"blocking": True, "issues": [{"outputMs": 1080, "part": "body"}]}
    trial = auto_splice.retry_cut(item, timing, check, "input.mp4")
    assert trial["cleanup"]["removeSourceRangesMs"] == []
    assert trial["cleanup"]["shortPauseAudit"]["count"] == 0
    assert item["cleanup"]["shortPauseAudit"]["count"] == 1
