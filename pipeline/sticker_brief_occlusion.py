"""Explicit user exceptions for identified sampled occlusions.

The remaining samples still need normal clearance. An exception never means
that the unknown/blocked sample passed, and never changes placement or size.
The default is two samples; three require a separate exact-sample user reply.
"""
from pathlib import Path
from .core.utils import read_json, write_json
from .isolated_agent import fingerprint

APPROVALS = 'teacher-sticker-brief-occlusion-authorizations.json'
CLEARANCE = 'clear-except-user-approved-brief-occlusion'


def record(directory, *, batch_id, item, task_fingerprint, frame_indices, reply):
    if reply.get('decision') != 'allow-brief-occlusion' or not str(reply.get('userReply', '')).strip():
        raise ValueError('须先收到用户明确允许短暂遮挡的实际回复')
    frames = item['frameEvidence']
    explicit_three = (isinstance(frame_indices, list) and len(frame_indices) == 3
        and reply.get('approvedSampleFrameIndices') == sorted(frame_indices)
        and isinstance(reply.get('authorizationContext'), str) and reply['authorizationContext'].strip())
    maximum = 3 if explicit_three else 2
    if (not isinstance(frame_indices, list) or not 1 <= len(frame_indices) <= maximum
            or len(set(frame_indices)) != len(frame_indices)
            or any(type(i) is not int or i < 1 or i > len(frames) for i in frame_indices)
            or len(frames) - len(frame_indices) < 10 - maximum):
        raise ValueError('默认仅接受一至两帧；三帧须有绑定准确帧编号和问题上下文的单独用户授权，其余帧仍须正常审核')
    scope = {'batchId': batch_id, 'index': item['index'], 'recordId': item['recordId'],
        'taskFingerprint': task_fingerprint, 'evidenceFingerprint': item['evidenceFingerprint'],
        'totalSampleFrames': len(frames), 'exceptedFrames': [
            {'frameIndex': i, 'sourceTimeMs': frames[i-1]['timeMs'],
             'outputTimeMs': frames[i-1]['outputTimeMs'], 'sourceFrameSha256': frames[i-1]['sha256']}
            for i in sorted(frame_indices)]}
    if explicit_three:
        scope['explicitThreeSampleApproval'] = {'frameIndices': sorted(frame_indices),
            'authorizationContext': reply['authorizationContext'], 'userReply': reply['userReply']}
    receipt = {'requestId': fingerprint(scope), 'scope': scope, 'approvedBy': 'user',
        'decision': 'allow-brief-occlusion', 'userReply': reply['userReply']}
    path = Path(directory) / APPROVALS
    previous = read_json(path).get('items', []) if path.exists() else []
    write_json(path, {'items': [x for x in previous if x['requestId'] != receipt['requestId']] + [receipt]})
    return validate(receipt, directory=directory, batch_id=batch_id, index=item['index'],
        record_id=item['recordId'], task_fingerprint=task_fingerprint,
        evidence_fingerprint=item['evidenceFingerprint'], task_item=item)


def validate(receipt, *, directory, batch_id, index, record_id, task_fingerprint,
             evidence_fingerprint, task_item):
    if not isinstance(receipt, dict):
        raise ValueError('短暂遮挡例外缺少用户授权凭证')
    scope = receipt.get('scope') or {}
    excepted = scope.get('exceptedFrames')
    frames = (task_item or {}).get('frameEvidence', [])
    override = scope.get('explicitThreeSampleApproval')
    maximum = 2
    if override is not None:
        if (not isinstance(override, dict)
                or set(override) != {'frameIndices', 'authorizationContext', 'userReply'}
                or not isinstance(excepted, list) or len(excepted) != 3
                or override.get('frameIndices') != sorted(x.get('frameIndex', -1) for x in excepted)
                or not isinstance(override.get('authorizationContext'), str)
                or not override['authorizationContext'].strip()
                or override.get('userReply') != receipt.get('userReply')):
            raise ValueError('三帧例外缺少准确帧编号、用户问题上下文或实际回复')
        maximum = 3
    if (receipt.get('approvedBy') != 'user' or receipt.get('decision') != 'allow-brief-occlusion'
            or not str(receipt.get('userReply') or '').strip()
            or receipt.get('requestId') != fingerprint(scope)
            or any(scope.get(k) != v for k, v in {'batchId': batch_id, 'index': index,
                'recordId': record_id, 'taskFingerprint': task_fingerprint,
                'evidenceFingerprint': evidence_fingerprint, 'totalSampleFrames': len(frames)}.items())
            or not isinstance(excepted, list) or not 1 <= len(excepted) <= maximum
            or len(frames) - len(excepted) < 10 - maximum):
        raise ValueError('短暂遮挡用户授权范围或指纹不符')
    indices = [x.get('frameIndex') for x in excepted]
    if (len(set(indices)) != len(indices)
            or any(type(i) is not int or not 1 <= i <= len(frames) for i in indices)):
        raise ValueError('短暂遮挡授权帧编号无效')
    for value in excepted:
        frame = frames[value['frameIndex'] - 1]
        if value != {'frameIndex': value['frameIndex'], 'sourceTimeMs': frame['timeMs'],
                'outputTimeMs': frame['outputTimeMs'], 'sourceFrameSha256': frame['sha256']}:
            raise ValueError('短暂遮挡授权与本条真实抽帧不一致')
    path = Path(directory) / APPROVALS
    if not path.is_file() or receipt not in read_json(path).get('items', []):
        raise ValueError('短暂遮挡凭证未登记或已变更')
    return receipt
