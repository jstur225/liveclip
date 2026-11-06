import json

import pytest

import pipeline.feishu_sync as feishu
import pipeline.highlight_agent as agent
from pipeline.correction_lexicon import build_snapshot
from pipeline.topics_local import NO_HIGHLIGHT_MARKER


LEXICON = build_snapshot(
    [("lex-1", "玄学", "Xuan学", "发布文案")], fetched_at="test")


def _write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def _fixture():
    utterances = [
        {"start_time": 0, "end_time": 1500, "text": "正文开头。"},
        {"start_time": 6500, "end_time": 7900, "text": "真正有用的是这一句。"},
        {"start_time": 7900, "end_time": 9000, "text": "而且非常具体。"},
        {"start_time": 10000, "end_time": 11500, "text": "第二条开头。"},
        {"start_time": 16000, "end_time": 17500, "text": "第二条后文。"},
    ]
    plan = [
        {"index": 1, "startUtteranceIndex": 0, "endUtteranceIndex": 2},
        {"index": 2, "startUtteranceIndex": 3, "endUtteranceIndex": 4},
    ]
    rows = [
        {"index": 1, "recordId": "rec-1", "title": "标题一", "content": (
            "[00:00:00] 正文开头。\n"
            "[00:00:06] 真正有用的是这一句。\n"
            "[00:00:07] 而且非常具体。")},
        {"index": 2, "recordId": "rec-2", "title": "标题二", "content": (
            "[00:00:10] 第二条开头。\n"
            "[00:00:16] 第二条后文。")},
    ]
    task = {
        "version": 2,
        "batchId": "b1",
        "reviewSourceFingerprint": agent.review_source_fingerprint(rows),
        "publishLexiconFingerprint": LEXICON.fingerprint,
    }
    return utterances, plan, rows, task


def test_validate_requires_explicit_full_batch_and_accepts_two_modes():
    utterances, plan, rows, task = _fixture()
    payload = {
        "version": 2,
        "batchId": "b1",
        "reviewSourceFingerprint": task["reviewSourceFingerprint"],
        "proposals": [
            {"index": 1, "mode": "highlight", "lines": [
                "[00:00:06] 真正有用的是这一句。",
                "[00:00:07] 而且非常具体。",
            ], "reason": "结论明确且具体"},
            {"index": 2, "mode": "body_opening", "reason": "后文没有更强信息"},
        ],
    }

    result = agent.validate_proposals(payload, task, rows, plan, utterances)

    assert result[0]["highlightContent"].startswith("[00:00:06]")
    assert result[0]["hook"] == {
        "startUtteranceIndex": 1, "endUtteranceIndex": 2}
    assert result[1]["highlightContent"] == NO_HIGHLIGHT_MARKER

    payload["proposals"].pop()
    with pytest.raises(agent.HighlightProposalError, match="恰好提交 2 条"):
        agent.validate_proposals(payload, task, rows, plan, utterances)


@pytest.mark.parametrize("lines, message", [
    (["[00:00:06] 这不是飞书原文。"], "逐字复制"),
    (["[00:00:00] 正文开头。"], "正文前5秒"),
    (["[00:00:00] 正文开头。",
      "[00:00:07] 而且非常具体。"], "连续"),
])
def test_validate_rejects_unsafe_highlight(lines, message):
    utterances, plan, rows, task = _fixture()
    payload = {
        "version": 2,
        "batchId": "b1",
        "reviewSourceFingerprint": task["reviewSourceFingerprint"],
        "proposals": [
            {"index": 1, "mode": "highlight", "lines": lines,
             "reason": "用于覆盖错误校验"},
            {"index": 2, "mode": "body_opening", "reason": "后文没有更强信息"},
        ],
    }
    with pytest.raises(agent.HighlightProposalError, match=message):
        agent.validate_proposals(payload, task, rows, plan, utterances)


def test_apply_updates_only_highlight_and_verifies_readback(tmp_path, monkeypatch):
    utterances, plan, rows, task = _fixture()
    proposals = {
        "version": 2,
        "batchId": "b1",
        "reviewSourceFingerprint": task["reviewSourceFingerprint"],
        "publishLexiconFingerprint": LEXICON.fingerprint,
        "proposals": [
            {"index": 1, "mode": "highlight", "lines": [
                "[00:00:06] 真正有用的是这一句。"],
             "reason": "一句就能独立成立"},
            {"index": 2, "mode": "body_opening", "reason": "开头已经是最强表达"},
        ],
    }
    _write(tmp_path / agent.TASK_JSON, task)
    _write(tmp_path / agent.PROPOSALS_JSON, proposals)
    _write(tmp_path / "feishu-rows.json", {"batchId": "b1", "rows": rows})
    monkeypatch.setattr(agent, "job_dir", lambda _batch: tmp_path)
    monkeypatch.setattr(agent, "read_manifest", lambda _batch: {"batchId": "b1", "stage": "layout_ready"})
    monkeypatch.setattr(agent, "_load_sources", lambda _batch: (plan, utterances))
    monkeypatch.setattr(agent, "_fetch_rows", lambda _batch: rows)
    monkeypatch.setattr(agent, "update_manifest", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(agent, "load_publish_lexicon", lambda: LEXICON)
    monkeypatch.setattr(agent, "record_job_policy_report",
                        lambda *_args, **_kwargs: {})
    captured = []

    def update_records(updates):
        captured.extend(updates)
        by_id = {row["recordId"]: row for row in rows}
        for update in updates:
            by_id[update["record_id"]]["highlightContent"] = update["fields"]["高光片段"]

    monkeypatch.setattr(feishu, "batch_update_record_fields", update_records)

    summary = agent.apply_proposals("b1")

    assert summary["highlight"] == 1
    assert summary["bodyOpening"] == 1
    assert captured == [
        {"record_id": "rec-1", "fields": {
            "高光片段": "[00:00:06] 真正有用的是这一句。"}},
        {"record_id": "rec-2", "fields": {
            "高光片段": NO_HIGHLIGHT_MARKER}},
    ]
    assert (tmp_path / agent.AUDIT_JSON).exists()
    cached = json.loads((tmp_path / "feishu-rows.json").read_text(encoding="utf-8"))
    assert cached["rows"][0]["highlightContent"] == "[00:00:06] 真正有用的是这一句。"
    assert cached["rows"][1]["highlightContent"] == NO_HIGHLIGHT_MARKER


def test_validate_rejects_stale_task_or_proposal_version():
    utterances, plan, rows, task = _fixture()
    payload = {
        "version": 1,
        "batchId": "b1",
        "reviewSourceFingerprint": task["reviewSourceFingerprint"],
        "proposals": [],
    }

    with pytest.raises(agent.HighlightProposalError, match="版本过期"):
        agent.validate_proposals(payload, task, rows, plan, utterances)


def test_batch_update_record_fields_preserves_exact_field_delta(monkeypatch):
    calls = []
    monkeypatch.setattr(feishu, "FEISHU_BASE_TOKEN", "base")
    monkeypatch.setattr(feishu, "FEISHU_TABLE_ID", "table")
    monkeypatch.setattr(feishu, "_api", lambda verb, path, body: calls.append(
        (verb, path, body)) or {})

    feishu.batch_update_record_fields([
        {"record_id": "rec-1", "fields": {"高光片段": "一句高光"}},
    ])

    assert calls[0][2] == {"records": [
        {"record_id": "rec-1", "fields": {"高光片段": "一句高光"}},
    ]}


def test_legacy_mirror_builds_targeted_timeline_from_feishu_content():
    rows = [{
        "index": 19,
        "batchId": "西安旧批次",
        "recordId": "rec-19",
        "title": "D19｜标题",
        "content": (
            "[00:01:00] 正文开头。\n"
            "[00:01:06] 后文高光。\n"
            "[00:01:08] 收尾。"),
    }]

    plan, source, local_rows = agent._legacy_mirror_payload(rows)

    assert plan == [{
        "index": 19,
        "title": "D19｜标题",
        "startUtteranceIndex": 0,
        "endUtteranceIndex": 2,
        "hook": None,
    }]
    utterances = source["result"]["utterances"]
    assert utterances[1]["legacySourceSecond"] == 66
    assert utterances[1]["start_time"] == 66000
    assert local_rows[0]["recordId"] == "rec-19"


def test_parse_indexes_accepts_ranges_and_rejects_reverse():
    assert agent._parse_indexes("1,3-5") == {1, 3, 4, 5}
    with pytest.raises(agent.HighlightProposalError, match="范围倒置"):
        agent._parse_indexes("5-3")
