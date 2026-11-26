import copy
import hashlib
import json

import pytest

from pipeline.render import apply_reviewed_title_size, RenderGateError


def test_reviewed_size_keeps_subtitles_and_sticker_and_binds_preview(tmp_path):
    baseline = tmp_path / 'baseline.json'
    baseline.write_text(json.dumps([{'index': 1, 'titleLines': ['甲木12月，', '计划别排太满'],
        'titleLayout': {'lines': [{'fontSize': 308}, {'fontSize': 197}]}}]), encoding='utf-8')
    preview = tmp_path / 'preview.png'
    from PIL import Image
    Image.new('RGB', (1080, 1920)).save(preview)
    review = {'version': 'title-size-preview-v1', 'scale': .8}
    for prefix, path in [('preview', preview), ('baselinePlan', baseline)]:
        review[prefix + 'Path'] = str(path)
        review[prefix + 'Sha256'] = hashlib.sha256(path.read_bytes()).hexdigest()
    plan = [{'index': 1, 'titleLines': ['甲木12月，', '计划别排太满'],
        'subtitles': {'fontSize': 85, 'marginV': 480, 'titleWidthRatio': .8},
        'teacherSticker': {'x': 12, 'y': 1120, 'width': 430, 'height': 252}}]
    before = copy.deepcopy(plan)
    result = apply_reviewed_title_size(plan, review)[0]
    assert plan == before
    assert result['subtitles']['titleLineFontSizes'] == [246, 158]
    assert result['subtitles']['fontSize'] == 85 and result['subtitles']['marginV'] == 480
    assert result['teacherSticker'] == before[0]['teacherSticker']
    preview.write_bytes(b'changed')
    with pytest.raises(RenderGateError, match='发生变化'):
        apply_reviewed_title_size(plan, review)
