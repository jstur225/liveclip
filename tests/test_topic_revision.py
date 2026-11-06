import copy
import hashlib
import json

import pytest

import pipeline.core.job as jobs
import pipeline.topic_agent as topics
from pipeline.core.utils import read_json, write_json


@pytest.fixture
def candidate_incident(tmp_path, monkeypatch):
    monkeypatch.setattr(jobs, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(jobs, "SOURCE_MANIFEST", tmp_path / "raw.json")
    manifest = jobs.create_job("source.mov")
    batch = manifest["batchId"]
    directory = jobs.job_dir(batch)
    rows = [{"start_time": i * 15000, "end_time": i * 15000 + 4000,
             "text": f"第{i+1}句客户案例体现专业经验，积累客户提高专业能力。"} for i in range(6)]
    fp = topics.source_fingerprint(rows)
    write_json(directory / "semantic-source.json", {"result": {"utterances": rows}})
    write_json(directory / topics.TASK_JSON, {"batchId": batch, "sourceFingerprint": fp})
    proposal = {"topicIndex": 1, "startUtteranceIndex": 0, "endUtteranceIndex": 3,
                "coreViewpoint": "积累客户案例才能提高专业能力", "account": ["商学院商业号"],
                "aiTags": ["客户", "专业"], "keywords": ["客户", "专业"],
                "openingReason": "从客户案例直接引入专业经验", "closingReason": "以专业能力提升作结",
                "completenessReason": "独立论点包含对象、核心意思及完整展开收束",
                "selectionReason": "有具体实践方式及专业积累价值"}
    payload = {"batchId": batch, "sourceFingerprint": fp, "proposals": [proposal]}
    write_json(directory / topics.PROPOSALS_JSON, payload)
    # Surface quality is unrelated to this revision transaction test.
    monkeypatch.setattr(topics, "_surface_quality_or_exit", lambda *_: {})
    jobs.update_manifest(batch, stage="corrected")
    topics.apply_proposals(batch)
    incident = "inc-test-topics"
    orchestration = {"state": "needs_codex", "incidentId": incident, "runId": "run-1"}
    jobs.update_manifest(batch, status="failed", error="semantic review failed", orchestration=orchestration)
    write_json(directory / "incidents" / incident / "incident.json", {
        "batchId": batch, "incidentId": incident, "runId": "run-1", "failedStep": "topics"})
    for name in ["title-task.json", "title-proposals.json"]:
        write_json(directory / name, {"proposals": []})
    (directory / "title-task.md").write_text("stale title task", encoding="utf-8")
    jobs.update_manifest(batch, artifacts={"titleTask": "title-task.json"})
    revised = copy.deepcopy(payload)
    revised["proposals"][0]["endUtteranceIndex"] = 4
    proposal_path = tmp_path / "revision.json"
    write_json(proposal_path, revised)
    return batch, directory, proposal_path, {
        "incident_id": incident, "expected_candidates_sha256": hashlib.sha256(
            (directory / topics.CANDIDATES_JSON).read_bytes()).hexdigest(),
        "reason": "复核连续语境后扩充候选结尾以保留完整收束"}


def file_bytes(directory):
    return {str(path.relative_to(directory)): path.read_bytes()
            for path in directory.rglob("*") if path.is_file()}


def test_revision_dry_run_is_read_only_and_apply_keeps_incident(candidate_incident):
    batch, directory, path, options = candidate_incident
    before = file_bytes(directory)
    preview = topics.revise_proposals(batch, str(path), dry_run=True, **options)
    assert preview["candidates"][0]["endUtteranceIndex"] == 4
    assert file_bytes(directory) == before
    report = topics.revise_proposals(batch, str(path), **options)
    assert report["applied"] is True
    archive = directory / report["archive"]
    assert (archive / topics.CANDIDATES_JSON).read_bytes() == before[topics.CANDIDATES_JSON]
    assert (archive / topics.PROPOSALS_JSON).read_bytes() == before[topics.PROPOSALS_JSON]
    assert not (directory / "title-task.json").exists()
    assert not (directory / "title-proposals.json").exists()
    manifest = jobs.read_manifest(batch)
    assert manifest["stage"] == "topic_candidates"
    assert manifest["status"] == "failed" and manifest["error"] == "semantic review failed"
    assert manifest["orchestration"]["state"] == "needs_codex"
    assert manifest["artifacts"]["titleTask"] is None
    assert read_json(directory / topics.CANDIDATES_JSON)["candidates"] == preview["candidates"]


@pytest.mark.parametrize("case", ["stage", "incident", "hash", "source", "draft", "published", "baseline", "invalid"])
def test_revision_rejects_without_mutation(candidate_incident, case):
    batch, directory, path, options = candidate_incident
    if case == "stage":
        jobs.update_manifest(batch, stage="planned")
    elif case == "incident":
        options["incident_id"] = "inc-wrong"
    elif case == "hash":
        options["expected_candidates_sha256"] = "stale"
    elif case == "source":
        source = read_json(directory / "semantic-source.json")
        source["result"]["utterances"][0]["text"] += "变化"
        write_json(directory / "semantic-source.json", source)
    elif case == "draft":
        write_json(directory / "title-proposals.json", {"proposals": [{"title": "draft"}]})
    elif case == "published":
        write_json(directory / "feishu-rows.json", {"rows": []})
    elif case == "baseline":
        write_json(directory / topics.PROPOSALS_JSON, read_json(path))
    elif case == "invalid":
        revised = read_json(path)
        revised["proposals"][0]["endUtteranceIndex"] = 1  # under 40 seconds
        write_json(path, revised)
    before = file_bytes(directory)
    with pytest.raises((SystemExit, topics.TopicProposalError)):
        topics.revise_proposals(batch, str(path), **options)
    assert file_bytes(directory) == before


def test_revision_write_failure_restores_all_originals(candidate_incident, monkeypatch):
    batch, directory, path, options = candidate_incident
    before = file_bytes(directory)
    monkeypatch.setattr(topics, "update_manifest", lambda *a, **kw: (_ for _ in ()).throw(OSError("disk failure")))
    with pytest.raises(OSError, match="disk failure"):
        topics.revise_proposals(batch, str(path), **options)
    after = file_bytes(directory)
    assert all(after[name] == content for name, content in before.items())
    audits = list((directory / "topic-revisions").glob("*/revision-report.json"))
    assert len(audits) == 1
    assert read_json(audits[0])["rolledBack"] is True
