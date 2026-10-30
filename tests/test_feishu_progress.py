import pipeline.feishu_sync as feishu
from pipeline import workflow
import pytest


def test_feishu_links_open_the_configured_selection_table(monkeypatch):
    monkeypatch.setattr(feishu, "FEISHU_BASE_TOKEN", "base-token")
    monkeypatch.setattr(feishu, "FEISHU_TABLE_ID", "table-id")
    monkeypatch.setattr(workflow.config, "FEISHU_BASE_TOKEN", "base-token")
    monkeypatch.setattr(workflow.config, "FEISHU_TABLE_ID", "table-id")

    expected = "https://feishu.cn/base/base-token?table=table-id"
    assert feishu._table_url() == expected
    assert workflow._feishu_url() == expected


def test_record_fields_include_publishing_copy():
    fields = feishu._record_fields({
        "batchId": "b1",
        "index": 1,
        "title": "D1｜正式标题",
        "shortTitle": "八字短标题",
        "videoDescription": "正式标题\n#陈安逸 #星图深处 #疗愈商业 #商业认知 #团队成长",
        "account": ["商学院商业号"],
    })

    assert fields["视频号短标题"] == "八字短标题"
    assert fields["视频号视频描述"].startswith("正式标题\n#陈安逸")


def test_cover_pipeline_paused_is_a_supported_production_progress():
    assert "视频已完成·封面暂停" in feishu.PRODUCTION_PROGRESS


def test_jpg_cover_upload_uses_jpeg_multipart_metadata(tmp_path, monkeypatch):
    image = tmp_path / "cover.JPG"
    image.write_bytes(b"jpeg-payload")
    captured = {}
    monkeypatch.setattr(feishu, "FEISHU_BASE_TOKEN", "base-token")
    monkeypatch.setattr(feishu, "_tenant_token", lambda: "tenant-token")

    def open_request(request):
        captured["body"] = request.data
        return {"data": {"file_token": "file-token"}}

    monkeypatch.setattr(feishu, "_open", open_request)

    assert feishu.upload_image_to_feishu(str(image)) == "file-token"
    assert b'Content-Disposition: form-data; name="file_type"\r\n\r\njpg\r\n' in captured["body"]
    assert b"Content-Type: image/jpeg\r\n" in captured["body"]


def test_progress_update_touches_only_machine_owned_fields(monkeypatch):
    rows = [{
        "index": 1, "recordId": "r1", "productionProgress": "待老师选题",
        "progressNote": "旧说明", "title": "人工标题", "content": "人工字幕",
    }]
    captured = []
    calls = {"count": 0}

    def fetch(_batch):
        calls["count"] += 1
        if calls["count"] == 1:
            return rows
        return [{**rows[0], "productionProgress": "视频渲染中", "progressNote": "整批渲染"}]

    monkeypatch.setattr(feishu, "fetch_remote_rows", fetch)
    monkeypatch.setattr(feishu, "batch_update_record_fields", lambda updates: captured.extend(updates))
    count = feishu.update_production_progress("b1", "视频渲染中", "整批渲染", [1])
    assert count == 1
    assert captured == [{"record_id": "r1", "fields": {
        "制作进度": "视频渲染中", "进度说明": "整批渲染"}}]


def test_progress_update_skips_legacy_row_without_index(monkeypatch):
    legacy = {"index": None, "recordId": "legacy", "productionProgress": ""}
    target = {"index": "1", "recordId": "r1", "productionProgress": "视频渲染中",
              "progressNote": "旧说明"}
    calls = {"count": 0}
    captured = []

    def fetch(_batch):
        calls["count"] += 1
        if calls["count"] == 1:
            return [legacy, target]
        return [legacy, {**target, "productionProgress": "已完成",
                         "progressNote": "单条重测完成"}]

    monkeypatch.setattr(feishu, "fetch_remote_rows", fetch)
    monkeypatch.setattr(feishu, "batch_update_record_fields", lambda updates: captured.extend(updates))

    count = feishu.update_production_progress("b1", "已完成", "单条重测完成", [1])

    assert count == 1
    assert [item["record_id"] for item in captured] == ["r1"]


def test_freeze_selection_marks_pending_as_rejected(monkeypatch):
    before = [
        {"index": 1, "recordId": "r1", "status": "选中"},
        {"index": 2, "recordId": "r2", "status": "待选"},
    ]
    after = [
        {**before[0], "productionProgress": "待真人剪辑审字幕"},
        {**before[1], "status": "弃选", "productionProgress": "未选中·不制作"},
    ]
    calls = {"count": 0}
    updates = []

    def fetch(_batch):
        calls["count"] += 1
        return before if calls["count"] == 1 else after

    monkeypatch.setattr(feishu, "fetch_remote_rows", fetch)
    monkeypatch.setattr(feishu, "batch_update_record_fields", lambda value: updates.extend(value))
    assert feishu.freeze_selection("b1") == [1]
    assert updates[1]["fields"]["状态"] == "弃选"
    assert updates[1]["fields"]["制作进度"] == "未选中·不制作"


def test_data_not_ready_get_uses_bounded_backoff(monkeypatch):
    responses = [
        {"code": 1254607, "msg": "Data not ready"},
        {"code": 1254607, "msg": "Data not ready"},
        {"code": 0, "data": {"items": []}},
    ]
    sleeps = []
    monkeypatch.setattr(feishu, "_tenant_token", lambda: "tenant-token")
    monkeypatch.setattr(feishu, "_open", lambda _request: responses.pop(0))
    monkeypatch.setattr(feishu.time, "sleep", sleeps.append)

    assert feishu._api("GET", "/bitable/v1/apps/a/tables/t/records") == {
        "items": []}
    assert sleeps == [5.0, 15.0]


def test_data_not_ready_write_is_not_replayed(monkeypatch):
    calls = []
    monkeypatch.setattr(feishu, "_tenant_token", lambda: "tenant-token")

    def not_ready(request):
        calls.append(request)
        return {"code": 1254607, "msg": "Data not ready"}

    monkeypatch.setattr(feishu, "_open", not_ready)
    with pytest.raises(feishu.FeishuApiError) as captured:
        feishu._api("POST", "/bitable/v1/apps/a/tables/t/records", {})

    assert captured.value.code == 1254607
    assert len(calls) == 1
