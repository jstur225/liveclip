"""Normal, versioned reselection of one batch without editing remote human rows."""
from __future__ import annotations

import copy
import hashlib
import json
import time
import uuid
from pathlib import Path

from .config import feishu_configured
from .core.job import job_dir, read_manifest
from .core.utils import atomic_write, read_json, write_json

PENDING = ".reselect-pending.json"
ROUND_FILES = (
    "topic-task.json", "topic-task.md", "topic-proposals.json", "topic-candidates.json",
    "选题候选审阅稿.md", "title-task.json", "title-task.md", "title-proposals.json",
    "semantic-plan.json", "feishu-rows.json", "选题审阅稿.md", "publish-text-report.json",
    "highlight-task.json", "highlight-task.md", "highlight-proposals.json",
    "highlight-selection.json", "highlight-selection-audit.json",
    "topic-generation-audit.json", "story-map.json", "generation-rejections.json",
    "topic-review-report.json", "topic-review-feishu-audit.json", "topic-review-display-rows.json",
    "topic-controller-selection.json",
    "subtitle-recheck-report.json", "subtitle-recheck-publish-audit.json",
    "subtitle-recheck-remote-before.json", "subtitle-recheck-before-auto-correction.json",
    "subtitle-recheck-write-request.json",
)


class ReselectionConflict(ValueError):
    pass


def current_round(manifest: dict) -> dict:
    batch_id = manifest["batchId"]
    value = (manifest.get("orchestration") or {}).get("topicRound")
    return copy.deepcopy(value) if value else {
        "number": 1, "key": batch_id, "startedAt": manifest.get("createdAt"),
    }


def record_batch_key(batch_id: str) -> str:
    if not (job_dir(batch_id) / "manifest.json").exists():
        return batch_id
    return str(current_round(read_manifest(batch_id))["key"])


def require_current_round(manifest: dict, *payloads: dict) -> None:
    active = current_round(manifest)
    for payload in payloads:
        value = payload.get("topicRoundKey")
        if (active["number"] > 1 or value is not None) and value != active["key"]:
            raise SystemExit("任务或提案不属于当前选题轮次，请重新 prepare 并完整审阅；禁止复用旧轮内容")


def _hash(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def _archive_path(directory: Path, relative: str) -> Path:
    path = (directory / relative).resolve()
    try:
        path.relative_to((directory / "topic-rounds").resolve())
    except ValueError:
        raise ReselectionConflict("重选恢复审计路径不属于本批次") from None
    return path


def recover_pending(batch_id: str) -> None:
    """Under workflow lock: finish a committed switch or restore a precommit one."""
    directory = job_dir(batch_id)
    pending = directory / PENDING
    if not pending.exists():
        return
    journal = read_json(pending)
    archive = _archive_path(directory, journal["archive"])
    before = read_json(archive / "manifest.before.json")
    after = read_json(archive / "manifest.after.json")
    current = read_manifest(batch_id)
    audit = read_json(archive / "reselection.json")
    if current == after:
        audit["status"] = "committed"
    elif current == before:
        for name, expected in audit["files"].items():
            if name not in ROUND_FILES:
                raise ReselectionConflict("重选恢复文件清单无效")
            original = archive / "previous" / name
            if hashlib.sha256(original.read_bytes()).hexdigest() != expected:
                raise ReselectionConflict("重选归档哈希校验失败，停止恢复")
            path = directory / name
            if path.exists() and hashlib.sha256(path.read_bytes()).hexdigest() != expected:
                raise ReselectionConflict("重选中断后本地产物已由其他执行者改动，拒绝覆盖")
        for name in audit["files"]:
            atomic_write(directory / name, (archive / "previous" / name).read_bytes().decode("utf-8"))
        audit["status"] = "rolled_back"
    else:
        raise ReselectionConflict("重选中断后 manifest 已变化，保留现场，拒绝覆盖")
    write_json(archive / "reselection.json", audit)
    pending.unlink()


def prepare_reselection(batch_id: str, request_id: str, reason: str,
                        *, dry_run: bool = False) -> dict:
    """Called under workflow lock. No remote writes or source/correction changes."""
    from .feishu_sync import fetch_remote_rows
    from .topic_agent import source_fingerprint
    from .correction_audit_agent import validate_reviewed_windows

    directory = job_dir(batch_id)
    if dry_run and (directory / PENDING).exists():
        raise ReselectionConflict("存在中断的重选；使用相同 request-id 正常调用以恢复，再预览")
    if not dry_run:
        recover_pending(batch_id)
    manifest = read_manifest(batch_id)
    orchestration = manifest.get("orchestration") or {}
    if orchestration.get("feiyiMonthly"):
        raise ReselectionConflict("菲一月运是完整口播，请按版本修订草稿")
    if not request_id.strip() or not reason.strip():
        raise ReselectionConflict("重选需要稳定 request-id 和老师重选要求，重试沿用同一编号")
    if (directory / ".formal-v2-drafts.lock").exists():
        raise ReselectionConflict("正式V2草稿仍在执行，先停止并等待原进程退出，再切换选题轮次")
    accepted = orchestration.get("reselectRequests") or {}
    if request_id in accepted:
        return {"duplicate": True, "round": current_round(manifest),
                "originalRequest": accepted[request_id], "dryRun": dry_run}
    if (manifest.get("stage") not in {"corrected", "sanitized", "topic_candidates", "planned", "awaiting_selection"}
            or manifest.get("status") != "ok"
            or orchestration.get("state") in {"needs_codex", "paused", "archived", "pending_review"}
            or manifest.get("closure")
            or orchestration.get("selectedIndexes")
            or (orchestration.get("acceptedSignals") or {}).get("selection_done")
            or (orchestration.get("retest") or {}).get("active")):
        raise ReselectionConflict("当前有事故/暂停、已冻结生产集合或不兼容制作阶段；普通重选未改动本地或飞书")
    if any((directory / name).exists() for name in (
            "subtitle-approved-plan.json", "render-layout-plan.json", "render-report.json", "cover-production-complete.json")):
        raise ReselectionConflict("本批存在字幕批准或制作产物，须先处理与已有生产的具体冲突")
    source = read_json(directory / "semantic-source.json")["result"]["utterances"]
    fp = source_fingerprint(source)
    from .subtitle_adjudication import BASELINE, MOTHER_SOURCE, enabled as mother_enabled
    baseline, decided = directory / BASELINE, directory / MOTHER_SOURCE
    audit_fp = fp
    if mother_enabled(manifest) and baseline.is_file() and decided.is_file():
        if source == read_json(decided)["result"]["utterances"]:
            audit_fp = source_fingerprint(read_json(baseline)["result"]["utterances"])
    correction = read_json(directory / "correction-report.json")
    audit = read_json(directory / "correction-audit-report.json")
    audit_task = read_json(directory / "correction-audit-task.json")
    if (correction.get("batchId") != batch_id or audit.get("batchId") != batch_id
            or audit.get("dryRun") is not False or audit.get("sourceFingerprintAfter") != audit_fp):
        raise ReselectionConflict("缺少与当前语义源一致的两遍正式纠错审计，未启动重选")
    validate_reviewed_windows(audit.get("reviewedWindows"), audit_task.get("windows") or [])
    if not feishu_configured():
        raise ReselectionConflict("未配置飞书，无法核实旧轮人工记录；未切换轮次")
    remote = fetch_remote_rows(batch_id)
    if any(row.get("renderedPath") or row.get("cover")
           or row.get("productionProgress") not in {None, "", "待老师选题", "未选中·不制作"}
           for row in remote):
        raise ReselectionConflict("当前轮远端记录已有制作进度/成片/封面，保留人工数据，须先处理该生产冲突")
    old = current_round(manifest)
    number = int(old["number"]) + 1
    active = {"number": number, "key": f"{batch_id}__r{number:04d}",
              "requestId": request_id, "reason": reason, "startedAt": time.strftime("%Y-%m-%d %H:%M:%S")}
    if fetch_remote_rows(batch_id, record_key=active["key"]):
        raise ReselectionConflict("新轮记录键已有远端记录，拒绝混入未知关联；旧轮未改动")
    preview = {"duplicate": False, "dryRun": dry_run, "previousRound": old,
               "round": active, "sourceFingerprint": fp,
               "remoteRowsPreserved": len(remote), "remoteRowsDeleted": 0}
    if dry_run:
        return preview
    # Re-read human state immediately before the local switch. We never mutate
    # those rows; later edits remain in the old round's independent record key.
    remote_after = fetch_remote_rows(batch_id)
    if _hash(sorted(remote, key=lambda row: str(row.get("recordId")))) != _hash(sorted(remote_after, key=lambda row: str(row.get("recordId")))):
        raise ReselectionConflict("准备期间远端人工内容变化，未切换；请用同一 request-id 重试")
    if read_manifest(batch_id) != manifest:
        raise ReselectionConflict("准备期间本批 manifest 变化，未切换")
    archive = directory / "topic-rounds" / f"r{old['number']:04d}-{uuid.uuid4().hex[:8]}"
    previous = archive / "previous"
    previous.mkdir(parents=True)
    files = {}
    for name in ROUND_FILES:
        path = directory / name
        if path.is_file():
            content = path.read_bytes()
            (previous / name).write_bytes(content)
            files[name] = hashlib.sha256(content).hexdigest()
    write_json(archive / "manifest.before.json", manifest)
    write_json(archive / "remote-rows.json", {"round": old, "observedAt": active["startedAt"], "rows": remote_after})
    after = copy.deepcopy(manifest)
    after["stage"], after["status"], after["error"] = "corrected", "ok", None
    after["artifacts"] = {name:value for name,value in after.get("artifacts", {}).items()
                          if not name.startswith(("topic", "title", "highlight", "publish", "subtitleRecheck"))
                          and name not in {"plan", "feishuRows", "reviewDoc"}}
    orch = after.setdefault("orchestration", {})
    orch.update({"state": "selecting_topics", "runId": uuid.uuid4().hex,
                 "topicRound": active, "selectedIndexes": [], "acceptedSignals": {},
                 "lastAction": None, "pausedFrom": None, "incidentId": None,
                 "updatedAt": active["startedAt"]})
    history = {"round": old, "runId": orchestration.get("runId"), "sourceFingerprint": fp,
               "archive": str(archive.relative_to(directory)), "topicCount": (manifest.get("artifacts") or {}).get("topics", 0),
               "remoteRowCount": len(remote_after), "retiredAt": active["startedAt"]}
    orch["topicRoundHistory"] = [*(orchestration.get("topicRoundHistory") or []), history]
    orch["reselectRequests"] = {**accepted, request_id: {"round": number, "key": active["key"], "archive": history["archive"]}}
    write_json(archive / "manifest.after.json", after)
    write_json(archive / "reselection.json", {**preview, "status": "prepared", "files": files,
                                             "history": history, "remoteMutationCount": 0})
    write_json(directory / PENDING, {"archive": history["archive"], "requestId": request_id, "reason": reason})
    try:
        for name in files:
            (directory / name).unlink()
        # The normal round reset is a documented stage transition of a new run,
        # with unchanged corrected source and audit, not a claimed stage completion.
        write_json(directory / "manifest.json", after)
        recover_pending(batch_id)
    except Exception:
        recover_pending(batch_id)
        raise
    return {**preview, "archive": history["archive"], "runId": orch["runId"]}
