import copy
import json
import shutil
import sys

import pytest

from pipeline import title_agent as titles, title_method as method
from pipeline.isolated_agent import input_bytes
from title_method_helpers import method_plan


def test_full_upstream_method_is_injected_and_fits_bounded_title_request():
    text, fingerprint = method.load_method()
    for name in method.METHOD_FILES:
        original = (method.DIRECTORY / "upstream" / name).read_text(encoding="utf-8-sig")
        assert original in text
    instructions = titles.title_writing_instructions()
    assert text in instructions and len(fingerprint) == 64
    # Includes full six-minute body capacity and formula library; no truncation.
    assert input_bytes(instructions + titles.FORMULA_LIBRARY.read_text(encoding="utf-8"),
                       {"body": "正" * 10000}) < method.MAX_INPUT_BYTES
    assert method.request_budget({"titleMethod": {"version": method.VERSION}}, 76000) == 128000
    assert method.request_budget({"body": "普通审核"}, 76000) == 76000


def test_changed_upstream_snapshot_requires_explicit_update(tmp_path):
    shutil.copytree(method.DIRECTORY, tmp_path / "method")
    source = tmp_path / "method/upstream/references/topic-ladder.md"
    source.write_text(source.read_text(encoding="utf-8") + "变更", encoding="utf-8")
    with pytest.raises(ValueError, match="指纹不一致"):
        method.load_method(tmp_path / "method")


def test_explicit_refresh_keeps_bundle_and_manifest_in_sync(tmp_path, monkeypatch):
    destination = tmp_path / "bundled"
    source = tmp_path / "source"
    shutil.copytree(method.DIRECTORY, destination)
    shutil.copytree(method.DIRECTORY / "upstream", source)
    updated = source / "references/writing-rules.md"
    updated.write_text(updated.read_text(encoding="utf-8") + "\n新增写作说明", encoding="utf-8")
    monkeypatch.setattr(method, "DIRECTORY", destination)
    monkeypatch.setattr(sys, "argv", ["title_method", "--check-source", str(source)])
    with pytest.raises(SystemExit, match="differ"):
        method.main()
    monkeypatch.setattr(sys, "argv", ["title_method", "--check-source", str(source), "--refresh"])
    method.main()
    assert (destination / "upstream/references/writing-rules.md").read_bytes() == updated.read_bytes()
    assert "新增写作说明" in method.load_method()[0]


def test_task_fingerprint_also_binds_pipeline_adapter_rules(monkeypatch):
    before = titles.title_generation_fingerprint()
    monkeypatch.setattr(titles, "TITLE_WRITING_RULES", (*titles.TITLE_WRITING_RULES, "变更适配规则"))
    assert titles.title_generation_fingerprint() != before


@pytest.mark.parametrize("change", ["missing", "evidence", "selected", "anchor"])
def test_method_trace_requires_actual_body_support_and_valid_choice(change):
    plan = method_plan("原文证据")
    if change == "missing":
        plan.pop("baselineComparison")
    elif change == "evidence":
        plan["angles"][0]["evidence"] = "编造证据"
    elif change == "selected":
        plan["selectedAngle"] = 8
    else:
        plan["anchors"][0]["quote"] = "不在原文的数字"
    with pytest.raises(ValueError):
        method.validate_plan(plan, "完整原文证据")


def test_trace_does_not_limit_legitimate_source_assets_to_an_arbitrary_four():
    plan = method_plan("原文证据")
    plan["anchors"] = [{"quote": "原文证据", "use": f"保留第{i}项细节"} for i in range(5)]
    assert len(method.validate_plan(plan, "完整原文证据")["anchors"]) == 5


def test_short_title_length_retry_preserves_previous_candidate_and_method_plan():
    original = {"topicIndex": 1, "startUtteranceIndex": 0, "endUtteranceIndex": 0}
    source = [{"start_time": 0, "end_time": 20000, "text": "课被抄了，200个学生还得我来教"}]
    calls = []
    first = {"topicIndex": 1, "title": source[0]["text"], "shortTitle": "自述洗课后接手学员",
             "formulaId": 7, "evidence": "200个学生", "reason": "保留课程被抄后仍需承担教学的冲突",
             "titlePlan": method_plan("200个学生", source[0]["text"])}
    def call(task, prompt, material):
        calls.append(task)
        result = copy.deepcopy(first)
        if len(calls) == 2:
            assert material["previousResult"]["proposals"][0] == first
            assert "保持上一轮主标题逐字不变" in prompt
            assert material["publicationLength"]["actual"] == len(first["shortTitle"])
            assert material["publicationLength"]["limit"] == 8
            assert material["publicationCharacters"] == list(first["shortTitle"])
            result["shortTitle"] = "被抄课后的烂摊子"
        return {"sessionId": str(len(calls)), "result": {"proposals": [result]}}
    effective, _ = titles.prepare_review_title("b1", original, source, "自述教学经历", call)
    assert len(calls) == 2 and effective["publishTitle"] == first["title"]
    assert effective["titleAudit"]["titlePlan"] == first["titlePlan"]
