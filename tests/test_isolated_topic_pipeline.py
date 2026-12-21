import copy
import json
import sys
from urllib.parse import parse_qs, urlsplit

import pytest
from title_method_helpers import method_plan

import pipeline.config as config
import pipeline.core.job as jobs
import pipeline.isolated_agent as transport
import pipeline.isolated_topics as producer
import pipeline.topic_agent as topics
import pipeline.topic_review as review
import pipeline.title_agent as titles
import pipeline.workflow as workflow
import pipeline.feishu_sync as feishu
from pipeline.review_presentation import REVIEW_FIELDS, ROW_FIELDS, presentation, brief_acceptance_reason
from pipeline.correction_lexicon import build_snapshot
from pipeline.core.utils import read_json, write_json

FIVE_DIMENSION_POLICY = {**producer.POLICY, "evidenceFirstReview": False, "fiveDimensionReview": True}


def source(count=8, step=19000, opening=()):
    rows = []
    for i in range(count):
        text = opening[i] if i < len(opening) else f"团队分工与成交方法第{i + 1}步需要明确执行责任。"
        rows.append({"start_time": i * step, "end_time": i * step + 4000, "text": text,
            "words": [{"text": char, "start_time": i * step + int(4000 * j / len(text)),
                       "end_time": i * step + int(4000 * (j + 1) / len(text))}
                      for j, char in enumerate(text)]})
    return rows


def candidate(index=1, start=0, end=3):
    return {"topicIndex": index, "startUtteranceIndex": start, "endUtteranceIndex": end,
        "coreViewpoint": "团队分工需要明确执行责任", "account": ["商学院商业号"],
        "aiTags": ["团队管理", "成交方法"], "keywords": ["团队分工", "成交方法"],
        "openingReason": "从明确的团队问题开始表达", "closingReason": "把执行责任的办法说明完毕",
        "completenessReason": "独立分点说明团队对象和执行办法，不依赖其他分点也能理解",
        "selectionReason": "提供目标受众可以采用的分工办法", "hook": None}


def receipt(session, result):
    for proposal in result.get("proposals", []):
        if "shortTitle" in proposal:
            proposal.setdefault("titlePlan", method_plan(proposal["evidence"], proposal["title"]))
    return {"sessionId": session, "executionPolicy": "fresh-hermes-no-tools-v1", "result": result}


def judgment(material, **overrides):
    if "body" not in material:
        row = material["opening"][0]
        return {"level": "medium", "reason": "相关团队管理者能立即识别执行责任问题",
                "perceivedTopic": "怎样明确团队执行责任", "expectedValue": "获得团队分工的办法",
                "evidence": [{"index": row["index"], "quote": "团队分工"}]}
    row = material["body"][0]
    evidence = [{"index": row["index"], "quote": "团队分工"}]
    result = {"complete": True, "faithful": True, "needsHuman": False, "repairable": False,
        "summary": "目标受众能独立理解且获得执行办法", "evidence": evidence,
        "completenessReason": "对象明确，独立分点给出执行办法和收束，不依赖被省略的前提",
        "dimensions": {name: {"level": "medium", "reason": "目标受众能据此明确团队执行责任",
                               "evidence": evidence} for name in review.DIMENSIONS}}
    result.update(overrides)
    return result


def five_dimension_judgment(material):
    result = judgment(material)
    for key in ("audience", "sustained"):
        result["dimensions"][key]["level"] = "strong"
    return {"complete": result["complete"], "faithful": result["faithful"],
            "takeaway": "明确执行责任", "reason": result["summary"], "evidence": result["evidence"],
            "dimensions": {key: result["dimensions"][key] for key in review.CORE_DIMENSIONS}}


def evidence_judgment(material, **overrides):
    quote = {"index": material["body"][0]["index"], "quote": "团队分工"}
    return {"complete": True, "faithful": True, "audience": "刚接手团队、需要分派执行责任的负责人",
            "hasPayoff": True, "takeaway": "明确执行责任", "reason": "目标受众能独立理解且获得执行办法",
            "evidence": [quote], "entryEvidence": quote, "decision": "pass", "repair": None, **overrides}


@pytest.mark.parametrize("summary, expected", [
    ("要。正文完整回答职业选择问题；受众较垂直。", "正文完整回答职业选择问题"),
    ("建议保留。拒客故事完整，有明确客群筛选建议。", "拒客故事完整，有明确客群筛选建议"),
    ("要求明确分工的案例能独立看懂。", "要求明确分工的案例能独立看懂"),
    ("要。", "对象、展开和结论齐备"),
])
def test_brief_acceptance_reason_uses_final_review(summary, expected):
    item = {"decision": "pass", "review": {
        "summary": summary, "completenessReason": "对象、展开和结论齐备"},
        "initialReview": {"summary": "修复前没有交代背景"}}
    assert brief_acceptance_reason(item) == expected


@pytest.fixture
def batch(tmp_path, monkeypatch):
    monkeypatch.setattr(jobs, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(jobs, "SOURCE_MANIFEST", tmp_path / "sources.json")
    monkeypatch.setattr(config, "FEISHU_TABLE_ID", "tbl_offline_test")
    monkeypatch.setattr(config, "FEISHU_CHEN_ANYI_TABLE_ID", "tbl_offline_test")
    monkeypatch.setattr(config, "FEISHU_BASE_TOKEN", "base_offline_test")
    monkeypatch.setattr(config, "FEISHU_APP_ID", "")
    monkeypatch.setattr(config, "CORRECTION_LEXICON_BASE_TOKEN", "")
    monkeypatch.setattr(config, "feishu_configured", lambda: False)
    monkeypatch.setattr(workflow, "feishu_configured", lambda: False)
    monkeypatch.setattr(workflow, "_validate_transcription_duration", lambda *_: None)
    media = tmp_path / "source.mp4"
    media.write_bytes(b"offline-source")
    manifest = jobs.create_job(str(media))
    batch_id = manifest["batchId"]
    # Existing tests also exercise v1 jobs already on disk; new policy features
    # are enabled explicitly in their regression cases below.
    jobs.update_manifest(batch_id, stage="corrected", isolated_topics={
        key: producer.POLICY[key] for key in ("version", "enabled", "backend")})
    directory = jobs.job_dir(batch_id)
    write_json(directory / "semantic-source.json", {"result": {"utterances": source()}})
    write_json(directory / "correction-audit-report.json", {"appliedCount": 0})
    return batch_id, directory


def generate(batch):
    batch_id, _ = batch
    return producer.run(batch_id, execute=lambda *_: receipt("producer-1", {"proposals": [candidate()]}))


@pytest.fixture
def offline_title_media(monkeypatch):
    # The queue fixtures contain byte markers instead of decodable videos.
    from pipeline import v3_title
    monkeypatch.setattr(v3_title, "_video_geometry", lambda _: {"orientation":"portrait","maxTitleLines":2})
    def preflight(m, c, source, title, raw, geometry):
        lines, phrase = v3_title.draft_editor.title_layout(title, raw, geometry["maxTitleLines"])
        return {"lines":lines, "highlightPhrase":phrase}
    monkeypatch.setattr(v3_title, "preflight", preflight)


@pytest.mark.parametrize("staged",[True,False])
def test_v3_cross_source_editor_only_titles_winners(batch, monkeypatch, tmp_path, offline_title_media, staged):
    from pipeline import course_editor as editor, fast_topics, fast_queue
    monkeypatch.setattr(titles, "load_publish_lexicon", lambda: build_snapshot([], fetched_at="test"))
    batches = []
    for name in ("morning", "afternoon"):
        file = tmp_path / (name + ".mp4")
        file.write_bytes(name.encode())
        b = workflow.ingest(str(file), workflow_version="v3-fast")["batchId"]
        assert editor.members(jobs.read_manifest(b)) == (b,)
        if not staged:
            policy = jobs.read_manifest(b)["isolatedTopics"]
            policy.pop("stagedEditor")
            jobs.update_manifest(b, isolated_topics=policy)
        batches.append(b)
    editor.bind_new_jobs(batches)
    calls = []
    first, second = batches
    def execute(folder, task, prompt, material, **kwargs):
        calls.append((folder.name, task))
        if task.startswith("fast-long-"):
            result = receipt("long-" + folder.name, {"proposals":[], "noCandidatesReason":"原稿已经完整"})
            result.update(model=transport.FAST_MODEL,
                          inputFingerprint=transport.fingerprint(dict(instructions=prompt, material=material)))
            write_json(folder / "isolated-tasks" / (task + ".json"), result)
            return result
        if task.startswith("fast-"):
            p = dict(candidate(), evidenceIndex=1, quote="团队分工")
            proposals = [p]
            if folder.name == second:
                proposals.append(dict(candidate(2,4,7), evidenceIndex=4, quote="团队分工",
                                      coreViewpoint="团队分工的责任落到个人"))
            return receipt("producer-" + folder.name, {"proposals": proposals})
        if task.startswith("course-editor-"):
            assert folder.name == first and len(material["sources"]) == 2
            assert len(material["sources"]["2"]) == 8
            assert [p[0] for p in material["candidates"]] == [1, 2, 3]
            assert "selectionReason" not in str(material)
            result = receipt("independent", {"items": [[3,True,5,"给出了明确的分工方法",None],
                [1,False,0,"另一条把责任说明得更清楚",3],[2,False,2,"缺乏完整案例",None]]})
            if staged:
                assert task.startswith("course-editor-first-")
                assert not any(t.startswith("fast-long-") for _,t in calls)
                for row in result["result"]["items"]:
                    row.append(5)
            result.update(model=transport.FAST_MODEL,
                          inputFingerprint=transport.fingerprint(dict(instructions=prompt,material=material)))
            write_json(folder / "isolated-tasks" / (task + ".json"), result)
            return result
        assert folder.name == second and task == "title-0002"
        return receipt("title", {"proposals":[dict(topicIndex=2, title="团队分工先明确责任",
            shortTitle="明确分工",formulaId=61,evidence="团队分工",reason="标题对应原文的执行责任")]})
    for b in batches:
        d = jobs.job_dir(b)
        jobs.update_manifest(b, stage="corrected")
        write_json(d / "semantic-source.json", {"result":{"utterances":source()}})
        write_json(d / "correction-audit-report.json", {"appliedCount": 0})
        fast_topics.run(b, execute=execute)
        assert workflow.next_action(b)["step"] == "course_editor"
        with pytest.raises(transport.IsolatedAgentError, match="尚未完成"):
            review.run(b, execute=execute)
    real_run = editor.run
    monkeypatch.setattr(editor, "run", lambda b: real_run(b, execute=execute))
    def runner(b, *, defer_editor, **kw):
        if defer_editor:
            return fast_queue.run_job(b, defer_editor=True)
        assert workflow.next_action(b)["step"] == "topic_review"
        review.run(b,execute=execute)
        return "reviewed"
    assert fast_queue.run_queue(batches, runner=runner) == []
    assert len(calls) == 6 and calls[-1] == (second, "title-0002")
    assert sum(task.startswith("fast-long-") for _,task in calls) == 2
    summary = fast_queue.status(second)["courseEditor"]
    assert (summary["courseCandidates"], summary["coursePassed"]) == (3, 1)
    assert (summary["candidates"], summary["passed"]) == (2, 1)
    rejected = review.load_report(first)
    assert rejected["counts"] == {"pass":0,"reject":1,"needs_human":0}
    assert not review.production_candidates(first, rejected)
    assert workflow.next_action(first)["step"] == "review_exceptions"
    assert feishu.cmd_review_exceptions(first) == 0
    shown, = read_json(jobs.job_dir(first)/"topic-review-display-rows.json")["rows"]
    assert shown["status"] == "AI弃选" and "afternoon.mp4 D2" in shown["aiReviewOpinion"]
    assert workflow.next_action(first)["step"] == "topic_review_exception"
    assert feishu.cmd_review_exceptions(second) == 0
    titles.apply_proposals(second)
    review.require_plan_review(second)
    plan, = read_json(jobs.job_dir(second)/"semantic-plan.json")
    assert plan["index"] == 2
    approved = review.load_report(second)
    assert approved["courseEditor"] == rejected["courseEditor"]
    assert approved["items"][1]["bodyReview"]["evidence"][0]["index"] == 5
    path = editor.report_path(jobs.read_manifest(first))
    altered = read_json(path)
    altered["items"][0][1] = not altered["items"][0][1]
    write_json(path,altered)
    with pytest.raises(transport.IsolatedAgentError, match="收据"):
        review.require_plan_review(second)


def test_v3_optional_details_never_block_title_and_local_plan(batch, monkeypatch, offline_title_media):
    from pipeline import fast_topics
    from pipeline.topics_local import NO_HIGHLIGHT_MARKER
    monkeypatch.setattr(titles, "load_publish_lexicon", lambda: build_snapshot([], fetched_at="test"))
    batch_id, directory = batch
    rows = source(opening=["我想问一下啊。"] * 2)
    write_json(directory / "semantic-source.json", {"result":{"utterances":rows}})
    jobs.update_manifest(batch_id, orchestration={"workflowVersion":"v3-fast"},
                         isolated_topics=dict(producer.POLICY, editorVersion="v3-fast",
                                              openingSearch=False, fiveDimensionReview=False))
    raw = dict(candidate(), evidenceIndex=2, quote="团队分工", keywords=["销售能力"],
               hook=dict(startUtteranceIndex=1, endUtteranceIndex=2, reason="过长的原话片头"))
    calls = []
    def execute(_, task, prompt, material, **kwargs):
        calls.append(task)
        if task.startswith("fast-"):
            assert "candidate" not in material
            return receipt("editor", {"proposals":[raw]})
        assert task == "title-0001"
        return receipt("title", {"proposals":[dict(topicIndex=1, title="团队分工先明确责任",
            shortTitle="明确分工",formulaId=61,evidence="团队分工",reason="标题对应原文的执行责任")]})
    assert fast_topics.run(batch_id, execute=execute)["candidateCount"] == 1
    report = review.run(batch_id, execute=execute)
    assert report["counts"]["pass"] == 1
    titles.apply_proposals(batch_id)
    review.require_plan_review(batch_id)
    assert len(calls) == 2
    plan, = read_json(directory / "semantic-plan.json")
    row, = read_json(directory / "feishu-rows.json")["rows"]
    assert plan["hook"] is None and plan["keywords"] == []
    assert plan["startUtteranceIndex"] == 0 and plan["endUtteranceIndex"] == 3
    assert row["highlightContent"] == NO_HIGHLIGHT_MARKER


def test_suspected_punctuation_break_does_not_stop_isolated_topic_generation(batch):
    from pipeline.correct_agent import apply_text

    batch_id, directory = batch
    rows = source()
    text = "上。本月的乙木，"
    apply_text(rows[1], text)
    write_json(directory / "semantic-source.json", {"result": {"utterances": rows}})

    assert generate(batch)["candidateCount"] == 1
    assert jobs.read_manifest(batch_id)["stage"] == "topic_candidates"
    task = read_json(directory / topics.TASK_JSON)
    assert task["surfaceQuality"]["suspiciousInternalStops"] == [
        {"utteranceIndex": 1, "text": text, "shortFragments": ["上"]}]


def test_whole_source_rejects_split_and_keeps_body_over_six_minutes(batch):
    batch_id, directory = batch
    manifest = jobs.read_manifest(batch_id)
    jobs.update_manifest(batch_id, isolated_topics={**manifest["isolatedTopics"], "wholeSource": True})
    rows = source(count=25)
    write_json(directory / "semantic-source.json", {"result": {"utterances": rows}})
    attempts = iter([[candidate(), candidate(2, 4, 7)], [candidate(end=len(rows) - 1)]])

    def execute(_, name, __, material):
        assert len(material["source"]) == len(rows)
        return receipt(name, {"proposals": next(attempts)})

    report = producer.run(batch_id, execute=execute)
    assert report["candidateCount"] == 1
    assert report["candidates"][0]["durationMs"] > 360_000
    assert review._inputs(batch_id)[-1]["wholeSource"] is True


def test_source_windows_preserve_every_allowed_clip_across_boundaries():
    rows = source(160)
    windows = producer.source_windows(rows, max_bytes=9000)
    assert len(windows) > 1
    assert windows[0][0] == 0 and windows[-1][1] == len(rows) - 1
    for start in range(len(rows)):
        for end in range(start, len(rows)):
            if rows[end]["end_time"] - rows[start]["start_time"] <= 360000:
                assert any(a <= start <= end <= b for a, b in windows)


def test_budget_cannot_silently_cut_whole_story():
    with pytest.raises(transport.IsolatedAgentError, match="600秒重叠"):
        producer.source_windows(source(160), max_bytes=2000)


def test_story_first_preserves_long_whole_and_distinct_independent_point(batch):
    batch_id, directory = batch
    jobs.update_manifest(batch_id, isolated_topics=dict(producer.POLICY))
    write_json(directory / "semantic-source.json", {"result": {"utterances": source(40, step=15000)}})
    whole = candidate(end=23)
    point = {**candidate(index=2, start=4, end=8), "coreViewpoint": "团队分工的独立成交方法",
             "overlapReason": "前条为完整故事，本条单独说明成交方法的执行分工"}
    calls = []
    def execute(_, task, prompt, material):
        calls.append(task)
        if task.startswith("stories-"):
            result = {"stories": [{"startUtteranceIndex": 0, "endUtteranceIndex": 23,
                "summary": "从团队问题展开到成交办法的完整故事", "complete": True,
                "reason": "开头提出问题，中段展开案例，末尾给出执行结论"}]}
        elif task.startswith("topics-"):
            assert material["storyMap"][0]["endUtteranceIndex"] == 23
            assert "60秒是下限而非目标" in prompt
            result = {"proposals": [whole, point]}
        else:
            result = {"keepNew": True, "overlapReason": point["overlapReason"]}
        return receipt("story-" + task, result)
    result = producer.run(batch_id, execute=execute)
    assert result["candidateCount"] == 2
    assert result["candidates"][0]["durationMs"] == 349000
    assert calls[0] == "stories-0001" and calls[1] == "topics-0001"
    assert read_json(directory / "story-map.json")["windows"][0]["stories"][0]["complete"]
    task = read_json(directory / topics.TASK_JSON)
    assert task["policy"]["duration"]["minSeconds"] == 60
    assert task["policy"]["duration"]["maxSeconds"] == 360
    assert "preferredSeconds" not in task["policy"]["duration"]


def test_opening_search_finds_source_hook_without_shortening_complete_body(batch):
    batch_id, _ = batch
    generate(batch)
    jobs.update_manifest(batch_id, isolated_topics={**FIVE_DIMENSION_POLICY, "storyFirst": False, "bodyFirstReview": False})
    calls = []
    def execute(_, task, prompt, material):
        calls.append(task)
        if "hooks-" in task or "hookfinal-" in task:
            assert "body" not in material
            return receipt("search-" + task, {"choices": [material["options"][0]["id"]],
                                              "reason": "直接点明目标人群的分工问题"})
        if "body" not in material:
            assert "context" not in material and "selectionReason" not in material
            assert material["openingObservation"]["windowEndIsNotClipEnd"] is True
            result = judgment(material)
            if task.startswith("open-"):
                result.update(level="weak", reason="原开头入口较弱")
        else:
            result = judgment(material)
        return receipt("search-" + task, result)
    report = review.run(batch_id, execute=execute)
    item = report["items"][0]
    assert item["decision"] == "pass"
    assert (item["effectiveCandidate"]["startUtteranceIndex"], item["effectiveCandidate"]["endUtteranceIndex"]) == (0, 3)
    assert item["effectiveCandidate"]["hook"] is not None
    assert not any(task.startswith("repair-") for task in calls)
    assert item["openingSearches"][0]["bodyPreserved"]
    assert review.load_report(batch_id)["counts"]["pass"] == 1


def test_all_opening_options_weak_rejects_without_changing_story_or_human_gate(batch):
    batch_id, _ = batch
    generate(batch)
    jobs.update_manifest(batch_id, isolated_topics={**FIVE_DIMENSION_POLICY, "storyFirst": False, "bodyFirstReview": False})
    def execute(_, task, prompt, material):
        assert not task.startswith("repair-")
        if "hooks-" in task or "hookfinal-" in task:
            result = {"choices": [v["id"] for v in material["options"][:3]], "reason": "比较可用原话候选"}
        else:
            result = judgment(material)
            if "body" not in material:
                result.update(level="weak", reason="相关观众仍无清楚继续理由")
            else:
                result.update(repairable=True, repairInstruction="尝试其他片内原话开头")
        return receipt("weak-" + task, result)
    report = review.run(batch_id, execute=execute)
    item = report["items"][0]
    assert report["counts"] == {"pass": 0, "reject": 1, "needs_human": 0}
    assert item["effectiveCandidate"]["endUtteranceIndex"] == 3
    assert len(item["openingSearches"][0]["evaluations"]) <= 3
    assert review.load_report(batch_id)["counts"]["reject"] == 1


def test_word_timed_hook_inside_long_asr_row_survives_readback_and_render(tmp_path):
    from pipeline.clip_hooks import HookError, eligible_hooks, highlight_text, normalize_hook
    from pipeline.subtitle_reader import _compile_highlight_choice, SubtitleReadbackError
    from pipeline.render import load_highlight_selection
    rows = source()
    text = "讲师一人出场，需要别人先引荐。自我介绍会不够自然。"
    rows[2] = {"text": text, "start_time": 30000, "end_time": 39000,
        "words": [{"text": char, "start_time": 30000+9000*j//len(text),
                   "end_time": 30000+9000*(j+1)//len(text)} for j, char in enumerate(text)]}
    raw = {"startUtteranceIndex": 2, "endUtteranceIndex": 2, "quote": "需要别人先引荐。",
           "reason": "先抛出讲师出场的做法"}
    with pytest.raises(HookError, match="超过5秒"):
        normalize_hook({key: value for key, value in raw.items() if key != "quote"}, 0, 3, rows)
    hook = normalize_hook(raw, 0, 3, rows)
    assert 0 < hook["sourceEndMs"]-hook["sourceStartMs"] <= 5000
    assert any(x["hook"].get("quote") == raw["quote"] for x in eligible_hooks(0, 3, rows))
    material = review.blind_material({**candidate(), "hook": hook}, rows)
    assert material["opening"][0]["text"] == raw["quote"]
    content = highlight_text(hook, rows)
    aligned = [{"utteranceIndex": 2, "approvedText": text, "startMs": 30000, "endMs": 39000}]
    compiled = _compile_highlight_choice({"highlightContent": content}, aligned, rows,
        clip_index=1, body_start_index=0, locked_hook=hook)
    assert compiled["hook"] == hook
    with pytest.raises(SubtitleReadbackError, match="修改或删除"):
        _compile_highlight_choice({"highlightContent": content}, [{**aligned[0], "approvedText": "人工已改文案"}],
            rows, clip_index=1, body_start_index=0, locked_hook=hook)
    write_json(tmp_path / "highlight-selection.json", {"approvedPlanFingerprint": "test-fp",
        "items": [{"index": 1, "hook": compiled["hook"]}]})
    selected, _ = load_highlight_selection(tmp_path, [{"index": 1,
        "approvedSubtitles": [{"utteranceIndex": 2, "sourceStartMs": 30000, "sourceEndMs": 39000}]}], "test-fp")
    assert selected[1]["sourceStartMs"] == hook["sourceStartMs"]
    assert selected[1]["sourceEndMs"] == hook["sourceEndMs"]


def test_long_first_sentence_does_not_leak_later_words_into_opening_judgment():
    rows = source()
    text = "团队分工出现拖延时先别急着责怪员工后面才给出秘密答案"
    rows[0].update({"text": text, "end_time": 12000,
        "words": [{"text": char, "start_time": 12000 * i // len(text),
                   "end_time": 12000 * (i + 1) // len(text)} for i, char in enumerate(text)]})
    material = review.blind_material(candidate(), rows)
    assert "秘密答案" not in material["opening"][0]["text"]
    assert rows[0]["text"].startswith(material["opening"][0]["text"])
    assert material["opening"][0]["endTime"] == 5000


def test_short_hook_includes_return_to_body_in_real_opening():
    rows = source()
    rows[3].update(text="好", start_time=45000, end_time=45200)
    proposal = candidate()
    proposal["hook"] = {"startUtteranceIndex": 3, "endUtteranceIndex": 3}
    opening = review.blind_material(proposal, rows)["opening"]
    assert opening[0]["text"] == "好"
    assert opening[1]["index"] == 0
    assert "团队分工" in opening[1]["text"]


def test_derived_rerun_decides_from_body_before_titles_and_rechecks_pending_rows(batch, monkeypatch):
    from pipeline import derived_topic_run as rerun
    from pipeline import subtitle_recheck
    from pipeline.ip_profiles import build_profile_snapshot
    monkeypatch.setattr(titles, "load_publish_lexicon", lambda: build_snapshot([], fetched_at="test"))
    batch_id, directory = batch
    manifest = jobs.read_manifest(batch_id)
    manifest["ipProfile"] = build_profile_snapshot("chen-anyi")
    manifest["artifacts"]["correctionSurfaceReadyForTopics"] = True
    write_json(directory / "manifest.json", manifest)
    write_json(directory / "topic-candidates.json", {"mustNotLeak": "OLD_CANDIDATE_SENTINEL"})
    derived = rerun.derive(batch_id)
    assert jobs.read_manifest(derived)["derivation"]["parentBatchId"] == batch_id
    assert not (jobs.job_dir(derived) / "topic-candidates.json").exists()
    calls = []
    rechecked = []
    def recheck(batch_id, *, rows, execute):
        rechecked.append([row["index"] for row in rows if row["status"] == "待选"])
        assert rows[0][subtitle_recheck.ROW_KEY] == subtitle_recheck.PENDING_TEXT
        return {"status": "complete", "items": []}
    monkeypatch.setattr(subtitle_recheck, "run", recheck)

    def execute(_, task, instructions, material, **kwargs):
        assert "OLD_CANDIDATE_SENTINEL" not in json.dumps(material)
        calls.append(task)
        if task.startswith("stories-"):
            result = {"stories": [{"startUtteranceIndex": 0, "endUtteranceIndex": 3,
                "summary": "团队分工的完整论述", "complete": True, "reason": "对象、展开和收束齐备"}]}
        elif task.startswith("topics-"):
            assert "正文候选只填 hook=null" in instructions
            result = {"proposals": [candidate()]}
        elif task.startswith("body-"):
            assert set(material) == {"body", "context", "sourceOpening", "account", "accountPositioning"}
            assert material["account"] == ["商学院商业号"]
            result = evidence_judgment(material)
        elif task.startswith("title-"):
            assert titles.title_writing_instructions() in instructions
            result = {"proposals": [{"topicIndex": 1, "title": "团队分工先明确责任", "shortTitle": "明确分工",
                "formulaId": 61, "evidence": "团队分工", "reason": "标题呈现原文实际提供的办法"}]}
        else:
            assert "title" not in material and "body" not in material
            result = judgment(material)
        return receipt("derived-" + task, result)

    result = rerun.execute_batch(derived, execute=execute)
    assert calls == ["stories-0001", "topics-0001", "body-0001", "title-0001", "open-0001"]
    assert result["要"] == 1 and result["不要"] == 0
    assert rechecked == [[1]]
    assert result["subtitleRecheckStatus"] == "complete"
    rows = read_json(jobs.job_dir(derived) / "feishu-rows.json")["rows"]
    assert rows[0]["shortTitle"] == "明确分工"
    assert rows[0]["videoDescription"].splitlines()[0] == rows[0]["title"].split("｜", 1)[1]
    assert rows[0]["status"] == "待选" and rows[0]["productionProgress"] == "待老师选题"
    assert rows[0]["progressNote"] == (
        "AI结论：要；原因：目标受众能独立理解且获得执行办法；本轮仅选题审核，未启动制作。")
    assert review.load_report(derived)["items"][0]["sessionIds"][0] == "derived-body-0001"
    assert jobs.read_manifest(batch_id) == manifest


@pytest.mark.parametrize("replacement_level", ["weak", "medium"])
def test_body_first_weak_opening_still_reaches_reviewed_title_and_pending_selection(batch, monkeypatch, replacement_level):
    batch_id, directory = batch
    proposed = {**candidate(), "hook": {"startUtteranceIndex": 1, "endUtteranceIndex": 1,
                                       "reason": "旧提案推荐的原话高光"}}
    producer.run(batch_id, execute=lambda *_: receipt("producer", {"proposals": [proposed]}))
    jobs.update_manifest(batch_id, isolated_topics=dict(FIVE_DIMENSION_POLICY))
    lexicon = build_snapshot([("lex-1", "她", "Ta")])
    monkeypatch.setattr(titles, "load_publish_lexicon", lambda: lexicon)
    monkeypatch.setattr(config, "CORRECTION_LEXICON_BASE_TOKEN", "base-offline")
    monkeypatch.setattr(config, "CORRECTION_LEXICON_TABLE_ID", "table-offline")
    calls = []

    def execute(_, task, prompt, material):
        calls.append(task)
        if task.startswith("body-"):
            assert set(material) == {"body", "context", "account", "accountPositioning"}
            result = five_dimension_judgment(material)
            result["dimensions"]["accountFit"]["level"] = "strong"
        elif task.startswith("title-"):
            first = "她认为团队分工需要明确每位成员的执行责任"
            assert len(first) == 20
            retry = task.endswith("schema2-lexicon")
            if retry:
                assert "标题超过20字" in material["validationError"]
                assert material["publicationLength"] == {
                    "field": "标题", "actual": 21, "limit": 20,
                    "replacements": [{"from": "她", "to": "Ta"}],
                }
            result = {"proposals": [{"topicIndex": 1,
                "title": "团队分工先明确责任" if retry else first, "shortTitle": "明确分工",
                "formulaId": 61, "evidence": "团队分工", "reason": "标题对应原文的执行责任"}]}
        elif task.startswith("pick-hooks-"):
            assert material["bodyTakeaway"] == "明确执行责任"
            result = {"choices": [material["options"][0]["id"]], "reason": "尝试能引出分工问题的原话"}
        else:
            assert "body" not in material and "title" not in material
            if task == "open-0001":
                assert material["openingObservation"]["mode"] == "body_opening"
            result = judgment(material)
            result["level"] = replacement_level if task.startswith("pick-option-") else "weak"
        return receipt("body-first-" + task, result)

    report = review.run(batch_id, execute=execute)
    item, = report["items"]
    assert item["decision"] == "pass"
    assert item["bodyReview"]["dimensions"]["opening"]["level"] == "medium"
    assert item["openingAssessment"]["level"] == replacement_level
    assert (item["effectiveCandidate"]["hook"] is not None) == (replacement_level == "medium")
    assert item["effectiveCandidate"]["startUtteranceIndex"] == 0
    assert item["effectiveCandidate"]["endUtteranceIndex"] == 3
    assert "title-0001-schema2-lexicon" in calls
    assert not any(task.startswith("repair-") for task in calls)
    assert review.load_report(batch_id)["counts"] == {"pass": 1, "reject": 0, "needs_human": 0}
    action = workflow.next_action(batch_id)
    assert action["action"] == "command" and action["step"] == "titles"
    assert "apply" in action["command"]["argv"]
    titles.apply_proposals(batch_id)
    review.require_plan_review(batch_id)
    row, = read_json(directory / "feishu-rows.json")["rows"]
    assert row["status"] == "待选" and row["title"] == "D1｜团队分工先明确责任"
    assert "开头潜力中" in row["aiReviewOpinion"] and "实际开头" in row["aiReviewOpinion"]


@pytest.mark.parametrize("dimension, level", [
    ("audience", "weak"), ("opening", "weak"), ("sustained", "weak"),
    ("payoff", "weak"), ("accountFit", "unknown"),
])
def test_five_dimension_gate_skips_title_and_opening_for_failed_body(batch, dimension, level):
    batch_id, _ = batch
    generate(batch)
    jobs.update_manifest(batch_id, isolated_topics=dict(FIVE_DIMENSION_POLICY))

    def execute(_, task, prompt, material):
        assert task == "body-0001"
        result = five_dimension_judgment(material)
        result["dimensions"][dimension].update(level=level, reason="此项原话依据不足")
        return receipt(task, result)

    report = review.run(batch_id, execute=execute)
    item, = review.load_report(batch_id)["items"]
    assert item["decision"] == "reject" and not report["approvedCandidates"]
    assert "此项原话依据不足" in presentation(item, report, source())["aiReviewOpinion"]


@pytest.mark.parametrize("strong_count", [0, 1])
def test_five_dimension_gate_rejects_fewer_than_two_strong_before_production(batch, strong_count):
    batch_id, _ = batch
    generate(batch)
    jobs.update_manifest(batch_id, isolated_topics=dict(FIVE_DIMENSION_POLICY))
    calls = []

    def execute(_, task, prompt, material):
        calls.append(task)
        assert "其中至少2项为 strong" in prompt
        result = five_dimension_judgment(material)
        for index, key in enumerate(review.CORE_DIMENSIONS):
            result["dimensions"][key]["level"] = "strong" if index < strong_count else "medium"
        # The program must enforce the threshold even if the model says pass.
        result["decision"] = "pass"
        return receipt(task, result)

    report = review.run(batch_id, execute=execute)
    item, = review.load_report(batch_id)["items"]
    assert calls == ["body-0001"]
    assert item["decision"] == "reject" and not report["approvedCandidates"]
    assert f"仅有{strong_count}项为强" in presentation(item, report, source())["aiReviewOpinion"]


@pytest.mark.parametrize("strong_keys", [
    (left, right) for index, left in enumerate(review.CORE_DIMENSIONS)
    for right in review.CORE_DIMENSIONS[index + 1:]
])
def test_five_dimension_gate_accepts_any_two_strong(strong_keys):
    material = review.blind_material(candidate(), source())
    result = five_dimension_judgment(material)
    for key in review.CORE_DIMENSIONS:
        result["dimensions"][key]["level"] = "strong" if key in strong_keys else "medium"
    assert review._body_verdict(result, material["body"], five_dimensions=True) == "pass"


@pytest.mark.parametrize("field", ["complete", "faithful"])
def test_two_strong_do_not_replace_completeness_and_faithfulness(field):
    material = review.blind_material(candidate(), source())
    result = five_dimension_judgment(material)
    result[field] = False
    assert review._body_verdict(result, material["body"], five_dimensions=True) == "reject"


@pytest.mark.parametrize("dimension", review.CORE_DIMENSIONS)
@pytest.mark.parametrize("level", ["weak", "unknown"])
def test_four_strong_cannot_compensate_for_a_failed_dimension(dimension, level):
    material = review.blind_material(candidate(), source())
    result = five_dimension_judgment(material)
    for key in review.CORE_DIMENSIONS:
        result["dimensions"][key]["level"] = level if key == dimension else "strong"
    assert review._body_verdict(result, material["body"], five_dimensions=True) == "reject"


def test_review_rule_versions_preserve_historical_reports(batch):
    batch_id, directory = batch
    generate(batch)

    def execute(_, task, prompt, material):
        return receipt("versioned-" + task, judgment(material))

    report = review.run(batch_id, execute=execute)
    assert review.load_report(batch_id)["reviewRulesVersion"] == review.REVIEW_RULES_VERSION

    # Historical reports predate the version field and retain their old rules.
    report.pop("reviewRulesVersion")
    report["rulesFingerprint"] = review.LEGACY_RULES_FINGERPRINTS["standard"]
    write_json(directory / review.REPORT_JSON, report)
    assert review.load_report(batch_id)["counts"] == {"pass": 1, "reject": 0, "needs_human": 0}

    # Re-labeling a historical report cannot stand in for a new review.
    report["reviewRulesVersion"] = review.REVIEW_RULES_VERSION
    write_json(directory / review.REPORT_JSON, report)
    with pytest.raises(transport.IsolatedAgentError, match="审核报告过期"):
        review.load_report(batch_id)


@pytest.mark.parametrize("version", [2, 3])
def test_five_dimension_historical_report_keeps_all_medium_threshold(batch, version):
    batch_id, directory = batch
    generate(batch)
    jobs.update_manifest(batch_id, isolated_topics={**FIVE_DIMENSION_POLICY, "openingSearch": False})

    def execute(_, task, prompt, material):
        if task.startswith("body-"):
            result = five_dimension_judgment(material)
        elif task.startswith("title-"):
            result = {"proposals": [{"topicIndex": 1, "title": "团队分工先明确责任",
                "shortTitle": "明确分工", "formulaId": 61, "evidence": "团队分工",
                "reason": "标题对应原文的执行责任"}]}
        else:
            result = judgment(material)
        return receipt("versioned-five-" + task, result)

    report = review.run(batch_id, execute=execute)
    item, = report["items"]
    for key in review.CORE_DIMENSIONS:
        item["bodyReview"]["dimensions"][key]["level"] = "medium"
    item["review"] = review._body_presentation(item["bodyReview"], item["openingAssessment"],
                                               five_dimensions=True)
    fingerprints = (review.VERSION_TWO_RULES_FINGERPRINTS if version == 2
                    else review.VERSION_THREE_RULES_FINGERPRINTS)
    report.update(reviewRulesVersion=version, rulesFingerprint=fingerprints["fiveDimension"])
    write_json(directory / review.REPORT_JSON, report)
    assert review.load_report(batch_id)["counts"]["pass"] == 1
    report["reviewRulesVersion"] = review.REVIEW_RULES_VERSION
    write_json(directory / review.REPORT_JSON, report)
    with pytest.raises(transport.IsolatedAgentError, match="审核报告过期"):
        review.load_report(batch_id)
    report["rulesFingerprint"] = review.FIVE_DIMENSION_RULES_FP
    write_json(directory / review.REPORT_JSON, report)
    with pytest.raises(transport.IsolatedAgentError, match="审核决定不符合"):
        review.load_report(batch_id)


def test_binary_review_rejects_uncertain_quality_without_human_handoff():
    material = review.blind_material(candidate(), source())
    result = judgment(material, needsHuman=True)
    assert review.validate_result(result, material, binary=True) == "reject"
    result.update(repairable=True, repairInstruction="补入相邻定义后再重新审核")
    assert review.validate_result(result, material, binary=True) == "repair"


def test_source_evidence_v3_reports_keep_their_original_rules():
    policy = dict(producer.POLICY)
    assert review._rules_fingerprint(policy, version=3) == (
        "d9560b4ccc2eedecf6ab1b556eb856378033786527084892f9973d8be3e958b9")
    assert review._rules_fingerprint(policy, version=4) == review.EVIDENCE_FIRST_RULES_FP
    with pytest.raises(transport.IsolatedAgentError):
        review._rules_fingerprint(policy, version=2)


def test_evidence_review_repairs_cut_once_and_passes_without_five_scores(batch, monkeypatch):
    batch_id, directory = batch
    monkeypatch.setattr(titles, "load_publish_lexicon", lambda: build_snapshot([], fetched_at="test"))
    jobs.update_manifest(batch_id, isolated_topics={**producer.POLICY,
        "storyFirst": False, "openingSearch": False})
    generate(batch)
    calls = []

    def execute(_, task, prompt, material):
        calls.append(task)
        if task == "body-0001":
            assert "不评级" in prompt
            assert [row["index"] for row in material["context"]] == [4, 5, 6, 7]
            result = evidence_judgment(material, complete=False, decision="repair", repair={
                "startUtteranceIndex": 1, "endUtteranceIndex": 4,
                "keywords": ["团队分工", "成交方法"],
                "openingReason": "第二句开始说明怎么分工", "closingReason": "第五句交代执行责任",
                "completenessReason": "保留对象、具体办法和必要结尾", "reason": "去掉寒暄，补齐结尾"})
            result["evidence"][0]["index"] = 2
        elif task == "body-recut-0001":
            assert "只能返回pass或reject" in prompt
            assert [row["index"] for row in material["body"]] == [1, 2, 3, 4]
            result = evidence_judgment(material)
        elif task == "title-0001":
            result = {"proposals": [{"topicIndex": 1, "title": "团队分工先明确责任",
                "shortTitle": "明确分工", "formulaId": 61, "evidence": "团队分工",
                "reason": "标题对应原文的执行责任"}]}
        else:
            assert task == "open-0001"
            result = {**judgment(material), "level": "weak"}
        return receipt("evidence-" + task, result)

    report = review.run(batch_id, execute=execute)
    item, = review.load_report(batch_id)["items"]
    assert calls == ["body-0001", "body-recut-0001", "title-0001", "open-0001"]
    assert item["decision"] == "pass"
    assert "dimensions" not in item["bodyReview"]
    assert report["approvedCandidates"][0]["startUtteranceIndex"] == 1
    assert report["approvedCandidates"][0]["endUtteranceIndex"] == 4
    assert item["repairHistory"][0]["kind"] == "body_boundary"
    opinion = presentation(item, report, source())["aiReviewOpinion"]
    assert "已调整切口" in opinion and "初筛评级" not in opinion
    titles.apply_proposals(batch_id)
    row, = read_json(directory / "feishu-rows.json")["rows"]
    assert row["status"] == "待选" and row["uRange"] == "U0001 - U0004"

    item["repairHistory"][0]["afterRange"] = [0, 3]
    write_json(directory / review.REPORT_JSON, {**report, "items": [item]})
    with pytest.raises(transport.IsolatedAgentError, match="改切范围与审核记录不一致"):
        review.load_report(batch_id)


@pytest.mark.parametrize("missing", [{"hasPayoff": False}, {"audience": ""}, {"entryEvidence": None}])
def test_evidence_review_does_not_package_content_missing_core_evidence(batch, missing):
    batch_id, _ = batch
    jobs.update_manifest(batch_id, isolated_topics={**producer.POLICY, "storyFirst": False})
    generate(batch)

    def execute(_, task, _prompt, material):
        assert task == "body-0001"
        return receipt(task, evidence_judgment(material, decision="reject", **missing))

    review.run(batch_id, execute=execute)
    assert review.load_report(batch_id)["counts"] == {"pass": 0, "reject": 1, "needs_human": 0}


def test_evidence_review_presents_later_source_quote_for_opening_comparison(batch):
    batch_id, _ = batch
    jobs.update_manifest(batch_id, isolated_topics={**producer.POLICY, "storyFirst": False})
    generate(batch)

    def execute(_, task, _prompt, material):
        if task == "body-0001":
            result = evidence_judgment(material, entryEvidence={"index": 3, "quote": "成交方法"})
        elif task == "title-0001":
            result = {"proposals": [{"topicIndex": 1, "title": "团队分工先明确责任",
                "shortTitle": "明确分工", "formulaId": 61, "evidence": "团队分工", "reason": "标题对应执行责任"}]}
        elif task.startswith("pick-hooks-"):
            result = {"choices": [material["options"][0]["id"]], "reason": "用原话建立入口"}
        elif task == "pick-option-0001-01":
            assert material["opening"][0]["text"] == "成交方法"
            result = {**judgment(material), "evidence": [{"index": 3, "quote": "成交方法"}]}
        else:
            result = {**judgment(material), "level": "weak"}
        return receipt(task, result)

    review.run(batch_id, execute=execute)
    item, = review.load_report(batch_id)["items"]
    assert item["decision"] == "pass" and item["effectiveCandidate"]["hook"]["quote"] == "成交方法"


def test_body_first_invalid_title_only_holds_that_candidate(batch, monkeypatch):
    batch_id, directory = batch
    other = {**candidate(index=2, start=4, end=7), "coreViewpoint": "把成交方法落实到执行步骤"}
    producer.run(batch_id, execute=lambda *_: receipt("producer", {"proposals": [candidate(), other]}))
    jobs.update_manifest(batch_id, isolated_topics={**producer.POLICY, "evidenceFirstReview": False,
                                                        "openingSearch": False})
    lexicon = build_snapshot([("lex-1", "她", "Ta")])
    monkeypatch.setattr(titles, "load_publish_lexicon", lambda: lexicon)
    monkeypatch.setattr(config, "CORRECTION_LEXICON_BASE_TOKEN", "base-offline")
    monkeypatch.setattr(config, "CORRECTION_LEXICON_TABLE_ID", "table-offline")

    def execute(_, task, prompt, material):
        if task.startswith("body-"):
            result = {"complete": True, "faithful": True, "hasPayoff": True,
                      "takeaway": "她讲了明确执行责任的办法", "reason": "正文讲清团队分工应明确执行责任",
                      "evidence": [{"index": material["body"][0]["index"], "quote": "团队分工"}]}
        elif task.startswith("title-"):
            index = material["topicIndex"]
            assert material["publicationReplacements"] == [{"from": "她", "to": "Ta"}]
            result = {"proposals": [{"topicIndex": index,
                "title": "她认为团队分工需要明确每位成员的执行责任" if index == 1 else "分工先明确责任",
                "shortTitle": "明确分工", "formulaId": 61, "evidence": "团队分工",
                "reason": "标题对应原文的执行责任"}]}
        else:
            assert task == "open-0002"
            result = judgment(material)
        return receipt("review-" + task, result)

    report = review.run(batch_id, execute=execute)
    assert review.load_report(batch_id)["counts"] == {"pass": 1, "reject": 0, "needs_human": 1}
    first = report["items"][0]
    assert first["decision"] == "needs_human" and first["bodyReview"]["hasPayoff"]
    assert first["titleFailure"]["sessionIds"] == ["review-title-0001", "review-title-0001-schema2-lexicon"]
    action = workflow.next_action(batch_id)
    assert action["step"] == "review_exceptions" and action["command"]["background"] is True
    assert feishu.cmd_review_exceptions(batch_id) == 0
    row, = read_json(directory / "topic-review-display-rows.json")["rows"]
    assert row["aiReviewVerdict"] == "需人工判断" and "标题返工后" in row["aiReviewOpinion"]
    assert workflow.next_action(batch_id)["step"] == "titles"
    titles.apply_proposals(batch_id)
    review.require_plan_review(batch_id)
    assert [row["index"] for row in read_json(directory / "feishu-rows.json")["rows"]] == [2]


def test_two_review_workers_keep_order_and_unique_sessions(batch):
    import threading
    batch_id, _ = batch
    producer.run(batch_id, execute=lambda *_: receipt("parallel-producer", {
        "proposals": [candidate(), candidate(index=2, start=4, end=7)]}))
    barrier = threading.Barrier(2)

    def execute(_, task, instructions, material):
        if task.startswith("open-"):
            barrier.wait(timeout=5)
        return receipt("parallel-" + task, judgment(material))

    report = review.run(batch_id, execute=execute, workers=2)
    assert [item["topicIndex"] for item in report["items"]] == [1, 2]
    assert report["counts"]["pass"] == 2
    assert len({session for item in report["items"] for session in item["sessionIds"]}) == 4
    assert review.load_report(batch_id)["counts"]["pass"] == 2


def test_derived_schema_retry_preserves_failed_receipt_and_candidate_count(batch):
    batch_id, directory = batch
    manifest = jobs.read_manifest(batch_id)
    manifest["derivation"] = {"parentBatchId": "old-source"}
    write_json(directory / "manifest.json", manifest)
    calls = []

    def execute(_, task, instructions, material):
        calls.append(task)
        proposal = {**candidate(), "aiTags": []} if task == "topics-0001" else candidate()
        return receipt("schema-" + task, {"proposals": [proposal]})

    result = producer.run(batch_id, execute=execute)
    assert result["candidateCount"] == 1
    assert calls == ["topics-0001", "topics-0001-schema2-v2"]
    assert len(read_json(directory / producer.AUDIT_JSON)["generationSessionIds"]) == 2


def test_oversized_retry_sends_only_invalid_candidate_with_full_source(batch):
    batch_id, directory = batch
    calls = []
    first = {**candidate(), "selectionReason": "明确执行办法" * 5000}
    second = candidate(2, 4, 7)

    def execute(_, task, instructions, material):
        calls.append(task)
        if task == "topics-0001":
            return receipt(task, {"proposals": [first, {**second, "aiTags": []}]})
        assert task == "topics-0001-schema2-v2-item-2"
        assert len(material["source"]) == 8
        assert material["previousResult"]["proposals"] == [{**second, "aiTags": []}]
        assert material["validationErrors"][0]["position"] == 1
        assert transport.input_bytes(instructions, material) <= 24000
        return receipt(task, {"proposals": [second]})

    assert producer.run(batch_id, execute=execute)["candidateCount"] == 2
    assert read_json(directory / producer.AUDIT_JSON)["generationSessionIds"] == calls
    assert len(calls) == 2


@pytest.mark.parametrize("derived", [False, True])
def test_out_of_range_candidate_is_skipped_without_another_session(batch, derived):
    batch_id, directory = batch
    if derived:
        manifest = jobs.read_manifest(batch_id)
        manifest["derivation"] = {"parentBatchId": "old-source"}
        write_json(directory / "manifest.json", manifest)
    write_json(directory / "semantic-source.json", {"result": {"utterances": source(20)}})
    valid = candidate()
    short = candidate(index=2, start=4, end=6)
    long = candidate(index=3, end=19)

    def execute(_, task, instructions, material):
        assert task == "topics-0001"
        return receipt("duration-" + task, {"proposals": [valid, short, long]})

    result = producer.run(batch_id, execute=execute)
    assert result["candidateCount"] == 1
    assert read_json(directory / "topic-proposals.json")["proposals"] == [valid]
    rejections = read_json(directory / "generation-rejections.json")["items"]
    assert [item["candidate"] for item in rejections] == [short, long]
    assert all(item["decision"] == "不要" and item["sessionId"] == "duration-topics-0001"
               and item["constraint"] == "generation-duration" for item in rejections)
    assert read_json(directory / producer.AUDIT_JSON)["generationRejectionCount"] == 2


def test_filtered_candidate_is_not_sent_with_remaining_schema_repairs(batch):
    batch_id, directory = batch
    valid = candidate()
    short = candidate(index=2, start=4, end=6)
    bad_fields = {**candidate(index=3, start=4, end=7), "aiTags": []}

    def execute(_, task, instructions, material):
        if task == "topics-0001":
            return receipt("generated", {"proposals": [valid, short, bad_fields]})
        if task == "topics-0001-schema2-v2":
            assert material["previousResult"]["proposals"] == [valid, bad_fields]
            assert material["validationErrors"][0]["position"] == 2
            return receipt("schema-dropped-item", {"proposals": [valid]})
        assert task == "topics-0001-point-0003"
        assert material["originalCandidate"] == bad_fields
        return receipt("point-fixed", {"proposals": [candidate(index=3, start=4, end=7)]})

    assert producer.run(batch_id, execute=execute)["candidateCount"] == 2
    assert read_json(directory / "topic-proposals.json")["proposals"][0] == valid


def test_failed_point_repair_preserves_other_candidates(batch):
    batch_id, directory = batch
    good = candidate()
    bad = {**candidate(index=2, start=4, end=7), "aiTags": []}
    results = {
        "topics-0001": {"proposals": [good, bad]},
        "topics-0001-schema2-v2": {},
        "topics-0001-point-0002": {"proposals": [bad]},
    }
    action = workflow.next_action(batch_id)
    assert action["step"] == "isolated_topics" and action["command"]["background"] is True
    result = producer.run(batch_id, execute=lambda _, task, *args: receipt(task, results[task]))
    assert result["candidateCount"] == 1
    failure, = read_json(directory / "generation-rejections.json")["items"]
    assert failure["candidate"] == bad and failure["constraint"] == "generation-schema"
    action = workflow.next_action(batch_id)
    assert action["step"] == "topic_review" and action["command"]["background"] is True


def test_only_short_candidate_reports_no_topics_without_writing_rows(batch):
    batch_id, directory = batch
    assert workflow.next_action(batch_id)["step"] == "isolated_topics"

    def execute(_, task, instructions, material):
        assert task == "topics-0001"
        return receipt("only-short", {"proposals": [candidate(end=2)]})

    assert producer.run(batch_id, execute=execute)["candidateCount"] == 0
    assert workflow.next_action(batch_id)["step"] == "topic_review"
    review.run(batch_id, execute=execute)
    action = workflow.next_action(batch_id)
    assert action["action"] == "wait_human" and action["step"] == "no_topic_candidates"
    assert not (directory / "feishu-rows.json").exists()


def test_derived_run_with_no_eligible_candidates_skips_feishu(batch, monkeypatch):
    from pipeline import derived_topic_run as rerun

    batch_id, directory = batch
    manifest = jobs.read_manifest(batch_id)
    manifest["derivation"] = {"parentBatchId": "old-source", "productionDisabled": True}
    write_json(directory / "manifest.json", manifest)

    def unexpected_publish(*_):
        pytest.fail("零候选不应进入飞书写入")

    def execute(_, task, instructions, material, **kwargs):
        assert task == "topics-0001"
        return receipt("derived-only-short", {"proposals": [candidate(end=2)]})

    monkeypatch.setattr(rerun, "publish_rows", unexpected_publish)
    result = rerun.execute_batch(batch_id, publish=True, execute=execute)
    assert result["candidateCount"] == 0
    assert result["published"] is False


def test_binary_rejection_display_uses_frozen_opening_blocker_not_positive_summary():
    rows = source()
    material = review.blind_material(candidate(), rows)
    result = judgment(material, summary="要。正文完整且适合目标受众")
    result["dimensions"]["opening"] = {"level": "weak", "reason": "真实开头只说了半句，尚未显露继续理由",
        "evidence": [{"index": 0, "quote": "团队分工"}]}
    item = {"decision": "reject", "review": result, "repairHistory": []}
    display = presentation(item, {"binaryDecisions": True}, rows)
    assert "原因：本轮不要" in display["aiReviewOpinion"]
    assert "真实开头只说了半句" in display["aiReviewOpinion"]
    assert "原因：要。" not in display["aiReviewOpinion"]
    assert result["summary"] == "要。正文完整且适合目标受众"
    legacy = presentation(item, {}, rows)
    assert "原因：要。" in legacy["aiReviewOpinion"]
    result["dimensions"]["opening"]["level"] = "medium"
    result["needsHuman"] = True
    assert "原因：本轮不要" in presentation(item, {"binaryDecisions": True}, rows)["aiReviewOpinion"]


def test_binary_business_repair_can_explicitly_fail_without_technical_error(batch):
    batch_id, _ = batch
    generate(batch)
    def execute(_, task, instructions, material):
        if task.startswith("repair-"):
            return receipt("no-fix-" + task, {"proposals": [], "noCandidatesReason": "必要范围不足60秒，不能拼入无关句"})
        result = judgment(material)
        if "body" not in material:
            result["level"] = "weak"
        else:
            result.update(repairable=True, repairInstruction="将范围收窄为独立分点")
        return receipt("no-fix-" + task, result)
    report = review.run(batch_id, execute=execute, binary=True)
    assert report["counts"] == {"pass": 0, "reject": 1, "needs_human": 0}
    assert len(report["items"][0]["repairHistory"]) == 1
    assert report["items"][0]["repairHistory"][0]["unsuccessfulReason"]
    assert review.load_report(batch_id)["counts"]["reject"] == 1


@pytest.mark.parametrize("round_number", [1, 2])
def test_generated_review_is_blind_and_automatically_scheduled(batch, round_number):
    batch_id, directory = batch
    round_key = batch_id if round_number == 1 else f"{batch_id}__r0002"
    if round_number == 2:
        manifest = jobs.read_manifest(batch_id)
        orch = workflow._orchestration(manifest)
        orch["topicRound"] = {"number": round_number, "key": round_key}
        jobs.update_manifest(batch_id, orchestration=orch)
    assert workflow.next_action(batch_id)["step"] == "isolated_topics"
    def generate_for_round(_, task_id, prompt, material):
        assert task_id == ("topics-0001" if round_number == 1 else "topics-0001-r0002")
        return receipt("producer-" + task_id, {"proposals": [candidate()]})
    assert producer.run(batch_id, execute=generate_for_round)["topicRoundKey"] == round_key
    action = workflow.next_action(batch_id)
    assert action["action"] == "command" and action["step"] == "topic_review"
    inputs = []

    def execute(_, task_id, instructions, material):
        inputs.append(material)
        assert task_id.endswith("-r0002") == (round_number == 2)
        assert "completenessReason" not in json.dumps(material)
        assert "selectionReason" not in json.dumps(material)
        assert "coreViewpoint" not in material
        return receipt("session-" + task_id, judgment(material))

    report = review.run(batch_id, execute=execute)
    assert len(inputs) == 2
    assert "body" not in inputs[0] and "context" not in inputs[0]
    assert report["counts"] == {"pass": 1, "reject": 0, "needs_human": 0}
    assert workflow.next_action(batch_id)["step"] == "titles"
    assert review.load_report(batch_id)["approvedCandidates"][0]["topicIndex"] == 1


def test_reviewer_cannot_reuse_producer_session(batch):
    generate(batch)
    with pytest.raises(transport.IsolatedAgentError, match="复用了会话"):
        review.run(batch[0], execute=lambda _, task, prompt, material:
                   receipt("producer-1", judgment(material)))
    assert not (batch[1] / review.REPORT_JSON).exists()


def test_unknown_core_dimension_is_not_automatically_passed(batch):
    generate(batch)

    def execute(_, task, prompt, material):
        result = judgment(material)
        if "body" not in material:
            result.update({"level": "unknown", "reason": "实际开头指代不清", "evidence": []})
        return receipt("session-" + task, result)

    report = review.run(batch[0], execute=execute)
    assert report["counts"]["needs_human"] == 1
    action = workflow.next_action(batch[0])
    assert action["step"] == "review_exceptions"
    assert feishu.cmd_review_exceptions(batch[0]) == 0
    action = workflow.next_action(batch[0])
    assert action["action"] == "wait_human" and action["step"] == "topic_review_exception"
    with pytest.raises(SystemExit, match="没有独立审核通过"):
        titles.prepare_task(batch[0])
    with pytest.raises(SystemExit, match="没有独立审核通过"):
        titles.apply_proposals(batch[0])


def test_fabricated_evidence_is_rejected(batch):
    generate(batch)

    def execute(_, task, prompt, material):
        result = judgment(material)
        if "body" in material:
            result["dimensions"]["payoff"]["evidence"] = [{"index": 0, "quote": "原文没有这句话"}]
        return receipt("session-" + task, result)

    with pytest.raises(transport.IsolatedAgentError, match="原文连续引语"):
        review.run(batch[0], execute=execute)


def test_body_cannot_upgrade_weak_opening_or_predict_interaction(batch):
    generate(batch)

    def execute(_, task, prompt, material):
        result = judgment(material)
        if "body" not in material:
            result.update({"level": "weak", "reason": "开头没有显露观众的继续理由"})
        return receipt("session-" + task, result)

    report = review.run(batch[0], execute=execute)
    result = report["items"][0]["review"]
    assert report["items"][0]["decision"] == "reject"
    assert result["dimensions"]["opening"]["level"] == "weak"
    assert all(result["dimensions"][name]["level"] == "unknown" for name in review.INTERACTIONS)


def test_interaction_and_commercial_unknowns_do_not_require_every_metric_to_be_strong(batch):
    generate(batch)

    def execute(_, task, prompt, material):
        result = judgment(material)
        if "body" in material:
            for name in (*review.INTERACTIONS, "commercialValue"):
                result["dimensions"][name] = {"level": "unknown", "reason": "没有足够信息预测此项", "evidence": []}
        return receipt("session-" + task, result)

    report = review.run(batch[0], execute=execute)
    assert report["counts"]["pass"] == 1


def test_repair_and_rereview_use_new_sessions_and_stop_after_one_round(batch):
    generate(batch)
    calls = []

    def execute(_, task, prompt, material):
        calls.append(task)
        if task.startswith("repair-"):
            return receipt("repairer-1", {"proposals": [candidate(end=4)]})
        if "body" not in material:
            return receipt("session-" + task, judgment(material))
        if task.startswith("rereview-"):
            return receipt("reviewer-2", judgment(material))
        return receipt("reviewer-1", judgment(material, complete=False, repairable=True,
            repairInstruction="把连续的下一句结论纳入片段"))

    report = review.run(batch[0], execute=execute)
    assert calls == ["open-0001", "review-0001", "repair-0001", "reopen-0001", "rereview-0001"]
    assert report["approvedCandidates"][0]["endUtteranceIndex"] == 4
    assert len(report["items"][0]["sessionIds"]) == 5
    rendered = presentation(report["items"][0], report, source())
    assert rendered["aiReviewVerdict"] == "修复后通过"
    assert "把连续的下一句结论纳入片段" in rendered["aiReviewOpinion"]
    assert "[00:00:00] 团队分工" in rendered["aiReviewOpinion"]


def test_schema_retry_retains_real_overlap_reason_when_repair_body_is_unchanged(batch):
    batch_id, _ = batch
    original = {**candidate(), "overlapReason": "完整故事包含背景和方法，独立分点聚焦执行责任，观看价值不同"}
    producer.run(batch_id, execute=lambda *_: receipt("overlap-producer", {"proposals": [original]}))
    calls = []
    def execute(_, task, prompt, material):
        calls.append(task)
        if task.startswith("repair-"):
            proposal = {**original, "overlapReason": "无前序候选。"}
            if task == "repair-0001":
                proposal["keywords"] = ["原文没有的关键词", "成交方法"]
            return receipt("overlap-" + task, {"proposals": [proposal]})
        result = judgment(material)
        if task == "review-0001":
            result.update(complete=False, repairable=True, repairInstruction="保留正文范围，重新确认独立表达的对象和收束")
        return receipt("overlap-" + task, result)
    report = review.run(batch_id, execute=execute, binary=True)
    assert "repair-0001-schema2" in calls
    item = report["items"][0]
    assert item["decision"] == "pass"
    assert item["effectiveCandidate"]["overlapReason"] == original["overlapReason"]
    assert item["repairHistory"][0]["overlapReasonSource"] == "original_candidate_same_range"
    assert review.load_report(batch_id)["counts"]["pass"] == 1


def test_no_overlap_placeholder_still_cannot_bypass_real_overlap_requirement():
    rows = source()
    first = candidate(end=4)
    second = {**candidate(index=2, start=1, end=5), "coreViewpoint": "独立成交分点也需要明确责任", "overlapReason": "无前序候选。"}
    with pytest.raises(topics.TopicProposalError, match="填写 overlapReason"):
        topics.validate_topic_payload({"batchId": "b1", "sourceFingerprint": topics.source_fingerprint(rows),
            "proposals": [first, second]}, rows, batch_id="b1", fingerprint=topics.source_fingerprint(rows))


@pytest.mark.parametrize("keep_new", [True, False])
def test_repaired_overlap_gets_independent_comparison_and_audited_binary_result(batch, keep_new):
    batch_id, directory = batch
    second = {**candidate(index=2, start=4, end=7), "coreViewpoint": "独立成交分点也需要明确责任"}
    producer.run(batch_id, execute=lambda *_: receipt("post-producer", {"proposals": [candidate(), second]}))
    calls = []
    def execute(_, task, prompt, material):
        calls.append(task)
        if task.startswith("repair-"):
            result = {"proposals": [{**second, "topicIndex": 1, "startUtteranceIndex": 1, "endUtteranceIndex": 4}]}
        elif task.startswith("postmerge-"):
            assert "review" not in material and "selectionReason" not in json.dumps(material)
            result = {"keepNew": keep_new, "reason": "整体与独立执行分点提供不同的观看收获" if keep_new else
                      "两条都只说明明确执行责任，观看收获重复",
                      "evidence": [{"index": 1, "quote": "团队分工"}]}
        else:
            result = judgment(material)
            if task == "review-0002":
                result.update(complete=False, repairable=True, repairInstruction="补入之前的连续上下文后保留执行结论")
        return receipt("post-" + task, result)
    report = review.run(batch_id, execute=execute, binary=True)
    assert "postmerge-0002-0001" in calls
    assert report["counts"]["pass"] == (2 if keep_new else 1)
    assert report["counts"]["reject"] == (0 if keep_new else 1)
    assert report["counts"]["needs_human"] == 0
    assert review.load_report(batch_id)["counts"] == report["counts"]
    item = report["items"][1]
    if keep_new:
        assert "与D1" in item["effectiveCandidate"]["overlapReason"]
    else:
        assert item["deduplication"]["duplicateOf"] == 1
        assert item["review"]["complete"] is True
        from pipeline.review_presentation import brief_rejection_reason
        assert "与D1重复" in brief_rejection_reason(item)
        assert "与D1重复" in presentation(item, report, source())["aiReviewOpinion"]
        report["items"][1]["deduplication"]["duplicateOf"] = 999
        write_json(directory / review.REPORT_JSON, report)
        with pytest.raises(transport.IsolatedAgentError, match="去重"):
            review.load_report(batch_id)


def test_identical_body_after_repair_is_rejected_without_another_model_call(batch):
    batch_id, _ = batch
    second = {**candidate(index=2, start=2, end=5), "coreViewpoint": "独立成交分点需要明确责任"}
    producer.run(batch_id, execute=lambda *_: receipt("exact-producer", {"proposals": [candidate(), second]}))
    def execute(_, task, prompt, material):
        assert not task.startswith("postmerge-")
        if task.startswith("repair-"):
            result = {"proposals": [{**second, "topicIndex": 1, "startUtteranceIndex": 0, "endUtteranceIndex": 3}]}
        else:
            result = judgment(material)
            if task == "review-0002":
                result.update(complete=False, repairable=True, repairInstruction="补足原话中的对象与结论，保留相邻连续上下文")
        return receipt("exact-" + task, result)
    report = review.run(batch_id, execute=execute, binary=True)
    assert report["counts"] == {"pass": 1, "reject": 1, "needs_human": 0}
    assert report["items"][1]["deduplication"]["kind"] == "exact_range"
    assert review.load_report(batch_id)["counts"] == report["counts"]


def test_input_change_invalidates_review(batch):
    generate(batch)
    review.run(batch[0], execute=lambda _, task, prompt, material: receipt("session-" + task, judgment(material)))
    path = batch[1] / topics.CANDIDATES_JSON
    payload = read_json(path)
    payload["candidates"][0]["endUtteranceIndex"] = 4
    write_json(path, payload)
    with pytest.raises(transport.IsolatedAgentError, match="指纹不匹配"):
        review.load_report(batch[0])


def test_one_hundred_candidates_are_reviewed_in_bounded_independent_tasks(batch):
    batch_id, directory = batch
    rows = source(400)
    write_json(directory / "semantic-source.json", {"result": {"utterances": rows}})
    task = topics.prepare_task(batch_id)
    proposals = [candidate(index=i + 1, start=4 * i, end=4 * i + 3) for i in range(100)]
    write_json(directory / topics.PROPOSALS_JSON, {"batchId": batch_id,
        "sourceFingerprint": task["sourceFingerprint"], "proposals": proposals})
    checked = topics.apply_proposals(batch_id)["candidates"]
    write_json(directory / producer.AUDIT_JSON, {"batchId": batch_id,
        "sourceFingerprint": task["sourceFingerprint"], "candidatesFingerprint": transport.fingerprint(checked),
        "generationSessionIds": ["producer-1"]})
    calls = []

    def execute(_, task_id, prompt, material):
        calls.append(task_id)
        if "body" in material:
            assert len(material["body"]) == 4
            assert len(material["context"]) <= 6
        return receipt("session-" + task_id, judgment(material))

    report = review.run(batch_id, execute=execute)
    assert len(calls) == len(set(calls)) == 200
    assert report["counts"]["pass"] == 100
    assert len(review.load_report(batch_id)["approvedCandidates"]) == 100


def test_interrupted_review_does_not_advance_or_create_partial_pass_report(batch):
    generate(batch)

    def execute(*_):
        raise transport.IsolatedAgentError("simulated timeout")

    with pytest.raises(transport.IsolatedAgentError, match="timeout"):
        review.run(batch[0], execute=execute)
    assert jobs.read_manifest(batch[0])["stage"] == "topic_candidates"
    assert not (batch[1] / review.REPORT_JSON).exists()
    assert workflow.next_action(batch[0])["step"] == "topic_review"


def test_mother_subtitle_failure_is_identified_before_topic_generation(batch, monkeypatch):
    from pipeline import subtitle_adjudication

    def fail(*args, **kwargs):
        raise transport.IsolatedAgentError("subtitle-mother-test Hermes 模型请求超时")

    monkeypatch.setattr(subtitle_adjudication, "prepare_job", fail)
    with pytest.raises(transport.IsolatedAgentError, match="母片字幕裁决失败：subtitle-mother-test"):
        producer.run(batch[0])
    assert jobs.read_manifest(batch[0])["stage"] == "corrected"
    assert not (batch[1] / producer.AUDIT_JSON).exists()


def test_reviewed_plan_push_and_freeze_need_no_human_selection(batch, monkeypatch):
    batch_id, directory = batch
    generate(batch)
    review.run(batch_id, execute=lambda _, task, prompt, material: receipt("session-" + task, judgment(material)))
    lexicon = build_snapshot([], fetched_at="test")
    monkeypatch.setattr(titles, "load_publish_lexicon", lambda: lexicon)
    monkeypatch.setattr(titles, "record_job_policy_report", lambda *_, **__: {})
    titles.prepare_task(batch_id)
    payload = read_json(directory / titles.PROPOSALS_JSON)
    payload["proposals"] = [{"topicIndex": 1, "title": "团队分工的执行关键", "shortTitle": "团队执行关键",
        "formulaId": 7, "evidence": "团队分工", "reason": "正文指出团队分工落实到执行责任的关键",
        "titlePlan": method_plan("团队分工")}]
    write_json(directory / titles.PROPOSALS_JSON, payload)
    titles.apply_proposals(batch_id)
    review.require_plan_review(batch_id)
    assert workflow.next_action(batch_id)["step"] == "push_feishu"
    rows = read_json(directory / "feishu-rows.json")["rows"]
    assert rows[0]["status"] == "选中"
    assert rows[0]["aiReviewVerdict"] == "通过"
    assert "AI结论：要；原因：目标受众能独立理解且获得执行办法" in rows[0]["progressNote"]
    fields = feishu._record_fields(rows[0], batch_id)
    assert all(label in fields for label in ROW_FIELDS.values())
    assert "依据：" in fields["AI审核意见"]
    jobs.update_manifest(batch_id, stage="awaiting_selection")
    action = workflow.next_action(batch_id)
    assert action["action"] == "command" and action["step"] == "auto_selection"
    workflow.signal(batch_id, "selection_done", "isolated-review-auto-selection")
    assert jobs.read_manifest(batch_id)["orchestration"]["selectedIndexes"] == [1]
    assert workflow.next_action(batch_id)["waitingFor"] == "human_editor"
    rows[0]["highlightContent"] = "换成未审核的开头"
    write_json(directory / "feishu-rows.json", {"rows": rows})
    with pytest.raises(transport.IsolatedAgentError, match="审核版本不一致"):
        review.require_plan_review(batch_id)


def test_legacy_job_is_not_opted_into_new_execution(batch):
    batch_id, _ = batch
    jobs.update_manifest(batch_id, isolated_topics=None)
    assert workflow.next_action(batch_id)["step"] == "topics"


@pytest.mark.parametrize('early_confirmation', [False, True])
def test_human_review_waits_after_automatic_pending_subtitle_check(batch, monkeypatch, early_confirmation):
    from types import SimpleNamespace
    from pipeline import subtitle_recheck as recheck
    batch_id, directory = batch
    policy = {**jobs.read_manifest(batch_id)['isolatedTopics'], 'humanTopicReview': True}
    jobs.update_manifest(batch_id, isolated_topics=policy, subtitle_recheck=dict(recheck.POLICY))
    generate(batch)
    review.run(batch_id, execute=lambda _, task, prompt, material: receipt('new-' + task, judgment(material)))
    lexicon = build_snapshot([], fetched_at='test')
    monkeypatch.setattr(titles, 'load_publish_lexicon', lambda: lexicon)
    monkeypatch.setattr(titles, 'record_job_policy_report', lambda *_, **__: {})
    titles.prepare_task(batch_id)
    payload = read_json(directory / titles.PROPOSALS_JSON)
    payload['proposals'] = [{'topicIndex': 1, 'title': '团队分工的执行关键', 'shortTitle': '团队执行关键',
        'formulaId': 7, 'evidence': '团队分工', 'reason': '正文指出团队分工落实到执行责任的关键',
        'titlePlan': method_plan('团队分工')}]
    write_json(directory / titles.PROPOSALS_JSON, payload)
    titles.apply_proposals(batch_id)
    review.require_plan_review(batch_id)
    rows = read_json(directory / 'feishu-rows.json')['rows']
    assert rows[0]['status'] == '待选'
    assert rows[0]['productionProgress'] == '待老师选题'
    jobs.update_manifest(batch_id, stage='awaiting_selection')
    assert workflow.next_action(batch_id)['step'] == 'subtitle_recheck'
    assert not jobs.read_manifest(batch_id)['orchestration'].get('selectedIndexes')
    if early_confirmation:
        rows[0]['status'] = '选中'
        write_json(directory / 'feishu-rows.json', {'batchId': batch_id, 'rows': rows})
        deferred = workflow.signal(batch_id, 'selection_done', 'human-done')
        assert deferred['deferred']
        assert not jobs.read_manifest(batch_id)['orchestration'].get('selectedIndexes')
    class Recognizer:
        configuration = {'backend': 'offline-independent-asr'}
        def __call__(self, source, output, start, end):
            return [{'startMs': start + 1, 'endMs': end - 1, 'text': '团队分工需要明确责任'}]
    def compare(_, task, prompt, material):
        return receipt('subtitle-' + task, {'reviewedIndexes': [part['index'] for part in material['original']], 'issues': []})
    recheck.run(batch_id, recognizer=Recognizer(), execute=compare, lexicon_client=SimpleNamespace(fetch=lambda: lexicon))
    action = workflow.next_action(batch_id)
    if early_confirmation:
        assert action['step'] == 'complete_human_selection'
        assert 'human-done' in action['command']['argv']
    else:
        assert action['step'] == 'teacher_selection' and action['waitingFor'] == 'teacher'
        rows = read_json(directory / 'feishu-rows.json')['rows']
        assert rows[0]['status'] == '待选'
        rows[0]['status'] = '选中'
        write_json(directory / 'feishu-rows.json', {'batchId': batch_id, 'rows': rows})
    workflow.signal(batch_id, 'selection_done', 'human-done')
    manifest = jobs.read_manifest(batch_id)
    assert manifest['orchestration']['selectedIndexes'] == [1]
    assert not manifest['orchestration'].get('pendingSelectionSignal')
    assert recheck.artifact_is_current(batch_id)
    assert workflow.next_action(batch_id)['waitingFor'] == 'human_editor'


def test_unsupported_isolated_policy_cannot_fall_back_to_self_review(batch):
    jobs.update_manifest(batch[0], isolated_topics={"version": 999, "enabled": True})
    with pytest.raises(transport.IsolatedAgentError, match="禁止回退"):
        workflow.next_action(batch[0])


def test_only_new_ingest_snapshots_enabled_policy(tmp_path, monkeypatch):
    monkeypatch.setattr(jobs, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(jobs, "SOURCE_MANIFEST", tmp_path / "sources.json")
    monkeypatch.setattr(config, "FEISHU_TABLE_ID", "tbl_offline_test")
    monkeypatch.setattr(config, "FEISHU_CHEN_ANYI_TABLE_ID", "tbl_offline_test")
    monkeypatch.setenv("LIVECLIP_ISOLATED_TOPICS_ENABLED", "true")
    media = tmp_path / "ingest.mp4"
    media.write_bytes(b"source")
    result = workflow.ingest(str(media))
    manifest = jobs.read_manifest(result["batchId"])
    assert producer.enabled(manifest)
    assert producer.evidence_first_review(manifest["isolatedTopics"])
    assert not producer.five_dimension_review(manifest["isolatedTopics"])
    from pipeline.review_draft import enabled as draft_enabled
    from pipeline.formal_v2 import enabled as v2_enabled
    assert v2_enabled(manifest)
    assert not draft_enabled(manifest)  # V2 uses its version contract, not the legacy sidecar flag.


def test_review_schema_is_additive_and_idempotent(monkeypatch):
    remote = [{"field_name": "人工状态", "type": 3}]
    writes = []

    def api(method, path, body=None):
        if method == "GET":
            return {"items": list(remote)}
        assert method == "POST" and path.endswith("/fields")
        writes.append(body)
        remote.append(body)
        return body

    monkeypatch.setattr(feishu, "_api", api)
    assert len(feishu.ensure_ai_review_fields("base", "table")) == 2
    assert len(writes) == 2
    assert feishu.ensure_ai_review_fields("base", "table") == []
    assert len(writes) == 2
    remote[-1] = {"field_name": "AI审核意见", "type": 2}
    with pytest.raises(feishu.FeishuError, match="字段类型不符"):
        feishu.ensure_ai_review_fields("base", "table")
    assert len(writes) == 2


@pytest.mark.parametrize("uncertain", [False, True])
def test_nonproduction_reviews_are_visible_and_retry_preserves_human_text(batch, monkeypatch, uncertain):
    generate(batch)

    def execute(_, task, prompt, material):
        result = judgment(material)
        if "body" in material:
            result.update({"needsHuman": uncertain, "summary": "这段需要人工确认被省略的前提"})
            if not uncertain:
                result["dimensions"]["payoff"].update(level="weak", reason="没有讲清可带走的收获")
        return receipt("session-" + task, result)

    review.run(batch[0], execute=execute)
    monkeypatch.setattr(config, "feishu_configured", lambda: True)
    remote = {}
    write_calls = []
    timed_out = False

    def api(method, path, body=None):
        nonlocal timed_out
        if method == "GET" and "/fields" in path:
            return {"items": [*REVIEW_FIELDS, {"field_name": "适用账号", "type": 3},
                              {"field_name": "状态", "type": 3,
                               "property": {"options": [{"name": "AI弃选"}]}}]}
        if method == "GET" and "/records" in path:
            query = parse_qs(urlsplit(path).query)
            assert query["filter"] == [f'CurrentValue.[批次] = "{batch[0]}"']
            if remote and not timed_out:
                timed_out = True
                raise feishu.FeishuError("请求超时")
            return {"items": [{"record_id": key, "fields": value} for key, value in remote.items()]}
        write_calls.append((method, path, body))
        if path.endswith("batch_create"):
            for record in body["records"]:
                remote[f"rec{len(remote) + 1}"] = dict(record["fields"])
            return {}
        if path.endswith("batch_update"):
            for record in body["records"]:
                assert set(record["fields"]) <= set(ROW_FIELDS.values()) | {"状态"}
                remote[record["record_id"]].update(record["fields"])
            return {}
        raise AssertionError(path)

    monkeypatch.setattr(feishu, "_api", api)
    with pytest.raises(feishu.FeishuError, match="写后回读失败"):
        feishu.cmd_review_exceptions(batch[0])
    assert len(remote) == 1
    assert not (batch[1] / feishu.REVIEW_EXCEPTION_AUDIT).exists()
    assert feishu.cmd_review_exceptions(batch[0]) == 0
    assert remote["rec1"]["AI审核结论"] == ("需人工判断" if uncertain else "淘汰")
    assert remote["rec1"]["状态"] == ("待选" if uncertain else "AI弃选")
    assert remote["rec1"]["适用账号"] == "商学院商业号"
    assert feishu.fetch_remote_rows(batch[0])[0]["account"] == ["商学院商业号"]
    assert ("前提" if uncertain else "收获") in remote["rec1"]["AI审核意见"]
    assert "关注动机" in remote["rec1"]["AI审核意见"]
    remote["rec1"]["标题"] = "老师修改的标题"
    remote["rec1"]["内容"] = "老师修改的内容"
    remote["rec1"]["状态"] = "弃选"
    assert feishu.cmd_review_exceptions(batch[0]) == 0
    assert len(remote) == 1
    assert sum(path.endswith("batch_create") for _, path, _ in write_calls) == 1
    assert remote["rec1"]["标题"] == "老师修改的标题"
    assert remote["rec1"]["内容"] == "老师修改的内容"
    assert remote["rec1"]["状态"] == ("弃选" if uncertain else "AI弃选")


@pytest.mark.parametrize('status', ['待选', '选中', '弃选'])
def test_derived_rejection_updates_existing_status_and_is_idempotent(tmp_path, monkeypatch, status):
    from pipeline import derived_topic_run as rerun
    row = {'index': 1, 'title': '工作名称', 'shortTitle': '', 'content': '原文',
           'account': ['商学院商业号'], 'source': 'source', 'uRange': 'U0000 - U0001',
           'status': 'AI弃选', 'highlightContent': '无高光', 'productionProgress': '未选中·不制作',
           'progressNote': '正文审核淘汰', 'aiReviewVerdict': '淘汰', 'aiReviewOpinion': '观看收获弱'}
    remote = {**copy.deepcopy(row), 'recordId': 'rec1', 'status': status}
    monkeypatch.setattr(rerun, 'job_dir', lambda _: tmp_path)
    monkeypatch.setattr(rerun, 'read_manifest', lambda _: {})
    monkeypatch.setattr(feishu, '_target', lambda _: ('base', 'table', {}))
    schema = [*REVIEW_FIELDS, {'field_name': '适用账号', 'type': 3},
              {'field_name': '状态', 'type': 3, 'property': {'options': [{'name': 'AI弃选'}]}}]
    monkeypatch.setattr(feishu, '_selection_fields', lambda *args: iter(schema))
    monkeypatch.setattr(feishu, 'fetch_remote_rows', lambda _: [copy.deepcopy(remote)])
    monkeypatch.setattr(feishu, '_record_fields', lambda *args, **kwargs: {})
    monkeypatch.setattr(feishu, '_table_url', lambda _: 'table-url')
    writes = []
    def update(records, batch_id):
        writes.extend(records)
        for record in records:
            fields = record['fields']
            remote.update(status=fields['状态'], aiReviewVerdict=fields['AI审核结论'],
                          aiReviewOpinion=fields['AI审核意见'], progressNote=fields[feishu.COL_PROGRESS_NOTE])
    monkeypatch.setattr(feishu, '_batch_update_for_job', update)
    rerun.publish_rows('batch', [row], {'items': []})
    assert remote['status'] == 'AI弃选' and len(writes) == 1
    rerun.publish_rows('batch', [row], {'items': []})
    assert len(writes) == 1


def test_feishu_batch_filter_is_preserved_across_encoded_pages(monkeypatch):
    key = "batch__r0002_topic-round"
    cursor = "page+/="
    queries = []
    monkeypatch.setattr(feishu, "_target", lambda _: ("base", "table", {"name": "老师"}))

    def api(method, path):
        assert method == "GET"
        query = parse_qs(urlsplit(path).query)
        queries.append(query)
        if "page_token" not in query:
            return {"items": [
                {"record_id": "r1", "fields": {"批次": [{"text": key}], "序号": 1, "IP老师": "老师"}},
                {"record_id": "other", "fields": {"批次": "other", "序号": 1, "IP老师": "另一位老师"}},
            ], "has_more": True, "page_token": cursor}
        return {"items": [
            {"record_id": "r2", "fields": {"批次": key, "序号": 2, "IP老师": "老师"}},
        ], "has_more": False}

    monkeypatch.setattr(feishu, "_api", api)
    rows = feishu.fetch_remote_rows("batch", record_key=key)
    assert [row["recordId"] for row in rows] == ["r1", "r2"]
    expected = {"filter": [f'CurrentValue.[批次] = "{key}"'], "page_size": ["100"]}
    assert queries == [expected, {**expected, "page_token": [cursor]}]


def test_feishu_incomplete_page_cannot_be_treated_as_empty_batch(monkeypatch):
    monkeypatch.setattr(feishu, "_target", lambda _: ("base", "table", {}))
    monkeypatch.setattr(feishu, "_api", lambda *args: {"items": [], "has_more": True})
    with pytest.raises(feishu.FeishuError, match="缺少下一页标记"):
        feishu.fetch_remote_rows(record_key="batch")


def test_freeze_keeps_uncertain_review_visible_instead_of_discarding_it(monkeypatch):
    monkeypatch.setattr(feishu, "read_manifest", lambda *a: {"batchId": "batch", "orchestration": {}})
    before = [
        {"index": 1, "recordId": "r1", "status": "选中", "aiReviewVerdict": "通过"},
        {"index": 2, "recordId": "r2", "status": "待选", "aiReviewVerdict": "需人工判断"},
    ]
    after = [{**before[0], "productionProgress": "待真人剪辑审字幕"},
             {**before[1], "productionProgress": "需人工处理"}]
    reads, updates = [], []

    def fetch(_):
        reads.append(True)
        return before if len(reads) == 1 else after

    monkeypatch.setattr(feishu, "fetch_remote_rows", fetch)
    monkeypatch.setattr(feishu, "batch_update_record_fields", lambda value: updates.extend(value))
    assert feishu.freeze_selection("batch") == [1]
    assert "状态" not in updates[1]["fields"]
    assert updates[1]["fields"]["制作进度"] == "需人工处理"


def test_task_rejects_oversize_input_before_starting_process(tmp_path):
    with pytest.raises(transport.IsolatedAgentError, match="输入超过"):
        transport.run_task(tmp_path, "review-1", "规则", {"text": "长" * 100}, max_input_bytes=30)


def test_running_task_cannot_be_submitted_twice(tmp_path):
    folder = tmp_path / "isolated-tasks"
    folder.mkdir()
    (folder / "review-1.lock").write_text("running", encoding="utf-8")
    with pytest.raises(transport.IsolatedAgentError, match="不能重复提交"):
        transport.run_task(tmp_path, "review-1", "规则", {"body": "原文"})


@pytest.fixture
def offline_hermes(tmp_path, monkeypatch):
    # A small local Hermes-compatible fixture exercises the real subprocess worker,
    # including isolation flags and JSON stdout; it does not call an external model.
    repo = tmp_path / "hermes"
    for name in ("hermes_cli", "agent"):
        (repo / name).mkdir(parents=True)
        (repo / name / "__init__.py").write_text("", encoding="utf-8")
    (repo / "hermes_cli" / "env_loader.py").write_text("def load_hermes_dotenv(): pass\n", encoding="utf-8")
    (repo / "hermes_cli" / "runtime_provider.py").write_text(
        "def _get_model_config(): return {'default': 'offline-fixture'}\n"
        "def resolve_runtime_provider(**kw): return {'provider': 'offline'}\n", encoding="utf-8")
    (repo / "agent" / "delegation_context.py").write_text(
        "from contextlib import nullcontext\ndef delegated_child_context(): return nullcontext()\n", encoding="utf-8")
    (repo / "run_agent.py").write_text('''import json
import os
from pathlib import Path
class AIAgent:
    def __init__(self, **kw):
        assert kw['enabled_toolsets'] == []
        assert kw['skip_context_files'] and kw['skip_memory'] and kw['skip_background_review']
        assert kw['prefill_messages'] is None and kw['parent_session_id'] is None
        self.session_id = kw['session_id']
        self.tools = []
    def run_conversation(self, user_message, conversation_history):
        assert conversation_history is None
        print('framework noise must not corrupt the protocol')
        failure = os.getenv('LIVECLIP_TEST_PROVIDER_FAILURE')
        if failure and failure.endswith('_once'):
            marker = Path(__file__).with_name('first-attempt')
            if marker.exists():
                failure = None
            else:
                marker.touch()
        if failure:
            return {'failed': True, 'failure_reason': failure.removesuffix('_once').removesuffix('_no_retry'),
                    'failure_retryable': not failure.endswith('_no_retry'),
                    'error': 'SENSITIVE_PROVIDER_DETAILS'}
        return {'final_response': json.dumps({'received': json.loads(user_message)})}
''', encoding="utf-8")
    monkeypatch.setenv("LIVECLIP_HERMES_REPO", str(repo))
    monkeypatch.setenv("LIVECLIP_HERMES_PYTHON", sys.executable)


def test_worker_process_transport_is_fresh_and_resumable(tmp_path, offline_hermes):
    first = transport.run_task(tmp_path, "review-1", "规则", {"body": "原文"})
    assert first["result"]["received"] == {"body": "原文"}
    cached = transport.run_task(tmp_path, "review-1", "规则", {"body": "原文"})
    assert cached == first
    second = transport.run_task(tmp_path, "review-2", "规则", {"body": "原文"})
    assert second["sessionId"] != first["sessionId"] and second["pid"] != first["pid"]
    changed = transport.run_task(tmp_path, "review-1", "新规则", {"body": "原文"})
    assert changed["sessionId"] != first["sessionId"]


@pytest.mark.parametrize("persistent", [False, True])
def test_worker_timeout_retries_once_under_same_lock(
        tmp_path, monkeypatch, offline_hermes, persistent):
    real_run = transport.subprocess.run
    sessions, lock_tokens, delays = [], [], []
    folder = tmp_path / "isolated-tasks"

    def run(*args, **kwargs):
        request = json.loads(kwargs["input"])
        sessions.append(request["sessionId"])
        lock_tokens.append(read_json(folder / "subtitle-mother-test.lock")["token"])
        if persistent or len(sessions) == 1:
            raise transport.subprocess.TimeoutExpired(
                args[0], kwargs["timeout"], output=b"SENSITIVE_PROVIDER_DETAILS")
        return real_run(*args, **kwargs)

    monkeypatch.setattr(transport.subprocess, "run", run)
    monkeypatch.setattr(transport.time, "sleep", delays.append)
    if persistent:
        with pytest.raises(transport.IsolatedAgentError, match="TimeoutExpired.*已用新会话重试 1 次"):
            transport.run_task(tmp_path, "subtitle-mother-test", "规则", {"body": "原文"})
        assert not (folder / "subtitle-mother-test.json").exists()
    else:
        receipt = transport.run_task(tmp_path, "subtitle-mother-test", "规则", {"body": "原文"})
        assert receipt["sessionId"] == sessions[-1]
        assert transport.run_task(tmp_path, "subtitle-mother-test", "规则", {"body": "原文"}) == receipt
    assert len(sessions) == len(set(sessions)) == 2
    assert len(set(lock_tokens)) == 1
    assert delays == [2]
    failures = list((folder / "failed").glob("*.json"))
    assert len(failures) == (2 if persistent else 1)
    for path in failures:
        failure = read_json(path)
        assert failure["errorType"] == "TimeoutExpired"
        assert failure["providerFailureReason"] == "timeout"
        assert failure["providerRetryable"] is True
        assert "SENSITIVE_PROVIDER_DETAILS" not in path.read_text(encoding="utf-8")
    assert not list(folder.glob("*.lock"))


def test_worker_start_error_does_not_retry(tmp_path, monkeypatch, offline_hermes):
    def run(*args, **kwargs):
        raise OSError("SENSITIVE_PROCESS_DETAILS")

    monkeypatch.setattr(transport.subprocess, "run", run)
    monkeypatch.setattr(transport.time, "sleep", lambda _: pytest.fail("unexpected retry"))
    with pytest.raises(transport.IsolatedAgentError, match="OSError"):
        transport.run_task(tmp_path, "subtitle-mother-test", "规则", {"body": "原文"})
    folder = tmp_path / "isolated-tasks"
    failure, = (folder / "failed").glob("*.json")
    assert read_json(failure)["errorType"] == "OSError"
    assert "SENSITIVE_PROCESS_DETAILS" not in failure.read_text(encoding="utf-8")
    assert not (folder / "subtitle-mother-test.json").exists()


@pytest.mark.parametrize(("reason", "delay"), [("timeout", 2), ("overloaded", 15), ("server_error", 5)])
def test_transient_provider_failure_retries_in_a_fresh_session(tmp_path, monkeypatch, offline_hermes, reason, delay):
    monkeypatch.setenv("LIVECLIP_TEST_PROVIDER_FAILURE", reason + "_once")
    delays = []
    monkeypatch.setattr(transport.time, "sleep", delays.append)
    folder = tmp_path / "isolated-tasks"
    result = transport.run_task(tmp_path, "subtitle-mother-test", "规则", {"body": "原文"})
    failure_path, = (folder / "failed").glob("*.json")
    failure = read_json(failure_path)
    assert failure["errorType"] == "ProviderTaskError"
    assert failure["providerFailureReason"] == reason
    assert failure["providerRetryable"] is True
    assert delays == [delay]
    assert "SENSITIVE_PROVIDER_DETAILS" not in failure_path.read_text(encoding="utf-8")
    assert failure["sessionId"] != result["sessionId"]
    assert failure["inputFingerprint"] == result["inputFingerprint"]
    assert read_json(folder / "subtitle-mother-test.json") == result
    assert not list(folder.glob("*.lock"))


@pytest.mark.parametrize(("failure", "message", "attempts"), [
    ("timeout", "已用新会话重试 1 次", 2),
    ("overloaded", "overloaded.*已用新会话重试 1 次", 2),
    ("overloaded_no_retry", "overloaded.*未推进状态$", 1),
    ("auth", "auth.*未推进状态$", 1),
    ("rate_limit", "rate_limit.*未推进状态$", 1),
    ("unexpected-detail", "unknown.*未推进状态$", 1),
])
def test_provider_failure_stops_without_a_success_receipt(
        tmp_path, monkeypatch, offline_hermes, failure, message, attempts):
    monkeypatch.setenv("LIVECLIP_TEST_PROVIDER_FAILURE", failure)
    delays = []
    monkeypatch.setattr(transport.time, "sleep", delays.append)
    folder = tmp_path / "isolated-tasks"
    with pytest.raises(transport.IsolatedAgentError, match=message):
        transport.run_task(tmp_path, "subtitle-mother-test", "规则", {"body": "原文"})
    failures = list((folder / "failed").glob("*.json"))
    assert len(failures) == attempts
    assert len(delays) == attempts - 1
    assert len({read_json(path)["sessionId"] for path in failures}) == attempts
    assert not (folder / "subtitle-mother-test.json").exists()
    assert not list(folder.glob("*.lock"))
