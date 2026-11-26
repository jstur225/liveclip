"""Per-video visual sticker decisions for 720p drafts; no human subtitle approval."""
from __future__ import annotations

import argparse
from pathlib import Path

from . import teacher_sticker as t
from . import review_draft as d
from .core.job import job_dir, read_manifest
from .core.utils import read_json, write_json, atomic_write
from .isolated_agent import fingerprint

TASK = "review-draft-sticker-task.json"
PROPOSALS = "review-draft-sticker-proposals.json"
LAYOUT = "review-draft-sticker-layout.json"
TASK_MD = "review-draft-sticker-task.md"
FIXED_SUBTITLE_BAND = "standard"
DRAFT_SUBTITLE_BANDS = t.SUBTITLE_BANDS
POLICY_VERSION = t.POLICY_VERSION
MINIMUM_FACE_GAP_RATIO = t.MINIMUM_FACE_GAP_RATIO


def approved_placement(asset, width, height, placement_zone="left-middle"):
    """The draft consumes the same proportional placement as production."""
    return {**t.choose_static_placement(asset, width, height, placement_zone), "scalePercent": 100}


def is_approved_placement(placement, width, height):
    try:
        expected = approved_placement(placement, width, height, placement["placementZone"])
        return all(placement.get(key) == value for key, value in expected.items() if key != "faceBand")
    except (KeyError, TypeError, ValueError, t.TeacherStickerError):
        return False


def subtitle_margin(height, band):
    if band not in DRAFT_SUBTITLE_BANDS:
        raise d.ReviewDraftError("审核草稿优先原standard位置，必要下移须用有静态预检证据的lowered例外")
    return t.subtitle_margin_for_band(height, band)


def validate_pair(placement, width, height, band):
    subtitle_margin(height, band)
    try:
        t.validate_sticker_subtitle_pair(placement, width, height, band)
    except t.TeacherStickerError as error:
        raise d.ReviewDraftError(str(error)) from error


def plans_for(batch_id, review_dir=None, record_ids=None, layout_file=None):
    rows, _ = d.inventory(batch_id, review_dir, record_ids)
    manifest = read_manifest(batch_id)
    source = read_json(job_dir(batch_id) / "semantic-source.json")["result"]["utterances"]
    layouts = read_json(Path(layout_file)) if layout_file else {}
    plans = d.compile_cleaned_plans(batch_id, rows, source, manifest, layouts)
    return rows, plans, source


def prepare(batch_id, review_dir=None, record_ids=None, layout_file=None):
    rows, plans, source = plans_for(batch_id, review_dir, record_ids, layout_file)
    manifest = read_manifest(batch_id)
    directory = job_dir(batch_id)
    video = Path(manifest["sourcePath"])
    g = t._video_geometry(video)
    width, height = round(g["canvasWidth"] * 2/3), round(g["canvasHeight"] * 2/3)
    items = []
    for plan in plans:
        index = plan["index"]
        a, b = plan["startUtteranceIndex"], plan["endUtteranceIndex"]
        start, end = source[a]["start_time"], source[b]["end_time"]
        frames = []
        timeline = d.draft_timeline(plan, source)
        total = timeline[-1]["outputEndMs"]
        hook_duration = sum(x["outputEndMs"]-x["outputStartMs"] for x in timeline if x["kind"] == "hook")
        body_duration = total-hook_duration
        samples = [(f"frame-{i}", hook_duration+round(body_duration*ratio)) for i,ratio in enumerate((.2,.5,.8),1)]
        samples += [("hook", hook_duration//2)] if hook_duration else [("body-opening", min(2500, body_duration//2))]
        samples += [("body-entry", hook_duration+500), ("body-entry-5s", hook_duration+5000),
                    ("output-opening", 400), ("output-5s", 5000), ("output-middle", total//2), ("output-end", total-1000)]
        for label, output_ms in samples:
            output_ms = max(0, min(total-1, output_ms))
            at_ms, kind = d.draft_frame_time(timeline, output_ms)
            path = directory / "review-draft-sticker-frames" / f"D{index}" / f"{label}.jpg"
            t._extract_frame(video, at_ms, path)
            frames.append({"timeMs": at_ms, "outputTimeMs": output_ms, "timelineKind": kind,
                           "path": str(path.resolve()), "sha256": t._file_sha256(path), "part": label})
        asset = t._task_asset(plan["account"], manifest)
        candidates = []
        for zone in t.LAYOUT_POLICY["placementOrder"]:
            placement = approved_placement(asset, width, height, zone)
            bands = t.compatible_subtitle_bands(placement, width, height)
            if bands:
                candidates.append({**placement, "compatibleSubtitleBands": bands})
        for number, candidate in enumerate(candidates, 1):
            candidate["candidateId"] = f"C{number}"
        evidence = fingerprint({"batchId": batch_id, "index": index, "recordId": plan["recordId"],
             "sourceIdentity": d.source_identity(batch_id), "range": [start, end], "frames": frames,
             "asset": asset, "candidates": candidates, "canvas": [width, height]})
        items.append({"index": index, "recordId": plan["recordId"], "title": plan["title"],
            "account": plan["account"][0], "asset": asset, "frameEvidence": frames,
            "candidatePlacements": candidates, "evidenceFingerprint": evidence,
            "minimumFaceGapPixels": t.minimum_face_gap_pixels(height),
            "canvasWidth": width, "canvasHeight": height})
    task = {"batchId": batch_id, "draftMode": "720p-ai-subtitle", "humanSubtitlesApproved": False,
        "policyVersion": POLICY_VERSION, "renderLayoutPlanFingerprint": fingerprint(plans),
        "minimumFaceGapRatio": MINIMUM_FACE_GAP_RATIO,
        "inputFingerprint": fingerprint(rows), "sourceIdentity": d.source_identity(batch_id),
        "reviewDir": str(review_dir) if review_dir else None,
        "recordIds": [r["recordId"] for r in rows], "layoutFile": str(layout_file) if layout_file else None,
        "items": items}
    task["taskFingerprint"] = fingerprint(task)
    write_json(directory / TASK, task)
    old_proposals = read_json(directory / PROPOSALS) if (directory / PROPOSALS).exists() else {}
    if old_proposals.get("taskFingerprint") != task["taskFingerprint"]:
        write_json(directory / PROPOSALS, {"version": t.PROPOSAL_VERSION, "batchId": batch_id,
            "policyVersion": POLICY_VERSION, "renderLayoutPlanFingerprint": task["renderLayoutPlanFingerprint"],
            "taskFingerprint": task["taskFingerprint"], "items": []})
    lines = ["# 720P审核草稿介绍贴片逐条布局", "", "只做草稿布局，不代表人工字幕批准。每条必须查看本条前/中/后三帧，不能借用其他视频判断。",
        "共用正式版比例布局，默认靠左；仅左侧遮脸或净空不足才换右侧，须填写leftPlacementRejected的faceClearance和具体reason。人物左右位置不限制候选侧。",
        "逐条看正文前/中/后、高光、正文入口及实际播放0.4秒/5秒/中点/片尾，覆盖片尾近脸姿态。新通用PNG已含文字四周安全留白，左侧x=0，右侧x=画宽-贴片宽，不额外加边距；大小和纵向位置均由1080P基准等比换算。禁止使用旧样式、记录专属坐标或透明边缘豁免。",
        "每条提案必须选准确candidateId，配套placementZone、scalePercent=100、subtitleBand与其候选一致；rejectedScalePercents=[]。",
        "净空至少3%画高，720×1280至少39px；逐帧检查下巴到贴片可见边缘，将最小保守距离填写faceGapPixels。此为抽帧视觉审核，不是全帧自动检测。",
        "贴片必须在字幕上方。字幕优先standard原位；只有确有必要才用lowered底距22%，须填写subtitleAdjustment（originalPositionRejected=true、reason、previewPath、previewSha256），先核对真实ASS静态预览。",
        "提案使用当前草稿旁路规则；evidenceFingerprint对应本条，scalePercent=100、rejectedScalePercents=[]。",
        "没有安全贴片位须停止并请求本条关闭贴片授权；未获用户明确同意不能输出无贴片草稿，Agent不得自行同意。", ""]
    for item in items:
        lines += [f"## D{item['index']} {item['title']}", "", f"画布{width}x{height}；证据{item['evidenceFingerprint']}"]
        lines += [f"- {x['timeMs']}ms：{x['path']}" for x in item["frameEvidence"]]
    lines += ["", f"完整坐标候选见{TASK}，提案填写{PROPOSALS}。"]
    atomic_write(directory / TASK_MD, "\n".join(lines) + "\n")
    return task


def validate_current(batch_id, task, rows, plans):
    if task.get("policyVersion") != POLICY_VERSION:
        raise d.ReviewDraftError("草稿贴片审核规则已更新，请重新prepare")
    if task["inputFingerprint"] != fingerprint(rows) or task["renderLayoutPlanFingerprint"] != fingerprint(plans) or task["sourceIdentity"] != d.source_identity(batch_id):
        raise d.ReviewDraftError("草稿贴片任务输入已变更，请重新prepare并逐条看帧")
    body = {k: v for k, v in task.items() if k != "taskFingerprint"}
    if fingerprint(body) != task["taskFingerprint"]:
        raise d.ReviewDraftError("草稿贴片任务指纹不一致")
    for item in task["items"]:
        for frame in item["frameEvidence"]:
            if t._file_sha256(Path(frame["path"])) != frame["sha256"]:
                raise d.ReviewDraftError("草稿贴片视觉证据变更")


def apply(batch_id, dry_run=False):
    directory = job_dir(batch_id)
    task = read_json(directory / TASK)
    rows, plans, _ = plans_for(batch_id, task["reviewDir"], task["recordIds"], task["layoutFile"])
    validate_current(batch_id, task, rows, plans)
    by_index = {x["index"]: x for x in task["items"]}
    payload = read_json(directory / PROPOSALS)
    raw_by_index = {x["index"]: x for x in payload["items"]}
    chosen = {}
    for index, raw in raw_by_index.items():
        if raw.get("disabled") is True:
            continue
        candidate = next((c for c in by_index[index]["candidatePlacements"] if c["candidateId"] == raw.get("candidateId")), None)
        if not candidate or any(raw.get(k) != candidate[k] for k in ("placementZone", "scalePercent")) or raw.get("subtitleBand") not in candidate["compatibleSubtitleBands"]:
            raise d.ReviewDraftError(f"D{index}请从任务选择匹配的准确candidateId")
        chosen[index] = candidate
    decisions = t._validate_proposals(payload, plans, batch_id=batch_id,
        plan_fp=fingerprint(plans), task_fingerprint=task["taskFingerprint"], task_items_by_index=by_index,
        subtitle_bands=DRAFT_SUBTITLE_BANDS, visual_policy=POLICY_VERSION,
        disable_authorization_dir=directory, disable_task_file=TASK, persist_disable_request=True)
    compiled = []
    for choice in decisions:
        item = by_index[choice["index"]]
        if choice.get("disabled"):
            compiled.append({**choice, "recordId": item["recordId"], "placementMode": "disabled",
                "positionChanges": 0, "canvasWidth": item["canvasWidth"], "canvasHeight": item["canvasHeight"],
                "subtitleMarginV": subtitle_margin(item["canvasHeight"], choice["subtitleBand"])})
            continue
        asset = t._task_asset([item["account"]], read_manifest(batch_id))
        if asset != item["asset"]:
            raise d.ReviewDraftError("草稿贴片素材已变更")
        placement = {k: v for k, v in chosen[choice["index"]].items() if k not in {"compatibleSubtitleBands"}}
        placement["faceBand"] = choice["faceBand"]
        validate_pair(placement, item["canvasWidth"], item["canvasHeight"], choice["subtitleBand"])
        compiled.append({**asset, **choice, **placement, "recordId": item["recordId"],
             "canvasWidth": item["canvasWidth"], "canvasHeight": item["canvasHeight"],
             "subtitleMarginV": subtitle_margin(item["canvasHeight"], choice["subtitleBand"])})
    result = {"batchId": batch_id, "taskFingerprint": task["taskFingerprint"],
              "renderLayoutPlanFingerprint": fingerprint(plans), "items": compiled}
    result["layoutFingerprint"] = fingerprint(compiled)
    if not dry_run:
        write_json(directory / LAYOUT, result)
    return result


def load(batch_id, rows, plans):
    directory = job_dir(batch_id)
    task = read_json(directory / TASK)
    validate_current(batch_id, task, rows, plans)
    layout = read_json(directory / LAYOUT)
    if layout["taskFingerprint"] != task["taskFingerprint"] or layout["renderLayoutPlanFingerprint"] != fingerprint(plans):
        raise d.ReviewDraftError("草稿贴片布局已过期")
    if layout.get("layoutFingerprint") != fingerprint(layout["items"]):
        raise d.ReviewDraftError("草稿贴片布局被修改")
    expected = {x["index"] for x in plans}
    if {x["index"] for x in layout["items"]} != expected or len(layout["items"]) != len(expected):
        raise d.ReviewDraftError("草稿贴片布局缺项")
    t._validate_proposals({"version": t.PROPOSAL_VERSION, "batchId": batch_id, "policyVersion": POLICY_VERSION,
        "taskFingerprint": task["taskFingerprint"], "renderLayoutPlanFingerprint": fingerprint(plans),
        "items": [{**item, "disabled": item.get("placementMode") == "disabled"} for item in layout["items"]]},
        plans, batch_id=batch_id, plan_fp=fingerprint(plans), task_fingerprint=task["taskFingerprint"],
        task_items_by_index={x["index"]: x for x in task["items"]}, subtitle_bands=DRAFT_SUBTITLE_BANDS,
        visual_policy=POLICY_VERSION, disable_authorization_dir=directory, disable_task_file=TASK)
    if any(x.get("scalePercent") != 100 for x in layout["items"] if x.get("placementMode") != "disabled"):
        raise d.ReviewDraftError("草稿介绍贴片必须使用用户要求的100%原尺寸")
    for item in layout["items"]:
        if item.get("placementMode") == "disabled":
            continue
        if item.get("visualPolicyVersion") != POLICY_VERSION:
            raise d.ReviewDraftError("草稿贴片视觉审核规则已更新，请重新prepare")
        asset = t._task_asset([item["account"]], read_manifest(batch_id))
        if any(item.get(key) != value for key, value in asset.items()):
            raise d.ReviewDraftError("草稿贴片素材已变更，请重新prepare并逐条预检")
        if not is_approved_placement(item, item["canvasWidth"], item["canvasHeight"]):
            raise d.ReviewDraftError("当前贴片不符合已配置素材布局，请重新prepare")
        band = item.get("subtitleBand")
        t.validate_subtitle_adjustment(band, item.get("subtitleAdjustment"))
        if item.get("subtitleMarginV") != subtitle_margin(item["canvasHeight"], band):
            raise d.ReviewDraftError("草稿字幕坐标与审核位置不匹配")
        if type(item.get("faceGapPixels")) is not int or item["faceGapPixels"] < t.minimum_face_gap_pixels(item["canvasHeight"]):
            raise d.ReviewDraftError("草稿缺少至少3%画高的下巴净空审核")
        validate_pair(item, item["canvasWidth"], item["canvasHeight"], band)
    return {x["index"]: x for x in layout["items"]}


def ready(batch_id):
    try:
        task = read_json(job_dir(batch_id) / TASK)
        rows, plans, _ = plans_for(batch_id)
        load(batch_id, rows, plans)
        return True
    except (OSError, KeyError, ValueError, RuntimeError):
        return False


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["prepare", "apply"])
    parser.add_argument("--job", required=True)
    parser.add_argument("--review-dir", type=Path)
    parser.add_argument("--record-id", action="append")
    parser.add_argument("--layout-file", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    try:
        result = prepare(args.job, args.review_dir, args.record_id, args.layout_file) if args.action == "prepare" else apply(args.job, args.dry_run)
    except t.StickerDisableAuthorizationRequired as error:
        import json
        print(json.dumps({"status": "awaiting_user_authorization", **error.request}, ensure_ascii=False))
        print(f"⏸ {error}；草稿未渲染，等待用户明确同意。")
        raise SystemExit(4)
    print(f"草稿贴片{args.action}：{len(result['items'])}条")
