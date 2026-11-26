"""Scoped receipts for a real user's permission to omit a teacher sticker.

A pending request never authorizes rendering. The approve command is only for
recording an explicit user reply already received by the operator; an Agent's
layout judgement or a disabled account setting is not user permission.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
from pathlib import Path

from .core.job import job_dir
from .core.utils import read_json, write_json
from .isolated_agent import fingerprint

REQUESTS = "teacher-sticker-disable-requests.json"
APPROVALS = "teacher-sticker-disable-authorizations.json"
TASK_FILES = {"teacher-sticker-task.json", "review-draft-sticker-task.json"}


def make_request(*, batch_id, index, record_id, evidence_fingerprint, task_fingerprint,
                 task_file, reason, frames=None):
    scope = {"batchId": batch_id, "index": index, "recordId": record_id,
             "evidenceFingerprint": evidence_fingerprint, "taskFingerprint": task_fingerprint,
             "taskFile": task_file, "reason": reason}
    return {"requestId": fingerprint(scope), "scope": scope,
            "status": "awaiting_user_authorization", "frames": frames or []}


def validate_receipt(receipt, *, index, record_id=None, evidence_fingerprint=None, scope=None):
    if not isinstance(receipt, dict):
        raise ValueError("关闭贴片必须先取得用户明确授权")
    granted = receipt.get("scope")
    if (not isinstance(granted, dict) or receipt.get("decision") != "approve"
            or receipt.get("approvedBy") != "user" or not str(receipt.get("userReply") or "").strip()
            or receipt.get("requestId") != fingerprint(granted)
            or granted.get("index") != index
            or not granted.get("batchId") or not granted.get("taskFingerprint")
            or not granted.get("evidenceFingerprint") or not granted.get("reason")
            or (record_id is not None and granted.get("recordId") != record_id)
            or (evidence_fingerprint is not None and granted.get("evidenceFingerprint") != evidence_fingerprint)
            or (scope is not None and granted != scope)):
        raise ValueError("关闭贴片的用户授权缺失、范围不符或已过期")
    return receipt


def find_approval(directory, request, *, persist_request=False):
    if directory is None:
        return None
    directory = Path(directory)
    path = directory / APPROVALS
    approvals = read_json(path).get("items", []) if path.exists() else []
    for receipt in approvals:
        if receipt.get("requestId") == request["requestId"]:
            try:
                return validate_receipt(receipt, index=request["scope"]["index"], scope=request["scope"])
            except ValueError:
                break
    if persist_request:
        path = directory / REQUESTS
        pending = read_json(path).get("items", []) if path.exists() else []
        pending = [x for x in pending if x.get("requestId") != request["requestId"]]
        write_json(path, {"version": 1, "items": pending + [request]})
    return None


def record_user_approval(directory, request_id, reply):
    """Call only after the real user explicitly approves this request's scope."""
    directory = Path(directory)
    requests = read_json(directory / REQUESTS)["items"]
    request = next((x for x in requests if x["requestId"] == request_id), None)
    if not request or request_id != fingerprint(request["scope"]):
        raise ValueError("待授权请求不存在或已被修改")
    scope = request["scope"]
    if scope["taskFile"] not in TASK_FILES:
        raise ValueError("未知贴片审核任务")
    task = read_json(directory / scope["taskFile"])
    if "taskFingerprint" in task:
        actual = fingerprint({k: v for k, v in task.items() if k != "taskFingerprint"})
        if actual != task["taskFingerprint"]:
            raise ValueError("草稿审核任务指纹已变")
    else:
        actual = fingerprint(task)
    if actual != scope["taskFingerprint"]:
        raise ValueError("贴片审核任务已变化，须重新请求用户授权")
    if not isinstance(reply, dict) or reply.get("decision") != "approve" or not str(reply.get("userReply") or "").strip():
        raise ValueError("须先收到用户明确同意，再记录decision=approve及用户原话userReply；不得代替用户同意")
    receipt = {"version": 1, "requestId": request_id, "scope": scope,
               "decision": "approve", "approvedBy": "user", "userReply": reply["userReply"],
               "approvedAt": datetime.now(timezone.utc).isoformat()}
    validate_receipt(receipt, index=scope["index"], scope=scope)
    path = directory / APPROVALS
    old = read_json(path).get("items", []) if path.exists() else []
    write_json(path, {"version": 1, "items": [x for x in old if x.get("requestId") != request_id] + [receipt]})
    write_json(directory / REQUESTS, {"version": 1, "items": [
        {**x, "status": "approved"} if x["requestId"] == request_id else x for x in requests]})
    return receipt


def main():
    parser = argparse.ArgumentParser(description="仅在已收到用户明确授权后记录本条关闭贴片许可")
    parser.add_argument("action", choices=["approve"])
    parser.add_argument("--job", required=True)
    parser.add_argument("--request-id", required=True)
    parser.add_argument("--user-reply-file", required=True, type=Path,
                        help="用户已明确同意后记录的JSON：decision=approve、userReply=用户原话")
    args = parser.parse_args()
    receipt = record_user_approval(job_dir(args.job), args.request_id, read_json(args.user_reply_file))
    print(f"已记录D{receipt['scope']['index']}的用户关闭贴片授权；仅限当前任务和证据，不自动开始渲染")


if __name__ == "__main__":
    main()
