import json

import pytest

import pipeline.publish_text_policy as policy
from pipeline.correction_lexicon import build_snapshot


def lexicon(*rows):
    return build_snapshot(list(rows), fetched_at="test")


def test_generated_rewrite_is_longest_first_and_non_cascading():
    snapshot = lexicon(
        ("1", "玄学", "Xuan学", ""),
        ("2", "Xuan学", "二次改写", ""),
        ("3", "玄学第一", "头部", ""),
        ("4", "待定", "", ""),
    )
    rewritten, matches = policy.rewrite_generated_text(
        "玄学第一和玄学及待定", snapshot)
    assert rewritten == "头部和Xuan学及待定"
    assert [item["recognizedTerm"] for item in matches] == ["玄学第一", "玄学"]


def test_identity_mapping_shields_verified_publish_phrase():
    snapshot = lexicon(
        ("1", "一老师", "伊伊老师", ""),
        ("2", "飞一老师", "菲一老师", ""),
        ("3", "菲一老师", "菲一老师", ""),
    )

    rewritten, matches = policy.rewrite_generated_text(
        "关注菲一老师，也可能识别成飞一老师", snapshot)

    assert rewritten == "关注菲一老师，也可能识别成菲一老师"
    assert [item["recognizedTerm"] for item in matches] == ["飞一老师"]


def test_normalize_generated_plan_rows_rebuilds_description_and_blocks_body():
    snapshot = lexicon(("1", "玄学", "Xuan学", ""))
    plan = [{
        "index": 1, "title": "玄学方法", "shortTitle": "玄学",
        "publishTags": ["#玄学", "#方法"],
    }]
    rows = [{
        "index": 1, "content": "正文安全", "highlightContent": "高光安全",
    }]
    normalized_plan, normalized_rows, changes = policy.normalize_generated_plan_rows(
        plan, rows, snapshot)
    assert normalized_plan[0]["title"] == "Xuan学方法"
    assert normalized_rows[0]["shortTitle"] == "Xuan学"
    assert normalized_rows[0]["videoDescription"] == "Xuan学方法\n#Xuan学 #方法"
    assert changes

    rows[0]["content"] = "正文又写了玄学"
    with pytest.raises(policy.PublishTextPolicyError, match="上游字幕"):
        policy.normalize_generated_plan_rows(plan, rows, snapshot)


def test_assert_render_plan_clean_aggregates_nested_fields():
    snapshot = lexicon(("1", "玄学", "Xuan学", ""))
    plan = [{
        "index": 7, "recordId": "rec-7", "title": "玄学标题",
        "titleLines": ["玄学标题"],
        "approvedSubtitles": [{"text": "字幕玄学"}],
    }]
    with pytest.raises(policy.PublishTextPolicyError) as error:
        policy.assert_render_plan_clean(plan, snapshot)
    message = str(error.value)
    assert "D7" in message and "rec-7" in message
    assert "标题排版第1行" in message and "字幕第1条" in message


def test_history_audit_is_read_only_and_marks_manual_and_cover(tmp_path, monkeypatch):
    snapshot = lexicon(("1", "玄学", "Xuan学", ""))
    profile = {
        "id": "test", "name": "测试老师",
        "feishuTarget": {"baseToken": "base", "selectionTableId": "table"},
    }
    records = [{
        "record_id": "rec-1",
        "fields": {
            "批次": "b1", "序号": 2, "标题": "玄学标题", "封面": [{"x": 1}],
            "视频号短标题": "玄学第一梯队", "视频号视频描述": "#玄学",
        },
    }]
    monkeypatch.setattr(policy, "load_publish_lexicon", lambda _client=None: snapshot)
    monkeypatch.setattr(policy, "_fetch_table", lambda _profile: records)
    output = tmp_path / "audit.json"
    report = policy.audit_feishu_history(output=output, profiles=[profile])
    assert output.exists()
    assert report["summary"] == {
        "tables": 1, "records": 1, "findings": 3, "autoFixable": 2,
        "needsManualRewrite": 1, "coverRegenerationRequired": 1,
    }
    short = next(x for x in report["findings"] if x["field"] == "视频号短标题")
    assert short["status"] == "needs_manual_rewrite"
    assert short["manualReplacement"] == ""
    title = next(x for x in report["findings"] if x["field"] == "标题")
    assert title["coverRegenerationRequired"] is True


def test_history_apply_rejects_unresolved_items_before_remote_write(tmp_path, monkeypatch):
    snapshot = lexicon(("1", "玄学", "Xuan学", ""))
    report = {
        "schemaVersion": 1,
        "publishLexiconFingerprint": snapshot.fingerprint,
        "findings": [{
            "ipId": "test", "recordId": "rec-1", "field": "视频号短标题",
            "before": "玄学第一梯队", "proposedAfter": "Xuan学第一梯队",
            "manualReplacement": "", "status": "needs_manual_rewrite",
        }],
    }
    path = tmp_path / "audit.json"
    path.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(policy, "load_publish_lexicon", lambda _client=None: snapshot)
    monkeypatch.setattr(policy, "_fetch_table",
                        lambda _profile: pytest.fail("must not read remote"))
    profile = {
        "id": "test", "name": "测试老师",
        "feishuTarget": {"baseToken": "base", "selectionTableId": "table"},
    }
    with pytest.raises(policy.PublishTextPolicyError, match="manualReplacement"):
        policy.apply_feishu_history(
            report_path=path, yes=True, profiles=[profile])


def test_history_apply_checks_remote_value_then_updates_and_reads_back(
        tmp_path, monkeypatch):
    snapshot = lexicon(("1", "玄学", "Xuan学", ""))
    profile = {
        "id": "test", "name": "测试老师",
        "feishuTarget": {"baseToken": "base", "selectionTableId": "table"},
    }
    report = {
        "schemaVersion": 1,
        "publishLexiconFingerprint": snapshot.fingerprint,
        "findings": [{
            "ipId": "test", "recordId": "rec-1", "field": "标题",
            "before": "玄学标题", "proposedAfter": "Xuan学标题",
            "manualReplacement": "", "status": "auto_fixable",
        }],
    }
    path = tmp_path / "audit.json"
    path.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
    remote = {"标题": "玄学标题"}
    monkeypatch.setattr(policy, "load_publish_lexicon", lambda _client=None: snapshot)
    monkeypatch.setattr(policy, "_fetch_table", lambda _profile: [{
        "record_id": "rec-1", "fields": dict(remote),
    }])
    calls = []

    def fake_api(method, path, body=None):
        calls.append((method, path, body))
        remote.update(body["records"][0]["fields"])
        return {}

    import pipeline.feishu_sync as feishu
    monkeypatch.setattr(feishu, "_api", fake_api)
    result = policy.apply_feishu_history(
        report_path=path, yes=True, profiles=[profile])
    assert result == {"updatedRecords": 1, "updatedFields": 1}
    assert remote == {"标题": "Xuan学标题"}
    assert calls[0][0] == "POST"


def test_history_apply_rejects_stale_remote_before_any_write(tmp_path, monkeypatch):
    snapshot = lexicon(("1", "玄学", "Xuan学", ""))
    profile = {
        "id": "test", "name": "测试老师",
        "feishuTarget": {"baseToken": "base", "selectionTableId": "table"},
    }
    report = {
        "schemaVersion": 1,
        "publishLexiconFingerprint": snapshot.fingerprint,
        "findings": [{
            "ipId": "test", "recordId": "rec-1", "field": "标题",
            "before": "玄学标题", "proposedAfter": "Xuan学标题",
            "manualReplacement": "", "status": "auto_fixable",
        }],
    }
    path = tmp_path / "audit.json"
    path.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(policy, "load_publish_lexicon", lambda _client=None: snapshot)
    monkeypatch.setattr(policy, "_fetch_table", lambda _profile: [{
        "record_id": "rec-1", "fields": {"标题": "人工新标题"},
    }])
    import pipeline.feishu_sync as feishu
    monkeypatch.setattr(
        feishu, "_api", lambda *_args, **_kwargs: pytest.fail("must not write"))
    with pytest.raises(policy.PublishTextPolicyError, match="审计后已被修改"):
        policy.apply_feishu_history(
            report_path=path, yes=True, profiles=[profile])
