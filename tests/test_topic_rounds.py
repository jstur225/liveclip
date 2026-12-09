import copy
import hashlib

import pytest

import pipeline.config as config
import pipeline.core.job as jobs
import pipeline.feishu_sync as feishu
import pipeline.topic_agent as topics
import pipeline.topic_rounds as rounds
import pipeline.workflow as workflow
from pipeline.core.utils import read_json, write_json


def snapshot(directory):
    return {str(path.relative_to(directory)): path.read_bytes()
            for path in directory.rglob("*") if path.is_file()}


@pytest.fixture
def reselection_job(tmp_path, monkeypatch):
    monkeypatch.setattr(jobs, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(jobs, "SOURCE_MANIFEST", tmp_path / "raw.json")
    monkeypatch.setattr(rounds, "feishu_configured", lambda: True)
    manifest = jobs.create_job(str(tmp_path / "source.mov"))
    batch = manifest["batchId"]
    directory = jobs.job_dir(batch)
    rows = []
    for i in range(10):
        text = f"第{i+1}句客户案例体现专业经验，积累客户提高专业能力。"
        rows.append({"text": text, "start_time": i*15000, "end_time": i*15000+4000,
                     "words": [{"text": char, "start_time": i*15000+j*100,
                                "end_time": i*15000+(j+1)*100} for j,char in enumerate(text)]})
    fp = topics.source_fingerprint(rows)
    write_json(directory / "semantic-source.json", {"result": {"utterances": rows}})
    write_json(directory / "transcript.json", rows)
    write_json(directory / "correction-report.json", {"batchId": batch, "appliedCount": 5})
    write_json(directory / "correction-audit-task.json", {"windows": [{"windowId": "W0001"}]})
    write_json(directory / "correction-audit-report.json", {
        "batchId": batch, "dryRun": False, "sourceFingerprintAfter": fp,
        "reviewedWindows": [{"windowId": "W0001", "lexicalReviewComplete": True, "notes": "complete"}]})
    for name in rounds.ROUND_FILES:
        if name.endswith(".json"):
            write_json(directory / name, {"old": name})
        else:
            (directory / name).write_text("old: " + name, encoding="utf-8")
    old_rows = [{"index": 1, "recordId": "human-1", "title": "人工改过的标题",
                 "content": "人工精修内容", "status": "待选", "productionProgress": "待老师选题"}]
    write_json(directory / "feishu-rows.json", {"batchId": batch, "rows": old_rows})
    orch = workflow._orchestration(manifest)
    orch.update({"state": "waiting_topic_review", "processedEventIds": ["old-signal"],
                 "origin": {"materialType": "直播素材｜督导课"}})
    jobs.update_manifest(batch, stage="awaiting_selection", status="ok", orchestration=orch,
                         artifacts={"topics": 8, "titles": 8, "feishuRows": "feishu-rows.json",
                                    "correctionAuditReport": "correction-audit-report.json"})
    remotes = {batch: copy.deepcopy(old_rows)}
    real_fetch = feishu.fetch_remote_rows
    monkeypatch.setattr(feishu, "fetch_remote_rows", lambda b, record_key=None: copy.deepcopy(remotes.get(record_key or rounds.record_batch_key(b), [])))
    return batch, directory, remotes, real_fetch


def test_reselect_normal_published_round_preserves_humans_and_is_idempotent(reselection_job):
    batch, directory, remote, _ = reselection_job
    before = snapshot(directory)
    preview = workflow.reselect(batch, "request-1", "老师要求按现行规则重选", dry_run=True)
    assert preview["ok"] and preview["round"]["number"] == 2
    assert snapshot(directory) == before
    result = workflow.reselect(batch, "request-1", "老师要求按现行规则重选")
    assert result["ok"] and result["remoteRowsPreserved"] == 1
    assert remote[batch][0]["title"] == "人工改过的标题"
    manifest = jobs.read_manifest(batch)
    assert manifest["stage"] == "corrected" and manifest["orchestration"]["state"] == "selecting_topics"
    assert manifest["orchestration"]["processedEventIds"] == ["old-signal"]
    assert manifest["orchestration"]["runId"] != read_json(directory/result["archive"]/"manifest.before.json")["orchestration"]["runId"]
    assert "titles" not in manifest["artifacts"]
    for name in rounds.ROUND_FILES:
        assert not (directory/name).exists()
        assert (directory/result["archive"]/"previous"/name).read_bytes() == before[name]
    for name in ["semantic-source.json", "transcript.json", "correction-report.json", "correction-audit-report.json"]:
        assert (directory/name).read_bytes() == before[name]
    assert read_json(directory/result["archive"]/"remote-rows.json")["rows"] == remote[batch]
    after = snapshot(directory)
    repeated = workflow.reselect(batch, "request-1", "same authorized request")
    assert repeated["duplicate"] is True
    assert snapshot(directory) == after
    assert workflow.next_action(batch)["step"] == "topics"
    workflow.reselect(batch, "request-2", "再做一轮独立选题")
    assert rounds.current_round(jobs.read_manifest(batch))["number"] == 3
    assert len(workflow.rounds(batch)["history"]) == 2
    assert workflow.reselect(batch, "request-1", "retry earlier request")["round"]["number"] == 3


@pytest.mark.parametrize("conflict", ["frozen", "accepted", "produced", "remote_produced", "audit", "incident"])
def test_conflicts_do_not_create_incidents_or_modify_data(reselection_job, conflict):
    batch, directory, remote, _ = reselection_job
    manifest = jobs.read_manifest(batch)
    if conflict == "frozen":
        manifest["orchestration"]["selectedIndexes"] = [1]
    elif conflict == "accepted":
        manifest["orchestration"]["acceptedSignals"] = {"selection_done": {"eventId": "x"}}
    elif conflict == "produced":
        write_json(directory / "render-report.json", {})
    elif conflict == "remote_produced":
        remote[batch][0]["renderedPath"] = "delivered.mp4"
    elif conflict == "audit":
        report = read_json(directory / "correction-audit-report.json")
        report["sourceFingerprintAfter"] = "stale"
        write_json(directory / "correction-audit-report.json", report)
    else:
        manifest["orchestration"]["state"] = "needs_codex"
    write_json(directory / "manifest.json", manifest)
    before = snapshot(directory)
    result = workflow.reselect(batch, "request", "正常重选但存在具体冲突")
    assert not result["ok"] and result["step"] == "reselect_conflict"
    assert snapshot(directory) == before
    assert not (directory/"incidents").exists()


def test_remote_failure_and_concurrent_human_edits_leave_local_round(reselection_job, monkeypatch):
    batch, directory, _, _ = reselection_job
    before = snapshot(directory)
    monkeypatch.setattr(feishu, "fetch_remote_rows", lambda *_: (_ for _ in ()).throw(OSError("offline")))
    assert not workflow.reselect(batch, "request", "正常重选")["ok"]
    assert snapshot(directory) == before
    values = iter([[{"recordId": "x", "title": "before"}], [{"recordId": "x", "title": "edited"}]])
    monkeypatch.setattr(feishu, "fetch_remote_rows", lambda *_,record_key=None: [] if record_key else next(values))
    assert not workflow.reselect(batch, "request", "正常重选")["ok"]
    assert snapshot(directory) == before


@pytest.mark.parametrize("after_commit", [False, True])
def test_interrupted_switch_recovers_with_same_request(reselection_job, monkeypatch, after_commit):
    batch, directory, _, _ = reselection_job
    writer = rounds.write_json
    interrupted = []
    def interrupt(path, value):
        should_interrupt = ((str(path).endswith("reselection.json") and value.get("status") == "committed")
                            if after_commit else (str(path) == str(directory/"manifest.json")))
        if should_interrupt and not interrupted:
            interrupted.append(True)
            raise KeyboardInterrupt("process stopped")
        return writer(path,value)
    monkeypatch.setattr(rounds, "write_json", interrupt)
    with pytest.raises(KeyboardInterrupt):
        workflow.reselect(batch, "request", "测试中断恢复")
    assert (directory / rounds.PENDING).exists()
    assert workflow.next_action(batch)["step"] == "reselect_recovery"
    assert workflow.signal(batch, "selection_done", "late-old")["ignored"]
    result = workflow.reselect(batch, "request", "测试中断恢复")
    assert result["ok"]
    assert rounds.current_round(jobs.read_manifest(batch))["number"] == 2
    assert not (directory / rounds.PENDING).exists()
    assert result["duplicate"] is after_commit


def test_old_round_topic_proposal_is_rejected_even_when_source_is_identical(reselection_job):
    batch, directory, _, _ = reselection_job
    workflow.reselect(batch, "request", "老师授权重选")
    task = topics.prepare_task(batch)
    payload = read_json(directory/topics.PROPOSALS_JSON)
    assert payload["topicRoundKey"] == task["topicRoundKey"] == batch + "__r0002"
    payload.pop("topicRoundKey")
    write_json(directory/topics.PROPOSALS_JSON,payload)
    with pytest.raises(SystemExit, match="当前选题轮次"):
        topics.apply_proposals(batch,dry_run=True)


def test_commit_error_rolls_back_without_incident(reselection_job, monkeypatch):
    batch,directory,_,_=reselection_job
    before=snapshot(directory)
    writer=rounds.write_json
    def fail_commit(path,value):
        if str(path)==str(directory/"manifest.json"):
            raise OSError("cannot commit")
        return writer(path,value)
    monkeypatch.setattr(rounds,"write_json",fail_commit)
    result=workflow.reselect(batch,"request","测试提交失败")
    assert not result["ok"]
    assert all((directory/name).read_bytes()==content for name,content in before.items())
    assert not (directory/rounds.PENDING).exists()
    assert not (directory/"incidents").exists()
    audits=list((directory/"topic-rounds").glob("*/reselection.json"))
    assert read_json(audits[0])["status"]=="rolled_back"


@pytest.mark.parametrize("complete_receipt", [True, False])
def test_record_round_keys_isolate_new_rows_and_preserve_previous_edits(
        reselection_job, monkeypatch, complete_receipt):
    import pipeline.title_agent as titles
    import pipeline.publish_text_policy as policy
    from pipeline.correction_lexicon import build_snapshot
    batch, directory, _, real_fetch = reselection_job
    records = [{"record_id": "old", "fields": {"批次": batch, "序号": 1,
                "标题": "保留人工标题", "内容": "保留人工内容", "状态": "待选", "制作进度": "待老师选题"}}]
    original = copy.deepcopy(records[0])
    def api(method, path, body=None):
        if method == "GET" and "/fields?" in path:
            return {"items": [{"field_name": "适用账号", "type": 3}]}
        if method == "GET":
            return {"items":copy.deepcopy(records)}
        assert "batch_create" in path  # no deletes or overwrites allowed in this path
        created=[]
        for item in body["records"]:
            entry={"record_id":f"new-{len(records)}", "fields":copy.deepcopy(item["fields"])}
            records.append(entry); created.append(entry)
        return {"records": created if complete_receipt else []}
    monkeypatch.setattr(feishu,"_api",api)
    monkeypatch.setattr(feishu,"fetch_remote_rows",real_fetch)
    monkeypatch.setattr(config,"feishu_configured",lambda:True)
    lexicon=build_snapshot([])
    monkeypatch.setattr(titles,"load_publish_lexicon",lambda:lexicon)
    monkeypatch.setattr(policy,"load_publish_lexicon",lambda:lexicon)
    monkeypatch.setattr(titles,"record_job_policy_report",lambda *a,**k:{})
    monkeypatch.setattr(policy,"record_job_policy_report",lambda *a,**k:{})
    result=workflow.reselect(batch,"request","保留旧行的正常重选")
    assert result["ok"]
    topics.prepare_task(batch)
    p=read_json(directory/topics.PROPOSALS_JSON)
    p["proposals"]=[{"topicIndex":1,"startUtteranceIndex":0,"endUtteranceIndex":4,
        "coreViewpoint":"积累客户案例有助于提高专业能力","account":["商学院商业号"],"aiTags":["客户","案例"],
        "keywords":["客户","案例"],"openingReason":"从客户案例直接切入专业积累",
        "closingReason":"用专业能力提升作出明确收束","completenessReason":"完整论点包含专业对象、客户案例和经验积累结论",
        "selectionReason":"具体说明如何通过案例提升专业能力"}]
    write_json(directory/topics.PROPOSALS_JSON,p)
    topics.apply_proposals(batch)
    titles.prepare_task(batch)
    p=read_json(directory/titles.PROPOSALS_JSON)
    from title_method_helpers import method_plan
    p["proposals"]=[{"topicIndex":1,"title":"专业能力来自客户案例","shortTitle":"积累客户案例","formulaId":7,
                      "evidence":"客户案例体现专业经验","reason":"从实践案例揭示专业能力提升的关键来源",
                      "titlePlan":method_plan("客户案例体现专业经验","专业能力来自客户案例")}]
    write_json(directory/titles.PROPOSALS_JSON,p)
    titles.apply_proposals(batch)
    if not complete_receipt:
        with pytest.raises(feishu.FeishuError, match="新增回执缺少完整且唯一的记录 ID"):
            feishu.cmd_push(batch)
        assert jobs.read_manifest(batch)["stage"] == "planned"
        assert not read_json(directory/"feishu-rows.json")["rows"][0].get("recordId")
        assert len(records) == 2 and records[0] == original
        return
    assert feishu.cmd_push(batch)==0
    current=feishu.fetch_remote_rows(batch)
    assert [row["recordId"] for row in current]==["new-1"]
    assert current[0]["recordBatchKey"]==batch+"__r0002"
    assert records[0]==original
    assert records[1]["fields"]["批次"]==batch+"__r0002"
    assert records[1]["fields"]["适用账号"] == "商学院商业号"
    assert current[0]["account"] == ["商学院商业号"]
    assert read_json(directory/"feishu-rows.json")["topicRoundKey"]==batch+"__r0002"


def test_reselect_uses_the_corrected_baseline_for_mother_subtitle_audit(reselection_job):
    from pipeline.subtitle_adjudication import BASELINE, MOTHER_SOURCE, POLICY_KEY

    batch, directory, _, _ = reselection_job
    jobs.update_manifest(batch, isolated_topics={POLICY_KEY: True})
    source = directory / "semantic-source.json"
    baseline = read_json(source)
    write_json(directory / BASELINE, baseline)
    decided = copy.deepcopy(baseline)
    decided["result"]["utterances"][0]["text"] += "。"
    write_json(directory / MOTHER_SOURCE, decided)
    write_json(source, decided)

    result = workflow.reselect(batch, "mother-2", "从母片裁决稿重选")
    assert result["ok"] and result["round"]["number"] == 2
    assert read_json(source) == decided
    assert read_json(directory / BASELINE) == baseline
    assert read_json(directory / MOTHER_SOURCE) == decided
