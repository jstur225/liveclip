import json
import subprocess

import pytest

import pipeline.core.job as job_state
import pipeline.render as render
import pipeline.teacher_sticker as sticker
from pipeline.config import NODE_EXE, ROOT
from pipeline.core.utils import read_json, write_json


@pytest.fixture
def isolated_jobs(tmp_path, monkeypatch):
    jobs = tmp_path / "jobs"
    source_manifest = tmp_path / "workspace" / "raw" / "source-manifest.json"
    monkeypatch.setattr(job_state, "JOBS_DIR", jobs)
    monkeypatch.setattr(job_state, "SOURCE_MANIFEST", source_manifest)
    return jobs


def test_account_maps_directly_to_the_approved_assets():
    business = sticker.resolve_account_asset(["商学院商业号"])
    astrology = sticker.resolve_account_asset(["研究院星座号"])
    honglian = sticker.resolve_account_asset(["塔罗卡牌号"])
    feiyi = sticker.resolve_account_asset(["四柱八字号"])

    assert business["assetId"] == "business"
    assert business["assetPath"] == "assets/teacher-stickers/business.png"
    assert business["nativeWidth"] == 435
    assert business["nativeHeight"] == 404
    assert astrology["assetId"] == "astrology"
    assert astrology["assetPath"] == "assets/teacher-stickers/astrology.png"
    assert astrology["nativeWidth"] == 430
    assert astrology["nativeHeight"] == 380
    assert honglian["assetId"] == "honglian"
    assert honglian["assetPath"] == "assets/teacher-stickers/honglian.png"
    assert honglian["nativeWidth"] == 430
    assert honglian["nativeHeight"] == 292
    assert feiyi["assetId"] == "feiyi"
    assert feiyi["assetPath"] == (
        "素材/菲一老师素材/贴片素材/5473496474347e2a466ab9d8ab54e56a.png"
    )
    assert feiyi["nativeWidth"] == 430
    assert feiyi["nativeHeight"] == 252


@pytest.mark.parametrize("account", [
    "商学院商业号", "研究院星座号", "塔罗卡牌号", "四柱八字号",
])
def test_account_assets_satisfy_newcut_render_contract(account):
    asset = sticker.resolve_account_asset([account])
    placement = sticker.choose_static_placement(
        asset, 1080, 1920, "left-middle")
    subtitle_margin = sticker.subtitle_margin_for_band(1920, "standard")
    plan = [{
        "index": 1, "title": "合同测试", "titleLines": ["合同测试"],
        "startUtteranceIndex": 0, "endUtteranceIndex": 0,
        "subtitles": {"marginV": subtitle_margin, "positionBand": "standard"},
        "teacherSticker": {
            "account": account, "assetId": asset["assetId"],
                "assetPath": asset["assetPath"],
                "assetSha256": asset["assetSha256"],
                "evidenceFingerprint": "a" * 64,
                "subjectPosition": "center", "faceClearance": "clear",
                "subtitleBand": "standard",
                "subtitleFaceClearance": "clear",
                "subtitleMarginV": subtitle_margin,
                "confidence": "high",
            "reason": "合同测试", **placement,
            "canvasWidth": 1080, "canvasHeight": 1920,
        },
    }]
    script = (
        "import { validateSemanticPlan } from "
        "'./scripts/runtime/packages/newcut-core/src/index.mjs';"
        f"validateSemanticPlan({json.dumps(plan, ensure_ascii=False)});"
    )
    subprocess.run(
        [str(NODE_EXE), "--input-type=module", "--eval", script],
        cwd=ROOT, check=True, capture_output=True, text=True, encoding="utf-8")


def test_newcut_contract_rejects_subtitle_above_non_overlapping_sticker():
    asset = sticker.resolve_account_asset(["四柱八字号"])
    placement = sticker.choose_static_placement(
        asset, 1080, 1920, "left-lower")
    plan = [{
        "index": 1, "title": "顺序测试", "titleLines": ["顺序测试"],
        "startUtteranceIndex": 0, "endUtteranceIndex": 0,
        "subtitles": {"marginV": 672, "positionBand": "high"},
        "teacherStickerLayoutFingerprint": "layout-fp",
        "teacherSticker": {
            "account": "四柱八字号", "assetId": asset["assetId"],
            "assetPath": asset["assetPath"],
            "assetSha256": asset["assetSha256"],
            "evidenceFingerprint": "a" * 64,
            "subjectPosition": "center", "faceClearance": "clear",
            "subtitleBand": "high", "subtitleFaceClearance": "clear",
            "subtitleMarginV": 672, "confidence": "high",
            "reason": "顺序契约测试", **placement,
            "canvasWidth": 1080, "canvasHeight": 1920,
        },
    }]
    script = (
        "import { validateSemanticPlan } from "
        "'./scripts/runtime/packages/newcut-core/src/index.mjs';"
        f"validateSemanticPlan({json.dumps(plan, ensure_ascii=False)});"
    )

    result = subprocess.run(
        [str(NODE_EXE), "--input-type=module", "--eval", script],
        cwd=ROOT, check=False, capture_output=True, text=True, encoding="utf-8")

    assert result.returncode != 0
    assert "字幕安全带必须完整位于贴片下方" in result.stderr


@pytest.mark.parametrize("accounts", [[], ["商学院商业号", "研究院星座号"], ["未知号"]])
def test_account_must_be_exactly_one_known_value(accounts):
    with pytest.raises(sticker.TeacherStickerError):
        sticker.resolve_account_asset(accounts)


def test_subject_position_selects_opposite_side_with_center_left_priority():
    assert sticker.sticker_anchor_for_subject("left") == "right-middle"
    assert sticker.sticker_anchor_for_subject("right") == "left-middle"
    assert sticker.sticker_anchor_for_subject("center") == "left-middle"
    assert sticker.allowed_anchors_for_subject("center") == {
        "left-middle", "right-middle"}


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
        "anchor": "right-middle", "placementZone": "right-middle",
        "faceBand": "unknown", "verticalPlacement": "middle",
        "widthRatioOfShortEdge": 0.3519,
    }
    assert astrology == {
        "placementMode": "per-clip-static",
        "positionChanges": 0,
        "x": 54, "y": 980, "width": 390, "height": 345,
        "anchor": "left-middle", "placementZone": "left-middle",
        "faceBand": "unknown", "verticalPlacement": "middle",
        "widthRatioOfShortEdge": 0.3611,
    }


def test_per_video_lower_zone_moves_only_the_sticker():
    placement = sticker.choose_static_placement(
        sticker.resolve_account_asset(["四柱八字号"]), 1080, 1920,
        "left-lower", "middle")

    assert placement["y"] == 1250
    assert placement["faceBand"] == "middle"
    assert placement["placementZone"] == "left-lower"
    assert placement["verticalPlacement"] == "lower"
    assert "subtitleMarginV" not in placement
    assert placement["y"] >= round(1920 * 0.65)


def test_subtitle_band_is_independent_but_must_be_below_sticker():
    assert sticker.subtitle_margin_for_band(1920, "standard") == 480
    assert sticker.subtitle_margin_for_band(1920, "raised") == 576
    assert sticker.subtitle_margin_for_band(1920, "high") == 672
    middle = sticker.choose_static_placement(
        sticker.resolve_account_asset(["四柱八字号"]), 1080, 1920,
        "left-middle")
    sticker.validate_sticker_subtitle_pair(middle, 1080, 1920, "standard")
    with pytest.raises(sticker.TeacherStickerError, match="纵向安全带相交"):
        sticker.validate_sticker_subtitle_pair(middle, 1080, 1920, "raised")
    lower = sticker.choose_static_placement(
        sticker.resolve_account_asset(["四柱八字号"]), 1080, 1920,
        "left-lower")
    with pytest.raises(sticker.TeacherStickerError, match="完整位于贴片下方"):
        sticker.validate_sticker_subtitle_pair(lower, 1080, 1920, "high")
    assert sticker.compatible_subtitle_bands(middle, 1080, 1920) == ["standard"]
    assert sticker.compatible_subtitle_bands(lower, 1080, 1920) == []


def test_lower_face_band_has_no_unsafe_above_face_layout():
    with pytest.raises(sticker.TeacherStickerError, match="disabled=true"):
        sticker.choose_static_placement(
            sticker.resolve_account_asset(["四柱八字号"]), 1080, 1920,
            "left-middle", "lower")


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
    assert all(len(item["frameEvidence"]) == 3 for item in task["items"])
    assert len({item["evidenceFingerprint"] for item in task["items"]}) == 2
    candidates = task["items"][0]["candidatePlacements"]
    assert {candidate["placementZone"] for candidate in candidates
            if candidate["scalePercent"] == 100} == {
        "left-middle", "right-middle"}
    assert all("standard" in candidate["compatibleSubtitleBands"] for candidate in candidates)
    assert list(dict.fromkeys(candidate["scalePercent"] for candidate in candidates)) == [100, 90, 80, 75, 70]
    proposals = read_json(directory / sticker.PROPOSALS_JSON)
    assert proposals["taskFingerprint"] == sticker._fingerprint(task)
    proposals["items"] = [
        {"index": 1, "evidenceFingerprint": task["items"][0]["evidenceFingerprint"],
         "subjectPosition": "left", "confidence": "high",
         "faceBand": "middle", "faceClearance": "clear",
         "placementZone": "right-middle",
         "scalePercent": 100,
         "subtitleBand": "standard", "subtitleFaceClearance": "clear",
         "reason": "人物持续位于左侧中部，贴片与脸部有明显空隙"},
        {"index": 2, "evidenceFingerprint": task["items"][1]["evidenceFingerprint"],
         "subjectPosition": "right", "confidence": "high",
         "faceBand": "upper", "faceClearance": "clear",
         "placementZone": "left-middle",
         "scalePercent": 75, "rejectedScalePercents": [100, 90, 80],
         "subtitleBand": "standard", "subtitleFaceClearance": "clear",
         "reason": "人物持续位于右侧上部，贴片与脸部有明显空隙"},
    ]
    write_json(directory / sticker.PROPOSALS_JSON, proposals)

    proposals["items"][1]["rejectedScalePercents"] = [100]
    write_json(directory / sticker.PROPOSALS_JSON, proposals)
    with pytest.raises(sticker.TeacherStickerError, match="先检查所有较大尺寸"):
        sticker.apply_proposals(batch_id, dry_run=True)
    proposals["items"][1]["rejectedScalePercents"] = [100, 90, 80]
    proposals["items"][0]["subtitleBand"] = "high"
    write_json(directory / sticker.PROPOSALS_JSON, proposals)
    with pytest.raises(sticker.TeacherStickerError, match="有效组合"):
        sticker.apply_proposals(batch_id, dry_run=True)
    proposals["items"][0]["subtitleBand"] = "standard"
    write_json(directory / sticker.PROPOSALS_JSON, proposals)
    dry_run = sticker.apply_proposals(batch_id, dry_run=True)
    assert dry_run["dryRun"] is True
    sticker.apply_proposals(batch_id)
    payload = read_json(directory / sticker.ARTIFACT_NAME)

    assert payload["summary"] == {
        "items": 2, "business": 1, "astrology": 1,
        "stickerLeft": 1, "stickerRight": 1,
        "faceAvoidedBelow": 0,
        "subtitleStandard": 2, "subtitleRaised": 0, "subtitleHigh": 0,
        "positionChanges": 0}
    assert [item["anchor"] for item in payload["items"]] == [
        "right-middle", "left-middle"]
    assert [item["width"] for item in payload["items"]] == [380, 292]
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
        "assetSha256": "asset-fp", "evidenceFingerprint": "a" * 64,
        "subjectPosition": "left",
        "faceBand": "middle", "faceClearance": "clear",
        "subtitleBand": "standard", "subtitleFaceClearance": "clear",
        "confidence": "high", "reason": "人物持续位于左侧",
        "placementMode": "per-clip-static", "positionChanges": 0,
        "x": 646, "y": 972, "width": 380,
        "height": 353, "anchor": "right-middle",
        "placementZone": "right-middle",
        "verticalPlacement": "middle", "subtitleMarginV": 480,
        "canvasWidth": 1080, "canvasHeight": 1920,
    }}

    compiled = render.apply_teacher_sticker_layout(base, layouts, "layout-fp")

    value = compiled[0]["teacherSticker"]
    assert value["assetId"] == "business"
    assert value["x"] == 646
    assert value["subjectPosition"] == "left"
    assert value["faceBand"] == "middle"
    assert value["faceClearance"] == "clear"
    assert value["positionChanges"] == 0
    assert "timeline" not in value
    assert "keyframes" not in value
    assert compiled[0]["teacherStickerLayoutFingerprint"] == "layout-fp"
    assert compiled[0]["subtitles"]["marginV"] == 480
    assert compiled[0]["subtitles"]["positionBand"] == "standard"


def test_proposal_requires_valid_face_band():
    plan = [{"index": 1}]
    payload = {
        "version": sticker.PROPOSAL_VERSION, "batchId": "b1",
        "renderLayoutPlanFingerprint": "fp1",
        "policyVersion": sticker.POLICY_VERSION,
        "items": [{
            "index": 1, "evidenceFingerprint": "a" * 64,
            "subtitleBand": "standard", "subtitleFaceClearance": "clear",
            "subjectPosition": "center", "faceBand": "",
            "confidence": "high", "reason": "人物位于画面中央",
        }],
    }
    with pytest.raises(sticker.TeacherStickerError, match="faceBand"):
        sticker._validate_proposals(
            payload, plan, batch_id="b1", plan_fp="fp1")


def test_lower_face_requires_disabling_sticker():
    plan = [{"index": 1}]
    payload = {
        "version": sticker.PROPOSAL_VERSION, "batchId": "b1",
        "renderLayoutPlanFingerprint": "fp1",
        "policyVersion": sticker.POLICY_VERSION,
        "items": [{
            "index": 1, "evidenceFingerprint": "a" * 64,
            "subtitleBand": "standard", "subtitleFaceClearance": "clear",
            "subjectPosition": "center", "faceBand": "lower",
            "confidence": "high", "reason": "人物面部位于画面下部",
        }],
    }
    with pytest.raises(sticker.TeacherStickerError, match="disabled=true"):
        sticker._validate_proposals(
            payload, plan, batch_id="b1", plan_fp="fp1")


def test_old_proposal_version_is_rejected_for_clearance_recheck():
    plan = [{"index": 1}]
    with pytest.raises(sticker.TeacherStickerError, match="版本已过期"):
        sticker._validate_proposals({
            "version": 1, "batchId": "b1",
            "renderLayoutPlanFingerprint": "fp1",
            "policyVersion": sticker.POLICY_VERSION,
            "items": [{
                "index": 1, "subjectPosition": "center",
                "confidence": "high", "reason": "历史提案保持原位置",
            }],
        }, plan, batch_id="b1", plan_fp="fp1")


def test_proposal_cannot_reuse_another_videos_evidence_fingerprint():
    plan = [{"index": 1}]
    payload = {
        "version": sticker.PROPOSAL_VERSION, "batchId": "b1",
        "renderLayoutPlanFingerprint": "fp1",
        "policyVersion": sticker.POLICY_VERSION,
        "taskFingerprint": "current-task",
        "items": [{
            "index": 1, "evidenceFingerprint": "a" * 64,
            "subtitleBand": "high", "subtitleFaceClearance": "clear",
            "subjectPosition": "center", "faceBand": "middle",
            "faceClearance": "clear", "placementZone": "left-middle",
            "confidence": "high", "reason": "本视频左侧候选位净空充足",
        }],
    }
    with pytest.raises(sticker.TeacherStickerError, match="其他视频"):
        sticker._validate_proposals(
            payload, plan, batch_id="b1", plan_fp="fp1",
            task_fingerprint="current-task",
            task_items_by_index={1: {"evidenceFingerprint": "b" * 64}})


def test_proposal_requires_explicit_non_tangent_face_clearance():
    plan = [{"index": 1}]
    payload = {
        "version": sticker.PROPOSAL_VERSION, "batchId": "b1",
        "renderLayoutPlanFingerprint": "fp1",
        "policyVersion": sticker.POLICY_VERSION,
        "items": [{
            "index": 1, "evidenceFingerprint": "a" * 64,
            "subtitleBand": "standard", "subtitleFaceClearance": "clear",
            "subjectPosition": "center", "faceBand": "middle",
            "confidence": "high", "reason": "贴片刚好贴着人物下巴",
        }],
    }
    with pytest.raises(sticker.TeacherStickerError, match="相切"):
        sticker._validate_proposals(
            payload, plan, batch_id="b1", plan_fp="fp1")


def test_disabled_sticker_proposal_compiles_to_a_null_render_sticker():
    plan = [{"index": 1, "account": ["商学院商业号"]}]
    payload = {
        "version": sticker.PROPOSAL_VERSION,
        "batchId": "b1", "renderLayoutPlanFingerprint": "fp1",
        "policyVersion": sticker.POLICY_VERSION,
        "items": [{"index": 1, "evidenceFingerprint": "a" * 64,
                   "subtitleBand": "high", "subtitleFaceClearance": "clear",
                   "disabled": True, "reason": "所有候选均无法避开脸部"}],
    }
    with pytest.raises(sticker.TeacherStickerError, match="核对全部候选尺寸"):
        sticker._validate_proposals(payload, plan, batch_id="b1", plan_fp="fp1")
    scales = list(sticker.STICKER_SCALE_PERCENTS)
    payload["items"][0]["rejectedScalePercents"] = scales
    decisions = sticker._validate_proposals(payload, plan, batch_id="b1", plan_fp="fp1")

    assert decisions == [{"index": 1, "evidenceFingerprint": "a" * 64,
                          "subtitleBand": "high",
                          "subtitleFaceClearance": "clear", "disabled": True,
                          "rejectedScalePercents": scales, "reason": "所有候选均无法避开脸部"}]
    payload["items"][0].pop("rejectedScalePercents")
    payload["items"][0].pop("reason")
    assert sticker._validate_proposals(
        payload, plan, batch_id="b1", plan_fp="fp1", task_items_by_index={1: {
            "evidenceFingerprint": "a" * 64, "disabledByPolicy": True,
            "candidatePlacements": [],
        }})[0]["disabled"] is True
    compiled = render.apply_teacher_sticker_layout(
        [{"index": 1, "title": "test"}],
        {1: {"placementMode": "disabled", "positionChanges": 0,
             "subtitleBand": "high", "subtitleMarginV": 672}}, "layout-fp")
    assert compiled[0]["teacherSticker"] is None
    assert compiled[0]["subtitles"] == {"marginV": 672, "positionBand": "high"}
    assert compiled[0]["teacherStickerLayoutFingerprint"] == "layout-fp"
