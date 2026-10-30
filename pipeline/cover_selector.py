# -*- coding: utf-8 -*-
"""Legacy approved-template selector and production hand-off validator.

The selector is intentionally small: an Agent reads a bounded task and fills a
proposal file.  This module validates the choice; it never invents a fallback
template and never submits a paid request.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path

from .config import COVER_TEMPLATES, ensure_utf8_stdout
from .core.job import advance_stage, job_dir, read_manifest, update_manifest
from .core.utils import read_json, write_json

TASK_JSON = "cover-selector-task.json"
TASK_MD = "cover-selector-task.md"
PROPOSALS_JSON = "cover-selector-proposals.json"
SELECTION_JSON = "cover-template-selection.json"
PRODUCTION_TASK_JSON = "cover-production-task.json"
PRODUCTION_TASK_MD = "cover-production-task.md"
PRODUCTION_COMPLETE_JSON = "cover-production-complete.json"
MIN_CONFIDENCE = 0.75
APPROVED_TEMPLATES = {"CP-01", "SH-01"}


class CoverSelectionError(RuntimeError):
    pass


def _write_production_review(directory: Path, production: dict) -> None:
    lines = [
        f"# 封面生产任务：{production['batchId']}", "",
        "严格按 cover-template-selection.json 执行；禁止 BG-01。",
        "每条付费请求最多提交一次，先持久化 taskId；超时只能按 taskId 查询恢复。",
        "输出固定为 jobs/<batch-id>/covers/D<index>.png。", "",
    ] + [f"- D{x['index']}：{x['template']} → {x['output']}"
         for x in production["items"]]
    (directory / PRODUCTION_TASK_MD).write_text("\n".join(lines), encoding="utf-8")


def _fingerprint(value: object) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True,
                     separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _approved_items(batch_id: str) -> list[dict]:
    directory = job_dir(batch_id)
    path = directory / "subtitle-approved-plan.json"
    if not path.exists():
        raise CoverSelectionError("缺少 subtitle-approved-plan.json")
    items = read_json(path)
    if not items:
        raise CoverSelectionError("字幕批准计划为空")
    return items


def prepare_task(batch_id: str) -> dict:
    manifest = read_manifest(batch_id)
    if manifest.get("stage") != "rendered":
        raise CoverSelectionError(
            f"封面选择要求 rendered，当前为 {manifest.get('stage')}")
    items = _approved_items(batch_id)
    def evidence_text(item: dict) -> str:
        explicit = str(item.get("approvedContent") or item.get("content") or "").strip()
        if explicit:
            return "\n".join(explicit.splitlines()[:12])
        subtitles = item.get("approvedSubtitles") or []
        return "\n".join(str(line.get("text") or "").strip()
                         for line in subtitles[:12] if line.get("text"))

    task_items = [{
        "index": int(item["index"]),
        "title": str(item.get("title") or "").strip(),
        "account": item.get("account") or [],
        "coreViewpoint": str(item.get("coreViewpoint") or "").strip(),
        "contentEvidence": evidence_text(item),
        "allowedTemplates": sorted(APPROVED_TEMPLATES),
        "proposal": {
            "template": "",
            "confidence": 0.0,
            "evidence": "",
            "reason": "",
        },
    } for item in items]
    task = {
        "schemaVersion": 1,
        "batchId": batch_id,
        "sourceFingerprint": _fingerprint(task_items),
        "minimumConfidence": MIN_CONFIDENCE,
        "rules": {
            "allowed": sorted(APPROVED_TEMPLATES),
            "forbidden": ["BG-01"],
            "lowConfidence": "低于 0.75 时保留选择但必须等待总控确认",
            "evidence": "必须引用标题或正文中的真实短句",
        },
        "items": task_items,
    }
    directory = job_dir(batch_id)
    write_json(directory / TASK_JSON, task)
    write_json(directory / PROPOSALS_JSON, {
        "batchId": batch_id,
        "sourceFingerprint": task["sourceFingerprint"],
        "items": [{"index": item["index"], **item["proposal"]}
                  for item in task_items],
    })
    md = [
        f"# 封面模板选择任务：{batch_id}", "",
        "每条只能选择 CP-01 或 SH-01；BG-01 禁止进入生产。",
        "confidence 低于 0.75 不会自动生产，必须等待总控确认。", "",
    ]
    for item in task_items:
        md.extend([
            f"## D{item['index']}｜{item['title']}",
            f"账号：{'、'.join(item['account']) or '未指定'}",
            f"观点：{item['coreViewpoint'] or '无'}", "",
        ])
    (directory / TASK_MD).write_text("\n".join(md), encoding="utf-8")
    update_manifest(batch_id, artifacts={
        "coverSelectorTask": TASK_JSON,
        "coverSelectorTaskReview": TASK_MD,
        "coverSelectorProposals": PROPOSALS_JSON,
    })
    return task


def _validate_proposals(batch_id: str, proposal_path: str | None = None) -> tuple[dict, list[dict]]:
    directory = job_dir(batch_id)
    task = read_json(directory / TASK_JSON)
    proposals = read_json(Path(proposal_path) if proposal_path else directory / PROPOSALS_JSON)
    if proposals.get("batchId") != batch_id:
        raise CoverSelectionError("封面提案 batchId 不匹配")
    if proposals.get("sourceFingerprint") != task.get("sourceFingerprint"):
        raise CoverSelectionError("封面提案不属于当前任务版本")
    expected = {int(item["index"]): item for item in task["items"]}
    got = {}
    for raw in proposals.get("items") or []:
        index = int(raw.get("index", 0))
        if index not in expected or index in got:
            raise CoverSelectionError(f"D{index} 序号无效或重复")
        template = str(raw.get("template") or "").strip()
        if template not in APPROVED_TEMPLATES:
            raise CoverSelectionError(
                f"D{index} 模板 {template or '为空'} 不允许；只能 CP-01/SH-01")
        if COVER_TEMPLATES.get(template, {}).get("approval_status") != "approved":
            raise CoverSelectionError(f"D{index} 模板 {template} 尚未批准")
        confidence = float(raw.get("confidence", 0))
        if not 0 <= confidence <= 1:
            raise CoverSelectionError(f"D{index} confidence 必须在 0~1")
        evidence = str(raw.get("evidence") or "").strip()
        reason = str(raw.get("reason") or "").strip()
        haystack = "\n".join([
            expected[index]["title"], expected[index]["coreViewpoint"],
            expected[index]["contentEvidence"],
        ])
        if not evidence or evidence not in haystack:
            raise CoverSelectionError(f"D{index} evidence 必须逐字来自标题或正文")
        if not reason:
            raise CoverSelectionError(f"D{index} 缺少选择理由")
        got[index] = {
            "index": index, "template": template, "confidence": confidence,
            "evidence": evidence, "reason": reason,
            "needsController": confidence < MIN_CONFIDENCE,
        }
    if set(got) != set(expected):
        missing = sorted(set(expected) - set(got))
        raise CoverSelectionError(f"封面提案未覆盖全部选中项：{missing}")
    return task, [got[index] for index in sorted(got)]


def apply_proposals(batch_id: str, proposal_path: str | None = None,
                    dry_run: bool = False) -> dict:
    task, items = _validate_proposals(batch_id, proposal_path)
    result = {
        "schemaVersion": 1, "batchId": batch_id,
        "sourceFingerprint": task["sourceFingerprint"],
        "minimumConfidence": MIN_CONFIDENCE,
        "needsController": any(item["needsController"] for item in items),
        "items": items,
    }
    if dry_run:
        return result
    directory = job_dir(batch_id)
    write_json(directory / SELECTION_JSON, result)
    production = {
        "schemaVersion": 1, "batchId": batch_id,
        "selectionFingerprint": _fingerprint(result),
        "paidRequestPolicy": {
            "maximumSubmissionsPerItem": 1,
            "persistTaskIdBeforePolling": True,
            "timeoutAction": "query existing task-id; never resubmit",
        },
        "items": [{
            **item,
            "output": f"covers/D{item['index']}.png",
            "paidRequest": item["template"] == "CP-01",
            "taskId": "",
            "status": "pending",
        } for item in items],
    }
    write_json(directory / PRODUCTION_TASK_JSON, production)
    _write_production_review(directory, production)
    update_manifest(batch_id, artifacts={
        "coverTemplateSelection": SELECTION_JSON,
        "coverProductionTask": PRODUCTION_TASK_JSON,
        "coverProductionTaskReview": PRODUCTION_TASK_MD,
    })
    return result


def confirm_choices(batch_id: str, choices: list[str]) -> dict:
    """Apply explicit controller choices to low-confidence selector output."""
    directory = job_dir(batch_id)
    selection = read_json(directory / SELECTION_JSON)
    production = read_json(directory / PRODUCTION_TASK_JSON)
    parsed = {}
    for value in choices:
        try:
            raw_index, template = value.split("=", 1)
            index = int(raw_index.upper().removeprefix("D"))
        except (ValueError, AttributeError):
            raise CoverSelectionError(f"无效选择 {value!r}；格式应为 D1=CP-01")
        template = template.strip().upper()
        if template not in APPROVED_TEMPLATES:
            raise CoverSelectionError(f"D{index} 只能确认 CP-01 或 SH-01")
        parsed[index] = template
    items = {int(item["index"]): item for item in selection.get("items") or []}
    needed = {index for index, item in items.items() if item.get("needsController")}
    if not needed:
        raise CoverSelectionError("当前没有等待总控确认的封面选择")
    if set(parsed) != needed:
        raise CoverSelectionError(f"必须一次确认全部低置信度项：{sorted(needed)}")
    for index, template in parsed.items():
        item = items[index]
        item["template"] = template
        item["confidence"] = 1.0
        item["needsController"] = False
        item["reason"] = f"{item['reason']}；总控明确确认 {template}"
    selection["needsController"] = False
    selection["controllerConfirmedAt"] = time.strftime("%Y-%m-%d %H:%M:%S")
    write_json(directory / SELECTION_JSON, selection)
    for item in production.get("items") or []:
        index = int(item["index"])
        if index in parsed:
            item["template"] = parsed[index]
            item["confidence"] = 1.0
            item["needsController"] = False
            item["paidRequest"] = parsed[index] == "CP-01"
    production["selectionFingerprint"] = _fingerprint(selection)
    write_json(directory / PRODUCTION_TASK_JSON, production)
    _write_production_review(directory, production)
    return selection


def finalize(batch_id: str) -> dict:
    directory = job_dir(batch_id)
    selection = read_json(directory / SELECTION_JSON)
    if selection.get("needsController"):
        raise CoverSelectionError("仍有低置信度封面选择，必须由总控确认并提高确认置信度")
    task = read_json(directory / PRODUCTION_TASK_JSON)
    completed = []
    for item in task.get("items") or []:
        output = directory / item["output"]
        if not output.is_file() or output.stat().st_size == 0:
            raise CoverSelectionError(f"D{item['index']} 缺少封面输出 {output}")
        if item.get("paidRequest") and not str(item.get("taskId") or "").strip():
            raise CoverSelectionError(
                f"D{item['index']} 使用付费封面但未保存 task-id，拒绝终稿")
        completed.append({
            "index": int(item["index"]), "template": item["template"],
            "path": item["output"], "sizeBytes": output.stat().st_size,
            "sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
            "taskId": item.get("taskId") or None,
        })
    report = {
        "batchId": batch_id, "completedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
        "items": completed,
    }
    write_json(directory / PRODUCTION_COMPLETE_JSON, report)
    manifest = read_manifest(batch_id)
    artifacts = {"coverProductionComplete": PRODUCTION_COMPLETE_JSON,
                 "covers": len(completed)}
    if manifest.get("stage") == "rendered":
        advance_stage(batch_id, "cover_generated", artifacts=artifacts)
    else:
        update_manifest(batch_id, stage="cover_generated", artifacts=artifacts)
    return report


def main() -> int:
    ensure_utf8_stdout()
    print("[legacy-cover] 警告：此 CLI 不属于正式状态机；禁止用于新批次。",
          file=sys.stderr)
    parser = argparse.ArgumentParser(description="遗留批准模板封面选择工具")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("prepare")
    p.add_argument("--job", required=True)
    a = sub.add_parser("apply")
    a.add_argument("--job", required=True)
    a.add_argument("--proposals", default=None)
    a.add_argument("--dry-run", action="store_true")
    f = sub.add_parser("finalize")
    f.add_argument("--job", required=True)
    c = sub.add_parser("confirm")
    c.add_argument("--job", required=True)
    c.add_argument("--choice", action="append", required=True,
                   help="总控选择，可重复，例如 D1=CP-01")
    args = parser.parse_args()
    try:
        if args.command == "prepare":
            result = prepare_task(args.job)
        elif args.command == "apply":
            result = apply_proposals(args.job, args.proposals, args.dry_run)
        elif args.command == "finalize":
            result = finalize(args.job)
        else:
            result = confirm_choices(args.job, args.choice)
    except (CoverSelectionError, FileNotFoundError, json.JSONDecodeError) as error:
        print(f"❌ {error}")
        return 3
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
