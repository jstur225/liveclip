import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from PIL import Image
import pytest

from pipeline import cover_recovery as recovery
from pipeline.core.execution_lock import execution_lock, ExecutionLocked
from pipeline.core.utils import write_json, read_json


@pytest.fixture
def completed(tmp_path, monkeypatch):
    source=tmp_path/'source.jpg';Image.new('RGB',(300,400),'white').save(source)
    cover=tmp_path/'master.png';Image.new('RGB',(300,400),'purple').save(cover)
    upload=tmp_path/'final.jpg';Image.new('RGB',(300,400),'purple').save(upload)
    item={'index':1,'recordId':'rec1','videoTitle':'标题','photoAssetId':'approved',
          'sourcePhoto':str(source),'masterPath':'master.png','uploadPath':'final.jpg',
          'provenancePath':'provenance.json','visualQaPath':'qa.json',
          'outputDir':'.','mainTitle':'测试标题','subtitle':'当前副标题',
          'informationCards':[{'text':text} for text in ['甲卡','乙卡','丙卡']],
          'layoutSpec':{'name':'大字压顶','cardCount':[3,3],'titleArea':'top','geometry':'顶部单行标题、前景人物、后景单锚点'}}
    task={'items':[item]};task_path=tmp_path/'task.json';write_json(task_path,task)
    image_hash=recovery.sha(cover)
    state={'productionFingerprint':recovery.fingerprint(task),'items':[{'index':1,'status':'completed',
            'finalDecision':'passed','attempts':[{'status':'accepted','outputPath':'master.png','outputSha256':image_hash}]}]}
    state_path=tmp_path/'state.json';write_json(state_path,state)
    fields={recovery.fs.COL_TITLE:'标题',recovery.fs.COL_CONTENT:'完整正文',recovery.fs.COL_STATUS:'待选',
            recovery.fs.COL_IP:'陈安逸老师',recovery.fs.COL_BATCH:'batch',recovery.fs.COL_ACCOUNT:['研究院星座号']}
    monkeypatch.setattr(recovery.fs,'_target',lambda _:('base','table',{'name':'陈安逸老师','accounts':['研究院星座号']}))
    monkeypatch.setattr(recovery,'get_record',lambda *args:json.loads(json.dumps(fields)))
    recovery.snapshot(task_path,'batch')
    row=read_json(tmp_path/'recovery-inputs.json')['items'][0]
    write_json(tmp_path/'provenance.json',{'record_id':'rec1','output_sha256':recovery.sha(upload),
        'source_capture':{'source_file_sha256':recovery.sha(source),'source_asset_id':'approved'}})
    write_json(tmp_path/'qa.json',{'recordId':'rec1','masterSha256':image_hash,'decision':'passed'})
    audit=tmp_path/'recovery-20261125'
    input_fp=recovery.fingerprint({'fixture':image_hash})
    task_id='cover-recovery-d1-'+input_fp[:20]
    receipt={'taskId':task_id,'sessionId':'fresh-test','inputFingerprint':input_fp,'subject':image_hash,
             'passed':True,'reason':'fixture independent review'}
    write_json(audit/'isolated-tasks'/f'{task_id}.json',{'sessionId':'fresh-test','inputFingerprint':input_fp,
        'executionPolicy':'fresh-hermes-no-tools-v1','reviewSubject':image_hash,
        'result':{'passed':True,'reason':'fixture independent review'}})
    write_json(audit/'D1-review.json',{'index':1,'recordId':'rec1','inputFingerprint':row['inputFingerprint'],
        'imageSha256':image_hash,'review':receipt,'cohortFingerprint':recovery.fingerprint([
            {'index':1,'layout':'大字压顶','imageSha256':image_hash}])})
    return task_path,state_path,fields


def publish(paths):
    return recovery.publish_one(paths[0],paths[1],1,reviewer='test-reviewer',authorization='explicit test approval')


def test_publication_reuses_token_and_verifies_remote(completed,monkeypatch):
    _,_,fields=completed;uploads=[];attaches=[]
    monkeypatch.setattr(recovery.fs,'upload_image_to_feishu',lambda *args: uploads.append(args) or 'token1')
    def attach(*args):
        attaches.append(args);fields['封面']=[{'file_token':'token1'}]
    monkeypatch.setattr(recovery.fs,'update_record_cover',attach)
    assert publish(completed)['status']=='published'
    assert publish(completed)['status']=='published'
    assert len(uploads)==len(attaches)==1


def test_published_target_readback_does_not_reupload_after_peer_changes(completed,monkeypatch):
    _,_,fields=completed;uploads=[]
    monkeypatch.setattr(recovery.fs,'upload_image_to_feishu',lambda *args:uploads.append(True) or 'token1')
    def attach(*args):fields['封面']=[{'file_token':'token1'}]
    monkeypatch.setattr(recovery.fs,'update_record_cover',attach)
    assert publish(completed)['status']=='published'
    monkeypatch.setattr(recovery,'cohort',lambda *_:pytest.fail('an existing verified attachment needs no new peer review'))
    assert publish(completed)['status']=='published'
    assert len(uploads)==1


def test_upload_does_not_overwrite_human_edit(completed,monkeypatch):
    _,_,fields=completed
    def upload(*args):
        fields[recovery.fs.COL_CONTENT]='人工新正文';return 'saved-token'
    monkeypatch.setattr(recovery.fs,'upload_image_to_feishu',upload)
    monkeypatch.setattr(recovery.fs,'update_record_cover',lambda *args:pytest.fail('must not attach after edit'))
    with pytest.raises(recovery.RecoveryError,match='人工内容'):
        publish(completed)
    assert read_json(completed[0].parent/'recovery-20261125/D1-publication.json')['fileToken']=='saved-token'


def test_human_cover_added_during_upload_is_preserved(completed,monkeypatch):
    _,_,fields=completed
    def upload(*args):
        fields['封面']=[{'file_token':'human-token'}];return 'ai-token'
    monkeypatch.setattr(recovery.fs,'upload_image_to_feishu',upload)
    monkeypatch.setattr(recovery.fs,'update_record_cover',lambda *args:pytest.fail('must preserve human cover'))
    assert publish(completed)['status']=='preserved_existing'
    assert fields['封面']==[{'file_token':'human-token'}]


def test_lost_attachment_response_is_confirmed_by_read(completed,monkeypatch):
    _,_,fields=completed
    monkeypatch.setattr(recovery.fs,'upload_image_to_feishu',lambda *args:'token1')
    def attach(*args):
        fields['封面']=[{'file_token':'token1'}];raise TimeoutError('response lost')
    monkeypatch.setattr(recovery.fs,'update_record_cover',attach)
    assert publish(completed)['status']=='published'


def test_edit_in_attachment_read_write_gap_is_reported(completed,monkeypatch):
    _,_,fields=completed
    monkeypatch.setattr(recovery.fs,'upload_image_to_feishu',lambda *args:'token1')
    def attach(*args):
        fields['封面']=[{'file_token':'token1'}]
        fields[recovery.fs.COL_CONTENT]='concurrent human edit'
    monkeypatch.setattr(recovery.fs,'update_record_cover',attach)
    with pytest.raises(recovery.RecoveryError,match='挂载后发现人工输入变化'):
        publish(completed)
    result=read_json(completed[0].parent/'recovery-20261125/D1-publication.json')
    assert result['status']=='published_input_changed' and result['fileToken']=='token1'


def test_unknown_upload_does_not_retry_payment_or_upload(completed,monkeypatch):
    uploads=[]
    def upload(*args):
        uploads.append(args);raise TimeoutError('unknown upload')
    monkeypatch.setattr(recovery.fs,'upload_image_to_feishu',upload)
    with pytest.raises(TimeoutError):publish(completed)
    with pytest.raises(recovery.RecoveryError,match='不能自动重传'):publish(completed)
    assert len(uploads)==1


def test_review_hash_or_cohort_change_blocks_publication(completed,monkeypatch):
    p=completed[0].parent/'recovery-20261125/D1-review.json';r=read_json(p)
    r['cohortFingerprint']='changed';write_json(p,r)
    monkeypatch.setattr(recovery.fs,'upload_image_to_feishu',lambda *args:pytest.fail('invalid cohort'))
    with pytest.raises(recovery.RecoveryError,match='集合变化'):publish(completed)


def test_original_snapshot_cannot_be_rebound_to_changed_inputs(completed):
    path=completed[0].parent/'recovery-inputs.json';before=path.read_bytes()
    completed[2][recovery.fs.COL_CONTENT]='changed'
    recovery.snapshot(completed[0],'batch')
    assert path.read_bytes()==before
    with pytest.raises(recovery.RecoveryError,match='人工内容'):recovery.bound_input(completed[0],1)


def test_old_unknown_legacy_lock_is_not_deleted(tmp_path):
    legacy=tmp_path/'old.lock';legacy.write_bytes(b'');os.utime(legacy,(1,1))
    with pytest.raises(ExecutionLocked,match='旧锁归属未知'):
        with execution_lock(tmp_path/'old.guard',legacy=legacy):pytest.fail('must not acquire')
    assert legacy.read_bytes()==b''


def test_live_process_lock_survives_age_and_recovers_after_crash(tmp_path):
    guard=tmp_path/'process.guard';legacy=tmp_path/'process.lock'
    code="from pathlib import Path;import sys;from pipeline.core.execution_lock import execution_lock;\nwith execution_lock(Path(sys.argv[1]),legacy=Path(sys.argv[2])):\n print('held',flush=True);sys.stdin.read()"
    child=subprocess.Popen([sys.executable,'-B','-c',code,str(guard),str(legacy)],stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True)
    try:
        assert child.stdout.readline().strip()=='held'
        os.utime(guard,(1,1));os.utime(legacy,(1,1))
        with pytest.raises(ExecutionLocked):
            with execution_lock(guard,legacy=legacy):pytest.fail('live lock stolen')
    finally:
        child.kill();child.wait(timeout=10)
    assert legacy.exists()
    with execution_lock(guard,legacy=legacy):
        assert json.loads(legacy.read_text())['pid']==os.getpid()
    assert not legacy.exists()


def test_two_real_runtime_processes_submit_only_once(tmp_path):
    import base64
    import io
    from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
    import threading
    image=io.BytesIO();Image.new('RGB',(300,400),'purple').save(image,format='PNG')
    payload=json.dumps({'data':[{'b64_json':base64.b64encode(image.getvalue()).decode()}]}).encode()
    submissions=[]
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers['Content-Length']));submissions.append(self.path)
            time.sleep(.3)
            self.send_response(200);self.send_header('Content-Type','application/json');self.end_headers();self.wfile.write(payload)
        def log_message(self,*args):pass
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    fixture=Path(__file__).with_name('test_xingzuo_cover_runtime.py')
    spec=importlib.util.spec_from_file_location('cover_fixtures',fixture);helpers=importlib.util.module_from_spec(spec);spec.loader.exec_module(helpers)
    task_path,state_path=helpers._task_state(tmp_path)
    runtime_path=helpers.DEFAULT_RUNTIME
    env={**os.environ,'FLUXPORT_API_KEY':'offline-local-test','FLUXPORT_BASE_URL':f'http://127.0.0.1:{server.server_port}',
         'PYTHONDONTWRITEBYTECODE':'1','PYTHONIOENCODING':'utf-8'}
    args=[sys.executable,'-B',str(runtime_path),'run','--task',str(task_path),'--state',str(state_path),'--index','1']
    children=[]
    try:
        children=[subprocess.Popen(args,stdout=subprocess.PIPE,stderr=subprocess.PIPE,env=env) for _ in range(2)]
        results=[c.communicate(timeout=20) for c in children]
        assert any(c.returncode==0 for c in children),results
        assert submissions==['/images/edits']
        state=read_json(state_path)
        assert len(state['items'][0]['attempts'])==1
        attempt=state['items'][0]['attempts'][0]
        assert recovery.sha(tmp_path/attempt['outputPath'])==attempt['outputSha256']
    finally:
        for child in children:
            if child.poll() is None:child.kill();child.wait()
        server.shutdown();server.server_close()


def test_reopen_requires_failed_receipt_and_preserves_old_final(completed):
    task_path,state_path,_=completed
    audit=task_path.parent/'recovery-20261125'
    result=read_json(audit/'D1-review.json')
    receipt=read_json(audit/'isolated-tasks'/f"{result['review']['taskId']}.json")
    result['review']['passed']=False;result['review']['reason']='手部有误，必须返修'
    receipt['result']={'passed':False,'reason':result['review']['reason']}
    write_json(audit/'D1-review.json',result)
    write_json(audit/'isolated-tasks'/f"{result['review']['taskId']}.json",receipt)
    state=read_json(state_path);last=state['items'][0]['attempts'][-1]
    last.update(promptSha256='original',visualQa={'decision':'passed','reason':'old independent pass'})
    write_json(state_path,state)
    original=(task_path.parent/'final.jpg').read_bytes()
    revised=task_path.parent/'revised.txt'
    revised.write_text('测试标题，当前副标题，甲卡，乙卡，丙卡。'+('重新设计人物手部和顶部版式，保持身份、文字和安全区。'*8),encoding='utf-8')
    progress=recovery.reopen_rejected_final(task_path,state_path,1,revised)
    assert progress['status']=='pending'
    assert progress['previousFinals'][0]['visualQa']['decision']=='passed'
    assert progress['attempts'][0]['visualQa']['decision']=='retry'
    assert (task_path.parent/'final.jpg').read_bytes()==original
    assert list((task_path.parent/'history').glob('*/final.jpg'))[0].read_bytes()==original


def test_exhausted_full_failure_is_sealed_from_real_matching_receipt(completed):
    task_path,state_path,_=completed;audit=task_path.parent/'recovery-20261125'
    result=read_json(audit/'D1-review.json')
    receipt_path=audit/'isolated-tasks'/f"{result['review']['taskId']}.json"
    receipt=read_json(receipt_path)
    result['review'].update(passed=False,reason='第三次构图失败');result['reviewedAt']='test-time'
    receipt['result']={'passed':False,'reason':'第三次构图失败'}
    write_json(receipt_path,receipt);write_json(audit/'D1-review.json',result)
    state=read_json(state_path);progress=state['items'][0]
    progress.pop('finalDecision');progress['status']='awaiting_visual_qa'
    progress['attempts']=[{'attempt':1},{'attempt':2},progress['attempts'][0]]
    write_json(state_path,state)
    assert recovery.seal_rejections(task_path,state_path)=={'humanRequired':[1]}
    sealed=read_json(state_path)['items'][0]
    assert sealed['status']==sealed['finalDecision']=='full_review_required'
    assert sealed['attempts'][-1]['fullVisualQa']['review']==result['review']
