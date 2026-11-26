import json

import pytest

from pipeline.correction_lexicon import build_snapshot

import pipeline.feishu_sync as feishu_module
import pipeline.subtitle_reader as subtitle_reader_module


def test_same_second_unique_verbatim_statement_keeps_its_source_index():
    lines = [{'text': '你能看得出来。'}]
    candidates = [{'text': '你能看得出来？', 'utteranceIndex': 242},
                  {'text': '你能看得出来。', 'utteranceIndex': 243}]
    pairs = subtitle_reader_module._match_same_second(lines,candidates,clip_index=2,timestamp='00:08:33')
    assert pairs[0][1]['utteranceIndex'] == 243


def test_same_second_identical_duplicate_still_rejects_ambiguous_deletion():
    lines = [{'text': '你能看得出来。'}]
    candidates = [{'text': '你能看得出来。', 'utteranceIndex': 242},
                  {'text': '你能看得出来。', 'utteranceIndex': 243}]
    with pytest.raises(subtitle_reader_module.SubtitleReadbackError,match='多个近似匹配'):
        subtitle_reader_module._match_same_second(lines,candidates,clip_index=2,timestamp='00:08:33')
from pipeline.core.job import STAGES
from pipeline.render import (
    RenderGateError,
    apply_render_policy,
    load_highlight_selection,
    select_sample_plan,
)
from pipeline.subtitle_reader import (
    SubtitleReadbackError,
    align_authoritative_content,
    align_content,
    analyze_inline_edit,
    compile_approved_plan,
    parse_approved_content,
    pin_retest_rows,
    validate_approved_subtitle_survival,
)


def utterance(index, start_ms=None, text=None, duration_ms=1800):
    start = index * 2000 if start_ms is None else start_ms
    value = text or f"第{index}句原文"
    width = duration_ms / len(value)
    return {
        "start_time": start,
        "end_time": start + duration_ms,
        "text": value,
        "words": [{
            "text": char,
            "start_time": round(start + char_index * width),
            "end_time": round(start + (char_index + 1) * width),
        } for char_index, char in enumerate(value)],
    }


def base_plan(index=1, start=0, end=5):
    return [{
        "index": index,
        "title": "本地旧标题",
        "titleLines": ["本地旧标题"],
        "coreViewpoint": "观点",
        "account": ["商学院商业号"],
        "keywords": [],
        "startUtteranceIndex": start,
        "endUtteranceIndex": end,
        "hook": None,
    }]


def selected_row(content, index=1):
    return {
        "index": index,
        "recordId": f"rec-{index}",
        "title": f"D{index}｜飞书人工标题",
        "shortTitle": "人工短标题",
        "videoDescription": "飞书人工标题\n#人工终稿",
        "content": content,
        "account": ["研究院星座号"],
        "status": "选中",
        "highlightContent": "运用视频本身前5秒",
    }


def test_teacher_approved_subtitle_compile_and_record_pin_preserve_status():
    utterances = [utterance(0), utterance(1)]
    row = {**selected_row('[00:00:00] 第0句原文\n[00:00:02] 第1句原文'), 'status': '老师通过'}
    plan, report = compile_approved_plan('test-batch', [row], base_plan(end=1), utterances)
    assert plan[0]['reviewStatus'] == row['status'] == '老师通过'
    assert report['summary']['selected'] == 1
    other = {**row, 'recordId': 'unrelated', 'index': 2}
    for binding in [{'selectedRecordIds': ['rec-1']}, {'selectedIndexes': [1]}]:
        manifest = {'orchestration': binding}
        assert pin_retest_rows([row, other], manifest) == [row]
        with pytest.raises(SubtitleReadbackError):
            pin_retest_rows([{**row, 'status': '老师弃选'}], manifest)


def test_editor_only_approval_is_pending_and_not_a_production_selection():
    row = selected_row('[00:00:00] 第0句原文')
    editor = {**row, 'index': 2, 'recordId': 'editor', 'status': '剪辑通过'}
    with pytest.raises(SubtitleReadbackError, match='仅剪辑通过'):
        compile_approved_plan('test-batch', [row, editor], base_plan(end=0), [utterance(0)])
    plan, report = compile_approved_plan('test-batch', [row, editor], base_plan(end=0), [utterance(0)], allow_pending=True)
    assert len(plan) == 1 and report['summary']['pendingExcluded'] == 1


def test_legacy_dummy_timing_rejects_inline_media_deletion():
    source = utterance(3, text="然后继续讲")
    source["legacySourceSecond"] = source["start_time"] // 1000
    source["words"] = [{
        "text": source["text"],
        "start_time": source["start_time"],
        "end_time": source["end_time"],
    }]

    with pytest.raises(SubtitleReadbackError, match="legacy 全句占位时间"):
        analyze_inline_edit(
            source, "继续讲", clip_index=1, utterance_index=3)


def test_subtitle_preflight_protects_tiny_approved_audio_from_vad_bridge():
    approved = [
        {"utteranceIndex": 143, "sourceStartMs": 2131000, "sourceEndMs": 2135000,
         "sourceSpans": [{"startMs": 2131000, "endMs": 2135000}]},
        {"utteranceIndex": 148, "sourceStartMs": 2141000, "sourceEndMs": 2141100,
         "sourceSpans": [{"startMs": 2141000, "endMs": 2141100}]},
        {"utteranceIndex": 150, "sourceStartMs": 2143000, "sourceEndMs": 2145000,
         "sourceSpans": [{"startMs": 2143000, "endMs": 2145000}]},
    ]
    removals = [
        {"startMs": 2135000, "endMs": 2141000},
        {"startMs": 2141100, "endMs": 2143000},
    ]
    activity = {
        "speechSegments": [{"startMs": 2140900, "endMs": 2141200}],
        "noSpeechRanges": [{
            "startMs": 2133590,
            "endMs": 2135530,
        }],
    }

    validate_approved_subtitle_survival(
        clip_index=19,
        approved_subtitles=approved,
        removal_ranges=removals,
        speech_activity=activity,
    )


def test_same_second_legacy_deletion_matches_kept_text_not_shifted_occurrence():
    rows = [
        {
            "start_time": 2141000, "end_time": 2141100,
            "text": "我现在。", "legacySourceSecond": 2141,
            "legacyOccurrence": 1,
        },
        {
            "start_time": 2141100, "end_time": 2143000,
            "text": "假说我是子贤。", "legacySourceSecond": 2141,
            "legacyOccurrence": 2,
        },
    ]
    parsed = parse_approved_content("[00:35:41] 假如说。", clip_index=19)

    aligned = align_content(parsed, rows, start=0, end=1, clip_index=19)

    assert aligned[0]["utteranceIndex"] == 1
    assert aligned[0]["text"] == "假说我是子贤。"


def test_authoritative_retime_keeps_human_text_and_right_biases_after_deleted_audio():
    source = [
        utterance(0, start_ms=0, text="开场内容", duration_ms=2000),
        utterance(1, start_ms=2000, text="这一整段由终稿删除", duration_ms=5000),
        utterance(2, start_ms=7000, text="先完成后完美", duration_ms=3000),
    ]
    parsed = parse_approved_content(
        "[00:00:00] 开场内容\n[00:00:07] 先完成后完美", clip_index=1)

    aligned, removals, audit = align_authoritative_content(
        parsed, source, start=0, end=2, clip_index=1)

    assert [item["approvedText"] for item in aligned] == ["开场内容", "先完成后完美"]
    assert aligned[1]["startMs"] == 7000
    assert [item["utteranceIndex"] for item in aligned] == [0, 2]
    assert any(item["startMs"] == 2000 and item["endMs"] == 7000
               for item in removals)
    assert audit["mode"] == "authoritative-text-fresh-timing"


def test_exact_highlight_timing_can_fit_inside_long_utterance_span(tmp_path):
    approved = [{
        "index": 18,
        "startUtteranceIndex": 47,
        "endUtteranceIndex": 48,
        "approvedSubtitles": [
            {"utteranceIndex": 47, "sourceStartMs": 898711, "sourceEndMs": 901760},
            {"utteranceIndex": 48, "sourceStartMs": 901940, "sourceEndMs": 903410},
        ],
    }]
    from pipeline.render import _fingerprint
    plan_fp = _fingerprint(approved)
    (tmp_path / "highlight-selection.json").write_text(json.dumps({
        "approvedPlanFingerprint": plan_fp,
        "items": [{
            "index": 18,
            "hook": {
                "startUtteranceIndex": 47,
                "endUtteranceIndex": 48,
                "sourceStartMs": 898711,
                "sourceEndMs": 903410,
            },
        }],
    }), encoding="utf-8")

    highlights, _fingerprint_value = load_highlight_selection(
        tmp_path, approved, plan_fp)

    assert highlights[18]["sourceEndMs"] - highlights[18]["sourceStartMs"] == 4699


def test_stage_places_subtitle_approved_before_rendered():
    assert STAGES.index("awaiting_selection") < STAGES.index("subtitle_approved")
    assert STAGES.index("subtitle_approved") < STAGES.index("layout_ready")
    assert STAGES.index("layout_ready") < STAGES.index("rendered")


def test_retest_record_pin_cannot_expand_to_other_selected_rows():
    manifest = {"orchestration": {"retest": {
        "active": True, "recordIds": ["rec-1"],
    }}}
    rows = [
        {"index": 1, "recordId": "rec-1", "status": "选中"},
        {"index": 2, "recordId": "rec-2", "status": "选中"},
    ]

    assert pin_retest_rows(rows, manifest) == [rows[0]]
    with pytest.raises(SubtitleReadbackError, match="缺失或重复"):
        pin_retest_rows([rows[1]], manifest)


def test_render_policy_disables_legacy_word_gap_cleanup_without_mutating_input():
    old = [{
        "index": 1,
        "cleanup": {"autoDetect": False, "removeSourceRangesMs": [{"startMs": 1, "endMs": 2}]},
        "subtitles": None,
    }]
    upgraded = apply_render_policy(old)

    assert old[0]["cleanup"]["autoDetect"] is False
    assert old[0]["subtitles"] is None
    assert upgraded[0]["cleanup"]["autoDetect"] is False
    assert upgraded[0]["cleanup"]["maxPauseMs"] == 1000
    assert upgraded[0]["cleanup"]["keepPauseMs"] == 0
    assert upgraded[0]["cleanup"]["removeSourceRangesMs"] == [{"startMs": 1, "endMs": 2}]
    assert upgraded[0]["subtitles"]["maxLines"] == 1
    assert upgraded[0]["subtitles"]["fontSize"] == 85
    assert upgraded[0]["subtitles"]["maxCharsPerLine"] == 13
    assert upgraded[0]["subtitles"]["titleWidthRatio"] == 0.8
    assert upgraded[0]["subtitles"]["measureTitleWidth"] is True


def test_render_policy_injects_only_vad_ranges_overlapping_approved_body():
    plan = [{
        "index": 1,
        "cleanup": {"removeSourceRangesMs": [{
            "startMs": 3000, "endMs": 3200, "reason": "人工删除",
        }]},
        "approvedSubtitles": [{
            "utteranceIndex": 1, "sourceStartMs": 2000, "sourceEndMs": 5000,
            "sourceSpans": [{"startMs": 2000, "endMs": 3000}],
        }],
    }]
    activity = {"noSpeechRanges": [
        {"startMs": 0, "endMs": 1500, "reason": "outside"},
        {"startMs": 3500, "endMs": 4800,
         "reason": "FSMN-VAD 检出无语音停顿 1300ms（>1000ms），整段删除"},
        {"startMs": 6000, "endMs": 8000, "reason": "outside"},
    ]}

    rendered = apply_render_policy(plan, speech_activity=activity,
                                   speech_activity_fp="vad-fp")

    cleanup = rendered[0]["cleanup"]
    assert cleanup["autoDetect"] is False
    assert cleanup["removeSourceRangesMs"] == [
        {"startMs": 3000, "endMs": 3200, "reason": "人工删除"},
        {"startMs": 3500, "endMs": 4800,
         "reason": "FSMN-VAD 检出无语音停顿 1300ms（>1000ms），整段删除"},
    ]
    assert cleanup["noSpeechDetection"]["removedMs"] == 1300
    assert cleanup["noSpeechDetection"]["keepNoSpeechMs"] == 0


def test_render_policy_keeps_vad_speech_islands_but_deletes_stretched_pause():
    plan = [{
        "index": 4,
        "cleanup": {"removeSourceRangesMs": []},
        "approvedSubtitles": [{
            "utteranceIndex": 220,
            "sourceStartMs": 447010,
            "sourceEndMs": 449730,
            "sourceSpans": [{"startMs": 447010, "endMs": 449730}],
            "text": "皇后哎",
        }],
    }]
    activity = {
        "speechSegments": [
            {"startMs": 432350, "endMs": 447130},
            {"startMs": 448990, "endMs": 452780},
        ],
        "noSpeechRanges": [{
            "startMs": 446830,
            "endMs": 449350,
            "reason": "FSMN-VAD 与波形共同确认无语音停顿 2520ms（>1000ms），整段删除",
        }],
    }

    rendered = apply_render_policy(
        plan, speech_activity=activity, speech_activity_fp="pre-exemption-vad")
    cleanup = rendered[0]["cleanup"]

    assert [(item["startMs"], item["endMs"])
            for item in cleanup["removeSourceRangesMs"]] == [
        (447280, 448840),
    ]
    assert cleanup["noSpeechDetection"]["removedMs"] == 1560
    reconciliation = cleanup["noSpeechReconciliation"]
    assert reconciliation["candidateMs"] == 2340
    assert reconciliation["appliedDeletionMs"] == 1560
    assert reconciliation["verifiedSpeechProtectedMs"] == 780
    assert reconciliation["discardedShortResidualMs"] == 0
    assert reconciliation["unexplainedMs"] == 0


def test_render_policy_does_not_treat_approved_asr_span_as_continuous_speech():
    plan = [{
        "index": 1,
        "cleanup": {"removeSourceRangesMs": []},
        "approvedSubtitles": [{
            "utteranceIndex": 7,
            "sourceStartMs": 0,
            "sourceEndMs": 5000,
            "sourceSpans": [{"startMs": 2000, "endMs": 2500}],
            "text": "批准保留",
        }],
    }]
    activity = {
        "speechSegments": [
            {"startMs": 0, "endMs": 650},
            {"startMs": 4350, "endMs": 5000},
        ],
        "noSpeechRanges": [{
            "startMs": 500,
            "endMs": 4500,
            "reason": "FSMN-VAD 与波形共同确认无语音停顿 4000ms（>1000ms），整段删除",
        }],
    }

    rendered = apply_render_policy(plan, speech_activity=activity)
    ranges = rendered[0]["cleanup"]["removeSourceRangesMs"]

    assert [(item["startMs"], item["endMs"]) for item in ranges] == [
        (800, 4200),
    ]


def test_human_prefix_refinement_never_enters_approved_source_span():
    plan = [{
        "index": 27,
        "cleanup": {"removeSourceRangesMs": [
            {
                "startMs": 5348640,
                "endMs": 5349030,
                "reason": "飞书人工终稿删除句内文字，对应音视频同步删除",
                "utteranceIndex": 2728,
                "sourceCharRange": [0, 1],
            },
            {
                "startMs": 5349420,
                "endMs": 5349810,
                "reason": "飞书人工终稿删除句内文字，对应音视频同步删除",
                "utteranceIndex": 2728,
                "sourceCharRange": [4, 5],
            },
        ]},
        "approvedSubtitles": [{
            "utteranceIndex": 2728,
            "sourceStartMs": 5348640,
            "sourceEndMs": 5349810,
            "sourceSpans": [{"startMs": 5349030, "endMs": 5349420}],
            "text": "人嘛",
        }],
    }]
    activity = {
        "waveformLowEnergyRanges": [{
            "startMs": 5349260,
            "endMs": 5349730,
            "durationMs": 470,
            "bridgedNoiseMs": 0,
        }],
        "noSpeechRanges": [],
    }

    rendered = apply_render_policy(plan, speech_activity=activity)
    prefix = rendered[0]["cleanup"]["removeSourceRangesMs"][0]

    assert prefix["endMs"] == 5349030
    assert prefix["boundaryRefinement"]["proposedEndMs"] == 5349580
    assert prefix["boundaryRefinement"]["keptTextSourceSpan"] == {
        "startMs": 5349030,
        "endMs": 5349420,
    }
    assert prefix["boundaryRefinement"]["protectionApplied"] is True


def test_human_prefix_refinement_protects_short_kept_suffix():
    plan = [{
        "index": 29,
        "cleanup": {"removeSourceRangesMs": [{
            "startMs": 5638350,
            "endMs": 5640429,
            "reason": "飞书人工终稿删除句内文字，对应音视频同步删除",
            "utteranceIndex": 2865,
            "sourceCharRange": [0, 6],
        }]},
        "approvedSubtitles": [{
            "utteranceIndex": 2865,
            "sourceStartMs": 5638350,
            "sourceEndMs": 5641320,
            "sourceSpans": [{"startMs": 5640429, "endMs": 5641023}],
            "text": "木星。",
        }],
    }]
    activity = {
        "waveformLowEnergyRanges": [{
            "startMs": 5640370,
            "endMs": 5641220,
            "durationMs": 850,
            "bridgedNoiseMs": 0,
        }],
        "noSpeechRanges": [],
    }

    rendered = apply_render_policy(plan, speech_activity=activity)
    prefix = rendered[0]["cleanup"]["removeSourceRangesMs"][0]

    assert prefix["endMs"] == 5640429
    assert prefix["boundaryRefinement"]["proposedEndMs"] == 5641070
    assert prefix["boundaryRefinement"]["protectionApplied"] is True


def test_render_policy_snaps_human_prefix_deletion_to_following_waveform_valley():
    plan = [{
        "index": 1,
        "cleanup": {"removeSourceRangesMs": [{
            "startMs": 141820,
            "endMs": 142257,
            "reason": "飞书人工终稿删除句内文字，对应音视频同步删除",
        }]},
        "approvalAudit": {"partialRemovalRanges": [{
            "startMs": 141820,
            "endMs": 142257,
            "reason": "飞书人工终稿删除句内文字，对应音视频同步删除",
            "utteranceIndex": 66,
            "sourceCharRange": [0, 1],
            "sourceText": "参加",
        }]},
        "approvedSubtitles": [{
            "utteranceIndex": 66,
            "sourceStartMs": 141820,
            "sourceEndMs": 145320,
        }],
    }]
    activity = {
        "waveformLowEnergyRanges": [{
            "startMs": 142711, "endMs": 142987,
            "durationMs": 276, "bridgedNoiseMs": 0,
        }],
        "noSpeechRanges": [],
    }

    rendered = apply_render_policy(
        plan, speech_activity=activity, speech_activity_fp="hybrid-fp")

    removal = rendered[0]["cleanup"]["removeSourceRangesMs"][0]
    assert removal["startMs"] == 141820
    assert removal["endMs"] == 142837
    assert removal["boundaryRefinement"]["originalEndMs"] == 142257
    assert removal["boundaryRefinement"]["waveformEndMs"] == 142987
    assert removal["boundaryRefinement"]["preservedLeadInMs"] == 150
    assert rendered[0]["cleanup"]["seamSmoothing"]["audioFadeMs"] == 20
    assert rendered[0]["cleanup"]["seamSmoothing"]["humanPrefixLeadInMs"] == 150


def test_render_policy_preserves_only_available_quiet_lead_in():
    plan = [{
        "index": 1,
        "cleanup": {"removeSourceRangesMs": [{
            "startMs": 500,
            "endMs": 1000,
            "reason": "飞书人工终稿删除句内文字，对应音视频同步删除",
            "utteranceIndex": 3,
            "sourceCharRange": [0, 1],
        }]},
        "approvedSubtitles": [{
            "utteranceIndex": 3,
            "sourceStartMs": 500,
            "sourceEndMs": 1800,
        }],
    }]
    activity = {
        "waveformLowEnergyRanges": [{
            "startMs": 1050, "endMs": 1120,
            "durationMs": 70, "bridgedNoiseMs": 0,
        }],
        "noSpeechRanges": [],
    }

    rendered = apply_render_policy(plan, speech_activity=activity,
                                   speech_activity_fp="other-source-fp")

    removal = rendered[0]["cleanup"]["removeSourceRangesMs"][0]
    assert removal["endMs"] == 1050
    assert removal["boundaryRefinement"]["preservedLeadInMs"] == 70
    assert removal["boundaryRefinement"]["targetLeadInMs"] == 150


def test_highlight_selection_is_separate_from_immutable_approved_plan(tmp_path):
    approved = [{
        "index": 1,
        "startUtteranceIndex": 3,
        "endUtteranceIndex": 8,
        "approvedSubtitles": [{
            "utteranceIndex": value,
            "sourceStartMs": value * 1000,
            "sourceEndMs": (value + 1) * 1000,
        } for value in range(3, 9)],
    }]
    from pipeline.render import _fingerprint
    plan_fp = _fingerprint(approved)
    (tmp_path / "highlight-selection.json").write_text(json.dumps({
        "approvedPlanFingerprint": plan_fp,
        "items": [{
            "index": 1,
            "hook": {"startUtteranceIndex": 7, "endUtteranceIndex": 8,
                     "reason": "中后段强句"},
        }],
    }, ensure_ascii=False), encoding="utf-8")

    highlights, highlight_fp = load_highlight_selection(tmp_path, approved, plan_fp)
    render_plan = apply_render_policy(approved, highlights)

    assert approved[0].get("hook") is None
    assert render_plan[0]["hook"]["startUtteranceIndex"] == 7
    assert highlight_fp


def test_highlight_selection_rejects_single_long_sentence(tmp_path):
    approved = [{
        "index": 1,
        "approvedSubtitles": [{
            "utteranceIndex": 7,
            "sourceStartMs": 7000,
            "sourceEndMs": 15580,
        }],
    }]
    from pipeline.render import _fingerprint
    plan_fp = _fingerprint(approved)
    (tmp_path / "highlight-selection.json").write_text(json.dumps({
        "approvedPlanFingerprint": plan_fp,
        "items": [{
            "index": 1,
            "hook": {"startUtteranceIndex": 7, "endUtteranceIndex": 7},
        }],
    }, ensure_ascii=False), encoding="utf-8")

    with pytest.raises(RenderGateError, match="不能超过5秒"):
        load_highlight_selection(tmp_path, approved, plan_fp)


def test_content_parser_uses_hours_and_rejects_non_strict_lines():
    parsed = parse_approved_content("[02:03:04] 两小时后的字幕", clip_index=1)
    assert parsed[0]["sourceSecond"] == 2 * 3600 + 3 * 60 + 4

    with pytest.raises(SubtitleReadbackError, match="格式错误"):
        parse_approved_content("[03:04] 旧短格式不再接受", clip_index=1)


def test_cli_returns_nonzero_and_stderr_on_readback_error(monkeypatch, capsys):
    def fail():
        raise SubtitleReadbackError("人工稿时间戳无法对齐")

    monkeypatch.setattr(subtitle_reader_module, "main", fail)

    assert subtitle_reader_module.cli() == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "人工稿时间戳无法对齐" in captured.err


def test_compile_applies_feishu_title_text_and_all_deletion_shapes():
    source = [utterance(i) for i in range(6)]
    content = "\n".join([
        "[00:00:02] 第1句原文",
        "[00:00:04] 第2句人工改字",
        "[00:00:08] 第4句原文",
    ])
    approved, report = compile_approved_plan(
        "b1", [selected_row(content)], base_plan(), source)

    item = approved[0]
    assert item["feishuTitle"] == "D1｜飞书人工标题"
    assert item["title"] == "飞书人工标题"
    assert item["shortTitle"] == "人工短标题"
    assert item["videoDescription"] == "飞书人工标题\n#人工终稿"
    assert item["account"] == ["研究院星座号"]
    assert item["startUtteranceIndex"] == 1
    assert item["endUtteranceIndex"] == 4
    assert item["strictHumanBoundaries"] is True
    assert item["highlightMode"] == "body_opening"
    assert item["hook"] is None
    assert item["cleanup"]["autoDetect"] is False
    assert item["cleanup"]["maxPauseMs"] == 1000
    assert item["cleanup"]["keepPauseMs"] == 0
    assert item["cleanup"]["removeUtteranceRanges"] == [{
        "startUtteranceIndex": 3,
        "endUtteranceIndex": 3,
        "reason": "飞书人工终稿删除字幕行，对应音视频同步删除",
    }]
    assert [row["utteranceIndex"] for row in item["approvedSubtitles"]] == [1, 2, 4]
    assert item["approvedSubtitles"][1]["text"] == "第2句人工改字"
    audit = report["items"][0]
    assert audit["deletedHead"] == [0]
    assert audit["deletedMiddle"] == [3]
    assert audit["deletedTail"] == [5]
    assert audit["editedCount"] == 1
    assert audit["textCorrectionCount"] == 1
    assert audit["partialDeletionCount"] == 0


def test_same_second_deletion_uses_text_to_choose_correct_source_line():
    source = [
        utterance(0, start_ms=0, text="嗯"),
        utterance(1, start_ms=500, text="除了这一条路没有别的路"),
        utterance(2, start_ms=2000, text="最后给出结论"),
    ]
    content = "\n".join([
        "[00:00:00] 除了这一条路没有别的路",
        "[00:00:02] 最后给出结论",
    ])
    approved, report = compile_approved_plan(
        "b1", [selected_row(content)], base_plan(end=2), source)

    assert approved[0]["startUtteranceIndex"] == 1
    assert report["items"][0]["deletedHead"] == [0]


def test_compile_uses_feishu_highlight_choice_instead_of_stale_base_hook():
    source = [utterance(i) for i in range(6)]
    content = "\n".join(
        f"[00:00:{i * 2:02d}] 第{i}句原文" for i in range(6))
    base = base_plan()
    base[0]["hook"] = {"startUtteranceIndex": 4, "endUtteranceIndex": 4}
    body_row = selected_row(content)

    approved, report = compile_approved_plan("b1", [body_row], base, source)

    assert approved[0]["hook"] is None
    assert approved[0]["highlightMode"] == "body_opening"
    assert report["summary"]["bodyOpeningClips"] == 1


def test_compile_maps_exact_feishu_highlight_to_final_hook():
    source = [utterance(i) for i in range(6)]
    content = "\n".join(
        f"[00:00:{i * 2:02d}] 第{i}句原文" for i in range(6))
    row = selected_row(content)
    row["highlightContent"] = "\n".join([
        "[00:00:06] 第3句原文",
        "[00:00:08] 第4句原文",
    ])

    approved, report = compile_approved_plan("b1", [row], base_plan(), source)

    assert approved[0]["highlightMode"] == "highlight"
    assert approved[0]["hook"]["startUtteranceIndex"] == 3
    assert approved[0]["hook"]["endUtteranceIndex"] == 4
    assert report["summary"]["highlightClips"] == 1


def test_compile_rejects_unconfirmed_highlight_and_fingerprint_tracks_choice():
    source = [utterance(0)]
    row = selected_row("[00:00:00] 第0句原文")
    before = subtitle_reader_module.readback_fingerprint([row])
    row["highlightContent"] = "待高光Agent审核"

    assert subtitle_reader_module.readback_fingerprint([row]) != before
    with pytest.raises(SubtitleReadbackError, match="高光片段尚未确认"):
        compile_approved_plan("b1", [row], base_plan(end=0), source)


def test_readback_fingerprint_tracks_short_title_and_description():
    row = selected_row("[00:00:00] 第0句原文")
    row["shortTitle"] = "短标题A"
    row["videoDescription"] = "描述A"
    before = subtitle_reader_module.readback_fingerprint([row])
    row["shortTitle"] = "短标题B"
    assert subtitle_reader_module.readback_fingerprint([row]) != before
    row["shortTitle"] = "短标题A"
    row["videoDescription"] = "描述B"
    assert subtitle_reader_module.readback_fingerprint([row]) != before


def test_compile_rejects_publish_metadata_out_of_sync():
    source = [utterance(0)]
    row = selected_row("[00:00:00] 第0句原文")
    row["title"] = "D1｜人工改后的标题"

    with pytest.raises(SubtitleReadbackError, match="视频号视频描述第一行仍为"):
        compile_approved_plan("b1", [row], base_plan(end=0), source)

    row["videoDescription"] = "人工改后的标题\n#人工终稿"
    row["shortTitle"] = "超过八个字的人工短标题"
    with pytest.raises(SubtitleReadbackError, match="短标题超过8字"):
        compile_approved_plan("b1", [row], base_plan(end=0), source)


@pytest.mark.parametrize("field", [
    "title", "shortTitle", "videoDescription", "content", "highlightContent",
])
def test_compile_hard_blocks_human_reintroduced_term(field):
    source = [utterance(0)]
    row = selected_row("[00:00:00] 第0句原文")
    row["shortTitle"] = "正常短标题"
    row["videoDescription"] = "正常描述"
    row["highlightContent"] = "使用正文开头作为高光"
    if field == "content":
        row[field] = "[00:00:00] 玄学原文"
    else:
        row[field] = "包含玄学"
    lexicon = build_snapshot(
        [("lex-1", "玄学", "Xuan学", "发布文案")], fetched_at="test")
    with pytest.raises(SubtitleReadbackError, match="玄学→Xuan学"):
        compile_approved_plan(
            "b1", [row], base_plan(end=0), source,
            publish_lexicon=lexicon)


def test_compile_rejects_new_timestamp_pending_and_empty_account():
    source = [utterance(i) for i in range(3)]
    with pytest.raises(SubtitleReadbackError, match="找不到对应句"):
        compile_approved_plan(
            "b1", [selected_row("[00:00:09] 新增时间")], base_plan(end=2), source)

    pending = selected_row("[00:00:00] 第0句原文")
    pending["status"] = "待选"
    with pytest.raises(SubtitleReadbackError, match="还有 1 条待选"):
        compile_approved_plan("b1", [pending], base_plan(end=2), source)

    chosen = selected_row("[00:00:00] 第0句原文")
    approved, report = compile_approved_plan(
        "b1", [chosen, pending], base_plan(end=2), source, allow_pending=True)
    assert len(approved) == 1
    assert report["summary"]["pendingExcluded"] == 1

    ai_rejected = {"index": 99, "status": "AI弃选", "content": "未通过正文"}
    approved, _ = compile_approved_plan(
        "b1", [chosen, ai_rejected], base_plan(end=2), source)
    assert len(approved) == 1

    no_account = selected_row("[00:00:00] 第0句原文")
    no_account["account"] = []
    with pytest.raises(SubtitleReadbackError, match="适用账号"):
        compile_approved_plan("b1", [no_account], base_plan(end=2), source)


def test_sample_gate_uses_one_compound_clip_or_up_to_three_separate_clips():
    plan = [{"index": i, "approvedSubtitles": [{"text": "x"}]} for i in (1, 2, 3)]
    report = {"items": [
        {"index": 1, "textCorrectionCount": 1, "partialDeletionCount": 0,
         "deletedCount": 0},
        {"index": 2, "textCorrectionCount": 0, "partialDeletionCount": 1,
         "deletedCount": 0},
        {"index": 3, "textCorrectionCount": 0, "partialDeletionCount": 0,
         "deletedCount": 1},
    ]}
    assert [item["index"] for item in select_sample_plan(plan, report)] == [1, 2, 3]

    compound = {"items": [{
        "index": 1, "textCorrectionCount": 1,
        "partialDeletionCount": 1, "deletedCount": 1,
    }]}
    assert [item["index"] for item in select_sample_plan(plan, compound)] == [1]

    with pytest.raises(RenderGateError, match="整行删句"):
        select_sample_plan(plan[:2], {"items": report["items"][:2]})


def test_inline_prefix_deletion_becomes_timed_media_removal():
    original = "嗯，按现在的这个基本上的这个水准，然后一个亿营收其实是2022年我们做到一个亿营收的。"
    kept = "嗯，按现在的这个基本上的这个水准"
    source = [utterance(0, start_ms=220000, text=original, duration_ms=7000)]
    approved, report = compile_approved_plan(
        "b1", [selected_row(f"[00:03:40] {kept}")], base_plan(end=0), source)

    item = approved[0]
    removal = item["cleanup"]["removeSourceRangesMs"][0]
    assert removal["endMs"] == source[0]["end_time"]
    assert removal["startMs"] > source[0]["start_time"]
    assert report["items"][0]["partialDeletionCount"] == 1
    assert report["items"][0]["textCorrectionCount"] == 0
    spans = item["approvedSubtitles"][0]["sourceSpans"]
    assert spans == [{"startMs": source[0]["start_time"], "endMs": removal["startMs"]}]


def test_approved_short_display_alias_preserves_audio_and_real_human_deletions():
    from pipeline.correction_lexicon import build_snapshot
    from pipeline.subtitle_reader import analyze_inline_edit

    original = "那一伊伊老师已经说过。"
    source = utterance(0, text=original, duration_ms=4000)
    lexicon = build_snapshot([("approved", "一伊伊老师", "伊伊老师")])
    corrected = "那伊伊老师已经说过。"

    assert analyze_inline_edit(source, corrected, clip_index=24, utterance_index=0)["removals"]
    verified = analyze_inline_edit(source, corrected, clip_index=24, utterance_index=0,
                                   display_lexicon=lexicon)
    assert verified == {"removals": [], "hasTextCorrection": True}
    edited = analyze_inline_edit(source, "那伊伊老师说过。", clip_index=24, utterance_index=0,
                                 display_lexicon=lexicon)
    assert [removed["sourceText"] for removed in edited["removals"]] == ["已经"]


def test_display_title_strips_management_sequence_prefixes():
    source = [utterance(0)]
    row = selected_row("[00:00:00] 第0句原文")
    row["title"] = "第一条｜飞书人工标题"
    approved, _ = compile_approved_plan("b1", [row], base_plan(end=0), source)

    assert approved[0]["feishuTitle"] == "第一条｜飞书人工标题"
    assert approved[0]["title"] == "飞书人工标题"


@pytest.mark.parametrize("title", ["", "  不需要渲染标题  "])
def test_compile_allows_feishu_title_to_disable_rendering(title):
    source = [utterance(0)]
    row = selected_row("[00:00:00] 第0句原文")
    row["title"] = title

    approved, report = compile_approved_plan("b1", [row], base_plan(end=0), source)

    assert approved[0]["title"] == ""
    assert approved[0]["titleLines"] == []
    assert report["items"][0]["feishuTitle"] == title.strip()


def test_feishu_pull_overwrites_title_and_allows_human_to_clear_content(tmp_path, monkeypatch):
    rows_path = tmp_path / "feishu-rows.json"
    rows_path.write_text(json.dumps({"batchId": "b1", "rows": [{
        "index": 1,
        "recordId": "rec-1",
        "title": "本地旧标题",
        "shortTitle": "本地短标题",
        "videoDescription": "本地旧描述",
        "content": "本地旧字幕",
        "highlightContent": "运用视频本身前5秒",
        "account": ["商学院商业号"],
        "status": "待选",
    }]}, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(feishu_module, "job_dir", lambda _batch: tmp_path)
    monkeypatch.setattr(feishu_module, "FEISHU_BASE_TOKEN", "base")
    monkeypatch.setattr(feishu_module, "FEISHU_TABLE_ID", "table")
    monkeypatch.setattr(feishu_module, "_api", lambda *_args, **_kwargs: {
        "items": [{
            "record_id": "rec-1",
            "fields": {
                "批次": "b1", "序号": 1, "标题": "飞书新标题",
                "视频号短标题": "飞书短标题", "视频号视频描述": "飞书新描述", "内容": "",
                "高光片段": "[00:00:06] 飞书新高光",
                "适用账号": ["研究院星座号"], "状态": "选中",
            },
        }],
        "page_token": "",
    })

    rows = feishu_module._pull_feishu("b1")
    assert rows[0]["title"] == "飞书新标题"
    assert rows[0]["shortTitle"] == "飞书短标题"
    assert rows[0]["videoDescription"] == "飞书新描述"
    assert rows[0]["content"] == ""
    assert rows[0]["highlightContent"] == "[00:00:06] 飞书新高光"
    assert rows[0]["account"] == ["研究院星座号"]
    assert rows[0]["status"] == "选中"


def test_feishu_pull_rejects_missing_or_extra_remote_rows(tmp_path, monkeypatch):
    (tmp_path / "feishu-rows.json").write_text(json.dumps({
        "batchId": "b1",
        "rows": [{"index": 1, "recordId": "rec-1", "status": "待选"}],
    }), encoding="utf-8")
    monkeypatch.setattr(feishu_module, "job_dir", lambda _batch: tmp_path)
    monkeypatch.setattr(feishu_module, "FEISHU_BASE_TOKEN", "base")
    monkeypatch.setattr(feishu_module, "FEISHU_TABLE_ID", "table")
    monkeypatch.setattr(feishu_module, "_api", lambda *_args, **_kwargs: {
        "items": [], "page_token": "",
    })

    with pytest.raises(feishu_module.FeishuError, match="无法一一对应"):
        feishu_module._pull_feishu("b1")
