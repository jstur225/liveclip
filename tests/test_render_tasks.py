import copy
import hashlib
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest

from pipeline import config, feishu_sync, render, render_tasks, workflow
from pipeline.core import job
from pipeline.core.utils import read_json, write_json


@pytest.fixture
def production(tmp_path, monkeypatch):
    monkeypatch.setattr(job, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(job, "SOURCE_MANIFEST", tmp_path / "sources.json")
    monkeypatch.setattr(config, "feishu_configured", lambda: True)
    monkeypatch.setattr(config, "AUTO_COVER_PIPELINE_ENABLED", True)
    monkeypatch.setattr(workflow, "feishu_configured", lambda: True)
    source = tmp_path / "source.mp4"
    source.write_bytes(b"immutable test media")
    parent = job.create_job(str(source))
    batch = parent["batchId"]
    orch = workflow._orchestration(parent)
    orch.update(state="waiting_topic_review", sourceFingerprint=workflow._source_fingerprint(source))
    job.update_manifest(batch, stage="awaiting_selection", orchestration=orch)
    directory = job.job_dir(batch)
    utterances = [{"start_time": i * 40000, "end_time": (i + 1) * 40000,
                   "text": f"这是第{i + 1}段完整内容。"} for i in range(3)]
    for utterance in utterances:
        text = utterance["text"]
        start = utterance["start_time"]
        utterance["words"] = [{"text": char,
                               "start_time": start + round(i * 40000 / len(text)),
                               "end_time": start + round((i + 1) * 40000 / len(text))}
                              for i, char in enumerate(text)]
    write_json(directory / "semantic-source.json", {"result": {"utterances": utterances}})
    write_json(directory / "transcript.json", {"utterances": utterances})
    write_json(directory / "correction-audit-report.json", {})
    plan = [{"index": i + 1, "title": "旧标题", "account": ["商学院商业号"],
             "keywords": [], "startUtteranceIndex": i, "endUtteranceIndex": i, "hook": None}
            for i in range(3)]
    write_json(directory / "semantic-plan.json", plan)
    rows = [{"index": i + 1, "recordId": f"r{i + 1}", "status": "选中",
             "title": f"D{i + 1}｜人工终稿", "shortTitle": "人工终稿",
             "videoDescription": "人工终稿\n#人工终稿", "account": ["商学院商业号"],
             "content": f"[00:{i * 40 // 60:02d}:{i * 40 % 60:02d}] {u['text']}",
             "highlightContent": "运用视频本身前5秒", "renderedPath": "",
             "productionProgress": "字幕已真人审核完毕", "progressNote": "人工说明"}
            for i, u in enumerate(utterances)]
    writes = []
    reads = []
    def fetch(batch_id, **kwargs):
        assert batch_id == batch
        reads.append(kwargs)
        return copy.deepcopy(rows)
    def update(updates, *, batch_id=None):
        assert batch_id == batch
        writes.extend(copy.deepcopy(updates))
        for item in updates:
            row = next(r for r in rows if r["recordId"] == item["record_id"])
            for field, value in item["fields"].items():
                row[{"制作进度": "productionProgress", "进度说明": "progressNote",
                     "成片路径": "renderedPath"}[field]] = value
    def upload(image_path, *, batch_id=None):
        assert batch_id == batch
        index = image_path.rsplit("-", 1)[-1].removesuffix(".jpg")
        return f"new-r{index}"
    def attach(record_id, token, *, batch_id=None):
        assert batch_id == batch
        row = next(row for row in rows if row["recordId"] == record_id)
        assert not row.get("cover")
        row["cover"] = [{"file_token": token}]
    monkeypatch.setattr(feishu_sync, "fetch_remote_rows", fetch)
    monkeypatch.setattr(feishu_sync, "batch_update_record_fields", update)
    monkeypatch.setattr(feishu_sync, "upload_image_to_feishu", upload)
    monkeypatch.setattr(feishu_sync, "update_record_cover", attach)
    monkeypatch.setattr(feishu_sync, "cmd_mirror", lambda *a: None)
    return batch, directory, rows, writes, reads


def prepare(batch, records, request):
    return render_tasks.prepare(batch, records, request, subtitles_approved=True)


def test_v2_requires_uploaded_scope_before_preparing_unchanged_formal_task(production):
    from pipeline import formal_v2 as v2, review_draft_subtitles as cleanup
    from pipeline.topic_rounds import current_round
    batch, directory, rows, writes, _ = production
    manifest = job.read_manifest(batch)
    manifest['orchestration']['workflowVersion'] = 'v2-test'
    write_json(directory / 'manifest.json', manifest)
    with pytest.raises(render_tasks.ProductionConflict, match='草稿上传'):
        prepare(batch, ['r1'], 'early-formal')
    state = {'version': 1, 'batchId': batch, 'topicRound': current_round(manifest), 'sourceIdentity': cleanup.source_identity(batch),
             'phase': 'uploaded', 'passedRecordIds': ['r1'],
             'uploadedOutputs': [{'recordId': 'r1', 'fileToken': 'draft-token'}]}
    v2._save(manifest, state)
    with pytest.raises(render_tasks.ProductionConflict, match='草稿上传'):
        prepare(batch, ['r2'], 'unreviewed-record')
    child = prepare(batch, ['r1'], 'reviewed-draft')['batchId']
    result = job.read_manifest(child)
    assert result['orchestration']['state'] == 'validating_subtitles'
    assert 'workflowVersion' not in result['orchestration']
    assert result['renderTask']['subtitlesApproved'] is True
    assert rows[0]['content'].endswith('这是第1段完整内容。')


def test_teacher_approval_runs_scoped_production_without_rewriting_selection(production):
    batch, directory, rows, writes, _ = production
    rows[0]['status'] = '老师通过'
    rows[2]['status'] = '剪辑通过'
    before = copy.deepcopy(rows)
    manifests = set(directory.parent.glob('*/manifest.json'))
    with pytest.raises(render_tasks.ProductionConflict, match='字幕审核完成授权'):
        render_tasks.prepare(batch, ['r1'], 'no-subtitle-approval')
    preview = render_tasks.prepare(batch, ['r1', 'r2'], 'preview', subtitles_approved=True, dry_run=True)
    assert preview['dry_run'] and preview['recordIds'] == ['r1', 'r2']
    assert set(directory.parent.glob('*/manifest.json')) == manifests and rows == before and writes == []
    child = prepare(batch, ['r1', 'r2'], 'teacher-approved')['batchId']
    render_tasks.verify(child)
    assert render_finished(child)['step'] == 'cover_planning'
    assert covers_finished(child, rows[:2])['action'] == 'complete'
    assert [r['status'] for r in rows] == ['老师通过', '选中', '剪辑通过']
    assert rows[2] == before[2]
    assert all(set(x['fields']) <= {'制作进度', '进度说明'} for x in writes)


@pytest.mark.parametrize('status', ['待选', '剪辑通过', '弃选', '剪辑弃选', '老师弃选', 'AI弃选', None, '未知'])
def test_non_teacher_selected_statuses_cannot_start_production(production, status):
    batch, _, rows, writes, _ = production
    rows[0]['status'] = status
    with pytest.raises(render_tasks.ProductionConflict, match='选中或老师通过'):
        prepare(batch, ['r1'], 'not-approved')
    assert writes == []


def test_teacher_rejection_after_preparation_stops_verification(production):
    batch, _, rows, _, _ = production
    rows[0]['status'] = '老师通过'
    child = prepare(batch, ['r1'], 'teacher-approved')['batchId']
    rows[0]['status'] = '老师弃选'
    with pytest.raises(render_tasks.ProductionConflict, match='选中或老师通过'):
        render_tasks.verify(child)


def test_legacy_selection_and_single_record_reader_accept_teacher_status(production):
    from pipeline import plan, single_render
    batch, directory, rows, _, _ = production
    rows[0]['status'] = '老师通过'
    rows[2]['status'] = '剪辑通过'
    write_json(directory/'feishu-rows.json', {'rows': rows})
    assert single_render._target(rows, 'r1') is rows[0]
    selected = plan.filter_plan(batch)
    assert [x['index'] for x in selected] == [1, 2]
    assert selected[0]['reviewStatus'] == '老师通过'
    with pytest.raises(ValueError, match='选中或老师通过'):
        single_render._target(rows, 'r3')


def render_finished(child):
    job.update_manifest(child, stage="rendered")
    return workflow.next_action(child)


def covers_finished(child, rows):
    directory = job.job_dir(child)
    items = []
    for row in rows:
        cover = directory / f"test-cover-{row['index']}.jpg"
        cover.write_bytes(b"verified cover fixture")
        items.append({"index": row["index"], "recordId": row["recordId"],
                      "uploadPath": cover.name, "uploadSha256": hashlib.sha256(cover.read_bytes()).hexdigest()})
    write_json(directory / "cover-production-complete.json", {
        "batchId": child, "provider": "xingzuo-cover", "contractVersion": 1, "items": items,
    })
    job.update_manifest(child, stage="cover_generated")
    return workflow.writeback(child)


def test_partial_groups_then_another_group_then_rerender_preserve_history(production):
    batch, directory, rows, writes, reads = production
    before = (directory / "manifest.json").read_bytes()
    a = prepare(batch, ["r2", "r1"], "first-group")["batchId"]
    b = prepare(batch, ["r3"], "second-group")["batchId"]
    assert (directory / "manifest.json").read_bytes() == before
    assert {r["recordId"] for r in read_json(job.job_dir(a) / "feishu-rows.json")["rows"]} == {"r1", "r2"}
    old = job.job_dir(a) / "out" / "old.mp4"
    old.parent.mkdir()
    old.write_bytes(b"first-version")
    assert render_finished(a)["step"] == "cover_planning"
    assert covers_finished(a, rows[:2])["action"] == "complete"
    assert render_finished(b)["step"] == "cover_planning"
    assert covers_finished(b, rows[2:])["action"] == "complete"
    c = prepare(batch, ["r1", "r3"], "rerender-group")["batchId"]
    assert render_finished(c)["step"] == "video_retest_complete"
    assert [row["cover"][0]["file_token"] for row in rows] == ["new-r1", "new-r2", "new-r3"]
    assert len({a, b, c}) == 3
    assert old.read_bytes() == b"first-version"
    assert job.read_manifest(c)["orchestration"]["selectedIndexes"] == [1, 3]
    assert (directory / "manifest.json").read_bytes() == before
    assert {i["record_id"] for i in writes} == {"r1", "r2", "r3"}


@pytest.mark.parametrize("stage", ["awaiting_selection", "selected", "subtitle_approved", "layout_ready", "rendered", "cover_generated", "completed"])
def test_ready_records_can_start_across_source_lifecycle(production, stage):
    batch, directory, rows, writes, reads = production
    orch = job.read_manifest(batch)["orchestration"]
    orch.update(state="completed" if stage == "completed" else "waiting_topic_review")
    job.update_manifest(batch, stage=stage, orchestration=orch)
    assert prepare(batch, ["r1"], "request")["recordIds"] == ["r1"]
    assert writes == []


def test_unrelated_active_legacy_group_does_not_block_other_records(production):
    batch, directory, rows, writes, reads = production
    orch = job.read_manifest(batch)["orchestration"]
    orch.update(state="rendering", selectedIndexes=[1])
    job.update_manifest(batch, stage="layout_ready", orchestration=orch)
    prepare(batch, ["r2", "r3"], "other-group")
    with pytest.raises(render_tasks.ProductionConflict, match="正由原批次制作"):
        prepare(batch, ["r1"], "overlap")


def test_request_idempotency_and_record_scope_are_checked_before_parent_stage(production):
    batch, directory, rows, writes, reads = production
    a = prepare(batch, ["r2", "r1"], "req")["batchId"]
    assert prepare(batch, ["r1", "r2"], "req")["batchId"] == a
    with pytest.raises(render_tasks.ProductionConflict, match="不能改变"):
        prepare(batch, ["r3"], "req")
    assert render_finished(a)["step"] == "cover_planning"
    assert covers_finished(a, rows[:2])["action"] == "complete"
    orch = job.read_manifest(batch)["orchestration"]
    orch.update(state="paused")
    job.update_manifest(batch, orchestration=orch)
    assert prepare(batch, ["r1", "r2"], "req")["action"] == "complete"
    assert writes and not list(directory.glob("retests/*"))


@pytest.mark.parametrize("covered_record_previous_path", ["", "old.mp4"])
def test_mixed_render_only_fills_missing_covers(production, covered_record_previous_path):
    batch, directory, rows, writes, reads = production
    rows[1]["renderedPath"] = "old.mp4"
    rows[2]["renderedPath"] = covered_record_previous_path
    child = prepare(batch, ["r1", "r2", "r3"], "mixed")["batchId"]
    # The latest remote cover is authoritative even if it was added after preparation.
    rows[2]["cover"] = [{"file_token": "old-r3"}]
    for row in rows:
        row["renderedPath"] = "new.mp4"
    assert render_finished(child)["step"] == "cover_planning"
    orchestration = job.read_manifest(child)["orchestration"]
    assert orchestration["coverRecordIds"] == ["r1", "r2"]
    assert orchestration["retest"]["active"] is True

    assert covers_finished(child, rows[:2])["action"] == "complete"
    assert rows[0]["cover"] == [{"file_token": "new-r1"}]
    assert rows[1]["cover"] == [{"file_token": "new-r2"}]
    assert rows[2]["cover"] == [{"file_token": "old-r3"}]
    assert {row["productionProgress"] for row in rows} == {"已完成"}
    assert all(call == {"record_key": batch} for call in reads)
    assert job.read_manifest(child)["orchestration"]["retest"]["active"] is False

    rows[1]["cover"] = [{"file_token": "later-version"}]
    assert workflow.writeback(child)["action"] == "complete"
    assert rows[1]["cover"] == [{"file_token": "later-version"}]
    writes.clear()
    workflow.reconcile(child)
    assert writes == []


def test_explicit_rerender_with_missing_old_path_fills_empty_cover(production):
    batch, _, rows, _, _ = production
    child = workflow.prepare_record_retest(batch, "r1", "rerender", subtitles_approved=True)["batchId"]
    assert rows[0]["renderedPath"] == ""
    rows[0]["renderedPath"] = "new.mp4"
    assert render_finished(child)["step"] == "cover_planning"
    assert job.read_manifest(child)["orchestration"]["coverRecordIds"] == ["r1"]


def test_scoped_signals_make_new_requests_even_after_batch_signals_were_consumed(production):
    batch, directory, rows, writes, reads = production
    orch = job.read_manifest(batch)["orchestration"]
    orch.update(state="completed", selectedIndexes=[1, 2, 3],
                acceptedSignals={"selection_done": {}, "subtitles_done": {}})
    job.update_manifest(batch, stage="completed", orchestration=orch)
    first = workflow.signal(batch, "subtitles_done", "new-message", record_ids=["r1", "r2"])
    duplicate = workflow.signal(batch, "subtitles_done", "new-message", record_ids=["r2", "r1"])
    assert first["batchId"] == duplicate["batchId"]
    second = workflow.signal(batch, "subtitles_done", "next-message", record_ids=["r3"])
    assert second["batchId"] != first["batchId"]


def test_cancel_fences_old_process_and_new_request_keeps_old_files(production):
    batch, directory, rows, writes, reads = production
    child = prepare(batch, ["r1"], "first")["batchId"]
    m = job.read_manifest(child)
    orch = m["orchestration"]
    orch["state"] = "rendering"
    job.update_manifest(child, stage="layout_ready", orchestration=orch)
    old_run = orch["runId"]
    with pytest.raises(render_tasks.ProductionConflict, match="已有未完成"):
        prepare(batch, ["r1"], "blocked")
    render_tasks.cancel(child, "老师修改终稿后重新制作")
    with pytest.raises(render.RenderGateError, match="禁止发布"):
        render.assert_current_run(child, old_run)
    next_child = prepare(batch, ["r1"], "replacement")["batchId"]
    assert next_child != child
    assert job.job_dir(child).is_dir()
    assert writes == []


def test_task_isolated_inputs_and_frozen_remote_round_survive_parent_changes(production):
    batch, directory, rows, writes, reads = production
    child = prepare(batch, ["r1"], "req")["batchId"]
    orch = job.read_manifest(batch)["orchestration"]
    orch.update(state="rendering", selectedIndexes=[2], runId="later-run",
                topicRound={"number": 2, "key": f"{batch}__r0002"})
    job.update_manifest(batch, stage="layout_ready", orchestration=orch)
    write_json(directory / "semantic-source.json", {"new": "later source timeline"})
    render_tasks.verify(child)
    assert reads[-1] == {"record_key": batch}
    assert job.read_manifest(child)["renderTask"]["sourceRoundKey"] == batch
    rows[0]["content"] += "人工又改了稿"
    with pytest.raises(render_tasks.ProductionConflict, match="人工终稿已变化"):
        render_tasks.verify(child)


def test_batch_progress_and_legacy_freeze_do_not_touch_task_records(production):
    batch, directory, rows, writes, reads = production
    child = prepare(batch, ["r1"], "req")["batchId"]
    render_tasks.sync_progress(child, "视频渲染中", "独立任务")
    writes.clear()
    workflow.reconcile(batch)
    assert {i["record_id"] for i in writes} == {"r2", "r3"}
    writes.clear()
    assert feishu_sync.freeze_selection(batch) == [2, 3]
    assert {i["record_id"] for i in writes} == {"r2", "r3"}
    assert rows[0]["productionProgress"] == "视频渲染中"


def test_dry_run_and_alignment_failure_never_reserve_or_write(production):
    batch, directory, rows, writes, reads = production
    result = render_tasks.prepare(batch, ["r1", "r2"], "req", subtitles_approved=True, dry_run=True)
    assert not job.job_dir(result["batchId"]).exists()
    rows[1]["content"] = "[00:15:00] 错误时间轴"
    with pytest.raises(Exception, match="时间戳|匹配"):
        prepare(batch, ["r1", "r2"], "req")
    assert render_tasks.list_tasks(batch) == []
    assert writes == []


def test_cli_conflict_is_not_a_codex_incident(production, monkeypatch, capsys):
    batch, directory, rows, writes, reads = production
    prepare(batch, ["r1"], "first")
    monkeypatch.setattr(sys, "argv", ["workflow", "prepare-render", "--job", batch,
                        "--record-id", "r1", "--request-id", "second", "--subtitles-approved", "--json"])
    assert workflow.main() != 0
    assert '"step": "render_task_conflict"' in capsys.readouterr().out
    assert not (directory / "incidents").exists()
    assert writes == []


def test_concurrent_same_record_prepare_has_one_winner(production):
    batch, directory, rows, writes, reads = production
    def attempt(request):
        try:
            return prepare(batch, ["r1"], request)["batchId"]
        except (workflow.WorkflowLocked, render_tasks.ProductionConflict):
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, ["one", "two"]))
    assert len([r for r in results if r]) == 1
    assert len(render_tasks.list_tasks(batch)) == 1


def test_render_execution_lock_blocks_duplicate_but_allows_cancel(production, monkeypatch):
    batch, directory, rows, writes, reads = production
    child = prepare(batch, ["r1"], "req")["batchId"]
    monkeypatch.setattr(sys, "argv", ["render", "--job", child])
    with workflow.workflow_lock(child, lock_name=".render.lock", recover_stale=False):
        with pytest.raises(render.RenderGateError, match="已有渲染进程"):
            render.main()
        assert render_tasks.cancel(child, "取消正在编码的任务")["state"] == "archived"


def test_path_writeback_uses_saved_round_and_exact_group_only(production):
    batch, directory, rows, writes, reads = production
    child = prepare(batch, ["r1", "r3"], "req")["batchId"]
    binding = job.read_manifest(child)["renderTask"]
    rows[1]["title"] = "其他记录后来修改的标题"
    feishu_sync.write_rendered_paths(batch, [
        {"index": 1, "recordId": "r1", "path": "D:/out/version-two/01.mp4"},
        {"index": 3, "recordId": "r3", "path": "D:/out/version-two/03.mp4"},
    ], record_key=binding["sourceRoundKey"], expected_fingerprint=binding["readbackFingerprint"])
    assert {w["record_id"] for w in writes} == {"r1", "r3"}
    assert all(set(w["fields"]) == {"成片路径"} for w in writes)
    assert rows[1]["renderedPath"] == ""
    assert reads[-1] == {"record_key": batch}


@pytest.mark.parametrize("when", ["before", "during"])
def test_path_writeback_detects_human_drift_before_and_after_update(production, monkeypatch, when):
    batch, directory, rows, writes, reads = production
    child = prepare(batch, ["r1"], "req")["batchId"]
    binding = job.read_manifest(child)["renderTask"]
    if when == "before":
        rows[0]["title"] = "更新后的终稿"
    else:
        original = feishu_sync.batch_update_record_fields
        def update(items, *, batch_id=None):
            original(items, batch_id=batch_id)
            rows[0]["content"] += "新改动"
        monkeypatch.setattr(feishu_sync, "batch_update_record_fields", update)
    with pytest.raises(feishu_sync.FeishuError, match="人工终稿.*变化"):
        feishu_sync.write_rendered_paths(batch, [
            {"index": 1, "recordId": "r1", "path": "D:/out/new/01.mp4"},
        ], record_key=binding["sourceRoundKey"], expected_fingerprint=binding["readbackFingerprint"])
    if when == "before":
        assert writes == []
    assert job.read_manifest(child)["stage"] == "awaiting_selection"


def test_publish_transaction_serializes_cancel_and_preparation(production):
    batch, directory, rows, writes, reads = production
    child = prepare(batch, ["r1"], "req")["batchId"]
    with render_tasks.publication_lock(child):
        with pytest.raises(workflow.WorkflowLocked):
            render_tasks.cancel(child, "取消")
        with pytest.raises(workflow.WorkflowLocked):
            prepare(batch, ["r2"], "new")
    assert render_tasks.cancel(child, "取消")["state"] == "archived"
    assert prepare(batch, ["r1"], "new")["batchId"] != child


def test_next_waits_for_encoder_instead_of_issuing_duplicate_command(production):
    batch, directory, rows, writes, reads = production
    child = prepare(batch, ["r1"], "req")["batchId"]
    orch = job.read_manifest(child)["orchestration"]
    orch["state"] = "rendering"
    job.update_manifest(child, stage="layout_ready", orchestration=orch)
    with workflow.workflow_lock(child, lock_name=".render.lock", recover_stale=False):
        result = workflow.next_action(child)
        assert result["action"] == "wait_human" and result["step"] == "render_running"
        assert "command" not in result


def test_later_selected_group_cannot_leak_into_existing_legacy_batch(production):
    from pipeline.subtitle_reader import pin_retest_rows, SubtitleReadbackError
    batch, directory, rows, writes, reads = production
    rows[1]["status"] = rows[2]["status"] = "待选"
    workflow.signal(batch, "selection_done", "first-selection")
    frozen = job.read_manifest(batch)
    assert frozen["orchestration"]["selectedRecordIds"] == ["r1"]
    assert rows[1]["status"] == "待选"
    rows[1]["status"] = "选中"
    prepare(batch, ["r2"], "second-group")
    assert [r["recordId"] for r in pin_retest_rows(rows, frozen)] == ["r1"]
    rows[0]["status"] = "弃选"
    with pytest.raises(SubtitleReadbackError, match="不再全部选中"):
        pin_retest_rows(rows, frozen)


def test_old_index_only_manifest_pins_original_scope(production):
    from pipeline.subtitle_reader import pin_retest_rows, SubtitleReadbackError
    batch, directory, rows, writes, reads = production
    frozen = job.read_manifest(batch)
    frozen["orchestration"]["selectedIndexes"] = [1]
    assert [r["recordId"] for r in pin_retest_rows(rows, frozen)] == ["r1"]
    with pytest.raises(SubtitleReadbackError, match="缺失、重复"):
        pin_retest_rows(rows + [dict(rows[0], recordId="ambiguous")], frozen)
