import pytest

import pipeline.core.job as job_state
import pipeline.render as render
import pipeline.teacher_sticker as sticker
from pipeline.core.utils import read_json, write_json


def test_account_maps_directly_to_the_two_approved_assets():
    business = sticker.resolve_account_asset(["商学院商业号"])
    astrology = sticker.resolve_account_asset(["研究院星座号"])

    assert business["assetId"] == "business"
    assert business["assetPath"] == "assets/teacher-stickers/business.png"
    assert business["nativeWidth"] == 435
    assert business["nativeHeight"] == 404
    assert astrology["assetId"] == "astrology"
    assert astrology["assetPath"] == "assets/teacher-stickers/astrology.png"
    assert astrology["nativeWidth"] == 430
    assert astrology["nativeHeight"] == 292


@pytest.mark.parametrize("accounts", [[], ["商学院商业号", "研究院星座号"], ["未知号"]])
def test_account_must_be_exactly_one_known_value(accounts):
    with pytest.raises(sticker.TeacherStickerError):
        sticker.resolve_account_asset(accounts)


def test_subject_position_selects_opposite_side_with_center_left_priority():
    assert sticker.sticker_anchor_for_subject("left") == "right-middle"
    assert sticker.sticker_anchor_for_subject("right") == "left-middle"
    assert sticker.sticker_anchor_for_subject("center") == "left-middle"


def test_portrait_placements_accept_either_side_independent_of_account():
    business = sticker.choose_static_placement(
        sticker.resolve_account_asset(["商学院商业号"]), 1080, 1920,
        "right-middle")
    astrology = sticker.choose_static_placement(
        sticker.resolve_account_asset(["研究院星座号"]), 1080, 1920,
        "left-middle")

    assert business == {
        "placementMode": "per-clip-static",
        "positionChanges": 0,
        "x": 646, "y": 972, "width": 380, "height": 353,
        "anchor": "right-middle", "widthRatioOfShortEdge": 0.3519,
    }
    assert astrology == {
        "placementMode": "per-clip-static",
        "positionChanges": 0,
        "x": 54, "y": 1000, "width": 390, "height": 265,
        "anchor": "left-middle", "widthRatioOfShortEdge": 0.3611,
    }


def test_landscape_placements_stay_inside_middle_safe_band():
    for account, anchor in (("商学院商业号", "left-middle"),
                            ("研究院星座号", "right-middle")):
        placement = sticker.choose_static_placement(
            sticker.resolve_account_asset([account]), 1920, 1080, anchor)
        assert 0 <= placement["x"]
        assert placement["x"] + placement["width"] <= 1920
        assert round(1080 * 0.40) <= placement["y"]
        assert placement["y"] + placement["height"] <= round(1080 * 0.69)
        assert placement["positionChanges"] == 0


def test_prepare_and_apply_write_adaptive_static_layout(isolated_jobs, monkeypatch):
    source = isolated_jobs.parent / "source.mp4"
    source.write_bytes(b"video")
    manifest = job_state.create_job(str(source))
    batch_id = manifest["batchId"]
    directory = job_state.job_dir(batch_id)
    plan = [
        {"index": 1, "recordId": "rec-business", "title": "商业号",
         "account": ["商学院商业号"],
         "approvedSubtitles": [{"sourceStartMs": 0, "sourceEndMs": 1000}]},
        {"index": 2, "recordId": "rec-astrology", "title": "星座号",
         "account": ["研究院星座号"],
         "approvedSubtitles": [{"sourceStartMs": 1000, "sourceEndMs": 2000}]},
    ]
    plan_fp = sticker._fingerprint(plan)
    write_json(directory / "render-layout-plan.json", plan)
    job_state.update_manifest(batch_id, stage="layout_ready", artifacts={
        "renderLayoutPlan": "render-layout-plan.json",
        "renderLayoutPlanFingerprint": plan_fp,
    })
    monkeypatch.setattr(
        sticker, "_video_geometry",
        lambda _source: {"canvasWidth": 1080, "canvasHeight": 1920})
    monkeypatch.setattr(
        sticker, "_extract_frame",
        lambda _source, _at_ms, output: (
            output.parent.mkdir(parents=True, exist_ok=True),
            output.write_bytes(b"frame"),
        ))

    task = sticker.prepare_task(batch_id)
    assert len(task["items"]) == 2
    proposals = read_json(directory / sticker.PROPOSALS_JSON)
    proposals["items"] = [
        {"index": 1, "subjectPosition": "left", "confidence": "high",
         "reason": "人物持续位于左侧"},
        {"index": 2, "subjectPosition": "right", "confidence": "high",
         "reason": "人物持续位于右侧"},
    ]
    write_json(directory / sticker.PROPOSALS_JSON, proposals)

    dry_run = sticker.apply_proposals(batch_id, dry_run=True)
    assert dry_run["dryRun"] is True
    sticker.apply_proposals(batch_id)
    payload = read_json(directory / sticker.ARTIFACT_NAME)

    assert payload["summary"] == {
        "items": 2, "business": 1, "astrology": 1,
        "stickerLeft": 1, "stickerRight": 1, "positionChanges": 0}
    assert [item["anchor"] for item in payload["items"]] == [
        "right-middle", "left-middle"]
    assert all(item["placementMode"] == "per-clip-static"
               and item["positionChanges"] == 0 for item in payload["items"])
    assert sticker.artifact_is_current(batch_id)
    saved = read_json(directory / sticker.ARTIFACT_NAME)
    assert saved == payload


def test_render_plan_receives_one_static_sticker_without_timeline():
    base = [{"index": 1, "title": "test"}]
    layouts = {1: {
        "account": "商学院商业号", "assetId": "business",
        "assetPath": "assets/teacher-stickers/business.png",
        "assetSha256": "asset-fp", "subjectPosition": "left",
        "confidence": "high", "reason": "人物持续位于左侧",
        "placementMode": "per-clip-static", "positionChanges": 0,
        "x": 646, "y": 972, "width": 380,
        "height": 353, "anchor": "right-middle",
        "canvasWidth": 1080, "canvasHeight": 1920,
    }}

    compiled = render.apply_teacher_sticker_layout(base, layouts, "layout-fp")

    value = compiled[0]["teacherSticker"]
    assert value["assetId"] == "business"
    assert value["x"] == 646
    assert value["subjectPosition"] == "left"
    assert value["positionChanges"] == 0
    assert "timeline" not in value
    assert "keyframes" not in value
    assert compiled[0]["teacherStickerLayoutFingerprint"] == "layout-fp"


def test_disabled_sticker_proposal_compiles_to_a_null_render_sticker():
    plan = [{"index": 1, "account": ["商学院商业号"]}]
    decisions = sticker._validate_proposals({
        "batchId": "b1", "renderLayoutPlanFingerprint": "fp1",
        "policyVersion": sticker.POLICY_VERSION,
        "items": [{"index": 1, "disabled": True}],
    }, plan, batch_id="b1", plan_fp="fp1")

    assert decisions == [{"index": 1, "disabled": True}]
    compiled = render.apply_teacher_sticker_layout(
        [{"index": 1, "title": "test"}],
        {1: {"placementMode": "disabled", "positionChanges": 0}}, "layout-fp")
    assert compiled[0]["teacherSticker"] is None
    assert compiled[0]["teacherStickerLayoutFingerprint"] == "layout-fp"
