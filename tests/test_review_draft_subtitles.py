import copy
import json
import subprocess
from pathlib import Path

import pytest

from pipeline import review_draft as d, review_draft_subtitles as c, review_draft_sticker as s
from pipeline import teacher_sticker as t
from pipeline.config import FFMPEG_BIN, NODE_EXE, ROOT
from pipeline.core.utils import read_json, write_json
from pipeline.isolated_agent import fingerprint
from pipeline.topics_local import NO_HIGHLIGHT_MARKER

_cleanup_source_identity = c.source_identity


@pytest.fixture
def draft_job(tmp_path, monkeypatch):
    texts = ['欢迎张三，公屏扣一。', '先弄清客户为什么买。', '先弄清客户为什么买。',
             '然后我们的客户预算是一万元。', '一号链接赶紧下单。', '这就是你需要验证的需求。']
    source = []
    for i, text in enumerate(texts):
        start, end = i*1000, (i+1)*1000
        source.append({'text': text, 'start_time': start, 'end_time': end, 'words': [
            {'text': ch, 'start_time': round(start+j*1000/len(text)), 'end_time': round(start+(j+1)*1000/len(text))}
            for j, ch in enumerate(text)]})
    rec = {'record_id': 'rec1', 'fields': {'序号': 1, '批次': 'batch', '标题': 'D1｜客户需求',
        '内容': '\n'.join(f'[00:00:0{i}] {text}' for i, text in enumerate(texts)), 'U编号区间': 'U0000 - U0005',
        '适用账号': '商学院商业号', '高光片段': NO_HIGHLIGHT_MARKER, 'AI审核结论': '通过', '状态': '待选', '封面': [{'file_token': 'cover'}]}}
    write_json(tmp_path/'semantic-source.json', {'result': {'utterances': source}})
    monkeypatch.setattr(d, 'job_dir', lambda *a: tmp_path)
    monkeypatch.setattr(c, 'job_dir', lambda *a: tmp_path)
    monkeypatch.setattr(c, 'read_manifest', lambda *a: {})
    monkeypatch.setattr(d, 'review_passes', lambda *a: ({1: None}, 'review-fingerprint'))
    monkeypatch.setattr(d, 'fetch_records', lambda *a: [copy.deepcopy(rec)])
    monkeypatch.setattr(c, 'source_identity', lambda *a: {'semanticSha256': 'source'})
    monkeypatch.setattr(d.f, '_target', lambda *a: ('base', 'table', {}))
    monkeypatch.setattr(d.f, '_selection_fields', lambda *a: [{'field_name': c.FIELD, 'type': 1}])
    writes = []
    def api(method, path, body=None):
        if method == 'PUT':
            writes.append(body)
            rec['fields'].update(body['fields'])
        return {'record': copy.deepcopy(rec)}
    monkeypatch.setattr(d.f, '_api', api)
    task = c.prepare('batch')
    item = task['items'][0]
    decisions = [{'utteranceIndex': i, 'decision': 'keep'} for i in range(6)]
    decisions[0] = {'utteranceIndex': 0, 'decision': 'remove', 'category': 'chat_interaction', 'reason': '直播欢迎点名并要求公屏扣字'}
    decisions[2] = {'utteranceIndex': 2, 'decision': 'remove', 'category': 'duplicate', 'reason': '与U1重复且没有新增信息', 'duplicateOfUtteranceIndex': 1}
    decisions[4] = {'utteranceIndex': 4, 'decision': 'remove', 'category': 'live_order_prompt', 'reason': '纯直播催下单话术，无正文信息'}
    raw = {k: item[k] for k in ['index', 'recordId', 'evidenceFingerprint']}
    raw['decisions'] = decisions
    proposal = read_json(tmp_path/c.PROPOSALS)
    proposal['items'] = [raw]
    write_json(tmp_path/c.PROPOSALS, proposal)
    return tmp_path, rec, source, task, item, raw, writes


def test_compiler_keeps_substantive_filler_words_and_drops_only_whole_sentences(draft_job):
    folder, rec, source, task, item, raw, writes = draft_job
    result = c.compile_decisions(item, raw)
    assert result['keptUtteranceIndexes'] == [1, 3, 5]
    assert '然后我们的客户预算是一万元。' in result['draftContent']
    assert [x['utteranceIndex'] for x in result['removedSentences']] == [0, 2, 4]
    row = d.view(rec)
    plan = d.compile_plan(row, source, {}, kept_utterance_indexes=result['keptUtteranceIndexes'])
    assert plan['startUtteranceIndex'] == 1 and plan['endUtteranceIndex'] == 5
    assert [(x['startMs'], x['endMs']) for x in plan['cleanup']['removeSourceRangesMs']] == [(2000, 3000), (4000, 5000)]
    assert plan['cleanup']['autoDetect'] is False and plan['reviewDraft']['humanSubtitlesApproved'] is False
    assert [x['utteranceIndex'] for x in plan['draftSubtitles']] == [1, 3, 5]
    timeline = d.draft_timeline(plan, source)
    assert timeline[-1]['outputEndMs'] == 3000
    assert [d.draft_frame_time(timeline, x)[0] for x in [500, 1500, 2500]] == [1500, 3500, 5500]
    assert writes == [] and not (folder/'subtitle-approved-plan.json').exists()


def test_visual_rule_update_preserves_cleanup_but_source_edit_invalidates_it(draft_job, monkeypatch):
    folder, rec, source, task, item, raw, writes = draft_job
    identity = {'semanticSha256': 'source', 'rendererSha256': 'old-renderer',
                'stickerPolicySha256': 'old-sticker', 'stickerGeometrySha256': 'old-geometry',
                'renderContractsSha256': 'old-contract'}
    monkeypatch.setattr(d, 'source_identity', lambda _: dict(identity))
    monkeypatch.setattr(c, 'source_identity', _cleanup_source_identity)
    assert c.current_task('batch')[0]['taskFingerprint'] == task['taskFingerprint']
    for name in ('rendererSha256', 'stickerPolicySha256', 'stickerGeometrySha256', 'renderContractsSha256'):
        identity[name] = 'new-visual-rules'
    assert c.current_task('batch')[0]['taskFingerprint'] == task['taskFingerprint']
    identity['semanticSha256'] = 'edited-source'
    with pytest.raises(d.ReviewDraftError, match='源素材已变'):
        c.current_task('batch')
    assert writes == []


@pytest.mark.parametrize('mutation', ['missing', 'rewrite', 'duplicate_ref_removed', 'all_removed', 'foreign'])
def test_invalid_whole_sentence_decisions_fail(draft_job, mutation):
    folder, rec, source, task, item, raw, writes = draft_job
    raw = copy.deepcopy(raw)
    if mutation == 'missing': raw['decisions'].pop()
    if mutation == 'rewrite': raw['decisions'][1]['text'] = '擅自改写'
    if mutation == 'duplicate_ref_removed': raw['decisions'][2]['duplicateOfUtteranceIndex'] = 0
    if mutation == 'all_removed':
        raw['decisions'] = [{'utteranceIndex': i, 'decision': 'remove', 'category': 'pure_filler', 'reason': '声称是口水句'} for i in range(6)]
    if mutation == 'foreign': raw['recordId'] = 'other'
    with pytest.raises(d.ReviewDraftError): c.compile_decisions(item, raw)


def test_missing_field_blocks_writing_original_content(draft_job, monkeypatch):
    folder, rec, source, task, item, raw, writes = draft_job
    compiled = c.compile_decisions(item, raw)
    entry = {**item, **compiled, 'sourceIdentity': {'semanticSha256': 'source'}, 'entryFingerprint': 'entry'}
    monkeypatch.setattr(d.f, '_selection_fields', lambda *a: [])
    with pytest.raises(d.ReviewDraftError, match='新增文本字段'):
        c.publish_entries('batch', [d.view(rec)], [entry])
    assert writes == []


def test_publish_is_idempotent_and_only_writes_draft_subtitles(draft_job):
    folder, rec, source, task, item, raw, writes = draft_job
    original = copy.deepcopy(rec['fields'])
    entry = {**item, **c.compile_decisions(item, raw), 'sourceIdentity': {'semanticSha256': 'source'}, 'entryFingerprint': 'entry'}
    c.publish_entries('batch', [d.view(rec)], [entry])
    c.publish_entries('batch', [d.view(rec)], [entry])
    assert len(writes) == 1 and set(writes[0]['fields']) == {'草稿字幕'}
    assert {k: v for k, v in rec['fields'].items() if k != '草稿字幕'} == original
    assert '公屏' not in rec['fields']['草稿字幕'] and '下单' not in rec['fields']['草稿字幕']


def test_v2_pause_before_cleanup_write_does_not_poison_publication_resume(draft_job):
    folder, rec, source, task, item, raw, writes = draft_job
    entry = {**item, **c.compile_decisions(item, raw), 'sourceIdentity': {'semanticSha256': 'source'}, 'entryFingerprint': 'entry'}
    checks = []
    def guard():
        checks.append(1)
        if len(checks) == 2:
            raise d.ReviewDraftError('paused')
    with pytest.raises(d.ReviewDraftError, match='paused'):
        c.publish_entries('batch', [d.view(rec)], [entry], publication_guard=guard)
    assert writes == []
    c.publish_entries('batch', [d.view(rec)], [entry])
    assert len(writes) == 1


def test_edited_draft_subtitles_are_not_overwritten(draft_job):
    folder, rec, source, task, item, raw, writes = draft_job
    entry = {**item, **c.compile_decisions(item, raw), 'sourceIdentity': {'semanticSha256': 'source'}, 'entryFingerprint': 'entry'}
    rec['fields']['草稿字幕'] = '其他人修改了这一栏'
    with pytest.raises(d.ReviewDraftError, match='其他人修改'):
        c.publish_entries('batch', [d.view(rec)], [entry])
    assert writes == []


@pytest.mark.parametrize('remote_committed', [True, False])
def test_unknown_field_write_is_read_back_before_any_retry(draft_job, monkeypatch, remote_committed):
    folder, rec, source, task, item, raw, writes = draft_job
    entry = {**item, **c.compile_decisions(item, raw), 'sourceIdentity': {'semanticSha256': 'source'}, 'entryFingerprint': 'entry'}
    attempts = []
    def api(method, path, body=None):
        if method == 'PUT':
            attempts.append(body)
            if remote_committed: rec['fields'].update(body['fields'])
            raise OSError('response lost')
        return {'record': copy.deepcopy(rec)}
    monkeypatch.setattr(d.f, '_api', api)
    with pytest.raises(OSError): c.publish_entries('batch', [d.view(rec)], [entry])
    if remote_committed:
        c.publish_entries('batch', [d.view(rec)], [entry])
    else:
        with pytest.raises(d.ReviewDraftError, match='结果未知'):
            c.publish_entries('batch', [d.view(rec)], [entry])
    assert len(attempts) == 1


def test_sticker_preflight_samples_only_retained_audio_video(draft_job, monkeypatch):
    folder, rec, source, task, item, raw, writes = draft_job
    plan = d.compile_plan(d.view(rec), source, {}, kept_utterance_indexes=[1, 3, 5])
    monkeypatch.setattr(s, 'job_dir', lambda *a: folder)
    monkeypatch.setattr(s, 'read_manifest', lambda *a: {'sourcePath': str(folder/'source.mp4')})
    monkeypatch.setattr(s, 'plans_for', lambda *a: ([d.view(rec)], [plan], source))
    monkeypatch.setattr(d, 'source_identity', lambda *a: {'source': 'fixture'})
    monkeypatch.setattr(t, '_video_geometry', lambda *a: {'canvasWidth': 1080, 'canvasHeight': 1920})
    def extract(video, at_ms, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'fixture-frame')
    monkeypatch.setattr(t, '_extract_frame', extract)
    prepared = s.prepare('batch')
    frames = prepared['items'][0]['frameEvidence']
    assert len(frames) == 10
    assert all(any(a <= f['timeMs'] < b for a, b in [(1000, 2000), (3000, 4000), (5000, 6000)]) for f in frames)
    assert next(f for f in frames if f['part'] == 'output-middle')['timeMs'] == 3500


def test_render_loader_cannot_accept_parent_written_cleanup_without_child_execution(draft_job):
    from pipeline.isolated_agent import IsolatedAgentError
    folder, rec, source, task, item, raw, writes = draft_job
    entry = {**item, **c.compile_decisions(item, raw), 'policyVersion': c.POLICY,
        'sourceIdentity': {'semanticSha256': 'source'}, 'taskFingerprint': task['taskFingerprint'],
        'decisions': raw['decisions'], 'agentExecutionFingerprint': 'handwritten-success'}
    entry['entryFingerprint'] = fingerprint(entry)
    write_json(folder/c.PLAN, {'version': 1, 'batchId': 'batch', 'policyVersion': c.POLICY, 'items': [entry]})
    rec['fields']['草稿字幕'] = entry['draftContent']
    with pytest.raises((OSError, IsolatedAgentError, d.ReviewDraftError)):
        d.compile_cleaned_plans('batch', [d.view(rec)], source, {})
    assert not list(folder.glob('*.mp4')) and writes == []


def test_draft_compile_rejects_empty_reordered_or_overlapping_keeps(draft_job):
    folder, rec, source, task, item, raw, writes = draft_job
    for kept in [[], [3, 1], [1, 1], [99]]:
        with pytest.raises(d.ReviewDraftError): d.compile_plan(d.view(rec), source, {}, kept_utterance_indexes=kept)
    source[2]['start_time'] = 1900
    rec['fields']['内容'] = '\n'.join(f"[{d.ms_to_clock(x['start_time'], with_ms=False)}] {x['text']}" for x in source)
    with pytest.raises(d.ReviewDraftError, match='时间范围重叠'):
        d.compile_plan(d.view(rec), source, {}, kept_utterance_indexes=[1, 3, 5])


def test_deleted_hook_is_not_reintroduced(draft_job):
    folder, rec, source, task, item, raw, writes = draft_job
    # Shift later rows so U4 is a legal existing highlight, then remove it.
    for i in range(2, 6):
        source[i]['start_time'] += 4000
        source[i]['end_time'] += 4000
        for w in source[i]['words']: w['start_time'] += 4000; w['end_time'] += 4000
    rec['fields']['内容'] = '\n'.join(f"[{d.ms_to_clock(x['start_time'], with_ms=False)}] {x['text']}" for x in source)
    rec['fields']['高光片段'] = f"[00:00:08] {source[4]['text']}"
    plan = d.compile_plan(d.view(rec), source, {}, kept_utterance_indexes=[1, 3, 5])
    assert plan['hook'] is None
    assert 'hookSuppressedReason' in plan['reviewDraft']['wholeSentenceCleanup']


def test_native_draft_deletes_sentence_video_audio_and_captions_together(draft_job):
    import numpy as np
    folder, rec, source, task, item, raw, writes = draft_job
    # Every source sentence has a different solid color and audible tone.
    colors = ['red', 'lime', 'red', 'blue', 'red', 'white']
    tones = [200, 440, 1100, 660, 1300, 880]
    clips = []
    for i, (color, tone) in enumerate(zip(colors, tones)):
        clip = folder/f'source-{i}.mp4'
        subprocess.run([str(FFMPEG_BIN), '-hide_banner', '-loglevel', 'error', '-y', '-f', 'lavfi', '-i',
            f'color=c={color}:s=128x228:r=12:d=1', '-f', 'lavfi', '-i', f'sine=frequency={tone}:sample_rate=48000:duration=1',
            '-c:v', 'libx264', '-preset', 'ultrafast', '-threads', '1', '-c:a', 'aac', '-shortest', str(clip)], check=True)
        clips.append(clip)
    concat = folder/'concat.txt'
    concat.write_text('\n'.join(f"file '{p.as_posix()}'" for p in clips), encoding='utf-8')
    video = folder/'source.mp4'
    subprocess.run([str(FFMPEG_BIN), '-hide_banner', '-loglevel', 'error', '-y', '-f', 'concat', '-safe', '0', '-i', str(concat), '-c', 'copy', str(video)], check=True)
    plan = d.compile_plan(d.view(rec), source, {}, kept_utterance_indexes=[1, 3, 5], cleanup_fingerprint='fixture-cleanup')
    asset = t.resolve_account_asset(['商学院商业号'])
    plan['teacherSticker'] = {**asset, **s.approved_placement(asset, 720, 1280), 'canvasWidth': 720, 'canvasHeight': 1280,
        'evidenceFingerprint': 'a'*64, 'subjectPosition': 'center', 'faceBand': 'middle', 'faceClearance': 'clear',
        'faceGapPixels': 39, 'visualPolicyVersion': s.POLICY_VERSION, 'subtitleBand': 'standard',
        'subtitleFaceClearance': 'clear', 'subtitleMarginV': 320, 'confidence': 'high', 'reason': '原尺寸静态预检通过'}
    plan['reviewDraft']['stickerRequired'] = True
    plan['subtitles'].update(marginV=320, positionBand='standard')
    write_json(folder/'plan.json', [plan])
    output = folder/'output'
    subprocess.run([str(NODE_EXE), str(ROOT/'scripts/newcut.mjs'), 'render', '--video', str(video),
        '--transcript', str(folder/'semantic-source.json'), '--plan', str(folder/'plan.json'), '--output', str(output),
        '--review-draft', '720p'], cwd=ROOT, check=True, capture_output=True)
    resolved = read_json(output/'edit-plans.json')[0]
    media = d.probe(Path(resolved['videoFile']))
    assert abs(media['durationSeconds']-3) < .12
    assert [x['utteranceIndex'] for x in resolved['draftSubtitles']] == [1, 3, 5]
    assert resolved['reviewDraft']['humanSubtitlesApproved'] is False
    assert not (folder/'subtitle-approved-plan.json').exists()
    for second, rgb, tone in zip([.5, 1.5, 2.5], [(0, 255, 0), (0, 0, 255), (255, 255, 255)], [440, 660, 880]):
        pixel = subprocess.check_output([str(FFMPEG_BIN), '-v', 'error', '-ss', str(second), '-i', resolved['videoFile'],
            '-frames:v', '1', '-vf', 'crop=40:40:650:1100,scale=1:1', '-pix_fmt', 'rgb24', '-f', 'rawvideo', 'pipe:1'])
        assert all(abs(a-b) < 35 for a, b in zip(pixel, rgb)), (second, list(pixel))
        audio = subprocess.check_output([str(FFMPEG_BIN), '-v', 'error', '-ss', str(second-.15), '-t', '0.3', '-i', resolved['videoFile'],
            '-vn', '-ac', '1', '-ar', '8000', '-f', 'f32le', 'pipe:1'])
        samples = np.frombuffer(audio, dtype=np.float32)
        peak = np.fft.rfftfreq(len(samples), 1/8000)[np.argmax(np.abs(np.fft.rfft(samples)))]
        assert abs(peak-tone) < 15, (second, peak, tone)
