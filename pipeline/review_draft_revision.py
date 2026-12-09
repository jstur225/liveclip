"""Explicit, resumable title-only revisions of already uploaded review drafts.

Old paid cleanup decisions, reports, media and V2 upload receipts are immutable.
Remote writes touch only the three publication fields and append new drafts.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import re
import sys
from pathlib import Path

from . import review_draft as d, review_draft_sticker as stickers, title_agent, title_layout
from .core.job import job_dir, read_manifest
from .core.execution_lock import execution_lock
from .core.utils import read_json, write_json, run_cmd
from .isolated_agent import fingerprint, run_task
from .topic_rounds import current_round

TEXT_FIELDS = ("标题", "视频号短标题", "视频号视频描述")
ATTACHMENT = d.POLICY["attachmentField"]
VOLATILE_FIELDS = {"修改人", "最后更新时间", "录入时间", "记录 ID"}


def directory(batch_id, request_id):
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,96}", request_id):
        raise d.ReviewDraftError("草稿修订request-id不合法")
    return job_dir(batch_id) / "draft-title-revisions" / request_id


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def record_path(batch_id, record_id):
    base, table, _ = d.f._target(batch_id)
    return f"/bitable/v1/apps/{base}/tables/{table}/records/{record_id}"


def protected_fields(fields):
    return {k: v for k, v in fields.items() if k not in {*TEXT_FIELDS, ATTACHMENT, *VOLATILE_FIELDS}}


def assert_remote(record, item, expected_text):
    """Compare human fields immediately before each narrow write."""
    fields = record["fields"]
    if (record["record_id"] != item["recordId"]
            or protected_fields(fields) != protected_fields(item["beforeFields"])
            or any(d.f._text_field(fields.get(k)) != expected_text[k] for k in TEXT_FIELDS)):
        raise d.ReviewDraftError(f"D{item['index']}远端人工字段已变化，保留现值，停止本条修订")


def _read(batch_id, request_id):
    folder = directory(batch_id, request_id)
    request = read_json(folder / "request.json")
    if (request.get("batchId") != batch_id or request.get("requestId") != request_id
            or request.get("fingerprint") != fingerprint({k: v for k, v in request.items() if k != "fingerprint"})):
        raise d.ReviewDraftError("草稿修订请求指纹不一致")
    manifest = read_manifest(batch_id)
    orch = manifest.get("orchestration") or {}
    if (manifest["stage"] != "awaiting_selection" or orch.get("runId") != request["runId"]
            or current_round(manifest) != request["topicRound"] or orch.get("selectedIndexes")
            or orch.get("state") not in {"needs_codex", "waiting_topic_review"}
            or (orch.get("state") == "needs_codex" and orch.get("incidentId") != request["incidentId"])
            or d.source_identity(batch_id) != request["sourceIdentity"]):
        raise d.ReviewDraftError("草稿修订的轮次、素材、渲染规则或运行状态已变，停止执行")
    for name, expected in request["protectedArtifacts"].items():
        if sha(job_dir(batch_id) / name) != expected:
            raise d.ReviewDraftError(f"草稿原始凭证变化：{name}")
    source = read_json(job_dir(batch_id) / "semantic-source.json")["result"]["utterances"]
    return folder, request, manifest, source


def prepare(batch_id, request_id, incident_id):
    folder = directory(batch_id, request_id)
    if (folder / "request.json").exists():
        return _read(batch_id, request_id)[1]
    manifest = read_manifest(batch_id)
    orch = manifest.get("orchestration") or {}
    if (not incident_id or manifest["stage"] != "awaiting_selection" or orch.get("state") != "needs_codex"
            or orch.get("incidentId") != incident_id or orch.get("selectedIndexes")):
        raise d.ReviewDraftError("须在指定诊断的人工审核前断点准备草稿修订")
    from .formal_v2 import load_state
    state = load_state(manifest)
    if not state or state["phase"] != "uploaded":
        raise d.ReviewDraftError("本入口只修订已完成上传的V2草稿")
    historical = read_json(job_dir(batch_id) / d.REPORT)
    if not historical.get("complete") or {x["recordId"] for x in historical["outputs"]} != set(state["passedRecordIds"]):
        raise d.ReviewDraftError("旧草稿报告范围与V2凭证不一致")
    local_rows = {str(x["index"]): x for x in read_json(job_dir(batch_id) / "feishu-rows.json")["rows"]}
    items = []
    for output in sorted(historical["outputs"], key=lambda x: x["index"]):
        old_input = Path(output["videoFile"]).parents[1] / "input.json"
        original = read_json(old_input)
        record = d.f._api("GET", record_path(batch_id, output["recordId"]))["record"]
        current = d.view(record)
        old_row = original["row"]
        changes = [k for k, v in old_row.items() if current.get(k) != v]
        before_text = {k: d.f._text_field(record["fields"].get(k)) for k in TEXT_FIELDS}
        local = local_rows[str(output["index"])]
        if changes or before_text["视频号短标题"] != local.get("shortTitle", "") or before_text["视频号视频描述"] != local.get("videoDescription", ""):
            raise d.ReviewDraftError(f"D{output['index']}存在既有人工修改；保留原值，需明确该条修订范围：{changes}")
        if sha(output["videoFile"]) != output["media"]["sha256"]:
            raise d.ReviewDraftError("历史草稿文件与上传凭证不一致")
        items.append({"index": output["index"], "recordId": output["recordId"], "beforeFields": record["fields"],
            "beforeText": before_text, "originalRow": old_row, "originalPlan": original["plan"],
            "historicalOutput": output, "originalInput": str(old_input), "originalInputSha256": sha(old_input)})
    request = {"version": 1, "batchId": batch_id, "requestId": request_id, "incidentId": incident_id,
        "runId": orch["runId"], "topicRound": current_round(manifest), "sourceIdentity": d.source_identity(batch_id),
        "humanSubtitlesApproved": False, "items": items,
        "protectedArtifacts": {name: sha(job_dir(batch_id) / name) for name in (
            d.REPORT, "review-draft-subtitle-plan.json", "review-draft-subtitle-task.json",
            "review-draft-subtitle-proposals.json", "review-draft-duration-report.json", "semantic-plan.json")}}
    request["fingerprint"] = fingerprint(request)
    write_json(folder / "request.json", request)
    # Validate actual immutable worker evidence before reusing any cleanup.
    base_plans(batch_id, request_id)
    return request


def base_plans(batch_id, request_id):
    _, request, manifest, source = _read(batch_id, request_id)
    rows = [x["originalRow"] for x in request["items"]]
    for item in request["items"]:
        if sha(item["originalInput"]) != item["originalInputSha256"]:
            raise d.ReviewDraftError("原草稿编译输入变化，不能复用清理")
    plans = d.compile_cleaned_plans(batch_id, rows, source, manifest, require_title_layout=False)
    def playback(plan):
        return {k: plan[k] for k in ("startUtteranceIndex", "endUtteranceIndex", "hook", "cleanup", "draftSubtitles")}
    for plan, item in zip(plans, request["items"]):
        if playback(plan) != playback(item["originalPlan"]):
            raise d.ReviewDraftError("修订改变了旧稿正文、删留或时间轴，拒绝按仅改标题执行")
    return rows, plans


def generate(batch_id, request_id, *, execute=run_task):
    folder, request, manifest, _ = _read(batch_id, request_id)
    rows, plans = base_plans(batch_id, request_id)
    path = folder / "titles.json"
    result = read_json(path) if path.exists() else {"requestFingerprint": request["fingerprint"], "items": []}
    if result["requestFingerprint"] != request["fingerprint"]:
        raise d.ReviewDraftError("标题生成范围不匹配")
    completed = {x["recordId"]: x for x in result["items"]}
    reviewed = {x["topicIndex"]: x for x in read_json(job_dir(batch_id) / "topic-review-report.json")["items"]}
    lexicon = title_agent.load_publish_lexicon()
    reserved = []
    for row, plan, item in zip(rows, plans, request["items"]):
        if row["recordId"] in completed:
            reserved.append(completed[row["recordId"]]["title"])
            continue
        assert_remote(d.f._api("GET", record_path(batch_id, row["recordId"]))["record"], item, item["beforeText"])
        # Use only sentences actually kept in the uploaded draft, not removed speech.
        speech = [{"start_time": s["sourceStartMs"], "end_time": s["sourceEndMs"], "text": s["text"]} for s in plan["draftSubtitles"]]
        original = reviewed[row["index"]]
        candidate = {**original["effectiveCandidate"], "startUtteranceIndex": 0, "endUtteranceIndex": len(speech)-1,
            "publishTitle": title_agent.build_video_description(row["title"], []),
            "shortTitle": item["beforeText"]["视频号短标题"]}
        def call(task, prompt, material):
            write_json(folder / "title-requests" / f"{task}.json", {"instructions": prompt, "material": material})
            return execute(folder, task, prompt, material, max_input_bytes=title_agent.title_method.MAX_INPUT_BYTES)
        effective, sessions = title_agent.prepare_review_title(batch_id, candidate, speech,
            original["bodyReview"]["takeaway"], call, reserved_titles=reserved, publish_lexicon=lexicon)
        formatted, = title_agent._final_plan([effective], [effective["titleAudit"]], manifest["ipProfile"], publish_lexicon=lexicon)
        entry = {"index": row["index"], "recordId": row["recordId"], "title": effective["publishTitle"],
            "fields": {"标题": formatted["title"], "视频号短标题": formatted["shortTitle"], "视频号视频描述": formatted["videoDescription"]},
            "titleAudit": effective["titleAudit"], "sessions": sessions, "bodyFingerprint": fingerprint(speech)}
        result["items"].append(entry)
        result["fingerprint"] = fingerprint({k: v for k, v in result.items() if k != "fingerprint"})
        write_json(path, result)
        reserved.append(entry["title"])
        print(f"[草稿标题修订] D{row['index']} {entry['title']}", flush=True)
    return result


def targets(batch_id, request_id):
    folder, request, _, _ = _read(batch_id, request_id)
    result = read_json(folder / "titles.json")
    if (result.get("requestFingerprint") != request["fingerprint"]
            or result.get("fingerprint") != fingerprint({k: v for k, v in result.items() if k != "fingerprint"})):
        raise d.ReviewDraftError("草稿新标题指纹变化")
    by_id = {x["recordId"]: x for x in result["items"]}
    if set(by_id) != {x["recordId"] for x in request["items"]} or len(by_id) != len(result["items"]):
        raise d.ReviewDraftError("草稿新标题缺项")
    rows, plans = base_plans(batch_id, request_id)
    for row, plan in zip(rows, plans):
        choice = by_id[row["recordId"]]
        speech = [{"start_time": x["sourceStartMs"], "end_time": x["sourceEndMs"], "text": x["text"]}
                  for x in plan["draftSubtitles"]]
        if choice.get("bodyFingerprint") != fingerprint(speech):
            raise d.ReviewDraftError("修订标题不对应当前草稿实际正文")
        candidate = {"topicIndex": row["index"], "startUtteranceIndex": 0, "endUtteranceIndex": len(speech)-1}
        title_agent.validate_title_payload({"batchId": batch_id,
            "sourceFingerprint": title_agent.source_fingerprint(speech),
            "formulaLibraryFingerprint": title_agent.formula_library_fingerprint(),
            "proposals": [choice["titleAudit"]]}, [candidate], speech, batch_id=batch_id,
            source_fp=title_agent.source_fingerprint(speech), formula_fp=title_agent.formula_library_fingerprint(),
            require_method_plan=True)
        if (choice["title"] != choice["titleAudit"]["title"]
                or choice["fields"]["标题"] != f"D{row['index']}｜{choice['title']}"
                or choice["fields"]["视频号短标题"] != choice["titleAudit"]["shortTitle"]
                or choice["fields"]["视频号视频描述"].splitlines()[0] != choice["title"]):
            raise d.ReviewDraftError("修订主标题、短标题、描述与已验证提案不一致")
        row["title"] = choice["fields"]["标题"]
        plan.update(title=choice["title"], titleLines=[choice["title"]],
                    feishuTitle=choice["fields"]["标题"] + "｜标题修订720P审核草稿")
    return rows, plans, by_id


def layout(batch_id, request_id, proposals):
    folder, request, manifest, _ = _read(batch_id, request_id)
    _, plans, _ = targets(batch_id, request_id)
    items = title_layout.validate_layout_payload({"batchId": batch_id, "policyVersion": title_layout.POLICY_VERSION,
        "inputPlanFingerprint": fingerprint(plans), "items": read_json(proposals)}, plans,
        batch_id=batch_id, approved_fp=fingerprint(plans), fingerprint_field="inputPlanFingerprint",
        max_lines=title_layout._video_geometry(manifest)["maxTitleLines"])
    write_json(folder / "title-layout.json", {"requestFingerprint": request["fingerprint"],
        "inputPlanFingerprint": fingerprint(plans), "items": items, "fingerprint": fingerprint(items)})
    return items


def visual_plans(batch_id, request_id):
    folder, request, _, _ = _read(batch_id, request_id)
    rows, plans, by_id = targets(batch_id, request_id)
    selected = read_json(folder / "title-layout.json")
    if (selected["requestFingerprint"] != request["fingerprint"] or selected["inputPlanFingerprint"] != fingerprint(plans)
            or selected["fingerprint"] != fingerprint(selected["items"])):
        raise d.ReviewDraftError("修订标题布局已变更")
    for plan in plans:
        choice = next(x for x in selected["items"] if x["index"] == plan["index"])
        plan.update(titleLines=choice["lines"], titleHighlightPhrase=choice["highlightPhrase"],
                    titleRequiredLineCount=choice["requiredLineCount"], titleLayoutPolicyVersion=title_layout.POLICY_VERSION,
                    titleLayoutReason=choice["reason"])
    return rows, plans, by_id


def prepare_visual(batch_id, request_id):
    folder, _, manifest, source = _read(batch_id, request_id)
    rows, plans, _ = visual_plans(batch_id, request_id)
    return stickers.prepare_plans(batch_id, rows, plans, source, manifest, folder)


def apply_visual(batch_id, request_id, *, dry_run=False):
    folder, _, _, _ = _read(batch_id, request_id)
    rows, plans, _ = visual_plans(batch_id, request_id)
    return stickers.apply_plans(batch_id, rows, plans, read_json(folder / stickers.TASK),
        read_json(folder / stickers.PROPOSALS), folder, dry_run=dry_run)


def render_plans(batch_id, request_id, *, provisional=False):
    folder, _, _, _ = _read(batch_id, request_id)
    rows, plans, _ = visual_plans(batch_id, request_id)
    if provisional:
        placements = {x["index"]: x for x in apply_visual(batch_id, request_id, dry_run=True)["items"]}
    else:
        placements = stickers.load(batch_id, rows, plans, directory=folder)
    for plan in plans:
        placement = placements[plan["index"]]
        if placement.get("placementMode") == "disabled":
            raise d.ReviewDraftError("标题修订不自动关闭贴片；须走单独明确授权")
        plan["teacherSticker"] = placement
        plan["reviewDraft"]["stickerRequired"] = True
        plan["subtitles"].update(marginV=placement["subtitleMarginV"], positionBand=placement["subtitleBand"])
    return rows, plans


def render(batch_id, request_id, *, preview=False):
    folder, request, manifest, _ = _read(batch_id, request_id)
    rows, plans = render_plans(batch_id, request_id, provisional=preview)
    report = {"batchId": batch_id, "requestId": request_id, "requestFingerprint": request["fingerprint"],
              "humanSubtitlesApproved": False, "outputs": [], "complete": False}
    with d.draft_lock(batch_id), d.serial_draft_lock(batch_id):
        for row, plan, item in zip(rows, plans, request["items"]):
            _read(batch_id, request_id)
            assert_remote(d.f._api("GET", record_path(batch_id, row["recordId"]))["record"], item, item["beforeText"])
            key = fingerprint(plan)[:20]
            work = folder / "renders" / f"D{row['index']}-{key}"
            plan_file = work / "draft-plan.json"
            write_json(plan_file, [plan])
            output = work / ("preview" if preview else "out")
            receipt_file = work / "render-receipt.json"
            if preview or not receipt_file.exists():
                command = [str(d.NODE_EXE), str(d.ROOT / "scripts/newcut.mjs"), "render", "--video", manifest["sourcePath"],
                    "--transcript", str(job_dir(batch_id) / "semantic-source.json"), "--plan", str(plan_file),
                    "--output", str(output), "--review-draft", "720p"]
                if preview:
                    command += ["--plan-only", "true"]
                run_cmd(command, cwd=d.ROOT, log_file=work / ("preview.log" if preview else "render.log"), timeout=10800)
            resolved = read_json(output / "edit-plans.json")[0]
            if preview:
                report["outputs"].append({"index": row["index"], "recordId": row["recordId"], "work": str(work),
                                          "subtitleFile": resolved["subtitleFile"]})
                continue
            video = Path(resolved["videoFile"])
            media = d.probe(video)
            _read(batch_id, request_id)
            if abs(media["durationSeconds"] - resolved["editPlan"]["outputDurationMs"] / 1000) > .25:
                raise d.ReviewDraftError("修订草稿时长与计划不一致")
            saved = read_json(receipt_file) if receipt_file.exists() else None
            if saved and media != saved["media"]:
                raise d.ReviewDraftError("修订草稿断点媒体变化")
            entry = {"index": row["index"], "recordId": row["recordId"], "videoFile": str(video), "media": media,
                     "planFingerprint": fingerprint(plan), "work": str(work), "humanSubtitlesApproved": False}
            write_json(receipt_file, entry)
            report["outputs"].append(entry)
            write_json(folder / "render-report.json", report)
            print(f"[修订草稿] D{row['index']} {'真实ASS预检' if preview else '编码完成'}", flush=True)
    report["complete"] = True
    write_json(folder / ("preview-report.json" if preview else "render-report.json"), report)
    return report


def publish(batch_id, request_id):
    folder, request, _, _ = _read(batch_id, request_id)
    _, _, choices = targets(batch_id, request_id)
    report = read_json(folder / "render-report.json")
    if not report.get("complete") or report["requestFingerprint"] != request["fingerprint"]:
        raise d.ReviewDraftError("修订草稿尚未完整渲染")
    ids = {x["recordId"] for x in request["items"]}
    if {x["recordId"] for x in report["outputs"]} != ids or len(report["outputs"]) != len(ids):
        raise d.ReviewDraftError("修订渲染范围缺项或重复")
    qa = read_json(folder / "visual-qa.json")
    if (qa.get("requestFingerprint") != request["fingerprint"] or qa.get("renderReportFingerprint") != fingerprint(report)
            or qa.get("passed") is not True):
        raise d.ReviewDraftError("缺少绑定本次媒体和真实预览的视觉验收")
    qa_by_id = {x["recordId"]: x for x in qa.get("items", [])}
    if set(qa_by_id) != ids:
        raise d.ReviewDraftError("修订视觉验收记录缺项")
    for output in report["outputs"]:
        reviewed = qa_by_id[output["recordId"]]
        if (reviewed.get("mediaSha256") != output["media"]["sha256"]
                or len({frame["path"] for frame in reviewed.get("frames", [])}) < 4):
            raise d.ReviewDraftError("修订视频视觉验收未绑定真实媒体及至少四张输出帧")
        if any(sha(frame["path"]) != frame["sha256"] for frame in reviewed["frames"]):
            raise d.ReviewDraftError("修订视觉验收帧已变化")
    base, _, _ = d.f._target(batch_id)
    completed = []
    with d.draft_lock(batch_id):
        for item, output in zip(request["items"], report["outputs"]):
            _read(batch_id, request_id)
            if item["recordId"] != output["recordId"] or sha(output["videoFile"]) != output["media"]["sha256"]:
                raise d.ReviewDraftError("修订输出身份或媒体指纹不一致")
            state_path = folder / "publication" / f"{item['recordId']}.json"
            state = read_json(state_path) if state_path.exists() else {}
            fields = choices[item["recordId"]]["fields"]
            path = record_path(batch_id, item["recordId"])
            record = d.f._api("GET", path)["record"]
            actual = {k: d.f._text_field(record["fields"].get(k)) for k in TEXT_FIELDS}
            if actual == fields:
                assert_remote(record, item, fields)
            else:
                assert_remote(record, item, item["beforeText"])
                if state.get("textAttempted"):
                    raise d.ReviewDraftError("文案写入结果未知且回读不匹配，禁止盲重写")
            # Upload first: a failed upload must leave all visible text intact.
            token = d.upload_media(Path(output["videoFile"]), base, Path(output["work"]) / "upload-state.json")
            _read(batch_id, request_id)
            record = d.f._api("GET", path)["record"]
            actual = {k: d.f._text_field(record["fields"].get(k)) for k in TEXT_FIELDS}
            if actual == fields:
                assert_remote(record, item, fields)
            else:
                assert_remote(record, item, item["beforeText"])
                if state.get("textAttempted"):
                    raise d.ReviewDraftError("文案写入结果未知且回读不匹配，禁止盲重写")
                state["textAttempted"] = True
                write_json(state_path, state)
                _read(batch_id, request_id)
                d.f._api("PUT", path, {"fields": fields})
                assert_remote(d.f._api("GET", path)["record"], item, fields)
            record = d.f._api("GET", path)["record"]
            assert_remote(record, item, fields)
            existing = record["fields"].get(ATTACHMENT) or []
            old_tokens = [a["file_token"] for a in existing]
            if token not in old_tokens:
                if state.get("attachmentAttempted"):
                    raise d.ReviewDraftError("附件写入结果未知，保留文件和token，禁止重复覆盖")
                state.update(attachmentAttempted=True, beforeAttachmentTokens=old_tokens, fileToken=token)
                write_json(state_path, state)
                _read(batch_id, request_id)
                d.f._api("PUT", path, {"fields": {ATTACHMENT: [{"file_token": t} for t in [*old_tokens, token]]}})
            after = d.f._api("GET", path)["record"]
            assert_remote(after, item, fields)
            after_tokens = [a["file_token"] for a in after["fields"].get(ATTACHMENT, [])]
            if not set([*old_tokens, token]) <= set(after_tokens):
                raise d.ReviewDraftError("新草稿挂载或原附件保留回读不一致")
            state.update(confirmed=True, fileToken=token, afterAttachmentTokens=after_tokens)
            write_json(state_path, state)
            completed.append({**output, "fileToken": token, "retainedVisibleTokens": old_tokens})
            write_json(folder / "publication-report.json", {"complete": False, "outputs": completed})
    result = {"batchId": batch_id, "requestId": request_id, "requestFingerprint": request["fingerprint"],
              "complete": True, "humanSubtitlesApproved": False, "outputs": completed}
    write_json(folder / "publication-report.json", result)
    return result


def main():
    d.ensure_utf8_stdout()
    parser = argparse.ArgumentParser(description="明确请求的V2已上传草稿标题修订，不修改旧清理/报告/附件")
    parser.add_argument("action", choices=["prepare", "generate", "layout", "prepare-visual", "apply-visual", "preview", "render", "publish"])
    parser.add_argument("--job", required=True)
    parser.add_argument("--request-id", required=True)
    parser.add_argument("--incident-id")
    parser.add_argument("--proposals", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    with execution_lock(directory(args.job, args.request_id) / "revision.guard"):
        dispatch(args)
    print(f"修订动作完成：{args.action}")


def dispatch(args):
    if args.action == "prepare":
        result = prepare(args.job, args.request_id, args.incident_id)
    elif args.action == "generate":
        result = generate(args.job, args.request_id)
    elif args.action == "layout":
        result = layout(args.job, args.request_id, args.proposals)
    elif args.action == "prepare-visual":
        result = prepare_visual(args.job, args.request_id)
    elif args.action == "apply-visual":
        result = apply_visual(args.job, args.request_id, dry_run=args.dry_run)
    elif args.action in {"preview", "render"}:
        result = render(args.job, args.request_id, preview=args.action == "preview")
    else:
        result = publish(args.job, args.request_id)
    return result


if __name__ == "__main__":
    main()
