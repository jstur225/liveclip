"""Draft title layouts share formal semantics without approving human subtitles."""
import copy

import pytest

from pipeline import review_draft as draft, review_draft_title_layout as layout
from pipeline import review_draft_sticker as stickers, review_draft_subtitles as cleanup
from pipeline import review_draft_duration as duration, title_layout as titles
from pipeline.core import job
from pipeline.core.utils import read_json, write_json
from pipeline.topics_local import NO_HIGHLIGHT_MARKER


@pytest.fixture
def batch(tmp_path, monkeypatch):
    monkeypatch.setattr(job, "JOBS_DIR", tmp_path / "jobs")
    directory = job.job_dir("b1")
    manifest = {"batchId": "b1", "stage": "awaiting_selection", "sourcePath": str(tmp_path / "source.mp4"),
                "orchestration": {"workflowVersion": "v2-test"}}
    write_json(directory / "manifest.json", manifest)
    source = [{"start_time": 0, "end_time": 2000, "text": "客户需要什么？"},
              {"start_time": 3000, "end_time": 6000, "text": "先问清楚再介绍。"}]
    write_json(directory / "semantic-source.json", {"result": {"utterances": source}})
    rows = [{"index": 1, "recordId": "r1", "title": "D1｜讲者谈课程价值：设计、带领与陪伴",
             "content": "[00:00:00] 客户需要什么？\n[00:00:03] 先问清楚再介绍。",
             "uRange": "U0000 - U0001", "account": ["商学院商业号"], "highlightContent": NO_HIGHLIGHT_MARKER}]
    monkeypatch.setattr(draft, "inventory", lambda *a: (rows, "review-fp"))
    monkeypatch.setattr(cleanup, "load", lambda *a: {"r1": {"keptUtteranceIndexes": [0, 1], "entryFingerprint": "cleanup"}})
    monkeypatch.setattr(duration, "require_passed", lambda *a: None)
    geometry = {"width": 1080, "height": 1920, "maxTitleLines": 2}
    monkeypatch.setattr(titles, "_video_geometry", lambda *a: copy.deepcopy(geometry))
    identity = {"semanticSha256": "source-v1", "rendererSha256": "current"}
    monkeypatch.setattr(draft, "source_identity", lambda *a: copy.deepcopy(identity))
    return directory, manifest, rows, source, geometry, identity


def propose(directory, **changes):
    payload = read_json(directory / layout.PROPOSALS)
    payload["items"][0].update(lines=["讲者谈课程价值：", "设计、带领与陪伴"],
        highlightPhrase="课程价值", reason="上行课程价值，下行完整保留三项服务")
    payload["items"][0].update(changes)
    write_json(directory / layout.PROPOSALS, payload)


def test_v2_requires_layout_then_preflight_and_encoding_compile_identically(batch):
    directory, manifest, rows, source, _, _ = batch
    with pytest.raises(draft.ReviewDraftError, match="先完成标题"):
        draft.compile_cleaned_plans("b1", rows, source, manifest)
    before = (directory / "manifest.json").read_bytes()
    task = layout.prepare("b1", record_ids=["r1"])
    assert task["items"][0]["requiredLineCount"] == 2
    assert task["humanSubtitlesApproved"] is False
    assert "approvedPlanFingerprint" not in task
    propose(directory)
    layout.apply("b1", dry_run=True)
    assert not (directory / layout.SELECTION).exists()
    layout.apply("b1")
    preflight = stickers.plans_for("b1", record_ids=["r1"])[1]
    encoding = draft.compile_cleaned_plans("b1", rows, source, manifest)
    assert preflight == encoding
    assert encoding[0]["titleLines"] == ["讲者谈课程价值：", "设计、带领与陪伴"]
    assert encoding[0]["titleHighlightPhrase"] == "课程价值"
    assert encoding[0]["titleRequiredLineCount"] == 2
    assert encoding[0]["reviewDraft"]["humanSubtitlesApproved"] is False
    assert layout.ready("b1", ["r1"])
    assert (directory / "manifest.json").read_bytes() == before
    assert not (directory / "subtitle-approved-plan.json").exists()


@pytest.mark.parametrize("changes, error", [
    ({"lines": ["讲者谈课程价值：设计、带领与陪伴"]}, "必须是2行"),
    ({"lines": ["讲者", "谈课程价值：设计、带领与陪伴"]}, "至少需要4"),
    ({"highlightPhrase": "设计带领"}, "唯一一行"),
    ({"lines": ["讲者谈课程价值：", "设计、带领和陪伴"]}, "不等于"),
])
def test_rejects_old_single_line_and_invalid_semantic_layout(batch, changes, error):
    directory, *_ = batch
    layout.prepare("b1")
    propose(directory, **changes)
    with pytest.raises(titles.TitleLayoutError, match=error):
        layout.apply("b1")
    assert not (directory / layout.SELECTION).exists()


@pytest.mark.parametrize("changed", ["title", "body", "geometry", "source", "selection"])
def test_changed_inputs_or_layout_cannot_reuse_visual_decision(batch, changed):
    directory, manifest, rows, source, geometry, identity = batch
    layout.prepare("b1")
    propose(directory)
    layout.apply("b1")
    plans = layout.inputs("b1")[1]
    if changed == "title":
        plans[0]["title"] += "？"
    elif changed == "body":
        plans[0]["draftSubtitles"][0]["text"] += "改动"
    elif changed == "geometry":
        geometry.update(width=1920, height=1080, maxTitleLines=1)
    elif changed == "source":
        identity["rendererSha256"] = "changed"
    else:
        selected = read_json(directory / layout.SELECTION)
        selected["items"][0]["lines"] = [plans[0]["title"]]
        write_json(directory / layout.SELECTION, selected)
    with pytest.raises(draft.ReviewDraftError):
        layout.apply_to_plans("b1", plans, manifest)


@pytest.mark.parametrize("title,landscape,lines,phrase", [
    ("课程价值设计陪伴", False, ["课程价值设计陪伴"], "课程价值"),
    ("课程价值设计和陪伴", False, ["课程价值", "设计和陪伴"], "课程价值"),
    ("讲者谈课程价值：设计、带领与陪伴", True, ["讲者谈课程价值：设计、带领与陪伴"], "课程价值"),
    ("不需要渲染标题", False, [], ""),
])
def test_eight_nine_character_boundary_landscape_and_disabled_title(batch, title, landscape, lines, phrase):
    directory, _, rows, _, geometry, _ = batch
    rows[0]["title"] = "D1｜" + title
    if landscape:
        geometry.update(width=1920, height=1080, maxTitleLines=1)
    task = layout.prepare("b1")
    assert task["items"][0]["requiredLineCount"] == len(lines)
    propose(directory, lines=lines, highlightPhrase=phrase)
    assert layout.apply("b1")["items"][0]["lines"] == lines
