"""Compatibility wrapper for single-record calls and existing v1 task manifests."""
import hashlib
from .core.job import job_dir, read_manifest
from .render_tasks import verify, sync_progress
from .selection_status import is_selected_status


def prepare(batch_id, record_id, request_id, *, subtitles_approved=False, dry_run=False):
    from .render_tasks import prepare as prepare_task
    return prepare_task(batch_id, [record_id], request_id,
                        subtitles_approved=subtitles_approved, dry_run=dry_run)


def _target(rows, record_id):
    matches = [r for r in rows if r.get("recordId") == record_id]
    if len(matches) != 1:
        raise ValueError("单条制作 record-id 缺失或重复")
    row = matches[0]
    if not is_selected_status(row.get("status")):
        raise ValueError("单条制作必须在飞书保持选中或老师通过，不能代替人工选择")
    if sum(int(r.get("index") or 0) == int(row["index"]) for r in rows) != 1:
        raise ValueError("单条制作 D序号不唯一")
    if len(row.get("account") or []) != 1:
        raise ValueError("单条制作必须明确一个适用账号")
    return row


def _legacy_verify(batch_id):
    """Fail closed on source-round changes or edits after the scoped approval."""
    child = read_manifest(batch_id)
    binding = child.get("singleRender")
    if not binding:
        return
    if (child.get("orchestration") or {}).get("state") in {"paused", "needs_codex", "archived"}:
        raise ValueError("单条任务已暂停或异常，禁止继续制作或发布")
    from .feishu_sync import fetch_remote_rows
    from .subtitle_reader import readback_fingerprint
    from .topic_rounds import current_round
    parent = read_manifest(binding["sourceBatchId"])
    orch = parent.get("orchestration") or {}
    if (orch.get("runId") != binding["sourceRunId"]
            or current_round(parent)["key"] != binding["sourceRoundKey"]
            or parent.get("stage") != "awaiting_selection"
            or orch.get("selectedIndexes")
            or (job_dir(binding["sourceBatchId"]) / ".reselect-pending.json").exists()):
        raise ValueError("来源批次已切换轮次或冻结生产集合，停止独立单条制作")
    for name, expected in binding["inputHashes"].items():
        if hashlib.sha256((job_dir(binding["sourceBatchId"]) / name).read_bytes()).hexdigest() != expected:
            raise ValueError("来源时间轴或原始计划发生变化，停止单条制作")
    for name, expected in binding.get("jobInputHashes", {}).items():
        if hashlib.sha256((job_dir(batch_id) / name).read_bytes()).hexdigest() != expected:
            raise ValueError("单条任务时间轴或原始计划发生变化，停止制作")
    row = _target(fetch_remote_rows(binding["sourceBatchId"]), binding["recordId"])
    if readback_fingerprint([row]) != binding["readbackFingerprint"]:
        raise ValueError("单条记录的人工终稿已变化，必须重新审核并准备任务")
