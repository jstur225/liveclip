from urllib.request import Request

import pytest

from pipeline import feishu_sync as fs, review_draft as draft
from pipeline import v3_display as display, publish_text_policy as policy
from pipeline.core.utils import write_json
from pipeline.correction_lexicon import build_snapshot


def test_retry_search_but_not_mutations(monkeypatch):
    seen = []
    monkeypatch.setattr(fs, "_tenant_token", lambda: "offline")
    def request(req: Request, *, retry_read):
        seen.append(retry_read)
        return {"code": 0, "data": {}}
    monkeypatch.setattr(fs, "_request_json", request)
    for endpoint in ("search?page_size=100", "batch_create", "batch_update", "batch_delete"):
        fs._api("POST", "/bitable/v1/apps/b/tables/t/records/" + endpoint, {})
    assert seen == [True, False, False, False]


@pytest.mark.parametrize("api", [True, False])
def test_only_recover_exact_record_after_transient_read(monkeypatch, api):
    error = fs.FeishuApiError("not ready", 1254607, transient=True) if api else fs.FeishuTransportError("timeout", transient=True)
    def get(method, path):
        assert method == "GET"
        raise error
    monkeypatch.setattr(fs, "_api", get)
    target = {"record_id": "r1", "fields": {"审核草稿": [{"file_token":"t"}]}}
    records = [{"record_id":"r2"}, target]
    monkeypatch.setattr(draft, "fetch_records", lambda batch: records)
    assert draft.read_record("b", "/records/r1") is target
    with pytest.raises(draft.ReviewDraftError):
        draft.read_record("b", "/records/unknown")
    records.append(target)
    with pytest.raises(draft.ReviewDraftError):
        draft.read_record("b", "/records/r1")
    error.transient = False
    monkeypatch.setattr(draft, "fetch_records", lambda _: pytest.fail("no permission fallback"))
    with pytest.raises(fs.FeishuError):
        draft.read_record("b", "/records/r1")


def test_display_chain_uses_original_context_for_body_and_hook(tmp_path, monkeypatch):
    snapshot = build_snapshot([("r1","预测","预ce",""), ("r2","预ce","愈策",""),
                               ("r3","错别字","正确词","")])
    monkeypatch.setattr(display, "job_dir", lambda b: tmp_path)
    write_json(tmp_path/"correction-lexicon.json", {"knownCorrections":[
        {"recognizedTerm":k, "correctedTerm":v} for k,v in snapshot.known.items()]})
    src = [{"start_time":1000,"text":"在预ce上接单。"},
           {"start_time":2000,"text":"预ce还是规划？"}]
    lines = ["[00:00:01] 在预ce上接单。", "[00:00:02] 预ce还是规划？"]
    def execute(folder, key, prompt, material, *, validate_result, **kwargs):
        assert len(material["hits"]) == 2
        result = {"items":[{"id":1,"replace":False,"reason":"一般概念"},
                           {"id":0,"replace":True,"reason":"明确指平台"}]}
        validate_result(result)
        receipt = dict(model=display.FAST_MODEL, executionPolicy="fresh-hermes-no-tools-v1",
                       inputFingerprint=display.fingerprint(dict(instructions=prompt, material=material)),
                       sessionId="review", result=result)
        write_json(folder/"isolated-tasks"/(key+".json"), receipt)
        return receipt
    assert display.resolve("b",src) == {}
    context = display.resolve("b",src,snapshot=snapshot,execute=execute)
    assert display.resolve("b",src) == context
    plan = [{"index":1,"title":"平台与规划","shortTitle":"平台","publishTags":["#平台"]}]
    rows = [{"index":1,"content":"\n".join(lines),"highlightContent":lines[0]}]
    with pytest.raises(policy.PublishTextPolicyError, match="上游字幕"):
        policy.normalize_generated_plan_rows(plan,rows,snapshot)
    _,clean,log = policy.normalize_generated_plan_rows(plan,rows,snapshot,display_context=context)
    assert clean[0]["highlightContent"] == "[00:00:01] 在愈策上接单。"
    assert clean[0]["content"] == clean[0]["highlightContent"] + "\n" + lines[1]
    assert len(log) == 3 and rows[0]["highlightContent"] == lines[0]
    for other in ("[00:00:03] 预ce还是规划？", "[00:00:01] 错别字"):
        with pytest.raises(policy.PublishTextPolicyError, match="上游字幕"):
            policy.normalize_generated_plan_rows(plan,[dict(rows[0],content=other)],snapshot,display_context=context)
    src[1]["text"] = "换了预ce语境"
    assert display.resolve("b",src) == {}


def test_malformed_context_does_not_silently_change_copy():
    with pytest.raises(policy.PublishTextPolicyError):
        display._validate({"items":[{"id":0,"replace":"false","reason":"概念"}]},1)
