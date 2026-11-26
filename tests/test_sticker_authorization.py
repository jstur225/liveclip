import copy
import json
import subprocess
import pytest

from pipeline import sticker_authorization as auth, teacher_sticker as t, render
from pipeline.core.utils import write_json, read_json
from pipeline.isolated_agent import fingerprint
from pipeline.config import NODE_EXE, ROOT


def pending(tmp_path):
    task = {"items": [{"index": 1, "evidenceFingerprint": "a"*64}]}
    write_json(tmp_path / t.TASK_JSON, task)
    request = auth.make_request(batch_id="batch", index=1, record_id="rec1",
        evidence_fingerprint="a"*64, task_fingerprint=fingerprint(task), task_file=t.TASK_JSON,
        reason="全部原尺寸候选碰脸，申请仅本条不放贴片")
    return task, request


def test_request_is_not_approval(tmp_path):
    task, request = pending(tmp_path)
    assert auth.find_approval(tmp_path, request, persist_request=True) is None
    assert (tmp_path / auth.REQUESTS).exists()
    assert not (tmp_path / auth.APPROVALS).exists()
    assert auth.find_approval(tmp_path, request) is None


def test_user_approval_is_scoped_and_stale_task_requires_fresh_request(tmp_path):
    task, request = pending(tmp_path)
    auth.find_approval(tmp_path, request, persist_request=True)
    with pytest.raises(ValueError, match="用户明确同意"):
        auth.record_user_approval(tmp_path, request["requestId"], {"decision": "request"})
    receipt = auth.record_user_approval(tmp_path, request["requestId"],
        {"decision": "approve", "userReply": "同意仅rec1这条关闭贴片"})
    assert auth.find_approval(tmp_path, request) == receipt
    assert read_json(tmp_path / auth.REQUESTS)["items"][0]["status"] == "approved"
    other = copy.deepcopy(request)
    other["scope"]["recordId"] = "rec2"
    other["requestId"] = fingerprint(other["scope"])
    assert auth.find_approval(tmp_path, other) is None
    task["items"][0]["evidenceFingerprint"] = "b"*64
    write_json(tmp_path / t.TASK_JSON, task)
    with pytest.raises(ValueError, match="任务已变化"):
        auth.record_user_approval(tmp_path, request["requestId"], {"decision": "approve", "userReply": "同意旧请求"})


def test_render_conversion_rejects_unapproved_disabled_layout():
    with pytest.raises(render.RenderGateError, match="用户明确授权"):
        render.apply_teacher_sticker_layout([{"index": 1, "recordId": "rec1"}],
            {1: {"placementMode": "disabled", "subtitleBand": "standard", "subtitleMarginV": 480}}, "layout")


@pytest.mark.parametrize("case,valid", [("missing", False), ("pending", False), ("foreign", False), ("approved", True)])
def test_node_plan_contract_requires_scoped_user_approval(tmp_path, case, valid):
    task, request = pending(tmp_path)
    auth.find_approval(tmp_path, request, persist_request=True)
    receipt = auth.record_user_approval(tmp_path, request["requestId"], {"decision": "approve", "userReply": "同意仅rec1取消贴片"})
    item = {"index": 1, "recordId": "rec1", "title": "授权测试", "titleLines": ["授权测试"],
        "startUtteranceIndex": 0, "endUtteranceIndex": 0, "teacherSticker": None,
        "subtitles": {"positionBand": "standard", "marginV": 480},
        "teacherStickerLayoutFingerprint": "layout", "teacherStickerDisableAuthorization": receipt}
    if case == "missing": item.pop("teacherStickerDisableAuthorization")
    if case == "pending": receipt["decision"] = "request"
    if case == "foreign": receipt["scope"]["recordId"] = "rec2"
    script = "import {validateSemanticPlan} from './scripts/runtime/packages/newcut-core/src/index.mjs';"
    script += f"validateSemanticPlan({json.dumps([item])});"
    result = subprocess.run([str(NODE_EXE), "--input-type=module", "--eval", script], cwd=ROOT, capture_output=True)
    assert (result.returncode == 0) == valid, result.stderr


def test_draft_disabled_choice_requests_permission_before_compilation(tmp_path, monkeypatch):
    from pipeline import review_draft_sticker as draft
    from pipeline import review_draft as d
    from pipeline.isolated_agent import fingerprint
    plan = [{"index": 1, "recordId": "rec1"}]
    frames = []
    task = {"reviewDir": None, "recordIds": ["rec1"], "layoutFile": None,
        "policyVersion": draft.POLICY_VERSION, "inputFingerprint": fingerprint([]),
        "renderLayoutPlanFingerprint": fingerprint(plan), "sourceIdentity": {},
        "items": [{"index": 1, "recordId": "rec1", "evidenceFingerprint": "a"*64,
            "frameEvidence": frames, "canvasWidth": 720, "canvasHeight": 1280,
            "candidatePlacements": [{"candidateId": "C1", "placementZone": "left-lower",
                "scalePercent": 100, "compatibleSubtitleBands": ["standard"]}]}]}
    task["taskFingerprint"] = fingerprint(task)
    write_json(tmp_path / draft.TASK, task)
    write_json(tmp_path / draft.PROPOSALS, {"version": t.PROPOSAL_VERSION, "batchId": "batch",
        "policyVersion": draft.POLICY_VERSION, "taskFingerprint": task["taskFingerprint"],
        "renderLayoutPlanFingerprint": fingerprint(plan), "items": [{"index": 1,
            "evidenceFingerprint": "a"*64, "disabled": True, "rejectedScalePercents": [100],
            "subtitleBand": "standard", "subtitleFaceClearance": "clear", "reason": "抽帧均无安全贴片位"}]})
    monkeypatch.setattr(draft, "job_dir", lambda *a: tmp_path)
    monkeypatch.setattr(draft, "plans_for", lambda *a: ([], plan, []))
    monkeypatch.setattr(d, "source_identity", lambda *a: {})
    with pytest.raises(t.StickerDisableAuthorizationRequired):
        draft.apply("batch")
    assert (tmp_path / auth.REQUESTS).exists() and not (tmp_path / draft.LAYOUT).exists()
    request = read_json(tmp_path / auth.REQUESTS)["items"][0]
    auth.record_user_approval(tmp_path, request["requestId"],
        {"decision": "approve", "userReply": "同意rec1本次草稿关闭贴片"})
    result = draft.apply("batch")
    assert result["items"][0]["placementMode"] == "disabled"
    assert draft.load("batch", [], plan)[1]["disableAuthorization"]["approvedBy"] == "user"
