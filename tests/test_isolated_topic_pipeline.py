import json
import sys

import pytest

import pipeline.config as config
import pipeline.core.job as jobs
import pipeline.isolated_agent as transport
import pipeline.isolated_topics as producer
import pipeline.topic_agent as topics
import pipeline.topic_review as review
import pipeline.title_agent as titles
import pipeline.workflow as workflow
from pipeline.correction_lexicon import build_snapshot
from pipeline.core.utils import read_json, write_json


def source(count=8, step=15000):
    rows = []
    for i in range(count):
        text = f"团队分工与成交方法第{i + 1}步需要明确执行责任。"
        rows.append({"start_time": i * step, "end_time": i * step + 4000, "text": text,
            "words": [{"text": char, "start_time": i * step + int(4000 * j / len(text)),
                       "end_time": i * step + int(4000 * (j + 1) / len(text))}
                      for j, char in enumerate(text)]})
    return rows


def candidate(index=1, start=0, end=3):
    return {"topicIndex": index, "startUtteranceIndex": start, "endUtteranceIndex": end,
        "coreViewpoint": "团队分工需要明确执行责任", "account": ["商学院商业号"],
        "aiTags": ["团队管理", "成交方法"], "keywords": ["团队分工", "成交方法"],
        "openingReason": "从明确的团队问题开始表达", "closingReason": "把执行责任的办法说明完毕",
        "completenessReason": "独立分点说明团队对象和执行办法，不依赖其他分点也能理解",
        "selectionReason": "提供目标受众可以采用的分工办法", "hook": None}


def receipt(session, result):
    return {"sessionId": session, "executionPolicy": "fresh-hermes-no-tools-v1", "result": result}


def judgment(material, **overrides):
    row = material["body"][0]
    evidence = [{"index": row["index"], "quote": "团队分工"}]
    result = {"complete": True, "faithful": True, "needsHuman": False, "repairable": False,
        "summary": "目标受众能独立理解且获得执行办法", "evidence": evidence,
        "dimensions": {name: {"level": "medium", "reason": "目标受众能据此明确团队执行责任",
                               "evidence": evidence} for name in review.DIMENSIONS}}
    result.update(overrides)
    return result


@pytest.fixture
def batch(tmp_path, monkeypatch):
    monkeypatch.setattr(jobs, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(jobs, "SOURCE_MANIFEST", tmp_path / "sources.json")
    monkeypatch.setattr(config, "FEISHU_TABLE_ID", "tbl_offline_test")
    monkeypatch.setattr(config, "FEISHU_CHEN_ANYI_TABLE_ID", "tbl_offline_test")
    monkeypatch.setattr(workflow, "feishu_configured", lambda: False)
    monkeypatch.setattr(workflow, "_validate_transcription_duration", lambda *_: None)
    media = tmp_path / "source.mp4"
    media.write_bytes(b"offline-source")
    manifest = jobs.create_job(str(media))
    batch_id = manifest["batchId"]
    jobs.update_manifest(batch_id, stage="corrected", isolated_topics=dict(producer.POLICY))
    directory = jobs.job_dir(batch_id)
    write_json(directory / "semantic-source.json", {"result": {"utterances": source()}})
    write_json(directory / "correction-audit-report.json", {"appliedCount": 0})
    return batch_id, directory


def generate(batch):
    batch_id, _ = batch
    return producer.run(batch_id, execute=lambda *_: receipt("producer-1", {"proposals": [candidate()]}))


def test_source_windows_preserve_every_allowed_clip_across_boundaries():
    rows = source(160)
    windows = producer.source_windows(rows, max_bytes=9000)
    assert len(windows) > 1
    assert windows[0][0] == 0 and windows[-1][1] == len(rows) - 1
    for start in range(len(rows)):
        for end in range(start, len(rows)):
            if rows[end]["end_time"] - rows[start]["start_time"] <= 600000:
                assert any(a <= start <= end <= b for a, b in windows)


def test_budget_cannot_silently_cut_whole_story():
    with pytest.raises(transport.IsolatedAgentError, match="600秒重叠"):
        producer.source_windows(source(160), max_bytes=2000)


def test_generated_review_is_blind_and_automatically_scheduled(batch):
    batch_id, directory = batch
    assert workflow.next_action(batch_id)["step"] == "isolated_topics"
    generate(batch)
    action = workflow.next_action(batch_id)
    assert action["action"] == "command" and action["step"] == "topic_review"
    inputs = []

    def execute(_, task_id, instructions, material):
        inputs.append(material)
        assert "completenessReason" not in json.dumps(material)
        assert "selectionReason" not in json.dumps(material)
        assert "coreViewpoint" not in material
        return receipt("reviewer-1", judgment(material))

    report = review.run(batch_id, execute=execute)
    assert len(inputs) == 1
    assert report["counts"] == {"pass": 1, "reject": 0, "needs_human": 0}
    assert workflow.next_action(batch_id)["step"] == "titles"
    assert review.load_report(batch_id)["approvedCandidates"][0]["topicIndex"] == 1


def test_reviewer_cannot_reuse_producer_session(batch):
    generate(batch)
    with pytest.raises(transport.IsolatedAgentError, match="复用了会话"):
        review.run(batch[0], execute=lambda _, task, prompt, material:
                   receipt("producer-1", judgment(material)))
    assert not (batch[1] / review.REPORT_JSON).exists()


def test_unknown_core_dimension_is_not_automatically_passed(batch):
    generate(batch)

    def execute(_, task, prompt, material):
        result = judgment(material)
        result["dimensions"]["opening"] = {"level": "unknown", "reason": "实际开头指代不清", "evidence": []}
        return receipt("reviewer-1", result)

    report = review.run(batch[0], execute=execute)
    assert report["counts"]["needs_human"] == 1
    action = workflow.next_action(batch[0])
    assert action["action"] == "wait_human" and action["step"] == "topic_review_exception"
    with pytest.raises(SystemExit, match="没有独立审核通过"):
        titles.prepare_task(batch[0])
    with pytest.raises(SystemExit, match="没有独立审核通过"):
        titles.apply_proposals(batch[0])


def test_fabricated_evidence_is_rejected(batch):
    generate(batch)

    def execute(_, task, prompt, material):
        result = judgment(material)
        result["dimensions"]["payoff"]["evidence"] = [{"index": 0, "quote": "原文没有这句话"}]
        return receipt("reviewer-1", result)

    with pytest.raises(transport.IsolatedAgentError, match="原文连续引语"):
        review.run(batch[0], execute=execute)


def test_repair_and_rereview_use_new_sessions_and_stop_after_one_round(batch):
    generate(batch)
    calls = []

    def execute(_, task, prompt, material):
        calls.append(task)
        if task.startswith("repair-"):
            return receipt("repairer-1", {"proposals": [candidate(end=4)]})
        if task.startswith("rereview-"):
            return receipt("reviewer-2", judgment(material))
        return receipt("reviewer-1", judgment(material, complete=False, repairable=True,
            repairInstruction="把连续的下一句结论纳入片段"))

    report = review.run(batch[0], execute=execute)
    assert calls == ["review-0001", "repair-0001", "rereview-0001"]
    assert report["approvedCandidates"][0]["endUtteranceIndex"] == 4
    assert report["items"][0]["sessionIds"] == ["reviewer-1", "repairer-1", "reviewer-2"]


def test_input_change_invalidates_review(batch):
    generate(batch)
    review.run(batch[0], execute=lambda _, task, prompt, material: receipt("reviewer-1", judgment(material)))
    path = batch[1] / topics.CANDIDATES_JSON
    payload = read_json(path)
    payload["candidates"][0]["endUtteranceIndex"] = 4
    write_json(path, payload)
    with pytest.raises(transport.IsolatedAgentError, match="指纹不匹配"):
        review.load_report(batch[0])


def test_one_hundred_candidates_are_reviewed_in_bounded_independent_tasks(batch):
    batch_id, directory = batch
    rows = source(400)
    write_json(directory / "semantic-source.json", {"result": {"utterances": rows}})
    task = topics.prepare_task(batch_id)
    proposals = [candidate(index=i + 1, start=4 * i, end=4 * i + 3) for i in range(100)]
    write_json(directory / topics.PROPOSALS_JSON, {"batchId": batch_id,
        "sourceFingerprint": task["sourceFingerprint"], "proposals": proposals})
    checked = topics.apply_proposals(batch_id)["candidates"]
    write_json(directory / producer.AUDIT_JSON, {"batchId": batch_id,
        "sourceFingerprint": task["sourceFingerprint"], "candidatesFingerprint": transport.fingerprint(checked),
        "generationSessionIds": ["producer-1"]})
    calls = []

    def execute(_, task_id, prompt, material):
        calls.append(task_id)
        assert len(material["body"]) == 4
        assert len(material["context"]) <= 6
        return receipt("session-" + task_id, judgment(material))

    report = review.run(batch_id, execute=execute)
    assert len(calls) == len(set(calls)) == 100
    assert report["counts"]["pass"] == 100
    assert len(review.load_report(batch_id)["approvedCandidates"]) == 100


def test_interrupted_review_does_not_advance_or_create_partial_pass_report(batch):
    generate(batch)

    def execute(*_):
        raise transport.IsolatedAgentError("simulated timeout")

    with pytest.raises(transport.IsolatedAgentError, match="timeout"):
        review.run(batch[0], execute=execute)
    assert jobs.read_manifest(batch[0])["stage"] == "topic_candidates"
    assert not (batch[1] / review.REPORT_JSON).exists()
    assert workflow.next_action(batch[0])["step"] == "topic_review"


def test_reviewed_plan_push_and_freeze_need_no_human_selection(batch, monkeypatch):
    batch_id, directory = batch
    generate(batch)
    review.run(batch_id, execute=lambda _, task, prompt, material: receipt("reviewer-1", judgment(material)))
    lexicon = build_snapshot([], fetched_at="test")
    monkeypatch.setattr(titles, "load_publish_lexicon", lambda: lexicon)
    monkeypatch.setattr(titles, "record_job_policy_report", lambda *_, **__: {})
    titles.prepare_task(batch_id)
    payload = read_json(directory / titles.PROPOSALS_JSON)
    payload["proposals"] = [{"topicIndex": 1, "title": "团队分工的执行关键", "shortTitle": "团队执行关键",
        "formulaId": 7, "evidence": "团队分工", "reason": "正文指出团队分工落实到执行责任的关键"}]
    write_json(directory / titles.PROPOSALS_JSON, payload)
    titles.apply_proposals(batch_id)
    review.require_plan_review(batch_id)
    assert workflow.next_action(batch_id)["step"] == "push_feishu"
    rows = read_json(directory / "feishu-rows.json")["rows"]
    assert rows[0]["status"] == "选中"
    jobs.update_manifest(batch_id, stage="awaiting_selection")
    action = workflow.next_action(batch_id)
    assert action["action"] == "command" and action["step"] == "auto_selection"
    workflow.signal(batch_id, "selection_done", "isolated-review-auto-selection")
    assert jobs.read_manifest(batch_id)["orchestration"]["selectedIndexes"] == [1]
    assert workflow.next_action(batch_id)["waitingFor"] == "human_editor"
    rows[0]["highlightContent"] = "换成未审核的开头"
    write_json(directory / "feishu-rows.json", {"rows": rows})
    with pytest.raises(transport.IsolatedAgentError, match="审核版本不一致"):
        review.require_plan_review(batch_id)


def test_legacy_job_is_not_opted_into_new_execution(batch):
    batch_id, _ = batch
    jobs.update_manifest(batch_id, isolated_topics=None)
    assert workflow.next_action(batch_id)["step"] == "topics"


def test_unsupported_isolated_policy_cannot_fall_back_to_self_review(batch):
    jobs.update_manifest(batch[0], isolated_topics={"version": 999, "enabled": True})
    with pytest.raises(transport.IsolatedAgentError, match="禁止回退"):
        workflow.next_action(batch[0])


def test_only_new_ingest_snapshots_enabled_policy(tmp_path, monkeypatch):
    monkeypatch.setattr(jobs, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(jobs, "SOURCE_MANIFEST", tmp_path / "sources.json")
    monkeypatch.setattr(config, "FEISHU_TABLE_ID", "tbl_offline_test")
    monkeypatch.setattr(config, "FEISHU_CHEN_ANYI_TABLE_ID", "tbl_offline_test")
    monkeypatch.setenv("LIVECLIP_ISOLATED_TOPICS_ENABLED", "true")
    media = tmp_path / "ingest.mp4"
    media.write_bytes(b"source")
    result = workflow.ingest(str(media))
    assert producer.enabled(jobs.read_manifest(result["batchId"]))


def test_task_rejects_oversize_input_before_starting_process(tmp_path):
    with pytest.raises(transport.IsolatedAgentError, match="输入超过"):
        transport.run_task(tmp_path, "review-1", "规则", {"text": "长" * 100}, max_input_bytes=30)


def test_running_task_cannot_be_submitted_twice(tmp_path):
    folder = tmp_path / "isolated-tasks"
    folder.mkdir()
    (folder / "review-1.lock").write_text("running", encoding="utf-8")
    with pytest.raises(transport.IsolatedAgentError, match="不能重复提交"):
        transport.run_task(tmp_path, "review-1", "规则", {"body": "原文"})


def test_worker_process_transport_is_fresh_and_resumable(tmp_path, monkeypatch):
    # A small local Hermes-compatible fixture exercises the real subprocess worker,
    # including isolation flags and JSON stdout; it does not call an external model.
    repo = tmp_path / "hermes"
    for name in ("hermes_cli", "agent"):
        (repo / name).mkdir(parents=True)
        (repo / name / "__init__.py").write_text("", encoding="utf-8")
    (repo / "hermes_cli" / "env_loader.py").write_text("def load_hermes_dotenv(): pass\n", encoding="utf-8")
    (repo / "hermes_cli" / "runtime_provider.py").write_text(
        "def _get_model_config(): return {'default': 'offline-fixture'}\n"
        "def resolve_runtime_provider(**kw): return {'provider': 'offline'}\n", encoding="utf-8")
    (repo / "agent" / "delegation_context.py").write_text(
        "from contextlib import nullcontext\ndef delegated_child_context(): return nullcontext()\n", encoding="utf-8")
    (repo / "run_agent.py").write_text('''import json
class AIAgent:
    def __init__(self, **kw):
        assert kw['enabled_toolsets'] == []
        assert kw['skip_context_files'] and kw['skip_memory'] and kw['skip_background_review']
        assert kw['prefill_messages'] is None and kw['parent_session_id'] is None
        self.session_id = kw['session_id']
        self.tools = []
    def run_conversation(self, user_message, conversation_history):
        assert conversation_history is None
        print('framework noise must not corrupt the protocol')
        return {'final_response': json.dumps({'received': json.loads(user_message)})}
''', encoding="utf-8")
    monkeypatch.setenv("LIVECLIP_HERMES_REPO", str(repo))
    monkeypatch.setenv("LIVECLIP_HERMES_PYTHON", sys.executable)
    first = transport.run_task(tmp_path, "review-1", "规则", {"body": "原文"})
    assert first["result"]["received"] == {"body": "原文"}
    cached = transport.run_task(tmp_path, "review-1", "规则", {"body": "原文"})
    assert cached == first
    second = transport.run_task(tmp_path, "review-2", "规则", {"body": "原文"})
    assert second["sessionId"] != first["sessionId"] and second["pid"] != first["pid"]
    changed = transport.run_task(tmp_path, "review-1", "新规则", {"body": "原文"})
    assert changed["sessionId"] != first["sessionId"]
