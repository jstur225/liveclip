import copy
import pytest

from pipeline import config, feishu_sync, single_render, subtitle_reader, workflow, render_tasks
from pipeline.core import job
from pipeline.core.utils import read_json, write_json


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(job, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(job, "SOURCE_MANIFEST", tmp_path / "source-registry.json")
    monkeypatch.setattr(config, "feishu_configured", lambda: True)
    monkeypatch.setattr(workflow, "feishu_configured", lambda: True)
    source = tmp_path / "source.mp4"
    source.write_bytes(b"same media")
    parent = job.create_job(str(source))
    batch = parent["batchId"]
    orch = workflow._orchestration(parent)
    orch.update(state="waiting_topic_review", sourceFingerprint=workflow._source_fingerprint(source))
    job.update_manifest(batch, stage="awaiting_selection", orchestration=orch)
    directory = job.job_dir(batch)
    write_json(directory / "semantic-source.json", {"result": {"utterances": [
        {"start_time": 0, "end_time": 40000, "text": "完整内容"}]}})
    write_json(directory / "transcript.json", {})
    write_json(directory / "semantic-plan.json", [{"index": 2}])
    write_json(directory / "correction-audit-report.json", {})
    rows = [{"index": 2, "recordId": "target", "status": "选中", "title": "人工标题",
             "content": "人工字幕", "account": ["商学院商业号"]},
            {"index": 3, "recordId": "other", "status": "待选"}]
    monkeypatch.setattr(feishu_sync, "fetch_remote_rows", lambda *a, **k: copy.deepcopy(rows))
    # Integration/alignment remains covered by test_subtitle_reader; verify the
    # entry passes only the specified record into that existing compiler.
    def compile_one(batch_id, selected, plans, utterances):
        assert len(selected) == len(plans) == 1
        assert selected[0]["recordId"] == "target"
        return selected, {}
    monkeypatch.setattr(subtitle_reader, "compile_approved_plan", compile_one)
    return batch, directory, rows


def prepare(batch):
    return single_render.prepare(batch, "target", "request-one", subtitles_approved=True)


def test_isolated_idempotent_and_dry_run_preserve_entire_parent(setup):
    batch, directory, rows = setup
    before = {p.name: p.read_bytes() for p in directory.iterdir() if p.is_file()}
    dry = single_render.prepare(batch, "target", "request-one", subtitles_approved=True, dry_run=True)
    assert not job.job_dir(dry["batchId"]).exists()
    result = prepare(batch)
    child_id = result["batchId"]
    assert prepare(batch)["batchId"] == child_id
    assert prepare(batch)["reused"] is True
    assert before == {p.name: p.read_bytes() for p in directory.iterdir() if p.is_file()}
    child = job.read_manifest(child_id)
    assert child["orchestration"]["selectedIndexes"] == [2]
    assert child["orchestration"]["retest"]["recordIds"] == ["target"]
    assert read_json(job.job_dir(child_id) / "feishu-rows.json")["rows"] == [rows[0]]
    assert child["orchestration"]["state"] == "validating_subtitles"
    single_render.verify(child_id)


@pytest.mark.parametrize("mutation", ["unselected", "duplicate", "account", "source", "frozen"])
def test_rejects_unsafe_prepare_without_creating_child(setup, mutation):
    batch, directory, rows = setup
    if mutation == "unselected": rows[0]["status"] = "待选"
    if mutation == "duplicate": rows.append(copy.deepcopy(rows[0]))
    if mutation == "account": rows[0]["account"].append("研究院星座号")
    if mutation == "source":
        from pathlib import Path
        Path(job.read_manifest(batch)["sourcePath"]).write_bytes(b"replaced")
    if mutation == "frozen":
        orch = job.read_manifest(batch)["orchestration"]
        orch["selectedIndexes"] = [2]
        job.update_manifest(batch, orchestration=orch)
    with pytest.raises(ValueError): prepare(batch)
    assert list(directory.parent.iterdir()) == [directory]


@pytest.mark.parametrize("mutation", ["title", "subtitle", "account"])
def test_drift_after_prepare_stops_before_render_or_publish(setup, mutation):
    batch, directory, rows = setup
    child = prepare(batch)["batchId"]
    if mutation == "title": rows[0]["title"] = "新标题"
    if mutation == "subtitle": rows[0]["content"] = "新字幕"
    if mutation == "account": rows[0]["account"] = ["研究院星座号"]
    if mutation in {"round", "frozen"}:
        orch = job.read_manifest(batch)["orchestration"]
        orch["runId" if mutation == "round" else "selectedIndexes"] = "new" if mutation == "round" else [2]
        job.update_manifest(batch, orchestration=orch)
    if mutation == "timeline": write_json(directory / "semantic-source.json", {})
    with pytest.raises(ValueError): single_render.verify(child)


def test_progress_only_writes_exact_record_and_never_batch_mirror(setup, monkeypatch):
    batch, directory, rows = setup
    child = prepare(batch)["batchId"]
    writes = []
    def update(updates, **kwargs):
        writes.extend(updates)
        assert kwargs["batch_id"] == batch
        for field, value in updates[0]["fields"].items():
            rows[0]["productionProgress" if field == feishu_sync.COL_PRODUCTION_PROGRESS else "progressNote"] = value
    monkeypatch.setattr(feishu_sync, "batch_update_record_fields", update)
    monkeypatch.setattr(feishu_sync, "cmd_mirror", lambda *a: pytest.fail("source batch mirror must not change"))
    workflow.reconcile(child)
    assert len(writes) == 1 and writes[0]["record_id"] == "target"
    assert set(writes[0]["fields"]) == {feishu_sync.COL_PRODUCTION_PROGRESS, feishu_sync.COL_PROGRESS_NOTE}
    assert rows[1] == {"index": 3, "recordId": "other", "status": "待选"}


def test_remote_account_accepts_single_select_and_legacy_multi_select(monkeypatch):
    monkeypatch.setattr(feishu_sync, "_target", lambda *a: ("base", "table", {}))
    for account in ("商学院商业号", ["商学院商业号"]):
        monkeypatch.setattr(feishu_sync, "_api", lambda *a, **k: {"items": [
            {"record_id": "target", "fields": {"适用账号": account, "序号": 2}}]})
        assert feishu_sync.fetch_remote_rows()[0]["account"] == ["商学院商业号"]


def test_rejects_two_requests_for_same_unfinished_record(setup):
    batch, directory, rows = setup
    prepare(batch)
    with pytest.raises(ValueError, match="已有未完成"):
        single_render.prepare(batch, "target", "second-request", subtitles_approved=True)


def test_child_timeline_tampering_is_rejected(setup):
    batch, directory, rows = setup
    child = prepare(batch)["batchId"]
    write_json(job.job_dir(child) / "semantic-source.json", {})
    with pytest.raises(ValueError, match="制作任务时间轴"):
        single_render.verify(child)


def test_compiler_failure_and_concurrent_human_edit_do_not_commit(setup, monkeypatch):
    batch, directory, rows = setup
    def change_during_compile(*args):
        rows[0]["content"] = "准备中又改了字幕"
        return [], {}
    monkeypatch.setattr(subtitle_reader, "compile_approved_plan", change_during_compile)
    with pytest.raises(ValueError, match="人工终稿发生变化"):
        prepare(batch)
    assert list(directory.parent.iterdir()) == [directory]
    def fail(*args):
        raise subtitle_reader.SubtitleReadbackError("高光超长")
    monkeypatch.setattr(subtitle_reader, "compile_approved_plan", fail)
    with pytest.raises(render_tasks.ProductionConflict, match="高光超长"):
        prepare(batch)
    assert list(directory.parent.iterdir()) == [directory]


def test_explicit_human_approval_and_live_credentials_are_required(setup, monkeypatch):
    batch, directory, rows = setup
    with pytest.raises(ValueError, match="审核完成授权"):
        single_render.prepare(batch, "target", "req")
    monkeypatch.setattr(config, "feishu_configured", lambda: False)
    with pytest.raises(ValueError, match="必须实时回读"):
        prepare(batch)


@pytest.mark.parametrize("module", ["subtitle_reader", "render"])
def test_production_entrypoints_recheck_human_drift(setup, monkeypatch, module):
    import sys
    from pipeline import render
    batch, directory, rows = setup
    child = prepare(batch)["batchId"]
    rows[0]["content"] = "批准之后修改了字幕"
    monkeypatch.setattr(sys, "argv", [module, "--job", child])
    with pytest.raises(ValueError, match="人工终稿已变化"):
        (subtitle_reader if module == "subtitle_reader" else render).main()
    with pytest.raises(ValueError, match="人工终稿已变化"):
        workflow.next_action(child)


@pytest.mark.parametrize("state", ["paused", "needs_codex"])
def test_stopped_single_job_next_does_not_refetch_or_create_incident(setup, monkeypatch, state):
    batch, directory, rows = setup
    child = prepare(batch)["batchId"]
    orch = job.read_manifest(child)["orchestration"]
    orch["state"] = state
    job.update_manifest(child, orchestration=orch)
    monkeypatch.setattr(feishu_sync, "fetch_remote_rows", lambda *a: pytest.fail("no remote action"))
    assert workflow.next_action(child)["action"] == ("wait_human" if state == "paused" else "incident")
    with pytest.raises(ValueError, match="暂停或异常"):
        single_render.verify(child)


def test_failed_preparation_is_atomic_and_retryable(setup, monkeypatch):
    batch, directory, rows = setup
    original = render_tasks.write_json
    def fail(path, value):
        if path.name == "active-retest.json":
            raise OSError("simulated disk write failure")
        return original(path, value)
    with monkeypatch.context() as patch:
        patch.setattr(render_tasks, "write_json", fail)
        with pytest.raises(OSError): prepare(batch)
    assert list(directory.parent.iterdir()) == [directory]
    assert job.job_dir(prepare(batch)["batchId"]).is_dir()
