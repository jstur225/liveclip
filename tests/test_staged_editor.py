"""Checks for the V3 editorial barrier and deterministic, local-only overrides."""
import pytest
from pipeline import course_editor as ce, fast_topics as ft, staged_editor as se, topic_review
from pipeline.core import job
from pipeline.core.utils import read_json, write_json
from pipeline.isolated_agent import FAST_MODEL, IsolatedAgentError, fingerprint
from test_long_review import fixture_data

REFS = [dict(batch="a",start=0,end=4),dict(batch="a",start=10,end=12),
        dict(batch="a",start=0,end=9),dict(batch="b",start=0,end=9)]


def test_local_excludes_other_sources_gaps_and_rejected():
    rows = [[i,str(i)] for i in range(13)]
    data,links = se.local_material([3],{1,2,4},REFS,["短","无关","补","另片"],rows)
    assert links == {3:[1]}
    assert data["originals"] == [[1,0,4,"短"]]
    assert data["source"] == rows[:10]
    assert se.local_material([3],{2},REFS,["短","无关","补","另片"],rows)[1] == {3:[]}


@pytest.mark.parametrize("change,extra", [
    ([1,"替代",2,"补齐最后的条件",3],True),
    (None,True), (None,False),
    ([1,"关键依据缺失",3,"给出收入承诺却没有给计算条件",None],False),
])
def test_four_outcomes(change,extra):
    se.check_local(dict(items=[[3,extra,6,"具体收束",None,5]],changes=[change] if change else []),
                   {3},{3:[1]},REFS)


@pytest.mark.parametrize("change",[
    [2,"替代",11,"不允许撤下无关原稿",3],
    [1,"替代",3,"替代指向无关稿",4],
    [1,"风格变化",3,"新一轮主编希望多选长稿",None],
    [1,"重大误导",9,"证据不能越过原稿的边界",None],
    [1,"事实错误",2,"",None],
])
def test_no_unrelated_or_unjustified_removals(change):
    with pytest.raises(IsolatedAgentError):
        se.check_local(dict(items=[[3,True,6,"具体收束",None,1]],changes=[change]),{3},{3:[1]},REFS)


def test_invalid_substitution_and_type():
    with pytest.raises(IsolatedAgentError):
        se.check_local(dict(items=[[3,False,6,"开头很长",None,1]],
                       changes=[[1,"替代",3,"整稿更好",3]]),{3},{3:[1]},REFS)
    with pytest.raises(IsolatedAgentError):
        se.check_typed([[1,True,2,"原因",None,7]],{1},REFS)


def test_multiple_evidence_preserves_strict_ranges():
    se.check_local(dict(items=[[3,True,[1,6],"首尾共同支持",None,3]],
                        changes=[[1,"替代",[0,3],"整稿已有这两步",3]]),{3},{3:[1]},REFS)
    for evidence in [[],[1,10],[False],["1"]]:
        with pytest.raises(IsolatedAgentError):
            se.check_typed([[3,True,evidence,"原因",None,3]],{3},REFS)


@pytest.mark.parametrize("stage", ["corrected","transcribed"])
def test_two_pass_chain(tmp_path,monkeypatch,stage):
    rows, profile, short, whole = fixture_data()
    root = tmp_path/"demo"
    monkeypatch.setattr(job, "JOBS_DIR",tmp_path)
    monkeypatch.setattr(ft,"profile_from_manifest",lambda m:profile)
    monkeypatch.setattr(ft.topics,"profile_from_manifest",lambda m:dict(profile,id="demo",name="测试"))
    write_json(root/"manifest.json",dict(batchId="demo",ipProfile=dict(id="demo"),sourcePath="demo.mp4",
        stage=stage,orchestration=dict(workflowVersion="v3-fast"),
        isolatedTopics=dict(enabled=True,version=1,courseEditor=["demo"],longReview=True,stagedEditor=True,
                            editorVersion="v3-fast",requestBytes=180000)))
    write_json(root/"semantic-source.json",dict(result=dict(utterances=rows)))
    class Offline:
        def fetch(self):
            return {}
    monkeypatch.setattr(ft.correction,"prepare_task",lambda *a,**kw:write_json(root/ft.correction.PROPOSALS_JSON,{}))
    monkeypatch.setattr(ft.correction,"apply_lexicon_round",lambda *a,**kw:None)
    monkeypatch.setattr(ft.correction,"protected_lexicon_terms",lambda *a,**kw:[])
    monkeypatch.setattr(ft.correction,"apply_proposals",lambda *a,**kw:job.update_manifest("demo",stage="corrected"))
    prompts = []
    def execute(directory,task,prompt,material,**kwargs):
        prompts.append(prompt)
        if prompt==ft.EDITOR:
            result = dict(proposals=[short])
        elif prompt==se.FIRST:
            assert len(material["candidates"])==1
            result = dict(items=[[1,True,1,"讲清了基础问题",None,2]])
        elif prompt==ft.long_review.PROMPT:
            assert "讲清了基础问题" not in str(material)
            result = dict(proposals=[whole])
        elif prompt==ft.CORRECT:
            assert [i for i,_ in material["source"]]==list(range(12))
            result = dict(edits=[],doubts=[])
        else:
            assert prompt==se.LOCAL and material["links"]==[[2,[1]]]
            result = dict(items=[[2,True,8,"补足了预约办法",None,5]],
                          changes=[[1,"替代",2,"原稿只解释基础内容",2]])
        if "validate_result" in kwargs:
            kwargs["validate_result"](result)
        receipt=dict(sessionId=task,model=FAST_MODEL,executionPolicy="fresh-hermes-no-tools-v1",
                     inputFingerprint=fingerprint(dict(instructions=prompt,material=material)),result=result)
        write_json(directory/"isolated-tasks"/(task+".json"),receipt)
        return receipt
    frozen=ft.run("demo",execute=execute,client=Offline())
    assert frozen["candidateCount"]==1 and prompts==[ft.EDITOR]
    report=ce.run("demo",execute=execute,client=Offline())
    assert report["passed"]==1 and report["total"]==2
    assert report["types"]==["认知启发","方法教学"]
    assert prompts==[ft.EDITOR,se.FIRST,ft.long_review.PROMPT]+([ft.CORRECT] if stage=="transcribed" else [])+[se.LOCAL]
    m,_,_,c,a=topic_review._inputs("demo")
    assert ce.selected(m,a,c)[1][1]["alternative"]=="demo.mp4 D2"
    assert ce.run("demo",execute=lambda *a,**kw:pytest.fail("不得重复收费"))==report
    receipt=next((root/"isolated-tasks").glob("course-editor-local-*.json"))
    altered=read_json(receipt)
    altered["result"]["changes"]=[]
    write_json(receipt,altered)
    with pytest.raises(IsolatedAgentError,match="收据"):
        ce.selected(m,a,c)
