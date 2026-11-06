#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""独立高光选择 Agent：逐条判断飞书内容，只更新“高光片段”。

流程：
  prepare -> highlight-task / empty proposals
  local Agent review -> highlight-proposals
  apply --dry-run -> 全量、时间轴和飞书内容校验
  apply -> 仅更新飞书“高光片段”，不改变 stage 或其他人工字段
"""
from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import sys
import time

from .config import ensure_utf8_stdout
from .core.job import job_dir, read_manifest, update_manifest
from .core.utils import read_json, write_json
from .publish_text_policy import (
    load_publish_lexicon,
    record_job_policy_report,
    rewrite_generated_text,
)
from .subtitle_reader import SubtitleReadbackError, align_content, parse_approved_content
from .topics_local import NO_HIGHLIGHT_MARKER
from .topic_rounds import current_round


TASK_JSON = "highlight-task.json"
TASK_MD = "highlight-task.md"
PROPOSALS_JSON = "highlight-proposals.json"
AUDIT_JSON = "highlight-selection-audit.json"
ALLOWED_STAGES = {"planned", "awaiting_selection", "subtitle_approved", "layout_ready"}


class HighlightProposalError(ValueError):
    """高光提案不能无歧义地对应飞书最终内容。"""


def _fingerprint(value) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True,
                     separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def review_source_fingerprint(rows: list[dict]) -> str:
    stable = [{
        "index": int(row.get("index", 0)),
        "recordId": str(row.get("recordId") or ""),
        "title": str(row.get("title") or ""),
        "content": str(row.get("content") or ""),
    } for row in sorted(rows, key=lambda item: int(item.get("index", 0)))]
    return _fingerprint(stable)


def _load_sources(batch_id: str) -> tuple[list[dict], list[dict]]:
    from .topic_rounds import require_current_round
    directory = job_dir(batch_id)
    plan = read_json(directory / "semantic-plan.json") or []
    require_current_round(read_manifest(batch_id), *plan)
    source = read_json(directory / "semantic-source.json") or {}
    utterances = ((source.get("result") or {}).get("utterances") or [])
    if not plan or not utterances:
        raise HighlightProposalError("缺少 semantic-plan 或 semantic-source")
    return plan, utterances


def _fetch_rows(batch_id: str) -> list[dict]:
    from .feishu_sync import fetch_remote_rows
    rows = fetch_remote_rows(batch_id)
    if not rows:
        raise HighlightProposalError("飞书没有这个批次的记录")
    indexes = [int(row.get("index", 0)) for row in rows]
    record_ids = [str(row.get("recordId") or "") for row in rows]
    if (len(indexes) != len(set(indexes)) or "" in record_ids
            or len(record_ids) != len(set(record_ids))):
        raise HighlightProposalError("飞书序号或 recordId 不唯一")
    return sorted(rows, key=lambda item: int(item["index"]))


def _parse_indexes(value: str | None) -> set[int] | None:
    if not value:
        return None
    result = set()
    for part in value.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            left, right = part.split("-", 1)
            start, end = int(left), int(right)
            if end < start:
                raise HighlightProposalError(f"序号范围倒置：{part}")
            result.update(range(start, end + 1))
        else:
            result.add(int(part))
    if not result:
        raise HighlightProposalError("序号过滤条件为空")
    return result


def _filter_rows(rows: list[dict], indexes: set[int] | None) -> list[dict]:
    if indexes is None:
        return rows
    selected = [row for row in rows if int(row["index"]) in indexes]
    found = {int(row["index"]) for row in selected}
    missing = sorted(indexes - found)
    if missing:
        raise HighlightProposalError(f"飞书缺少目标序号：{missing}")
    return selected


def _legacy_mirror_payload(rows: list[dict]) -> tuple[list[dict], dict, list[dict]]:
    """从旧飞书字幕构建只用于独立高光校验的时间轴镜像。"""
    utterances = []
    plan = []
    local_rows = []
    for row in sorted(rows, key=lambda item: int(item["index"])):
        index = int(row["index"])
        parsed = parse_approved_content(str(row.get("content") or ""),
                                        clip_index=index)
        start_index = len(utterances)
        starts = [int(item["sourceSecond"]) * 1000
                  + (int(item["sourceOccurrence"]) - 1) * 100
                  for item in parsed]
        for position, item in enumerate(parsed):
            start_ms = starts[position]
            if position + 1 < len(starts):
                end_ms = starts[position + 1]
            else:
                end_ms = start_ms + 1500
            if end_ms <= start_ms:
                end_ms = start_ms + 100
            utterances.append({
                "start_time": start_ms,
                "end_time": end_ms,
                "text": item["text"],
                "words": [],
                "legacySourceSecond": int(item["sourceSecond"]),
                "legacyOccurrence": int(item["sourceOccurrence"]),
            })
        end_index = len(utterances) - 1
        plan.append({
            "index": index,
            "title": str(row.get("title") or ""),
            "startUtteranceIndex": start_index,
            "endUtteranceIndex": end_index,
            "hook": None,
        })
        local_rows.append({
            "index": index,
            "batchId": str(row.get("batchId") or ""),
            "recordId": str(row.get("recordId") or ""),
            "title": str(row.get("title") or ""),
            "content": str(row.get("content") or ""),
            "status": str(row.get("status") or "待选"),
            "account": list(row.get("account") or []),
            "highlightContent": str(row.get("highlightContent") or ""),
        })
    return plan, {"result": {"utterances": utterances}}, local_rows


def import_legacy_mirror(batch_id: str, indexes: set[int] | None = None) -> dict:
    """把无本地 jobs 产物的旧飞书批次导入为高光专用镜像。"""
    rows = _filter_rows(_fetch_rows(batch_id), indexes)
    plan, source, local_rows = _legacy_mirror_payload(rows)
    directory = job_dir(batch_id)
    directory.mkdir(parents=True, exist_ok=True)
    write_json(directory / "semantic-plan.json", plan)
    write_json(directory / "semantic-source.json", source)
    write_json(directory / "feishu-rows.json", {
        "batchId": batch_id, "rows": local_rows,
    })
    write_json(directory / "manifest.json", {
        "batchId": batch_id,
        "sourcePath": f"feishu-legacy:{batch_id}",
        "stage": "awaiting_selection",
        "status": "ok",
        "error": None,
        "createdAt": time.strftime("%Y-%m-%d %H:%M:%S"),
        "artifacts": {
            "legacyHighlightMirror": True,
            "semanticPlan": "semantic-plan.json",
            "semanticSource": "semantic-source.json",
            "feishuRows": "feishu-rows.json",
        },
    })
    return {"batchId": batch_id, "count": len(rows),
            "indexes": [int(row["index"]) for row in rows]}


def prepare_task(batch_id: str, indexes: set[int] | None = None) -> dict:
    manifest = read_manifest(batch_id)
    if manifest.get("stage") not in ALLOWED_STAGES:
        raise HighlightProposalError(
            f"高光 prepare 不接受 stage={manifest.get('stage')}")
    plan, utterances = _load_sources(batch_id)
    rows = _filter_rows(_fetch_rows(batch_id), indexes)
    plan_by_index = {int(item["index"]): item for item in plan}
    if set(plan_by_index) != {int(row["index"]) for row in rows}:
        raise HighlightProposalError("飞书记录与 semantic-plan 无法按序号完整对应")
    source_fp = review_source_fingerprint(rows)
    publish_lexicon = load_publish_lexicon()
    items = []
    for row in rows:
        index = int(row["index"])
        plan_item = plan_by_index[index]
        body_start_ms = int(utterances[int(plan_item["startUtteranceIndex"])]["start_time"])
        aligned = _aligned_remote_content(row, plan_item, utterances)
        items.append({
            "index": index,
            "recordId": str(row["recordId"]),
            "title": str(row.get("title") or ""),
            "content": str(row.get("content") or ""),
            "startUtteranceIndex": int(plan_item["startUtteranceIndex"]),
            "endUtteranceIndex": int(plan_item["endUtteranceIndex"]),
            "timeline": [{
                "line": f"[{item['timestamp']}] {item['approvedText']}",
                "utteranceIndex": int(item["utteranceIndex"]),
                "startMs": int(item["startMs"]),
                "endMs": int(item["endMs"]),
                "durationMs": int(item["endMs"]) - int(item["startMs"]),
                "bodyOffsetMs": int(item["startMs"]) - body_start_ms,
            } for item in aligned],
        })
    task = {
        "version": 2,
        "batchId": batch_id,
        "topicRoundKey": current_round(manifest)["key"],
        "reviewSourceFingerprint": source_fp,
        "publishLexiconFingerprint": publish_lexicon.fingerprint,
        "itemCount": len(items),
        "targetIndexes": [int(item["index"]) for item in items],
        "policy": {
            "decision": "每条必须明确选择 highlight 或 body_opening，禁止留空",
            "highlight": "从飞书内容复制连续1~3行，正文起点5秒后，总跨度不超过5秒",
            "bodyOpening": f"确实没有更强句时才选择，写入“{NO_HIGHLIGHT_MARKER}”",
            "scope": "只判断高光，不改标题、正文、选题边界、状态或账号",
        },
        "items": items,
        "generatedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    directory = job_dir(batch_id)
    write_json(directory / TASK_JSON, task)
    write_json(directory / PROPOSALS_JSON, {
        "version": 2,
        "batchId": batch_id,
        "topicRoundKey": task["topicRoundKey"],
        "reviewSourceFingerprint": source_fp,
        "publishLexiconFingerprint": publish_lexicon.fingerprint,
        "proposals": [],
    })
    lines = [
        f"# 高光选择任务：{batch_id}", "",
        f"- 共 {len(items)} 条；每条必须明确作出决定。",
        "- `highlight`：复制正文第5秒后的连续1~3行，实际跨度≤5秒。",
        f"- `body_opening`：通读后确实没有更强句，使用“{NO_HIGHLIGHT_MARKER}”。",
        "- 不得根据标题猜测，必须阅读每条完整飞书内容。", "",
    ]
    for item in items:
        heading = item["title"] or f"D{item['index']}"
        lines += [f"## {heading}", "", item["content"], ""]
    (directory / TASK_MD).write_text("\n".join(lines), encoding="utf-8")
    update_manifest(batch_id, artifacts={
        "highlightTask": TASK_JSON,
        "highlightTaskReview": TASK_MD,
        "highlightProposals": PROPOSALS_JSON,
    })
    return task


def _aligned_remote_content(row: dict, plan_item: dict,
                            utterances: list[dict]) -> list[dict]:
    try:
        parsed = parse_approved_content(str(row.get("content") or ""),
                                        clip_index=int(row["index"]))
        return align_content(
            parsed, utterances,
            start=int(plan_item["startUtteranceIndex"]),
            end=int(plan_item["endUtteranceIndex"]),
            clip_index=int(row["index"]))
    except SubtitleReadbackError as error:
        raise HighlightProposalError(str(error)) from None


def validate_proposals(payload: dict, task: dict, rows: list[dict],
                       plan: list[dict], utterances: list[dict]) -> list[dict]:
    if not isinstance(task, dict) or not isinstance(payload, dict):
        raise HighlightProposalError("高光任务或提案文件格式无效，请重新 prepare")
    if task.get("version") != 2 or payload.get("version") != 2:
        raise HighlightProposalError("高光任务或提案版本过期，请重新 prepare")
    batch_id = str(task["batchId"])
    if payload.get("batchId") != batch_id:
        raise HighlightProposalError("batchId 不匹配")
    source_fp = review_source_fingerprint(rows)
    if (payload.get("reviewSourceFingerprint") != source_fp
            or task.get("reviewSourceFingerprint") != source_fp):
        raise HighlightProposalError("飞书标题或内容已变化，请重新 prepare")
    raw = payload.get("proposals")
    if not isinstance(raw, list) or len(raw) != len(rows):
        raise HighlightProposalError(f"必须恰好提交 {len(rows)} 条高光决定")
    rows_by_index = {int(row["index"]): row for row in rows}
    plan_by_index = {int(item["index"]): item for item in plan}
    seen = set()
    result = []
    for position, proposal in enumerate(raw, 1):
        try:
            index = int(proposal["index"])
        except (KeyError, TypeError, ValueError):
            raise HighlightProposalError(f"第{position}条 index 无效") from None
        if index in seen or index not in rows_by_index or index not in plan_by_index:
            raise HighlightProposalError(f"D{index} 重复或不存在")
        seen.add(index)
        mode = str(proposal.get("mode") or "").strip()
        reason = str(proposal.get("reason") or "").strip()
        if len(reason) < 4:
            raise HighlightProposalError(f"D{index} 必须说明高光判断理由")
        if mode == "body_opening":
            if proposal.get("lines") not in (None, []):
                raise HighlightProposalError(f"D{index} 使用正文前5秒时不得同时填写高光字幕")
            result.append({
                "index": index,
                "recordId": str(rows_by_index[index]["recordId"]),
                "mode": mode,
                "highlightContent": NO_HIGHLIGHT_MARKER,
                "reason": reason,
                "hook": None,
            })
            continue
        if mode != "highlight":
            raise HighlightProposalError(f"D{index} mode 必须是 highlight 或 body_opening")
        raw_lines = proposal.get("lines")
        if not isinstance(raw_lines, list) or not 1 <= len(raw_lines) <= 3:
            raise HighlightProposalError(f"D{index} 高光必须包含1~3行字幕")
        highlight_content = "\n".join(str(line).strip() for line in raw_lines)
        try:
            parsed_highlight = parse_approved_content(highlight_content, clip_index=index)
        except SubtitleReadbackError as error:
            raise HighlightProposalError(str(error)) from None
        aligned_content = _aligned_remote_content(
            rows_by_index[index], plan_by_index[index], utterances)
        matched = []
        used = set()
        for line in parsed_highlight:
            candidates = [item for item in aligned_content
                          if item["timestamp"] == line["timestamp"]
                          and item["approvedText"].strip() == line["text"]
                          and int(item["utteranceIndex"]) not in used]
            if len(candidates) != 1:
                raise HighlightProposalError(
                    f"D{index} 高光必须逐字复制飞书内容中的唯一字幕行")
            matched.append(candidates[0])
            used.add(int(candidates[0]["utteranceIndex"]))
        indexes = [int(item["utteranceIndex"]) for item in matched]
        if indexes != list(range(indexes[0], indexes[-1] + 1)):
            raise HighlightProposalError(f"D{index} 高光必须是原时间轴连续1~3句")
        duration_ms = int(matched[-1]["endMs"]) - int(matched[0]["startMs"])
        if duration_ms > 5000:
            raise HighlightProposalError(
                f"D{index} 高光实际时长 {duration_ms / 1000:.2f} 秒，不能超过5秒")
        body_start_ms = int(utterances[int(plan_by_index[index]["startUtteranceIndex"])]["start_time"])
        if int(matched[0]["startMs"]) - body_start_ms < 5000:
            raise HighlightProposalError(
                f"D{index} 高光位于正文前5秒，应选择 body_opening 或另选后文")
        result.append({
            "index": index,
            "recordId": str(rows_by_index[index]["recordId"]),
            "mode": mode,
            "highlightContent": highlight_content,
            "reason": reason,
            "hook": {
                "startUtteranceIndex": indexes[0],
                "endUtteranceIndex": indexes[-1],
            },
        })
    return sorted(result, key=lambda item: item["index"])


def apply_proposals(batch_id: str, proposals_path: str | None = None,
                    dry_run: bool = False) -> dict:
    from .topic_rounds import require_current_round
    manifest = read_manifest(batch_id)
    if manifest.get("stage") not in ALLOWED_STAGES:
        raise HighlightProposalError(
            f"高光 apply 不接受 stage={manifest.get('stage')}")
    directory = job_dir(batch_id)
    task = read_json(directory / TASK_JSON)
    payload = read_json(proposals_path or str(directory / PROPOSALS_JSON))
    require_current_round(manifest, task, payload)
    plan, utterances = _load_sources(batch_id)
    target_indexes = {int(value) for value in (task.get("targetIndexes") or [])}
    rows = _filter_rows(_fetch_rows(batch_id), target_indexes or None)
    publish_lexicon = load_publish_lexicon()
    if (task.get("publishLexiconFingerprint") != publish_lexicon.fingerprint
            or payload.get("publishLexiconFingerprint") != publish_lexicon.fingerprint):
        raise HighlightProposalError("纠错词表在高光 prepare 后发生变化，请重新 prepare")
    proposals = validate_proposals(payload, task, rows, plan, utterances)
    publish_changes = []
    for item in proposals:
        item["highlightContent"], changes = rewrite_generated_text(
            item["highlightContent"], publish_lexicon, field="高光片段",
            context={"index": item["index"], "recordId": item["recordId"]})
        publish_changes.extend(changes)
    summary = {
        "batchId": batch_id,
        "count": len(proposals),
        "highlight": sum(item["mode"] == "highlight" for item in proposals),
        "bodyOpening": sum(item["mode"] == "body_opening" for item in proposals),
        "items": proposals,
        "publishLexiconFingerprint": publish_lexicon.fingerprint,
        "publishTextChanges": publish_changes,
    }
    if dry_run:
        return summary
    from .feishu_sync import batch_update_record_fields
    updates = [{
        "record_id": item["recordId"],
        "fields": {"高光片段": item["highlightContent"]},
    } for item in proposals]
    if "batch_id" in inspect.signature(batch_update_record_fields).parameters:
        batch_update_record_fields(updates, batch_id=batch_id)
    else:
        batch_update_record_fields(updates)
    verified = {str(row["recordId"]): row for row in _filter_rows(
        _fetch_rows(batch_id), target_indexes or None)}
    for item in proposals:
        remote = verified.get(item["recordId"])
        if (not remote
                or remote.get("highlightContent") != item["highlightContent"]):
            raise HighlightProposalError(f"D{item['index']} 飞书写后回读不一致")
    local_path = directory / "feishu-rows.json"
    local_payload = read_json(local_path) or {}
    local_rows = local_payload.get("rows") or []
    local_by_record_id = {
        str(row.get("recordId") or ""): row for row in local_rows
    }
    for item in proposals:
        local = local_by_record_id.get(item["recordId"])
        if local is None:
            raise HighlightProposalError(
                f"D{item['index']} 本地飞书缓存缺少 recordId={item['recordId']}")
        local["highlightContent"] = item["highlightContent"]
    write_json(local_path, {**local_payload, "batchId": batch_id, "rows": local_rows})
    audit = {
        **summary,
        "reviewSourceFingerprint": task["reviewSourceFingerprint"],
        "appliedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
        "method": "local_highlight_agent_feishu_content",
    }
    write_json(directory / AUDIT_JSON, audit)
    record_job_policy_report(
        batch_id, publish_lexicon, stage="highlight_apply", changes=publish_changes)
    update_manifest(batch_id, artifacts={
        "highlightSelectionAudit": AUDIT_JSON,
        "highlightSelectionCount": len(proposals),
    })
    return summary


def main() -> int:
    ensure_utf8_stdout()
    parser = argparse.ArgumentParser(description="独立高光选择 Agent")
    sub = parser.add_subparsers(dest="command", required=True)
    prepare = sub.add_parser("prepare")
    prepare.add_argument("--job", required=True)
    prepare.add_argument("--indexes", default=None,
                         help="显式目标序号，如 19-38；旧批次定向补高光用")
    legacy = sub.add_parser("import-legacy")
    legacy.add_argument("--job", required=True)
    legacy.add_argument("--indexes", default=None)
    apply_cmd = sub.add_parser("apply")
    apply_cmd.add_argument("--job", required=True)
    apply_cmd.add_argument("--proposals", default=None)
    apply_cmd.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    try:
        if args.command == "import-legacy":
            result = import_legacy_mirror(args.job, _parse_indexes(args.indexes))
            print(f"[旧批次镜像完成] {result['count']} 条 → {job_dir(args.job)}")
            return 0
        if args.command == "prepare":
            task = prepare_task(args.job, _parse_indexes(args.indexes))
            print(f"[高光准备完成] {task['itemCount']} 条 → {job_dir(args.job) / TASK_MD}")
            return 0
        summary = apply_proposals(args.job, args.proposals, args.dry_run)
        label = "校验通过" if args.dry_run else "高光写入完成"
        print(f"[{label}] 独立高光 {summary['highlight']} / 正文前5秒 {summary['bodyOpening']}")
        return 0
    except (HighlightProposalError, FileNotFoundError, json.JSONDecodeError) as error:
        print(f"❌ {error}")
        return 3
    except Exception as error:
        print(f"❌ 高光 Agent 执行失败：{error}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
