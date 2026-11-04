import copy

import pytest

from pipeline import config, feishu_sync as feishu, subtitle_recheck as recheck, workflow
from pipeline.core import job
from pipeline.core.utils import ms_to_clock, read_json, write_json
from pipeline.correction_lexicon import build_snapshot
from pipeline.subtitle_asr import SubtitleAsrError, normalize_recognition, validate_segments


class Recognizer:
    configuration = {"backend": "test-paraformer", "files": []}

    def __init__(self):
        self.calls = []

    def __call__(self, source, output, start, end):
        self.calls.append((start, end))
        return [{"startMs": start + 1, "endMs": end - 1, "text": "团队分工需要明确折任。"}]


class Lexicon:
    def fetch(self):
        return build_snapshot([], fetched_at="test")


def compare(directory, task, instructions, material):
    original = material["original"]
    return {"sessionId": "test-" + task, "result": {
        "reviewedIndexes": [row["index"] for row in original],
        "issues": [{"utteranceIndex": row["index"], "originalQuote": "责任",
                    "secondaryQuote": "折任", "segmentIndex": 0, "suggestion": "责任",
                    "reason": "两次识别对同音词的写法不同，需要核听"} for row in original]}}


@pytest.fixture
def batch(tmp_path, monkeypatch):
    monkeypatch.setattr(job, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(job, "SOURCE_MANIFEST", tmp_path / "sources.json")
    monkeypatch.setattr(config, "FEISHU_TABLE_ID", "tbl_test")
    monkeypatch.setattr(config, "FEISHU_CHEN_ANYI_TABLE_ID", "tbl_test")
    source = tmp_path / "source.mov"
    source.write_bytes(b"fixture-media")
    batch_id = job.create_job(str(source))["batchId"]
    job.update_manifest(batch_id, stage="awaiting_selection", subtitle_recheck=recheck.POLICY,
                        artifacts={"mediaDurationMs": 60000})
    directory = job.job_dir(batch_id)
    utterances = [{"start_time": i * 15000, "end_time": i * 15000 + 6000,
                   "text": "团队分工需要明确责任。"} for i in range(4)]
    write_json(directory / "semantic-source.json", {"result": {"utterances": utterances}})
    rows, items = [], []
    for index, start, end in ((1, 0, 3), (2, 1, 3)):
        rows.append({"index": index, "batchId": batch_id, "status": "选中", "recordId": f"rec{index}",
                     "title": "标题", "content": "\n".join(
                         f"[{ms_to_clock(row['start_time'], with_ms=False)}] {row['text']}"
                         for row in utterances[start:end + 1]),
                     "uRange": f"U{start:04d} - U{end:04d}", recheck.ROW_KEY: recheck.PENDING_TEXT})
        items.append({"topicIndex": index, "decision": "pass", "effectiveCandidate": {
            "startUtteranceIndex": start, "endUtteranceIndex": end}})
    rows.append({"index": 3, "batchId": batch_id, "status": "弃选", "recordId": "rec3", "content": "旧稿"})
    report = {"items": items}
    monkeypatch.setattr(recheck, "load_report", lambda _: report)
    write_json(directory / "feishu-rows.json", {"batchId": batch_id, "rows": rows})
    return batch_id, directory, rows


def run(batch, **kwargs):
    return recheck.run(batch[0], recognizer=kwargs.pop("recognizer", Recognizer()),
                       execute=kwargs.pop("execute", compare), lexicon_client=Lexicon(), **kwargs)


def test_recognition_is_independent_cached_and_preserves_the_current_draft(batch):
    recognizer = Recognizer()
    first = run(batch, recognizer=recognizer)
    assert first["status"] == "complete"
    assert len(recognizer.calls) == 2  # Shared source windows across overlapping topics.
    rows = read_json(batch[1] / "feishu-rows.json")["rows"]
    for old, new in zip(batch[2], rows):
        assert {k: v for k, v in new.items() if k != recheck.ROW_KEY} == {
            k: v for k, v in old.items() if k != recheck.ROW_KEY}
    assert "[00:00:15]" in rows[0][recheck.ROW_KEY]
    assert "原稿“责任”｜二次识别“折任”" in rows[0][recheck.ROW_KEY]
    assert recheck.ROW_KEY not in rows[-1]
    run(batch, recognizer=recognizer)
    assert len(recognizer.calls) == 2
    assert recheck.artifact_is_current(batch[0])


def test_complete_report_resumes_without_loading_asr_or_fetching_lexicon(batch, monkeypatch):
    run(batch)
    def forbidden():
        pytest.fail("completed recognition must resume from the verified report")
    monkeypatch.setattr(recheck, "ParaformerRecognizer", forbidden)
    assert recheck.run(batch[0])["status"] == "complete"


def test_completed_empty_issues_and_failed_recognition_are_distinct(batch):
    def no_issues(directory, task, prompt, material):
        return {"sessionId": task, "result": {
            "reviewedIndexes": [row["index"] for row in material["original"]], "issues": []}}
    assert run(batch, execute=no_issues)["status"] == "complete"
    rows = read_json(batch[1] / "feishu-rows.json")["rows"]
    assert "本轮未发现字幕疑点" in rows[0][recheck.ROW_KEY]
    assert recheck.artifact_is_current(batch[0])
    # A failed, differently configured backend cannot reuse the successful audio cache.
    class BrokenRecognizer(Recognizer):
        configuration = {"backend": "broken", "files": []}
        def __call__(self, *args):
            raise RuntimeError("simulated backend failure")
    assert run(batch, recognizer=BrokenRecognizer())["status"] == "failed"
    assert not recheck.artifact_is_current(batch[0])
    rows = read_json(batch[1] / "feishu-rows.json")["rows"]
    assert "失败，尚未完成" in rows[0][recheck.ROW_KEY]


def test_verified_silence_is_distinct_from_an_empty_recognition_response(batch):
    class SilentRecognizer(Recognizer):
        configuration = {"backend": "verified-silence", "files": []}
        def __call__(self, *args):
            return {"segments": [], "silenceConfirmed": True, "vadModel": "local-fsmn-vad"}
    def forbidden(*args):
        pytest.fail("verified silent windows do not need invented transcript evidence")
    report = run(batch, recognizer=SilentRecognizer(), execute=forbidden)
    assert report["status"] == "complete"
    assert all(item["issues"] for item in report["items"])
    assert "未检出人声" in report["items"][0]["issues"][0]["secondaryQuote"]
    with pytest.raises(SubtitleAsrError):
        normalize_recognition({"segments": []}, 0, 1000)


def test_stale_source_draft_and_rules_invalidate_the_report(batch, monkeypatch):
    run(batch)
    assert recheck.artifact_is_current(batch[0])
    rows = read_json(batch[1] / "feishu-rows.json")["rows"]
    rows[0]["content"] += "新增文字"
    assert not recheck.artifact_is_current(batch[0], rows)
    monkeypatch.setattr(recheck, "INSTRUCTIONS", recheck.INSTRUCTIONS + "规则变更")
    assert not recheck.artifact_is_current(batch[0])


def test_source_file_change_invalidates_audio_receipts(batch):
    recognizer = Recognizer()
    run(batch, recognizer=recognizer)
    from pathlib import Path
    Path(job.read_manifest(batch[0])["sourcePath"]).write_bytes(b"different-source")
    assert not recheck.artifact_is_current(batch[0])
    run(batch, recognizer=recognizer)
    assert len(recognizer.calls) == 4


def test_bad_evidence_and_incomplete_window_coverage_fail_closed(batch):
    def incomplete(directory, task, prompt, material):
        return {"sessionId": task, "result": {"reviewedIndexes": [], "issues": []}}
    assert run(batch, execute=incomplete)["status"] == "failed"
    original = [{"index": 1, "text": "责任", "startMs": 0, "endMs": 1000}]
    secondary = [{"startMs": 0, "endMs": 1000, "text": "折任"}]
    bad = {"reviewedIndexes": [1], "issues": [{"utteranceIndex": 1, "originalQuote": "假原文",
        "secondaryQuote": "折任", "segmentIndex": 0, "suggestion": "责任", "reason": "这是一条假的引用证据"}]}
    with pytest.raises(recheck.SubtitleRecheckError, match="引语"):
        recheck.validate_comparison(bad, original, secondary)
    with pytest.raises(SubtitleAsrError, match="未返回文字"):
        validate_segments([], 0, 1000)
    with pytest.raises(SubtitleAsrError, match="越界"):
        validate_segments([{"startMs": 0, "endMs": 1001, "text": "越界"}], 0, 1000)


def test_local_draft_modified_during_comparison_is_not_overwritten(batch):
    def edit(directory, task, instructions, material):
        data = read_json(directory / "feishu-rows.json")
        data["rows"][0]["title"] = "人工正在修改的标题"
        write_json(directory / "feishu-rows.json", data)
        return compare(directory, task, instructions, material)
    with pytest.raises(recheck.SubtitleRecheckError, match="本地选题稿"):
        run(batch, execute=edit)
    assert read_json(batch[1] / "feishu-rows.json")["rows"][0]["title"] == "人工正在修改的标题"


def mock_remote(batch, monkeypatch):
    remote = copy.deepcopy(batch[2])
    updates = []
    monkeypatch.setattr(feishu, "_target", lambda _: ("base", "table", {}))
    monkeypatch.setattr(feishu, "require_subtitle_doubt_field", lambda *args: None)
    monkeypatch.setattr(feishu, "fetch_remote_rows", lambda _: copy.deepcopy(remote))
    def update(payload, batch_id):
        updates.extend(payload)
        for change in payload:
            assert set(change["fields"]) == {recheck.COL_DOUBTS}
            row = next(row for row in remote if row["recordId"] == change["record_id"])
            row[recheck.ROW_KEY] = change["fields"][recheck.COL_DOUBTS]
    monkeypatch.setattr(feishu, "_batch_update_for_job", update)
    return remote, updates


def test_remote_write_is_column_only_and_retry_is_idempotent(batch, monkeypatch):
    run(batch)
    assert not recheck.publication_is_current(batch[0])
    remote, updates = mock_remote(batch, monkeypatch)
    recheck.publish(batch[0], copy.deepcopy(remote))
    assert len(updates) == 2
    assert remote[0]["content"] == batch[2][0]["content"]
    assert recheck.publication_is_current(batch[0])
    recheck.publish(batch[0], copy.deepcopy(remote))
    assert len(updates) == 2


def test_failed_remote_publish_does_not_let_controller_skip_recheck(batch, monkeypatch):
    run(batch)
    monkeypatch.setattr(workflow, "_validate_transcription_duration", lambda *args: None)
    monkeypatch.setattr(workflow, "feishu_configured", lambda: True)
    assert workflow.next_action(batch[0])["step"] == "subtitle_recheck"
    assert "--publish" in workflow.next_action(batch[0])["command"]["argv"]


def test_publish_retry_recovers_after_write_succeeded_but_readback_failed(batch, monkeypatch):
    run(batch)
    remote, updates = mock_remote(batch, monkeypatch)
    before = copy.deepcopy(remote)
    reads = []
    def fetch(batch_id):
        reads.append(batch_id)
        if len(reads) == 2:
            raise feishu.FeishuError("simulated readback failure")
        return copy.deepcopy(remote)
    monkeypatch.setattr(feishu, "fetch_remote_rows", fetch)
    with pytest.raises(feishu.FeishuError, match="readback failure"):
        recheck.publish(batch[0], before)
    assert not recheck.publication_is_current(batch[0])
    monkeypatch.setattr(feishu, "fetch_remote_rows", lambda _: copy.deepcopy(remote))
    recheck.publish(batch[0], copy.deepcopy(remote))
    assert len(updates) == 2
    assert recheck.publication_is_current(batch[0])


def test_running_task_lock_prevents_duplicate_work(batch):
    (batch[1] / ".subtitle-recheck.lock").write_text("another-owner", encoding="utf-8")
    with pytest.raises(recheck.SubtitleRecheckError, match="已有任务执行"):
        run(batch)


@pytest.mark.parametrize("field,value", [("content", "人工改稿"), (recheck.ROW_KEY, "人工核听备注"),
                                         ("recordId", "another-record")])
def test_remote_changes_during_recognition_abort_before_write(batch, monkeypatch, field, value):
    run(batch)
    remote, updates = mock_remote(batch, monkeypatch)
    before = copy.deepcopy(remote)
    remote[0][field] = value
    with pytest.raises(recheck.SubtitleRecheckError, match="已被修改"):
        recheck.publish(batch[0], before)
    assert updates == []


def test_existing_human_doubt_notes_are_preserved(batch, monkeypatch):
    run(batch)
    remote, updates = mock_remote(batch, monkeypatch)
    remote[0][recheck.ROW_KEY] = "我已经确认该处正确"
    with pytest.raises(recheck.SubtitleRecheckError, match="人工修改"):
        recheck.publish(batch[0], copy.deepcopy(remote))
    assert updates == []


def test_field_schema_is_checked_without_mutation(monkeypatch):
    calls = []
    def api(method, path):
        calls.append(method)
        return {"items": [{"field_name": recheck.COL_DOUBTS, "type": 2}]}
    monkeypatch.setattr(feishu, "_api", api)
    with pytest.raises(feishu.FeishuError, match="文本字段"):
        feishu.require_subtitle_doubt_field("base", "table")
    assert calls == ["GET"]


def test_controller_rechecks_before_freezing_then_keeps_human_confirmation(batch, monkeypatch):
    batch_id, directory, rows = batch
    monkeypatch.setattr(workflow, "_validate_transcription_duration", lambda *args: None)
    monkeypatch.setattr(workflow, "feishu_configured", lambda: False)
    action = workflow.next_action(batch_id)
    assert action["step"] == "subtitle_recheck"
    assert "pipeline.subtitle_recheck" in action["command"]["argv"]
    run(batch)
    # This fixture exercises the legacy selection wait with the new optional node.
    manifest = job.read_manifest(batch_id)
    assert not manifest.get("orchestration", {}).get("selectedIndexes")
    job.update_manifest(batch_id, artifacts={"highlightSelectionAudit": "highlight-selection-audit.json"})
    write_json(directory / "highlight-selection-audit.json", {})
    assert workflow.next_action(batch_id)["waitingFor"] == "teacher"


def test_audio_windows_cover_source_gaps_and_use_absolute_times():
    rows = [{"start_time": 100000, "end_time": 110000}, {"start_time": 150000, "end_time": 160000}]
    windows = recheck.audio_windows(rows, 162000)
    assert windows[0]["startMs"] <= 100000
    assert windows[0]["endMs"] >= windows[1]["startMs"]
    assert windows[-1]["endMs"] == 162000
    assert all(window["endMs"] - window["startMs"] <= 34000 for window in windows)
