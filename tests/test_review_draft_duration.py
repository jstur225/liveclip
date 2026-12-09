import copy

import pytest

from pipeline import review_draft as d, review_draft_subtitles as c
from pipeline import review_draft_duration as duration, review_draft_subtitle_agent as agent
from pipeline.core.utils import read_json, write_json, ms_to_clock
from pipeline.isolated_agent import fingerprint
from pipeline.topics_local import NO_HIGHLIGHT_MARKER


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    source = [
        {"start_time": 0, "end_time": 2000, "text": "公屏扣一。"},
        {"start_time": 2000, "end_time": 32000, "text": "先解释客户为什么买。"},
        {"start_time": 32000, "end_time": 42000, "text": "赶紧下单。"},
        {"start_time": 42000, "end_time": 72000, "text": "再给出客户预算和业务案例。"},
        {"start_time": 72000, "end_time": 75000, "text": "谢谢张三。"},
    ]
    rec = {"record_id": "rec1", "fields": {"序号": 1, "批次": "batch", "标题": "D1｜客户需求",
        "内容": "\n".join(f"[{ms_to_clock(x['start_time'], with_ms=False)}] {x['text']}" for x in source),
        "U编号区间": "U0000 - U0004", "适用账号": "商学院商业号", "高光片段": NO_HIGHLIGHT_MARKER,
        "AI审核结论": "修复后通过", "AI审核意见": "受众中，持续观看强。原审核证据保留。",
        "状态": "待选", "封面": [{"file_token": "cover"}], "审核草稿": [{"file_token": "old-video"}]}}
    for module in (d, c, duration):
        monkeypatch.setattr(module, "job_dir", lambda *args: tmp_path)
    for module in (c, duration, d):
        monkeypatch.setattr(module, "read_manifest", lambda *args: {})
    monkeypatch.setattr(c, "source_identity", lambda *args: {"semanticSha256": "source"})
    monkeypatch.setattr(d, "fetch_records", lambda *args: [copy.deepcopy(rec)])
    monkeypatch.setattr(d, "review_passes", lambda *args: ({1: None}, "review"))
    monkeypatch.setattr(d.f, "_target", lambda *args: ("base", "table", {}))
    schema = [{"field_name": duration.VERDICT, "type": 3, "property": {"options": [
        {"name": x} for x in ("通过", "修复后通过", "淘汰", "需人工判断")]}},
        {"field_name": duration.OPINION, "type": 1}, {"field_name": "修改时间", "type": 1002},
        {"field_name": "状态", "type": 3, "property": {"options": [
            {"name": x} for x in ("待选", "选中", "剪辑通过", "AI弃选")]}}]
    monkeypatch.setattr(d.f, "_selection_fields", lambda *args: schema)
    # Independent execution receipt integrity is covered by the agent integration suite.
    monkeypatch.setattr(agent, "validate_entry", lambda *args: "execution")
    writes = []

    def api(method, path, body=None):
        if method == "PUT":
            writes.append(copy.deepcopy(body))
            rec["fields"].update(body["fields"])
            rec["fields"]["修改时间"] = 123
        return {"record": copy.deepcopy(rec)}

    monkeypatch.setattr(d.f, "_api", api)

    def prepare(body_ms=60000):
        source[3]["end_time"] = 42000 + body_ms - 30000
        source[4]["start_time"] = source[3]["end_time"]
        source[4]["end_time"] = source[3]["end_time"] + 3000
        rec["fields"]["内容"] = "\n".join(f"[{ms_to_clock(x['start_time'], with_ms=False)}] {x['text']}" for x in source)
        row = d.view(rec)
        item = {"index": 1, "recordId": "rec1", "title": row["title"], "evidenceFingerprint": "evidence",
                "rowFingerprint": fingerprint(c.input_row(row)), "sentences": c.sentence_rows(row, source, {})}
        decisions = [{"utteranceIndex": i, "decision": "keep"} if i in (1, 3) else
                     {"utteranceIndex": i, "decision": "remove", "category": "chat_interaction", "reason": "纯直播互动话术"}
                     for i in range(5)]
        raw = {k: item[k] for k in ("index", "recordId", "evidenceFingerprint")}
        raw["decisions"] = decisions
        entry = {**item, **c.compile_decisions(item, raw), "decisions": decisions,
                 "sourceIdentity": c.source_identity("batch"), "policyVersion": c.POLICY}
        entry["entryFingerprint"] = fingerprint(entry)
        rec["fields"][c.FIELD] = entry["draftContent"]
        write_json(tmp_path / c.PLAN, {"batchId": "batch", "policyVersion": c.POLICY, "items": [entry]})
        write_json(tmp_path / "semantic-source.json", {"result": {"utterances": source}})
        return entry

    return tmp_path, rec, source, writes, api, prepare, schema


@pytest.mark.parametrize("body_ms,expected", [(59999, "reject"), (60000, "pass"), (60001, "pass")])
def test_exact_millisecond_boundary_and_hook_cannot_fill_the_minimum(runtime, body_ms, expected):
    folder, rec, source, writes, api, prepare, schema = runtime
    entry = prepare(body_ms)
    plan = d.compile_plan(d.view(rec), source, {}, kept_utterance_indexes=[1, 3], cleanup_fingerprint=entry['entryFingerprint'])
    plan['hook'] = {'startUtteranceIndex': 1, 'endUtteranceIndex': 1, 'sourceStartMs': 2000, 'sourceEndMs': 7000}
    result = duration.assess(plan, source)
    assert result['bodyDurationMs'] == body_ms
    assert result['decision'] == expected
    assert d.draft_timeline(plan, source)[-1]['outputEndMs'] == body_ms + 5000


def test_publishes_both_fields_preserves_original_review_and_media_and_is_idempotent(runtime):
    folder, rec, source, writes, api, prepare, schema = runtime
    prepare()
    before = copy.deepcopy(rec['fields'])
    result = duration.run('batch', record_ids=['rec1'], publish=True)
    assert result['passed'] == 1 and result['rejected'] == 0
    assert len(writes) == 1 and set(writes[0]['fields']) == {'AI审核结论', 'AI审核意见'}
    assert rec['fields']['AI审核结论'] == '修复后通过'
    assert rec['fields']['AI审核意见'].startswith(before['AI审核意见'])
    assert '60.000秒' in rec['fields']['AI审核意见']
    assert {k: v for k, v in rec['fields'].items() if k not in {'AI审核意见', '修改时间'}} == {
        k: v for k, v in before.items() if k not in {'AI审核意见', '修改时间'}}
    d.compile_cleaned_plans('batch', [d.view(rec)], source, {})
    duration.run('batch', record_ids=['rec1'], publish=True)
    assert len(writes) == 1


def test_v2_pause_before_duration_write_preserves_retry(runtime):
    folder, rec, source, writes, api, prepare, schema = runtime
    prepare()
    checks = []
    def guard():
        checks.append(1)
        if len(checks) == 2:
            raise d.ReviewDraftError('paused')
    with pytest.raises(d.ReviewDraftError, match='paused'):
        duration.run('batch', record_ids=['rec1'], publish=True, publication_guard=guard)
    assert writes == []
    duration.run('batch', record_ids=['rec1'], publish=True)
    assert len(writes) == 1


def test_short_clip_is_rejected_and_stops_before_sticker_extraction(runtime, monkeypatch):
    from pipeline import review_draft_sticker as sticker
    folder, rec, source, writes, api, prepare, schema = runtime
    prepare(59999)
    monkeypatch.setattr(d, 'inventory', lambda *args: ([d.view(rec)], 'review'))
    monkeypatch.setattr(sticker, 'read_manifest', lambda *args: {})
    monkeypatch.setattr(sticker, 'job_dir', lambda *args: folder)
    with pytest.raises(d.ReviewDraftError, match='不足60秒'):
        sticker.plans_for('batch')
    result = duration.run('batch', record_ids=['rec1'], publish=True)
    assert result['rejected'] == 1 and rec['fields']['AI审核结论'] == '淘汰'
    assert rec['fields']['状态'] == 'AI弃选' and rec['fields']['审核草稿'][0]['file_token'] == 'old-video'
    assert set(writes[0]['fields']) == {'AI审核结论', 'AI审核意见', '状态'}
    # Repeating the exact published rejection is a readback, not another PUT.
    duration.run('batch', record_ids=['rec1'], publish=True)
    assert len(writes) == 1


@pytest.mark.parametrize('status', ['待选', '选中', '剪辑通过'])
def test_short_clip_rejects_all_admitted_selection_states(runtime, status):
    folder, rec, source, writes, api, prepare, schema = runtime
    rec['fields']['状态'] = status
    prepare(59999)
    duration.run('batch', record_ids=['rec1'], publish=True)
    assert rec['fields']['状态'] == 'AI弃选'
    duration.run('batch', record_ids=['rec1'], publish=True)
    assert len(writes) == 1


def test_legacy_confirmed_rejection_backfills_status_without_repeating_opinion(runtime):
    folder, rec, source, writes, api, prepare, schema = runtime
    entry = prepare(59999)
    duration.run('batch', record_ids=['rec1'], publish=True)
    path = duration._state_path('batch', entry['entryFingerprint'], 'rec1')
    state = read_json(path)
    state['beforeFields'].pop('状态')
    state['expectedFields'].pop('状态')
    duration._save(path, state)
    rec['fields']['状态'] = '待选'
    opinion = rec['fields']['AI审核意见']
    duration.run('batch', record_ids=['rec1'], publish=True)
    assert rec['fields']['状态'] == 'AI弃选'
    assert rec['fields']['AI审核意见'] == opinion
    assert read_json(path)['previousPublication']['confirmed'] is True
    duration.run('batch', record_ids=['rec1'], publish=True)
    assert len(writes) == 2


def test_changed_selection_after_rejection_is_not_overwritten_on_resume(runtime):
    folder, rec, source, writes, api, prepare, schema = runtime
    prepare(59999)
    duration.run('batch', record_ids=['rec1'], publish=True)
    rec['fields']['状态'] = '选中'
    with pytest.raises(d.ReviewDraftError):
        duration.run('batch', record_ids=['rec1'], publish=True)
    assert rec['fields']['状态'] == '选中' and len(writes) == 1


def test_missing_ai_rejection_status_option_blocks_publication(runtime):
    folder, rec, source, writes, api, prepare, schema = runtime
    prepare(59999)
    schema[-1]['property']['options'] = [{'name': '待选'}]
    with pytest.raises(d.ReviewDraftError, match='包含AI弃选'):
        duration.run('batch', record_ids=['rec1'], publish=True)
    assert writes == []


def test_status_readback_must_confirm_rejection(runtime, monkeypatch):
    folder, rec, source, writes, api, prepare, schema = runtime
    prepare(59999)
    def ignores_status(method, path, body=None):
        if method == 'PUT':
            body = copy.deepcopy(body)
            body['fields'].pop('状态')
        return api(method, path, body)
    monkeypatch.setattr(d.f, '_api', ignores_status)
    with pytest.raises(d.ReviewDraftError, match='回读不一致'):
        duration.run('batch', record_ids=['rec1'], publish=True)
    monkeypatch.setattr(d.f, '_api', api)
    with pytest.raises(d.ReviewDraftError, match='禁止盲目重写'):
        duration.run('batch', record_ids=['rec1'], publish=True)
    assert len(writes) == 1


def test_missing_backfill_or_changed_cleanup_blocks_preflight(runtime):
    folder, rec, source, writes, api, prepare, schema = runtime
    prepare()
    with pytest.raises(d.ReviewDraftError, match='未回填确认'):
        d.compile_cleaned_plans('batch', [d.view(rec)], source, {})
    duration.run('batch', record_ids=['rec1'], publish=True)
    prepare(60001)
    with pytest.raises(d.ReviewDraftError, match='未回填确认'):
        d.compile_cleaned_plans('batch', [d.view(rec)], source, {})


@pytest.mark.parametrize('committed,body_ms', [(True, 60000), (False, 60000), (True, 59999), (False, 59999)])
def test_uncertain_write_readback_never_blindly_repeats(runtime, monkeypatch, committed, body_ms):
    folder, rec, source, writes, api, prepare, schema = runtime
    prepare(body_ms)
    def uncertain(method, path, body=None):
        if method == 'PUT':
            if committed:
                api(method, path, body)
            else:
                writes.append(body)
            raise OSError('response lost')
        return api(method, path, body)
    monkeypatch.setattr(d.f, '_api', uncertain)
    with pytest.raises(OSError): duration.run('batch', record_ids=['rec1'], publish=True)
    monkeypatch.setattr(d.f, '_api', api)
    if committed:
        duration.run('batch', record_ids=['rec1'], publish=True)
    else:
        with pytest.raises(d.ReviewDraftError, match='禁止盲目重写'):
            duration.run('batch', record_ids=['rec1'], publish=True)
    assert len(writes) == 1


def test_human_opinion_edit_is_preserved_and_does_not_rewrite_conclusion(runtime):
    folder, rec, source, writes, api, prepare, schema = runtime
    prepare()
    duration.run('batch', record_ids=['rec1'], publish=True)
    rec['fields']['AI审核意见'] = '人工复核：请保留这个意见。'
    with pytest.raises(d.ReviewDraftError, match='已被修改'):
        duration.run('batch', record_ids=['rec1'], publish=True)
    assert rec['fields']['AI审核意见'] == '人工复核：请保留这个意见。' and len(writes) == 1


def test_field_schema_mismatch_blocks_all_writes(runtime):
    folder, rec, source, writes, api, prepare, schema = runtime
    prepare()
    schema[1]['type'] = 3
    with pytest.raises(d.ReviewDraftError, match='不自动修改字段'):
        duration.run('batch', record_ids=['rec1'], publish=True)
    assert writes == []


@pytest.mark.parametrize('policy_version', [7, 8])
def test_cleaned_duration_pass_enters_sticker_preflight_without_secondary_asr(runtime, monkeypatch, policy_version):
    from pipeline import review_draft_recheck as recheck, review_draft_sticker as sticker
    folder, rec, source, writes, api, prepare, schema = runtime
    rec['fields']['ai字幕疑点'] = '保留既有正式字幕核听备注'
    prepare()
    duration.run('batch', record_ids=['rec1'], publish=True)
    writes.clear()
    def forbidden(*args, **kwargs):
        pytest.fail('Draft compilation/preflight must not invoke secondary recognition or require its receipt')
    monkeypatch.setattr(recheck, 'require_ready', forbidden)
    monkeypatch.setattr(recheck, 'run', forbidden)
    monkeypatch.setattr(recheck, 'ParaformerRecognizer', forbidden)
    manifest = {'isolatedTopics': {'reviewDraft': {**d.POLICY, 'version': policy_version}}}
    assert d.enabled(manifest)
    monkeypatch.setattr(sticker, 'job_dir', lambda *args: folder)
    monkeypatch.setattr(sticker, 'read_manifest', lambda *args: manifest)
    plans = d.compile_cleaned_plans('batch', [d.view(rec)], source, manifest)
    rows, preflight_plans, _ = sticker.plans_for('batch', record_ids=['rec1'])
    assert preflight_plans == plans and len(rows) == 1
    assert plans[0]['reviewDraft']['subtitleSource'] == '草稿字幕'
    assert plans[0]['reviewDraft']['humanSubtitlesApproved'] is False
    assert rec['fields']['ai字幕疑点'] == '保留既有正式字幕核听备注'
    assert not (folder / recheck.REPORT).exists() and writes == []
