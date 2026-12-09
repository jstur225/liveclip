"""An approved real preview permits only its exact draft and geometry."""
import copy
import json
import subprocess

import pytest

from pipeline import sticker_preview_approval as p
from pipeline.config import NODE_EXE, ROOT


@pytest.fixture
def approved(tmp_path):
    def file(name, value):
        path = tmp_path / name
        path.write_bytes(value)
        return str(path), p.sha(path)

    blob, digest = file("evidence.jpg", b"immutable preview evidence")
    ass, ass_sha = file("captions.ass", b"real immutable ASS")
    source, source_sha = file("semantic.json", b"source subtitles")
    video, _ = file("source.mp4", b"source video")
    title, title_sha = file("title.json", b"title layout")
    from pathlib import Path
    stat = Path(video).stat()
    identity = dict(semanticSha256=source_sha, video=video, videoSize=stat.st_size,
                    videoMtimeNs=stat.st_mtime_ns)
    geometry = dict(x=518, y=709, width=202, height=186, scalePercent=80)
    plan = dict(index=2, recordId="recA", title="原始标题", teacherSticker=None,
                reviewDraft=dict(humanSubtitlesApproved=False, resolution="720p"),
                draftSubtitles=[dict(text="不可改变的正文", sourceStartMs=0, sourceEndMs=1000)],
                subtitles=dict(fontSize=85))
    frames = [dict(frameIndex=i, sourceTimeMs=i*1000, outputTimeMs=i*1000,
                   nativeSourceReferenceSha256="a"*64, source720Path=blob, source720Sha256=digest,
                   assAlphaPath=blob, assAlphaSha256=digest,
                   right100=dict(path=blob, sha256=digest), right80lower=dict(path=blob, sha256=digest),
                   captionGlyphBounds=[100, 907, 600, 959], captionRectangleGapPixels=12,
                   captionStickerIntersectionPixels=0) for i in range(1, 11)]
    frames[0].update(captionGlyphBounds=None, captionRectangleGapPixels=None)
    viewed = dict(index=2, recordId="recA", originalGeometry=dict(x=467,y=651,width=253,height=232),
                  previewGeometry=geometry, minimumCaptionGlyphTop=907,
                  minimumCaptionRectangleGapPixels=12, assetPath=blob, assetSha256=digest,
                  assPath=ass, assSha256=ass_sha, sourceEvidenceFingerprint="b"*64,
                  contactSheet=blob, contactSheetSha256=digest, representativeComparison=blob,
                  representativeComparisonSha256=digest, frames=frames)
    manifest, manifest_sha = file("preview.json", json.dumps(dict(complete=True, previewOnly=True,
                                      batchId="batchA", items=[viewed])).encode())
    item = dict(index=2, recordId="recA", canvasWidth=720, canvasHeight=1280,
                scalePercent=80, placementZone="right-middle", geometry=geometry,
                minimumCaptionRectangleGapPixels=12, sourceEvidenceFingerprint="b"*64)
    for prefix, path, sha in [("asset",blob,digest),("subtitleAss",ass,ass_sha),
                              ("contactSheet",blob,digest),("previewComparison",blob,digest)]:
        item.update({prefix+"Path":path,prefix+"Sha256":sha})
    doc = dict(kind=p.KIND, status="actual-user-approval-received", batchId="batchA",
               userReply="本条按已确认预览制作草稿", recordIds=["recA"], items=[item], plans=[plan],
               previewManifestPath=manifest, previewManifestSha256=manifest_sha,
               titleLayoutPath=title, titleLayoutSha256=title_sha,
               sourceIdentityAtPreview=identity, semanticSourcePath=source)
    approval, _ = file("approval.json", json.dumps(doc, ensure_ascii=False).encode())
    ref = p.make_reference(approval, "batchA", plan, [plan], identity)
    sticker = dict(**geometry, index=2, recordId="recA", canvasWidth=720, canvasHeight=1280,
                   placementZone="right-middle", anchor="right-middle", verticalPlacement="middle",
                   subtitleBand="standard", subtitleMarginV=320, assetPath=blob, assetSha256=digest,
                   previewApproval=ref)
    clip = copy.deepcopy(plan)
    clip.update(teacherSticker=sticker)
    clip["subtitles"].update(marginV=320,positionBand="standard")
    return ref, sticker, clip, doc


def node_validate(sticker, clip):
    script = "import {validatePreviewApproval} from './scripts/runtime/packages/newcut-core/src/sticker-preview-approval.mjs';"
    script += f"try{{validatePreviewApproval({json.dumps(sticker)},{json.dumps(clip)});console.log(true)}}catch(e){{console.log(false)}}"
    result = subprocess.run([str(NODE_EXE),"--input-type=module","--eval",script],cwd=ROOT,
                            text=True,capture_output=True,encoding="utf-8")
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_exact_approved_preview_accepts_in_both_runtimes(approved):
    ref, sticker, clip, doc = approved
    assert p.validate(ref, sticker, plan=doc["plans"][0])["geometry"] == doc["items"][0]["geometry"]
    assert node_validate(sticker, clip)


@pytest.mark.parametrize("field", ["x","y","width","height","scalePercent","recordId","subtitleMarginV"])
def test_geometry_or_identity_drift_rejected_in_both_runtimes(approved, field):
    ref, sticker, clip, _ = approved
    sticker[field] = "other" if field == "recordId" else sticker[field]+1
    with pytest.raises(ValueError):
        p.validate(ref, sticker)
    assert not node_validate(sticker, clip)


def test_changed_subtitle_or_formal_clip_cannot_reuse_draft_approval(approved):
    ref, sticker, clip, doc = approved
    changed = copy.deepcopy(doc["plans"][0]); changed["draftSubtitles"][0]["text"]="不同正文"
    with pytest.raises(ValueError):
        p.validate(ref, plan=changed)
    clip["draftSubtitles"][0]["text"]="不同正文"
    assert not node_validate(sticker, clip)
    clip = copy.deepcopy(doc["plans"][0]); clip.pop("reviewDraft")
    assert not node_validate(sticker, clip)


def test_changed_actual_evidence_invalidates_approval(approved):
    ref, sticker, clip, doc = approved
    from pathlib import Path
    Path(doc["items"][0]["subtitleAssPath"]).write_text("changed ASS")
    with pytest.raises(ValueError):
        p.validate(ref, sticker)
    assert not node_validate(sticker, clip)


def test_explicit_preview_choice_does_not_fabricate_larger_scale_rejections(approved):
    from pipeline import teacher_sticker as t
    ref, sticker, _, doc = approved
    candidate = {**sticker, "candidateId": "C-preview", "compatibleSubtitleBands": ["standard"]}
    task_item = dict(canvasHeight=1280, evidenceFingerprint="c"*64,
                     candidatePlacements=[dict(scalePercent=s, placementZone="left-middle", compatibleSubtitleBands=["standard"]) for s in (100,90,80,70)]+[candidate])
    raw = dict(index=2, candidateId="C-preview", evidenceFingerprint="c"*64,
               previewApproval=ref, subjectPosition="center", faceBand="middle",
               faceClearance="clear", faceGapPixels=39, placementZone="right-middle",
               scalePercent=80, rejectedScalePercents=[], subtitleBand="standard",
               subtitleFaceClearance="clear", confidence="high", reason="实际用户确认本条右侧80%下移预览",
               leftPlacementRejected=dict(faceClearance="blocked",reason="原左侧贴片遮挡脸部"))
    payload = dict(version=t.PROPOSAL_VERSION,batchId="batchA",policyVersion=t.POLICY_VERSION,
                   renderLayoutPlanFingerprint="plans",items=[raw])
    kwargs = dict(batch_id="batchA",plan_fp="plans",task_items_by_index={2:task_item},
                  disable_task_file="review-draft-sticker-task.json")
    assert t._validate_proposals(payload,doc["plans"],**kwargs)[0]["previewApproval"] == ref
    t.validate_sticker_subtitle_pair(sticker,720,1280,"standard")
    raw["rejectedScalePercents"]=[100,90]
    with pytest.raises(t.TeacherStickerError,match="rejectedScalePercents"):
        t._validate_proposals(payload,doc["plans"],**kwargs)
