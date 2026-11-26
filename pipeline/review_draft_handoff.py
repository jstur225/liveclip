"""Explicit draft acceptance transfers subtitles/evidence, never human final approval."""
from __future__ import annotations

import copy
from pathlib import Path

from . import review_draft as d, review_draft_subtitles as c, review_draft_recheck as q
from .core.job import job_dir, read_manifest
from .core.utils import read_json, write_json
from .isolated_agent import fingerprint
from .topics_local import NO_HIGHLIGHT_MARKER


def _path(batch_id, rid):
    return job_dir(batch_id) / q.FOLDER / 'handoff' / f'{rid}.json'


def handoff(batch_id, record_ids, *, draft_approved=False, publish=False):
    if not draft_approved or not record_ids:
        raise d.ReviewDraftError('须先收到本记录草稿通过的人工指令，再显式指定--draft-approved及record-id；不代表字幕终稿已批准')
    directory = job_dir(batch_id)
    entries = q._read_entries(batch_id)
    cleanup = {x['recordId']: x for x in read_json(directory / c.PLAN)['items']}
    source = read_json(directory / 'semantic-source.json')['result']['utterances']
    results = []
    base, table, _ = d.f._target(batch_id)
    for rid in record_ids:
        saved = q._checked(entries[rid], cleanup[rid], source)
        publication = directory / q.FOLDER / f"{saved['fingerprint']}-publish.json"
        if not publication.exists() or not read_json(publication).get('confirmed'):
            raise d.ReviewDraftError('草稿二识尚未回填确认，不能交接')
        plan = d.compile_plan(saved['beforeRow'], source, read_manifest(batch_id),
                              kept_utterance_indexes=cleanup[rid]['keptUtteranceIndexes'],
                              cleanup_fingerprint=cleanup[rid]['entryFingerprint'])
        expected = {d.f.COL_CONTENT: saved['draftContent'],
                    d.f.COL_HIGHLIGHT: saved['beforeRow']['highlightContent'] if plan['hook'] else NO_HIGHLIGHT_MARKER}
        path = f'/bitable/v1/apps/{base}/tables/{table}/records/{rid}'
        current = d.f._api('GET', path)['record']
        row = d.view(current)
        target = _path(batch_id, rid)
        state = read_json(target) if target.exists() else None
        normalized = copy.deepcopy(row)
        if state and state.get('attempted') and all(d.f._text_field(current['fields'].get(k)) == v for k,v in expected.items()):
            normalized['content'] = saved['beforeRow']['content']
            normalized['highlightContent'] = saved['beforeRow']['highlightContent']
        if row['status'] not in {'待选', '选中', '剪辑通过'}:
            raise d.ReviewDraftError('已弃选草稿不能交接')
        normalized['status'] = saved['beforeRow']['status']
        if normalized != saved['beforeRow']:
            raise d.ReviewDraftError('当前稿、账号、高光或草稿字幕已被修改，保留现值')
        state = state or {'recordId': rid, 'batchId': batch_id, 'draftApproved': True,
                          'humanSubtitlesApproved': False, 'saved': saved, 'cleanup': cleanup[rid],
                          'expectedFields': expected, 'attempted': False, 'confirmed': False}
        if state['saved']['fingerprint'] != saved['fingerprint'] or state['expectedFields'] != expected:
            raise d.ReviewDraftError('草稿版本已变，不沿用旧交接授权')
        if publish:
            if not all(d.f._text_field(current['fields'].get(k)) == v for k,v in expected.items()):
                if state['attempted']:
                    raise d.ReviewDraftError('交接写入结果未知，不盲重写')
                state['attempted'] = True
                write_json(target, state)
                d.f._api('PUT', path, {'fields': expected})
            after = d.f._api('GET', path)['record']['fields']
            schema = list(d.f._selection_fields(base, table))
            system = {x['field_name'] for x in schema if x['type'] in {1002,1004}}
            if (any(d.f._text_field(after.get(k)) != v for k,v in expected.items())
                    or any(current['fields'].get(k) != after.get(k) for k in set(current['fields']) | set(after)
                           if k not in set(expected) | system)):
                raise d.ReviewDraftError('草稿交接回读不一致或其他字段变化')
            state['confirmed'] = True
            state['stateFingerprint'] = fingerprint({k:v for k,v in state.items() if k != 'stateFingerprint'})
            write_json(target, state)
        results.append({'recordId': rid, 'published': publish, 'humanSubtitlesApproved': False,
                        'next': '人工修正字幕；正式字幕复核直接消费已保存二识差异，不重跑本条识别'})
    return {'records': len(results), 'published': publish, 'items': results}


def formal_item(directory, row, source, recognizer, lexicon_fp):
    """Return only an exact, explicitly accepted draft's genuine discovery evidence."""
    rid = row.get('recordId')
    path = directory / q.FOLDER / 'handoff' / f'{rid}.json'
    if not rid or not path.exists():
        return None
    state = read_json(path)
    if (not state.get('confirmed') or not state.get('draftApproved')
            or job_dir(state.get('batchId', '')).resolve() != directory.resolve()
            or state.get('humanSubtitlesApproved') is not False
            or state.get('stateFingerprint') != fingerprint({k:v for k,v in state.items() if k != 'stateFingerprint'})
            or state['recordId'] != rid or state['saved']['index'] != int(row['index'])
            or row.get('content') != state['expectedFields'][d.f.COL_CONTENT]
            or row.get('highlightContent', '') != state['expectedFields'][d.f.COL_HIGHLIGHT]
            or row.get('uRange') != state['saved']['beforeRow']['uRange']):
        return None
    try:
        saved = q._checked(state['saved'], state['cleanup'], source, recognizer=recognizer, lexicon_fp=lexicon_fp)
    except (OSError, ValueError, KeyError, AssertionError, RuntimeError):
        return None
    return {'index': int(row['index']), 'status': 'complete', 'issues': copy.deepcopy(saved['issues']),
            'windows': [{'asrCache': x['asrCache'], **x['material']['audioWindow'],
                         'reviewedIndexes': [p['index'] for p in x['material']['original']]} for x in saved['windows']],
            'draftDiscoveryFingerprint': saved['fingerprint'], 'draftHandoffFingerprint': state['stateFingerprint']}
