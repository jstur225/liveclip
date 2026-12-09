import copy
import json
import subprocess
import pytest
from pipeline import sticker_brief_occlusion as brief, teacher_sticker as t
from pipeline.config import NODE_EXE, ROOT
from pipeline.isolated_agent import fingerprint


@pytest.fixture
def approved(tmp_path):
    item={'index':7,'recordId':'rec7','evidenceFingerprint':'a'*64,
          'canvasHeight':1280,'canvasWidth':720,'frameEvidence':[
              {'timeMs':i*1000,'outputTimeMs':i*500,'sha256':str(i)*64} for i in range(10)]}
    receipt=brief.record(tmp_path,batch_id='batch',item=item,task_fingerprint='b'*64,frame_indices=[2],
        reply={'decision':'allow-brief-occlusion','userReply':'偶尔挡一两帧没有关系的'})
    context=dict(directory=tmp_path,batch_id='batch',index=7,record_id='rec7',
                 task_fingerprint='b'*64,evidence_fingerprint='a'*64,task_item=item)
    return tmp_path,item,receipt,context


def test_actual_reply_binds_exact_sample_and_never_claims_it_passed(approved):
    folder,item,receipt,context=approved
    assert brief.validate(receipt,**context)==receipt
    assert receipt['scope']['exceptedFrames']==[{'frameIndex':2,'sourceTimeMs':1000,'outputTimeMs':500,'sourceFrameSha256':'1'*64}]
    with pytest.raises(ValueError):brief.record(folder,batch_id='batch',item=item,task_fingerprint='b'*64,
        frame_indices=[1,2,3],reply={'decision':'allow-brief-occlusion','userReply':'允许'})


@pytest.mark.parametrize('mutation',['record','task','sample','missing-registration'])
def test_foreign_stale_or_tampered_exception_cannot_be_used(approved,mutation):
    folder,item,receipt,context=approved
    bad=copy.deepcopy(receipt)
    if mutation=='record':context['record_id']='other'
    if mutation=='task':context['task_fingerprint']='c'*64
    if mutation=='sample':context['task_item']['frameEvidence'][1]['timeMs']+=1
    if mutation=='missing-registration':(folder/brief.APPROVALS).unlink()
    with pytest.raises(ValueError):brief.validate(bad,**context)


def test_python_native_proposal_preserves_qualified_clearance_and_checks_other_frames(approved):
    folder,item,receipt,context=approved
    candidate=t.choose_static_placement(t.resolve_account_asset(['商学院商业号']),720,1280,'right-middle')
    item['candidatePlacements']=[{**candidate,'scalePercent':100,'compatibleSubtitleBands':['standard']}]
    plan=[{'index':7,'recordId':'rec7'}]
    raw={'index':7,'recordId':'rec7','evidenceFingerprint':'a'*64,'subjectPosition':'left','faceBand':'middle',
         'faceClearance':brief.CLEARANCE,'placementZone':'right-middle','scalePercent':100,'rejectedScalePercents':[],
         'subtitleBand':'standard','subtitleFaceClearance':'clear','confidence':'medium','reason':'用户仅允许一帧短暂遮挡，其他九帧仍逐条审核',
         'faceGapPixels':52,'briefOcclusionAuthorization':receipt,'leftPlacementRejected':{'faceClearance':'blocked','reason':'左侧实际抽帧遮住脸'}}
    payload={'version':t.PROPOSAL_VERSION,'batchId':'batch','policyVersion':t.POLICY_VERSION,
             'renderLayoutPlanFingerprint':fingerprint(plan),'taskFingerprint':'b'*64,'items':[raw]}
    def validate():return t._validate_proposals(payload,plan,batch_id='batch',plan_fp=fingerprint(plan),
        task_fingerprint='b'*64,task_items_by_index={7:item},disable_authorization_dir=folder)
    result=validate()[0]
    assert result['faceClearance']==brief.CLEARANCE and result['faceGapPixelsScope']=='non-excepted-sampled-frames'
    raw['faceGapPixels']=38
    with pytest.raises(t.TeacherStickerError,match='faceGapPixels'):validate()
    raw['faceGapPixels']=52;raw['faceClearance']='clear'
    with pytest.raises(t.TeacherStickerError,match='全帧'):validate()


def test_node_contract_checks_cross_language_scope_and_record(approved):
    folder,item,receipt,context=approved
    sticker={'index':7,'recordId':'rec7','evidenceFingerprint':'a'*64,'faceClearance':brief.CLEARANCE,
             'briefOcclusionAuthorization':receipt,'faceGapPixelsScope':'non-excepted-sampled-frames'}
    source="import {validateBriefOcclusion} from './scripts/runtime/packages/newcut-core/src/sticker-brief-occlusion.mjs';"
    source+='const x='+json.dumps(sticker,ensure_ascii=False)+';'
    source+='if(!validateBriefOcclusion(x))throw Error("valid exception rejected");'
    source+='x.recordId="other";let rejected=false;try{validateBriefOcclusion(x)}catch{rejected=true}if(!rejected)throw Error("foreign exception accepted");'
    result=subprocess.run([str(NODE_EXE),'--input-type=module','--eval',source],cwd=ROOT,capture_output=True,text=True)
    assert result.returncode==0,result.stderr


def test_three_samples_require_a_separate_exact_user_reply_and_match_node(approved):
    folder,item,receipt,context=approved
    reply={'decision':'allow-brief-occlusion','userReply':'放右侧吧，偶尔的挡脸，偶尔几帧是没有关系的',
        'approvedSampleFrameIndices':[2,4,7],
        'authorizationContext':'本条右侧第2、4、7帧触及面颊，用户明确选择仍放右侧。'}
    three=brief.record(folder,batch_id='batch',item=item,task_fingerprint='b'*64,
        frame_indices=[2,4,7],reply=reply)
    assert brief.validate(three,**context)==three
    sticker={'index':7,'recordId':'rec7','evidenceFingerprint':'a'*64,'faceClearance':brief.CLEARANCE,
        'briefOcclusionAuthorization':three,'faceGapPixelsScope':'non-excepted-sampled-frames'}
    source="import {validateBriefOcclusion} from './scripts/runtime/packages/newcut-core/src/sticker-brief-occlusion.mjs';"
    source+='const x='+json.dumps(sticker,ensure_ascii=False)+';'
    source+='if(!validateBriefOcclusion(x))throw Error("explicit three-sample reply rejected");'
    source+='delete x.briefOcclusionAuthorization.scope.explicitThreeSampleApproval;'
    source+='let rejected=false;try{validateBriefOcclusion(x)}catch{rejected=true}if(!rejected)throw Error("unqualified three samples accepted");'
    result=subprocess.run([str(NODE_EXE),'--input-type=module','--eval',source],cwd=ROOT,capture_output=True,text=True)
    assert result.returncode==0,result.stderr
    for key in ('approvedSampleFrameIndices','authorizationContext'):
        bad={k:v for k,v in reply.items() if k!=key}
        with pytest.raises(ValueError):brief.record(folder,batch_id='batch',item=item,
            task_fingerprint='b'*64,frame_indices=[2,4,7],reply=bad)
    other={**context,'record_id':'other'}
    with pytest.raises(ValueError):brief.validate(three,**other)
    with pytest.raises(ValueError):brief.record(folder,batch_id='batch',item=item,
        task_fingerprint='b'*64,frame_indices=[1,2,4,7],reply=reply)
