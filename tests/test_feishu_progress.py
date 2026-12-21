import io
from urllib.error import HTTPError, URLError

import pipeline.feishu_sync as feishu
from pipeline import workflow
import pytest


def test_ai_rejection_option_preserves_existing_options_and_is_idempotent(monkeypatch):
    original = [{"name": "弃选", "id": "opt-human", "color": 3},
                {"name": "剪辑通过", "id": "opt-editor", "color": 2}]
    fields = [{"field_name": "状态", "field_id": "fld-status", "type": 3,
               "property": {"options": original}}]
    writes = []

    def api(method, path, body):
        assert method == "PUT" and path.endswith("/fields/fld-status")
        writes.append(body)
        fields[0]["property"] = body["property"]
        return {}

    monkeypatch.setattr(feishu, "_api", api)
    feishu.ensure_ai_rejected_status("base", "table", fields)
    assert writes[0]["property"]["options"] == [*original, {"name": "AI弃选"}]
    feishu.ensure_ai_rejected_status("base", "table", fields)
    assert len(writes) == 1


def test_ai_rejected_rows_are_counted_as_rejected():
    summary = feishu.summarize([
        {"status": status} for status in ("AI弃选", "弃选", "待选", "选中")])
    assert (summary["rejected"], summary["pending"], summary["selected"]) == (2, 1, 1)


def test_all_existing_teacher_and_editor_statuses_have_consistent_counts():
    statuses = ['选中', '老师通过', '待选', '剪辑通过', '弃选', '剪辑弃选', '老师弃选', 'AI弃选']
    summary = feishu.summarize([{'status': value, 'account': ['商学院商业号']} for value in statuses])
    assert (summary['selected'], summary['pending'], summary['rejected']) == (2, 2, 4)
    assert summary['accounts']['selected']['商学院商业号'] == 2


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

    def open_request(request, *, timeout):
        assert timeout == feishu.WRITE_TIMEOUT_SECONDS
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


@pytest.mark.parametrize('selected_status', ['选中', '老师通过'])
def test_freeze_selection_preserves_pending(monkeypatch, selected_status):
    monkeypatch.setattr(feishu, "read_manifest", lambda *a: {"batchId": "b1", "orchestration": {}})
    before = [
        {"index": 1, "recordId": "r1", "status": selected_status},
        {"index": 2, "recordId": "r2", "status": "待选"},
    ]
    after = [
        {**before[0], "productionProgress": "待真人剪辑审字幕"},
        dict(before[1]),
    ]
    calls = {"count": 0}
    updates = []

    def fetch(_batch):
        calls["count"] += 1
        return before if calls["count"] == 1 else after

    monkeypatch.setattr(feishu, "fetch_remote_rows", fetch)
    monkeypatch.setattr(feishu, "batch_update_record_fields", lambda value: updates.extend(value))
    assert feishu.freeze_selection("b1") == [1]
    assert len(updates) == 1
    assert updates[0]["record_id"] == "r1"
    assert "状态" not in updates[0]["fields"]


def test_data_not_ready_get_uses_bounded_backoff(monkeypatch):
    responses = [
        {"code": 1254607, "msg": "Data not ready"},
        {"code": 1254607, "msg": "Data not ready"},
        {"code": 0, "data": {"items": []}},
    ]
    sleeps = []
    monkeypatch.setattr(feishu, "_tenant_token", lambda: "tenant-token")
    def read_request(_request, *, timeout):
        assert timeout == feishu.READ_TIMEOUT_SECONDS
        return responses.pop(0)

    monkeypatch.setattr(feishu, "_open", read_request)
    monkeypatch.setattr(feishu.time, "sleep", sleeps.append)

    assert feishu._api("GET", "/bitable/v1/apps/a/tables/t/records") == {
        "items": []}
    assert sleeps == [2.0, 5.0]


def test_data_not_ready_write_is_not_replayed(monkeypatch):
    calls = []
    monkeypatch.setattr(feishu, "_tenant_token", lambda: "tenant-token")

    def not_ready(request, *, timeout):
        assert timeout == feishu.WRITE_TIMEOUT_SECONDS
        calls.append(request)
        return {"code": 1254607, "msg": "Data not ready"}

    monkeypatch.setattr(feishu, "_open", not_ready)
    with pytest.raises(feishu.FeishuApiError) as captured:
        feishu._api("POST", "/bitable/v1/apps/a/tables/t/records", {})

    assert captured.value.code == 1254607
    assert len(calls) == 1


def test_feishu_read_recovers_from_timeout_and_temporary_http_error(monkeypatch):
    failures = [URLError(TimeoutError()), HTTPError("https://example.test", 503, "Unavailable", {},
                                                   io.BytesIO(b"{}"))]
    calls, sleeps = [], []
    monkeypatch.setattr(feishu, "_tenant_token", lambda: "tenant-token")
    monkeypatch.setattr(feishu.time, "sleep", sleeps.append)

    def urlopen(request, *, timeout):
        calls.append((request.get_method(), timeout))
        if failures:
            raise failures.pop(0)
        return io.BytesIO(b'{"code":0,"data":{"items":[]}}')

    monkeypatch.setattr(feishu.urllib.request, "urlopen", urlopen)
    assert feishu._api("GET", "/records") == {"items": []}
    assert calls == [("GET", feishu.READ_TIMEOUT_SECONDS)] * 3
    assert sleeps == [2.0, 5.0]


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE"])
def test_feishu_write_timeout_stops_without_replaying(method, monkeypatch):
    calls = []
    monkeypatch.setattr(feishu, "_tenant_token", lambda: "tenant-token")

    def urlopen(request, *, timeout):
        calls.append(request.get_method())
        raise TimeoutError()

    monkeypatch.setattr(feishu.urllib.request, "urlopen", urlopen)
    with pytest.raises(feishu.FeishuError, match="飞书写入结果未知"):
        feishu._api(method, "/records", {})
    assert calls == [method]
