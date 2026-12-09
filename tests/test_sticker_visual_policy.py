"""Cross-language regressions for the user's fixed sticker/subtitle rules."""
import hashlib
import json
import subprocess

import pytest

from pipeline import teacher_sticker as t, review_draft_sticker as draft
from pipeline.config import NODE_EXE, ROOT
from pipeline import render


def proposal(height, gap):
    raw = {'index': 1, 'evidenceFingerprint': 'a'*64, 'subjectPosition': 'center',
           'faceBand': 'middle', 'faceClearance': 'clear', 'faceGapPixels': gap,
           'placementZone': 'left-middle', 'scalePercent': 100, 'rejectedScalePercents': [],
           'subtitleBand': 'standard', 'subtitleFaceClearance': 'clear',
           'confidence': 'high', 'reason': '逐帧核对下巴净空和贴片字幕顺序'}
    payload = {'version': t.PROPOSAL_VERSION, 'policyVersion': draft.POLICY_VERSION,
               'batchId': 'batch', 'renderLayoutPlanFingerprint': 'plan', 'items': [raw]}
    task = {1: {'evidenceFingerprint': 'a'*64, 'canvasHeight': height,
                'candidatePlacements': [{'placementZone': 'left-middle', 'scalePercent': 100,
                                         'compatibleSubtitleBands': ['standard', 'lowered']}]}}
    return payload, task


@pytest.mark.parametrize('height,gap,valid', [(1280, 38, False), (1280, 39, True),
                                           (1920, 57, False), (1920, 58, True), (1280, None, False)])
@pytest.mark.parametrize('scale', [100, 80])
def test_review_requires_conservative_three_percent_gap(height, gap, valid, scale):
    payload, task = proposal(height, gap)
    task[1]['candidatePlacements'] = [
        {'placementZone': zone, 'scalePercent': s, 'compatibleSubtitleBands': ['standard']}
        for s in t.STICKER_SCALE_PERCENTS for zone in t.LAYOUT_POLICY['placementOrder']]
    payload['items'][0].update(scalePercent=scale,
        rejectedScalePercents=list(t.STICKER_SCALE_PERCENTS[:t.STICKER_SCALE_PERCENTS.index(scale)]))
    if valid:
        result = t._validate_proposals(payload, [{'index': 1}], batch_id='batch', plan_fp='plan', task_items_by_index=task, visual_policy=draft.POLICY_VERSION, subtitle_bands=draft.DRAFT_SUBTITLE_BANDS)
        assert result[0]['faceGapPixels'] == gap
    else:
        with pytest.raises(t.TeacherStickerError, match='至少3%'):
            t._validate_proposals(payload, [{'index': 1}], batch_id='batch', plan_fp='plan', task_items_by_index=task, visual_policy=draft.POLICY_VERSION, subtitle_bands=draft.DRAFT_SUBTITLE_BANDS)


def test_formal_and_draft_share_visual_rules_without_enabling_auto_drafts():
    from pipeline import review_draft as d
    assert t.MINIMUM_FACE_GAP_RATIO == draft.MINIMUM_FACE_GAP_RATIO == .03
    assert t.STICKER_SCALE_PERCENTS == (100, 90, 80, 70)
    asset = t.resolve_account_asset(['商学院商业号'])
    original = t.choose_static_placement(asset, 1080, 1920, 'left-middle')
    scaled = t.choose_static_placement(asset, 1080, 1920, 'left-middle', scale_percent=90)
    assert scaled['width'] < original['width'] and scaled['y'] > original['y']
    with pytest.raises(t.TeacherStickerError, match='候选'):
        t.choose_static_placement(asset, 1080, 1920, 'left-middle', scale_percent=60)
    with pytest.raises(t.TeacherStickerError, match='尺寸基准'):
        t._task_asset(['商学院商业号'], {'renderTask': {'teacherStickerScale': .8}})
    assert d.POLICY['mode'] == 'sidecar' and d.POLICY['automatic'] is False


def test_required_closeup_sticker_preserves_original_subtitles(tmp_path):
    from PIL import Image, ImageDraw
    from pipeline.sticker_visible_fit import validate_visible_fit
    asset = t.resolve_account_asset(['四柱八字号'])
    placement = t.choose_static_placement(asset, 1080, 1920, 'left-nearchin')
    assert (placement['x'], placement['y'], placement['width'], placement['height']) == (12, 1120, 430, 252)
    ink_path = tmp_path / 'ink.png'
    image = Image.new('RGB', (1080,1920)); ImageDraw.Draw(image).rectangle((100,1366,980,1439), fill='white'); image.save(ink_path)
    preview = tmp_path / 'preview.png'; image.save(preview)
    ass = tmp_path / 'preview.ass'; ass.write_text('test fixture', encoding='utf-8')
    proof = {'assetSha256':asset['assetSha256'], 'assetAlphaThreshold':16,
             'nativeVisibleBounds':[12,0,412,234], 'subtitleInkBounds':[100,1366,981,1440],
             'subtitleMarginV':480,'fontSize':85,'maxLines':1,'maxCharsPerLine':13,'outlineSafetyPx':5,
             'approvedTextFingerprint':t._fingerprint(['人工终稿'])}
    for name,path in [('preview',preview),('subtitleInk',ink_path),('subtitleAss',ass)]:
        proof[name+'Path']=str(path);proof[name+'Sha256']=hashlib.sha256(path.read_bytes()).hexdigest()
    assert validate_visible_fit(placement,1080,1920,'standard',proof,text_fingerprint=t._fingerprint(['人工终稿']))
    with pytest.raises(t.TeacherStickerError):
        validate_visible_fit(placement,1080,1920,'standard',None)
    with pytest.raises(t.TeacherStickerError):
        validate_visible_fit(placement,1080,1920,'sticker-lowered',proof)
    with pytest.raises(t.TeacherStickerError):
        validate_visible_fit({**placement,'width':400},1080,1920,'standard',proof)
    sticker = {**asset,**placement,'canvasWidth':1080,'canvasHeight':1920,
               'visualPolicyVersion':t.EXPLICIT_REQUIRED_VISUAL_POLICY,'faceGapPixels':60,'scalePercent':100,
               'subtitleBand':'standard','subtitleMarginV':480,'visibleFitReview':proof,
               'subjectPosition':'center','faceBand':'middle','faceClearance':'clear',
               'subtitleFaceClearance':'clear','evidenceFingerprint':'a'*64}
    plan = [{'index':1,'title':'贴片布局测试','titleLines':['贴片布局测试'],
             'startUtteranceIndex':0,'endUtteranceIndex':0,
             'subtitles':{'positionBand':'standard','marginV':480,'fontSize':85,'maxLines':1,'maxCharsPerLine':13},
             'teacherSticker':sticker}]
    script = "import {validateSemanticPlan} from './scripts/runtime/packages/newcut-core/src/index.mjs';"
    script += f'validateSemanticPlan({json.dumps(plan)});'
    result = subprocess.run([str(NODE_EXE),'--input-type=module','--eval',script],cwd=ROOT,capture_output=True)
    assert result.returncode==0,result.stderr
    ink_path.write_bytes(b'changed')
    with pytest.raises(t.TeacherStickerError, match='指纹已变'):
        validate_visible_fit(placement,1080,1920,'standard',proof)


def test_required_sticker_cannot_be_silently_disabled():
    payload, task = proposal(1920, 60)
    payload['items'][0].update(disabled=True, rejectedScalePercents=[100])
    task[1]['stickerRequired'] = True
    with pytest.raises(t.TeacherStickerError, match='不能输出无贴片'):
        t._validate_proposals(payload, [{'index': 1}], batch_id='batch', plan_fp='plan', task_items_by_index=task, visual_policy=draft.POLICY_VERSION, subtitle_bands=draft.DRAFT_SUBTITLE_BANDS)


def test_both_sides_at_all_scales_must_be_rejected_before_requesting_omission():
    payload, task = proposal(1280, 39)
    task[1]['candidatePlacements'] = [
        {'placementZone': zone, 'scalePercent': s, 'compatibleSubtitleBands': ['standard']}
        for s in t.STICKER_SCALE_PERCENTS for zone in t.LAYOUT_POLICY['placementOrder']]
    payload['items'][0].update(disabled=True, rejectedScalePercents=[100])
    kwargs = dict(batch_id='batch', plan_fp='plan', task_items_by_index=task)
    with pytest.raises(t.TeacherStickerError, match='全部候选尺寸'):
        t._validate_proposals(payload, [{'index': 1}], **kwargs)
    payload['items'][0]['rejectedScalePercents'] = [100, 90, 80, 70]
    with pytest.raises(t.StickerDisableAuthorizationRequired):
        t._validate_proposals(payload, [{'index': 1}], **kwargs)


def test_scaled_candidates_do_not_reuse_original_size_nearchin_exception():
    asset = t.resolve_account_asset(['四柱八字号'])
    for scale in (90, 80, 70):
        with pytest.raises(t.TeacherStickerError, match='1080P原尺寸'):
            t.choose_static_placement(asset, 1080, 1920, 'left-nearchin', scale_percent=scale)


def test_lowering_requires_reason_preview_and_unchanged_hash(tmp_path):
    payload, task = proposal(1280, 39)
    raw = payload['items'][0]
    raw['subtitleBand'] = 'lowered'
    with pytest.raises(t.TeacherStickerError, match='尽量不下移'):
        t._validate_proposals(payload, [{'index': 1}], batch_id='batch', plan_fp='plan', task_items_by_index=task, visual_policy=draft.POLICY_VERSION, subtitle_bands=draft.DRAFT_SUBTITLE_BANDS)
    preview = tmp_path / 'actual-ass-preview.png'
    from PIL import Image
    Image.new('RGB', (720, 1280)).save(preview)
    raw['subtitleAdjustment'] = {'originalPositionRejected': True, 'reason': '原位字幕与演示物重叠，已静态预检下移方案',
                                 'previewPath': str(preview), 'previewSha256': hashlib.sha256(preview.read_bytes()).hexdigest()}
    assert t._validate_proposals(payload, [{'index': 1}], batch_id='batch', plan_fp='plan', task_items_by_index=task, visual_policy=draft.POLICY_VERSION, subtitle_bands=draft.DRAFT_SUBTITLE_BANDS)[0]['subtitleAdjustment']
    preview.write_bytes(b'changed')
    with pytest.raises(t.TeacherStickerError, match='指纹已变'):
        t._validate_proposals(payload, [{'index': 1}], batch_id='batch', plan_fp='plan', task_items_by_index=task, visual_policy=draft.POLICY_VERSION, subtitle_bands=draft.DRAFT_SUBTITLE_BANDS)


@pytest.mark.parametrize('height,width,gap,scale,size_delta,valid', [
    (1280, 720, 39, 100, 0, True), (1280, 720, 38, 100, 0, False),
    (1920, 1080, 58, 100, 0, True), (1920, 1080, 57, 100, 0, False),
    (1280, 720, 39, 90, 0, False), (1280, 720, 39, 100, -1, False),
])
def test_node_enforces_same_gap_and_original_dimensions(height, width, gap, scale, size_delta, valid):
    asset = t.resolve_account_asset(['商学院商业号'])
    sticker = {**asset, **t.choose_static_placement(asset, width, height, 'left-middle'),
               'canvasWidth': width, 'canvasHeight': height, 'visualPolicyVersion': t.EXPLICIT_REQUIRED_VISUAL_POLICY,
               'faceGapPixels': gap, 'scalePercent': scale, 'subtitleBand': 'standard'}
    sticker['width'] += size_delta
    script = "import {validateTeacherStickerVisualPolicy} from './scripts/runtime/packages/newcut-core/src/index.mjs';"
    script += f'validateTeacherStickerVisualPolicy({json.dumps(sticker)});'
    result = subprocess.run([str(NODE_EXE), '--input-type=module', '--eval', script], cwd=ROOT, capture_output=True)
    assert (result.returncode == 0) == valid, result.stderr


def test_draft_never_places_sticker_below_captions():
    with pytest.raises(Exception, match='完整位于贴片下方'):
        draft.validate_pair({'y': 960, 'height': 235}, 720, 1280, 'standard')


def test_formal_render_preserves_review_and_original_size_metadata():
    asset = t.resolve_account_asset(['商学院商业号'])
    layout = {**asset, **t.choose_static_placement(asset, 1080, 1920, 'left-middle'),
              'subjectPosition': 'center', 'faceClearance': 'clear', 'faceGapPixels': 58,
              'evidenceFingerprint': 'a'*64, 'scalePercent': 100, 'visualPolicyVersion': t.EXPLICIT_REQUIRED_VISUAL_POLICY,
              'subtitleBand': 'standard', 'subtitleFaceClearance': 'clear', 'subtitleMarginV': 480,
              'canvasWidth': 1080, 'canvasHeight': 1920, 'confidence': 'high', 'reason': '本条抽帧审核通过'}
    result = render.apply_teacher_sticker_layout([{'index': 1}], {1: layout}, 'layout-fingerprint')[0]
    for key in ['faceGapPixels', 'scalePercent', 'visualPolicyVersion', 'nativeWidth', 'nativeHeight', 'configuredWidthRatio']:
        assert result['teacherSticker'][key] == layout[key]
