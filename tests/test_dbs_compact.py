import json
import subprocess

import numpy as np
import pytest

from pipeline import auto_splice as splice
from pipeline.config import NODE_EXE, ROOT


def node(code):
    imports = """
    import {compactTimeline, compactFilters, planCompact} from './scripts/runtime/cli/dbs-compact.mjs';
    import {validateEditTimeline} from './scripts/runtime/packages/newcut-core/src/editing/timeline.mjs';
    import assert from 'node:assert/strict';
    """
    return json.loads(subprocess.check_output(
        [str(NODE_EXE), "--input-type=module", "-e", imports + code], cwd=ROOT))


def test_dbs_thresholds_whole_frames_noise_and_rounding():
    result = node("""
        const run = (gaps,quiet=[]) => planCompact(gaps,quiet,30,5000);
        assert.equal(run([[1,1.119]]).cuts.length,0);
        assert.equal(run([[1,1.12]]).cuts.length,1);
        assert.equal(run([[1,1.09],[1.14,1.23]]).cuts.length,0);
        assert.equal(run([[1,1.09],[1.14,1.23]],[[1,1.23]]).cuts.length,1);
        assert.throws(()=>planCompact([[0,3]],[],30,4000));
        const plan=run([[1,1.5]]);
        assert.deepEqual(plan.cuts,[[30,44]]);
        assert.deepEqual(run([[1.1,1.6]]).cuts,[[34,48]]);
        assert.equal(planCompact([],[],50,5000).fps,60);
        console.log(JSON.stringify(compactFilters(plan)));
    """)
    assert 'between(n,30,43)' in result['video'] and 'between(n,30,43)' in result['audio']
    assert 'asetnsamples=n=1600' in result['audio']


def test_dbs_retimes_crossing_cuts_and_preserves_all_caption_text():
    result = node("""
        const plan={timeline:[0,1].map(i=>({kind:'body',sourceStartMs:3000*i,
          sourceEndMs:3000*i+1000,outputStartMs:1000*i,outputEndMs:1000*(i+1),durationMs:1000})),
          outputDurationMs:2000};
        const captions=[{text:'比',part:'body',startMs:910,endMs:990},
                        {text:'如说',part:'body',startMs:1040,endMs:1500}];
        const out=compactTimeline(plan,captions,{fps:30,frames:60,cuts:[[27,33]],outputDurationMs:1800});
        validateEditTimeline(out.plan);
        assert.equal(out.plan.timeline[1].sourceStartMs,3100);
        assert.equal(out.plan.timeline[1].outputStartMs,900);
        assert.equal(out.plan.timeline[0].sourceEndMs,900);
        assert.equal(captions[0].text,'比');
        assert.throws(()=>compactTimeline(plan,[captions[0]],{fps:30,frames:60,cuts:[[27,33]],outputDurationMs:1800}));
        console.log(JSON.stringify(out.captions));
    """)
    assert result == [{"text":"比如说","part":"body","startMs":900,"endMs":1300}]


@pytest.mark.parametrize("kind,expected,heard", [
    ("possible-omission", "你", ""), ("possible-residual", "", "啊")])
def test_dbs_cannot_clear_missing_or_extra_words(kind,expected,heard):
    assert splice._compact_proof(dict(kind=kind,expected=expected,heard=heard),[],None,None,
                                 {"cuts":[[30,39]],"fps":30}) is None


def test_dbs_verifies_only_quiet_gap_and_identical_flanks(monkeypatch):
    rng = np.random.default_rng(51)
    source = rng.normal(0, .07, 6700*16).astype(np.float32)
    source[3200*16:3500*16]=0
    wave = np.concatenate((source[2200*16:3200*16],source[3500*16:4500*16]))
    issue = {"outputMs":1000,"kind":"possible-residual","expected":"呀","heard":"啊"}
    spans = [{"durationMs":1000,"outputStartMs":0,"sourceEndMs":5000},
             {"durationMs":1000,"outputStartMs":1000,"sourceStartMs":5300}]
    monkeypatch.setattr(splice.ca,"pcm",lambda *args:source)
    monkeypatch.setattr(splice.ca,"recognize",lambda *args:[("啊",4830,5010),("第",5280,5420)])
    def proof():
        return splice._compact_proof(issue,spans,wave,"src",{"cuts":[[30,39]],"fps":30})
    assert proof()["flankCorrelations"] == [1,1]
    source[3350*16]=.1
    assert not proof()
    source[3350*16]=0
    wave[:16000]=0
    assert not proof()
