"""Run from staged tests with the LiveClip production fixture and no network."""
import pytest
from test_render_tasks import production, prepare
from pipeline import feishu_sync, workflow, production_events as pe
from pipeline.core import job
from pipeline.core.utils import read_json


def test_partial_write_and_replay(production):
    batch, _, rows, writes, reads = production
    child = prepare(batch, ["r1", "r3"], "req")["batchId"]
    binding = job.read_manifest(child)["renderTask"]
    rows[0]["renderedPath"] = "D:/out/1.mp4"
    rows[2]["renderedPath"] = "D:/out/old.mp4"
    for _ in range(2):
        feishu_sync.write_rendered_paths(batch, [
            {"index": i, "recordId": f"r{i}", "path": f"D:/out/{i}.mp4"} for i in [1, 3]
        ], record_key=binding["sourceRoundKey"], expected_fingerprint=binding["readbackFingerprint"])
    assert [w["record_id"] for w in writes] == ["r3"]
    assert rows[1]["renderedPath"] == ""


def test_step_dedup_and_recovery(production):
    batch, _, _, _, _ = production
    child = prepare(batch, ["r1"], "req")["batchId"]
    path = job.job_dir(child)/"production-step.json"
    with pytest.raises(ValueError):
        with pe.progress(child, "subtitle_readback") as ev:
            assert read_json(path)["status"] == "running"
            assert workflow.next_action(child)["step"] == "step_locked"
            with pytest.raises(workflow.WorkflowLocked):
                with pe.progress(child, "subtitle_readback"):
                    pytest.fail("duplicated")
            s = "[00:08:02] 保险公司\n[00:08:05] 保险团队"
            ev["issues"] = pe.issue_details([dict(before=s, recordId="r1", field="内容", matches=[
                dict(sourceStart=start, recognizedTerm="保险", correctedTerm="保xian")
                for start in [s.index("保险"), s.rindex("保险")]])])
            raise ValueError("blocked")
    data = read_json(path)
    assert data["status"] == "blocked"
    assert [i["at"] for i in data["issues"]["r1"]] == ["00:08:02", "00:08:05"]
    assert "保险公司" not in path.read_text("utf8")
    with pe.progress(child, "subtitle_readback"):
        pass
    assert read_json(path)["status"] == "success" and "issues" not in read_json(path)


def test_no_write_dryrun(production):
    batch, _, _, _, _ = production
    child = prepare(batch, ["r1"], "req")["batchId"]
    with pe.progress(child, "subtitle_readback", False):
        assert not (job.job_dir(child)/".production-step.lock").exists()
    assert not (job.job_dir(child)/"production-step.json").exists()


def test_driver_isolates_failure_dedup_and_paused_jobs(production, monkeypatch):
    from pipeline import drive_ready as driver
    batch, _, rows, writes, reads = production
    first, second, third = [prepare(batch, [f"r{i}"], f"req{i}")["batchId"] for i in (1, 2, 3)]
    rows[0]["content"] += "人工变更"
    paused = job.read_manifest(third)["orchestration"]
    paused["state"] = "paused"
    job.update_manifest(third, orchestration=paused)
    calls = []
    def fake(argv, child, step):
        calls.append((child, step))
        if step == "speech_activity":
            state = job.read_manifest(child)["orchestration"]
            state["state"] = "completed"
            job.update_manifest(child, orchestration=state)
    monkeypatch.setattr(driver, "invoke", fake)
    results = driver.drive_ready([first, second, second, third])
    assert [r["state"] for r in results["items"]] == ["blocked", "completed", "paused"], results
    assert calls == [(second, "speech_activity"), (second, "reconcile")]
    driver.drive_ready([first, second, third])
    assert len(calls) == 2
    assert not writes


def test_driver_checks_lock_and_decision_boundary(production, monkeypatch):
    from pipeline import drive_ready as driver
    batch, _, rows, writes, reads = production
    child = prepare(batch, ["r1"], "req")["batchId"]
    with workflow.workflow_lock(child, lock_name=".render.lock"):
        assert driver.drive(child)["state"] == "locked"
    job.update_manifest(child, stage="subtitle_approved")
    assert driver.drive(child)["action"] == "agent_task"
    assert driver.drive_ready(["../escape"])["ok"] is False
    assert not writes
