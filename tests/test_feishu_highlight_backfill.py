import json

import pytest

import pipeline.config as config
import pipeline.core.job as job
import pipeline.feishu_sync as feishu
from pipeline.topics_local import HIGHLIGHT_PENDING_MARKER, NO_HIGHLIGHT_MARKER


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def test_backfill_updates_only_highlight_and_legacy_viewpoint(tmp_path, monkeypatch):
    rows = [
        {"index": 1, "recordId": "rec-1", "title": "D1｜标题",
         "coreViewpoint": "旧观点", "status": "选中"},
        {"index": 2, "recordId": "rec-2", "title": "D2｜标题",
         "coreViewpoint": "旧观点", "status": "待选"},
    ]
    write_json(tmp_path / "feishu-rows.json", {"batchId": "b1", "rows": rows})
    write_json(tmp_path / "semantic-plan.json", [
        {"index": 1, "startUtteranceIndex": 0, "endUtteranceIndex": 2, "hook": None},
        {"index": 2, "startUtteranceIndex": 0, "endUtteranceIndex": 2, "hook": None},
    ])
    write_json(tmp_path / "semantic-source.json", {"result": {"utterances": [
        {"start_time": 0, "end_time": 1800, "text": "正文开头"},
        {"start_time": 7000, "end_time": 8500, "text": "网上教啥的都有。"},
        {"start_time": 8500, "end_time": 9800, "text": "连教叠被子的都有。"},
    ]}})
    write_json(tmp_path / "highlight-selection.json", {"items": [{
        "index": 1,
        "hook": {"startUtteranceIndex": 1, "endUtteranceIndex": 2},
    }]})
    monkeypatch.setattr(feishu, "job_dir", lambda _batch: tmp_path)
    monkeypatch.setattr(feishu, "fetch_remote_rows", lambda _batch: [
        {"index": 1, "recordId": "rec-1", "content": (
            "[00:00:00] 正文开头\n"
            "[00:00:07] 网上教啥的都有。\n"
            "[00:00:08] 连教叠被子的都有。")},
        {"index": 2, "recordId": "rec-2"},
    ])

    updates, updated_local = feishu._backfill_highlights("b1")

    assert updates[0]["fields"] == {
        "高光片段": (
            "[00:00:07] 网上教啥的都有。\n"
            "[00:00:08] 连教叠被子的都有。"),
        "核心观点": "",
    }
    assert updates[1]["fields"] == {
        "高光片段": NO_HIGHLIGHT_MARKER,
        "核心观点": "",
    }
    assert "coreViewpoint" not in updated_local[0]
    assert updated_local[0]["title"] == "D1｜标题"


def test_backfill_aborts_before_write_when_record_ids_do_not_match(tmp_path, monkeypatch):
    write_json(tmp_path / "feishu-rows.json", {"rows": [
        {"index": 1, "recordId": "rec-local"},
    ]})
    write_json(tmp_path / "semantic-plan.json", [{"index": 1, "hook": None}])
    write_json(tmp_path / "semantic-source.json", {"result": {"utterances": [
        {"start_time": 0, "end_time": 1000, "text": "正文"},
    ]}})
    monkeypatch.setattr(feishu, "job_dir", lambda _batch: tmp_path)
    monkeypatch.setattr(feishu, "fetch_remote_rows", lambda _batch: [
        {"index": 1, "recordId": "rec-remote"},
    ])

    try:
        feishu._backfill_highlights("b1")
    except feishu.FeishuError as error:
        assert "无法与飞书唯一对应" in str(error)
    else:
        raise AssertionError("recordId 不一致时必须中止")


def test_legacy_backfill_cannot_overwrite_independent_agent_result(monkeypatch):
    monkeypatch.setattr(feishu, "read_manifest", lambda _batch: {
        "artifacts": {"highlightSelectionAudit": "highlight-selection-audit.json"},
    })

    with pytest.raises(feishu.FeishuError, match="禁止再用旧 backfill 覆盖"):
        feishu.cmd_backfill_review_fields("b1", apply=True)


def test_legacy_backfill_cannot_fill_new_flow_pending_marker(monkeypatch):
    monkeypatch.setattr(feishu, "read_manifest", lambda _batch: {"artifacts": {}})
    monkeypatch.setattr(feishu, "fetch_remote_rows", lambda _batch: [{
        "index": 3,
        "recordId": "rec-3",
        "highlightContent": HIGHLIGHT_PENDING_MARKER,
    }])

    with pytest.raises(feishu.FeishuError, match="禁止使用旧 backfill"):
        feishu.cmd_backfill_review_fields("b1", apply=True)


def test_push_missing_highlight_uses_pending_marker_not_body_opening():
    fields = feishu._record_fields({"batchId": "b1", "index": 1})

    assert fields[feishu.COL_HIGHLIGHT] == HIGHLIGHT_PENDING_MARKER


def test_push_writes_single_combined_material_type_field():
    combined = feishu._record_fields({
        "batchId": "b1", "index": 1,
        "materialType": "直播素材｜0910晚间",
    })
    category_only = feishu._record_fields({
        "batchId": "b1", "index": 2,
        "materialType": "口播素材",
    })

    assert combined[feishu.COL_MATERIAL_TYPE] == "直播素材｜0910晚间"
    assert category_only[feishu.COL_MATERIAL_TYPE] == "口播素材"


def test_fetch_remote_rows_reads_material_type(monkeypatch):
    monkeypatch.setattr(feishu, "FEISHU_BASE_TOKEN", "base-token")
    monkeypatch.setattr(feishu, "FEISHU_TABLE_ID", "table-id")
    monkeypatch.setattr(feishu, "_api", lambda *_args, **_kwargs: {
        "items": [{
            "record_id": "rec-1",
            "fields": {
                "批次": "b1",
                "序号": 1,
                "素材类型": "直播素材｜0910晚间",
            },
        }],
    })

    rows = feishu.fetch_remote_rows("b1")

    assert rows[0]["materialType"] == "直播素材｜0910晚间"


def test_push_invalidates_previous_highlight_audit(tmp_path, monkeypatch):
    write_json(tmp_path / "feishu-rows.json", {"rows": [{"index": 1}]})
    monkeypatch.setattr(feishu, "job_dir", lambda _batch: tmp_path)
    monkeypatch.setattr(feishu, "require_stage", lambda *_args: None)
    monkeypatch.setattr(feishu, "read_manifest", lambda *_args: {"batchId": "b1", "stage": "planned"})
    monkeypatch.setattr(config, "feishu_configured", lambda: False)
    captured = {}

    def update_manifest(_batch, **changes):
        captured.update(changes)

    monkeypatch.setattr(job, "update_manifest", update_manifest)

    assert feishu.cmd_push("b1") == 0
    assert captured["artifacts"] == {
        "highlightSelectionAudit": None,
        "highlightSelectionCount": 0,
    }
