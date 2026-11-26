"""Actual execution-adapter boundary is mocked; decisions still enter via worker receipts."""
import copy
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from pipeline import isolated_agent as isolated
from pipeline import review_draft as d
from pipeline import review_draft_subtitles as c
from pipeline import review_draft_subtitle_agent as agent
from pipeline.core.utils import read_json, write_json


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    source = [{"start_time": 0, "end_time": 1000, "text": "嗯，就是这个。"},
              {"start_time": 1000, "end_time": 2000, "text": "然后客户预算是一万元。"},
              {"start_time": 2000, "end_time": 3000, "text": "公屏扣个一。"}]
    records = {}
    for number in (1, 2):
        records[f"rec{number}"] = {"record_id": f"rec{number}", "fields": {"序号": number, "批次": "batch",
            "标题": f"D{number}｜客户预算", "内容": "\n".join(f"[00:00:0{u}] {x['text']}" for u, x in enumerate(source)),
            "U编号区间": "U0000 - U0002", "适用账号": "商学院商业号", "AI审核结论": "通过",
            "状态": "待选", "高光片段": "不需要高光"}}
    write_json(tmp_path / "semantic-source.json", {"result": {"utterances": source}})
    monkeypatch.setattr(c, "job_dir", lambda *args: tmp_path)
    monkeypatch.setattr(agent, "job_dir", lambda *args: tmp_path)
    monkeypatch.setattr(d, "job_dir", lambda *args: tmp_path)
    monkeypatch.setattr(c, "read_manifest", lambda *args: {})
    monkeypatch.setattr(c, "source_identity", lambda *args: {"semanticSha256": "original", "video": "original.mp4"})
    monkeypatch.setattr(d, "inventory", lambda batch, review=None, record_ids=None: (
        [d.view(copy.deepcopy(rec)) for rid, rec in records.items() if not record_ids or rid in record_ids], "review"))
    monkeypatch.setattr(d.f, "_target", lambda *args: ("base", "table", {}))
    monkeypatch.setattr(d.f, "_selection_fields", lambda *args: [{"field_name": c.FIELD, "type": 1}])
    writes = []

    def api(method, path, body=None):
        rid = path.rsplit("/", 1)[-1]
        if method == "PUT":
            assert set(body["fields"]) == {c.FIELD}
            writes.append((rid, body))
            records[rid]["fields"].update(body["fields"])
        return {"record": copy.deepcopy(records[rid])}

    monkeypatch.setattr(d.f, "_api", api)
    hermes = tmp_path / "hermes"
    hermes.mkdir()
    (hermes / "run_agent.py").write_text("# existence-only fixture; subprocess boundary is mocked", encoding="utf-8")
    monkeypatch.setenv("LIVECLIP_HERMES_REPO", str(hermes))
    monkeypatch.setenv("LIVECLIP_HERMES_PYTHON", sys.executable)
    calls, options = [], {"same_pid": False, "diagnostics": True, "bad_result": False}

    def process(command, **kwargs):
        request = json.loads(kwargs["input"])
        material = request["material"]
        calls.append(request)
        assert Path(kwargs["cwd"]) != tmp_path
        decisions = []
        for u in material["targetUtteranceIndexes"]:
            decision = {"utteranceIndex": u, "decision": "keep"}
            if u in (0, 2):
                decision.update(decision="remove", category="pure_filler" if u == 0 else "chat_interaction",
                                reason="本句没有正文事实，仅直播口水互动")
            decisions.append(decision)
        result = {"index": material["index"], "recordId": material["recordId"],
                  "evidenceFingerprint": material["evidenceFingerprint"], "decisions": decisions}
        if options["bad_result"]:
            result["decisions"] = []
        pid = os.getpid() if options["same_pid"] else os.getpid() + 10000 + len(calls)
        receipt = {"sessionId": request["sessionId"], "inputFingerprint": request["inputFingerprint"],
                   "executionPolicy": "fresh-hermes-no-tools-v1", "pid": pid,
                   "model": "fixture-model", "provider": "fixture-provider", "result": result}
        if options["diagnostics"]:
            write_json(Path(request["diagnosticDirectory"]) / f"{request['sessionId']}-stage.json",
                       {"sessionId": request["sessionId"], "pid": pid, "stage": "parse_model_result"})
        return SimpleNamespace(returncode=0, stdout=json.dumps(receipt, ensure_ascii=False), stderr="")

    monkeypatch.setattr(isolated.subprocess, "run", process)
    return SimpleNamespace(path=tmp_path, source=source, records=records, writes=writes, calls=calls, options=options)


def test_apply_rejects_handwritten_proposals_or_success_boolean(runtime):
    task = c.prepare("batch", record_ids=["rec1"])
    item = task["items"][0]
    proposal = read_json(runtime.path / c.PROPOSALS)
    proposal["items"] = [{"index": item["index"], "recordId": item["recordId"],
        "evidenceFingerprint": item["evidenceFingerprint"],
        "decisions": [{"utteranceIndex": u, "decision": "keep"} for u in (0, 1, 2)]}]
    proposal["independentAgentSucceeded"] = True
    write_json(runtime.path / c.PROPOSALS, proposal)
    with pytest.raises(isolated.IsolatedAgentError, match="独立子Agent执行"):
        c.apply("batch", publish=True)
    assert not runtime.writes and not (runtime.path / c.PLAN).exists()


def test_child_execution_is_required_and_field_publish_does_not_stale_input(runtime):
    task = c.prepare("batch", record_ids=["rec1"])
    report = agent.run("batch")
    assert len(runtime.calls) == 1
    assert report["executions"][0]["pid"] != os.getpid()
    assert runtime.calls[0]["sessionId"].startswith("liveclip-")
    assert len(runtime.calls[0]["material"]["wholeClip"]) == 3
    c.apply("batch", publish=True)
    assert runtime.records["rec1"]["fields"][c.FIELD] == "[00:00:01] 然后客户预算是一万元。"
    assert runtime.records["rec1"]["fields"]["内容"].startswith("[00:00:00] 嗯")
    rows = d.inventory("batch", None, ["rec1"])[0]
    loaded = c.load("batch", rows, runtime.source)
    assert loaded["rec1"]["agentExecutionFingerprint"] == report["executionFingerprint"]
    # Same current raw text; only the owned draft field changed on publish.
    agent.run("batch")
    assert len(runtime.calls) == 1  # bounded resumable execution, not another paid call


@pytest.mark.parametrize("failure", ["same_pid", "diagnostics"])
def test_missing_worker_provenance_never_falls_back_to_parent(runtime, failure):
    c.prepare("batch", record_ids=["rec1"])
    runtime.options[failure] = failure == "same_pid"
    with pytest.raises(isolated.IsolatedAgentError, match="独立"):
        agent.run("batch")
    assert not runtime.writes and not (runtime.path / c.PLAN).exists()


def test_tampering_with_model_decisions_or_raw_receipt_is_rejected(runtime):
    task = c.prepare("batch", record_ids=["rec1"])
    agent.run("batch")
    proposal = read_json(runtime.path / c.PROPOSALS)
    proposal["items"][0]["decisions"][0] = {"utteranceIndex": 0, "decision": "keep"}
    write_json(runtime.path / c.PROPOSALS, proposal)
    with pytest.raises(isolated.IsolatedAgentError, match="不一致"):
        c.apply("batch")
    agent.run("batch")
    scope = runtime.path / agent.DIRECTORY / task["taskFingerprint"][:20]
    report = read_json(scope / agent.EXECUTION)
    receipt_path = scope / "isolated-tasks" / f"{report['executions'][0]['taskId']}.json"
    receipt = read_json(receipt_path)
    receipt["pid"] += 1
    write_json(receipt_path, receipt)
    with pytest.raises(isolated.IsolatedAgentError, match="不匹配|已被修改"):
        c.apply("batch")


def test_later_partial_scope_preserves_older_record_receipts(runtime):
    first_task = c.prepare("batch", record_ids=["rec1"])
    first_report = agent.run("batch")
    c.apply("batch", publish=True)
    c.prepare("batch", record_ids=["rec2"])
    agent.run("batch")
    c.apply("batch", publish=True)
    assert len(runtime.calls) == 2
    assert runtime.calls[0]["sessionId"] != runtime.calls[1]["sessionId"]
    rows = d.inventory("batch")[0]
    loaded = c.load("batch", rows, runtime.source)
    assert set(loaded) == {"rec1", "rec2"}
    assert loaded["rec1"]["taskFingerprint"] == first_task["taskFingerprint"]
    assert loaded["rec1"]["agentExecutionFingerprint"] == first_report["executionFingerprint"]


def test_schema_failure_is_retried_once_by_another_child_then_stops(runtime):
    c.prepare("batch", record_ids=["rec1"])
    runtime.options["bad_result"] = True
    with pytest.raises(d.ReviewDraftError, match="漏句"):
        agent.run("batch")
    assert len(runtime.calls) == 2
    assert runtime.calls[0]["sessionId"] != runtime.calls[1]["sessionId"]
    assert not runtime.writes and not (runtime.path / c.PLAN).exists()


def test_long_clip_outputs_bounded_windows_but_every_child_sees_whole_clip(runtime, monkeypatch):
    sentences = [{"utteranceIndex": u, "startMs": u*1000, "endMs": (u+1)*1000,
                  "text": f"第{u}条客户事实"} for u in range(121)]
    item = {"index": 1, "recordId": "rec1", "title": "完整上下文测试", "rowFingerprint": "row",
            "beforeDraftContent": "", "evidenceFingerprint": "a"*64, "sentences": sentences}
    task = {"version": 1, "policyVersion": c.POLICY, "batchId": "batch", "sourceIdentity": {},
            "reviewDir": None, "reviewFingerprint": "review", "recordIds": ["rec1"], "items": [item]}
    task["taskFingerprint"] = isolated.fingerprint(task)
    monkeypatch.setattr(c, "current_task", lambda *args: (task, []))
    report = agent.run("batch")
    assert len(report["executions"]) == 3
    assert [len(x["material"]["targetUtteranceIndexes"]) for x in runtime.calls] == [60, 60, 1]
    assert all(len(x["material"]["wholeClip"]) == 121 for x in runtime.calls)


def test_oversize_context_never_truncates_or_pays_for_partial_task(runtime, monkeypatch):
    task = c.prepare("batch", record_ids=["rec1"])
    monkeypatch.setattr(isolated, "MAX_INPUT_BYTES", 1)
    with pytest.raises(isolated.IsolatedAgentError, match="不截断上下文"):
        agent.run("batch")
    assert not runtime.calls and not runtime.writes


def test_rehashed_task_cannot_substitute_source_sentences(runtime):
    task = c.prepare("batch", record_ids=["rec1"])
    item = task["items"][0]
    item["sentences"][1]["text"] = "手工编造的另一句"
    item["evidenceFingerprint"] = isolated.fingerprint({"batchId": "batch", "sourceIdentity": task["sourceIdentity"],
        **{k: v for k, v in item.items() if k != "evidenceFingerprint"}})
    task["taskFingerprint"] = isolated.fingerprint({k: v for k, v in task.items() if k != "taskFingerprint"})
    write_json(runtime.path / c.TASK, task)
    with pytest.raises(d.ReviewDraftError, match="原句"):
        agent.run("batch")
    assert not runtime.calls and not runtime.writes


def test_targeted_feedback_gets_a_new_scope_and_reaches_independent_worker(runtime):
    original = c.prepare("batch", record_ids=["rec1"])
    feedback = "复核直播预约、挂链接与工作人员上架问答；按原规则独立判断，不按总控预设结果改稿。"
    task = c.prepare("batch", record_ids=["rec1"], review_feedback=feedback)
    assert "reviewFeedback" not in original
    assert task["reviewFeedback"] == feedback
    assert task["taskFingerprint"] != original["taskFingerprint"]
    report = agent.run("batch")
    assert runtime.calls[0]["material"]["previousValidationFailure"] == feedback
    assert runtime.calls[0]["material"]["taskFingerprint"] == task["taskFingerprint"]
    merged = agent._requests(task, 2, "输出缺少U编号")[0]["material"]
    assert merged["previousValidationFailure"] == feedback + "\n\n输出缺少U编号"
    c.apply("batch", publish=True)
    assert c.load("batch", d.inventory("batch", None, ["rec1"])[0], runtime.source)["rec1"]["agentExecutionFingerprint"] == report["executionFingerprint"]


def test_legacy_requests_and_receipts_remain_valid_after_feedback_review_of_another_scope(runtime):
    original = c.prepare("batch", record_ids=["rec1"])
    first = agent.run("batch")
    c.apply("batch", publish=True)
    proposal = read_json(runtime.path / c.PROPOSALS)
    original_request = copy.deepcopy(runtime.calls[0])
    item = original["items"][0]
    legacy_material = {"taskFingerprint": original["taskFingerprint"], "index": item["index"],
        "recordId": item["recordId"], "evidenceFingerprint": item["evidenceFingerprint"], "title": item["title"],
        "wholeClip": [[x["utteranceIndex"], x["startMs"], x["endMs"], x["text"]] for x in item["sentences"]],
        "targetUtteranceIndexes": [x["utteranceIndex"] for x in item["sentences"]]}
    assert agent._requests(original, 1, None)[0]["material"] == legacy_material
    assert agent._requests(original, 2, "旧机械反馈")[0]["material"] == {**legacy_material, "previousValidationFailure": "旧机械反馈"}
    assert original_request["inputFingerprint"] == isolated.fingerprint({"instructions": agent.INSTRUCTIONS, "material": legacy_material})
    c.prepare("batch", record_ids=["rec2"], review_feedback="仅定向复核本条直播引导话术")
    agent.run("batch")
    c.apply("batch", publish=True)
    assert agent.validate_proposal(runtime.path, original, proposal) == first["executionFingerprint"]
    loaded = c.load("batch", d.inventory("batch")[0], runtime.source)
    assert loaded["rec1"]["agentExecutionFingerprint"] == first["executionFingerprint"]
    assert loaded["rec2"]["taskFingerprint"] != original["taskFingerprint"]
