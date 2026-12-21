"""V3 offline regressions. No live model, video upload or human approval."""
import pytest

from pipeline import draft_delivery as dd, draft_editor as ed, fast_topics as ft, fast_queue as queue
from pipeline import workflow, formal_v2, isolated_agent as agent
from pipeline.core.utils import write_json, read_json


def passage():
    rows = [dict(start_time=i*19000, end_time=i*19000+4000, text=f"团队分工与成交方法第{i}步需要明确执行责任。")
            for i in range(8)]
    profile = dict(accounts=["商学院商业号"], fixedTagsByAccount={"商学院商业号":[]})
    p = dict(startUtteranceIndex=0, endUtteranceIndex=3, evidenceIndex=1, quote="团队分工",
             coreViewpoint="团队分工需要明确执行责任", account=profile["accounts"][:1],
             aiTags=["团队管理","成交方法"], keywords=["团队分工","成交方法"],
             openingReason="从明确的团队问题开始表达", closingReason="把执行责任的办法说明完毕",
             completenessReason="独立分点说明团队对象和执行办法，不依赖其他分点也能理解",
             selectionReason="提供目标受众可以采用的分工办法", hook=None)
    return rows, profile, p


def test_source_once_and_exact_duplicates():
    rows, profile, p = passage()
    calls = []
    def ask(prompt, material):
        calls.append(material)
        return {"proposals":[p, p]}
    candidates, coverage = ft.select(rows, profile, ask)
    accepted, rejected = ft.repair(candidates, rows, profile, ask)
    assert len(calls) == 1 and len(calls[0]["source"]) == len(rows)
    assert coverage == [dict(start=0,end=7,count=2)]
    assert len(accepted) == len(rejected) == 1
    assert accepted[0]["topicIndex"] == 1


def _no_retry(*_):
    pytest.fail("optional presentation details must not trigger a model request")


@pytest.mark.parametrize("duration,keep", [(5000, True), (5001, False), (6420, False)])
def test_hook_limit_preserves_entire_body(duration, keep):
    from pipeline.topic_review import locked_highlight
    from pipeline.topics_local import NO_HIGHLIGHT_MARKER
    rows, profile, p = passage()
    rows[1]["end_time"] = rows[1]["start_time"] + duration
    p["hook"] = dict(startUtteranceIndex=1,endUtteranceIndex=1,reason="原句清楚点明案例")
    history = []
    result, rejected = ft.repair([(p,0,7)],rows,profile,_no_retry,history=history)
    assert not rejected and len(result) == 1
    c = result[0]
    assert bool(c["hook"]) == keep
    assert (c["startUtteranceIndex"],c["endUtteranceIndex"],c["quote"]) == (0,3,p["quote"])
    assert (locked_highlight(c,rows) == NO_HIGHLIGHT_MARKER) == (not keep)
    assert history == ([] if keep else [dict(action="local",start=0,end=3,fields=["hook"])])
    assert p["hook"] is not None


def test_repeated_opening_and_stale_keywords_need_no_reselection():
    rows, profile, p = passage()
    rows[0]["text"] = rows[1]["text"] = "我想问一下啊，"
    rows[2]["text"] = "这里说的是穿工和南北焦。"
    p.update(evidenceIndex=3, keywords=["穿工","南北焦","团队分工","销售能力","团队分工"],
             hook=dict(startUtteranceIndex=0,endUtteranceIndex=3,reason="过长片头不影响正文"))
    first, rejected = ft.repair([(p,0,7)],rows,profile,_no_retry)
    assert not rejected and first[0]["keywords"] == ["穿工","南北焦","团队分工"]
    assert first[0]["hook"] is None
    rows[2]["text"] = "这里说的是穿宫和南北交。"
    final, rejected = ft.repair([(first[0],0,3)],rows,profile,_no_retry)
    assert not rejected and final[0]["keywords"] == ["团队分工"]
    assert (final[0]["startUtteranceIndex"],final[0]["endUtteranceIndex"]) == (0,3)
    assert rows[0]["text"] == rows[1]["text"] == "我想问一下啊，"


@pytest.mark.parametrize("keywords", [None, [], ["销售能力"], ["不在原文", 0]])
def test_no_usable_keywords_still_accepts_grounded_body(keywords):
    rows, profile, p = passage()
    result, rejected = ft.repair([(dict(p,keywords=keywords),0,7)],rows,profile,_no_retry)
    assert not rejected and result[0]["keywords"] == []


@pytest.mark.parametrize("problem", ["hook","keywords","opening"])
def test_legacy_validation_remains_strict(problem):
    rows, profile, p = passage()
    if problem == "hook":
        p["hook"] = dict(startUtteranceIndex=1,endUtteranceIndex=2,reason="实际超过五秒")
    elif problem == "keywords":
        p["keywords"] = ["原文没有"]
    else:
        rows[0]["text"] = rows[1]["text"]
    payload = dict(batchId="test",sourceFingerprint="fp",proposals=[dict(p,topicIndex=1)])
    with pytest.raises(ft.topics.TopicProposalError):
        ft.topics.validate_topic_payload(payload,rows,batch_id="test",fingerprint="fp",profile=profile)


def test_invalid_evidence_still_requires_correction():
    rows, profile, p = passage()
    history = []
    def ask(prompt, material):
        assert "逐字引语" in material["error"]
        return {"proposals":[p]}
    result, rejected = ft.repair([(dict(p,quote="编造的引语"),0,7)],rows,profile,ask,history=history)
    assert not rejected and result[0]["quote"] == p["quote"]
    assert len(history) == 1 and history[0]["action"] == "model"


@pytest.mark.parametrize("change", [{"quote":"原文没有"}, {"evidenceIndex":4}, {"endUtteranceIndex":2},
                                    {"startUtteranceIndex":-1}, {"endUtteranceIndex":8}])
def test_source_and_duration_are_real(change):
    rows, profile, p = passage()
    with pytest.raises(ft.topics.TopicProposalError):
        ft.normalize({**p, **change}, rows, profile, [], (0,7))


def test_refine_only_union(monkeypatch):
    rows, _, p = passage()
    selected = [p, dict(p, startUtteranceIndex=2, endUtteranceIndex=5)]
    seen = []
    monkeypatch.setattr(ft.correction, "protected_lexicon_terms", lambda *a, **kw: [])
    def ask(prompt, material):
        seen.extend(i for i, _ in material["source"])
        return {"edits":[]}
    assert ft.refine(rows, selected, {}, ask) == ([],[])
    assert seen == list(range(6))
    with pytest.raises(agent.IsolatedAgentError):
        ft.refine(rows, selected, {}, lambda *_: {"edits":[{"index":7}]})


def test_editor_preserves_quote_title_and_range():
    rows, _, p = passage()
    p.update(topicIndex=1)
    audit = dict(editorVersion="v3-fast",evidence=[dict(index=1,quote="分工")])
    item = ft.editor_items([p], audit, rows)[0]
    item["effectiveCandidate"].update(titleSessionId="s", publishTitle="分工", shortTitle="责任",
                                      titleAudit=dict(title="分工",shortTitle="责任"))
    item["sessionIds"] = ["s"]
    ft.validate_editor_item(item,p,audit,rows)
    item["effectiveCandidate"]["endUtteranceIndex"] = 4
    with pytest.raises(agent.IsolatedAgentError):
        ft.validate_editor_item(item,p,audit,rows)


def test_reflow_keeps_current_title():
    title = "分工之后，团队为什么还是没有人负责？"
    lines, phrase = ed.title_layout(title, {"lines":["改写"], "highlightPhrase":"改写"}, 2)
    assert "".join(lines) == title and phrase and sum(phrase in line for line in lines) == 1


def placement():
    asset = dict(nativeWidth=450, nativeHeight=180, assetId="test", configuredWidthRatio=.45)
    where = ed.st.approved_placement(asset,720,1280,"right-middle",scale_percent=70)
    where["candidateId"] = "right-70"
    item = dict(asset=asset,index=1,recordId="row",canvasWidth=720,canvasHeight=1280,
                evidenceFingerprint="abc",candidatePlacements=[dict(where,compatibleSubtitleBands=["standard"])])
    choice = dict(candidateId=where["candidateId"],reason="老师走动，右侧更清楚",notice="中间短时可见局部遮挡")
    return item, choice


def test_visual_judgement_without_failure_certificates():
    item, choice = placement()
    result = ed.compile_layout(item, choice)
    assert result["notice"] and result["scalePercent"] == 70 and result["visualPolicyVersion"] == ed.POLICY
    for change in (dict(disabled=True), dict(blocked=True), dict(candidateId="invented")):
        with pytest.raises(dd.d.ReviewDraftError):
            ed.compile_layout(item, {**choice, **change})
    with pytest.raises(dd.d.ReviewDraftError):
        ed.compile_layout(dict(item,canvasWidth=1080), choice)


def test_cached_layout_checks_actual_frame(tmp_path):
    item, choice = placement()
    frame = tmp_path/"input.jpg"
    frame.write_bytes(b"original")
    item["frameEvidence"] = [dict(outputTimeMs=1,path=str(frame),sha256=ed.st.t._file_sha256(frame))]
    first = ed.choose(tmp_path,item,previous=(choice,"session"))
    assert ed.choose(tmp_path,item) == first
    frame.write_bytes(b"changed")
    with pytest.raises(dd.d.ReviewDraftError):
        ed.choose(tmp_path,item)


def test_partial_upload_reuses_only_confirmed_attachments(tmp_path, monkeypatch):
    binding = dict(batchId="b")
    media = dict(sha256="a")
    outputs = [dict(recordId=r,fileToken=r,videoFile=r,media=media) for r in ("one","two")]
    report = dict(batchId="b",binding=binding,humanSubtitlesApproved=False,outputs=outputs)
    write_json(tmp_path/"editor-progress.json",report)
    monkeypatch.setattr(dd.d,"probe",lambda _:media)
    records = {r:dict(fields={dd.d.POLICY["attachmentField"]:[dict(file_token=t)]})
               for r,t in [("one","one"),("two","other")]}
    assert dd.recover(tmp_path,list(records),records,binding) == {"one":outputs[0]}
    with pytest.raises(dd.d.ReviewDraftError):
        dd.recover(tmp_path,list(records),records,dict(binding,task="new"))


def test_local_queue_and_human_boundary(tmp_path,monkeypatch):
    manifest = dict(batchId="batch",stage="transcribed",orchestration=dict(workflowVersion="v3-fast"))
    monkeypatch.setattr(queue,"job_dir",lambda _:tmp_path)
    monkeypatch.setattr(queue,"read_manifest",lambda _:manifest)
    commands = iter(["fast_topics","push_feishu","fast_draft_delivery","complete_human_selection"])
    monkeypatch.setattr(workflow,"next_action",lambda _:dict(action="command",step=next(commands),command=dict(argv=["dummy"])))
    calls = []
    monkeypatch.setattr(workflow,"reconcile",lambda b:calls.append(b))
    execute = lambda *a,**kw:calls.append("run")
    assert queue.run_job("batch",execute=execute) == "push_feishu"
    assert calls == ["run"]
    assert queue.run_job("batch",publish=True,execute=execute) == "complete_human_selection"
    assert calls == ["run","run","batch"]
    assert all(read_json(p)["status"]=="ok" for p in (tmp_path/"v3-stages").glob("*.json"))
    manifest["orchestration"]["workflowVersion"] = "v2-test"
    with pytest.raises(workflow.WorkflowError):
        queue.run_job("batch",execute=execute)


def test_opt_in_and_timing(tmp_path):
    assert workflow.DEFAULT_WORKFLOW_VERSION == "v2-test"
    with pytest.raises(workflow.WorkflowError):
        workflow.ingest("ignored", workflow_version="v3-fast", whole_source=True)
    root = tmp_path/"jobs"/"job"
    config = dict(orchestration=dict(workflowVersion="v3-fast"))
    write_json(root/"manifest.json",config)
    assert formal_v2.enabled(config) and agent.fast_job(root/"child")
    with agent.model_slot(root,"example"):
        pass
    event = read_json(next((root/"v3-timing").glob("*.json")))
    assert event["queued"] <= event["started"] <= event["finished"] and event["outcome"] == "ok"


def test_fifo_and_crash_recovery(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    import time
    (tmp_path/"000.waiting").write_text("crashed")
    order = []
    def work(i):
        with agent.resource_slot(tmp_path,1):
            order.append(i)
    with ThreadPoolExecutor(3) as pool:
        with agent.resource_slot(tmp_path,1):
            for i in range(3):
                pool.submit(work,i)
                deadline = time.monotonic()+3
                while len(list(tmp_path.glob("*.waiting"))) < i+2:
                    assert time.monotonic() < deadline
                    time.sleep(.01)
            assert not order
    assert order == [0,1,2]


def test_feishu_lost_response_never_creates_twice(tmp_path,monkeypatch):
    from pipeline import feishu_sync as f, topic_rounds
    monkeypatch.setattr(f,"job_dir",lambda b:tmp_path)
    monkeypatch.setattr(topic_rounds,"record_batch_key",lambda b:b)
    records = [{"fields":{f.COL_INDEX:i, f.COL_TITLE:str(i)}} for i in [1,2]]
    remote = []
    created = []
    def post(*args):
        created.append(args)
        remote.extend(dict(r,record_id=str(i)) for i,r in enumerate(reversed(records)))
        raise TimeoutError
    monkeypatch.setattr(f,"_api",post)
    monkeypatch.setattr(dd.d,"fetch_records",lambda _:remote)
    with pytest.raises(TimeoutError):
        f._publish_editor_rows("b",records,"base")
    assert f._publish_editor_rows("b",records,"base") == remote[::-1]
    remote.pop()
    with pytest.raises(f.FeishuError):
        f._publish_editor_rows("b",records,"base")
    assert len(created) == 1


@pytest.mark.parametrize("review", [False, True])
def test_one_failed_video_others_upload_and_resume(tmp_path, monkeypatch, review):
    from contextlib import nullcontext
    ids = ["r1","r2","r3"]
    rows = [dict(recordId=r,index=i) for i,r in enumerate(ids,1)]
    plans = [dict(row,reviewDraft={"wholeSentenceCleanup":{"entryFingerprint":"c"}}) for row in rows]
    state = dict(phase="ready",passedRecordIds=ids,fingerprint="s",reviewFingerprint="review")
    manifest = dict(orchestration=dict(runId="test"))
    task = dict(taskFingerprint="t",items=rows)
    remote = {r:dict(record_id=r,fields={}) for r in ids}
    for obj, name in [(workflow,"workflow_lock"),(dd.d,"draft_lock"),(dd.d,"serial_draft_lock")]:
        monkeypatch.setattr(obj,name,lambda *a,**kw:nullcontext())
    monkeypatch.setattr(dd,"read_manifest",lambda _:manifest)
    monkeypatch.setattr(dd,"job_dir",lambda _:tmp_path)
    monkeypatch.setattr(dd.fv,"load_state",lambda _:state.copy())
    monkeypatch.setattr(dd.fv,"state_path",lambda _:tmp_path/"state.json")
    monkeypatch.setattr(dd.fv,"_check_run",lambda *a:None)
    monkeypatch.setattr(dd.fv,"_save",lambda *a:None)
    monkeypatch.setattr(dd,"prepare",lambda *a,**kw:(rows,plans,task,{}))
    monkeypatch.setattr(dd,"with_sticker",lambda d,m,p,i:p)
    monkeypatch.setattr(dd.d,"source_identity",lambda _: {})
    monkeypatch.setattr(dd.d,"fetch_records",lambda _:list(remote.values()))
    monkeypatch.setattr(dd.d,"probe",lambda _:{"sha256":"ok"})
    monkeypatch.setattr(dd.d.f,"_target",lambda _:("base","table",{}))
    monkeypatch.setattr(dd.d.f,"_api",lambda m,p:dict(record=remote[p.split("/")[-1]]))
    monkeypatch.setattr(dd.d,"view",lambda r:rows[ids.index(r["record_id"])])
    monkeypatch.setattr(dd.d,"upload_media",lambda path,*_:str(path))
    def attach(b,row,token,field,path):
        remote[row["recordId"]]["fields"][field] = [{"file_token":token}]
    monkeypatch.setattr(dd.d,"attach",attach)
    attempts = []
    def encode(b,p,m,w):
        rid = p["recordId"]
        attempts.append(rid)
        if rid=="r2" and attempts.count(rid)==1:
            raise RuntimeError("media error")
        return dict(recordId=rid,videoFile=rid,media={"sha256":"ok"},notice="")
    monkeypatch.setattr(dd,"encode",encode)
    report = dd.deliver("b")
    assert list(report["errors"]) == ["r2"]
    assert [r["recordId"] for r in report["outputs"]] == ["r1","r3"]
    if review:
        from pipeline import paused_editor
        selection = dict(ids=["r1","r3"], selected=["r3"], preserved={"r1":"r1","r3":"r3"})
        monkeypatch.setattr(paused_editor, "scope", lambda m, s: selection)
        write_json(tmp_path / dd.st.TASK, {"recordIds":ids})
    result = dd.deliver("b")
    assert attempts == (ids if review else ids + ["r2"]) and result["phase"] == "uploaded"
    if review:
        assert result["durationPassedRecordIds"] == ids
        assert result["passedRecordIds"] == ["r1", "r3"]
        assert result["pausedEditor"]["selected"] == ["r3"]
        assert [x["recordId"] for x in result["uploadedOutputs"]] == ["r1","r3"]
    assert result["humanSubtitlesApproved"] is False


def test_window_boundaries_keep_complete_six_minute_clips():
    rows = [dict(start_time=i*1000,end_time=(i+1)*1000) for i in range(3720)]
    windows = ft.balanced_windows(rows, 35*60000)
    assert len(windows) == 2
    assert all(any(a <= i and i+359 <= b for a,b in windows) for i in range(len(rows)-359))


def test_correction_packs_gaps_without_billing_for_unselected_text(monkeypatch):
    rows, _, p = passage()
    monkeypatch.setattr(ft.correction,"protected_lexicon_terms",lambda *a,**kw:[])
    calls = []
    def ask(prompt,material):
        calls.append([i for i,_ in material["source"]])
        return {"edits":[]}
    ft.refine(rows,[p,dict(p,startUtteranceIndex=6,endUtteranceIndex=7)],{},ask)
    assert calls == [[0,1,2,3,6,7]]


def test_registration_and_handoff(tmp_path,monkeypatch):
    from pipeline import config, subtitle_recheck
    from pipeline.core import job
    monkeypatch.setattr(config,"FEISHU_CHEN_ANYI_TABLE_ID","tbl_test")
    monkeypatch.setattr(config,"FEISHU_BASE_TOKEN","base_test")
    monkeypatch.setattr(job,"JOBS_DIR",tmp_path/"jobs")
    monkeypatch.setattr(job,"SOURCE_MANIFEST",tmp_path/"sources.json")
    monkeypatch.setattr(workflow,"feishu_configured",lambda:False)
    monkeypatch.setattr(workflow,"_validate_transcription_duration",lambda *a:None)
    video = tmp_path/"sample.mp4"
    video.write_bytes(b"test")
    b = workflow.ingest(str(video),workflow_version="v3-fast")["batchId"]
    assert job.read_manifest(b)["isolatedTopics"]["editorWindowMs"] == 35*60000
    assert job.read_manifest(b)["isolatedTopics"]["longReview"] is True
    assert job.read_manifest(b)["isolatedTopics"]["stagedEditor"] is True
    assert job.read_manifest(b)["isolatedTopics"]["evidenceFirstReview"] is False
    assert job.read_manifest(b)["isolatedTopics"]["fiveDimensionReview"] is False
    assert workflow.next_action(b)["step"] == "transcribe"
    job.update_manifest(b,stage="transcribed")
    assert workflow.next_action(b)["step"] == "fast_topics"
    assert not subtitle_recheck.enabled(job.read_manifest(b))
    job.update_manifest(b,stage="awaiting_selection")
    assert workflow.next_action(b)["step"] == "formal_v2_prepare_drafts"
    state = dict(phase="ready",passedRecordIds=["r"])
    monkeypatch.setattr(formal_v2,"load_state",lambda m:state)
    assert workflow.next_action(b)["step"] == "fast_draft_delivery"
    state.update(phase="uploaded",uploadedOutputs=[{"recordId":"r"}])
    result = workflow.next_action(b)
    assert result["action"] == "wait_human" and result["humanSubtitlesApproved"] is False
    assert result["waitingFor"] == "teacher" and "V3" in result["replyText"]


def test_renderer_refuses_editor_for_formal_or_approved_video():
    import subprocess
    from pathlib import Path
    code = """
      import assert from 'node:assert/strict';
      import {isEditorDraft} from './scripts/runtime/packages/newcut-core/src/contracts.mjs';
      const reviewDraft = {resolution:'720p',humanSubtitlesApproved:false,stickerRequired:true};
      const teacherSticker = {visualPolicyVersion:'draft-editor-v3',index:1,recordId:'r',
                             placementZone:'right-middle',reason:'clear'};
      const clip = {reviewDraft,teacherSticker,index:1,recordId:'r',draftSubtitles:[]};
      assert.equal(isEditorDraft(clip),true);
      for (const mod of [{resolution:'1080p'},{humanSubtitlesApproved:true},{stickerRequired:false}]) {
        assert.throws(()=>isEditorDraft({...clip,reviewDraft:{...reviewDraft,...mod}}));
      }
      assert.throws(()=>isEditorDraft({...clip,approvedSubtitles:[]}));
      assert.throws(()=>isEditorDraft({...clip,recordId:'another'}));
    """
    subprocess.run([str(dd.d.NODE_EXE),"--input-type=module","-e",code],check=True,
                   cwd=Path(__file__).resolve().parents[1])


def test_cleanup_repair_keeps_unchanged_request_and_receipt(monkeypatch):
    from pipeline import review_draft_subtitle_agent as cleaner
    items = [dict(index=i, recordId=str(i), title="题", evidenceFingerprint="e",
                  sentences=[dict(utteranceIndex=1,startMs=1,endMs=2,text="原话")]) for i in [1,2]]
    task = dict(batchId="b",taskFingerprint="test",items=items)
    original = cleaner._requests(task,1,None)
    monkeypatch.setattr(cleaner._cleanup(),"compile_decisions",lambda *a:None)
    receipts = [dict(result=dict(index=i,recordId=str(i),evidenceFingerprint="e",
                                decisions=[dict(utteranceIndex=i,decision="keep")])) for i in [1,2]]
    errors = cleaner._invalid_records(task,original,receipts)
    assert set(errors) == {"2"}
    retry = cleaner._requests(task,2,errors)
    assert retry[0] == original[0] and retry[1]["taskId"].endswith("-p2")


def test_status_separates_local_topics_and_visible_attachments(tmp_path,monkeypatch):
    monkeypatch.setattr(queue,"job_dir",lambda _:tmp_path)
    monkeypatch.setattr(queue,"read_manifest",lambda _:dict(batchId="b",stage="awaiting_selection",
                         orchestration=dict(workflowVersion="v3-fast")))
    monkeypatch.setattr(formal_v2,"state_path",lambda _:tmp_path/"state.json")
    for step,finish in [("titles",3),("push_feishu",5)]:
        write_json(tmp_path/"v3-stages"/f"{step}.json",dict(round="b",step=step,queued=1,
                   status="ok",finished=finish))
    write_json(tmp_path/"state.json",dict(phase="ready",passedRecordIds=["a","b"]))
    write_json(tmp_path/"editor-progress.json",dict(outputs=[dict(verifiedAt=7)]))
    result = queue.status("b")
    assert result["secondsFromQueue"] == {"titles":2,"push_feishu":4,"firstDraft":6}
    assert result["confirmed"] == 1 and result["expected"] == 2
