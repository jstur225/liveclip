import copy
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_review_draft_duration import runtime
from pipeline import review_draft as d, review_draft_subtitles as c, review_draft_recheck as q
from pipeline import review_draft_handoff as h, subtitle_recheck as r
from pipeline.core.utils import read_json, write_json
from pipeline.correction_lexicon import build_snapshot
from pipeline.isolated_agent import fingerprint
REAL_REQUIRE_READY = q.require_ready


@pytest.fixture
def checked(runtime, monkeypatch):
    monkeypatch.setattr(q, 'require_ready', REAL_REQUIRE_READY)
    folder, rec, source, writes, api, prepare, schema = runtime
    cleanup = prepare()
    video = folder / 'source.mp4'
    video.write_bytes(b'fixture')
    monkeypatch.setattr(q, 'job_dir', lambda *args: folder)
    monkeypatch.setattr(h, 'job_dir', lambda *args: folder)
    monkeypatch.setattr(q, 'read_manifest', lambda *args: {'sourcePath': str(video)})
    monkeypatch.setattr(h, 'read_manifest', lambda *args: {'sourcePath': str(video)})
    monkeypatch.setattr(d, 'inventory', lambda *args: ([d.view(copy.deepcopy(rec))], 'review'))
    schema.append({'field_name': r.COL_DOUBTS, 'type': 1})
    rec['fields'][r.COL_DOUBTS] = '原有核听备注'
    lexicon = build_snapshot([], fetched_at='fixture')
    lexicon_client = SimpleNamespace(fetch=lambda: lexicon)
    monkeypatch.setattr(q.CorrectionLexiconClient, 'from_config', lambda: lexicon_client)
    plans = [d.compile_plan(d.view(rec), source, {}, kept_utterance_indexes=[1,3], cleanup_fingerprint=cleanup['entryFingerprint'])]
    import pipeline.review_draft_duration as gate
    gate.run('batch', record_ids=['rec1'], publish=True)

    class Recognizer:
        configuration = {'backend': 'local-paraformer-v1', 'files': []}
        def __init__(self): self.calls = []
        def __call__(self, source, audio, start, end):
            self.calls.append((start,end))
            return [{'startMs': start+1, 'endMs': end-1, 'text': '先解释客户为什么买。再给出客户预算和业务案例。赶紧下单。'}]
    recognizer, materials = Recognizer(), []
    def execute(directory, task, instructions, material):
        materials.append(copy.deepcopy(material))
        result = {'reviewedIndexes': [x['index'] for x in material['original']], 'issues': []}
        receipt = {'inputFingerprint': fingerprint({'instructions': instructions, 'material': material}),
                   'executionPolicy': 'fresh-hermes-no-tools-v1', 'sessionId': f'session-{len(materials)}',
                   'pid': os.getpid()+10000, 'result': result}
        path = directory / 'isolated-tasks' / f'{task}.json'
        write_json(path, receipt)
        write_json(path.parent / 'diagnostics' / f"{receipt['sessionId']}-stage.json",
                   {'pid': receipt['pid'], 'sessionId': receipt['sessionId'], 'stage': 'parse_model_result'})
        return receipt
    def run(**kwargs):
        return q.run('batch', record_ids=['rec1'], publish=kwargs.pop('publish', True),
                     recognizer=recognizer, execute=kwargs.pop('execute', execute), lexicon_client=lexicon_client, **kwargs)
    return SimpleNamespace(folder=folder, rec=rec, source=source, writes=writes, schema=schema, cleanup=cleanup,
        recognizer=recognizer, lexicon=lexicon, materials=materials, execute=execute, run=run, plans=plans)


def test_only_draft_retained_rows_are_compared_and_deleted_speech_is_reference(checked):
    before = copy.deepcopy(checked.rec['fields'])
    checked.run()
    assert len(checked.recognizer.calls) == 3
    assert {x['index'] for m in checked.materials for x in m['original']} == {1,3}
    assert any(x['index']==2 for m in checked.materials for x in m['intentionalOmissions'])
    assert all(x['index'] not in {0,2,4} for m in checked.materials for x in m['original'])
    assert checked.rec['fields'][r.COL_DOUBTS].startswith('草稿字幕二次识别已完成｜无待核听项')
    assert {k:v for k,v in checked.rec['fields'].items() if k not in {r.COL_DOUBTS,'修改时间'}} == {
        k:v for k,v in before.items() if k not in {r.COL_DOUBTS,'修改时间'}}
    assert not (checked.folder/'subtitle-recheck-report.json').exists()
    assert not (checked.folder/'feishu-rows.json').exists()


def test_rerun_and_formal_asr_share_cache_without_recognizing_again(checked):
    checked.run()
    checked.run()
    assert len(checked.materials)==3 and len(checked.recognizer.calls)==3
    saved=q._read_entries('batch')['rec1']
    for window in saved['windows']:
        r.recognize_window(checked.folder, Path(q.read_manifest('batch')['sourcePath']),
                           saved['audioSourceIdentity'], window['material']['audioWindow'], checked.recognizer)
    assert len(checked.recognizer.calls)==3


def test_receipt_or_issue_tampering_cannot_pass_preflight(checked):
    checked.run()
    saved=q._read_entries('batch')['rec1']
    q.require_ready('batch',[d.view(checked.rec)],{'rec1':checked.cleanup},checked.source)
    path=Path(saved['windows'][0]['receiptPath'])
    receipt=read_json(path)
    receipt['result']['reviewedIndexes']=[0,2,4]
    write_json(path,receipt)
    with pytest.raises(r.SubtitleRecheckError):
        q.require_ready('batch',[d.view(checked.rec)],{'rec1':checked.cleanup},checked.source)


def test_preflight_needs_current_draft_and_confirmed_doubt_publication(checked):
    with pytest.raises(d.ReviewDraftError,match='先按当前草稿字幕'):
        q.require_ready('batch',[d.view(checked.rec)],{'rec1':checked.cleanup},checked.source)
    checked.run(publish=False)
    with pytest.raises(d.ReviewDraftError,match='尚未回填'):
        q.require_ready('batch',[d.view(checked.rec)],{'rec1':checked.cleanup},checked.source)
    checked.run()
    checked.rec['fields'][c.FIELD]+='人工修改'
    with pytest.raises(d.ReviewDraftError,match='先按当前草稿字幕'):
        q.require_ready('batch',[d.view(checked.rec)],{'rec1':checked.cleanup},checked.source)


def test_manual_doubt_edit_during_recognition_is_not_overwritten(checked):
    def editing(*args):
        receipt=checked.execute(*args)
        checked.rec['fields'][r.COL_DOUBTS]='人工新核听备注'
        return receipt
    with pytest.raises(d.ReviewDraftError,match='禁止覆盖'):
        checked.run(execute=editing)
    assert checked.rec['fields'][r.COL_DOUBTS]=='人工新核听备注'


def test_explicit_approval_handoff_reuses_evidence_without_human_final_approval(checked):
    checked.run()
    before=copy.deepcopy(checked.rec['fields'])
    with pytest.raises(d.ReviewDraftError,match='人工指令'):
        h.handoff('batch',['rec1'],publish=True)
    checked.rec['fields']['状态']='选中'
    h.handoff('batch',['rec1'],draft_approved=True,publish=True)
    assert checked.rec['fields']['内容']==before[c.FIELD]
    assert checked.rec['fields']['状态']=='选中'
    assert checked.rec['fields'][c.FIELD]==before[c.FIELD]
    assert checked.rec['fields'][r.COL_DOUBTS]==before[r.COL_DOUBTS]
    item=h.formal_item(checked.folder,d.view(checked.rec),checked.source,checked.recognizer,checked.lexicon.fingerprint)
    assert item and item['status']=='complete' and item['issues']==[]
    assert len(checked.recognizer.calls)==3
    assert not (checked.folder/'subtitle-approved-plan.json').exists()
    h.handoff('batch',['rec1'],draft_approved=True,publish=True)
    assert len(checked.recognizer.calls)==3


def test_human_text_or_lexicon_or_model_changes_cannot_blindly_reuse_handoff(checked):
    checked.run()
    h.handoff('batch',['rec1'],draft_approved=True,publish=True)
    row=d.view(checked.rec)
    assert h.formal_item(checked.folder,row,checked.source,checked.recognizer,'different-lexicon') is None
    model=SimpleNamespace(configuration={'backend':'changed','files':[]})
    assert h.formal_item(checked.folder,row,checked.source,model,checked.lexicon.fingerprint) is None
    row['content']=row['content'].replace('客户','顾客')
    assert h.formal_item(checked.folder,row,checked.source,checked.recognizer,checked.lexicon.fingerprint) is None


def test_existing_full_secondary_transcript_is_used_without_inference(checked):
    directory=checked.folder
    source=Path(q.read_manifest('batch')['sourcePath'])
    identity=r._fingerprint_path(source)
    window=r.audio_windows(checked.source,checked.source[-1]['end_time'])[0]
    recognition={'segments':[{'startMs':1,'endMs':1000,'text':'已有母片二识'}],'silenceConfirmed':False}
    write_json(directory/'secondary-full-transcript.json',{'source':identity,'recognizer':checked.recognizer.configuration,
        'windows':[{**window,'recognition':recognition}]})
    result,_=r.recognize_window(directory,source,identity,window,checked.recognizer)
    assert result==recognition and checked.recognizer.calls==[]


def test_human_clip_acceptance_does_not_repeat_asr_or_comparison(checked):
    checked.run()
    checked.rec['fields']['状态']='剪辑通过'
    checked.run()
    assert len(checked.materials)==3 and len(checked.recognizer.calls)==3
    assert c.load('batch',[d.view(checked.rec)],checked.source)
    checked.rec['fields']['状态']='剪辑弃选'
    with pytest.raises(d.ReviewDraftError):
        c.load('batch',[d.view(checked.rec)],checked.source)
