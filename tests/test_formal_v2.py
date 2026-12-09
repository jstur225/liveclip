"""Default new-batch V2, explicit V1 and historical-batch compatibility."""
import json
import sys

import pytest

from pipeline import workflow as w, formal_v2 as v2
from pipeline import review_draft as d, review_draft_subtitles as c
from pipeline import review_draft_duration as duration, review_draft_sticker as stickers
from pipeline import review_draft_title_layout as titles
from pipeline import review_draft_subtitle_agent as agent, subtitle_recheck as recheck
from pipeline.core import job
from pipeline.core.utils import read_json, write_json
from pipeline.topic_rounds import current_round


@pytest.fixture
def batch(tmp_path, monkeypatch):
    monkeypatch.setattr(job, 'JOBS_DIR', tmp_path / 'jobs')
    monkeypatch.setattr(job, 'SOURCE_MANIFEST', tmp_path / 'sources.json')
    monkeypatch.setattr(w, 'feishu_configured', lambda: False)
    monkeypatch.setattr(w, '_validate_transcription_duration', lambda *a: None)
    monkeypatch.setattr(recheck, 'enabled', lambda *a: False)
    monkeypatch.setattr(c, 'source_identity', lambda *a: {'semanticSha256': 'original-source'})
    video = tmp_path / 'source.mp4'
    video.write_bytes(b'source')
    action = w.ingest(str(video), workflow_version='v2-test')
    bid = action['batchId']
    manifest = job.read_manifest(bid)
    orch = manifest['orchestration']
    orch['state'] = 'waiting_topic_review'
    job.update_manifest(bid, stage='awaiting_selection', orchestration=orch,
                        isolated_topics={'version': 1, 'enabled': True, 'humanTopicReview': True})
    return bid, job.job_dir(bid)


def save_state(bid, phase='ready', passed=None, outputs=None):
    manifest = job.read_manifest(bid)
    state = {'version': 1, 'batchId': bid, 'topicRound': current_round(manifest),
             'sourceIdentity': c.source_identity(bid), 'phase': phase,
             'recordIds': ['r1', 'r2'], 'passedRecordIds': ['r1'] if passed is None else passed}
    if outputs is not None:
        state['uploadedOutputs'] = outputs
    v2._save(manifest, state)
    return state


def output(rid='r1'):
    return {'recordId': rid, 'index': 1, 'fileToken': 'uploaded-token',
            'media': {'sha256': 'actual-test-video-sha'}}


def test_new_batches_default_to_v2_in_api_and_cli_and_explicit_v1_is_retained(batch, monkeypatch, capsys):
    bid, directory = batch
    assert w.status(bid)['workflowVersion'] == 'v2-test'
    monkeypatch.setattr(sys, 'argv', ['workflow', 'ingest', '--source',
        job.read_manifest(bid)['sourcePath'], '--json'])
    assert w.main() == 0
    cli = json.loads(capsys.readouterr().out)
    assert job.read_manifest(cli['batchId'])['orchestration']['workflowVersion'] == 'v2-test'
    default = w.ingest(job.read_manifest(bid)['sourcePath'])
    assert v2.enabled(job.read_manifest(default['batchId']))
    old = w.ingest(job.read_manifest(bid)['sourcePath'], workflow_version='v1')
    assert job.read_manifest(old['batchId'])['orchestration']['workflowVersion'] == 'v1'
    assert not v2.enabled(job.read_manifest(old['batchId']))
    with pytest.raises(w.WorkflowError, match='版本'):
        w.ingest(job.read_manifest(bid)['sourcePath'], workflow_version='unknown')
    assert not (directory / 'subtitle-approved-plan.json').exists()


def test_historical_batch_without_version_stays_v1_and_is_not_migrated(batch):
    bid, _ = batch
    old = job.create_job(job.read_manifest(bid)['sourcePath'])
    path = job.job_dir(old['batchId']) / 'manifest.json'
    before = path.read_bytes()
    assert not v2.enabled(old)
    assert w.status(old['batchId'])['workflowVersion'] == 'v1'
    assert path.read_bytes() == before


def test_v2_runs_existing_subtitle_recheck_before_drafts(batch, monkeypatch):
    bid, _ = batch
    monkeypatch.setattr(recheck, 'enabled', lambda *a: True)
    monkeypatch.setattr(recheck, 'artifact_is_current', lambda *a: False)
    action = w.next_action(bid)
    assert action['step'] == 'subtitle_recheck'
    assert 'pipeline.subtitle_recheck' in action['command']['argv']
    manifest = job.read_manifest(bid)
    manifest['orchestration']['state'] = 'preparing_review_drafts'
    job.update_manifest(bid, orchestration=manifest['orchestration'])
    with pytest.raises(d.ReviewDraftError, match='先完成原正式流程'):
        v2.prepare(bid)


def test_legacy_highlights_still_precede_v2_drafts(batch):
    bid, directory = batch
    job.update_manifest(bid, isolated_topics={})
    assert w.next_action(bid)['step'] == 'highlights'
    write_json(directory / 'highlight-selection-audit.json', {'items': []})
    assert w.next_action(bid)['step'] == 'formal_v2_prepare_drafts'


def test_v2_never_auto_selects_even_with_old_auto_selection_policy(batch):
    bid, _ = batch
    job.update_manifest(bid, isolated_topics={'version': 1, 'enabled': True, 'humanTopicReview': False})
    action = w.next_action(bid)
    assert action['step'] == 'formal_v2_prepare_drafts'
    assert job.read_manifest(bid)['orchestration']['selectedIndexes'] == []


def test_prepare_uses_real_cleanup_entry_points_and_only_passed_scope_for_visuals(batch, monkeypatch):
    bid, directory = batch
    calls = []
    monkeypatch.setattr(d, 'inventory', lambda *a: ([{'recordId': 'r1'}, {'recordId': 'r2'}], 'review'))
    task = {'taskFingerprint': 'task', 'recordIds': ['r1', 'r2']}
    monkeypatch.setattr(c, 'prepare', lambda *a, **k: calls.append(('prepare', k)) or task)
    monkeypatch.setattr(c, 'current_task', lambda *a: (task, []))
    monkeypatch.setattr(agent, 'run', lambda *a: calls.append(('independent-run', {})))
    monkeypatch.setattr(c, 'apply', lambda *a, **k: calls.append(('apply', k)))
    results = [{'recordId': 'r1', 'decision': 'pass'}, {'recordId': 'r2', 'decision': 'reject'}]
    monkeypatch.setattr(duration, 'run', lambda *a, **k: calls.append(('duration', k)) or {'items': results})
    before = (directory / 'manifest.json').read_bytes()
    state = v2.prepare(bid)
    assert [x[0] for x in calls] == ['prepare', 'independent-run', 'apply', 'duration']
    assert calls[2][1]['publish'] is calls[3][1]['publish'] is True
    assert state['passedRecordIds'] == ['r1']
    assert (directory / 'manifest.json').read_bytes() == before
    assert v2.prepare(bid) == state and len(calls) == 4

    monkeypatch.setattr(titles, 'ready', lambda *a: False)
    layout = w.next_action(bid)
    assert layout['step'] == 'formal_v2_draft_titles'
    assert layout['prepareCommand']['argv'][-2:] == ['--record-id', 'r1']
    assert 'r2' not in layout['prepareCommand']['argv']
    assert 'pipeline.review_draft_title_layout' in layout['dryRunCommand']['argv']
    monkeypatch.setattr(titles, 'ready', lambda *a: True)
    monkeypatch.setattr(stickers, 'plans_for', lambda *a, **k: ([], [], []))
    monkeypatch.setattr(stickers, 'load', lambda *a: (_ for _ in ()).throw(FileNotFoundError()))
    visual = w.next_action(bid)
    assert visual['action'] == 'agent_task'
    assert visual['step'] == 'formal_v2_draft_stickers'
    assert visual['prepareCommand']['argv'][-2:] == ['--record-id', 'r1']
    assert 'r2' not in visual['prepareCommand']['argv']
    assert 'review_draft_sticker' in visual['dryRunCommand']['argv'][2]
    monkeypatch.setattr(stickers, 'load', lambda *a: {})
    assert w.next_action(bid)['step'] == 'formal_v2_render_drafts'


def test_prepare_resumes_duration_without_repeating_paid_cleanup(batch, monkeypatch):
    bid, _ = batch
    save_state(bid, phase='duration')
    monkeypatch.setattr(c, 'prepare', lambda *a, **k: pytest.fail('must not reset paid task'))
    monkeypatch.setattr(agent, 'run', lambda *a: pytest.fail('must not repeat paid cleanup'))
    count = []
    def gate(*a, **k):
        count.append(k['record_ids'])
        if len(count) == 1:
            raise RuntimeError('partial remote publication')
        return {'items': [{'recordId': 'r1', 'decision': 'reject'}, {'recordId': 'r2', 'decision': 'pass'}]}
    monkeypatch.setattr(duration, 'run', gate)
    with pytest.raises(RuntimeError, match='partial'):
        v2.prepare(bid)
    assert v2.load_state(job.read_manifest(bid))['phase'] == 'duration'
    assert v2.prepare(bid)['passedRecordIds'] == ['r2']
    assert count == [['r1', 'r2'], ['r1', 'r2']]


def test_no_eligible_topics_stops_without_paid_work_or_render(batch, monkeypatch):
    bid, _ = batch
    monkeypatch.setattr(d, 'inventory', lambda *a: ([], 'review'))
    monkeypatch.setattr(agent, 'run', lambda *a: pytest.fail('no rows'))
    assert v2.prepare(bid)['passedRecordIds'] == []
    assert w.next_action(bid)['step'] == 'formal_v2_video_review'
    assert w.next_action(bid)['draftCount'] == 0
    with pytest.raises(d.ReviewDraftError, match='先完成'):
        v2.render(bid)


@pytest.mark.parametrize('phase', ['cleanup', 'duration', 'ready'])
def test_early_human_signal_cannot_skip_draft_upload(batch, monkeypatch, phase):
    bid, _ = batch
    save_state(bid, phase=phase)
    monkeypatch.setattr(w, '_local_freeze', lambda *a: pytest.fail('must not freeze'))
    result = w.signal(bid, 'selection_done', 'early-selection')
    assert result['ignored'] is True
    orch = job.read_manifest(bid)['orchestration']
    assert orch['selectedIndexes'] == [] and 'pendingSelectionSignal' not in orch
    assert 'selection_done' not in orch['acceptedSignals']
    assert w.signal(bid, 'subtitles_done', 'early-subtitles')['ignored'] is True


def test_upload_completion_stops_and_human_edits_do_not_regenerate_drafts(batch, monkeypatch):
    bid, directory = batch
    save_state(bid)
    calls = []
    def publish(*a, **k):
        calls.append(k)
        k['publication_guard']()
        return {'batchId': bid, 'humanSubtitlesApproved': False, 'complete': True, 'outputs': [output()]}
    monkeypatch.setattr(d, 'run', publish)
    result = v2.render(bid)
    assert result['phase'] == 'uploaded' and result['humanSubtitlesApproved'] is False
    assert calls[0]['record_ids'] == ['r1'] and calls[0]['publish'] is True
    monkeypatch.setattr(d, 'inventory', lambda *a: pytest.fail('human-edited body must not trigger draft processing'))
    monkeypatch.setattr(recheck, 'enabled', lambda *a: True)
    monkeypatch.setattr(recheck, 'artifact_is_current', lambda *a: pytest.fail('human edits go to formal readback'))
    write_json(directory / 'feishu-rows.json', {'rows': [{'recordId': 'r1', 'index': 1, 'status': '选中',
                                                      'content': '[00:00:00] 人工改后的字幕'}]})
    assert w.next_action(bid)['step'] == 'formal_v2_video_review'
    assert w.next_action(bid)['action'] == 'wait_human'
    assert len(calls) == 1 and job.read_manifest(bid)['stage'] == 'awaiting_selection'
    assert not (directory / 'subtitle-approved-plan.json').exists()
    assert w.signal(bid, 'selection_done', 'reviewed-video')['state'] == 'waiting_subtitle_edit'
    from pipeline import topic_review
    monkeypatch.setattr(topic_review, 'load_report', lambda *a: {'counts': {'pass': 1, 'reject': 1, 'needs_human': 0}})
    assert w.next_action(bid)['step'] == 'subtitle_edit'
    assert w.signal(bid, 'subtitles_done', 'approved-final-text')['state'] == 'validating_subtitles'


@pytest.mark.parametrize('outputs', [[], [output('r2')], [output(), output()], [{**output(), 'fileToken': ''}]])
def test_partial_or_wrong_upload_never_opens_formal_gate(batch, monkeypatch, outputs):
    bid, _ = batch
    save_state(bid)
    monkeypatch.setattr(d, 'run', lambda *a, **k: {'batchId': bid, 'humanSubtitlesApproved': False,
                                                'complete': True, 'outputs': outputs})
    with pytest.raises(d.ReviewDraftError, match='未完整完成'):
        v2.render(bid)
    assert v2.load_state(job.read_manifest(bid))['phase'] == 'ready'


def test_pause_during_render_blocks_publication_and_retains_resume_state(batch, monkeypatch):
    bid, _ = batch
    save_state(bid)
    def encode_then_pause(*a, **k):
        w.signal(bid, 'stop', 'pause-during-video')
        k['publication_guard']()
        pytest.fail('must stop before upload/attachment')
    monkeypatch.setattr(d, 'run', encode_then_pause)
    with pytest.raises(d.ReviewDraftError, match='暂停'):
        v2.render(bid)
    assert v2.load_state(job.read_manifest(bid))['phase'] == 'ready'
    assert w.next_action(bid)['step'] == 'paused'


def test_other_round_and_modified_state_cannot_reuse_uploaded_gate(batch):
    bid, _ = batch
    save_state(bid, 'uploaded', outputs=[output()])
    manifest = job.read_manifest(bid)
    v2.require_uploaded(manifest, ['r1'])
    with pytest.raises(d.ReviewDraftError, match='草稿上传'):
        v2.require_uploaded(manifest, ['r2'])
    path = v2.state_path(manifest)
    invalid = read_json(path)
    invalid['passedRecordIds'] = ['r2']
    write_json(path, invalid)
    with pytest.raises(d.ReviewDraftError, match='指纹'):
        v2.require_uploaded(manifest)
    manifest['orchestration']['topicRound'] = {'number': 2, 'key': 'new-round'}
    assert v2.load_state(manifest) is None


def test_running_wrapper_is_not_dispatched_twice(batch):
    bid, directory = batch
    (directory / v2.LOCK).write_text('test-owner')
    result = w.next_action(bid)
    assert result['waitingFor'] == 'running_process'
    assert result['step'] == 'formal_v2_running'


def test_inflight_v2_worker_prevents_reselection_before_remote_changes(batch):
    from pipeline import topic_rounds
    bid, directory = batch
    (directory / v2.LOCK).write_text('test-owner')
    with pytest.raises(topic_rounds.ReselectionConflict, match='草稿仍在执行'):
        topic_rounds.prepare_reselection(bid, 'new-round', '用户要求重选')
