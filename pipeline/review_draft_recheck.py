"""Re-recognize retained draft subtitles, with a reusable human-review handoff."""
from __future__ import annotations

import argparse
import copy
import os
from pathlib import Path

from . import review_draft as d, review_draft_subtitles as c, subtitle_recheck as r
from .core.job import job_dir, read_manifest
from .core.utils import read_json, write_json, ms_to_clock
from .correction_lexicon import CorrectionLexiconClient
from .isolated_agent import fingerprint, run_task
from .subtitle_asr import ParaformerRecognizer, normalize_recognition

POLICY = "draft-retained-subtitle-recheck-v1"
REPORT = "review-draft-recheck-report.json"
FOLDER = "review-draft-recheck"


def rules_fingerprint():
    from .subtitle_resolution import RULES_FP
    return fingerprint([POLICY, r.INSTRUCTIONS, RULES_FP])


def same_view(a, b):
    allowed = {'待选', '选中', '剪辑通过'}
    return (a.get('status') in allowed and b.get('status') in allowed
            and {k:v for k,v in a.items() if k != 'status'} == {k:v for k,v in b.items() if k != 'status'})


def _read_entries(batch_id):
    path = job_dir(batch_id) / REPORT
    return {x['recordId']: x for x in read_json(path)['items']} if path.exists() else {}


def _save(batch_id, entries):
    write_json(job_dir(batch_id) / REPORT, {'batchId': batch_id, 'policyVersion': POLICY, 'items': list(entries.values())})


def _checked(saved, cleanup, source, *, recognizer=None, lexicon_fp=None):
    from .review_draft_subtitle_agent import validate_entry
    batch = saved['batchId']
    validate_entry(job_dir(batch), cleanup)
    compiled = c.compile_decisions(cleanup, {k: cleanup[k] for k in ['index', 'recordId', 'evidenceFingerprint', 'decisions']})
    if (cleanup.get('entryFingerprint') != fingerprint({k:v for k,v in cleanup.items() if k != 'entryFingerprint'})
            or any(cleanup[k] != v for k,v in compiled.items())
            or not c.matches_input(cleanup, saved['beforeRow'])):
        raise d.ReviewDraftError('草稿二识没有绑定真实清理原稿')
    if (saved.get('fingerprint') != fingerprint({k: v for k, v in saved.items() if k != 'fingerprint'})
            or saved.get('policyVersion') != POLICY or saved.get('rulesFingerprint') != rules_fingerprint()
            or saved.get('entryFingerprint') != cleanup['entryFingerprint']
            or saved.get('sourceIdentity') != c.source_identity(batch)
            or cleanup.get('sourceIdentity') != saved.get('sourceIdentity')
            or saved.get('draftContent') != cleanup['draftContent']
            or saved.get('runtimeSettings') != r._runtime_settings()
            or (recognizer is not None and saved['recognizer'] != recognizer.configuration)
            or (lexicon_fp is not None and saved['lexiconFingerprint'] != lexicon_fp)):
        raise d.ReviewDraftError('草稿二识证据已过期，须按当前草稿字幕重新比对')
    plan = d.compile_plan(saved['beforeRow'], source, read_manifest(batch),
                          kept_utterance_indexes=cleanup['keptUtteranceIndexes'],
                          cleanup_fingerprint=cleanup['entryFingerprint'])
    if saved['timeline'] != d.draft_timeline(plan, source):
        raise d.ReviewDraftError('草稿二识播放时间映射不匹配')
    from .subtitle_asr import file_signature
    if any(file_signature(Path(x['path'])) != x for x in saved['recognizer'].get('files', [])):
        raise d.ReviewDraftError('草稿二识模型已变化')
    expected = set(cleanup['keptUtteranceIndexes'])
    reviewed, issues = set(), []
    for window in saved['windows']:
        material = window['material']
        original = material['original']
        core = material['audioWindow']
        targets = [x for x in cleanup['sentences'] if x['utteranceIndex'] in expected
                   and x['startMs'] < core['coreEndMs'] and x['endMs'] > core['coreStartMs']]
        if original != [{'index': x['utteranceIndex'], 'text': x['text'], 'startMs': x['startMs'], 'endMs': x['endMs']} for x in targets]:
            raise d.ReviewDraftError('草稿二识没有逐字绑定保留句段')
        reviewed.update(x['index'] for x in original)
        cache = read_json(Path(window['asrCache']))
        cache_input = {k: cache[k] for k in ['source', 'window', 'recognizer']}
        if (fingerprint(cache_input) != cache['inputFingerprint'] or cache['source'] != saved['audioSourceIdentity']
                or cache['window'] != core or cache['recognizer'] != saved['recognizer']):
            raise d.ReviewDraftError('草稿二识音频缓存不匹配')
        recognition = normalize_recognition(cache['recognition'], core['startMs'], core['endMs'])
        if material['secondary'] != recognition['segments']:
            raise d.ReviewDraftError('草稿二识转写证据被修改')
        omissions = [{'index': x['utteranceIndex'], 'text': x['text']} for x in cleanup['sentences']
                     if x['utteranceIndex'] not in expected and x['startMs'] < core['endMs'] and x['endMs'] > core['startMs']]
        if material['intentionalOmissions'] != omissions:
            raise d.ReviewDraftError('草稿已删除句段参照被改变')
        if recognition['silenceConfirmed']:
            found = _silence_issues(original, core, recognition)
        else:
            receipt = read_json(Path(window['receiptPath']))
            stage = read_json(Path(window['receiptPath']).parent / 'diagnostics' / f"{receipt['sessionId']}-stage.json")
            if (receipt.get('inputFingerprint') != fingerprint({'instructions': r.INSTRUCTIONS, 'material': material})
                    or receipt.get('executionPolicy') != 'fresh-hermes-no-tools-v1'
                    or receipt.get('sessionId') != window['sessionId']
                    or type(receipt.get('pid')) is not int or receipt['pid'] == window['orchestratorPid']
                    or stage.get('pid') != receipt['pid'] or stage.get('sessionId') != receipt['sessionId']
                    or stage.get('stage') != 'parse_model_result'):
                raise d.ReviewDraftError('草稿字幕比对缺少真实独立子进程证据')
            found = r.validate_comparison(receipt['result'], original, recognition['segments'])
        issues.extend(found)
    unique = {(x['utteranceIndex'], x['originalQuote'], x['secondaryQuote'], x['suggestion']): x for x in issues}
    expected_issues = sorted(unique.values(), key=lambda x: (x['startMs'], x['originalQuote'], x['secondaryQuote']))
    if reviewed != expected or not saved['windows'] or saved['issues'] != expected_issues:
        raise d.ReviewDraftError('草稿二识漏审、包含已删句或未逐字对应独立结果')
    return saved


def _silence_issues(original, window, recognition):
    return [{'utteranceIndex': x['index'], 'startMs': x['startMs'], 'endMs': x['endMs'],
             'originalQuote': x['text'], 'secondaryQuote': 'FSMN-VAD未检出人声', 'suggestion': '',
             'reason': '保留字幕范围未检出人声，请核听定位；不自动删除。', 'audioEvidence': {**window, **recognition}}
            for x in original]


def doubt_text(saved):
    lines = ['草稿字幕二次识别已完成｜' + (f"待校对{len(saved['issues'])}项" if saved['issues'] else '无待核听项'),
             '基于去口水后的保留句；已删句不补回。以下为字词核对建议，待人工认可草稿后修正。']
    for x in saved['issues']:
        point = next(span for span in saved['timeline'] if span['kind'] == 'body'
                     and span['sourceStartMs'] <= x['startMs'] < span['sourceEndMs'])
        output_ms = point['outputStartMs'] + x['startMs'] - point['sourceStartMs']
        lines.append(f"[草稿{ms_to_clock(output_ms, with_ms=False)}｜原片{ms_to_clock(x['startMs'], with_ms=False)}] "
                     f"原稿“{x['originalQuote']}”｜二识“{x['secondaryQuote']}”｜建议“{x['suggestion']}”｜{x['reason']}")
    return '\n'.join(lines)


def run(batch_id, review_dir=None, record_ids=None, *, publish=False, recognizer=None, execute=run_task, lexicon_client=None):
    directory = job_dir(batch_id)
    with r._lock(directory):
        rows, _ = d.inventory(batch_id, review_dir, record_ids)
        if not rows:
            raise d.ReviewDraftError('没有匹配的草稿二识记录')
        before_doubts = {}
        base, table, _ = d.f._target(batch_id)
        if publish:
            if not any(x['field_name'] == r.COL_DOUBTS and x['type'] == 1 for x in d.f._selection_fields(base, table)):
                raise d.ReviewDraftError('目标表须有文本字段ai字幕疑点')
        for row in rows:
            native = d.f._api('GET', f"/bitable/v1/apps/{base}/tables/{table}/records/{row['recordId']}")['record']
            before_doubts[row['recordId']] = d.f._text_field(native['fields'].get(r.COL_DOUBTS))
        source = read_json(directory / 'semantic-source.json')['result']['utterances']
        cleaned = c.load(batch_id, rows, source)
        plans = [d.compile_plan(row, source, read_manifest(batch_id),
                               kept_utterance_indexes=cleaned[row['recordId']]['keptUtteranceIndexes'],
                               cleanup_fingerprint=cleaned[row['recordId']]['entryFingerprint']) for row in rows]
        from .review_draft_duration import require_passed
        require_passed(batch_id, plans, source)
        recognizer = recognizer or ParaformerRecognizer()
        lexicon = (lexicon_client or CorrectionLexiconClient.from_config()).fetch()
        source_path = Path(read_manifest(batch_id)['sourcePath'])
        source_id = r._fingerprint_path(source_path)
        duration = int(source[-1]['end_time'])
        entries = _read_entries(batch_id)
        results = []
        for row, plan in zip(rows, plans):
            rid, cleanup = row['recordId'], cleaned[row['recordId']]
            binding = {'policyVersion': POLICY, 'batchId': batch_id, 'recordId': rid, 'index': row['index'],
                       'entryFingerprint': cleanup['entryFingerprint'], 'beforeRow': row,
                       'draftContent': row['draftContent'], 'sourceIdentity': c.source_identity(batch_id),
                       'audioSourceIdentity': source_id, 'recognizer': recognizer.configuration,
                       'lexiconFingerprint': lexicon.fingerprint, 'runtimeSettings': r._runtime_settings(),
                       'rulesFingerprint': rules_fingerprint(), 'timeline': d.draft_timeline(plan, source)}
            old = entries.get(rid)
            if old and same_view(old['beforeRow'], row):
                binding['beforeRow'] = old['beforeRow']
            if old and all(old.get(k) == v for k, v in binding.items()):
                saved = _checked(old, cleanup, source, recognizer=recognizer, lexicon_fp=lexicon.fingerprint)
            else:
                work = directory / FOLDER / fingerprint(binding)[:24]
                work.mkdir(parents=True, exist_ok=True)
                scope_path = work / 'input.json'
                if scope_path.exists() and read_json(scope_path) != binding:
                    raise d.ReviewDraftError('草稿二识任务短指纹冲突，保留原任务并停止')
                write_json(scope_path, binding)
                saved = {**binding, 'beforeDoubts': before_doubts.get(rid, ''), 'windows': [], 'issues': []}
                retained = set(cleanup['keptUtteranceIndexes'])
                for window in r.audio_windows(source, duration):
                    targets = [x for x in cleanup['sentences'] if x['utteranceIndex'] in retained
                               and x['startMs'] < window['coreEndMs'] and x['endMs'] > window['coreStartMs']]
                    if not targets:
                        continue
                    recognition, cache = r.recognize_window(directory, source_path, source_id, window, recognizer)
                    original = [{'index': x['utteranceIndex'], 'text': x['text'], 'startMs': x['startMs'], 'endMs': x['endMs']} for x in targets]
                    omitted = [{'index': x['utteranceIndex'], 'text': x['text']} for x in cleanup['sentences']
                               if x['utteranceIndex'] not in retained and x['startMs'] < window['endMs'] and x['endMs'] > window['startMs']]
                    relevant = ''.join(x['text'] for x in original + recognition['segments'])
                    material = {'original': original, 'secondary': recognition['segments'], 'audioWindow': window,
                                'intentionalOmissions': omitted, 'confirmedTerms': {a: b for a, b in lexicon.known.items() if a in relevant or b in relevant},
                                'draftBinding': {'recordId': rid, 'entryFingerprint': cleanup['entryFingerprint']}}
                    proof = {'material': material, 'asrCache': str(cache.resolve())}
                    if recognition['silenceConfirmed']:
                        issues = _silence_issues(original, window, recognition)
                    else:
                        task = 'dcmp-' + fingerprint(material)[:24]
                        receipt = execute(work, task, r.INSTRUCTIONS, material)
                        try:
                            issues = r.validate_comparison(receipt['result'], original, recognition['segments'])
                        except r.SubtitleRecheckError as error:
                            material = {**material, 'previousResult': receipt['result'], 'validationError': str(error)}
                            task += '-s2'
                            receipt = execute(work, task, r.INSTRUCTIONS, material)
                            issues = r.validate_comparison(receipt['result'], original, recognition['segments'])
                            proof['material'] = material
                        proof.update(receiptPath=str((work / 'isolated-tasks' / f'{task}.json').resolve()),
                                     sessionId=receipt['sessionId'], orchestratorPid=os.getpid())
                    saved['windows'].append(proof)
                    saved['issues'].extend(issues)
                    print(f"[草稿字幕二识] D{row['index']} 原片{window['coreStartMs']}-{window['coreEndMs']}ms", flush=True)
                unique = {(x['utteranceIndex'], x['originalQuote'], x['secondaryQuote'], x['suggestion']): x for x in saved['issues']}
                saved['issues'] = sorted(unique.values(), key=lambda x: (x['startMs'], x['originalQuote'], x['secondaryQuote']))
                saved['fingerprint'] = fingerprint(saved)
                _checked(saved, cleanup, source, recognizer=recognizer, lexicon_fp=lexicon.fingerprint)
                entries[rid] = saved
                _save(batch_id, entries)
            if publish:
                _publish(batch_id, row, saved)
            results.append(saved)
        return {'records': len(results), 'issues': sum(len(x['issues']) for x in results), 'published': publish, 'items': results}


def _publish(batch_id, row, saved):
    base, table, _ = d.f._target(batch_id)
    schema = list(d.f._selection_fields(base, table))
    if not any(x['field_name'] == r.COL_DOUBTS and x['type'] == 1 for x in schema):
        raise d.ReviewDraftError('目标表须有文本字段ai字幕疑点')
    path = f"/bitable/v1/apps/{base}/tables/{table}/records/{row['recordId']}"
    before = d.f._api('GET', path)['record']
    if not same_view(d.view(before), row):
        raise d.ReviewDraftError('草稿在二识期间被修改，保留现值')
    state_path = job_dir(batch_id) / FOLDER / f"{saved['fingerprint']}-publish.json"
    state = read_json(state_path) if state_path.exists() else {'before': saved['beforeDoubts']}
    text = doubt_text(saved)
    current = d.f._text_field(before['fields'].get(r.COL_DOUBTS))
    if current != text:
        if state.get('attempted') or current != state['before']:
            raise d.ReviewDraftError('草稿二识回填结果未知或疑点已被修改，禁止覆盖/盲重写')
        state['attempted'] = True
        write_json(state_path, state)
        d.f._api('PUT', path, {'fields': {r.COL_DOUBTS: text}})
    after = d.f._api('GET', path)['record']
    system = {x['field_name'] for x in schema if x['type'] in {1002, 1004}}
    if (d.f._text_field(after['fields'].get(r.COL_DOUBTS)) != text
            or any(before['fields'].get(k) != after['fields'].get(k) for k in set(before['fields']) | set(after['fields'])
                   if k not in {r.COL_DOUBTS} | system)):
        raise d.ReviewDraftError('草稿二识回填不一致或其他字段变化')
    write_json(state_path, {**state, 'confirmed': True, 'reportFingerprint': saved['fingerprint']})


def require_ready(batch_id, rows, cleaned, source):
    entries = _read_entries(batch_id)
    lexicon = None
    for row in rows:
        saved = entries.get(row['recordId'])
        if not saved or not same_view(saved['beforeRow'], row):
            raise d.ReviewDraftError('草稿须先按当前草稿字幕二次识别：pipeline.review_draft_recheck run --job <id> --publish')
        lexicon = lexicon or CorrectionLexiconClient.from_config().fetch()
        _checked(saved, cleaned[row['recordId']], source, lexicon_fp=lexicon.fingerprint)
        state = job_dir(batch_id) / FOLDER / f"{saved['fingerprint']}-publish.json"
        if not state.exists() or not read_json(state).get('confirmed'):
            raise d.ReviewDraftError('草稿二识疑点尚未回填确认')


def main():
    parser = argparse.ArgumentParser(description='去口水后草稿字幕二识与人工认可后的字幕交接')
    parser.add_argument('action', choices=['run', 'handoff'])
    parser.add_argument('--job', required=True)
    parser.add_argument('--review-dir', type=Path)
    parser.add_argument('--record-id', action='append')
    parser.add_argument('--publish', action='store_true')
    parser.add_argument('--draft-approved', action='store_true')
    args = parser.parse_args()
    if args.action == 'run':
        result = run(args.job, args.review_dir, args.record_id, publish=args.publish)
    else:
        from .review_draft_handoff import handoff
        result = handoff(args.job, args.record_id, draft_approved=args.draft_approved, publish=args.publish)
    print({k: v for k, v in result.items() if k != 'items'})


if __name__ == '__main__':
    main()
