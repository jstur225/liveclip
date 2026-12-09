"""Explicit historical-source rerun: new batch, fresh titles, binary blind review.

Never invokes the controller, selection freeze, clipping, rendering or messaging.
"""
from __future__ import annotations

import argparse
import copy
import json
import os
from pathlib import Path
import shutil
import time
import threading

from . import config
from .core.job import create_job, job_dir, read_manifest, update_manifest
from .core.utils import ms_to_clock, read_json, write_json
from .isolated_agent import IsolatedAgentError, fingerprint, run_task
from .isolated_topics import POLICY, run as generate, source_rows, human_review_required
from .topic_review import load_report, locked_highlight, run as review
from .review_presentation import presentation, brief_acceptance_reason, brief_rejection_reason
from .title_agent import (FORMULA_LIBRARY, formula_library_fingerprint,
                          TitleProposalError, validate_title_payload, build_publish_tags,
                          title_writing_instructions, title_generation_fingerprint)
from .publish_text_policy import build_video_description
from . import title_method
from .topic_agent import source_fingerprint
from .source_display import source_from_manifest


def derive(parent_id: str) -> str:
    parent = read_manifest(parent_id)
    source = job_dir(parent_id) / "semantic-source.json"
    utterances = read_json(source)["result"]["utterances"]
    if not (parent.get("artifacts") or {}).get("correctionSurfaceReadyForTopics"):
        raise IsolatedAgentError("母批次未记录纠错完成，不复用未经确认的转录")
    new = create_job(parent["sourcePath"], ip_profile=parent["ipProfile"])
    batch_id = new["batchId"]
    directory = job_dir(batch_id)
    shutil.copyfile(source, directory / "semantic-source.json")
    # Only source metadata is inherited. Old candidates, labels and review files
    # are never read or copied by this entry point.
    new["stage"] = "corrected"
    new["isolatedTopics"] = {**POLICY, "sourceWindowBytes": 60000,
                              "requestBytes": 76000, "binaryDecisions": True}
    from .subtitle_adjudication import POLICY_KEY, SOURCE_BACKUP
    parent_dir = source.parent
    raw = parent_dir / SOURCE_BACKUP
    if raw.exists():
        new["isolatedTopics"][POLICY_KEY] = True
        shutil.copyfile(raw, directory / SOURCE_BACKUP)
        for name in ("correction-audit-lexicon.json", "correction-lexicon.json"):
            if (parent_dir / name).exists():
                shutil.copyfile(parent_dir / name, directory / name)
    from .subtitle_recheck import POLICY as subtitle_policy
    new["subtitleRecheck"] = dict(subtitle_policy)
    new["derivation"] = {"parentBatchId": parent_id, "purpose": "fresh-topics-and-blind-review",
        "sourceFingerprint": source_fingerprint(utterances), "inputFiles": ["semantic-source.json"],
        "excluded": ["oldCandidates", "oldTitles", "oldHighlights", "oldTeacherLabels"],
        "productionDisabled": True}
    new["artifacts"] = {key: copy.deepcopy(parent.get("artifacts", {}).get(key)) for key in (
        "durationMs", "mediaDurationMs", "sourceProvenance", "sourceRange",
        "correctionSurfaceReadyForTopics")}
    new["artifacts"]["utterances"] = len(utterances)
    origin = (parent.get("orchestration") or {}).get("origin") or {}
    new["orchestration"] = {"state": "manual_topic_rerun", "origin": {
        key: copy.deepcopy(origin[key]) for key in (
            "chatId", "originalFilename", "materialType", "ipId", "ipTeacher") if key in origin}}
    write_json(directory / "manifest.json", new)
    return batch_id


def execute_batch(batch_id: str, *, publish=False, execute=run_task) -> dict:
    manifest = read_manifest(batch_id)
    if not manifest.get("derivation", {}).get("productionDisabled"):
        raise IsolatedAgentError("只允许明确登记的派生选题批次")
    directory = job_dir(batch_id)
    stats_path = directory / "execution-stats.json"
    stats = read_json(stats_path) if stats_path.exists() else {"tasks": {}, "stages": {}}
    stats_lock = threading.Lock()

    def call(folder, task_id, instructions, material):
        # Fixed branding tags are not semantic evidence for the new generation.
        material = {key: value for key, value in material.items() if key != "fixedTags"}
        started = time.monotonic()
        task_budget = title_method.request_budget(material, 76000)
        path = folder / "isolated-tasks" / (task_id + ".json")
        cached = path.exists()
        print(f"[任务] {task_id} {'恢复收据' if cached else '新进程'}", flush=True)
        try:
            result = execute(folder, task_id, instructions, material, max_input_bytes=task_budget)
        except IsolatedAgentError as error:
            if "JSONDecodeError" not in str(error):
                raise
            with stats_lock:
                stats.setdefault("formatRetries", []).append(task_id)
                write_json(stats_path, stats)
            result = execute(folder, task_id + "-format2", instructions +
                "\n上次输出未构成合法JSON；本次只输出一个完整可解析JSON对象，不要代码围栏，不要解释。",
                material, max_input_bytes=task_budget)
        with stats_lock:
            previous = stats["tasks"].get(task_id) or {}
            if previous.get("sessionId") == result["sessionId"]:
                previous["cacheHits"] = previous.get("cacheHits", 0) + 1
            else:
                stats["tasks"][task_id] = {"sessionId": result["sessionId"], "model": result.get("model"),
                    "seconds": round(time.monotonic() - started, 2), "receiptAlreadyExisted": cached}
            write_json(stats_path, stats)
        return result

    def timed(name, action):
        started = time.monotonic()
        result = action()
        stats["stages"][name] = round(time.monotonic() - started, 2)
        write_json(stats_path, stats)
        return result

    formula_fp = formula_library_fingerprint()
    formula = FORMULA_LIBRARY.read_text(encoding="utf-8")

    def title(candidate, prefix, isolated_call):
        number = candidate["topicIndex"]
        instructions = ("为当前完整切片一起准备主标题和视频号短标题。\n"
            + title_writing_instructions() + "\n"
            "参考公式库选择合适公式，禁止为了公式夸大。返回JSON对象含proposals数组，只有一条："
            '{"topicIndex":编号,"title":"标题","shortTitle":"短标题","formulaId":1到75,'
            '"evidence":"片段连续原话摘录","reason":"至少6字的采用理由"}。\n公式库：\n' + formula)
        material = {"topicIndex": number, "account": candidate["account"],
            "titleMethod": {"version": title_method.VERSION, "fingerprint": title_generation_fingerprint()},
            "body": source_rows(utterances, candidate["startUtteranceIndex"], candidate["endUtteranceIndex"])}
        if candidate.get("repairDirective"):
            material["repairInstruction"] = candidate["repairDirective"]
        receipt = isolated_call(f"{prefix}title-{number:04d}", instructions, material)
        def validate_title(receipt):
            payload = {**receipt["result"], "batchId": batch_id, "sourceFingerprint": source_fingerprint(utterances),
                       "formulaLibraryFingerprint": formula_fp}
            return validate_title_payload(payload, [candidate], utterances, batch_id=batch_id,
                source_fp=source_fingerprint(utterances), formula_fp=formula_fp, require_method_plan=True)[0]
        try:
            checked = validate_title(receipt)
        except TitleProposalError as error:
            receipt = isolated_call(f"{prefix}title-{number:04d}-schema2", instructions +
                "\n上次输出字段未通过校验。仅修正具体错误，不改原文范围。",
                {**material, "previousResult": receipt["result"], "validationError": str(error)})
            checked = validate_title(receipt)
        return {**candidate, "publishTitle": checked["title"], "shortTitle": checked["shortTitle"],
                "titleAudit": checked, "titleSessionId": receipt["sessionId"]}

    if manifest["stage"] in {"corrected", "sanitized"}:
        timed("generation", lambda: generate(batch_id, execute=call))
    utterances = read_json(directory / "semantic-source.json")["result"]["utterances"]
    if not (directory / "topic-review-report.json").exists():
        prepare_title = None if manifest["isolatedTopics"].get("bodyFirstReview") is True else title
        timed("review", lambda: review(batch_id, execute=call, prepare_candidate=prepare_title, binary=True, workers=2))
    report = load_report(batch_id)
    from .subtitle_recheck import enabled as recheck_enabled, PENDING_TEXT, ROW_KEY
    previous_path = directory / "feishu-rows.json"
    previous = read_json(previous_path)["rows"] if previous_path.exists() else []
    previous_by_index = {int(row["index"]): row for row in previous}
    from .subtitle_recheck import artifact_is_current as recheck_current
    preserve_corrected = bool(previous and recheck_enabled(manifest) and recheck_current(batch_id, previous))
    rows = []
    for item in report["items"]:
        candidate = item["effectiveCandidate"]
        a, b = candidate["startUtteranceIndex"], candidate["endUtteranceIndex"]
        yes = item["decision"] == "pass"
        display_title = candidate.get("publishTitle") or candidate["coreViewpoint"]
        rows.append({"batchId": batch_id, "index": item["topicIndex"],
            "title": f"D{item['topicIndex']}｜{display_title}",
            "shortTitle": candidate.get("shortTitle", ""),
            "videoDescription": build_video_description(
                display_title, build_publish_tags(candidate, manifest["ipProfile"])),
            "coreViewpoint": candidate["coreViewpoint"], "account": candidate["account"],
            "content": "\n".join(f"[{ms_to_clock(u['start_time'], with_ms=False)}] {u['text']}" for u in utterances[a:b+1]),
            "uRange": f"U{a:04d} - U{b:04d}",
            "source": source_from_manifest(manifest, utterances[a]["start_time"], utterances[b]["end_time"]),
            "materialType": manifest.get("orchestration", {}).get("origin", {}).get("materialType", ""),
            "highlightContent": locked_highlight(candidate, utterances),
            "status": ("待选" if human_review_required(manifest) else "选中") if yes else "AI弃选",
            "productionProgress": ("待老师选题" if human_review_required(manifest) else "待真人剪辑审字幕") if yes else "未选中·不制作",
            "progressNote": (f"AI结论：{'要' if yes else '不要'}"
                + f"；原因：{brief_acceptance_reason(item) if yes else brief_rejection_reason(item)}"
                + "；本轮仅选题审核，未启动制作。"),
            **presentation(item, report, utterances)})
        rows[-1]["aiReviewOpinion"] = f"结论：{'要' if yes else '不要'}\n" + rows[-1]["aiReviewOpinion"]
        if yes and recheck_enabled(manifest):
            rows[-1][ROW_KEY] = previous_by_index.get(item["topicIndex"], {}).get(ROW_KEY, PENDING_TEXT)
            if preserve_corrected:
                for key in ("content", "highlightContent"):
                    rows[-1][key] = previous_by_index[item["topicIndex"]][key]
    write_json(directory / "feishu-rows.json", {"batchId": batch_id, "rows": rows})
    if publish and rows:
        timed("publish", lambda: publish_rows(batch_id, rows, report))
    subtitle_report = None
    if rows and recheck_enabled(manifest):
        from .subtitle_recheck import run as recheck_run, publish as recheck_publish
        before = None
        if publish:
            from .feishu_sync import fetch_remote_rows
            before = fetch_remote_rows(batch_id)
        subtitle_report = timed("subtitleRecheck", lambda: recheck_run(batch_id, rows=rows, execute=call))
        if publish:
            recheck_publish(batch_id, before)
    generation_audit = read_json(directory / "topic-generation-audit.json")
    completed_tasks = len(list((directory / "isolated-tasks").glob("*.json")))
    failed_tasks = len(list((directory / "isolated-tasks" / "failed").glob("*.json")))
    if (directory / "initial-run-failure.json").exists():
        failed_tasks += 1
    summary = {"batchId": batch_id, "parentBatchId": manifest["derivation"]["parentBatchId"],
        "candidateCount": len(rows), "要": report["counts"]["pass"], "不要": report["counts"]["reject"],
        "repairs": sum(bool(item["repairHistory"]) for item in report["items"]),
        "repairedAndAccepted": sum(item["decision"] == "pass" and bool(item["repairHistory"]) for item in report["items"]),
        "generationRejectionCount": generation_audit.get("generationRejectionCount", 0),
        "windowProposalCount": sum(item["count"] for item in generation_audit["coverage"]) + generation_audit.get("generationRejectionCount", 0),
        "modelTaskCount": completed_tasks + failed_tasks,
        "completedModelTasks": completed_tasks, "failedWorkerAttempts": failed_tasks,
        "schemaCorrectionTasks": len(list((directory / "isolated-tasks").glob("*schema*.json"))),
        "reportFile": str(directory / "topic-review-report.json"), "published": publish and bool(rows)}
    if subtitle_report is not None:
        summary["subtitleRecheckStatus"] = subtitle_report["status"]
        summary["subtitleDoubtCount"] = sum(len(item["issues"]) for item in subtitle_report["items"])
    write_json(directory / "rerun-summary.json", summary)
    update_manifest(batch_id, artifacts={"rerunSummary": "rerun-summary.json", "feishuRows": "feishu-rows.json"})
    return summary


def publish_rows(batch_id: str, rows: list, report: dict):
    from . import feishu_sync as f
    base, table, _ = f._target(batch_id)
    fields = list(f._selection_fields(base, table))
    by_name = {item["field_name"]: item for item in fields}
    from .subtitle_recheck import enabled as recheck_enabled
    if recheck_enabled(read_manifest(batch_id)):
        f.require_subtitle_doubt_field(base, table)
    if by_name.get("AI审核结论", {}).get("type") != 3 or by_name.get("AI审核意见", {}).get("type") != 1:
        raise IsolatedAgentError("AI审核两列类型与约定不符，未写入")
    write_json(job_dir(batch_id) / "feishu-fields-before.json", fields)
    before = f.fetch_remote_rows(batch_id)
    if not (job_dir(batch_id) / "feishu-before.json").exists():
        write_json(job_dir(batch_id) / "feishu-before.json", before)
    existing = {int(row["index"]): row for row in before}
    if len(existing) != len(before):
        raise IsolatedAgentError("派生批次序号重复，拒绝追加")
    account_type = f._account_field_type(fields)
    expected_fields = {row["index"]: f._record_fields(row, batch_id, account_type=account_type) for row in rows}
    ai_updates = []
    for row in rows:
        previous = existing.get(row["index"])
        if previous:
            for key in ("title", "shortTitle", "content", "account", "source", "uRange", "status", "highlightContent", "productionProgress"):
                if key == "status" and row["status"] == "AI弃选":
                    continue
                if previous.get(key) != row.get(key):
                    raise IsolatedAgentError(f"D{row['index']} 已有人工字段与锁定方案不同，停止而不覆盖：{key}")
            if (any(previous.get(key) != row[key] for key in ("aiReviewVerdict", "aiReviewOpinion", "progressNote"))
                    or (row["status"] == "AI弃选" and previous.get("status") != "AI弃选")):
                ai_updates.append({"record_id": previous["recordId"], "fields": {
                    "AI审核结论": row["aiReviewVerdict"], "AI审核意见": row["aiReviewOpinion"],
                    f.COL_PROGRESS_NOTE: row["progressNote"],
                    **({f.COL_STATUS: "AI弃选"} if row["status"] == "AI弃选" else {})}})
    missing = [{"fields": expected_fields[row["index"]]} for row in rows if row["index"] not in existing]
    if any(row["status"] == "AI弃选" for row in rows):
        f.ensure_ai_rejected_status(base, table, fields)
    for offset in range(0, len(missing), 200):
        response = f._api("POST", f"/bitable/v1/apps/{base}/tables/{table}/records/batch_create",
                          {"records": missing[offset:offset+200]})
        write_json(job_dir(batch_id) / f"feishu-create-{offset:04d}.json", response)
    if ai_updates:
        f._batch_update_for_job(ai_updates, batch_id)
    after = f.fetch_remote_rows(batch_id)
    write_json(job_dir(batch_id) / "feishu-after.json", after)
    found = {int(row["index"]): row for row in after}
    if len(after) != len(rows) or len(found) != len(rows):
        raise IsolatedAgentError("飞书新增条数不一致")
    for row in rows:
        actual = found[row["index"]]
        for key in ("title", "shortTitle", "content", "account", "source", "uRange", "aiReviewVerdict", "aiReviewOpinion", "status", "highlightContent", "productionProgress", "progressNote"):
            if actual.get(key) != row.get(key):
                raise IsolatedAgentError(f"D{row['index']} 写后核验字段不一致：{key}")
    write_json(job_dir(batch_id) / "feishu-publish-audit.json", {
        "reportFingerprint": fingerprint(report), "verifiedCount": len(after), "tableUrl": f._table_url(batch_id)})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--parent")
    parser.add_argument("--job")
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--publish", action="store_true")
    parser.add_argument("--production-env", type=Path)
    args = parser.parse_args()
    os.environ.setdefault("LIVECLIP_AGENT_MAX_OUTPUT_TOKENS", "12000")
    if args.production_env:
        values = config.read_env_file(args.production_env / ".env")
        values.update(config.read_env_file(args.production_env / ".env.local"))
        for key, value in values.items():
            if key.startswith(("FEISHU_", "CORRECTION_LEXICON_")):
                os.environ["LIVECLIP_" + key] = value
        config.load_dotenv()
    if bool(args.parent) == bool(args.job):
        parser.error("必须二选一提供 --parent（新建）或 --job（恢复）")
    batch_id = args.job or derive(args.parent)
    print(json.dumps({"derivedBatchId": batch_id}, ensure_ascii=False), flush=True)
    summary = execute_batch(batch_id, publish=args.publish)
    print(json.dumps(summary, ensure_ascii=False), flush=True)
    return 1 if summary.get("subtitleRecheckStatus") == "failed" else 0


if __name__ == "__main__":
    raise SystemExit(main())
