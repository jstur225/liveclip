import pytest
from pipeline import paused_editor as pe, course_editor, draft_delivery as dd, workflow
from pipeline.core.utils import write_json
from pipeline.isolated_agent import fingerprint, IsolatedAgentError


def test_multiple_evidence():
    refs = [dict(start=0, end=4)]
    def decode(u):
        return course_editor.decode([[1, False, u, "未说完", None]], refs)[0]
    assert decode(0)["evidence"] == 0
    assert decode([1, 3])["evidenceIndexes"] == [1, 3]
    for bad in [[], [1, 5], [True], [1, "2"]]:
        with pytest.raises(IsolatedAgentError):
            decode(bad)


@pytest.fixture
def frozen(tmp_path, monkeypatch):
    ids = ["r1", "r2", "r3"]
    m = dict(batchId="b", orchestration=dict(runId="test"))
    state = dict(batchId="b", phase="ready", fingerprint="fp", recordIds=ids, topicRound="round",
                 sourceIdentity={}, reviewFingerprint="rev", cleanupTaskFingerprint="task",
                 passedRecordIds=ids, durationItems=[dict(recordId=r, entryFingerprint=r, bodyDurationMs=65000,
                                                         decision="pass") for r in ids])
    monkeypatch.setattr(pe.fv, "state_path", lambda m: tmp_path / "state.json")
    monkeypatch.setattr(pe, "job_dir", lambda b: tmp_path)
    def install(keep, preserved):
        report = dict(bindings={"b":pe.binding(state)}, results=[
            dict(batch="b", recordId=r, entry=r, bodyMs=65000, keep=r in keep) for r in ids])
        write_json(tmp_path / "paused-editor" / "review.json", report)
        write_json(tmp_path / pe.SELECTION, dict(report=fingerprint(report), anchor="b", preserved=preserved))
    return m, state, install


def test_scope_is_round_and_content_bound(frozen, tmp_path):
    m, state, install = frozen
    assert pe.scope(m, state) is None
    install(["r3"], {"r1":"uploaded"})
    scope = pe.scope(m, state)
    assert scope["ids"] == ["r1", "r3"]
    assert scope["selected"] == ["r3"]
    with pytest.raises(pe.d.ReviewDraftError):
        pe.scope(m, dict(state, topicRound="new"))
    with pytest.raises(pe.d.ReviewDraftError):
        pe.scope(m, dict(state, durationItems=state["durationItems"][:-1]))
    write_json(tmp_path / "paused-editor" / "review.json", {})
    with pytest.raises(pe.d.ReviewDraftError):
        pe.scope(m, state)


@pytest.mark.parametrize("keep", [[], ["r2"]])
def test_scope_precedes_new_frame_extraction(frozen, tmp_path, monkeypatch, keep):
    from contextlib import nullcontext
    m, state, install = frozen
    install(keep, {})
    monkeypatch.setattr(dd, "job_dir", lambda b: tmp_path)
    monkeypatch.setattr(dd, "read_manifest", lambda b: m)
    monkeypatch.setattr(workflow, "workflow_lock", lambda *a, **k: nullcontext())
    monkeypatch.setattr(dd.d, "draft_lock", lambda b: nullcontext())
    monkeypatch.setattr(dd.fv, "_check_run", lambda *a: None)
    monkeypatch.setattr(dd.fv, "load_state", lambda m: state.copy())
    monkeypatch.setattr(dd.fv, "_save", lambda *a: None)
    def prepare(batch, s, *a, **k):
        assert keep and s["passedRecordIds"] == keep
        raise RuntimeError("before frames")
    monkeypatch.setattr(dd, "prepare", prepare)
    if keep:
        with pytest.raises(RuntimeError, match="before frames"):
            dd.deliver("b")
    else:
        assert dd.deliver("b")["passedRecordIds"] == []
