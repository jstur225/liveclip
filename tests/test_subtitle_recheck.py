import copy

import pytest


@pytest.mark.parametrize('before,after,audio,pairs', [
    ('得8级', '得八ji', '得八级', [('a', '得8级', '得八ji'), ('b', '得八级', '得八ji')]),
    ('七麦伦', '七脉lun', '七麦伦', [('a', '七麦伦', '七脉lun')]),
    ('玉容', 'xx', '玉荣', [('a', '玉容', 'xx')]),
])
def test_approved_whole_term_does_not_return_to_human_review(before, after, audio, pairs):
    from pipeline.subtitle_resolution import _validated
    snapshot = build_snapshot(pairs)
    issue = {'utteranceIndex': 0, 'originalQuote': before, 'suggestion': '',
             'secondaryQuote': audio, 'audioEvidence': {'text': audio}}
    result = {'corrections': [], 'retained': [],
              'unresolved': [{'issueId': 0, 'reason': '无法确认拼音展示是否获批'}]}
    patches, retained, unresolved = _validated(result, [issue], {0: {'approvedText': before}}, snapshot)
    assert len(patches) == 1 and patches[0]['after'] == after
    assert not retained and not unresolved
    assert not patches[0]['requiresContextVerification']


def test_approved_target_is_retained_but_numeric_conflict_and_partial_sentence_remain_pending():
    from pipeline.subtitle_resolution import _validated
    snapshot = build_snapshot([('a', '得8级', '得八ji'), ('b', '得八级', '得八ji')])
    for original, audio, cleared in [('得八ji', '得八级', True),
                                     ('得8级', '得9级', False),
                                     ('得8级又把自己', '得八级又把自己', False)]:
        issue = {'utteranceIndex': 0, 'originalQuote': original, 'suggestion': '',
                 'secondaryQuote': audio, 'audioEvidence': {'text': audio}}
        result = {'corrections': [], 'retained': [],
                  'unresolved': [{'issueId': 0, 'reason': '仍有其他语义疑点'}]}
        patches, retained, pending = _validated(result, [issue], {0: {'approvedText': original}}, snapshot)
        assert not patches
        assert bool(retained) is cleared and bool(pending) is not cleared


def test_duplicate_approved_terms_merge_even_when_display_length_changes():
    from pipeline.subtitle_resolution import _validated
    issue = {'utteranceIndex': 0, 'originalQuote': '七麦伦', 'suggestion': '',
             'secondaryQuote': '七麦伦', 'audioEvidence': {'text': '七麦伦'}}
    result = {'corrections': [], 'retained': [], 'unresolved': [
        {'issueId': 0, 'reason': '同音字未定'}, {'issueId': 1, 'reason': '重复同音字未定'}]}
    patches, retained, pending = _validated(result, [issue, issue], {0: {'approvedText': '七麦伦'}},
                                           build_snapshot([('a', '七麦伦', '七脉lun')]))
    assert len(patches) == 1 and patches[0]['issueIds'] == [0, 1]
    assert not retained and not pending


@pytest.mark.parametrize('accepted', [True, False])
def test_new_person_name_is_anonymized_only_after_independent_role_confirmation(tmp_path, accepted):
    from pipeline.subtitle_resolution import resolve_report
    text = '玉容去通知下一节课。'
    source = {'text': text, 'start_time': 0, 'end_time': 5000,
              'words': [{'text': char, 'start_time': i * 400, 'end_time': (i + 1) * 400}
                        for i, char in enumerate(text.rstrip('。'))]}
    issue = {'utteranceIndex': 0, 'startMs': 0, 'endMs': 5000, 'originalQuote': '玉容',
             'secondaryQuote': '玉荣', 'suggestion': '',
             'audioEvidence': {'text': '玉荣去通知下一节课'}}
    report = {'batchId': 'b1', 'items': [{'index': 1, 'status': 'complete', 'issues': [issue]}]}
    rows = [{'index': 1, 'content': '[00:00:00] ' + text}]
    review = {'items': [{'topicIndex': 1, 'effectiveCandidate': {
        'startUtteranceIndex': 0, 'endUtteranceIndex': 0}}]}
    calls = []
    def execute(directory, task, prompt, material):
        calls.append(material)
        if 'proposedCorrections' in material:
            assert material['proposedCorrections'][0]['evidenceType'] == 'person_name'
            return {'sessionId': 'independent-verifier', 'result': {
                'approved': [0] if accepted else [],
                'unresolved': [] if accepted else [{'correctionId': 0, 'reason': '也可能为普通衔接词'}]}}
        return {'sessionId': 'proposer', 'result': {'retained': [], 'unresolved': [], 'corrections': [{
            'issueIds': [0], 'utteranceIndex': 0, 'before': '玉容', 'after': 'xx',
            'confidence': 'high', 'reason': '通知下一节课时点名助教',
            'evidenceType': 'person_name', 'contextQuote': '玉容去通知下一节课'}]}}
    resolve_report(tmp_path, report, rows, [source], review, build_snapshot([]), execute)
    assert len(calls) == 2
    if not accepted:
        assert rows[0]['content'] == '[00:00:00] ' + text
        assert report['items'][0]['issues'] and not report['items'][0]['automaticCorrections']
        return
    assert rows[0]['content'] == '[00:00:00] xx去通知下一节课。'
    assert report['items'][0]['issues'] == []
    assert report['items'][0]['automaticCorrections'][0]['verificationSessionId'] == 'independent-verifier'


def test_person_name_policy_cannot_mask_the_fixed_ip_or_use_another_placeholder():
    from pipeline.subtitle_resolution import _validated, ResolutionError
    for before, after in [('陈安逸老师', 'xx'), ('陈安逸', 'xx'), ('玉容', '某人')]:
        issue = {'utteranceIndex': 0, 'originalQuote': before, 'suggestion': '',
                 'audioEvidence': {'text': before + '通知下一节课'}}
        result = {'retained': [], 'unresolved': [], 'corrections': [{
            'issueIds': [0], 'utteranceIndex': 0, 'before': before, 'after': after,
            'confidence': 'high', 'reason': '人物称呼', 'evidenceType': 'person_name',
            'contextQuote': before + '通知下一节课'}]}
        with pytest.raises(ResolutionError, match='姓名匿名'):
            _validated(result, [issue], {0: {'approvedText': before + '通知下一节课'}}, build_snapshot([]))

from pipeline import config, feishu_sync as feishu, subtitle_recheck as recheck, workflow
from pipeline.core import job
from pipeline.core.utils import ms_to_clock, read_json, write_json
from pipeline.correction_lexicon import build_snapshot
from pipeline.subtitle_asr import SubtitleAsrError, normalize_recognition, validate_segments


class Recognizer:
    configuration = {"backend": "test-paraformer", "files": []}

    def __init__(self):
        self.calls = []

    def __call__(self, source, output, start, end):
        self.calls.append((start, end))
        return [{"startMs": start + 1, "endMs": end - 1, "text": "团队分工需要明确折任。"}]


class Lexicon:
    def fetch(self):
        return build_snapshot([], fetched_at="test")


def compare(directory, task, instructions, material):
    if "issues" in material:
        return {"sessionId": "test-" + task, "result": {"corrections": [], "retained": [],
            "unresolved": [{"issueId": issue["issueId"], "reason": "证据仍有不同解释，需要核听"}
                           for issue in material["issues"]]}}
    original = material["original"]
    return {"sessionId": "test-" + task, "result": {
        "reviewedIndexes": [row["index"] for row in original],
        "issues": [{"utteranceIndex": row["index"], "originalQuote": "责任",
                    "secondaryQuote": "折任", "segmentIndex": 0, "suggestion": "责任",
                    "reason": "两次识别对同音词的写法不同，需要核听"} for row in original]}}


@pytest.fixture
def batch(tmp_path, monkeypatch):
    monkeypatch.setattr(job, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(job, "SOURCE_MANIFEST", tmp_path / "sources.json")
    monkeypatch.setattr(config, "FEISHU_TABLE_ID", "tbl_test")
    monkeypatch.setattr(config, "FEISHU_CHEN_ANYI_TABLE_ID", "tbl_test")
    source = tmp_path / "source.mov"
    source.write_bytes(b"fixture-media")
    batch_id = job.create_job(str(source))["batchId"]
    job.update_manifest(batch_id, stage="awaiting_selection", subtitle_recheck=recheck.POLICY,
                        artifacts={"mediaDurationMs": 60000})
    directory = job.job_dir(batch_id)
    utterances = [{"start_time": i * 15000, "end_time": i * 15000 + 6000,
                   "text": "团队分工需要明确责任。"} for i in range(4)]
    write_json(directory / "semantic-source.json", {"result": {"utterances": utterances}})
    rows, items = [], []
    for index, start, end in ((1, 0, 3), (2, 1, 3)):
        rows.append({"index": index, "batchId": batch_id, "status": "选中", "recordId": f"rec{index}",
                     "title": "标题", "content": "\n".join(
                         f"[{ms_to_clock(row['start_time'], with_ms=False)}] {row['text']}"
                         for row in utterances[start:end + 1]),
                     "uRange": f"U{start:04d} - U{end:04d}", recheck.ROW_KEY: recheck.PENDING_TEXT})
        items.append({"topicIndex": index, "decision": "pass", "effectiveCandidate": {
            "startUtteranceIndex": start, "endUtteranceIndex": end}})
    rows.append({"index": 3, "batchId": batch_id, "status": "弃选", "recordId": "rec3", "content": "旧稿"})
    report = {"items": items}
    monkeypatch.setattr(recheck, "load_report", lambda _: report)
    write_json(directory / "feishu-rows.json", {"batchId": batch_id, "rows": rows})
    return batch_id, directory, rows


def run(batch, **kwargs):
    return recheck.run(batch[0], recognizer=kwargs.pop("recognizer", Recognizer()),
                       execute=kwargs.pop("execute", compare), lexicon_client=Lexicon(), **kwargs)


def test_formal_recheck_consumes_accepted_draft_discovery_without_recognition_or_comparison(batch, monkeypatch):
    from pipeline import review_draft_handoff
    class NoInference(Recognizer):
        def __call__(self, *args):
            raise AssertionError('accepted draft must not repeat audio recognition')
    def saved(directory,row,*args):
        return {'index':row['index'],'status':'complete','issues':[], 'windows':[],
                'draftDiscoveryFingerprint':'verified-discovery'}
    monkeypatch.setattr(review_draft_handoff,'formal_item',saved)
    def no_comparison(*args):
        raise AssertionError('accepted draft must not repeat difference discovery')
    result=run(batch,recognizer=NoInference(),execute=no_comparison)
    assert result['status']=='complete'
    assert all(x['draftDiscoveryFingerprint']=='verified-discovery' for x in result['items'])


def test_mother_refinement_also_consumes_accepted_draft_without_another_pass(batch, monkeypatch):
    from pipeline import review_draft_handoff, subtitle_adjudication
    batch_id,directory,_=batch
    job.update_manifest(batch_id,isolated_topics={subtitle_adjudication.POLICY_KEY:True})
    monkeypatch.setattr(subtitle_adjudication,'refinement_fingerprint',lambda *args:'mother-fixture')
    monkeypatch.setattr(recheck.CorrectionLexiconClient,'from_config',lambda:Lexicon())
    for rid in ('rec1','rec2'):
        write_json(directory/'review-draft-recheck'/'handoff'/f'{rid}.json',{})
    monkeypatch.setattr(review_draft_handoff,'formal_item',lambda directory,row,*args:{
        'index':row['index'],'status':'complete','issues':[], 'windows':[], 'draftDiscoveryFingerprint':'verified-discovery'})
    def forbidden(*args,**kwargs):
        raise AssertionError('accepted draft must not repeat mother topic refinement')
    monkeypatch.setattr(subtitle_adjudication,'refine_topic',forbidden)
    result=run(batch,execute=forbidden)
    assert result['status']=='complete'
    assert all(x['draftDiscoveryFingerprint']=='verified-discovery' for x in result['items'])


def test_recognition_is_independent_cached_and_preserves_the_current_draft(batch):
    recognizer = Recognizer()
    first = run(batch, recognizer=recognizer)
    assert first["status"] == "complete"
    assert len(recognizer.calls) == 2  # Shared source windows across overlapping topics.
    rows = read_json(batch[1] / "feishu-rows.json")["rows"]
    for old, new in zip(batch[2], rows):
        assert {k: v for k, v in new.items() if k != recheck.ROW_KEY} == {
            k: v for k, v in old.items() if k != recheck.ROW_KEY}
    assert "[00:00:15]" in rows[0][recheck.ROW_KEY]
    assert "原稿“责任”｜二次识别“折任”" in rows[0][recheck.ROW_KEY]
    assert recheck.ROW_KEY not in rows[-1]
    run(batch, recognizer=recognizer)
    assert len(recognizer.calls) == 2
    assert recheck.artifact_is_current(batch[0])


def test_complete_report_resumes_without_loading_asr_or_fetching_lexicon(batch, monkeypatch):
    run(batch)
    def forbidden():
        pytest.fail("completed recognition must resume from the verified report")
    monkeypatch.setattr(recheck, "ParaformerRecognizer", forbidden)
    assert recheck.run(batch[0])["status"] == "complete"


@pytest.mark.parametrize("adjudicated", [False, True])
def test_remaining_punctuation_doubt_is_published_at_the_source_time(batch, monkeypatch, adjudicated):
    from pipeline import subtitle_adjudication

    batch_id, directory, rows = batch
    source_path = directory / "semantic-source.json"
    source = read_json(source_path)
    original = source["result"]["utterances"][1]["text"]
    flagged = "上。本月的乙木，"
    source["result"]["utterances"][1]["text"] = flagged
    write_json(source_path, source)
    rows[0]["content"] = rows[0]["content"].replace(f"[00:00:15] {original}", f"[00:00:15] {flagged}")
    rows[1]["content"] = rows[1]["content"].replace(f"[00:00:15] {original}", "[00:00:15] 上，本月的乙木，")
    for row in rows[:2]:
        row["highlightContent"] = ""
    write_json(directory / "feishu-rows.json", {"batchId": batch_id, "rows": rows})

    if adjudicated:
        job.update_manifest(batch_id, isolated_topics={subtitle_adjudication.POLICY_KEY: True})
        monkeypatch.setattr(subtitle_adjudication, "refinement_fingerprint", lambda _: "fixture")
        monkeypatch.setattr(subtitle_adjudication, "refine_topic", lambda _, __, ___, row, **kwargs: {
            "afterContent": row["content"], "afterHighlightContent": "", "corrections": [],
            "targeted": [], "issues": [], "correctedLines": []})

    def no_issues(_, task, __, material):
        return {"sessionId": task, "result": {
            "reviewedIndexes": [row["index"] for row in material["original"]], "issues": []}}

    report = run(batch, execute=no_issues)
    assert report["status"] == "complete"
    first, second = report["items"]
    issue, = first["issues"]
    assert (issue["utteranceIndex"], issue["startMs"], issue["originalQuote"]) == (1, 15000, flagged)
    assert second["issues"] == []
    saved = read_json(directory / "feishu-rows.json")["rows"]
    assert saved[0]["content"] == rows[0]["content"]
    assert "[00:00:15] 原稿“上。本月的乙木，”" in saved[0][recheck.ROW_KEY]
    assert "疑似句中错断" in saved[0][recheck.ROW_KEY]
    assert "二次识别“" not in saved[0][recheck.ROW_KEY]
    assert saved[1][recheck.ROW_KEY] == "无待核听项"
    assert recheck.artifact_is_current(batch_id)
    assert run(batch, execute=no_issues)["items"][0]["issues"] == [issue]
    remote, _ = mock_remote(batch, monkeypatch)
    recheck.publish(batch_id, copy.deepcopy(remote))
    assert recheck.publication_is_current(batch_id)
    assert remote[0][recheck.ROW_KEY] == saved[0][recheck.ROW_KEY]


def test_completed_empty_issues_and_failed_recognition_are_distinct(batch):
    def no_issues(directory, task, prompt, material):
        return {"sessionId": task, "result": {
            "reviewedIndexes": [row["index"] for row in material["original"]], "issues": []}}
    assert run(batch, execute=no_issues)["status"] == "complete"
    rows = read_json(batch[1] / "feishu-rows.json")["rows"]
    assert rows[0][recheck.ROW_KEY] == "无待核听项"
    assert recheck.artifact_is_current(batch[0])
    # A failed, differently configured backend cannot reuse the successful audio cache.
    class BrokenRecognizer(Recognizer):
        configuration = {"backend": "broken", "files": []}
        def __call__(self, *args):
            raise RuntimeError("simulated backend failure")
    assert run(batch, recognizer=BrokenRecognizer())["status"] == "failed"
    assert not recheck.artifact_is_current(batch[0])
    rows = read_json(batch[1] / "feishu-rows.json")["rows"]
    assert "失败，尚未完成" in rows[0][recheck.ROW_KEY]


def test_verified_silence_is_distinct_from_an_empty_recognition_response(batch):
    class SilentRecognizer(Recognizer):
        configuration = {"backend": "verified-silence", "files": []}
        def __call__(self, *args):
            return {"segments": [], "silenceConfirmed": True, "vadModel": "local-fsmn-vad"}
    def forbidden(*args):
        pytest.fail("verified silent windows do not need invented transcript evidence")
    report = run(batch, recognizer=SilentRecognizer(), execute=forbidden)
    assert report["status"] == "complete"
    assert all(item["issues"] for item in report["items"])
    assert "未检出人声" in report["items"][0]["issues"][0]["secondaryQuote"]
    with pytest.raises(SubtitleAsrError):
        normalize_recognition({"segments": []}, 0, 1000)


def test_stale_source_draft_and_rules_invalidate_the_report(batch, monkeypatch):
    run(batch)
    assert recheck.artifact_is_current(batch[0])
    rows = read_json(batch[1] / "feishu-rows.json")["rows"]
    for row in rows:
        row["index"] = str(row["index"])
    assert recheck.artifact_is_current(batch[0], rows)
    rows[0]["content"] += "新增文字"
    assert not recheck.artifact_is_current(batch[0], rows)
    monkeypatch.setattr(recheck, "INSTRUCTIONS", recheck.INSTRUCTIONS + "规则变更")
    assert not recheck.artifact_is_current(batch[0])


def test_source_file_change_invalidates_audio_receipts(batch):
    recognizer = Recognizer()
    run(batch, recognizer=recognizer)
    from pathlib import Path
    Path(job.read_manifest(batch[0])["sourcePath"]).write_bytes(b"different-source")
    assert not recheck.artifact_is_current(batch[0])
    run(batch, recognizer=recognizer)
    assert len(recognizer.calls) == 4


def test_bad_evidence_and_incomplete_window_coverage_fail_closed(batch):
    def incomplete(directory, task, prompt, material):
        return {"sessionId": task, "result": {"reviewedIndexes": [], "issues": []}}
    assert run(batch, execute=incomplete)["status"] == "failed"
    original = [{"index": 1, "text": "责任", "startMs": 0, "endMs": 1000}]
    secondary = [{"startMs": 0, "endMs": 1000, "text": "折任"}]
    bad = {"reviewedIndexes": [1], "issues": [{"utteranceIndex": 1, "originalQuote": "假原文",
        "secondaryQuote": "折任", "segmentIndex": 0, "suggestion": "责任", "reason": "这是一条假的引用证据"}]}
    with pytest.raises(recheck.SubtitleRecheckError, match="引语"):
        recheck.validate_comparison(bad, original, secondary)
    with pytest.raises(SubtitleAsrError, match="未返回文字"):
        validate_segments([], 0, 1000)
    with pytest.raises(SubtitleAsrError, match="越界"):
        validate_segments([{"startMs": 0, "endMs": 1001, "text": "越界"}], 0, 1000)


def test_local_draft_modified_during_comparison_is_not_overwritten(batch):
    def edit(directory, task, instructions, material):
        data = read_json(directory / "feishu-rows.json")
        data["rows"][0]["title"] = "人工正在修改的标题"
        write_json(directory / "feishu-rows.json", data)
        return compare(directory, task, instructions, material)
    with pytest.raises(recheck.SubtitleRecheckError, match="本地选题稿"):
        run(batch, execute=edit)
    assert read_json(batch[1] / "feishu-rows.json")["rows"][0]["title"] == "人工正在修改的标题"


def mock_remote(batch, monkeypatch):
    remote = copy.deepcopy(batch[2])
    updates = []
    monkeypatch.setattr(feishu, "_target", lambda _: ("base", "table", {}))
    monkeypatch.setattr(feishu, "require_subtitle_doubt_field", lambda *args: None)
    monkeypatch.setattr(feishu, "fetch_remote_rows", lambda _: copy.deepcopy(remote))
    def update(payload, batch_id):
        updates.extend(payload)
        for change in payload:
            assert set(change["fields"]) == {recheck.COL_DOUBTS}
            row = next(row for row in remote if row["recordId"] == change["record_id"])
            row[recheck.ROW_KEY] = change["fields"][recheck.COL_DOUBTS]
    monkeypatch.setattr(feishu, "_batch_update_for_job", update)
    return remote, updates


def test_remote_write_is_column_only_and_retry_is_idempotent(batch, monkeypatch):
    run(batch)
    assert not recheck.publication_is_current(batch[0])
    remote, updates = mock_remote(batch, monkeypatch)
    recheck.publish(batch[0], copy.deepcopy(remote))
    assert len(updates) == 2
    assert remote[0]["content"] == batch[2][0]["content"]
    assert recheck.publication_is_current(batch[0])
    recheck.publish(batch[0], copy.deepcopy(remote))
    assert len(updates) == 2


def test_failed_remote_publish_does_not_let_controller_skip_recheck(batch, monkeypatch):
    run(batch)
    monkeypatch.setattr(workflow, "_validate_transcription_duration", lambda *args: None)
    monkeypatch.setattr(workflow, "feishu_configured", lambda: True)
    assert workflow.next_action(batch[0])["step"] == "subtitle_recheck"
    assert "--publish" in workflow.next_action(batch[0])["command"]["argv"]


def test_publish_retry_recovers_after_write_succeeded_but_readback_failed(batch, monkeypatch):
    run(batch)
    remote, updates = mock_remote(batch, monkeypatch)
    before = copy.deepcopy(remote)
    reads = []
    def fetch(batch_id):
        reads.append(batch_id)
        if len(reads) == 2:
            raise feishu.FeishuError("simulated readback failure")
        return copy.deepcopy(remote)
    monkeypatch.setattr(feishu, "fetch_remote_rows", fetch)
    with pytest.raises(feishu.FeishuError, match="readback failure"):
        recheck.publish(batch[0], before)
    assert not recheck.publication_is_current(batch[0])
    monkeypatch.setattr(feishu, "fetch_remote_rows", lambda _: copy.deepcopy(remote))
    recheck.publish(batch[0], copy.deepcopy(remote))
    assert len(updates) == 2
    assert recheck.publication_is_current(batch[0])


def test_running_task_lock_prevents_duplicate_work(batch):
    (batch[1] / ".subtitle-recheck.lock").write_text("another-owner", encoding="utf-8")
    with pytest.raises(recheck.SubtitleRecheckError, match="已有任务执行"):
        run(batch)


@pytest.mark.parametrize("field,value", [("content", "人工改稿"), (recheck.ROW_KEY, "人工核听备注"),
                                         ("recordId", "another-record")])
def test_remote_changes_during_recognition_abort_before_write(batch, monkeypatch, field, value):
    run(batch)
    remote, updates = mock_remote(batch, monkeypatch)
    before = copy.deepcopy(remote)
    remote[0][field] = value
    with pytest.raises(recheck.SubtitleRecheckError, match="已被修改"):
        recheck.publish(batch[0], before)
    assert updates == []


def test_existing_human_doubt_notes_are_preserved(batch, monkeypatch):
    run(batch)
    remote, updates = mock_remote(batch, monkeypatch)
    remote[0][recheck.ROW_KEY] = "我已经确认该处正确"
    with pytest.raises(recheck.SubtitleRecheckError, match="人工修改"):
        recheck.publish(batch[0], copy.deepcopy(remote))
    assert updates == []


def test_field_schema_is_checked_without_mutation(monkeypatch):
    calls = []
    def api(method, path):
        calls.append(method)
        return {"items": [{"field_name": recheck.COL_DOUBTS, "type": 2}]}
    monkeypatch.setattr(feishu, "_api", api)
    with pytest.raises(feishu.FeishuError, match="文本字段"):
        feishu.require_subtitle_doubt_field("base", "table")
    assert calls == ["GET"]


def test_controller_rechecks_before_freezing_then_keeps_human_confirmation(batch, monkeypatch):
    batch_id, directory, rows = batch
    monkeypatch.setattr(workflow, "_validate_transcription_duration", lambda *args: None)
    monkeypatch.setattr(workflow, "feishu_configured", lambda: False)
    action = workflow.next_action(batch_id)
    assert action["step"] == "subtitle_recheck"
    assert "pipeline.subtitle_recheck" in action["command"]["argv"]
    run(batch)
    # This fixture exercises the legacy selection wait with the new optional node.
    manifest = job.read_manifest(batch_id)
    assert not manifest.get("orchestration", {}).get("selectedIndexes")
    job.update_manifest(batch_id, artifacts={"highlightSelectionAudit": "highlight-selection-audit.json"})
    write_json(directory / "highlight-selection-audit.json", {})
    assert workflow.next_action(batch_id)["waitingFor"] == "teacher"


def pending_batch(batch):
    job.update_manifest(batch[0], isolated_topics={
        'version': 1, 'enabled': True, 'backend': 'fresh-hermes-no-tools-v1', 'humanTopicReview': True})
    for row in batch[2][:2]:
        row['status'] = '待选'
    write_json(batch[1] / 'feishu-rows.json', {'batchId': batch[0], 'rows': batch[2]})


def test_pending_ai_passes_recheck_once_and_human_status_changes_keep_coverage(batch):
    pending_batch(batch)
    batch[2][2]['status'] = '待选'  # A row without an AI pass must still be excluded.
    report = run(batch)
    assert report['includePending'] and {i['index'] for i in report['items']} == {1, 2}
    rows = read_json(batch[1] / 'feishu-rows.json')['rows']
    assert rows[0]['status'] == rows[1]['status'] == '待选'
    rows[0]['status'], rows[1]['status'] = '选中', '弃选'
    assert recheck.artifact_is_current(batch[0], rows)
    rows[1]['content'] = '弃选条目的后续修改不影响已选项'
    assert recheck.artifact_is_current(batch[0], rows)
    rows[1]['status'] = '选中'
    assert not recheck.artifact_is_current(batch[0], rows)


def test_newly_reactivated_unchecked_topic_cannot_bypass_subtitle_gate(batch):
    pending_batch(batch)
    batch[2][1]['status'] = '弃选'
    report = run(batch, rows=batch[2])
    assert [i['index'] for i in report['items']] == [1]
    rows = read_json(batch[1] / 'feishu-rows.json')['rows']
    rows[1]['status'] = '选中'
    assert not recheck.artifact_is_current(batch[0], rows)


def test_human_can_select_or_reject_during_pending_subtitle_check(batch, monkeypatch):
    pending_batch(batch)
    run(batch)
    remote, updates = mock_remote(batch, monkeypatch)
    before = copy.deepcopy(remote)
    remote[0]['status'], remote[1]['status'] = '选中', '弃选'
    recheck.publish(batch[0], before)
    assert len(updates) == 2
    assert remote[0]['status'] == '选中' and remote[1]['status'] == '弃选'
    assert recheck.artifact_is_current(batch[0], remote)


def test_pending_review_progress_sync_preserves_ai_rejected_rows(batch, monkeypatch):
    from pipeline import topic_review
    pending_batch(batch)
    monkeypatch.setattr(topic_review, 'load_report', recheck.load_report)
    monkeypatch.setattr(workflow, '_validate_transcription_duration', lambda *_: None)
    monkeypatch.setattr(workflow, 'feishu_configured', lambda: True)
    orchestration = workflow._orchestration(job.read_manifest(batch[0]))
    orchestration['state'] = 'waiting_topic_review'
    job.update_manifest(batch[0], orchestration=orchestration)
    updates = []
    monkeypatch.setattr(feishu, 'update_production_progress',
                        lambda batch_id, status, note, indexes: updates.append(indexes))
    monkeypatch.setattr(feishu, 'cmd_mirror', lambda *_: None)
    workflow.reconcile(batch[0])
    assert updates == [[1, 2]]


def test_audio_windows_cover_source_gaps_and_use_absolute_times():
    rows = [{"start_time": 100000, "end_time": 110000}, {"start_time": 150000, "end_time": 160000}]
    windows = recheck.audio_windows(rows, 162000)
    assert windows[0]["startMs"] <= 100000
    assert windows[0]["endMs"] >= windows[1]["startMs"]
    assert windows[-1]["endMs"] == 162000
    assert all(window["endMs"] - window["startMs"] <= 34000 for window in windows)


@pytest.fixture
def correctable_batch(batch):
    path = batch[1] / "semantic-source.json"
    source = read_json(path)
    for row in source["result"]["utterances"]:
        row["text"] = row["text"].replace("责任", "折任")
        chars = list(row["text"].rstrip("。"))
        step = (row["end_time"] - row["start_time"]) / len(chars)
        row["words"] = [{"text": char, "start_time": round(row["start_time"] + i * step),
                         "end_time": round(row["start_time"] + (i + 1) * step)} for i, char in enumerate(chars)]
    write_json(path, source)
    for row in batch[2]:
        row["content"] = row["content"].replace("责任", "折任")
    write_json(batch[1] / "feishu-rows.json", {"batchId": batch[0], "rows": batch[2]})
    return batch


class CorrectRecognizer(Recognizer):
    def __call__(self, source, output, start, end):
        self.calls.append((start, end))
        return [{"startMs": start + 1, "endMs": end - 1, "text": "团队分工需要明确责任。"}]


def automatic_compare(directory, task, instructions, material):
    if "issues" in material:
        return {"sessionId": task, "result": {"retained": [], "unresolved": [],
            "corrections": [{"issueIds": [issue["issueId"]], "utteranceIndex": issue["utteranceIndex"],
                             "before": "折任", "after": "责任", "confidence": "high",
                             "reason": "两轮判断与二次识别一致，团队责任语义明确"} for issue in material["issues"]]}}
    result = compare(directory, task, instructions, material)
    for issue in result["result"]["issues"]:
        issue.update(originalQuote="折任", secondaryQuote="责任", suggestion="责任")
    return result


def test_evidenced_typo_is_fixed_in_content_and_removed_from_doubts(correctable_batch):
    batch = correctable_batch
    batch[2][0]["content"] = batch[2][0]["content"].replace("团队", "团队的", 1)
    report = run(batch, rows=batch[2], recognizer=CorrectRecognizer(), execute=automatic_compare)
    assert report["status"] == "complete"
    assert len(report["items"][0]["automaticCorrections"]) == 4
    assert all(not item["issues"] for item in report["items"])
    rows = read_json(batch[1] / "feishu-rows.json")["rows"]
    assert "明确责任" in rows[0]["content"] and "折任" not in rows[0]["content"]
    assert "团队的" in rows[0]["content"]  # Preserve earlier human wording.
    assert rows[0][recheck.ROW_KEY] == "自动修正4项｜无待核听项"
    assert recheck.artifact_is_current(batch[0])


def test_automatic_content_write_is_verified_and_retriable(correctable_batch, monkeypatch):
    batch = correctable_batch
    run(batch, recognizer=CorrectRecognizer(), execute=automatic_compare)
    remote, updates = mock_remote(batch, monkeypatch)
    def apply(payload, batch_id):
        updates.extend(payload)
        for change in payload:
            assert set(change["fields"]) == {"内容", recheck.COL_DOUBTS}
            row = next(row for row in remote if row["recordId"] == change["record_id"])
            row["content"] = change["fields"]["内容"]
            row[recheck.ROW_KEY] = change["fields"][recheck.COL_DOUBTS]
    monkeypatch.setattr(feishu, "_batch_update_for_job", apply)
    recheck.publish(batch[0], copy.deepcopy(remote))
    assert "折任" not in remote[0]["content"]
    recheck.publish(batch[0], copy.deepcopy(remote))
    assert len(updates) == 2


def test_precise_highlight_keeps_audited_times_after_auto_correction(correctable_batch):
    from pipeline.subtitle_reader import _compile_highlight_choice, align_content, parse_approved_content
    batch = correctable_batch
    source = read_json(batch[1] / "semantic-source.json")["result"]["utterances"]
    hook = {"startUtteranceIndex": 1, "endUtteranceIndex": 1, "quote": "明确折任",
            "sourceStartMs": 18600, "sourceEndMs": 21000, "reason": "原始片内高光"}
    recheck.load_report(batch[0])["items"][0]["effectiveCandidate"]["hook"] = hook
    batch[2][0]["highlightContent"] = "[00:00:15] 明确折任"
    report = run(batch, rows=batch[2], recognizer=CorrectRecognizer(), execute=automatic_compare)
    assert report["status"] == "complete"
    row = read_json(batch[1] / "feishu-rows.json")["rows"][0]
    assert row["highlightContent"] == "[00:00:15] 明确责任"
    aligned = align_content(parse_approved_content(row["content"], clip_index=1), source, start=0, end=3, clip_index=1)
    result = _compile_highlight_choice(row, aligned, source, clip_index=1, body_start_index=0,
                                       locked_hook=hook, batch_id=batch[0])
    assert result["hook"]["sourceStartMs"] == 18600
    assert result["hook"]["sourceEndMs"] == 21000


def test_auto_correction_requires_consensus_and_exact_audio_evidence():
    from pipeline.subtitle_resolution import _validated, ResolutionError
    issue = {"utteranceIndex": 43, "originalQuote": "产品先", "suggestion": "产品线",
             "audioEvidence": {"text": "产品线进行改革"}}
    lines = {43: {"approvedText": "产品先进行改革"}}
    result = {"corrections": [{"issueIds": [0], "utteranceIndex": 43, "before": "产品先",
                              "after": "产品线", "confidence": "high", "reason": "同音错字，上下文明确"}],
              "retained": [], "unresolved": []}
    patches, _, _ = _validated(result, [issue], lines, Lexicon().fetch())
    assert patches[0]["after"] == "产品线"
    result["corrections"][0]["after"] = "产品经理"
    patches, _, unresolved = _validated(result, [issue], lines, Lexicon().fetch())
    assert patches == [] and len(unresolved) == 1
    result["corrections"][0]["after"] = "产品线"
    issue["suggestion"] = "产品现"
    patches, _, unresolved = _validated(result, [issue], lines, Lexicon().fetch())
    assert patches == [] and "分歧" in unresolved[0]["reason"]


def test_approved_display_spelling_is_preserved_without_a_false_doubt():
    from pipeline.subtitle_resolution import _validated
    snapshot = build_snapshot([("one", "一定", "一ding", "")])
    issue = {"utteranceIndex": 1, "originalQuote": "一ding", "suggestion": "一定",
             "audioEvidence": {"text": "一定能够完成"}}
    result = {"corrections": [{"issueIds": [0], "utteranceIndex": 1, "before": "一ding",
                              "after": "一定", "confidence": "high", "reason": "同音写法"}],
              "retained": [], "unresolved": []}
    patches, retained, unresolved = _validated(result, [issue], {1: {"approvedText": "一ding能够完成"}}, snapshot)
    assert patches == [] and len(retained) == 1 and unresolved == []


@pytest.mark.parametrize('before,after,audio,pairs', [
    ('甚至上', '甚至Ta', '甚至他在这十年', [('pronoun', '他', 'Ta', '')]),
    ('这不叫行期公寓', '叫不叫行七gong运', '叫不叫行七公运啊', [('palace', '七公', '七gong', '')]),
])
def test_display_normalization_is_equal_on_proposed_word_and_audio(before, after, audio, pairs):
    from pipeline.subtitle_resolution import _validated
    issue = {'utteranceIndex': 1, 'originalQuote': before, 'suggestion': after,
             'audioEvidence': {'text': audio}}
    result = {'corrections': [{'issueIds': [0], 'utteranceIndex': 1, 'before': before,
                              'after': after, 'confidence': 'high', 'reason': '二次音频与语境一致'}],
              'retained': [], 'unresolved': []}
    patches, _, unresolved = _validated(result, [issue], {1: {'approvedText': before}}, build_snapshot(pairs))
    assert patches[0]['after'] == after and unresolved == []
    issue['audioEvidence']['text'] = '与目标词无关的转写'
    patches, _, unresolved = _validated(result, [issue], {1: {'approvedText': before}}, build_snapshot(pairs))
    assert patches == [] and len(unresolved) == 1


def test_model_frame_rounding_keeps_text_and_audits_the_original_tail():
    from pipeline.subtitle_asr import normalize_model_segments
    raw = [{'startMs': 2250560, 'endMs': 2252010, 'text': '实女神有的时候很孤独。'}]
    result = normalize_model_segments(raw, 2218000, 2252000)
    assert result['segments'] == [{**raw[0], 'endMs': 2252000}]
    assert raw[0]['endMs'] == 2252010
    assert result['timestampAdjustments'] == [{'segmentIndex': 0, 'rawEndMs': 2252010, 'endMs': 2252000}]
    assert normalize_recognition(result, 2218000, 2252000) == result
    for segment in ({**raw[0], 'endMs': 2252021},
                    {**raw[0], 'startMs': 2252000},
                    {**raw[0], 'startMs': 2217999}):
        with pytest.raises(SubtitleAsrError, match='越界'):
            normalize_model_segments([segment], 2218000, 2252000)


def test_partial_failure_retry_reuses_completed_corrections(correctable_batch):
    batch = correctable_batch
    def fail_second(directory, task, prompt, material):
        if 'original' in material and material['original'][0]['index'] == 1:
            raise recheck.IsolatedAgentError('temporary comparison failure')
        return automatic_compare(directory, task, prompt, material)
    first = run(batch, recognizer=CorrectRecognizer(), execute=fail_second)
    assert first['status'] == 'failed'
    completed = copy.deepcopy(first['items'][0])
    assert completed['status'] == 'complete' and len(completed['automaticCorrections']) == 4
    calls = []
    def retry(directory, task, prompt, material):
        calls.append(material)
        return automatic_compare(directory, task, prompt, material)
    result = run(batch, recognizer=CorrectRecognizer(), execute=retry)
    assert result['status'] == 'complete' and result['items'][0] == completed
    assert all(0 not in [part['index'] for part in call.get('original', [])] for call in calls)
    assert calls  # The failed clip was actually processed.


def test_narrow_correction_preserves_display_pronoun_and_existing_numbers():
    from pipeline.subtitle_resolution import _validated
    issue = {"utteranceIndex": 1, "originalQuote": "老带薪Ta的转化率4", "suggestion": "老带新Ta的转化率4",
             "audioEvidence": {"text": "老带新它的转化率四"}}
    result = {"corrections": [{"issueIds": [0], "utteranceIndex": 1, "before": "老带薪",
                              "after": "老带新", "confidence": "high", "reason": "原音及语境明确"}],
              "retained": [], "unresolved": []}
    patches, _, unresolved = _validated(result, [issue], {1: {"approvedText": "老带薪Ta的转化率4"}}, Lexicon().fetch())
    assert patches[0]["before"] == "老带薪" and patches[0]["after"] == "老带新"
    assert unresolved == []


def test_human_already_corrected_word_clears_the_old_doubt():
    from pipeline.subtitle_resolution import _validated
    issue = {"utteranceIndex": 43, "originalQuote": "产品先", "suggestion": "产品线",
             "audioEvidence": {"text": "产品线进行改革"}}
    result = {"corrections": [], "retained": [], "unresolved": [{"issueId": 0, "reason": "需确认"}]}
    patches, retained, unresolved = _validated(result, [issue], {43: {"approvedText": "产品线进行改革"}}, Lexicon().fetch())
    assert patches == [] and len(retained) == 1 and unresolved == []


def test_context_can_resolve_an_initially_unspecified_suggestion():
    from pipeline.subtitle_resolution import _validated
    issue = {"utteranceIndex": 1, "originalQuote": "这是什么意", "suggestion": "",
             "audioEvidence": {"text": "这是什么音，雨棍的声音"}}
    result = {"corrections": [{"issueIds": [0], "utteranceIndex": 1, "before": "这是什么意",
                              "after": "这是什么音", "confidence": "high", "reason": "听雨棍声音的场景明确"}],
              "retained": [], "unresolved": []}
    patches, _, unresolved = _validated(result, [issue], {1: {"approvedText": "这是什么意"}}, Lexicon().fetch())
    assert patches[0]["after"] == "这是什么音" and unresolved == []


def test_context_correction_requires_a_real_quote_and_independent_confirmation(tmp_path):
    from pipeline.subtitle_resolution import _validated, _verify_context
    issue = {"utteranceIndex": 1, "originalQuote": "半沙龙", "suggestion": "办沙龙",
             "audioEvidence": {"text": "LP每一次半沙龙"}}
    lines = {1: {"approvedText": "LP每一次半沙龙"}}
    result = {"corrections": [{"issueIds": [0], "utteranceIndex": 1, "before": "半沙龙", "after": "办沙龙",
                              "confidence": "high", "reason": "组织活动的动词应为办", "evidenceType": "context",
                              "contextQuote": "LP每一次半沙龙"}], "retained": [], "unresolved": []}
    patches, _, remaining = _validated(result, [issue], lines, Lexicon().fetch())
    assert len(patches) == 1 and patches[0]["requiresContextVerification"] and remaining == []
    material = {"current": [{"index": 1, "text": "LP每一次半沙龙"}], "issues": [issue], "correctedDisplayTerms": {}}
    def confirm(directory, task, prompt, evidence):
        assert "reason" not in evidence["proposedCorrections"][0]
        return {"sessionId": "independent", "result": {"approved": [0], "unresolved": []}}
    approved, remaining = _verify_context(tmp_path, "fixture", material, copy.deepcopy(patches), confirm, "producer")
    assert approved[0]["verificationSessionId"] == "independent" and remaining == []
    def reject(*args):
        return {"sessionId": "independent", "result": {"approved": [],
            "unresolved": [{"correctionId": 0, "reason": "当前语境仍有两个解释"}]}}
    approved, remaining = _verify_context(tmp_path, "fixture", material, copy.deepcopy(patches), reject, "producer")
    assert approved == [] and len(remaining) == 1
    result["corrections"][0]["contextQuote"] = "原稿中不存在的证据"
    patches, _, remaining = _validated(result, [issue], lines, Lexicon().fetch())
    assert patches == [] and len(remaining) == 1


def test_explicit_repeated_typo_corrections_merge_nested_ranges():
    from pipeline.subtitle_resolution import _validated
    issues = [{"utteranceIndex": 1, "originalQuote": "八卦九单", "suggestion": "八卦酒单",
               "audioEvidence": {"text": "八卦酒单，酒单"}},
              {"utteranceIndex": 1, "originalQuote": "九单", "suggestion": "酒单",
               "audioEvidence": {"text": "八卦酒单，酒单"}}]
    result = {"corrections": [
        {"issueIds": [0], "utteranceIndex": 1, "before": "八卦九单", "after": "八卦酒单",
         "confidence": "high", "reason": "转写及语义一致"},
        {"issueIds": [1], "utteranceIndex": 1, "before": "九单", "after": "酒单", "allOccurrences": True,
         "confidence": "high", "reason": "同句两处均为酒单"}], "retained": [], "unresolved": []}
    patches, _, remaining = _validated(result, issues, {1: {"approvedText": "八卦九单，九单"}}, Lexicon().fetch())
    text = "八卦九单，九单"
    for patch in sorted(patches, key=lambda p: p["start"], reverse=True):
        text = text[:patch["start"]] + patch["after"] + text[patch["end"]:]
    assert text == "八卦酒单，酒单" and remaining == []
