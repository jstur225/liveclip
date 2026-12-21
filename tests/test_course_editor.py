"""Offline tests of the shared editorial decision and queue barrier."""
import json
import sys
from types import SimpleNamespace

import pytest

from pipeline import course_editor, fast_queue, isolated_agent
from pipeline.core.utils import write_json
from pipeline.isolated_agent import IsolatedAgentError


@pytest.mark.parametrize("items", [
    [[1, True, 1, "遗漏第二条", None]],
    [[1, True, 1, "重复编号", None], [1, False, 1, "重复", 1]],
    [[1, True, 5, "依据越界", None], [2, False, 1, "重复", 1]],
    [[1, False, 1, "没有独立价值", None], [2, False, 1, "指向淘汰稿", 1]],
    [[1, "false", 1, "不是布尔值", None], [2, True, 1, "保留", None]],
])
def test_rejects_broken_decisions(items):
    with pytest.raises(IsolatedAgentError):
        course_editor.decode(items, [dict(start=0, end=3)] * 2)


def test_no_quota():
    assert course_editor.decode([], []) == []
    for keep in [True, False]:
        decisions = course_editor.decode([[1, keep, 0, "主编理由", None]], [dict(start=0, end=3)])
        assert decisions[0]["keep"] is keep


def test_incomplete_receipt_not_cached_and_valid_resume_only_billed_once(tmp_path, monkeypatch):
    work = tmp_path / "jobs" / "batch"
    write_json(work / "manifest.json", {"orchestration": {"workflowVersion": "v3-fast"}})
    (tmp_path / "run_agent.py").touch()
    monkeypatch.setenv("LIVECLIP_HERMES_REPO", str(tmp_path))
    monkeypatch.setenv("LIVECLIP_HERMES_PYTHON", sys.executable)
    calls = []

    def worker(cmd, **kwargs):
        req = json.loads(kwargs["input"])
        calls.append(req["sessionId"])
        items = [] if len(calls) == 1 else [[1, True, 0, "有独立价值", None]]
        res = dict(sessionId=calls[-1], model=isolated_agent.FAST_MODEL,
                   executionPolicy="fresh-hermes-no-tools-v1", inputFingerprint=req["inputFingerprint"],
                   result=dict(items=items))
        return SimpleNamespace(returncode=0, stdout=json.dumps(res))

    monkeypatch.setattr(isolated_agent.subprocess, "run", worker)
    def execute():
        return isolated_agent.run_task(work, "course-editor-test", "editor", {},
            validate_result=lambda r: course_editor.decode(r["items"], [dict(start=0, end=1)]))
    with pytest.raises(IsolatedAgentError, match="逐条"):
        execute()
    assert not (work / "isolated-tasks" / "course-editor-test.json").exists()
    assert execute() == execute()
    assert len(set(calls)) == len(calls) == 2


def test_queue_waits_for_failed_peer_and_can_resume(monkeypatch):
    group = ["first", "last"]
    stages = {"first": "topic_candidates", "last": "transcribed"}

    def manifest(b):
        return dict(batchId=b, stage=stages[b], isolatedTopics={"courseEditor": group})

    monkeypatch.setattr(fast_queue, "read_manifest", manifest)
    calls = []
    monkeypatch.setattr(course_editor, "run", lambda b: calls.append("editor"))

    def run(b, *, defer_editor, **kwargs):
        if stages[b] == "transcribed":
            raise RuntimeError("选题请求超时")
        if defer_editor:
            return "course_editor"
        calls.append(b)
        return "planned"

    assert set(fast_queue.run_queue(group, runner=run)) == set(group)
    assert not calls
    stages["last"] = "topic_candidates"
    assert fast_queue.run_queue(group, runner=run) == []
    assert calls[0] == "editor" and sorted(calls[1:]) == group
