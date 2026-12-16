import json

import pytest
from title_method_helpers import method_plan

import pipeline.title_agent as title_module
import pipeline.topic_agent as topic_module
from pipeline.correction_lexicon import build_snapshot
from pipeline.core.job import STAGES
from pipeline.title_agent import (TitleProposalError, build_publish_tags,
                                  validate_title_payload)
from pipeline.topic_agent import (
    TopicProposalError,
    source_fingerprint,
    validate_topic_payload,
)


def utterances(count=8, step_ms=19000, duration_ms=4000):
    rows = []
    for i in range(count):
        text = f"第{i + 1}句讨论私域团队和成交方法"
        chars = list(text)
        rows.append({
            "start_time": i * step_ms,
            "end_time": i * step_ms + duration_ms,
            "text": text,
            "words": [
                {
                    "text": char,
                    "start_time": i * step_ms + int(duration_ms * j / len(chars)),
                    "end_time": i * step_ms + int(duration_ms * (j + 1) / len(chars)),
                }
                for j, char in enumerate(chars)
            ],
        })
    return rows


def topic(index=1, start=0, end=3):
    hook_start = min(start + 1, end)
    return {
        "topicIndex": index,
        "startUtteranceIndex": start,
        "endUtteranceIndex": end,
        "coreViewpoint": "私域团队需要明确分工才能提高成交",
        "account": ["商学院商业号"],
        "aiTags": ["私域经营", "团队管理"],
        "keywords": ["私域团队", "成交方法"],
        "openingReason": "从团队问题开始，脱离前文也能理解",
        "closingReason": "在解决方法和结论说完后结束",
        "completenessReason": "包含问题、原因、方法和最后结论",
        "selectionReason": "有具体方法且适合商业账号传播",
        "hook": {
            "startUtteranceIndex": hook_start,
            "endUtteranceIndex": hook_start,
            "reason": "中段直接提出团队问题",
        },
    }


def topic_payload(rows, source_rows, target_count=None):
    payload = {
        "version": 1,
        "batchId": "b1",
        "sourceFingerprint": source_fingerprint(source_rows),
        "proposals": rows,
    }
    if target_count is not None:
        payload["targetCount"] = target_count
    return payload


def test_stage_flow_places_topic_candidates_before_planned():
    assert STAGES.index("corrected") < STAGES.index("topic_candidates")
    assert STAGES.index("topic_candidates") < STAGES.index("planned")


def test_topic_agent_stops_before_selection_when_subtitle_surface_is_dirty():
    rows = utterances(count=1)
    rows[0]["text"] = f"，{rows[0]['text']}，，"

    with pytest.raises(SystemExit, match="选题已停止.*字幕表面质量未通过"):
        topic_module._surface_quality_or_exit(rows)


def test_topic_agent_accepts_semantic_clip_at_one_minute_without_title():
    rows = utterances()
    rows[3]["end_time"] = 60000
    checked = validate_topic_payload(
        topic_payload([topic()], rows, 1), rows,
        batch_id="b1", fingerprint=source_fingerprint(rows), target_count=1)

    assert checked[0]["durationMs"] == 60000
    assert checked[0]["coreViewpoint"].startswith("私域团队")
    assert checked[0]["account"] == ["商学院商业号"]
    assert checked[0]["aiTags"] == ["私域经营", "团队管理"]
    assert "title" not in checked[0]


@pytest.mark.parametrize("accounts", [[], ["研究院星座号", "商学院商业号"]])
def test_topic_agent_requires_exactly_one_account(accounts):
    rows = utterances()
    proposal = topic()
    proposal["account"] = accounts
    with pytest.raises(TopicProposalError, match="必须且只能包含一个"):
        validate_topic_payload(
            topic_payload([proposal], rows, 1), rows,
            batch_id="b1", fingerprint=source_fingerprint(rows), target_count=1)


@pytest.mark.parametrize("tags", [
    ["只有一个"],
    ["重复主题", "重复主题"],
    ["疗愈商业", "团队管理"],
    ["冥王星一宫", "创伤"],
    ["佛学智慧", "境界"],
])
def test_topic_agent_requires_two_unique_nonfixed_ai_tags(tags):
    rows = utterances()
    proposal = topic()
    proposal["aiTags"] = tags
    with pytest.raises(TopicProposalError, match="aiTags|AI主题Tag"):
        validate_topic_payload(
            topic_payload([proposal], rows, 1), rows,
            batch_id="b1", fingerprint=source_fingerprint(rows), target_count=1)


def test_topic_agent_rejects_filler_only_opening():
    rows = utterances()
    rows[0]["text"] = "嗯"
    with pytest.raises(TopicProposalError, match="开头只有语气词"):
        validate_topic_payload(
            topic_payload([topic()], rows, 1), rows,
            batch_id="b1", fingerprint=source_fingerprint(rows), target_count=1)


def test_topic_agent_rejects_exact_repeat_at_opening():
    rows = utterances()
    rows[1]["text"] = rows[0]["text"]
    with pytest.raises(TopicProposalError, match="开头连续两句完全重复"):
        validate_topic_payload(
            topic_payload([topic()], rows, 1), rows,
            batch_id="b1", fingerprint=source_fingerprint(rows), target_count=1)


def test_topic_agent_accepts_protected_brand_spelling():
    rows = utterances()
    rows[0]["text"] += "心礦"
    proposal = topic()
    proposal["coreViewpoint"] = "心礦品牌内容需要保持官方写法"
    proposal["keywords"] = ["心礦", "成交方法"]

    checked = validate_topic_payload(
        topic_payload([proposal], rows, 1), rows,
        batch_id="b1", fingerprint=source_fingerprint(rows), target_count=1)

    assert checked[0]["keywords"][0] == "心礦"


def test_topic_agent_rejects_short_clip_and_title_leakage():
    rows = utterances()
    rows[3]["end_time"] = 59999
    with pytest.raises(TopicProposalError, match=r"59\.999s.*60~360"):
        validate_topic_payload(
            topic_payload([topic()], rows, 1), rows,
            batch_id="b1", fingerprint=source_fingerprint(rows), target_count=1)


def test_topic_agent_enforces_six_minute_limit_at_millisecond_precision():
    rows = utterances(count=24, step_ms=15000)
    proposal = topic(end=23)
    rows[-1]["end_time"] = 360000
    checked = validate_topic_payload(
        topic_payload([proposal], rows), rows,
        batch_id="b1", fingerprint=source_fingerprint(rows))
    assert checked[0]["durationMs"] == 360000

    rows[-1]["end_time"] += 1
    with pytest.raises(TopicProposalError, match=r"360\.001s.*60~360"):
        validate_topic_payload(
            topic_payload([proposal], rows), rows,
            batch_id="b1", fingerprint=source_fingerprint(rows))


def test_topic_agent_rejects_hook_in_first_five_seconds_over_three_sentences_or_five_seconds():
    rows = utterances()
    early = topic()
    early["hook"]["startUtteranceIndex"] = 0
    early["hook"]["endUtteranceIndex"] = 0
    with pytest.raises(TopicProposalError, match="前5秒"):
        validate_topic_payload(
            topic_payload([early], rows, 1), rows,
            batch_id="b1", fingerprint=source_fingerprint(rows), target_count=1)

    too_long = topic(end=4)
    too_long["hook"]["startUtteranceIndex"] = 1
    too_long["hook"]["endUtteranceIndex"] = 4
    with pytest.raises(TopicProposalError, match="1~3"):
        validate_topic_payload(
            topic_payload([too_long], rows, 1), rows,
            batch_id="b1", fingerprint=source_fingerprint(rows), target_count=1)

    over_five_seconds = topic()
    over_five_seconds["hook"]["startUtteranceIndex"] = 1
    over_five_seconds["hook"]["endUtteranceIndex"] = 2
    with pytest.raises(TopicProposalError, match="不能超过5秒"):
        validate_topic_payload(
            topic_payload([over_five_seconds], rows, 1), rows,
            batch_id="b1", fingerprint=source_fingerprint(rows), target_count=1)

    leaking = topic()
    leaking["title"] = "不该在这里生成标题"
    rows = utterances()
    with pytest.raises(TopicProposalError, match="禁止生成标题"):
        validate_topic_payload(
            topic_payload([leaking], rows, 1), rows,
            batch_id="b1", fingerprint=source_fingerprint(rows), target_count=1)


def test_topic_agent_rejects_heavily_overlapping_candidates():
    rows = utterances(count=10)
    first = topic(index=1, start=0, end=4)
    second = topic(index=2, start=1, end=5)
    with pytest.raises(TopicProposalError, match="重叠"):
        validate_topic_payload(
            topic_payload([first, second], rows, 2), rows,
            batch_id="b1", fingerprint=source_fingerprint(rows), target_count=2)


@pytest.mark.parametrize(("legacy_count", "actual_count"), [(None, 1), (30, 2), (1, 4)])
def test_topic_count_follows_material_instead_of_legacy_quota(legacy_count, actual_count):
    rows = utterances(count=20)
    proposals = [topic(index=i + 1, start=4 * i, end=4 * i + 3)
                 for i in range(actual_count)]
    checked = validate_topic_payload(
        topic_payload(proposals, rows, legacy_count), rows,
        batch_id="b1", fingerprint=source_fingerprint(rows), target_count=legacy_count)
    assert len(checked) == actual_count


@pytest.mark.parametrize(("first_range", "second_range"), [
    ((0, 9), (3, 6)),  # 整体包含独立分点；对较短片段的覆盖率为100%。
    ((3, 6), (0, 9)),  # 提交顺序不限制整体与分点的共存。
    ((0, 5), (1, 6)),  # 不同的相邻分点组合也可合理重叠。
])
def test_distinct_overlapping_scopes_are_kept_with_difference_evidence(first_range, second_range):
    rows = utterances(count=10)
    first = topic(index=1, start=first_range[0], end=first_range[1])
    second = topic(index=2, start=second_range[0], end=second_range[1])
    second["coreViewpoint"] = "团队分工如何落实到成交的具体步骤"
    second["overlapReason"] = "与D1的论述范围不同，本条解释分工落实的步骤，提供独立的操作价值"
    checked = validate_topic_payload(
        topic_payload([first, second], rows), rows,
        batch_id="b1", fingerprint=source_fingerprint(rows))
    assert len(checked) == 2
    assert checked[1]["overlapReason"] == second["overlapReason"]


def test_overlapping_scopes_require_difference_evidence():
    rows = utterances(count=10)
    first = topic(index=1, start=0, end=9)
    second = topic(index=2, start=3, end=6)
    second["coreViewpoint"] = "团队分工如何落实到成交的具体步骤"
    with pytest.raises(TopicProposalError, match="overlapReason"):
        validate_topic_payload(
            topic_payload([first, second], rows), rows,
            batch_id="b1", fingerprint=source_fingerprint(rows))


def test_overlap_reason_cannot_bypass_duplicate_range_or_same_viewpoint():
    rows = utterances(count=10)
    first = topic(index=1, start=0, end=5)
    second = topic(index=2, start=0, end=5)
    second["coreViewpoint"] = "团队分工如何落实到成交的具体步骤"
    second["overlapReason"] = "声称有差异也不能让完全相同的范围重复进入候选"
    with pytest.raises(TopicProposalError, match="范围完全重复"):
        validate_topic_payload(
            topic_payload([first, second], rows), rows,
            batch_id="b1", fingerprint=source_fingerprint(rows))

    second["startUtteranceIndex"] = 1
    second["hook"] = None
    second["coreViewpoint"] = first["coreViewpoint"] + "！"
    with pytest.raises(TopicProposalError, match="核心观点相同"):
        validate_topic_payload(
            topic_payload([first, second], rows), rows,
            batch_id="b1", fingerprint=source_fingerprint(rows))


def candidate():
    rows = utterances()
    return validate_topic_payload(
        topic_payload([topic()], rows, 1), rows,
        batch_id="b1", fingerprint=source_fingerprint(rows), target_count=1)[0]


def test_account_specific_publish_tags_are_ordered_and_exact():
    business = candidate()
    assert build_publish_tags(business) == [
        "#陈安逸", "#星图深处", "#疗愈商业", "#私域经营", "#团队管理"]

    astrology = {**business, "account": ["研究院星座号"],
                 "aiTags": ["情绪疗愈", "关系成长"]}
    assert build_publish_tags(astrology) == [
        "#陈安逸", "#星图深处", "#十二星座", "#情绪疗愈", "#关系成长"]


def test_title_agent_accepts_exactly_one_formula_title_with_evidence():
    rows = utterances()
    payload = {
        "batchId": "b1",
        "sourceFingerprint": "source-fp",
        "formulaLibraryFingerprint": "formula-fp",
        "proposals": [{
            "topicIndex": 1,
            "title": "私域成交的真正关键",
            "shortTitle": "私域成交关键",
            "formulaId": 7,
            "evidence": "私域团队和成交方法",
            "reason": "内容揭示团队分工背后的成交原因，匹配好奇缺口公式",
        }],
    }

    checked = validate_title_payload(
        payload, [candidate()], rows, batch_id="b1",
        source_fp="source-fp", formula_fp="formula-fp")

    assert checked == [{
        "topicIndex": 1,
        "title": "私域成交的真正关键",
        "shortTitle": "私域成交关键",
        "formulaId": 7,
        "formulaType": "好奇缺口",
        "evidence": "私域团队和成交方法",
        "reason": "内容揭示团队分工背后的成交原因，匹配好奇缺口公式",
    }]


def test_title_agent_rejects_multiple_title_candidates():
    rows = utterances()
    payload = {
        "batchId": "b1",
        "sourceFingerprint": "source-fp",
        "formulaLibraryFingerprint": "formula-fp",
        "proposals": [{
            "topicIndex": 1,
            "title": "私域成交的真正关键",
            "shortTitle": "私域成交关键",
            "formulaId": 7,
            "evidence": "私域团队和成交方法",
            "reason": "根据原文内容匹配好奇缺口公式",
            "alternativeTitles": ["另一个标题"],
        }],
    }

    with pytest.raises(TitleProposalError, match="禁止输出多个"):
        validate_title_payload(
            payload, [candidate()], rows, batch_id="b1",
            source_fp="source-fp", formula_fp="formula-fp")


def test_title_agent_accepts_protected_brand_spelling():
    rows = utterances()
    rows[0]["text"] += "心礦"
    payload = {
        "batchId": "b1",
        "sourceFingerprint": "source-fp",
        "formulaLibraryFingerprint": "formula-fp",
        "proposals": [{
            "topicIndex": 1,
            "title": "心礦为什么坚持陪伴式教学",
            "shortTitle": "心礦陪伴教学",
            "formulaId": 7,
            "evidence": "心礦",
            "reason": "品牌写法准确，标题与原文观点一致",
        }],
    }

    checked = validate_title_payload(
        payload, [candidate()], rows, batch_id="b1",
        source_fp="source-fp", formula_fp="formula-fp")

    assert checked[0]["title"].startswith("心礦")


@pytest.mark.parametrize(("field", "value", "message"), [
    ("title", "私域成交关键😀", "标题不能包含Emoji"),
    ("shortTitle", "私域成交😀", "短标题不能包含Emoji"),
    ("shortTitle", "私域成交真正关键点", "不超过8字"),
])
def test_title_agent_rejects_emoji_and_overlong_short_title(field, value, message):
    rows = utterances()
    proposal = {
        "topicIndex": 1,
        "title": "私域成交的真正关键",
        "shortTitle": "私域成交关键",
        "formulaId": 7,
        "evidence": "私域团队和成交方法",
        "reason": "内容揭示团队分工背后的成交原因，匹配好奇缺口公式",
    }
    proposal[field] = value
    payload = {
        "batchId": "b1",
        "sourceFingerprint": "source-fp",
        "formulaLibraryFingerprint": "formula-fp",
        "proposals": [proposal],
    }
    with pytest.raises(TitleProposalError, match=message):
        validate_title_payload(
            payload, [candidate()], rows, batch_id="b1",
            source_fp="source-fp", formula_fp="formula-fp")


def test_title_agent_rewrites_publish_terms_before_length_validation():
    rows = utterances()
    lexicon = build_snapshot(
        [("lex-1", "玄学", "Xuan学", "发布文案")], fetched_at="test")
    payload = {
        "batchId": "b1",
        "sourceFingerprint": "source-fp",
        "formulaLibraryFingerprint": "formula-fp",
        "publishLexiconFingerprint": lexicon.fingerprint,
        "proposals": [{
            "topicIndex": 1,
            "title": "玄学成交的真正关键",
            "shortTitle": "玄学第一梯队",
            "formulaId": 7,
            "evidence": "私域团队和成交方法",
            "reason": "内容揭示团队分工背后的成交原因",
        }],
    }
    with pytest.raises(TitleProposalError, match="不超过8字"):
        validate_title_payload(
            payload, [candidate()], rows, batch_id="b1",
            source_fp="source-fp", formula_fp="formula-fp",
            publish_lexicon=lexicon)

    payload["proposals"][0]["shortTitle"] = "玄学方法"
    checked = validate_title_payload(
        payload, [candidate()], rows, batch_id="b1",
        source_fp="source-fp", formula_fp="formula-fp",
        publish_lexicon=lexicon)
    assert checked[0]["title"] == "Xuan学成交的真正关键"
    assert checked[0]["shortTitle"] == "Xuan学方法"


def test_review_title_optimizes_both_fields_in_one_existing_call():
    calls = []
    original = {**candidate(), "publishTitle": "讲者谈私域团队和成交方法", "shortTitle": "私域团队"}
    def call(task, instructions, material):
        calls.append(task)
        # The body-review summary remains background; the writing task must
        # explicitly address both audience appeal and faithful attribution.
        assert material["takeaway"].startswith("讲者认为")
        assert "陌生观众" in instructions and "不机械截取" in instructions
        assert "第三人称审核摘要" in instructions and "不确定性" in instructions
        assert "只提交最好的一组" in instructions and "不输出备选" in instructions
        assert material["reservedTitles"] == ["已经占用的标题"]
        return {"sessionId": "one-title-session", "result": {"proposals": [{
            "topicIndex": 1, "title": "私域成交靠什么？", "shortTitle": "私域成交关键",
            "formulaId": 7, "evidence": "私域团队和成交方法",
            "reason": "面向私域经营者，突出团队分工与成交的具体关系",
            "titlePlan": method_plan("私域团队和成交方法", "私域成交靠什么？")}]}}
    effective, sessions = title_module.prepare_review_title("b1", original, utterances(),
        "讲者认为团队分工影响成交", call, reserved_titles=["已经占用的标题"])
    assert calls == ["unique-title-0001"] and sessions == ["one-title-session"]
    assert effective["publishTitle"] == "私域成交靠什么？"
    assert effective["shortTitle"] == "私域成交关键"
    plan, = title_module._final_plan([effective], [effective["titleAudit"]])
    assert plan["videoDescription"].splitlines()[0] == effective["publishTitle"]
    assert plan["shortTitle"] == effective["shortTitle"]
    assert original["publishTitle"] == "讲者谈私域团队和成交方法"


def test_final_description_does_not_rewrite_already_final_title_again():
    snapshot = build_snapshot([
        ("1", "玄学", "Xuan学", ""), ("2", "Xuan学", "另一写法", ""),
    ], fetched_at="test")
    payload = {"batchId": "b1", "sourceFingerprint": "source", "formulaLibraryFingerprint": "formula",
        "publishLexiconFingerprint": snapshot.fingerprint, "proposals": [{
            "topicIndex": 1, "title": "玄学方法有什么用", "shortTitle": "玄学方法",
            "formulaId": 7, "evidence": "私域团队和成交方法", "reason": "从观众实际用途切入解释正文观点"}]}
    titles = validate_title_payload(payload, [candidate()], utterances(), batch_id="b1",
        source_fp="source", formula_fp="formula", publish_lexicon=snapshot)
    plan, = title_module._final_plan([candidate()], titles, publish_lexicon=snapshot)
    assert plan["title"] == "D1｜Xuan学方法有什么用"
    assert plan["videoDescription"].splitlines()[0] == titles[0]["title"]
    assert "另一写法" not in plan["videoDescription"]


@pytest.mark.parametrize("policy, hook_mode", [
    ({}, "optional"),
    ({"bodyFirstReview": False, "fiveDimensionReview": True}, "optional"),
    ({"bodyFirstReview": True, "fiveDimensionReview": True}, "deferred"),
    ({"bodyFirstReview": True, "fiveDimensionReview": True, "wholeSource": True}, "whole"),
])
def test_topic_task_instructions_follow_batch_contract(tmp_path, monkeypatch, policy, hook_mode):
    # Both the human-readable task and its JSON policy are consumed by producers.
    # A short whole-source video must not inherit ordinary slicing instructions.
    directory = tmp_path / "b1"
    directory.mkdir()
    (directory / "semantic-source.json").write_text(
        json.dumps({"result": {"utterances": utterances(count=2)}}, ensure_ascii=False),
        encoding="utf-8")
    state = {"batchId": "b1", "stage": "corrected", "isolatedTopics": policy}
    monkeypatch.setattr(topic_module, "job_dir", lambda *_: directory)
    monkeypatch.setattr(topic_module, "read_manifest", lambda *_: state)
    monkeypatch.setattr(topic_module, "update_manifest", lambda *_, **kwargs: None)

    task = topic_module.prepare_task("b1")
    saved = json.loads((directory / topic_module.TASK_JSON).read_text(encoding="utf-8"))
    instructions = (directory / topic_module.TASK_MD).read_text(encoding="utf-8")
    assert saved == task
    hook_policy = "".join(task["policy"]["hook"])
    if hook_mode == "whole":
        assert "minSeconds" not in task["policy"]["duration"]
        assert task["policy"]["candidateCount"] == "每条素材恰好一个选题"
        assert "不拆分、不删句、不改写" in instructions
        assert "不套普通切片" in "".join(task["policy"]["semanticCompleteness"])
        assert "正文时长硬门槛" not in instructions
        assert "60秒是下限" not in json.dumps(saved, ensure_ascii=False)
        assert "hook 必须为 null，不加高光" in hook_policy
    else:
        assert task["policy"]["duration"]["minSeconds"] == 60
        assert task["policy"]["duration"]["maxSeconds"] == 360
        assert "正文时长硬门槛：60~360 秒" in instructions
        if hook_mode == "deferred":
            assert "正文独立审核通过后" in hook_policy
            assert "hook 必须为 null" in instructions
            assert "高光可为空；如选择" not in instructions
        else:
            assert "可选" in hook_policy
            assert "高光可为空；如选择" in instructions


@pytest.mark.parametrize("legacy_target", [None, 30])
def test_two_agent_file_flow_only_builds_feishu_rows_after_title(tmp_path, monkeypatch, legacy_target):
    directory = tmp_path / "b1"
    directory.mkdir()
    source_rows = utterances()
    (directory / "semantic-source.json").write_text(
        json.dumps({"result": {"utterances": source_rows}}, ensure_ascii=False),
        encoding="utf-8")
    state = {
        "batchId": "b1",
        "sourcePath": "E:/video.mp4",
        "stage": "corrected",
        "artifacts": {},
        "orchestration": {"origin": {
            "materialType": "直播素材｜0910晚间",
        }},
    }

    def read_manifest(_):
        return state

    def update_manifest(_, artifacts=None, **kwargs):
        state.update({key: value for key, value in kwargs.items() if value is not None})
        state["artifacts"].update(artifacts or {})
        return state

    def advance_stage(_, stage, artifacts=None):
        state["stage"] = stage
        state["artifacts"].update(artifacts or {})
        return state

    for module in (topic_module, title_module):
        monkeypatch.setattr(module, "job_dir", lambda *_: directory)
        monkeypatch.setattr(module, "read_manifest", read_manifest)
        monkeypatch.setattr(module, "update_manifest", update_manifest)
        monkeypatch.setattr(module, "advance_stage", advance_stage)
    lexicon = build_snapshot(
        [("lex-1", "玄学", "Xuan学", "发布文案")], fetched_at="test")
    monkeypatch.setattr(title_module, "load_publish_lexicon", lambda: lexicon)
    monkeypatch.setattr(title_module, "record_job_policy_report",
                        lambda *_args, **_kwargs: {})

    task = topic_module.prepare_task("b1", target_count=legacy_target)
    assert "targetCount" not in task
    assert "targetCount" not in task["policy"]
    assert "targetCount" not in json.loads(
        (directory / topic_module.PROPOSALS_JSON).read_text(encoding="utf-8"))
    assert "整体" in "".join(task["policy"]["semanticCompleteness"])
    assert state["artifacts"]["topicCountPolicy"] == "semantic_completeness"
    proposal_path = directory / topic_module.PROPOSALS_JSON
    proposals = json.loads(proposal_path.read_text(encoding="utf-8"))
    proposals["noCandidatesReason"] = "本场只有依赖前文的零散回答，没有可独立理解的片段"
    proposal_path.write_text(
        json.dumps(proposals, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(SystemExit, match="未发现合格选题.*本场只有"):
        topic_module.apply_proposals("b1")
    assert state["stage"] == "corrected"
    assert not (directory / topic_module.CANDIDATES_JSON).exists()
    proposals["proposals"] = [topic()]
    proposal_path.write_text(
        json.dumps(proposals, ensure_ascii=False), encoding="utf-8")

    topic_module.apply_proposals("b1")

    assert state["stage"] == "topic_candidates"
    assert not (directory / "feishu-rows.json").exists()
    assert task["policy"]["agentScope"].startswith("只判断内容价值")

    title_task = title_module.prepare_task("b1")
    instructions = (directory / title_module.TASK_MD).read_text(encoding="utf-8")
    assert title_module.title_writing_instructions() in instructions
    assert title_task["policy"]["writing"] == list(title_module.TITLE_WRITING_RULES)
    title_path = directory / title_module.PROPOSALS_JSON
    title_payload = json.loads(title_path.read_text(encoding="utf-8"))
    title_payload["proposals"] = [{
        "topicIndex": 1,
        "title": "私域成交的真正关键",
        "shortTitle": "私域成交关键",
        "formulaId": 7,
        "evidence": "私域团队和成交方法",
        "reason": "内容揭示团队分工背后的成交原因，匹配好奇缺口公式",
        "titlePlan": method_plan("私域团队和成交方法", "私域成交的真正关键"),
    }]
    title_path.write_text(
        json.dumps(title_payload, ensure_ascii=False), encoding="utf-8")

    title_module.apply_proposals("b1")

    plan = json.loads((directory / "semantic-plan.json").read_text(encoding="utf-8"))
    rows = json.loads((directory / "feishu-rows.json").read_text(encoding="utf-8"))["rows"]
    assert state["stage"] == "planned"
    assert title_task["policy"]["output"] == "每条选题只输出一个最终标题和一个8字内短标题"
    assert plan[0]["title"] == "D1｜私域成交的真正关键"
    assert plan[0]["shortTitle"] == "私域成交关键"
    assert plan[0]["publishTags"] == [
        "#陈安逸", "#星图深处", "#疗愈商业", "#私域经营", "#团队管理"]
    assert plan[0]["videoDescription"] == (
        "私域成交的真正关键\n"
        "#陈安逸 #星图深处 #疗愈商业 #私域经营 #团队管理")
    assert plan[0]["titleAudit"]["formulaId"] == 7
    assert "overlapReason" in plan[0]["selectionAudit"]
    assert rows[0]["title"] == "D1｜私域成交的真正关键"
    assert rows[0]["shortTitle"] == "私域成交关键"
    assert rows[0]["videoDescription"] == plan[0]["videoDescription"]
    assert rows[0]["materialType"] == "直播素材｜0910晚间"
    assert "materialNote" not in rows[0]
    assert "[00:00:00]" in rows[0]["content"]
