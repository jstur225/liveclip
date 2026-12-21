"""Advance explicitly requested, prepared formal jobs up to their next decision."""
from pathlib import Path
import re
import subprocess
import sys
import time

from .core.job import job_dir, read_manifest
from .core.utils import write_json

MODULES = {"speech_activity": "pipeline.speech_activity",
           "subtitle_readback": "pipeline.subtitle_reader", "render_full": "pipeline.render"}


def invoke(argv, job, step):
    # The controller, not an inbound message or a saved manifest, constructs the command.
    module = MODULES.get(step, "pipeline.workflow")
    if (argv[:3] != [sys.executable, "-m", module] or argv.count("--job") != 1
            or argv[argv.index("--job")+1] != job):
        raise ValueError("控制器命令与本批次不匹配")
    log = job_dir(job) / "logs"
    log.mkdir(exist_ok=True)
    with (log / f"drive-{step}.log").open("ab") as output:
        child = subprocess.Popen(argv, cwd=Path(__file__).resolve().parents[1],
                                 stdout=output, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        try:
            write_json(job_dir(job) / "drive-step.json", {
                "job": job, "step": step, "pid": child.pid, "created": time.time(),
                "run": read_manifest(job)["orchestration"]["runId"]})
        finally:
            code = child.wait()
    if code:
        raise RuntimeError(f"{step} 执行未成功，退出码 {code}，核对该步骤日志和收据后再继续")


def drive(job):
    from .workflow import next_action, workflow_lock
    if not re.fullmatch(r"b[\w-]+__render_[a-f0-9]{16}", job):
        raise ValueError("仅支持已准备的正式制作子任务")
    directory = job_dir(job)
    if not (directory / "manifest.json").is_file() or directory.is_symlink():
        raise ValueError("正式制作任务不可用")
    with workflow_lock(job, lock_name=".drive.lock", recover_stale=False):
        seen = set()
        while True:
            m = read_manifest(job)
            binding, flow = m["renderTask"], m["orchestration"]
            if m["batchId"] != job or not binding["subtitlesApproved"] or not binding["recordIds"]:
                raise ValueError("未核实制作范围")
            if flow["state"] in {"completed", "paused", "archived", "needs_codex", "pending_review"}:
                return {"batchId": job, "state": flow["state"], "step": "no_execution"}
            if any((directory / f).exists() for f in (".render.lock", ".production-step.lock", ".workflow.lock")):
                return {"batchId": job, "state": "locked", "step": "check_process"}
            # next_action verifies source, frozen inputs and human text on every transition.
            action = next_action(job)
            step = action["step"]
            if action.get("batchId") != job or not action.get("ok"):
                raise RuntimeError(f"控制器未通过 {step}")
            if action["action"] != "command" or step not in MODULES:
                return {k: action.get(k) for k in ("batchId", "action", "step", "state", "replyText", "waitingFor")}
            if step in seen:
                raise RuntimeError("同一步骤未推进，停止重复执行")
            seen.add(step)
            if step == "render_full":
                args = action["command"]["argv"]
                if "--workflow-full" not in args or args[args.index("--run-id")+1] != flow["runId"]:
                    raise ValueError("渲染任务运行编号不一致")
            invoke(action["command"]["argv"], job, step)
            post = action.get("postSuccessCommand")
            if post:
                if post["argv"][3] != "reconcile":
                    raise ValueError("未知的发布后动作")
                invoke(post["argv"], job, "reconcile")


def drive_ready(jobs):
    results = []
    for job in dict.fromkeys(jobs):
        try:
            results.append(drive(job))
        except Exception as exc:
            results.append({"batchId": job, "state": "blocked", "error": type(exc).__name__,
                            "replyText": str(exc)[:350]})
    return {"schemaVersion": 1, "items": results,
            "ok": all(r["state"] not in {"blocked", "needs_codex"} for r in results)}
