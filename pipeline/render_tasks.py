"""Versioned video production tasks scoped to explicit Feishu record IDs."""
from __future__ import annotations

import copy
import hashlib
import json
import sys
import tempfile
from pathlib import Path
from contextlib import contextmanager, ExitStack

from .core.job import job_dir, read_manifest
from .core.utils import read_json, write_json
from .selection_status import is_selected_status


class ProductionConflict(ValueError):
    """A normal request conflict; no batch incident or remote mutation."""


def binding_for(manifest):
    return manifest.get("renderTask") or manifest.get("singleRender") or {}


def is_task(manifest):
    return bool(binding_for(manifest))


def record_ids(binding):
    return list(binding.get("recordIds") or [binding["recordId"]])


def tasks_for(batch_id):
    """Manifest is the durable reservation; completed versions remain history."""
    tasks = []
    for path in sorted(job_dir(batch_id).parent.glob("b*/manifest.json")):
        manifest = read_json(path)
        binding = binding_for(manifest)
        retest = (manifest.get("orchestration") or {}).get("retest") or {}
        source_batch = binding.get("sourceBatchId") or retest.get("sourceBatchId")
        if source_batch == batch_id and (binding or retest.get("recordIds")):
            tasks.append(manifest)
    return tasks


def protected_record_ids(batch_id):
    """Legacy batch progress/selection must not reset independent task rows."""
    protected = set()
    for task in tasks_for(batch_id):
        if (task.get("orchestration") or {}).get("state") == "archived":
            continue
        binding = binding_for(task)
        protected.update(record_ids(binding) if binding else
                         task["orchestration"]["retest"].get("recordIds") or [])
    return protected


def assert_available(batch_id, wanted, indexes, *, ignore_job=None):
    wanted = set(wanted)
    parent = read_manifest(batch_id)
    orch = parent.get("orchestration") or {}
    if (parent["batchId"] != ignore_job
            and orch.get("state") not in {"completed", "archived"}
            and set(indexes) & set(orch.get("selectedIndexes") or [])):
        raise ProductionConflict("目标记录正由原批次制作，请完成原任务后重渲染；其他记录可独立制作")
    for task in tasks_for(batch_id):
        if task["batchId"] == ignore_job:
            continue
        orchestration = task.get("orchestration") or {}
        if orchestration.get("state") in {"completed", "archived"}:
            continue
        binding = binding_for(task)
        reserved = (record_ids(binding) if binding else
                    orchestration["retest"].get("recordIds") or [])
        if wanted & set(reserved):
            raise ProductionConflict(f"目标记录已有未完成制作任务 {task['batchId']}；请继续或取消原任务")


def _targets(rows, wanted):
    selected = []
    for record_id in wanted:
        matches = [row for row in rows if str(row.get("recordId") or "") == record_id]
        if len(matches) != 1:
            raise ProductionConflict(f"制作 record-id {record_id} 缺失或重复")
        row = matches[0]
        if not is_selected_status(row.get("status")):
            raise ProductionConflict(f"{record_id} 必须在飞书保持选中或老师通过，不能代替人工选择")
        if len(row.get("account") or []) != 1:
            raise ProductionConflict(f"{record_id} 必须明确一个适用账号")
        index = int(row["index"])
        def same_index(candidate):
            try:
                return int(candidate.get("index")) == index
            except (TypeError, ValueError):
                return False
        if sum(same_index(candidate) for candidate in rows) != 1:
            raise ProductionConflict(f"D{index} 序号不唯一")
        selected.append(row)
    return sorted(selected, key=lambda row: int(row["index"]))


def fetch_rows(binding):
    from .feishu_sync import fetch_remote_rows
    kwargs = {"record_key": binding["sourceRoundKey"]} if binding.get("scopeVersion") == 2 else {}
    return _targets(fetch_remote_rows(binding["sourceBatchId"], **kwargs), record_ids(binding))


def prepare(batch_id, wanted, request_id, *, subtitles_approved=False, dry_run=False,
            rerender=False):
    from .config import feishu_configured
    from .feishu_sync import fetch_remote_rows
    from .subtitle_reader import compile_approved_plan, readback_fingerprint, SubtitleReadbackError
    from .topic_rounds import current_round
    from .workflow import (_now, _orchestration, _require_real_source,
                           _source_fingerprint, _validate_transcription_duration, workflow_lock)
    wanted = [str(value).strip() for value in wanted]
    request_id = str(request_id).strip()
    if (not wanted or any(not value for value in wanted) or len(set(wanted)) != len(wanted)
            or not request_id or not subtitles_approved):
        raise ProductionConflict("制作需要唯一 record-id 集合、稳定 request-id 及明确的字幕审核完成授权")
    wanted = sorted(wanted)
    if not feishu_configured():
        raise ProductionConflict("制作必须实时回读飞书，不接受本地快照")
    key = hashlib.sha256(f"{batch_id}\n{request_id}".encode()).hexdigest()[:16]
    child_id = f"{batch_id}__render_{key}"
    with workflow_lock(batch_id):
        directory = job_dir(batch_id)
        parent = read_manifest(batch_id)
        if (parent.get("orchestration") or {}).get("feiyiMonthly"):
            raise ProductionConflict("菲一月运使用合审草稿导出，不支持切片制作子任务")
        existing = job_dir(child_id) / "manifest.json"
        # Idempotency is checked before parent lifecycle gates: a completed
        # request remains the same request even after its source batch advances.
        if existing.exists():
            child = read_manifest(child_id)
            binding = child["renderTask"]
            if binding["requestId"] != request_id or record_ids(binding) != wanted:
                raise ProductionConflict("同一 request-id 不能改变制作记录集合")
            if "rerender" in binding and binding["rerender"] != rerender:
                raise ProductionConflict("同一 request-id 不能改变重渲染方式")
            return prepared_result(child, reused=True, dry_run=dry_run)
        orch = _orchestration(parent)
        from .formal_v2 import require_uploaded
        try:
            require_uploaded(parent, wanted)
        except (OSError, KeyError, ValueError, RuntimeError) as error:
            raise ProductionConflict(str(error)) from error
        if (parent.get("stage") not in {"awaiting_selection", "selected", "subtitle_approved",
                                         "layout_ready", "rendered", "cover_generated", "completed"}
                or parent.get("status") != "ok"
                or orch["state"] in {"paused", "needs_codex", "archived", "pending_review"}
                or is_task(parent) or (directory / ".reselect-pending.json").exists()):
            raise ProductionConflict("来源批次尚未发布选题，或存在待恢复异常；请从素材批次发起制作")
        source = _require_real_source(parent)
        expected = orch.get("sourceFingerprint") or {}
        if not expected.get("sha256") or _source_fingerprint(source) != expected:
            raise ProductionConflict("源素材 SHA256 与登记指纹不一致或缺失")
        _validate_transcription_duration(parent, directory)
        names = ("semantic-source.json", "transcript.json", "correction-audit-report.json")
        contents = {name: (directory / name).read_bytes() for name in names}
        plan_bytes = (directory / "semantic-plan.json").read_bytes()
        plan = json.loads(plan_bytes)
        source_result = json.loads(contents["semantic-source.json"])["result"]
        utterances = source_result["utterances"]
        whole_source = (parent.get("isolatedTopics") or {}).get("wholeSource") is True
        whole_source_partial_authorizations = (
            parent.get("wholeSourcePartialEditAuthorizations") or {})
        for record_id in wanted:
            authorization = whole_source_partial_authorizations.get(record_id)
            if authorization and authorization.get("requestId") != request_id:
                raise ProductionConflict(
                    f"{record_id} 的完整口播删字授权绑定了其他 request-id")
        whole_source_duration_ms = (
            (source_result.get("sourceProvenance") or {}).get("mediaDurationMs", 0)
            if whole_source else None
        )
        round_key = str(current_round(parent)["key"])
        rows = _targets(fetch_remote_rows(batch_id, record_key=round_key), wanted)
        indexes = [int(row["index"]) for row in rows]
        assert_available(batch_id, wanted, indexes)
        scoped_plan = []
        for index in indexes:
            matches = [item for item in plan if int(item["index"]) == index]
            if len(matches) != 1:
                raise ProductionConflict(f"D{index} 原始选题计划不唯一")
            scoped_plan.append(matches[0])
        # The normal reader still compiles again with current VAD and lexicon.
        try:
            options = {"whole_source_duration_ms": whole_source_duration_ms} if whole_source else {}
            compile_approved_plan(batch_id, rows, scoped_plan, utterances, **options)
        except SubtitleReadbackError as error:
            raise ProductionConflict(str(error)) from error
        fingerprint = readback_fingerprint(rows)
        after = _targets(fetch_remote_rows(batch_id, record_key=round_key), wanted)
        if readback_fingerprint(after) != fingerprint:
            raise ProductionConflict("准备期间人工终稿发生变化，请重新准备")
        if ((directory / "semantic-plan.json").read_bytes() != plan_bytes
                or any((directory / name).read_bytes() != value for name, value in contents.items())):
            raise ProductionConflict("准备期间原始时间轴或计划发生变化，请重新准备")
        binding = {"scopeVersion": 2, "sourceBatchId": batch_id, "sourceRoundKey": round_key,
                   "recordIds": wanted, "indexes": indexes, "requestId": request_id,
                   "subtitlesApproved": True, "readbackFingerprint": fingerprint,
                   "preparedAt": _now(), "rerender": rerender,
                   "previousPaths": {r["recordId"]: r.get("renderedPath") or "" for r in after}}
        if len(wanted) == 1:
            binding.update(recordId=wanted[0], index=indexes[0])
        child = {"batchId": child_id, "sourcePath": str(source), "stage": "awaiting_selection",
                 "status": "ok", "error": None, "createdAt": _now(), "renderTask": binding,
                 "artifacts": {"activeRetest": "active-retest.json", "selected": len(rows)}}
        if "ipProfile" in parent:
            child["ipProfile"] = copy.deepcopy(parent["ipProfile"])
        if whole_source:
            child["isolatedTopics"] = {"wholeSource": True}
        selected_partial_authorizations = {
            record_id: copy.deepcopy(whole_source_partial_authorizations[record_id])
            for record_id in wanted if record_id in whole_source_partial_authorizations
        }
        if selected_partial_authorizations:
            child["wholeSourcePartialEditAuthorizations"] = selected_partial_authorizations
        for name in ("durationMs", "mediaDurationMs", "sourceRange", "durationValidation"):
            if name in (parent.get("artifacts") or {}):
                child["artifacts"][name] = copy.deepcopy(parent["artifacts"][name])
        child_orch = _orchestration(child)
        child_orch.update(state="validating_subtitles", selectedIndexes=indexes,
                          sourceFingerprint=expected,
                          retest={"id": f"render-{key}", "active": True,
                                  "firstProduction": not rerender and not any(binding["previousPaths"].values()),
                                  "sourceBatchId": batch_id, "recordIds": wanted, "indexes": indexes})
        child_orch["acceptedSignals"] = {
            signal: {"eventId": request_id, "at": _now(), "renderTask": True}
            for signal in ("selection_done", "subtitles_done")}
        child["orchestration"] = child_orch
        if not dry_run:
            # Directory rename commits the reservation and inputs together.
            with tempfile.TemporaryDirectory(prefix=".render-task-", dir=directory.parent) as staging:
                target = Path(staging)
                for name, value in contents.items():
                    (target / name).write_bytes(value)
                write_json(target / "semantic-plan.json", scoped_plan)
                binding["jobInputHashes"] = {
                    name: hashlib.sha256((target / name).read_bytes()).hexdigest()
                    for name in (*names, "semantic-plan.json")}
                write_json(target / "feishu-rows.json", {"rows": rows})
                write_json(target / "active-retest.json", binding)
                write_json(target / "manifest.json", child)
                target.rename(job_dir(child_id))
        return prepared_result(child, dry_run=dry_run)


def prepared_result(child, **extra):
    from .workflow import _result
    state = child["orchestration"]["state"]
    binding = binding_for(child)
    action = "complete" if state in {"completed", "archived"} else "command"
    command = {} if action == "complete" else {
        "command": {"argv": [sys.executable, "-m", "pipeline.workflow", "next",
                              "--job", child["batchId"], "--json"]}}
    if state == "archived":
        reply = "本次制作请求已取消；历史产物保留，未重新制作。"
    elif state == "completed":
        reply = "本次制作请求已完成；未重新渲染。"
    elif extra.get("reused"):
        reply = "返回原制作任务和当前断点；未创建新版本、未重复渲染。"
    elif extra.get("dry_run"):
        reply = "指定制作集合只读校验通过；未创建任务、未改写飞书。"
    else:
        reply = f"已锁定 {len(record_ids(binding))} 条记录；原批次及其他记录保留，尚未渲染。"
    return _result(action, child["batchId"], state, "render_task_prepared",
                   reply,
                   sourceBatchId=binding["sourceBatchId"], recordIds=record_ids(binding),
                   indexes=binding.get("indexes") or [binding["index"]],
                   **({"recordId": binding["recordId"]} if binding.get("recordId") else {}),
                   **command, **extra)


def verify(batch_id):
    manifest = read_manifest(batch_id)
    if not manifest.get("renderTask"):
        if manifest.get("singleRender"):
            from .single_render import _legacy_verify
            return _legacy_verify(batch_id)
        return
    binding = manifest["renderTask"]
    if manifest["orchestration"]["state"] in {"paused", "needs_codex", "archived"}:
        raise ProductionConflict("制作任务已暂停或异常，禁止继续制作或发布")
    # The task owns immutable inputs. Unrelated parent rows, later batch stages
    # and later topic rounds do not invalidate an already approved task.
    for name, expected in binding["jobInputHashes"].items():
        if hashlib.sha256((job_dir(batch_id) / name).read_bytes()).hexdigest() != expected:
            raise ProductionConflict("制作任务时间轴或原始计划发生变化，停止制作")
    from .workflow import _require_real_source, _source_fingerprint
    if _source_fingerprint(_require_real_source(manifest)) != manifest["orchestration"]["sourceFingerprint"]:
        raise ProductionConflict("制作任务源素材指纹发生变化")
    from .subtitle_reader import readback_fingerprint
    if readback_fingerprint(fetch_rows(binding)) != binding["readbackFingerprint"]:
        raise ProductionConflict("制作记录的人工终稿已变化，必须重新审核并准备任务")


def sync_progress(batch_id, status, note):
    from .feishu_sync import batch_update_record_fields, COL_PRODUCTION_PROGRESS, COL_PROGRESS_NOTE
    binding = binding_for(read_manifest(batch_id))
    rows = fetch_rows(binding)
    batch_update_record_fields([{"record_id": row["recordId"], "fields": {
        COL_PRODUCTION_PROGRESS: status, COL_PROGRESS_NOTE: note,
    }} for row in rows], batch_id=binding["sourceBatchId"])
    after = fetch_rows(binding)
    if any(r.get("productionProgress") != status or r.get("progressNote") != note for r in after):
        raise ProductionConflict("制作进度写后回读不一致")


def cancel(batch_id, reason):
    from .workflow import workflow_lock, _now, _result
    manifest = read_manifest(batch_id)
    binding = binding_for(manifest)
    if not binding or not str(reason).strip():
        raise ProductionConflict("取消需要制作子任务和明确原因，不取消整个素材批次")
    # Source lock serializes reservation release with new task preparation.
    with workflow_lock(binding["sourceBatchId"]), workflow_lock(batch_id):
        manifest = read_manifest(batch_id)
        if manifest["orchestration"]["state"] == "completed":
            raise ProductionConflict("已完成任务保留为历史版本；重渲染请用新 request-id")
        if manifest["orchestration"]["state"] != "archived":
            manifest["closure"] = {"reason": str(reason).strip(), "at": _now(), "kind": "render_task_cancelled"}
            manifest["orchestration"]["state"] = "archived"
            manifest["orchestration"]["retest"]["active"] = False
            write_json(job_dir(batch_id) / "manifest.json", manifest)
        return _result("complete", batch_id, "archived", "render_task_cancelled",
                       "制作任务已取消，历史产物保留，记录可用新请求重新制作；未改写飞书。")


def list_tasks(batch_id):
    return [{"batchId": m["batchId"], "recordIds": record_ids(binding_for(m))
             if binding_for(m) else m["orchestration"]["retest"]["recordIds"],
             "state": m["orchestration"]["state"], "stage": m["stage"]}
            for m in tasks_for(batch_id)]


@contextmanager
def publication_lock(batch_id):
    """Fence cancellation/new requests against the entire publish transaction."""
    from .workflow import workflow_lock
    manifest = read_manifest(batch_id)
    source_batch = binding_for(manifest).get("sourceBatchId") or batch_id
    with ExitStack() as stack:
        stack.enter_context(workflow_lock(source_batch))
        if source_batch != batch_id:
            stack.enter_context(workflow_lock(batch_id))
        yield
