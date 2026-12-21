"""Per-task progress for formal production, independent of the supervising chat."""
import json
import os
import re
import time
from contextlib import contextmanager


def issue_details(violations):
    details = {}
    for field in violations:
        for hit in field["matches"]:
            prefix = field["before"][:hit["sourceStart"]].split("\n")[-1]
            stamp = re.search(r"\[(\d\d:\d\d:\d\d)\]", prefix)
            details.setdefault(field["recordId"], []).append({
                "at": stamp[1] if stamp else "", "field": field["field"],
                "from": hit["recognizedTerm"], "to": hit["correctedTerm"],
            })
    return details


@contextmanager
def progress(job, step, enabled=True):
    from .workflow import workflow_lock, job_dir, read_manifest
    if not enabled or not read_manifest(job).get("renderTask"):
        yield {}
        return
    with workflow_lock(job, lock_name=".production-step.lock", recover_stale=False):
        manifest = read_manifest(job)
        flow = manifest["orchestration"]
        if flow["state"] in {"completed", "archived", "paused", "needs_codex"}:
            raise RuntimeError("制作已停止或完成，拒绝重复执行")
        path = job_dir(job) / "production-step.json"
        data = {"step": step, "pid": os.getpid(), "run": flow["runId"], "job": job,
                "version": manifest["renderTask"]["readbackFingerprint"], "started": time.time()}

        def save(state):
            data.update(status=state, updated=time.time())
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, path)

        save("running")
        try:
            yield data
        except BaseException as exc:
            data["error"] = type(exc).__name__
            save("blocked" if data.get("issues") else "failed")
            raise
        else:
            save("success")
