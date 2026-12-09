"""Exact draft layouts explicitly approved from real, immutable previews.

This is a per-record exception to geometry, not to face clearance or subtitles.
The approval remains a file so planning and the encoder verify the same bytes.
"""
from pathlib import Path
import hashlib
import json

KIND = "user-confirmed-draft-sticker-preview-v1"


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _read(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def _file(path, digest):
    if not Path(path).is_file() or sha(path) != digest:
        raise ValueError("已确认贴片预览文件缺失或SHA已变")


def validate(reference, placement=None, *, plan=None, plans=None, source_identity=None):
    if not isinstance(reference, dict):
        raise ValueError("缺少本条用户贴片预览批准凭证")
    path = Path(reference["approvalPath"])
    _file(path, reference["approvalSha256"])
    approval = _read(path)
    if (approval.get("kind") != KIND or approval.get("status") != "actual-user-approval-received"
            or not str(approval.get("userReply") or "").strip()
            or approval.get("batchId") != reference.get("batchId")):
        raise ValueError("贴片预览尚无本批用户实际批准")
    _file(approval["previewManifestPath"], approval["previewManifestSha256"])
    preview = _read(approval["previewManifestPath"])
    if not preview.get("complete") or not preview.get("previewOnly") or preview.get("batchId") != approval["batchId"]:
        raise ValueError("贴片预览凭证不是本批完整真实预览")
    ids = [x["recordId"] for x in approval["items"]]
    if len(ids) != len(set(ids)) or set(ids) != {x["recordId"] for x in preview["items"]}:
        raise ValueError("贴片预览批准记录范围不一致")
    item = next((x for x in approval["items"] if x["recordId"] == reference.get("recordId")
                 and x["index"] == reference.get("index")), None)
    if item is None:
        raise ValueError("用户未批准本条贴片预览")
    viewed = next(x for x in preview["items"] if x["recordId"] == item["recordId"])
    geometry = item["geometry"]
    if (viewed["index"] != item["index"] or geometry != viewed["previewGeometry"]
            or (item["canvasWidth"], item["canvasHeight"]) != (720, 1280)
            or item["scalePercent"] != 80 or item["placementZone"] != "right-middle"
            or geometry["scalePercent"] != 80 or geometry["x"] != 720-geometry["width"]
            or geometry["y"] < viewed["originalGeometry"]["y"]
            or any(type(geometry[k]) is not int or geometry[k] < 0 for k in ("x", "y", "width", "height"))
            or geometry["width"] != round(viewed["originalGeometry"]["width"]*.8)
            or geometry["height"] != round(viewed["originalGeometry"]["height"]*.8)
            or geometry["y"] + geometry["height"] > 1280
            or viewed["minimumCaptionGlyphTop"] - geometry["y"] - geometry["height"] < 5
            or item["minimumCaptionRectangleGapPixels"] < 5):
        raise ValueError("本条贴片几何与用户已确认的右侧80%下移预览不一致")
    for prefix in ("asset", "subtitleAss", "previewComparison", "contactSheet"):
        _file(item[prefix+"Path"], item[prefix+"Sha256"])
    if (item["assetSha256"] != viewed["assetSha256"]
            or item["subtitleAssSha256"] != viewed["assSha256"]
            or item["previewComparisonSha256"] != viewed["representativeComparisonSha256"]
            or item["contactSheetSha256"] != viewed["contactSheetSha256"]):
        raise ValueError("批准图片与原始实际预览不一致")
    if len(viewed["frames"]) != 10:
        raise ValueError("已确认预览缺少本条十帧")
    for frame in viewed["frames"]:
        for prefix in ("source720", "assAlpha"):
            _file(frame[prefix+"Path"], frame[prefix+"Sha256"])
        for name in ("right100", "right80lower"):
            _file(frame[name]["path"], frame[name]["sha256"])
        if (frame["captionStickerIntersectionPixels"] != 0 or (frame.get("captionGlyphBounds") is not None
                and (type(frame["captionRectangleGapPixels"]) is not int or frame["captionRectangleGapPixels"] < 5))):
            raise ValueError("已确认贴片预览与字幕相交")
    _file(approval["titleLayoutPath"], approval["titleLayoutSha256"])
    identity = approval["sourceIdentityAtPreview"]
    _file(approval["semanticSourcePath"], identity["semanticSha256"])
    video = Path(identity["video"])
    stat = video.stat()
    if stat.st_size != identity["videoSize"] or stat.st_mtime_ns != identity["videoMtimeNs"]:
        raise ValueError("已确认贴片预览源视频已变")
    if source_identity is not None and any(source_identity[k] != identity[k]
            for k in ("semanticSha256", "video", "videoSize", "videoMtimeNs")):
        raise ValueError("当前任务与已确认贴片预览来源不一致")
    if plans is not None and approval["plans"] != plans:
        raise ValueError("已确认贴片预览的标题、正文或剪辑计划已变")
    expected_plan = next(x for x in approval["plans"] if x["recordId"] == item["recordId"])
    if plan is not None and plan != expected_plan:
        raise ValueError("已确认贴片预览的本条剪辑计划已变")
    if placement is not None:
        expected = {**geometry, "index": item["index"], "recordId": item["recordId"],
                    "canvasWidth": 720, "canvasHeight": 1280, "placementZone": "right-middle",
                    "subtitleBand": "standard", "subtitleMarginV": 320}
        if any(placement.get(k, v) != v for k, v in expected.items()):
            raise ValueError("实际贴片或字幕偏离本条用户确认预览")
        if "assetSha256" in placement and placement["assetSha256"] != item["assetSha256"]:
            raise ValueError("实际贴片素材偏离用户确认预览")
    return item


def make_reference(path, batch_id, plan, plans, source_identity):
    approval = _read(path)
    if not any(x["recordId"] == plan["recordId"] for x in approval["items"]):
        return None
    reference = {"approvalPath": str(Path(path).resolve()), "approvalSha256": sha(path),
                 "batchId": batch_id, "index": plan["index"], "recordId": plan["recordId"]}
    validate(reference, plan=plan, plans=plans, source_identity=source_identity)
    return reference
