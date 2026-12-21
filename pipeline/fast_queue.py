"""Opt-in queue for independent source videos, ending at the 720p review handoff."""
import argparse
import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from pathlib import Path
import subprocess
import time
import uuid

from . import course_editor, workflow
from .core.execution_lock import execution_lock
from .isolated_agent import resource_slot
from .staged_editor import ready as editor_ready
from .core.job import job_dir, read_manifest
from .topic_rounds import current_round
from .core.utils import read_json, write_json

LOCAL = {"transcribe", "fast_topics", "isolated_topics", "course_editor", "topic_review", "titles"}
LIVE = {"review_exceptions", "push_feishu", "formal_v2_prepare_drafts", "fast_draft_delivery"}


@contextmanager
def lane(root, step):
    if step != "transcribe":
        yield
        return
    with resource_slot(root / ".v3-transcription", 1):
        yield


def run_job(batch_id, *, publish=False, execute=subprocess.run, queued=None, defer_editor=False):
    directory = job_dir(batch_id)
    previous = None
    with execution_lock(directory / ".v3-queue.guard"):
        while True:
            manifest = read_manifest(batch_id)
            orch = manifest.get("orchestration") or {}
            if orch.get("workflowVersion") != "v3-fast":
                raise workflow.WorkflowError("队列只接受显式登记的 V3 批次")
            if orch.get("selectedIndexes") or manifest.get("stage") not in {
                    "created", "transcribed", "corrected", "sanitized",
                    "topic_candidates", "planned", "awaiting_selection"}:
                return "outside_draft_queue"
            if not publish and manifest["stage"] in {"planned", "awaiting_selection"}:
                if manifest["stage"] == "planned":
                    from .topic_review import require_plan_review
                    require_plan_review(batch_id)
                return manifest["stage"]
            queued = time.time() if queued is None else queued
            action = workflow.next_action(batch_id)
            step = action["step"]
            if defer_editor and step == "course_editor":
                return step
            if action["action"] != "command" or step not in LOCAL | (LIVE if publish else set()):
                return step
            if previous == step:
                raise workflow.WorkflowError(f"{step} 执行后状态未前进，已保留断点")
            previous = step
            with lane(directory.parent, step):
                if step == "transcribe" and workflow.next_action(batch_id)["step"] != step:
                    return "state_changed"
                started = time.time()
                stamp = directory / "v3-stages" / f"{uuid.uuid4().hex}.json"
                event = dict(batchId=batch_id, step=step, queued=queued, started=started,
                             round=current_round(manifest)["key"], publish=publish, status="running")
                write_json(stamp, event)
                print(batch_id, step, flush=True)
                try:
                    execute(action["command"]["argv"], cwd=Path(__file__).resolve().parents[1], check=True)
                except BaseException:
                    event.update(status="failed")
                    raise
                else:
                    event.update(status="ok")
                finally:
                    event.update(finished=time.time())
                    write_json(stamp, event)
            queued = None
            if publish:
                workflow.reconcile(batch_id)


def status(batch_id):
    """Read local checkpoints only. Stage time includes queueing and retries."""
    from .formal_v2 import state_path
    directory = job_dir(batch_id)
    manifest = read_manifest(batch_id)
    if manifest.get("orchestration", {}).get("workflowVersion") != "v3-fast":
        raise workflow.WorkflowError("只统计 V3 试点批次")
    events = sorted((read_json(p) for p in (directory/"v3-stages").glob("*.json")),
                    key=lambda e:e["queued"])
    events = [e for e in events if e.get("round") == current_round(manifest)["key"]]
    start = events[0]["queued"] if events else None
    milestones = {}
    for e in events:
        if e["status"] == "ok" and e["step"] in {"push_feishu","fast_draft_delivery","titles"}:
            milestones.setdefault(e["step"], round(e["finished"] - start, 1))
    path = state_path(manifest)
    state = read_json(path) if path.exists() else {}
    progress = path.with_name("editor-progress.json")
    data = read_json(progress) if progress.exists() else {}
    outputs = state.get("uploadedOutputs") or data.get("outputs", [])
    first = min((x["verifiedAt"] for x in outputs if x.get("verifiedAt")), default=None)
    if first and start:
        milestones["firstDraft"] = round(first-start, 1)
    timings = [read_json(p) for p in (directory/"v3-timing").glob("*.json")]
    editor = {}
    expected = len(state.get("passedRecordIds", []))
    if course_editor.members(manifest):
        result = course_editor.report_path(manifest)
        if result.exists():
            review = read_json(result)
            local = {i for i, ref in enumerate(review["refs"], 1) if ref["batch"] == batch_id}
            kept = {item[0] for item in review["items"] if item[1]}
            editor = dict(courseCandidates=review["total"], coursePassed=review["passed"],
                          candidates=len(local), passed=len(local & kept),
                          seconds=round(review["finished"]-review["started"], 1))
        else:
            editor = {"waitingFor": [b for b in course_editor.members(manifest)
                                     if not editor_ready(read_manifest(b))]}
    elif state:
        from .paused_editor import read_selection
        selection = read_selection(manifest, state)
        if selection:
            gate, review = selection
            local = [r for r in review["results"] if r["batch"] == batch_id]
            chosen = {r["recordId"] for r in local if r["keep"]}
            expected = len(chosen | set(gate["preserved"]))
            editor = dict(courseCandidates=len(review["results"]), coursePassed=sum(r["keep"] for r in review["results"]),
                          candidates=len(local), passed=len(chosen), preserved=len(set(gate["preserved"]) - chosen),
                          remaining=len(chosen - {r["recordId"] for r in outputs if r.get("fileToken")}))
    return dict(batchId=batch_id, stage=manifest["stage"], phase=state.get("phase"),
                courseEditor=editor or None,
                lastStep=events[-1] if events else None, secondsFromQueue=milestones,
                confirmed=len(outputs), expected=expected,
                errors=list(data.get("errors",{})), modelCalls=len(timings),
                maxModelWaitSeconds=round(max((r["started"]-r["queued"] for r in timings),default=0),1))


def run_queue(jobs, *, publish=False, runner=run_job):
    """Finish discovery first, without parking workers on a course barrier."""
    failures = []
    pending = {}
    def phase(pool, batches, defer):
        futures = {pool.submit(runner, job, publish=publish, queued=time.time(),
                               defer_editor=defer): job for job in batches}
        for f in as_completed(futures):
            job = futures[f]
            try:
                step = f.result()
                if defer and step == "course_editor":
                    group = course_editor.members(read_manifest(job))
                    pending.setdefault(group, []).append(job)
                else:
                    print(job, step, flush=True)
            except (Exception, SystemExit) as exc:
                failures.append(job)
                print(job, str(exc), flush=True)

    jobs = list(dict.fromkeys(jobs))
    with ThreadPoolExecutor(max_workers=min(8, len(jobs))) as pool:
        phase(pool, jobs, True)
        ready = []
        for group, waiting in pending.items():
            try:
                if any(not editor_ready(read_manifest(b)) for b in group):
                    raise workflow.WorkflowError("全课选题尚未齐备，已保存候选，未进入拟题")
                course_editor.run(group[0])
                ready.extend(waiting)
            except (Exception, SystemExit) as exc:
                failures.extend(waiting)
                print("全课主编暂停", str(exc), flush=True)
        phase(pool, ready, False)
    return failures


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", action="append", default=[])
    parser.add_argument("--job", action="append", default=[])
    parser.add_argument("--ip", default="")
    parser.add_argument("--env-dir", type=Path, help="从指定项目目录读取本机配置，不复制密钥")
    parser.add_argument("--status", action="store_true", help="只读本地断点和耗时")
    parser.add_argument("--publish", action="store_true", help="写入飞书，并交付至老师审片")
    args = parser.parse_args()
    if args.status:
        if args.source or args.publish or not args.job:
            parser.error("--status 只与 --job 一起使用")
        for job in args.job:
            print(json.dumps(status(job),ensure_ascii=False,indent=2))
        return
    if args.env_dir:
        from . import config
        files = [args.env_dir.resolve()/name for name in (".env",".env.local")]
        if not any(path.is_file() for path in files):
            parser.error("指定的项目目录没有本地配置")
        for path in files:
            config.load_env_file(path)
        config.load_dotenv()
    if not (args.source or args.job):
        parser.error("请指定 --source 或 --job")
    sources = dict.fromkeys(Path(s).resolve() for s in args.source)
    if any(not path.is_file() for path in sources):
        parser.error("每个 --source 须为单个视频文件")
    if args.publish and not workflow.feishu_configured():
        parser.error("未配置飞书，不能发布")
    jobs = list(dict.fromkeys(args.job))
    registered = []
    for path in sources:
        job = workflow.ingest(str(path), ip_id=args.ip, workflow_version="v3-fast")["batchId"]
        print(path.name, job, flush=True)
        registered.append(job)
    if registered:
        course_editor.bind_new_jobs(registered)
    failures = run_queue(jobs + registered, publish=args.publish)
    if failures:
        raise SystemExit("须从 --job 恢复的批次 " + ", ".join(failures))


if __name__ == "__main__":
    main()
