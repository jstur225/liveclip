import json

import pytest

import pipeline.config as config
import pipeline.core.job as job_state
import pipeline.cover_selector as selector
from pipeline.core.utils import read_json, write_json


@pytest.fixture
def rendered_job(tmp_path, monkeypatch):
    jobs = tmp_path / "jobs"
    source = tmp_path / "source.mp4"
    source.write_bytes(b"video")
    monkeypatch.setattr(job_state, "JOBS_DIR", jobs)
    monkeypatch.setattr(job_state, "SOURCE_MANIFEST", tmp_path / "source-manifest.json")
    manifest = job_state.create_job(str(source))
    batch_id = manifest["batchId"]
    job_state.update_manifest(batch_id, stage="rendered")
    directory = job_state.job_dir(batch_id)
    write_json(directory / "subtitle-approved-plan.json", [{
        "index": 1, "title": "安逸竟然是诗经里的词", "account": ["研究院星座号"],
        "coreViewpoint": "安逸有古老出处", "content": "[00:00:01] 安逸这个词来自诗经",
    }])
    return batch_id, directory


def _proposal(task, template="SH-01", confidence=0.9):
    return {
        "batchId": task["batchId"], "sourceFingerprint": task["sourceFingerprint"],
        "items": [{"index": 1, "template": template, "confidence": confidence,
                   "evidence": "安逸有古老出处", "reason": "知识解释适合社交知识模板"}],
    }


def test_selector_allows_only_approved_cp_or_sh(rendered_job):
    batch_id, directory = rendered_job
    task = selector.prepare_task(batch_id)
    write_json(directory / selector.PROPOSALS_JSON, _proposal(task))
    result = selector.apply_proposals(batch_id)
    assert result["needsController"] is False
    assert read_json(directory / selector.PRODUCTION_TASK_JSON)["items"][0]["template"] == "SH-01"


def test_selector_rejects_bg_and_waits_on_low_confidence(rendered_job):
    batch_id, directory = rendered_job
    task = selector.prepare_task(batch_id)
    write_json(directory / selector.PROPOSALS_JSON, _proposal(task, "BG-01"))
    with pytest.raises(selector.CoverSelectionError, match="只能 CP-01/SH-01"):
        selector.apply_proposals(batch_id)
    write_json(directory / selector.PROPOSALS_JSON, _proposal(task, "CP-01", 0.7))
    result = selector.apply_proposals(batch_id)
    assert result["needsController"] is True
    confirmed = selector.confirm_choices(batch_id, ["D1=SH-01"])
    assert confirmed["needsController"] is False
    assert confirmed["items"][0]["confidence"] == 1.0


def test_finalize_requires_every_cover_output(rendered_job):
    batch_id, directory = rendered_job
    task = selector.prepare_task(batch_id)
    write_json(directory / selector.PROPOSALS_JSON, _proposal(task))
    selector.apply_proposals(batch_id)
    with pytest.raises(selector.CoverSelectionError, match="缺少封面输出"):
        selector.finalize(batch_id)
    (directory / "covers").mkdir()
    (directory / "covers" / "D1.png").write_bytes(b"png")
    report = selector.finalize(batch_id)
    assert report["items"][0]["sha256"]
    assert job_state.read_manifest(batch_id)["stage"] == "cover_generated"


def test_paid_cover_requires_persisted_task_id(rendered_job):
    batch_id, directory = rendered_job
    task = selector.prepare_task(batch_id)
    write_json(directory / selector.PROPOSALS_JSON, _proposal(task, "CP-01"))
    selector.apply_proposals(batch_id)
    (directory / "covers").mkdir()
    (directory / "covers" / "D1.png").write_bytes(b"png")
    with pytest.raises(selector.CoverSelectionError, match="task-id"):
        selector.finalize(batch_id)
    production = read_json(directory / selector.PRODUCTION_TASK_JSON)
    production["items"][0]["taskId"] = "imgtask-1"
    write_json(directory / selector.PRODUCTION_TASK_JSON, production)
    assert selector.finalize(batch_id)["items"][0]["taskId"] == "imgtask-1"
