"""Offline title repair tests. No model, Feishu, or production jobs."""
from copy import deepcopy
import shutil
import subprocess

import pytest

from pipeline import title_agent as ta, v3_title as v3, review_presentation, draft_editor
from pipeline.core.utils import write_json
from pipeline.correction_lexicon import build_snapshot
from title_method_helpers import method_plan


@pytest.fixture
def lexicon():
    return build_snapshot([("1", "二宫", "二gong"), ("2", "星盘", "星pan"),
                           ("3", "他", "Ta"), ("4", "一顶", "一定"),
                           ("5", "个人品牌", "个人IP"), ("6", "成交额", "GMV")])


@pytest.mark.parametrize("text", ["说说二宫", "星盘分析", "二gong的区别", "六GONG", "星ｐａｎ", "Ta的经验"])
@pytest.mark.parametrize("field", ["title", "shortTitle"])
def test_checks_both_spellings_and_fields(lexicon, text, field):
    with pytest.raises(ta.TitleProposalError, match="拼音替代词"):
        v3.check_words({field: text}, lexicon, v3.substitutions(lexicon))


def test_normal_words_and_brand_names(lexicon):
    v3.check_words({"title":"个人品牌怎么提高成交额", "shortTitle":"AI做IP"},
                   lexicon, v3.substitutions(lexicon))
    v3.check_words({"title":"一顶要看Google和Panda"}, lexicon, v3.substitutions(lexicon))


def proposal(**kw):
    result = dict(topicIndex=1, title="送外卖为什么会对应两个宫位？", shortTitle="送外卖看哪两宫",
                  lines=["送外卖为什么", "会对应两个宫位？"], highlightPhrase="两个宫位",
                  formulaId=7, evidence="靠劳动力换钱", reason="解释骑手工作与收入之间的关系",
                  titlePlan=method_plan("靠劳动力换钱"))
    return {**result, **kw}


@pytest.fixture
def run(tmp_path, monkeypatch, lexicon):
    write_json(tmp_path / "manifest.json", dict(batchId="b", orchestration={"workflowVersion":"v3-fast"}))
    monkeypatch.setattr(ta, "job_dir", lambda b: tmp_path)
    monkeypatch.setattr(ta, "read_manifest", lambda b: v3.read_json(tmp_path / "manifest.json"))
    monkeypatch.setattr(v3, "_video_geometry", lambda m: dict(orientation="portrait", maxTitleLines=2))
    def check(m, c, s, title, raw, geo):
        lines, phrase = draft_editor.title_layout(title, raw, geo["maxTitleLines"])
        if lines[0] == "送外卖，":
            raise ta.TitleProposalError("标题第1行实测宽度 522px，未达到目标 576±7px")
        return dict(lines=lines, highlightPhrase=phrase)
    monkeypatch.setattr(v3, "preflight", check)
    def execute(*responses, reserved=(), tags=None):
        source = [dict(start_time=0, end_time=65000, text="送外卖算二gong还是六gong，靠劳动力换钱。")]
        candidate = dict(topicIndex=1, account=["账号"], startUtteranceIndex=0, endUtteranceIndex=0,
                         aiTags=tags or ["职业分析", "灵活就业"])
        before = deepcopy((source, candidate))
        calls = []
        def call(task, prompt, material):
            calls.append((task, material))
            assert "拼音" in prompt and "gong" in material["avoidReplacements"]
            row = responses[min(len(calls),len(responses))-1]
            return {"sessionId":task, "result":{"proposals":[row]}}
        result, sessions = ta.prepare_review_title("b", candidate, source, "外卖员收入",
            call, publish_lexicon=lexicon, reserved_titles=reserved)
        assert before == (source, candidate)
        assert sessions == [x[0] for x in calls]
        assert result["titleSessionId"] in sessions
        assert result["titleAudit"]["title"] == result["publishTitle"]
        assert result["titleAudit"]["shortTitle"] == result["shortTitle"]
        assert "".join(result["draftLayout"]["lines"]) == result["publishTitle"]
        return result, calls
    return execute


@pytest.mark.parametrize("bad,reason", [
    (proposal(title="送外卖，算二gong还是六gong？"), "拼音替代词"),
    (proposal(shortTitle="看星盘"), "拼音替代词"),
    (proposal(title="题"*21), "超过20字"),
    (proposal(shortTitle="题"*9), "超过8字"),
    (proposal(title="送外卖，靠什么方式赚钱？", lines=["送外卖，","靠什么方式赚钱？"]), "522px"),
])
def test_rewrite_one_bad_title(run,bad,reason):
    result, calls = run(bad, proposal())
    assert len(calls) == 2 and reason in calls[1][1]["validationError"]
    assert calls[1][1]["previousResult"]["proposals"] == [bad]
    assert result["publishTitle"] == proposal()["title"]


def test_valid_call_no_retry(run):
    result, calls = run(proposal())
    assert len(calls) == 1 and not result["titleAdjustments"]


def test_last_attempt_can_reframe(run):
    bad = proposal(title="星pan")
    result, calls = run(bad, bad, proposal(title="外卖员靠什么赚钱"))
    assert len(calls) == 3 and result["publishTitle"] == "外卖员靠什么赚钱"


def test_use_grounded_short_title_after_repeated_failure(run):
    result, calls = run(proposal(title="星盘"))
    assert len(calls) == 3 and result["titleFromShort"]
    assert result["publishTitle"] == proposal()["shortTitle"]


@pytest.mark.parametrize("tags", [["职业分析", "就业"], ["二宫", "星盘"]])
def test_review_only_label_is_explicit(run, tags):
    result, calls = run(proposal(title="二gong",shortTitle="看星盘"), tags=tags)
    assert result["draftTitleOnly"] and len(calls) == 3
    item = dict(editorVersion="v3-fast", effectiveCandidate=result, decision="pass",
                bodyReview=dict(reason="有独立价值", evidence=[dict(index=0, quote="原话")]))
    fields = review_presentation.presentation(item,{},[dict(start_time=0)])
    assert "临时题名" in fields["aiReviewOpinion"]
    assert "gong" not in result["publishTitle"] and "pan" not in result["shortTitle"]


def test_no_unverified_evidence_even_on_fallback(run):
    with pytest.raises(ta.TitleReviewOutputError, match="evidence"):
        run(proposal(evidence="不是原文"))


def test_reserved_title_not_reused(run):
    result, calls = run(proposal(), proposal(title="外卖员靠什么赚钱"), reserved=[proposal()["title"]])
    assert len(calls)==2 and result["publishTitle"] == "外卖员靠什么赚钱"


def test_native_renderer_measures_before_publication(tmp_path):
    ffmpeg = v3.draft.FFPROBE_BIN.with_name("ffmpeg.exe")
    if not ffmpeg.is_file() or not shutil.which(str(v3.draft.NODE_EXE)):
        pytest.skip("requires project FFmpeg and Node")
    video = tmp_path / "portrait.mp4"
    subprocess.run([str(ffmpeg), "-v", "error", "-f", "lavfi", "-i",
                    "color=s=180x320:r=25:d=5", "-f", "lavfi", "-i",
                    "anullsrc=r=44100:cl=mono:d=5", str(video)], check=True)
    m = {"sourcePath": str(video)}
    c = dict(topicIndex=32, account=["研究院星座号"], startUtteranceIndex=1, endUtteranceIndex=1)
    source = [{}, dict(start_time=100, end_time=4100, text="送外卖是在靠劳动力换钱。")]
    geometry = v3._video_geometry(m)
    good = proposal()
    measured = v3.preflight(m, c, source, good["title"], good, geometry)
    assert measured["lines"] == good["lines"]
    assert all(abs(w - measured["targetWidth"]) <= measured["tolerancePx"]
               for w in measured["measuredWidths"])
    with pytest.raises(ta.TitleProposalError, match="试排未通过"):
        v3.preflight(m, c, source, "问，外卖员靠什么赚钱呢？",
                     {"lines":["问，","外卖员靠什么赚钱呢？"]}, geometry)
