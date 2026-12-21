"""Publication choices survive a prompt upgrade without rewriting old receipts."""
import copy

import pytest

from pipeline import course_editor as editor, topic_review, fast_topics, post_review_dedup as dedup
from pipeline.core.utils import read_json, write_json
from pipeline.isolated_agent import FAST_MODEL, IsolatedAgentError, fingerprint


@pytest.fixture
def course(tmp_path, monkeypatch):
    manifest = dict(batchId='one', stage='topic_candidates', sourcePath='source.mp4', ipProfile={'id': 'teacher'},
                    isolatedTopics={'courseEditor': ['one']})
    rows = [{'text': f'正文第{i}句'} for i in range(31)]
    candidates = [dict(topicIndex=i, startUtteranceIndex=a, endUtteranceIndex=b,
                       coreViewpoint=label, account=['account'])
                  for i, (a, b, label) in enumerate([(0, 20, '完整论述'), (0, 4, '局部结论'),
                                                     (25, 30, '独立但空泛')], 1)]
    audit = {'generationSessionIds': ['producer'], 'editorRevision': 2}
    inputs = lambda batch: (manifest, tmp_path, rows, candidates, audit)
    monkeypatch.setattr(topic_review, '_inputs', inputs)
    monkeypatch.setattr(editor, 'read_manifest', lambda batch: manifest)
    monkeypatch.setattr(editor, 'job_dir', lambda batch: tmp_path)
    return manifest, candidates, audit, tmp_path


def test_editor_honors_quality_rejection_without_a_duplicate(course):
    manifest, candidates, audit, directory = course
    calls = []
    def execute(folder, key, prompt, material, **kwargs):
        calls.append(material)
        result = {'items': [[1, True, 10, '案例和条件解释了为什么这样做', None],
                            [2, False, 2, '同题局部省略后续关键条件', 1],
                            [3, False, 26, '虽然独立却只重复泛泛断言', None]]}
        kwargs['validate_result'](result)
        receipt = dict(sessionId='chief', model=FAST_MODEL, executionPolicy='fresh-hermes-no-tools-v1',
                       inputFingerprint=fingerprint({'instructions': prompt, 'material': material}), result=result)
        write_json(folder / 'isolated-tasks' / (key + '.json'), receipt)
        return receipt
    report = editor.run('one', execute=execute)
    assert report['passed'] == 1
    _, verdicts = editor.selected(manifest, audit, candidates)
    assert verdicts[1]['keep'] and not verdicts[2]['keep'] and not verdicts[3]['keep']
    assert verdicts[2]['alternative'] == 'source.mp4 D1'
    assert verdicts[3]['alternative'] is None
    assert editor.run('one', execute=lambda *_a, **_k: pytest.fail('must reuse verified decision')) == report
    assert len(calls) == 1
    assert read_json(directory / 'course-editor.json') == report


def test_legacy_course_receipt_still_valid_and_not_rejudged(course):
    manifest, candidates, audit, directory = course
    manifest['sourcePath'] = 'source.mp4'
    material, inputs, refs, _ = editor.collect(('one',))
    request = fingerprint({'instructions': editor.LEGACY_PROMPT, 'material': material})
    key = 'course-editor-' + fingerprint([request, inputs, refs])[:32]
    items = [[1, True, 10, '原始独立主编决定', None], [2, False, 2, '原始局部替代决定', 1],
             [3, True, 26, '旧规则当时选择保留', None]]
    report = dict(inputs=inputs, refs=refs, items=items, prompt=fingerprint(editor.LEGACY_PROMPT),
                  task=key, request=request, session='old-chief', started=1, finished=2, passed=2, total=3)
    write_json(directory / 'course-editor.json', report)
    write_json(directory / 'isolated-tasks' / (key + '.json'),
               dict(sessionId='old-chief', model=FAST_MODEL, executionPolicy='fresh-hermes-no-tools-v1',
                    inputFingerprint=request, result={'items': items}))
    before = (directory / 'course-editor.json').read_bytes()
    assert editor.run('one', execute=lambda *_a, **_k: pytest.fail('legacy decision must not be rerun')) == report
    assert (directory / 'course-editor.json').read_bytes() == before
    expected = fingerprint([fast_topics.LEGACY_EDITOR, fast_topics.CORRECT, 'v3-fast', editor.LEGACY_PROMPT])
    assert topic_review._rules_fingerprint({'editorVersion': 'v3-fast', 'courseEditor': ['one']}, audit=audit) == expected
    report['prompt'] = fingerprint(editor.PROMPT)
    write_json(directory / 'course-editor.json', report)
    with pytest.raises(IsolatedAgentError, match='提示词'):
        editor.selected(manifest, audit, candidates)
    report['prompt'] = 'unknown-prompt'
    write_json(directory / 'course-editor.json', report)
    with pytest.raises(IsolatedAgentError):
        editor.selected(manifest, audit, candidates)


@pytest.mark.parametrize('version, rules', [(1, dedup.LEGACY_RULES_FP), (2, dedup.RULES_FP)])
def test_overlap_audit_requires_matching_version_and_fingerprint(version, rules):
    report = {'items': [], 'postReviewDedupVersion': version, 'postReviewDedupFingerprint': rules}
    dedup.validate_audit(report, [])
    bad = copy.deepcopy(report)
    bad['postReviewDedupVersion'] = 2 if version == 1 else 1
    with pytest.raises(IsolatedAgentError):
        dedup.validate_audit(bad, [])
