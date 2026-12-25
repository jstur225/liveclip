import json
import subprocess

from pipeline import render


def test_historical_record_does_not_alias_positive_output(tmp_path):
    paths = {-2: tmp_path / "-2_old.mp4", 2: tmp_path / "02_other.mp4"}
    for path in paths.values():
        path.touch()
    assert render._rendered_files(tmp_path) == paths


def test_only_approved_record_labels_can_be_negative():
    item = dict(index=-2, title="历史", titleLines=["历史"], recordId="rec123",
                startUtteranceIndex=0, endUtteranceIndex=0, strictHumanBoundaries=True,
                approvedSubtitles=[dict(utteranceIndex=0, text="原文", sourceStartMs=0,
                                        sourceEndMs=1000)])
    script = """
    import assert from "node:assert/strict";
    import {validateSemanticPlan as check} from "./scripts/runtime/packages/newcut-core/src/contracts.mjs";
    const row = JSON.parse(process.argv[1]);
    check([row, {...row, index: 2}]);
    assert.throws(() => check([row, row]));
    for (const overrides of [{recordId: ""}, {strictHumanBoundaries: false},
        {reviewDraft: {}}, {approvedSubtitles: []}, {index: -1.5},
        {startUtteranceIndex: -1}, {teacherSticker: null, teacherStickerLayoutFingerprint: "layout"}]) {
      assert.throws(() => check([{...row, ...overrides}]));
    }
    """
    subprocess.run([str(render.NODE_EXE), "--input-type=module", "--eval", script,
                    json.dumps(item)], cwd=render.ROOT, check=True)
