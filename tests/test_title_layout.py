import copy

import pytest

from pipeline.title_layout import (
    POLICY_VERSION,
    TitleLayoutError,
    display_video_geometry,
    max_title_lines,
    required_title_line_count,
    validate_layout_payload,
)
from pipeline.render import (
    RenderGateError,
    validate_title_layout_policy,
)


APPROVED = [{
    "index": 1,
    "title": "知识付费的黄金时代过去了么？",
    "coreViewpoint": "知识付费的增长红利已经变化。",
    "keywords": ["知识付费", "黄金时代"],
}]


def payload(**overrides):
    item = {
        "index": 1,
        "lines": ["知识付费的", "黄金时代过去了么？"],
        "highlightPhrase": "黄金时代",
        "reason": "上行点题，下行保留完整争议问句",
    }
    item.update(overrides)
    return {
        "batchId": "b1",
        "approvedPlanFingerprint": "fp1",
        "policyVersion": POLICY_VERSION,
        "items": [item],
    }


def test_accepts_semantic_lines_and_exact_highlight_phrase():
    result = validate_layout_payload(
        payload(), APPROVED, batch_id="b1", approved_fp="fp1")
    assert result[0]["lines"] == ["知识付费的", "黄金时代过去了么？"]
    assert result[0]["highlightPhrase"] == "黄金时代"


@pytest.mark.parametrize("title", ["", "　不需要渲染标题　"])
def test_accepts_explicitly_disabled_title_with_empty_layout(title):
    approved = [{**APPROVED[0], "title": title}]
    disabled = payload(lines=[], highlightPhrase="", reason="")

    result = validate_layout_payload(
        disabled, approved, batch_id="b1", approved_fp="fp1")

    assert result[0]["lines"] == []
    assert result[0]["requiredLineCount"] == 0
    assert result[0]["highlightPhrase"] == ""


def test_disabled_title_rejects_a_highlight_phrase():
    approved = [{**APPROVED[0], "title": "不需要渲染标题"}]
    with pytest.raises(TitleLayoutError, match="不能填写标黄词"):
        validate_layout_payload(
            payload(lines=[], highlightPhrase="黄金时代"), approved,
            batch_id="b1", approved_fp="fp1")


def test_rejects_layout_that_cannot_reconstruct_feishu_title():
    broken = payload(lines=["知识付费的黄金", "时代过去了？"])
    with pytest.raises(TitleLayoutError, match="不等于飞书标题"):
        validate_layout_payload(
            broken, APPROVED, batch_id="b1", approved_fp="fp1")


@pytest.mark.parametrize("phrase", ["过去了么", "为什么", "时代？"])
def test_rejects_question_tail_or_punctuation_highlight(phrase):
    broken = payload(highlightPhrase=phrase)
    with pytest.raises(TitleLayoutError, match="标黄词"):
        validate_layout_payload(
            broken, APPROVED, batch_id="b1", approved_fp="fp1")


def test_rejects_highlight_split_across_two_lines():
    approved = copy.deepcopy(APPROVED)
    approved[0]["title"] = "知识付费黄金时代过去了"
    broken = {
        "batchId": "b1",
        "approvedPlanFingerprint": "fp1",
        "policyVersion": POLICY_VERSION,
        "items": [{
            "index": 1,
            "lines": ["知识付费黄", "金时代过去了"],
            "highlightPhrase": "黄金时代",
            "reason": "故意跨行以验证闸门",
        }],
    }
    with pytest.raises(TitleLayoutError, match="唯一一行"):
        validate_layout_payload(
            broken, approved, batch_id="b1", approved_fp="fp1")


def test_landscape_requires_one_title_line():
    assert max_title_lines(2560, 1440) == 1
    assert max_title_lines(1080, 1920) == 2

    with pytest.raises(TitleLayoutError, match="必须是1行"):
        validate_layout_payload(
            payload(), APPROVED, batch_id="b1", approved_fp="fp1", max_lines=1)

    one_line = payload(
        lines=["知识付费的黄金时代过去了么？"],
        highlightPhrase="黄金时代")
    result = validate_layout_payload(
        one_line, APPROVED, batch_id="b1", approved_fp="fp1", max_lines=1)
    assert result[0]["lines"] == ["知识付费的黄金时代过去了么？"]


def test_portrait_line_count_boundary_is_deterministic_at_nine_characters():
    assert required_title_line_count("短标题刚好八个字", max_lines=2) == 1
    assert required_title_line_count("这个标题刚好九个字", max_lines=2) == 2
    assert required_title_line_count("这个标题刚好九个字", max_lines=1) == 1


def test_portrait_rejects_long_single_line_and_short_double_line():
    long_approved = [{**APPROVED[0], "title": "这个标题刚好九个字"}]
    long_single = payload(
        lines=["这个标题刚好九个字"],
        highlightPhrase="这个标题")
    with pytest.raises(TitleLayoutError, match="必须是2行"):
        validate_layout_payload(
            long_single, long_approved,
            batch_id="b1", approved_fp="fp1", max_lines=2)

    short_approved = [{**APPROVED[0], "title": "短标题刚好八个字"}]
    short_double = payload(
        lines=["短标题刚好", "八个字"],
        highlightPhrase="短标题")
    with pytest.raises(TitleLayoutError, match="必须是1行"):
        validate_layout_payload(
            short_double, short_approved,
            batch_id="b1", approved_fp="fp1", max_lines=2)


def test_portrait_rejects_unbalanced_two_line_split():
    broken = payload(lines=["知识付费", "的黄金时代过去了么？"])
    with pytest.raises(TitleLayoutError, match="字数差不能超过3"):
        validate_layout_payload(
            broken, APPROVED, batch_id="b1", approved_fp="fp1")


def test_render_rejects_stale_or_incomplete_title_layout_policy():
    current_plan = [{
        "index": 1,
        "titleLines": ["知识付费的", "黄金时代过去了么？"],
        "titleRequiredLineCount": 2,
    }]
    validate_title_layout_policy(
        {"policyVersion": POLICY_VERSION},
        current_plan,
        {"titleLayoutPolicyVersion": POLICY_VERSION},
    )

    with pytest.raises(RenderGateError, match="旧行数策略"):
        validate_title_layout_policy(
            {"policyVersion": "old"},
            current_plan,
            {"titleLayoutPolicyVersion": "old"},
        )

    with pytest.raises(RenderGateError, match="标题行数"):
        validate_title_layout_policy(
            {"policyVersion": POLICY_VERSION},
            [{**current_plan[0], "titleLines": ["知识付费黄金时代过去了么？"]}],
            {"titleLayoutPolicyVersion": POLICY_VERSION},
        )

    validate_title_layout_policy(
        {"policyVersion": POLICY_VERSION},
        [{"index": 2, "title": "", "titleLines": [],
          "titleRequiredLineCount": 0}],
        {"titleLayoutPolicyVersion": POLICY_VERSION},
    )


@pytest.mark.parametrize("rotation", [90, -90, 270])
def test_rotation_metadata_converts_encoded_landscape_to_display_portrait(rotation):
    width, height = display_video_geometry(2560, 1440, rotation)
    assert (width, height) == (1440, 2560)
    assert max_title_lines(width, height) == 2


def test_zero_rotation_keeps_encoded_geometry():
    assert display_video_geometry(2560, 1440, 0) == (2560, 1440)
