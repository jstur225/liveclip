"""Bounded, resumable model tasks; each cache miss starts a new Hermes process."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import uuid

from .core.utils import read_json, write_json

MAX_INPUT_BYTES = 24000


class IsolatedAgentError(RuntimeError):
    pass


def fingerprint(value) -> str:
    return hashlib.sha256(json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")).hexdigest()


def input_bytes(instructions: str, material: dict) -> int:
    return len((instructions + json.dumps(material, ensure_ascii=False)).encode("utf-8"))


def _execute_task(directory: Path, task_id: str, instructions: str, material: dict,
             *, max_input_bytes: int = MAX_INPUT_BYTES) -> dict:
    if not task_id or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789-_" for c in task_id):
        raise IsolatedAgentError("任务标识不合法")
    if input_bytes(instructions, material) > max_input_bytes:
        raise IsolatedAgentError(f"{task_id} 输入超过 {max_input_bytes} UTF-8 字节预算；必须拆分，禁止截断")
    request = {"instructions": instructions, "material": material}
    input_fp = fingerprint(request)
    path = directory / "isolated-tasks" / f"{task_id}.json"
    if path.exists():
        cached = read_json(path)
        if (cached.get("inputFingerprint") == input_fp
                and cached.get("executionPolicy") == "fresh-hermes-no-tools-v1"
                and cached.get("sessionId") and isinstance(cached.get("result"), dict)):
            return cached
    hermes_repo = Path(os.environ.get("LIVECLIP_HERMES_REPO", "")).expanduser()
    hermes_python = os.environ.get("LIVECLIP_HERMES_PYTHON", "")
    if not hermes_python or not (hermes_repo / "run_agent.py").is_file():
        raise IsolatedAgentError("请配置 LIVECLIP_HERMES_REPO 与 LIVECLIP_HERMES_PYTHON；禁止回退同一会话自审")
    request.update({"sessionId": "liveclip-" + uuid.uuid4().hex,
                    "inputFingerprint": input_fp, "hermesRepo": str(hermes_repo.resolve())})
    request["diagnosticDirectory"] = str((directory / "isolated-tasks" / "diagnostics").resolve())
    worker = Path(__file__).with_name("isolated_worker.py")
    started = time.monotonic()
    def record_failure(error_type, extra=None):
        write_json(directory / "isolated-tasks" / "failed" / f"{task_id}-{request['sessionId']}.json", {
            "taskId": task_id, "sessionId": request["sessionId"], "inputFingerprint": input_fp,
            "executionPolicy": "fresh-hermes-no-tools-v1", "errorType": error_type,
            "seconds": round(time.monotonic() - started, 2), **(extra or {})})
    # The model gets no filesystem tools; an empty cwd also prevents project prompt discovery.
    with tempfile.TemporaryDirectory(prefix="liveclip-agent-") as scratch:
        try:
            process = subprocess.run(
                [hermes_python, str(worker)], input=json.dumps(request, ensure_ascii=False),
                capture_output=True, text=True, encoding="utf-8", cwd=scratch,
                timeout=int(os.environ.get("LIVECLIP_AGENT_TIMEOUT_SECONDS", "300")),
                env={**os.environ, "PYTHONIOENCODING": "utf-8"}, check=False)
        except (OSError, subprocess.TimeoutExpired) as ex:
            record_failure(type(ex).__name__)
            raise IsolatedAgentError(f"{task_id} 独立进程失败：{type(ex).__name__}，未推进状态") from None
    if process.returncode:
        # Provider exceptions can contain request headers: do not echo stderr/stdout.
        error_type = ""
        diagnostic = {}
        try:
            diagnostic = json.loads(process.stderr)
            kind = diagnostic.get("errorType")
            if kind in {"JSONDecodeError", "ValueError", "RuntimeError", "TimeoutError"}:
                error_type = f" ({kind})"
        except (ValueError, TypeError, AttributeError):
            pass
        record_failure(error_type.strip(" ()") or "WorkerFailed", {
            key: diagnostic[key] for key in ("responseCharacters", "jsonErrorPosition")
            if isinstance(diagnostic, dict) and isinstance(diagnostic.get(key), int)})
        raise IsolatedAgentError(f"{task_id} Hermes 子进程失败，退出码 {process.returncode}{error_type}；未推进状态")
    try:
        receipt = json.loads(process.stdout)
    except (ValueError, TypeError):
        raise IsolatedAgentError(f"{task_id} 没有返回有效 JSON 收据") from None
    if (receipt.get("sessionId") != request["sessionId"]
            or receipt.get("inputFingerprint") != input_fp
            or receipt.get("executionPolicy") != "fresh-hermes-no-tools-v1"
            or not isinstance(receipt.get("result"), dict)):
        raise IsolatedAgentError(f"{task_id} 会话或输入收据不匹配")
    write_json(path, receipt)
    return receipt


def run_task(directory: Path, task_id: str, instructions: str, material: dict,
             *, max_input_bytes: int = MAX_INPUT_BYTES) -> dict:
    if not task_id or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789-_" for c in task_id):
        raise IsolatedAgentError("任务标识不合法")
    folder = directory / "isolated-tasks"
    folder.mkdir(parents=True, exist_ok=True)
    lock = folder / f"{task_id}.lock"
    # A second executor must not create another paid request for the same task.
    stale_after = int(os.environ.get("LIVECLIP_AGENT_TIMEOUT_SECONDS", "300")) + 60
    if lock.exists() and time.time() - lock.stat().st_mtime > stale_after:
        lock.unlink(missing_ok=True)
    try:
        descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        raise IsolatedAgentError(f"{task_id} 已有独立进程执行，不能重复提交") from None
    try:
        os.close(descriptor)
        return _execute_task(directory, task_id, instructions, material, max_input_bytes=max_input_bytes)
    finally:
        lock.unlink(missing_ok=True)
