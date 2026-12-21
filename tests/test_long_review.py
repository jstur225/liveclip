"""Local V3 long-form alternatives, isolation, and receipt checks."""
import pytest

from pipeline import fast_topics as ft, long_review as lr, topic_review, course_editor
from pipeline.core import job
from pipeline.core.utils import write_json, read_json
from pipeline.isolated_agent import IsolatedAgentError, FAST_MODEL, fingerprint, input_bytes


def fixture_data():
    rows = [dict(start_time=i*20000, end_time=i*20000+10000,
                 text=f"客户提问之后分析具体问题再说明服务范围第{i}句。") for i in range(14)]
    for row in rows:
        t, s = row["text"], row["start_time"]
        row["words"] = [dict(text=ch, start_time=s+10000*j//len(t),
                             end_time=s+10000*(j+1)//len(t)) for j,ch in enumerate(t)]
    profile = dict(accounts=["商学院商业号"], fixedTagsByAccount={"商学院商业号":[]})
    short = dict(startUtteranceIndex=0, endUtteranceIndex=3, evidenceIndex=1, quote="客户提问",
                 coreViewpoint="从问题判断咨询服务范围", account=profile["accounts"][:1],
                 aiTags=["咨询服务","客户提问"], keywords=[], hook=None,
                 openingReason="从客户的具体问题开始", closingReason="回答第一个实际问题",
                 completenessReason="这一段提出问题并独立回答了具体需求",
                 selectionReason="给咨询师一个能直接采用的判断方法")
    whole = dict(short, endUtteranceIndex=11, coreViewpoint="首次咨询到后续服务的完整过程",
                 overlapReason="比第一条增加服务后的追问和下一次服务如何预约")
    return rows, profile, short, whole


def test_keep_original_and_append_only_valid_variants():
    rows, profile, short, whole = fixture_data()
    calls = []
    def ask(prompt, material):
        calls.append(prompt)
        if prompt == ft.EDITOR:
            return {"proposals":[short]}
        assert prompt == lr.PROMPT
        assert material["initial"] == [[1,0,3,short["coreViewpoint"]]]
        assert len(material["source"]) == len(rows)
        assert "selectionReason" not in str(material)
        return {"proposals":[short, whole]}
    state = ft.discover(rows, profile, ask, 180000, None, True)
    assert calls == [ft.EDITOR, lr.PROMPT]
    assert [p["topicIndex"] for p in state["chosen"]] == [1,2]
    assert [p["endUtteranceIndex"] for p in state["chosen"]] == [3,11]
    assert ft.ordered_spans(state["chosen"]) == [[0,11]]
    assert state["longReview"]["initial"] == state["longReview"]["added"] == 1
    assert len(state["rejected"]) == 1


def test_no_quota_and_unchanged_legacy():
    rows, profile, short, _ = fixture_data()
    calls = []
    def ask(prompt, material):
        calls.append(prompt)
        if prompt == ft.EDITOR:
            return {"proposals":[short]}
        return {"proposals":[], "noCandidatesReason":"原问题已讲清，不需要扩展"}
    old = ft.discover(rows, profile, ask, 180000, None, False)
    assert calls == [ft.EDITOR] and old["editorRevision"] == 3
    new = ft.discover(rows, profile, ask, 180000, None, True)
    assert new["chosen"] == old["chosen"] and new["longReview"]["added"] == 0
    assert new["editorRevision"] == 4
    policy = dict(editorVersion="v3-fast", courseEditor=["demo"])
    assert topic_review._rules_fingerprint(policy,audit=old) != topic_review._rules_fingerprint(policy,audit=new)


@pytest.mark.parametrize("result", [None, {}, {"proposals":[]}, {"proposals":[1]},
    {"proposals":[{"startUtteranceIndex":1,"endUtteranceIndex":19}]}])
def test_reject_invalid_review(result):
    with pytest.raises(IsolatedAgentError):
        lr.check_result(result, 0, 13)


def test_empty_initial_can_be_rescued():
    rows, profile, _, whole = fixture_data()
    def ask(prompt, material):
        if prompt == ft.EDITOR:
            return dict(proposals=[], noCandidatesReason="原初选没有发现选题")
        assert not material["initial"]
        return dict(proposals=[whole])
    state = ft.discover(rows,profile,ask,180000,None,True)
    assert state["longReview"]["initial"] == 0 and len(state["chosen"]) == 1


def test_budget_and_cross_window():
    _, profile, _, _ = fixture_data()
    rows = [dict(start_time=10000*i,end_time=10000*i+9800,text="连续原文"*8) for i in range(420)]
    budget = 23000
    def ask(prompt, material):
        assert input_bytes(prompt, material) <= budget
        return dict(proposals=[], noCandidatesReason="没有新发现")
    _, windows = lr.discover(rows,[],profile,ask,budget)
    assert len(windows) > 1
    for i in range(len(rows)-35):
        assert sum(w["start"] <= i <= w["lastStart"] and i+35 <= w["end"] for w in windows) == 1


@pytest.mark.parametrize("stage", ["transcribed", "corrected"])
def test_full_local_chain_and_tampered_review(tmp_path, monkeypatch, stage):
    rows, profile, short, whole = fixture_data()
    monkeypatch.setattr(job, "JOBS_DIR", tmp_path)
    monkeypatch.setattr(ft, "profile_from_manifest", lambda m:profile)
    monkeypatch.setattr(ft.topics, "profile_from_manifest", lambda m:dict(profile,id="demo",name="测试老师"))
    root = tmp_path/"demo"
    write_json(root/"manifest.json", dict(batchId="demo",ipProfile={"id":"demo"},sourcePath="demo.mp4",
        stage=stage,orchestration=dict(workflowVersion="v3-fast"),
        isolatedTopics=dict(version=1, enabled=True, backend="fresh-hermes-no-tools-v1", courseEditor=["demo"],
                            longReview=True, editorVersion="v3-fast",requestBytes=180000)))
    write_json(root/"semantic-source.json",dict(result=dict(utterances=rows)))
    if stage == "transcribed":
        # Use an empty local glossary and verify the union before correction.
        monkeypatch.setattr(ft.correction, "prepare_task", lambda *a,**kw:
                            write_json(root/ft.correction.PROPOSALS_JSON, {}))
        monkeypatch.setattr(ft.correction, "apply_lexicon_round", lambda *a,**kw: None)
        monkeypatch.setattr(ft.correction, "protected_lexicon_terms", lambda *a,**kw: [])
        monkeypatch.setattr(ft.correction, "apply_proposals", lambda *a,**kw:
                            job.update_manifest("demo", stage="corrected"))
    class Offline:
        def fetch(self):
            return {}
    prompts = []
    def execute(directory,key,prompt,material,**options):
        prompts.append(prompt)
        if prompt == ft.CORRECT:
            assert [i for i,_ in material["source"]] == list(range(12))
            result = dict(edits=[], doubts=[])
        elif prompt == course_editor.PROMPT:
            assert len(material["candidates"]) == 2
            assert "overlapReason" not in str(material)
            result = dict(items=[[1,False,1,"整体讲得更全",2],[2,True,8,"说明了后续处理",None]])
        else:
            result = dict(proposals=[whole if prompt == lr.PROMPT else short])
        if "validate_result" in options:
            options["validate_result"](result)
        receipt=dict(sessionId=key,model=FAST_MODEL,executionPolicy="fresh-hermes-no-tools-v1",
                     inputFingerprint=fingerprint(dict(instructions=prompt,material=material)),result=result)
        write_json(directory/"isolated-tasks"/(key+".json"),receipt)
        return receipt
    ft.run("demo",execute=execute,client=Offline())
    assert prompts == [ft.EDITOR, lr.PROMPT] + ([ft.CORRECT] if stage == "transcribed" else [])
    m,_,_,c,a = topic_review._inputs("demo")
    assert a["longReview"]["addedIndexes"] == [2]
    assert course_editor.run("demo",execute=execute)["passed"] == 1
    assert course_editor.selected(m,a,c)[1][1]["alternative"] == "demo.mp4 D2"
    assert job.read_manifest("demo")["stage"] == "topic_candidates"
    with pytest.raises(IsolatedAgentError, match="收据"):
        lr.validate(root, dict(a,generationSessionIds=a["generationSessionIds"]*2), len(rows), len(c))
    with pytest.raises(IsolatedAgentError, match="总数"):
        lr.validate(root, dict(a,longReview=dict(a["longReview"],rejected=2)), len(rows), len(c))
    with pytest.raises(IsolatedAgentError, match="覆盖"):
        lr.validate(root, dict(a,longReview=dict(a["longReview"],windows=[])), len(rows), len(c))
    receipt = next((root/"isolated-tasks").glob("fast-long-*.json"))
    write_json(receipt,dict(read_json(receipt),result={}))
    with pytest.raises(IsolatedAgentError,match="收据"):
        topic_review._inputs("demo")
