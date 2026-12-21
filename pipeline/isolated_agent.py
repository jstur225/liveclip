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
from contextlib import contextmanager, ExitStack

from .core.utils import read_json, write_json
from .core.execution_lock import execution_lock, ExecutionLocked
from .isolated_worker import PROVIDER_FAILURE_REASONS

MAX_INPUT_BYTES = 24000
FAST_MODEL = "gpt-6.3-astra"
PROVIDER_RETRY_DELAY_SECONDS = {"timeout": 2, "overloaded": 15, "server_error": 5}


def fast_root(directory):
    for base in (directory, *directory.parents):
        path = base / "manifest.json"
        if path.is_file():
            return base if (read_json(path).get("orchestration") or {}).get("workflowVersion") == "v3-fast" else None
        if base.name == "jobs":
            break
    return None


def fast_job(directory):
    return fast_root(directory) is not None


def _older_waiter(ticket):
    for other in ticket.parent.glob("*.waiting"):
        if other.name >= ticket.name:
            continue
        try:
            # A crashed worker cannot hold its OS lease. Ignore its old marker.
            with execution_lock(other.with_suffix(".guard")):
                pass
        except ExecutionLocked:
            if other.exists():
                return True
    return False


@contextmanager
def resource_slot(folder, capacity):
    """Admit queued workers in arrival order across jobs and processes."""
    ticket = folder / f"{time.time_ns():020d}-{uuid.uuid4().hex}.waiting"
    with ExitStack() as stack:
        with execution_lock(ticket.with_suffix(".guard"), legacy=ticket):
            while True:
                if _older_waiter(ticket):
                    time.sleep(.2)
                    continue
                for index in range(capacity):
                    try:
                        stack.enter_context(execution_lock(folder / f"{index}.guard"))
                        break
                    except ExecutionLocked:
                        continue
                else:
                    time.sleep(.2)
                    continue
                break
        yield


@contextmanager
def model_slot(directory, task_id):
    root = fast_root(directory)
    if not root:
        yield
        return
    queued = time.time()
    with resource_slot(root.parent / ".v3-models", 3):
        started = time.time()
        outcome = "failed"
        try:
            yield
            outcome = "ok"
        finally:
            write_json(root / "v3-timing" / f"{uuid.uuid4().hex}.json",
                       {"task":task_id, "queued":queued, "started":started, "finished":time.time(), "outcome":outcome})


class IsolatedAgentError(RuntimeError):
    pass


class _ProviderFailure(IsolatedAgentError):
    def __init__(self, message: str, retry_delay: int | None):
        super().__init__(message)
        self.retry_delay = retry_delay


def fingerprint(value) -> str:
    return hashlib.sha256(json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")).hexdigest()


def input_bytes(instructions: str, material: dict) -> int:
    return len((instructions + json.dumps(material, ensure_ascii=False)).encode("utf-8"))


def _execute_task(directory: Path, task_id: str, instructions: str, material: dict,
             *, max_input_bytes: int = MAX_INPUT_BYTES, validate_result=None) -> dict:
    if not task_id or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789-_" for c in task_id):
        raise IsolatedAgentError("任务标识不合法")
    if input_bytes(instructions, material) > max_input_bytes:
        raise IsolatedAgentError(f"{task_id} 输入超过 {max_input_bytes} UTF-8 字节预算；必须拆分，禁止截断")
    request = {"instructions": instructions, "material": material}
    fast = fast_job(directory)
    input_fp = fingerprint(request)
    from . import codex_isolated
    if codex_isolated.active(directory):
        return codex_isolated.execute(directory, task_id, request, input_fp)
    path = directory / "isolated-tasks" / f"{task_id}.json"
    if path.exists():
        cached = read_json(path)
        if (cached.get("inputFingerprint") == input_fp and (not fast or cached.get("model") == FAST_MODEL)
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
    with model_slot(directory, task_id), tempfile.TemporaryDirectory(prefix="liveclip-agent-", ignore_cleanup_errors=True) as scratch:
        started = time.monotonic()
        try:
            process = subprocess.run(
                [hermes_python, str(worker)], input=json.dumps(request, ensure_ascii=False),
                capture_output=True, text=True, encoding="utf-8", cwd=scratch,
                timeout=int(os.environ.get("LIVECLIP_COURSE_EDITOR_TIMEOUT_SECONDS", "900")
                            if task_id.startswith("course-editor-")
                            else os.environ.get("LIVECLIP_AGENT_TIMEOUT_SECONDS", "300")),
                env={**os.environ, "PYTHONIOENCODING": "utf-8",
                     **({"LIVECLIP_AGENT_MODEL": FAST_MODEL, "LIVECLIP_AGENT_MAX_OUTPUT_TOKENS": "16000"} if fast else {})}, check=False)
        except subprocess.TimeoutExpired:
            # subprocess.run kills and waits for the timed-out worker before
            # returning here, so the task lock can safely cover one fresh retry.
            record_failure("TimeoutExpired", {"providerFailureReason": "timeout",
                                               "providerRetryable": True})
            raise _ProviderFailure(
                f"{task_id} 独立进程超时（TimeoutExpired），未推进状态",
                PROVIDER_RETRY_DELAY_SECONDS["timeout"]) from None
        except OSError as ex:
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
            kind = None
        if kind == "ProviderTaskError":
            reason = diagnostic.get("providerFailureReason")
            if not isinstance(reason, str) or reason not in PROVIDER_FAILURE_REASONS:
                reason = "unknown"
            retryable = diagnostic.get("providerRetryable")
            record_failure(kind, {"providerFailureReason": reason,
                                  "providerRetryable": retryable if isinstance(retryable, bool) else None})
            retry_delay = PROVIDER_RETRY_DELAY_SECONDS.get(reason) if retryable is not False else None
            raise _ProviderFailure(
                f"{task_id} Hermes 模型请求失败（{reason}），子进程退出码 {process.returncode}；未推进状态",
                retry_delay)
        record_failure(error_type.strip(" ()") or "WorkerFailed", {
            key: diagnostic[key] for key in ("responseCharacters", "jsonErrorPosition")
            if isinstance(diagnostic, dict) and isinstance(diagnostic.get(key), int)})
        raise IsolatedAgentError(f"{task_id} Hermes 子进程失败，退出码 {process.returncode}{error_type}；未推进状态")
    try:
        receipt = json.loads(process.stdout)
    except (ValueError, TypeError):
        raise IsolatedAgentError(f"{task_id} 没有返回有效 JSON 收据") from None
    if (receipt.get("sessionId") != request["sessionId"]
            or (fast and receipt.get("model") != FAST_MODEL)
            or receipt.get("inputFingerprint") != input_fp
            or receipt.get("executionPolicy") != "fresh-hermes-no-tools-v1"
            or not isinstance(receipt.get("result"), dict)):
        raise IsolatedAgentError(f"{task_id} 会话或输入收据不匹配")
    if validate_result is not None:
        # An incomplete course decision must not become a permanent cache hit on resume.
        validate_result(receipt["result"])
    write_json(path, receipt)
    return receipt


def run_task(directory: Path, task_id: str, instructions: str, material: dict,
             *, max_input_bytes: int = MAX_INPUT_BYTES, validate_result=None) -> dict:
    if not task_id or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789-_" for c in task_id):
        raise IsolatedAgentError("任务标识不合法")
    folder = directory / "isolated-tasks"
    folder.mkdir(parents=True, exist_ok=True)
    lock = folder / f"{task_id}.lock"
    # A second executor must not create another paid request for the same task.
    # Keep the same lock across both worker attempts and the provider backoff.
    try:
        with execution_lock(folder / f"{task_id}.guard", legacy=lock):
            try:
                return _execute_task(directory, task_id, instructions, material, max_input_bytes=max_input_bytes,
                                     validate_result=validate_result)
            except _ProviderFailure as error:
                if error.retry_delay is None:
                    raise
                time.sleep(error.retry_delay)
            try:
                return _execute_task(directory, task_id, instructions, material, max_input_bytes=max_input_bytes,
                                     validate_result=validate_result)
            except IsolatedAgentError as error:
                raise IsolatedAgentError(f"{error}；已用新会话重试 1 次") from None
    except ExecutionLocked as error:
        raise IsolatedAgentError(str(error)) from None
