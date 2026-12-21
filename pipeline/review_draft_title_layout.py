"""Semantic title layout for drafts, sharing formal rules without human approval."""
from __future__ import annotations

import argparse
import copy
from pathlib import Path

from . import review_draft as draft, title_layout as titles
from .core.job import job_dir, read_manifest
from .core.utils import atomic_write, read_json, write_json
from .isolated_agent import fingerprint

TASK = "review-draft-title-layout-task.json"
TASK_MD = "review-draft-title-layout-task.md"
PROPOSALS = "review-draft-title-layout-proposals.json"
SELECTION = "review-draft-title-layout-selection.json"
POLICY_VERSION = titles.POLICY_VERSION


def inputs(batch_id, review_dir=None, record_ids=None, layout_file=None):
    rows, _ = draft.inventory(batch_id, review_dir, record_ids)
    manifest = read_manifest(batch_id)
    source = read_json(job_dir(batch_id) / "semantic-source.json")["result"]["utterances"]
    layouts = read_json(Path(layout_file)) if layout_file else {}
    plans = draft.compile_cleaned_plans(batch_id, rows, source, manifest, layouts,
                                        require_title_layout=False)
    return rows, plans, manifest


def _task_fingerprint(task):
    return fingerprint({k: v for k, v in task.items() if k not in {"taskFingerprint", "generatedAt"}})


def prepare(batch_id, review_dir=None, record_ids=None, layout_file=None):
    rows, plans, manifest = inputs(batch_id, review_dir, record_ids, layout_file)
    geometry = titles._video_geometry(manifest)
    task = titles.build_layout_task(plans, batch_id=batch_id, plan_fp=fingerprint(plans),
                                    geometry=geometry, fingerprint_field="inputPlanFingerprint")
    task.update(humanSubtitlesApproved=False, recordIds=[row["recordId"] for row in rows],
                reviewDir=str(review_dir) if review_dir else None,
                layoutFile=str(layout_file) if layout_file else None,
                sourceIdentity=draft.source_identity(batch_id))
    task["taskFingerprint"] = _task_fingerprint(task)
    directory = job_dir(batch_id)
    previous = read_json(directory / SELECTION) if (directory / SELECTION).exists() else {}
    saved = {x["index"]: x for x in previous.get("items", [])} if previous.get("taskFingerprint") == task["taskFingerprint"] else {}
    write_json(directory / TASK, task)
    write_json(directory / PROPOSALS, {"batchId": batch_id, "policyVersion": POLICY_VERSION,
        "taskFingerprint": task["taskFingerprint"], "inputPlanFingerprint": fingerprint(plans),
        "items": [{"index": p["index"], "lines": saved.get(p["index"], {}).get("lines", []),
                   "highlightPhrase": saved.get(p["index"], {}).get("highlightPhrase", ""),
                   "reason": saved.get(p["index"], {}).get("reason", "")} for p in plans]})
    lines = ["# 草稿标题语义布局", "", "只决定分行和重点词，不改写标题，不代表人工字幕批准。",
             "与正式版共用标题规则：竖屏1～8有效字单行、9字及以上双行；横屏单行。",
             "双行每行至少4个有效字、字数差不超过3，不拆固定词组；拼接逐字等于原标题。",
             "从标题语义中选择唯一一行内2～8字的重点词，不机械选择开头两个字；不标问句尾巴。",
             "不填写字号和坐标；后续真实ASS按每行独立实测。完成apply后才做贴片预检，预检与编码使用同一布局。", ""]
    for item in task["items"]:
        lines += [f"## D{item['index']} {item['title']}",
                  f"有效字数：{item['visibleTitleLength']}；必须行数：{item['requiredLineCount']}", ""]
    atomic_write(directory / TASK_MD, "\n".join(lines))
    return task


def _validate_task(batch_id, task, plans, manifest, *, source=None):
    if (task.get("batchId") != batch_id or task.get("policyVersion") != POLICY_VERSION
            or task.get("humanSubtitlesApproved") is not False
            or task.get("taskFingerprint") != _task_fingerprint(task)
            or task.get("inputPlanFingerprint") != fingerprint(plans)
            or task.get("sourceIdentity") != (source or draft.source_identity(batch_id))
            or task.get("videoGeometry") != titles._video_geometry(manifest)):
        raise draft.ReviewDraftError("草稿标题布局输入或规则已变，请重新prepare并审核")


def _validate_items(batch_id, payload, plans, task):
    if payload.get("taskFingerprint") != task["taskFingerprint"]:
        raise draft.ReviewDraftError("草稿标题提案未绑定当前任务")
    return titles.validate_layout_payload(payload, plans, batch_id=batch_id,
        approved_fp=fingerprint(plans), max_lines=task["videoGeometry"]["maxTitleLines"],
        fingerprint_field="inputPlanFingerprint")


def apply(batch_id, dry_run=False):
    directory = job_dir(batch_id)
    task = read_json(directory / TASK)
    _, plans, manifest = inputs(batch_id, task["reviewDir"], task["recordIds"], task["layoutFile"])
    _validate_task(batch_id, task, plans, manifest)
    items = _validate_items(batch_id, read_json(directory / PROPOSALS), plans, task)
    result = {"batchId": batch_id, "policyVersion": POLICY_VERSION,
              "taskFingerprint": task["taskFingerprint"], "inputPlanFingerprint": fingerprint(plans),
              "humanSubtitlesApproved": False, "items": items, "layoutFingerprint": fingerprint(items)}
    if not dry_run:
        write_json(directory / SELECTION, result)
    return result


def apply_to_plans(batch_id, plans, manifest, *, source=None):
    directory = job_dir(batch_id)
    if not (directory / SELECTION).is_file():
        raise draft.ReviewDraftError("V2草稿须先完成标题语义布局，再做贴片预检和编码")
    task = read_json(directory / TASK)
    _validate_task(batch_id, task, plans, manifest, source=source)
    selected = read_json(directory / SELECTION)
    if (selected.get("humanSubtitlesApproved") is not False
            or selected.get("layoutFingerprint") != fingerprint(selected.get("items"))):
        raise draft.ReviewDraftError("草稿标题布局已被修改，请重新审核")
    items = _validate_items(batch_id, selected, plans, task)
    by_index = {x["index"]: x for x in items}
    result = copy.deepcopy(plans)
    for plan in result:
        layout = by_index[plan["index"]]
        plan.update(titleLines=layout["lines"], titleHighlightPhrase=layout["highlightPhrase"],
                    titleRequiredLineCount=layout["requiredLineCount"], titleLayoutPolicyVersion=POLICY_VERSION,
                    titleLayoutReason=layout["reason"])
    return result


def ready(batch_id, record_ids):
    try:
        _, plans, manifest = inputs(batch_id, record_ids=record_ids)
        apply_to_plans(batch_id, plans, manifest)
        return True
    except (OSError, KeyError, ValueError, RuntimeError):
        return False


def main():
    titles.ensure_utf8_stdout()
    parser = argparse.ArgumentParser(description="草稿标题布局：共用正式语义分行与标黄规则")
    parser.add_argument("action", choices=["prepare", "apply"])
    parser.add_argument("--job", required=True)
    parser.add_argument("--record-id", action="append")
    parser.add_argument("--review-dir", type=Path)
    parser.add_argument("--layout-file", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    result = prepare(args.job, args.review_dir, args.record_id, args.layout_file) if args.action == "prepare" else apply(args.job, args.dry_run)
    print(f"草稿标题布局：{len(result['items'])}条")


if __name__ == "__main__":
    main()
