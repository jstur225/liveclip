"""Production/draft geometry and left-first decisions at every render boundary."""
import json
import subprocess

import pytest

from pipeline import teacher_sticker as t, review_draft_sticker as draft
from pipeline.config import NODE_EXE, ROOT


def node_result(source):
    result = subprocess.run([str(NODE_EXE), "--input-type=module", "--eval", source],
                            cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.mark.parametrize("account", list(t.ASSET_BY_ACCOUNT))
@pytest.mark.parametrize("canvas", [(1080, 1920), (1920, 1080)])
@pytest.mark.parametrize("zone", ["left-middle", "right-middle"])
@pytest.mark.parametrize("scale", [100, 90, 80, 70])
def test_formal_and_draft_share_proportional_geometry_and_node_contract(account, canvas, zone, scale):
    asset = t.resolve_account_asset([account])
    width, height = canvas
    formal = t.choose_static_placement(asset, width, height, zone, scale_percent=scale)
    small_width, small_height = round(width * 2 / 3), round(height * 2 / 3)
    small = draft.approved_placement(asset, small_width, small_height, zone, scale_percent=scale)
    for key in ("x", "y", "width", "height"):
        assert abs(small[key] - formal[key] * 2 / 3) <= 1
    for placement, w, h in ((formal, width, height), (small, small_width, small_height)):
        t.validate_sticker_subtitle_pair(placement, w, h, "standard")
        original = t.choose_static_placement(asset, w, h, zone)
        assert placement['y'] + placement['height'] == original['y'] + original['height']
        if scale < 100:
            assert placement['y'] > original['y']
            assert placement['width'] < original['width']
        sticker = {**asset, **placement, "scalePercent": scale,
                   "visualPolicyVersion": t.POLICY_VERSION, "canvasWidth": w, "canvasHeight": h,
                   "faceGapPixels": t.minimum_face_gap_pixels(h), "subtitleBand": "standard",
                   "subtitleMarginV": t.subtitle_margin_for_band(h, "standard"),
                   "leftPlacementRejected": {"faceClearance": "blocked", "reason": "左侧抽帧遮住下巴"}}
        script = "import {proportionalStickerPlacement,validateTeacherStickerVisualPolicy} from './scripts/runtime/packages/newcut-core/src/index.mjs';"
        script += f"const sticker={json.dumps(sticker)};validateTeacherStickerVisualPolicy(sticker);"
        script += "console.log(JSON.stringify(proportionalStickerPlacement(sticker,sticker.canvasWidth,sticker.canvasHeight,sticker.placementZone)));"
        expected = node_result(script)
        assert all(placement[key] == value for key, value in expected.items())
        if asset["assetSha256"] == t.UNIVERSAL_ASSET_SHA256:
            assert placement["x"] == (0 if zone.startswith("left") else w - placement["width"])


@pytest.mark.parametrize("subject", ["left", "center", "right"])
@pytest.mark.parametrize("zone,proof,valid", [
    ("left-middle", None, True),
    ("right-middle", None, False),
    ("right-middle", {"faceClearance": "clear", "reason": "只想换右侧样式"}, False),
    ("right-middle", {"faceClearance": "blocked", "reason": "左侧抽帧遮住下巴"}, True),
    ("right-middle", {"faceClearance": "insufficient-gap", "reason": "片尾左侧净空不足39像素"}, True),
])
def test_draft_and_formal_accept_same_face_based_side_decision(subject, zone, proof, valid):
    asset = t.resolve_account_asset(["商学院商业号"])
    candidates = [{**draft.approved_placement(asset, 720, 1280, z),
                   "compatibleSubtitleBands": ["standard"]} for z in t.LAYOUT_POLICY["placementOrder"]]
    raw = {"index": 1, "evidenceFingerprint": "a" * 64, "subjectPosition": subject,
           "faceBand": "middle", "faceClearance": "clear", "faceGapPixels": 39,
           "placementZone": zone, "scalePercent": 100, "rejectedScalePercents": [],
           "subtitleBand": "standard", "subtitleFaceClearance": "clear", "confidence": "high",
           "reason": "按本条实际抽帧判断左右净空", "leftPlacementRejected": proof}
    payload = {"version": t.PROPOSAL_VERSION, "policyVersion": t.POLICY_VERSION,
               "batchId": "audit", "renderLayoutPlanFingerprint": "plan", "items": [raw]}
    kwargs = {"batch_id": "audit", "plan_fp": "plan",
              "task_items_by_index": {1: {"evidenceFingerprint": "a" * 64, "canvasHeight": 1280,
                                         "candidatePlacements": candidates}}}
    if valid:
        result = t._validate_proposals(payload, [{"index": 1}], **kwargs)
        assert result[0]["placementZone"] == zone
        assert result[0].get("leftPlacementRejected") == proof
    else:
        with pytest.raises(t.TeacherStickerError, match="leftPlacementRejected"):
            t._validate_proposals(payload, [{"index": 1}], **kwargs)


@pytest.mark.parametrize("mutation", ["x", "y", "width", "height", "old-policy", "no-right-proof"])
def test_encoder_rejects_drift_stale_policy_and_unreviewed_right_side(mutation):
    asset = t.resolve_account_asset(["商学院商业号"])
    sticker = {**asset, **t.choose_static_placement(asset, 1080, 1920, "right-middle"),
               "scalePercent": 100, "visualPolicyVersion": t.POLICY_VERSION,
               "canvasWidth": 1080, "canvasHeight": 1920, "faceGapPixels": 58,
               "subtitleBand": "standard", "subtitleMarginV": 480,
               "leftPlacementRejected": {"faceClearance": "blocked", "reason": "左侧抽帧遮住下巴"}}
    if mutation == "old-policy":
        sticker["visualPolicyVersion"] = "teacher-sticker-original-size-gap3-v12"
    elif mutation == "no-right-proof":
        sticker.pop("leftPlacementRejected")
    else:
        sticker[mutation] += 1
    script = "import {validateTeacherStickerVisualPolicy} from './scripts/runtime/packages/newcut-core/src/index.mjs';"
    script += f"try{{validateTeacherStickerVisualPolicy({json.dumps(sticker)});console.log(false)}}catch{{console.log(true)}}"
    assert node_result(script) is True


@pytest.mark.parametrize("scale", [100, 90, 80, 70])
def test_draft_prepare_apply_load_has_both_sides_and_keeps_right_clearance_evidence(tmp_path, monkeypatch, scale):
    from pipeline import review_draft as d
    from pipeline.core.utils import read_json, write_json
    video = tmp_path / "source.mp4"
    video.write_bytes(b"source")
    manifest = {"sourcePath": str(video)}
    rows = [{"recordId": "record"}]
    plans = [{"index": 1, "recordId": "record", "title": "贴片审核",
              "account": ["商学院商业号"], "startUtteranceIndex": 0, "endUtteranceIndex": 0}]
    source = [{"start_time": 0, "end_time": 65000}]
    monkeypatch.setattr(draft, "job_dir", lambda *_: tmp_path)
    monkeypatch.setattr(draft, "read_manifest", lambda *_: manifest)
    monkeypatch.setattr(draft, "plans_for", lambda *_: (rows, plans, source))
    monkeypatch.setattr(d, "source_identity", lambda *_: {"sha256": "test-source"})
    monkeypatch.setattr(d, "draft_timeline", lambda *_: [{"kind": "body", "outputStartMs": 0,
        "outputEndMs": 65000, "sourceStartMs": 0, "sourceEndMs": 65000}])
    monkeypatch.setattr(t, "_video_geometry", lambda *_: {"canvasWidth": 1080, "canvasHeight": 1920})

    def extract(_video, _at, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"frame")
    monkeypatch.setattr(t, "_extract_frame", extract)
    # A stale proposal is reset when preparing the new task.
    write_json(tmp_path / draft.PROPOSALS, {"policyVersion": "old", "items": [{"index": 1}]})
    task = draft.prepare("batch")
    assert len(task["items"][0]["frameEvidence"]) == 10
    candidates = task["items"][0]["candidatePlacements"]
    assert [(c["scalePercent"], c["placementZone"]) for c in candidates] == [
        (s, z) for s in t.STICKER_SCALE_PERCENTS for z in ["left-middle", "right-middle"]]
    assert candidates[0]["x"] == 0 and candidates[1]["x"] == 467
    proposal = read_json(tmp_path / draft.PROPOSALS)
    assert proposal["items"] == []
    selected = next(c for c in candidates if c['scalePercent'] == scale and c['placementZone'] == 'right-middle')
    rejected = list(t.STICKER_SCALE_PERCENTS[:t.STICKER_SCALE_PERCENTS.index(scale)])
    proposal["items"] = [{"index": 1, "candidateId": selected['candidateId'], "placementZone": "right-middle",
        "scalePercent": scale, "rejectedScalePercents": rejected, "evidenceFingerprint": task["items"][0]["evidenceFingerprint"],
        "subjectPosition": "left", "faceBand": "middle", "faceClearance": "clear", "faceGapPixels": 39,
        "subtitleBand": "standard", "subtitleFaceClearance": "clear", "confidence": "high",
        "reason": "左侧片尾遮脸，右侧十帧净空均达标",
        "leftPlacementRejected": {"faceClearance": "blocked", "reason": "左侧片尾抽帧遮住下巴"}}]
    write_json(tmp_path / draft.PROPOSALS, proposal)
    if scale < 100:
        proposal['items'][0]['rejectedScalePercents'] = []
        write_json(tmp_path / draft.PROPOSALS, proposal)
        with pytest.raises(t.TeacherStickerError, match='rejectedScalePercents'):
            draft.apply('batch', dry_run=True)
        proposal['items'][0]['rejectedScalePercents'] = rejected
        write_json(tmp_path / draft.PROPOSALS, proposal)
    draft.apply("batch", dry_run=True)
    assert not (tmp_path / draft.LAYOUT).exists()
    draft.apply("batch")
    item = draft.load("batch", rows, plans)[1]
    assert item["x"] == selected['x'] and item['scalePercent'] == scale
    assert item["leftPlacementRejected"] == proposal["items"][0]["leftPlacementRejected"]
    modified = read_json(tmp_path / draft.LAYOUT)
    modified["items"][0]["x"] -= 8
    modified["layoutFingerprint"] = t._fingerprint(modified["items"])
    write_json(tmp_path / draft.LAYOUT, modified)
    with pytest.raises(d.ReviewDraftError, match="重新prepare"):
        draft.load("batch", rows, plans)
