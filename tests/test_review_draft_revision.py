import copy
from contextlib import nullcontext

import pytest

from pipeline import review_draft_revision as r
from pipeline.core.utils import read_json, write_json


@pytest.fixture
def publication(tmp_path, monkeypatch):
    fields = {"标题": "D1｜旧标题", "视频号短标题": "旧短标题", "视频号视频描述": "旧标题\n#标签",
              "内容": "人工正文", "草稿字幕": "AI清理字幕", "状态": "待选", "适用账号": "商学院商业号",
              "审核草稿": [{"file_token": "existing"}], "最后更新时间": 1}
    remote = {"record_id": "r1", "fields": copy.deepcopy(fields)}
    item = {"index": 1, "recordId": "r1", "beforeFields": fields,
            "beforeText": {k: fields[k] for k in r.TEXT_FIELDS}}
    request = {"fingerprint": "request", "items": [item]}
    target = {"标题": "D1｜新标题", "视频号短标题": "新短标题", "视频号视频描述": "新标题\n#标签"}
    video = tmp_path / "new.mp4"
    video.write_bytes(b"real-revision-media-for-test")
    output = {"recordId": "r1", "index": 1, "videoFile": str(video), "work": str(tmp_path),
              "media": {"sha256": r.sha(video)}}
    report = {"complete": True, "requestFingerprint": "request", "outputs": [output]}
    write_json(tmp_path / "render-report.json", report)
    frames = []
    for i in range(4):
        path = tmp_path / f"frame-{i}.png"
        path.write_bytes(f"viewed frame {i}".encode())
        frames.append({"path": str(path), "sha256": r.sha(path)})
    qa = {"requestFingerprint": "request", "renderReportFingerprint": r.fingerprint(report), "passed": True,
          "items": [{"recordId": "r1", "mediaSha256": r.sha(video), "frames": frames}]}
    write_json(tmp_path / "visual-qa.json", qa)
    monkeypatch.setattr(r, "_read", lambda *a: (tmp_path, request, {}, []))
    monkeypatch.setattr(r, "targets", lambda *a: ([], [], {"r1": {"fields": target}}))
    monkeypatch.setattr(r, "record_path", lambda *a: "/record/r1")
    monkeypatch.setattr(r.d, "draft_lock", lambda *a: nullcontext())
    monkeypatch.setattr(r.d.f, "_target", lambda *a: ("base", "table", {}))
    uploads, writes = [], []
    monkeypatch.setattr(r.d, "upload_media", lambda *a: uploads.append("upload-or-reuse") or "new")
    def api(method, path, payload=None):
        if method == "PUT":
            writes.append(copy.deepcopy(payload["fields"]))
            remote["fields"].update(copy.deepcopy(payload["fields"]))
            remote["fields"]["最后更新时间"] += 1
        return {"record": copy.deepcopy(remote)}
    monkeypatch.setattr(r.d.f, "_api", api)
    return tmp_path, request, remote, target, uploads, writes, api


def test_publish_changes_only_publication_fields_and_appends_without_removing_old_attachments(publication):
    folder, request, remote, target, uploads, writes, _ = publication
    before = copy.deepcopy(remote["fields"])
    result = r.publish("batch", "revision")
    assert result["complete"] and result["humanSubtitlesApproved"] is False
    assert writes == [target, {"审核草稿": [{"file_token": "existing"}, {"file_token": "new"}]}]
    assert remote["fields"]["内容"] == before["内容"]
    assert remote["fields"]["状态"] == before["状态"]
    assert result["outputs"][0]["retainedVisibleTokens"] == ["existing"]
    r.publish("batch", "revision")
    assert len(writes) == 2  # Readback resumes without reapplying either patch.


@pytest.mark.parametrize("field,value", [("内容", "人工刚改正文"), ("标题", "人工刚改标题"),
                                         ("视频号短标题", "人工短标题"), ("状态", "老师弃选")])
def test_concurrent_human_edits_stop_before_any_write(publication, field, value):
    _, _, remote, _, uploads, writes, _ = publication
    remote["fields"][field] = value
    with pytest.raises(r.d.ReviewDraftError, match="人工字段已变化"):
        r.publish("batch", "revision")
    assert writes == uploads == []
    assert remote["fields"][field] == value


def test_unknown_text_write_is_read_back_instead_of_repeated(publication, monkeypatch):
    _, _, remote, target, _, writes, api = publication
    def write_then_lose_reply(method, path, payload=None):
        result = api(method, path, payload)
        if method == "PUT":
            raise r.d.ReviewDraftError("写入回执未知")
        return result
    monkeypatch.setattr(r.d.f, "_api", write_then_lose_reply)
    with pytest.raises(r.d.ReviewDraftError, match="回执未知"):
        r.publish("batch", "revision")
    assert writes == [target]
    monkeypatch.setattr(r.d.f, "_api", api)
    assert r.publish("batch", "revision")["complete"]
    assert len(writes) == 2


def test_upload_failure_leaves_visible_text_and_attachments_unchanged(publication, monkeypatch):
    _, _, remote, _, _, writes, _ = publication
    before = copy.deepcopy(remote)
    def fail_upload(*args):
        raise r.d.ReviewDraftError("上传失败")
    monkeypatch.setattr(r.d, "upload_media", fail_upload)
    with pytest.raises(r.d.ReviewDraftError, match="上传失败"):
        r.publish("batch", "revision")
    assert writes == []
    assert remote == before


def test_unknown_attachment_write_without_readback_never_blindly_retries(publication, monkeypatch):
    _, _, remote, target, _, writes, api = publication
    def lose_attachment(method, path, payload=None):
        if method == "PUT" and "审核草稿" in payload["fields"]:
            raise r.d.ReviewDraftError("附件写入未知")
        return api(method, path, payload)
    monkeypatch.setattr(r.d.f, "_api", lose_attachment)
    with pytest.raises(r.d.ReviewDraftError, match="附件写入未知"):
        r.publish("batch", "revision")
    monkeypatch.setattr(r.d.f, "_api", api)
    with pytest.raises(r.d.ReviewDraftError, match="禁止重复覆盖"):
        r.publish("batch", "revision")
    assert writes == [target]
    assert remote["fields"]["审核草稿"] == [{"file_token": "existing"}]


def test_modified_qa_frame_stops_publication(publication):
    folder, _, _, _, uploads, writes, _ = publication
    (folder / "frame-0.png").write_bytes(b"changed")
    with pytest.raises(r.d.ReviewDraftError, match="验收帧已变化"):
        r.publish("batch", "revision")
    assert writes == uploads == []


def test_render_report_cannot_omit_a_requested_record(publication):
    folder, request, _, _, uploads, writes, _ = publication
    request["items"].append({"index": 2, "recordId": "r2"})
    with pytest.raises(r.d.ReviewDraftError, match="缺项或重复"):
        r.publish("batch", "revision")
    assert writes == uploads == []


def test_existing_hidden_or_absent_tokens_are_not_automatically_restored(publication):
    _, _, remote, _, _, writes, _ = publication
    remote["fields"].pop("审核草稿")
    assert r.publish("batch", "revision")["complete"]
    assert writes[-1] == {"审核草稿": [{"file_token": "new"}]}


def test_request_id_cannot_escape_job_directory():
    with pytest.raises(r.d.ReviewDraftError, match="不合法"):
        r.directory("batch", "../other")


def test_retitle_validates_original_cleanup_without_rebinding_its_title(tmp_path, monkeypatch):
    original_row = {"index": 1, "recordId": "r1", "title": "旧标题"}
    original_plan = {"index": 1, "title": "旧标题", "startUtteranceIndex": 0, "endUtteranceIndex": 0,
        "hook": None, "cleanup": {"enabled": True}, "draftSubtitles": [{"text": "保留原句"}]}
    original_input = tmp_path / "original-input.json"
    write_json(original_input, {"row": original_row, "plan": original_plan})
    request = {"items": [{"originalRow": original_row, "originalPlan": original_plan,
                          "originalInput": str(original_input), "originalInputSha256": r.sha(original_input)}]}
    monkeypatch.setattr(r, "_read", lambda *a: (tmp_path, request, {}, []))
    def compile_old(batch, rows, source, manifest, *, require_title_layout):
        assert rows == [original_row] and rows[0]["title"] == "旧标题"
        assert require_title_layout is False  # revision has its own validated layout
        return [copy.deepcopy(original_plan)]
    monkeypatch.setattr(r.d, "compile_cleaned_plans", compile_old)
    assert r.base_plans("batch", "revision")[1][0]["title"] == "旧标题"
    original_input.write_text("changed", encoding="utf-8")
    with pytest.raises(r.d.ReviewDraftError, match="原草稿编译输入变化"):
        r.base_plans("batch", "revision")
