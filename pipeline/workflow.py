# -*- coding: utf-8 -*-
"""Stable, resumable controller used by an external Hermes executor.

This module does not listen to Feishu and does not run a daemon.  It emits one
bounded action at a time; the caller executes it and calls ``next`` again.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import importlib.util
import inspect
import json
import os
import shlex
import shutil
import socket
import sys
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from . import config
from .config import ROOT, ensure_utf8_stdout, feishu_configured
from .core.job import (JobStateError, create_job, job_dir,
                       read_manifest, update_manifest)
from .core.utils import read_json, write_json
from .render_tasks import is_task, ProductionConflict
from .selection_status import is_selected_status

SCHEMA_VERSION = 1
DEFAULT_WORKFLOW_VERSION = "v2-test"
LOCK_STALE_SECONDS = 2 * 60 * 60
ACTIONS = {"command", "agent_task", "wait_human", "complete", "incident"}
MATERIAL_TYPES = ("现场素材", "口播素材", "直播素材")
STATE_LABELS = {
    "monthly_design": "菲一月运画面设计",
    "monthly_review": "等待月运草稿画面与字幕合审",
    "ingested": "素材已登记", "transcribing": "转录中", "correcting": "纠错中",
    "selecting_topics": "选题中", "writing_titles": "标题生成中",
    "reviewing_topics": "独立审核选题中",
    "rechecking_subtitles": "音频二次识别与字幕比对中",
    "pushing_feishu": "推送飞书中", "selecting_highlights": "高光审核中",
    "waiting_topic_review": "等待老师选题",
    "rendering_review_drafts": "生成720P审核草稿",
    "preparing_review_drafts": "正式V2草稿清理及时长检查中",
    "planning_review_draft_stickers": "正式V2草稿视觉预检中",
    "planning_review_draft_titles": "正式V2草稿标题布局中",
    "waiting_subtitle_edit": "等待真人剪辑精修字幕",
    "validating_subtitles": "终稿校验中", "laying_out_titles": "标题排版中",
    "detecting_pauses": "无语音停顿检测中",
    "planning_teacher_stickers": "老师介绍贴片布局中",
    "rendering": "视频渲染中", "cover_pipeline_paused": "视频已完成·封面暂停",
    "planning_covers": "封面方案生成中", "selecting_covers": "封面模板选择中",
    "generating_covers": "封面生成中", "writing_back": "结果回写中",
    "layout_review_required": "封面版式待人工处理",
    "completed": "已完成", "archived": "已归档·不再制作",
    "paused": "已停止", "pending_review": "历史批次待业务确认",
    "needs_codex": "异常待修复",
    "production_conflict": "制作请求待处理", "inspection": "只读查看",
}

CLOUD_PROGRESS_BY_STATE = {
    "monthly_review": "待真人剪辑审字幕",
    "waiting_topic_review": "待老师选题",
    "rendering_review_drafts": "待老师选题",
    "preparing_review_drafts": "待老师选题",
    "planning_review_draft_stickers": "待老师选题",
    "planning_review_draft_titles": "待老师选题",
    "waiting_subtitle_edit": "待真人剪辑审字幕",
    "validating_subtitles": "终稿校验中",
    "laying_out_titles": "标题排版中",
    "detecting_pauses": "视频渲染中",
    "planning_teacher_stickers": "视频渲染中",
    "rendering": "视频渲染中",
    "cover_pipeline_paused": "视频已完成·封面暂停",
    "planning_covers": "封面生成中",
    "selecting_covers": "封面生成中",
    "generating_covers": "封面生成中",
    "layout_review_required": "需人工处理",
    "writing_back": "结果回写中",
    "completed": "已完成",
    "needs_codex": "需人工处理",
}


class WorkflowError(RuntimeError):
    pass


class WorkflowLocked(WorkflowError):
    pass


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _orchestration(manifest: dict) -> dict:
    value = dict(manifest.get("orchestration") or {})
    value.setdefault("version", SCHEMA_VERSION)
    value.setdefault("runId", uuid.uuid4().hex)
    value.setdefault("state", "ingested")
    value.setdefault("pausedFrom", None)
    value.setdefault("origin", {})
    value.setdefault("processedEventIds", [])
    value.setdefault("processedEvents", [])
    value.setdefault("acceptedSignals", {})
    value.setdefault("selectedIndexes", [])
    value.setdefault("lastAction", None)
    value.setdefault("incidentId", None)
    value.setdefault("updatedAt", _now())
    return value


def _feishu_record_batch_id(batch_id: str, orchestration: dict) -> str:
    """Return the batch key that owns the pinned Feishu record rows."""
    retest = orchestration.get("retest") or {}
    if retest.get("sourceBatchId"):
        return str(retest["sourceBatchId"])
    return batch_id


def _retest_rows(manifest: dict, retest: dict) -> list[dict]:
    from .render_tasks import binding_for, fetch_rows
    binding = binding_for(manifest) or {
        "sourceBatchId": _feishu_record_batch_id(manifest["batchId"], {"retest": retest}),
        "recordIds": retest["recordIds"],
    }
    return fetch_rows(binding)


def _cover_candidate_rows(manifest: dict, retest: dict) -> list[dict]:
    if retest:
        return _retest_rows(manifest, retest)
    from .render_tasks import fetch_rows
    batch_id = manifest["batchId"]
    approved = read_json(job_dir(batch_id) / "subtitle-approved-plan.json")
    return fetch_rows({"sourceBatchId": batch_id,
                       "recordIds": [item["recordId"] for item in approved]})


def _finish_retest(batch_id: str, orchestration: dict, note: str, **artifacts) -> None:
    retest = orchestration["retest"]
    retest.update(active=False, completedAt=_now(), completionNote=note)
    orchestration["state"] = "completed"
    audit_path = job_dir(batch_id) / "active-retest.json"
    if audit_path.exists():
        audit = read_json(audit_path)
        audit.update(completedAt=retest["completedAt"], completed=True)
        record_ids = orchestration.get("coverRecordIds", retest.get("coverRecordIds"))
        if record_ids is not None:
            audit["coverRecordIds"] = record_ids
        write_json(audit_path, audit)
    _save(batch_id, orchestration, stage="completed", status="ok", error=None,
          artifacts={"videoRetestCompletedAt": retest["completedAt"], **artifacts})


def _finish_render(batch_id: str, manifest: dict, orchestration: dict,
                   indexes: list[int], note: str, **artifacts) -> None:
    retest = orchestration.get("retest") or {}
    if feishu_configured():
        if is_task(manifest):
            from .render_tasks import sync_progress
            sync_progress(batch_id, "已完成", note)
        else:
            from .feishu_sync import update_production_progress
            update_production_progress(_feishu_record_batch_id(batch_id, orchestration),
                                       "已完成", note, indexes)
    if retest.get("active"):
        _finish_retest(batch_id, orchestration, note, **artifacts)
    elif manifest.get("stage") != "completed":
        orchestration.update(state="completed", completionNote=note)
        _save(batch_id, orchestration, stage="completed", status="ok", error=None,
              artifacts=artifacts)


def _record_event(orchestration: dict, event: str, event_id: str,
                  outcome: str, state_before: str) -> None:
    """Keep a bounded, human-readable signal ledger in addition to ID dedupe."""
    if event_id:
        orchestration["processedEventIds"] = (
            orchestration["processedEventIds"] + [event_id])[-500:]
    orchestration["processedEvents"] = (orchestration["processedEvents"] + [{
        "event": event,
        "eventId": event_id or None,
        "outcome": outcome,
        "stateBefore": state_before,
        "stateAfter": orchestration["state"],
        "at": _now(),
    }])[-500:]


def _resume_after_signal(batch_id: str, orchestration: dict, step: str,
                         reply: str, **extra) -> dict:
    """Return the action appropriate for the current state without advancing it."""
    state = orchestration["state"]
    if state == "needs_codex":
        result = _incident_result(batch_id, orchestration.get("incidentId"), step)
        result.update(extra)
        return result
    if state == "completed":
        return _result("complete", batch_id, state, step, reply, **extra)
    waiting_for = {
        "waiting_topic_review": "teacher",
        "waiting_subtitle_edit": "human_editor",
        "cover_pipeline_paused": "controller",
        "layout_review_required": "controller",
        "selecting_covers": "controller",
        "paused": "controller",
    }.get(state)
    if waiting_for:
        return _result("wait_human", batch_id, state, step, reply,
                       waitingFor=waiting_for, **extra)
    return _result(
        "command", batch_id, state, step, reply,
        command={"argv": [sys.executable, "-m", "pipeline.workflow", "next",
                          "--job", batch_id, "--json"]},
        **extra,
    )


def _ignore_signal(batch_id: str, orchestration: dict, event: str,
                   event_id: str, reason: str, state_before: str) -> dict:
    _record_event(orchestration, event, event_id, "ignored", state_before)
    _save(batch_id, orchestration)
    return _result(
        "wait_human", batch_id, orchestration["state"], "signal_ignored",
        f"批次 {batch_id} {reason}；信号已忽略，未改变流程状态。",
        ignored=True,
        event=event,
        waitingFor={
            "waiting_topic_review": "teacher",
            "waiting_subtitle_edit": "human_editor",
            "paused": "controller",
            "needs_codex": "codex",
        }.get(orchestration["state"]),
    )


def _save(batch_id: str, orchestration: dict, **kwargs) -> dict:
    orchestration["updatedAt"] = _now()
    return update_manifest(batch_id, orchestration=orchestration, **kwargs)


def mark_render_complete(batch_id: str) -> bool:
    """Move a published render out of the rendering state before cloud follow-up."""
    with workflow_lock(batch_id):
        manifest = read_manifest(batch_id)
        if manifest.get("stage") != "rendered":
            return False
        orchestration = _orchestration(manifest)
        if orchestration.get("state") != "rendering":
            return False
        orchestration["state"] = "planning_covers"
        _save(batch_id, orchestration, status="ok", error=None)
        return True


def _defer_transient_feishu_error(batch_id: str, step: str,
                                  error: Exception) -> dict | None:
    """Queue an exhausted, read-only Feishu retry instead of opening an incident."""
    directory = job_dir(batch_id)
    if not (directory / "manifest.json").is_file():
        return None
    with workflow_lock(batch_id):
        manifest = read_manifest(batch_id)
        orchestration = _orchestration(manifest)
        if orchestration["state"] in {"needs_codex", "paused", "archived", "completed"}:
            return None
        deferred = {
            "step": step,
            "kind": "transient",
            "reason": str(error),
            "at": _now(),
        }
        orchestration["deferredStep"] = deferred
        _save(batch_id, orchestration)
        return _result(
            "wait_human", batch_id, orchestration["state"], "feishu_retry_queue",
            f"飞书只读请求暂时失败，已重试后进入可恢复等待，不创建 Codex 事故：{error}",
            waitingFor="retry_queue", deferredStep=deferred)


@contextmanager
def workflow_lock(batch_id: str, *, lock_name=".workflow.lock", recover_stale=True):
    """Cross-process lock with bounded stale-lock recovery."""
    directory = job_dir(batch_id)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / lock_name
    payload = {
        "pid": os.getpid(), "host": socket.gethostname(), "createdAt": _now(),
        "epoch": time.time(),
    }
    for attempt in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False)
            break
        except FileExistsError:
            try:
                existing = read_json(path)
                stale = time.time() - float(existing.get("epoch", 0)) > LOCK_STALE_SECONDS
            except Exception:
                stale = time.time() - path.stat().st_mtime > LOCK_STALE_SECONDS
            if stale and recover_stale and attempt == 0:
                path.unlink(missing_ok=True)
                continue
            raise WorkflowLocked(f"批次 {batch_id} 正由另一进程执行")
    try:
        yield
    finally:
        try:
            current = read_json(path)
            if int(current.get("pid", -1)) == os.getpid():
                path.unlink(missing_ok=True)
        except FileNotFoundError:
            pass


def _source_fingerprint(path: Path) -> dict:
    if path.is_file():
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return {"kind": "file", "sizeBytes": path.stat().st_size,
                "sha256": digest.hexdigest()}
    files = sorted(p for p in path.rglob("*") if p.is_file())
    digest = hashlib.sha256()
    for item in files:
        relative = item.relative_to(path).as_posix()
        digest.update(relative.encode("utf-8"))
        digest.update(str(item.stat().st_size).encode("ascii"))
    return {"kind": "directory", "files": len(files), "sha256": digest.hexdigest()}


def _normalize_origin(value: dict, *, monthly=False) -> dict:
    """Normalize optional material metadata while preserving transport fields."""
    result = dict(value)
    declared = str(result.get("materialType") or "").strip().replace("|", "｜")
    searchable = "\n".join(str(result.get(key) or "") for key in (
        "instructionText", "remark", "note", "raw"))
    inferred = [name for name in MATERIAL_TYPES if name in searchable]
    category = next((name for name in MATERIAL_TYPES
                     if declared == name or declared.startswith(f"{name}｜")), "")
    if declared and not category:
        raise WorkflowError(
            f"素材类型必须以{'、'.join(MATERIAL_TYPES)}之一开头，实际为：{declared}")
    if not declared and len(inferred) == 1:
        category = inferred[0]
        declared = category
    elif not declared and len(inferred) > 1:
        raise WorkflowError(f"素材说明同时包含多个类型：{'、'.join(inferred)}")

    # Fold the short-lived split-field format into the one canonical value.
    legacy_note = str(result.pop("materialNote", "") or "").strip()
    if declared and declared == category and legacy_note:
        suffix = legacy_note
        for ending in (f"的{category}", category):
            if suffix.endswith(ending):
                suffix = suffix[:-len(ending)].rstrip("的 ：:｜|")
                break
        if suffix:
            declared = f"{category}｜{suffix}"
    if monthly and not declared:
        declared = "口播素材｜菲一月运"
    if declared:
        result["materialType"] = declared
    instruction_text = str(result.get("instructionText") or "").strip()
    if instruction_text and not declared:
        raise WorkflowError(
            "下载/跑选题指令缺少可识别的素材类型；请明确现场素材、口播素材或直播素材")
    return result


def _parse_origin(raw: str, *, monthly=False) -> dict:
    """Accept inline JSON or a JSON metadata-file path from the executor."""
    if not raw:
        return {}
    try:
        value = json.loads(raw)
        return _normalize_origin(value if isinstance(value, dict) else {"raw": raw}, monthly=monthly)
    except json.JSONDecodeError:
        try:
            origin_path = Path(raw).expanduser().resolve()
            if origin_path.is_file():
                value = read_json(origin_path)
                if not isinstance(value, dict):
                    raise WorkflowError(f"素材元数据必须是 JSON 对象：{origin_path}")
                return _normalize_origin(value, monthly=monthly)
        except OSError:
            pass
        return _normalize_origin({"raw": raw}, monthly=monthly)


def _result(action: str, batch_id: str, state: str, step: str,
            reply: str, **extra) -> dict:
    if action not in ACTIONS:
        raise AssertionError(action)
    return {
        "schemaVersion": SCHEMA_VERSION, "ok": action != "incident",
        "action": action, "batchId": batch_id, "state": state,
        "stateLabel": STATE_LABELS.get(state, state), "step": step,
        "replyText": reply, **extra,
    }


def _command(batch_id: str, state: str, step: str, argv: list[str], reply: str = "", *,
             background: bool = False) -> dict:
    command = {"argv": argv, "display": shlex.join(argv)}
    if background:
        command["background"] = True
    return _result("command", batch_id, state, step, reply,
                   command=command,
                   postSuccessCommand={"argv": [sys.executable, "-m", "pipeline.workflow",
                                                "reconcile", "--job", batch_id, "--json"]})


def _agent(batch_id: str, state: str, step: str, module: str,
           task: str, proposals: str, reply: str = "", *,
           apply_checkpoint: str | None = None) -> dict:
    directory = job_dir(batch_id)
    apply_command = {"argv": [sys.executable, "-m", module, "apply", "--job", batch_id]}
    if apply_checkpoint:
        apply_command["background"] = True
        apply_command["resume"] = (directory / apply_checkpoint).exists()
    return _result(
        "agent_task", batch_id, state, step, reply,
        prepareCommand={"argv": [sys.executable, "-m", module, "prepare", "--job", batch_id]},
        taskFile=str(directory / task), proposalFile=str(directory / proposals),
        dryRunCommand={"argv": [sys.executable, "-m", module, "apply", "--job", batch_id,
                                "--dry-run"]},
        applyCommand=apply_command,
        postSuccessCommand={"argv": [sys.executable, "-m", "pipeline.workflow",
                                     "reconcile", "--job", batch_id, "--json"]},
    )


def ingest(source: str, origin: str = "", ip_id: str = "", *,
           workflow_version: str = DEFAULT_WORKFLOW_VERSION,
           whole_source: bool = False, feiyi_monthly: bool = False,
           reference_script: str = "") -> dict:
    if reference_script and not feiyi_monthly:
        raise WorkflowError("参考原稿仅用于 --feiyi-monthly")
    if feiyi_monthly:
        whole_source = True
        if workflow_version != "v2-test":
            raise WorkflowError("菲一月运需要 V2 草稿审核")
    if workflow_version not in {"v1", "v2-test", "v3-fast"}:
        raise WorkflowError("工作流版本须为v1、v2-test 或 v3-fast")
    isolated_enabled = os.environ.get("LIVECLIP_ISOLATED_TOPICS_ENABLED", "false").strip().lower() == "true"
    if workflow_version == "v3-fast":
        if whole_source:
            raise WorkflowError("完整口播沿用原流程，快速选题只用于从原片提取多个观点")
        isolated_enabled = True
    if whole_source and not isolated_enabled:
        raise WorkflowError("完整口播选题要求启用独立选题流程；未登记批次")
    path = Path(source).expanduser().resolve()
    if not path.exists():
        raise WorkflowError(f"素材路径不存在：{path}")
    if path.is_dir() and not any(p.is_file() for p in path.rglob("*")):
        raise WorkflowError(f"素材目录为空：{path}")
    parsed_origin = _parse_origin(origin, monthly=feiyi_monthly)
    from .ip_profiles import (IpProfileError, build_profile_snapshot,
                              ip_id_for_chat, normalize_ip_id,
                              profile_definition)
    explicit_ip = (ip_id or parsed_origin.get("ipId")
                   or parsed_origin.get("ipTeacher") or parsed_origin.get("IP老师"))
    chat_id = parsed_origin.get("chatId") or parsed_origin.get("chat_id")
    try:
        routed_ip = ip_id_for_chat(chat_id)
        normalized_explicit = (
            normalize_ip_id(explicit_ip, default=False) if explicit_ip else None)
        if routed_ip and normalized_explicit and routed_ip != normalized_explicit:
            raise IpProfileError(
                f"飞书群 {chat_id} 已固定为 {profile_definition(routed_ip)['name']}，"
                f"拒绝改为 {profile_definition(normalized_explicit)['name']}")
        normalized_ip = routed_ip or normalized_explicit or ("feiyi" if feiyi_monthly else normalize_ip_id(""))
        ip_profile = build_profile_snapshot(normalized_ip)
    except IpProfileError as error:
        raise WorkflowError(str(error)) from None
    if feiyi_monthly:
        from .monthly import read_reference
        from .monthly_media import probe
        if ip_profile["id"] != "feiyi" or not path.is_file():
            raise WorkflowError("菲一月运入口仅接受菲一老师的一条竖屏原片")
        if parsed_origin.setdefault("materialType", "口播素材｜菲一月运").split("｜")[0] != "口播素材":
            raise WorkflowError("菲一月运与现场或直播素材类型冲突")
        media = probe(path)
        reference = read_reference(reference_script)
    parsed_origin["ipId"] = ip_profile["id"]
    parsed_origin["ipTeacher"] = ip_profile["name"]
    manifest = create_job(str(path), ip_profile=ip_profile)
    batch_id = manifest["batchId"]
    orchestration = _orchestration(manifest)
    orchestration.update({
        "state": "transcribing", "origin": parsed_origin,
        "sourceFingerprint": _source_fingerprint(path),
    })
    orchestration["workflowVersion"] = workflow_version
    if feiyi_monthly:
        orchestration["feiyiMonthly"] = {"version": 1, **media}
        if reference:
            write_json(job_dir(batch_id) / "monthly-reference.json", reference)
            orchestration["feiyiMonthly"]["referenceHash"] = reference["sha256"]
    from .xingzuo_cover import POLICY
    cover_policy = {**POLICY, "enabled": bool(ip_profile["coverEnabled"])}
    _save(batch_id, orchestration, cover_pipeline=cover_policy)
    if isolated_enabled:
        from .isolated_topics import POLICY as isolated_policy
        from .subtitle_adjudication import POLICY_KEY as adjudication_key
        new_policy = {**isolated_policy, adjudication_key: True}
        if workflow_version == "v3-fast":
            new_policy.update({adjudication_key: False, "editorVersion": "v3-fast",
                "fiveDimensionReview": False, "evidenceFirstReview": False, "storyFirst": False, "openingSearch": False,
                "editorWindowMs": 35 * 60_000, "requestBytes": 180000,
                "courseEditor": [batch_id], "longReview": True, "stagedEditor": True})
        if whole_source:
            new_policy["wholeSource"] = True
        if feiyi_monthly:
            new_policy["feiyiMonthlyReview"] = True
        update_manifest(batch_id, isolated_topics=new_policy)
        from .subtitle_recheck import POLICY as subtitle_policy
        update_manifest(batch_id, subtitle_recheck=({"enabled": False, "mode": "selected-spans"}
            if workflow_version == "v3-fast" else dict(subtitle_policy)))
    return _result(
        "command", batch_id, "transcribing", "ingest",
        f"{ip_profile['name']}素材已登记，批次 {batch_id}，开始执行转录。",
        command={"argv": [sys.executable, "-m", "pipeline.transcribe", str(path),
                          "--job", batch_id]},
        postSuccessCommand={"argv": [sys.executable, "-m", "pipeline.workflow",
                                     "reconcile", "--job", batch_id, "--json"]},
    )


def _set_action(batch_id: str, orchestration: dict, state: str, action: dict) -> dict:
    orchestration["state"] = state
    orchestration["lastAction"] = {
        "action": action["action"], "step": action["step"], "at": _now(),
    }
    _save(batch_id, orchestration)
    action["state"] = state
    action["stateLabel"] = STATE_LABELS[state]
    return action


def _cover_layout_wait(batch_id: str, directory: Path, orchestration: dict) -> dict | None:
    from .xingzuo_cover import LAYOUT_REVIEW_REQUIRED, PRODUCTION_STATE_JSON, blocked_layout_items

    state_path = directory / PRODUCTION_STATE_JSON
    if not state_path.is_file():
        return None
    blocked = blocked_layout_items(read_json(state_path))
    if not blocked:
        return None
    indexes = "、".join(f"D{item['index']}" for item in blocked)
    action = _result(
        "wait_human", batch_id, LAYOUT_REVIEW_REQUIRED, LAYOUT_REVIEW_REQUIRED,
        f"批次 {batch_id} 的 {indexes} 第3次版式审核未通过，已暂停自动回写，请人工处理。",
        waitingFor="controller", blockedCovers=blocked, stateFile=str(state_path),
    )
    return _set_action(batch_id, orchestration, LAYOUT_REVIEW_REQUIRED, action)


def _require_real_source(manifest: dict) -> Path:
    raw = str(manifest.get("sourcePath") or "").strip()
    if not raw or raw.startswith("feishu-legacy:"):
        raise WorkflowError(
            "legacy 镜像没有真实源视频路径；请先确认素材并写回 manifest.sourcePath")
    source = Path(raw).expanduser().resolve()
    if not source.is_file():
        raise WorkflowError(f"源视频路径不存在或不是文件：{source}")
    return source


def _validate_transcription_duration(manifest: dict, directory: Path) -> None:
    """Reject mismatched ASR artifacts before any downstream/cloud action."""
    artifacts = manifest.get("artifacts") or {}
    validation = artifacts.get("durationValidation") or {}
    source_payload = None
    source_path = directory / "semantic-source.json"
    if source_path.is_file():
        source_payload = read_json(source_path)
        result = source_payload.get("result") or {}
        validation = validation or result.get("durationValidation") or {}
    else:
        result = {}

    provenance = result.get("sourceProvenance") or {}
    recorded_fingerprint = (
        (manifest.get("orchestration") or {}).get("sourceFingerprint") or {})
    replacement = (manifest.get("orchestration") or {}).get("sourceReplacement")
    replacement_duration = 0
    if provenance:
        expected_path = str(manifest.get("sourcePath") or "").strip()
        actual_path = str(provenance.get("path") or "").strip()
        if replacement:
            active = replacement["activeSource"]
            source = _require_real_source(manifest)
            stat = source.stat()
            if (Path(active["path"]).resolve() != source
                    or active["fingerprint"] != recorded_fingerprint
                    or stat.st_size != recorded_fingerprint.get("sizeBytes")
                    or stat.st_mtime_ns != active["mtimeNs"]):
                raise WorkflowError("替换素材与已核验登记不一致，拒绝进入下游")
            replacement_duration = active["mediaDurationMs"]
            # Retain the actual ASR input even when an audited replacement
            # supplies the same timeline for future cuts and rendering.
            previous = replacement["transcriptionSource"]
            if provenance == previous:
                expected_path = previous["path"]
                recorded_fingerprint = previous
        if expected_path and actual_path:
            expected_resolved = os.path.normcase(str(
                Path(expected_path).expanduser().resolve()))
            actual_resolved = os.path.normcase(str(
                Path(actual_path).expanduser().resolve()))
            if expected_resolved != actual_resolved:
                raise WorkflowError(
                    "语义源记录的实际输入路径与批次 sourcePath 不一致，拒绝进入下游")
        recorded_sha = str(recorded_fingerprint.get("sha256") or "")
        actual_sha = str(provenance.get("sha256") or "")
        if recorded_sha and actual_sha and recorded_sha != actual_sha:
            raise WorkflowError(
                "语义源记录的实际输入 SHA256 与批次源指纹不一致，拒绝进入下游")

    media_duration_ms = int(
        replacement_duration
        or artifacts.get("mediaDurationMs")
        or validation.get("mediaDurationMs")
        or ((result.get("sourceProvenance") or {}).get("mediaDurationMs") or 0)
        or (((manifest.get("orchestration") or {}).get("origin") or {})
            .get("duration_ms") or 0)
    )
    transcript_end_ms = int(
        validation.get("transcriptEndMs")
        or artifacts.get("durationMs")
        or max((int(item.get("end_time") or 0)
                for item in result.get("utterances") or []), default=0)
    )
    if media_duration_ms <= 0 or transcript_end_ms <= 0:
        return

    targeted = bool(
        validation.get("targeted")
        or artifacts.get("sourceRange")
        or result.get("sourceRange"))
    coverage = transcript_end_ms / media_duration_ms
    reasons = []
    if transcript_end_ms > media_duration_ms + 2000:
        reasons.append("转录时间戳超过素材时长")
    if (not targeted and coverage < 0.90
            and not validation.get("overrideApplied")):
        reasons.append(f"全量转录覆盖率仅 {coverage:.1%}")
    if reasons:
        raise WorkflowError(
            "转录产物与源素材时长不一致，拒绝进入下游或同步飞书："
            + "；".join(reasons)
            + f"（素材 {media_duration_ms / 1000:.3f}s，"
              f"转录终点 {transcript_end_ms / 1000:.3f}s）")


def next_action(batch_id: str) -> dict:
    if not (job_dir(batch_id) / "manifest.json").is_file():
        return _result(
            "wait_human", batch_id, "inspection", "unknown_job",
            f"找不到批次 {batch_id}（jobs/ 下无 manifest.json）；未创建空任务或诊断包。",
            ok=False, waitingFor="controller")
    with workflow_lock(batch_id):
        manifest = read_manifest(batch_id)
        orchestration = _orchestration(manifest)
        state = orchestration["state"]
        pending_reselect = job_dir(batch_id) / ".reselect-pending.json"
        if pending_reselect.exists():
            pending = read_json(pending_reselect)
            return _result(
                "command", batch_id, state, "reselect_recovery", "先恢复中断的重选切换，再继续当前轮次。",
                command={"argv": [sys.executable, "-m", "pipeline.workflow", "reselect", "--job", batch_id,
                                  "--request-id", pending["requestId"], "--reason", pending["reason"], "--json"]})
        if state == "pending_review":
            return _result("wait_human", batch_id, state, "history_review",
                           orchestration.get("statusReview", {}).get("reason", "历史批次需确认是否继续制作"),
                           waitingFor="controller")
        if state == "archived" or (state == "completed" and manifest.get("closure")):
            return _result("complete", batch_id, state, "closed",
                           f"批次 {batch_id} 已收尾：{manifest.get('closure', {}).get('reason', '历史归档')}。")
        if state == "paused":
            return _result("wait_human", batch_id, state, "paused",
                           f"批次 {batch_id} 已停止，发送“继续”后从断点恢复。",
                           waitingFor="controller")
        if state == "needs_codex":
            return _incident_result(batch_id, orchestration.get("incidentId"))
        if deferred := orchestration.get("deferredStep"):
            return _result("wait_human", batch_id, state, "deferred_step",
                           deferred["reason"], waitingFor="retry_queue", deferredStep=deferred)
        if is_task(manifest) and (job_dir(batch_id) / ".production-step.lock").exists():
            return _result("wait_human", batch_id, state, "step_locked",
                           "正式制作步骤已锁定，需核实进程后再续做。", waitingFor="running_process")
        if state == "rendering" and (job_dir(batch_id) / ".render.lock").exists():
            return _result("wait_human", batch_id, state, "render_running",
                           "该任务已有渲染进程，等待本次编码完成；未重复启动。",
                           waitingFor="running_process")
        if is_task(manifest) and state != "completed":
            from .render_tasks import verify
            verify(batch_id)
        stage = manifest.get("stage", "created")
        directory = job_dir(batch_id)
        if stage != "created":
            _validate_transcription_duration(manifest, directory)

        if stage == "created":
            action = _command(batch_id, "transcribing", "transcribe", [
                sys.executable, "-m", "pipeline.transcribe", manifest["sourcePath"],
                "--job", batch_id])
            return _set_action(batch_id, orchestration, "transcribing", action)
        if orchestration.get("workflowVersion") == "v3-fast" and (
                stage == "transcribed" or (stage in {"corrected", "sanitized"}
                                           and (manifest.get("isolatedTopics") or {}).get("courseEditor"))):
            from .staged_editor import ready
            if ready(manifest):
                action = _command(batch_id, "reviewing_topics", "course_editor", [
                    sys.executable, "-m", "pipeline.course_editor", "--job", batch_id], background=True)
                return _set_action(batch_id, orchestration, "reviewing_topics", action)
            action = _command(batch_id, "selecting_topics", "fast_topics", [
                sys.executable, "-m", "pipeline.fast_topics", "--job", batch_id], background=True)
            return _set_action(batch_id, orchestration, "selecting_topics", action)
        if stage == "transcribed":
            from .correct_agent import APPLY_CHECKPOINT
            action = _agent(batch_id, "correcting", "correct", "pipeline.correct_agent",
                            "correction-task.md", "correction-proposals.json",
                            apply_checkpoint=APPLY_CHECKPOINT)
            return _set_action(batch_id, orchestration, "correcting", action)
        if stage in {"corrected", "sanitized"} and orchestration.get("workflowVersion") != "v3-fast" and not (
                directory / "correction-audit-report.json").exists():
            from .correction_audit_agent import APPLY_CHECKPOINT
            action = _agent(
                batch_id, "correcting", "correction_audit",
                "pipeline.correction_audit_agent",
                "correction-audit-task.md", "correction-audit-proposals.json",
                apply_checkpoint=APPLY_CHECKPOINT)
            return _set_action(batch_id, orchestration, "correcting", action)
        if stage in {"corrected", "sanitized"}:
            from .isolated_topics import enabled as isolated_enabled
            if isolated_enabled(manifest):
                action = _command(batch_id, "selecting_topics", "isolated_topics", [
                    sys.executable, "-m", "pipeline.isolated_topics", "run", "--job", batch_id], background=True)
                return _set_action(batch_id, orchestration, "selecting_topics", action)
            action = _agent(batch_id, "selecting_topics", "topics", "pipeline.topic_agent",
                            "topic-task.md", "topic-proposals.json")
            return _set_action(batch_id, orchestration, "selecting_topics", action)
        if stage == "topic_candidates":
            from .isolated_topics import enabled as isolated_enabled
            if isolated_enabled(manifest):
                from .topic_review import REPORT_JSON, load_report, controller_selection
                if not (directory / REPORT_JSON).exists():
                    from .course_editor import members, report_path
                    if members(manifest) and not report_path(manifest).is_file():
                        action = _command(batch_id, "reviewing_topics", "course_editor", [
                            sys.executable, "-m", "pipeline.course_editor", "--job", batch_id], background=True)
                        return _set_action(batch_id, orchestration, "reviewing_topics", action)
                    action = _command(batch_id, "reviewing_topics", "topic_review", [
                        sys.executable, "-m", "pipeline.topic_review", "run", "--job", batch_id], background=True)
                    return _set_action(batch_id, orchestration, "reviewing_topics", action)
                report = load_report(batch_id)
                if not report["items"]:
                    return _result("wait_human", batch_id, "reviewing_topics", "no_topic_candidates",
                        "本轮没有符合条件的选题。选题记录已保存，飞书选题表无新增。",
                        waitingFor="controller", reportFile=str(directory / REPORT_JSON))
                from .feishu_sync import review_exceptions_presented
                if not review_exceptions_presented(batch_id, report):
                    action = _command(batch_id, "reviewing_topics", "review_exceptions", [
                        sys.executable, "-m", "pipeline.feishu_sync", "review-exceptions", "--job", batch_id],
                        background=True)
                    return _set_action(batch_id, orchestration, "reviewing_topics", action)
                controller_admitted = controller_selection(batch_id, report)
                if not report["approvedCandidates"] and not controller_admitted:
                    return _result("wait_human", batch_id, "reviewing_topics", "topic_review_exception",
                        "独立审核没有可自动制作的选题，结论和原因已保存到审核台；未自动放行。",
                        waitingFor="controller", reportFile=str(directory / REPORT_JSON), feishuUrl=_feishu_url(batch_id))
                if manifest["isolatedTopics"].get("bodyFirstReview") is True and not controller_admitted:
                    action = _command(batch_id, "writing_titles", "titles", [
                        sys.executable, "-m", "pipeline.title_agent", "apply", "--job", batch_id])
                    return _set_action(batch_id, orchestration, "writing_titles", action)
            action = _agent(batch_id, "writing_titles", "titles", "pipeline.title_agent",
                            "title-task.md", "title-proposals.json")
            return _set_action(batch_id, orchestration, "writing_titles", action)
        if stage == "planned":
            from .isolated_topics import enabled as isolated_enabled
            if isolated_enabled(manifest):
                from .topic_review import require_plan_review
                require_plan_review(batch_id)
            action = _command(batch_id, "pushing_feishu", "push_feishu", [
                sys.executable, "-m", "pipeline.feishu_sync", "push", "--job", batch_id], background=True)
            return _set_action(batch_id, orchestration, "pushing_feishu", action)
        active_retest = (orchestration.get("retest") or {}).get("active")
        from .formal_v2 import enabled as formal_v2_enabled, load_state as v2_state
        v2_started = (stage == "awaiting_selection" and not active_retest
                      and not orchestration.get("selectedIndexes")
                      and formal_v2_enabled(manifest) and v2_state(manifest) is not None)
        monthly = orchestration.get("feiyiMonthly")
        if monthly and (directory / "monthly" / "state.json").exists():
            v2_started = True
        from .subtitle_recheck import (enabled as recheck_enabled, artifact_is_current as recheck_current,
                                      publication_is_current as recheck_published)
        if (stage == "awaiting_selection" and not active_retest
                and not v2_started
                and not orchestration.get("selectedIndexes") and recheck_enabled(manifest)
                and (not recheck_current(batch_id) or (feishu_configured() and not recheck_published(batch_id)))):
            argv = [sys.executable, "-m", "pipeline.subtitle_recheck", "--job", batch_id]
            if feishu_configured():
                argv.append("--publish")
            from .subtitle_adjudication import enabled as adjudication_enabled
            activity = "字幕精查" if adjudication_enabled(manifest) else "音频二次识别"
            action = _command(batch_id, "rechecking_subtitles", "subtitle_recheck", argv,
                f"批次 {batch_id} 正在对通过选题做{activity}，疑点写入选题表。", background=True)
            return _set_action(batch_id, orchestration, "rechecking_subtitles", action)
        if monthly and stage == "awaiting_selection":
            from .monthly import next_action as monthly_next
            action = monthly_next(batch_id)
            return _set_action(batch_id, orchestration, action["state"], action)
        from .isolated_topics import enabled as isolated_enabled, human_review_required
        # V1 keeps drafts as a sidecar. V2 explicitly embeds them before review.
        if (stage == "awaiting_selection" and not active_retest
                and formal_v2_enabled(manifest) and not orchestration.get("selectedIndexes")):
            if not isolated_enabled(manifest) and not (directory / "highlight-selection-audit.json").exists():
                action = _agent(batch_id, "selecting_highlights", "highlights",
                                "pipeline.highlight_agent", "highlight-task.md", "highlight-proposals.json")
            else:
                from .formal_v2 import next_action as draft_next
                action = draft_next(batch_id, manifest)
            return _set_action(batch_id, orchestration, action["state"], action)
        if (stage == "awaiting_selection" and not active_retest
                and human_review_required(manifest) and orchestration.get("pendingSelectionSignal")
                and not orchestration.get("selectedIndexes")):
            pending = orchestration["pendingSelectionSignal"]
            action = _command(batch_id, "waiting_topic_review", "complete_human_selection", [
                sys.executable, "-m", "pipeline.workflow", "signal", "--job", batch_id,
                "--event", "selection_done", "--event-id", pending.get("eventId") or "human-selection-after-recheck"])
            return _set_action(batch_id, orchestration, "waiting_topic_review", action)
        if (stage == "awaiting_selection" and not active_retest
                and isolated_enabled(manifest) and not human_review_required(manifest)
                and not orchestration.get("selectedIndexes")):
            from .topic_review import require_plan_review
            require_plan_review(batch_id)
            action = _command(batch_id, "waiting_topic_review", "auto_selection", [
                sys.executable, "-m", "pipeline.workflow", "signal", "--job", batch_id,
                "--event", "selection_done", "--event-id", "isolated-review-auto-selection", "--json"])
            return _set_action(batch_id, orchestration, "waiting_topic_review", action)
        if (stage == "awaiting_selection" and not active_retest
                and not isolated_enabled(manifest)
                and not (directory / "highlight-selection-audit.json").exists()):
            action = _agent(batch_id, "selecting_highlights", "highlights",
                            "pipeline.highlight_agent", "highlight-task.md",
                            "highlight-proposals.json")
            return _set_action(batch_id, orchestration, "selecting_highlights", action)
        if stage == "awaiting_selection" and not orchestration.get("selectedIndexes"):
            orchestration["state"] = "waiting_topic_review"
            _save(batch_id, orchestration)
            count = int((manifest.get("artifacts") or {}).get("topics", 0))
            return _result(
                "wait_human", batch_id, "waiting_topic_review", "teacher_selection",
                f"批次 {batch_id} 已完成 {count} 条选题和高光，"
                + "请老师在飞书选题；完成后发送“选题好了”。",
                waitingFor="teacher", feishuUrl=_feishu_url(batch_id),
                syncCommand={"argv": [sys.executable, "-m", "pipeline.workflow",
                                      "reconcile", "--job", batch_id, "--json"]})
        if stage in {"awaiting_selection", "selected"}:
            if orchestration.get("state") == "waiting_subtitle_edit":
                review_note = ""
                if isolated_enabled(manifest) and not active_retest:
                    from .topic_review import load_report
                    counts = load_report(batch_id)["counts"]
                    review_note = (f" AI审核：通过{counts['pass']}条、淘汰{counts['reject']}条、"
                                   f"留待人工判断{counts['needs_human']}条；异常项已留档，未进入本轮制作。")
                return _result(
                    "wait_human", batch_id, "waiting_subtitle_edit", "subtitle_edit",
                    f"批次 {batch_id} 已冻结 {len(orchestration['selectedIndexes'])} 条选题，等待真人剪辑精修字幕。" + review_note,
                    waitingFor="human_editor",
                    syncCommand={"argv": [sys.executable, "-m", "pipeline.workflow",
                                          "reconcile", "--job", batch_id, "--json"]})
            if orchestration.get("state") != "validating_subtitles":
                raise WorkflowError("选题已冻结，但尚未收到“字幕精修好了”信号")
            _require_real_source(manifest)
            from .speech_activity import artifact_is_current
            if not artifact_is_current(batch_id, manifest):
                action = _command(batch_id, "validating_subtitles", "speech_activity", [
                    sys.executable, "-m", "pipeline.speech_activity", "--job", batch_id],
                    f"批次 {batch_id} 正在字幕批准前检测无语音区间；此步骤不生成成片。")
                return _set_action(
                    batch_id, orchestration, "validating_subtitles", action)
            action = _command(batch_id, "validating_subtitles", "subtitle_readback", [
                sys.executable, "-m", "pipeline.subtitle_reader", "--job", batch_id,
                "--selected-only"])
            return _set_action(batch_id, orchestration, "validating_subtitles", action)
        if stage == "subtitle_approved":
            _require_real_source(manifest)
            action = _agent(batch_id, "laying_out_titles", "title_layout",
                            "pipeline.title_layout", "title-layout-task.md",
                            "title-layout-proposals.json")
            return _set_action(batch_id, orchestration, "laying_out_titles", action)
        if stage == "layout_ready":
            _require_real_source(manifest)
            from .speech_activity import artifact_is_current
            if not artifact_is_current(batch_id, manifest):
                action = _command(batch_id, "detecting_pauses", "speech_activity", [
                    sys.executable, "-m", "pipeline.speech_activity", "--job", batch_id],
                    f"批次 {batch_id} 正在检测超过1秒的无语音停顿；此步骤不生成成片。")
                return _set_action(
                    batch_id, orchestration, "detecting_pauses", action)
            from .teacher_sticker import (TASK_MD as STICKER_TASK_MD,
                                          artifact_is_current as sticker_layout_is_current)
            if not sticker_layout_is_current(batch_id, manifest):
                action = _agent(
                    batch_id, "planning_teacher_stickers", "teacher_sticker_layout",
                    "pipeline.teacher_sticker", STICKER_TASK_MD,
                    "teacher-sticker-proposals.json",
                    f"批次 {batch_id} 正在根据代表帧判断人物位置，并审核默认靠左、遮脸换右的固定贴片布局。")
                return _set_action(
                    batch_id, orchestration, "planning_teacher_stickers", action)
            orchestration["state"] = "rendering"
            _save(batch_id, orchestration)
            action = _command(batch_id, "rendering", "render_full", [
                sys.executable, "-m", "pipeline.render", "--job", batch_id,
                "--workflow-full", "--run-id", orchestration["runId"]], background=True)
            return action
        retest = orchestration.get("retest") or {}
        cover_policy = manifest.get("coverPipeline") or {}
        if stage == "rendered" and retest.get("active"):
            if not feishu_configured():
                if is_task(manifest) or retest.get("sourceBatchId"):
                    raise WorkflowError("制作任务需要回读飞书封面字段，当前缺少飞书配置")
                note = "成片路径已回写，本次未生成封面"
                _finish_retest(batch_id, orchestration, note)
                return _result("complete", batch_id, "completed", "video_retest_complete", note,
                               indexes=retest["indexes"], feishuUrl=_feishu_url(batch_id))
            if not cover_policy:
                from .xingzuo_cover import POLICY
                cover_policy = dict(POLICY)
                _save(batch_id, orchestration, cover_pipeline=cover_policy)
        new_cover_enabled = (
            config.AUTO_COVER_PIPELINE_ENABLED
            and cover_policy.get("enabled") is True
            and cover_policy.get("provider") == "xingzuo-cover"
            and int(cover_policy.get("contractVersion", 0)) == 1
        )
        if stage in {"rendered", "cover_generated"}:
            layout_wait = _cover_layout_wait(batch_id, directory, orchestration)
            if layout_wait is not None:
                return layout_wait
        if (stage == "rendered" and not new_cover_enabled) or (
                stage == "cover_generated"
                and not config.AUTO_COVER_PIPELINE_ENABLED):
            orchestration["state"] = "cover_pipeline_paused"
            _save(batch_id, orchestration)
            if config.AUTO_COVER_PIPELINE_ENABLED:
                pause_message = (
                    f"批次 {batch_id} 的视频已全部渲染完成，但该批次没有启用有效的 "
                    "xingzuo-cover v1 契约；执行器到此停止，不自动补写契约或生成封面。"
                )
            else:
                pause_message = (
                    f"批次 {batch_id} 的视频已全部渲染完成；当前封面流水线已暂停，"
                    "执行器到此停止，不规划、生成或上传封面。"
                )
            return _result(
                "wait_human", batch_id, "cover_pipeline_paused",
                "cover_pipeline_paused",
                pause_message,
                waitingFor="controller",
                syncCommand={"argv": [sys.executable, "-m", "pipeline.workflow",
                                      "reconcile", "--job", batch_id, "--json"]})
        if stage == "rendered":
            from .xingzuo_cover import (
                PLANNING_PROPOSALS_JSON, PLANNING_TASK_MD,
                PRODUCTION_STATE_JSON, PRODUCTION_TASK_JSON,
                PRODUCTION_TASK_MD,
            )
            if not (directory / PRODUCTION_TASK_JSON).exists():
                if not orchestration.get("coverRecordIds"):
                    if not feishu_configured():
                        raise WorkflowError("封面策划需要实时回读飞书封面字段")
                    rows = _cover_candidate_rows(manifest, retest)
                    if not rows:
                        raise WorkflowError("找不到本次成片对应的飞书记录")
                    missing = [row["recordId"] for row in rows if not row.get("cover")]
                    orchestration["coverRecordIds"] = missing
                    if not missing:
                        indexes = [int(row["index"]) for row in rows]
                        note = "成片路径已回写，已有封面均已保留"
                        _finish_render(batch_id, manifest, orchestration, indexes, note)
                        return _result("complete", batch_id, "completed",
                                       "video_retest_complete" if retest else "complete",
                                       note, indexes=indexes,
                                       feishuUrl=_feishu_url(_feishu_record_batch_id(batch_id, orchestration)))
                action = _agent(
                    batch_id, "planning_covers", "cover_planning",
                    "pipeline.xingzuo_cover", PLANNING_TASK_MD,
                    PLANNING_PROPOSALS_JSON,
                    f"批次 {batch_id} 正在按 xingzuo-cover Skill 制订封面方案。")
                action["taskKind"] = "cover_planning"
                action["skill"] = {
                    "name": "xingzuo-cover", "contractVersion": 1,
                }
                return _set_action(batch_id, orchestration, "planning_covers", action)
            production = read_json(directory / PRODUCTION_TASK_JSON)
            orchestration["state"] = "generating_covers"
            _save(batch_id, orchestration)
            return _result(
                "agent_task", batch_id, "generating_covers", "cover_generation",
                f"批次 {batch_id} 正在自动生成并质检 {len(production['items'])} 张封面。",
                taskKind="cover_production",
                imageBackend=production.get("imageBackend", "fluxport"),
                skill={"name": "xingzuo-cover", "contractVersion": 1,
                       "root": production["skill"]["root"],
                       "fingerprint": production["skill"]["fingerprint"]},
                taskFile=str(directory / PRODUCTION_TASK_MD),
                proposalFile=str(directory / PRODUCTION_STATE_JSON),
                runnerCommand={"argv": [
                    sys.executable, production["runtimeScript"], "run",
                    "--task", str(directory / PRODUCTION_TASK_JSON),
                    "--state", str(directory / PRODUCTION_STATE_JSON),
                ]},
                finalizeCommand={"argv": [sys.executable, "-m", "pipeline.xingzuo_cover",
                                          "finalize", "--job", batch_id]},
                postSuccessCommand={"argv": [sys.executable, "-m", "pipeline.workflow",
                                             "reconcile", "--job", batch_id, "--json"]})
        if stage == "cover_generated":
            orchestration["state"] = "writing_back"
            _save(batch_id, orchestration)
            return _command(batch_id, "writing_back", "result_writeback", [
                sys.executable, "-m", "pipeline.workflow", "writeback", "--job", batch_id])
        if stage == "completed":
            orchestration["state"] = "completed"
            _save(batch_id, orchestration)
            note = (orchestration.get("completionNote") or retest.get("completionNote")
                    or ("成片路径已回写，本次未生成封面" if retest else "成片、封面和飞书结果均已回写"))
            return _result("complete", batch_id, "completed", "complete",
                           f"批次 {batch_id} 已完成：{note}。",
                           feishuUrl=_feishu_url(batch_id))
        raise WorkflowError(f"无法识别 stage={stage} 的下一步")


def _feishu_url(batch_id: str | None = None) -> str:
    if batch_id:
        from .ip_profiles import base_token_for_manifest, selection_table_id_for_manifest
        manifest = read_manifest(batch_id)
        base_token = base_token_for_manifest(manifest)
        table_id = selection_table_id_for_manifest(manifest)
    else:
        base_token = config.FEISHU_BASE_TOKEN
        table_id = config.FEISHU_TABLE_ID
    if not base_token:
        return ""
    table = f"?table={table_id}" if table_id else ""
    return f"https://feishu.cn/base/{base_token}{table}"


def _local_freeze(batch_id: str) -> list[int]:
    path = job_dir(batch_id) / "feishu-rows.json"
    data = read_json(path)
    if any(is_selected_status(row.get("status")) and row.get("aiReviewVerdict") in {"淘汰", "需人工判断"}
           for row in data.get("rows", [])):
        raise WorkflowError("尚未通过AI审核的例外项不能自动纳入本轮制作")
    selected = sorted(int(row["index"]) for row in data.get("rows", [])
                      if is_selected_status(row.get("status")))
    if not selected:
        raise WorkflowError("没有任何已选中选题，不能冻结批次")
    from .formal_v2 import require_uploaded
    require_uploaded(read_manifest(batch_id), [str(row.get("recordId") or "") for row in data["rows"]
                     if int(row["index"]) in selected])
    for row in data["rows"]:
        if int(row["index"]) in selected:
            row["productionProgress"] = "待真人剪辑审字幕"
            row["progressNote"] = "选题已冻结，等待真人精修字幕"
    write_json(path, data)
    return selected


def signal(batch_id: str, event: str, event_id: str = "", *, record_ids=None, request_id="") -> dict:
    if event in {"selection_done", "subtitles_done"} and (
            read_manifest(batch_id).get("orchestration") or {}).get("feiyiMonthly"):
        raise WorkflowError("菲一月运需合审字幕与视觉，请按 next 返回的版本确认草稿")
    if record_ids is not None:
        if event != "subtitles_done":
            raise WorkflowError("指定制作集合的信号请使用 subtitles_done；选中与字幕审核仍由人工完成")
        from .render_tasks import prepare
        return prepare(batch_id, record_ids, request_id or event_id, subtitles_approved=True)
    with workflow_lock(batch_id):
        manifest = read_manifest(batch_id)
        orchestration = _orchestration(manifest)
        state_before = orchestration["state"]
        if (job_dir(batch_id) / ".reselect-pending.json").exists():
            return _result("wait_human", batch_id, state_before, "reselect_pending",
                           "重选切换尚待恢复，请先按 next 的恢复动作执行；本次信号未应用。",
                           waitingFor="running_process", ignored=True)
        if state_before == "pending_review":
            return _result("wait_human", batch_id, state_before, "history_review",
                           "历史批次需先确认是否继续制作，未自动启动生产。",
                           waitingFor="controller", ignored=True, event=event)
        if state_before == "archived" or (state_before == "completed" and manifest.get("closure")):
            return _result("complete", batch_id, state_before, "closed",
                           f"批次 {batch_id} 已收尾，未重新启动生产。",
                           ignored=True, event=event)
        if event_id and event_id in orchestration["processedEventIds"]:
            return _resume_after_signal(
                batch_id, orchestration, "duplicate_event",
                f"批次 {batch_id} 已处理过这条群消息，未重复执行。",
                duplicate=True, event=event)
        if event == "selection_done":
            from .isolated_topics import human_review_required
            human_review = human_review_required(manifest)
            if (event in orchestration["acceptedSignals"]
                    or orchestration.get("selectedIndexes")):
                orchestration["acceptedSignals"].setdefault(event, {
                    "eventId": event_id or None, "at": _now(), "recovered": True,
                })
                _record_event(orchestration, event, event_id,
                              "semantic_duplicate", state_before)
                _save(batch_id, orchestration)
                return _resume_after_signal(
                    batch_id, orchestration, "duplicate_signal",
                    f"批次 {batch_id} 的老师选题早已冻结，本次重复信号未再次操作飞书。",
                    duplicate=True, semanticDuplicate=True, event=event)
            from .formal_v2 import enabled as formal_v2_enabled, require_uploaded
            if formal_v2_enabled(manifest):
                try:
                    require_uploaded(manifest)
                except (OSError, KeyError, ValueError, RuntimeError) as error:
                    return _ignore_signal(batch_id, orchestration, event, event_id,
                                          str(error), state_before)
            allowed_states = {"waiting_topic_review", "selecting_highlights"}
            # Accept a selection signal from a legacy draft state without requiring a draft.
            allowed_states.add("rendering_review_drafts")
            if human_review:
                allowed_states.add("rechecking_subtitles")
            if orchestration["state"] not in allowed_states:
                return _ignore_signal(
                    batch_id, orchestration, event, event_id,
                    "当前不在等待老师选题节点", state_before)
            from .subtitle_recheck import (enabled as recheck_enabled, artifact_is_current as recheck_current,
                                          publication_is_current as recheck_published)
            # V2's uploaded receipt follows the original upstream review. Human
            # edits now belong to formal readback, not another AI/draft cycle.
            if not formal_v2_enabled(manifest) and recheck_enabled(manifest) and (not recheck_current(batch_id)
                    or (feishu_configured() and not recheck_published(batch_id))):
                if human_review:
                    orchestration["pendingSelectionSignal"] = {"eventId": event_id or None, "at": _now()}
                    _save(batch_id, orchestration)
                    return _result("wait_human", batch_id, orchestration["state"], "selection_pending_recheck",
                        "已记录人工选题完成；字幕二次识别完成后自动继续，无需再次提醒。",
                        deferred=True, event=event, waitingFor="subtitle_recheck")
                return _ignore_signal(batch_id, orchestration, event, event_id,
                    "字幕二次识别尚未完成，请先执行字幕二次识别", state_before)
            if feishu_configured():
                from .feishu_sync import freeze_selection
                if "include_records" in inspect.signature(freeze_selection).parameters:
                    frozen = freeze_selection(batch_id, include_records=True)
                    selected = frozen["indexes"]
                    orchestration["selectedRecordIds"] = frozen["recordIds"]
                else:
                    selected = freeze_selection(batch_id)
            else:
                selected = _local_freeze(batch_id)
            orchestration["selectedIndexes"] = selected
            orchestration.pop("pendingSelectionSignal", None)
            orchestration["state"] = "waiting_subtitle_edit"
            orchestration["acceptedSignals"][event] = {
                "eventId": event_id or None, "at": _now(),
            }
            reply = (f"批次 {batch_id} 已锁定 {len(selected)} 条选题；其余条目保持原状态，可稍后制作。"
                     "请真人剪辑精修字幕，完成后发送“字幕精修好了”。")
        elif event == "subtitles_done":
            subtitle_already_accepted = (
                event in orchestration["acceptedSignals"]
                or orchestration["state"] in {
                    "validating_subtitles", "laying_out_titles", "detecting_pauses",
                    "planning_teacher_stickers", "rendering",
                    "cover_pipeline_paused", "planning_covers",
                    "selecting_covers", "generating_covers", "writing_back", "completed",
                }
            )
            if subtitle_already_accepted:
                orchestration["acceptedSignals"].setdefault(event, {
                    "eventId": event_id or None, "at": _now(), "recovered": True,
                })
                _record_event(orchestration, event, event_id,
                              "semantic_duplicate", state_before)
                _save(batch_id, orchestration)
                return _resume_after_signal(
                    batch_id, orchestration, "duplicate_signal",
                    f"批次 {batch_id} 的字幕终稿信号早已接收，本次重复信号未重新执行。",
                    duplicate=True, semanticDuplicate=True, event=event)
            if orchestration["state"] != "waiting_subtitle_edit":
                return _ignore_signal(
                    batch_id, orchestration, event, event_id,
                    "当前不在等待字幕精修节点", state_before)
            orchestration["state"] = "validating_subtitles"
            orchestration["acceptedSignals"][event] = {
                "eventId": event_id or None, "at": _now(),
            }
            reply = f"批次 {batch_id} 收到字幕终稿，开始严格回读校验。"
        elif event == "stop":
            if orchestration["state"] != "paused":
                orchestration["pausedFrom"] = orchestration["state"]
                orchestration["state"] = "paused"
            reply = f"批次 {batch_id} 已停止，所有产物和断点均已保留。"
        elif event == "continue":
            if orchestration["state"] != "paused":
                return _ignore_signal(
                    batch_id, orchestration, event, event_id,
                    "当前没有停止，无需继续", state_before)
            orchestration["state"] = orchestration.get("pausedFrom") or "ingested"
            orchestration["pausedFrom"] = None
            reply = f"批次 {batch_id} 已从断点继续。"
        else:
            raise WorkflowError(f"未知事件：{event}")
        _record_event(orchestration, event, event_id, "accepted", state_before)
        _save(batch_id, orchestration)
        if event in {"selection_done", "stop"}:
            return _result("wait_human", batch_id, orchestration["state"], event, reply)
        return _result(
            "command", batch_id, orchestration["state"], event, reply,
            command={"argv": [sys.executable, "-m", "pipeline.workflow", "next",
                              "--job", batch_id, "--json"]})


def status(batch_id: str) -> dict:
    manifest = read_manifest(batch_id)
    from .ip_profiles import profile_from_manifest
    ip_profile = profile_from_manifest(manifest)
    from .topic_rounds import current_round
    orchestration = _orchestration(manifest)
    rows_path = job_dir(batch_id) / "feishu-rows.json"
    rows = (read_json(rows_path).get("rows", []) if rows_path.exists() else [])
    selected = orchestration.get("selectedIndexes") or [
        int(row["index"]) for row in rows if is_selected_status(row.get("status"))]
    monthly = {}
    if orchestration.get("feiyiMonthly"):
        from .monthly import load
        state = load(batch_id) if (job_dir(batch_id) / "monthly" / "state.json").exists() else {}
        monthly = {"feiyiMonthly": {"revision": state.get("revision"),
                   "phase": "exported" if manifest.get("artifacts", {}).get("monthlyRevision")
                   else state.get("phase", "ingesting")}}
    return {
        "schemaVersion": SCHEMA_VERSION, "ok": True, "batchId": batch_id,
        "ipId": ip_profile["id"], "ipTeacher": ip_profile["name"],
        "state": orchestration["state"], "stateLabel": STATE_LABELS.get(orchestration["state"]),
        "stage": manifest.get("stage"), "status": manifest.get("status"),
        "topicRound": current_round(manifest),
        "workflowVersion": orchestration.get("workflowVersion", "v1"),
        **monthly,
        "reselectPending": (job_dir(batch_id) / ".reselect-pending.json").exists(),
        "closure": manifest.get("closure"),
        "statusReview": orchestration.get("statusReview"),
        "totalTopics": len(rows), "selected": len(selected),
        "waitingFor": ("retry_queue" if orchestration.get("deferredStep") else {
            "waiting_topic_review": "teacher", "waiting_subtitle_edit": "human_editor",
            "monthly_review": "teacher",
            "cover_pipeline_paused": "controller",
            "layout_review_required": "controller",
            "selecting_covers": "controller", "paused": "controller",
            "needs_codex": "codex",
            "pending_review": "controller",
        }.get(orchestration["state"])),
        "incidentId": orchestration.get("incidentId"),
        "deferredStep": orchestration.get("deferredStep"),
        "replyText": (f"批次 {batch_id}：{STATE_LABELS.get(orchestration['state'], orchestration['state'])}；"
                      f"选题 {len(rows)} 条，已冻结 {len(selected)} 条。"),
    }


def create_incident(batch_id: str, step: str, message: str, command: str = "",
                    exit_code: int | None = None, retry_safe: bool = False) -> dict:
    manifest = read_manifest(batch_id)
    orchestration = _orchestration(manifest)
    incident_id = f"inc-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    directory = job_dir(batch_id) / "incidents" / incident_id
    logs = directory / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    recent_logs = []
    source_logs = job_dir(batch_id) / "logs"
    if source_logs.exists():
        for path in sorted(source_logs.glob("*.log"), key=lambda p: p.stat().st_mtime)[-5:]:
            text = path.read_text(encoding="utf-8", errors="replace")[-12000:]
            target = logs / path.name
            target.write_text(text, encoding="utf-8")
            recent_logs.append(str(target.relative_to(directory)))
    artifact_fingerprints = {}
    for name, value in (manifest.get("artifacts") or {}).items():
        if not isinstance(value, str):
            continue
        candidate = Path(value)
        path = candidate if candidate.is_absolute() else job_dir(batch_id) / candidate
        if path.is_file():
            digest = hashlib.sha256()
            with path.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
            artifact_fingerprints[name] = {
                "path": value, "sizeBytes": path.stat().st_size,
                "sha256": digest.hexdigest(),
            }
    incident = {
        "schemaVersion": 1, "incidentId": incident_id, "batchId": batch_id,
        "runId": orchestration["runId"], "failedStep": step,
        "message": message, "command": command, "exitCode": exit_code,
        "createdAt": _now(), "inputFingerprint": orchestration.get("sourceFingerprint"),
        "artifacts": manifest.get("artifacts") or {},
        "artifactFingerprints": artifact_fingerprints, "logFiles": recent_logs,
        "safeRetriesTried": [], "retrySafe": bool(retry_safe),
        "resumeState": orchestration.get("state"),
        "reproduce": command or f"{sys.executable} -m pipeline.workflow next --job {batch_id} --json",
    }
    write_json(directory / "incident.json", incident)
    handoff = (
        f"# Codex 诊断交接：{incident_id}\n\n"
        f"- 批次：`{batch_id}`\n- run-id：`{orchestration['runId']}`\n"
        f"- 失败步骤：`{step}`\n- 退出码：`{exit_code}`\n"
        f"- 可从当前步骤恢复：`{'是' if retry_safe else '否，需先诊断'}`\n\n"
        f"## 错误\n\n{message}\n\n## 复现命令\n\n```text\n{incident['reproduce']}\n```\n"
    )
    (directory / "handoff.md").write_text(handoff, encoding="utf-8")
    orchestration["state"] = "needs_codex"
    orchestration["incidentId"] = incident_id
    _save(batch_id, orchestration, status="failed", error=message,
          artifacts={"latestIncident": str(directory.relative_to(job_dir(batch_id)))})
    if feishu_configured():
        try:
            from .feishu_sync import cmd_mirror, update_production_progress
            selected = orchestration.get("selectedIndexes") or None
            if is_task(manifest):
                from .render_tasks import sync_progress
                sync_progress(batch_id, "需人工处理", f"诊断编号 {incident_id}：{step}")
            else:
                from .render_tasks import protected_record_ids
                exclusions = protected_record_ids(batch_id)
                update_production_progress(
                    _feishu_record_batch_id(batch_id, orchestration),
                    "需人工处理", f"诊断编号 {incident_id}：{step}", selected,
                    **({"exclude_record_ids": exclusions} if exclusions else {}))
                cmd_mirror(batch_id, "")
            incident["cloudStatusSynced"] = True
        except Exception as sync_error:
            incident["cloudStatusSynced"] = False
            incident["cloudStatusSyncError"] = str(sync_error)[:300]
        write_json(directory / "incident.json", incident)
    return _incident_result(batch_id, incident_id, step)


def _incident_result(batch_id: str, incident_id: str | None, step: str = "unknown") -> dict:
    return _result(
        "incident", batch_id, "needs_codex", step,
        f"批次 {batch_id} 在 {step} 出现异常，已保存诊断 {incident_id}。"
        "可先自行排查和局部修复，验证后审计恢复；无法解决再交总控/Codex。",
        incidentId=incident_id,
        incidentPath=str(job_dir(batch_id) / "incidents" / str(incident_id)))


def defer_step(batch_id: str, step: str, kind: str, reason: str) -> dict:
    with workflow_lock(batch_id):
        orchestration = _orchestration(read_manifest(batch_id))
        last = orchestration.get("lastAction") or {}
        if (orchestration["state"] in {"needs_codex", "paused", "archived", "completed"}
                or last.get("step") != step or last.get("action") not in {"command", "agent_task"}
                or kind not in {"transient", "dependency"} or not reason.strip()):
            raise WorkflowError("只能挂起当前可恢复的执行步骤，请提供具体失败原因")
        deferred = {"step": step, "kind": kind, "reason": reason.strip(), "at": _now()}
        orchestration["deferredStep"] = deferred
        _save(batch_id, orchestration)
        return _result("wait_human", batch_id, orchestration["state"], "deferred_step",
                       deferred["reason"], waitingFor="retry_queue", deferredStep=deferred)


def retry(batch_id: str) -> dict:
    with workflow_lock(batch_id):
        manifest = read_manifest(batch_id)
        orchestration = _orchestration(manifest)
        if orchestration["state"] == "pending_review":
            return _result("wait_human", batch_id, "pending_review", "history_review",
                           "历史批次需要业务确认，无需重试。", waitingFor="controller")
        if orchestration["state"] == "archived" or (orchestration["state"] == "completed" and manifest.get("closure")):
            return _result("complete", batch_id, orchestration["state"], "closed",
                           f"批次 {batch_id} 已收尾，无需重试。")
        incident_id = orchestration.get("incidentId")
        if orchestration.get("deferredStep") and not incident_id and orchestration["state"] != "paused":
            orchestration.pop("deferredStep")
            _save(batch_id, orchestration)
            return _result("command", batch_id, orchestration["state"], "retry",
                           "已解除挂起，正在从现有断点继续。",
                           command={"argv": [sys.executable, "-m", "pipeline.workflow",
                                             "next", "--job", batch_id, "--json"]})
        if orchestration["state"] != "needs_codex" or not incident_id:
            raise WorkflowError("当前没有可重试的异常")
        incident = read_json(job_dir(batch_id) / "incidents" / incident_id / "incident.json")
        if not incident.get("retrySafe"):
            raise WorkflowError("该异常未标记为安全重试；先诊断修复，再通过 resolve-incident 审计恢复，必要时交总控/Codex")
        orchestration["state"] = incident.get("resumeState") or "ingested"
        orchestration["incidentId"] = None
        _save(batch_id, orchestration, status="ok", error=None)
        return _result("command", batch_id, orchestration["state"], "retry",
                       f"批次 {batch_id} 已恢复到安全断点，请继续调用 next。")


def reselect(batch_id: str, request_id: str, reason: str, *, dry_run: bool = False) -> dict:
    """Normal executor operation, not an incident or Codex-only override."""
    from .topic_rounds import prepare_reselection
    with workflow_lock(batch_id):
        try:
            report = prepare_reselection(batch_id, request_id, reason, dry_run=dry_run)
        except Exception as error:
            manifest = read_manifest(batch_id)
            return _result("wait_human", batch_id, _orchestration(manifest)["state"],
                           "reselect_conflict", str(error), ok=False, waitingFor="controller")
        manifest = read_manifest(batch_id)
        argv = [sys.executable, "-m", "pipeline.workflow"]
        if dry_run:
            argv += ["reselect", "--job", batch_id, "--request-id", request_id, "--reason", reason, "--json"]
        else:
            argv += ["next", "--job", batch_id, "--json"]
        return _result(
            "command", batch_id, _orchestration(manifest)["state"],
            "reselect_preview" if dry_run else "reselect_prepared",
            f"批次 {batch_id} 第{report['round']['number']}轮选题{'预览完成' if dry_run else '已准备'}；原轮次和人工记录保留，请重新完整审阅素材。",
            **report, command={"argv": argv},
            postSuccessCommand={"argv": [sys.executable, "-m", "pipeline.workflow", "reconcile", "--job", batch_id, "--json"]})


def rounds(batch_id: str) -> dict:
    from .topic_rounds import current_round
    manifest = read_manifest(batch_id)
    return _result("wait_human", batch_id, _orchestration(manifest)["state"], "rounds",
                   "轮次及历史产物只读列表。", currentRound=current_round(manifest),
                   history=(manifest.get("orchestration") or {}).get("topicRoundHistory") or [],
                   jobDirectory=str(job_dir(batch_id)))


def prepare_record_retest(batch_id: str, record_id: str, request_id: str = "", *,
                          subtitles_approved: bool = False, dry_run: bool = False) -> dict:
    """Compatibility name; rerenders use a new isolated, approved request."""
    from .render_tasks import prepare
    return prepare(batch_id, [record_id], request_id,
                   subtitles_approved=subtitles_approved, dry_run=dry_run, rerender=True)


def prepare_fresh_record_retest(batch_id: str, source_batch_id: str,
                                record_id: str,
                                start_utterance_index: int | None = None,
                                end_utterance_index: int | None = None) -> dict:
    """Bind one existing Feishu record to a freshly transcribed compatible batch.

    This never pushes topics or changes Feishu. It also refuses the handoff
    unless the source media and complete utterance timing topology are equal.
    """
    record_id = str(record_id or "").strip()
    source_batch_id = str(source_batch_id or "").strip()
    if not record_id or not source_batch_id or source_batch_id == batch_id:
        raise WorkflowError("新转录单条重测需要不同的来源批次和有效 record-id")
    with workflow_lock(batch_id), workflow_lock(source_batch_id):
        manifest = read_manifest(batch_id)
        if manifest.get("stage") not in {"corrected", "sanitized"}:
            raise WorkflowError(
                f"新批次当前 stage={manifest.get('stage')}，必须先完成两遍纠错")
        directory = job_dir(batch_id)
        if not (directory / "correction-audit-report.json").exists():
            raise WorkflowError("新批次缺少独立字词复核报告")

        source_manifest = read_manifest(source_batch_id)
        if any(_orchestration(m).get("feiyiMonthly") for m in (manifest, source_manifest)):
            raise WorkflowError("菲一月运请在原批次修订草稿，不能映射到切片重测")
        current_sha = ((_orchestration(manifest).get("sourceFingerprint") or {})
                       .get("sha256"))
        source_sha = ((_orchestration(source_manifest).get("sourceFingerprint") or {})
                      .get("sha256"))
        if not current_sha:
            raise WorkflowError("新批次缺少素材 SHA256，拒绝复用飞书记录")
        source_match_mode = "sha256"
        if source_sha:
            if current_sha != source_sha:
                raise WorkflowError("新旧批次素材指纹不一致，拒绝复用飞书记录")
        else:
            current_path = Path(str(manifest.get("sourcePath") or ""))
            legacy_path = Path(str(source_manifest.get("sourcePath") or ""))
            try:
                same_resolved_path = (
                    current_path.is_file() and legacy_path.is_file()
                    and current_path.resolve() == legacy_path.resolve()
                )
            except OSError:
                same_resolved_path = False
            if not same_resolved_path:
                raise WorkflowError(
                    "来源旧批次缺少素材 SHA256，且不能证明两批指向同一源文件")
            source_match_mode = "legacy-same-resolved-source-path"

        current_source = read_json(directory / "semantic-source.json")
        old_source = read_json(job_dir(source_batch_id) / "semantic-source.json")
        current_utterances = ((current_source.get("result") or {}).get("utterances") or [])
        old_utterances = ((old_source.get("result") or {}).get("utterances") or [])
        current_timing = [
            (int(item.get("start_time", -1)), int(item.get("end_time", -1)))
            for item in current_utterances
        ]
        old_timing = [
            (int(item.get("start_time", -1)), int(item.get("end_time", -1)))
            for item in old_utterances
        ]
        timing_mismatch = current_timing != old_timing
        source_range = (current_source.get("result") or {}).get("sourceRange") or {}
        if timing_mismatch and not source_range.get("targeted"):
            raise WorkflowError("新旧转录的逐句时间轴不一致，拒绝无歧义映射")
        if feishu_configured():
            from .feishu_sync import fetch_remote_rows
            rows = fetch_remote_rows(source_batch_id)
        else:
            rows = ((read_json(job_dir(source_batch_id) / "feishu-rows.json") or {})
                    .get("rows", []))
        matches = [row for row in rows if str(row.get("recordId") or "") == record_id]
        if len(matches) != 1:
            raise WorkflowError(
                f"record-id {record_id} 在来源批次中匹配到 {len(matches)} 条，拒绝重测")
        row = dict(matches[0])
        if not is_selected_status(row.get("status")):
            raise WorkflowError(
                f"record-id {record_id} 当前状态是 {row.get('status') or '空'}，必须先设为选中或老师通过")
        index = int(row["index"])
        from .render_tasks import assert_available
        assert_available(source_batch_id, [record_id], [index], ignore_job=batch_id)
        old_plan = read_json(job_dir(source_batch_id) / "semantic-plan.json") or []
        plan_matches = [item for item in old_plan if int(item.get("index", -1)) == index]
        if len(plan_matches) != 1:
            raise WorkflowError(f"来源批次 D{index} 计划不唯一，拒绝重测")
        plan_item = dict(plan_matches[0])
        explicit_range = (start_utterance_index is not None
                          or end_utterance_index is not None)
        if ((start_utterance_index is None)
                != (end_utterance_index is None)):
            raise WorkflowError("显式新时间轴边界必须同时提供起止 U 索引")
        if explicit_range and not source_range.get("targeted"):
            raise WorkflowError("只有定向重转录批次允许显式指定新时间轴边界")
        mapping_mode = "identical-utterance-topology"
        if not current_timing:
            raise WorkflowError("新转录没有有效逐句时间轴")
        if explicit_range:
            explicit_start = int(start_utterance_index)
            explicit_end = int(end_utterance_index)
            if not (0 <= explicit_start <= explicit_end < len(current_utterances)):
                raise WorkflowError("显式新时间轴 U 区间越界")
            plan_item["startUtteranceIndex"] = explicit_start
            plan_item["endUtteranceIndex"] = explicit_end
            mapping_mode = "targeted-explicit-utterance-range"
        elif timing_mismatch:
            old_start_index = int(plan_item["startUtteranceIndex"])
            old_end_index = int(plan_item["endUtteranceIndex"])
            if not (0 <= old_start_index <= old_end_index < len(old_utterances)):
                raise WorkflowError(f"来源批次 D{index} 的 U 区间越界")
            old_start_ms = int(old_utterances[old_start_index]["start_time"])
            old_end_ms = int(old_utterances[old_end_index]["end_time"])
            range_start_ms = int(source_range.get("startMs", -1))
            raw_range_end = source_range.get("endMs")
            range_end_ms = (int(raw_range_end) if raw_range_end is not None
                            else max(item[1] for item in current_timing))
            if range_start_ms > old_start_ms or range_end_ms < old_end_ms:
                raise WorkflowError(
                    f"新转录区间未完整覆盖来源批次 D{index}：需要 "
                    f"{old_start_ms}-{old_end_ms}ms")
            overlapping = [
                position for position, utterance in enumerate(current_utterances)
                if (int(utterance["end_time"]) > old_start_ms
                    and int(utterance["start_time"]) < old_end_ms)
            ]
            if not overlapping:
                raise WorkflowError(f"新转录在来源批次 D{index} 区间内没有可用句子")
            plan_item["startUtteranceIndex"] = overlapping[0]
            plan_item["endUtteranceIndex"] = overlapping[-1]
            mapping_mode = "targeted-absolute-source-time"
        elif not (0 <= int(plan_item["startUtteranceIndex"])
                  <= int(plan_item["endUtteranceIndex"]) < len(current_utterances)):
            raise WorkflowError(f"来源批次 D{index} 的 U 区间越界")

        retest_id = f"fresh-retest-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        write_json(directory / "semantic-plan.json", [plan_item])
        write_json(directory / "feishu-rows.json", {
            "batchId": batch_id,
            "sourceBatchId": source_batch_id,
            "rows": [row],
        })
        orchestration = _orchestration(manifest)
        orchestration.update({
            "runId": uuid.uuid4().hex,
            "state": "waiting_subtitle_edit",
            "pausedFrom": None,
            "selectedIndexes": [index],
            "incidentId": None,
            "retest": {
                "id": retest_id,
                "active": True,
                "sourceBatchId": source_batch_id,
                "recordIds": [record_id],
                "indexes": [index],
                "preparedAt": _now(),
            },
        })
        orchestration["acceptedSignals"] = {
            **orchestration.get("acceptedSignals", {}),
            "selection_done": {"eventId": None, "at": _now(), "retest": True},
        }
        audit = {
            "schemaVersion": 1,
            "batchId": batch_id,
            "sourceBatchId": source_batch_id,
            "retestId": retest_id,
            "recordId": record_id,
            "index": index,
            "preparedAt": orchestration["retest"]["preparedAt"],
            "renderedBy": "Codex local retest",
            "timelineMapping": mapping_mode,
            "sourceMatch": source_match_mode,
            "newUtteranceRange": {
                "start": int(plan_item["startUtteranceIndex"]),
                "end": int(plan_item["endUtteranceIndex"]),
            },
        }
        write_json(directory / "active-retest.json", audit)
        artifacts = dict(manifest.get("artifacts") or {})
        artifacts.update({
            "plan": "semantic-plan.json",
            "feishuRows": "feishu-rows.json",
            "activeRetest": "active-retest.json",
            "activeRetestId": retest_id,
            "selected": 1,
        })
        manifest.update({
            "stage": "awaiting_selection",
            "status": "ok",
            "error": None,
            "artifacts": artifacts,
            "orchestration": orchestration,
        })
        write_json(directory / "manifest.json", manifest)
        return _result(
            "wait_human", batch_id, "waiting_subtitle_edit", "fresh_retest_prepared",
            f"新批次 {batch_id} 已锁定来源批次 D{index}（{record_id}）；"
            "请基于新转录再次精修这条字幕，完成前不会回读或渲染。",
            recordId=record_id, index=index, sourceBatchId=source_batch_id,
            retestId=retest_id, waitingFor="human_editor",
        )


def _trusted_incident_resume_state(batch_id: str, incident: dict) -> tuple[str, str]:
    """Follow batch-local incident ancestry to the last non-incident state."""
    current = incident
    visited = set()
    while True:
        current_id = str(current.get("incidentId") or "")
        if not current_id or current_id in visited:
            raise WorkflowError("诊断包没有可信的恢复断点")
        visited.add(current_id)
        resume_state = str(current.get("resumeState") or "")
        if resume_state and resume_state != "needs_codex":
            return resume_state, current_id
        previous_ref = str(
            (current.get("artifacts") or {}).get("latestIncident") or "")
        previous_id = Path(previous_ref).name
        if not previous_id.startswith("inc-"):
            raise WorkflowError("诊断包没有可信的恢复断点")
        previous_path = (
            job_dir(batch_id) / "incidents" / previous_id / "incident.json")
        if not previous_path.is_file():
            raise WorkflowError("诊断包没有可信的恢复断点")
        previous = read_json(previous_path)
        if (previous.get("batchId") != batch_id
                or previous.get("incidentId") != previous_id):
            raise WorkflowError("诊断链身份校验失败，拒绝恢复")
        current = previous


def resolve_incident(batch_id: str, incident_id: str, resolution: str, *,
                     resolved_by: str = "Codex") -> dict:
    """Audited recovery by the controller or authorized Hermes operator."""
    if resolved_by not in {"Codex", "Hermes"} or not resolution.strip():
        raise WorkflowError("请提供实际修复者（Codex/Hermes）和非空修复验证结论")
    with workflow_lock(batch_id):
        manifest = read_manifest(batch_id)
        orchestration = _orchestration(manifest)
        current_id = orchestration.get("incidentId")
        if current_id != incident_id:
            raise WorkflowError(
                f"当前活动诊断是 {current_id or '无'}，与 {incident_id} 不匹配")
        incident_path = job_dir(batch_id) / "incidents" / incident_id / "incident.json"
        incident = read_json(incident_path)
        if incident.get("batchId") != batch_id or incident.get("incidentId") != incident_id:
            raise WorkflowError("诊断包身份校验失败，拒绝恢复")
        resume_state, resume_source = _trusted_incident_resume_state(
            batch_id, incident)
        # A video-only retest can be left at awaiting_selection with an active
        # retest after a duplicate signal incident.  A historical "completed"
        # resume state belongs to the pre-retest run and is not a valid state
        # for that archived/reopened stage; restart from the already accepted
        # subtitle readback checkpoint instead of demanding the same signal.
        active_retest = (orchestration.get("retest") or {}).get("active")
        if (active_retest and manifest.get("stage") == "awaiting_selection"
                and resume_state == "completed"):
            resume_state = "validating_subtitles"
        stale_completed = (
            orchestration["state"] == "completed"
            and manifest.get("stage") == "rendered"
            and resume_state == "rendering"
        )
        if orchestration["state"] != "needs_codex" and not stale_completed:
            raise WorkflowError("当前状态不是可恢复的诊断断点")
        orchestration["state"] = resume_state
        orchestration["incidentId"] = None
        if orchestration.get("selectedIndexes"):
            orchestration["acceptedSignals"].setdefault("selection_done", {
                "eventId": None, "at": _now(), "recovered": True,
            })
        if resume_state in {
                "validating_subtitles", "laying_out_titles", "detecting_pauses",
                "planning_teacher_stickers", "rendering",
                "planning_covers", "selecting_covers", "generating_covers",
                "writing_back", "completed"}:
            orchestration["acceptedSignals"].setdefault("subtitles_done", {
                "eventId": None, "at": _now(), "recovered": True,
            })
        incident["resolvedAt"] = _now()
        incident["resolvedBy"] = resolved_by
        incident["resolution"] = resolution
        incident["resolvedState"] = resume_state
        incident["resumeStateSourceIncident"] = resume_source
        write_json(incident_path, incident)
        handoff = incident_path.with_name("handoff.md")
        with handoff.open("a", encoding="utf-8") as handle:
            handle.write(
                f"\n\n## 处理结果\n\n- 时间：`{incident['resolvedAt']}`\n"
                f"- 修复者：`{resolved_by}`\n- 恢复状态：`{resume_state}`\n- 结论：{resolution}\n")
        _save(batch_id, orchestration, status="ok", error=None)
        return _result(
            "command", batch_id, resume_state, "incident_resolved",
            f"诊断 {incident_id} 已解决，批次恢复到{STATE_LABELS.get(resume_state, resume_state)}。",
            command={"argv": [sys.executable, "-m", "pipeline.workflow", "next",
                              "--job", batch_id, "--json"]},
            postSuccessCommand={"argv": [sys.executable, "-m", "pipeline.workflow",
                                         "reconcile", "--job", batch_id, "--json"]},
        )


def writeback(batch_id: str) -> dict:
    with workflow_lock(batch_id):
        return _writeback(batch_id)


def _writeback(batch_id: str) -> dict:
    if not config.AUTO_COVER_PIPELINE_ENABLED:
        raise WorkflowError("自动封面流水线当前暂停，拒绝执行飞书封面回写")
    if not feishu_configured():
        raise WorkflowError("结果回写需要配置飞书选题表凭据")
    manifest = read_manifest(batch_id)
    orchestration = _orchestration(manifest)
    if orchestration["state"] in {"paused", "archived", "needs_codex"}:
        raise WorkflowError("制作任务已停止，禁止写入封面")
    if manifest.get("stage") not in {"cover_generated", "completed"}:
        raise WorkflowError("封面通过终稿校验后才可回写飞书")
    retest = orchestration.get("retest") or {}
    source_batch = _feishu_record_batch_id(batch_id, orchestration)
    if manifest.get("stage") == "completed":
        note = orchestration.get("completionNote") or retest.get("completionNote") or "成片路径已回写"
        return _result("complete", batch_id, "completed", "result_writeback",
                       f"批次 {batch_id} 已完成：{note}。", feishuUrl=_feishu_url(source_batch))
    cover_record_ids = orchestration.get("coverRecordIds", retest.get("coverRecordIds"))
    directory = job_dir(batch_id)
    layout_wait = _cover_layout_wait(batch_id, directory, orchestration)
    if layout_wait is not None:
        return layout_wait
    report = read_json(directory / "cover-production-complete.json")
    if (report.get("batchId") != batch_id
            or report.get("provider") != "xingzuo-cover"
            or int(report.get("contractVersion", 0)) != 1
            or not report.get("items")):
        raise WorkflowError("封面完成报告与当前批次或 xingzuo-cover v1 契约不匹配")
    from .feishu_sync import fetch_remote_rows, update_record_cover, upload_image_to_feishu
    if cover_record_ids is not None:
        report_ids = [item.get("recordId") for item in report["items"]]
        if len(report_ids) != len(cover_record_ids) or set(report_ids) != set(cover_record_ids):
            raise WorkflowError("封面完成报告与锁定的制作记录不匹配")
    if is_task(manifest):
        from .render_tasks import verify
        verify(batch_id)

    def fetch_rows():
        current = (_retest_rows(manifest, retest) if is_task(manifest) or retest.get("recordIds")
                   else fetch_remote_rows(source_batch))
        return {row["recordId"]: row for row in current}

    def target(rows, item):
        index = int(item["index"])
        row = rows.get(item.get("recordId"))
        if not row or not is_selected_status(row.get("status")) or str(row.get("index")) != str(index):
            raise WorkflowError(f"D{index} recordId 与飞书当前选中项不一致，拒绝回写")
        return row

    rows = fetch_rows()
    items = report["items"]
    for item in items:
        target(rows, item)
    audit_path = directory / "result-writeback-audit.json"
    audit = read_json(audit_path) if audit_path.exists() else {
        "batchId": batch_id, "covers": {}, "completed": False,
    }
    uploaded_tokens = {int(index): token for index, token in
                       (audit.get("covers") or {}).items()}
    for item in items:
        index = int(item["index"])
        if rows[item["recordId"]].get("cover"):
            continue
        if index not in uploaded_tokens:
            relative_upload = item.get("uploadPath") or item.get("path")
            if not relative_upload:
                raise WorkflowError(f"D{index} 完成报告缺少 uploadPath")
            upload_path = (directory / relative_upload).resolve()
            try:
                upload_path.relative_to(directory.resolve())
            except ValueError:
                raise WorkflowError(f"D{index} uploadPath 越出批次目录") from None
            if not upload_path.is_file():
                raise WorkflowError(f"D{index} 待上传 JPG 不存在")
            digest = hashlib.sha256(upload_path.read_bytes()).hexdigest()
            if digest != item.get("uploadSha256"):
                raise WorkflowError(f"D{index} 待上传 JPG 哈希与完成报告不一致")
            uploaded_tokens[index] = upload_image_to_feishu(str(upload_path), batch_id=source_batch)
            audit["covers"] = {str(key): value for key, value in uploaded_tokens.items()}
            write_json(audit_path, audit)
        # Uploading the file does not modify the record. Read the attachment again
        # immediately before attaching it in case someone supplied a cover meanwhile.
        if not target(fetch_rows(), item).get("cover"):
            update_record_cover(item["recordId"], uploaded_tokens[index], batch_id=source_batch)
    after_upload = fetch_rows()
    attached = []
    for item in items:
        index = int(item["index"])
        attachments = target(after_upload, item).get("cover") or []
        if not attachments:
            raise WorkflowError(f"D{index} 封面写后回读不一致")
        token = uploaded_tokens.get(index)
        if token and any(isinstance(attachment, dict) and attachment.get("file_token") == token
                         for attachment in attachments):
            attached.append(item)
    selected = (orchestration.get("selectedIndexes") or retest.get("indexes")
                or sorted(int(item["index"]) for item in items))
    warning_count = sum(item.get("visualQaDecision") == "accepted_after_max_attempts" for item in attached)
    note = (f"成片路径已回写，已补做 {len(attached)} 条封面" if attached
            else "成片路径已回写，已有封面均已保留")
    if warning_count:
        note += f"；{warning_count} 张封面在第3次自动质检后带视觉告警发布"
    audit["completed"] = True
    audit["completedAt"] = _now()
    write_json(audit_path, audit)
    artifacts = {"resultWritebackAt": _now(), "resultWritebackAudit": audit_path.name}
    _finish_render(batch_id, manifest, orchestration, selected, note, **artifacts)
    return _result("complete", batch_id, "completed", "result_writeback",
                   f"批次 {batch_id} 已完成：{note}。",
                   feishuUrl=_feishu_url(source_batch))


def reconcile(batch_id: str) -> dict:
    """Push only machine-owned progress fields; never overwrite human content."""
    manifest = read_manifest(batch_id)
    if (manifest.get("stage") == "rendered"
            and _orchestration(manifest).get("state") == "rendering"
            and not (job_dir(batch_id) / ".render.lock").exists()):
        mark_render_complete(batch_id)
        manifest = read_manifest(batch_id)
    orchestration = _orchestration(manifest)
    if (job_dir(batch_id) / ".reselect-pending.json").exists():
        return _result("wait_human", batch_id, orchestration["state"], "reselect_pending",
                       "先按 next 恢复中断的重选切换；未同步旧轮进度。", waitingFor="running_process")
    retest = orchestration.get("retest") or {}
    completion_note = orchestration.get("completionNote") or retest.get("completionNote")
    if orchestration["state"] == "completed" and completion_note:
        return _result("complete", batch_id, "completed", "reconcile", completion_note)
    status_only = orchestration["state"] in {"archived", "pending_review"} or (
        orchestration["state"] == "completed" and manifest.get("closure"))
    if not status_only and manifest.get("stage", "created") != "created":
        _validate_transcription_duration(manifest, job_dir(batch_id))
    if not feishu_configured():
        return _result("wait_human", batch_id, orchestration["state"], "reconcile",
                       "未配置飞书凭据，本地 manifest 保持唯一机器状态；未执行云端同步。")
    progress = CLOUD_PROGRESS_BY_STATE.get(orchestration["state"])
    if progress:
        from .feishu_sync import update_production_progress
        indexes = orchestration.get("selectedIndexes") or None
        from .isolated_topics import human_review_required
        if human_review_required(manifest) and not indexes and orchestration["state"] == "waiting_topic_review":
            from .topic_review import load_report, eligible_topic_indexes
            indexes = sorted(eligible_topic_indexes(batch_id, load_report(batch_id)))
        if is_task(manifest):
            from .render_tasks import verify, sync_progress
            verify(batch_id)
            sync_progress(batch_id, progress, STATE_LABELS[orchestration["state"]])
        elif indexes or not (human_review_required(manifest) and orchestration["state"] == "waiting_topic_review"):
            from .render_tasks import protected_record_ids
            exclusions = protected_record_ids(batch_id)
            update_production_progress(_feishu_record_batch_id(batch_id, orchestration), progress,
                                       STATE_LABELS[orchestration["state"]], indexes,
                                       **({"exclude_record_ids": exclusions} if exclusions else {}))
    from .feishu_sync import cmd_mirror
    if not is_task(manifest):
        cmd_mirror(batch_id, "")
    return _result("command", batch_id, orchestration["state"], "reconcile",
                   f"批次 {batch_id} 已按 manifest 增量同步飞书状态。")


def _cover_backend_check() -> dict:
    backend = config.COVER_IMAGE_BACKEND
    check = {"name": "cover-api", "required": config.AUTO_COVER_PIPELINE_ENABLED}
    if backend == "fluxport":
        return {**check, "ok": bool(config.FLUXPORT_API_KEY),
                "detail": "configured" if config.FLUXPORT_API_KEY else "missing configuration"}
    if backend == "codex":
        from .codex_image import check_login
        import subprocess
        try:
            check_login()
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            return {**check, "ok": False, "detail": f"Codex CLI: {error}"}
        return {**check, "ok": True, "detail": "Codex CLI / ChatGPT"}
    return {**check, "ok": False, "detail": "COVER_IMAGE_BACKEND 仅支持 codex 或 fluxport"}


def preflight() -> dict:
    """Read-only portability and runtime check; never prints secret values."""
    from . import config
    from .ip_profiles import IpProfileError, all_accounts, group_ip_routes
    from .teacher_sticker import TeacherStickerError, resolve_account_asset
    from .transcribe import _resolve_modelscope_snapshot
    from .xingzuo_cover import XingzuoCoverError, _catalog, resolve_skill_dir

    def executable_ok(value: str | Path) -> bool:
        path = Path(str(value))
        return path.is_file() if path.parent != Path(".") else bool(shutil.which(str(value)))

    dependency_checks = []
    for module_name, distribution_name in (
        ("funasr", "funasr"),
        ("pypinyin", "pypinyin"),
        ("modelscope", "modelscope"),
    ):
        installed = importlib.util.find_spec(module_name) is not None
        try:
            version = importlib.metadata.version(distribution_name) if installed else ""
        except importlib.metadata.PackageNotFoundError:
            installed = False
            version = ""
        dependency_checks.append({
            "name": f"python-package-{distribution_name}",
            "ok": installed,
            "detail": version if installed else "not installed in current interpreter",
        })

    model_checks = []
    for model_id, env_name in (
        ("iic/SenseVoiceSmall", "SENSEVOICE_MODEL_DIR"),
        ("iic/speech_fsmn_vad_zh-cn-16k-common-pytorch", "SENSEVOICE_VAD_MODEL_DIR"),
        ("iic/punc_ct-transformer_cn-en-common-vocab471067-large",
         "SENSEVOICE_PUNC_MODEL_DIR"),
    ):
        try:
            resolved = _resolve_modelscope_snapshot(model_id, env_name)
            model_checks.append({"name": model_id, "ok": True,
                                 "detail": f"local cache: {resolved}"})
        except SystemExit as error:
            model_checks.append({"name": model_id, "ok": False, "detail": str(error)})
    try:
        routes = group_ip_routes()
        group_route_check = {
            "name": "ip-group-routing", "ok": True,
            "detail": f"configured ({len(routes)} groups)",
        }
    except IpProfileError as error:
        group_route_check = {
            "name": "ip-group-routing", "ok": False, "detail": str(error),
        }
    sticker_checks = []
    for account in all_accounts():
        try:
            asset = resolve_account_asset([account])
            sticker_checks.append({
                "name": f"teacher-sticker-{asset['assetId']}", "ok": True,
                "detail": asset["assetPath"],
            })
        except TeacherStickerError as error:
            sticker_checks.append({
                "name": f"teacher-sticker-{account}", "ok": False,
                "detail": str(error),
            })
    catalog_checks = []
    for ip_id, relative_path, profile_cover_enabled in (
        ("chen-anyi", "素材/陈安逸老师素材/写真素材/封面素材库/catalog.json", True),
        ("honglian", "素材/红莲老师素材/catalog.json", True),
        ("feiyi", "素材/菲一老师素材/catalog.json", True),
    ):
        try:
            path, catalog, _ = _catalog(config.ROOT / relative_path)
            catalog_checks.append({
                "name": f"cover-catalog-{ip_id}", "ok": True,
                "required": config.AUTO_COVER_PIPELINE_ENABLED and profile_cover_enabled,
                "detail": f"{path} ({len(catalog['assets'])} assets)",
            })
        except XingzuoCoverError as error:
            catalog_checks.append({
                "name": f"cover-catalog-{ip_id}", "ok": False,
                "required": config.AUTO_COVER_PIPELINE_ENABLED and profile_cover_enabled,
                "detail": str(error),
            })
    try:
        cover_skill = resolve_skill_dir()
        cover_skill_check = {
            "name": "xingzuo-cover-skill", "ok": True, "detail": str(cover_skill),
            "required": config.AUTO_COVER_PIPELINE_ENABLED,
        }
    except XingzuoCoverError as error:
        cover_skill_check = {
            "name": "xingzuo-cover-skill", "ok": False, "detail": str(error),
            "required": config.AUTO_COVER_PIPELINE_ENABLED,
        }
    checks = [
        {"name": "python", "ok": sys.version_info >= (3, 10),
         "detail": sys.version.split()[0]},
        *dependency_checks,
        {"name": "node", "ok": executable_ok(config.NODE_EXE),
         "detail": "resolved" if executable_ok(config.NODE_EXE) else "missing"},
        {"name": "ffmpeg", "ok": config.FFMPEG_BIN.is_file(),
         "detail": str(config.FFMPEG_BIN.relative_to(ROOT))},
        {"name": "ffprobe", "ok": config.FFPROBE_BIN.is_file(),
         "detail": str(config.FFPROBE_BIN.relative_to(ROOT))},
        group_route_check,
        *sticker_checks,
        *catalog_checks,
        cover_skill_check,
        *model_checks,
        {"name": "feishu-credentials", "ok": bool(
            config.FEISHU_APP_ID and config.FEISHU_APP_SECRET and config.FEISHU_BASE_TOKEN),
         "detail": "configured" if (
             config.FEISHU_APP_ID and config.FEISHU_APP_SECRET
             and config.FEISHU_BASE_TOKEN) else "missing configuration"},
        {"name": "feishu-selection-table-chen-anyi",
         "ok": bool(config.FEISHU_CHEN_ANYI_TABLE_ID or config.FEISHU_TABLE_ID),
         "detail": "configured" if (
             config.FEISHU_CHEN_ANYI_TABLE_ID or config.FEISHU_TABLE_ID
         ) else "missing configuration"},
        {"name": "feishu-selection-table-honglian",
         "ok": bool(config.FEISHU_HONGLIAN_TABLE_ID),
         "detail": "configured" if config.FEISHU_HONGLIAN_TABLE_ID
         else "missing configuration"},
        {"name": "feishu-selection-table-feiyi",
         "ok": bool(config.FEISHU_FEIYI_TABLE_ID),
         "detail": "configured" if config.FEISHU_FEIYI_TABLE_ID
         else "missing configuration"},
        {"name": "feishu-batch-table", "ok": bool(config.FEISHU_BATCH_TABLE_ID),
         "detail": "configured" if config.FEISHU_BATCH_TABLE_ID else "run feishu_sync init"},
        {"name": "correction-lexicon", "ok": bool(
            config.CORRECTION_LEXICON_BASE_TOKEN and config.CORRECTION_LEXICON_TABLE_ID),
         "detail": "configured" if (
             config.CORRECTION_LEXICON_BASE_TOKEN and config.CORRECTION_LEXICON_TABLE_ID
         ) else "missing configuration"},
        {"name": "correction-lexicon-transport",
         "ok": bool(shutil.which(config.LARK_CLI)
                    or (config.FEISHU_APP_ID and config.FEISHU_APP_SECRET)),
         "detail": ("lark-cli" if shutil.which(config.LARK_CLI)
                    else "project Feishu OpenAPI fallback" if (
                        config.FEISHU_APP_ID and config.FEISHU_APP_SECRET)
                    else "no available transport")},
        _cover_backend_check(),
        {"name": "cover-rotation-state", "ok": bool(config.XINGZUO_COVER_STATE_DIR),
         "required": config.AUTO_COVER_PIPELINE_ENABLED,
         "detail": (str(config.XINGZUO_COVER_STATE_DIR)
                    if config.XINGZUO_COVER_STATE_DIR else "missing configuration")},
    ]
    required_failed = [item["name"] for item in checks
                       if not item.get("ok") and item.get("required", True)]
    return {
        "schemaVersion": SCHEMA_VERSION, "ok": not required_failed,
        "action": "complete" if not required_failed else "incident",
        "batchId": "", "state": "ready" if not required_failed else "needs_setup",
        "step": "preflight", "checks": checks, "failed": required_failed,
        "replyText": ("环境预检通过。" if not required_failed else
                      f"环境预检未通过：{'、'.join(required_failed)}。"),
    }


def _emit(result: dict, as_json: bool) -> int:
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(result.get("replyText") or json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok", True) else 3


def main() -> int:
    ensure_utf8_stdout()
    parser = argparse.ArgumentParser(description="liveclip Hermes 统一工作流控制器")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("ingest")
    p.add_argument("--source", required=True)
    p.add_argument("--origin", default="")
    p.add_argument("--ip", default="", help="IP ID 或老师名称；默认陈安逸老师")
    p.add_argument("--workflow-version", choices=("v1", "v2-test", "v3-fast"), default=DEFAULT_WORKFLOW_VERSION,
                   help="新素材默认正式V2，先生成并上传草稿；显式v1保留原流程，旧批次按原版本续跑")
    p.add_argument("--whole-source", action="store_true",
                   help="每个源视频生成恰好一个完整口播选题，保留首句至末句且不改写")
    p.add_argument("--feiyi-monthly", action="store_true", help="菲一月运完整口播，全特效草稿合审")
    p.add_argument("--reference-script", default="", help="可选 UTF-8 原稿或字幕，仅辅助核听")
    p.add_argument("--json", action="store_true")
    for name in ("next", "status", "retry", "reconcile", "writeback", "rounds"):
        item = sub.add_parser(name)
        item.add_argument("--job", required=True)
        item.add_argument("--json", action="store_true")
    defer = sub.add_parser("defer-step")
    defer.add_argument("--job", required=True)
    defer.add_argument("--step", required=True)
    defer.add_argument("--kind", choices=("transient", "dependency"), required=True)
    defer.add_argument("--reason", required=True)
    defer.add_argument("--json", action="store_true")
    driver = sub.add_parser("drive-ready", help="仅接续已授权的正式制作子任务，遇到人工或模型决策即停")
    driver.add_argument("--job", dest="jobs", action="append", required=True)
    driver.add_argument("--json", action="store_true")
    pf = sub.add_parser("preflight")
    pf.add_argument("--json", action="store_true")
    rs = sub.add_parser("reselect", help="正常开启同素材的新一轮选题，保留旧轮及人工记录")
    rs.add_argument("--job", required=True)
    rs.add_argument("--request-id", required=True)
    rs.add_argument("--reason", required=True)
    rs.add_argument("--dry-run", action="store_true")
    rs.add_argument("--json", action="store_true")
    s = sub.add_parser("signal")
    s.add_argument("--job", required=True)
    s.add_argument("--event", required=True,
                   choices=("selection_done", "subtitles_done", "stop", "continue"))
    s.add_argument("--event-id", default="")
    s.add_argument("--record-id", action="append", default=None)
    s.add_argument("--request-id", default="")
    s.add_argument("--json", action="store_true")
    i = sub.add_parser("incident")
    i.add_argument("--job", required=True)
    i.add_argument("--step", required=True)
    i.add_argument("--message", required=True)
    i.add_argument("--command", dest="failed_command", default="")
    i.add_argument("--exit-code", type=int, default=None)
    i.add_argument("--retry-safe", action="store_true")
    i.add_argument("--json", action="store_true")
    ri = sub.add_parser("resolve-incident")
    ri.add_argument("--job", required=True)
    ri.add_argument("--incident-id", required=True)
    ri.add_argument("--resolution", required=True)
    ri.add_argument("--resolved-by", choices=("Codex", "Hermes"), default="Codex")
    ri.add_argument("--json", action="store_true")
    pr = sub.add_parser(
        "prepare-retest", help="兼容入口：创建独立的单记录重渲染任务，保留原批次及旧成片")
    pr.add_argument("--job", required=True)
    pr.add_argument("--record-id", required=True)
    pr.add_argument("--request-id", required=True)
    pr.add_argument("--subtitles-approved", action="store_true")
    pr.add_argument("--dry-run", action="store_true")
    pr.add_argument("--json", action="store_true")
    psr = sub.add_parser("prepare-single-render", help="整批未完成时隔离制作一条已审核记录")
    psr.add_argument("--job", required=True)
    psr.add_argument("--record-id", required=True)
    psr.add_argument("--request-id", required=True)
    psr.add_argument("--subtitles-approved", action="store_true")
    psr.add_argument("--dry-run", action="store_true")
    psr.add_argument("--json", action="store_true")
    production = sub.add_parser("prepare-render", help="为指定一条或多条已审核记录创建独立制作版本")
    production.add_argument("--job", required=True)
    production.add_argument("--record-id", action="append", required=True)
    production.add_argument("--request-id", required=True)
    production.add_argument("--subtitles-approved", action="store_true")
    production.add_argument("--rerender", action="store_true", help="明确将本次记录全部按重渲染处理")
    production.add_argument("--dry-run", action="store_true")
    production.add_argument("--json", action="store_true")
    cancelled = sub.add_parser("cancel-render", help="取消一个制作子任务并释放记录占用，保留历史产物")
    cancelled.add_argument("--job", required=True)
    cancelled.add_argument("--reason", required=True)
    cancelled.add_argument("--json", action="store_true")
    task_list = sub.add_parser("render-tasks", help="只读列出素材批次的制作任务及历史版本")
    task_list.add_argument("--job", required=True)
    task_list.add_argument("--json", action="store_true")
    pfr = sub.add_parser(
        "prepare-fresh-retest",
        help="把旧批次的一条飞书记录安全绑定到已重新转录的新批次")
    pfr.add_argument("--job", required=True)
    pfr.add_argument("--source-job", required=True)
    pfr.add_argument("--record-id", required=True)
    pfr.add_argument("--start-utterance", type=int, default=None)
    pfr.add_argument("--end-utterance", type=int, default=None)
    pfr.add_argument("--json", action="store_true")
    args = parser.parse_args()
    try:
        if args.command == "ingest":
            result = ingest(args.source, args.origin, args.ip,
                            workflow_version=args.workflow_version,
                            whole_source=args.whole_source, feiyi_monthly=args.feiyi_monthly,
                            reference_script=args.reference_script)
        elif args.command == "drive-ready":
            from .drive_ready import drive_ready
            result = drive_ready(args.jobs)
        elif args.command == "preflight":
            result = preflight()
        elif args.command == "next":
            result = next_action(args.job)
        elif args.command == "status":
            result = status(args.job)
        elif args.command == "rounds":
            result = rounds(args.job)
        elif args.command == "reselect":
            result = reselect(args.job, args.request_id, args.reason, dry_run=args.dry_run)
        elif args.command == "signal":
            result = signal(args.job, args.event, args.event_id,
                            record_ids=args.record_id, request_id=args.request_id)
        elif args.command == "incident":
            result = create_incident(args.job, args.step, args.message, args.failed_command,
                                     args.exit_code, args.retry_safe)
        elif args.command == "resolve-incident":
            result = resolve_incident(args.job, args.incident_id, args.resolution,
                                      resolved_by=args.resolved_by)
        elif args.command == "prepare-retest":
            result = prepare_record_retest(args.job, args.record_id, args.request_id,
                                            subtitles_approved=args.subtitles_approved,
                                            dry_run=args.dry_run)
        elif args.command == "prepare-single-render":
            from .single_render import prepare
            result = prepare(args.job, args.record_id, args.request_id,
                             subtitles_approved=args.subtitles_approved, dry_run=args.dry_run)
        elif args.command == "prepare-render":
            from .render_tasks import prepare
            result = prepare(args.job, args.record_id, args.request_id,
                             subtitles_approved=args.subtitles_approved, dry_run=args.dry_run,
                             rerender=args.rerender)
        elif args.command == "cancel-render":
            from .render_tasks import cancel
            result = cancel(args.job, args.reason)
        elif args.command == "render-tasks":
            from .render_tasks import list_tasks
            result = _result("wait_human", args.job, "inspection", "render_tasks",
                             "制作任务与历史版本只读列表。", tasks=list_tasks(args.job))
        elif args.command == "prepare-fresh-retest":
            result = prepare_fresh_record_retest(
                args.job, args.source_job, args.record_id,
                args.start_utterance, args.end_utterance)
        elif args.command == "retry":
            result = retry(args.job)
        elif args.command == "defer-step":
            result = defer_step(args.job, args.step, args.kind, args.reason)
        elif args.command == "reconcile":
            result = reconcile(args.job)
        else:
            result = writeback(args.job)
    except WorkflowLocked as error:
        result = _result("wait_human", getattr(args, "job", ""), "paused", "run_lock",
                         str(error), waitingFor="running_process")
    except ProductionConflict as error:
        result = _result("wait_human", getattr(args, "job", ""), "production_conflict",
                         "render_task_conflict", str(error), ok=False, waitingFor="controller")
    except Exception as error:
        if args.command == "defer-step":
            return _emit(_result("wait_human", args.job, "inspection", "defer_conflict",
                                 str(error), ok=False, waitingFor="controller"), args.json)
        if args.command == "resolve-incident" and getattr(args, "job", None):
            try:
                manifest = read_manifest(args.job)
                orchestration = _orchestration(manifest)
                current_id = orchestration.get("incidentId")
                reply = str(error)
                if current_id:
                    reply += f"。当前活动诊断编号为 {current_id}；未创建新诊断。"
                return _emit(_result(
                    "wait_human", args.job, orchestration["state"],
                    "incident_id_mismatch", reply, ok=False,
                    activeIncidentId=current_id, waitingFor="controller"), args.json)
            except Exception:
                pass
        if getattr(args, "job", None) and not (job_dir(args.job) / "manifest.json").is_file():
            return _emit(_result(
                "wait_human", args.job, "inspection", "unknown_job",
                f"找不到批次 {args.job}（jobs/ 下无 manifest.json）；未创建诊断包。",
                ok=False, waitingFor="controller"), args.json)
        try:
            from .feishu_sync import FeishuApiError, FeishuTransportError
            if (isinstance(error, FeishuTransportError)
                    and error.permission_denied):
                manifest = read_manifest(args.job)
                state = _orchestration(manifest)["state"]
                return _emit(_result(
                    "wait_human", args.job, state, "network_permission",
                    str(error), ok=False, waitingFor="network_permission"), args.json)
            if (args.command in {"next", "reconcile"}
                    and ((isinstance(error, FeishuTransportError) and error.transient)
                         or (isinstance(error, FeishuApiError) and error.transient))):
                deferred = _defer_transient_feishu_error(args.job, args.command, error)
                if deferred is not None:
                    return _emit(deferred, args.json)
        except Exception:
            pass
        if args.command not in {
                "ingest", "incident", "prepare-retest", "prepare-fresh-retest", "prepare-single-render",
                "prepare-render", "cancel-render", "render-tasks"
        } and getattr(args, "job", None):
            try:
                result = create_incident(args.job, args.command, str(error))
            except Exception:
                result = {"schemaVersion": 1, "ok": False, "action": "incident",
                          "batchId": getattr(args, "job", ""), "state": "needs_codex",
                          "step": args.command, "replyText": str(error)}
        else:
            result = {"schemaVersion": 1, "ok": False, "action": "incident",
                      "batchId": "", "state": "needs_codex", "step": args.command,
                      "replyText": str(error)}
    return _emit(result, getattr(args, "json", False))


if __name__ == "__main__":
    raise SystemExit(main())
