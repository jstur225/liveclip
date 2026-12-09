"""A busy Windows scratch directory must not discard completed worker output."""
import json
import os
from pathlib import Path
import sys

import pytest

from pipeline import isolated_agent as transport
from pipeline.core.utils import read_json


SUCCESS_WORKER = """import json, os, sys
request = json.load(sys.stdin)
print(json.dumps({
    'sessionId': request['sessionId'],
    'inputFingerprint': request['inputFingerprint'],
    'executionPolicy': 'fresh-hermes-no-tools-v1',
    'pid': os.getpid(),
    'model': 'offline-fixture', 'provider': 'offline',
    'result': {'received': request['material']},
}))
"""
FAILED_WORKER = """import json, sys
json.load(sys.stdin)
sys.stderr.write(json.dumps({'errorType': 'RuntimeError'}))
sys.exit(7)
"""


@pytest.fixture
def busy_scratch(tmp_path, monkeypatch):
    """Exercise stdlib cleanup's PermissionError fallback, including retry.

    Only the task scratch directory is made busy. Its real TemporaryDirectory
    cleanup implementation decides whether to propagate or ignore the error.
    """
    original_class = transport.tempfile.TemporaryDirectory
    original_rmtree = transport.tempfile._shutil.rmtree
    original_unlink = transport.tempfile._os.unlink
    created, errors = [], []

    class LocalScratch(original_class):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, dir=tmp_path, **kwargs)
            created.append(Path(self.name))

    def busy_error(path):
        error = PermissionError(13, "scratch directory is still in use", str(path))
        error.winerror = 32
        errors.append(error)
        return error

    def rmtree(path, *args, **kwargs):
        if Path(path) not in created:
            return original_rmtree(path, *args, **kwargs)
        error = busy_error(path)
        # Python 3.11 uses onerror; newer versions use onexc. Both callbacks
        # belong to the actual stdlib TemporaryDirectory implementation.
        if kwargs.get("onerror"):
            return kwargs["onerror"](os.rmdir, str(path), (PermissionError, error, None))
        if kwargs.get("onexc"):
            return kwargs["onexc"](os.rmdir, str(path), error)
        raise error

    def unlink(path, *args, **kwargs):
        if Path(path) in created:
            raise busy_error(path)
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(transport.tempfile, "TemporaryDirectory", LocalScratch)
    monkeypatch.setattr(transport.tempfile._shutil, "rmtree", rmtree)
    monkeypatch.setattr(transport.tempfile._os, "unlink", unlink)
    try:
        yield created, errors
    finally:
        # The fake contention leaves empty scratch directories behind. Remove
        # them with the real rmtree, which can rmdir their empty roots normally.
        for path in created:
            original_rmtree(path, ignore_errors=True)


def install_offline_process(tmp_path, monkeypatch, program):
    repo = tmp_path / "offline-repo"
    repo.mkdir()
    (repo / "run_agent.py").write_text("# offline test only\n", encoding="utf-8")
    monkeypatch.setenv("LIVECLIP_HERMES_REPO", str(repo))
    monkeypatch.setenv("LIVECLIP_HERMES_PYTHON", sys.executable)
    original_run = transport.subprocess.run
    requests = []

    def run(_args, **kwargs):
        requests.append(json.loads(kwargs["input"]))
        # Run a genuine local subprocess with the production JSON protocol and
        # empty scratch cwd, without importing Hermes or contacting a provider.
        return original_run([sys.executable, "-c", program], **kwargs)

    monkeypatch.setattr(transport.subprocess, "run", run)
    return requests


def test_busy_scratch_preserves_real_worker_receipt_and_cache(tmp_path, monkeypatch, busy_scratch):
    requests = install_offline_process(tmp_path, monkeypatch, SUCCESS_WORKER)
    material = {"body": "原始正文"}

    receipt = transport.run_task(tmp_path, "review-1", "独立审核", material)

    assert receipt["result"] == {"received": material}
    assert receipt["pid"] != os.getpid()
    assert receipt["sessionId"] == requests[0]["sessionId"]
    assert receipt["inputFingerprint"] == transport.fingerprint({"instructions": "独立审核", "material": material})
    assert read_json(tmp_path / "isolated-tasks/review-1.json") == receipt
    created, errors = busy_scratch
    assert len(created) == 1 and errors and all(error.winerror == 32 for error in errors)
    assert not (tmp_path / "isolated-tasks/review-1.lock").exists()
    cached = transport.run_task(tmp_path, "review-1", "独立审核", material)
    assert cached == receipt and len(requests) == 1 and len(created) == 1


def test_busy_scratch_does_not_turn_failed_process_into_success(tmp_path, monkeypatch, busy_scratch):
    requests = install_offline_process(tmp_path, monkeypatch, FAILED_WORKER)

    with pytest.raises(transport.IsolatedAgentError, match="退出码 7.*RuntimeError"):
        transport.run_task(tmp_path, "review-failed", "独立审核", {"body": "原文"})

    assert len(requests) == 1
    assert busy_scratch[1]
    assert not (tmp_path / "isolated-tasks/review-failed.json").exists()
    assert not (tmp_path / "isolated-tasks/review-failed.lock").exists()
    failures = list((tmp_path / "isolated-tasks/failed").glob("*.json"))
    assert len(failures) == 1 and read_json(failures[0])["errorType"] == "RuntimeError"


def test_busy_scratch_does_not_accept_invalid_worker_stdout(tmp_path, monkeypatch, busy_scratch):
    install_offline_process(tmp_path, monkeypatch, "print('invalid-json')")

    with pytest.raises(transport.IsolatedAgentError, match="有效 JSON 收据"):
        transport.run_task(tmp_path, "review-invalid", "独立审核", {"body": "原文"})

    assert busy_scratch[1]
    assert not (tmp_path / "isolated-tasks/review-invalid.json").exists()
    assert not (tmp_path / "isolated-tasks/review-invalid.lock").exists()
