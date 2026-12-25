import json

import pytest

import pipeline.correct_agent as correct_agent_module

from pipeline.correct_agent import (
    ProposalError,
    _approved_pending_replacements,
    _task_items,
    apply_proposals,
    apply_lexicon_round,
    apply_text,
    approved_lexicon_violations,
    build_unknown_term_contexts,
    ensure_terms_preserved,
    prepare_task,
    lexicon_round_violations,
    protected_lexicon_terms,
    replace_lexicon_terms,
    source_fingerprint,
    validate_proposal,
    validate_unknown_terms,
)
from pipeline.correction_lexicon import SCOPED_APPROVALS, build_snapshot


def test_series_lexicon_rules_apply_only_in_approved_contexts():
    terms = ("疗愈的预", "策略的测", "侍女座", "恢复顺性")
    snapshot = build_snapshot([(term, term, "", SCOPED_APPROVALS[term][1]) for term in terms])
    rows = [utterance(text) for text in (
        "赶快搜索预ce小程序。疗愈的预",
        "策略的测，愈策陪你疗愈。",
        "海王星在日常工作领域恢复顺性。",
        "12月是侍女座重新建立规则的关键月份。",
        "这段介绍疗愈的预约和策略的测试。",
        "舞台上的侍女座次和恢复顺性的台词。",
    )]
    apply_lexicon_round(rows, snapshot, use_scoped=True)
    assert [row["text"] for row in rows] == [
        "赶快搜索预ce小程序。疗愈的愈",
        "策略的策，愈策陪你疗愈。",
        "海王星在日常工作领域恢复顺行。",
        "12月是室女座重新建立规则的关键月份。",
        "这段介绍疗愈的预约和策略的测试。",
        "舞台上的侍女座次和恢复顺性的台词。",
    ]


def utterance(text="胖若来值得学习"):
    chars = list(text)
    return {
        "start_time": 1000,
        "end_time": 5000,
        "text": text,
        "words": [
            {"text": char, "start_time": 1000 + i * 400, "end_time": 1400 + i * 400}
            for i, char in enumerate(chars)
        ],
    }


def proposal(before, after):
    return {
        "utteranceIndex": 0,
        "originalText": before,
        "correctedText": after,
        "category": "专有名词",
        "reason": "上下文指向胖东来",
        "confidence": "high",
    }


def test_source_fingerprint_changes_with_text():
    rows = [utterance()]
    before = source_fingerprint(rows)
    rows[0]["text"] = "胖东来值得学习"
    assert source_fingerprint(rows) != before


def test_validate_and_apply_preserves_word_timestamps():
    rows = [utterance()]
    checked = validate_proposal(
        proposal("胖若来值得学习", "胖东来值得学习"), rows,
        batch_id="b1", fingerprint="abc")
    old_times = [(word["start_time"], word["end_time"]) for word in rows[0]["words"]]
    assert checked["similarity"] > 0.8
    assert apply_text(rows[0], checked["correctedText"]) == "preserved"
    assert rows[0]["text"] == "胖东来值得学习"
    assert [(word["start_time"], word["end_time"]) for word in rows[0]["words"]] == old_times


def test_correction_rejects_deleting_spoken_repetition():
    before = "参加。参加聚会或者是娱乐活动的时候，"
    after = "参加聚会或者是娱乐活动的时候，"
    rows = [utterance(before)]

    with pytest.raises(ProposalError, match="禁止删除有声文字"):
        validate_proposal(
            proposal(before, after), rows,
            batch_id="b1", fingerprint="abc")


def test_correction_allows_punctuation_only_repair_without_dropping_speech():
    before = "参加。参加聚会或者是娱乐活动的时候，"
    after = "参加，参加聚会或者是娱乐活动的时候，"
    rows = [utterance(before)]

    checked = validate_proposal(
        proposal(before, after), rows,
        batch_id="b1", fingerprint="abc")

    assert checked["correctedText"] == after


def test_correction_allows_equal_length_idiom_repair():
    before = "化简为繁。月末继续讲。"
    after = "化繁为简，月末继续讲。"
    rows = [utterance(before)]

    checked = validate_proposal(
        proposal(before, after), rows,
        batch_id="b1", fingerprint="abc")

    assert checked["correctedText"] == after


def test_correction_rejects_shorter_replacement_for_human_review():
    before = "10。有可能迅速升温。"
    after = "这，有可能迅速升温。"
    rows = [utterance(before)]

    with pytest.raises(ProposalError, match="禁止删除有声文字"):
        validate_proposal(
            proposal(before, after), rows,
            batch_id="b1", fingerprint="abc")


def test_length_change_preserves_last_spoken_word_before_trailing_silence():
    row = utterance("这是新盘")
    assert apply_text(row, "这是完整星盘") == "rebuilt"
    assert row["words"][0]["start_time"] == row["start_time"]
    assert row["words"][-1] == row["originalAsrWords"][-1]
    assert row["words"][-1]["end_time"] == 2600 < row["end_time"]


def test_stale_original_is_rejected():
    rows = [utterance()]
    with pytest.raises(ProposalError, match="originalText"):
        validate_proposal(
            proposal("胖东来值得学习", "胖若来值得学习"), rows,
            batch_id="b1", fingerprint="abc")


def test_short_equal_length_proper_noun_can_be_corrected():
    rows = [utterance("随平")]
    checked = validate_proposal(
        proposal("随平", "水瓶"), rows,
        batch_id="b1", fingerprint="abc")
    assert checked["similarity"] == 0.0
    assert apply_text(rows[0], checked["correctedText"]) == "preserved"
    assert rows[0]["text"] == "水瓶"


def test_approved_traditional_brand_can_be_applied():
    rows = [utterance("这是心矿品牌")]
    checked = validate_proposal(
        proposal("这是心矿品牌", "这是心礦品牌"), rows,
        batch_id="b1", fingerprint="abc")
    assert apply_text(rows[0], checked["correctedText"]) == "preserved"
    assert rows[0]["text"] == "这是心礦品牌"


def test_reconcile_only_uses_terms_pending_in_batch_snapshot():
    current = build_snapshot([
        ("r1", "心矿", "心礦", "品牌上下文"),
        ("r2", "小额通", "小鹅通", "课程上下文"),
    ])
    replacements = _approved_pending_replacements(
        {"pendingTerms": []}, current, added_terms=["心矿"])
    assert replacements == {"心矿": "心礦"}


def test_task_marks_approved_and_pending_lexicon_matches():
    rows = [utterance("小额通和青天间")]
    snapshot = build_snapshot([
        ("r1", "小额通", "小鹅通"),
        ("r2", "青天间", ""),
    ])

    item = _task_items(rows, context=2, lexicon=snapshot)[0]

    assert item["lexiconMatches"] == [
        {
            "recognizedTerm": "小额通",
            "status": "protected_for_round_2",
        },
        {
            "recognizedTerm": "青天间",
            "status": "pending_keep_original",
        },
    ]


def test_round_one_protects_approved_and_pending_sources_but_not_targets():
    snapshot = build_snapshot([
        ("r1", "小额通", "小鹅通"),
        ("r2", "青天间", ""),
    ])

    assert protected_lexicon_terms(snapshot) == {"小额通", "青天间"}
    assert protected_lexicon_terms(snapshot, include_targets=True) == {
        "小额通", "小鹅通", "青天间",
    }


def test_lexicon_round_is_longest_first_and_non_cascading():
    corrected, matches = replace_lexicon_terms(
        "一定会占星，一定。",
        {
            "一定": "一ding",
            "一定会": "【绝对词】",
            "占星": "占xing",
            "xing": "不应级联",
        },
    )

    assert corrected == "【绝对词】占xing，一ding。"
    assert [item["recognizedTerm"] for item in matches] == [
        "一定会", "占星", "一定",
    ]


def test_identity_mapping_shields_verified_phrase_from_shorter_mapping():
    corrected, matches = replace_lexicon_terms(
        "菲一老师和飞一老师，不是一老师。",
        {
            "一老师": "伊伊老师",
            "飞一老师": "菲一老师",
            "菲一老师": "菲一老师",
        },
    )

    assert corrected == "菲一老师和菲一老师，不是伊伊老师。"
    assert [item["recognizedTerm"] for item in matches] == [
        "飞一老师", "一老师",
    ]


def test_lexicon_round_applies_exact_targets_and_verifies_output():
    snapshot = build_snapshot([
        ("r1", "占星", "占xing"),
        ("r2", "塔罗", "塔塔"),
    ])
    semantic = [utterance("学习占星和塔罗")]
    final = json.loads(json.dumps(semantic, ensure_ascii=False))

    audit = apply_lexicon_round(final, snapshot)

    assert final[0]["text"] == "学习占xing和塔塔"
    assert audit[0]["replacementCount"] == 2
    assert lexicon_round_violations(semantic, final, snapshot) == []
    final[0]["text"] = "学习星象和塔塔"
    assert lexicon_round_violations(semantic, final, snapshot)[0][
        "expectedText"] == "学习占xing和塔塔"


def test_lexicon_verification_allows_target_containing_source_term():
    snapshot = build_snapshot([("r1", "占星", "占星术")])
    semantic = [utterance("学习占星")]
    final = json.loads(json.dumps(semantic, ensure_ascii=False))

    apply_lexicon_round(final, snapshot)

    assert final[0]["text"] == "学习占星术"
    assert lexicon_round_violations(semantic, final, snapshot) == []


def test_approved_lexicon_terms_cannot_survive_preview():
    snapshot = build_snapshot([
        ("r1", "大白杨们", "大白羊们", "白羊座段落开头"),
    ])

    violations = approved_lexicon_violations(
        [utterance("大白杨们，9月份运势来了")], snapshot)
    assert violations == [{
        "utteranceIndex": 0,
        "recognizedTerm": "大白杨们",
        "correctedTerm": "大白羊们",
    }]
    assert approved_lexicon_violations(
        [utterance("大白羊们，9月份运势来了")], snapshot) == []


def test_unknown_term_must_exist_in_transcript_and_stays_new():
    rows = [utterance("这个词是胖若来")]
    snapshot = build_snapshot([("r1", "青天间", "")])

    checked = validate_unknown_terms(["胖若来", "胖若来"], rows, snapshot)
    assert checked == {"new": ["胖若来"], "existing": []}

    with pytest.raises(ProposalError, match="不在当前转录"):
        validate_unknown_terms(["不存在"], rows, snapshot)


def test_unknown_term_context_contains_previous_current_and_next_sentence():
    rows = [
        utterance("前一句介绍预约"),
        utterance("他们已经开始预约我小金情了"),
        utterance("下一句继续讲复购"),
    ]

    contexts = build_unknown_term_contexts(["小金情"], rows)

    assert "前文：前一句介绍预约" in contexts["小金情"]
    assert "原句：他们已经开始预约我小金情了" in contexts["小金情"]
    assert "后文：下一句继续讲复购" in contexts["小金情"]


def test_pending_term_cannot_be_changed_inside_another_proposal():
    item = {
        "utteranceIndex": 3,
        "originalText": "这里是青天间和小额通",
        "correctedText": "这里是钦天监和小鹅通",
    }
    with pytest.raises(ProposalError, match="必须保持原文"):
        ensure_terms_preserved(item, {"青天间"}, label="待人工填写的识别词")


def test_prepare_reads_lexicon_and_writes_snapshot(tmp_path, monkeypatch):
    directory = tmp_path / "b1"
    directory.mkdir()
    source = {"result": {"utterances": [utterance("小额通和青天间")]}}
    (directory / "semantic-source.json").write_text(
        json.dumps(source, ensure_ascii=False), encoding="utf-8")
    snapshot = build_snapshot([
        ("r1", "小额通", "小鹅通"),
        ("r2", "青天间", ""),
    ])

    class FakeClient:
        def fetch(self):
            return snapshot

    monkeypatch.setattr(correct_agent_module, "require_stage", lambda *_: None)
    monkeypatch.setattr(
        correct_agent_module, "read_manifest",
        lambda *_: {"stage": "transcribed", "sourcePath": "test.mp4"})
    monkeypatch.setattr(correct_agent_module, "job_dir", lambda *_: directory)
    monkeypatch.setattr(correct_agent_module, "update_manifest", lambda *_, **__: None)

    task = prepare_task("b1", lexicon_client=FakeClient())
    proposals = json.loads(
        (directory / "correction-proposals.json").read_text(encoding="utf-8"))
    lexicon_file = json.loads(
        (directory / "correction-lexicon.json").read_text(encoding="utf-8"))

    assert task["lexiconFingerprint"] == snapshot.fingerprint
    assert task["pass"] == "semantic_correction_round_1"
    assert "lexicon" not in task
    assert task["protectedLexicon"]["recognizedTerms"] == ["小额通"]
    assert task["lexiconRulesFingerprint"] == snapshot.rules_fingerprint
    assert task["protectedLexicon"]["replacementTargetsExposedToRoundOne"] is False
    assert proposals["lexiconFingerprint"] == snapshot.fingerprint
    assert proposals["lexiconRulesFingerprint"] == snapshot.rules_fingerprint
    assert proposals["pass"] == "semantic_correction_round_1"
    assert proposals["unknownTerms"] == []
    assert lexicon_file["source"] == "feishu_base_unique_source"
    assert lexicon_file["snapshotOnly"] is True


def test_apply_runs_semantic_round_then_exact_lexicon_round(tmp_path, monkeypatch):
    directory = tmp_path / "b1"
    directory.mkdir()
    rows = [
        utterance("胖若来喜欢占星"),
        utterance("升水平讲完就讲天蝎。"),
        utterance("星座课能提升水平。"),
        utterance("什么 APP 预测。啊，"),
        utterance("哈哈，有 IOS。"),
        utterance("这个 App 预测未来。"),
        utterance("这是预测 App 销量的方法。"),
        utterance("这次小礼盒会和阔香石一起寄出。"),
    ]
    source = {"result": {"utterances": rows}}
    (directory / "semantic-source.json").write_text(
        json.dumps(source, ensure_ascii=False), encoding="utf-8")
    (directory / "transcript.json").write_text("[]", encoding="utf-8")
    snapshot = build_snapshot([
        ("r1", "占星", "占xing", "领域词"),
        ("r2", "预测", "预ce", ""),
        *[(term, term, "", note) for term, (_, note) in SCOPED_APPROVALS.items()],
    ])

    class FakeClient:
        current = snapshot

        def fetch(self):
            return self.current

        def add_unknown_terms(self, terms, *, contexts, **_):
            assert terms == ["阔香石"]
            self.current = build_snapshot([
                (row.record_id, row.recognized, row.corrected, row.context)
                for row in self.current.entries
            ] + [("new", "阔香石", "", contexts["阔香石"])])

    prior_batch = tmp_path / "b0"
    prior_batch.mkdir()
    (prior_batch / "correction-audit-report.json").write_text(json.dumps({
        "lexiconCandidates": [{
            "term": "阔香石", "suggestion": "扩香石", "eligible": True,
            "source": "prior-video", "occurrenceFingerprint": "earlier-utterance",
        }],
    }, ensure_ascii=False), encoding="utf-8")

    monkeypatch.setattr(correct_agent_module, "require_stage", lambda *_: None)
    monkeypatch.setattr(
        correct_agent_module, "read_manifest",
        lambda *_: {"stage": "transcribed", "sourcePath": "test.mp4",
                    "orchestration": {"sourceFingerprint": {"sha256": "current-video"}}})
    monkeypatch.setattr(correct_agent_module, "job_dir", lambda *_: directory)
    monkeypatch.setattr(correct_agent_module, "update_manifest", lambda *_, **__: None)
    monkeypatch.setattr(
        correct_agent_module, "analyze_asr_surface",
        lambda *_: {
            "passed": True,
            "readyForTopicSelection": True,
            "suspiciousInternalStops": [],
            "hardErrorCount": 0,
        })

    client = FakeClient()
    prepare_task("b1", lexicon_client=client)
    proposal_path = directory / "correction-proposals.json"
    payload = json.loads(proposal_path.read_text(encoding="utf-8"))
    payload["proposals"] = [proposal("胖若来喜欢占星", "胖东来喜欢占星")]
    payload["unknownTerms"] = [
        {"term": "阔香石", "suggestion": "扩香石", "utteranceIndex": 7, "kind": "product"},
    ]
    proposal_path.write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    preview = apply_proposals(
        "b1", dry_run=True, lexicon_client=client)
    assert preview["semanticItems"][0]["correctedText"] == "胖东来喜欢占星"
    assert preview["lexiconItems"][0]["correctedText"] == "胖东来喜欢占xing"
    assert preview["lexiconReplacementCount"] == 5
    assert preview["unknownTerms"]["new"] == ["阔香石"]
    assert "阔香石" not in client.fetch().pending

    report = apply_proposals("b1", lexicon_client=client)
    semantic = json.loads(
        (directory / "semantic-source.semantic-corrected.json").read_text(
            encoding="utf-8"))
    final = json.loads(
        (directory / "semantic-source.json").read_text(encoding="utf-8"))
    assert semantic["result"]["utterances"][0]["text"] == "胖东来喜欢占星"
    assert final["result"]["utterances"][0]["text"] == "胖东来喜欢占xing"
    assert [row["text"] for row in final["result"]["utterances"][1:]] == [
        "上升水瓶讲完就讲天蝎。",
        "星座课能提升水平。",
        "什么 APP 愈策。啊，",
        "哈哈，有 IOS。",
        "这个 App 预ce未来。",
        "这是预ce App 销量的方法。",
        "这次小礼盒会和阔香石一起寄出。",
    ]
    assert report["lexicon"]["unknownTermsAdded"] == ["阔香石"]
    assert "待人工确认的建议：扩香石" in client.fetch().pending_contexts["阔香石"]
    assert report["roundOne"]["report"] == "correction-semantic-report.json"
    assert report["roundTwo"]["report"] == "correction-lexicon-apply-report.json"


def test_apply_rejects_round_one_edit_to_approved_lexicon_source(
        tmp_path, monkeypatch):
    directory = tmp_path / "b1"
    directory.mkdir()
    rows = [utterance("我学习占星")]
    (directory / "semantic-source.json").write_text(
        json.dumps({"result": {"utterances": rows}}, ensure_ascii=False),
        encoding="utf-8")
    snapshot = build_snapshot([("r1", "占星", "占xing")])

    class FakeClient:
        def fetch(self):
            return snapshot

    monkeypatch.setattr(correct_agent_module, "require_stage", lambda *_: None)
    monkeypatch.setattr(
        correct_agent_module, "read_manifest",
        lambda *_: {"stage": "transcribed", "sourcePath": "test.mp4"})
    monkeypatch.setattr(correct_agent_module, "job_dir", lambda *_: directory)
    monkeypatch.setattr(correct_agent_module, "update_manifest", lambda *_, **__: None)
    monkeypatch.setattr(
        correct_agent_module, "analyze_asr_surface",
        lambda *_: {
            "passed": True,
            "readyForTopicSelection": True,
            "suspiciousInternalStops": [],
            "hardErrorCount": 0,
        })

    prepare_task("b1", lexicon_client=FakeClient())
    proposal_path = directory / "correction-proposals.json"
    payload = json.loads(proposal_path.read_text(encoding="utf-8"))
    payload["proposals"] = [proposal("我学习占星", "我学习星象")]
    proposal_path.write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    with pytest.raises(SystemExit, match="第一轮词表保护词"):
        apply_proposals("b1", dry_run=True, lexicon_client=FakeClient())
